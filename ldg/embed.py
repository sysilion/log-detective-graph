"""Local feature-hashing embedder (no network, no key).

Reused from log-detective (github.com/sysilion/log-detective, logdet/embed.py, MIT, same author).
Log text is mostly lexical (exception names, hosts, routes), so hashed unigrams + bigrams
give useful similarity for "have we seen something like this before?" without a model.
"""
from __future__ import annotations

import hashlib
import math
import re

DIM = 256
_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_\-]{1,40}")
_CAMEL = re.compile(r"(?<=[a-z])(?=[A-Z])")


def tokens(text: str) -> list[str]:
    out: list[str] = []
    for tok in _TOKEN_RE.findall(text):
        out.append(tok.lower())
        parts = _CAMEL.split(tok)  # IdempotencyKeyFormatException -> idempotency key format exception
        if len(parts) > 1:
            out.extend(p.lower() for p in parts)
    return out


def embed(text: str, dim: int = DIM) -> list[float]:
    v = [0.0] * dim
    toks = tokens(text)
    feats = toks + [a + " " + b for a, b in zip(toks, toks[1:])]
    for f in feats:
        h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "little")
        v[h % dim] += 1.0 if (h >> 63) & 1 else -1.0
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]
