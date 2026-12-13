# otel-agent-proxy

A small forward proxy that gives any OpenAI-compatible agent request-level telemetry without touching
the agent: one OpenTelemetry span per model call, plus two counters, exported over OTLP to Grafana Cloud
or any OTLP backend.

You point the agent's `base_url` at the proxy. Requests are forwarded unchanged (streaming included),
tracing runs beside them, and any tracing or export error is swallowed, so telemetry never breaks a
model call.

## What you get

One span per call, named `chat.completions`:

| attribute | meaning |
|---|---|
| `gen_ai.system` | provider label |
| `gen_ai.request.model` | model id from the request body |
| `gen_ai.operation.name` | `chat` |
| `gen_ai.usage.input_tokens` / `.output_tokens` / `.total_tokens` | from the response `usage` block |
| `gen_ai.server.time_to_first_token` | seconds until the first byte of the response |
| `gen_ai.server.time_to_first_token_ms` | the same in integer milliseconds |
| `gen_ai.usage.cost_usd` | estimated list price, from `prices.json` |
| `http.response.status_code`, `http.route` | outcome and route |

Two OTLP counters, which is what alerting runs on:

- `gen_ai.model.calls` with `gen_ai.request.model` and `outcome=ok|error` becomes `gen_ai_model_calls_total`
- `gen_ai.cost.usd` becomes `gen_ai_cost_usd_total`

Every span is also appended to `spans.jsonl` locally, so the data is readable without any backend.

## Quickstart

1. Credentials. Either export them in the environment of the proxy process, or write an env file that the
   proxy reads at `~/.config/otel-agent-proxy/otel.env` (move it with `OTEL_ENV_FILE`):

   ```
   OTEL_EXPORTER_OTLP_ENDPOINT=https://otlp-gateway-<region>.grafana.net/otlp
   OTEL_EXPORTER_OTLP_HEADERS=Authorization=Basic <base64(instanceId:token)>
   ```

2. Start it. `./start.sh` kills a previous copy, waits for the port, starts one process and proves it
   bound. `./stop.sh` stops it.

3. Point the agent at `localhost:8110` with an `http` scheme prefix. Do not append `/v1`: the upstream
   base already ends in `/v1` and the proxy drops a doubled one, but the bare host is the tested shape.

4. Prove the path: `python3 smoke.py` sends one request with a deliberately invalid key and prints the
   upstream status, which confirms forwarding without spending tokens.

`GET /healthz` answers `{"ok":true}`. GET requests are forwarded untraced, because model listing and
capability probes are not model calls and a proxy that 404s them looks like a broken provider.

## Running it as a dependency of the agent

Once `base_url` points here, a dead proxy means a dead agent. Two cheap guards:

- start it on boot (`@reboot` entry that runs `start.sh`);
- run `watchdog.py` from cron every 5 minutes: it probes `/healthz` and restarts the proxy when the
  answer is not 200. Verified by killing the process and watching the next model call land a span.

## Dashboard and alert

`dashboard.json` and `alert-rule.json` are API payloads for an existing Grafana stack:

- push the dashboard with `POST /api/dashboards/db`, body
  `{"dashboard": <dashboard.json>, "folderUid": "<folder>", "overwrite": true}`;
- push the rule with `POST /api/v1/provisioning/alert-rules` after setting `folderUID`.

Both need a Grafana service-account token with the Editor role, which covers dashboards, folders, alert
rules and the provisioning API. Set the datasource uid to your own traces datasource, usually
`grafanacloud-traces` while its display name is `grafanacloud-<stack>-traces`; the name in
`datasourceUid` pushes fine and renders nothing.

Two limits worth knowing, both found by querying the pushed dashboard rather than trusting a 200 on the
push:

- **Alert on the counters, not on TraceQL.** A TraceQL metrics frame reaches the alerting expression
  engine as a long series and the rule fails with `input data must be a wide series but got type long`.
  An error-only rule built on traces therefore reports `health=ok` while it has no failures and errors
  out instead of firing when it finally has some.
- **`quantile_over_time` only returns series for `duration`**, not for a span attribute, so the latency
  panel is p95 on call duration and time to first token is an average.

## Cost

`prices.json` maps a model id to per-million list prices. The number is an estimate at list price, not an
invoice, and an unknown model emits no cost attribute rather than a guessed one. The file is reloaded when
it changes, so no restart is needed.

## Files

| file | role |
|---|---|
| `proxy.py` | the whole proxy, standard library only |
| `start.sh` / `stop.sh` | background lifecycle on the port, with a pidfile |
| `watchdog.py` | probe `/healthz`, restart on failure, meant for cron every 5 minutes |
| `smoke.py` | one request through the proxy with a bad key |
| `dashboard.json` | Grafana dashboard payload |
| `alert-rule.json` | Grafana alert rule payload, PromQL on the counters |
| `prices.json` | per-million list prices per model |

## Configuration

| variable | default | meaning |
|---|---|---|
| `PORT` | `8110` | listen port on loopback |
| `UPSTREAM` | the provider base, without a trailing path | provider being proxied |
| `SERVICE_NAME` | `hermes-agent` | `service.name` on the resource |
| `OTEL_ENV_FILE` | `~/.config/otel-agent-proxy/otel.env` | env file holding the OTLP endpoint and header |
| `PRICES` | `./prices.json` | price map for cost estimates |
| `LOCAL_LOG` | `./spans.jsonl` | local span log |

## Limitations

- Only the chat family is traced (`/chat/completions`, `/completions`, `/embeddings`, `/responses`); tool
  calls inside the agent are invisible here.
- A streamed response whose upstream omits `usage` records no token counts.
- Counters are cumulative since process start, so they reset on restart; PromQL `rate` and `increase`
  handle the reset.
- One process, one port: a single-agent tool, not a shared gateway.

## License

MIT, see `LICENSE`.
