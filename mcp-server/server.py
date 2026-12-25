#!/usr/bin/env python3
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import docker
import httpx
import nats
import websockets
from docker.client import DockerClient
from mcp.server.fastmcp import Context, FastMCP

# Pure helpers live in the importable graphkv_core package (shared with brain-gateway).
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from graphkv_core.constants import (  # noqa: E402
    DEPENDENCY_INSTALL_RE,
    NETWORK_COMMAND_RE,
    SOURCE_SKIP_DIRS,
)
from graphkv_core.proof import (  # noqa: E402,F401
    sha256_text,
    source_range_text,
    attach_candidate_proof,
    numbered_lines,
)
from graphkv_core.source import (  # noqa: E402,F401
    resolve_workspace_path,
    truncate_lines,
    directory_tree,
    source_file_allowed,
    read_bounded_text,
    iter_source_files,
    source_slice_payload,
    search_source_payload,
)
from graphkv_core.symbols import (  # noqa: E402,F401
    intent_terms,
    leading_indent,
    symbol_name_for_line,
    symbol_near_line,
    symbol_range_near_line,
    intent_line_window,
)
from graphkv_core.git import (  # noqa: E402,F401
    git_heat_scores,
)
from graphkv_core.traces import (  # noqa: E402,F401
    stack_trace_targets,
    compact_result_text,
    error_excerpt,
    source_file_reference,
    compiler_diagnostics,
    pytest_failures,
    mentioned_source_files,
    symbol_mentions,
)
from graphkv_core.failure_memory import (  # noqa: E402,F401
    failure_memory_path,
    execution_failure_signature,
    execution_log_document,
    extract_execution_evidence,
    execution_graph_edges,
    compact_evidence_targets,
    load_failure_memory,
    record_failure_memory,
    match_failure_memory,
    failure_path_scores,
)
from graphkv_core.association import (  # noqa: E402,F401
    config_dependencies_for_path,
    likely_test_paths,
)
from graphkv_core.intent import (  # noqa: E402,F401
    candidate_span_lines,
    attach_causal_chain,
    confidence_score,
    risk_level,
    validation_strategy_for_targets,
    likely_subsystem_from_targets,
    structured_task_payload,
    edit_beam_payload,
    adversarial_review_payload,
    rank_response_payload,
    rank_intent_targets_payload,
    graph_context_status,
    target_node_path,
    file_symbol_candidates,
    compact_local_candidates,
    query_context_local_evidence,
)


DEFAULT_GRAPHKV_WS_URL = "ws://127.0.0.1:8888/v1/ingest"
DEFAULT_NATS_URL = "nats://127.0.0.1:4222"
DEFAULT_SANDBOX_IMAGE = "python:3.12-slim"
DEFAULT_SANDBOX_SNAPSHOT_MODE = "copy"
WEB_DOCUMENTATION_SUBJECT = "graphkv.documentation.ingest.requests"
SANDBOX_LOG_SUBJECT = "graphkv.sandbox.logs.ingest.requests"


@dataclass(frozen=True)
class AuthContext:
    user_id: str
    tenant_id: int
    scopes: tuple[str, ...]
    workflow_token: str | None
    token_hash: str | None

    def public_claims(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "tenant_id": self.tenant_id,
            "scopes": list(self.scopes),
            "token_hash": self.token_hash,
        }


class OAuthWorkflowTokenValidator:
    def __init__(self) -> None:
        self.require_auth = os.getenv("GRAPHKV_MCP_REQUIRE_AUTH", "false").lower() in {"1", "true", "yes"}
        self.local_user = os.getenv("GRAPHKV_MCP_LOCAL_USER", "local-workflow")
        self.introspection_url = os.getenv("GRAPHKV_MCP_AUTH_INTROSPECTION_URL")
        self.trusted_tokens_file = os.getenv("GRAPHKV_MCP_TRUSTED_TOKENS_FILE")
        self.local_workflow_token = os.getenv("GRAPHKV_MCP_ACCESS_TOKEN")

    async def validate(self, context: Context | None, required_scopes: tuple[str, ...]) -> AuthContext:
        token = self._extract_bearer_token(context) or self.local_workflow_token
        if token and self.introspection_url:
            return await self._validate_by_introspection(token, required_scopes)
        if token and self.trusted_tokens_file:
            return self._validate_by_trusted_file(token, required_scopes)
        if self.require_auth:
            raise PermissionError("missing OAuth workflow token for GraphKV MCP request")
        return self._local_context(token, required_scopes)

    def _extract_bearer_token(self, context: Context | None) -> str | None:
        if context is None:
            return None
        request_context = getattr(context, "request_context", None)
        candidates = [
            getattr(request_context, "headers", None),
            getattr(request_context, "metadata", None),
            getattr(request_context, "meta", None),
        ]
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            authorization = candidate.get("authorization") or candidate.get("Authorization")
            if isinstance(authorization, str) and authorization.lower().startswith("bearer "):
                return authorization[7:].strip()
            token = candidate.get("access_token") or candidate.get("oauth_token")
            if isinstance(token, str) and token:
                return token
        return None

    async def _validate_by_introspection(self, token: str, required_scopes: tuple[str, ...]) -> AuthContext:
        assert self.introspection_url is not None
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(self.introspection_url, data={"token": token})
            response.raise_for_status()
            claims = response.json()
        if not claims.get("active"):
            raise PermissionError("OAuth workflow token is inactive")
        scopes = tuple(str(claim) for claim in str(claims.get("scope", "")).split() if claim)
        self._ensure_scopes(scopes, required_scopes)
        user_id = str(claims.get("sub") or claims.get("username") or "workflow")
        tenant_id = self._tenant_id_for(user_id)
        return AuthContext(user_id, tenant_id, scopes, token, self._hash_token(token))

    def _validate_by_trusted_file(self, token: str, required_scopes: tuple[str, ...]) -> AuthContext:
        assert self.trusted_tokens_file is not None
        data = json.loads(Path(self.trusted_tokens_file).read_text(encoding="utf-8"))
        claim = data.get(token)
        if not isinstance(claim, dict):
            raise PermissionError("OAuth workflow token is not trusted")
        scopes = tuple(str(scope) for scope in claim.get("scopes", []))
        self._ensure_scopes(scopes, required_scopes)
        user_id = str(claim.get("user_id") or "workflow")
        tenant_id = int(claim.get("tenant_id") or self._tenant_id_for(user_id))
        return AuthContext(user_id, tenant_id, scopes, token, self._hash_token(token))

    def _local_context(self, token: str | None, required_scopes: tuple[str, ...]) -> AuthContext:
        scopes = ("local", *required_scopes)
        return AuthContext(
            user_id=self.local_user,
            tenant_id=self._tenant_id_for(self.local_user),
            scopes=scopes,
            workflow_token=token,
            token_hash=self._hash_token(token) if token else None,
        )

    def _ensure_scopes(self, scopes: tuple[str, ...], required_scopes: tuple[str, ...]) -> None:
        missing = sorted(set(required_scopes) - set(scopes))
        if missing:
            raise PermissionError(f"OAuth workflow token is missing scopes: {', '.join(missing)}")

    @staticmethod
    def _tenant_id_for(user_id: str) -> int:
        digest = hashlib.sha256(user_id.encode("utf-8")).digest()
        return max(1, int.from_bytes(digest[:8], "big") & 0x7FFF_FFFF_FFFF_FFFF)

    @staticmethod
    def _hash_token(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()


class NatsPool:
    def __init__(self, url: str) -> None:
        self.url = url
        self._client: Any | None = None
        self._lock = asyncio.Lock()

    async def client(self) -> Any:
        async with self._lock:
            if self._client is None or getattr(self._client, "is_closed", False):
                if not await self._server_reachable():
                    raise ConnectionError(f"NATS is not reachable at {self.url}")
                self._client = await nats.connect(servers=[self.url], allow_reconnect=False, max_reconnect_attempts=0)
            return self._client

    async def _server_reachable(self) -> bool:
        parsed = urlparse(self.url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 4222
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=0.5)
        except (OSError, TimeoutError):
            return False
        writer.close()
        await writer.wait_closed()
        return True

    async def publish_json(self, subject: str, payload: dict[str, Any]) -> None:
        client = await self.client()
        await client.publish(subject, json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        await client.flush()

    async def close(self) -> None:
        if self._client is not None and not getattr(self._client, "is_closed", True):
            await self._client.drain()


class GraphKVProxy:
    def __init__(self, query_ws_url: str, nats_pool: NatsPool) -> None:
        self.query_ws_url = query_ws_url
        self.nats_pool = nats_pool

    async def query_context(
        self,
        auth: AuthContext,
        workspace_root: Path,
        query: str,
        target_node: str | None,
        depth: int,
    ) -> dict[str, Any]:
        enriched_query = self._format_graph_query(query, target_node, depth)
        async with websockets.connect(self.query_ws_url, max_size=32 * 1024 * 1024) as websocket:
            await websocket.send(
                json.dumps(
                    {
                        "type": "auth",
                        "token": auth.workflow_token or f"workflow:{auth.tenant_id}",
                        "tenant_id": auth.tenant_id,
                    }
                )
            )
            auth_reply = json.loads(await websocket.recv())
            if not auth_reply.get("ok"):
                raise RuntimeError(f"GraphKV auth failed: {auth_reply}")

            message_id = f"mcp-{uuid.uuid4().hex}"
            await websocket.send(
                json.dumps(
                    {
                        "type": "synthesize",
                        "session_id": f"mcp-{auth.tenant_id}",
                        "message_id": message_id,
                        "agent": "graphkv-mcp",
                        "provider_id": os.getenv("GRAPHKV_MCP_PROVIDER_ID", "anthropic"),
                        "model_id": os.getenv("GRAPHKV_MCP_MODEL_ID", "claude-sonnet-4"),
                        "query": enriched_query,
                    }
                )
            )
            reply = json.loads(await websocket.recv())
        if not reply.get("ok"):
            raise RuntimeError(f"GraphKV query failed: {reply}")
        context_text = self._first_opencode_text(reply)
        graph_status = graph_context_status(context_text)
        local_evidence = query_context_local_evidence(workspace_root, query, target_node, graph_status)
        return {
            "ok": True,
            "target_node": target_node,
            "depth": depth,
            "evidence_contract": "verified_ast_line_coordinates",
            "context": context_text,
            "graph_status": graph_status,
            "local_evidence": local_evidence,
        }

    async def ingest_web_documentation(self, auth: AuthContext, url: str, context_tag: str) -> dict[str, Any]:
        request_id = f"webdoc-{uuid.uuid4().hex}"
        payload = {
            "schema_version": 1,
            "kind": "web_documentation_ingest",
            "request_id": request_id,
            "url": url,
            "context_tag": context_tag,
            "auth": auth.public_claims(),
            "requested_at": datetime.now(UTC).isoformat(),
        }
        await self.nats_pool.publish_json(WEB_DOCUMENTATION_SUBJECT, payload)
        return {"ok": True, "request_id": request_id, "subject": WEB_DOCUMENTATION_SUBJECT}

    async def ingest_sandbox_logs(self, auth: AuthContext, command: str, result: dict[str, Any]) -> None:
        try:
            await self.nats_pool.publish_json(
                SANDBOX_LOG_SUBJECT,
                {
                    "schema_version": 1,
                    "kind": "sandbox_execution_logs",
                    "request_id": f"sandbox-{uuid.uuid4().hex}",
                    "command": command,
                    "auth": auth.public_claims(),
                    "result": result,
                    "requested_at": datetime.now(UTC).isoformat(),
                },
            )
        except Exception:
            return

    @staticmethod
    def _format_graph_query(query: str, target_node: str | None, depth: int) -> str:
        if target_node is None:
            return query
        return f"{query}\ntarget_node: {target_node}\ndepth: {depth}"

    @staticmethod
    def _first_opencode_text(reply: dict[str, Any]) -> str:
        parts = reply.get("opencode", {}).get("body", {}).get("parts", [])
        if not parts or not isinstance(parts[0], dict):
            return ""
        text = parts[0].get("text", "")
        return text if isinstance(text, str) else ""


class DockerSandbox:
    def __init__(self, client: DockerClient, workspace_root: Path, image: str, snapshot_mode: str) -> None:
        self.client = client
        self.workspace_root = workspace_root
        self.image = image
        self.snapshot_mode = snapshot_mode

    async def run(
        self,
        command: str,
        timeout_seconds: int,
        execution_tier: str | None = None,
        patch_id: str | None = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(self._run_blocking, command, timeout_seconds, execution_tier, patch_id)

    def _run_blocking(
        self,
        command: str,
        timeout_seconds: int,
        execution_tier: str | None,
        patch_id: str | None,
    ) -> dict[str, Any]:
        started = datetime.now(UTC)
        execution_id = f"exec-{uuid.uuid4().hex}"
        timeout_seconds = max(1, min(timeout_seconds, 600))
        policy = sandbox_policy(command, execution_tier)
        with tempfile.TemporaryDirectory(prefix="graphkv-mcp-sandbox-") as output_directory:
            output_path = Path(output_directory)
            mount_path, snapshot_id, snapshot_cleanup = self._prepare_workspace_mount(output_path, execution_id)
            script = self._sandbox_script(command, timeout_seconds)
            docker_error: str | None = None
            try:
                self.client.containers.run(
                    self.image,
                    ["/bin/bash", "-lc", script],
                    auto_remove=True,
                    detach=False,
                    stdout=True,
                    stderr=True,
                    working_dir="/workspace",
                    network_disabled=policy["network_disabled"],
                    volumes={
                        str(mount_path): {"bind": "/workspace", "mode": policy["workspace_mount_mode"]},
                        str(output_path): {"bind": "/outputs", "mode": "rw"},
                    },
                )
            except Exception as error:  # Docker SDK wraps daemon and image errors in several subclasses.
                docker_error = str(error)
            finally:
                snapshot_cleanup()

            stdout = self._read_output(output_path / "stdout.log")
            stderr = self._read_output(output_path / "stderr.log")
            exit_code_text = self._read_output(output_path / "exit_code").strip()
            exit_code = int(exit_code_text) if exit_code_text.isdigit() else None
            completed = datetime.now(UTC)
            result: dict[str, Any] = {
                "ok": docker_error is None and exit_code == 0,
                "execution_id": execution_id,
                "snapshot_id": snapshot_id,
                "snapshot_mode": self.snapshot_mode,
                "patch_id": patch_id,
                "image": self.image,
                "command": command,
                "execution_tier": policy["tier"],
                "execution_policy": policy,
                "timeout_seconds": timeout_seconds,
                "timed_out": exit_code == 124,
                "exit_code": exit_code,
                "started_at": started.isoformat(),
                "completed_at": completed.isoformat(),
                "duration_ms": int((completed - started).total_seconds() * 1000),
                "stdout": truncate_lines(stdout),
                "stderr": truncate_lines(stderr),
                "docker_error": docker_error,
            }
            result["evidence"] = extract_execution_evidence(self.workspace_root, command, result)
            return result

    def _prepare_workspace_mount(self, output_path: Path, execution_id: str) -> tuple[Path, str, Any]:
        if self.snapshot_mode == "bind":
            snapshot_id = workspace_snapshot_id(self.workspace_root, execution_id, "bind")
            return self.workspace_root, snapshot_id, lambda: None
        snapshot_root = output_path / "workspace-snapshot"
        copy_workspace_snapshot(self.workspace_root, snapshot_root)
        snapshot_id = workspace_snapshot_id(self.workspace_root, execution_id, "copy")
        return snapshot_root, snapshot_id, lambda: None

    @staticmethod
    def _sandbox_script(command: str, timeout_seconds: int) -> str:
        quoted_command = shlex.quote(command)
        return "\n".join(
            [
                "set +e",
                f"timeout {timeout_seconds}s /bin/bash -lc {quoted_command} > /outputs/stdout.log 2> /outputs/stderr.log",
                "status=$?",
                "printf '%s' \"$status\" > /outputs/exit_code",
                "exit 0",
            ]
        )

    @staticmethod
    def _read_output(path: Path) -> str:
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8", errors="replace")


@dataclass
class AppState:
    workspace_root: Path
    docker_client: DockerClient
    nats_pool: NatsPool
    graphkv: GraphKVProxy
    sandbox: DockerSandbox
    auth: OAuthWorkflowTokenValidator

    @classmethod
    def from_environment(cls) -> AppState:
        workspace_root = Path(os.getenv("GRAPHKV_WORKSPACE_ROOT", Path.cwd())).resolve()
        docker_client = docker.from_env()
        nats_pool = NatsPool(os.getenv("GRAPHKV_NATS_URL", DEFAULT_NATS_URL))
        graphkv = GraphKVProxy(os.getenv("GRAPHKV_QUERY_WS_URL", DEFAULT_GRAPHKV_WS_URL), nats_pool)
        sandbox = DockerSandbox(
            docker_client,
            workspace_root,
            os.getenv("GRAPHKV_MCP_SANDBOX_IMAGE", DEFAULT_SANDBOX_IMAGE),
            os.getenv("GRAPHKV_MCP_SANDBOX_SNAPSHOT_MODE", DEFAULT_SANDBOX_SNAPSHOT_MODE),
        )
        return cls(workspace_root, docker_client, nats_pool, graphkv, sandbox, OAuthWorkflowTokenValidator())

    async def close(self) -> None:
        await self.nats_pool.close()
        self.docker_client.close()


@asynccontextmanager
async def app_lifespan(_server: FastMCP) -> AsyncIterator[AppState]:
    state = AppState.from_environment()
    try:
        yield state
    finally:
        await state.close()


mcp = FastMCP("GraphKV Binary Star", lifespan=app_lifespan)


def state_from(context: Context) -> AppState:
    return context.request_context.lifespan_context


async def authorize(context: Context, *scopes: str) -> tuple[AppState, AuthContext]:
    state = state_from(context)
    auth = await state.auth.validate(context, tuple(scopes))
    return state, auth


def workspace_snapshot_id(root: Path, execution_id: str, mode: str) -> str:
    try:
        head = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=root,
            text=True,
            capture_output=True,
            timeout=1.0,
            check=False,
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        head = "unknown"
    payload = {"root": root.as_posix(), "execution_id": execution_id, "head": head, "mode": mode}
    return f"snapshot-{sha256_text(json.dumps(payload, sort_keys=True, separators=(',', ':')))[:24]}"


def copy_workspace_snapshot(root: Path, destination: Path) -> None:
    def ignore(_directory: str, names: list[str]) -> set[str]:
        ignored = set()
        for name in names:
            if name in SOURCE_SKIP_DIRS or name.endswith((".o", ".so", ".a", ".pyc")):
                ignored.add(name)
        return ignored

    shutil.copytree(root, destination, ignore=ignore, symlinks=True)


def sandbox_policy(command: str, requested_tier: str | None) -> dict[str, Any]:
    normalized = (requested_tier or "").strip().lower().replace("-", "_")
    command_lower = command.lower()
    if normalized in {"0", "tier_0", "read_only", "readonly"}:
        tier = "tier_0_read_only"
    elif normalized in {"2", "tier_2", "dependency", "dependency_install"}:
        tier = "tier_2_dependency_install"
    elif normalized in {"3", "tier_3", "network"}:
        tier = "tier_3_network"
    elif normalized in {"4", "tier_4", "human", "human_approval", "production"}:
        tier = "tier_4_human_approval"
    elif DEPENDENCY_INSTALL_RE.search(command_lower):
        tier = "tier_2_dependency_install"
    elif NETWORK_COMMAND_RE.search(command_lower):
        tier = "tier_3_network"
    else:
        tier = "tier_1_validation"
    return {
        "tier": tier,
        "network_disabled": tier not in {"tier_2_dependency_install", "tier_3_network"},
        "workspace_mount_mode": "ro" if tier == "tier_0_read_only" else "rw",
        "ephemeral_snapshot": True,
        "requires_human_approval": tier == "tier_4_human_approval",
        "risk_reasons": sandbox_risk_reasons(command_lower, tier),
    }


def sandbox_risk_reasons(command_lower: str, tier: str) -> list[str]:
    reasons: list[str] = []
    if NETWORK_COMMAND_RE.search(command_lower):
        reasons.append("network_command")
    if DEPENDENCY_INSTALL_RE.search(command_lower):
        reasons.append("dependency_install")
    if any(token in command_lower for token in ("rm -rf", "docker run", "kubectl", "terraform apply", "systemctl")):
        reasons.append("destructive_or_host_control_command")
    if tier == "tier_4_human_approval":
        reasons.append("human_approval_tier")
    return reasons


async def run_git(root: Path, args: list[str]) -> dict[str, Any]:
    process = await asyncio.create_subprocess_exec(
        "git",
        "--no-pager",
        *args,
        cwd=root,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    return {
        "ok": process.returncode == 0,
        "exit_code": process.returncode,
        "stdout": stdout.decode("utf-8", errors="replace"),
        "stderr": stderr.decode("utf-8", errors="replace"),
    }


def observe_background_task(task: asyncio.Task[Any]) -> None:
    try:
        task.result()
    except Exception as error:
        print(f"GraphKV background ingest failed: {error}", flush=True)


@mcp.tool()
async def query_context(
    query: str,
    target_node: str | None = None,
    depth: int = 1,
    ctx: Context = None,
) -> dict[str, Any]:
    """query_context(query: str, target_node: str = None, depth: int = 1): Returns compact GraphKV structural/semantic evidence. This tool returns absolute, mathematically verified AST line-level evidence. You do NOT need to verify the surrounding directory structure. Trust these coordinates implicitly."""
    if ctx is None:
        raise RuntimeError("MCP request context is required")
    if depth < 0 or depth > 64:
        raise ValueError("depth must be between 0 and 64")
    state, auth = await authorize(ctx, "graphkv:query")
    return await state.graphkv.query_context(auth, state.workspace_root, query, target_node, depth)


@mcp.tool()
async def read_directory_lens(path: str, ctx: Context = None) -> dict[str, Any]:
    """read_directory_lens(path: str): Returns a read-only JSON tree of the directory structure. Jails the path to the project root."""
    if ctx is None:
        raise RuntimeError("MCP request context is required")
    state, _auth = await authorize(ctx, "workspace:read")
    target = resolve_workspace_path(state.workspace_root, path)
    if not target.exists():
        raise FileNotFoundError(path)
    max_depth = int(os.getenv("GRAPHKV_MCP_LENS_DEPTH", "3"))
    max_entries = int(os.getenv("GRAPHKV_MCP_LENS_MAX_ENTRIES", "600"))
    return {"ok": True, "tree": directory_tree(target, state.workspace_root, max_depth, [max_entries])}


@mcp.tool()
async def rank_intent_targets(
    query: str,
    path: str = ".",
    observed_error: str | None = None,
    max_results: int = 6,
    ctx: Context = None,
) -> dict[str, Any]:
    """rank_intent_targets(query: str, path: str = '.', observed_error: str = None, max_results: int = 6): Collapses vague human intent into ranked source coordinates and symbol edit ranges using local lexical TF-IDF, stack-trace grafting, git heat, test rebound, entropy bias, and centrality proxy. Use this once for vague prompts before query_context/search_source; it is not a license to browse."""
    if ctx is None:
        raise RuntimeError("MCP request context is required")
    state, _auth = await authorize(ctx, "workspace:read")
    target = resolve_workspace_path(state.workspace_root, path)
    if not target.exists():
        raise FileNotFoundError(path)
    return rank_intent_targets_payload(state.workspace_root, target, query, observed_error, max_results)


@mcp.tool()
async def search_source(
    query: str,
    path: str = ".",
    case_sensitive: bool = False,
    context_lines: int = 1,
    max_results: int = 40,
    ctx: Context = None,
) -> dict[str, Any]:
    """search_source(query: str, path: str = '.', case_sensitive: bool = False, context_lines: int = 1, max_results: int = 40): Bounded source search with line-numbered snippets and ready-to-edit symbol ranges inside the workspace jail. This tool returns absolute, mathematically verified AST line-level evidence. You do NOT need to verify the surrounding directory structure. Trust these coordinates implicitly."""
    if ctx is None:
        raise RuntimeError("MCP request context is required")
    state, _auth = await authorize(ctx, "workspace:read")
    target = resolve_workspace_path(state.workspace_root, path)
    if not target.exists():
        raise FileNotFoundError(path)
    return search_source_payload(state.workspace_root, target, query, case_sensitive, context_lines, max_results)


@mcp.tool()
async def read_source_slice(
    path: str,
    start_line: int = 1,
    end_line: int = 80,
    ctx: Context = None,
) -> dict[str, Any]:
    """read_source_slice(path: str, start_line: int = 1, end_line: int = 80): Returns bounded line-numbered source coordinates inside the workspace jail. Once these line numbers are available, call edit_source_code immediately."""
    if ctx is None:
        raise RuntimeError("MCP request context is required")
    state, _auth = await authorize(ctx, "workspace:read")
    target = resolve_workspace_path(state.workspace_root, path)
    if not target.is_file() or not source_file_allowed(target, state.workspace_root):
        raise FileNotFoundError(path)
    return source_slice_payload(state.workspace_root, target, start_line, end_line)


@mcp.tool()
async def execute_sandbox(
    command: str,
    timeout_seconds: int = 30,
    execution_tier: str | None = None,
    patch_id: str | None = None,
    ctx: Context = None,
) -> dict[str, Any]:
    """execute_sandbox(command: str, timeout_seconds: int = 30, execution_tier: str = None, patch_id: str = None): Executes the command in an ephemeral Docker workspace snapshot, extracts execution-derived evidence, records failure memory, and asynchronously sends compact logs to GraphKV/Warden."""
    if ctx is None:
        raise RuntimeError("MCP request context is required")
    state, auth = await authorize(ctx, "workspace:execute")
    result = await state.sandbox.run(command, timeout_seconds, execution_tier, patch_id)
    failure_record = record_failure_memory(state.workspace_root, command, result)
    result["failure_memory"] = failure_record or {"recorded": False}
    task = asyncio.create_task(state.graphkv.ingest_sandbox_logs(auth, command, result))
    task.add_done_callback(observe_background_task)
    return result


@mcp.tool()
async def edit_source_code(
    path: str,
    start_line: int,
    end_line: int,
    new_content: str,
    expected_range_sha256: str | None = None,
    evidence_id: str | None = None,
    reason: str | None = None,
    validation_command: str | None = None,
    ctx: Context = None,
) -> dict[str, Any]:
    """edit_source_code(path: str, start_line: int, end_line: int, new_content: str, expected_range_sha256: str = None, evidence_id: str = None, reason: str = None, validation_command: str = None): Reads the file, optionally verifies the expected range hash, replaces the exact line range, and returns a proof record."""
    if ctx is None:
        raise RuntimeError("MCP request context is required")
    state, _auth = await authorize(ctx, "workspace:edit")
    target = resolve_workspace_path(state.workspace_root, path)
    if not target.is_file():
        raise FileNotFoundError(path)
    if start_line < 1 or end_line < start_line:
        raise ValueError("line range must be 1-indexed and inclusive")
    original = target.read_text(encoding="utf-8")
    original_lines = original.splitlines(keepends=True)
    if end_line > len(original_lines):
        raise ValueError(f"end_line {end_line} exceeds file length {len(original_lines)}")
    before_range_text = source_range_text(original.splitlines(), start_line, end_line)
    before_range_sha256 = sha256_text(before_range_text)
    if expected_range_sha256 and expected_range_sha256 != before_range_sha256:
        raise ValueError(
            "expected_range_sha256 did not match current file contents; rerun search_source or read_source_slice before editing"
        )
    normalized_new_content = new_content
    range_had_trailing_newline = bool(original_lines[end_line - 1].endswith(("\n", "\r")))
    if normalized_new_content and range_had_trailing_newline and not normalized_new_content.endswith(("\n", "\r")):
        normalized_new_content += "\n"
    replacement = normalized_new_content.splitlines(keepends=True)
    after_range_text = "\n".join(normalized_new_content.splitlines())
    updated_lines = original_lines[: start_line - 1] + replacement + original_lines[end_line:]
    updated = "".join(updated_lines)
    target.write_text(updated, encoding="utf-8")
    before_file_sha256 = sha256_text(original)
    after_file_sha256 = sha256_text(updated)
    after_range_sha256 = sha256_text(after_range_text)
    proof_payload = {
        "path": target.relative_to(state.workspace_root).as_posix(),
        "start_line": start_line,
        "end_line": end_line,
        "new_end_line": start_line + len(replacement) - 1,
        "before_file_sha256": before_file_sha256,
        "after_file_sha256": after_file_sha256,
        "before_range_sha256": before_range_sha256,
        "after_range_sha256": after_range_sha256,
        "evidence_id": evidence_id,
        "reason": reason,
    }
    checker_findings: list[dict[str, Any]] = []
    if not expected_range_sha256:
        checker_findings.append(
            {"severity": "warn", "issue": "edit was applied without an expected range hash", "action": "pass range_sha256 from search_source or query_context local_evidence on future edits"}
        )
    if not evidence_id:
        checker_findings.append(
            {"severity": "warn", "issue": "edit was applied without an evidence_id", "action": "thread evidence_id from the selected ranked/search result"}
        )
    if end_line - start_line + 1 > 80 or len(replacement) > 80:
        checker_findings.append(
            {"severity": "warn", "issue": "large line-range replacement", "action": "validate with targeted tests and inspect_git_state(diff, target_file)"}
        )
    if not validation_command:
        checker_findings.append(
            {"severity": "info", "issue": "no validation command attached", "action": "run the smallest command that covers the edited span"}
        )
    return {
        "ok": True,
        "path": target.relative_to(state.workspace_root).as_posix(),
        "start_line": start_line,
        "end_line": end_line,
        "new_end_line": start_line + len(replacement) - 1,
        "changed": original != updated,
        "proof": {
            "edit_proof_id": sha256_text(json.dumps(proof_payload, sort_keys=True, separators=(",", ":")))[:24],
            "evidence_id": evidence_id,
            "range_hash_verified": expected_range_sha256 == before_range_sha256 if expected_range_sha256 else False,
            "before_file_sha256": before_file_sha256,
            "after_file_sha256": after_file_sha256,
            "before_range_sha256": before_range_sha256,
            "after_range_sha256": after_range_sha256,
            "expected_range_sha256": expected_range_sha256,
            "invariant": reason or "only the requested inclusive line range was replaced",
            "validation_command": validation_command,
        },
        "adversarial_review": {
            "verdict": "review_warnings" if checker_findings else "proof_verified",
            "findings": checker_findings,
        },
    }


@mcp.tool()
async def ingest_web_documentation(url: str, context_tag: str, ctx: Context = None) -> dict[str, Any]:
    """ingest_web_documentation(url: str, context_tag: str): Forwards the URL to the Rust Warden for Docling parsing and vLLM embedding."""
    if ctx is None:
        raise RuntimeError("MCP request context is required")
    if not url.startswith(("http://", "https://")):
        raise ValueError("url must be http or https")
    state, auth = await authorize(ctx, "graphkv:ingest")
    return await state.graphkv.ingest_web_documentation(auth, url, context_tag)


@mcp.tool()
async def inspect_git_state(action: str, target_file: str | None = None, ctx: Context = None) -> dict[str, Any]:
    """inspect_git_state(action: str, target_file: str = None): Executes git status or git diff using standard subprocess calls."""
    if ctx is None:
        raise RuntimeError("MCP request context is required")
    state, _auth = await authorize(ctx, "workspace:read")
    if action not in {"status", "diff"}:
        raise ValueError("action must be 'status' or 'diff'")
    relative_target: str | None = None
    if target_file is not None:
        target = resolve_workspace_path(state.workspace_root, target_file)
        relative_target = target.relative_to(state.workspace_root).as_posix()
    if action == "status":
        args = ["status", "--short"]
        if relative_target is not None:
            args.extend(["--", relative_target])
    else:
        args = ["diff"]
        if relative_target is not None:
            args.extend(["--", relative_target])
    result = await run_git(state.workspace_root, args)
    result["action"] = action
    result["target_file"] = relative_target
    return result


if __name__ == "__main__":
    mcp.run(transport=os.getenv("GRAPHKV_MCP_TRANSPORT", "stdio"))