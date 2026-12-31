"""DuckDuckGo MCP-backed web search and webpage retrieval tools.

Both capabilities use the real tools exposed by
https://github.com/nickclyde/duckduckgo-mcp-server:

* ``search(query, max_results, region, backend)`` -> titles, URLs, snippets
* ``fetch_content(url, start_index, max_length, backend, parse_mode)`` -> main
  readable page content (with built-in SSRF protection and redirect checks)

The server is launched with its documented stdio command:
``uvx duckduckgo-mcp-server`` (configurable via ``DUCKDUCKGO_MCP_COMMAND``).
"""
from __future__ import annotations

import asyncio
import html as html_lib
import ipaddress
import logging
import re
import socket
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import httpx

from assistant_tools.common import ToolError, error_result, success_result
from assistant_tools.mcp_client import MCPClientError, call_stdio_mcp_tool
from config import settings

log = logging.getLogger("persona.assistant.web")

PROVIDER = "duckduckgo_mcp"

# Actual MCP tool names from duckduckgo-mcp-server.
DDG_SEARCH_TOOL = "search"
DDG_FETCH_TOOL = "fetch_content"

_RESULT_RE = re.compile(
    r"(?m)^\s*(?P<position>\d+)\.\s*(?P<title>[^\n]+)\n"
    r"\s*URL:\s*(?P<url>[^\n]+)\n"
    r"\s*Summary:\s*(?P<snippet>.*?)"
    r"(?=\n\s*\d+\.\s|\Z)",
    re.DOTALL,
)
_CONTENT_FOOTER_RE = re.compile(
    r"\n\n---\n\[Content info: Showing characters (?P<start>\d+)-"
    r"(?P<end>\d+) of (?P<total>\d+) total(?P<rest>[^\]]*)\]\s*$"
)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_WS_RE = re.compile(r"\s+")


def _truncate(text: Any, limit: int) -> tuple:
    value = str(text or "")
    if len(value) <= limit:
        return value, False
    return value[:limit], True


def _clean_inline(text: Any) -> str:
    return _WS_RE.sub(" ", str(text or "")).strip()


def _duckduckgo_command() -> str:
    return (
        getattr(settings, "duckduckgo_mcp_command", "uvx duckduckgo-mcp-server")
        or "uvx duckduckgo-mcp-server"
    ).strip()


def _duckduckgo_env() -> Dict[str, str]:
    env: Dict[str, str] = {
        # Preserve full search-result URLs (do not replace them with ref://).
        "DDG_REF_URL_THRESHOLD": "0",
    }
    safe_search = str(getattr(settings, "duckduckgo_safe_search", "") or "").strip().upper()
    if safe_search in {"STRICT", "MODERATE", "OFF"}:
        env["DDG_SAFE_SEARCH"] = safe_search
    region = str(getattr(settings, "duckduckgo_region", "") or "").strip()
    if region:
        env["DDG_REGION"] = region
    return env


async def _call_duckduckgo(
    tool_name: str,
    arguments: Dict[str, Any],
    *,
    timeout: Optional[float] = None,
) -> Any:
    command = _duckduckgo_command()
    if not command:
        raise MCPClientError("DuckDuckGo MCP command is not configured")
    timeout_v = float(
        timeout
        if timeout is not None
        else (getattr(settings, "external_mcp_timeout_sec", 20.0) or 20.0)
    )
    return await call_stdio_mcp_tool(
        command,
        tool_name,
        arguments,
        timeout=timeout_v,
        extra_env=_duckduckgo_env(),
    )


def _payload_text(payload: Any) -> str:
    if isinstance(payload, str):
        return payload
    if isinstance(payload, dict):
        for key in ("result", "text", "content", "output", "data", "message"):
            if key in payload:
                nested = _payload_text(payload[key])
                if nested.strip():
                    return nested
    if isinstance(payload, list):
        return "\n".join(_payload_text(item) for item in payload).strip()
    return ""


def _normalize_result_list(items: Any, *, limit: int) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    if not isinstance(items, list):
        return results
    for item in items[:limit]:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or item.get("link") or item.get("href") or "").strip()
        title = _clean_inline(item.get("title") or item.get("name") or "")
        snippet_raw = (
            item.get("snippet")
            or item.get("summary")
            or item.get("text")
            or item.get("description")
            or ""
        )
        snippet, _ = _truncate(_clean_inline(snippet_raw), 600)
        if not (title or url or snippet):
            continue
        results.append(
            {
                "title": title[:300],
                "url": url,
                "snippet": snippet,
                "source": urlsplit(url).netloc if url else PROVIDER,
            }
        )
    return results


def _parse_search_text(text: str, *, limit: int) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    for match in _RESULT_RE.finditer(text or ""):
        title = _clean_inline(match.group("title"))[:300]
        url = match.group("url").strip()
        # Defensive: strip the optional shortened-URL annotation if present.
        url = re.sub(r"\s+\(long URL shortened.*$", "", url).strip()
        snippet, _ = _truncate(_clean_inline(match.group("snippet")), 600)
        if not (title or url or snippet):
            continue
        results.append(
            {
                "title": title,
                "url": url,
                "snippet": snippet,
                "source": urlsplit(url).netloc if url else PROVIDER,
            }
        )
        if len(results) >= limit:
            break
    return results


def _search_error_from_text(text: str) -> Optional[Dict[str, Any]]:
    stripped = (text or "").strip()
    lower = stripped.lower()
    if not stripped:
        return {"error": "DuckDuckGo returned an empty response", "provider": PROVIDER}
    if "no results were found" in lower:
        return {"empty": True, "provider": PROVIDER}
    if "blocked or challenged" in lower or lower.startswith("error: unknown search backend"):
        return {
            "error": (
                "DuckDuckGo rate-limited or challenged the search request; "
                "please try again in a moment"
            ),
            "retryable": True,
            "provider": PROVIDER,
            "tool": DDG_SEARCH_TOOL,
        }
    if lower.startswith("error:") or "error:" in lower:
        snippet, _ = _truncate(_clean_inline(stripped), 400)
        return {
            "error": f"DuckDuckGo search error: {snippet}",
            "provider": PROVIDER,
            "tool": DDG_SEARCH_TOOL,
        }
    if "an error occurred while searching" in lower or "timed out" in lower:
        snippet, _ = _truncate(_clean_inline(stripped), 400)
        return {
            "error": f"DuckDuckGo search failed: {snippet}",
            "provider": PROVIDER,
            "tool": DDG_SEARCH_TOOL,
        }
    return None


async def web_search(
    query: Any,
    num_results: Any = 5,
    *,
    client: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    """Search the web through the DuckDuckGo MCP ``search`` tool."""
    try:
        if not isinstance(query, str) or not query.strip():
            raise ToolError("'query' is required and must be non-empty text")
        try:
            n = int(5 if num_results is None else num_results)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ToolError("'num_results' must be an integer") from exc
        if n < 1:
            raise ToolError("'num_results' must be at least 1")
        n = min(n, 10)
        query_text = query.strip()
        payload = await _call_duckduckgo(
            DDG_SEARCH_TOOL,
            {"query": query_text, "max_results": n},
        )

        # Support both real MCP formatted-text output and structured mocks.
        if isinstance(payload, dict):
            for key in ("results", "items", "data", "web"):
                if isinstance(payload.get(key), list):
                    results = _normalize_result_list(payload[key], limit=n)
                    return success_result(
                        query=query_text,
                        count=len(results),
                        results=results,
                        provider=PROVIDER,
                        source_urls=[r["url"] for r in results if r.get("url")],
                    )
        text = _payload_text(payload)
        error = _search_error_from_text(text)
        if error is not None:
            if error.get("empty"):
                return success_result(
                    query=query_text,
                    count=0,
                    results=[],
                    provider=PROVIDER,
                    source_urls=[],
                    note="No DuckDuckGo results were found; try rephrasing the query.",
                )
            extra = {k: v for k, v in error.items() if k != "error"}
            return error_result(error["error"], **extra)
        results = _parse_search_text(text, limit=n)
        if not results:
            excerpt, _ = _truncate(_clean_inline(text), 400)
            return error_result(
                "DuckDuckGo search returned an unexpected response",
                provider=PROVIDER,
                tool=DDG_SEARCH_TOOL,
                detail=excerpt or None,
            )
        return success_result(
            query=query_text,
            count=len(results),
            results=results,
            provider=PROVIDER,
            source_urls=[r["url"] for r in results if r.get("url")],
        )
    except ToolError as exc:
        return error_result(exc.message, **exc.extra)
    except MCPClientError as exc:
        return error_result(
            f"DuckDuckGo MCP unavailable: {exc}",
            provider=PROVIDER,
            tool=DDG_SEARCH_TOOL,
        )
    except Exception:
        log.exception("web_search failed")
        return error_result("Web search failed", provider=PROVIDER, tool=DDG_SEARCH_TOOL)


def _is_blocked_ip(ip: ipaddress._BaseAddress) -> bool:
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _validate_url_syntax(url: Any) -> str:
    """Validate scheme/host and reject literal private/internal addresses."""
    if not isinstance(url, str) or not url.strip():
        raise ToolError("'url' is required")
    value = url.strip()
    parts = urlsplit(value)
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        raise ToolError("'url' must be a valid http(s) URL")
    host = (parts.hostname or "").strip().rstrip(".").lower()
    if not host:
        raise ToolError("'url' must include a hostname")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise ToolError("Access to private/internal network addresses is blocked")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return value
    if _is_blocked_ip(ip):
        raise ToolError("Access to private/internal network addresses is blocked")
    return value


def _validate_public_url_resolved(url: str) -> None:
    """Resolve DNS and reject private/internal answers (used for title fetch)."""
    parts = urlsplit(url)
    host = (parts.hostname or "").rstrip(".")
    try:
        infos = socket.getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise ToolError(f"Could not resolve host '{host}'") from exc
    for info in infos:
        address = info[4][0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            continue
        if _is_blocked_ip(ip):
            raise ToolError("Access to private/internal network addresses is blocked")


def _extract_fetch_text(payload: Any) -> str:
    if isinstance(payload, str):
        return payload
    return _payload_text(payload)


async def _fetch_page_title(url: str, *, client: Optional[httpx.AsyncClient] = None) -> Optional[str]:
    """Best-effort page title extraction (does not affect content retrieval)."""
    try:
        current = _validate_url_syntax(url)
        own = client is None
        http = client or httpx.AsyncClient(
            follow_redirects=False,
            timeout=httpx.Timeout(3.0, connect=2.0),
        )
        try:
            for _ in range(4):
                _validate_public_url_resolved(current)
                async with http.stream(
                    "GET",
                    current,
                    headers={"User-Agent": "Mozilla/5.0 (compatible; PersonaBot/1.0)"},
                ) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        if not location:
                            return None
                        current = str(httpx.URL(current).join(location))
                        current = _validate_url_syntax(current)
                        continue
                    if response.status_code < 200 or response.status_code >= 300:
                        return None
                    content_type = response.headers.get("content-type", "").lower()
                    if content_type and "html" not in content_type and "xml" not in content_type:
                        return None
                    chunks = []
                    size = 0
                    async for chunk in response.aiter_bytes():
                        chunks.append(chunk)
                        size += len(chunk)
                        if size >= 65536:
                            break
                    raw = b"".join(chunks).decode(
                        response.encoding or "utf-8", errors="replace"
                    )
                    match = _TITLE_RE.search(raw)
                    if not match:
                        return None
                    title = _clean_inline(html_lib.unescape(match.group(1)))
                    return title[:300] or None
            return None
        finally:
            if own:
                await http.aclose()
    except Exception:
        return None


async def fetch_webpage(
    url: Any,
    max_chars: Any = 8000,
    *,
    client: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    """Fetch readable webpage content through DuckDuckGo MCP ``fetch_content``."""
    try:
        url_value = _validate_url_syntax(url)
        try:
            limit = int(8000 if max_chars is None else max_chars)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ToolError("'max_chars' must be an integer") from exc
        if limit < 200:
            raise ToolError("'max_chars' must be at least 200")
        limit = min(limit, 20000)
        try:
            payload = await _call_duckduckgo(
                DDG_FETCH_TOOL,
                {
                    "url": url_value,
                    "start_index": 0,
                    "max_length": limit,
                    "parse_mode": "main",
                },
            )
        except MCPClientError as exc:
            return error_result(
                f"DuckDuckGo MCP unavailable: {exc}",
                url=url_value,
                provider=PROVIDER,
                tool=DDG_FETCH_TOOL,
            )
        raw = _extract_fetch_text(payload).strip()
        if not raw:
            return error_result(
                "Webpage returned no readable content",
                url=url_value,
                provider=PROVIDER,
                tool=DDG_FETCH_TOOL,
            )
        lower = raw.lower()
        if lower.startswith("error:") or "refusing to fetch" in lower:
            excerpt, _ = _truncate(_clean_inline(raw), 500)
            return error_result(
                f"Could not fetch webpage: {excerpt}",
                url=url_value,
                provider=PROVIDER,
                tool=DDG_FETCH_TOOL,
            )

        truncated = False
        content = raw
        footer = _CONTENT_FOOTER_RE.search(raw)
        if footer is not None:
            content = raw[: footer.start()].rstrip()
            truncated = "Use start_index=" in (footer.group("rest") or "")
        content, cut = _truncate(content, limit)
        truncated = truncated or cut
        if not content.strip():
            return error_result(
                "Webpage returned no readable content",
                url=url_value,
                provider=PROVIDER,
                tool=DDG_FETCH_TOOL,
            )
        title = await _fetch_page_title(url_value, client=client)
        return success_result(
            url=url_value,
            title=title,
            content=content,
            truncated=truncated,
            max_chars=limit,
            provider=PROVIDER,
            source_url=url_value,
        )
    except ToolError as exc:
        return error_result(exc.message, **exc.extra)
    except Exception:
        log.exception("fetch_webpage failed")
        return error_result(
            "Webpage retrieval failed",
            url=str(url),
            provider=PROVIDER,
            tool=DDG_FETCH_TOOL,
        )
