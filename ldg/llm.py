"""LLM backends with tool calling, standard library only.

Provider selection (`LDG_LLM`, default `auto`):
  gemini   Google Gemini API, free tier. Key: GEMINI_API_KEY, or {"google": {"key": "..."}} in auth.json.
           Model: LDG_GEMINI_MODEL (default gemini-3.5-flash-lite).
  openai   Any OpenAI-compatible Chat Completions API (OpenAI, Groq, OpenRouter, a local server).
           Key: OPENAI_API_KEY, or {"openai": {"key": "...", "base_url": "...", "model": "..."}} in auth.json.
           Base URL: OPENAI_BASE_URL (default https://api.openai.com/v1). Model: OPENAI_MODEL (default gpt-5-mini).
  groq     Shortcut for the OpenAI-compatible Groq API, free tier. Key: GROQ_API_KEY or {"groq": {"key": "..."}}.
           Model: GROQ_MODEL (default openai/gpt-oss-120b).
  none     No LLM: the graph-only report.
auto picks the first provider with a key, in the order gemini, groq, openai.

auth.json lives in the project directory ($LDG_HOME, see store.py; LDG_AUTH_FILE overrides the path) and is git-ignored.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .store import ROOT

GEMINI_DEFAULT = "gemini-3.5-flash-lite"
GEMINI_FALLBACKS = ["gemini-3.8-flash", "gemini-2.5-flash-lite"]


class LLMError(RuntimeError):
    pass


def auth(provider: str) -> dict:
    path = Path(os.environ.get("LDG_AUTH_FILE", ROOT / "auth.json"))
    try:
        entry = json.loads(path.read_text()).get(provider) or {}
        entry = entry if isinstance(entry, dict) else {"key": str(entry)}
        if not entry.get("key") or " " in entry["key"]:  # empty or the auth.example.json placeholder
            return {k: v for k, v in entry.items() if k != "key"}
        return entry
    except (OSError, ValueError):
        return {}


def post(url: str, body: dict, headers: dict, timeout: float = 120) -> dict:
    req = urllib.request.Request(url, json.dumps(body).encode(),
                                 {"content-type": "application/json", "user-agent": "log-detective-graph/0.1", **headers})
    where = url.split('?')[0]
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise LLMError(f"HTTP {e.code} from {where}: {e.read().decode(errors='replace')[:300]}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:  # DNS, refused, reset, timed out
        raise LLMError(f"no answer from {where}: {getattr(e, 'reason', None) or e}") from None
    except ValueError as e:  # not JSON (a proxy error page, a truncated body)
        raise LLMError(f"unreadable reply from {where}: {e}") from None


class Gemini:
    def __init__(self, key: str, model: str):
        self.key, self.model = key, model
        self.name = f"gemini:{model}"

    def run(self, system: str, user: str, tools: list[dict], call_tool, max_turns: int = 8, on_event=None) -> str:
        decls = [{"name": t["name"], "description": t["description"], "parameters": t["parameters"]} for t in tools]
        contents: list[dict] = [{"role": "user", "parts": [{"text": user}]}]
        for turn in range(max_turns):
            last = turn == max_turns - 1
            if last:
                contents.append({"role": "user", "parts": [{"text": "Tool budget used up. Answer now from the results you have."}]})
            res = self._generate({"systemInstruction": {"parts": [{"text": system}]}, "contents": contents,
                                  "tools": [{"functionDeclarations": decls}],
                                  "toolConfig": {"functionCallingConfig": {"mode": "NONE" if last else "AUTO"}},
                                  "generationConfig": {"temperature": 0.1}})
            cand = (res.get("candidates") or [{}])[0]
            content = cand.get("content") or {"role": "model", "parts": []}
            content.setdefault("role", "model")
            contents.append(content)  # keep thought signatures as returned
            calls = [p["functionCall"] for p in content.get("parts", []) if "functionCall" in p]
            if not calls:
                return "".join(p.get("text", "") for p in content.get("parts", []) if not p.get("thought")).strip()
            parts = []
            for c in calls:
                out = call_tool(c["name"], c.get("args") or {})
                if on_event:
                    on_event(c["name"], c.get("args") or {}, out)
                parts.append({"functionResponse": {"name": c["name"], "response": {"result": out}}})
            contents.append({"role": "user", "parts": parts})
        raise LLMError("the model did not finish within the turn limit")

    def _generate(self, body: dict) -> dict:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{{m}}:generateContent"
        models = [self.model] + [m for m in GEMINI_FALLBACKS if m != self.model]
        last: Exception | None = None
        for i, m in enumerate(models):
            try:
                res = post(url.format(m=m), body, {"x-goog-api-key": self.key})
                if m != self.model:
                    self.model, self.name = m, f"gemini:{m}"
                return res
            except LLMError as e:  # rate limited / overloaded / model gone: try the next free model
                last = e
                if not any(f"HTTP {c}" in str(e) for c in (404, 429, 500, 503)):
                    raise
                time.sleep(1.0 + i)
        raise last or LLMError("no Gemini model answered")


class OpenAICompat:
    def __init__(self, key: str, base_url: str, model: str, label: str = "openai"):
        self.key, self.base, self.model = key, base_url.rstrip("/"), model
        self.name = f"{label}:{model}"

    def run(self, system: str, user: str, tools: list[dict], call_tool, max_turns: int = 8, on_event=None) -> str:
        msgs: list[dict[str, Any]] = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        spec = [{"type": "function", "function": t} for t in tools]
        for turn in range(max_turns):
            last = turn == max_turns - 1
            if last:
                msgs.append({"role": "user", "content": "Tool budget used up. Answer now from the results you have."})
            res = post(self.base + "/chat/completions", {"model": self.model, "messages": msgs, "tools": spec,
                                                         "tool_choice": "none" if last else "auto"},
                       {"Authorization": f"Bearer {self.key}"})
            try:
                msg = res["choices"][0]["message"]
            except (KeyError, IndexError, TypeError):
                raise LLMError(f"reply without choices[0].message: {json.dumps(res, default=str)[:300]}") from None
            msgs.append({k: v for k, v in msg.items() if k in ("role", "content", "tool_calls")})
            if not msg.get("tool_calls"):
                return (msg.get("content") or "").strip()
            for tc in msg["tool_calls"]:
                fn = tc.get("function") or {}
                name = fn.get("name", "")
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                    if not isinstance(args, dict):
                        raise ValueError("arguments must be a JSON object")
                except ValueError as e:  # returned to the model so it can retry with valid arguments
                    args, out = {}, {"error": f"tool arguments are not a valid JSON object: {e}"}
                else:
                    out = call_tool(name, args)
                if on_event:
                    on_event(name, args, out)
                msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": json.dumps(out, default=str)[:12000]})
        raise LLMError("the model did not finish within the turn limit")


def get_llm(choice: str | None = None):
    choice = (choice or os.environ.get("LDG_LLM") or "auto").lower()
    if choice == "none":
        return None
    gkey = os.environ.get("GEMINI_API_KEY") or auth("google").get("key") or auth("gemini").get("key")
    if choice in ("auto", "gemini") and gkey:
        return Gemini(gkey, os.environ.get("LDG_GEMINI_MODEL", GEMINI_DEFAULT))
    qkey = os.environ.get("GROQ_API_KEY") or auth("groq").get("key")
    if choice in ("auto", "groq") and qkey:
        return OpenAICompat(qkey, "https://api.groq.com/openai/v1", os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b"), "groq")
    o = auth("openai")
    okey = os.environ.get("OPENAI_API_KEY") or o.get("key")
    if choice in ("auto", "openai") and okey:
        return OpenAICompat(okey, os.environ.get("OPENAI_BASE_URL") or o.get("base_url") or "https://api.openai.com/v1",
                            os.environ.get("OPENAI_MODEL") or o.get("model") or "gpt-5-mini")
    if choice != "auto":
        raise LLMError(f"LDG_LLM={choice} but no key found (see README: 'LLM keys')")
    return None
