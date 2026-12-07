"""The baseline: what a flat log search (grep / a Kibana query) gives you for the same question.

It reads the same raw files the graph was built from, but only filters and counts.
"""
from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from .ingest import load_builds, ts
from .signature import template


def flat_search(data_dir: str | Path, service: str, at: datetime, window_min: int = 30) -> dict:
    data = Path(data_dir)
    frm, to = at - timedelta(minutes=window_min), at + timedelta(minutes=5)
    svc_errors: Counter = Counter()
    all_errors: Counter = Counter()
    for f in sorted((data / "logs").glob("*.jsonl")):
        with f.open() as fh:
            lines = fh.readlines()
        for line in lines:
            src = json.loads(line)["_source"]
            when = ts(src["@timestamp"])
            if not (frm <= when <= to) or src["log"]["level"] != "ERROR":
                continue
            key = (src["service"]["name"], template(src["message"]))
            all_errors[key] += 1
            if src["service"]["name"] == service:
                svc_errors[key] += 1
    deploys = sorted(((b["deployed_at"], b["id"], f"{b['service']}@{b['version']}") for b in load_builds(data / "jenkins-builds.json")
                      if frm - timedelta(hours=2) <= b["deployed_at"] <= at), reverse=True)
    return {
        "query": f'service.name:"{service}" AND log.level:ERROR AND @timestamp:[{frm:%H:%M} TO {to:%H:%M}]',
        "service_errors": [{"service": k[0], "message": k[1], "count": n} for k, n in svc_errors.most_common(5)],
        "top_errors_all_services": [{"service": k[0], "message": k[1], "count": n} for k, n in all_errors.most_common(6)],
        "recent_deploys": [{"at": d[0].strftime("%H:%M:%S"), "build": d[1], "release": d[2],
                            "minutes_before_alert": round((at - d[0]).total_seconds() / 60, 1)} for d in deploys],
        "verdict": _naive_verdict(svc_errors, deploys, at),
    }


def _naive_verdict(svc_errors: Counter, deploys: list, at: datetime) -> str:
    top = svc_errors.most_common(1)
    out = []
    if top:
        out.append(f"{top[0][0][0]} mostly logs '{top[0][0][1]}'")
    if deploys:
        out.append(f"nearest deploy before the alert: {deploys[0][1]} ({deploys[0][2]}, "
                   f"{round((at - deploys[0][0]).total_seconds() / 60)} min earlier)")
    out.append("several services error at the same rate; which one is the cause, which hosts and versions, "
               "which commit, and what else broke cannot be read off a list of counts")
    return "; ".join(out)
