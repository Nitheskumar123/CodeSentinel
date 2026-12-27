# CodeSentinel — Autonomous Microservice Intelligence & Kubernetes AIOps

CodeSentinel is an **autonomous multi-agent code intelligence and Kubernetes observability platform**. It continuously monitors running Kubernetes pods every **2 minutes**, parses runtime exceptions and stack traces, routes each incident to the exact owning microservice repository, retrieves the relevant source code via **Hybrid Search (BM25 + Dense Vectors + AST Call Graph)**, and delivers root-cause explanations and `code_before` / `code_after` fix diffs through a live **FastAPI Operations Dashboard** and CLI.

---

## High-Level System Architecture

```text
+-----------------------------------------------------------------------------------+
|                        Kubernetes Cluster (Namespace: codesentinel)               |
|  +-----------------------------+              +--------------------------------+  |
|  | order-service Pod           |              | payment-service Pod            |  |
|  | labels: repo=order-service  |              | labels: repo=payment-service   |  |
|  +--------------+--------------+              +---------------+----------------+  |
+-----------------|---------------------------------------------|-------------------+
                  |  2-Minute Cron (MonitorScheduler)           |
                  +----------------------+----------------------+
                                         v
+-----------------------------------------------------------------------------------+
|                     Log Ingestion & Error Detection Pipeline                      |
|  1. KubernetesLogSource : Reads container + previous crash logs via K8s API       |
|  2. ErrorDetector       : Splits timestamped records, strips framework frames,    |
|                           computes deterministic SHA-1 error fingerprints         |
|  3. MonitorStore        : Persists cron runs, parsed pod log snapshots & incidents|
+----------------------------------------+------------------------------------------+
                                         |
                                         v
+-----------------------------------------------------------------------------------+
|                        Master Agent & Federated Routing                           |
|  • ErrorRouter  : pod-label (0 tokens) -> code-evidence (0 tokens) -> LLM         |
|  • RepoSelector : Collection selection across repos using BM25 IDF coverage,      |
|                   vector similarity, URL route matching, and session memory       |
|  • MasterAgent  : Parallel multi-repo execution & cross-service answer synthesis  |
+----------------------------------------+------------------------------------------+
                                         |
                                         v
+-----------------------------------------------------------------------------------+
|                      Sub-Agent Code Intelligence (Per Repo)                       |
|  • AstChunker (Tree-sitter Java) : Method-level chunking + compact file cards     |
|  • Hybrid Retriever (RRF)        : BM25Okapi + ChromaDB Vectors + File Priors     |
|  • Call-Graph Tracer (SQLite)    : Backward/forward BFS caller & HTTP route trace |
|  • RepoAgent                     : Sub-question decomposition & multi-hop lookup  |
+----------------------------------------+------------------------------------------+
                                         |
                                         v
+-----------------------------------------------------------------------------------+
|                   FastAPI Server & Real-Time Operations Dashboard                 |
|  • http://127.0.0.1:8000  (Incidents & Diffs | Live Pods & Logs | Cron | Chat)    |
+-----------------------------------------------------------------------------------+
```

---

## Repository Structure

```text
CodeSentinel/
├── k8s/                                 # Kubernetes manifests (Namespace, RBAC, Services)
│   ├── namespace.yaml
│   ├── rbac.yaml
│   ├── order-service.yaml
│   └── payment-service.yaml
└── master-agent/                        # Core AI Agent, Call Graph, Cron Monitor & UI
    ├── app/
    │   ├── agents/                      # BaseAgent, RepoAgent, AgentRegistry
    │   ├── callgraph/                   # AST call-graph indexer, SQLite store, BFS tracer
    │   ├── static/index.html            # Dark-mode AIOps Frontend Dashboard
    │   ├── chunker.py                   # Tree-sitter Java AST chunker
    │   ├── config.py                    # Pydantic settings (Groq, K8s, 120s cron)
    │   ├── error_detector.py            # Log record splitter & stack-trace compactor
    │   ├── error_router.py              # Pod-label / code-evidence / LLM error router
    │   ├── factory.py                   # Dependency wiring (AgentFactory)
    │   ├── k8s_logs.py                  # Kubernetes CoreV1Api pod log reader
    │   ├── master.py                    # MasterAgent (parallel chat, trace, monitor)
    │   ├── monitor.py                   # On-demand K8s scan & investigate
    │   ├── monitor_store.py             # SQLite persistence for logs, runs & incidents
    │   ├── retriever.py                 # Hybrid RRF (BM25 + ChromaDB) + multi-hop
    │   ├── scheduler.py                 # 2-minute background cron monitor
    │   ├── selector.py                  # Federated RepoSelector (collection selection)
    │   ├── server.py                    # FastAPI REST API + dashboard host
    │   └── vector_store.py              # ChromaDB + BM25Okapi index wrapper
    ├── tests/                           # Pytest unit test suite (54+ offline tests)
    ├── cli.py                           # Unified CLI entrypoint
    ├── eval_routing.py                  # Federated routing accuracy benchmark
    ├── repos.yaml                       # Monitored microservice repositories
    └── requirements.txt
```

---

## Setup & Installation

### 1. Python Environment (`master-agent`)

```powershell
cd master-agent
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

### 2. Environment Configuration

Copy `.env.example` to `.env` and set your Groq API key:

```powershell
copy .env.example .env
```

Key variables in `master-agent/.env`:
- `GROQ_API_KEY`: Your Groq API key
- `KUBE_NAMESPACE`: Target Kubernetes namespace (default: `codesentinel`)
- `MONITOR_INTERVAL_SECONDS`: Cron interval in seconds (default: `120`)

---

## Kubernetes Deployment

Deploy the namespace, RBAC (`codesentinel-monitor` ServiceAccount), and microservice pods:

```powershell
kubectl apply -f k8s/namespace.yaml
kubectl apply -f k8s/rbac.yaml
kubectl apply -f k8s/order-service.yaml
kubectl apply -f k8s/payment-service.yaml
kubectl get pods -n codesentinel
```

---

## Commands Reference

Run all commands from `master-agent/`:

### 1. Sync & Index Repositories
```powershell
# Initial full clone, AST chunking, embedding, and call-graph indexing
.venv\Scripts\python.exe cli.py sync

# Incremental sync (re-indexes only files changed since last commit)
.venv\Scripts\python.exe cli.py refresh

# Check memory status of all registered sub-agents
.venv\Scripts\python.exe cli.py status
```

### 2. Launch the Live 2-Minute Cron & Frontend Dashboard
```powershell
.venv\Scripts\python.exe cli.py serve --host 127.0.0.1 --port 8000
```
Then open **http://127.0.0.1:8000** in your browser to view:
- **Incidents & AI Solutions**: End-to-end pipeline trace, root cause, and `Code Before` / `Code After` diffs.
- **Pods & Parsed Logs**: Live Kubernetes pod status and color-coded parsed container logs.
- **2-Min Cron History**: Audit table of every scheduled/manual log scan.
- **Ask Master Agent**: Interactive Q&A routed across repositories.

### 3. Federated Routing & Multi-Agent Q&A
```powershell
# Test which repository a question routes to (and why) without spending LLM tokens
.venv\Scripts\python.exe cli.py route "How is the shipping cost worked out for a package?"

# Ask MasterAgent (auto-routes to one or both repos, synthesizes answer)
.venv\Scripts\python.exe cli.py chat "How does an order get paid for, end to end?"

# Interactive chat mode (with follow-up session memory)
.venv\Scripts\python.exe cli.py chat

# Ask a specific repo sub-agent directly
.venv\Scripts\python.exe cli.py ask payment-service "How does MultiStagePaymentProcessor handle FX holds?"
```

### 4. Call-Graph & Kubernetes CLI Tools
```powershell
# Backward BFS caller trace across all repos (Markdown or Mermaid)
.venv\Scripts\python.exe cli.py trace recordChargeback
.venv\Scripts\python.exe cli.py trace MultiStagePaymentProcessor#executeAuthorization --fmt mermaid

# Show call-graph stats and cross-service HTTP links
.venv\Scripts\python.exe cli.py graph

# Scan K8s pod logs once (no LLM) or run full AI investigation
.venv\Scripts\python.exe cli.py logs --minutes 10
.venv\Scripts\python.exe cli.py monitor --minutes 10
```

### 5. Run Tests & Routing Benchmark
```powershell
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe eval_routing.py
```

---

## Dashboard REST API Endpoints

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/` | Serves the interactive operations dashboard UI |
| `GET` | `/api/overview` | Cluster connectivity, 2-min cron countdown, incident counts, agent status |
| `GET` | `/api/pods` | Live Kubernetes pods in the configured namespace |
| `GET` | `/api/logs` | Latest parsed pod log snapshots |
| `GET` | `/api/incidents` | Detected error incidents with AI root cause & code fix diffs |
| `GET` | `/api/runs` | History of 2-minute cron and manual scan runs |
| `POST` | `/api/scan` | Trigger an immediate log scan and AI analysis cycle |
| `POST` | `/api/scheduler/toggle` | Pause or resume the 2-minute cron job |
| `POST` | `/api/incidents/{id}/resolve` | Mark an incident as resolved |
| `POST` | `/api/chat` | Ask MasterAgent a question from the dashboard |
