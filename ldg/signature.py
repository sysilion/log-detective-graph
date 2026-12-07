"""Turn a log message into an error signature: variable parts (ids, numbers, keys) become placeholders."""
from __future__ import annotations

import hashlib
import re

_RULES = [
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), "<uuid>"),
    (re.compile(r"'[^']*'"), "'<str>'"),
    (re.compile(r"\b[0-9a-f]{12,}\b", re.I), "<hex>"),
    (re.compile(r"\b\d+(\.\d+)?(ms|s)\b"), "<dur>"),
    (re.compile(r"\b\d+\b"), "<n>"),
]


def template(message: str) -> str:
    out = message
    for rx, repl in _RULES:
        out = rx.sub(repl, out)
    return out.strip()


def signature_id(service: str, error_type: str, tmpl: str) -> str:
    return f"{service}:{error_type}:" + hashlib.sha1(tmpl.encode()).hexdigest()[:8]
