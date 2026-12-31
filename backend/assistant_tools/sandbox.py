"""Sandboxed Python execution through E2B (never on the Persona host).

If the E2B SDK / API key is not configured the tool returns a clear error.
Generated code is never executed with subprocess/eval/exec on the backend.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Dict, List, Optional

from assistant_tools.common import ToolError, error_result, success_result
from config import settings

log = logging.getLogger("persona.assistant.sandbox")

DEFAULT_TIMEOUT = 15
MAX_TIMEOUT = 30
MAX_CODE_CHARS = 100_000


def _join_logs(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        parts = []
        for item in value:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("line") or item))
            else:
                parts.append(str(item))
        return "".join(parts)
    return str(value)


def _serialize_error(exc: Any) -> Optional[Dict[str, Any]]:
    if exc is None:
        return None
    if isinstance(exc, dict):
        return exc
    if isinstance(exc, str):
        return {"name": "ExecutionError", "value": exc}
    return {
        "name": getattr(exc, "name", type(exc).__name__),
        "value": getattr(exc, "value", str(exc)),
        "traceback": getattr(exc, "traceback", None),
    }


def _truncate(value: str, limit: int) -> tuple:
    if len(value) <= limit:
        return value, False
    return value[:limit] + "\n...[output truncated]", True


def _create_sandbox(api_key: str, timeout: int) -> Any:
    """Import and construct an E2B Sandbox (patchable for tests)."""
    try:
        from e2b_code_interpreter import Sandbox  # type: ignore
    except ImportError as exc:
        raise ToolError(
            "E2B SDK is not installed; install e2b-code-interpreter to enable execute_python"
        ) from exc
    cpu_count = max(1, int(getattr(settings, "e2b_cpu_count", 1) or 1))
    memory_mb = max(128, int(getattr(settings, "e2b_memory_mb", 512) or 512))
    kwargs = {
        "api_key": api_key,
        "timeout": timeout,
        "cpu_count": cpu_count,
        "memory_mb": memory_mb,
    }
    # Restrict network access and bound CPU/memory where the SDK supports it.
    for factory_name in ("create",):
        factory = getattr(Sandbox, factory_name, None)
        if callable(factory):
            try:
                return factory(allow_internet_access=False, **kwargs)
            except TypeError:
                try:
                    return factory(api_key=api_key, timeout=timeout)
                except Exception as exc:
                    raise ToolError(f"Could not create E2B sandbox: {exc}") from exc
            except Exception as exc:
                raise ToolError(f"Could not create E2B sandbox: {exc}") from exc
    try:
        return Sandbox(allow_internet_access=False, **kwargs)
    except TypeError:
        try:
            return Sandbox(**kwargs)
        except Exception as exc:
            raise ToolError(f"Could not create E2B sandbox: {exc}") from exc
    except Exception as exc:
        raise ToolError(f"Could not create E2B sandbox: {exc}") from exc


def _kill_sandbox(sandbox: Any) -> None:
    for name in ("kill", "close"):
        fn = getattr(sandbox, name, None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass
            return


def _run_code_in_sandbox(
    code: str,
    *,
    timeout: int,
    api_key: str,
    max_output_chars: int,
    sandbox_factory: Optional[Callable[[str, int], Any]] = None,
) -> Dict[str, Any]:
    factory = sandbox_factory or _create_sandbox
    sandbox = factory(api_key, timeout)
    try:
        try:
            execution = sandbox.run_code(code, timeout=timeout)
        except TypeError:
            # Older SDKs did not accept a per-call timeout.
            execution = sandbox.run_code(code)
        logs = getattr(execution, "logs", None)
        stdout_raw = _join_logs(getattr(logs, "stdout", None) if logs is not None else None)
        stderr_raw = _join_logs(getattr(logs, "stderr", None) if logs is not None else None)
        stdout, out_trunc = _truncate(stdout_raw, max_output_chars)
        stderr_limit = max(1000, max_output_chars // 4)
        stderr, err_trunc = _truncate(stderr_raw, stderr_limit)
        error = _serialize_error(getattr(execution, "error", None))
        results = getattr(execution, "results", None)
        artifacts: List[Dict[str, Any]] = []
        if results:
            for idx, item in enumerate(results):
                if item is None:
                    continue
                entry: Dict[str, Any] = {"index": idx}
                if isinstance(item, dict):
                    entry.update(
                        {
                            k: v
                            for k, v in item.items()
                            if k in {"name", "mime", "type", "url", "path", "filename"}
                        }
                    )
                else:
                    for attr in ("name", "mime_type", "mime", "type", "url", "path"):
                        val = getattr(item, attr, None)
                        if val is not None:
                            entry[attr] = val
                    # E2B rich results may contain text/PNG/JPEG/PDF payloads.
                    for attr in ("png", "jpeg", "pdf", "chart", "text"):
                        val = getattr(item, attr, None)
                        if val:
                            entry[f"has_{attr}"] = True
                artifacts.append(entry)
        status = "error" if error is not None else "ok"
        return success_result(
            status=status,
            stdout=stdout,
            stderr=stderr,
            error=error,
            artifacts=artifacts,
            timeout_seconds=timeout,
            truncated=bool(out_trunc or err_trunc),
            provider="e2b",
        )
    finally:
        _kill_sandbox(sandbox)


async def execute_python(
    code: Any,
    timeout: Any = None,
    *,
    sandbox_factory: Optional[Callable[[str, int], Any]] = None,
) -> Dict[str, Any]:
    """Execute Python code in an isolated E2B sandbox with strict limits."""
    try:
        if not isinstance(code, str) or not code.strip():
            raise ToolError("'code' is required and must be non-empty string")
        if len(code) > MAX_CODE_CHARS:
            raise ToolError(f"'code' must be at most {MAX_CODE_CHARS} characters")
        max_timeout = int(getattr(settings, "e2b_max_timeout", MAX_TIMEOUT) or MAX_TIMEOUT)
        max_timeout = max(1, min(max_timeout, MAX_TIMEOUT))
        default_timeout = int(
            getattr(settings, "e2b_default_timeout", DEFAULT_TIMEOUT) or DEFAULT_TIMEOUT
        )
        default_timeout = max(1, min(default_timeout, max_timeout))
        if timeout is None:
            timeout_v = default_timeout
        else:
            if isinstance(timeout, bool):
                raise ToolError("'timeout' must be an integer number of seconds")
            try:
                timeout_v = int(timeout)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ToolError("'timeout' must be an integer number of seconds") from exc
            if timeout_v < 1:
                raise ToolError("'timeout' must be at least 1 second")
            if timeout_v > max_timeout:
                raise ToolError(
                    f"'timeout' must not exceed {max_timeout} seconds",
                    max_timeout=max_timeout,
                )
        api_key = (getattr(settings, "e2b_api_key", "") or "").strip()
        if not api_key:
            raise ToolError(
                "E2B_API_KEY is not configured; set it to enable sandboxed execution"
            )
        max_output = int(getattr(settings, "e2b_max_output_chars", 20000) or 20000)
        max_output = max(500, min(max_output, 100000))
        return await asyncio.to_thread(
            _run_code_in_sandbox,
            code,
            timeout=timeout_v,
            api_key=api_key,
            max_output_chars=max_output,
            sandbox_factory=sandbox_factory,
        )
    except ToolError as exc:
        return error_result(exc.message, **exc.extra)
    except Exception as exc:
        log.exception("execute_python failed")
        return error_result(f"Sandbox execution failed: {exc}", provider="e2b")
