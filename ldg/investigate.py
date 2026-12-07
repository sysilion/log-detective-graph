"""The graph detective: answer "why is <service> failing at <time>?" by walking the Relate graph.

Every step is one Cypher statement. The report keeps each statement and its rows, so a reader
(or the LLM agent) can see exactly which relationships the conclusion rests on.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from .embed import tokens
from .store import connect, rows

Q_SYMPTOMS = """
MATCH (svc:Service {name: $service})<-[:OF]-(s:ErrorSignature)<-[:MATCHES]-(e:LogEvent)
WHERE e.at >= $from AND e.at <= $to
WITH s, count(e) AS in_window
RETURN s.id AS id, s.level AS level, s.template AS template, in_window, s.count AS total,
       s.first_seen AS first_seen, s.first_seen >= $from - duration('PT1H') AS is_new
ORDER BY is_new DESC, (s.level = 'ERROR') DESC, in_window DESC"""

Q_ROOT_WALK = """
MATCH p = (root:ErrorSignature)-[:CAUSES]->*(sym:ErrorSignature {id: $symptom})
WHERE NOT EXISTS { (:ErrorSignature)-[:CAUSES]->(root) }
RETURN root.id AS root, root.service AS root_service, root.template AS root_template,
       [n IN nodes(p) | n.id] AS chain, [r IN relationships(p) | r.traces] AS shared_traces,
       length(p) AS hops, root.first_seen AS root_first_seen
ORDER BY hops DESC, root_first_seen LIMIT 3"""

Q_CHAIN_FIRST_ERROR = """
UNWIND $chain AS id
MATCH (s:ErrorSignature {id: id}) WHERE s.level = 'ERROR' AND s.service = $root_service
RETURN s.id AS id, s.template AS template, s.first_seen AS first_seen, s.count AS count LIMIT 1"""

Q_RELEASES = """
MATCH (root:ErrorSignature {id: $root})-[:OF]->(svc:Service)<-[:OF]-(rel:Release)
OPTIONAL MATCH (root)-[seen:SEEN_IN]->(rel)
OPTIONAL MATCH (rel)<-[:FROM_RELEASE]-(any:LogEvent)
WITH rel, seen, count(any) AS events_from_release
RETURN rel.id AS release, coalesce(seen.count, 0) AS root_errors, events_from_release
ORDER BY root_errors DESC, release"""

Q_HOSTS = """
MATCH (root:ErrorSignature {id: $root})-[:OF]->(svc:Service)-[:RUNS_ON]->(h:Host)
OPTIONAL MATCH (root)-[x:SEEN_ON]->(h)
OPTIONAL MATCH (other:Service)-[:RUNS_ON]->(h) WHERE other <> svc
RETURN h.name AS host, coalesce(x.count, 0) AS root_errors, collect(DISTINCT other.name) AS colocated
ORDER BY host"""

Q_DEPLOY = """
MATCH (root:ErrorSignature {id: $root})-[sa:STARTED_AFTER]->(d:Deploy)-[:FROM_BUILD]->(b:Build),
      (d)-[:ROLLED_OUT]->(rel:Release)
OPTIONAL MATCH (d)-[:REPLACED]->(prev:Release)
RETURN d.id AS deploy, b.id AS build, b.url AS url, d.at AS deployed_at, sa.gap_s AS gap_s, rel.id AS release,
       collect(DISTINCT prev.id) AS replaced, [(d)-[:TO_HOST]->(h) | h.name] AS hosts
ORDER BY gap_s LIMIT 1"""

Q_CHANGES = """
MATCH (b:Build {id: $build})-[:INCLUDES]->(c:Commit)<-[:AUTHORED]-(p:Person)
OPTIONAL MATCH (c)-[:TOUCHES]->(f:File)
RETURN c.short AS commit, c.message AS message, p.handle AS author, collect(f.name) AS files, c.at AS committed_at
ORDER BY committed_at"""

Q_BLAST = """
MATCH (root:ErrorSignature {id: $root})
OPTIONAL MATCH (root)-[:STARTED_AFTER]->(d:Deploy {id: $deploy})<-[:STARTED_AFTER]-(sibling:ErrorSignature)
WITH collect(DISTINCT root) + collect(DISTINCT sibling) AS starts
UNWIND starts AS start
MATCH (start)-[:CAUSES]->*(s:ErrorSignature)-[:OF]->(svc:Service)
WITH DISTINCT svc, s
WITH svc, collect(DISTINCT s.error_type) AS errors, sum(s.count) AS events, collect(s.id) AS signatures
OPTIONAL MATCH (svc)-[:RUNS_ON]->(h:Host)
RETURN svc.name AS service, svc.tier AS tier, svc.team AS team, errors, events, signatures, collect(h.name) AS hosts
ORDER BY tier, service"""

Q_AT_RISK = """
MATCH (rootsvc:Service {name: $root_service})
MATCH (caller:Service)-[:CALLS]->+(rootsvc)
WHERE NOT caller.name IN $impacted
RETURN DISTINCT caller.name AS service, caller.tier AS tier"""

Q_SHARED = """
MATCH (rootsvc:Service {name: $root_service})-[:USES]->(res:Resource)
OPTIONAL MATCH (other:Service)-[:USES]->(res) WHERE other <> rootsvc
RETURN res.name AS resource, res.kind AS kind, collect(other.name) AS also_used_by"""

Q_OTHER_DEPLOYS = """
MATCH (d:Deploy)-[:FROM_BUILD]->(b:Build), (d)-[:ROLLED_OUT]->(rel:Release)
WHERE d.at >= $from - duration('PT2H') AND d.at <= $to AND d.id <> $blamed
OPTIONAL MATCH (rel)<-[:SEEN_IN]-(s:ErrorSignature)
OPTIONAL MATCH path = (s)-[:CAUSES]->*(:ErrorSignature {id: $symptom})
RETURN d.id AS deploy, b.id AS build, rel.id AS release, d.at AS deployed_at,
       collect(DISTINCT s.id) AS signatures_from_release, count(path) AS paths_to_symptom"""

Q_NOISE = """
MATCH (s:ErrorSignature)<-[:MATCHES]-(e:LogEvent)
WHERE e.at >= $from AND e.at <= $to AND s.level = 'ERROR' AND NOT s.id IN $explained
WITH s, count(e) AS in_window
OPTIONAL MATCH path = (s)-[:CAUSES]->*(:ErrorSignature {id: $symptom})
RETURN s.id AS id, s.template AS template, in_window, s.first_seen AS first_seen, count(path) AS paths_to_symptom
ORDER BY in_window DESC"""

Q_RESOLUTION = """
MATCH (root:ErrorSignature {id: $root})-[x:STOPPED_AFTER]->(d:Deploy)-[:FROM_BUILD]->(b:Build), (d)-[:ROLLED_OUT]->(rel:Release)
RETURN d.id AS deploy, b.id AS build, rel.id AS release, d.at AS deployed_at, root.last_seen AS last_error"""

Q_MEMORY = """
UNWIND $ids AS id
MATCH (s:ErrorSignature {id: id})-[r:RESEMBLES]->(i:Incident)
RETURN s.id AS signature, i.id AS incident, i.title AS title, r.score AS score, i.resolution AS resolution
ORDER BY score DESC"""

Q_PRIOR = """
MATCH (inv:Investigation)-[:FOUND_ROOT]->(:ErrorSignature {id: $root})
RETURN inv.id AS id, inv.question AS question, inv.created AS created, inv.verdict AS verdict
ORDER BY created DESC LIMIT 3"""

Q_EVIDENCE = """
UNWIND $chain AS sid
MATCH (s:ErrorSignature {id: sid})<-[:MATCHES]-(e:LogEvent)-[:IN_TRACE]->(t:Trace)
WITH t, count(DISTINCT s) AS hits ORDER BY hits DESC LIMIT 1
MATCH (e:LogEvent)-[:IN_TRACE]->(t), (e)-[:ON_HOST]->(h:Host), (e)-[:FROM_RELEASE]->(rel:Release)
RETURN t.id AS trace, e.at AS at, e.service AS service, h.name AS host, rel.version AS version, e.level AS level,
       e.message AS message ORDER BY at"""


@dataclass
class Step:
    title: str
    cypher: str
    params: dict
    rows: list[dict]
    note: str = ""


@dataclass
class Report:
    service: str
    at: datetime
    question: str
    steps: list[Step] = field(default_factory=list)
    verdict: str = ""
    found: dict[str, Any] = field(default_factory=dict)
    timeline: list[dict] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)


def _plain(v: Any) -> Any:
    if isinstance(v, datetime):
        return v.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, list):
        return [_plain(x) for x in v]
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    if hasattr(v, "values") and hasattr(v, "dimension"):
        return f"<vector {v.dimension}>"
    if hasattr(v, "labels") and hasattr(v, "properties"):
        return {"_labels": v.labels, **{k: _plain(x) for k, x in v.properties.items() if k != "embedding"}}
    if hasattr(v, "type") and hasattr(v, "properties") and hasattr(v, "start_node"):
        return {"_type": v.type, **{k: _plain(x) for k, x in v.properties.items()}}
    if hasattr(v, "nodes") and hasattr(v, "relationships"):
        return f"path of {len(v.relationships)} hops"
    return v


def hhmm(v: datetime | None) -> str:
    return v.astimezone(timezone.utc).strftime("%H:%M:%S") if v else "?"


def investigate(service: str, at: datetime, question: str = "", window_min: int = 30, conn=None) -> Report:
    if conn is None:
        with connect(read_only=True) as c:
            return investigate(service, at, question, window_min, c)
    rep = Report(service=service, at=at, question=question or f"Why is {service} failing at {at:%Y-%m-%d %H:%M} UTC?")
    frm, to = at - timedelta(minutes=window_min), at + timedelta(minutes=5)

    def run(title: str, cypher: str, note: str = "", **params) -> list[dict]:
        out = rows(conn, cypher, params)
        shown = {k: (_plain(v) if not isinstance(v, list) or len(v) < 12 else f"[{len(v)} items]") for k, v in params.items()}
        rep.steps.append(Step(title, cypher.strip(), shown, [_plain(r) for r in out], note))
        return out

    say = rep.lines.append
    symptoms = run("1. Symptoms: error signatures of the service around the alert", Q_SYMPTOMS,
                   service=service, **{"from": frm, "to": to})
    if not symptoms:
        rep.verdict = f"No WARN/ERROR events for {service} between {hhmm(frm)} and {hhmm(to)} UTC."
        say(rep.verdict)
        return rep
    sym = symptoms[0]
    say(f"Symptom: {service} logs `{sym['template']}` ({sym['in_window']}x in the window, "
        f"{'new: first seen ' + hhmm(sym['first_seen']) if sym['is_new'] else 'chronic: first seen ' + _plain(sym['first_seen'])}).")

    walk = run("2. Walk CAUSES edges upstream (trace-joined errors) to the root signature", Q_ROOT_WALK,
               "CAUSES = the callee's error came first in the same trace as the caller's error", symptom=sym["id"])
    if not walk:
        rep.verdict = f"{service}'s errors are not linked by any trace to another service's errors."
        say(rep.verdict)
        return rep
    root_id, root_service, chain = walk[0]["root"], walk[0]["root_service"], walk[0]["chain"]
    first_err = run("3. First ERROR in the chain on the root service", Q_CHAIN_FIRST_ERROR,
                    chain=chain, root_service=root_service)
    rep.found.update(symptom=sym["id"], root=root_id, chain=chain, root_service=root_service,
                     root_error=first_err[0]["id"] if first_err else root_id)
    say(f"Root: the chain {' -> '.join(c.split(':')[0] for c in chain)} starts in {root_service}: "
        f"`{walk[0]['root_template']}` (shared traces per hop: {walk[0]['shared_traces']}).")

    releases = run("4. Which releases emit the root signature", Q_RELEASES, root=root_id)
    hosts = run("5. Which hosts emit it, and what else runs there", Q_HOSTS, root=root_id)
    bad = [r["release"] for r in releases if r["root_errors"]]
    clean = [r["release"] for r in releases if not r["root_errors"] and r["events_from_release"]]
    bad_hosts = [h["host"] for h in hosts if h["root_errors"]]
    ok_hosts = [h["host"] for h in hosts if not h["root_errors"]]
    say(f"Only in {', '.join(bad)} (on {', '.join(bad_hosts)}); never in {', '.join(clean) or 'other releases'}"
        f"{' on ' + ', '.join(ok_hosts) if ok_hosts else ''}.")

    dep = run("6. The deploy that rolled out that release just before the first error", Q_DEPLOY, root=root_id)
    changes: list[dict] = []
    if dep:
        d = dep[0]
        rep.found.update(deploy=d["deploy"], build=d["build"])
        say(f"Started {d['gap_s']}s after {d['build']} rolled out {d['release']} to {', '.join(d['hosts'])} "
            f"at {hhmm(d['deployed_at'])} (replacing {', '.join(d['replaced']) or 'nothing'}).")
        changes = run("7. What changed in that build (commits, authors, files)", Q_CHANGES, build=d["build"])
        sig_toks = set()
        for sid in chain:
            sig_toks |= {t for t in tokens(sid.split(":", 2)[1] + " " + (walk[0]["root_template"] if sid == root_id else ""))}
        sig_toks |= set(tokens(walk[0]["root_template"]))
        if first_err:
            sig_toks |= set(tokens(first_err[0]["template"]))
        for c in changes:
            ctoks = set(tokens(c["message"] + " " + " ".join(c["files"])))
            c["overlap"] = sorted(ctoks & sig_toks - {"java", "src", "main", "shop", "the", "via"})
        if changes:
            best = max(changes, key=lambda c: len(c["overlap"]))
            if best["overlap"]:
                rep.found["commit"] = best["commit"]
                say(f"Suspect commit {best['commit']} by {best['author']}: \"{best['message']}\" "
                    f"(touches {', '.join(best['files'])}; shares words {best['overlap']} with the error).")
    impacted = run("8. Blast radius: everything downstream of the root, or of any error that started after the same deploy",
                   Q_BLAST, root=root_id, deploy=rep.found.get("deploy", ""))
    explained = sorted({sid for r in impacted for sid in r["signatures"]} | set(chain))
    rep.found["explained"] = explained
    names = [r["service"] for r in impacted]
    at_risk = run("9. Callers of the root service that show no errors yet (at risk)", Q_AT_RISK,
                  root_service=root_service, impacted=names)
    shared = run("10. Resources the root service shares with others", Q_SHARED, root_service=root_service)
    say("Impacted by the same cause: " + "; ".join(
        f"{r['service']} (tier {r['tier']}, {r['events']} events: {', '.join(r['errors'])})"
        for r in impacted if r["service"] != root_service) +
        (f". At risk (callers, no errors yet): {', '.join(r['service'] for r in at_risk)}" if at_risk else "") + ".")
    rep.found["impacted"] = names

    others = run("11. Other deploys in the window, and whether any path links them to the symptom", Q_OTHER_DEPLOYS,
                 blamed=rep.found.get("deploy", ""), symptom=sym["id"], **{"from": frm, "to": to})
    noise = run("12. Other errors in the window, and whether any path links them to the symptom", Q_NOISE,
                explained=explained, symptom=sym["id"], **{"from": frm, "to": to})
    dismissed = []
    for o in others:
        if not o["paths_to_symptom"]:
            dismissed.append(f"{o['build']} ({o['release']}, {hhmm(o['deployed_at'])}): no error signature of that "
                             f"release has a path to the symptom")
    for n in noise:
        if not n["paths_to_symptom"]:
            dismissed.append(f"`{n['template'][:60]}` ({n['in_window']}x in window): first seen "
                             f"{_plain(n['first_seen'])}, no trace links it to the symptom")
    if dismissed:
        say("Ruled out: " + " | ".join(dismissed) + ".")
    rep.found["dismissed"] = [o["deploy"] for o in others if not o["paths_to_symptom"]] + \
                             [n["id"] for n in noise if not n["paths_to_symptom"]]

    res = run("13. Did a later deploy stop it?", Q_RESOLUTION, root=root_id)
    if res:
        r = res[0]
        rep.found["resolution"] = r["deploy"]
        say(f"Resolved: last error {hhmm(r['last_error'])}, {r['build']} rolled {root_service} back to "
            f"{r['release']} at {hhmm(r['deployed_at'])}.")
    mem = run("14. Memory: past postmortems that resemble these signatures (vector index)", Q_MEMORY,
              ids=[sym["id"], root_id] + ([first_err[0]["id"]] if first_err else []))
    by_sig = {}
    for m in mem:
        by_sig.setdefault(m["signature"], m)
    if by_sig:
        parts = []
        if sym["id"] in by_sig:
            m = by_sig[sym["id"]]
            parts.append(f"the symptom alone looks like {m['incident']} \"{m['title']}\" (score {m['score']})")
        rm = by_sig.get(rep.found["root_error"]) or by_sig.get(root_id)
        if rm and rm["incident"] != by_sig.get(sym["id"], {}).get("incident"):
            parts.append(f"but the root cause matches {rm['incident']} \"{rm['title']}\" (score {rm['score']}); "
                         f"that time: {rm['resolution']}")
            rep.found["similar_incident"] = rm["incident"]
        say("History: " + ", ".join(parts) + ".")
    prior = run("15. Earlier investigations that reached the same root", Q_PRIOR, root=root_id)
    if prior:
        say(f"Already investigated {len(prior)}x (latest {prior[0]['id']}).")
    run("16. One trace end to end (evidence)", Q_EVIDENCE, chain=chain)

    tl = [{"at": d["deployed_at"], "what": f"deploy {d['build']} -> {d['release']} on {', '.join(d['hosts'])}", "kind": "deploy"}
          for d in dep]
    tl += [{"at": o["deployed_at"], "what": f"deploy {o['build']} -> {o['release']}", "kind": "other-deploy"} for o in others]
    for sid in chain:
        s = rows(conn, "MATCH (s:ErrorSignature {id: $id}) RETURN s.first_seen AS f, s.service AS svc, s.error_type AS t", {"id": sid})
        if s:
            tl.append({"at": s[0]["f"], "what": f"first {s[0]['svc']} {s[0]['t']}", "kind": "error"})
    tl.append({"at": at, "what": f"alert: {service} failing", "kind": "alert"})
    tl += [{"at": r["deployed_at"], "what": f"deploy {r['build']} -> {r['release']} (rollback)", "kind": "deploy"} for r in res]
    tl += [{"at": r["last_error"], "what": "last root error", "kind": "error"} for r in res]
    rep.timeline = [{"at": hhmm(x["at"]), "what": x["what"], "kind": x["kind"]} for x in sorted(tl, key=lambda x: x["at"])]

    blame = rep.found.get("build")
    err_tmpl = first_err[0]["template"] if first_err else walk[0]["root_template"]
    err_type = (first_err[0]["id"] if first_err else root_id).split(":")[1]
    detail = err_tmpl.rsplit(": ", 1)[-1].replace("'<str>'", "values")
    rep.verdict = (f"{service} is failing because {root_service} {bad[0].split('@')[1] if bad else ''} throws {err_type} "
                   f"({detail})"
                   + (f"; it began {dep[0]['gap_s']}s after {blame} deployed it to {', '.join(sorted(dep[0]['hosts']))}" if blame else "")
                   + (f", most likely commit {rep.found['commit']}" if rep.found.get("commit") else "")
                   + (f". {rep.found['resolution'].split(':', 1)[1]} rolled it back at {hhmm(res[0]['deployed_at'])} and the errors stopped."
                      if res else ".")
                   + (f" Also hit: {', '.join(n for n in names if n not in (service, root_service))}." if len(names) > 2 else ""))
    return rep


def save(rep: Report, conn=None) -> str:
    """Write the investigation back into the graph: the agent's memory of what it concluded and why."""
    if conn is None:
        with connect() as c:
            return save(rep, c)
    created = datetime.now(timezone.utc).replace(microsecond=0)
    inv_id = "INV-" + hashlib.sha1(f"{rep.question}{created.isoformat()}".encode()).hexdigest()[:8]
    f = rep.found
    conn.execute("""
        CREATE (inv:Investigation {id: $id, question: $q, service: $svc, alert_at: $at, created: $created,
                                   verdict: $verdict, steps: $steps})
        WITH inv OPTIONAL MATCH (sym:ErrorSignature {id: $symptom}) FOREACH (_ IN CASE WHEN sym IS NULL THEN [] ELSE [1] END | CREATE (inv)-[:SYMPTOM]->(sym))
        WITH inv OPTIONAL MATCH (root:ErrorSignature {id: $root}) FOREACH (_ IN CASE WHEN root IS NULL THEN [] ELSE [1] END | CREATE (inv)-[:FOUND_ROOT]->(root))
        WITH inv OPTIONAL MATCH (d:Deploy {id: $deploy}) FOREACH (_ IN CASE WHEN d IS NULL THEN [] ELSE [1] END | CREATE (inv)-[:BLAMES]->(d))
        WITH inv OPTIONAL MATCH (c:Commit {short: $commit}) FOREACH (_ IN CASE WHEN c IS NULL THEN [] ELSE [1] END | CREATE (inv)-[:SUSPECTS]->(c))
        WITH inv OPTIONAL MATCH (i:Incident {id: $similar}) FOREACH (_ IN CASE WHEN i IS NULL THEN [] ELSE [1] END | CREATE (inv)-[:SIMILAR_TO]->(i))
        WITH inv UNWIND $dismissed AS did
        OPTIONAL MATCH (x) WHERE (x:Deploy OR x:ErrorSignature) AND x.id = did
        FOREACH (_ IN CASE WHEN x IS NULL THEN [] ELSE [1] END | CREATE (inv)-[:RULED_OUT]->(x))""",
                 {"id": inv_id, "q": rep.question, "svc": rep.service, "at": rep.at, "created": created,
                  "verdict": rep.verdict, "steps": len(rep.steps), "symptom": f.get("symptom"), "root": f.get("root"),
                  "deploy": f.get("deploy"), "commit": f.get("commit"), "similar": f.get("similar_incident"),
                  "dismissed": f.get("dismissed") or ["-"]})
    return inv_id


def subgraph(rep: Report, conn=None) -> dict:
    """Nodes and relationships around the conclusion, for the web view."""
    if conn is None:
        with connect(read_only=True) as c:
            return subgraph(rep, c)
    f = rep.found
    if not f.get("root"):
        return {"nodes": [], "edges": []}
    cur = conn.execute("""
        MATCH p = (:ErrorSignature {id: $root})-[:CAUSES]->*(:ErrorSignature)-[:OF]->(:Service)
        RETURN p
        UNION
        MATCH p = (:ErrorSignature {id: $root})-[:STARTED_AFTER|STOPPED_AFTER]->(:Deploy)-[:FROM_BUILD]->(:Build)-[:INCLUDES]->(:Commit)
        RETURN p
        UNION
        MATCH p = (:ErrorSignature {id: $root})-[:STARTED_AFTER|STOPPED_AFTER]->(:Deploy)-[:TO_HOST|ROLLED_OUT|REPLACED]->()
        RETURN p
        UNION
        MATCH p = (:Commit {short: $commit})-[:TOUCHES]->(:File) RETURN p
        UNION
        MATCH p = (:Commit {short: $commit})<-[:AUTHORED]-(:Person) RETURN p
        UNION
        MATCH p = (:ErrorSignature {id: $root})-[:SEEN_ON]->(:Host) RETURN p
        UNION
        UNWIND $chain AS sid MATCH p = (:ErrorSignature {id: sid})-[:RESEMBLES]->(:Incident) RETURN p
        UNION
        UNWIND $dismissed AS did MATCH p = (d:Deploy {id: did})-[:ROLLED_OUT|TO_HOST]->() RETURN p
        UNION
        MATCH p = (:Service)-[:CALLS]->(:Service) RETURN p
        """, {"root": f["root"], "commit": f.get("commit") or "-", "chain": f.get("chain", []),
              "dismissed": [d for d in f.get("dismissed", []) if d.startswith("deploy:")]})
    return graph_json(cur.graph(), highlight=set(f.get("chain", [])) | {f.get("deploy"), f.get("commit"), f.get("root")},
                      dim=set(f.get("dismissed", [])))


def node_key(n) -> str:
    p = n.properties
    return str(p.get("id") or p.get("name") or p.get("short") or p.get("handle") or p.get("path") or n.element_id)


def node_caption(n) -> str:
    p, lab = n.properties, (n.labels or ["?"])[0]
    if lab == "ErrorSignature":
        return f"{p.get('service')}\n{p.get('error_type')}"
    if lab == "Deploy":
        return f"deploy\n{p.get('service')} {p.get('version')}"
    if lab == "Build":
        return p.get("id", "")
    if lab == "Commit":
        return f"{p.get('short')}\n{(p.get('message') or '')[:28]}"
    if lab == "File":
        return (p.get("name") or "").split("/")[-1]
    if lab == "LogEvent":
        return (p.get("message") or "")[:30]
    return str(p.get("id") or p.get("name") or p.get("handle") or p.get("title") or lab)


def graph_json(g, highlight: set | None = None, dim: set | None = None) -> dict:
    highlight, dim = highlight or set(), dim or set()
    nodes, ids = [], {}
    for n in g.nodes:
        key = node_key(n)
        ids[n.id] = n.element_id
        props = {k: _plain(v) for k, v in n.properties.items() if k not in ("embedding",)}
        nodes.append({"id": n.element_id, "label": (n.labels or ["?"])[0], "caption": node_caption(n), "key": key,
                      "props": props, "hot": key in highlight, "dim": key in dim})
    edges = [{"id": r.element_id, "from": r.start_node_element_id, "to": r.end_node_element_id, "type": r.type,
              "props": {k: _plain(v) for k, v in r.properties.items()}} for r in g.relationships]
    return {"nodes": nodes, "edges": edges}
