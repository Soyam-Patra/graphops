import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient
from src.api import app
from src.llm_engine import (
    generate_cypher_from_nl,
    is_llm_available,
    is_readonly_cypher,
    run_tool_calling_agent,
    summarize_cypher_results,
)
from src.agent_orchestrator import IncidentSwarmOrchestrator


class TestCypherSafety(unittest.TestCase):
    def test_rejects_mutating_cypher(self):
        for bad in [
            "",
            "MATCH (n) DELETE n",
            "MATCH (n) DETACH DELETE n RETURN count(n)",
            "CREATE (n:Service {id: 'x'}) RETURN n",
            "MERGE (n:Service {id: 'x'}) RETURN n",
            "MATCH (n) SET n.status = 'x' RETURN n",
            "MATCH (n) DROP INDEX ON :Service(id) RETURN n",
            "CALL db.labels() YIELD label RETURN label",
            "MATCH (n) WHERE n.id = 'x'",  # missing RETURN
        ]:
            ok, reason = is_readonly_cypher(bad)
            self.assertFalse(ok, f"Should have rejected: {bad!r} (got reason={reason})")

    def test_allows_readonly_cypher_and_keywords_inside_strings(self):
        good_queries = [
            "MATCH (s:Service) RETURN s.name LIMIT 10",
            "MATCH (f:Function) WHERE f.name CONTAINS 'delete' OR f.file = \"merge.py\" RETURN f.name LIMIT 5",
            "// delete comment\nMATCH (i:Incident) WHERE i.status = 'ACTIVE' RETURN i.id",
            "RETURN 1 AS ok",
        ]
        for q in good_queries:
            ok, reason = is_readonly_cypher(q)
            self.assertTrue(ok, f"Should have allowed: {q!r} (reason={reason})")


class TestLLMEngineUnit(unittest.TestCase):
    def test_generate_and_summarize_cypher_with_mock_client(self):
        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = [
            SimpleNamespace(
                text='```json\n{"target_graph": "codebase_graph", "cypher": "MATCH (f:Function) RETURN f.name LIMIT 5", "explanation": "Lists functions"}\n```'
            ),
            SimpleNamespace(
                text="Found two functions: verify_token and issue_token."
            ),
        ]

        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}), \
             patch("src.llm_engine.get_genai_client", return_value=fake_client):
            gen = generate_cypher_from_nl("Which functions exist?", repo_name="org/app")
            self.assertEqual(gen["target_graph"], "codebase_graph")
            self.assertEqual(gen["cypher"], "MATCH (f:Function) RETURN f.name LIMIT 5")

            summary = summarize_cypher_results(
                "Which functions exist?",
                gen["cypher"],
                [["verify_token"], ["issue_token"]],
            )
            self.assertIn("verify_token", summary)

    def test_generate_cypher_rejects_llm_mutation(self):
        fake_client = MagicMock()
        fake_client.models.generate_content.return_value = SimpleNamespace(
            text='{"target_graph": "company_brain", "cypher": "MATCH (n) DELETE n RETURN n", "explanation": "bad"}'
        )
        with patch("src.llm_engine.get_genai_client", return_value=fake_client):
            with self.assertRaises(ValueError):
                generate_cypher_from_nl("wipe everything")

    def test_run_tool_calling_agent_executes_tools_until_final_text(self):
        # Skip only if google-genai isn't installed in current interpreter
        from src import llm_engine
        if llm_engine.types is None:
            self.skipTest("google-genai not installed in this Python interpreter")

        fc = SimpleNamespace(name="add_numbers", args={"a": 2, "b": 3})
        candidate_content = llm_engine.types.Content(
            role="model",
            parts=[llm_engine.types.Part.from_text(text="calling add_numbers")],
        )
        resp_turn1 = SimpleNamespace(
            function_calls=[fc],
            candidates=[SimpleNamespace(content=candidate_content)],
            text="",
        )
        resp_turn2 = SimpleNamespace(
            function_calls=[],
            candidates=[],
            text="The sum is 5.",
        )

        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = [resp_turn1, resp_turn2]
        logged = []

        result = None
        with patch("src.llm_engine.get_genai_client", return_value=fake_client):
            result = run_tool_calling_agent(
                agent_name="MathAgent",
                system_instruction="Use add_numbers tool.",
                user_prompt="Add 2 and 3.",
                tool_declarations=[
                    {
                        "name": "add_numbers",
                        "description": "Adds two ints",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "a": {"type": "integer"},
                                "b": {"type": "integer"},
                            },
                            "required": ["a", "b"],
                        },
                    }
                ],
                tool_handlers={"add_numbers": lambda a, b: a + b},
                on_step=lambda turn, thought, action, tool: logged.append((turn, tool)),
            )

        self.assertEqual(result["final_text"], "The sum is 5.")
        self.assertEqual(len(result["tool_calls"]), 1)
        self.assertEqual(result["tool_calls"][0]["output"], {"result": 5})
        self.assertEqual(logged, [(1, "add_numbers")])


class TestChatAndOrchestratorEndpoints(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_chat_blocks_mutating_raw_cypher(self):
        res = self.client.post("/api/chat", json={"question": "MATCH (n) DELETE n RETURN n"})
        self.assertEqual(res.status_code, 200)
        self.assertIn("Blocked unsafe Cypher", res.json()["error"])

    def test_chat_uses_llm_nl_to_cypher_scoped_to_repo(self):
        fake_code_tools = MagicMock()
        fake_code_tools.graph_name = "codebase_graph_acme__web"
        fake_code_tools.graph.query.return_value = SimpleNamespace(result_set=[["login", "auth.py"]])

        with patch("src.api.is_llm_available", return_value=True), \
             patch(
                 "src.api.generate_cypher_from_nl",
                 return_value={
                     "target_graph": "codebase_graph",
                     "cypher": "MATCH (f:Function) RETURN f.name, f.file LIMIT 5",
                     "explanation": "Lists indexed functions.",
                     "model": "gemini-3.8-flash",
                 },
             ) as mock_gen, \
             patch("src.api.summarize_cypher_results", return_value="Found login in auth.py."), \
             patch("src.api._make_codebase_tools", return_value=fake_code_tools):
            res = self.client.post(
                "/api/chat",
                json={"question": "List functions in my repo", "repo": "acme/web"},
            )

        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["mode"], "llm_nl_to_cypher")
        self.assertEqual(body["target_graph"], "codebase_graph_acme__web")
        self.assertEqual(body["answer"], "Found login in auth.py.")
        mock_gen.assert_called_once_with("List functions in my repo", "acme/web")

    def test_chat_falls_back_to_keyword_router_when_llm_unavailable(self):
        fake_gt = MagicMock()
        fake_gt.graph.query.return_value = SimpleNamespace(
            result_set=[["Alice", "alice@acme.dev", "Staff SRE", "Core", "#sre"]]
        )
        with patch("src.api.is_llm_available", return_value=False), \
             patch("src.api.GraphTools", return_value=fake_gt):
            res = self.client.post("/api/chat", json={"question": "Who is on call right now?"})
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertIn("Alice", body["answer"])

    def test_orchestrator_llm_tool_calling_and_deterministic_fallback(self):
        fake_gt = MagicMock()
        fake_gt.get_active_incidents.return_value = [
            {
                "incident_id": "INC-99",
                "title": "Checkout 504",
                "severity": "P0",
                "symptom": "Upstream timeout",
                "service_id": "checkout-svc",
                "service_name": "Checkout Service",
                "tier": "Tier-0",
            }
        ]
        fake_gt.calculate_blast_radius.return_value = {
            "total_impacted_services": 2,
            "impacted_services": ["api-gw", "web-bff"],
        }
        fake_gt.trace_root_cause.return_value = {
            "suspect_commit": {
                "sha": "abc1234",
                "author": "Dev",
                "author_email": "dev@acme.dev",
                "message": "pool tuning",
            }
        }
        fake_gt.find_service_owners_and_oncall.return_value = {
            "team": "Payments",
            "slack": "#payments",
            "on_call_engineers": [{"name": "Dev", "email": "dev@acme.dev"}],
        }
        fake_gt.find_matching_runbook.return_value = {
            "runbook_id": "RB-1",
            "title": "Revert Canary",
            "automated_action": "REVERT_CANARY_DEPLOYMENT",
        }

        fake_ct = MagicMock()
        fake_mem = MagicMock()
        fake_mem.create_handoff_ticket.return_value = "TKT-123"
        fake_mem.store_episode.return_value = "EP-123"
        fake_mem.get_session_steps.return_value = [{"step": 1, "agent": "TriageAgent"}]

        def fake_agent_runner(**kwargs):
            agent_name = kwargs["agent_name"]
            handlers = kwargs["tool_handlers"]
            if agent_name == "TriageAgent":
                handlers["get_active_incidents"]()
                handlers["calculate_blast_radius"](service_id="checkout-svc")
                handlers["trace_root_cause"](incident_id="INC-99")
                handlers["find_service_owners_and_oncall"](service_id="checkout-svc")
                handlers["find_matching_runbook"](incident_id="INC-99")
                handlers["create_handoff_ticket"](
                    incident_id="INC-99",
                    service_id="checkout-svc",
                    diagnosis="Commit abc1234 caused 504s",
                    recommended_action="REVERT_CANARY_DEPLOYMENT",
                )
                return {"agent": "TriageAgent", "model": "gemini-3.8-flash", "final_text": "Triaged INC-99.", "tool_calls": []}
            else:
                handlers["execute_simulated_runbook"](
                    action_name="REVERT_CANARY_DEPLOYMENT",
                    service_id="checkout-svc",
                    commit_sha="abc1234",
                )
                handlers["complete_and_resolve"](
                    ticket_id="TKT-123",
                    incident_id="INC-99",
                    service_id="checkout-svc",
                    root_cause_summary="Commit abc1234",
                    action_taken="REVERT_CANARY_DEPLOYMENT",
                    notes="Simulated canary drain complete.",
                )
                return {"agent": "RemediationAgent", "model": "gemini-3.8-flash", "final_text": "Resolved INC-99.", "tool_calls": []}

        with patch("src.agent_orchestrator.GraphTools", return_value=fake_gt), \
             patch("src.agent_orchestrator.CodebaseTools", return_value=fake_ct), \
             patch("src.agent_orchestrator.AgentMemoryEngine", return_value=fake_mem):
            orch_llm = IncidentSwarmOrchestrator(repo="acme/web")
            with patch("src.agent_orchestrator.is_llm_available", return_value=True), \
                 patch("src.agent_orchestrator.run_tool_calling_agent", side_effect=fake_agent_runner):
                out_llm = orch_llm.run_investigation_and_mitigation()

            self.assertEqual(out_llm["mode"], "llm_tool_calling")
            self.assertTrue(out_llm["simulated_runbook"])
            self.assertEqual(out_llm["status"], "RESOLVED")
            self.assertEqual(out_llm["ticket_id"], "TKT-123")
            self.assertEqual(out_llm["episode_id"], "EP-123")

            orch_det = IncidentSwarmOrchestrator(repo="acme/web")
            with patch("src.agent_orchestrator.is_llm_available", return_value=False):
                out_det = orch_det.run_investigation_and_mitigation()

            self.assertEqual(out_det["mode"], "deterministic_fallback")
            self.assertTrue(out_det["simulated_runbook"])
            self.assertEqual(out_det["status"], "RESOLVED")


if __name__ == "__main__":
    unittest.main()
