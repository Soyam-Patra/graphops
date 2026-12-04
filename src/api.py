"""
FastAPI Backend for GraphOps.
Exposes endpoints to trigger multi-agent investigation, query graph topology,
and inspect real-time agent audit logs.
"""

import os
import time
import hmac
import hashlib
import json
import asyncio
import subprocess
import requests
from typing import Dict, Any, Optional, List
from fastapi import FastAPI, BackgroundTasks, Request, Query
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from src.agent_orchestrator import IncidentSwarmOrchestrator
from src.graph_tools import GraphTools
from src.agent_memory import AgentMemoryEngine
from scripts.seed_company_brain import seed_company_brain
from src.code_parser import CodebaseParser
from src.code_graph_seeder import CodebaseGraphSeeder
from src.code_tools import CodebaseTools
from src.github_watcher import GitHubWatcher
from src.sandbox_engine import SandboxEngine
from src.failure_analyzer import FailureAnalyzer, FailureEvidence
from src.recovery_engine import TargetedRecoveryEngine, RecoverySafetyError, DirtyWorkingTreeError, StalePatchError
from src.db_connection import repo_to_graph_name
from src.repo_registry import REPO_REGISTRY
from src.job_manager import JOB_MANAGER
from src.llm_engine import (
    is_llm_available,
    is_readonly_cypher,
    generate_cypher_from_nl,
    summarize_cypher_results,
)

app = FastAPI(title="GraphOps: Autonomous Multi-Agent SRE Swarm", version="1.0.0")

_DEFAULT_ORIGINS = [
    "https://graphops-29w6.onrender.com",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
    "http://localhost:8080",
    "http://127.0.0.1:8080",
]
_env_origins = os.getenv("GRAPHOPS_ALLOWED_ORIGINS", "").strip()
ALLOWED_ORIGINS = [o.strip() for o in _env_origins.split(",") if o.strip()] if _env_origins else _DEFAULT_ORIGINS

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key", "X-GitHub-Event", "X-Hub-Signature-256"],
)


@app.middleware("http")
async def api_key_auth_middleware(request: Request, call_next):
    """
    Enforces Bearer / X-API-Key authentication on mutating /api/ routes when
    GRAPHOPS_API_KEY is configured. Webhooks rely on HMAC-SHA256 verification instead.
    """
    configured_key = os.getenv("GRAPHOPS_API_KEY", "").strip()
    path = request.url.path
    if (
        configured_key
        and request.method in {"POST", "PUT", "PATCH", "DELETE"}
        and path.startswith("/api/")
        and path != "/api/github/webhook"
    ):
        provided = request.headers.get("X-API-Key", "").strip()
        if not provided:
            auth_hdr = request.headers.get("Authorization", "")
            if auth_hdr.lower().startswith("bearer "):
                provided = auth_hdr[7:].strip()
        if not provided or not hmac.compare_digest(provided, configured_key):
            return JSONResponse(
                status_code=401,
                content={"status": "UNAUTHORIZED", "error": "Missing or invalid API key."},
            )
    return await call_next(request)

# Mount static files directory
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
os.makedirs(STATIC_DIR, exist_ok=True)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

@app.get("/", response_class=HTMLResponse)
@app.get("/app", response_class=HTMLResponse)
@app.get("/minimal", response_class=HTMLResponse)
@app.get("/light", response_class=HTMLResponse)
async def serve_unified_app():
    """Serves the unified GraphOps product application shell."""
    index_file = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(index_file):
        return FileResponse(index_file)
    return "<h1>GraphOps Application Initializing...</h1>"

@app.get("/health")
async def health_check() -> Dict[str, Any]:
    """Lightweight health check for Render and monitoring probes."""
    return {"status": "ok", "service": "GraphOps", "version": "1.0.0"}

@app.get("/api/status")
async def get_system_status() -> Dict[str, Any]:
    """Returns FalkorDB connection status, node/edge counts, and active incidents."""
    try:
        tools = GraphTools()
        mem = AgentMemoryEngine()

        # Company Brain metrics
        n_res = tools.graph.query("MATCH (n) RETURN count(n)").result_set
        e_res = tools.graph.query("MATCH ()-[r]->() RETURN count(r)").result_set
        nodes = n_res[0][0] if n_res else 0
        edges = e_res[0][0] if e_res else 0

        # Memory Graph metrics
        ep_res = mem.graph.query("MATCH (ep:Episode) RETURN count(ep)").result_set
        episodes_count = ep_res[0][0] if ep_res else 0

        # Incidents
        inc_res = tools.graph.query("MATCH (i:Incident) RETURN i.id, i.title, i.status, i.severity").result_set
        incidents = [
            {"id": r[0], "title": r[1], "status": r[2], "severity": r[3]}
            for r in inc_res
        ]

        bottlenecks = tools.find_critical_bottlenecks()

        return {
            "status": "ONLINE",
            "falkordb_host": f"{tools.host}:{tools.port}",
            "browser_url": "http://localhost:3000",
            "company_brain_nodes": nodes,
            "company_brain_edges": edges,
            "persisted_episodes": episodes_count,
            "incidents": incidents,
            "top_bottlenecks": bottlenecks[:3]
        }
    except Exception as e:
        return {"status": "ERROR", "error": str(e)}

@app.post("/api/reset")
async def reset_graph(scenario: str = "bad_deployment"):
    """Resets and re-seeds the company brain with a chosen incident scenario."""
    await asyncio.to_thread(seed_company_brain, scenario=scenario)
    return {"status": "RESET_SUCCESS", "scenario": scenario, "message": f"Graph seeded with scenario '{scenario}'"}

@app.post("/api/run-swarm")
async def trigger_swarm(repo: Optional[str] = Query(default=None)) -> Dict[str, Any]:
    """Triggers the autonomous multi-agent triage and remediation swarm."""
    target_repo = _resolve_repo_id(repo)
    orchestrator = IncidentSwarmOrchestrator(repo=target_repo)
    return await asyncio.to_thread(orchestrator.run_investigation_and_mitigation)

@app.get("/api/episodes")
async def get_episodes(service_id: str = "auth-service"):
    """Recalls past episodes from FalkorDB's agent_memory_swarm."""
    mem = AgentMemoryEngine()
    episodes = mem.recall_episodes_for_service(service_id, limit=10)
    return {"service_id": service_id, "episodes": episodes}

@app.get("/api/memory/episodes")
async def get_all_memory_episodes():
    """Returns all persisted episodes across all services from agent_memory_swarm."""
    mem = AgentMemoryEngine()
    episodes = mem.get_all_episodes(limit=25)
    return {"total_episodes": len(episodes), "episodes": episodes}

@app.get("/api/memory/handoffs")
async def get_all_memory_handoffs():
    """Returns all multi-agent handoff tickets from agent_memory_swarm."""
    mem = AgentMemoryEngine()
    handoffs = mem.get_all_handoffs(limit=25)
    return {"total_handoffs": len(handoffs), "handoffs": handoffs}

@app.get("/api/graph-data")
async def get_graph_data() -> Dict[str, Any]:
    """
    Returns nodes and relationships from company_brain formatted for Vis.js canvas.
    """
    tools = GraphTools()
    node_query = "MATCH (n) RETURN id(n), labels(n), properties(n)"
    edge_query = "MATCH (a)-[r]->(b) RETURN id(a), id(b), type(r), properties(r)"

    n_res = tools.graph.query(node_query).result_set
    e_res = tools.graph.query(edge_query).result_set

    # Color palette for node categories
    color_map = {
        "Service": {"background": "#0284c7", "border": "#38bdf8", "highlight": "#0ea5e9"},      # Cyan
        "Database": {"background": "#7c3aed", "border": "#a855f7", "highlight": "#9333ea"},     # Purple
        "Team": {"background": "#d97706", "border": "#fbbf24", "highlight": "#f59e0b"},         # Amber
        "Engineer": {"background": "#059669", "border": "#34d399", "highlight": "#10b981"},     # Green
        "Incident": {"background": "#dc2626", "border": "#f87171", "highlight": "#ef4444"},     # Red
        "Commit": {"background": "#ea580c", "border": "#fb923c", "highlight": "#f97316"},       # Orange
        "Runbook": {"background": "#2563eb", "border": "#60a5fa", "highlight": "#3b82f6"}       # Blue
    }

    nodes = []
    for r in n_res:
        nid = r[0]
        label = r[1][0] if r[1] else "Entity"
        props = dict(r[2]) if r[2] else {}

        # Display name
        display_name = props.get("name") or props.get("id") or props.get("title") or props.get("sha") or f"Node-{nid}"
        if label == "Commit" and "sha" in props:
            display_name = f"Commit {props['sha'][:7]}"
        elif label == "Incident":
            display_name = f"{props.get('id', 'INC')} ({props.get('status', 'ACTIVE')})"

        # Check if incident is resolved to color it green
        node_colors = color_map.get(label, {"background": "#475569", "border": "#94a3b8", "highlight": "#64748b"})
        if label == "Incident" and props.get("status") == "RESOLVED":
            node_colors = {"background": "#059669", "border": "#34d399", "highlight": "#10b981"}

        tooltip_lines = [f"<b>Type:</b> {label}"]
        for k, v in props.items():
            tooltip_lines.append(f"<b>{k}:</b> {v}")
        tooltip = "<br>".join(tooltip_lines)

        nodes.append({
            "id": nid,
            "label": display_name,
            "group": label,
            "title": tooltip,
            "color": node_colors,
            "shape": "dot" if label != "Service" else "diamond",
            "size": 24 if label in ["Service", "Incident"] else 16,
            "font": {"color": "#ffffff", "face": "JetBrains Mono, monospace", "size": 11}
        })

    edges = []
    for r in e_res:
        from_id = r[0]
        to_id = r[1]
        rel_type = r[2]
        props = dict(r[3]) if r[3] else {}

        edge_color = "#334155" # Default slate
        if rel_type == "CALLS":
            edge_color = "#0ea5e9"
        elif rel_type == "DEPENDS_ON":
            edge_color = "#a855f7"
        elif rel_type == "AFFECTS":
            edge_color = "#f43f5e"
        elif rel_type == "TRIGGERED_BY":
            edge_color = "#fb923c"

        edges.append({
            "from": from_id,
            "to": to_id,
            "label": rel_type,
            "color": {"color": edge_color, "highlight": "#38bdf8"},
            "arrows": "to",
            "font": {"color": "#94a3b8", "size": 9, "align": "middle", "face": "JetBrains Mono, monospace"},
            "smooth": {"type": "curvedCW", "roundness": 0.15}
        })

    return {"nodes": nodes, "edges": edges}

class ChatRequest(BaseModel):
    question: str
    repo: Optional[str] = None

@app.post("/api/chat")
async def chat_with_company_brain(req: ChatRequest) -> Dict[str, Any]:
    """
    Translates Natural Language questions about the architecture or indexed codebase
    into read-only Cypher via Gemini (with keyword-router fallback), executes against
    FalkorDB, and summarizes the results.
    """
    target_repo = _resolve_repo_id(req.repo)
    q = req.question.strip().lower()

    # 1. Raw Cypher execution (strictly read-only)
    if q.startswith("match") or q.startswith("return"):
        cypher = req.question.strip()
        ok, reason = is_readonly_cypher(cypher)
        if not ok:
            return {"question": req.question, "cypher": cypher, "error": f"Blocked unsafe Cypher: {reason}"}
        try:
            use_codebase = any(tok in cypher for tok in (":Function", ":File", ":Repository", ":RecoveryAction")) or bool(req.repo)
            graph_handle = _make_codebase_tools(target_repo) if use_codebase else GraphTools()
            res = await asyncio.to_thread(graph_handle.graph.query, cypher)
            records = [list(r) for r in res.result_set]
            return {
                "question": req.question,
                "cypher": cypher,
                "target_graph": graph_handle.graph_name,
                "mode": "raw_cypher",
                "answer": f"Executed read-only Cypher query returning {len(records)} record(s).",
                "records": records
            }
        except Exception as e:
            return {"question": req.question, "cypher": cypher, "error": f"Cypher error: {str(e)}"}

    # 2. Schema-aware Gemini NL -> Cypher
    if is_llm_available():
        try:
            nl_res = await asyncio.to_thread(generate_cypher_from_nl, req.question, target_repo)
            cypher = nl_res["cypher"]
            target_graph = nl_res["target_graph"]
            graph_handle = _make_codebase_tools(target_repo) if target_graph == "codebase_graph" else GraphTools()
            db_res = await asyncio.to_thread(graph_handle.graph.query, cypher)
            records = [list(r) for r in db_res.result_set]
            answer = await asyncio.to_thread(summarize_cypher_results, req.question, cypher, records)
            return {
                "question": req.question,
                "cypher": cypher,
                "target_graph": graph_handle.graph_name,
                "mode": "llm_nl_to_cypher",
                "model": nl_res["model"],
                "explanation": nl_res.get("explanation", ""),
                "answer": answer,
                "records": records,
            }
        except Exception as llm_err:
            # Fall through gracefully to keyword router if LLM translation/execution fails
            pass

    # 3. Deterministic Keyword-Routing Fallback
    try:
        tools = GraphTools()
        if any(k in q for k in ["on call", "oncall", "who is on call", "responder"]):
            cypher = """
            MATCH (e:Engineer)-[:ON_CALL_FOR]->(t:Team)
            RETURN e.name AS engineer, e.email AS email, e.role AS role, t.name AS team, t.slack AS slack
            """
            res = await asyncio.to_thread(tools.graph.query, cypher)
            records = [list(r) for r in res.result_set]
            roster_str = ", ".join([f"**{r[0]}** ({r[2]}) for *{r[3]}* on `{r[4]}`" for r in records])
            answer = f"Currently active on-call engineers:\n{roster_str}" if records else "No on-call engineers found."

        elif any(k in q for k in ["bottleneck", "single point", "failure", "centrality"]):
            cypher = """
            MATCH (s:Service)
            OPTIONAL MATCH (s)<-[i:CALLS]-(u:Service)
            OPTIONAL MATCH (s)-[o:CALLS]->(d:Service)
            WITH s, count(DISTINCT u) AS in_deg, count(DISTINCT d) AS out_deg
            RETURN s.name AS service, s.tier AS tier, in_deg, out_deg, (in_deg + out_deg) AS total_connections
            ORDER BY total_connections DESC
            """
            res = await asyncio.to_thread(tools.graph.query, cypher)
            records = [list(r) for r in res.result_set]
            if records:
                top = records[0]
                answer = f"The primary architectural choke point is **{top[0]}** ({top[1]}) with **{top[4]} total connections** (calls {top[3]} services, called by {top[2]})."
            else:
                answer = "No service bottlenecks found."

        elif any(k in q for k in ["database", "db", "storage", "postgres", "cockroach", "redis"]):
            cypher = """
            MATCH (s:Service)-[r:DEPENDS_ON]->(db:Database)
            RETURN s.name AS service, db.name AS database, db.engine AS engine, r.mode AS access_mode
            """
            res = await asyncio.to_thread(tools.graph.query, cypher)
            records = [list(r) for r in res.result_set]
            items = "\n".join([f"- `{r[0]}` depends on **{r[1]}** ({r[2]}) in `{r[3]}` mode" for r in records])
            answer = f"Company Datastore Dependencies:\n{items}" if records else "No database dependencies found."

        elif any(k in q for k in ["team", "teams", "owner", "owns", "ownership"]):
            cypher = """
            MATCH (t:Team)-[:OWNS]->(s:Service)
            RETURN t.name AS team, t.slack AS slack, collect(s.name) AS owned_services
            """
            res = await asyncio.to_thread(tools.graph.query, cypher)
            records = [list(r) for r in res.result_set]
            items = "\n".join([f"- **{r[0]}** (`{r[1]}`): {', '.join(r[2])}" for r in records])
            answer = f"Engineering Team Ownership:\n{items}" if records else "No team ownership edges found."

        elif any(k in q for k in ["commit", "commits", "pr", "pull request", "git", "author"]):
            cypher = """
            MATCH (c:Commit)-[:AUTHORED_BY]->(e:Engineer)
            MATCH (c)-[:DEPLOYED_TO]->(s:Service)
            RETURN c.sha AS sha, c.message AS message, e.name AS author, s.name AS service
            """
            res = await asyncio.to_thread(tools.graph.query, cypher)
            records = [list(r) for r in res.result_set]
            items = "\n".join([f"- Commit `{r[0]}` by **{r[2]}** deployed to *{r[3]}*: \"{r[1]}\"" for r in records])
            answer = f"Recent Git Deployments:\n{items}" if records else "No recent deployment commits found."

        elif any(k in q for k in ["runbook", "runbooks", "sop", "procedure", "mitigation"]):
            cypher = """
            MATCH (r:Runbook)
            RETURN r.id AS id, r.title AS title, r.automatedAction AS action, r.steps AS steps
            """
            res = await asyncio.to_thread(tools.graph.query, cypher)
            records = [list(r) for r in res.result_set]
            items = "\n".join([f"- **{r[0]}**: {r[1]} (Action: `{r[2]}`)" for r in records])
            answer = f"Available Operational Runbooks:\n{items}" if records else "No runbooks found."

        else:
            cypher = """
            MATCH (s:Service)-[r:CALLS]->(target:Service)
            RETURN s.name AS caller, target.name AS callee, r.protocol AS protocol, r.avgRps AS rps
            """
            res = await asyncio.to_thread(tools.graph.query, cypher)
            records = [list(r) for r in res.result_set]
            answer = f"Active service call-chain topology with {len(records)} API dependencies."

        return {
            "question": req.question,
            "cypher": cypher.strip(),
            "target_graph": tools.graph_name,
            "mode": "keyword_fallback",
            "answer": answer,
            "records": records
        }
    except Exception as e:
        return {"question": req.question, "mode": "keyword_fallback", "error": str(e)}

# =========================================================================
# Codebase Intelligence & AST Call-Graph Endpoints
# =========================================================================

class CodebaseScanRequest(BaseModel):
    repo_path: str = "."
    repo: Optional[str] = None
    async_mode: bool = False

class BlastRadiusRequest(BaseModel):
    function_name: str
    max_hops: int = 4
    repo: Optional[str] = None

class RevertTicketRequest(BaseModel):
    function_name: str
    error_symptom: str = "Regression or incident detected in downstream service"
    repo: Optional[str] = None


def _resolve_repo_id(repo: Optional[str] = None) -> Optional[str]:
    """Resolves explicit repo param, falling back to active monitored repo if set."""
    if repo and repo.strip():
        return repo.strip()
    active_id = REPO_REGISTRY.get_active_repo_id()
    if active_id:
        return active_id
    monitored = ACTIVE_GITHUB_SESSION.get("monitored_repo") or {}
    return monitored.get("name")


def _make_codebase_tools(repo: Optional[str] = None) -> CodebaseTools:
    """Returns CodebaseTools scoped to the target repository graph (zero-arg when default)."""
    if repo and repo_to_graph_name(repo) != "codebase_graph":
        return CodebaseTools(repo=repo)
    return CodebaseTools()


def _make_codebase_seeder(repo: Optional[str] = None) -> CodebaseGraphSeeder:
    """Returns CodebaseGraphSeeder scoped to the target repository graph (zero-arg when default)."""
    if repo and repo_to_graph_name(repo) != "codebase_graph":
        return CodebaseGraphSeeder(repo=repo)
    return CodebaseGraphSeeder()


def _make_github_watcher(repo: Optional[str] = None) -> GitHubWatcher:
    """Returns GitHubWatcher scoped to the target repository graph (zero-arg when default)."""
    if repo and repo_to_graph_name(repo) != "codebase_graph":
        return GitHubWatcher(repo=repo)
    return GitHubWatcher()


def _filter_and_paginate_graph(
    nodes: List[Dict[str, Any]],
    edges: List[Dict[str, Any]],
    limit: int = 120,
    offset: int = 0,
    file_prefix: Optional[str] = None,
    focus_node: Optional[str] = None,
    node_types: Optional[str] = None,
) -> Dict[str, Any]:
    """Applies node type, file path prefix, focus-node ego neighborhood, and offset/limit pagination."""
    total_nodes = len(nodes)
    total_edges = len(edges)
    filtered_nodes = list(nodes)

    if node_types:
        allowed_types = {t.strip().lower() for t in node_types.split(",") if t.strip()}
        if allowed_types:
            filtered_nodes = [n for n in filtered_nodes if str(n.get("group", "")).lower() in allowed_types]

    if file_prefix:
        prefix_lower = file_prefix.strip().lower()
        def _matches_prefix(n: Dict[str, Any]) -> bool:
            if n.get("group") == "Repository":
                return True
            meta = f"{n.get('file_path', '')} {n.get('title', '')} {n.get('label', '')}".lower()
            return prefix_lower in meta
        filtered_nodes = [n for n in filtered_nodes if _matches_prefix(n)]

    if focus_node:
        focus_lower = focus_node.strip().lower()
        seed_ids = {
            n["id"] for n in filtered_nodes
            if focus_lower in str(n.get("label", "")).lower() or focus_lower == str(n.get("id", "")).lower()
        }
        neighborhood_ids = set(seed_ids)
        for e in edges:
            if e.get("from") in seed_ids:
                neighborhood_ids.add(e.get("to"))
            if e.get("to") in seed_ids:
                neighborhood_ids.add(e.get("from"))
        filtered_nodes = [n for n in filtered_nodes if n["id"] in neighborhood_ids]

    filtered_count = len(filtered_nodes)
    safe_offset = max(0, offset)
    safe_limit = max(1, min(limit, 500))
    paged_nodes = filtered_nodes[safe_offset : safe_offset + safe_limit]
    visible_ids = {n["id"] for n in paged_nodes}
    visible_edges = [e for e in edges if e.get("from") in visible_ids and e.get("to") in visible_ids]

    return {
        "nodes": paged_nodes,
        "edges": visible_edges,
        "pagination": {
            "total_nodes": total_nodes,
            "filtered_nodes": filtered_count,
            "total_edges": total_edges,
            "returned_nodes": len(paged_nodes),
            "returned_edges": len(visible_edges),
            "offset": safe_offset,
            "limit": safe_limit,
            "has_more": (safe_offset + len(paged_nodes)) < filtered_count,
        },
    }

def _build_parsed_repo_snapshot(data: Dict[str, Any], repo_name_override: Optional[str] = None, repo_url: Optional[str] = None) -> Dict[str, Any]:
    """Builds overview metrics, bottlenecks, and Vis.js graph nodes/edges from CodebaseParser output."""
    repo_name = repo_name_override or data.get("repository") or "repository"
    files = data.get("files", [])
    functions = data.get("functions", [])
    calls = data.get("calls", [])
    commits = data.get("commits", [])

    # Compute in-degree bottlenecks from parsed calls
    func_by_name: Dict[str, Dict[str, Any]] = {}
    for fn in functions:
        func_by_name.setdefault(fn["name"], fn)

    in_degree: Dict[str, int] = {}
    for c in calls:
        callee = c.get("callee_name")
        if callee in func_by_name:
            in_degree[callee] = in_degree.get(callee, 0) + 1

    sorted_bn = sorted(in_degree.items(), key=lambda x: x[1], reverse=True)[:4]
    bottlenecks = [
        {
            "function_name": name,
            "file": func_by_name[name].get("file", "src"),
            "in_degree": deg
        }
        for name, deg in sorted_bn
    ]

    latest_c = commits[0] if commits else {}
    latest_commit = {
        "sha": latest_c.get("sha") or "HEAD",
        "message": latest_c.get("message") or "Repository parsed",
        "date": latest_c.get("date") or "Recently indexed"
    }

    recent_commits = [
        {
            "sha": (c.get("sha") or "")[:7],
            "message": c.get("message") or "",
            "author": c.get("author") or "Unknown",
            "date": c.get("date") or ""
        }
        for c in commits[:6]
    ]
    top_files = [
        {"path": f.get("path", ""), "name": f.get("name", ""), "loc": f.get("lines_of_code", 0)}
        for f in sorted(files, key=lambda x: x.get("lines_of_code", 0), reverse=True)[:6]
    ]

    overview = {
        "status": "ONLINE",
        "repository": repo_name,
        "branch": "main",
        "last_synced": "Parsed from repository",
        "indexed_revision": latest_commit["sha"][:7],
        "latest_commit": latest_commit,
        "metrics": {
            "total_functions": len(functions),
            "total_files": len(files),
            "total_calls": len(calls),
            "total_commits": len(commits),
            "active_incidents": 0
        },
        "critical_bottlenecks": bottlenecks,
        "recent_commits": recent_commits,
        "top_files": top_files
    }

    # Build Vis.js graph (capped for responsive rendering)
    color_map = {
        "Function": {"background": "#8b5cf6", "border": "#a78bfa", "highlight": "#c084fc"},
        "File": {"background": "#0284c7", "border": "#38bdf8", "highlight": "#0ea5e9"},
        "Commit": {"background": "#ea580c", "border": "#fb923c", "highlight": "#f97316"},
        "Engineer": {"background": "#059669", "border": "#34d399", "highlight": "#10b981"},
        "Repository": {"background": "#db2777", "border": "#f472b6", "highlight": "#f43f5e"}
    }
    nodes = []
    edges = []

    repo_nid = f"repo::{repo_name}"
    nodes.append({
        "id": repo_nid,
        "label": repo_name,
        "group": "Repository",
        "title": f"Type: Repository\nname: {repo_name}",
        "color": color_map["Repository"],
        "shape": "diamond",
        "size": 22,
        "font": {"color": "#ffffff", "face": "JetBrains Mono, monospace", "size": 11}
    })

    files_subset = files[:250]
    file_paths = {f.get("path", "") for f in files_subset if f.get("path")}
    for f in files_subset:
        fpath = f.get("path", "unknown")
        fname = f.get("name") or os.path.basename(fpath) or fpath
        fnid = f"file::{fpath}"
        nodes.append({
            "id": fnid,
            "label": fname,
            "file_path": fpath,
            "group": "File",
            "title": f"Type: File\npath: {fpath}\nloc: {f.get('lines_of_code', 0)}",
            "color": color_map["File"],
            "shape": "box",
            "size": 15,
            "font": {"color": "#ffffff", "face": "JetBrains Mono, monospace", "size": 11}
        })
        edges.append({
            "from": repo_nid, "to": fnid, "label": "CONTAINS",
            "color": {"color": "#64748b", "highlight": "#c084fc"}, "arrows": "to",
            "font": {"color": "#94a3b8", "size": 9, "align": "middle", "face": "JetBrains Mono, monospace"}
        })

    funcs_subset = [fn for fn in functions if not fn.get("file") or fn.get("file") in file_paths][:600]
    func_ids = {fn.get("id") for fn in funcs_subset if fn.get("id")}
    func_name_to_id = {}
    for fn in funcs_subset:
        fn_id = fn.get("id") or f"func::{fn.get('name', 'unknown')}"
        fn_name = fn.get("name", "unknown")
        fn_file = fn.get("file", "")
        fn_line = fn.get("start_line", 1)
        func_name_to_id.setdefault(fn_name, fn_id)
        nodes.append({
            "id": fn_id,
            "label": fn_name,
            "file_path": fn_file,
            "group": "Function",
            "title": f"Type: Function\nname: {fn_name}\nfile: {fn_file}\nline: {fn_line}",
            "color": color_map["Function"],
            "shape": "dot",
            "size": 22,
            "font": {"color": "#ffffff", "face": "JetBrains Mono, monospace", "size": 11}
        })
        if fn_file:
            edges.append({
                "from": f"file::{fn_file}", "to": fn_id, "label": "DEFINES",
                "color": {"color": "#38bdf8", "highlight": "#c084fc"}, "arrows": "to",
                "font": {"color": "#94a3b8", "size": 9, "align": "middle", "face": "JetBrains Mono, monospace"}
            })

    seen_calls = set()
    for c in calls:
        cid = c.get("caller_func")
        callee_id = func_name_to_id.get(c.get("callee_name"))
        if cid in func_ids and callee_id and cid != callee_id and (cid, callee_id) not in seen_calls:
            seen_calls.add((cid, callee_id))
            edges.append({
                "from": cid, "to": callee_id, "label": "CALLS",
                "color": {"color": "#a855f7", "highlight": "#c084fc"}, "arrows": "to",
                "font": {"color": "#94a3b8", "size": 9, "align": "middle", "face": "JetBrains Mono, monospace"}
            })
            if len(seen_calls) >= 800:
                break

    seen_engs = set()
    for cm in commits[:10]:
        cm_id = f"commit::{cm['sha']}"
        nodes.append({
            "id": cm_id,
            "label": f"git {cm['sha'][:7]}",
            "group": "Commit",
            "title": f"Type: Commit\nsha: {cm['sha']}\nauthor: {cm['author']}\nmessage: {cm['message']}",
            "color": color_map["Commit"],
            "shape": "dot",
            "size": 15,
            "font": {"color": "#ffffff", "face": "JetBrains Mono, monospace", "size": 11}
        })
        eng_id = f"eng::{cm.get('email') or cm.get('author')}"
        if eng_id not in seen_engs:
            seen_engs.add(eng_id)
            nodes.append({
                "id": eng_id,
                "label": cm.get("author") or "Developer",
                "group": "Engineer",
                "title": f"Type: Engineer\nname: {cm.get('author')}\nemail: {cm.get('email')}",
                "color": color_map["Engineer"],
                "shape": "dot",
                "size": 15,
                "font": {"color": "#ffffff", "face": "JetBrains Mono, monospace", "size": 11}
            })
        edges.append({
            "from": cm_id, "to": eng_id, "label": "AUTHORED_BY",
            "color": {"color": "#34d399", "highlight": "#c084fc"}, "arrows": "to",
            "font": {"color": "#94a3b8", "size": 9, "align": "middle", "face": "JetBrains Mono, monospace"}
        })

    return {
        "name": repo_name,
        "url": repo_url,
        "local_path": data.get("repo_path"),
        "files_count": len(files),
        "functions_count": len(functions),
        "calls_count": len(calls),
        "commits_count": len(commits),
        "overview": overview,
        "graph": {"nodes": nodes, "edges": edges},
        "raw_calls": calls,
        "raw_functions": functions
    }

def _ingest_repository_sync(
    source: str,
    repo_name_override: Optional[str] = None,
    repo_url: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Shared synchronous repository parser + FalkorDB ingestion + RepoRegistry persistence.
    Runs safely inside worker threads (via asyncio.to_thread or JobManager).
    """
    parser = CodebaseParser(source)
    data = parser.parse_repository()
    repo_id = repo_name_override or data["repository"]
    snapshot = _build_parsed_repo_snapshot(data, repo_name_override=repo_id, repo_url=repo_url)

    falkordb_online = True
    falkordb_error = None
    stats: Dict[str, Any] = {}
    try:
        seeder = _make_codebase_seeder(repo_id)
        stats = seeder.ingest_codebase(data)
    except Exception as db_err:
        falkordb_online = False
        falkordb_error = str(db_err)

    snapshot["metrics"] = stats
    snapshot["falkordb_online"] = falkordb_online
    snapshot["overview"]["falkordb_online"] = falkordb_online
    if falkordb_error:
        snapshot["overview"]["falkordb_error"] = falkordb_error

    latest_sha = snapshot["overview"].get("indexed_revision", "HEAD")
    REPO_REGISTRY.upsert_repo(
        repo_id=repo_id,
        name=snapshot["name"],
        url=repo_url,
        local_path=snapshot["local_path"],
        last_sha=latest_sha,
        files_count=snapshot["files_count"],
        functions_count=snapshot["functions_count"],
        calls_count=snapshot["calls_count"],
        commits_count=snapshot["commits_count"],
        falkordb_online=falkordb_online,
        snapshot=snapshot,
    )
    ACTIVE_GITHUB_SESSION["monitored_repo"] = snapshot

    return {
        "data": data,
        "snapshot": snapshot,
        "stats": stats,
        "falkordb_online": falkordb_online,
        "falkordb_error": falkordb_error,
    }


@app.post("/api/codebase/scan")
async def scan_and_ingest_codebase(req: CodebaseScanRequest) -> Dict[str, Any]:
    """
    Parses any target Git repository's AST functions, calls, and commits,
    and seeds them into an isolated FalkorDB codebase graph.
    """
    try:
        repo_url = req.repo_path if req.repo_path.startswith(("http://", "https://", "git@")) else None
        if req.async_mode:
            job = JOB_MANAGER.submit(
                "scan",
                req.repo or req.repo_path,
                _ingest_repository_sync,
                req.repo_path,
                req.repo,
                repo_url,
            )
            return {"status": "QUEUED", "job_id": job["job_id"], "job": job}

        res = await asyncio.to_thread(_ingest_repository_sync, req.repo_path, req.repo, repo_url)
        data = res["data"]
        snapshot = res["snapshot"]
        return {
            "status": "SUCCESS",
            "repository": data["repository"],
            "graph_name": repo_to_graph_name(req.repo or data["repository"]),
            "repo_path": data["repo_path"],
            "falkordb_online": res["falkordb_online"],
            "falkordb_error": res["falkordb_error"],
            "metrics": res["stats"],
            "overview": snapshot["overview"],
            "parsed_summary": {
                "files": len(data["files"]),
                "functions": len(data["functions"]),
                "calls": len(data["calls"]),
                "commits": len(data["commits"]),
            },
        }
    except Exception as e:
        return {"status": "ERROR", "error": str(e)}


@app.get("/api/codebase/repos")
async def list_indexed_repositories() -> Dict[str, Any]:
    """Lists all indexed repositories and their isolated FalkorDB graph names."""
    repos = await asyncio.to_thread(REPO_REGISTRY.list_repos)
    return {
        "status": "SUCCESS",
        "active_repo": REPO_REGISTRY.get_active_repo_id(),
        "repos": repos,
    }


@app.delete("/api/codebase/repos/{repo_id:path}")
async def delete_indexed_repository(repo_id: str) -> Dict[str, Any]:
    """Deletes an indexed repository's isolated graph and registry record."""
    return await asyncio.to_thread(REPO_REGISTRY.delete_repo, repo_id)


@app.get("/api/jobs")
async def list_background_jobs(limit: int = Query(default=20, ge=1, le=100)) -> Dict[str, Any]:
    """Lists recent background indexing/verification jobs."""
    return {"status": "SUCCESS", "jobs": JOB_MANAGER.list_recent(limit=limit)}


@app.get("/api/jobs/{job_id}")
async def get_background_job_status(job_id: str) -> Dict[str, Any]:
    """Returns execution status and summary for a background job."""
    job = JOB_MANAGER.get(job_id)
    if not job:
        return {"status": "NOT_FOUND", "job_id": job_id}
    if job["status"] == "COMPLETED" and isinstance(job.get("result"), dict):
        snap = job["result"].get("snapshot") or {}
        return {
            "job_id": job["job_id"],
            "job_type": job["job_type"],
            "target": job["target"],
            "status": job["status"],
            "created_at": job["created_at"],
            "started_at": job["started_at"],
            "finished_at": job["finished_at"],
            "falkordb_online": job["result"].get("falkordb_online"),
            "overview": snap.get("overview"),
        }
    return job


@app.get("/api/codebase/graph")
async def get_codebase_graph_data(
    repo: Optional[str] = Query(default=None),
    limit: int = Query(default=120, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    file_prefix: Optional[str] = Query(default=None),
    focus_node: Optional[str] = Query(default=None),
    node_types: Optional[str] = Query(default=None),
) -> Dict[str, Any]:
    """
    Extracts paginated/filtered nodes and relationships from the target repository's
    FalkorDB graph (or cached AST snapshot when DB is offline) for Vis.js.
    """
    target_repo = _resolve_repo_id(repo)
    try:
        tools = _make_codebase_tools(target_repo)
        node_query = "MATCH (n) RETURN id(n), labels(n), properties(n)"
        edge_query = "MATCH (a)-[r]->(b) RETURN id(a), id(b), type(r), properties(r)"

        n_res = await asyncio.to_thread(lambda: tools.graph.query(node_query).result_set)
        e_res = await asyncio.to_thread(lambda: tools.graph.query(edge_query).result_set)

        color_map = {
            "Function": {"background": "#8b5cf6", "border": "#a78bfa", "highlight": "#c084fc"},
            "File": {"background": "#0284c7", "border": "#38bdf8", "highlight": "#0ea5e9"},
            "Commit": {"background": "#ea580c", "border": "#fb923c", "highlight": "#f97316"},
            "Engineer": {"background": "#059669", "border": "#34d399", "highlight": "#10b981"},
            "Repository": {"background": "#db2777", "border": "#f472b6", "highlight": "#f43f5e"}
        }

        nodes = []
        for r in n_res:
            nid = r[0]
            label = r[1][0] if r[1] else "Entity"
            props = dict(r[2]) if r[2] else {}

            display_name = props.get("name") or props.get("id") or props.get("sha") or f"Node-{nid}"
            if label == "Commit" and "sha" in props:
                display_name = f"git {props['sha'][:7]}"

            tooltip_lines = [f"Type: {label}"]
            for k, v in props.items():
                if k not in ["docstring"]:
                    tooltip_lines.append(f"{k}: {v}")
            tooltip = "\n".join(tooltip_lines)

            nodes.append({
                "id": nid,
                "label": display_name,
                "file_path": props.get("file") or props.get("path") or "",
                "group": label,
                "title": tooltip,
                "color": color_map.get(label, {"background": "#475569", "border": "#94a3b8", "highlight": "#64748b"}),
                "shape": "diamond" if label == "Repository" else ("box" if label == "File" else "dot"),
                "size": 22 if label in ["Repository", "Function"] else 15,
                "font": {"color": "#ffffff", "face": "JetBrains Mono, monospace", "size": 11}
            })

        edges = []
        for r in e_res:
            from_id = r[0]
            to_id = r[1]
            rel_type = r[2]

            edge_color = "#334155"
            if rel_type == "CALLS":
                edge_color = "#a855f7"
            elif rel_type == "DEFINES":
                edge_color = "#38bdf8"
            elif rel_type == "CONTAINS":
                edge_color = "#64748b"
            elif rel_type == "MODIFIED":
                edge_color = "#fb923c"
            elif rel_type == "AUTHORED_BY":
                edge_color = "#34d399"

            edges.append({
                "from": from_id,
                "to": to_id,
                "label": rel_type,
                "color": {"color": edge_color, "highlight": "#c084fc"},
                "arrows": "to",
                "font": {"color": "#94a3b8", "size": 9, "align": "middle", "face": "JetBrains Mono, monospace"}
            })

        paged = _filter_and_paginate_graph(
            nodes, edges,
            limit=limit, offset=offset,
            file_prefix=file_prefix, focus_node=focus_node, node_types=node_types,
        )
        paged["falkordb_online"] = True
        paged["graph_name"] = repo_to_graph_name(target_repo)
        return paged
    except Exception as e:
        snap = REPO_REGISTRY.get_snapshot(target_repo) or ACTIVE_GITHUB_SESSION.get("monitored_repo") or {}
        if snap.get("graph"):
            g = snap["graph"]
            paged = _filter_and_paginate_graph(
                g.get("nodes", []), g.get("edges", []),
                limit=limit, offset=offset,
                file_prefix=file_prefix, focus_node=focus_node, node_types=node_types,
            )
            paged["falkordb_online"] = False
            paged["falkordb_error"] = str(e)
            paged["graph_name"] = repo_to_graph_name(target_repo)
            return paged
        return {"nodes": [], "edges": [], "falkordb_online": False, "error": str(e)}

@app.post("/api/codebase/blast-radius")
async def analyze_function_blast_radius(req: BlastRadiusRequest) -> Dict[str, Any]:
    """Calculates multi-hop blast radius for a given function."""
    target_repo = _resolve_repo_id(req.repo)
    try:
        tools = _make_codebase_tools(target_repo)
        return await asyncio.to_thread(tools.calculate_function_blast_radius, req.function_name, req.max_hops)
    except Exception as e:
        snap = REPO_REGISTRY.get_snapshot(target_repo) or ACTIVE_GITHUB_SESSION.get("monitored_repo") or {}
        raw_calls = snap.get("raw_calls")
        raw_funcs = snap.get("raw_functions") or []
        if raw_calls is not None:
            fn_lookup = {fn.get("id"): fn for fn in raw_funcs}
            reverse_adj: Dict[str, List[Dict[str, Any]]] = {}
            for c in raw_calls:
                callee = c.get("callee_name")
                caller_id = c.get("caller_func")
                if callee and caller_id:
                    reverse_adj.setdefault(callee, []).append(c)

            visited = {req.function_name}
            queue = [(req.function_name, 0)]
            impacted = []
            affected_files = set()
            while queue:
                curr_name, depth = queue.pop(0)
                if depth >= req.max_hops:
                    continue
                for edge in reverse_adj.get(curr_name, []):
                    caller_fn = fn_lookup.get(edge.get("caller_func"), {})
                    caller_name = caller_fn.get("name") or str(edge.get("caller_func", "")).split("::")[-1]
                    caller_file = caller_fn.get("file") or edge.get("caller_file", "src")
                    if caller_name and caller_name not in visited:
                        visited.add(caller_name)
                        affected_files.add(caller_file)
                        impacted.append({
                            "function_name": caller_name,
                            "file": caller_file,
                            "hops": depth + 1
                        })
                        queue.append((caller_name, depth + 1))

            return {
                "target_function": req.function_name,
                "total_impacted_functions": len(impacted),
                "total_affected_files": len(affected_files),
                "affected_files": sorted(affected_files),
                "impacted_functions": impacted,
                "falkordb_online": False
            }
        return {"error": str(e)}

@app.post("/api/codebase/revert-ticket")
async def generate_code_revert_ticket(req: RevertTicketRequest) -> Dict[str, Any]:
    """Automates Git author attribution and revert ticket creation."""
    target_repo = _resolve_repo_id(req.repo)
    try:
        tools = _make_codebase_tools(target_repo)
        return await asyncio.to_thread(tools.generate_revert_ticket, req.function_name, req.error_symptom)
    except Exception as e:
        return {"error": str(e)}

@app.get("/api/codebase/critical")
async def get_critical_functions(repo: Optional[str] = Query(default=None)) -> Dict[str, Any]:
    """Returns functions with highest call centrality in the codebase."""
    target_repo = _resolve_repo_id(repo)
    try:
        tools = _make_codebase_tools(target_repo)
        funcs = await asyncio.to_thread(tools.find_most_critical_functions, 10)
        return {"critical_functions": funcs}
    except Exception as e:
        return {"error": str(e)}

class ExecuteRevertRequest(BaseModel):
    commit_sha: str
    function_name: str
    ticket_id: Optional[str] = None
    human_approved: bool = False
    approver: str = "Developer"
    repo_path: Optional[str] = None
    repo: Optional[str] = None
    simulate_only: bool = False

@app.post("/api/codebase/execute-revert")
async def execute_code_revert(req: ExecuteRevertRequest):
    """
    Executes a human-approved Git revert action (or explicitly labeled simulation if no repo_path),
    updates FalkorDB graph state, and records recovery remediation in episodic memory.
    Enforces ADR-009 human-approval invariant on all invocations.
    """
    if not req.human_approved:
        return JSONResponse(
            status_code=403,
            content={
                "status": "APPROVAL_REQUIRED",
                "falkordb_mutated": False,
                "error": "Explicit human approval (human_approved=True) is required before executing revert actions.",
            },
        )

    def _run_revert() -> Dict[str, Any]:
        target_repo = _resolve_repo_id(req.repo)
        tools = _make_codebase_tools(target_repo)
        mem = AgentMemoryEngine()
        sha = req.commit_sha.strip()
        action_type = "SIMULATED_REVERT"
        exit_code = 0

        if req.repo_path and not req.simulate_only:
            abs_repo = os.path.abspath(req.repo_path)
            git_dir = os.path.join(abs_repo, ".git")
            git_base = [
                "git", "-c", "safe.directory=*",
                f"--git-dir={git_dir}", f"--work-tree={abs_repo}",
            ]
            dirty = subprocess.run(git_base + ["status", "--porcelain"], capture_output=True, text=True)
            if dirty.stdout.strip():
                raise DirtyWorkingTreeError("Working tree has uncommitted changes; aborting revert.")
            rev = subprocess.run(git_base + ["revert", "--no-edit", sha], capture_output=True, text=True)
            if rev.returncode != 0:
                subprocess.run(git_base + ["revert", "--abort"], capture_output=True, text=True)
                raise RuntimeError(f"git revert failed: {rev.stderr.strip() or rev.stdout.strip()}")
            test_res = subprocess.run(["python", "-m", "unittest", "discover", "tests/"], cwd=abs_repo, capture_output=True, text=True)
            exit_code = test_res.returncode
            if exit_code != 0:
                raise RuntimeError(f"Post-revert tests failed with exit code {exit_code}.")
            action_type = "GIT_REVERT"

        revert_query = """
        MERGE (c:Commit {sha: $sha})
        CREATE (r:RecoveryAction {
            action_id: $action_id,
            action_type: $action_type,
            target_commit: $sha,
            target_function: $function_name,
            approver: $approver,
            verified_exit_code: $exit_code,
            status: $status
        })
        CREATE (c)-[:REVERTED_BY]->(r)
        RETURN r.action_id
        """
        action_id = f"REV-{sha[:7]}-{int(time.time())}"
        status_label = "VERIFIED_PASSING" if action_type == "GIT_REVERT" else "SIMULATED_EXECUTED"
        tools.graph.query(revert_query, {
            "sha": sha,
            "action_id": action_id,
            "action_type": action_type,
            "function_name": req.function_name,
            "approver": req.approver,
            "exit_code": exit_code,
            "status": status_label,
        })

        try:
            tools.graph.query("""
            MATCH (i:Incident)
            WHERE i.failing_function = $function_name OR i.commit_sha = $sha
            SET i.status = 'RESOLVED', i.resolved_at = timestamp()
            """, {"function_name": req.function_name, "sha": sha})
        except Exception:
            pass

        mem.store_episode(
            incident_id=f"INC-CODE-{sha[:7]}",
            service_id=req.function_name,
            root_cause=f"Regression introduced in commit {sha}",
            action_taken=f"{action_type} on {sha} for function {req.function_name} (approved by {req.approver})",
            success=True,
            notes=f"Mitigation ticket {req.ticket_id or 'CODE-TICKET'} ({action_type})."
        )

        return {
            "status": "SUCCESS",
            "action_id": action_id,
            "action_type": action_type,
            "commit_reverted": sha,
            "function_name": req.function_name,
            "approver": req.approver,
            "verified_exit_code": exit_code,
            "state": "REVERTED" if action_type == "GIT_REVERT" else "SIMULATED_REVERT",
            "falkordb_mutated": True,
            "message": f"Executed {action_type} for commit {sha} (approved by {req.approver})."
        }

    try:
        return await asyncio.to_thread(_run_revert)
    except DirtyWorkingTreeError as dwe:
        return {"status": "SAFETY_VIOLATION", "error": str(dwe), "falkordb_mutated": False}
    except Exception as e:
        return {"status": "ERROR", "error": str(e), "falkordb_mutated": False}

@app.get("/api/codebase/overview")
async def get_codebase_overview(repo: Optional[str] = Query(default=None)) -> Dict[str, Any]:
    """Returns high-level metadata and metrics for the target or active indexed codebase."""
    target_repo = _resolve_repo_id(repo)
    if repo and repo.strip():
        REPO_REGISTRY.set_active_repo_id(repo.strip())
    try:
        tools = _make_codebase_tools(target_repo)
        monitored = REPO_REGISTRY.get_snapshot(target_repo) or ACTIVE_GITHUB_SESSION.get("monitored_repo") or {}

        def _query_overview():
            n_res = tools.graph.query("MATCH (f:Function) RETURN count(f)").result_set
            file_res = tools.graph.query("MATCH (f:File) RETURN count(f)").result_set
            call_res = tools.graph.query("MATCH ()-[r:CALLS]->() RETURN count(r)").result_set
            commit_res = tools.graph.query("MATCH (c:Commit) RETURN count(c)").result_set

            total_funcs = n_res[0][0] if n_res else 0
            total_files = file_res[0][0] if file_res else 0
            total_calls = call_res[0][0] if call_res else 0
            total_commits = commit_res[0][0] if commit_res else 0

            c_res = tools.graph.query("""
            MATCH (c:Commit)
            RETURN c.sha, c.message, c.date
            ORDER BY c.date DESC LIMIT 1
            """).result_set

            latest_commit = {
                "sha": c_res[0][0] if c_res and c_res[0][0] else "HEAD",
                "message": c_res[0][1] if c_res and c_res[0][1] else "Clean baseline release",
                "date": c_res[0][2] if c_res and c_res[0][2] else "Recently indexed"
            }

            inc_res = tools.graph.query("""
            MATCH (i:Incident)
            WHERE i.status = 'ACTIVE'
            RETURN count(i)
            """).result_set
            active_incidents = inc_res[0][0] if inc_res else 0

            bottlenecks = tools.find_most_critical_functions(limit=4)

            try:
                rc_res = tools.graph.query("""
                MATCH (c:Commit)
                OPTIONAL MATCH (c)-[:AUTHORED_BY]->(eng:Engineer)
                RETURN c.sha, c.message, c.date, eng.name
                ORDER BY c.date DESC LIMIT 6
                """).result_set
            except Exception:
                rc_res = []
            recent_commits = [
                {
                    "sha": (r[0] or "")[:7],
                    "message": r[1] or "",
                    "date": r[2] or "",
                    "author": r[3] or "Developer"
                }
                for r in rc_res
            ]
            return total_funcs, total_files, total_calls, total_commits, latest_commit, active_incidents, bottlenecks, recent_commits

        total_funcs, total_files, total_calls, total_commits, latest_commit, active_incidents, bottlenecks, recent_commits = await asyncio.to_thread(_query_overview)

        repo_name = target_repo or monitored.get("name") or "Soyam-Patra/graphops"
        return {
            "status": "ONLINE",
            "falkordb_online": True,
            "graph_name": repo_to_graph_name(target_repo),
            "repository": repo_name,
            "branch": "main",
            "last_synced": "Synchronized with FalkorDB",
            "indexed_revision": latest_commit["sha"][:7],
            "latest_commit": latest_commit,
            "metrics": {
                "total_functions": total_funcs,
                "total_files": total_files,
                "total_calls": total_calls,
                "total_commits": total_commits,
                "active_incidents": active_incidents
            },
            "critical_bottlenecks": bottlenecks,
            "recent_commits": recent_commits
        }
    except Exception as e:
        snap = REPO_REGISTRY.get_snapshot(target_repo) or ACTIVE_GITHUB_SESSION.get("monitored_repo") or {}
        if snap.get("overview"):
            fallback = dict(snap["overview"])
            fallback["falkordb_online"] = False
            fallback["falkordb_error"] = str(e)
            fallback["graph_name"] = repo_to_graph_name(target_repo)
            return fallback
        return {"status": "ERROR", "falkordb_online": False, "error": str(e)}

@app.get("/api/codebase/incidents")
async def get_codebase_incidents(repo: Optional[str] = Query(default=None)) -> Dict[str, Any]:
    """Returns real active and resolved CI/CD incidents from the repository's FalkorDB graph."""
    target_repo = _resolve_repo_id(repo)
    try:
        tools = _make_codebase_tools(target_repo)
        res = await asyncio.to_thread(lambda: tools.graph.query("""
        MATCH (i:Incident)
        RETURN i.id, i.failing_function, i.failing_file, i.error_message, i.commit_sha, i.pr_number, i.status, i.severity, i.timestamp, i.impacted_count
        ORDER BY i.timestamp DESC
        """).result_set)

        incidents = []
        for r in res:
            incidents.append({
                "id": r[0],
                "failing_function": r[1],
                "failing_file": r[2],
                "error_message": r[3],
                "commit_sha": r[4],
                "pr_number": r[5],
                "status": r[6] or "ACTIVE",
                "severity": r[7] or "HIGH",
                "timestamp": r[8],
                "impacted_count": r[9] or 0
            })

        return {"status": "SUCCESS", "incidents": incidents, "graph_name": repo_to_graph_name(target_repo)}
    except Exception as e:
        return {"status": "ERROR", "error": str(e), "incidents": []}

@app.get("/api/codebase/audit")
async def get_codebase_audit(repo: Optional[str] = Query(default=None)) -> Dict[str, Any]:
    """Returns audit trail of recovery actions and verification records from FalkorDB."""
    target_repo = _resolve_repo_id(repo)
    try:
        tools = _make_codebase_tools(target_repo)
        mem = AgentMemoryEngine()

        rec_res = await asyncio.to_thread(lambda: tools.graph.query("""
        MATCH (r:RecoveryAction)
        RETURN r.action_id, r.action_type, r.target_commit, r.target_function, r.status, r.verified_exit_code, r.tests_passed, r.timestamp
        ORDER BY r.timestamp DESC LIMIT 20
        """).result_set)

        recovery_actions = []
        for r in rec_res:
            recovery_actions.append({
                "action_id": r[0],
                "action_type": r[1] or "GIT_REVERT",
                "target_commit": r[2] or "HEAD",
                "target_function": r[3] or "N/A",
                "status": r[4] or "EXECUTED",
                "verified_exit_code": r[5] if r[5] is not None else 0,
                "tests_passed": r[6] if r[6] is not None else True,
                "timestamp": r[7] or "Just now"
            })

        episodes = await asyncio.to_thread(mem.get_all_episodes)

        return {
            "status": "SUCCESS",
            "graph_name": repo_to_graph_name(target_repo),
            "recovery_actions": recovery_actions,
            "episodes": episodes[:10]
        }
    except Exception as e:
        return {"status": "ERROR", "error": str(e), "recovery_actions": [], "episodes": []}

# =========================================================================
# GitHub Real-Time Webhook & CI/CD Watcher Endpoints
# =========================================================================

class GitHubSimulateRequest(BaseModel):
    event_type: str = "ci_failure" # 'push' or 'ci_failure'
    failing_function: str = "calculate_function_blast_radius"
    failing_file: str = "src/code_tools.py"
    error_message: str = "AttributeError: 'NoneType' object has no attribute 'result_set'"
    author: str = "Soyam"
    commit_sha: str = "86e6fd7"
    repo: Optional[str] = None

@app.post("/api/github/webhook")
async def receive_github_webhook(request: Request):
    """
    Receives and processes live GitHub Webhook events (push, pull_request, workflow_run).
    Verifies X-Hub-Signature-256 HMAC when GITHUB_WEBHOOK_SECRET is configured.
    """
    try:
        raw_body = await request.body()
        webhook_secret = os.getenv("GITHUB_WEBHOOK_SECRET", "").strip()
        signature_verified = False
        if webhook_secret:
            sig_header = request.headers.get("X-Hub-Signature-256", "").strip()
            if not sig_header.startswith("sha256="):
                return JSONResponse(
                    status_code=401,
                    content={"status": "UNAUTHORIZED", "error": "Missing or malformed X-Hub-Signature-256 header."},
                )
            expected_hex = hmac.new(webhook_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
            provided_hex = sig_header[len("sha256="):]
            if not hmac.compare_digest(expected_hex, provided_hex):
                return JSONResponse(
                    status_code=401,
                    content={"status": "UNAUTHORIZED", "error": "Invalid webhook HMAC signature."},
                )
            signature_verified = True

        event = request.headers.get("X-GitHub-Event", "push")
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        repo_full = (payload.get("repository") or {}).get("full_name") or (payload.get("repository") or {}).get("name")
        watcher = _make_github_watcher(repo_full)

        if event == "push":
            repo_meta = REPO_REGISTRY.get_repo(repo_full) if repo_full else None
            local_repo_path = (repo_meta or {}).get("local_path")
            res = await asyncio.to_thread(watcher.handle_push_event, payload, local_repo_path)
            after_sha = str(payload.get("after") or "")[:8]
            if after_sha and repo_full and repo_meta:
                REPO_REGISTRY.upsert_repo(
                    repo_id=repo_full,
                    name=repo_meta.get("name", repo_full),
                    url=repo_meta.get("url"),
                    local_path=local_repo_path,
                    last_sha=after_sha,
                    files_count=repo_meta.get("files_count", 0),
                    functions_count=repo_meta.get("functions_count", 0),
                    calls_count=repo_meta.get("calls_count", 0),
                    commits_count=repo_meta.get("commits_count", 0) + res.get("commits_ingested", 0),
                    falkordb_online=True,
                )
        elif event in ["workflow_run", "check_run", "ci_failure"]:
            res = await asyncio.to_thread(watcher.handle_ci_failure_event, payload)
        else:
            res = {"status": "IGNORED", "event": event, "message": f"Event '{event}' acknowledged."}

        if isinstance(res, dict):
            res["signature_verified"] = signature_verified
        return res
    except Exception as e:
        return {"status": "ERROR", "error": str(e)}

@app.post("/api/github/simulate")
async def simulate_github_event(req: GitHubSimulateRequest) -> Dict[str, Any]:
    """
    Simulates a live developer commit or CI/CD test failure directly from the web UI.
    """
    try:
        target_repo = _resolve_repo_id(req.repo)
        watcher = _make_github_watcher(target_repo)
        if req.event_type == "push":
            simulated_payload = {
                "repository": {"name": target_repo or "graphops"},
                "sender": {"login": req.author.lower()},
                "commits": [{
                    "id": f"{req.commit_sha}9999",
                    "message": f"feat: update {req.failing_function} logic in {req.failing_file}",
                    "author": {"name": req.author, "email": f"{req.author.lower()}@graphops.dev"},
                    "modified": [req.failing_file],
                    "added": []
                }]
            }
            return await asyncio.to_thread(watcher.handle_push_event, simulated_payload)
        else:
            simulated_payload = {
                "failing_function": req.failing_function,
                "failing_file": req.failing_file,
                "error_message": req.error_message,
                "commit_sha": req.commit_sha,
                "pr_number": 42
            }
            return await asyncio.to_thread(watcher.handle_ci_failure_event, simulated_payload)
    except Exception as e:
        return {"status": "ERROR", "error": str(e)}

# =========================================================================
# GitHub Account Authentication & Multi-Repo Monitoring Endpoints
# =========================================================================

class GitHubConnectRequest(BaseModel):
    username: Optional[str] = "Soyam-Patra"
    token: Optional[str] = None

class GitHubMonitorRepoRequest(BaseModel):
    repo_url: str
    repo_name: Optional[str] = None
    async_mode: bool = False
    register_webhook: bool = False
    webhook_url: Optional[str] = None

ACTIVE_GITHUB_SESSION: Dict[str, Any] = {
    "authenticated": False,
    "user": None,
    "repos": [],
    "monitored_repo": None
}

@app.post("/api/github/connect")
async def connect_github_account(req: GitHubConnectRequest) -> Dict[str, Any]:
    """
    Connects a user's GitHub account via Personal Access Token (PAT) or Public Username.
    Fetches user profile and their active repositories for 1-click monitoring.
    """
    global ACTIVE_GITHUB_SESSION
    headers = {"User-Agent": "GraphOps-Autonomous-Engine/1.0"}
    
    token_val = (req.token or "").strip() or os.getenv("GITHUB_TOKEN", "").strip()
    has_token = bool(token_val)
    if has_token:
        headers["Authorization"] = f"Bearer {token_val}"
        user_url = "https://api.github.com/user"
        repos_url = "https://api.github.com/user/repos?sort=updated&per_page=50"
    else:
        uname = req.username.strip() if req.username and req.username.strip() else "Soyam-Patra"
        user_url = f"https://api.github.com/users/{uname}"
        repos_url = f"https://api.github.com/users/{uname}/repos?sort=updated&per_page=50"

    try:
        user_resp = await asyncio.to_thread(requests.get, user_url, headers=headers, timeout=12)
        if user_resp.status_code != 200:
            err_msg = user_resp.json().get("message", "User not found") if user_resp.status_code in [401, 403, 404] else f"HTTP {user_resp.status_code}"
            return {"status": "ERROR", "message": f"GitHub API error: {err_msg}"}
        
        user_data = user_resp.json()
        repos_resp = await asyncio.to_thread(requests.get, repos_url, headers=headers, timeout=12)
        raw_repos = repos_resp.json() if repos_resp.status_code == 200 and isinstance(repos_resp.json(), list) else []

        cleaned_repos = []
        for r in raw_repos:
            if isinstance(r, dict):
                cleaned_repos.append({
                    "id": r.get("id"),
                    "name": r.get("name"),
                    "full_name": r.get("full_name"),
                    "html_url": r.get("html_url"),
                    "clone_url": r.get("clone_url"),
                    "description": r.get("description") or "No description provided.",
                    "language": r.get("language") or "Other",
                    "stars": r.get("stargazers_count", 0),
                    "forks": r.get("forks_count", 0),
                    "updated_at": r.get("updated_at"),
                    "default_branch": r.get("default_branch", "main")
                })

        user_profile = {
            "login": user_data.get("login"),
            "name": user_data.get("name") or user_data.get("login"),
            "avatar_url": user_data.get("avatar_url"),
            "html_url": user_data.get("html_url"),
            "public_repos": user_data.get("public_repos", len(cleaned_repos)),
            "bio": user_data.get("bio") or "GitHub Developer",
            "is_token_auth": has_token
        }

        ACTIVE_GITHUB_SESSION["authenticated"] = True
        ACTIVE_GITHUB_SESSION["user"] = user_profile
        ACTIVE_GITHUB_SESSION["repos"] = cleaned_repos
        await asyncio.to_thread(REPO_REGISTRY.save_session, True, user_profile, cleaned_repos)

        return {
            "status": "SUCCESS",
            "authenticated": True,
            "user": user_profile,
            "repos": cleaned_repos
        }
    except Exception as e:
        return {"status": "ERROR", "message": str(e)}

@app.get("/api/github/session")
async def get_github_session() -> Dict[str, Any]:
    """Returns the current linked GitHub user and monitored repository state."""
    if not ACTIVE_GITHUB_SESSION.get("authenticated"):
        persisted = await asyncio.to_thread(REPO_REGISTRY.load_session)
        if persisted and persisted.get("authenticated"):
            ACTIVE_GITHUB_SESSION["authenticated"] = True
            ACTIVE_GITHUB_SESSION["user"] = persisted.get("user")
            ACTIVE_GITHUB_SESSION["repos"] = persisted.get("repos", [])
    return ACTIVE_GITHUB_SESSION

@app.post("/api/github/disconnect")
async def disconnect_github_account() -> Dict[str, Any]:
    """Disconnects the active GitHub account session."""
    global ACTIVE_GITHUB_SESSION
    ACTIVE_GITHUB_SESSION = {
        "authenticated": False,
        "user": None,
        "repos": [],
        "monitored_repo": None
    }
    await asyncio.to_thread(REPO_REGISTRY.save_session, False, None, [])
    return {"status": "DISCONNECTED", "authenticated": False}

def _register_github_webhook_sync(repo_name: str, webhook_url: str) -> Dict[str, Any]:
    """Optionally registers a push/workflow_run webhook on GitHub when PAT & webhook_url are supplied."""
    token = ACTIVE_GITHUB_SESSION.get("token") or os.getenv("GITHUB_TOKEN") or None
    if not token:
        return {"registered": False, "reason": "No GitHub PAT configured in session or GITHUB_TOKEN env."}
    if "/" not in repo_name:
        return {"registered": False, "reason": "Repository name must be owner/repo to register a GitHub webhook."}
    hook_payload: Dict[str, Any] = {
        "name": "web",
        "active": True,
        "events": ["push", "workflow_run", "check_run"],
        "config": {
            "url": webhook_url,
            "content_type": "json",
            "insecure_ssl": "0",
        },
    }
    secret = os.getenv("GITHUB_WEBHOOK_SECRET", "").strip()
    if secret:
        hook_payload["config"]["secret"] = secret
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
    }
    resp = requests.post(
        f"https://api.github.com/repos/{repo_name}/hooks",
        json=hook_payload,
        headers=headers,
        timeout=8,
    )
    if resp.status_code in {200, 201}:
        return {"registered": True, "hook_id": resp.json().get("id"), "webhook_url": webhook_url}
    return {"registered": False, "status_code": resp.status_code, "reason": resp.text[:200]}


@app.post("/api/github/monitor-repo")
async def monitor_selected_repo(req: GitHubMonitorRepoRequest) -> Dict[str, Any]:
    """
    Ingests and monitors a GitHub repository in its own isolated FalkorDB graph namespace.
    Supports non-blocking async_mode=True (returns job_id for polling /api/jobs/{job_id}),
    and optional GitHub webhook registration when register_webhook=True + webhook_url is given.
    """
    try:
        if req.async_mode:
            job = JOB_MANAGER.submit(
                "monitor_repo",
                req.repo_name or req.repo_url,
                _ingest_repository_sync,
                req.repo_url,
                req.repo_name,
                req.repo_url,
            )
            return {"status": "QUEUED", "job_id": job["job_id"], "job": job}

        res = await asyncio.to_thread(_ingest_repository_sync, req.repo_url, req.repo_name, req.repo_url)
        snapshot = res["snapshot"]
        webhook_status: Optional[Dict[str, Any]] = None
        if req.register_webhook and req.webhook_url:
            repo_full = req.repo_name or snapshot["name"]
            webhook_status = await asyncio.to_thread(_register_github_webhook_sync, repo_full, req.webhook_url)

        return {
            "status": "SUCCESS",
            "graph_name": repo_to_graph_name(req.repo_name or snapshot["name"]),
            "falkordb_online": res["falkordb_online"],
            "falkordb_error": res["falkordb_error"],
            "webhook_registration": webhook_status,
            "overview": snapshot["overview"],
            "monitored_repo": {
                "name": snapshot["name"],
                "url": snapshot["url"],
                "local_path": snapshot["local_path"],
                "metrics": res["stats"],
                "files_count": snapshot["files_count"],
                "functions_count": snapshot["functions_count"],
                "calls_count": snapshot["calls_count"],
                "commits_count": snapshot["commits_count"]
            }
        }
    except Exception as e:
        return {"status": "ERROR", "message": str(e)}


class CodebaseSyncRequest(BaseModel):
    repo: Optional[str] = None
    pull: bool = True


@app.post("/api/codebase/sync")
async def sync_monitored_codebase(req: CodebaseSyncRequest) -> Dict[str, Any]:
    """
    Performs an incremental git diff sync (since last_sha) for a monitored repository
    and updates only changed/removed files in its FalkorDB AST graph.
    """
    try:
        target_repo = _resolve_repo_id(req.repo)
        repo_meta = REPO_REGISTRY.get_repo(target_repo)
        local_path = (repo_meta or {}).get("local_path") or "."
        since_sha = (repo_meta or {}).get("last_sha")
        watcher = _make_github_watcher(target_repo)
        sync_res = await asyncio.to_thread(
            watcher.sync_repository_from_git,
            local_path,
            since_sha,
            req.pull,
            target_repo,
        )
        if repo_meta and sync_res.get("current_sha"):
            REPO_REGISTRY.upsert_repo(
                repo_id=target_repo,
                name=repo_meta.get("name", target_repo),
                url=repo_meta.get("url"),
                local_path=local_path,
                last_sha=sync_res["current_sha"],
                files_count=repo_meta.get("files_count", 0),
                functions_count=repo_meta.get("functions_count", 0),
                calls_count=repo_meta.get("calls_count", 0),
                commits_count=repo_meta.get("commits_count", 0),
                falkordb_online=True,
            )
        return sync_res
    except Exception as e:
        return {"status": "ERROR", "error": str(e)}


@app.post("/api/alerts")
async def ingest_telemetry_alerts(request: Request, repo: Optional[str] = Query(default=None)) -> Dict[str, Any]:
    """
    Receives real observability alerts (Prometheus Alertmanager, Sentry, or generic JSON),
    maps them into persistent :Incident nodes in FalkorDB, and computes AST blast radius.
    """
    try:
        raw_body = await request.body()
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        target_repo = _resolve_repo_id(repo or payload.get("repo"))
        watcher = _make_github_watcher(target_repo)
        return await asyncio.to_thread(watcher.handle_alert_event, payload)
    except Exception as e:
        return {"status": "ERROR", "error": str(e)}

# =========================================================================
# Evidence-Based Diagnosis and Human-Approved Targeted Recovery Endpoints
# =========================================================================

class RecoveryDiagnoseRequest(BaseModel):
    repo_path: Optional[str] = "."
    failing_function: Optional[str] = "charge_card"
    failing_file: Optional[str] = "src/payment_gateway.py"
    traceback: Optional[str] = ""
    incident_id: Optional[str] = None

class RecoveryApplyRequest(BaseModel):
    repo_path: Optional[str] = "."
    ticket_id: Optional[str] = None
    patch_diff: Optional[str] = None
    affected_file: Optional[str] = None
    affected_function: Optional[str] = None
    candidate_commit_sha: Optional[str] = "HEAD"
    patch_summary: Optional[str] = "Targeted minimal patch"
    human_approved: bool = False
    approver: str = "Developer"
    test_command: Optional[str] = "python -m unittest discover tests/"

class RecoveryCancelRequest(BaseModel):
    ticket_id: str
    reason: Optional[str] = "Cancelled by developer"

@app.post("/api/recovery/diagnose")
async def diagnose_and_propose_recovery(req: RecoveryDiagnoseRequest) -> Dict[str, Any]:
    """
    Performs evidence-based failure localization, FalkorDB multi-hop blast radius,
    Git candidate commit analysis with exact diff hunks, and minimal targeted patch generation.
    Places ticket in 'AWAITING_APPROVAL' state.
    """
    def _run_diagnose() -> Dict[str, Any]:
        repo_path = os.path.abspath(req.repo_path or ".")
        failing_func = req.failing_function or "charge_card"
        failing_file = req.failing_file or "src/payment_gateway.py"
        inc_id = req.incident_id or f"INC-{int(time.time())}"

        trace_text = req.traceback or f"TypeError: unsupported operand type(s) for *: 'float' and 'NoneType'\n  File '{failing_file}', line 235, in {failing_func}\n    fee = amount * fee_multiplier"
        evidence = FailureAnalyzer.parse_traceback(
            traceback_text=trace_text,
            repository_id=os.path.basename(repo_path),
            test_command="python -m unittest discover tests/"
        )

        tools = _make_codebase_tools(_resolve_repo_id(None))
        blast_radius = tools.calculate_function_blast_radius(failing_func, max_hops=4)

        engine = TargetedRecoveryEngine()
        candidates = engine.identify_candidate_commits(
            repo_path=repo_path,
            suspected_file=failing_file,
            suspected_function=failing_func,
            failure_evidence=evidence
        )
        top_candidate = candidates[0] if candidates else {
            "sha": "HEAD", "full_sha": "HEAD", "author": "Developer",
            "message": "Recent commit", "confidence": "MEDIUM",
            "relevant_diff_hunk": "@@ -0,0 +1,10 @@",
            "why_suspected": "Suspected based on function call graph.",
            "reproducibility": "Historical environment cannot be reproduced.",
            "limitations": "Candidate identified via AST modification history."
        }

        patch_data = engine.generate_targeted_patch(
            repo_path=repo_path,
            suspected_file=failing_file,
            suspected_function=failing_func,
            candidate_commit=top_candidate,
            failure_evidence=evidence
        )

        mem = AgentMemoryEngine()
        ticket_id = mem.create_handoff_ticket(
            from_agent="TriageAgent",
            to_agent="RemediationAgent",
            incident_id=inc_id,
            service_id=f"{failing_file}::{failing_func}",
            diagnosis=f"Failure localized to {failing_func}. Suspect commit {top_candidate.get('sha')}.",
            recommended_action="APPLY_TARGETED_PATCH",
            status="AWAITING_APPROVAL",
            proposed_diff=patch_data.get("unified_diff", ""),
            candidate_commit=top_candidate.get("sha", "")
        )

        return {
            "status": "PROPOSED" if patch_data.get("safe_to_apply") else "MANUAL_REVIEW_REQUIRED",
            "incident_id": inc_id,
            "ticket_id": ticket_id,
            "failure_evidence": evidence.to_dict(),
            "blast_radius": blast_radius,
            "candidate_commits": candidates,
            "top_candidate": top_candidate,
            "proposed_patch": patch_data,
            "requires_human_approval": True,
            "actions": ["Apply targeted fix", "Review full diff", "Cancel"]
        }

    try:
        return await asyncio.to_thread(_run_diagnose)
    except Exception as e:
        return {"status": "ERROR", "message": str(e)}

@app.post("/api/recovery/apply")
async def apply_human_approved_recovery(req: RecoveryApplyRequest) -> Dict[str, Any]:
    """
    Safely applies a human-approved targeted patch to a connected repository.
    Enforces human approval, clean working tree, directory containment,
    executes verification tests, and writes cryptographic audit proof to FalkorDB.
    """
    if not req.human_approved:
        return {
            "status": "APPROVAL_REQUIRED",
            "error": "Human approval required before modifying code in a connected repository. Operation aborted.",
            "tests_passed": False
        }

    def _run_apply() -> Dict[str, Any]:
        engine = TargetedRecoveryEngine()
        patch_data = {
            "affected_file": req.affected_file or "src/payment_gateway.py",
            "affected_function": req.affected_function or "charge_card",
            "unified_diff": req.patch_diff or "",
            "patch_summary": req.patch_summary or "Human-approved targeted fix",
            "candidate_commit_sha": req.candidate_commit_sha or "HEAD",
            "reject_on_dirty": True
        }

        res = engine.apply_targeted_patch_safely(
            repo_path=req.repo_path or ".",
            patch_data=patch_data,
            human_approved=req.human_approved,
            approver=req.approver or "Developer",
            run_verification=True,
            test_command=req.test_command or "python -m unittest discover tests/"
        )

        if req.ticket_id:
            mem = AgentMemoryEngine()
            mem.update_handoff_ticket_status(
                ticket_id=req.ticket_id,
                status="VERIFIED_SUCCESS" if res["tests_passed"] else "VERIFIED_FAILED",
                resolved_by=req.approver,
                approved_by=req.approver,
                exit_code=res["exit_code"],
                execution_result=res["summary"]
            )

        return res

    try:
        return await asyncio.to_thread(_run_apply)
    except RecoverySafetyError as rse:
        return {"status": "SAFETY_VIOLATION", "error": str(rse), "tests_passed": False}
    except Exception as e:
        return {"status": "ERROR", "error": str(e), "tests_passed": False}

@app.post("/api/recovery/cancel")
async def cancel_recovery_proposal(req: RecoveryCancelRequest) -> Dict[str, Any]:
    """Cancels a pending recovery proposal without modifying working tree."""
    engine = TargetedRecoveryEngine()
    return await asyncio.to_thread(engine.cancel_proposal, req.ticket_id, req.reason or "Cancelled by user")

# =========================================================================
# Verifiable Sandbox Closed-Loop Recovery Endpoints
# =========================================================================

async def _run_sandbox(method_name: str, *args: Any, **kwargs: Any) -> Dict[str, Any]:
    """Executes SandboxEngine operations off the main event loop."""
    try:
        se = SandboxEngine()
        fn = getattr(se, method_name)
        return await asyncio.to_thread(fn, *args, **kwargs)
    except Exception as e:
        return {"status": "ERROR", "message": str(e)}

@app.get("/api/sandbox/status")
async def get_sandbox_status() -> Dict[str, Any]:
    """Returns current sandbox status, test state, and last commit."""
    return await _run_sandbox("get_state")

@app.post("/api/sandbox/init")
async def initialize_sandbox() -> Dict[str, Any]:
    """Resets/initializes sandbox to a clean baseline commit with passing tests."""
    return await _run_sandbox("init_sandbox", force=True)

@app.post("/api/sandbox/inject")
async def inject_sandbox_regression() -> Dict[str, Any]:
    """Injects a real regression, commits to Git, and verifies test failure."""
    return await _run_sandbox("inject_regression")

@app.post("/api/sandbox/diagnose")
async def diagnose_sandbox_regression() -> Dict[str, Any]:
    """Traverses FalkorDB GraphBLAS blast radius and attributes commit."""
    return await _run_sandbox("diagnose_regression")

@app.post("/api/sandbox/revert-and-verify")
async def revert_and_verify_sandbox() -> Dict[str, Any]:
    """Genuinely executes git revert in sandbox, re-runs tests live, and verifies exit code 0."""
    return await _run_sandbox("execute_revert_and_verify")

@app.post("/api/sandbox/inject-mixed")
async def inject_sandbox_mixed_regression() -> Dict[str, Any]:
    """Injects both an unrelated feature ([AUDIT] logging) and a regression in sandbox."""
    return await _run_sandbox("inject_mixed_regression")

@app.post("/api/sandbox/targeted-propose")
async def propose_sandbox_targeted_fix() -> Dict[str, Any]:
    """Proposes targeted fix that preserves unrelated [AUDIT] logging feature."""
    return await _run_sandbox("propose_targeted_fix")

@app.post("/api/sandbox/targeted-verify")
async def apply_and_verify_sandbox_targeted_fix() -> Dict[str, Any]:
    """Applies targeted fix with explicit approval and verifies [AUDIT] logging is preserved."""
    return await _run_sandbox("apply_targeted_fix_and_verify")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("src.api:app", host="0.0.0.0", port=8000, reload=True)
