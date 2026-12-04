"""
GitHub Webhook, Continuous Incremental Sync & Alert Telemetry Engine.
Connects GitHub repositories and observability tools (Prometheus Alertmanager / Sentry)
to FalkorDB for live commit tracking, incremental git-diff AST updates, and blast radius triage.
"""

import os
import subprocess
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from falkordb import FalkorDB

from src.code_graph_seeder import CodebaseGraphSeeder
from src.code_parser import CodebaseParser
from src.code_tools import CodebaseTools
from src.db_connection import repo_to_graph_name


def _normalize_rel_path(path: str) -> str:
    return path.strip().replace("\\", "/").lstrip("./")


def _extract_alerts_from_payload(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    Normalizes Prometheus Alertmanager, Sentry, or generic SRE alert webhooks into
    a unified list of incident descriptors.
    """
    alerts_out: List[Dict[str, Any]] = []

    # 1. Prometheus Alertmanager format: {"alerts": [...], ...}
    if isinstance(payload.get("alerts"), list) and payload["alerts"]:
        for idx, item in enumerate(payload["alerts"]):
            labels = item.get("labels") or {}
            annotations = item.get("annotations") or {}
            status_raw = str(item.get("status", "firing")).lower()
            inc_status = "RESOLVED" if status_raw == "resolved" else "ACTIVE"
            severity = str(labels.get("severity", "HIGH")).upper()
            service = labels.get("service") or labels.get("job") or payload.get("service") or "unknown-service"
            func = labels.get("function") or labels.get("failing_function") or ""
            fpath = labels.get("file") or labels.get("failing_file") or ""
            title = labels.get("alertname") or annotations.get("summary") or f"Alert on {service}"
            msg = annotations.get("description") or annotations.get("summary") or title
            fingerprint = item.get("fingerprint") or f"AM-{int(time.time())}-{idx}"
            alerts_out.append({
                "source": "alertmanager",
                "incident_id": f"INC-AM-{fingerprint[:12]}",
                "title": title,
                "service": service,
                "severity": severity,
                "status": inc_status,
                "failing_function": func,
                "failing_file": fpath,
                "error_message": msg,
                "timestamp": item.get("startsAt") or datetime.now(timezone.utc).isoformat(),
            })
        return alerts_out

    # 2. Sentry webhook format: {"event": {...}, "project_slug": "..."} or {"data": {"issue": ...}}
    if "event" in payload or ("data" in payload and isinstance(payload.get("data"), dict) and "issue" in payload["data"]):
        event = payload.get("event") or {}
        issue = (payload.get("data") or {}).get("issue") or {}
        title = event.get("title") or issue.get("title") or payload.get("message") or "Sentry Exception"
        culprit = event.get("culprit") or issue.get("culprit") or ""
        service = payload.get("project_slug") or payload.get("project_name") or payload.get("service") or "app-service"
        level = str(event.get("level") or issue.get("level") or "error").upper()
        severity = "CRITICAL" if level in {"FATAL", "CRITICAL"} else ("HIGH" if level == "ERROR" else "MEDIUM")
        func = payload.get("failing_function") or (culprit.split(".")[-1].split(" ")[0] if culprit else "")
        fpath = payload.get("failing_file") or (culprit.split(":")[0] if ":" in culprit else "")
        event_id = str(event.get("event_id") or issue.get("shortId") or int(time.time()))
        alerts_out.append({
            "source": "sentry",
            "incident_id": f"INC-SENTRY-{event_id[:12]}",
            "title": title,
            "service": service,
            "severity": severity,
            "status": "ACTIVE",
            "failing_function": func,
            "failing_file": fpath,
            "error_message": payload.get("message") or title,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        return alerts_out

    # 3. Generic SRE / Telemetry alert JSON
    service = str(payload.get("service") or payload.get("service_id") or "core-service")
    title = str(payload.get("title") or payload.get("alertname") or f"Production alert on {service}")
    err = str(payload.get("error_message") or payload.get("message") or payload.get("symptom") or title)
    inc_id = str(payload.get("incident_id") or f"INC-ALT-{int(time.time())}")
    alerts_out.append({
        "source": str(payload.get("source") or "generic"),
        "incident_id": inc_id,
        "title": title,
        "service": service,
        "severity": str(payload.get("severity") or "HIGH").upper(),
        "status": "RESOLVED" if str(payload.get("status", "ACTIVE")).upper() == "RESOLVED" else "ACTIVE",
        "failing_function": str(payload.get("failing_function") or payload.get("function") or ""),
        "failing_file": str(payload.get("failing_file") or payload.get("file") or ""),
        "error_message": err,
        "timestamp": payload.get("timestamp") or datetime.now(timezone.utc).isoformat(),
    })
    return alerts_out


class GitHubWatcher:
    def __init__(
        self,
        host: Optional[str] = None,
        port: Optional[int] = None,
        graph_name: Optional[str] = None,
        repo: Optional[str] = None,
    ):
        self.host = host if (host is not None and host != "localhost") else os.getenv("FALKORDB_HOST", "localhost")
        self.port = port if (port is not None and port != 6379) else int(os.getenv("FALKORDB_PORT", 6379))
        self.graph_name = graph_name or repo_to_graph_name(repo)
        self.tools = CodebaseTools(host=self.host, port=self.port, graph_name=self.graph_name)
        self.password = os.getenv("FALKORDB_PASSWORD") or None
        self.username = os.getenv("FALKORDB_USERNAME") or None
        kwargs: Dict[str, Any] = {"host": self.host, "port": self.port}
        if self.password:
            kwargs["password"] = self.password
        if self.username:
            kwargs["username"] = self.username
        self.db = FalkorDB(**kwargs)
        self.graph = self.db.select_graph(self.graph_name)

    def _incrementally_reparse_files(
        self,
        local_repo_path: str,
        changed_files: List[str],
        removed_files: Optional[List[str]] = None,
        repo_display_name: Optional[str] = None,
    ) -> Dict[str, int]:
        """
        Deletes stale AST nodes for removed/changed files and re-parses modified/added files
        directly into the active FalkorDB graph namespace.
        """
        removed_set = {_normalize_rel_path(p) for p in (removed_files or []) if p}
        changed_list = sorted({_normalize_rel_path(p) for p in changed_files if p} - removed_set)
        parser = CodebaseParser(local_repo_path)
        repo_name = repo_display_name or parser.display_name

        files_removed = 0
        files_reparsed = 0
        functions_updated = 0
        calls_updated = 0

        # Delete stale File & Function nodes for removed + modified files
        for rel_path in sorted(removed_set | set(changed_list)):
            self.graph.query(
                """
                MATCH (f:File {path: $path})
                OPTIONAL MATCH (f)-[:DEFINES]->(fn:Function)
                DETACH DELETE fn, f
                """,
                {"path": rel_path},
            )
            if rel_path in removed_set:
                files_removed += 1

        # Re-parse modified/added files on disk and upsert into FalkorDB
        for rel_path in changed_list:
            full_path = os.path.join(parser.repo_path, rel_path)
            if not os.path.isfile(full_path):
                continue

            file_info: Optional[Dict[str, Any]] = None
            if rel_path.endswith(".py"):
                file_info = parser._parse_python_file(full_path, rel_path)
            elif rel_path.endswith((".c", ".h", ".cpp", ".rs", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".go")):
                file_info = parser._parse_generic_code_file(full_path, rel_path)

            if not file_info:
                continue

            files_reparsed += 1
            fnode = file_info["file"]
            self.graph.query(
                """
                MERGE (r:Repository {name: $repo_name})
                CREATE (file:File {path: $path, name: $name, loc: $loc, parser_mode: $parser_mode})
                CREATE (r)-[:CONTAINS]->(file)
                """,
                {
                    "repo_name": repo_name,
                    "path": fnode["path"],
                    "name": fnode["name"],
                    "loc": fnode["lines_of_code"],
                    "parser_mode": fnode.get("parser_mode", "python_ast" if rel_path.endswith(".py") else "regex_heuristic"),
                },
            )

            for fn in file_info.get("functions", []):
                self.graph.query(
                    """
                    MATCH (file:File {path: $file_path})
                    CREATE (func:Function {
                        id: $id,
                        name: $name,
                        file: $file_path,
                        start_line: $start_line,
                        end_line: $end_line,
                        docstring: $docstring
                    })
                    CREATE (file)-[:DEFINES]->(func)
                    """,
                    {
                        "file_path": fn["file"],
                        "id": fn["id"],
                        "name": fn["name"],
                        "start_line": fn["start_line"],
                        "end_line": fn["end_line"],
                        "docstring": fn["docstring"],
                    },
                )
                functions_updated += 1

            for call in file_info.get("calls", []):
                # Same-file exact match first, otherwise fallback to name match
                self.graph.query(
                    """
                    MATCH (caller:Function {id: $caller_id})
                    OPTIONAL MATCH (local_callee:Function {id: $local_callee_id})
                    OPTIONAL MATCH (named_callee:Function {name: $callee_name})
                    WITH caller, coalesce(local_callee, named_callee) AS callee
                    WHERE callee IS NOT NULL AND caller <> callee
                    MERGE (caller)-[r:CALLS {line: $line}]->(callee)
                    """,
                    {
                        "caller_id": call["caller_func"],
                        "local_callee_id": f"{rel_path}::{call['callee_name']}",
                        "callee_name": call["callee_name"],
                        "line": call["line_number"],
                    },
                )
                calls_updated += 1

        return {
            "files_reparsed": files_reparsed,
            "files_removed": files_removed,
            "functions_updated": functions_updated,
            "calls_updated": calls_updated,
        }

    def sync_repository_from_git(
        self,
        local_repo_path: str,
        since_sha: Optional[str] = None,
        pull: bool = True,
        repo_display_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Pulls latest commits in a cloned/local repo (optional), computes changed files
        via `git diff --name-status <since_sha>..HEAD`, and incrementally re-parses AST nodes.
        """
        abs_path = os.path.abspath(local_repo_path)
        if not os.path.isdir(abs_path):
            raise FileNotFoundError(f"Repository path not found: {abs_path}")

        git_env = os.environ.copy()
        git_env["GIT_TERMINAL_PROMPT"] = "0"
        if pull:
            subprocess.run(["git", "pull", "--ff-only"], cwd=abs_path, capture_output=True, text=True, timeout=20, env=git_env)

        head_res = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=abs_path, capture_output=True, text=True, check=True)
        head_sha = head_res.stdout.strip()

        changed_files: List[str] = []
        removed_files: List[str] = []

        base_ref = (since_sha or "").strip()
        if base_ref and base_ref.upper() not in {"HEAD", head_sha.upper()}:
            diff_res = subprocess.run(
                ["git", "diff", "--name-status", f"{base_ref}..HEAD"],
                cwd=abs_path,
                capture_output=True,
                text=True,
            )
            if diff_res.returncode == 0:
                for line in diff_res.stdout.splitlines():
                    parts = line.split("\t", 1)
                    if len(parts) == 2:
                        status_code, fpath = parts[0].strip(), _normalize_rel_path(parts[1])
                        if status_code.startswith("D"):
                            removed_files.append(fpath)
                        else:
                            changed_files.append(fpath)
            else:
                base_ref = ""

        # Fallback if no valid base_ref: inspect latest commit diff
        if not base_ref and not changed_files and not removed_files:
            show_res = subprocess.run(
                ["git", "show", "--name-status", "--pretty=format:", "HEAD"],
                cwd=abs_path,
                capture_output=True,
                text=True,
            )
            for line in show_res.stdout.splitlines():
                parts = line.split("\t", 1)
                if len(parts) == 2:
                    status_code, fpath = parts[0].strip(), _normalize_rel_path(parts[1])
                    if status_code.startswith("D"):
                        removed_files.append(fpath)
                    else:
                        changed_files.append(fpath)

        ast_sync = self._incrementally_reparse_files(
            abs_path,
            changed_files=changed_files,
            removed_files=removed_files,
            repo_display_name=repo_display_name,
        )

        return {
            "status": "SYNCED",
            "graph_name": self.graph_name,
            "previous_sha": since_sha,
            "current_sha": head_sha,
            "changed_files": changed_files,
            "removed_files": removed_files,
            **ast_sync,
        }

    def handle_push_event(
        self,
        payload: Dict[str, Any],
        local_repo_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Incrementally ingests new git commits, modified files, and (when local_repo_path
        is available) refreshed AST Function/CALLS nodes from a GitHub 'push' webhook.
        """
        commits = payload.get("commits", [])
        repo_name = (
            payload.get("repository", {}).get("full_name")
            or payload.get("repository", {}).get("name")
            or "repository"
        )
        sender = payload.get("sender", {}).get("login", "developer")

        processed = []
        all_changed_files: List[str] = []
        all_removed_files: List[str] = []

        for c in commits:
            sha = c.get("id", "")[:8]
            full_sha = c.get("id", "")
            msg = c.get("message", "commit")
            author_info = c.get("author", {})
            author_name = author_info.get("name", sender)
            author_email = author_info.get("email", f"{sender}@github.com")
            now_iso = c.get("timestamp") or datetime.now(timezone.utc).isoformat()
            modified_files = [_normalize_rel_path(p) for p in (c.get("modified", []) + c.get("added", []))]
            removed_files = [_normalize_rel_path(p) for p in c.get("removed", [])]

            all_changed_files.extend(modified_files)
            all_removed_files.extend(removed_files)

            self.graph.query(
                """
                MERGE (eng:Engineer {email: $email})
                ON CREATE SET eng.name = $author
                CREATE (cm:Commit {
                    sha: $sha,
                    full_sha: $full_sha,
                    message: $message,
                    date: $date
                })
                CREATE (cm)-[:AUTHORED_BY]->(eng)
                """,
                {
                    "email": author_email,
                    "author": author_name,
                    "sha": sha,
                    "full_sha": full_sha,
                    "message": msg,
                    "date": now_iso,
                },
            )

            for mf in modified_files:
                self.graph.query(
                    """
                    MERGE (f:File {path: $path})
                    ON CREATE SET f.name = $name, f.loc = 50
                    WITH f
                    MATCH (cm:Commit {sha: $sha})
                    MERGE (cm)-[:MODIFIED]->(f)
                    """,
                    {
                        "path": mf,
                        "name": mf.split("/")[-1],
                        "sha": sha,
                    },
                )

            processed.append({
                "sha": sha,
                "message": msg,
                "author": author_name,
                "files_modified": len(modified_files),
                "files_removed": len(removed_files),
            })

        ast_sync: Dict[str, int] = {
            "files_reparsed": 0,
            "files_removed": 0,
            "functions_updated": 0,
            "calls_updated": 0,
        }
        if local_repo_path and os.path.isdir(local_repo_path) and (all_changed_files or all_removed_files):
            try:
                ast_sync = self._incrementally_reparse_files(
                    local_repo_path=local_repo_path,
                    changed_files=all_changed_files,
                    removed_files=all_removed_files,
                    repo_display_name=repo_name,
                )
            except Exception:
                pass

        return {
            "status": "INGESTED",
            "repository": repo_name,
            "graph_name": self.graph_name,
            "commits_ingested": len(processed),
            "ast_sync": ast_sync,
            "details": processed,
        }

    def handle_ci_failure_event(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Analyzes a CI/CD build or test failure webhook:
        Identifies failing function -> computes blast radius -> creates PR review bot comment.
        """
        failing_func = payload.get("failing_function", "verify_token")
        failing_file = payload.get("failing_file", "src/auth.py")
        error_msg = payload.get("error_message", "AssertionError: token expired")
        commit_sha = payload.get("commit_sha", "HEAD")
        pr_number = payload.get("pr_number", 42)

        blast = self.tools.calculate_function_blast_radius(failing_func)
        ticket = self.tools.generate_revert_ticket(failing_func, error_msg)

        inc_id = f"INC-CI-{pr_number}"
        try:
            self.graph.query(
                """
                MERGE (i:Incident {id: $id})
                SET i.failing_function = $func,
                    i.failing_file = $file,
                    i.error_message = $error,
                    i.commit_sha = $sha,
                    i.pr_number = $pr,
                    i.status = 'ACTIVE',
                    i.severity = 'HIGH',
                    i.source = 'github_ci',
                    i.timestamp = $ts,
                    i.impacted_count = $impacted_count
                """,
                {
                    "id": inc_id,
                    "func": failing_func,
                    "file": failing_file,
                    "error": error_msg,
                    "sha": commit_sha,
                    "pr": pr_number,
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "impacted_count": blast.get("total_impacted_functions", 0),
                },
            )
        except Exception:
            pass

        bot_comment = f"""### GraphOps Autonomous Incident & Blast Radius Report
> **CI/CD Failure Detected in PR #{pr_number}**  
> *Analyzed via FalkorDB GraphBLAS Engine*

* **Broken Component**: `{failing_file}` -> `def {failing_func}()`
* **Error Trigger**: `{error_msg}`
* **Cascading Blast Radius**: **{blast['total_impacted_functions']} functions** across **{blast['total_affected_files']} files**
* **Impacted Upstream Callers**: {', '.join([f"`{fn['function_name']}`" for fn in blast.get('impacted_functions', [])[:5]]) or 'None'}
* **Culprit Author**: **{ticket['culprit_author']}** (`{ticket['culprit_commit']}`)
* **Automated Action**: `{ticket['recommended_action']}`
"""

        return {
            "status": "ANALYZED",
            "incident_id": inc_id,
            "failing_function": failing_func,
            "blast_radius": blast,
            "revert_ticket": ticket,
            "github_pr_comment": bot_comment,
        }

    def handle_alert_event(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Ingests Prometheus Alertmanager, Sentry, or generic production telemetry webhooks
        and creates/updates :Incident nodes in FalkorDB + links to affected :Service when present.
        """
        normalized = _extract_alerts_from_payload(payload)
        ingested: List[Dict[str, Any]] = []

        cb_graph = None
        try:
            cb_graph = self.db.select_graph("company_brain")
        except Exception:
            cb_graph = None

        for alert in normalized:
            blast_count = 0
            if alert["failing_function"]:
                try:
                    blast = self.tools.calculate_function_blast_radius(alert["failing_function"])
                    blast_count = blast.get("total_impacted_functions", 0)
                except Exception:
                    blast_count = 0

            # Persist into repo-scoped codebase_graph
            self.graph.query(
                """
                MERGE (i:Incident {id: $id})
                SET i.title = $title,
                    i.service = $service,
                    i.failing_function = $func,
                    i.failing_file = $file,
                    i.error_message = $error,
                    i.severity = $severity,
                    i.status = $status,
                    i.source = $source,
                    i.timestamp = $ts,
                    i.impacted_count = $impacted_count
                """,
                {
                    "id": alert["incident_id"],
                    "title": alert["title"],
                    "service": alert["service"],
                    "func": alert["failing_function"],
                    "file": alert["failing_file"],
                    "error": alert["error_message"],
                    "severity": alert["severity"],
                    "status": alert["status"],
                    "source": alert["source"],
                    "ts": alert["timestamp"],
                    "impacted_count": blast_count,
                },
            )

            # Also mirror into company_brain and link (:Incident)-[:AFFECTS]->(:Service) if matched
            if cb_graph is not None:
                try:
                    cb_graph.query(
                        """
                        MERGE (i:Incident {id: $id})
                        SET i.title = $title,
                            i.severity = $severity,
                            i.symptom = $error,
                            i.status = $status,
                            i.source = $source,
                            i.detectedAt = $ts
                        WITH i
                        OPTIONAL MATCH (s:Service)
                        WHERE s.id = $service OR toLower(s.name) = toLower($service)
                        FOREACH (_ IN CASE WHEN s IS NOT NULL THEN [1] ELSE [] END |
                            MERGE (i)-[:AFFECTS]->(s)
                        )
                        """,
                        {
                            "id": alert["incident_id"],
                            "title": alert["title"],
                            "severity": alert["severity"],
                            "error": alert["error_message"],
                            "status": alert["status"],
                            "source": alert["source"],
                            "ts": alert["timestamp"],
                            "service": alert["service"],
                        },
                    )
                except Exception:
                    pass

            ingested.append({**alert, "impacted_functions_count": blast_count})

        return {
            "status": "INGESTED",
            "graph_name": self.graph_name,
            "ingested_count": len(ingested),
            "incidents": ingested,
        }
