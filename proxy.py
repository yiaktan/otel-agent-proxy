#!/usr/bin/env python3
"""OTLP proxy in front of an OpenAI-compatible endpoint.

Every chat completion becomes one span: model, token usage, latency, time to first byte.
Exports to Grafana Cloud over OTLP/HTTP. Fails open: any error in tracing or exporting is
swallowed and the upstream response is returned unchanged.
"""
import http.client, json, os, random, ssl, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

UPSTREAM = os.environ.get("UPSTREAM", "https://opencode.ai/zen/go/v1")
ENVFILE = os.environ.get("OTEL_ENV_FILE", os.path.expanduser("~/.config/otel-agent-proxy/otel.env"))
PORT = int(os.environ.get("PORT", "8110"))
SERVICE = os.environ.get("SERVICE_NAME", "hermes-agent")
TRACED_PATHS = ("/chat/completions", "/completions", "/embeddings", "/responses")
HERE = os.path.dirname(os.path.abspath(__file__))
LOCAL_LOG = os.environ.get("LOCAL_LOG", os.path.join(HERE, "spans.jsonl"))
PRICES = os.environ.get("PRICES", os.path.join(HERE, "prices.json"))
_PRICE_CACHE = {"mtime": None, "map": {}}


def _cost(model, tin, tout):
    """Estimated USD for one call, from prices.json (per-million list prices).

    The provider bills a subscription, not per call, so this is list-price cost, not an invoice
    figure. Unknown model: no attribute rather than a made-up number.
    """
    try:
        mtime = os.stat(PRICES).st_mtime
        if mtime != _PRICE_CACHE["mtime"]:
            _PRICE_CACHE["map"] = json.load(open(PRICES))
            _PRICE_CACHE["mtime"] = mtime
    except (OSError, ValueError):
        return None
    p = _PRICE_CACHE["map"].get(model or "")
    if not p or tin is None:
        return None
    return round(tin / 1e6 * p.get("in_per_mtok", 0) + (tout or 0) / 1e6 * p.get("out_per_mtok", 0), 8)


def _creds():
    """OTLP endpoint and auth header: process environment first, then an env file.

    The file path comes from OTEL_ENV_FILE, else the conventional location. Wiring this through the
    process environment keeps the proxy usable from any project without editing code.
    """
    ep = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    hdr = os.environ.get("OTEL_EXPORTER_OTLP_HEADERS")
    if ep:
        return ep, hdr
    try:
        for line in open(ENVFILE):
            line = line.strip()
            if line.startswith("OTEL_EXPORTER_OTLP_ENDPOINT="):
                ep = line.split("=", 1)[1].strip().strip('"')
            elif line.startswith("OTEL_EXPORTER_OTLP_HEADERS="):
                hdr = line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return ep, hdr


def _rid(n):
    return "".join(random.choice("0123456789abcdef") for _ in range(n))


def _attr(k, v):
    if isinstance(v, bool):
        return {"key": k, "value": {"boolValue": v}}
    if isinstance(v, int):
        return {"key": k, "value": {"intValue": str(v)}}
    if isinstance(v, float):
        return {"key": k, "value": {"doubleValue": v}}
    return {"key": k, "value": {"stringValue": str(v)}}


def log(msg):
    print(f"[otel-proxy] {msg}", flush=True)


def _export(span):
    ep, hdr = _creds()
    try:
        with open(LOCAL_LOG, "a") as fh:
            fh.write(json.dumps(span) + "\n")
    except OSError:
        pass
    if not ep:
        log("no OTLP endpoint configured, span kept locally only")
        return
    names = {a["key"]: list(a["value"].values())[0] for a in span["attributes"]}
    body = json.dumps({"resourceSpans": [{
        "resource": {"attributes": [_attr("service.name", SERVICE)]},
        "scopeSpans": [{"scope": {"name": "hermes.otel.proxy"}, "spans": [span]}]}]}).encode()
    req = urllib.request.Request(ep.rstrip("/") + "/v1/traces", data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "hermes-otel-proxy/1.0")
    if hdr:
        k, _, v = hdr.partition("=")
        req.add_header(k.strip(), v.strip())
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            log(f"export ok {r.status} model={names.get('gen_ai.request.model')} "
                f"in={names.get('gen_ai.usage.input_tokens')} out={names.get('gen_ai.usage.output_tokens')}")
    except Exception as e:
        log(f"export failed: {e}")


def _export_metric(metrics):
    ep, hdr = _creds()
    if not ep:
        return
    body = json.dumps({"resourceMetrics": [{
        "resource": {"attributes": [_attr("service.name", SERVICE)]},
        "scopeMetrics": [{"scope": {"name": "hermes.otel.proxy"}, "metrics": metrics}]}]}).encode()
    req = urllib.request.Request(ep.rstrip("/") + "/v1/metrics", data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "hermes-otel-proxy/1.0")
    if hdr:
        k, _, v = hdr.partition("=")
        req.add_header(k.strip(), v.strip())
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            log(f"metrics export ok {r.status}")
    except Exception as e:
        log(f"metrics export failed: {e}")


CALLS = {}
COST = {}


def emit_metric(model, status, cost=None):
    """Cumulative counters per model: calls by outcome, and estimated USD cost.

    Alerting needs this: a TraceQL metrics frame reaches the alerting expression engine as a long
    series and the rule fails with 'input data must be a wide series', so an error-only alert built
    on traces never fires. PromQL on these counters does, and the cost counter keeps the money panel
    on the same substrate as the alert.
    """
    m = model or "unknown"
    key = (m, "error" if status >= 400 else "ok")
    CALLS[key] = CALLS.get(key, 0) + 1
    if cost:
        COST[m] = COST.get(m, 0.0) + cost
    now = str(time.time_ns())
    metrics = [{"name": "gen_ai.model.calls", "sum": {
        "aggregationTemporality": 2, "isMonotonic": True,
        "dataPoints": [{"asInt": str(v), "timeUnixNano": now,
                        "attributes": [_attr("gen_ai.request.model", mm), _attr("outcome", o)]}
                       for (mm, o), v in CALLS.items()]}}]
    if COST:
        metrics.append({"name": "gen_ai.cost.usd", "sum": {
            "aggregationTemporality": 2, "isMonotonic": True,
            "dataPoints": [{"asDouble": round(v, 8), "timeUnixNano": now,
                            "attributes": [_attr("gen_ai.request.model", mm)]}
                           for mm, v in COST.items()]}})
    threading.Thread(target=_export_metric, args=(metrics,), daemon=True).start()


def emit(model, tin, tout, t0, t_first, status, path):
    now = time.time_ns()
    attrs = [
        _attr("gen_ai.system", "opencode-go"),
        _attr("gen_ai.request.model", model or "unknown"),
        _attr("gen_ai.operation.name", "chat"),
        _attr("http.response.status_code", status),
        _attr("http.route", path),
    ]
    if tin is not None:
        attrs.append(_attr("gen_ai.usage.input_tokens", int(tin)))
    if tout is not None:
        attrs.append(_attr("gen_ai.usage.output_tokens", int(tout)))
        if tin is not None:
            attrs.append(_attr("gen_ai.usage.total_tokens", int(tin) + int(tout)))
    c = _cost(model, tin, tout)
    if c is not None:
        attrs.append(_attr("gen_ai.usage.cost_usd", c))
    if t_first:
        attrs.append(_attr("gen_ai.server.time_to_first_token", round(t_first - t0, 3)))
        # Tempo's quantile_over_time returns no series for a double attribute in this stack, so the
        # p95 panel needs an integer. Milliseconds mirrored here keep the same measurement, lossless
        # to the millisecond.
        attrs.append(_attr("gen_ai.server.time_to_first_token_ms", max(0, int(round((t_first - t0) * 1000)))))
    span = {
        "traceId": _rid(32), "spanId": _rid(16), "name": "chat.completions", "kind": 3,
        "startTimeUnixNano": str(int(t0 * 1e9)), "endTimeUnixNano": str(now),
        "attributes": attrs,
        "status": {"code": 1 if status < 400 else 2},
    }
    threading.Thread(target=_export, args=(span,), daemon=True).start()


def _join_path(base, path):
    """Upstream base path plus the client path, without doubling a trailing /v1.

    A client pointed at http://127.0.0.1:8110/v1 sends /v1/chat/completions; the upstream base
    already ends in /v1, so the two must not stack. That double /v1 is exactly what returned 404
    to the desktop app on 2026-12-11.
    """
    base = base.rstrip("/")
    if base.endswith("/v1") and path.startswith("/v1/"):
        path = path[3:]
    return base + path


def _norm_path(path):
    """Client path without query or a leading /v1, so '/v1/chat/completions' traces like
    '/chat/completions'. Tracing keyed on the raw path is why a /v1 base_url produced no spans."""
    p = path.split("?")[0]
    return p[3:] if p.startswith("/v1/") else p


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._forward(body, trace=True)

    def _forward(self, body, trace):
        payload = {}
        try:
            payload = json.loads(body or b"{}")
        except Exception:
            payload = {}
        # the provider's other endpoints (/api/show probes, model lists) are forwarded but
        # never traced: a 404 probe is not a model call and would log model=unknown forever
        trace = trace and _norm_path(self.path) in TRACED_PATHS
        model = payload.get("model")
        stream = bool(payload.get("stream"))
        t0 = time.time()
        u = urlsplit(UPSTREAM)
        if u.scheme == "http":
            conn = http.client.HTTPConnection(u.netloc, timeout=600)
        else:
            conn = http.client.HTTPSConnection(u.netloc, timeout=600, context=ssl.create_default_context())
        fwd = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "content-length")}
        target = _join_path(u.path, self.path)
        try:
            conn.request("POST", target, body=body, headers=fwd)
            resp = conn.getresponse()
            status = resp.status
            self.send_response(status)
            for k, v in resp.getheaders():
                if k.lower() not in ("transfer-encoding", "connection", "content-length"):
                    self.send_header(k, v)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            t_first = None
            buf = b""
            while True:
                chunk = resp.read(1024)
                if not chunk:
                    break
                if t_first is None:
                    t_first = time.time()
                self.wfile.write(f"{len(chunk):X}\r\n".encode() + chunk + b"\r\n")
                self.wfile.flush()
                buf += chunk
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
            tin = tout = None
            try:
                text = buf.decode("utf-8", "ignore")
                if stream:
                    for line in text.splitlines():
                        if line.startswith("data:") and '"usage"' in line:
                            text = line.split("data:", 1)[1].strip()
                obj = json.loads(text)
                usage = obj.get("usage") or {}
                tin, tout = usage.get("prompt_tokens"), usage.get("completion_tokens")
            except Exception:
                pass
            if trace:
                emit(model, tin, tout, t0, t_first, status, _norm_path(self.path))
                emit_metric(model, status, _cost(model, tin, tout))
        except Exception as e:
            log(f"upstream error: {e}")
            try:
                self.send_error(502, "proxy upstream error")
            except Exception:
                pass

    def do_GET(self):
        # GET is forwarded, never traced: model listing and capability probes are not model calls.
        # Returning 404 here is what broke the desktop app's provider check on 2026-12-11.
        if self.path.split("?")[0] == "/healthz":
            body = b'{"ok":true}'
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (ConnectionError, BrokenPipeError):
                pass
            return
        u = urlsplit(UPSTREAM)
        conn_cls = http.client.HTTPConnection if u.scheme == "http" else http.client.HTTPSConnection
        kwargs = {} if u.scheme == "http" else {"context": ssl.create_default_context()}
        fwd = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "content-length")}
        try:
            conn = conn_cls(u.netloc, timeout=60, **kwargs)
            conn.request("GET", _join_path(u.path, self.path), headers=fwd)
            resp = conn.getresponse()
            body = resp.read()
            self.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() not in ("transfer-encoding", "connection", "content-length"):
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (ConnectionError, BrokenPipeError):
                # Client hung up mid-response (a probe that timed out). Not an error worth a traceback.
                pass
        except Exception as e:
            log(f"upstream GET error: {e}")
            try:
                self.send_error(502, "proxy upstream error")
            except Exception:
                pass


if __name__ == "__main__":
    log(f"listening on 127.0.0.1:{PORT} upstream={UPSTREAM}")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
