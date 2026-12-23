"""`apk` Instrument Tool policy (docs/decisions/agent-driven-project-build-
execution-adr.md -- Revision 6 §6.5/§6.17-§6.23, signing per Revision 7 §6.20).

The first-class `apk` Tool builds a debug Android APK from a Project-owned
Android/Gradle project with the pinned, server-owned Android environment over
the shared Isolated Tool Runner (`isolated_tool_runner.py`), **offline**:

    current Workspace -> snapshot -> trusted Android image -> local Gradle
    dependency material (read-only) -> `--network none` -> offline
    `assembleDebug` -> APK validation -> Artifact -> cleanup.

This module holds ONLY what is specific to `apk`:

- the Tool Runtime Spec row (image by digest, limits, `none` network,
  `--read-only` root + tmpfs, per-run writable `home/`, the read-only
  dependency material mounts, swap-less memory, OOM detection);
- validation of the agent's `output` (§6.5);
- the single fixed, server-owned Gradle invocation (§6.5), no shell;
- the bounded APK validation (§6.21): a ZIP pre-check over the bytes plus three
  short read-only container checks (`apksigner verify`, `aapt2 dump packagename`,
  `zipalign -c 4`);
- the bounded offline-failure diagnostics (§6.21).

External contract (§6.5): exactly `root` and `output`. There is no command,
argv, Gradle task, environment variable, image, network mode, URL, repository,
dependency-material path or signing path in `params`. The server owns all of it.

What this Tool deliberately does NOT do (ADR §6.20, §6.24): download or
acquire any dependency, open any network, create a PEO or a Grant, retry
online, mutate the dependency material, or manage Android signing (no keystore,
no expected certificate, no fingerprint comparison, no signingConfig rewrite).
Signing is whatever the Project's own Gradle configuration produces; CraftCore
only checks that the resulting signature is technically valid.
"""

from __future__ import annotations

import io
import re
import struct
import zipfile
from pathlib import Path

from .container_runner_primitives import REPO_ROOT
from .isolated_tool_runner import (
    InstrumentToolDefinition,
    InstrumentToolError,
    InstrumentToolOutcome,
    ReadOnlyMount,
    ResultCheck,
    ResultCheckLimits,
    SnapshotEntry,
    SnapshotLimits,
    ToolRuntimeSpec,
    run_instrument_tool,
)

APK_TOOL_ID = "apk"
APK_BUILD_ACTION = "build"
APK_MIME_TYPE = "application/vnd.android.package-archive"

APK_OUTPUT_MAX_COMPONENTS = 8
APK_OUTPUT_MAX_COMPONENT_LENGTH = 64
APK_OUTPUT_MAX_LENGTH = 200

# §6.21 step 2: bounds of the ZIP pre-check (the content of `output` is chosen
# by the Project, so a zip-bomb style archive must be refused cheaply).
APK_ZIP_MAX_ENTRIES = 20_000
APK_ZIP_MAX_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024
# Upper bound of the central directory we are willing to hand to `zipfile`
# (20 000 entries with generous names/extras); bounds memory before parsing.
_APK_ZIP_MAX_CENTRAL_DIRECTORY_BYTES = 32 * 1024 * 1024

# --- §6.17: the trusted Android environment (V1 baseline, image by digest) ---
# The image was validated by the Android APK Technical Validation and is
# re-tagged (not rebuilt) for production; its recipe is
# `apps/server/build_environments/craftcore_android/`. The digest -- never the
# tag -- pins which bytes run and is what provenance records.
ANDROID_IMAGE_REFERENCE = "craftcore-build-android:agp8.13-g8.14.5-jdk17-r1"
ANDROID_IMAGE_DIGEST = "sha256:30b522a2787912f54c8e226943246d6970127c5550e65e78035bc8f6e8e7cf6e"
ANDROID_CONTAINER_USER = "10002:10002"
ANDROID_GRADLE_VERSION = "8.14.5"
# `metadata-<N>` is defined by the pinned Gradle version (8.14.5 -> 2.107).
ANDROID_GRADLE_METADATA_DIRNAME = "metadata-2.107"
ANDROID_GRADLE_FILES_DIRNAME = "files-2.1"

# --- §6.18: the server-side, read-only local dependency material ---
# Server configuration, never a parameter of a Tool call; outside the
# Workspace, `.artifacts`, `tool_scratch` and `build_scratch`; invisible to the
# agent (the repository root is masked in its sandbox). Populated by the
# operator outside this Tool (§6.24); the Tool only ever reads it.
APK_DEPENDENCY_MATERIAL_ROOT = REPO_ROOT / "storage" / "tool_cache" / "gradle" / f"gradle-{ANDROID_GRADLE_VERSION}"

APK_CONTAINER_TREE_PATH = "/workspace/root"
APK_CONTAINER_HOME_PATH = "/workspace/home"
# `GRADLE_RO_DEP_CACHE` layout expected by Gradle: `<dir>/modules-2/{files-2.1,metadata-N}`.
APK_CONTAINER_RO_CACHE_PATH = "/gradle-ro-dep-cache"

# §6.5: server-owned Gradle settings, written to the per-run GRADLE_USER_HOME.
# The safety boundary is the container, the absence of a network and the cgroup
# limits -- not the precedence of these settings over a Project's own
# `gradle.properties` (a Project overriding the JVM arguments ends in a clean
# limit failure).
_GRADLE_PROPERTIES = "\n".join(
    (
        "org.gradle.jvmargs=-Xmx768m -XX:MaxMetaspaceSize=384m -Dfile.encoding=UTF-8",
        "org.gradle.workers.max=1",
        "org.gradle.parallel=false",
        "org.gradle.caching=false",
        "org.gradle.vfs.watch=false",
        "org.gradle.daemon=false",
        "android.builder.sdkDownload=false",
        "kotlin.compiler.execution.strategy=in-process",
        "",
    )
)

# The one fixed, server-owned Gradle intent (§6.5). `assembleDebug` is a
# server constant; there is no Gradle Wrapper and no agent-selected task.
APK_GRADLE_COMMAND = ("gradle", "--no-daemon", "--console=plain", "--offline", "assembleDebug")

MIB = 1024 * 1024


def _dependency_mounts(material_root: Path) -> tuple[ReadOnlyMount, ...]:
    return (
        ReadOnlyMount(
            host_path=material_root / ANDROID_GRADLE_FILES_DIRNAME,
            container_path=f"{APK_CONTAINER_RO_CACHE_PATH}/modules-2/{ANDROID_GRADLE_FILES_DIRNAME}",
        ),
        ReadOnlyMount(
            host_path=material_root / ANDROID_GRADLE_METADATA_DIRNAME,
            container_path=f"{APK_CONTAINER_RO_CACHE_PATH}/modules-2/{ANDROID_GRADLE_METADATA_DIRNAME}",
        ),
    )


# §6.22: measured V1 values (Technical Validation, §13.5).
APK_RUNTIME_SPEC = ToolRuntimeSpec(
    tool_id=APK_TOOL_ID,
    image_reference=ANDROID_IMAGE_REFERENCE,
    image_digest=ANDROID_IMAGE_DIGEST,
    container_user=ANDROID_CONTAINER_USER,
    cpu_limit="1.5",
    memory_limit="1536m",
    memory_swap="1536m",  # equal to `--memory`: no container swap
    pids_limit=512,
    timeout_seconds=900.0,  # < the 1800 s Run window (`chat_execution_timeout`)
    network_mode="none",  # §6.7: the only network mode there is
    container_env={
        "HOME": APK_CONTAINER_HOME_PATH,
        "GRADLE_USER_HOME": f"{APK_CONTAINER_HOME_PATH}/gradle",
        "ANDROID_USER_HOME": f"{APK_CONTAINER_HOME_PATH}/android",
        "GRADLE_RO_DEP_CACHE": APK_CONTAINER_RO_CACHE_PATH,
        # `ANDROID_HOME`/`ANDROID_SDK_ROOT` come from the image.
        "LC_ALL": "C.UTF-8",
    },
    container_tree_path=APK_CONTAINER_TREE_PATH,
    snapshot_limits=SnapshotLimits(),
    result_max_bytes=100 * MIB,
    tree_max_bytes=2 * 1024 * MIB,  # whole per-run writable state: `tree/` + `home/`
    min_free_disk_bytes=2 * 1024 * MIB,
    min_available_ram_bytes=1792 * MIB,  # memory limit + 256 MiB
    read_only_rootfs=True,
    tmpfs=("/tmp:rw,size=512m",),
    home_container_path=APK_CONTAINER_HOME_PATH,
    home_dirs=("gradle", "android"),
    home_files={"gradle/gradle.properties": _GRADLE_PROPERTIES},
    readonly_mounts=_dependency_mounts(APK_DEPENDENCY_MATERIAL_ROOT),
    readonly_mounts_error_code="dependency_material_unavailable",
    detect_oom=True,
    result_check=ResultCheckLimits(file_name="result.apk"),
)


# ---------------------------------------------------------------------------
# `output` (§6.5)
# ---------------------------------------------------------------------------

_OUTPUT_COMPONENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def validate_apk_output(output: object) -> str:
    """§6.5 `output` validation, purely lexical and before any file-system
    access: a `/`-separated relative path of 1-8 components, each
    `[A-Za-z0-9._-]` and at most 64 characters, no `.`/`..` component, ending
    in `.apk` (exact case), total length at most 200. Returns the path
    unchanged. Existence in the input snapshot is checked by the runner."""
    if not isinstance(output, str) or not output:
        raise InstrumentToolError("invalid_output", "output must be a non-empty relative path.")
    if len(output) > APK_OUTPUT_MAX_LENGTH:
        raise InstrumentToolError("invalid_output", f"output must be at most {APK_OUTPUT_MAX_LENGTH} characters.")
    components = output.split("/")
    if len(components) > APK_OUTPUT_MAX_COMPONENTS:
        raise InstrumentToolError("invalid_output", f"output must have at most {APK_OUTPUT_MAX_COMPONENTS} path components.")
    for component in components:
        if component in ("", ".", ".."):
            raise InstrumentToolError("invalid_output", "output must not contain empty, '.' or '..' components.")
        if len(component) > APK_OUTPUT_MAX_COMPONENT_LENGTH:
            raise InstrumentToolError(
                "invalid_output", f"each output component must be at most {APK_OUTPUT_MAX_COMPONENT_LENGTH} characters."
            )
        if not _OUTPUT_COMPONENT_RE.fullmatch(component):
            raise InstrumentToolError(
                "invalid_output", "output components may contain only letters, digits, '.', '_' and '-'."
            )
    if not output.endswith(".apk"):
        raise InstrumentToolError("invalid_output", "output must end with '.apk' (lowercase).")
    return output


def build_apk_command(entries: tuple[SnapshotEntry, ...], output: str) -> tuple[str, ...]:
    """The single fixed, server-owned Gradle invocation (§6.5). Nothing from the
    snapshot or from `output` enters the argv: what is built is `assembleDebug`,
    where the APK lands is only checked afterwards, at `output`."""
    return APK_GRADLE_COMMAND


# ---------------------------------------------------------------------------
# APK validation (§6.21)
# ---------------------------------------------------------------------------


def _zip_directory_counts(content: bytes) -> tuple[int, int] | None:
    """(entry count, central directory size) from the End of Central Directory
    record (and its ZIP64 counterpart when needed), read without building any
    per-entry object, or None when no usable record is found."""
    tail_start = max(0, len(content) - (22 + 0xFFFF))
    index = content.rfind(b"PK\x05\x06", tail_start)
    if index < 0 or index + 22 > len(content):
        return None
    _sig, _disk, _cd_disk, _entries_disk, entries_total, cd_size, cd_offset, _comment = struct.unpack(
        "<4sHHHHIIH", content[index : index + 22]
    )
    if entries_total == 0xFFFF or cd_size == 0xFFFFFFFF or cd_offset == 0xFFFFFFFF:
        locator = index - 20
        if locator < 0 or content[locator : locator + 4] != b"PK\x06\x07":
            return None
        _sig, _disk, record_offset, _disks = struct.unpack("<4sIQI", content[locator : locator + 20])
        if record_offset + 56 > len(content) or content[record_offset : record_offset + 4] != b"PK\x06\x06":
            return None
        (_sig, _size, _made, _needed, _d, _cd_d, _entries_d, entries_total, cd_size, _offset) = struct.unpack(
            "<4sQHHIIQQQQ", content[record_offset : record_offset + 56]
        )
    return entries_total, cd_size


def validate_apk_zip(content: bytes) -> str | None:
    """§6.21 steps 1-2 over the SAME bytes that are hashed and registered:
    non-empty, a well-formed ZIP central directory, at most 20 000 entries, a
    declared uncompressed total of at most 1 GiB, and an `AndroidManifest.xml`
    entry. Returns a problem text (already prefixed with the step) or None.
    Nothing is decompressed."""
    if not content:
        return "step precheck: the produced file is empty."
    counts = _zip_directory_counts(content)
    if counts is None:
        return "step precheck: the produced file is not a ZIP archive (no usable end-of-central-directory record)."
    entries, directory_bytes = counts
    if entries > APK_ZIP_MAX_ENTRIES:
        return f"step precheck: the archive declares {entries} entries; at most {APK_ZIP_MAX_ENTRIES} are accepted."
    if directory_bytes > _APK_ZIP_MAX_CENTRAL_DIRECTORY_BYTES:
        return "step precheck: the archive's central directory is unreasonably large."
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            infos = archive.infolist()
    except Exception:  # noqa: BLE001 -- hostile input: any parser failure is "not a valid ZIP"
        return "step precheck: the produced file is not a valid ZIP archive."
    if len(infos) > APK_ZIP_MAX_ENTRIES:
        return f"step precheck: the archive has {len(infos)} entries; at most {APK_ZIP_MAX_ENTRIES} are accepted."
    if sum(info.file_size for info in infos) > APK_ZIP_MAX_UNCOMPRESSED_BYTES:
        return "step precheck: the archive declares more than 1 GiB of uncompressed data."
    if not any(info.filename == "AndroidManifest.xml" for info in infos):
        return "step precheck: the archive has no AndroidManifest.xml entry."
    return None


_SIGNATURE_SCHEME_RE = re.compile(r"^Verified using (v[0-9.]+) scheme[^:\n]*:\s*(true|false)\s*$", re.MULTILINE)
_PACKAGE_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+")


def _evaluate_signature(exit_code: int | None, stdout: str, stderr: str) -> str | None:
    """Technical validity of the signature only (§6.20/§6.21): a successful
    exit and at least one verified signature scheme. WHICH certificate signed
    the APK is deliberately neither read nor compared."""
    if exit_code != 0:
        return f"`apksigner verify` exited with code {exit_code}; the APK signature is invalid, damaged or could not be verified."
    if not any(verdict == "true" for _scheme, verdict in _SIGNATURE_SCHEME_RE.findall(stdout)):
        return "`apksigner verify` did not report any verified signature scheme."
    return None


def _evaluate_package_name(exit_code: int | None, stdout: str, stderr: str) -> str | None:
    if exit_code != 0:
        return f"`aapt2 dump packagename` exited with code {exit_code}."
    if not _PACKAGE_NAME_RE.fullmatch(stdout.strip()):
        return "`aapt2 dump packagename` reported no valid package name."
    return None


def _evaluate_alignment(exit_code: int | None, stdout: str, stderr: str) -> str | None:
    if exit_code != 0:
        return f"`zipalign -c 4` exited with code {exit_code}; the APK is not 4-byte aligned."
    return None


APK_RESULT_CHECKS = (
    ResultCheck(
        name="signature",
        build_command=lambda path: ("apksigner", "verify", "--verbose", path),
        evaluate=_evaluate_signature,
    ),
    ResultCheck(
        name="package_name",
        build_command=lambda path: ("aapt2", "dump", "packagename", path),
        evaluate=_evaluate_package_name,
    ),
    ResultCheck(
        name="alignment",
        build_command=lambda path: ("zipalign", "-c", "4", path),
        evaluate=_evaluate_alignment,
    ),
)


# ---------------------------------------------------------------------------
# Offline failure diagnostics (§6.21)
# ---------------------------------------------------------------------------

_OFFLINE_SIGNALS = (
    ("plugin_not_found", re.compile(r"Plugin \[id: '[^']*'[^\]]*\] was not found in any of the following sources")),
    ("no_cached_version_offline", re.compile(r"No cached version (?:of [^\n]*)?available for offline mode")),
    ("could_not_resolve", re.compile(r"Could not resolve ")),
)

_OFFLINE_EXPLANATION = (
    "Gradle could not resolve a dependency without a network; the local dependency material may not "
    "contain it; the Tool did not use and will not use the network. From this output alone a genuinely "
    "missing dependency cannot be reliably told apart from a wrong or non-existent version or a Project "
    "configuration error: the signals above only mean that the output contains a message of that kind. "
    "Report the coordinates named in the Gradle output to the operator and stop; after the operator has "
    "prepared the material outside this workflow, `apk/build` can be invoked again."
)


def describe_apk_failure(stdout_tail: str, stderr_tail: str) -> str:
    """Bounded diagnostics appended to `[tool_failed]` (§6.21). The two fact
    lines are always true of a failure that got as far as Gradle (the material
    check passed and the container has no network); the offline signals and the
    explanation appear only when the Gradle output contains such a message.
    Never decides the status and never opens a network."""
    text = f"{stdout_tail}\n{stderr_tail}"
    lines = ["network: none", "dependency_material: present"]
    signals = [name for name, pattern in _OFFLINE_SIGNALS if pattern.search(text)]
    if signals:
        lines.append(f"offline_signals: {' | '.join(signals)}")
        lines.append(_OFFLINE_EXPLANATION)
    return "\n".join(lines)


APK_TOOL_DEFINITION = InstrumentToolDefinition(
    tool_id=APK_TOOL_ID,
    action=APK_BUILD_ACTION,
    spec=APK_RUNTIME_SPEC,
    result_mime_type=APK_MIME_TYPE,
    validate_output=validate_apk_output,
    build_command=build_apk_command,
    validate_result=validate_apk_zip,
    result_checks=APK_RESULT_CHECKS,
    result_failure_code="apk_validation_failed",
    describe_failure=describe_apk_failure,
)


async def run_apk_build(*, workspace_path: str, root: str, output: str) -> InstrumentToolOutcome:
    """Runs one `apk` attempt over the shared Isolated Tool Runner. The
    definition uses the module policy and installation image; no agent parameter can change
    the image, network, limits, command, environment, dependency material or
    signing."""
    return await run_instrument_tool(
        APK_TOOL_DEFINITION, workspace_path=workspace_path, root=root, output=output,
        installation_toolchain="apk",
    )
