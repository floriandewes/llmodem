# llmodem — HTTP API Reference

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
- `503` when no endpoint can be selected (`routing_error` / `no_endpoint`).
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

Audio transcription / speech synthesis. Supported in routing (form/multipart
bodies are passed through without JSON rewriting).

---

## Fallback semantics

Down endpoints never receive traffic. Before `offline_policy` is ever applied,
the proxy routes to the best online endpoint serving the model and, if that
host 5xxs or times out, makes **one** failover attempt to the next eligible
online host. Only when *no* online host is left (or every attempt failed) does
the configured policy below decide. What happens instead is configured in
the TUI Settings popup (`s`) and stored as `offline_policy` /
`unknown_model_policy` in `config.json`.

**Requested model exists, but every host that has it is down** (`offline_policy`):

- `error` (default) — HTTP **503**, `code: endpoint_down`
- `message` — chat/completions: HTTP 200 synthetic assistant text. Other
  actions: same 503 (an embedding cannot carry a notice)
- `fallback` — rewrite onto the default model on an *online* endpoint

**Requested model is not advertised on any enabled endpoint**
(`unknown_model_policy`):

- `fallback` — silent rewrite onto the default model
- `fallback_notice` (default for new configs) — rewrite onto the default
  model and insert a leading `system` message starting `[llmodem] …`
- `error` — HTTP **404**, `code: model_not_found`

A request with no `model` field always picks the default online model.

Distinguish routed-vs-fallback via the access log `note` (and, for
`fallback_notice`, via the injected system message).

---

## Header handling

Only these upstream request headers are forwarded to the backend:
`content-type`, `accept`, `authorization`, and any header starting with `x-`.
All other headers (e.g. custom non-`x-` headers) are dropped. If the endpoint
has an API key configured, `authorization` is **overwritten** with the
endpoint's key.
