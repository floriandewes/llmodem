# Web UI

This is the usual way to run llmodem. The [terminal](terminal.md) controls the same service if you would rather stay in a shell.

Start the service, then open [http://127.0.0.1:8080/](http://127.0.0.1:8080/):

```bash
.venv/bin/llmodem start
```

If a web token is required, the first screen asks for it. That token is only for the browser. It is separate from any token your tools send to the proxy.

## Pages

- **Overview** — the proxy address, with a button to copy it, plus how many endpoints are up, how many models were found, and the latest requests.
- **Endpoints** — the servers llmodem can route to, showing `Up`, `Down`, `Disabled`, or `Checking`.
- **Models** — discovered models with their service, state (`Active`, `Parked`, `Offline`, `Disabled`), endpoints, default flag, and actions.
- **Access** — requests the proxy has handled (newest first; active requests appear immediately). Open a row to read the prompt, the reply, latency, token counts, and how it was routed.
- **Logs** — the service log as it arrives. Clearing the view only clears the page.
- **Chat** — a short chat that goes through the proxy, so it is routed and recorded like any other client. Pick the model in the header.
- **Settings** — missing-model behaviour, the proxy token, upload limits, upstream timeouts, and the web token.

Closing the tab leaves the proxy running.

## Endpoints

**Add endpoint.** A host and port is enough, for example `192.168.1.10:8000`, or enter a port range like `10.10.1.101:8888-8899` to create one endpoint per port. llmodem turns each address into an OpenAI base URL. Leaving **Name** blank lets llmodem auto-probe the endpoint name from the model name whenever it serves only one model (displaying `—` otherwise; the host and port stay visible in **Address**). Enter a custom name if you want to override auto-naming.

An API key is optional. When set, that backend receives it instead of the key your client sent.

A **Park token** is optional. When set, it is sent as `Authorization: Bearer` instead of `TF_PARK_TOKEN`: on `POST /admin/park` when you park, and on `GET /admin/resident` while llmodem polls whether that model is parked.

**Service** stays on **Auto** unless the server is unusual. Set it to **Audio** for a speech-to-text checkpoint whose name does not look like Whisper. Chat stays on chat models. Transcriptions stay on audio models.

**Up** and **Down** set priority. When two backends are equally busy, the one higher in the list is used.

**Disable** keeps the endpoint in the list and sends it no traffic. **Probe now** checks every enabled endpoint immediately. Otherwise they are checked in the background.

A server needs to expose `/v1/models`. That is how llmodem discovers models and marks the host online. A single slow probe, for example while a Whisper worker is busy, does not take the host down straight away.

## Models

Models appear here once an endpoint is online (and remain listed in gray as `Offline` when their endpoints go down, or `Disabled` when turned off). Columns are `Model`, `Service` (`chat`, `chat (vision)`, `audio`, `embedding`, or `image`), `Context` (context limit reported by the backend's `/v1/models` or llama.cpp `/props`), `State` (`Active`, `Parked`, `Parked (k/n)`, `Offline`, or `Disabled`), `Endpoints`, `Default`, and `Actions`. Upstream `/v1/models` metadata (`max_model_len`, `context_length`, `meta`, etc.) is also forwarded by the proxy on `GET /v1/models`.

**Park** sheds a TensorFold model's ranks (`POST /admin/park`) while keeping it listed so the next request can reload it. Parked and active states come from polling `GET /admin/resident` (falling back to `tensorfold:parked` / `tensorfold:resident_mask` in `/v1/metrics` on 401/404) on each park endpoint (Spark ports `8888`–`8891`, or any endpoint with a park token). The poll uses `LLMODEM_PARK_CHECK_INTERVAL` (3 seconds by default) and also refreshes immediately when a Spark request wakes or finishes. llmodem does not call `GET /admin/park`.

**Set default** chooses the model clients get when they ask for `default`, and the only model used when fallback is on. **Clear default** leaves no default: a request is then served only by the model the client asked for.

**Up** and **Down** change the order of the list.

## Settings

**Routing.** Used when no online endpoint serves the requested model.

- **Return 404** — the client gets `model_not_found`.
- **Fall back** — serve the default model. If none is set, or the default cannot serve the request, nothing else is substituted.

**Proxy security.** Off, anything that can reach port 8000 can call `/v1`. On, clients send the token as `Authorization: Bearer <token>` or `X-Api-Key`. `/health` stays open either way. Turning the switch off keeps the saved token.

**Audio.** Transcription uploads need a high size limit. It is on by default, at 512 MB. Concurrent audio jobs default to 1, so extra Whisper jobs wait instead of stacking on one worker. Saving applies immediately.

**Upstream timeouts.** The read timeout defaults to 600 s and the whole-request cap to 1800 s; neither can be set below 120 s. A request queued behind a long cold prefill can be silent for minutes, so keep the read timeout above the patience of the clients you serve. While the upstream is quiet, llmodem sends SSE keepalive comments and a synthetic empty role chunk so the client can tell that the proxy is alive. A silent timeout is retried once on the same endpoint before any model fallback is considered.

**Web UI.** Require a token before the browser can sign in. Turn on the secure cookie when the UI is served over HTTPS. Changing the web token signs every browser out.

## Reaching it from another machine

On a normal install the UI listens only on this computer. If you open it to a network, set a web token first. For HTTPS, put it behind a reverse proxy and enable the secure cookie. See [Docker](docker.md) for the container case.
