"""ALCF chat/completions streaming client with pooled HTTP/2,
strict stream-truncation detection, 503 handling, and failover."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import threading
import time
import weakref
from typing import AsyncIterator, Iterator

import httpx

from . import USER_AGENT, endpoints, sse

_DEFAULT_READ_TIMEOUT_S = 300.0
_DEFAULT_LIMITS = httpx.Limits(
    max_connections=100,
    max_keepalive_connections=40,
    keepalive_expiry=60.0,
)


def _make_timeout(timeout_s: float = _DEFAULT_READ_TIMEOUT_S) -> httpx.Timeout:
    return httpx.Timeout(connect=15.0, read=float(timeout_s), write=30.0, pool=30.0)


_DEFAULT_TIMEOUT = _make_timeout(_DEFAULT_READ_TIMEOUT_S)
_HTTP2_AVAILABLE = bool(importlib.util.find_spec("h2"))

_ORIG_HTTPX_STREAM = httpx.stream
_SYNC_CLIENT_LOCK = threading.Lock()
_SYNC_CLIENT: httpx.Client | None = None
_ASYNC_CLIENTS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = (
    weakref.WeakKeyDictionary()
)


class UpstreamError(Exception):
    pass


class EndpointDown(UpstreamError):
    """Raised internally when an endpoint is unavailable (maintenance / cold-start exhausted)."""


class StreamInterruptedError(UpstreamError):
    """Raised when an SSE stream terminates unexpectedly without finish_reason or [DONE]."""

    def __init__(self, message: str, *, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


def _get_sync_client() -> httpx.Client:
    global _SYNC_CLIENT
    with _SYNC_CLIENT_LOCK:
        if _SYNC_CLIENT is None or _SYNC_CLIENT.is_closed:
            _SYNC_CLIENT = httpx.Client(
                http2=_HTTP2_AVAILABLE,
                limits=_DEFAULT_LIMITS,
                timeout=_DEFAULT_TIMEOUT,
            )
        return _SYNC_CLIENT


def _get_async_client() -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    client = _ASYNC_CLIENTS.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            http2=_HTTP2_AVAILABLE,
            limits=_DEFAULT_LIMITS,
            timeout=_DEFAULT_TIMEOUT,
        )
        _ASYNC_CLIENTS[loop] = client
    return client


async def aclose_async_client() -> None:
    """Close and discard the pooled AsyncClient for the running event loop, if any."""
    loop = asyncio.get_running_loop()
    client = _ASYNC_CLIENTS.pop(loop, None)
    if client is not None and not client.is_closed:
        await client.aclose()


def _chunk_has_finish_reason(chunk: dict) -> bool:
    if not isinstance(chunk, dict):
        return False
    for choice in chunk.get("choices") or ():
        if isinstance(choice, dict) and choice.get("finish_reason") is not None:
            return True
    return False


def _sync_stream_cm(url: str, body: dict, headers: dict, timeout_s: float):
    # Preserve compatibility with tests that monkeypatch httpx.stream directly.
    if httpx.stream is not _ORIG_HTTPX_STREAM:
        return httpx.stream("POST", url, json=body, headers=headers, timeout=timeout_s)
    return _get_sync_client().stream(
        "POST", url, json=body, headers=headers, timeout=_make_timeout(timeout_s)
    )


def _request_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "User-Agent": USER_AGENT,
    }


def stream_chat(chat_body: dict, token: str, cluster: str, framework: str,
                max_cold_retries: int = 3,
                timeout_s: float = _DEFAULT_READ_TIMEOUT_S) -> Iterator[dict]:
    """Stream chat chunks from one ALCF endpoint. Raises EndpointDown if the cluster is
    unavailable (503 maintenance, or cold-start that never became ready), StreamInterruptedError if
    the SSE stream drops without finish_reason/[DONE], or UpstreamError on other non-200s."""
    send_body = dict(chat_body)
    send_body["stream"] = True
    url = endpoints.chat_url(cluster, framework)
    headers = _request_headers(token)

    cold_attempt = 0
    while True:
        try:
            with _sync_stream_cm(url, send_body, headers, timeout_s) as r:
                if r.status_code == 503:
                    raw = r.read().decode(errors="replace")
                    if "maintenance" in raw.lower():
                        raise EndpointDown(f"ALCF cluster under maintenance: {raw[:200]}")
                    if cold_attempt < max_cold_retries:
                        cold_attempt += 1
                        time.sleep(5 * cold_attempt)
                        continue
                    raise EndpointDown(f"ALCF cold-start did not become ready: {raw[:200]}")
                if r.status_code != 200:
                    raw = r.read().decode(errors="replace")
                    if endpoints.policy_401(r.status_code, raw):
                        raise UpstreamError(
                            f"{endpoints.REAUTH_GUIDANCE}\n--- gateway said ---\n{raw[:300]}")
                    raise UpstreamError(f"ALCF HTTP {r.status_code}: {raw[:300]}")

                saw_done = False
                saw_finish = False
                for line in r.iter_lines():
                    text = line if isinstance(line, str) else line.decode(errors="replace")
                    try:
                        kind, d = sse.parse_sse_event(text)
                    except json.JSONDecodeError as e:
                        raise StreamInterruptedError(
                            f"ALCF upstream stream returned malformed SSE JSON: {e}"
                        ) from e
                    if kind == "done":
                        saw_done = True
                        break
                    if kind == "chunk" and d is not None:
                        if _chunk_has_finish_reason(d):
                            saw_finish = True
                        yield d
                if not saw_done and not saw_finish:
                    raise StreamInterruptedError(
                        "ALCF upstream stream ended without finish_reason or [DONE]"
                    )
                return
        except httpx.ReadTimeout as e:
            raise StreamInterruptedError(
                f"ALCF upstream read timed out: {e}", retryable=False
            ) from e
        except (httpx.TimeoutException, httpx.TransportError) as e:
            raise StreamInterruptedError(f"ALCF upstream stream interrupted: {e}") from e


async def astream_chat(chat_body: dict, token: str, cluster: str, framework: str,
                       max_cold_retries: int = 3,
                       timeout_s: float = _DEFAULT_READ_TIMEOUT_S) -> AsyncIterator[dict]:
    """Async stream chat chunks from one ALCF endpoint with pooled HTTP/2."""
    send_body = dict(chat_body)
    send_body["stream"] = True
    url = endpoints.chat_url(cluster, framework)
    headers = _request_headers(token)

    client = _get_async_client()
    req_timeout = _make_timeout(timeout_s)
    cold_attempt = 0
    while True:
        try:
            async with client.stream(
                "POST", url, json=send_body, headers=headers, timeout=req_timeout
            ) as r:
                if r.status_code == 503:
                    raw = (await r.aread()).decode(errors="replace")
                    if "maintenance" in raw.lower():
                        raise EndpointDown(f"ALCF cluster under maintenance: {raw[:200]}")
                    if cold_attempt < max_cold_retries:
                        cold_attempt += 1
                        await asyncio.sleep(5 * cold_attempt)
                        continue
                    raise EndpointDown(f"ALCF cold-start did not become ready: {raw[:200]}")
                if r.status_code != 200:
                    raw = (await r.aread()).decode(errors="replace")
                    if endpoints.policy_401(r.status_code, raw):
                        raise UpstreamError(
                            f"{endpoints.REAUTH_GUIDANCE}\n--- gateway said ---\n{raw[:300]}")
                    raise UpstreamError(f"ALCF HTTP {r.status_code}: {raw[:300]}")

                saw_done = False
                saw_finish = False
                async for line in r.aiter_lines():
                    try:
                        kind, d = sse.parse_sse_event(line)
                    except json.JSONDecodeError as e:
                        raise StreamInterruptedError(
                            f"ALCF upstream stream returned malformed SSE JSON: {e}"
                        ) from e
                    if kind == "done":
                        saw_done = True
                        break
                    if kind == "chunk" and d is not None:
                        if _chunk_has_finish_reason(d):
                            saw_finish = True
                        yield d
                if not saw_done and not saw_finish:
                    raise StreamInterruptedError(
                        "ALCF upstream stream ended without finish_reason or [DONE]"
                    )
                return
        except httpx.ReadTimeout as e:
            raise StreamInterruptedError(
                f"ALCF upstream read timed out: {e}", retryable=False
            ) from e
        except (httpx.TimeoutException, httpx.TransportError) as e:
            raise StreamInterruptedError(f"ALCF upstream stream interrupted: {e}") from e


class _PrefixedAsyncStream:
    """Async iterator yielding a probed first chunk followed by the remaining generator.

    Unlike a wrapper async-generator function, calling aclose() before the first __anext__()
    still closes the already-open underlying upstream async generator.
    """

    def __init__(self, first: dict, rest: AsyncIterator[dict]):
        self._first: dict | None = first
        self._has_first = True
        self._rest = rest
        self._closed = False

    def __aiter__(self) -> _PrefixedAsyncStream:
        return self

    async def __anext__(self) -> dict:
        if self._closed:
            raise StopAsyncIteration
        if self._has_first:
            self._has_first = False
            chunk = self._first
            self._first = None
            return chunk  # type: ignore[return-value]
        try:
            return await self._rest.__anext__()
        except BaseException:
            await self.aclose()
            raise

    async def aclose(self) -> None:
        if not self._closed:
            self._closed = True
            self._has_first = False
            self._first = None
            if hasattr(self._rest, "aclose"):
                await self._rest.aclose()


class _EmptyAsyncStream:
    """Empty async iterator with aclose() support."""

    def __aiter__(self) -> _EmptyAsyncStream:
        return self

    async def __anext__(self) -> dict:
        raise StopAsyncIteration

    async def aclose(self) -> None:
        return None


class EndpointSelector:
    """Try a list of endpoints in order, failing over on EndpointDown / probe interruption.

    Sticky: once an endpoint works, subsequent requests start there (so we don't re-probe a
    known-down primary every request). Each endpoint has its own model id, which replaces the
    request's model before forwarding.
    """

    def __init__(self, endpoint_list: list[dict], max_cold_retries: int = 3):
        if not endpoint_list:
            raise ValueError("EndpointSelector requires at least one endpoint")
        self._endpoints = [dict(e) for e in endpoint_list]
        self._idx = 0
        self._max_cold_retries = max_cold_retries

    def active(self) -> dict:
        return self._endpoints[self._idx]

    def stream_chat(self, chat_body: dict, token: str) -> Iterator[dict]:
        errors = []
        n = len(self._endpoints)
        for offset in range(n):
            idx = (self._idx + offset) % n
            ep = self._endpoints[idx]
            body = dict(chat_body)
            body["model"] = ep["model"]
            gen = stream_chat(body, token, ep["cluster"], ep["framework"],
                              max_cold_retries=self._max_cold_retries)
            try:
                first = next(gen)
            except (EndpointDown, StreamInterruptedError) as e:
                gen.close()
                errors.append(f"{ep['cluster']}/{ep['framework']}: {e}")
                continue
            except StopIteration:
                # endpoint responded 200 and finished cleanly with [DONE]
                gen.close()
                self._idx = idx
                return iter(())
            except BaseException:
                gen.close()
                raise
            # endpoint is alive — stick to it and stream everything
            self._idx = idx

            def _chunks(first_chunk=first, generator=gen):
                try:
                    yield first_chunk
                    yield from generator
                finally:
                    generator.close()

            return _chunks()
        raise UpstreamError("All ALCF endpoints unavailable:\n" + "\n".join(errors))

    async def astream_chat(self, chat_body: dict, token: str,
                           timeout_s: float = _DEFAULT_READ_TIMEOUT_S) -> AsyncIterator[dict]:
        # Preserve test compatibility when unit tests monkeypatch EndpointSelector.stream_chat.
        if type(self).stream_chat is not _ORIG_SELECTOR_STREAM_CHAT:
            sync_iter = self.stream_chat(chat_body, token)

            async def _bridged():
                for item in sync_iter:
                    yield item

            return _bridged()

        errors = []
        n = len(self._endpoints)
        for offset in range(n):
            idx = (self._idx + offset) % n
            ep = self._endpoints[idx]
            body = dict(chat_body)
            body["model"] = ep["model"]

            # If first-chunk probe suffers a transient pre-stream drop, retry once before failover.
            for probe_try in range(2):
                agen = astream_chat(body, token, ep["cluster"], ep["framework"],
                                    max_cold_retries=self._max_cold_retries, timeout_s=timeout_s)
                try:
                    first = await agen.__anext__()
                except EndpointDown as e:
                    await agen.aclose()
                    errors.append(f"{ep['cluster']}/{ep['framework']}: {e}")
                    break
                except StreamInterruptedError as e:
                    await agen.aclose()
                    if e.retryable and probe_try == 0:
                        await asyncio.sleep(0.25)
                        continue
                    errors.append(f"{ep['cluster']}/{ep['framework']}: {e}")
                    break
                except StopAsyncIteration:
                    await agen.aclose()
                    self._idx = idx
                    return _EmptyAsyncStream()
                except BaseException:
                    await agen.aclose()
                    raise

                self._idx = idx
                return _PrefixedAsyncStream(first, agen)

        raise UpstreamError("All ALCF endpoints unavailable:\n" + "\n".join(errors))


_ORIG_SELECTOR_STREAM_CHAT = EndpointSelector.stream_chat
