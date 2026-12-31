"""Small, dependency-tolerant MCP stdio/HTTP client helpers.

The Persona backend can launch ready-made MCP servers (for example
duckduckgo-mcp-server) without adding a second long-running
update consumer.  Each call starts the configured server for the duration of
one tool invocation and returns structured errors on failures/timeouts.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
from typing import Any, Dict, List, Optional

import httpx

log = logging.getLogger("persona.assistant.mcp_client")

class MCPClientError(RuntimeError):
    pass


def _safe_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Build a minimal subprocess env without bot/service secrets."""
    env: Dict[str, str] = {}
    for key in (
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "TMPDIR",
        "TMP",
        "TEMP",
        "USER",
        "PYTHONIOENCODING",
        "XDG_CACHE_HOME",
        "UV_CACHE_DIR",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
    ):
        if key in os.environ:
            env[key] = os.environ[key]
    if extra:
        for key, value in extra.items():
            # Explicitly supplied MCP environment overrides are allowed; only
            # inherited Persona secrets are filtered out.
            env[key] = value
    return env


def _content_text(result: Dict[str, Any]) -> str:
    content = result.get("content")
    if not isinstance(content, list):
        return ""
    texts: List[str] = []
    for item in content:
        if isinstance(item, dict):
            if item.get("type") == "text" and isinstance(item.get("text"), str):
                texts.append(item["text"])
            elif item.get("text") is not None:
                texts.append(str(item["text"]))
    return "\n".join(texts).strip()


def _content_to_payload(result: Dict[str, Any]) -> Any:
    """Extract JSON/text result from an MCP tools/call result object."""
    if not isinstance(result, dict):
        return result
    if result.get("isError") is True:
        detail = _content_text(result)
        raise MCPClientError(detail or "MCP tool call failed")
    if result.get("structuredContent") is not None:
        return result["structuredContent"]
    content = result.get("content")
    if isinstance(content, list):
        joined = _content_text(result)
        if not joined:
            return {}
        try:
            return json.loads(joined)
        except json.JSONDecodeError:
            return {"text": joined}
    return result


def _parse_rpc_response(message: Dict[str, Any], request_id: int) -> Any:
    if message.get("id") != request_id:
        return None
    if "error" in message and message["error"] is not None:
        err = message["error"]
        if isinstance(err, dict):
            raise MCPClientError(str(err.get("message") or err))
        raise MCPClientError(str(err))
    return message.get("result")


async def _read_rpc_line(proc: asyncio.subprocess.Process, timeout: float) -> Dict[str, Any]:
    if proc.stdout is None:
        raise MCPClientError("MCP server has no stdout")
    line = await asyncio.wait_for(proc.stdout.readline(), timeout=timeout)
    if not line:
        stderr = b""
        if proc.stderr is not None:
            try:
                stderr = await asyncio.wait_for(proc.stderr.read(), timeout=0.5)
            except Exception:
                pass
        detail = stderr.decode("utf-8", errors="replace").strip()[:500]
        raise MCPClientError(
            "MCP server closed stdout" + (f": {detail}" if detail else "")
        )
    try:
        return json.loads(line.decode("utf-8"))
    except Exception as exc:
        raise MCPClientError("MCP server returned invalid JSON") from exc


async def call_stdio_mcp_tool(
    command: Any,
    tool_name: str,
    arguments: Optional[Dict[str, Any]] = None,
    *,
    timeout: float = 20.0,
    extra_env: Optional[Dict[str, str]] = None,
) -> Any:
    """One-shot JSON-RPC stdio MCP call."""
    if isinstance(command, str):
        parts = shlex.split(command)
    elif isinstance(command, (list, tuple)):
        parts = [str(p) for p in command]
    else:
        raise MCPClientError("MCP server command is not configured")
    if not parts:
        raise MCPClientError("MCP server command is not configured")
    args = arguments or {}

    try:
        proc = await asyncio.create_subprocess_exec(
            *parts,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_safe_env(extra_env),
        )
    except FileNotFoundError as exc:
        raise MCPClientError(f"MCP server executable not found: {parts[0]}") from exc
    except Exception as exc:
        raise MCPClientError(f"Could not start MCP server: {exc}") from exc

    async def send(payload: Dict[str, Any]) -> None:
        if proc.stdin is None:
            raise MCPClientError("MCP server has no stdin")
        proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
        await proc.stdin.drain()

    try:
        await send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "persona-backend", "version": "1.0"},
                },
            }
        )
        # Read until initialize response arrives.
        init_result = None
        for _ in range(10):
            msg = await _read_rpc_line(proc, timeout)
            init_result = _parse_rpc_response(msg, 1)
            if init_result is not None:
                break
        if init_result is None:
            raise MCPClientError("MCP server did not complete initialize")
        await send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        await send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": args},
            }
        )
        for _ in range(20):
            msg = await _read_rpc_line(proc, timeout)
            result = _parse_rpc_response(msg, 2)
            if result is not None:
                return _content_to_payload(result)
        raise MCPClientError("MCP server did not return a tools/call response")
    except asyncio.TimeoutError as exc:
        raise MCPClientError(f"MCP server timed out after {timeout:g}s") from exc
    finally:
        try:
            proc.terminate()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=1.0)
        except Exception:
            try:
                proc.kill()
            except ProcessLookupError:
                pass


def _parse_sse_or_json(response: httpx.Response, request_id: int) -> Any:
    content_type = response.headers.get("content-type", "")
    if "text/event-stream" in content_type:
        data_lines: List[str] = []
        for line in response.text.splitlines():
            if line.startswith("data:"):
                data_lines.append(line[5:].strip())
        # Events are separated by blank lines; inspect each data payload.
        chunks = response.text.split("\n\n")
        for chunk in chunks:
            raw = "\n".join(
                line[5:].strip()
                for line in chunk.splitlines()
                if line.startswith("data:")
            )
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            parsed = _parse_rpc_response(msg, request_id)
            if parsed is not None:
                return parsed
        raise MCPClientError("MCP HTTP response did not contain the expected result")
    try:
        msg = response.json()
    except Exception as exc:
        raise MCPClientError("MCP HTTP server returned invalid JSON") from exc
    parsed = _parse_rpc_response(msg, request_id)
    if parsed is None:
        raise MCPClientError("MCP HTTP response id did not match request")
    return parsed


async def call_http_mcp_tool(
    url: str,
    tool_name: str,
    arguments: Optional[Dict[str, Any]] = None,
    *,
    api_key: Optional[str] = None,
    timeout: float = 20.0,
    client: Optional[httpx.AsyncClient] = None,
) -> Any:
    """One-shot Streamable-HTTP MCP tools/call."""
    if not url or not url.strip():
        raise MCPClientError("MCP HTTP URL is not configured")
    request_url = url.strip()
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if api_key:
        headers["x-api-key"] = api_key
        headers["Authorization"] = f"Bearer {api_key}"
    own_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout)
    try:
        init_payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "persona-backend", "version": "1.0"},
            },
        }
        response = await http.post(request_url, headers=headers, json=init_payload)
        response.raise_for_status()
        session_id = response.headers.get("mcp-session-id")
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        _parse_sse_or_json(response, 1)
        await http.post(
            request_url,
            headers=headers,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        call_payload = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments or {}},
        }
        response = await http.post(request_url, headers=headers, json=call_payload)
        response.raise_for_status()
        result = _parse_sse_or_json(response, 2)
        return _content_to_payload(result)
    except httpx.TimeoutException as exc:
        raise MCPClientError(f"MCP HTTP server timed out after {timeout:g}s") from exc
    except httpx.HTTPStatusError as exc:
        raise MCPClientError(
            f"MCP HTTP server returned HTTP {exc.response.status_code}"
        ) from exc
    except httpx.HTTPError as exc:
        raise MCPClientError(f"MCP HTTP request failed: {type(exc).__name__}") from exc
    finally:
        if own_client:
            await http.aclose()
