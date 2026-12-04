import os
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient
from src.api import app
from src.code_graph_seeder import CodebaseGraphSeeder
from src.code_parser import CodebaseParser
from src.github_watcher import GitHubWatcher


class TestAlertTelemetryAndContinuousSync(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_alert_intake_alertmanager_and_sentry(self):
        fake_graph = MagicMock()
        fake_cb_graph = MagicMock()
        fake_db = MagicMock()
        fake_db.select_graph.return_value = fake_cb_graph
        fake_tools = MagicMock()
        fake_tools.calculate_function_blast_radius.return_value = {
            "total_impacted_functions": 4,
            "total_affected_files": 2,
            "impacted_functions": [],
        }

        watcher = GitHubWatcher.__new__(GitHubWatcher)
        watcher.graph_name = "codebase_graph_org__payments"
        watcher.graph = fake_graph
        watcher.db = fake_db
        watcher.tools = fake_tools

        with patch("src.api._make_github_watcher", return_value=watcher):
            am_payload = {
                "alerts": [
                    {
                        "status": "firing",
                        "fingerprint": "abc123456789",
                        "labels": {
                            "alertname": "HighLatencyPayment",
                            "severity": "critical",
                            "service": "payment-svc",
                            "function": "charge_card",
                            "file": "src/payment_gateway.py",
                        },
                        "annotations": {
                            "summary": "p99 > 2s on charge_card",
                        },
                    }
                ]
            }
            res1 = self.client.post("/api/alerts?repo=org/payments", json=am_payload)
            self.assertEqual(res1.status_code, 200)
            body1 = res1.json()
            self.assertEqual(body1["status"], "INGESTED")
            self.assertEqual(body1["ingested_count"], 1)
            self.assertEqual(body1["incidents"][0]["source"], "alertmanager")
            self.assertEqual(body1["incidents"][0]["severity"], "CRITICAL")
            self.assertEqual(body1["incidents"][0]["impacted_functions_count"], 4)

            sentry_payload = {
                "project_slug": "auth-api",
                "event": {
                    "event_id": "sen999888777",
                    "title": "ZeroDivisionError in verify_token",
                    "level": "error",
                    "culprit": "src/auth.py:verify_token",
                },
            }
            res2 = self.client.post("/api/alerts?repo=org/payments", json=sentry_payload)
            self.assertEqual(res2.status_code, 200)
            body2 = res2.json()
            self.assertEqual(body2["incidents"][0]["source"], "sentry")
            self.assertEqual(body2["incidents"][0]["incident_id"], "INC-SENTRY-sen999888777")

    def test_incremental_push_reparses_only_changed_files_and_deletes_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Create initial files & git repo
            auth_py = os.path.join(tmp, "auth.py")
            util_py = os.path.join(tmp, "util.py")
            with open(auth_py, "w", encoding="utf-8") as f:
                f.write("def login():\n    return True\n")
            with open(util_py, "w", encoding="utf-8") as f:
                f.write("def old_helper():\n    return 1\n")

            subprocess.run(["git", "init"], cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=tmp, check=True, capture_output=True)
            sha1 = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=tmp, check=True, capture_output=True, text=True).stdout.strip()

            # Commit 2: modify auth.py and remove util.py
            with open(auth_py, "w", encoding="utf-8") as f:
                f.write("def login():\n    return verify()\n\ndef verify():\n    return True\n")
            os.remove(util_py)
            subprocess.run(["git", "add", "-A"], cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "update auth and drop util"], cwd=tmp, check=True, capture_output=True)

            recorded_queries = []
            fake_graph = MagicMock()
            fake_graph.query.side_effect = lambda cypher, params=None: (
                recorded_queries.append((cypher, params or {})) or SimpleNamespace(result_set=[])
            )

            watcher = GitHubWatcher.__new__(GitHubWatcher)
            watcher.graph_name = "codebase_graph_tmp"
            watcher.graph = fake_graph
            watcher.db = MagicMock()
            watcher.tools = MagicMock()

            sync_out = watcher.sync_repository_from_git(tmp, since_sha=sha1, pull=False, repo_display_name="tmp")
            self.assertEqual(sync_out["status"], "SYNCED")
            self.assertIn("auth.py", sync_out["changed_files"])
            self.assertIn("util.py", sync_out["removed_files"])
            self.assertEqual(sync_out["files_reparsed"], 1)
            self.assertEqual(sync_out["files_removed"], 1)
            self.assertEqual(sync_out["functions_updated"], 2)

            delete_paths = [p.get("path") for c, p in recorded_queries if "DETACH DELETE fn, f" in c]
            self.assertEqual(set(delete_paths), {"auth.py", "util.py"})

    def test_codebase_sync_endpoint_updates_registry(self):
        fake_watcher = MagicMock()
        fake_watcher.sync_repository_from_git.return_value = {
            "status": "SYNCED",
            "graph_name": "codebase_graph_org__app",
            "previous_sha": "abc1111",
            "current_sha": "def2222",
            "changed_files": ["src/app.py"],
            "removed_files": [],
            "files_reparsed": 1,
            "files_removed": 0,
            "functions_updated": 3,
            "calls_updated": 2,
        }
        with patch("src.api._make_github_watcher", return_value=fake_watcher), \
             patch(
                 "src.api.REPO_REGISTRY.get_repo",
                 return_value={"name": "org/app", "local_path": ".", "last_sha": "abc1111"},
             ), \
             patch("src.api.REPO_REGISTRY.upsert_repo") as mock_upsert:
            res = self.client.post("/api/codebase/sync", json={"repo": "org/app", "pull": False})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["current_sha"], "def2222")
        mock_upsert.assert_called_once()


class TestScopedASTCallResolution(unittest.TestCase):
    def test_disambiguates_same_named_functions_by_import_scope_and_tags_parser_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "a.py"), "w", encoding="utf-8") as f:
                f.write("def run():\n    return 'a'\n")
            with open(os.path.join(tmp, "b.py"), "w", encoding="utf-8") as f:
                f.write("def run():\n    return 'b'\n")
            with open(os.path.join(tmp, "caller.py"), "w", encoding="utf-8") as f:
                f.write("from b import run\n\ndef main():\n    return run()\n")
            with open(os.path.join(tmp, "unrelated.py"), "w", encoding="utf-8") as f:
                f.write("def other():\n    return run()\n")
            with open(os.path.join(tmp, "helper.js"), "w", encoding="utf-8") as f:
                f.write("import { x } from './mod';\nfunction jsEntry() { x(); }\n")

            parser = CodebaseParser(tmp)
            data = parser.parse_repository()

            self.assertEqual(data["parser_capabilities"]["ast_languages"], ["python"])
            modes = {f["path"]: f["parser_mode"] for f in data["files"]}
            self.assertEqual(modes["caller.py"], "python_ast")
            self.assertEqual(modes["helper.js"], "regex_heuristic")

            calls_by_caller = {c["caller_func"]: c for c in data["calls"]}
            self.assertEqual(calls_by_caller["caller.py::main"]["callee_id"], "b.py::run")
            self.assertEqual(calls_by_caller["caller.py::main"]["resolution"], "imported")
            self.assertIsNone(calls_by_caller["unrelated.py::other"]["callee_id"])
            self.assertEqual(calls_by_caller["unrelated.py::other"]["resolution"], "ambiguous_unresolved")

            # Verify CodebaseGraphSeeder skips ambiguous calls and binds callee_id for resolved calls
            fake_graph = MagicMock()
            fake_graph.query.side_effect = [
                SimpleNamespace(result_set=[]),  # MATCH (n) DETACH DELETE n
            ] + [SimpleNamespace(result_set=[])] * 40 + [
                SimpleNamespace(result_set=[[10]]),
                SimpleNamespace(result_set=[[12]]),
            ]
            # Simpler dynamic mock returning scalar counts at the end:
            queries = []

            def _mock_q(cypher, params=None):
                queries.append((cypher, params or {}))
                if "RETURN count(n)" in cypher or "RETURN count(r)" in cypher:
                    return SimpleNamespace(result_set=[[5]])
                return SimpleNamespace(result_set=[])

            fake_graph.query.side_effect = _mock_q
            seeder = CodebaseGraphSeeder.__new__(CodebaseGraphSeeder)
            seeder.graph_name = "codebase_graph_tmp"
            seeder.graph = fake_graph
            seeder.ingest_codebase(data)

            call_queries = [(c, p) for c, p in queries if "MERGE (caller)-[r:CALLS" in c]
            caller_ids = {p["caller_id"]: p for _, p in call_queries}
            self.assertIn("caller.py::main", caller_ids)
            self.assertEqual(caller_ids["caller.py::main"]["callee_id"], "b.py::run")
            self.assertNotIn("unrelated.py::other", caller_ids)


if __name__ == "__main__":
    unittest.main()
