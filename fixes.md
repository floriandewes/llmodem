# Remaining fixes

Findings from the engineering review that are **not done yet**.
Already shipped: online-only routing, Settings (`s`) General tab
(`offline_policy` / `unknown_model_policy`), `/v1/{tail}` passthrough, access
log `served` column, SSE Content-Type taken from upstream.

This is still an experimental vLLM switcher. Items under **Later** are real,
but they are production-shaped and not the next work.

---

## Routing / proxy

- **Mid-flight failover.** If the chosen online endpoint 5xxs or times out,
  try the next online host that has the same model before applying
  `offline_policy`. One retry, same request body, is enough.
- **`r` does not probe.** `action_refresh` only reconciles checker tasks.
  Make `r` call `_check` immediately on every enabled endpoint.
- **Load is display-only.** Queue / GPU / running are scraped then ignored
  at pick time. Among *online* endpoints that have the model, prefer lowest
  `queue`, then lowest `running`.
- **`tokens/s` is a counter.** `vllm:iteration_tokens_total` is cumulative,
  not a rate, and the extractor can also match `vllm_num_preemptions_total`.
  Compute a delta over the check interval, or stop labelling it `t/s`.
- **`/v1/models` last-writer-wins.** Two hosts serving the same id show a
  single `owned_by`. Accumulate `endpoints: [...]` instead.
- **ChatModal binds `127.0.0.1`.** Use `proxy_host` when it is a real bind
  address; when it is `0.0.0.0`, keep `127.0.0.1`.
- **`fallback_policy` is dead.** Still loaded/saved (`highest` | `default`)
  but the router never reads it. Remove it, or stop writing it.

## Runtime

- New `aiohttp.ClientSession` per proxied request and new
  `httpx.AsyncClient` per checker probe. Reuse one of each for the process
  lifetime.
- `Registry.save()` is a non-atomic `write_text`. Write `*.tmp` then
  `os.replace`.
- `config.json` holds API keys in plaintext with no `chmod 600`.

## TUI

- **Priority reorder has no key.** `action_move_up` / `action_move_down`
  exist; nothing binds them. README still says you can move endpoints
  up/down. Add keys that do not fight ↑/↓ selection, e.g. `[` / `]`.
- Settings tabs exist but only **General** is filled. Optional later: Proxy
  (bind host/port) and Checker (interval, scrape on/off).

## Tests

- Three standalone scripts, not pytest. Shared `.test-config.json` and
  fixed ports (`10001–10003`, `18000`, `18001`) so they cannot run in
  parallel. Switch to pytest + ephemeral ports.
- Chat Pilot test treats any non-empty assistant string as success,
  including a 502 error body.
- No coverage for streaming relay, `r` actually probing, or load-based
  pick (once that exists).

## Docs / dead code

- README install path is `~/quantenland.ai/llmodem` (this tree is
  `llmodem-dev`) and Python 3.14, while `requires-python` is `>=3.11`.
- `LOG_PATH` is defined and unused.
- `_CONTENT_TYPES` in `proxy.py` and `NGINX_DEFAULT` in `checker.py` are
  unused.
- `ARCHITECTURE.md` / `MODULES.md` still describe the old silent-fallback
  router and unused `fallback_policy`.

## Later (not this app yet)

- Split TUI and proxy into two processes. Quitting the TUI currently kills
  the listener.
- Session affinity / prefix-cache stickiness.
- TLS on the local listener, listener auth, keyring for API keys.
- Capability-confirmed routing (do not trust vision/audio from a name regex).
- The proxy’s own Prometheus `/metrics`.
- XDG config dir. Keep `~/quantenland.ai/llmodem/config.json` +
  `LLMODEM_DIR` for now.
