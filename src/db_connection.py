"""
Central FalkorDB Connection Manager.
Reads environment variables (FALKORDB_URL, FALKORDB_HOST, FALKORDB_PORT, FALKORDB_PASSWORD, FALKORDB_USERNAME)
so that the application seamlessly runs locally, in Docker, on Render, or with FalkorDB Cloud.
"""

import os
import re
from typing import Optional
from falkordb import FalkorDB

DEFAULT_CODEBASE_GRAPH = "codebase_graph"


def repo_to_graph_name(repo: Optional[str] = None) -> str:
    """
    Maps a repository identifier (e.g. 'Soyam-Patra/CineVision-AI') to an isolated
    FalkorDB graph keyspace ('codebase_graph__soyam_patra__cinevision_ai').
    Returns 'codebase_graph' when repo is unset or default for backwards compatibility.
    """
    if not repo:
        return DEFAULT_CODEBASE_GRAPH
    cleaned = repo.strip()
    if not cleaned or cleaned.lower() in {"default", "codebase_graph", "."}:
        return DEFAULT_CODEBASE_GRAPH
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", cleaned.lower()).strip("_")
    if not slug or slug in {"graphops", "soyam_patra_graphops"}:
        return DEFAULT_CODEBASE_GRAPH
    return f"{DEFAULT_CODEBASE_GRAPH}__{slug}"


def get_falkordb_client(
    host: Optional[str] = None,
    port: Optional[int] = None,
    password: Optional[str] = None
) -> FalkorDB:
    """
    Returns a connected FalkorDB client, prioritizing environment variables
    for frictionless deployment on Render, Docker, or FalkorDB Cloud.
    """
    url = os.getenv("FALKORDB_URL")
    if url:
        return FalkorDB.from_url(url)

    db_host = os.getenv("FALKORDB_HOST") or host or "localhost"
    db_port_env = os.getenv("FALKORDB_PORT")
    db_port = int(db_port_env) if db_port_env else (port or 6379)
    db_password = os.getenv("FALKORDB_PASSWORD") or password or None
    db_username = os.getenv("FALKORDB_USERNAME") or None

    kwargs = {"host": db_host, "port": db_port}
    if db_password:
        kwargs["password"] = db_password
    if db_username:
        kwargs["username"] = db_username

    return FalkorDB(**kwargs)
