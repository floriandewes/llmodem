# Stream stalls on long prompt passes — findings and a proposed fix

Status: **implemented in llmodem 0.1.18.** The analysis below was written
2026-10-29 against llmodem 0.1.16 (the version running on gold) and repo HEAD
0.1.17. The numbered fix plan is now the shipped behaviour: configurable
upstream timeouts, same-endpoint replay on a byte-silent timeout, SSE liveness
frames and keepalives, tensorfold metric parsing, visible downgrade notices,
and a more tolerant health probe.

## Why this file exists

A client (Hermes Agent, provider `llmodem` → `http://10.10.1.11:8000/v1`, model
`DeepSeek-V4.1-Flash-1017`) started producing this notice repeatedly:

```
waiting on DeepSeek-V4.1-Flash-1017 — 60s waiting for the first stream chunk
(auto-reconnect: stream stale watchdog in 840s)
```

The question was whether the proxy is responsible. It is — not by misrouting, but by
turning a slow-but-healthy upstream into a silent model downgrade. This file records
what was measured, where in the code it happens, why it matters, and what the fix
would be. It is written down so the next person (or the next agent session) does not
have to re-derive it from the access log.

## What it contains

1. The observed failure, quantified from llmodem's own access log.
2. The exact code paths in this repo that produce it, with line references.
3. A reproduction of the upstream behaviour that triggers it (on the Spark head).
4. Why the current behaviour is wrong and what it costs.
5. A ranked, concrete fix plan — with the parts that are one-liners separated from the
   parts that need a design decision.

## What the proxy actually does today (measured)

Access log from the running instance (`gold`, management API `/api/v1/access`), last
400 records, 2026-10-28 15:22 → 2026-10-29 09:38:

| Observation | Count | Shape in the log |
| --- | --- | --- |
| Upstream silence for the full read timeout | 25 | `status 0`, `duration_ms ≈ 120200-120300`, note `stream error: Timeout on reading data from socket` |
| Requests answered by a different model | 29 | `served_model = unsloth/gemma-4-12b-it-GGUF:Q4_0`, note `fallback -> unsloth/gemma-4-12b-it-GGUF:Q4_0` |
| Timeout clustering | 23 on 2026-10-28 between 15:36 and 18:03, plus 2 on 2026-10-29 (09:09, 09:17) | — |

22 of the 29 gemma answers are directly preceded by a timeout record (27 of 29 fall within
150 s of one). The failing requests carried prompts of 342,641–411,473 characters
(≈ 85k–103k tokens); five records at 17:43–18:03 have an empty prompt field, which is
what `_prompt_preview` produces for messages whose `content` is not a plain string.

Latency of the successful DeepSeek streams in the same window: n=279, min 0.3 s,
p50 11.4 s, p90 35.2 s, max 140.6 s.

`status 0` with that note is aiohttp's `ServerTimeoutError` for `sock_read`, and the
code path that records it (`llmodem/proxy.py:594-602`) is only reached when **not a
single byte** arrived from the upstream — no headers, no role delta, nothing. So these
are not mid-stream drops; the upstream held the request for two minutes without
answering at all.

## Where it happens in this repo

`llmodem/proxy.py:161-162` — the shared upstream session:

```python
self._session = ClientSession(timeout=ClientTimeout(
    total=900, connect=10, sock_read=120))
```

`sock_read=120` aborts an attempt after 120 s without data. The client on the other
side is willing to wait 840 s (Hermes' stale watchdog for a local endpoint), so the
proxy gives up **seven times earlier than the client would**.

`llmodem/proxy.py:580-589` — `resp.prepare(request)` is deliberately deferred until
the first upstream chunk. That is the right call for failover integrity (nothing
committed ⇒ the request can be replayed elsewhere), but it also means the client sees
absolute silence while the upstream is quiet: no status line, no headers, no keepalive.
The client cannot tell "proxy stuck" from "model is prefilling", which is why it prints
a first-chunk warning at 60 s.

`llmodem/proxy.py:44, 472-504, 298-326` — failover and the unavailable-model policy:

- `_MAX_ATTEMPTS = 2`, but `decision.candidates` contains only the endpoints that serve
  the requested model. In this deployment exactly one endpoint serves DeepSeek, so a
  single attempt is made and there is no retry of the same endpoint.
- On failure the code calls `_apply_unavailable`, which walks `fallback_model_order()`
  (`llmodem/endpoints.py:833-844`): the configured default model first, then the user's
  model order. The configured order is `GLM-5.3-Flash-EXL3`, `unsloth/gemma-4-12b-it-GGUF:Q4_0`,
  `large-v3-turbo`; GLM has no online endpoint, so the chain lands on gemma-12B.
- The rewrite is silent: the client asked for DeepSeek and gets gemma chunks. The chunk
  bodies carry gemma's model id, but nothing in the response says "you were downgraded".

Two secondary defects found in the same investigation:

- `llmodem/metrics.py:46-55` matches only `vllm:*` metric names. The Spark head exposes
  `tensorfold:requests_running`, `tensorfold:requests_waiting`,
  `tensorfold:generation_tokens_total` and `tensorfold:kv_cache_usage_ratio`. The scrape
  succeeds (`ok: true`, `raw_count: 48`) but every field is `null`, so
  `_load_key` (`llmodem/proxy.py:279-291`) always returns `+inf` and the load-aware
  ordering in `_eligible_online` is inert. The proxy cannot avoid choosing a host that
  is already prefilling — which is exactly the state that triggers the 120 s wall — and
  the queue depth that would explain a stall is invisible in the UI.
- `llmodem/checker.py:48` probes with `httpx.Timeout(30.0)` (total). During a long
  prompt pass `/v1/models` can exceed that; two consecutive soft failures
  (`llmodem/checker.py:31`) mark the endpoint offline, after which DeepSeek is skipped
  entirely rather than merely slow.

`total=900` (`proxy.py:162`) also caps any single streamed response at 15 minutes,
which sits uncomfortably close to the client's 840 s patience for long reasoning turns.

## Reproduction of the upstream behaviour

Spark head `10.10.1.101:8888` runs:

```
tensorfold-native serve /hf/tensorfold-dsv41/... --backend cuda --host 0.0.0.0 \
  --port 8888 --name DeepSeek-V4.1-Flash-1017 --context 1048576 --parallel 4 \
  --max-tokens 32768 --temperature 1.0 --top-p 0.95 --top-k 20 --thinking
```

Its `/health` reports `max_batch_size: 4`; `/metrics` exposes `requests_running` and
`requests_waiting`. The recipe README documents ~1,950 tok/s prefill (TTFT 49 s for a
100K-token prompt, 198 s at 400K, ~280 s for a 479K-token prompt).

Test: one cold 300k-token prompt started, and 3 s later a trivial "say hi" request.

```
t=33s / 73s / 123s:  requests_running=1  requests_waiting=1  generation_tokens_running=0
cold prompt:         first byte 0.3s, finished after 225.6s
trivial request:     received NOTHING for the full 225s
```

So the engine answers an admitted request immediately (a role/preamble chunk at
0.01–0.3 s) but a request that is *queued* behind an in-flight prompt pass gets zero
bytes until that pass finishes. `PREFILL_INTERLEAVE_MS` (patch `0005`) protects streams
that are already admitted; it does not admit new ones mid-pass.

That is the whole mechanism: with `--parallel 4`, agent sessions holding 85k–103k-token
contexts, and cold prefills that take tens of seconds to minutes, a new request lands in
that queue, stays byte-silent past 120 s, and llmodem kills it and answers from gemma.

## Why this should be fixed

- **Correctness.** A queued request is not a failed request. The client asked for
  DeepSeek and silently receives gemma-12B; the answer is shorter, weaker and, for tool
  calling, less reliable — while the log line looks like an ordinary success.
- **Latency.** The current path costs the client 120 s of dead air *plus* the fallback
  model's own time (observed 8–91 s) before the first content chunk. Removing the early
  abort makes the same request complete in the time the model actually needs.
- **Diagnosability.** With `sock_read` below the client's patience, the proxy masks a
  slow upstream as a flaky one. Every 120 s abort is a false negative that hides the real
  signal (queueing / long prefill) — which the metrics mismatch above already hides once
  more.
- **Blast radius.** Any long-context workload against a slow local backend hits this:
  agent sessions, RAG answers with big retrieved contexts, batch jobs. It is not an edge
  case for this fleet, it is the normal case.

## How to fix it

Ordered by value per line changed. Items 1 and 2 are the ones that stop the reported
symptom; 3 and 4 make the behaviour honest; 5 is a judgement call.

1. **Make `sock_read` configurable and raise the default.** A stall timeout in the proxy
   must not be shorter than the patience of the clients it serves (840 s here). Suggested:
   `proxy.sock_read_s` in `config.json`, default 600, floor 120. This is the single change
   that removes the false aborts.
2. **Retry the same endpoint before changing the model.** On a read timeout where
   nothing has been sent, a queued request should be replayed to the same endpoint once
   (or twice) before `_apply_unavailable` runs. A silent hold is transient by nature; a
   different model is a permanent downgrade for that turn. Keep the existing rule that a
   4xx is terminal and that a 5xx may fail over.
3. **Announce liveness instead of staying silent.** After `prepare()`, emit one synthetic
   chunk with an empty delta (`{"delta":{"role":"assistant"},"finish_reason":null}`) and,
   optionally, `: keepalive` SSE comments every ~15 s while the upstream is quiet. This is
   what the upstream itself does for admitted requests, so it does not invent protocol
   behaviour. Because only empty deltas have been sent, the relay can still switch
   upstreams mid-stream if the first one never produces content — the failover guarantee
   is preserved at the SSE level even though the HTTP status is already committed.
4. **Teach the metrics scraper about `tensorfold:`.** Add `tensorfold:requests_running`,
   `tensorfold:requests_waiting`, `tensorfold:generation_tokens_total` and
   `tensorfold:kv_cache_usage_ratio` to the patterns in `llmodem/metrics.py:46-55`. That
   restores load-aware routing, makes the queue visible in the UI, and gives an operator
   the one number that explains a stall.
5. **Reconsider `total=900`.** With reasoning models and 840 s of client patience, a
   15-minute hard cap on a single stream is close enough to bite. Either raise it or make
   it configurable alongside item 1.
6. **Report the downgrade.** When `unavailable_model_policy` moves a request to another
   model, say so in the response the client can see (an SSE comment, or the access log
   note is not enough — the client never reads the log). Otherwise a wrong-model answer
   is indistinguishable from a correct one.

Operational mitigation that needs no code change: stagger session starts by a minute or
two (the recipe README's own recommendation), and keep cold contexts below ~130k tokens
where prefill stays well under any sane timeout.

Tests: `tests/test_proxy.py` already has fixtures for truncating and empty upstreams, so
items 1–3 can be covered there (assert that a silent-then-slow upstream is retried on the
same host, that the synthetic chunk precedes the first real one, and that `[DONE]` is
still always emitted). Item 4 belongs in `tests/test_checker.py`.

## Environment used for these measurements

- Proxy: `gold` 10.10.1.11:8000 (llmodem 0.1.16), config `~/llmodem-dev/config.json`,
  `default_model: DeepSeek-V4.1-Flash-1017`, `unavailable_model_policy: fallback`,
  endpoints `10.10.1.101:8888`, `llama.cpp@gold`, `10.10.1.11:8003`.
- Client: Hermes Agent, `custom_providers[llmodem]` → `http://10.10.1.11:8000/v1`.
- Upstream: Spark head `10.10.1.101:8888`, `tensorfold-native`, `--parallel 4`,
  `--context 1048576`.
