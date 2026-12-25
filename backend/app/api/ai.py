import asyncio
import json
import logging
import re
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, BackgroundTasks, Header, HTTPException
from fastapi.responses import StreamingResponse
from kubernetes.client import V1DeleteOptions, V1Preconditions
from kubernetes.client.exceptions import ApiException
from pydantic import BaseModel
from sqlalchemy import desc, func, select
from sqlalchemy.orm import selectinload

from app.api.actions import _api_error_message, _apply_docs, _load_manifest_docs, _ManifestApplyError
from app.core.agent import (
    build_stream_prompt,
    get_cluster_context,
    investigate_target,
    stream_gemini_tokens,
    stream_ollama_tokens,
)
from app.core.audit import record_audit_log
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.kubernetes import (
    SYSTEM_NAMESPACES,
    cluster_identity,
    get_apps_client,
    get_k8s_client,
    require_cluster_write,
)
from app.models.chat import ChatMessage, ChatSession

router = APIRouter(prefix="/ai", tags=["ai"])
logger = logging.getLogger(__name__)

# Simple registry to keep track of model pull states
active_pulls: set[str] = set()


class AnalyzeRequest(BaseModel):
    context: str  # logs, metrics, or incident description
    prompt: str = "Explain this Kubernetes issue in plain English and suggest a fix."
    model: str | None = None  # optional model override
    session_id: str | None = None  # optional session for persistence


class CreateSessionRequest(BaseModel):
    title: str = "New Conversation"


class UpdateSessionRequest(BaseModel):
    title: str


class GenerateManifestRequest(BaseModel):
    description: str  # e.g. "nginx deployment with 3 replicas and 512Mi memory limit"
    model: str | None = None  # optional model override


class PullRequest(BaseModel):
    name: str


@router.get("/models")
async def list_models():
    """List available LLM models from Ollama (local only)."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"{settings.ollama_url}/api/tags")
            resp.raise_for_status()
            data = resp.json()
            models = [
                {
                    "name": m["name"],
                    "size": m.get("size", 0),
                    "modified_at": m.get("modified_at", ""),
                }
                for m in data.get("models", [])
            ]
            return {"models": models, "default": settings.ollama_model}
    except httpx.HTTPError:
        return {"models": [], "default": settings.ollama_model}


@router.get("/gemini-models")
async def list_gemini_models(x_gemini_api_key: str | None = Header(None)):
    """Fetch available Gemini models from Google's API using the provided key."""
    if not x_gemini_api_key:
        raise HTTPException(status_code=400, detail="X-Gemini-API-Key header is required.")
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                f"https://generativelanguage.googleapis.com/v1beta/models?key={x_gemini_api_key}&pageSize=100"
            )
            resp.raise_for_status()
            data = resp.json()

            models = []
            for m in data.get("models", []):
                name = m["name"].replace("models/", "")
                description = m.get("description", "")
                methods = m.get("supportedGenerationMethods", [])

                # Only include models that support chat/content generation
                if "generateContent" not in methods:
                    continue
                # Skip models Google marks as unavailable for new users
                if "no longer available" in description.lower():
                    continue

                models.append(
                    {
                        "name": name,
                        "displayName": m.get("displayName", name),
                        "description": description,
                        "inputTokenLimit": m.get("inputTokenLimit", 0),
                        "outputTokenLimit": m.get("outputTokenLimit", 0),
                    }
                )

            # Sort: newest/flash first, pro last
            preference = [("2.5", "flash"), ("2.0", "flash"), ("flash-lite",), ("flash",), ("2.5", "pro"), ("pro",)]

            def sort_key(m):
                name = m["name"]
                return next(
                    (rank for rank, parts in enumerate(preference) if all(p in name for p in parts)),
                    len(preference),
                )

            models.sort(key=sort_key)
            return {"models": models, "total": len(models)}
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=e.response.status_code, detail=f"Gemini API error: {e.response.text}")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to fetch Gemini models: {e}")


async def _pull_model_task(name: str):
    """Background task to pull model from Ollama."""
    active_pulls.add(name)
    try:
        async with httpx.AsyncClient(timeout=600.0) as client:
            resp = await client.post(
                f"{settings.ollama_url}/api/pull",
                json={"name": name, "stream": False},
            )
            resp.raise_for_status()
    except Exception as e:
        print(f"Error pulling model {name}: {e}")
    finally:
        active_pulls.discard(name)


@router.post("/pull")
async def pull_model(req: PullRequest, background_tasks: BackgroundTasks):
    """Start pulling an Ollama model in the background."""
    if req.name in active_pulls:
        return {"status": "downloading", "message": f"Model {req.name} is already downloading."}

    # Check if already installed
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{settings.ollama_url}/api/tags")
            if resp.status_code == 200:
                installed = [m["name"] for m in resp.json().get("models", [])]
                if req.name in installed or f"{req.name}:latest" in installed:
                    return {"status": "installed", "message": f"Model {req.name} is already installed."}
    except Exception:
        pass

    background_tasks.add_task(_pull_model_task, req.name)
    return {"status": "downloading", "message": f"Started pulling model {req.name}."}


@router.get("/pull/status")
async def pull_status():
    """Get active model downloads."""
    return {"downloading": list(active_pulls)}


@router.post("/analyze")
async def analyze_incident(req: AnalyzeRequest, x_gemini_api_key: str | None = Header(None)):
    """Use LLM to analyze logs/metrics and explain issues."""
    full_prompt = f"""{req.prompt}

Context:
{req.context}
"""
    return await _dispatch_llm(full_prompt, model=req.model, api_key=x_gemini_api_key)


@router.get("/sessions")
async def list_sessions():
    """List all saved chat sessions ordered by most recently updated."""
    try:
        async with AsyncSessionLocal() as session:
            # Query sessions with message counts
            stmt = (
                select(
                    ChatSession.id,
                    ChatSession.title,
                    ChatSession.created_at,
                    ChatSession.updated_at,
                    func.count(ChatMessage.id).label("message_count"),
                )
                .outerjoin(ChatMessage, ChatSession.id == ChatMessage.session_id)
                .group_by(ChatSession.id)
                .order_by(desc(ChatSession.updated_at))
            )
            result = await session.execute(stmt)
            rows = result.all()
            return {
                "sessions": [
                    {
                        "id": row.id,
                        "title": row.title,
                        "created_at": row.created_at.isoformat() if row.created_at else None,
                        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
                        "message_count": row.message_count,
                    }
                    for row in rows
                ]
            }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch sessions: {e}")


@router.post("/sessions")
async def create_session(req: CreateSessionRequest):
    """Create a new empty chat session."""
    try:
        async with AsyncSessionLocal() as session:
            new_session = ChatSession(title=req.title or "New Conversation")
            session.add(new_session)
            await session.commit()
            await session.refresh(new_session)
            return {
                "id": new_session.id,
                "title": new_session.title,
                "created_at": new_session.created_at.isoformat() if new_session.created_at else None,
                "updated_at": new_session.updated_at.isoformat() if new_session.updated_at else None,
            }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create session: {e}")


@router.get("/sessions/{session_id}")
async def get_session(session_id: str):
    """Get a chat session and all its messages."""
    try:
        async with AsyncSessionLocal() as session:
            stmt = select(ChatSession).where(ChatSession.id == session_id).options(selectinload(ChatSession.messages))
            result = await session.execute(stmt)
            chat_session = result.scalar_one_or_none()
            if not chat_session:
                raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found")

            return {
                "id": chat_session.id,
                "title": chat_session.title,
                "created_at": chat_session.created_at.isoformat() if chat_session.created_at else None,
                "updated_at": chat_session.updated_at.isoformat() if chat_session.updated_at else None,
                "messages": [
                    {
                        "id": m.id,
                        "role": m.role,
                        "content": m.content,
                        "actions": m.actions,
                        "created_at": m.created_at.isoformat() if m.created_at else None,
                    }
                    for m in chat_session.messages
                ],
            }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch session: {e}")


@router.delete("/sessions/{session_id}")
async def delete_session(session_id: str):
    """Delete a chat session and all associated messages."""
    try:
        async with AsyncSessionLocal() as session:
            stmt = select(ChatSession).where(ChatSession.id == session_id)
            result = await session.execute(stmt)
            chat_session = result.scalar_one_or_none()
            if not chat_session:
                raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found")

            await session.delete(chat_session)
            await session.commit()
            return {"status": "success", "message": f"Session '{session_id}' deleted"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete session: {e}")


@router.patch("/sessions/{session_id}")
async def update_session(session_id: str, req: UpdateSessionRequest):
    """Update a session's title."""
    try:
        async with AsyncSessionLocal() as session:
            stmt = select(ChatSession).where(ChatSession.id == session_id)
            result = await session.execute(stmt)
            chat_session = result.scalar_one_or_none()
            if not chat_session:
                raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found")

            chat_session.title = req.title.strip()
            chat_session.updated_at = datetime.now(UTC)
            await session.commit()
            return {"status": "success", "title": chat_session.title}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update session: {e}")


# ── Action extraction helpers ───────────────────────────────────────────────


def is_example_text(full_text: str, match_pos: int) -> bool:
    """Check if action is merely mentioned as a conversational example."""
    lookback = full_text[max(0, match_pos - 150) : match_pos].lower()
    indicators = ["for example", "such as", "e.g.", "like this:", "here is an example", "what's your first command"]
    return any(ind in lookback for ind in indicators)


def extract_json_objects(text: str) -> list[dict]:
    """Find all top-level JSON objects containing an 'action' key."""
    results = []
    i = 0
    while i < len(text):
        if text[i] == "{":
            depth = 0
            in_string = False
            escape = False
            start = i
            for j in range(i, len(text)):
                ch = text[j]
                if escape:
                    escape = False
                    continue
                if ch == "\\" and in_string:
                    escape = True
                    continue
                if ch == '"':
                    in_string = not in_string
                    continue
                if not in_string:
                    if ch == "{":
                        depth += 1
                    elif ch == "}":
                        depth -= 1
                        if depth == 0:
                            candidate = text[start : j + 1]
                            if not is_example_text(text, start):
                                try:
                                    parsed = json.loads(candidate)
                                    if isinstance(parsed, dict) and "action" in parsed:
                                        results.append(parsed)
                                except json.JSONDecodeError:
                                    pass
                            i = j + 1
                            break
            else:
                i += 1
                continue
        else:
            i += 1
    return results


def extract_actions_from_response(response_text: str) -> list[dict]:
    """Extract actionable cluster mutation commands while filtering out illustrative examples."""
    pending_actions = []
    fence_matches = list(re.finditer(r"`{2,3}(?:action|json|yaml)?\s*\n?(.*?)\n?`{2,3}", response_text, re.DOTALL))
    for m in fence_matches:
        if not is_example_text(response_text, m.start()):
            extracted = extract_json_objects(m.group(1))
            pending_actions.extend(extracted)

    if not pending_actions and "```" not in response_text:
        pending_actions = extract_json_objects(response_text)

    return [act for act in pending_actions if act.get("action") != "get_logs"]


@router.post("/chat")
async def smart_chat(req: AnalyzeRequest, x_gemini_api_key: str | None = Header(None)):
    """AI chat that can understand intent, provide diagnostics, and execute cluster actions."""
    user_message = req.context

    # 1. Resolve or create persistent ChatSession
    session_id = req.session_id
    history_context = ""
    target_session = None

    try:
        async with AsyncSessionLocal() as db_session:
            if session_id:
                stmt = (
                    select(ChatSession).where(ChatSession.id == session_id).options(selectinload(ChatSession.messages))
                )
                res = await db_session.execute(stmt)
                target_session = res.scalar_one_or_none()

            if not target_session:
                # Generate clean initial title from user query
                initial_title = user_message[:45] + ("..." if len(user_message) > 45 else "")
                target_session = ChatSession(title=initial_title)
                db_session.add(target_session)
                await db_session.commit()
                await db_session.refresh(target_session)
                session_id = target_session.id
            else:
                # Extract recent conversation turns for context memory (up to last 6 messages)
                recent_msgs = target_session.messages[-6:]
                if recent_msgs:
                    history_context = "PREVIOUS CONVERSATION IN THIS SESSION:\n"
                    for pm in recent_msgs:
                        history_context += f"{pm.role.capitalize()}: {pm.content[:250]}\n"
                    history_context += "\n"

            # Persist incoming user message
            user_chat_msg = ChatMessage(
                session_id=target_session.id,
                role="user",
                content=user_message,
            )
            db_session.add(user_chat_msg)
            await db_session.commit()
    except Exception:
        logger.exception("Failed to persist chat history; continuing without it")

    # Get current cluster context for the AI (aware of target namespace)
    cluster_context = await asyncio.to_thread(_get_cluster_context, req)

    system_prompt = f"""You are K8Pilot, an expert AI Kubernetes site reliability engineer (SRE) and operations assistant.

YOUR CAPABILITIES:
1. DIAGNOSTICS & TROUBLESHOOTING:
   When the user asks to diagnose, explain, troubleshoot, or investigate a pod, error, or cluster incident:
   - Provide a structured technical diagnostic report in clean markdown.
   - Breakdown:
     * **Health Summary**: Assess if the issue is benign/informational (e.g. API deprecations, transient restarts), a warning, or a critical crash (CrashLoopBackOff, OOMKilled).
     * **Log & Error Analysis**: Explain what the log messages, deprecation notices, or exit codes mean in plain English.
     * **Root Cause**: Why it happened.
     * **Recommended Fix / Next Steps**: Concrete steps for the operator.
   - Do NOT output an action block when providing a diagnosis unless a specific operational action is genuinely required to fix the issue.

2. CLUSTER ACTIONS:
   When the user explicitly asks to perform an action on the cluster (or when an operational fix is necessary):
   Respond with a JSON action block wrapped in ```action ... ``` code tags:
   - {{"action": "delete_pod", "name": "<pod-name>", "namespace": "<ns>"}} — Delete a pod (triggering recreate)
   - {{"action": "delete_namespace", "name": "<namespace>"}} — Only if explicitly requested. Never supply confirmation.
   - {{"action": "scale", "deployment": "<name>", "namespace": "<ns>", "replicas": <n>}} — Scale a deployment
   - {{"action": "restart", "deployment": "<name>", "namespace": "<ns>"}} — Rollout restart a deployment
   - {{"action": "create", "manifest": "<yaml-string>", "namespace": "<ns>"}} — Deploy a resource

CRITICAL RULES:
- NEVER output fake, illustrative, or placeholder action blocks in conversational prose (do not output "For example: delete_pod...").
- NEVER suggest deleting unrelated pods.
- If the user asks a question or asks for a diagnosis, provide your answer directly in plain markdown.

CURRENT CLUSTER STATE:
{cluster_context}
"""

    full_prompt = f"""{system_prompt}

{history_context}User: {user_message}"""

    llm_response = await _dispatch_llm(full_prompt, model=req.model, api_key=x_gemini_api_key)
    response_text = llm_response.get("response", "")
    use_model = llm_response.get("model", settings.ollama_model)

    # ── Action extraction with safety check ──────────────────────────────────
    def is_example_text(full_text: str, match_pos: int) -> bool:
        """Check if action is merely mentioned as a conversational example."""
        lookback = full_text[max(0, match_pos - 150) : match_pos].lower()
        indicators = ["for example", "such as", "e.g.", "like this:", "here is an example", "what's your first command"]
        return any(ind in lookback for ind in indicators)

    def extract_json_objects(text: str) -> list[dict]:
        """Find all top-level JSON objects containing an 'action' key."""
        results = []
        i = 0
        while i < len(text):
            if text[i] == "{":
                depth = 0
                in_string = False
                escape = False
                start = i
                for j in range(i, len(text)):
                    ch = text[j]
                    if escape:
                        escape = False
                        continue
                    if ch == "\\" and in_string:
                        escape = True
                        continue
                    if ch == '"':
                        in_string = not in_string
                        continue
                    if not in_string:
                        if ch == "{":
                            depth += 1
                        elif ch == "}":
                            depth -= 1
                            if depth == 0:
                                candidate = text[start : j + 1]
                                if not is_example_text(text, start):
                                    try:
                                        parsed = json.loads(candidate)
                                        if isinstance(parsed, dict) and "action" in parsed:
                                            results.append(parsed)
                                    except json.JSONDecodeError:
                                        pass
                                i = j + 1
                                break
                else:
                    i += 1
                    continue
            else:
                i += 1
        return results

    pending_actions = []

    # 1. Check for ```action code fences
    fence_matches = list(re.finditer(r"`{2,3}(?:action|json|yaml)?\s*\n?(.*?)\n?`{2,3}", response_text, re.DOTALL))
    for m in fence_matches:
        if not is_example_text(response_text, m.start()):
            extracted = extract_json_objects(m.group(1))
            pending_actions.extend(extracted)

    # 2. If nothing found in fences, scan full text (ignoring example contexts)
    if not pending_actions and "```" not in response_text:
        pending_actions = extract_json_objects(response_text)

    # Filter out read-only queries like 'get_logs' from requiring authorization
    action_candidates = [act for act in pending_actions if act.get("action") != "get_logs"]

    # Persist assistant reply to database
    try:
        if session_id:
            async with AsyncSessionLocal() as db_session:
                assistant_msg = ChatMessage(
                    session_id=session_id,
                    role="assistant",
                    content=response_text,
                    actions=action_candidates if action_candidates else None,
                )
                db_session.add(assistant_msg)

                # Update session updated_at
                stmt = select(ChatSession).where(ChatSession.id == session_id)
                res = await db_session.execute(stmt)
                sess = res.scalar_one_or_none()
                if sess:
                    sess.updated_at = datetime.now(UTC)

                await db_session.commit()
    except Exception:
        logger.exception("Failed to persist chat history; continuing without it")

    result_payload = {
        "response": response_text,
        "model": use_model,
        "session_id": session_id,
    }
    if action_candidates:
        result_payload["pending_actions"] = action_candidates

    return result_payload


def _namespace_delete_target(data: dict) -> str:
    name = data.get("name")
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", name):
        raise HTTPException(status_code=400, detail="A valid Kubernetes namespace name is required.")
    if name == "default" or name in SYSTEM_NAMESPACES:
        raise HTTPException(status_code=403, detail=f"Cannot delete protected namespace '{name}'.")
    if data.get("namespace", name) != name:
        raise HTTPException(status_code=400, detail="Conflicting namespace deletion targets.")
    return name


@router.post("/namespace-deletion-preview")
def preview_namespace_deletion(req: dict):
    """Read the live target for confirmation without sending any delete request."""
    name = _namespace_delete_target(req)
    v1 = get_k8s_client()
    try:
        metadata = v1.read_namespace(name=name, _request_timeout=(3, 10)).metadata
    except ApiException as exc:
        raise HTTPException(status_code=exc.status or 500, detail=_api_error_message(exc)) from exc
    if not metadata or metadata.name != name or not metadata.uid or metadata.deletion_timestamp:
        raise HTTPException(status_code=409, detail="Namespace identity is unavailable or deletion is in progress.")
    server = urlsplit(v1.api_client.configuration.host).netloc.rsplit("@", 1)[-1]
    return {"name": name, "uid": metadata.uid, "server": server, "cluster_id": cluster_identity(v1)}


@router.post("/execute-action")
async def execute_action_endpoint(req: dict, x_confirm_namespace: str | None = Header(None)):
    """Execute a confirmed cluster action. Called after user approves a pending action."""
    action = req.get("action", "unknown")
    if action != "get_logs":
        require_cluster_write()
    namespace = req.get("namespace", "default")
    resource_name = req.get("name") or req.get("deployment") or "cluster"
    audit_payload = req
    if action == "delete_namespace":
        name = req.get("name")
        namespace = resource_name = name if isinstance(name, str) and 0 < len(name) <= 63 else "unknown"
        audit_payload = {key: req[key] for key in ("namespace_uid", "cluster_id") if key in req}
    kind_map = {
        "delete_pod": "Pod",
        "scale": "Deployment",
        "restart": "Deployment",
        "delete_namespace": "Namespace",
        "create": "Manifest",
    }
    resource_kind = kind_map.get(action, "Resource")

    try:
        result = await asyncio.to_thread(_execute_action, req, confirm_namespace=x_confirm_namespace)
        await record_audit_log(
            action_type=action,
            resource_kind=resource_kind,
            resource_name=resource_name,
            namespace=namespace,
            initiated_by="ai",
            payload=audit_payload,
            status="success",
            message=result.get("message"),
        )
        return result
    except Exception as e:
        if isinstance(e, HTTPException):
            status_code, detail = e.status_code, str(e.detail)
        elif isinstance(e, _ManifestApplyError):
            status_code, detail = e.status, e.message
        elif isinstance(e, ApiException):
            status_code, detail = e.status or 500, _api_error_message(e)
        elif isinstance(e, KeyError):
            status_code, detail = 400, f"Missing required field: {e.args[0]}"
        else:
            status_code, detail = None, str(e)
        await record_audit_log(
            action_type=action,
            resource_kind=resource_kind,
            resource_name=resource_name,
            namespace=namespace,
            initiated_by="ai",
            payload=audit_payload,
            status="failed",
            message=detail,
        )
        if status_code is None:
            raise
        raise HTTPException(status_code=status_code, detail=f"Action execution failed: {detail}")


@router.post("/generate-manifest")
async def generate_manifest(req: GenerateManifestRequest, x_gemini_api_key: str | None = Header(None)):
    """Generate a Kubernetes manifest from a natural language description."""
    prompt = f"""Generate a valid Kubernetes YAML manifest for the following:
{req.description}

Return ONLY the YAML, no explanations."""
    return await _dispatch_llm(prompt, model=req.model, api_key=x_gemini_api_key)


@router.post("/cost-recommendation")
async def cost_recommendation(req: AnalyzeRequest, x_gemini_api_key: str | None = Header(None)):
    """Analyze resource usage and recommend cost optimizations."""
    prompt = f"""You are a Kubernetes cost optimization expert. Analyze the following
resource usage data and provide specific recommendations to reduce costs
while maintaining reliability.

{req.context}

Provide recommendations in a structured format with estimated savings."""
    return await _dispatch_llm(prompt, model=req.model, api_key=x_gemini_api_key)


def _get_cluster_context(req: AnalyzeRequest) -> str:
    """Gather current cluster state for AI context, supporting target namespace."""
    return get_cluster_context(req.context or "")


def _execute_action(action_data: dict, *, confirm_namespace: str | None = None) -> dict:
    """Execute a cluster action based on parsed AI intent."""
    action = action_data.get("action")
    namespace = action_data.get("namespace", "default")

    if action == "delete_pod":
        name = action_data["name"]
        v1 = get_k8s_client()
        v1.delete_namespaced_pod(name=name, namespace=namespace)
        return {
            "status": "success",
            "message": f"Done! Pod '{name}' has been deleted from namespace '{namespace}'. If it's managed by a Deployment, a new pod will be created automatically.",
        }

    elif action == "scale":
        deployment = action_data["deployment"]
        replicas = action_data["replicas"]
        apps = get_apps_client()
        apps.patch_namespaced_deployment_scale(
            name=deployment,
            namespace=namespace,
            body={"spec": {"replicas": replicas}},
        )
        return {"status": "success", "message": f"Done! Deployment '{deployment}' scaled to {replicas} replicas."}

    elif action == "restart":
        deployment = action_data["deployment"]
        apps = get_apps_client()
        now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        body = {"spec": {"template": {"metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": now}}}}}
        apps.patch_namespaced_deployment(name=deployment, namespace=namespace, body=body)
        return {
            "status": "success",
            "message": f"Done! Deployment '{deployment}' is restarting (rollout restart triggered).",
        }

    elif action == "delete_namespace":
        name = _namespace_delete_target(action_data)
        # Model-generated and restored action JSON must never supply operator confirmation.
        if confirm_namespace != name:
            raise HTTPException(status_code=400, detail="Type the exact namespace name to confirm deletion.")
        uid = action_data.get("namespace_uid")
        cluster_id = action_data.get("cluster_id")
        if not isinstance(uid, str) or not uid.strip() or not isinstance(cluster_id, str) or not cluster_id:
            raise HTTPException(status_code=400, detail="Review the namespace before confirming deletion.")
        v1 = get_k8s_client()
        if cluster_id != cluster_identity(v1):
            raise HTTPException(status_code=409, detail="The active cluster changed. Review the namespace again.")
        v1.delete_namespace(
            name=name, body=V1DeleteOptions(preconditions=V1Preconditions(uid=uid)), _request_timeout=(3, 10)
        )
        return {"status": "success", "message": f"Deletion requested for namespace '{name}'. This cannot be undone."}

    elif action == "get_logs":
        name = action_data["name"]
        v1 = get_k8s_client()
        logs = v1.read_namespaced_pod_log(name=name, namespace=namespace, tail_lines=50)
        return {"status": "success", "message": f"Logs from pod '{name}':\n\n```\n{logs}\n```"}

    elif action == "create":
        docs = _load_manifest_docs(action_data["manifest"])
        for obj in docs:
            obj["metadata"]["namespace"] = namespace
        created, _ = _apply_docs(get_k8s_client().api_client, docs, namespace, dry_run=False, create_only=True)
        return {"status": "success", "message": f"Done! Resource(s) in namespace '{namespace}': {', '.join(created)}"}

    else:
        raise HTTPException(status_code=400, detail=f"Unknown action: {action}")


async def _call_ollama(prompt: str, model: str | None = None) -> dict:
    """Call Ollama API for LLM completion."""
    use_model = model or settings.ollama_model
    try:
        async with httpx.AsyncClient(timeout=180.0) as client:
            resp = await client.post(
                f"{settings.ollama_url}/api/generate",
                json={
                    "model": use_model,
                    "prompt": prompt,
                    "stream": False,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            return {"response": data.get("response", ""), "model": use_model}
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"Ollama unreachable: {e}")


async def _call_gemini(prompt: str, model: str, api_key: str) -> dict:
    """Call Google Gemini API for LLM completion."""
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            # Format API url using Beta model endpoint
            resp = await client.post(
                f"https://generativelanguage.googleapis.com/v1/models/{model}:generateContent?key={api_key}",
                json={"contents": [{"parts": [{"text": prompt}]}]},
                headers={"Content-Type": "application/json"},
            )
            resp.raise_for_status()
            data = resp.json()
            candidates = data.get("candidates", [])
            response_text = ""
            if candidates:
                parts = candidates[0].get("content", {}).get("parts", [])
                if parts:
                    response_text = parts[0].get("text", "")
            return {"response": response_text, "model": model}
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=e.response.status_code, detail=f"Gemini API error: {e.response.text}")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Gemini API failed: {e}")


async def _dispatch_llm(prompt: str, model: str | None = None, api_key: str | None = None) -> dict:
    """Dispatches request to Gemini if selected, otherwise defaults to Ollama."""
    use_model = model or settings.ollama_model
    if use_model.startswith("gemini-"):
        if not api_key:
            raise HTTPException(
                status_code=400, detail="Gemini API Key is missing. Configure it in the UI Settings first."
            )
        return await _call_gemini(prompt, use_model, api_key)
    return await _call_ollama(prompt, use_model)


@router.post("/stream")
async def stream_chat(req: AnalyzeRequest, x_gemini_api_key: str | None = Header(None)):
    """Autonomous SRE agent that streams investigation progress and tokens via SSE."""
    use_model = req.model or settings.ollama_model
    is_gemini = use_model.startswith("gemini-")
    if is_gemini and not x_gemini_api_key:
        raise HTTPException(status_code=400, detail="Gemini API Key is missing. Configure it in Settings first.")
    gemini_api_key = x_gemini_api_key or ""

    async def event_generator():
        # 1. Resolve or create persistent ChatSession
        session_id = req.session_id
        history_context = ""
        target_session = None

        try:
            async with AsyncSessionLocal() as db_session:
                if session_id:
                    stmt = (
                        select(ChatSession)
                        .where(ChatSession.id == session_id)
                        .options(selectinload(ChatSession.messages))
                    )
                    res = await db_session.execute(stmt)
                    target_session = res.scalar_one_or_none()

                if not target_session:
                    initial_title = req.context[:45] + ("..." if len(req.context) > 45 else "")
                    target_session = ChatSession(title=initial_title)
                    db_session.add(target_session)
                    await db_session.commit()
                    await db_session.refresh(target_session)
                    session_id = target_session.id
                else:
                    recent_msgs = target_session.messages[-6:]
                    if recent_msgs:
                        history_context = "PREVIOUS CONVERSATION IN THIS SESSION:\n"
                        for pm in recent_msgs:
                            history_context += f"{pm.role.capitalize()}: {pm.content[:250]}\n"
                        history_context += "\n"

                # Persist incoming user message
                user_chat_msg = ChatMessage(
                    session_id=target_session.id,
                    role="user",
                    content=req.context,
                )
                db_session.add(user_chat_msg)
                await db_session.commit()
        except Exception:
            logger.exception("Failed to persist chat history; continuing without it")

        # Send initial session event
        yield f"event: session\ndata: {json.dumps({'session_id': session_id})}\n\n"

        # 2. Run Autonomous ReAct Investigation
        evidence_text = ""
        oom_pods: list[str] = []
        async for step in investigate_target(req.context):
            if step["type"] == "evidence_assembled":
                evidence_text = step.get("evidence", "")
                oom_pods = step.get("oom_pods", [])
            else:
                yield f"event: step\ndata: {json.dumps(step)}\n\n"

        # 3. Construct prompt incorporating cluster context and investigated evidence
        cluster_context = await asyncio.to_thread(_get_cluster_context, req)
        full_prompt = build_stream_prompt(req.context, evidence_text, cluster_context, history_context)

        # 4. Stream tokens from LLM
        full_response = []
        if oom_pods:
            notice = (
                "**Evidence note:** OOMKilled was observed, but it does not by itself prove the container "
                "exceeded its memory limit. Broader memory pressure is also possible; current limits and "
                "current usage do not establish what happened at the time of the kill.\n\n"
            )
            full_response.append(notice)
            yield f"event: token\ndata: {json.dumps({'text': notice})}\n\n"
        try:
            if is_gemini:
                async for chunk in stream_gemini_tokens(full_prompt, use_model, gemini_api_key):
                    full_response.append(chunk)
                    yield f"event: token\ndata: {json.dumps({'text': chunk})}\n\n"
            else:
                async for chunk in stream_ollama_tokens(full_prompt, use_model):
                    full_response.append(chunk)
                    yield f"event: token\ndata: {json.dumps({'text': chunk})}\n\n"
        except Exception as err:
            err_msg = f"\n\n[Inference Error: {err}]"
            full_response.append(err_msg)
            yield f"event: token\ndata: {json.dumps({'text': err_msg})}\n\n"

        response_text = "".join(full_response)

        # 5. Extract pending actions safely
        action_candidates = extract_actions_from_response(response_text)
        if action_candidates:
            yield f"event: action\ndata: {json.dumps(action_candidates)}\n\n"

        # 6. Persist assistant reply to database
        try:
            if session_id:
                async with AsyncSessionLocal() as db_session:
                    assistant_msg = ChatMessage(
                        session_id=session_id,
                        role="assistant",
                        content=response_text,
                        actions=action_candidates if action_candidates else None,
                    )
                    db_session.add(assistant_msg)
                    stmt = select(ChatSession).where(ChatSession.id == session_id)
                    res = await db_session.execute(stmt)
                    sess = res.scalar_one_or_none()
                    if sess:
                        sess.updated_at = datetime.now(UTC)
                    await db_session.commit()
        except Exception:
            logger.exception("Failed to persist chat history; continuing without it")

        # 7. Final done event
        yield f"event: done\ndata: {json.dumps({'session_id': session_id, 'status': 'completed'})}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
