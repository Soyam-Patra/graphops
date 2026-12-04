"""
Unit and integration tests for Module 2 (Multi-Repo Graph Isolation & Persistence)
and Module 6 (Async Background Jobs & Graph Pagination/Filtering).
"""

import time
import unittest
from unittest.mock import patch, MagicMock
from fastapi.testclient import TestClient

from src.api import app
from src.db_connection import repo_to_graph_name
from src.repo_registry import RepoRegistry, REPO_REGISTRY
from src.job_manager import JobManager


class TestMultiRepoIsolationAndJobs(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_repo_to_graph_name_mapping(self):
        self.assertEqual(repo_to_graph_name(None), "codebase_graph")
        self.assertEqual(repo_to_graph_name(""), "codebase_graph")
        self.assertEqual(repo_to_graph_name("graphops"), "codebase_graph")
        self.assertEqual(repo_to_graph_name("Soyam-Patra/graphops"), "codebase_graph")
        self.assertEqual(
            repo_to_graph_name("Soyam-Patra/CineVision-AI"),
            "codebase_graph__soyam_patra_cinevision_ai",
        )
        self.assertNotEqual(
            repo_to_graph_name("org/service-a"),
            repo_to_graph_name("org/service-b"),
        )

    def test_repo_registry_crud_isolation(self):
        reg = RepoRegistry()
        reg.upsert_repo("org/repo-a", "org/repo-a", files_count=10, functions_count=40)
        reg.upsert_repo("org/repo-b", "org/repo-b", files_count=3, functions_count=8)

        repos = reg.list_repos()
        ids = {r["repo_id"] for r in repos}
        self.assertIn("org/repo-a", ids)
        self.assertIn("org/repo-b", ids)
        self.assertEqual(reg.get_active_repo_id(), "org/repo-b")

        del_res = reg.delete_repo("org/repo-a")
        self.assertEqual(del_res["status"], "DELETED")
        remaining_ids = {r["repo_id"] for r in reg.list_repos()}
        self.assertNotIn("org/repo-a", remaining_ids)
        self.assertIn("org/repo-b", remaining_ids)

    @patch("src.api.CodebaseParser")
    @patch("src.api.CodebaseGraphSeeder")
    def test_multi_repo_switching_and_graph_pagination(self, mock_seeder_cls, mock_parser_cls):
        mock_seeder = MagicMock()
        mock_seeder.ingest_codebase.side_effect = ConnectionError("DB offline for unit test")
        mock_seeder_cls.return_value = mock_seeder

        # 1. Index Repo Alpha
        p_alpha = MagicMock()
        p_alpha.parse_repository.return_value = {
            "repository": "alpha",
            "repo_path": "/tmp/alpha",
            "files": [{"path": "src/a.py", "name": "a.py", "lines_of_code": 50}],
            "functions": [
                {"id": "src/a.py::fn1", "name": "fn1", "file": "src/a.py", "start_line": 1},
                {"id": "src/a.py::fn2", "name": "fn2", "file": "src/a.py", "start_line": 10},
            ],
            "calls": [{"caller_func": "src/a.py::fn1", "callee_name": "fn2", "line_number": 5}],
            "commits": [{"sha": "aaa1111", "message": "init alpha", "author": "Alice", "date": "2026-12-01"}],
        }

        # 2. Index Repo Beta
        p_beta = MagicMock()
        p_beta.parse_repository.return_value = {
            "repository": "beta",
            "repo_path": "/tmp/beta",
            "files": [
                {"path": "api/b.py", "name": "b.py", "lines_of_code": 80},
                {"path": "tests/t.py", "name": "t.py", "lines_of_code": 30},
            ],
            "functions": [
                {"id": "api/b.py::handler", "name": "handler", "file": "api/b.py", "start_line": 1},
                {"id": "tests/t.py::test_h", "name": "test_h", "file": "tests/t.py", "start_line": 1},
            ],
            "calls": [],
            "commits": [{"sha": "bbb2222", "message": "init beta", "author": "Bob", "date": "2026-12-02"}],
        }

        mock_parser_cls.side_effect = [p_alpha, p_beta]

        r1 = self.client.post("/api/github/monitor-repo", json={"repo_url": "https://github.com/org/alpha.git", "repo_name": "org/alpha"}).json()
        self.assertEqual(r1["status"], "SUCCESS")
        self.assertEqual(r1["graph_name"], "codebase_graph__org_alpha")

        r2 = self.client.post("/api/github/monitor-repo", json={"repo_url": "https://github.com/org/beta.git", "repo_name": "org/beta"}).json()
        self.assertEqual(r2["status"], "SUCCESS")
        self.assertEqual(r2["graph_name"], "codebase_graph__org_beta")

        # Overview must remain distinct per repo!
        ov_alpha = self.client.get("/api/codebase/overview?repo=org/alpha").json()
        ov_beta = self.client.get("/api/codebase/overview?repo=org/beta").json()
        self.assertEqual(ov_alpha["metrics"]["total_files"], 1)
        self.assertEqual(ov_alpha["indexed_revision"], "aaa1111")
        self.assertEqual(ov_beta["metrics"]["total_files"], 2)
        self.assertEqual(ov_beta["indexed_revision"], "bbb2222")

        # List repos & delete one
        listed = self.client.get("/api/codebase/repos").json()
        self.assertIn("org/alpha", {r["repo_id"] for r in listed["repos"]})
        self.assertIn("org/beta", {r["repo_id"] for r in listed["repos"]})

        # Graph pagination & file_prefix filtering on org/beta
        g_page1 = self.client.get("/api/codebase/graph?repo=org/beta&limit=2&offset=0").json()
        self.assertEqual(len(g_page1["nodes"]), 2)
        self.assertTrue(g_page1["pagination"]["has_more"])

        g_filtered = self.client.get("/api/codebase/graph?repo=org/beta&file_prefix=api/&node_types=File,Function").json()
        labels = {n["label"] for n in g_filtered["nodes"]}
        self.assertIn("handler", labels)
        self.assertNotIn("test_h", labels)

        # Clean up test entries
        self.client.delete("/api/codebase/repos/org/alpha")
        self.client.delete("/api/codebase/repos/org/beta")
        REPO_REGISTRY.set_active_repo_id(None)

    def test_job_manager_async_execution(self):
        jm = JobManager(max_workers=2)
        job = jm.submit("test_task", "unit", lambda x: {"snapshot": {"overview": {"val": x * 2}}}, 21)
        self.assertEqual(job["status"], "QUEUED")
        for _ in range(30):
            cur = jm.get(job["job_id"])
            if cur and cur["status"] == "COMPLETED":
                self.assertEqual(cur["result"]["snapshot"]["overview"]["val"], 42)
                return
            time.sleep(0.05)
        self.fail("Background job did not complete in time")

    @patch("src.api.CodebaseTools")
    def test_incidents_no_fake_fallback(self, mock_tools_cls):
        mock_tools = MagicMock()
        mock_tools.graph.query.return_value = MagicMock(result_set=[])
        mock_tools_cls.return_value = mock_tools

        res = self.client.get("/api/codebase/incidents").json()
        self.assertEqual(res["status"], "SUCCESS")
        self.assertEqual(res["incidents"], [])


if __name__ == "__main__":
    unittest.main()
