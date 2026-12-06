# agentify

> agentify is an AI-powered Kubernetes operations platform for SRE and
> platform teams — it answers natural-language questions about cluster
> health, certificates, and service dependencies from live and mined data,
> diagnoses incidents by correlating signals into a root-cause narrative,
> proactively alerts on anomalies, and takes corrective action (cert
> renewal automatically, riskier actions only with human approval) —
> scaling across a fleet of clusters via lightweight per-cluster
> collectors reporting to a central hub.

## What it actually does, by use case

- **Answers natural-language ops questions instantly** — health,
  readiness, certificate expiry — via a deterministic fast path with zero
  model cost (Tier 1).
- **Diagnoses incidents by correlating signals** — pod health, restart
  trends, deploy history, logs — into one prioritized root-cause
  narrative, citing its evidence rather than guessing (Tier 2,
  Claude-powered).
- **Maps service dependencies with zero instrumentation** — mines
  who-calls-whom from existing logs across a fleet of clusters, including
  cross-cluster calls, and shows it as an explorable graph.
- **Watches clusters proactively** — detects anomalies on its own and
  pushes a diagnosed summary to on-call before anyone has to notice.
- **Takes action, but only with a human in the loop** — automatic cert
  renewal, and human-approved restart/scale/rollback for anything riskier.
- **Checks security posture** — NetworkPolicy, securityContext, TLS gaps —
  across the fleet.
- **Scales across many clusters from one place** — each cluster runs a
  small collector that pushes data to a central hub and relays on-demand
  live reads, so the fleet looks like one system to the operator.
- **Remembers** — a chat interface with history, cross-session "what's
  changed" drift detection, and semantic recall of similar past incidents,
  so repeat questions get sharper answers over time.

## How this repo is organized

- **`context-mesh/`** — the *design-time* brain: the policies, specs, and decisions that govern how the product behaves. **Read the relevant file here before implementing anything.**
- **`src/`** — the code that implements the policies and specs.

## Working agreement (for Claude)

1. **Before implementing a feature**, read its spec in `context-mesh/specs/` and any policy it depends on under `context-mesh/policies/`.
2. **Before changing storage, routing, or pod behavior**, read the five core policies (see below). These are the product's brain — do not silently deviate from them.
3. **When you make a hard-to-reverse or non-obvious decision**, write an ADR in `context-mesh/decisions/` (use the `_TEMPLATE.md`).
4. **Specs and policies are the source of truth.** If code and spec disagree, surface it — don't quietly "fix" one to match the other.
5. Prefer English-first: refine the spec/policy, then generate code from it.

## The core policies (the product's brain)

| Policy | Question it answers |
|--------|---------------------|
| [storage-strategy](context-mesh/policies/storage-strategy.md) | Given an event, *where & how* do we store it? |
| [pod-formation](context-mesh/policies/pod-formation.md) | When does a pod get born / split / merge / retire? |
| [refinement-loop](context-mesh/policies/refinement-loop.md) | How does query feedback reshape storage over time? |
| [correlation](context-mesh/policies/correlation.md) | How do we fan out & correlate across multiple pods? |
| [data-governance](context-mesh/policies/data-governance.md) | What data is allowed to leave our boundary to an external model, and how is it minimized? |

Routing logic lives in [_orchestrator.md](context-mesh/_orchestrator.md).
Domain terms live in [glossary.md](context-mesh/glossary.md).

## Tech stack

**Languages & Frameworks:**
- **Backend Core (Orchestrator + API):** Go 1.21+, using `net/http` and `gorilla/websocket`
- **Agent Layer (Claude reasoning):** Python 3.11+, FastAPI + Pydantic
- **Adapters (Integration workers):** Python 3.11+ (or Go for high-volume adapters)
- **Frontend (Ops + Admin UI):** TypeScript + React 18+, Vite build tool

**Data & Storage:**
- **Relational, Key-Value, and Vector:** a single AWS RDS PostgreSQL instance
  backs all three (Multi-AZ for production) — `current_state` (KV,
  latest-wins), `events` (relational, append-only), and pgvector for
  semantic search (`incident_embeddings`, `chat_query_embeddings`). Redis,
  Pinecone, and Weaviate were the original MVP plan; [ADR
  0010](context-mesh/decisions/0010-postgres-single-store.md) consolidated
  onto Postgres before any of the three were actually adopted — none is
  live today.
- **Time-Series / Logs:** also realized in the same Postgres `events` table
  ([ADR 0013](context-mesh/decisions/0013-temporal-data-in-postgres-events-table.md))
  — aliased store types, not separate engines. One narrow exception: a
  test-scoped OpenSearch domain for the P15 log-connector test harness
  ([ADR 0021](context-mesh/decisions/0021-log-platform-test-infra.md)), not
  a production log store.
- **Configuration:** AWS DynamoDB (pod registry, profiles, thresholds)
- **Secrets:** AWS Secrets Manager
- **Object Storage:** AWS S3 (pod-registry backups, cold data)

**Deployment & Infrastructure:**
- **Orchestration:** AWS EKS — one cluster; backend, agent, and the
  per-fleet-cluster Discovery collectors all run on it as Deployments. [ADR
  0017](context-mesh/decisions/0017-all-on-eks-topology.md) superseded the
  original ECS Fargate choice below. Frontend stays on S3 + CloudFront.
- **Load Balancing:** AWS Application Load Balancer (ALB)
- **Monitoring:** AWS CloudWatch (Logs, Metrics, Alarms) + X-Ray (optional)
- **IaC:** Terraform for AWS resource definitions
- **Containerization:** Docker (all services in containers)
- **API:** REST + WebSocket (for real-time chat)

**Key Dependencies:**
- **Go:** `gorilla/websocket`, `aws-sdk-go-v2`, `lib/pq` (PostgreSQL driver)
- **Python:** `fastapi`, `anthropic` (Claude SDK), `pydantic`, `boto3` (AWS
  SDK). `redis` and `sqlalchemy` are still in `requirements.txt` from the
  original design but are not imported anywhere in the agent today —
  vestigial, not a live dependency.
- **React:** `@tanstack/react-query` only — no state-management library or
  component kit has been adopted; components are hand-rolled with plain CSS.

**Third-party APIs:**
- Anthropic Claude API (with prompt caching for cost savings)
- Kubernetes API (via `client-go` or Python `kubernetes` library)
- AWS APIs (via SDK)

See [ADR 0004](context-mesh/decisions/0004-tech-stack-polyglot-go-python-typescript.md)
for the original polyglot-language rationale (still accurate) and [ADR
0017](context-mesh/decisions/0017-all-on-eks-topology.md) for the EKS
placement that superseded ADR 0004's ECS Fargate choice.

## Conventions

**Naming:**
- **Go:** CamelCase for exported, camelCase for unexported. Interfaces end in `-er` (e.g., `Orchestrator`, `Router`).
- **Python:** snake_case for functions/vars, PascalCase for classes. Pydantic models use `model_config` for validation.
- **TypeScript:** camelCase for functions/vars, PascalCase for types/interfaces/components.
- **Filenames:** lowercase with hyphens (e.g., `pod-registry.py`, `chat-handler.go`).

**Testing:**
- **Unit tests:** Every public function in `*_test.go` (Go) or `test_*.py` (Python). Target 70%+ coverage.
- **Integration tests:** Test orchestrator + pod interactions; mock external APIs (AWS, K8s, Claude).
- **E2E tests:** Full query flow from frontend → backend → pods → response. Run in staging environment.
- **Run tests before merge:** `make test` in each service directory.

**Logging:**
- **Format:** Structured JSON (CloudWatch-compatible). Levels: DEBUG, INFO, WARN, ERROR.
- **Go:** Use `log/slog` (Go 1.21+) with JSON handler.
- **Python:** Use `logging` with JSON formatter (or `structlog`).
- **React:** Console logs prefixed with `[agentify]`.
- **Always log:** request start/end (with latency), errors (with stack trace), state changes (integration added, pod split).
- **Never log:** secrets, API tokens, user PII. Use `***` masking if necessary.

**Error handling:**
- **Go:** explicit `if err != nil` checks; wrap errors with context (`fmt.Errorf("context: %w", err)`).
- **Python:** let exceptions propagate to FastAPI (returns 500); catch and log specific errors (e.g., K8s API timeout → log, return 503 "Service Unavailable").
- **Frontend:** catch promise rejections; show user-friendly error toast messages. Log to CloudWatch.
- **Never swallow errors:** if an error occurs, it must either be handled, logged, or returned to the user.

**Comments:**
- **Go:** start package comments with `// Package name:` and function comments with `// FunctionName does ...`.
- **Python:** use docstrings for functions and classes (one-liner for simple ones).
- **Comment the WHY, not the WHAT:** code is self-documenting; comment surprising design decisions, workarounds for bugs, or non-obvious invariants.
- **Example:** "// We cache queries for 1h because K8fy state is eventually consistent; shorter TTL creates thrashing."

**Configuration:**
- **Environment-based:** use `.env` (dev) or AWS Parameter Store (prod). Never hardcode secrets.
- **Go:** `Config` struct loaded from env at startup.
- **Python:** use `pydantic_settings.BaseSettings` for env-based config.
- **React:** `import.meta.env.VITE_*` for build-time vars; `.env.local` for dev.

**Deployment & Operations:**
- **All services containerized:** Docker images built and tagged per commit.
- **All deployments via Terraform:** no manual AWS console changes.
- **All configs externalized:** pod profiles, thresholds, integration settings → DynamoDB or Secrets Manager.
- **Health checks:** each service exposes `/health` endpoint (Go/Python); responds with service status + dependencies.
- **Graceful shutdown:** on SIGTERM, finish in-flight requests (up to 30s timeout) before exiting.

**Documentation:**
- **API:** OpenAPI/Swagger schema (auto-generated from Go handlers + Pydantic models).
- **Database:** schema diagram and ER relationships (in `docs/`).
- **Whole-system map:** `docs/architecture-map.html` — every component in one
  interactive map, with each of the 16 data flows traceable one at a time
  (endpoints, model-call cost and the governing ADR per flow). Self-contained;
  open it in a browser. Read this before proposing anything cross-cutting.
- **Deployment:** `docs/DEPLOYMENT.md` — step-by-step AWS setup and runbooks.
- **Operating the cluster:** `docs/CLOUDSHELL_RUNBOOK.md` — logs, in-cluster psql
  (RDS is in the VPC), port-forward, secrets, restarts. Verified commands.
- **Semantic memory:** `docs/SEMANTIC_MEMORY.md` — how diagnose conclusions are
  embedded (Voyage), stored (`incident_embeddings` + pgvector) and retrieved, why
  every failure mode is silent, and how to verify it is actually working.
- **Service dependencies:** `docs/SERVICE_DEPENDENCIES.md` — the Dependencies
  dashboard, asking for a graph in chat, the three miners behind it, the
  hostname-matching rule, and the eight reasons a namespace legitimately shows
  nothing. Two things to internalise before drawing any conclusion from the
  graph: every edge is evidence a caller *logged* a hostname, never an observed
  network flow; and `evidence_count` is how many scan cycles saw the call —
  confidence, not traffic volume.
- **Prompts:** `docs/PROMPT_LIFECYCLE.md` — prompts are data served from Langfuse,
  not code in the container. Editing `src/agent/k8fy/prompts.py` changes only the
  fallback; shipping a prompt change means publishing a candidate, gating it, and
  promoting a label. Read this before touching any prompt.
- **Code comments:** see above.

**Versioning & Releases:**
- **Semantic Versioning:** `MAJOR.MINOR.PATCH` (e.g., `0.1.0` for MVP, `1.0.0` for production).
- **Git commits:** conventional commits format (e.g., `feat: add K8fy health queries`, `fix: pod split race condition`).
- **Releases:** tag commit and build Docker images tagged with version.

See `ARCHITECTURE.md` for implementation details and code structure.

## graphify

This project has a knowledge graph at graphify-out/ with god nodes, community structure, and cross-file relationships.

Rules:
- When graphify-out/graph.json exists, run `graphify query "<question>"` before your first grep, search or source-file read for a codebase question, and put this rule in every subagent prompt that explores code. Read raw files only for lines the graph or an earlier read already located. Use `graphify path "<A>" "<B>"` for relationships and `graphify explain "<concept>"` for focused concepts. When the answer is under a Markdown heading, `graphify section "<heading>"` prints that section's text, so the .md need not be opened. These return a scoped subgraph, usually much smaller than GRAPH_REPORT.md or raw grep output.
- If graphify-out/wiki/index.md exists, use it for broad navigation instead of raw source browsing.
- Read graphify-out/GRAPH_REPORT.md only for broad architecture review or when query/path/explain do not surface enough context.
- After modifying code, run `graphify update .` to keep the graph current (AST-only, no API cost).
- A committed graphify-out/graph.json is rewritten whole on every build, so a large diff to it in a pull request is expected. Do not flag it as churn or suggest skipping the graph rebuild or its hooks.
