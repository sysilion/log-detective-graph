# log-detective-graph

**Ask why production broke. An agent walks a [Relate](https://relatedb.ai) graph of logs, traces, deploys, Jenkins builds and commits, from the alert to the commit behind it, everything else it broke, and the suspects it can rule out.**

![The web UI: the evidence chain from checkout's timeout back to payment's canary deploy, its commit, the rollback and a matching past postmortem](docs/screenshot.png)

```sh
git clone https://github.com/sysilion/log-detective-graph && cd log-detective-graph
python3 -m venv .venv && . .venv/bin/activate && pip install -e .
ldg compare        # flat log search vs. the graph walk, on the committed store (no key needed)
ldg serve          # web UI with the graph: http://127.0.0.1:8765
```

## Use case

It is 14:05 and the alert says **checkout is failing**. The evidence exists, but in five places: logs in Elasticsearch, deploys in Jenkins, changes in git, the service map in someone's head, and last quarter's postmortems in a wiki. A log search gives you counts. Here is what it shows for this incident (the sample data in this repo):

| Question | Flat log search (`ldg compare`, top half) | Graph walk in Relate (bottom half) |
| --- | --- | --- |
| What is checkout's error? | `payment call timed out after 3000ms` ×64 | same, plus: it is a **symptom** |
| Which error is the cause? | three services tie at 64 errors each | payment's `IdempotencyKeyFormatException` came first **in the same traces** as checkout's timeout and the gateway's 502 |
| Which deploy? | nearest one before the alert: `notification-deploy#77` (7 min) ❌ | `payment-service-deploy#418`, 46 s before the first error ✅ |
| Where? | — | only release `payment@2.14.0`, only on its canary hosts `prod-app-05/06`; never on `2.13.2` |
| Which change? | — | commit `e5ae26b` "Validate idempotency keys strictly: UUIDv7 only" (touches `IdempotencyValidator.java`) |
| What else broke? | — | api-gateway (502s) and **order-worker** (captures going to the DLQ), through a second signature from the same deploy |
| Red herrings? | Redis resets are in the top errors | Redis resets started a day earlier and share no trace with the symptom; the notification deploy has no path to it |
| Did it stop? | — | last error 14:31:21, then `#419` rolled payment back to 2.13.2 |
| Seen before? | text search for "timed out" finds an acme-pay latency postmortem ❌ | the symptom resembles that one, but the **root** matches `INC-2026-0914` (a validation change that broke callers), and its follow-up was a contract test |

Who it is for: the on-call engineer who has to answer "what broke, why, and what else is hit" in minutes, and the team that wants the answer (and the reasoning) kept for the next incident.

The relationships that matter: **error → trace → error** (who failed first), **error → release → build → commit → file → author**, **deploy → host / release replaced** (canary, rollback), **service → calls → service** (blast radius), **error ≈ past incident** (vector similarity) and **investigation → conclusions** (memory). None of these is a field in a log line; they only appear once the evidence is a graph.

## How it uses Relate

- **Mode: single file**, `store/incidents.rl`.
- **Why this mode:** an incident's evidence is a dossier you hand over. One `.rl` file can be committed (it is, in this repo), attached to a ticket, or opened straight from a URL with `relate --load`. The same file opens from Python (`relate-db`), from the `relate` CLI, and as an MCP server for any agent. It is durable (WAL plus snapshot), and the 1,640-node store opens in about 20 ms, so every command and every web request simply opens it, works, and closes it. In-memory would lose the graph when the process exits; a directory store would allow a reader beside a writer, which this app does not need.
- **What the graph models:**

```mermaid
graph LR
  LogEvent -- MATCHES --> ErrorSignature
  LogEvent -- IN_TRACE --> Trace
  LogEvent -- ON_HOST --> Host
  LogEvent -- FROM_RELEASE --> Release
  ErrorSignature -- OF --> Service
  ErrorSignature == CAUSES ==> ErrorSignature
  ErrorSignature -. STARTED_AFTER / STOPPED_AFTER .-> Deploy
  ErrorSignature -. SEEN_IN / SEEN_ON .-> Release & Host
  ErrorSignature -. RESEMBLES .-> Incident
  Deploy -- FROM_BUILD --> Build
  Deploy -- ROLLED_OUT / REPLACED --> Release
  Deploy -- TO_HOST --> Host
  Build -- PRODUCED --> Release
  Build -- INCLUDES --> Commit
  Person -- AUTHORED --> Commit
  Commit -- TOUCHES --> File
  Release -- OF --> Service
  Service -- CALLS --> Service
  Service -- RUNS_ON --> Host
  Service -- USES --> Resource
  Investigation -- FOUND_ROOT / BLAMES / SUSPECTS / RULED_OUT --> ErrorSignature & Deploy & Commit
```

Solid edges are loaded from the raw evidence. Dotted and thick edges are **derived inside Relate with Cypher** when the store is built ([`ldg/ingest.py`](ldg/ingest.py), `DERIVE`):

| Edge | How it is computed |
| --- | --- |
| `CAUSES {traces, hop}` | two signatures whose events share traces, the callee's (or same-service) event first, along a `CALLS` edge |
| `SEEN_IN` / `SEEN_ON` | which releases and hosts emit a signature, with counts |
| `STARTED_AFTER {gap_s}` | a signature first seen within an hour after a deploy of a release that emits it |
| `STOPPED_AFTER {gap_s}` | last seen within 10 minutes of a deploy that replaced that release (rollback) |
| `RESEMBLES {score}` | nearest past postmortem by **vector search** on the signature's embedding |

**Relate features used:** embedded Python client (`relate-db`), batched `UNWIND … MERGE` loading, uniqueness constraints, quantified path patterns (`-[:CAUSES]->+`, `->*`), `EXISTS { }` subqueries, temporal values and `duration.inSeconds`, a **vector index** with the `SEARCH` clause (also inside a `CALL (s) { … }` subquery, [`queries/06`](queries/06-similar-past-incidents.cypher)), a **full-text index** followed by graph hops (the agent's `search_logs` tool, hybrid retrieval), read-only opens, `cursor.graph()` for the web view, the `relate` CLI and `relate info`, and `relate serve --mcp` so other agents can query the dossier ([`.mcp.json`](.mcp.json)).

The investigation itself ([`ldg/investigate.py`](ldg/investigate.py)) is 16 Cypher statements: symptom → walk `CAUSES` upstream → release and host exclusivity → triggering deploy → change set → blast radius → callers at risk → other deploys and errors with no path to the symptom → resolution → similar postmortems → earlier investigations → one trace end to end. The web UI and `ldg investigate --cypher` show every statement with its rows.

## Setup and run

**Prerequisites:** Python 3.10 or newer and git, on macOS, Linux or Windows. That is all for the core: the committed store, the graph walk, the comparison and the web UI need **no API key and no network**. Optional: the [`relate` CLI](https://relatedb.ai/docs/get-started/install) to query the store directly, and an LLM key for the plain-language agent.

```sh
git clone https://github.com/sysilion/log-detective-graph && cd log-detective-graph
python3 -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -e .                                    # installs relate-db and the `ldg` command
```

(With [uv](https://docs.astral.sh/uv/) instead: `uv run ldg <command>` does the same with no manual venv.)

`ldg` finds `store/`, `data/` and `auth.json` in the checkout it runs from, which is what `pip install -e .` gives you. After a regular `pip install .` it uses the current directory instead; set `LDG_HOME` to point it at the project folder from anywhere.

First results, in order:

```sh
ldg investigate                 # graph-only investigation of the sample alert (checkout, 2026-12-03 14:05 UTC)
ldg investigate --cypher        # the same, printing each Cypher statement and its first rows
ldg compare                     # flat log search vs. the graph walk, side by side
ldg serve                       # web UI on http://127.0.0.1:8765 (Investigate / Ask / Flat search vs graph / Cypher console)
ldg ask "Why is checkout failing at 14:05 on Dec 3? What else is affected?"
ldg ask "Why are orders ending up in the DLQ?"
ldg ask "12월 3일 14:05에 checkout이 왜 실패했어?"
```

`ldg ask` without a key answers from the graph alone (it reads the service and time from the question). In the web UI, double-click a node to expand its neighbours and use **Save to graph** to write the conclusion back into the store.

### LLM keys (optional, for `ldg ask` and the Ask button)

The agent is an LLM with five graph tools (`investigate`, `cypher`, `search_logs`, `similar`, `overview`). Every claim it makes comes from a tool result on the Relate store.

| Provider | Model (default) | Cost | Where the key goes |
| --- | --- | --- | --- |
| Google Gemini (default) | `gemini-3.5-flash-lite` (override `LDG_GEMINI_MODEL`) | free tier | `GEMINI_API_KEY`, or `{"google": {"key": "…"}}` in `auth.json` |
| Groq (OpenAI-compatible) | `openai/gpt-oss-120b` (override `GROQ_MODEL`) | free tier | `GROQ_API_KEY`, or `{"groq": {"key": "…"}}` in `auth.json` |
| Any OpenAI-compatible API | `gpt-5-mini` (override `OPENAI_MODEL`, `OPENAI_BASE_URL`) | paid | `OPENAI_API_KEY`, or `{"openai": {"key": "…", "base_url": "…", "model": "…"}}` in `auth.json` |

`auth.json` sits in the project directory and is git-ignored: `cp auth.example.json auth.json`, then fill in one key. Pick a provider with `LDG_LLM=gemini|groq|openai|none` or `ldg ask --llm …`; the default (`auto`) uses the first one with a key. A free Gemini key: <https://aistudio.google.com/apikey>.

### Query the store without Python

With the [`relate` CLI](https://relatedb.ai/docs/get-started/install) (`curl -sSfL https://relatedb.ai/install.sh | bash`):

```sh
relate info -d store/incidents.rl
relate query -d store/incidents.rl --read-only < queries/01-why-is-checkout-failing.cypher
relate -d store/incidents.rl --read-only "MATCH p = (:ErrorSignature)-[:CAUSES]->+(:ErrorSignature) RETURN p"

# no clone at all: load the store straight from GitHub into memory
relate --load https://github.com/sysilion/log-detective-graph/raw/main/store/incidents.rl \
  "MATCH (s:ErrorSignature)-[x:STARTED_AFTER]->(d:Deploy) RETURN s.id, x.gap_s, d.id"
```

[`queries/`](queries) holds the investigation's key hops as standalone `.cypher` files (root cause, root → commit, release exclusivity, blast radius, ruled-out suspects, similar incidents, saved investigations).

### Hand the dossier to your own agent (MCP)

[`.mcp.json`](.mcp.json) registers `relate serve --mcp stdio --database store/incidents.rl --read-only`. Open this folder in Claude Code (or any MCP host that reads `.mcp.json`), approve the `incidents` server, and ask it anything about the incident: it gets Relate's `get_schema` and `read_cypher` tools on the same store.

### Rebuild, tests

```sh
ldg build                 # rebuild store/incidents.rl from data/sample (about 1 s)
ldg build --regen         # regenerate the synthetic data first (deterministic, seed 42)
ldg build --save-demo     # also save the demo investigation (as committed)
python -m unittest -v     # end-to-end tests on a temporary store
```

`ldg build` writes the new store next to the old one and swaps it in only when the build succeeded, so a failed build leaves the old store in place. A rebuild starts from the raw files: `Investigation` nodes saved into the old store are not carried over (`--save-demo` adds the demo one back). Log events from services or hosts missing from `topology.json` are kept and the build prints a warning; Jenkins builds without a `DEPLOYED_AT` parameter get no `Deploy` node.

`ldg serve` answers only its own page: on the default loopback address API requests must name a loopback `Host`, a cross-site `Origin` is always refused, and POST bodies must be JSON of at most 1 MiB.

## Where the data lives

| Path | What |
| --- | --- |
| [`store/incidents.rl`](store/incidents.rl) | **the persistent Relate store** (single-file layout, parquet codec): 1,639 nodes, 4,999 relationships, 14 indexes including 2 vector and 1 full-text, plus one saved `Investigation` |
| [`data/sample/logs/*.jsonl`](data/sample/logs) | 5,818 Elasticsearch hits in ECS shape (`_index`, `_id`, `_source`); WARN/ERROR events become `LogEvent` nodes |
| [`data/sample/jenkins-builds.json`](data/sample/jenkins-builds.json) | 7 Jenkins build records (`/job/<name>/<n>/api/json` shape) with parameters and git change sets |
| [`data/sample/topology.json`](data/sample/topology.json) | services, calls, hosts, placement, shared resources |
| [`data/sample/past-incidents.json`](data/sample/past-incidents.json) | 3 past postmortems (the agent's long-term memory) |

All data is **synthetic**, generated by [`ldg/sample.py`](ldg/sample.py) (the story is in its docstring). No real system, company or person is in it. `ldg build` writes the store; `ldg investigate --save`, `ldg ask --save` and the web UI's **Save to graph** add `Investigation` nodes to it; everything else opens it read-only.

## Project layout

```
ldg/ingest.py        raw evidence → Relate (UNWIND batches) + derived edges (Cypher)
ldg/investigate.py   the 16-step graph walk, saving conclusions, the subgraph for the UI
ldg/agent.py         LLM agent tools (investigate, cypher, search_logs, similar, overview) + graph-only fallback
ldg/llm.py           Gemini / OpenAI-compatible tool calling, standard library only
ldg/flat.py          the flat-search baseline used by `ldg compare`
ldg/web.py, static/  web UI (standard library HTTP server, vis-network)
ldg/sample.py        synthetic data generator
queries/             standalone Cypher for the relate CLI
store/incidents.rl   the Relate store
```

## Built with, reuse and AI disclosure

- **Started during the contest** (December 2026) as a new repository. It extends the idea of my earlier project [log-detective](https://github.com/sysilion/log-detective) (MIT, a flat log-search agent) with a graph. **Reused code:** the feature-hashing embedder in `ldg/embed.py` is adapted from `logdet/embed.py`, and the Gemini REST call pattern in `ldg/llm.py` follows `logdet/llm.py`. Everything else is new.
- **AI tools:** the code and documentation were written with **Claude Code** (Anthropic Claude Opus 5.5) as a pair programmer under my direction; I designed the scenario, reviewed and tested the result. At runtime the agent uses **Google Gemini** (`gemini-3.5-flash-lite`, free tier) or **Groq** (`openai/gpt-oss-120b`). The demo video was produced with my own [demo-video-kit](https://github.com/sysilion/demo-video-kit); its narration is synthesized with Microsoft Edge neural voices.
- **Third-party:** [Relate](https://github.com/relatedb/relate) `relate-db` 1.5.0 (Apache-2.0); [vis-network](https://github.com/visjs/vis-network) 9.1.9, vendored in `ldg/static/` (MIT / Apache-2.0). No other runtime dependencies.

## License

[MIT](LICENSE)
