"""ldg: command line for log-detective-graph."""
from __future__ import annotations

import argparse
import json
import os
import sys
import textwrap
from datetime import datetime, timezone
from pathlib import Path

from .store import ROOT, StoreMissing, connect, rows, store_path

DATA = ROOT / "data" / "sample"
TTY = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def c(code: str, s: str) -> str:
    return f"\033[{code}m{s}\033[0m" if TTY else s


def parse_at(s: str) -> datetime:
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def cmd_sample(a) -> None:
    from .sample import generate
    print(json.dumps(generate(a.data), indent=1))


def cmd_build(a) -> None:
    from .ingest import build
    if a.regen or not (Path(a.data) / "topology.json").exists():
        from .sample import generate
        print("generating sample data:", generate(a.data))
    res = build(a.data, Path(a.store) if a.store else None, log=lambda m: print(c("2", "  " + m)))
    print(c("1", f"store: {res['store']}"))
    print("  nodes: " + ", ".join(f"{r['label']} {r['n']}" for r in res["nodes"]))
    print("  relationships: " + ", ".join(f"{r['type']} {r['n']}" for r in res["relationships"]))
    if a.save_demo:
        from .investigate import investigate, save
        rep = investigate("checkout", parse_at("2026-12-03T14:05:00Z"), "Why is checkout failing at 14:05 on Dec 3?")
        print(c("2", f"  saved demo investigation {save(rep)}"))


def print_report(rep, show_cypher: bool) -> None:
    print(c("1;36", f"\n🔎 {rep.question}"))
    for st in rep.steps:
        print(c("2", f"  {st.title}  ({len(st.rows)} rows)"))
        if show_cypher:
            print(c("33", textwrap.indent(st.cypher, "      ")))
            for r in st.rows[:6]:
                print(c("2", "      → " + json.dumps(r, default=str)[:160]))
    print(c("1", "\nTimeline (UTC)"))
    for t in rep.timeline:
        col = {"deploy": "35", "error": "31", "alert": "1;31", "other-deploy": "2"}.get(t["kind"], "0")
        print(f"  {t['at']}  " + c(col, t["what"]))
    print(c("1", "\nFindings"))
    for line in rep.lines:
        print(textwrap.fill(line, 110, initial_indent="  • ", subsequent_indent="    "))
    print(c("1;32", "\nVerdict: ") + textwrap.fill(rep.verdict, 110, subsequent_indent="  "))


def cmd_investigate(a) -> None:
    from .investigate import investigate, save
    rep = investigate(a.service, parse_at(a.at), window_min=a.window)
    if a.json:
        from .agent import compact
        print(json.dumps(compact(rep), indent=1, default=str))
    else:
        print_report(rep, a.cypher)
    if a.save:
        print(c("2", f"\nsaved as {save(rep)} (Investigation node in {store_path().name})"))


def cmd_compare(a) -> None:
    from .flat import flat_search
    from .investigate import investigate
    at = parse_at(a.at)
    flat = flat_search(a.data, a.service, at)
    print(c("1;33", "━━ Flat log search (what grep / Kibana gives you) ━━"))
    print(c("2", "  query: " + flat["query"]))
    print("  errors of " + a.service + ":")
    for e in flat["service_errors"]:
        print(f"    {e['count']:>4}  {e['message'][:90]}")
    print("  top errors, all services, same window:")
    for e in flat["top_errors_all_services"]:
        print(f"    {e['count']:>4}  {e['service']:<13} {e['message'][:80]}")
    print("  deploys in the 2h before the alert (newest first):")
    for d in flat["recent_deploys"]:
        print(f"    {d['at']}  {d['build']:<28} {d['release']:<20} {d['minutes_before_alert']} min before")
    print(c("33", "  → " + textwrap.fill(flat["verdict"], 106, subsequent_indent="    ")))
    rep = investigate(a.service, at)
    print(c("1;36", "\n━━ Graph walk in Relate (log-detective-graph) ━━"))
    for line in rep.lines:
        print(textwrap.fill(line, 110, initial_indent="  • ", subsequent_indent="    "))
    print(c("1;32", "  → " + textwrap.fill(rep.verdict, 106, subsequent_indent="    ")))


def cmd_ask(a) -> None:
    from .agent import answer
    from .investigate import save

    def event(name, args, out):
        arg = json.dumps(args, ensure_ascii=False)
        print(c("2", f"  ↳ tool {name} {arg[:150]}"), file=sys.stderr)

    res = answer(a.question, None, a.llm, on_event=event)  # opens the store per tool call, not across LLM turns
    if res.get("llm_error"):
        print(c("33", f"[llm failed: {res['llm_error']}; graph-only answer]"))
    else:
        print(c("2", f"[llm: {res['llm'] or 'none (graph-only answer; add a key for the agent, see README)'}]"))
    print(res["text"])
    if a.save and res["report"]:
        print(c("2", f"\nsaved as {save(res['report'])}"))


def cmd_cypher(a) -> None:
    from .investigate import _plain
    with connect(read_only=not a.write) as conn:
        out = [_plain(dict(r)) for r in conn.execute(a.query).fetchall()]
    print(json.dumps(out, indent=1, default=str, ensure_ascii=False))


def cmd_stats(a) -> None:
    with connect(read_only=True) as conn:
        for r in rows(conn, "MATCH (n) RETURN labels(n)[0] AS label, count(*) AS n ORDER BY n DESC"):
            print(f"  {r['label']:<16}{r['n']:>6}")
        for r in rows(conn, "MATCH ()-[r]->() RETURN type(r) AS type, count(*) AS n ORDER BY n DESC"):
            print(f"  -[:{r['type']}]->".ljust(18) + f"{r['n']:>6}")
        inv = rows(conn, "MATCH (i:Investigation) RETURN i.id AS id, i.question AS q, i.created AS at ORDER BY at DESC LIMIT 5")
        for r in inv:
            print(c("2", f"  investigation {r['id']}: {r['q']}"))


def cmd_serve(a) -> None:
    from .web import serve
    serve(a.host, a.port)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="ldg", description="Incident evidence as a Relate graph: ask why something broke.")
    p.add_argument("--store", help="Relate store path (default store/incidents.rl, or $LDG_STORE)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("build", help="(re)build the Relate store from data/sample")
    s.add_argument("--data", default=str(DATA))
    s.add_argument("--regen", action="store_true", help="regenerate the synthetic sample data first")
    s.add_argument("--save-demo", action="store_true", help="also save the demo investigation into the store")
    s.set_defaults(fn=cmd_build)

    s = sub.add_parser("sample", help="regenerate synthetic sample data only")
    s.add_argument("--data", default=str(DATA))
    s.set_defaults(fn=cmd_sample)

    for name, fn, hlp in [("investigate", cmd_investigate, "graph-only investigation (no LLM)"),
                          ("compare", cmd_compare, "flat log search vs. the graph walk, side by side")]:
        s = sub.add_parser(name, help=hlp)
        s.add_argument("--service", default="checkout")
        s.add_argument("--at", default="2026-12-03T14:05:00Z", help="alert time, ISO, UTC")
        s.add_argument("--data", default=str(DATA))
        if name == "investigate":
            s.add_argument("--window", type=int, default=30, help="minutes before the alert to look at")
            s.add_argument("--cypher", action="store_true", help="print every Cypher statement and its first rows")
            s.add_argument("--json", action="store_true")
            s.add_argument("--save", action="store_true", help="write the conclusion back as an Investigation node")
        s.set_defaults(fn=fn)

    s = sub.add_parser("ask", help="ask in plain language (LLM agent with graph tools; graph-only without a key)")
    s.add_argument("question")
    s.add_argument("--llm", choices=["auto", "gemini", "groq", "openai", "none"], default=None)
    s.add_argument("--save", action="store_true")
    s.set_defaults(fn=cmd_ask)

    s = sub.add_parser("cypher", help="run a Cypher statement on the store (read-only unless --write)")
    s.add_argument("query")
    s.add_argument("--write", action="store_true")
    s.set_defaults(fn=cmd_cypher)

    s = sub.add_parser("stats", help="node and relationship counts")
    s.set_defaults(fn=cmd_stats)

    s = sub.add_parser("serve", help="web UI with the graph view")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    s.set_defaults(fn=cmd_serve)

    for stream in (sys.stdout, sys.stderr):  # a Windows console without UTF-8 must not crash on emoji / box chars
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    a = p.parse_args(argv)
    if a.store:
        os.environ["LDG_STORE"] = a.store
    try:
        a.fn(a)
    except StoreMissing as e:
        raise SystemExit(str(e)) from None


if __name__ == "__main__":
    main()
