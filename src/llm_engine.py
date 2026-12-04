"""
Gemini LLM Reasoning & Schema-Aware NL->Cypher Engine for GraphOps.
Provides:
1. Read-only Cypher safety validation (rejects mutations on chat/NL queries).
2. Schema-aware Natural Language -> Cypher translation + grounded summarization.
3. Bounded Gemini function-calling reasoning loop for TriageAgent & RemediationAgent.
"""

import json
import os
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from google import genai
    from google.genai import types
except ImportError:
    genai = None  # type: ignore[assignment]
    types = None  # type: ignore[assignment]

DEFAULT_GEMINI_MODEL = os.getenv("GRAPHOPS_GEMINI_MODEL", "gemini-3.8-flash")

GRAPH_SCHEMAS_DESCRIPTION = """
You can query two FalkorDB graph schemas:

1. target_graph = "company_brain" (Production Service & Organization Graph):
   Nodes:
   - (:Service {id, name, tier, language, port})  -- tier can be 'Tier-0', 'Tier-1'
   - (:Database {id, name, engine})
   - (:Team {id, name, slack})
   - (:Engineer {name, email, role})
   - (:Commit {sha, message, pullRequest, timestamp})
   - (:Incident {id, title, severity, symptom, status, detectedAt})
   - (:Runbook {id, title, automatedAction, steps})
   Relationships:
   - (:Service)-[:CALLS {protocol, avgRps}]->(:Service)
   - (:Service)-[:DEPENDS_ON {mode}]->(:Database)
   - (:Team)-[:OWNS]->(:Service)
   - (:Engineer)-[:ON_CALL_FOR]->(:Team)
   - (:Commit)-[:AUTHORED_BY]->(:Engineer)
   - (:Commit)-[:DEPLOYED_TO]->(:Service)
   - (:Incident)-[:AFFECTS]->(:Service)
   - (:Incident)-[:TRIGGERED_BY]->(:Commit)
   - (:Incident)-[:MITIGATED_BY]->(:Runbook)

2. target_graph = "codebase_graph" (Repository AST & Provenance Graph):
   Nodes:
   - (:Repository {name, path})
   - (:File {path, name, loc})
   - (:Function {id, name, file, start_line, end_line, docstring})
   - (:Commit {sha, full_sha, message, date})
   - (:Engineer {name, email})
   - (:Incident {id, failing_function, failing_file, error_message, commit_sha, status, severity})
   - (:RecoveryAction {action_id, action_type, target_commit, target_function, status, verified_exit_code})
   Relationships:
   - (:Repository)-[:CONTAINS]->(:File)
   - (:File)-[:DEFINES]->(:Function)
   - (:Function)-[:CALLS {line}]->(:Function)
   - (:Commit)-[:MODIFIED]->(:File)
   - (:Commit)-[:AUTHORED_BY]->(:Engineer)
   - (:Commit)-[:REVERTED_BY]->(:RecoveryAction)
"""

_FORBIDDEN_CYPHER_PATTERN = re.compile(
    r"\b(CREATE|MERGE|DELETE|DETACH|SET|REMOVE|DROP|CALL|LOAD\s+CSV)\b",
    re.IGNORECASE,
)


def get_api_key() -> Optional[str]:
    """Returns configured Gemini API key if set."""
    key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    return key or None


def is_llm_available() -> bool:
    """Returns True when google-genai SDK and an API key are both available."""
    return bool(genai is not None and types is not None and get_api_key())


def get_genai_client():
    """Instantiates an authenticated google.genai Client."""
    if genai is None:
        raise RuntimeError("google-genai package is not installed in this Python environment.")
    api_key = get_api_key()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY (or GOOGLE_API_KEY) is not configured.")
    return genai.Client(api_key=api_key)


def is_readonly_cypher(cypher: str) -> Tuple[bool, str]:
    """
    Validates that a Cypher query is strictly read-only (MATCH/OPTIONAL MATCH/WITH/WHERE/RETURN/ORDER BY/LIMIT)
    and does not contain mutating clauses outside string literals.
    """
    if not cypher or not cypher.strip():
        return False, "Empty Cypher query."

    # Strip single/double quoted string literals and // comments before keyword scanning
    stripped = re.sub(r"//[^\n]*", " ", cypher)
    stripped = re.sub(r"'[^']*'|\"[^\"]*\"", " '' ", stripped)

    m = _FORBIDDEN_CYPHER_PATTERN.search(stripped)
    if m:
        return False, f"Forbidden mutating Cypher keyword detected: {m.group(1).upper()}"

    upper = stripped.upper()
    if "RETURN" not in upper:
        return False, "Read-only Cypher query must include a RETURN clause."
    if "MATCH" not in upper and not upper.lstrip().startswith("RETURN"):
        return False, "Read-only Cypher query must start with MATCH or RETURN."

    return True, "OK"


def generate_cypher_from_nl(question: str, repo_name: Optional[str] = None) -> Dict[str, Any]:
    """
    Uses Gemini to translate a natural language question into a read-only FalkorDB Cypher query.
    """
    client = get_genai_client()
    model_name = os.getenv("GRAPHOPS_GEMINI_MODEL", DEFAULT_GEMINI_MODEL)

    prompt = (
        f"{GRAPH_SCHEMAS_DESCRIPTION}\n\n"
        f"Active monitored repository context: {repo_name or 'Soyam-Patra/graphops'}\n"
        f"User Question: {question}\n\n"
        "Respond with a valid JSON object containing exactly:\n"
        '- "target_graph": either "company_brain" or "codebase_graph"\n'
        '- "cypher": a single read-only OpenCypher query compatible with FalkorDB (must use MATCH/RETURN, LIMIT <= 25, NO CREATE/MERGE/DELETE/SET/CALL)\n'
        '- "explanation": one concise sentence explaining what the query inspects\n'
    )

    response = client.models.generate_content(
        model=model_name,
        contents=prompt,
        config=types.GenerateContentConfig(
            system_instruction=(
                "You are a FalkorDB OpenCypher expert. Translate natural language SRE and "
                "code-topology questions into exact, read-only Cypher queries grounded strictly "
                "in the provided node labels, properties, and relationship types."
            ),
            response_mime_type="application/json",
        ),
    )

    raw_text = (response.text or "").strip()
    # Strip markdown code fences if present
    if raw_text.startswith("```"):
        raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.DOTALL).strip()

    parsed = json.loads(raw_text)
    target_graph = parsed.get("target_graph", "company_brain")
    if target_graph not in {"company_brain", "codebase_graph"}:
        target_graph = "company_brain"
    cypher = str(parsed.get("cypher", "")).strip()
    ok, reason = is_readonly_cypher(cypher)
    if not ok:
        raise ValueError(f"Generated Cypher rejected by safety validator: {reason}")

    return {
        "target_graph": target_graph,
        "cypher": cypher,
        "explanation": str(parsed.get("explanation", "")),
        "model": model_name,
    }


def summarize_cypher_results(question: str, cypher: str, records: List[Any]) -> str:
    """Summarizes FalkorDB query results concisely using Gemini, grounded strictly in returned rows."""
    if not records:
        return "Query executed successfully against FalkorDB and returned 0 matching records."

    client = get_genai_client()
    model_name = os.getenv("GRAPHOPS_GEMINI_MODEL", DEFAULT_GEMINI_MODEL)
    sample = records[:25]

    prompt = (
        f"User Question: {question}\n"
        f"Executed Cypher:\n{cypher}\n\n"
        f"Returned Records ({len(records)} total, showing up to 25):\n"
        f"{json.dumps(sample, default=str)}\n\n"
        "Summarize these exact database results clearly in 1-4 concise sentences. "
        "Cite only facts present in the returned records."
    )
    response = client.models.generate_content(
        model=model_name,
        contents=prompt,
    )
    return (response.text or "").strip() or f"Returned {len(records)} record(s)."


def run_tool_calling_agent(
    agent_name: str,
    system_instruction: str,
    user_prompt: str,
    tool_declarations: List[Dict[str, Any]],
    tool_handlers: Dict[str, Callable[..., Any]],
    max_turns: int = 6,
    on_step: Optional[Callable[[int, str, str, str], None]] = None,
) -> Dict[str, Any]:
    """
    Executes a bounded Gemini tool-calling reasoning loop with manual function execution
    so every tool call is logged to AgentMemoryEngine and audited.
    """
    client = get_genai_client()
    model_name = os.getenv("GRAPHOPS_GEMINI_MODEL", DEFAULT_GEMINI_MODEL)

    fn_decls = [
        types.FunctionDeclaration(
            name=td["name"],
            description=td["description"],
            parameters_json_schema=td["parameters"],
        )
        for td in tool_declarations
    ]
    tool_cfg = types.Tool(function_declarations=fn_decls)
    gen_config = types.GenerateContentConfig(
        system_instruction=system_instruction,
        tools=[tool_cfg],
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )

    contents: List[Any] = [
        types.Content(
            role="user",
            parts=[types.Part.from_text(text=user_prompt)],
        )
    ]

    executed_calls: List[Dict[str, Any]] = []
    final_text = ""

    for turn in range(1, max_turns + 1):
        response = client.models.generate_content(
            model=model_name,
            contents=contents,
            config=gen_config,
        )

        fcalls = getattr(response, "function_calls", None) or []
        if not fcalls:
            final_text = (response.text or "").strip()
            break

        if response.candidates and response.candidates[0].content:
            contents.append(response.candidates[0].content)

        response_parts = []
        for fc in fcalls:
            fn_name = fc.name
            fn_args = dict(fc.args or {}) if hasattr(fc, "args") and fc.args else {}

            if on_step:
                on_step(
                    turn,
                    f"{agent_name} selected tool '{fn_name}' with args {json.dumps(fn_args, default=str)}",
                    f"Calling {fn_name}",
                    fn_name,
                )

            handler = tool_handlers.get(fn_name)
            if handler is None:
                tool_result: Dict[str, Any] = {"error": f"Unknown tool: {fn_name}"}
            else:
                try:
                    raw_out = handler(**fn_args)
                    tool_result = {"result": raw_out}
                except Exception as exc:
                    tool_result = {"error": str(exc)}

            executed_calls.append({
                "turn": turn,
                "agent": agent_name,
                "tool": fn_name,
                "args": fn_args,
                "output": tool_result,
            })

            response_parts.append(
                types.Part.from_function_response(
                    name=fn_name,
                    response=tool_result,
                )
            )

        contents.append(types.Content(role="tool", parts=response_parts))

    return {
        "agent": agent_name,
        "model": model_name,
        "final_text": final_text,
        "tool_calls": executed_calls,
    }
