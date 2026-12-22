"""One adapter per agent tool."""

from __future__ import annotations

from .base import HookAdapter
from .claude_code import ClaudeCode
from .codex import Codex

ADAPTERS: dict[str, HookAdapter] = {a.name: a for a in (ClaudeCode(), Codex())}
