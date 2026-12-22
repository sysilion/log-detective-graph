"""Opening the Relate store.

The store is one `.rl` file (Relate's single-file layout): `store/incidents.rl` in this repo.
A `.rl` file has one opener at a time, so every command opens it, does its work and closes it.
The web server serializes access with a lock, opening read-only for questions and writable only
to save an investigation.
"""
from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import relate



def project_root(pkg_parent: Path | None = None) -> Path:
    """Where store/, data/ and auth.json live.

    $LDG_HOME if set; else the source checkout the package runs from (an editable install or
    `python -m ldg` in the repo); else, for a regular `pip install .`, the current directory.
    """
    if os.environ.get("LDG_HOME"):
        return Path(os.environ["LDG_HOME"]).expanduser().resolve()
    pkg_parent = pkg_parent or Path(__file__).resolve().parent.parent
    if (pkg_parent / "pyproject.toml").is_file():
        return pkg_parent
    return Path.cwd()


ROOT = project_root()
DEFAULT_STORE = ROOT / "store" / "incidents.rl"
_LOCK = threading.RLock()


class StoreMissing(RuntimeError):
    """The store file does not exist yet. The CLI turns it into an exit message, the web UI into an error reply."""


def store_path() -> Path:
    return Path(os.environ.get("LDG_STORE", DEFAULT_STORE))


@contextmanager
def connect(read_only: bool = False, path: Path | None = None) -> Iterator[relate.Connection]:
    p = path or store_path()
    if read_only and not p.exists():
        raise StoreMissing(f"no Relate store at {p}: run `ldg build` first")
    with _LOCK:
        conn = relate.connect(str(p), read_only=read_only)
        try:
            yield conn
        finally:
            conn.close()


def rows(conn: relate.Connection, query: str, params: dict | None = None) -> list[dict]:
    return [dict(r) for r in conn.execute(query, params or {}).fetchall()]


SCHEMA = [
    "CREATE CONSTRAINT service_name IF NOT EXISTS FOR (s:Service) REQUIRE s.name IS UNIQUE",
    "CREATE CONSTRAINT host_name IF NOT EXISTS FOR (h:Host) REQUIRE h.name IS UNIQUE",
    "CREATE CONSTRAINT release_id IF NOT EXISTS FOR (r:Release) REQUIRE r.id IS UNIQUE",
    "CREATE CONSTRAINT build_id IF NOT EXISTS FOR (b:Build) REQUIRE b.id IS UNIQUE",
    "CREATE CONSTRAINT deploy_id IF NOT EXISTS FOR (d:Deploy) REQUIRE d.id IS UNIQUE",
    "CREATE CONSTRAINT commit_sha IF NOT EXISTS FOR (c:Commit) REQUIRE c.sha IS UNIQUE",
    "CREATE CONSTRAINT sig_id IF NOT EXISTS FOR (s:ErrorSignature) REQUIRE s.id IS UNIQUE",
    "CREATE CONSTRAINT event_id IF NOT EXISTS FOR (e:LogEvent) REQUIRE e.id IS UNIQUE",
    "CREATE CONSTRAINT trace_id IF NOT EXISTS FOR (t:Trace) REQUIRE t.id IS UNIQUE",
    "CREATE CONSTRAINT incident_id IF NOT EXISTS FOR (i:Incident) REQUIRE i.id IS UNIQUE",
    "CREATE INDEX event_at IF NOT EXISTS FOR (e:LogEvent) ON (e.at)",
    "CREATE VECTOR INDEX sig_embedding IF NOT EXISTS FOR (s:ErrorSignature) ON (s.embedding) "
    "OPTIONS {indexConfig: {`vector.dimensions`: 256, `vector.similarity_function`: 'cosine'}}",
    "CREATE VECTOR INDEX incident_embedding IF NOT EXISTS FOR (i:Incident) ON (i.embedding) "
    "OPTIONS {indexConfig: {`vector.dimensions`: 256, `vector.similarity_function`: 'cosine'}}",
    "CREATE FULLTEXT INDEX event_message IF NOT EXISTS FOR (e:LogEvent) ON EACH [e.message]",
]
