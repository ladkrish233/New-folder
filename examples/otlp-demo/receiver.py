import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)

OUT = r"C:\Users\HP\AppData\Local\Temp\opencode\otlp-demo\received.json"
ALL = {}


def anyvalue(v):
    if v.HasField("string_value"):
        return v.string_value
    if v.HasField("bool_value"):
        return v.bool_value
    if v.HasField("int_value"):
        return v.int_value
    if v.HasField("double_value"):
        return v.double_value
    if v.HasField("array_value"):
        return [anyvalue(x) for x in v.array_value.values]
    if v.HasField("kvlist_value"):
        return {kv.key: anyvalue(kv.value) for kv in v.kvlist_value.values}
    if v.HasField("bytes_value"):
        return v.bytes_value.hex()
    return None


def collect(req):
    traces = {}
    for rs in req.resource_spans:
        resource = {kv.key: anyvalue(kv.value) for kv in rs.resource.attributes}
        for ss in rs.scope_spans:
            scope = ss.scope.name
            for sp in ss.spans:
                tid = sp.trace_id.hex()
                rec = {
                    "trace_id": tid,
                    "span_id": sp.span_id.hex(),
                    "parent_span_id": sp.parent_span_id.hex() if sp.parent_span_id else None,
                    "name": sp.name,
                    "kind": sp.kind,
                    "start_ns": sp.start_time_unix_nano,
                    "end_ns": sp.end_time_unix_nano,
                    "status": sp.status.code,
                    "scope": scope,
                    "service": resource.get("service.name"),
                    "attributes": {kv.key: anyvalue(kv.value) for kv in sp.attributes},
                }
                traces.setdefault(tid, []).append(rec)
    return traces


def render(traces):
    lines = []
    for tid, spans in traces.items():
        by_parent = {}
        ids = {s["span_id"] for s in spans}
        for s in spans:
            by_parent.setdefault(s["parent_span_id"], []).append(s)
        roots = [s for s in spans if s["parent_span_id"] not in ids]
        def walk(s, depth):
            dur_ms = (s["end_ns"] - s["start_ns"]) / 1e6
            lines.append("  " * depth + f'- {s["name"]}  ({dur_ms:.1f} ms)  span={s["span_id"]} kind={s["kind"]} status={s["status"]}')
            for k, v in sorted(s["attributes"].items()):
                sv = json.dumps(v) if not isinstance(v, str) else v
                if len(sv) > 120:
                    sv = sv[:117] + "..."
                lines.append("  " * (depth + 1) + f'. {k} = {sv}')
            for c in sorted(by_parent.get(s["span_id"], []), key=lambda x: x["start_ns"]):
                walk(c, depth + 1)
        lines.append(f"=== trace {tid} ({len(spans)} spans) ===")
        for r in sorted(roots, key=lambda x: x["start_ns"]):
            walk(r, 0)
        lines.append("")
    return "\n".join(lines)


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n)
        try:
            req = ExportTraceServiceRequest.FromString(body)
            traces = collect(req)
            for tid, spans in traces.items():
                ALL.setdefault(tid, []).extend(spans)
            with open(OUT, "w", encoding="utf-8") as f:
                json.dump(ALL, f, indent=2)
            print(render(traces), flush=True)
        except Exception as e:
            print("decode error:", e, flush=True)
        resp = ExportTraceServiceResponse().SerializeToString()
        self.send_response(200)
        self.send_header("Content-Type", "application/x-protobuf")
        self.send_header("Content-Length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", 4318), Handler).serve_forever()
