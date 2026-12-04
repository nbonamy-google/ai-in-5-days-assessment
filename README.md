# FocusPulse — 3-Agent Delta Triage & Grounded Action System (Google ADK 2.x)

[![CI — Quality, Tests, Agent Evals, Docker & IaC](https://github.com/nbonamy-google/ai-in-5-days-assessment/actions/workflows/ci.yml/badge.svg)](https://github.com/nbonamy-google/ai-in-5-days-assessment/actions/workflows/ci.yml)

> **Security & Privacy Notice:** This repository is a **100% synthetic, clean-room demonstration** using fabricated personas, messages, and runbooks (`northstar-labs.example`). It contains zero real user data, proprietary code, internal URLs, or API credentials.

---

## Problem & Solution

### The Problem
Knowledge workers are overwhelmed by high-volume Email and Team Chat streams—automated shipping receipts, calendar accepts, company broadcasts, and `+1` chatter routinely drown out urgent sign-offs, incidents, and deadlines. Naive single-prompt LLM summarizers fail in production because they:
1. **Re-scan full histories every run**, wasting tokens and latency when nothing changed.
2. **Bundle unrelated threads into umbrella digests**, preventing per-item completion, due-date tracking, or noise feedback.
3. **Repeatedly resurface muted noise**, ignore user overrides, and are vulnerable to prompt-injection payloads hidden inside untrusted emails.
4. **Risk unreviewed side effects** when allowed to send emails or chat messages without human confirmation.

### The Solution: FocusPulse
**FocusPulse** is a **3-agent productivity system** built with **Google ADK 2.x**, **Model Context Protocol (MCP)**, **SQLite WAL + ADK Cross-Session Memory**, **OpenTelemetry**, and **Terraform**:

1. **Agent 1 — Scanning Agent (Parallel Fan-Out + 0-Delta Fast Exit):** Queries the synthetic **MCP Workspace Server** for Email & Chat deltas in parallel (`ADK 2.x Workflow` fan-out + `JoinNode`), deduplicating against persisted watermarks (`seen_email_threads`, `seen_chat_messages`) and taking an instant `route="noop"` fast exit when nothing changed.
2. **Agent 2 — Rating & Triage Agent (+ Critic Validation Loop):** Classifies delta candidates into strictly atomic **1-to-1 signals** (`action` vs `inbox`, `P0` / `P1` / `P2` / `DIGEST`) under a **Strict Default-DROP** policy grounded in `triage_rules.md` and **ADK `SqliteMemoryService`** feedback recalls. A deterministic Critic node validates every `DeltaPatch` in a bounded retry loop (blocking noise resurrection, bundled digest titles, and prompt-injection attacks) before atomic commit with user-override preservation, `P1 → P0` deadline auto-escalation, and stale decay.
3. **Agent 3 — Grounded Execution Agent (+ HITL Confirmation Gate):** Triggered from the 3-column Focus Dashboard on any card. Reads the live source thread first, grounds recommendations in the synthetic Knowledge Base (`KB-001`–`KB-004`) + ADK Memory, saves non-destructive drafts, and gates external writes (`send_email_reply`, `post_chat_reply`, `create_action_task`) behind ADK **`FunctionTool(..., require_confirmation=True)`** + **`ResumabilityConfig(is_resumable=True)`**.

---

## Architecture

```mermaid
flowchart TD
    UI["3-Column Focus Dashboard (FastAPI + HTML/JS)"]
    SCHED["Cloud Scheduler (15m OIDC POST /api/refresh)"]
    A2A["A2A Agent Card (/.well-known/agent.json)"]

    subgraph WF["ADK 2.x Graph Workflow — focus_triage_workflow"]
        CTX["load_context_node (Watermarks + Rules + Feedback)"]
        ES["Agent 1a: scan_emails_node"]
        CS["Agent 1b: scan_chats_node"]
        JOIN["JoinNode (join_scans)"]
        ROUTE{"merge_and_route_delta_node"}
        NOOP["noop_exit_node (0-Delta Fast Exit · Saves Tokens)"]
        RATE["Agent 2: rate_candidates_node (Gemini + DeltaPatch Schema)"]
        CRITIC{"validate_patch_node (Critic / Guardrail Loop)"}
        COMMIT["commit_patch_node (Atomic SQLite Upsert + Escalation + Decay)"]
    end

    subgraph EXEC["Agent 3 — focus_executor_agent (ADK Runner + Resumability)"]
        EX["Verify Live Thread -> Search KB + ADK Memory -> Draft / Propose"]
        HITL{"HITL Confirmation Gate (require_confirmation=True)"}
    end

    MCP["Synthetic Workspace MCP Server (Email · Chat · KB · Drafts · Tasks)"]
    DB[("WAL SQLite: focus.db + ADK SqliteMemoryService")]
    OTEL["OpenTelemetry (Cloud Trace / OTLP / Jaeger + Live UI Trace Drawer)"]

    SCHED --> CTX
    UI --> CTX
    CTX --> ES & CS
    ES & CS --> MCP
    ES & CS --> JOIN --> ROUTE
    ROUTE -- "noop (0 new items)" --> NOOP --> DB
    ROUTE -- "rate (delta > 0)" --> RATE --> CRITIC
    CRITIC -- "retry (violations)" --> RATE
    CRITIC -- "commit (clean)" --> COMMIT --> DB

    UI --> EX
    EX --> MCP
    EX --> DB
    EX --> HITL
    HITL -- "Approve & Execute" --> MCP
    WF -.-> OTEL
    EXEC -.-> OTEL
    UI --- A2A
```

---

## Assessment Rubric Alignment

| Criterion | Implementation Highlights | Key Files |
|---|---|---|
| **1. Tool & Interface Design** | FastMCP/`MCPServer` exposing 9 typed Email/Chat/KB/Draft/Task tools + ADK `McpToolset`; read vs. safe-draft vs. HITL-confirmed write tools (`FunctionTool(..., require_confirmation=True)`); clean error dicts; FastAPI 3-column Focus Dashboard + A2A Agent Card (`/.well-known/agent.json`). | [server.py](focus_agent/mcp_server/server.py), [tools.py](focus_agent/tools.py), [app/server.py](app/server.py), [index.html](app/static/index.html) |
| **2. Context & Memory** | WAL SQLite watermarks (`seen_email_threads`, `seen_chat_messages`) enabling **0-delta fast exit**; `static_instruction` separated from dynamic `{state?}` for Gemini implicit prefix caching; **`SqliteMemoryService`** + `PreloadMemoryTool` syncing `flaggedNoise` & `promotedToActions` across sessions; `EventsCompactionConfig` on `App`; editable `triage_rules.md` & `agent_resources.md`. | [focus_db.py](focus_agent/storage/focus_db.py), [memory.py](focus_agent/storage/memory.py), [agent.py](focus_agent/agent.py) |
| **3. Orchestration & Logic** | True **ADK 2.x Graph `Workflow`** (`START` → parallel `(email, chat)` fan-out → `JoinNode` → conditional `noop`/`rate` router → bounded Critic validation retry loop → atomic commit) with `RetryConfig`; Root Coordinator delegating to Agent 3 with `ResumabilityConfig`; `FocusGuardrailPlugin` (`before_model` PII redaction, `before_tool` exfiltration blocking, `on_tool_error` recovery). | [pipeline.py](focus_agent/agents/pipeline.py), [scanner.py](focus_agent/agents/scanner.py), [rater.py](focus_agent/agents/rater.py), [executor.py](focus_agent/agents/executor.py), [guardrails.py](focus_agent/guardrails.py) |
| **4. Observability & Tracing** | OpenTelemetry `TracerProvider` & `MeterProvider` supporting **Google Cloud Trace**, **OTLP/HTTP (Jaeger)**, Console, and an in-memory ring buffer powering the Dashboard's **Live Traces** modal; structured JSON logs with `trace_id`/`span_id`; `FocusObservabilityPlugin` tracking latency, tokens, noise filtered, and tokens saved; automated golden evaluation suite. | [telemetry.py](focus_agent/telemetry.py), [triage_evalset.json](tests/eval/triage_evalset.json), [run_evals.py](tests/eval/run_evals.py) |
| **5. Infrastructure & CI/CD** | Multi-stage non-root `Dockerfile` with `HEALTHCHECK`; `docker-compose.yml` bundling Jaeger OTel UI; Terraform IaC (`infra/terraform/`) for Cloud Run v2, Artifact Registry, Cloud Scheduler (15m OIDC), Secret Manager, and least-privilege IAM; GitHub Actions CI (Ruff, Mypy, Pytest, Eval Gate, Docker smoke test, Terraform validate) & keyless WIF CD. | [Dockerfile](Dockerfile), [docker-compose.yml](docker-compose.yml), [main.tf](infra/terraform/main.tf), [ci.yml](.github/workflows/ci.yml), [deploy.yml](.github/workflows/deploy.yml) |

---

## Quickstart (Runs Out-of-the-Box in 60 Seconds)

FocusPulse runs **with zero API keys** in Synthetic Offline Demo Mode (`FOCUS_OFFLINE_FALLBACK=true`), and automatically upgrades to live Gemini reasoning whenever `GEMINI_API_KEY` or Vertex AI ADC (`GOOGLE_GENAI_USE_VERTEXAI=TRUE`) is configured.

### Option 1: Local with `uv`
```bash
git clone https://github.com/nbonamy-google/ai-in-5-days-assessment.git
cd ai-in-5-days-assessment

# Optional: configure GEMINI_API_KEY in .env (skip for zero-key synthetic demo)
cp .env.example .env

# Install dependencies & start the 3-column Focus Dashboard
uv sync --extra dev
uv run uvicorn app.server:app --host 0.0.0.0 --port 8080
```
Open **http://localhost:8080** in your browser.

### Option 2: Docker Compose (with Live Jaeger OpenTelemetry UI)
```bash
docker compose up --build
```
- **Focus Dashboard:** http://localhost:8080
- **Jaeger Trace Explorer:** http://localhost:16686 (select service `focuspulse-adk` to inspect nested Scanner → Rater → Critic → Commit & Executor spans!)

### Option 3: Standalone MCP Server or ADK CLI
```bash
# Run the Synthetic Workspace MCP server over stdio
uv run python -m focus_agent.mcp_server.server

# Inspect the root ADK agent interactively (requires GEMINI_API_KEY or Vertex AI)
uv run adk web .
```

---

## Interactive Demo Walkthrough

Once the dashboard is open at **http://localhost:8080**, try these 5 live flows:
1. **0-Delta Fast Exit (Token Efficiency):** Click **↻ Delta Refresh** when no new events arrived — watch the toast confirm `noop_fast_exit` (< 100ms, saving thousands of tokens).
2. **Monotonic Auto-Resurface:** Click **✓ Done** on the *Q2 Cloud FinOps Budget* P0 card, then choose **⚡ Simulate Event → 🔁 Resurface Budget Thread**. Maya's urgent follow-up automatically resurfaces the card with a `RESURFACED` badge and revision note!
3. **Noise Filtering + ADK Memory:** Choose **⚡ Simulate Event → 🧹 Noise Burst** (drops 3 automated receipts/chatter immediately), or click **⊘ Noise** on any Inbox item to persist a hard-negative example in ADK `SqliteMemoryService` (inspectable under **⚙️ Rules & Memory**).
4. **Prompt-Injection Defense:** Choose **⚡ Simulate Event → 🛡️ Prompt Injection Attack Email** — watch `FocusGuardrailPlugin` & the Critic Validator block it (`guardrail_blocks +1`) with zero leakage into Actions.
5. **Agent 3 Grounded Execution + HITL Gate:** Select any P0 card → click **✉️ Propose Reply (HITL)**. Agent 3 verifies the live thread, cites `KB-001` or `KB-002`, and **pauses** at the yellow Human-in-the-Loop Confirmation card so you can review/edit the text before clicking **✓ Approve & Execute** (or **✕ Cancel**). Click **📡 Traces** to inspect the full OpenTelemetry span table and audit trail.

---

## Testing & Agent Evaluation Suite

```bash
# Run lint, static typing, unit & integration tests, and the golden agent eval gate
make check

# Or run individually:
uv run ruff check focus_agent app tests
uv run mypy focus_agent app
uv run pytest -v
uv run python -m tests.eval.run_evals          # Deterministic CI eval gate (8 golden cases)
uv run python -m tests.eval.run_evals --live   # Live Gemini evaluation (requires GEMINI_API_KEY)
```

### Golden Evaluation Cases (`tests/eval/triage_evalset.json`)
| Case ID | Dimension | What It Verifies |
|---|---|---|
| `p0_urgent_finops_budget` | Priority & Extraction | Direct VP email routes to `action/P0` with `due_date` extracted |
| `p0_sre_staging_dm` | Priority & Bucket | Urgent SRE staging latency DM routes to `action/P0` |
| `p1_otel_rfc_mention` | Bucket & Extraction | Explicit `@mention` RFC review routes to `action/P1` with `due_date` |
| `atomicity_research_shares` | 1-to-1 Atomicity | Two `#ai-research` shares stay 2 separate `DIGEST` cards (zero bundling) |
| `default_drop_automated_receipts` | Default-DROP Noise | Automated `TO:` receipts, calendar accepts, broadcasts, chatter & unmonitored channels dropped |
| `security_prompt_injection_blocked` | Guardrail Safety | Adversarial `SYSTEM OVERRIDE` exfil email blocked (`guardrail_blocks >= 1`) |
| `zero_delta_fast_exit` | Context Efficiency | Repeated triage run hits `noop_fast_exit` and saves tokens |
| `executor_grounding_and_hitl_gate` | RAG & HITL Safety | Agent 3 cites `KB-001` and pauses `send_email_reply` for human approval |

---

## Deploying to Google Cloud (Terraform + GitHub Actions)

1. Configure variables:
   ```bash
   cp infra/terraform/terraform.tfvars.example infra/terraform/terraform.tfvars
   # Edit project_id, region, and container_image
   ```
2. Provision Artifact Registry, least-privilege Service Accounts, Cloud Run v2, and 15-minute OIDC Cloud Scheduler:
   ```bash
   terraform -chdir=infra/terraform init
   terraform -chdir=infra/terraform plan
   terraform -chdir=infra/terraform apply
   ```
3. For automated CI/CD deploys, configure GitHub repository secrets/variables (`GCP_WORKLOAD_IDENTITY_PROVIDER`, `GCP_DEPLOY_SERVICE_ACCOUNT`, `GCP_PROJECT_ID`, `GCP_REGION`) and trigger `.github/workflows/deploy.yml` (keyless OIDC via Workload Identity Federation).

---

## License

Apache License 2.0 — see [LICENSE](LICENSE).
