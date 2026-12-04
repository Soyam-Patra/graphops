"""
Persistent Multi-Repo Registry & Session Store backed by FalkorDB ('graphops_meta').
Maintains per-repository graph namespacing, last indexed revisions, and cached snapshots,
with a thread-safe in-memory mirror when FalkorDB is unavailable.
"""

import json
import os
import socket
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from src.db_connection import get_falkordb_client, repo_to_graph_name

META_GRAPH = "graphops_meta"


class RepoRegistry:
    """Stores indexed repository metadata and snapshots in FalkorDB + memory."""

    def __init__(self, graph_name: str = META_GRAPH):
        self.graph_name = graph_name
        self._lock = threading.Lock()
        self._repos: Dict[str, Dict[str, Any]] = {}
        self._snapshots: Dict[str, Dict[str, Any]] = {}
        self._active_repo_id: Optional[str] = None

    def _select_graph(self, name: Optional[str] = None):
        host = os.getenv("FALKORDB_HOST", "localhost")
        port = int(os.getenv("FALKORDB_PORT", 6379))
        if not os.getenv("FALKORDB_URL"):
            sock = socket.create_connection((host, port), timeout=0.5)
            sock.close()
        client = get_falkordb_client()
        return client.select_graph(name or self.graph_name)

    def upsert_repo(
        self,
        repo_id: str,
        name: str,
        url: Optional[str] = None,
        local_path: Optional[str] = None,
        last_sha: str = "HEAD",
        files_count: int = 0,
        functions_count: int = 0,
        calls_count: int = 0,
        commits_count: int = 0,
        falkordb_online: bool = True,
        snapshot: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Registers or updates an indexed repository and sets it active."""
        graph_name = repo_to_graph_name(repo_id or name)
        now_iso = datetime.now(timezone.utc).isoformat()
        record = {
            "repo_id": repo_id,
            "name": name,
            "graph_name": graph_name,
            "url": url or "",
            "local_path": local_path or "",
            "last_sha": last_sha,
            "files_count": files_count,
            "functions_count": functions_count,
            "calls_count": calls_count,
            "commits_count": commits_count,
            "falkordb_online": falkordb_online,
            "updated_at": now_iso,
        }

        with self._lock:
            self._repos[repo_id] = record
            self._active_repo_id = repo_id
            if snapshot is not None:
                self._snapshots[repo_id] = snapshot

        try:
            g = self._select_graph()
            g.query(
                """
                MERGE (r:IndexedRepository {repo_id: $repo_id})
                SET r.name = $name,
                    r.graph_name = $graph_name,
                    r.url = $url,
                    r.local_path = $local_path,
                    r.last_sha = $last_sha,
                    r.files_count = $files_count,
                    r.functions_count = $functions_count,
                    r.calls_count = $calls_count,
                    r.commits_count = $commits_count,
                    r.updated_at = $updated_at
                """,
                {
                    "repo_id": repo_id,
                    "name": name,
                    "graph_name": graph_name,
                    "url": url or "",
                    "local_path": local_path or "",
                    "last_sha": last_sha,
                    "files_count": files_count,
                    "functions_count": functions_count,
                    "calls_count": calls_count,
                    "commits_count": commits_count,
                    "updated_at": now_iso,
                },
            )
        except Exception:
            pass

        return record

    def list_repos(self) -> List[Dict[str, Any]]:
        """Lists all indexed repositories from FalkorDB meta graph, falling back to memory."""
        try:
            g = self._select_graph()
            res = g.query(
                """
                MATCH (r:IndexedRepository)
                RETURN r.repo_id, r.name, r.graph_name, r.url, r.local_path,
                       r.last_sha, r.files_count, r.functions_count, r.calls_count,
                       r.commits_count, r.updated_at
                ORDER BY r.updated_at DESC
                """
            ).result_set
            db_repos = [
                {
                    "repo_id": r[0],
                    "name": r[1],
                    "graph_name": r[2],
                    "url": r[3],
                    "local_path": r[4],
                    "last_sha": r[5],
                    "files_count": r[6],
                    "functions_count": r[7],
                    "calls_count": r[8],
                    "commits_count": r[9],
                    "updated_at": r[10],
                    "falkordb_online": True,
                }
                for r in res
            ]
            if db_repos:
                with self._lock:
                    for item in db_repos:
                        self._repos.setdefault(item["repo_id"], item)
                return db_repos
        except Exception:
            pass

        with self._lock:
            return sorted(
                self._repos.values(),
                key=lambda x: x.get("updated_at", ""),
                reverse=True,
            )

    def get_repo(self, repo_id: str) -> Optional[Dict[str, Any]]:
        """Returns metadata for a specific indexed repository."""
        with self._lock:
            if repo_id in self._repos:
                return dict(self._repos[repo_id])
        for r in self.list_repos():
            if r.get("repo_id") == repo_id or r.get("name") == repo_id:
                return r
        return None

    def get_snapshot(self, repo_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Returns cached AST/graph snapshot for the given or active repo."""
        with self._lock:
            target = repo_id or self._active_repo_id
            if target and target in self._snapshots:
                return self._snapshots[target]
        return None

    def get_active_repo_id(self) -> Optional[str]:
        with self._lock:
            return self._active_repo_id

    def set_active_repo_id(self, repo_id: Optional[str]) -> None:
        with self._lock:
            self._active_repo_id = repo_id

    def delete_repo(self, repo_id: str) -> Dict[str, Any]:
        """Deletes the isolated FalkorDB graph and registry metadata for repo_id."""
        graph_name = repo_to_graph_name(repo_id)
        with self._lock:
            self._repos.pop(repo_id, None)
            self._snapshots.pop(repo_id, None)
            if self._active_repo_id == repo_id:
                self._active_repo_id = next(iter(self._repos), None)

        db_deleted = False
        try:
            repo_graph = self._select_graph(graph_name)
            repo_graph.query("MATCH (n) DETACH DELETE n")
            meta_graph = self._select_graph(self.graph_name)
            meta_graph.query(
                "MATCH (r:IndexedRepository {repo_id: $repo_id}) DETACH DELETE r",
                {"repo_id": repo_id},
            )
            db_deleted = True
        except Exception:
            pass

        return {
            "status": "DELETED",
            "repo_id": repo_id,
            "graph_name": graph_name,
            "falkordb_deleted": db_deleted,
        }

    def save_session(self, authenticated: bool, user: Optional[Dict[str, Any]], repos: List[Dict[str, Any]]) -> None:
        """Persists non-sensitive GitHub session profile (no tokens) to graphops_meta."""
        try:
            g = self._select_graph()
            g.query(
                """
                MERGE (s:GitHubSession {id: 'active'})
                SET s.authenticated = $auth,
                    s.user_json = $user_json,
                    s.repos_json = $repos_json,
                    s.updated_at = $updated_at
                """,
                {
                    "auth": bool(authenticated),
                    "user_json": json.dumps(user) if user else "",
                    "repos_json": json.dumps(repos[:50]),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                },
            )
        except Exception:
            pass

    def load_session(self) -> Optional[Dict[str, Any]]:
        """Loads persisted non-sensitive GitHub session from graphops_meta if present."""
        try:
            g = self._select_graph()
            res = g.query(
                "MATCH (s:GitHubSession {id: 'active'}) RETURN s.authenticated, s.user_json, s.repos_json"
            ).result_set
            if res and res[0][0]:
                user = json.loads(res[0][1]) if res[0][1] else None
                repos = json.loads(res[0][2]) if res[0][2] else []
                return {"authenticated": True, "user": user, "repos": repos}
        except Exception:
            pass
        return None


REPO_REGISTRY = RepoRegistry()
