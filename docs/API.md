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

- `owned_by` is the endpoint that reported the model.
- `endpoints` mirrors the (single) owner in the current implementation.
- The configured `default_model` is injected if it is not already present (with
  `owned_by: "llmodem-default"`, `endpoints: []`).

---

## POST /v1/chat/completions

Chat completion. Routes to the highest-priority endpoint serving the requested
model, or falls back per policy.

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

The proxy never returns "model not found" if a non-empty model was requested;
instead it applies the configured policy and serves a fallback model from the
default endpoint. The model name in the response reflects the actual served
model. Distinguish routed-vs-fallback via the access log `note`.

---

## Header handling

Only these upstream request headers are forwarded to the backend:
`content-type`, `accept`, `authorization`, and any header starting with `x-`.
All other headers (e.g. custom non-`x-` headers) are dropped. If the endpoint
has an API key configured, `authorization` is **overwritten** with the
endpoint's key.
