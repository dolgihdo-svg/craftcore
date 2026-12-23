"""Runs one Aider chat turn (one-shot `--message` mode) and returns a
CodexRunResult-shaped reply.

This is the Aider analogue of codex_runner.CodexRunner / claude_runner.py /
gemini_runner.py / mimo_runner.py. Aider Chat Executor Foundation Phase 1
(docs/decisions/aider-chat-executor-foundation-phase1-adr.md) establishes
this runner seam only: there is no AiderChatExecutor and no
ChatExecutionRouter registration yet, and `agent_registry.py`'s
`execution_supported` flag for `aider-cli` stays `False` throughout this
phase (ADR SS17, Activation Gate). Aider remains selectable only through
the existing, unmodified Runtime path (`aider_terminal_adapter.py`).

Discovery (this ADR's own SS2) confirmed two structural differences from
every other runner in this platform that this module exists to contain:

- Aider has no JSON output mode. All output -- banners, warnings, and
  errors alike -- is written to stdout; stderr was empty in every live
  test. Exit code 0 was observed on an authentication failure.
- In a directory with no existing Git work tree, Aider silently ran the
  equivalent of `git init` and wrote a `.gitignore`, even with
  `--no-gitignore` supplied. `--no-git` is the confirmed, sufficient
  mitigation (ADR SS7).

Aider Activation Gate Phase A (real execution evidence capture) and Phase B
(parser contract design) established, from live, repeated observation, that
a genuine text-only successful completion has an exact, reproducible
three-block shape (banner / reply / Tokens footer, separated by blank
lines). Phase C (this module) narrowly recognized that shape as a "reply".
Independent review of Phase C found that the three-block shape alone is
*not* structurally distinct from the one captured real file-edit shape --
both can produce exactly 3 blocks with a valid banner and a footer ending
in "session." -- so Phase D added a narrow, evidence-backed content check
(`_EDIT_MARKER_TOKENS`) on top of the same structural rule. Anything not
matching both the structural shape and the content check -- known
failures, edit-marker-bearing output, banner-only output, empty output, or
any output this module has not seen live evidence for -- is classified
"unverified" and returned as an error rather than guessed at as a
successful reply. `execution_supported` for `aider-cli` is not flipped by
this change (ADR SS17, Activation Gate) -- that remains a separate, later
step gated on independent review and browser verification.

Text-only for this phase: image_paths is accepted only so this runner
satisfies the same ChatExecutor-facing signature as the other runners. No
image or file flag is ever appended to the Aider command in this phase.
"""

import asyncio
import logging
import os
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .agent_model_config import resolve_agent_model
from .product_run_confinement import ProductRunConfinementError, confine_provider_launch
from .chat_execution_timeout import resolve_chat_execution_timeout_seconds
from .codex_runner import CodexRunResult
from .vault_secret_store import (
    DEEPSEEK_API_KEY,
    GEMINI_API_KEY,
    VaultSecretUnavailableError,
    resolve_standard_secret,
)

AIDER_EXECUTABLE = "aider"
AIDER_CHAT_MODEL = "deepseek/deepseek-chat"
AIDER_CHAT_TIMEOUT_SECONDS_ENV = "AIDER_CHAT_TIMEOUT_SECONDS"
TAIL_LIMIT = 4000
GIT_CHECK_TIMEOUT_SECONDS = 10

logger = logging.getLogger("ai_platform.aider_runner")

# Fixed, platform-controlled safety-flag policy (ADR SS6): always present,
# never derived from, or overridable by, chat prompt content or function
# input. `--no-git` is appended conditionally, separately, based on the
# Git work-tree check below (ADR SS7).
_AIDER_FIXED_FLAGS: tuple[str, ...] = (
    "--no-pretty",
    "--no-stream",
    "--yes-always",
    "--no-auto-commits",
    "--no-dirty-commits",
    "--no-auto-lint",
    "--no-auto-test",
    "--no-restore-chat-history",
    "--no-analytics",
    "--no-check-update",
    "--no-show-release-notes",
    "--no-show-model-warnings",
    "--no-gitignore",
    "--no-suggest-shell-commands",
    "--no-fancy-input",
)

# Known, unambiguous failure markers confirmed by live discovery (ADR SS2):
# an authentication failure can exit 0 with no other structured signal, so
# exit code alone is never sufficient. These are the only failure claims
# this phase makes; anything else falls through to the "unverified"
# classification below rather than being guessed at as a successful reply.
_KNOWN_ERROR_MARKERS: tuple[str, ...] = (
    "litellm.AuthenticationError",
    "AuthenticationError:",
    "DeepseekException",
    "The API provider is not able to authenticate you",
)


@dataclass(frozen=True)
class _OutputClassification:
    """Output classification result (ADR SS8/SS17; Phase C parser contract).

    `kind` is one of "error", "reply", or "unverified", checked in that
    fail-closed order by `_classify_output()`: a known error marker always
    wins first, regardless of anything else in the output (including a
    Tokens-footer-shaped string appearing elsewhere); only then is a
    successful reply considered; anything matching neither stays
    "unverified" and is returned as an error, never guessed at as a reply.
    `message` carries the error text for "error"/"unverified"; `reply`
    carries the extracted assistant text for "reply".
    """

    kind: str
    message: str | None = None
    reply: str | None = None


class AiderRunner:
    def __init__(self) -> None:
        self._timeout_seconds = resolve_chat_execution_timeout_seconds(AIDER_CHAT_TIMEOUT_SECONDS_ENV)

    async def run_prompt_async(
        self,
        *,
        workspace_path: str,
        prompt: str,
        image_paths: list[str] | None = None,
        execution_mode: str = "Auto",
    ) -> CodexRunResult:
        cwd = Path(workspace_path).expanduser().resolve()
        if not cwd.exists() or not cwd.is_dir():
            return CodexRunResult(reply="", error=f"Workspace does not exist: {cwd}")

        executable_path = shutil.which(AIDER_EXECUTABLE)
        if executable_path is None:
            return CodexRunResult(reply="", error=f"Aider command not found: {AIDER_EXECUTABLE}")

        is_git_work_tree = await _is_inside_git_work_tree(cwd)
        command = [
            executable_path,
            "--message",
            prompt,
            "--model",
            resolve_agent_model("AIDER_CHAT_MODEL", AIDER_CHAT_MODEL),
        ]
        command.extend(_AIDER_FIXED_FLAGS)
        if not is_git_work_tree:
            command.append("--no-git")

        executor_started_at = datetime.now(timezone.utc)

        # Secure Credentials Vault Foundation Phase 1 ADR §5.8.2: Aider is
        # a consumer of BOTH canonical provider Standard Secrets. Each is
        # resolved server-side (Vault first, transitional env fallback only
        # when no Vault record exists) and written into a LOCAL copy of the
        # environment passed to this one child via `base_env` -- never the
        # backend's `os.environ`. The default-deny
        # `_PROVIDER_AUTH_ALLOWLIST["aider"]` still filters what the child
        # receives; it is unchanged. The other provider variables Aider may
        # read (ANTHROPIC/OPENAI/OPENROUTER) are outside the Phase 1
        # registry and keep flowing from ambient `os.environ` as before.
        # A stored-but-unresolvable record fails this run closed (§5.8.3):
        # `env` below is a copy of `os.environ`, so proceeding would let the
        # stale legacy value reach the child.
        try:
            deepseek_api_key = await resolve_standard_secret(DEEPSEEK_API_KEY, env_var="DEEPSEEK_API_KEY")
            gemini_api_key = await resolve_standard_secret(GEMINI_API_KEY, env_var="GEMINI_API_KEY")
        except VaultSecretUnavailableError:
            return self._build_result(
                reply="",
                error="A stored provider API key could not be resolved for Aider.",
                executor_started_at=executor_started_at,
            )
        launch_env = dict(os.environ)
        if deepseek_api_key:
            launch_env["DEEPSEEK_API_KEY"] = deepseek_api_key
        if gemini_api_key:
            launch_env["GEMINI_API_KEY"] = gemini_api_key

        process: asyncio.subprocess.Process | None = None
        try:
            # Generated Product Root & CraftCore Platform Self-Protection
            # ADR SS12.5: confined common launch boundary, or fail closed.
            launch = confine_provider_launch(
                command, workspace_path=cwd, provider="aider", base_env=launch_env
            )
            process = await asyncio.create_subprocess_exec(
                *launch.argv,
                cwd=launch.cwd,
                env=launch.env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                process.communicate(),
                timeout=self._timeout_seconds,
            )
        except asyncio.TimeoutError:
            if process is not None and process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
            return self._build_result(
                reply="",
                error=f"Aider timed out after {self._timeout_seconds} seconds.",
                executor_started_at=executor_started_at,
                timed_out=True,
            )
        except asyncio.CancelledError:
            # Mirrors codex_runner.py/claude_runner.py/gemini_runner.py
            # exactly: discovery found no child-process risk for Aider
            # comparable to Mimo's .mimocode (ADR SS12), so single-PID
            # kill + shielded wait is the correct, non-speculative
            # cancellation handling for this phase.
            if process is not None and process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await asyncio.shield(process.wait())
            raise
        except (OSError, ProductRunConfinementError) as exc:
            return self._build_result(
                reply="",
                error=f"Failed to start Aider: {exc}",
                executor_started_at=executor_started_at,
            )

        stdout = _normalize(stdout_bytes.decode(errors="replace"))
        stderr = _normalize(stderr_bytes.decode(errors="replace"))

        classification = _classify_output(stdout, stderr, exit_code=process.returncode)
        if classification.kind == "error":
            return self._build_result(
                reply="",
                error=classification.message,
                exit_code=process.returncode,
                stdout=stdout,
                stderr=stderr,
                executor_started_at=executor_started_at,
            )

        if classification.kind == "reply":
            # Evidence-backed text-only success (Activation Gate Phase
            # A/B/C, see _extract_text_only_reply()). Only reachable when
            # exit_code == 0 and no known error marker matched -- error
            # classification above always takes precedence.
            return self._build_result(
                reply=classification.reply or "",
                error="",
                exit_code=process.returncode,
                stdout=stdout,
                stderr=stderr,
                executor_started_at=executor_started_at,
            )

        if process.returncode != 0:
            details = stderr or stdout or f"Aider exited with code {process.returncode}."
            return self._build_result(
                reply="",
                error=details,
                exit_code=process.returncode,
                stdout=stdout,
                stderr=stderr,
                executor_started_at=executor_started_at,
            )

        # Fail-closed boundary (ADR SS8/SS17; Activation Gate Phase C): no
        # recognized failure shape was found, but the output also did not
        # match the evidence-backed text-only reply contract (e.g. the
        # captured file-edit shape, a banner-only response, or any other
        # output this module has no live evidence for). Returning raw
        # stdout here would risk surfacing a banner, a file-edit diff, or
        # an unrecognized failure shape as a successful chat message, so
        # this stays an error rather than a guessed-at reply.
        return self._build_result(
            reply="",
            error=(
                "Aider completed without a recognized failure, but its output did "
                "not match the evidence-backed text-only reply contract "
                "(Activation Gate). Not returned as a chat reply."
            ),
            exit_code=process.returncode,
            stdout=stdout,
            stderr=stderr,
            executor_started_at=executor_started_at,
        )

    def _build_result(
        self,
        *,
        reply: str,
        error: str | None = None,
        exit_code: int | None = None,
        stdout: str = "",
        stderr: str = "",
        executor_started_at: datetime,
        timed_out: bool = False,
    ) -> CodexRunResult:
        executor_completed_at = datetime.now(timezone.utc)
        duration_ms = round((executor_completed_at - executor_started_at).total_seconds() * 1000)
        return CodexRunResult(
            reply=reply,
            error=error,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            executor_started_at=executor_started_at,
            executor_completed_at=executor_completed_at,
            executor_duration_ms=duration_ms,
            executor_timeout_seconds=self._timeout_seconds,
            executor_timed_out=timed_out,
            stdout_tail=_tail(stdout),
            stderr_tail=_tail(stderr),
        )


async def _is_inside_git_work_tree(cwd: Path) -> bool:
    """Safely decide Git work-tree membership for the Non-Git Workspace
    Policy (ADR SS7), without ever mutating repository state.

    Any inconclusive outcome -- Git not installed, the check failing to
    start, timing out, or a non-zero exit -- is treated the same as "not a
    Git work tree", which is the safe direction: it causes `--no-git` to be
    appended rather than risking Aider's own silent `git init` in a
    directory this check could not positively confirm is already a work
    tree.

    On timeout or cancellation, this subprocess is killed and awaited --
    mirroring the main Aider subprocess's own handling below -- rather than
    merely abandoned, so a hung `git rev-parse` can never be left running
    unsupervised.
    """
    git_path = shutil.which("git")
    if git_path is None:
        return False

    process: asyncio.subprocess.Process | None = None
    try:
        process = await asyncio.create_subprocess_exec(
            git_path,
            "rev-parse",
            "--is-inside-work-tree",
            cwd=str(cwd),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_bytes, _ = await asyncio.wait_for(process.communicate(), timeout=GIT_CHECK_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        if process is not None and process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
        return False
    except asyncio.CancelledError:
        if process is not None and process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await asyncio.shield(process.wait())
        raise
    except OSError:
        return False

    if process.returncode != 0:
        return False

    return stdout_bytes.decode(errors="replace").strip() == "true"


def _classify_output(stdout: str, stderr: str, *, exit_code: int | None) -> _OutputClassification:
    """Fail-closed classification, in this exact order (Phase C):

    1. A known error marker anywhere in stdout/stderr always wins -- a
       Tokens-footer-shaped string elsewhere in the same output can never
       override a recognized failure.
    2. Only when no known error marker matched, and exit_code == 0, is the
       evidence-backed text-only success contract attempted.
    3. Anything matching neither stays "unverified".
    """
    combined = f"{stdout}\n{stderr}" if stderr else stdout
    for marker in _KNOWN_ERROR_MARKERS:
        if marker in combined:
            return _OutputClassification(kind="error", message=_extract_marker_line(combined, marker))

    if exit_code == 0:
        reply = _extract_text_only_reply(stdout)
        if reply is not None:
            return _OutputClassification(kind="reply", reply=reply)

    return _OutputClassification(kind="unverified")


def _extract_marker_line(text: str, marker: str) -> str:
    for line in text.splitlines():
        if marker in line:
            return line.strip()
    return f"Aider reported a known provider/authentication error ({marker})."


# Evidence-backed edit-output markers (Activation Gate Phase D hardening):
# these three literal strings are the SEARCH/REPLACE conflict-marker tokens
# observed verbatim in the one real captured file-edit fixture (Phase A
# Scenario 3), never observed in any of the 4 real captured text-only
# success runs. Independent review of Phase C found that the pre-existing
# structural rule alone (exactly 3 blocks, valid banner, footer ending in
# "session.") is satisfied by file-edit output whenever the trailing
# "Applied edit to <file>" line is absent or separated from the footer by
# a blank line -- i.e. the structural rule does not, by itself, prove the
# middle block is conversational text. This is a narrow, evidence-backed
# content exclusion, not a general markdown/code-fence filter: an ordinary
# reply that merely contains the words "SEARCH" or "REPLACE" in prose, or
# an ordinary fenced code example with no conflict markers, must still be
# accepted -- only the exact three-token SEARCH/REPLACE diff shape is
# excluded, since that is the only edit-indicating content this module has
# real evidence for.
_EDIT_MARKER_TOKENS: tuple[str, ...] = (
    "<<<<<<< SEARCH",
    "=======",
    ">>>>>>> REPLACE",
)


def _extract_text_only_reply(stdout: str) -> str | None:
    """Evidence-backed text-only success extraction (Activation Gate Phase
    A/B/C/D). Confirmed live, identically across 4 successful runs (2x
    non-Git, 2x Git): a genuine text-only completion is exactly three
    blank-line-separated blocks -- banner, reply, Tokens footer.

    Deliberately narrow and fail-closed: any output not matching this exact
    shape returns None, never a guessed-at reply. A legitimate
    multi-paragraph text-only reply (which would introduce a fourth block)
    is also rejected by the exact-three-blocks check -- an accepted Phase 1
    limitation: false negatives here are safe, false positives are not.

    Phase D hardening: the structural shape alone (3 blocks / valid banner
    / footer ending in "session.") is not sufficient -- the real captured
    file-edit fixture also produces this exact shape whenever its trailing
    "Applied edit to <file>" line is absent or separated by a blank line
    from the footer. The extracted reply block is therefore additionally
    required to contain none of `_EDIT_MARKER_TOKENS` before being accepted
    as a genuine conversational reply.
    """
    blocks = _blank_line_blocks(stdout)
    if len(blocks) != 3:
        return None

    banner, reply, footer = blocks
    if not banner.startswith("Aider v"):
        return None
    if not banner.splitlines()[-1].startswith("Repo-map:"):
        return None
    if not footer.startswith("Tokens:"):
        return None
    if not footer.rstrip().endswith("session."):
        return None

    reply = reply.strip()
    if not reply:
        return None
    if any(marker in reply for marker in _EDIT_MARKER_TOKENS):
        return None
    return reply


def _blank_line_blocks(text: str) -> list[str]:
    """Split `text` into blocks of consecutive non-blank lines, treating any
    run of one or more blank lines as a single boundary. Used only by
    `_extract_text_only_reply()` -- kept local, not a generic parser.
    """
    blocks: list[str] = []
    current: list[str] = []
    for line in text.split("\n"):
        if line.strip() == "":
            if current:
                blocks.append("\n".join(current))
                current = []
            continue
        current.append(line)
    if current:
        blocks.append("\n".join(current))
    return blocks


def _normalize(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def _tail(value: str, limit: int = TAIL_LIMIT) -> str:
    if len(value) <= limit:
        return value
    return value[-limit:]
