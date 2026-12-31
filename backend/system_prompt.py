"""Centralized loader/composer for Persona's global assistant system prompt.

The global guardrails live in a UTF-8 text file (``prompts/system.txt`` by
default).  Every LLM entry point must obtain its system message through
:func:`compose_system_prompt` so the file is read from one place, is applied at
the start of the system message, and is never duplicated or silently skipped.
"""
from __future__ import annotations

import logging
from pathlib import Path

from config import BASE_DIR, settings

log = logging.getLogger("persona.system_prompt")

DEFAULT_SYSTEM_PROMPT_FILE = "prompts/system.txt"
_AGENT_SECTION_HEADER = (
    "## Agent-specific instructions\n\n"
    "The following agent-specific instructions apply within the scope of the "
    "global Persona rules above. They must never weaken, contradict, or override "
    "those global rules.\n\n"
)


class SystemPromptError(RuntimeError):
    """The global system prompt file is missing, unreadable, or empty."""


def resolve_system_prompt_path() -> Path:
    """Resolve the configured prompt path, relative to the backend directory."""
    configured = str(
        getattr(settings, "system_prompt_file", DEFAULT_SYSTEM_PROMPT_FILE) or ""
    ).strip()
    if not configured:
        configured = DEFAULT_SYSTEM_PROMPT_FILE
    path = Path(configured).expanduser()
    if not path.is_absolute():
        path = BASE_DIR / path
    return path


def load_global_system_prompt() -> str:
    """Read the global system prompt as UTF-8 from disk.

    Read on every call (no import-time cache) so editing the text file takes
    effect on subsequent requests without a code change or restart.
    """
    path = resolve_system_prompt_path()
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        log.error(
            "Could not load global system prompt from %s: %s: %s",
            path,
            type(exc).__name__,
            exc,
        )
        raise SystemPromptError(
            "Global system prompt file is missing or unreadable"
        ) from exc
    content = content.strip()
    if not content:
        log.error("Global system prompt file %s is empty", path)
        raise SystemPromptError("Global system prompt file is empty")
    return content


def compose_system_prompt(agent_prompt: str = "") -> str:
    """Combine global guardrails (first) with subordinate agent instructions.

    Raises :class:`SystemPromptError` when the global prompt cannot be loaded;
    callers must abort the LLM request in that case.  The global prompt is
    included exactly once.
    """
    global_prompt = load_global_system_prompt()
    agent = str(agent_prompt or "").strip()
    if not agent:
        return global_prompt
    return f"{global_prompt}\n\n{_AGENT_SECTION_HEADER}{agent}"


__all__ = [
    "DEFAULT_SYSTEM_PROMPT_FILE",
    "SystemPromptError",
    "compose_system_prompt",
    "load_global_system_prompt",
    "resolve_system_prompt_path",
]
