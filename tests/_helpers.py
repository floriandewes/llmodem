"""Shared headless-test helpers: ephemeral serving + mock OpenAI upstreams.

All ports here are ephemeral (aiohttp `port=0` allocates a free one, then we
read the real port back), so tests never clash and can run in parallel.
"""
from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Optional

from aiohttp import web


def free_port() -> int:
    """Allocate a currently-free TCP port on loopback."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@asynccontextmanager
async def serve(app: web.Application):
    """Serve an aiohttp app on an ephemeral loopback port.

    Yields (base_url_without_path, runner). The runner's `cleanup()` tears the
    server down; `base_url` points at `/` (append `/v1` yourself).
    """
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}", runner
    finally:
        await runner.cleanup()


def make_upstream(
    model_ids: list[str],
    *,
    id_tag: str = "srv",
    error_status: Optional[int] = None,
    stream: bool = False,
    models_status: int = 200,
    metrics_text: "str | Callable[[web.Request], str]" = "",
    chat_calls: Optional[dict] = None,
    chat_status: int = 200,
    transcribe: bool = False,
    transcribe_delay: float = 0.0,
) -> tuple[web.Application, dict]:
    """Build a mock OpenAI-compatible upstream (aiohttp app).

    `error_status` (when set) makes every chat request return that HTTP status
    with an OpenAI-shaped error body — use 5xx values to test failover and a
    4xx value to test that non-5xx responses are relayed, not retried.
    `transcribe=True` additionally mounts `/v1/audio/transcriptions`, which
    reads the multipart `model` field and replies with a tagged transcript
    (`register["last_form"]["model"]` holds the model it saw).
    Returns (app, call_register) whose "n" key counts chat requests received.
    """
    if chat_calls is None:
        chat_calls = {"n": 0}
    register = chat_calls
    # A real whisper/OpenAI endpoint accepts large uploads; give the mock the
    # same headroom so tests exercise the proxy's cap, not the mock's.
    app = web.Application(client_max_size=64 * 1024 * 1024)

    async def models_handler(req: web.Request) -> web.Response:
        data = [{"id": m, "object": "model"} for m in model_ids]
        return web.json_response({"object": "list", "data": data}, status=models_status)

    async def chat_handler(req: web.Request) -> web.StreamResponse:
        register["n"] += 1
        if error_status is not None:
            return web.json_response(
                {"error": {"message": "upstream exploded", "type": "server_error",
                           "code": "internal_error"}},
                status=error_status)
        body = await req.json()
        register["last_body"] = body
        reply = f"reply-{id_tag}-{body.get('model')}"
        if stream:
            resp = web.StreamResponse(headers={"content-type": "text/event-stream"})
            await resp.prepare(req)
            for i in range(2):
                chunk = {"id": "x", "object": "chat.completion.chunk",
                         "model": body.get("model"),
                         "choices": [{"index": 0, "delta": {"content": f"{reply}-c{i}"},
                                      "finish_reason": None}]}
                await resp.write(f"data: {json.dumps(chunk)}\n\n".encode())
            await resp.write(b"data: [DONE]\n\n")
            await resp.write_eof()
            return resp
        return web.json_response({
            "id": "mock", "object": "chat.completion", "model": body["model"],
            "choices": [{"index": 0,
                         "message": {"role": "assistant", "content": reply},
                         "finish_reason": "stop"}],
        }, status=chat_status)

    async def metrics_handler(req: web.Request) -> web.Response:
        text = str(metrics_text(req)) if callable(metrics_text) else metrics_text
        return web.Response(text=text, content_type="text/plain")

    async def transcribe_handler(req: web.Request) -> web.Response:
        register["n"] += 1
        register["active"] = register.get("active", 0) + 1
        register["max_active"] = max(register.get("max_active", 0),
                                     register["active"])
        try:
            if transcribe_delay:
                await asyncio.sleep(transcribe_delay)
            data = await req.post()
            register["last_form"] = {k: data.get(k) for k in data}
            model = data.get("model")
            return web.json_response({"text": f"transcript-{id_tag}-{model}"})
        finally:
            register["active"] -= 1

    app.router.add_get("/v1/models", models_handler)
    app.router.add_post("/v1/chat/completions", chat_handler)
    app.router.add_get("/metrics", metrics_handler)
    if transcribe:
        app.router.add_post("/v1/audio/transcriptions", transcribe_handler)
    return app, register
