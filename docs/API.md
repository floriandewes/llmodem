# llmodem — HTTP API Reference

This document covers the **proxy data plane**. The separate daemon
**management/control plane** (`/api/v1`, used by the TUI) is documented in
[DAEMON.md](DAEMON.md), and the browser-facing **web BFF** (`/ui/api`) is
documented in [WEBUI.md](WEBUI.md).

The proxy exposes a subset of the OpenAI HTTP API locally. Unless otherwise
noted the listener is `http://127.0.0.1:8000` (per shipped `config.json`) and
all paths are under `/v1`. There is **no authentication** on the local
listener, and no TLS.

This reference documents what the proxy itself implements — upstream response
shapes follow whatever backend ultimately serves the request.

---

## GET /health

Liveness probe for the proxy.

**Response** `200 application/json`
```json
{ "status": "ok", "uptime_s": 1234 }
```

---

## GET /v1/models

Lists the **union** of models discovered across all enabled endpoints.

**Response** `200 application/json`
```json
{
  "object": "list",
  "data": [
    { "id": "deepseek-v4-flash-0731", "object": "model",
      "owned_by": "spark-sgta", "endpoints": ["spark-sgta"] }
  ]
}
```

- `owned_by` lists every endpoint serving the model (comma-separated).
- `endpoints` accumulates **all** endpoints that report the model (no more
  last-writer-wins). A model id served by several hosts appears once, with each
  owner listed.
- The configured `default_model` is injected if it is not already present (with
  `owned_by: "llmodem-default"`, `endpoints: []`).
- When a `default_model` is configured, a synthetic alias model `"default"` is
  also listed. A client may request `"model": "default"` to reach the default
  model (see Fallback semantics).

---

## POST /v1/chat/completions

Chat completion. Routes to the best **online** endpoint serving the requested
model (lowest load: queue, then running, then priority order), with one
failover to another eligible online host if the first 5xxs or times out.

**Request** (OpenAI-format JSON, optionally `stream: true`)
```json
{
  "model": "deepseek-v4-flash-0731",
  "messages": [{"role": "user", "content": "hi"}],
  "stream": false
}
```

**Response** — mirrors the upstream backend:
- Non-stream: JSON completion body. `model` is rewritten to the served model.
- Stream: `text/event-stream` SSE chunks relayed from upstream.
- Fallback happened: the body carries the fallback model; the access log `note`
  records `fallback -> <model>` or `model '<x>' unavailable`.

**Errors**
- `404` when the requested model is not available and the configured
  `unavailable_model_policy` is `error` (`code: model_not_found`).
- `502` on a proxy/transport error (`proxy_error`).

---

## POST /v1/completions

Legacy completions, equivalent routing/behaviour to chat.

---

## POST /v1/embeddings

Embedding request, routed identically.

---

## POST /v1/moderations

Moderation request, routed identically.

---

## POST /v1/images/generations

Image generation, routed identically.

---

## POST /v1/audio/transcriptions  ·  POST /v1/audio/speech

Whisper speech-to-text / speech synthesis, routed as a first-class **audio**
service.

- `POST /v1/audio/transcriptions` is `multipart/form-data`. The `model` form
  field names the whisper checkpoint and is used for routing exactly like a
  JSON `model` field — so `model=whisper-1` reaches the endpoint serving
  `whisper-1`, not the default chat model. The uploaded audio is passed through
  verbatim; if routing falls back to a different audio model, the form's
  `model` field is rewritten to the model actually chosen.
- `POST /v1/audio/speech` is JSON and routes on its `model` field.
- Audio routing is capability-aware: an audio request never falls back onto a
  text (chat) model, and a text request never falls back onto an audio model,
  even if the user's model order would otherwise put it first. If the requested
  whisper model is unavailable and no audio-capable fallback exists, the
  request gets `404 model_not_found` rather than being replayed against a chat
  endpoint.
- Audio jobs are **serialised** (default 1 concurrent) so a single whisper
  worker is not overloaded, and the request-body cap is raised to 512 MB by
  default (Settings -> Audio) so large uploads are not rejected by aiohttp's
  1 MiB default. When the cap is exceeded the proxy returns `413`.

---

## Fallback semantics

Down endpoints never receive traffic. Before any "unavailable" handling, the
proxy routes to the best online endpoint serving the requested model and, if
that host 5xxs or times out, makes **one** failover attempt to the next
eligible online host. A model is considered **not available** when it is not
advertised on any enabled endpoint, when every host serving it is down, or
when all its online hosts failed at runtime. When that happens, behaviour is
configured in the TUI Settings popup (`s`) and stored as
`unavailable_model_policy` in `config.json`:

| value | behaviour |
|---|---|
| `fallback` | Serve the **default model** on an online endpoint; if it is not reachable, the next reachable model in the user's model order (MODELS window ordering) |
| `error` | HTTP **404**, `code: model_not_found` |

The same policy governs the `"default"` alias: requesting `"model":
"default"` resolves to the configured default model, and if that is not
reachable it falls back (or 404s) exactly as above.

A request with no `model` field always picks the default model, then the next
reachable model in order; it only errors when nothing is reachable.

Distinguish routed-vs-fallback via the access log `note` (e.g. `fallback ->
<model>`).

---

## Header handling

Only these upstream request headers are forwarded to the backend:
`content-type`, `accept`, `authorization`, and any header starting with `x-`.
All other headers (e.g. custom non-`x-` headers) are dropped. If the endpoint
has an API key configured, `authorization` is **overwritten** with the
endpoint's key.
