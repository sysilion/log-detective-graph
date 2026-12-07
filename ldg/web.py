"""Web UI: the investigation as an explorable graph. Standard library HTTP server.

Every request opens the `.rl` store, works and closes it (about 20 ms), so `ldg` commands in another
terminal can use the store between requests.
"""
from __future__ import annotations

import json
import traceback
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .agent import answer
from .flat import flat_search
from .investigate import _plain, graph_json, investigate, save, subgraph
from .llm import get_llm
from .store import ROOT, connect, rows, store_path

STATIC = Path(__file__).parent / "static"
DATA = ROOT / "data" / "sample"


def parse_at(s: str) -> datetime:
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def report_json(rep, conn) -> dict:
    return {"question": rep.question, "verdict": rep.verdict, "lines": rep.lines, "timeline": rep.timeline,
            "found": rep.found, "steps": [{"title": s.title, "cypher": s.cypher, "params": s.params, "rows": s.rows[:25],
                                           "count": len(s.rows)} for s in rep.steps],
            "graph": subgraph(rep, conn)}


def api(path: str, body: dict) -> dict:
    if path == "/api/meta":
        with connect(read_only=True) as conn:
            llm = None
            try:
                m = get_llm()
                llm = m.name if m else None
            except Exception as e:
                llm = f"error: {e}"
            return {"store": str(store_path().relative_to(ROOT)) if store_path().is_relative_to(ROOT) else str(store_path()),
                    "services": [r["n"] for r in rows(conn, "MATCH (s:Service) RETURN s.name AS n ORDER BY n")],
                    "counts": rows(conn, "MATCH (n) RETURN labels(n)[0] AS label, count(*) AS n ORDER BY n DESC"),
                    "rels": rows(conn, "MATCH ()-[r]->() RETURN count(r) AS n")[0]["n"],
                    "investigations": [_plain(r) for r in rows(conn, """MATCH (i:Investigation)
                        RETURN i.id AS id, i.question AS question, i.verdict AS verdict, i.created AS created
                        ORDER BY created DESC LIMIT 10""")],
                    "llm": llm}
    if path == "/api/investigate":
        with connect(read_only=True) as conn:
            rep = investigate(body.get("service", "checkout"), parse_at(body.get("at", "2026-12-03T14:05:00Z")),
                              body.get("question", ""), conn=conn)
            return report_json(rep, conn)
    if path == "/api/flat":
        return flat_search(DATA, body.get("service", "checkout"), parse_at(body.get("at", "2026-12-03T14:05:00Z")))
    if path == "/api/ask":
        with connect(read_only=True) as conn:
            res = answer(body["question"], conn, body.get("llm") or None)
            rep = res["report"]
            return {"text": res["text"], "llm": res["llm"], "tool_calls": res["tool_calls"],
                    "report": report_json(rep, conn) if rep else None}
    if path == "/api/save":
        with connect(read_only=True) as conn:
            rep = investigate(body["service"], parse_at(body["at"]), body.get("question", ""), conn=conn)
        with connect() as conn:
            return {"id": save(rep, conn)}
    if path == "/api/cypher":
        with connect(read_only=True) as conn:
            cur = conn.execute(body["query"])
            data = [_plain(dict(r)) for r in cur.fetch(200)]
            try:
                g = graph_json(conn.execute(body["query"]).graph())
            except Exception:
                g = {"nodes": [], "edges": []}
            return {"rows": data, "graph": g}
    if path == "/api/expand":
        with connect(read_only=True) as conn:
            cur = conn.execute("""MATCH (n) WHERE elementId(n) = $id
                                  MATCH p = (n)-[r]-(m) WHERE NOT m:LogEvent OR $events
                                  RETURN p LIMIT 30""", {"id": body["id"], "events": bool(body.get("events"))})
            return graph_json(cur.graph())
    raise KeyError(path)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # quiet
        pass

    def _send(self, code: int, payload: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(payload)))
        self.send_header("cache-control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _json(self, path: str, body: dict) -> None:
        try:
            out = api(path, body)
            self._send(200, json.dumps(out, default=str).encode(), "application/json")
        except KeyError as e:
            self._send(404 if str(e).strip("'") == path else 400, json.dumps({"error": f"missing {e}"}).encode(), "application/json")
        except Exception as e:
            traceback.print_exc()
            self._send(400, json.dumps({"error": f"{type(e).__name__}: {e}"}).encode(), "application/json")

    def do_GET(self):
        path = self.path.split("?")[0]
        if path.startswith("/api/"):
            return self._json(path, {})
        f = STATIC / ("index.html" if path in ("/", "") else path.lstrip("/"))
        if not f.resolve().is_relative_to(STATIC.resolve()) or not f.is_file():
            return self._send(404, b"not found", "text/plain")
        ctype = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css",
                 ".svg": "image/svg+xml"}.get(f.suffix, "application/octet-stream")
        self._send(200, f.read_bytes(), ctype)

    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._send(400, b'{"error": "bad json"}', "application/json")
        self._json(self.path.split("?")[0], body)


def serve(host: str = "127.0.0.1", port: int = 8765) -> None:
    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"log-detective-graph UI on http://{host}:{port}  (store: {store_path()})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
