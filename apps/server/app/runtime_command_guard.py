from __future__ import annotations

import re
from dataclasses import dataclass


MAX_DANGEROUS_INPUT_PREVIEW_CHARS = 160


@dataclass(frozen=True)
class DangerousCommandMatch:
    rule_id: str
    preview: str


@dataclass(frozen=True)
class _DangerousCommandRule:
    rule_id: str
    pattern: re.Pattern[str]


_DANGEROUS_COMMAND_RULES: tuple[_DangerousCommandRule, ...] = (
    _DangerousCommandRule("rm_rf_root", re.compile(r"\brm\s+(?:-[A-Za-z]*[rR][A-Za-z]*[fF]|-[A-Za-z]*[fF][A-Za-z]*[rR])\s+/(?:\s|$)")),
    _DangerousCommandRule("rm_rf_root_glob", re.compile(r"\brm\s+(?:-[A-Za-z]*[rR][A-Za-z]*[fF]|-[A-Za-z]*[fF][A-Za-z]*[rR])\s+/\*")),
    _DangerousCommandRule("sudo_rm_rf", re.compile(r"\bsudo\s+rm\s+(?:-[A-Za-z]*[rR][A-Za-z]*[fF]|-[A-Za-z]*[fF][A-Za-z]*[rR])\b")),
    _DangerousCommandRule("chmod_recursive_777_root", re.compile(r"\bchmod\s+-R\s+777\s+/(?:\s|$)")),
    _DangerousCommandRule("chown_recursive", re.compile(r"\bchown\s+-R\b")),
    _DangerousCommandRule("dd_if", re.compile(r"\bdd\s+[^;\n\r]*\bif=")),
    _DangerousCommandRule("mkfs", re.compile(r"\bmkfs(?:\.[A-Za-z0-9_-]+)?\b")),
    _DangerousCommandRule("curl_pipe_sh", re.compile(r"\bcurl\b[^\n\r|]{0,240}\|\s*(?:sudo\s+)?(?:sh|bash)\b")),
    _DangerousCommandRule("wget_pipe_sh", re.compile(r"\bwget\b[^\n\r|]{0,240}\|\s*(?:sudo\s+)?(?:sh|bash)\b")),
    _DangerousCommandRule("git_push_force", re.compile(r"\bgit\s+push\b[^\n\r;]*\s--force(?:\s|$)")),
    _DangerousCommandRule("git_reset_hard", re.compile(r"\bgit\s+reset\s+--hard\b")),
    _DangerousCommandRule("docker_system_prune", re.compile(r"\bdocker\s+system\s+prune\b")),
    _DangerousCommandRule("systemctl_stop", re.compile(r"\bsystemctl\s+stop\b")),
    _DangerousCommandRule("systemctl_disable", re.compile(r"\bsystemctl\s+disable\b")),
)

_ANSI_ESCAPE_PATTERN = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def detect_dangerous_terminal_input(input_text: str) -> DangerousCommandMatch | None:
    """Best-effort audit detector for raw Runtime terminal input.

    Runtime input is raw PTY text, not parsed shell commands. This detector
    intentionally recognizes only small, obvious high-risk substrings and
    must never be used as an enforcement or sandbox boundary.
    """

    searchable_text = _searchable_text(input_text)
    for rule in _DANGEROUS_COMMAND_RULES:
        if rule.pattern.search(searchable_text):
            return DangerousCommandMatch(rule_id=rule.rule_id, preview=_sanitize_preview(input_text))
    return None


def _searchable_text(input_text: str) -> str:
    return _ANSI_ESCAPE_PATTERN.sub(" ", input_text)


def _sanitize_preview(input_text: str) -> str:
    preview = input_text[:MAX_DANGEROUS_INPUT_PREVIEW_CHARS]
    sanitized_chars: list[str] = []
    for char in preview:
        if char in ("\n", "\r", "\t"):
            sanitized_chars.append(char)
        elif char.isprintable():
            sanitized_chars.append(char)
        else:
            sanitized_chars.append(" ")
    return "".join(sanitized_chars)
