# Devpost submission draft

Copy these fields into the Devpost form. Nothing here has been submitted.

## Project name

log-detective-graph

## Tagline (short description)

Ask why production broke: an agent walks a Relate graph of logs, traces, deploys, Jenkins builds and commits from the alert to the commit behind it.

## Inspiration

When an alert fires, the evidence is already there, just not in one place: logs in Elasticsearch, deploys in Jenkins, changes in git, the service map in someone's head, old postmortems in a wiki. Log search tools are good at counting and filtering. They are bad at the questions on-call engineers actually ask: which error is the cause and which are symptoms, which deploy started it, which commit, what else is broken, and have we seen this before. Every one of those questions is a join across sources, and most of them follow a relationship that no single log line contains. I had built a flat log-search agent before ([log-detective](https://github.com/sysilion/log-detective)); this project asks what changes when the same evidence is a graph.

## What it does

log-detective-graph loads an incident's evidence into a single Relate file and investigates it.

- **Ingest:** Elasticsearch-style log hits (ECS JSON), Jenkins build records with their git change sets, the service topology and past postmortems become nodes: services, hosts, releases, builds, deploys, commits, files, people, error signatures, log events, traces and incidents.
- **Derive context inside Relate:** Cypher statements add the edges that a log index does not have. `CAUSES` links two error signatures when the callee's error came first in the same traces as the caller's. `STARTED_AFTER` / `STOPPED_AFTER` link an error to the deploy that preceded its first occurrence and to the rollback that ended it. `SEEN_IN` / `SEEN_ON` record which releases and hosts emit it. `RESEMBLES` links it to the nearest past postmortem by vector search.
- **Investigate:** "Why is checkout failing at 14:05?" runs 16 Cypher statements: find the symptom, walk `CAUSES` upstream to the root, check which releases and hosts emit it (only the canary), find the deploy that preceded it by 46 seconds, rank that build's commits, compute the blast radius (including order-worker's dead-letter queue, reached through a second signature from the same deploy), rule out the other deploy and the noisy Redis errors because no path links them to the symptom, find the rollback, and recall a similar past incident. It needs no LLM and no API key.
- **Ask:** an LLM agent (Gemini free tier by default) answers plain-language questions with five tools on the store: the investigation, read-only Cypher, full-text search over log messages followed by graph hops, vector similarity, and an overview. It also works without a key, from the graph alone.
- **Remember:** conclusions are written back as `Investigation` nodes linked to the root, the blamed deploy, the suspect commit and what was ruled out. The next investigation that reaches the same root says so.
- **See it:** a web UI draws the evidence subgraph (double-click to expand any node), shows every Cypher statement with its rows, a timeline, a side-by-side "flat search vs graph" comparison and a Cypher console.

On the sample incident, a flat log search shows three services tied at 64 errors and points at the nearest deploy before the alert, the notification service, which is the wrong one. The graph walk names payment's canary deploy, the commit that made the idempotency-key validator strict, the two other services it broke, the rollback, and the postmortem of a similar incident from September.

## How we built it

- **Relate** (`relate-db` 1.5.0, embedded in Python) in **single-file mode**: `store/incidents.rl` is committed in the repo. One file is the right shape for an incident dossier: you can attach it to a ticket, open it with `relate --load` straight from a GitHub URL, query it with the `relate` CLI, or hand it to any agent with `relate serve --mcp` (the repo ships an `.mcp.json`). The 1,640-node store opens in about 20 ms, so every command and web request opens it, works and closes it.
- Batched `UNWIND … MERGE` loading with uniqueness constraints; derived edges computed in Cypher with trace joins, temporal arithmetic (`duration.inSeconds`) and `EXISTS {}` subqueries; quantified path patterns (`-[:CAUSES]->+`) for root-cause and blast-radius walks.
- A **vector index** on error signatures and postmortems (`SEARCH … IN (VECTOR INDEX …)`, also inside a `CALL (s) { … }` subquery), with local feature-hashing embeddings so it works offline; a **full-text index** on log messages, followed by graph hops, for hybrid retrieval.
- Python standard library for everything else: the HTTP server, the Gemini and OpenAI-compatible tool-calling clients. vis-network (vendored) draws the graph.
- All data is synthetic and deterministic (`ldg build --regen`).

## Challenges we ran into

- Making the derived edges honest. `CAUSES` only counts a pair of signatures when they share traces, the callee's event comes first, and the services are connected by a `CALLS` edge (or are the same service), so correlation in time alone never creates a cause.
- Ruling suspects out is as useful as finding the cause. The investigation reports, for each other deploy and each noisy error in the window, that no path connects it to the symptom.
- Small free models write wrong Cypher for time comparisons (strings instead of `datetime()`). The schema brief now says so, and the `cypher` tool returns a hint when a time filter returns nothing.

## Accomplishments that we're proud of

- The core works with no key and no network, from a fresh clone, in three commands.
- The same `.rl` file serves the Python app, the `relate` CLI, a remote `--load` and an MCP agent.
- The investigation is transparent: every conclusion is a Cypher statement you can read and rerun.

## What we learned

Relate's embedded model fits agent tools well: no server to start, a store that is just a file, and Cypher features (quantified paths, `SEARCH` for vector and full text) that turn "follow the evidence" into one statement per hop.

## What's next

Live connectors (an Elasticsearch query, the Jenkins API, `git log`) in place of the sample files; OpenTelemetry spans as first-class `CALLS` evidence; pulling a production service map from Neo4j with `relate pull`.

## Built with

relate, relate-db, cypher, python, vis-network, gemini, groq

## Links

- Repository: https://github.com/sysilion/log-detective-graph (topics: `relate`, `relate-neo4j-hackathon`)
- Demo video: (owner: upload `demo/out/log-detective-graph/en-whiteboard-118s/log-detective-graph.mp4` as a public or unlisted YouTube video and paste the link)

## Relate capabilities used

- Embedded Python client `relate-db`, single-file `.rl` store committed in the repo
- Cypher: `UNWIND`/`MERGE` batch loading, uniqueness constraints, quantified path patterns, `EXISTS {}` and `CALL {}` subqueries, temporal functions
- Vector index and the `SEARCH` clause (signature ↔ postmortem similarity, `RESEMBLES` edges)
- Full-text index with `SEARCH`, then graph hops (hybrid retrieval in the agent's `search_logs` tool)
- Read-only opens, `cursor.graph()` for visualization
- `relate` CLI (`query`, `info`, `--load` from a GitHub URL) and `relate serve --mcp stdio` for external agents

## Third-party tools and AI disclosure

- **Reused code:** the feature-hashing embedder (`ldg/embed.py`) is adapted from my earlier MIT project [log-detective](https://github.com/sysilion/log-detective) (`logdet/embed.py`), and the Gemini REST pattern in `ldg/llm.py` follows its `logdet/llm.py`. Everything else was written during the contest period.
- **AI coding tools:** Claude Code (Anthropic Claude Opus 5.5) wrote most of the code and documentation as a pair programmer under my direction; I designed the scenario and reviewed and tested the result.
- **Runtime models:** Google Gemini `gemini-3.5-flash-lite` (free tier, default) or Groq `openai/gpt-oss-120b`; judges supply their own key in `auth.json` or `GEMINI_API_KEY` (see README, "LLM keys"). Everything except the Ask feature works without a key.
- **Libraries:** Relate / relate-db (Apache-2.0), vis-network 9.1.9 (MIT / Apache-2.0, vendored).
- **Video:** made with my own demo-video-kit; narration by Microsoft Edge neural text-to-speech (en-US-AndrewNeural); no third-party music or footage.
- **Data:** entirely synthetic, generated by `ldg/sample.py`.
