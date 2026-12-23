"""browser_media Tool Invocation Actions: capture_screenshot, capture_video,
transcode_video (docs/decisions/agent-media-production-foundation-phase1-adr.md,
Accepted -- Revision 1).

Registered only in tool_invocation_registry.py's own `_register_defaults()`
(ADR SS5.2) -- there is deliberately no tool_registry.py TOOLS row and
therefore no human-clickable Tools-overlay entry for `browser_media` in
Phase 1.

Three closed, `boundary="internal"` actions, each producing an ordinary
Workspace Artifact through the existing, unmodified
`ProducedArtifactSpec`/`ArtifactStore.register_artifact()` path:

- `capture_screenshot`/`capture_video` drive a Playwright-controlled
  Chromium (`channel="chromium"`, the same "New Headless" rendering path as
  headed Chromium -- ADR SS5.3) against exactly one fixed,
  operator-configured origin (`MEDIA_CAPTURE_BASE_URL`, ADR SS5.5). No
  agent-supplied absolute URL, scheme, or host is ever reachable here.
- `transcode_video` invokes an explicit, operator-installed `ffmpeg`
  system binary with a fixed, non-agent-configurable argv template (ADR
  SS5.6) -- no codec/bitrate/filter field of any kind is agent-reachable.

Resource/concurrency posture (ADR SS5.7), grounded in this VPS's own
measured state (2 vCPU, 3.8 GiB RAM, already partially swapped, ~87-89%
disk use at implementation time -- re-measured directly while implementing
this module, not assumed):

- Global single-flight (`_single_flight_slot`): at most one of the three
  actions may execute at a time, backend-wide. A second concurrent attempt
  is rejected immediately, never queued (ADR SS5.7 explicitly forbids a
  queueing subsystem).
- A fixed, non-agent-configurable wall-clock timeout per action
  (`CAPTURE_SCREENSHOT_TIMEOUT_SECONDS`/`CAPTURE_VIDEO_TIMEOUT_SECONDS`/
  `TRANSCODE_VIDEO_TIMEOUT_SECONDS`), chosen from real, on-host
  measurements taken while implementing this module (see the constants'
  own comments below) -- Implementation's own bounded choice, exactly as
  ADR SS5.7 leaves open.
- Process-group-scoped termination (`_terminate_process_groups`): every
  process group a capture owns is torn down on timeout or cancellation,
  never only a single tracked pid. For `capture_screenshot`/`capture_video`
  this is the *current* set of self-led process groups directly parented by
  the Playwright driver process (`_supervised_pgids`, since Playwright's own
  high-level API does not expose the browser's OS pid -- see
  `_discover_chromium_pgid`'s own docstring), re-derived on demand rather
  than fixed once: Chromium itself, and, once `page.screencast.start()` has
  run, Playwright's own private `ffmpeg-linux` muxer (ADR SS2), which
  detaches into a *second*, separate self-led process group of its own. For
  `transcode_video` it is the single operator-installed `ffmpeg` subprocess
  (spawned directly with `start_new_session=True`, mirroring
  `docker_tool_execution.py`/`mimo_runner.py`'s own precedent), which never
  spawns a sibling group.
- A mandatory bounded RSS guard (`_run_rss_guard`), required by ADR SS5.7's
  Revision 1 correction, narrowly adapted from the shape of the existing
  Runtime Resource Safety precedent (`terminal_sessions.py`'s own
  RSS/CPU watchdog) rather than reusing that module's own
  identity-safety machinery, which is built for long-lived interactive PTY
  sessions, not this module's single, short, bounded, single-flight
  action. Sums RSS across a capture's *entire current* set of owned process
  groups (same `_supervised_pgids`/fixed-single-pgid split as termination
  above), not only the first process group discovered, so Playwright's own
  ffmpeg-linux muxer is included once it exists. See
  `BROWSER_MEDIA_RSS_CEILING_BYTES` below for the measured basis of the
  chosen threshold.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import signal
import tempfile
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urljoin, urlsplit

from playwright.async_api import Page, async_playwright

from .models import ToolExecutionResult

logger = logging.getLogger("uvicorn.error")

BrowserMediaAction = Literal["capture_screenshot", "capture_video", "transcode_video"]

# ---------------------------------------------------------------------------
# Fixed capture/viewport contract (ADR SS5.3/SS5.4) -- not Implementation's
# choice, taken directly from the Accepted ADR text.
# ---------------------------------------------------------------------------

CAPTURE_VIEWPORT_WIDTH = 1920
CAPTURE_VIEWPORT_HEIGHT = 1080
MAX_CAPTURE_VIDEO_SECONDS = 20

# ---------------------------------------------------------------------------
# Implementation-chosen timeouts (ADR SS5.7: "Exact numeric values beyond
# the already-decided 20-second capture cap are Implementation detail").
#
# Each figure below was calibrated against real, on-host measurements taken
# while implementing this module (Playwright 1.62.0, already-cached
# chromium-1234, against this repository's own live frontend at
# 127.0.0.1:5173): a cold Chromium launch + navigate + screenshot completed
# in ~1.5-2.2s; a screencast start+stop (excluding recording time) added
# ~1.7s of flush/mux overhead. `ffmpeg` itself is not installed on this VPS
# (confirmed absent, matching ADR SS8's own stated precondition), so its
# encode timeout is a conservative estimate, not a direct measurement.
# ---------------------------------------------------------------------------

# ~10x the measured typical (~1.5-2.2s) end-to-end path -- generous margin
# for cold browser-cache warm-up and CPU contention on this shared 2-vCPU host.
CAPTURE_SCREENSHOT_TIMEOUT_SECONDS = 20.0

# Measured typical path is launch(~1s) + goto(~0.5s) + record
# (MAX_CAPTURE_VIDEO_SECONDS) + stop/flush(~1.7s) =~ 23.2s; ~1.7x margin
# over that for host contention.
CAPTURE_VIDEO_TIMEOUT_SECONDS = 40.0

# ffmpeg is not installed on this VPS at implementation time, so on-host
# encode-speed cannot be measured directly. libx264's "veryfast" preset
# (chosen below for exactly this reason) commonly encodes 1080p close to or
# faster than realtime on a dedicated core; this host's 2 vCPUs are shared
# with the backend/PostgreSQL/any concurrently running chat-agent CLI
# process, so a >=4x-realtime bound over the fixed 20-second capture cap is
# used instead of a tighter, unverified figure.
TRANSCODE_VIDEO_TIMEOUT_SECONDS = 90.0

# Playwright's own per-call timeouts (ms), nested inside the outer
# wall-clock bounds above -- a fixed, non-configurable wait policy (ADR
# SS5.3: "no agent-suppliable timeout override"), not a second, independent
# budget.
_LAUNCH_TIMEOUT_MS = 10_000
_NAVIGATION_TIMEOUT_MS = 15_000

# ---------------------------------------------------------------------------
# Mandatory bounded RSS guard (ADR SS5.7, Revision 1 correction) --
# Implementation's own bounded choice, both threshold and shape.
#
# Measured directly on this host while implementing this module: a single
# Chromium (channel="chromium", 1920x1080) process-group's own RSS,
# navigated to this repository's real, live frontend and screencasting,
# settled at ~830-880 MiB after load and stayed there for a multi-second
# recording -- confirmed twice independently (once against a trivial local
# page, once against the actual CraftCore frontend). The ceiling below is
# set to roughly 2x that measured legitimate baseline: enough headroom that
# an ordinary capture of a heavier real page or a full_page screenshot does
# not spuriously trip the guard, while still capping worst-case growth
# (e.g. a rendering/compositing runaway) at well under half of this host's
# total 3.8 GiB RAM -- protecting the backend process, PostgreSQL, and any
# concurrently running chat-agent CLI process, per ADR SS5.7's own stated
# goal. ffmpeg's own encode-time RSS for a single 1080p stream is well
# under this same ceiling in practice, so one shared threshold covers all
# three actions without a second, action-specific value.
BROWSER_MEDIA_RSS_CEILING_BYTES = 1_879_048_192  # ~1.75 GiB

# Sampled every 0.5s; two consecutive breaching samples (~1s sustained
# overage) are required before the guard terminates the process group --
# enough debounce to tolerate a single noisy /proc sample during a brief
# compositing/paint spike, while still reacting within about a second of a
# genuine runaway. Not the confirm-samples=6 the existing
# terminal_sessions.py watchdog uses for long-lived interactive sessions:
# this module's own actions are already bounded to tens of seconds, so a
# faster, less patient reaction is the right adaptation, not a second copy
# of that watchdog's own tuning.
BROWSER_MEDIA_RSS_POLL_INTERVAL_SECONDS = 0.5
BROWSER_MEDIA_RSS_CONFIRM_SAMPLES = 2

# ---------------------------------------------------------------------------
# Safe capture-origin boundary (ADR SS5.5)
# ---------------------------------------------------------------------------

MAX_TARGET_LENGTH = 512
# No ':' (blocks an embedded scheme/port); no control characters, quotes,
# angle brackets, or backslash; deliberately generous otherwise (path
# segments, query string, percent-encoding) since the structural
# same-origin check below is what actually enforces the trust boundary, not
# character-set narrowness alone.
_TARGET_CHAR_PATTERN = re.compile(r"^/[A-Za-z0-9\-._~!$&'()*+,;=@/%?]*$")


class MediaCaptureConfigurationError(RuntimeError):
    """MEDIA_CAPTURE_BASE_URL is unset or malformed."""


class MediaCaptureTargetError(ValueError):
    """`target` failed the safe-capture-origin validation (ADR SS5.5)."""


class MediaCaptureBusyError(RuntimeError):
    """Another browser_media action is already executing (ADR SS5.7)."""


class MediaCaptureProcessError(RuntimeError):
    """The mandatory process-group guard could not be established; the
    browser/ffmpeg process must not run unmonitored (ADR SS5.7).
    """


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_media_capture_base_url() -> str:
    """ADR SS5.5: operator-managed, `os.getenv`-only, no built-in default,
    same posture as TELEGRAM_TARGET_CHAT_ID/WORDPRESS_BASE_URL.
    """
    base_url = os.getenv("MEDIA_CAPTURE_BASE_URL", "").strip()
    if not base_url:
        raise MediaCaptureConfigurationError("Media capture is not configured on the server.")
    parsed = urlsplit(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise MediaCaptureConfigurationError("MEDIA_CAPTURE_BASE_URL is not a valid absolute http(s) origin.")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise MediaCaptureConfigurationError(
            "MEDIA_CAPTURE_BASE_URL must be a bare origin (scheme + host + optional port), no path/query/credentials."
        )
    return base_url


def resolve_capture_url(target: str, base_url: str) -> str:
    """ADR SS5.5: `target` must be a single-leading-slash relative path with
    no embedded scheme/port and no protocol-relative host injection; the
    resulting URL's scheme+host must equal the configured base's own
    exactly. Raises MediaCaptureTargetError, never returns a cross-origin
    URL, for any other outcome -- checked before any browser process starts.
    """
    if not target or len(target) > MAX_TARGET_LENGTH:
        raise MediaCaptureTargetError("target is empty or exceeds the maximum allowed length.")
    if not target.startswith("/") or target.startswith("//"):
        raise MediaCaptureTargetError("target must be a single-leading-slash relative in-app path.")
    if ":" in target:
        raise MediaCaptureTargetError("target must not contain a scheme or port separator.")
    if not _TARGET_CHAR_PATTERN.fullmatch(target):
        raise MediaCaptureTargetError("target contains characters outside the allowed safe path character set.")

    base = urlsplit(base_url)
    candidate = urljoin(base_url, target)
    resolved = urlsplit(candidate)
    if resolved.scheme != base.scheme or resolved.netloc != base.netloc:
        raise MediaCaptureTargetError("target resolved outside the configured capture origin.")
    return candidate


# ---------------------------------------------------------------------------
# Global single-flight (ADR SS5.7) -- a plain module-level flag, not
# asyncio.Lock: checking and setting it happens with no `await` in between,
# so this is race-free under asyncio's single-threaded cooperative
# scheduling, and deliberately rejects rather than queues a second
# concurrent attempt (no `.acquire()` that could block a caller).
# ---------------------------------------------------------------------------

_busy = False


@contextlib.asynccontextmanager
async def _single_flight_slot():
    global _busy
    if _busy:
        raise MediaCaptureBusyError("Another browser_media action is already executing.")
    _busy = True
    try:
        yield
    finally:
        _busy = False


# ---------------------------------------------------------------------------
# Process-group-scoped termination (ADR SS5.7) -- mirrors mimo_runner.py's
# own _terminate_process_group()/_process_group_alive()/_signal_process_group()
# shape exactly (SIGTERM, bounded wait, escalate to SIGKILL only if the
# group is still alive), generalized to a *set* of process groups rather
# than one fixed pgid.
#
# Closure correction (Independent Implementation Review, blocking Finding
# 1): a single capture_video execution does not always own exactly one
# process group. Once page.screencast.start() has run, Playwright's own
# driver spawns a second, separate direct child -- its private, bundled
# `ffmpeg-linux` muxer (ADR SS2 already names this exact binary:
# `~/.cache/ms-playwright/ffmpeg-1011/ffmpeg-linux`, "solely for its own
# internal WebM muxing") -- which detaches into its *own* self-led process
# group, distinct from Chromium's. A single fixed pgid captured once, before
# body(page) ever runs, structurally cannot cover a process group that does
# not exist yet at capture time. Every termination entry point below now
# takes the *current* set of process groups a capture owns (see
# _supervised_pgids), not one fixed value.
# ---------------------------------------------------------------------------

_TERMINATION_WAIT_SECONDS = 3.0


def _process_group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    return True


def _signal_process_group(pgid: int, sig: signal.Signals) -> None:
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass


async def _terminate_process_groups(pgids: list[int], timeout_seconds: float = _TERMINATION_WAIT_SECONDS) -> None:
    """SIGTERM every live group in `pgids` in parallel, wait once for all of
    them to exit, then escalate to SIGKILL only for whichever ones are still
    alive -- the same two-phase shape _terminate_process_group() always
    used, just applied to a set instead of a single pgid so an unrelated
    slow-to-die group never adds its own extra wait on top of the others.
    """
    live = [pgid for pgid in pgids if _process_group_alive(pgid)]
    if not live:
        return
    for pgid in live:
        _signal_process_group(pgid, signal.SIGTERM)
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline and any(_process_group_alive(pgid) for pgid in live):
        await asyncio.sleep(0.05)
    still_alive = [pgid for pgid in live if _process_group_alive(pgid)]
    if still_alive:
        for pgid in still_alive:
            _signal_process_group(pgid, signal.SIGKILL)
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline and any(_process_group_alive(pgid) for pgid in still_alive):
            await asyncio.sleep(0.05)


async def _terminate_process_group(pgid: int, timeout_seconds: float = _TERMINATION_WAIT_SECONDS) -> None:
    """Single-pgid convenience wrapper -- still used directly by
    transcode_video's own ffmpeg subprocess, which never spawns a sibling
    process group the way Playwright's screencast path does.
    """
    await _terminate_process_groups([pgid], timeout_seconds=timeout_seconds)


# ---------------------------------------------------------------------------
# Mandatory bounded RSS guard (ADR SS5.7 Revision 1) -- narrowly adapted
# from terminal_sessions.py's own watchdog shape (periodic /proc sampling,
# confirm-N-samples debounce, then a destructive action), built on stdlib +
# /proc only, no psutil, matching that precedent's own dependency posture.
# ---------------------------------------------------------------------------


def _group_rss_bytes(pgid: int) -> int:
    total = 0
    try:
        entries = os.listdir("/proc")
    except OSError:
        return total
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="strict") as fh:
                stat_text = fh.read(8192)
            fields = stat_text.rsplit(")", 1)[1].strip().split()
            if int(fields[2]) != pgid:
                continue
            with open(f"/proc/{pid}/status", "r", encoding="utf-8", errors="strict") as fh:
                status_text = fh.read(4096)
        except (FileNotFoundError, ProcessLookupError, PermissionError, IndexError, ValueError, OSError):
            continue
        for line in status_text.splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    total += int(parts[1]) * 1024
                break
    return total


# A capture's "current process groups" are read on demand rather than
# captured once -- this is what lets a group that appears *after* guarding
# already started (Playwright's own ffmpeg-linux muxer, spawned only once
# page.screencast.start() has run) still be sampled and, if needed,
# terminated, without the guard itself needing any special-cased knowledge
# of when that second group shows up.
PgidsProvider = Callable[[], list[int]]


async def _run_rss_guard(
    pgids_provider: PgidsProvider, ceiling_bytes: int, poll_interval: float, confirm_samples: int
) -> None:
    """Runs until cancelled by the caller, or until it terminates the
    capture's *current* set of process groups after `confirm_samples`
    consecutive breaching samples. `pgids_provider()` is re-evaluated on
    every poll, so a group that appears mid-capture (ffmpeg-linux) is
    picked up on the very next sample after it exists, and a group that
    already exited is dropped from the sum without being treated as a
    breach of anything.
    """
    breach_streak = 0
    while True:
        await asyncio.sleep(poll_interval)
        pgids = pgids_provider()
        if not pgids:
            return
        rss_bytes = sum(_group_rss_bytes(pgid) for pgid in pgids)
        if rss_bytes >= ceiling_bytes:
            breach_streak += 1
        else:
            breach_streak = 0
        if breach_streak >= confirm_samples:
            logger.warning(
                "browser_media RSS guard terminating process group(s) pgids=%s rss_bytes=%s ceiling_bytes=%s",
                pgids,
                rss_bytes,
                ceiling_bytes,
            )
            await _terminate_process_groups(pgids)
            return


async def _cancel_guard(guard_task: asyncio.Task) -> None:
    guard_task.cancel()
    with contextlib.suppress(Exception, asyncio.CancelledError):
        await asyncio.wait_for(guard_task, timeout=5.0)


async def _final_sweep(guard_state: dict[str, PgidsProvider]) -> None:
    """Best-effort, idempotent final termination sweep -- the outer safety
    net used after a whole-action timeout or unexpected exception, when the
    body function's own cleanup may not have had a chance to run (ADR SS9
    criterion 7/8: AC7 "leaving no orphaned child process running
    afterward"). Re-reads the provider's *current* set immediately before
    terminating -- not whatever set existed when guarding first started --
    so a group that appeared since (ffmpeg-linux) is still included here
    even if the RSS guard task itself never got to sample it.
    """
    provider = guard_state.get("pgids_provider")
    if provider is None:
        return
    pgids = provider()
    if pgids:
        with contextlib.suppress(Exception):
            await _terminate_process_groups(pgids)


async def _run_guarded(
    body: Callable[[dict[str, PgidsProvider]], Awaitable[bytes]],
    *,
    timeout_seconds: float,
) -> bytes:
    """Shared wall-clock bound + guaranteed final process-group sweep for
    all three actions. `body` must, as its very first act after it learns
    the OS process group(s) it owns, set `guard_state["pgids_provider"]` to
    a callable returning the capture's *current* set of owned process
    groups -- this is what lets the sweep below reach every process group
    the capture actually owns at sweep time, even if `body` is cancelled
    mid-flight by the timeout below, before its own internal cleanup gets
    to run, and even if a second group (ffmpeg-linux) appeared after the
    provider was first installed.
    """
    guard_state: dict[str, PgidsProvider] = {}
    try:
        return await asyncio.wait_for(body(guard_state), timeout=timeout_seconds)
    finally:
        await _final_sweep(guard_state)


# ---------------------------------------------------------------------------
# Chromium orchestration (ADR SS5.3/SS5.4)
# ---------------------------------------------------------------------------


def _direct_children(parent_pid: int) -> list[int]:
    children: list[int] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return children
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="strict") as fh:
                stat_text = fh.read(8192)
            fields = stat_text.rsplit(")", 1)[1].strip().split()
            ppid = int(fields[1])
        except (FileNotFoundError, ProcessLookupError, PermissionError, IndexError, ValueError, OSError):
            continue
        if ppid == parent_pid:
            children.append(pid)
    return children


def _supervised_pgids(driver_pid: int) -> list[int]:
    """The *current* set of process groups one capture owns: every direct
    child of the Playwright driver process that has detached into its own
    self-led process group (pgid == its own pid).

    Anchored on `driver_pid` -- this exact capture's own Playwright driver
    instance -- never on "any child of the backend process" or "any new
    process group on the system". That is what keeps an unrelated,
    concurrently running git/docker/agent-CLI subprocess elsewhere in this
    same backend process from ever being mistaken for part of this capture:
    those processes are not children of *this* driver_pid at all.

    Called fresh every time (by the RSS guard's own poll loop and by the
    final sweep), not cached -- this is the mechanism that picks up
    Playwright's own private `ffmpeg-linux` muxer (ADR SS2: `~/.cache/
    ms-playwright/ffmpeg-1011/ffmpeg-linux`, spawned only once
    page.screencast.start() has run, as a *second* direct child of the
    driver with its own separate self-led process group) without needing
    any special-cased knowledge of when screencast starts.
    """
    pgids: list[int] = []
    for child_pid in _direct_children(driver_pid):
        try:
            pgid = os.getpgid(child_pid)
        except ProcessLookupError:
            continue
        if pgid == child_pid:
            pgids.append(pgid)
    return pgids


async def _discover_chromium_pgid(driver_pid: int, *, timeout_seconds: float = 5.0) -> int:
    """Playwright's own high-level Python API never exposes the launched
    browser's OS pid (verified by reading the installed 1.62.0 package: the
    public `Browser`/`BrowserType` surface has no `.pid`-equivalent, and
    the Python API has no `launch_server()` -- that is a Node.js-only
    feature). What it does expose, and what this deliberately relies on
    instead, is the *driver* subprocess's own pid
    (`playwright._impl._connection.Connection._transport._proc.pid`, an
    internal but stable-enough attribute chain for this pinned dependency
    version -- pyproject.toml pins playwright==1.62.0 exactly, not a range,
    specifically because of this).

    This is the initial, fail-closed confirmation step only: it waits for
    exactly one supervised process group to exist (Chromium itself; no
    sibling has any reason to exist yet, since page.screencast.start() has
    not run at this point in _capture_with_chromium) before letting the
    capture proceed at all. It does not, by itself, need to account for
    every group the capture will ever own over its lifetime -- that is
    _supervised_pgids()'s own job, called again on every RSS-guard poll and
    at the final sweep, which is what actually stays current as additional
    groups (ffmpeg-linux) appear later.
    """
    deadline = time.monotonic() + timeout_seconds
    while True:
        pgids = _supervised_pgids(driver_pid)
        if len(pgids) == 1:
            return pgids[0]
        if time.monotonic() >= deadline:
            raise MediaCaptureProcessError(
                "Could not identify a bounded Chromium process group for the required resource guard."
            )
        await asyncio.sleep(0.05)


async def _capture_with_chromium(
    url: str,
    guard_state: dict[str, PgidsProvider],
    body: Callable[[Page], Awaitable[bytes]],
) -> bytes:
    async with async_playwright() as playwright:
        try:
            driver_pid = playwright._impl_obj._connection._transport._proc.pid
        except AttributeError as exc:
            raise MediaCaptureProcessError(
                "Could not access the Playwright driver process handle required for the mandatory resource guard."
            ) from exc

        browser = await playwright.chromium.launch(channel="chromium", timeout=_LAUNCH_TIMEOUT_MS)
        try:
            # Fail-closed exactly as before: confirm Chromium's own process
            # group can be identified before the capture proceeds at all.
            await _discover_chromium_pgid(driver_pid)
            # From here on, both the RSS guard and the final sweep re-derive
            # the capture's *current* set of process groups from driver_pid
            # on every use (via _supervised_pgids) instead of a single value
            # captured once here -- this is what covers Playwright's own
            # ffmpeg-linux muxer, which does not exist yet at this point and
            # only appears once capture_video's own body calls
            # page.screencast.start() below.
            guard_state["pgids_provider"] = lambda: _supervised_pgids(driver_pid)
            guard_task = asyncio.create_task(
                _run_rss_guard(
                    guard_state["pgids_provider"],
                    BROWSER_MEDIA_RSS_CEILING_BYTES,
                    BROWSER_MEDIA_RSS_POLL_INTERVAL_SECONDS,
                    BROWSER_MEDIA_RSS_CONFIRM_SAMPLES,
                )
            )
            try:
                page = await browser.new_page(
                    viewport={"width": CAPTURE_VIEWPORT_WIDTH, "height": CAPTURE_VIEWPORT_HEIGHT}
                )
                await page.goto(url, wait_until="load", timeout=_NAVIGATION_TIMEOUT_MS)
                return await body(page)
            finally:
                await _cancel_guard(guard_task)
        finally:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(browser.close(), timeout=5.0)


async def run_capture_screenshot(
    *,
    target: str,
    full_page: bool = False,
    timeout_seconds: float = CAPTURE_SCREENSHOT_TIMEOUT_SECONDS,
) -> tuple[ToolExecutionResult, bytes | None]:
    started_at = utc_now_iso()
    try:
        base_url = load_media_capture_base_url()
        url = resolve_capture_url(target, base_url)
    except (MediaCaptureConfigurationError, MediaCaptureTargetError) as exc:
        return _error_result("capture_screenshot", str(exc), started_at), None

    async def _body(page: Page) -> bytes:
        return await page.screenshot(full_page=full_page, type="png")

    try:
        async with _single_flight_slot():
            content = await _run_guarded(
                lambda guard_state: _capture_with_chromium(url, guard_state, _body),
                timeout_seconds=timeout_seconds,
            )
    except MediaCaptureBusyError as exc:
        return _error_result("capture_screenshot", str(exc), started_at), None
    except asyncio.TimeoutError:
        return _timeout_result("capture_screenshot", started_at), None
    except MediaCaptureProcessError as exc:
        return _error_result("capture_screenshot", str(exc), started_at), None
    except Exception:
        logger.exception("browser_media capture_screenshot failed")
        return _error_result("capture_screenshot", "Screenshot capture failed.", started_at), None

    return _ok_result("capture_screenshot", f"Captured screenshot at {CAPTURE_VIEWPORT_WIDTH}x{CAPTURE_VIEWPORT_HEIGHT}.", started_at), content


async def run_capture_video(
    *,
    target: str,
    # Not agent-reachable: CaptureVideoParams (tool_invocation_registry.py)
    # has no field that could ever override this. Exists only so this
    # function stays independently callable/testable without waiting the
    # full production duration every time, exactly like every other
    # Implementation-chosen default in this module.
    record_seconds: int = MAX_CAPTURE_VIDEO_SECONDS,
    timeout_seconds: float = CAPTURE_VIDEO_TIMEOUT_SECONDS,
) -> tuple[ToolExecutionResult, bytes | None]:
    started_at = utc_now_iso()
    try:
        base_url = load_media_capture_base_url()
        url = resolve_capture_url(target, base_url)
    except (MediaCaptureConfigurationError, MediaCaptureTargetError) as exc:
        return _error_result("capture_video", str(exc), started_at), None

    async def _body(page: Page) -> bytes:
        with tempfile.TemporaryDirectory(prefix="craftcore-browser-media-") as staging:
            output_path = Path(staging) / "capture.webm"
            await page.screencast.start(
                path=str(output_path), size={"width": CAPTURE_VIEWPORT_WIDTH, "height": CAPTURE_VIEWPORT_HEIGHT}
            )
            await asyncio.sleep(record_seconds)
            await page.screencast.stop()
            return output_path.read_bytes()

    try:
        async with _single_flight_slot():
            content = await _run_guarded(
                lambda guard_state: _capture_with_chromium(url, guard_state, _body),
                timeout_seconds=timeout_seconds,
            )
    except MediaCaptureBusyError as exc:
        return _error_result("capture_video", str(exc), started_at), None
    except asyncio.TimeoutError:
        return _timeout_result("capture_video", started_at), None
    except MediaCaptureProcessError as exc:
        return _error_result("capture_video", str(exc), started_at), None
    except Exception:
        logger.exception("browser_media capture_video failed")
        return _error_result("capture_video", "Video capture failed.", started_at), None

    return _ok_result("capture_video", f"Captured a {record_seconds}-second screen recording.", started_at), content


# ---------------------------------------------------------------------------
# ffmpeg orchestration (ADR SS5.6)
# ---------------------------------------------------------------------------


async def run_transcode_video(
    *,
    content: bytes,
    timeout_seconds: float = TRANSCODE_VIDEO_TIMEOUT_SECONDS,
) -> tuple[ToolExecutionResult, bytes | None]:
    started_at = utc_now_iso()
    ffmpeg_path = shutil.which("ffmpeg")
    if ffmpeg_path is None:
        return (
            _error_result(
                "transcode_video",
                "ffmpeg is not installed on this server; the operator must install it before transcode_video can run.",
                started_at,
            ),
            None,
        )

    async def _body(guard_state: dict[str, PgidsProvider]) -> bytes:
        with tempfile.TemporaryDirectory(prefix="craftcore-browser-media-") as staging:
            input_path = Path(staging) / "input.webm"
            output_path = Path(staging) / "output.mp4"
            input_path.write_bytes(content)
            # Fixed, non-configurable argv template (ADR SS5.6): no codec,
            # bitrate, filter, or any other ffmpeg-facing field is ever
            # agent-reachable. `-an`/`-c:a aac` note: page.screencast never
            # records audio, so every real input here is video-only;
            # `-c:a aac` is still included (rather than `-an`) so the fixed
            # profile matches the ADR's own stated "H.264/AAC-in-MP4"
            # description verbatim and degrades gracefully (ffmpeg's
            # default stream mapping simply omits audio when the input has
            # none) if a future, separately-decided capture path ever adds
            # one.
            argv = (
                ffmpeg_path,
                "-y",
                "-i",
                str(input_path),
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "23",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-movflags",
                "+faststart",
                str(output_path),
            )
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            # transcode_video's own ffmpeg is spawned directly by this
            # module (start_new_session=True above), never via Playwright,
            # and never spawns a sibling process group of its own -- a
            # single fixed pgid is the capture's *entire* owned set for its
            # whole lifetime here, so the provider is a constant, not a
            # re-scan (unlike _capture_with_chromium's own dynamic one).
            pgid = os.getpgid(process.pid)
            guard_state["pgids_provider"] = lambda: [pgid] if _process_group_alive(pgid) else []
            guard_task = asyncio.create_task(
                _run_rss_guard(
                    guard_state["pgids_provider"],
                    BROWSER_MEDIA_RSS_CEILING_BYTES,
                    BROWSER_MEDIA_RSS_POLL_INTERVAL_SECONDS,
                    BROWSER_MEDIA_RSS_CONFIRM_SAMPLES,
                )
            )
            try:
                _, stderr_bytes = await process.communicate()
            finally:
                await _cancel_guard(guard_task)

            if process.returncode != 0 or not output_path.is_file():
                stderr_text = stderr_bytes.decode(errors="replace")[-2000:]
                raise RuntimeError(f"ffmpeg exited with code {process.returncode}: {stderr_text}")
            return output_path.read_bytes()

    try:
        async with _single_flight_slot():
            content_out = await _run_guarded(_body, timeout_seconds=timeout_seconds)
    except MediaCaptureBusyError as exc:
        return _error_result("transcode_video", str(exc), started_at), None
    except asyncio.TimeoutError:
        return _timeout_result("transcode_video", started_at), None
    except Exception:
        logger.exception("browser_media transcode_video failed")
        return _error_result("transcode_video", "Video transcoding failed.", started_at), None

    return _ok_result("transcode_video", "Transcoded capture to video/mp4.", started_at), content_out


# ---------------------------------------------------------------------------
# ToolExecutionResult helpers
# ---------------------------------------------------------------------------


def _ok_result(action: BrowserMediaAction, message: str, started_at: str) -> ToolExecutionResult:
    return ToolExecutionResult(
        tool_id="browser_media",
        action=action,
        project_id="",
        workspace_id="",
        status="ok",
        exit_code=0,
        stdout=message,
        stderr="",
        truncated=False,
        started_at=started_at,
        finished_at=utc_now_iso(),
    )


def _error_result(action: BrowserMediaAction, message: str, started_at: str) -> ToolExecutionResult:
    return ToolExecutionResult(
        tool_id="browser_media",
        action=action,
        project_id="",
        workspace_id="",
        status="error",
        exit_code=None,
        stdout="",
        stderr=message,
        truncated=False,
        started_at=started_at,
        finished_at=utc_now_iso(),
    )


def _timeout_result(action: BrowserMediaAction, started_at: str) -> ToolExecutionResult:
    return ToolExecutionResult(
        tool_id="browser_media",
        action=action,
        project_id="",
        workspace_id="",
        status="timeout",
        exit_code=None,
        stdout="",
        stderr=f"browser_media {action} timed out.",
        truncated=False,
        started_at=started_at,
        finished_at=utc_now_iso(),
    )
