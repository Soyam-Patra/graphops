"""
Autonomous Multi-Agent Orchestrator for GraphOps.
Coordinates:
1. TriageAgent: LLM tool-calling reasoning loop over FalkorDB GraphTools, CodebaseTools,
   and AgentMemoryEngine (falls back deterministically when GEMINI_API_KEY is unset).
2. RemediationAgent: Claims blackboard handoff ticket, executes runbook/proposed recovery
   (explicitly distinguishing simulated runbook actions from live verified repo patches),
   and persists episodic memory in agent_memory_swarm.
"""

import os
import uuid
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional, Callable

from src.graph_tools import GraphTools
from src.code_tools import CodebaseTools
from src.agent_memory import AgentMemoryEngine
from src.llm_engine import is_llm_available, run_tool_calling_agent
from src.failure_analyzer import FailureAnalyzer
from src.recovery_engine import TargetedRecoveryEngine


class IncidentSwarmOrchestrator:
    def __init__(self, host: str = "localhost", port: int = 6379, repo: Optional[str] = None):
        self.graph_tools = GraphTools(host=host, port=port, graph_name="company_brain")
        self.code_tools = CodebaseTools(host=host, port=port, repo=repo)
        self.memory = AgentMemoryEngine(host=host, port=port, memory_graph="agent_memory_swarm")
        self.session_id = f"SESS-{uuid.uuid4().hex[:8].upper()}"

    def run_investigation_and_mitigation(self) -> Dict[str, Any]:
        """
        Executes multi-agent triage and remediation.
        Uses Gemini function-calling reasoning when GEMINI_API_KEY is configured,
        falling back to a deterministic pipeline otherwise.
        """
        if is_llm_available():
            try:
                return self._run_llm_orchestrated()
            except Exception as exc:
                print(f"  [!] Gemini loop failed ({exc}); falling back to deterministic pipeline.")

        return self._run_deterministic_fallback()

    def _run_llm_orchestrated(self) -> Dict[str, Any]:
        """Runs TriageAgent and RemediationAgent via real Gemini tool-calling loops."""
        session_id = self.session_id
        step_counter = [0]
        state: Dict[str, Any] = {
            "incident": None,
            "blast_radius": None,
            "root_cause": None,
            "ownership": None,
            "runbook": None,
            "ticket_id": None,
            "episode_id": None,
            "execution_details": None,
        }

        def _log_step(agent_name: str) -> Callable[[int, str, str, str], None]:
            def _cb(_turn: int, thought: str, action: str, tool_used: str) -> None:
                step_counter[0] += 1
                self.memory.log_agent_thought(
                    session_id=session_id,
                    agent_name=agent_name,
                    step_number=step_counter[0],
                    thought=thought,
                    action=action,
                    tool_used=tool_used,
                )
            return _cb

        # --- Phase 1 Tool Definitions (TriageAgent) ---
        def tool_get_active_incidents() -> List[Dict[str, Any]]:
            incs = self.graph_tools.get_active_incidents()
            if incs and not state["incident"]:
                state["incident"] = incs[0]
            return incs

        def tool_calculate_blast_radius(service_id: str, max_hops: int = 3) -> Dict[str, Any]:
            res = self.graph_tools.calculate_blast_radius(service_id, max_hops=max_hops)
            state["blast_radius"] = res
            return res

        def tool_trace_root_cause(incident_id: str) -> Dict[str, Any]:
            res = self.graph_tools.trace_root_cause(incident_id)
            state["root_cause"] = res
            return res

        def tool_find_owners_and_oncall(service_id: str) -> Dict[str, Any]:
            res = self.graph_tools.find_service_owners_and_oncall(service_id)
            state["ownership"] = res
            return res

        def tool_find_matching_runbook(incident_id: str) -> Dict[str, Any]:
            res = self.graph_tools.find_matching_runbook(incident_id)
            state["runbook"] = res
            return res

        def tool_recall_episodes(service_id: str, limit: int = 3) -> List[Dict[str, Any]]:
            return self.memory.recall_episodes_for_service(service_id, limit=limit)

        def tool_function_blast_radius(function_name: str, max_hops: int = 4) -> Dict[str, Any]:
            return self.code_tools.calculate_function_blast_radius(function_name, max_hops=max_hops)

        def tool_create_handoff_ticket(
            incident_id: str,
            service_id: str,
            diagnosis: str,
            recommended_action: str,
        ) -> Dict[str, str]:
            tid = self.memory.create_handoff_ticket(
                from_agent="TriageAgent",
                to_agent="RemediationAgent",
                incident_id=incident_id,
                service_id=service_id,
                diagnosis=diagnosis,
                recommended_action=recommended_action,
            )
            state["ticket_id"] = tid
            return {"ticket_id": tid, "status": "CREATED"}

        triage_decls = [
            {
                "name": "get_active_incidents",
                "description": "Retrieve all currently ACTIVE incidents from FalkorDB company_brain.",
                "parameters": {"type": "object", "properties": {}},
            },
            {
                "name": "calculate_blast_radius",
                "description": "Compute upstream cascading service blast radius via GraphBLAS traversal.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "service_id": {"type": "string", "description": "Affected service ID."},
                        "max_hops": {"type": "integer", "description": "Maximum reverse hops (default 3)."},
                    },
                    "required": ["service_id"],
                },
            },
            {
                "name": "trace_root_cause",
                "description": "Trace suspect commit, pull request, author, and database dependencies for an incident.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "incident_id": {"type": "string", "description": "Incident ID (e.g. INC-2026-881)."},
                    },
                    "required": ["incident_id"],
                },
            },
            {
                "name": "find_service_owners_and_oncall",
                "description": "Resolve the owning engineering team, Slack channel, and active on-call responder.",
                "parameters": {
                    "type": "object",
                    "properties": {"service_id": {"type": "string"}},
                    "required": ["service_id"],
                },
            },
            {
                "name": "find_matching_runbook",
                "description": "Look up the standard operational runbook associated with an incident.",
                "parameters": {
                    "type": "object",
                    "properties": {"incident_id": {"type": "string"}},
                    "required": ["incident_id"],
                },
            },
            {
                "name": "recall_episodes_for_service",
                "description": "Recall past incident resolution episodes for a service from agent_memory_swarm.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "service_id": {"type": "string"},
                        "limit": {"type": "integer"},
                    },
                    "required": ["service_id"],
                },
            },
            {
                "name": "calculate_function_blast_radius",
                "description": "Compute AST function-level reverse call graph impact in codebase_graph.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "function_name": {"type": "string"},
                        "max_hops": {"type": "integer"},
                    },
                    "required": ["function_name"],
                },
            },
            {
                "name": "create_handoff_ticket",
                "description": "Create a blackboard handoff ticket for RemediationAgent with diagnosis and recommended action.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "incident_id": {"type": "string"},
                        "service_id": {"type": "string"},
                        "diagnosis": {"type": "string"},
                        "recommended_action": {"type": "string"},
                    },
                    "required": ["incident_id", "service_id", "diagnosis", "recommended_action"],
                },
            },
        ]
        triage_handlers = {
            "get_active_incidents": tool_get_active_incidents,
            "calculate_blast_radius": tool_calculate_blast_radius,
            "trace_root_cause": tool_trace_root_cause,
            "find_service_owners_and_oncall": tool_find_owners_and_oncall,
            "find_matching_runbook": tool_find_matching_runbook,
            "recall_episodes_for_service": tool_recall_episodes,
            "calculate_function_blast_radius": tool_function_blast_radius,
            "create_handoff_ticket": tool_create_handoff_ticket,
        }

        triage_res = run_tool_calling_agent(
            agent_name="TriageAgent",
            system_instruction=(
                "You are TriageAgent, an autonomous SRE investigator backed by FalkorDB. "
                "Inspect active incidents first. If an active incident exists, compute its blast radius, "
                "trace its root cause commit, recall past service episodes, find the on-call owner and runbook, "
                "and finish by creating a handoff ticket for RemediationAgent."
            ),
            user_prompt="Investigate active incidents in company_brain and prepare a handoff ticket.",
            tool_declarations=triage_decls,
            tool_handlers=triage_handlers,
            max_turns=8,
            on_step=_log_step("TriageAgent"),
        )

        if not state["incident"]:
            return {
                "status": "NO_ACTIVE_INCIDENTS",
                "mode": "llm_tool_calling",
                "model": triage_res["model"],
                "session_id": session_id,
                "triage_summary": triage_res["final_text"],
            }

        inc = state["incident"]
        inc_id = inc["incident_id"]
        svc_id = inc["service_id"]
        if not state["ticket_id"]:
            tool_create_handoff_ticket(
                incident_id=inc_id,
                service_id=svc_id,
                diagnosis=triage_res["final_text"] or f"Incident {inc_id} affecting {svc_id}.",
                recommended_action=(state["runbook"] or {}).get("automated_action", "MANUAL_INVESTIGATION"),
            )

        # --- Phase 2 Tool Definitions (RemediationAgent) ---
        def tool_execute_simulated_runbook(action_name: str, service_id: str, commit_sha: str = "HEAD") -> Dict[str, Any]:
            details = self._execute_remediation(action_name, service_id, commit_sha)
            state["execution_details"] = details
            return {"status": "SIMULATED_RUNBOOK_EXECUTED", "simulated": True, "details": details}

        def tool_complete_and_resolve(ticket_id: str, incident_id: str, service_id: str, root_cause_summary: str, action_taken: str, notes: str) -> Dict[str, Any]:
            self.memory.complete_handoff_ticket(
                ticket_id=ticket_id,
                resolved_by="RemediationAgent",
                execution_result=notes,
            )
            self._mark_incident_resolved(incident_id, resolution_notes=notes)
            ep_id = self.memory.store_episode(
                incident_id=incident_id,
                service_id=service_id,
                root_cause_summary=root_cause_summary,
                remediation_action=action_taken,
                success=True,
                notes=notes,
            )
            state["episode_id"] = ep_id
            return {"ticket_id": ticket_id, "episode_id": ep_id, "incident_status": "RESOLVED"}

        def tool_propose_targeted_code_fix(function_name: str, file_path: str, error_message: str) -> Dict[str, Any]:
            """Builds an evidence-based diff proposal via TargetedRecoveryEngine without mutating git (ADR-009)."""
            engine = TargetedRecoveryEngine()
            repo_dir = os.path.abspath(".")
            evidence = FailureAnalyzer.parse_traceback(
                traceback_text=f"{error_message}\n  File '{file_path}', in {function_name}",
                repository_id=os.path.basename(repo_dir),
                test_command="python -m unittest discover tests/",
            )
            candidates = engine.identify_candidate_commits(
                repo_path=repo_dir,
                suspected_file=file_path,
                suspected_function=function_name,
                failure_evidence=evidence,
            )
            top = candidates[0] if candidates else {
                "sha": "HEAD", "full_sha": "HEAD", "author": "Developer", "message": "Recent commit",
                "confidence": "MEDIUM", "relevant_diff_hunk": "", "why_suspected": "Graph call attribution",
                "reproducibility": "Historical environment cannot be reproduced", "limitations": "Requires human review",
            }
            patch = engine.generate_targeted_patch(
                repo_path=repo_dir,
                suspected_file=file_path,
                suspected_function=function_name,
                candidate_commit=top,
                failure_evidence=evidence,
            )
            return {
                "approval_required": True,
                "candidate_commit": top.get("sha"),
                "patch_summary": patch.get("patch_summary"),
                "safe_to_apply": patch.get("safe_to_apply"),
                "unified_diff": patch.get("unified_diff", "")[:1200],
            }

        rem_decls = [
            {
                "name": "propose_targeted_code_fix",
                "description": "Generates a read-only minimal targeted patch proposal via TargetedRecoveryEngine (requires human approval before applying per ADR-009).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "function_name": {"type": "string"},
                        "file_path": {"type": "string"},
                        "error_message": {"type": "string"},
                    },
                    "required": ["function_name", "file_path", "error_message"],
                },
            },
            {
                "name": "execute_simulated_runbook",
                "description": "Executes the simulated company_brain runbook mitigation action (clearly tagged simulated=True).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action_name": {"type": "string"},
                        "service_id": {"type": "string"},
                        "commit_sha": {"type": "string"},
                    },
                    "required": ["action_name", "service_id"],
                },
            },
            {
                "name": "complete_and_resolve",
                "description": "Marks the blackboard handoff ticket completed, updates incident to RESOLVED, and persists episodic memory.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "ticket_id": {"type": "string"},
                        "incident_id": {"type": "string"},
                        "service_id": {"type": "string"},
                        "root_cause_summary": {"type": "string"},
                        "action_taken": {"type": "string"},
                        "notes": {"type": "string"},
                    },
                    "required": ["ticket_id", "incident_id", "service_id", "root_cause_summary", "action_taken", "notes"],
                },
            },
        ]
        rem_handlers = {
            "propose_targeted_code_fix": tool_propose_targeted_code_fix,
            "execute_simulated_runbook": tool_execute_simulated_runbook,
            "complete_and_resolve": tool_complete_and_resolve,
        }

        suspect_sha = ((state["root_cause"] or {}).get("suspect_commit") or {}).get("sha", "UNKNOWN")
        runbook_action = (state["runbook"] or {}).get("automated_action", "MANUAL_INVESTIGATION")
        rem_res = run_tool_calling_agent(
            agent_name="RemediationAgent",
            system_instruction=(
                "You are RemediationAgent. Claim the pending handoff ticket, execute the recommended "
                "runbook mitigation via execute_simulated_runbook, and persist the resolution via complete_and_resolve."
            ),
            user_prompt=(
                f"Handoff ticket: {state['ticket_id']} | Incident: {inc_id} | Service: {svc_id} | "
                f"Suspect SHA: {suspect_sha} | Runbook action: {runbook_action} | Triage findings: {triage_res['final_text']}"
            ),
            tool_declarations=rem_decls,
            tool_handlers=rem_handlers,
            max_turns=5,
            on_step=_log_step("RemediationAgent"),
        )

        if not state["episode_id"]:
            notes = state["execution_details"] or self._execute_remediation(runbook_action, svc_id, suspect_sha)
            tool_complete_and_resolve(
                ticket_id=state["ticket_id"],
                incident_id=inc_id,
                service_id=svc_id,
                root_cause_summary=triage_res["final_text"] or f"Incident {inc_id} on {svc_id}",
                action_taken=runbook_action,
                notes=notes,
            )

        audit_steps = self.memory.get_session_steps(session_id)
        return {
            "session_id": session_id,
            "mode": "llm_tool_calling",
            "model": triage_res["model"],
            "simulated_runbook": True,
            "incident_id": inc_id,
            "service_id": svc_id,
            "status": "RESOLVED",
            "blast_radius": state["blast_radius"],
            "root_cause": state["root_cause"],
            "ownership": state["ownership"],
            "runbook": state["runbook"],
            "ticket_id": state["ticket_id"],
            "episode_id": state["episode_id"],
            "triage_reasoning": triage_res["final_text"],
            "remediation_reasoning": rem_res["final_text"],
            "llm_tool_calls": triage_res["tool_calls"] + rem_res["tool_calls"],
            "total_audit_steps": len(audit_steps),
            "audit_trail": audit_steps,
        }

    def _run_deterministic_fallback(self) -> Dict[str, Any]:
        """Deterministic fallback pipeline used when GEMINI_API_KEY is not configured."""
        session_id = self.session_id

        # Step 1: Detect active incidents
        self.memory.log_agent_thought(
            session_id=session_id, agent_name="TriageAgent", step_number=1,
            thought="Checking FalkorDB for active unmitigated incidents.",
            action="Querying active incidents", tool_used="get_active_incidents"
        )
        active_incidents = self.graph_tools.get_active_incidents()
        if not active_incidents:
            return {"status": "NO_ACTIVE_INCIDENTS", "mode": "deterministic_fallback", "session_id": session_id}

        incident = active_incidents[0]
        inc_id = incident["incident_id"]
        svc_id = incident["service_id"]

        # Step 2: Compute Blast Radius
        self.memory.log_agent_thought(
            session_id=session_id, agent_name="TriageAgent", step_number=2,
            thought=f"Calculating cascading blast radius for affected service '{svc_id}'.",
            action="Traversing reverse call graph", tool_used="calculate_blast_radius"
        )
        blast_radius = self.graph_tools.calculate_blast_radius(svc_id, max_hops=3)

        # Step 3: Root-Cause Trace
        self.memory.log_agent_thought(
            session_id=session_id, agent_name="TriageAgent", step_number=3,
            thought="Tracing suspect commits and deployments in FalkorDB.",
            action="Matching incident commit relationships", tool_used="trace_root_cause"
        )
        root_cause = self.graph_tools.trace_root_cause(inc_id)
        suspect_commit = root_cause.get("suspect_commit")
        commit_sha = suspect_commit["sha"] if suspect_commit else "UNKNOWN"
        author = suspect_commit["author"] if suspect_commit else "UNKNOWN"

        # Step 4: Recall Episodic Memory
        self.memory.log_agent_thought(
            session_id=session_id, agent_name="TriageAgent", step_number=4,
            thought=f"Recalling past incident episodes for service '{svc_id}'.",
            action="Querying episodic memory", tool_used="recall_episodes_for_service"
        )
        self.memory.recall_episodes_for_service(svc_id, limit=3)

        # Step 5: Find Ownership & On-call SRE
        self.memory.log_agent_thought(
            session_id=session_id, agent_name="TriageAgent", step_number=5,
            thought="Resolving owning team and on-call escalation contact.",
            action="Traversing team & on-call edges", tool_used="find_service_owners_and_oncall"
        )
        ownership = self.graph_tools.find_service_owners_and_oncall(svc_id)

        # Step 6: Fetch Runbook
        self.memory.log_agent_thought(
            session_id=session_id, agent_name="TriageAgent", step_number=6,
            thought="Fetching recommended procedural runbook.",
            action="Matching runbook node", tool_used="find_matching_runbook"
        )
        runbook = self.graph_tools.find_matching_runbook(inc_id)
        action_name = runbook["automated_action"] if runbook else "MANUAL_INVESTIGATION"

        # Step 7: Handoff Ticket
        diagnosis_summary = (
            f"Commit {commit_sha} deployed by {author} triggered 504 timeouts on {svc_id}. "
            f"Blast radius impacts {blast_radius['total_impacted_services']} services."
        )
        ticket_id = self.memory.create_handoff_ticket(
            from_agent="TriageAgent",
            to_agent="RemediationAgent",
            incident_id=inc_id,
            service_id=svc_id,
            diagnosis=diagnosis_summary,
            recommended_action=action_name
        )

        # Phase 2: RemediationAgent (Simulated company_brain runbook)
        self.memory.log_agent_thought(
            session_id=session_id, agent_name="RemediationAgent", step_number=7,
            thought=f"Claimed ticket {ticket_id}. Preparing simulated runbook action '{action_name}'.",
            action=f"Simulating {action_name}", tool_used="execute_mitigation"
        )

        execution_details = self._execute_remediation(action_name, svc_id, commit_sha)

        self.memory.complete_handoff_ticket(
            ticket_id=ticket_id,
            resolved_by="RemediationAgent",
            execution_result=execution_details
        )
        self._mark_incident_resolved(inc_id, resolution_notes=execution_details)

        episode_id = self.memory.store_episode(
            incident_id=inc_id,
            service_id=svc_id,
            root_cause_summary=diagnosis_summary,
            remediation_action=action_name,
            success=True,
            notes=execution_details
        )

        audit_steps = self.memory.get_session_steps(session_id)

        return {
            "session_id": session_id,
            "mode": "deterministic_fallback",
            "simulated_runbook": True,
            "incident_id": inc_id,
            "service_id": svc_id,
            "status": "RESOLVED",
            "blast_radius": blast_radius,
            "root_cause": root_cause,
            "ownership": ownership,
            "runbook": runbook,
            "ticket_id": ticket_id,
            "episode_id": episode_id,
            "total_audit_steps": len(audit_steps),
            "audit_trail": audit_steps
        }

    def _execute_remediation(self, action_name: str, service_id: str, commit_sha: str) -> str:
        """Simulates company_brain infrastructure runbook remediation (non-git dry run)."""
        if action_name == "REVERT_CANARY_DEPLOYMENT":
            return f"[SIMULATED RUNBOOK] Drained canary traffic to 0% for '{service_id}'. Rolled back deployment from SHA {commit_sha} to baseline."
        elif action_name == "FLUSH_IDLE_POOL_AND_RESTART_REPLICAS":
            return f"[SIMULATED RUNBOOK] Flushed leaked connections on '{service_id}' and restarted stalled worker pods."
        elif action_name == "ENABLE_CIRCUIT_BREAKER_FALLBACK":
            return f"[SIMULATED RUNBOOK] Tripped upstream circuit breaker for '{service_id}'. Enabled cached fallback responses."
        else:
            return f"[SIMULATED RUNBOOK] Standard mitigation applied for '{service_id}'."

    def _mark_incident_resolved(self, incident_id: str, resolution_notes: str):
        """Mutates the incident status in FalkorDB to RESOLVED."""
        now_iso = datetime.now(timezone.utc).isoformat()
        query = """
        MATCH (inc:Incident {id: $incident_id})
        SET inc.status = 'RESOLVED',
            inc.resolvedAt = $resolved_at,
            inc.resolutionNotes = $resolution_notes
        """
        self.graph_tools.graph.query(query, {
            "incident_id": incident_id,
            "resolved_at": now_iso,
            "resolution_notes": resolution_notes
        })
