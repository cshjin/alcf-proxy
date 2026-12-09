"""FastAPI app: translating routes for chat/responses/messages + models + health."""
from __future__ import annotations

import asyncio
import contextlib
import os
import secrets

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from . import __version__, endpoints
from . import router as router_mod
from . import sse, translate, upstream
from .formats import FORMATS


async def _iter_with_keepalive(agen, keepalive_s: float):
    """Yield items from an async iterator, emitting ('keepalive', None) on idle ticks."""
    pending: asyncio.Task | None = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(agen.__anext__())
            try:
                if keepalive_s > 0:
                    item = await asyncio.wait_for(asyncio.shield(pending), timeout=keepalive_s)
                else:
                    item = await pending
            except asyncio.TimeoutError:
                yield ("keepalive", None)
                continue
            except StopAsyncIteration:
                pending = None
                return
            pending = None
            yield ("item", item)
    finally:
        if pending is not None:
            if not pending.done():
                pending.cancel()
                try:
                    await pending
                except BaseException:
                    pass
            elif not pending.cancelled():
                # Retrieve any completed exception so asyncio does not log an unhandled task error.
                pending.exception()


class _ClientDisconnected(Exception):
    """Raised internally when the downstream client disconnects before a response starts."""


async def _wait_for_disconnect(request: Request) -> None:
    while True:
        msg = await request.receive()
        if msg.get("type") == "http.disconnect":
            return


async def _run_until_disconnect(request: Request, coro):
    """Run `coro`, cancelling it promptly if the HTTP client disconnects first."""
    if not hasattr(request, "receive"):
        return await coro
    work = asyncio.create_task(coro)
    disc = asyncio.create_task(_wait_for_disconnect(request))
    try:
        done, _ = await asyncio.wait({work, disc}, return_when=asyncio.FIRST_COMPLETED)
        if work in done:
            return work.result()
        work.cancel()
        try:
            await work
        except BaseException:
            pass
        raise _ClientDisconnected()
    finally:
        if not disc.done():
            disc.cancel()
            try:
                await disc
            except BaseException:
                pass
        if not work.done():
            work.cancel()
            try:
                await work
            except BaseException:
                pass


class _ManagedStreamingResponse(StreamingResponse):
    """StreamingResponse that guarantees async cleanup on disconnect, cancel, or early abort."""

    def __init__(self, content, cleanup, **kwargs):
        super().__init__(content, **kwargs)
        self._cleanup = cleanup

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            if hasattr(self.body_iterator, "aclose"):
                try:
                    await self.body_iterator.aclose()
                except BaseException:
                    pass
            await self._cleanup()


def build_app(cfg, token_manager) -> FastAPI:
    @contextlib.asynccontextmanager
    async def _lifespan(_app: FastAPI):
        try:
            yield
        finally:
            await upstream.aclose_async_client()

    app = FastAPI(lifespan=_lifespan)
    # Legacy/fallback chain from config (primary + built-in failover). Sticky across requests.
    fallback_selector = upstream.EndpointSelector(cfg.endpoints())
    # Unified model router: resolves the requested model to whichever cluster(s) serve it, so
    # clients never need per-cluster configuration. An explicit `endpoints:` config bypasses it.
    model_router = router_mod.ModelRouter(
        cluster_priority=cfg.cluster_priority,
        unknown_model_fallback=getattr(cfg, "unknown_model_fallback", None),
    )
    use_router = not cfg.has_explicit_endpoints()
    max_concurrency = int(getattr(cfg, "max_concurrency", 16) or 0)
    keepalive_s = float(getattr(cfg, "keepalive_interval_s", 15.0) or 0.0)
    raw_timeout = getattr(cfg, "request_timeout_s", 300.0)
    timeout_s = float(raw_timeout) if raw_timeout is not None and float(raw_timeout) > 0 else 300.0
    sem = asyncio.Semaphore(max_concurrency) if max_concurrency > 0 else None

    # Inbound auth: when ALCF_PROXY_API_KEY is set, every API request must present it
    # (/ and /health stay open for basic discovery and liveness probes).
    # This is what makes non-loopback binds safe — the proxy injects the user's real ALCF token
    # upstream, so without this check an exposed bind would let anyone spend that token.
    proxy_key = os.environ.get("ALCF_PROXY_API_KEY")
    if proxy_key:
        @app.middleware("http")
        async def _require_proxy_key(request: Request, call_next):
            if request.url.path not in ("/", "/health"):
                got = request.headers.get("authorization", "")
                if not secrets.compare_digest(got, f"Bearer {proxy_key}"):
                    return JSONResponse(
                        status_code=401,
                        content={"error": "invalid or missing proxy API key "
                                          "(Authorization: Bearer <ALCF_PROXY_API_KEY>)"})
            return await call_next(request)

    def _selector_for(chat_body: dict, token: str) -> upstream.EndpointSelector:
        """Unified routing by requested model; fall back to the configured chain when the
        catalog is unavailable (e.g. list-endpoints outage) or no model was given."""
        model = chat_body.get("model")
        if not (use_router and model):
            return fallback_selector
        try:
            return model_router.selector_for(model, token)
        except (router_mod.UnknownModelError, endpoints.GatewayAuthError):
            raise
        except Exception:  # noqa: BLE001 - catalog fetch failure: keep serving via the chain
            return fallback_selector

    def _make_route(path: str, spec):
        async def route(request: Request):
            try:
                body = await request.json()
            except Exception:  # noqa: BLE001
                return JSONResponse(status_code=400, content={"error": "invalid JSON body"})
            is_stream = bool(body.get("stream", False))
            chat_body = spec.sanitize(translate.to_chat_request(spec.name, body))

            if sem is not None:
                try:
                    await _run_until_disconnect(request, sem.acquire())
                except _ClientDisconnected:
                    return JSONResponse(status_code=499, content={"error": "client disconnected"})
            released = False

            def _release():
                nonlocal released
                if sem is not None and not released:
                    released = True
                    sem.release()

            async def _open_upstream():
                token = await run_in_threadpool(token_manager.get_valid_token)
                selector = await run_in_threadpool(_selector_for, chat_body, token)
                return await selector.astream_chat(chat_body, token, timeout_s=timeout_s)

            try:
                chunks_gen = await _run_until_disconnect(request, _open_upstream())
            except _ClientDisconnected:
                _release()
                return JSONResponse(status_code=499, content={"error": "client disconnected"})
            except router_mod.UnknownModelError as e:
                _release()
                return JSONResponse(status_code=400, content={"error": str(e)})
            except endpoints.GatewayAuthError as e:
                _release()
                return JSONResponse(status_code=502, content={"error": str(e)})
            except upstream.UpstreamError as e:
                _release()
                return JSONResponse(status_code=502, content={"error": str(e)})
            except BaseException:
                _release()
                raise

            closed = False

            async def _cleanup():
                nonlocal closed
                try:
                    if not closed:
                        closed = True
                        if hasattr(chunks_gen, "aclose"):
                            await chunks_gen.aclose()
                finally:
                    _release()

            if not is_stream:
                async def _collect():
                    return [c async for c in chunks_gen]

                try:
                    all_chunks = await _run_until_disconnect(request, _collect())
                    res = translate.response_to_frontend(spec.name, all_chunks)
                    return JSONResponse(content=res)
                except _ClientDisconnected:
                    return JSONResponse(status_code=499, content={"error": "client disconnected"})
                except upstream.UpstreamError as e:
                    return JSONResponse(status_code=502, content={"error": str(e)})
                finally:
                    await _cleanup()

            async def gen():
                try:
                    tr = translate.StreamTranslator(spec.name)
                    async with contextlib.aclosing(
                        _iter_with_keepalive(chunks_gen, keepalive_s)
                    ) as it:
                        async for kind, item in it:
                            if kind == "keepalive":
                                yield sse.sse_keepalive()
                            else:
                                for payload in tr.feed(item):
                                    yield sse.sse_frame(payload, frontend=spec.name)
                    for payload in tr.finish():
                        yield sse.sse_frame(payload, frontend=spec.name)
                    done = sse.sse_done(frontend=spec.name)
                    if done:
                        yield done
                except upstream.UpstreamError as e:
                    # Mid-stream interruption: surface error and do NOT emit [DONE] so clients
                    # never mistake a truncated stream for a finished completion.
                    yield sse.sse_error(str(e), frontend=spec.name)
                finally:
                    await _cleanup()

            return _ManagedStreamingResponse(
                gen(), cleanup=_cleanup, media_type="text/event-stream"
            )
        return route

    for path, spec in FORMATS.items():
        app.add_api_route(path, _make_route(path, spec), methods=["POST"])

    @app.get("/v1/models")
    async def models():
        try:
            if use_router:
                def _pool():
                    return model_router.models(token_manager.get_valid_token())
                data = await run_in_threadpool(_pool)
            else:
                # Explicit endpoints pin the chain regardless of the requested model — advertise
                # exactly what the chain serves, not the whole catalog.
                data, seen = [], set()
                for e in cfg.endpoints():
                    if e["model"] not in seen:
                        seen.add(e["model"])
                        data.append({"id": e["model"], "object": "model",
                                     "owned_by": f"{e['cluster']}/{e['framework']}"})
            return {"object": "list", "data": data}
        except Exception as e:  # noqa: BLE001
            return JSONResponse(status_code=502, content={"error": str(e)})

    @app.api_route("/", methods=["GET", "POST"])
    def root():
        return {
            "name": "ALCF-Proxy",
            "version": __version__,
            "message": (
                "Welcome to ALCF-Proxy, a gateway proxy to ALCF inference services "
                "(https://docs.alcf.anl.gov/services/inference-endpoints). "
                "Detailed doc of alcf-proxy: https://alcf-proxy.readthedocs.io/en/latest/."
            ),
            "alcf_docs": "https://docs.alcf.anl.gov/services/inference-endpoints",
            "docs": "https://alcf-proxy.readthedocs.io/en/latest/",
            "endpoints": ["/health", "/v1/models", *FORMATS.keys()],
        }

    @app.get("/health")
    def health():
        hrs = token_manager.hours_left()
        status = "ok"
        if hrs is not None and hrs < 0.1:
            status = "degraded"
        active = fallback_selector.active()
        return {
            "status": status,
            "upstream": "unknown",
            "token_hours_left": hrs,
            "routing": "explicit" if cfg.has_explicit_endpoints() else "unified",
            "cluster": active["cluster"],
            "framework": active["framework"],
            "active_endpoint": active,
            "endpoints": cfg.endpoints(),
            "max_concurrency": max_concurrency,
        }

    return app
