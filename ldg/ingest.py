"""Build the incident graph in Relate from raw evidence files.

Inputs (see data/sample/):
  logs/*.jsonl          Elasticsearch hits (`_index`, `_id`, `_source` in ECS shape)
  jenkins-builds.json   Jenkins build records (`/job/<job>/<n>/api/json`), with git change sets
  topology.json         services, calls, hosts, placement
  past-incidents.json   postmortems (the agent's long-term memory)

Raw facts are loaded with UNWIND batches. Then Cypher statements derive the context edges that a
flat log index does not have: CAUSES (trace-joined error propagation), SEEN_IN / SEEN_ON,
STARTED_AFTER / STOPPED_AFTER a deploy, and RESEMBLES a past incident (vector search).
"""
from __future__ import annotations

import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

from . import embed as emb
from .signature import signature_id, template
from .store import SCHEMA, connect, rows

LEVELS = {"WARN", "ERROR", "FATAL"}


def ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _batches(items: list, n: int = 500):
    for i in range(0, len(items), n):
        yield items[i:i + n]


def iter_hits(log_dir: Path):
    """Every Elasticsearch hit in logs/*.jsonl, in file order; blank lines are skipped."""
    for f in sorted(Path(log_dir).glob("*.jsonl")):
        with f.open(encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    yield json.loads(line)


def log_level(src: dict) -> str:
    return ((src.get("log") or {}).get("level") or "INFO").upper()


def load_events(log_dir: Path) -> tuple[list[dict], dict[str, dict], int]:
    events, sigs, total = [], {}, 0
    for hit in iter_hits(log_dir):
        total += 1
        src = hit["_source"]
        level = log_level(src)
        if level not in LEVELS:
            continue
        svc = src["service"]["name"]
        err = src.get("error") or {}
        etype = err.get("type") or f"{level.lower()}-message"
        tmpl = template(src["message"])
        sid = signature_id(svc, etype, tmpl)
        sigs.setdefault(sid, {"id": sid, "service": svc, "error_type": etype, "template": tmpl, "level": level,
                              "embedding": emb.embed(f"{svc} {etype} {tmpl}")})
        if level == "ERROR":
            sigs[sid]["level"] = "ERROR"
        http = src.get("http") or {}
        events.append({
            "id": hit["_id"], "index": hit.get("_index"), "at": ts(src["@timestamp"]), "level": level,
            "message": src["message"], "service": svc, "version": src["service"].get("version") or "unknown",
            "host": (src.get("host") or {}).get("name") or "unknown", "trace": (src.get("trace") or {}).get("id"),
            "status": (http.get("response") or {}).get("status_code"),
            "path": (src.get("url") or {}).get("path"),
            "duration_ms": round(src["event"]["duration"] / 1e6, 1) if src.get("event", {}).get("duration") else None,
            "sig": sid,
        })
    return events, sigs, total


def load_builds(path: Path) -> list[dict]:
    out = []
    for b in json.loads(path.read_text()):
        params = {p["name"]: p["value"] for a in b.get("actions", []) if "parameters" in a for p in a["parameters"]}
        job = b["fullDisplayName"].split(" #")[0]
        remote = next((a["remoteUrls"][0] for a in b.get("actions", []) if a.get("remoteUrls")), "")
        repo = remote.split("/", 3)[-1].removesuffix(".git") if remote else params.get("SERVICE", "")
        out.append({
            "id": f"{job}#{b['number']}", "job": job, "number": b["number"], "result": b.get("result"),
            "started_at": datetime.fromtimestamp(b["timestamp"] / 1000, tz=timezone.utc),
            "duration_s": b.get("duration", 0) // 1000, "url": b.get("url"),
            "service": params["SERVICE"], "version": params["VERSION"], "env": params.get("ENV", "prod"),
            "hosts": [h for h in params.get("TARGET_HOSTS", "").split(",") if h],
            "deployed_at": ts(params["DEPLOYED_AT"]) if params.get("DEPLOYED_AT") else None, "repo": repo,
            "commits": [{"sha": c["commitId"], "short": c["commitId"][:7], "message": c["msg"],
                         "author": c["author"]["fullName"],
                         "at": datetime.fromtimestamp(c["timestamp"] / 1000, tz=timezone.utc),
                         "files": c.get("affectedPaths", [])} for cs in b.get("changeSets", []) for c in cs["items"]],
        })
    return out


DERIVE = [
    # signature lifetime
    ("signature lifetime",
     """MATCH (e:LogEvent)-[:MATCHES]->(s:ErrorSignature)
        WITH s, min(e.at) AS first, max(e.at) AS last, count(e) AS n
        SET s.first_seen = first, s.last_seen = last, s.count = n"""),
    # which releases / hosts emit a signature
    ("SEEN_IN release",
     """MATCH (s:ErrorSignature)<-[:MATCHES]-(e:LogEvent)-[:FROM_RELEASE]->(r:Release)
        WITH s, r, count(e) AS n, min(e.at) AS first, max(e.at) AS last
        MERGE (s)-[x:SEEN_IN]->(r) SET x.count = n, x.first = first, x.last = last"""),
    ("SEEN_ON host",
     """MATCH (s:ErrorSignature)<-[:MATCHES]-(e:LogEvent)-[:ON_HOST]->(h:Host)
        WITH s, h, count(e) AS n
        MERGE (s)-[x:SEEN_ON]->(h) SET x.count = n"""),
    # error propagation: the callee's error happened first in the same trace as the caller's error
    ("CAUSES across a call",
     """MATCH (caller:Service)-[:CALLS]->(callee:Service)
        MATCH (cs:ErrorSignature)-[:OF]->(callee), (es:ErrorSignature)-[:OF]->(caller)
        MATCH (cs)<-[:MATCHES]-(ce:LogEvent)-[:IN_TRACE]->(t:Trace)<-[:IN_TRACE]-(ee:LogEvent)-[:MATCHES]->(es)
        WHERE ce.at <= ee.at
        WITH cs, es, count(DISTINCT t) AS traces
        MERGE (cs)-[c:CAUSES]->(es) SET c.traces = traces, c.hop = 'call'"""),
    ("CAUSES inside a service",
     """MATCH (cs:ErrorSignature)-[:OF]->(svc:Service)<-[:OF]-(es:ErrorSignature)
        WHERE cs <> es
        MATCH (cs)<-[:MATCHES]-(ce:LogEvent)-[:IN_TRACE]->(t:Trace)<-[:IN_TRACE]-(ee:LogEvent)-[:MATCHES]->(es)
        WHERE ce.at < ee.at
        WITH cs, es, count(DISTINCT t) AS traces
        MERGE (cs)-[c:CAUSES]->(es) SET c.traces = traces, c.hop = 'local'"""),
    # a signature that first appeared within an hour after a deploy of the release that emits it
    ("STARTED_AFTER deploy",
     """MATCH (s:ErrorSignature)-[:SEEN_IN]->(r:Release)<-[:ROLLED_OUT]-(d:Deploy)
        WHERE d.at <= s.first_seen AND duration.inSeconds(d.at, s.first_seen).seconds <= 3600
        MERGE (s)-[x:STARTED_AFTER]->(d) SET x.gap_s = duration.inSeconds(d.at, s.first_seen).seconds"""),
    # ... and stopped within 10 minutes after a deploy replaced that release on the same hosts
    ("STOPPED_AFTER deploy",
     """MATCH (s:ErrorSignature)-[:SEEN_IN]->(r:Release)<-[:REPLACED]-(d:Deploy)
        WHERE d.at >= s.last_seen - duration('PT10M') AND d.at <= s.last_seen + duration('PT10M')
        MERGE (s)-[x:STOPPED_AFTER]->(d) SET x.gap_s = duration.inSeconds(d.at, s.last_seen).seconds"""),
]


def build(data_dir: str | Path, store: Path | None = None, log=print) -> dict:
    data = Path(data_dir)
    topo = json.loads((data / "topology.json").read_text())
    incidents = json.loads((data / "past-incidents.json").read_text())
    events, sigs, total = load_events(data / "logs")
    builds = load_builds(data / "jenkins-builds.json")
    log(f"read {total} log docs ({len(events)} WARN/ERROR), {len(builds)} Jenkins builds, {len(incidents)} postmortems")

    undated = [b["id"] for b in builds if b["deployed_at"] is None]
    if undated:
        log(f"warning: {len(undated)} builds have no DEPLOYED_AT and get no Deploy node: {', '.join(undated[:5])}")
    known_svcs = {s["name"] for s in topo["services"]}
    known_hosts = {h["name"] for h in topo["hosts"]}
    extra_svcs = sorted(({e["service"] for e in events} | {b["service"] for b in builds}) - known_svcs)
    extra_hosts = sorted(({e["host"] for e in events} | {h for b in builds for h in b["hosts"]}) - known_hosts)
    if extra_svcs or extra_hosts:
        log(f"warning: not in topology.json, added without topology: services {extra_svcs}, hosts {extra_hosts}")

    target = store
    if target is None:
        from .store import store_path
        target = store_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    # build next to the store and swap it in only when the build succeeded: a failed build leaves the old store
    tmp = target.with_name(f".{target.stem}.building-{os.getpid()}{target.suffix}")  # keep the suffix: it picks Relate's layout
    if target.is_dir():
        raise IsADirectoryError(f"{target} is a directory; the store must be a .rl file path")
    _remove_store(tmp, ours=True)
    try:
        res = _build_into(tmp, topo, incidents, events, sigs, builds, extra_svcs, extra_hosts, log)
    except BaseException:
        _remove_store(tmp, ours=True)
        raise
    try:  # replace in one step: readers see the old store or the new one, never none
        for extra in target.parent.glob(target.name + ".*"):
            extra.unlink()
        os.replace(tmp, target)
    except BaseException:
        _remove_store(tmp, ours=True)
        raise
    return {"store": str(target), **res}


def _remove_store(path: Path, ours: bool = False) -> None:
    """Delete a store file and its side files. Directories only when `ours` (the temporary build)."""
    for f in [path, *path.parent.glob(path.name + ".*")]:
        if ours and f.is_dir():
            shutil.rmtree(f)
        elif f.exists():
            f.unlink()


def _build_into(target: Path, topo: dict, incidents: list, events: list, sigs: dict, builds: list,
                extra_svcs: list, extra_hosts: list, log) -> dict:
    # release per (service, version) and what each deploy replaced on its hosts
    releases = {(e["service"], e["version"]) for e in events} | {(b["service"], b["version"]) for b in builds}
    from .sample import BASE_VERSION  # versions running before the first build in the data
    releases |= set(BASE_VERSION.items())
    running = {(svc, h): BASE_VERSION.get(svc) for svc, hosts in topo["placement"].items() for h in hosts}
    deploys = []
    for b in sorted((b for b in builds if b["deployed_at"] is not None), key=lambda b: b["deployed_at"]):
        replaced = sorted({running.get((b["service"], h)) for h in b["hosts"]} - {None, b["version"]})
        for h in b["hosts"]:
            running[(b["service"], h)] = b["version"]
        deploys.append({"id": f"deploy:{b['id']}", "build": b["id"], "at": b["deployed_at"], "env": b["env"],
                        "service": b["service"], "version": b["version"], "hosts": b["hosts"], "replaced": replaced})

    with connect(path=target) as conn:
        for stmt in SCHEMA:
            conn.execute(stmt)
        q = conn.execute
        q("UNWIND $rows AS r MERGE (s:Service {name: r.name}) SET s.team = r.team, s.tier = r.tier, s.repo = r.repo "
          "MERGE (rp:Repo {name: r.repo}) MERGE (s)-[:BUILT_FROM]->(rp)", {"rows": topo["services"]})
        q("UNWIND $rows AS r MERGE (x:Resource {name: r.name}) SET x.kind = r.kind", {"rows": topo["resources"]})
        q("UNWIND $rows AS r MERGE (h:Host {name: r.name}) SET h.zone = r.zone", {"rows": topo["hosts"]})
        # services and hosts that only the logs or builds name: without a node their events would not load
        q("UNWIND $rows AS r MERGE (:Service {name: r})", {"rows": extra_svcs})
        q("UNWIND $rows AS r MERGE (:Host {name: r})", {"rows": extra_hosts})
        q("UNWIND $rows AS r MATCH (a:Service {name: r[0]}), (b:Service {name: r[1]}) MERGE (a)-[:CALLS]->(b)",
          {"rows": topo["calls"]})
        q("UNWIND $rows AS r MATCH (a:Service {name: r[0]}), (b:Resource {name: r[1]}) MERGE (a)-[:USES]->(b)",
          {"rows": topo["uses"]})
        q("UNWIND $rows AS r MATCH (s:Service {name: r.svc}), (h:Host {name: r.host}) MERGE (s)-[:RUNS_ON]->(h)",
          {"rows": [{"svc": s, "host": h} for s, hs in topo["placement"].items() for h in hs]})
        q("UNWIND $rows AS r MATCH (s:Service {name: r.svc}) MERGE (rel:Release {id: r.svc + '@' + r.ver}) "
          "SET rel.service = r.svc, rel.version = r.ver MERGE (rel)-[:OF]->(s)",
          {"rows": [{"svc": s, "ver": v} for s, v in sorted(releases)]})

        for b in builds:
            q("""MERGE (b:Build {id: $b.id})
                 SET b.job = $b.job, b.number = $b.number, b.result = $b.result, b.started_at = $b.started_at,
                     b.duration_s = $b.duration_s, b.url = $b.url
                 WITH b MATCH (r:Release {id: $b.service + '@' + $b.version}) MERGE (b)-[:PRODUCED]->(r)
                 WITH b MERGE (rp:Repo {name: $b.repo})
                 WITH b, rp UNWIND $b.commits AS c
                 MERGE (cm:Commit {sha: c.sha}) SET cm.short = c.short, cm.message = c.message, cm.at = c.at
                 MERGE (p:Person {handle: c.author}) MERGE (p)-[:AUTHORED]->(cm)
                 MERGE (b)-[:INCLUDES]->(cm) MERGE (cm)-[:IN_REPO]->(rp)
                 WITH cm, rp, c UNWIND c.files AS path
                 MERGE (f:File {path: rp.name + '/' + path}) SET f.name = path
                 MERGE (cm)-[:TOUCHES]->(f)""", {"b": b})
        q("""UNWIND $rows AS d
             MATCH (b:Build {id: d.build}), (r:Release {id: d.service + '@' + d.version})
             MERGE (x:Deploy {id: d.id}) SET x.at = d.at, x.env = d.env, x.service = d.service, x.version = d.version
             MERGE (x)-[:FROM_BUILD]->(b) MERGE (x)-[:ROLLED_OUT]->(r)
             WITH x, d UNWIND d.hosts AS hn MATCH (h:Host {name: hn}) MERGE (x)-[:TO_HOST]->(h)""", {"rows": deploys})
        q("""UNWIND $rows AS d UNWIND d.replaced AS ver
             MATCH (x:Deploy {id: d.id}), (r:Release {id: d.service + '@' + ver}) MERGE (x)-[:REPLACED]->(r)""",
          {"rows": deploys})

        for chunk in _batches(list(sigs.values()), 200):
            q("""UNWIND $rows AS r MATCH (svc:Service {name: r.service})
                 MERGE (s:ErrorSignature {id: r.id})
                 SET s.service = r.service, s.error_type = r.error_type, s.template = r.template, s.level = r.level,
                     s.embedding = vector(r.embedding, 256, FLOAT32)
                 MERGE (s)-[:OF]->(svc)""", {"rows": chunk})
        for chunk in _batches(events, 400):
            q("""UNWIND $rows AS r
                 MATCH (s:ErrorSignature {id: r.sig}), (h:Host {name: r.host}), (rel:Release {id: r.service + '@' + r.version})
                 CREATE (e:LogEvent {id: r.id, index: r.index, at: r.at, level: r.level, message: r.message,
                                     service: r.service, status: r.status, path: r.path, duration_ms: r.duration_ms})
                 CREATE (e)-[:MATCHES]->(s), (e)-[:ON_HOST]->(h), (e)-[:FROM_RELEASE]->(rel)
                 WITH e, r WHERE r.trace IS NOT NULL
                 MERGE (t:Trace {id: r.trace}) CREATE (e)-[:IN_TRACE]->(t)""", {"rows": chunk})
        loaded = rows(conn, "MATCH (e:LogEvent) RETURN count(e) AS n")[0]["n"]
        if loaded != len(events):
            log(f"warning: loaded {loaded} of {len(events)} WARN/ERROR log events; the rest matched no signature, "
                "host or release")
        q("""UNWIND $rows AS r
             MERGE (i:Incident {id: r.id})
             SET i.title = r.title, i.date = date(r.date), i.severity = r.severity, i.summary = r.summary,
                 i.resolution = r.resolution, i.embedding = vector(r.embedding, 256, FLOAT32)
             WITH i, r MATCH (s:Service {name: r.service}) MERGE (i)-[:AFFECTED]->(s)""",
          {"rows": [{**i, "embedding": emb.embed(f"{i['service']} {i['signature_hint']} {i['title']} {i['summary']}")}
                    for i in incidents]})

        for name, stmt in DERIVE:
            stats = conn.execute(stmt).consume().counters
            log(f"derive {name}: +{stats.get('relationships_created', 0)} rels, {stats.get('properties_set', 0)} props")
        link_similar_incidents(conn, log)
        counts = rows(conn, "MATCH (n) RETURN labels(n)[0] AS label, count(*) AS n ORDER BY n DESC")
        rels = rows(conn, "MATCH ()-[r]->() RETURN type(r) AS type, count(*) AS n ORDER BY n DESC")
    return {"nodes": counts, "relationships": rels}


def link_similar_incidents(conn, log=print, threshold: float = 0.3) -> None:
    """RESEMBLES: each ERROR signature's nearest past postmortem by vector similarity (Relate vector index)."""
    sigs = rows(conn, "MATCH (s:ErrorSignature {level: 'ERROR'}) RETURN s.id AS id, s.embedding AS v")
    n = 0
    for s in sigs:
        hit = rows(conn, """MATCH (i:Incident)
                            SEARCH i IN (VECTOR INDEX incident_embedding FOR $v LIMIT 1) SCORE AS score
                            RETURN i.id AS id, score""", {"v": s["v"]})
        if hit and hit[0]["score"] >= threshold:
            conn.execute("MATCH (s:ErrorSignature {id: $s}), (i:Incident {id: $i}) "
                         "MERGE (s)-[r:RESEMBLES]->(i) SET r.score = $score",
                         {"s": s["id"], "i": hit[0]["id"], "score": round(hit[0]["score"], 3)})
            n += 1
    log(f"derive RESEMBLES past incident (vector search): +{n} rels")
