"""`msi` Instrument Tool policy (docs/decisions/agent-driven-project-build-
execution-adr.md, Accepted -- Revision 4, §6.3/§6.4).

The first-class `msi` Tool builds a Windows Installer package from
Project-owned WiX sources with the pinned, server-owned WiX environment
(the `craftcore-build-wine-wix` image Build already pins) over the shared
Isolated Tool Runner (`isolated_tool_runner.py`). This module holds ONLY what
is specific to `msi`:

- the Tool Runtime Spec row (image by digest, limits, `none` network,
  `WINEDEBUG=-all`);
- validation of the agent's `output` (§6.4);
- the deterministic selection of `*.wxs` sources from the SNAPSHOT (§6.4);
- the single fixed, server-owned WiX invocation (§6.4), no shell;
- the MSI (OLE compound file) signature sanity check.

External contract (§6.3): exactly `root` and `output`. There is no raw
command, no argv, no environment, no image, no network, no WiX flag, no
response file (`wix.rsp` is out of the contract, §6.4) and no Device-Agent
recipe here. Project-owned `.wxs`/`.wxi`, `<?include?>` and `<?define?>` are
Project configuration, never Tool argv.

Fixed invocation (§6.4), argv assembled by the server, working directory =
the snapshot root inside the container, fixed environment `WINEDEBUG=-all`
plus `LC_ALL=C.UTF-8` (see `MSI_RUNTIME_SPEC`):

    wine wix build <sorted *.wxs as Z:\\workspace\\root\\<name>>
        -arch x64 -pdbtype none -b Z:\\workspace\\root
        -o Z:\\workspace\\root\\<output with backslashes>

`Z:\\` paths are used because WiX, a Windows program, reads a leading `/` as
a switch. `-o` is always last and only ever taken from the validated
`output`. `x64` is this Tool's fixed V1 value, not a Device Agent convention.
"""

from __future__ import annotations

import re

from .container_runner_primitives import CRAFTCORE_WINE_WIX_ENVIRONMENT
from .isolated_tool_runner import (
    InstrumentToolDefinition,
    InstrumentToolError,
    InstrumentToolOutcome,
    SnapshotEntry,
    SnapshotLimits,
    ToolRuntimeSpec,
    run_instrument_tool,
)

MSI_TOOL_ID = "msi"
MSI_BUILD_ACTION = "build"
MSI_MIME_TYPE = "application/x-msi"

MSI_MAX_WXS_SOURCES = 32  # §6.4: "по умолчанию не более 32"
MSI_OUTPUT_MAX_COMPONENTS = 8
MSI_OUTPUT_MAX_COMPONENT_LENGTH = 64
MSI_OUTPUT_MAX_LENGTH = 200
MSI_RESULT_SIGNATURE = bytes.fromhex("D0CF11E0A1B11AE1")  # OLE compound file / MSI

# Where the snapshot tree lives inside the container and its Windows-style
# spelling for WiX (`Z:` is Wine's mapping of `/`).
MSI_CONTAINER_TREE_PATH = "/workspace/root"
_WINDOWS_TREE_PATH = "Z:\\workspace\\root"

_OUTPUT_COMPONENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# Wine build environment is shared with Build: the SAME pinned identity, so a
# re-pin in one place moves both, and no second copy of the digest exists.
# Limits are the proven Build values for this image (1 CPU / 1 GiB / 256
# pids) with a wall-clock timeout that stays inside the default in-Run
# execution window (`chat_execution_timeout`, 1800 s).
MSI_RUNTIME_SPEC = ToolRuntimeSpec(
    tool_id=MSI_TOOL_ID,
    image_reference=CRAFTCORE_WINE_WIX_ENVIRONMENT.image_reference,
    image_digest=CRAFTCORE_WINE_WIX_ENVIRONMENT.environment_digest,
    container_user=str(CRAFTCORE_WINE_WIX_ENVIRONMENT.container_user),
    cpu_limit="1.0",
    memory_limit="1g",
    pids_limit=256,
    timeout_seconds=15 * 60.0,
    network_mode="none",  # §6.7: dependencies are baked into the image
    # `LC_ALL=C.UTF-8` is required, not cosmetic: without a UTF-8 locale Wine
    # cannot map a non-ASCII Project file name (a `File/@Source` path or a
    # `.wxs` name) and WiX fails with WIX0103 "Cannot find the File file"
    # (verified against the pinned image while implementing this Tool -- the
    # ADR §11 open question about non-ASCII paths). Spaces need nothing.
    container_env={"WINEDEBUG": "-all", "LC_ALL": "C.UTF-8"},
    container_tree_path=MSI_CONTAINER_TREE_PATH,
    snapshot_limits=SnapshotLimits(),
    result_max_bytes=64 * 1024 * 1024,
    tree_max_bytes=512 * 1024 * 1024,
    case_insensitive_paths=True,  # Wine resolves names case-insensitively
)


def validate_msi_output(output: object) -> str:
    """§6.4 `output` validation: a `/`-separated relative path of 1-8
    components, each `[A-Za-z0-9._-]` and at most 64 characters, no `.`/`..`
    component, ending in `.msi` (exact case), total length at most 200.
    Returns the path unchanged. Existence in the input snapshot is checked
    by the runner, not here."""
    if not isinstance(output, str) or not output:
        raise InstrumentToolError("invalid_output", "output must be a non-empty relative path.")
    if len(output) > MSI_OUTPUT_MAX_LENGTH:
        raise InstrumentToolError("invalid_output", f"output must be at most {MSI_OUTPUT_MAX_LENGTH} characters.")
    components = output.split("/")
    if len(components) > MSI_OUTPUT_MAX_COMPONENTS:
        raise InstrumentToolError("invalid_output", f"output must have at most {MSI_OUTPUT_MAX_COMPONENTS} path components.")
    for component in components:
        if component in ("", ".", ".."):
            raise InstrumentToolError("invalid_output", "output must not contain empty, '.' or '..' components.")
        if len(component) > MSI_OUTPUT_MAX_COMPONENT_LENGTH:
            raise InstrumentToolError(
                "invalid_output", f"each output component must be at most {MSI_OUTPUT_MAX_COMPONENT_LENGTH} characters."
            )
        if not _OUTPUT_COMPONENT_RE.fullmatch(component):
            raise InstrumentToolError(
                "invalid_output", "output components may contain only letters, digits, '.', '_' and '-'."
            )
    if not output.endswith(".msi"):
        raise InstrumentToolError("invalid_output", "output must end with '.msi' (lowercase).")
    return output


def select_wxs_sources(entries: tuple[SnapshotEntry, ...]) -> tuple[str, ...]:
    """§6.4 deterministic source selection, from the SNAPSHOT: regular files
    directly under `root` (no recursion) whose name ends in `.wxs` (exact
    case), ordered by the byte order of their UTF-8 names. Zero is a refusal
    (`no_wix_sources`); more than the Spec limit is a refusal.

    Two conservative refusals that the ADR leaves to Implementation (§11:
    Wine is case-insensitive, and a file name is passed to a Windows
    program): two selected names that differ only in case, and a name
    containing a backslash or a control character."""
    names = sorted(
        (
            entry.path
            for entry in entries
            if entry.kind == "file" and "/" not in entry.path and entry.path.endswith(".wxs")
        ),
        key=lambda name: name.encode("utf-8"),
    )
    if not names:
        raise InstrumentToolError(
            "no_wix_sources", "root contains no '*.wxs' file directly inside it (no recursive discovery; extension is case-sensitive)."
        )
    if len(names) > MSI_MAX_WXS_SOURCES:
        raise InstrumentToolError(
            "too_many_wix_sources", f"root contains {len(names)} '*.wxs' files; at most {MSI_MAX_WXS_SOURCES} are supported."
        )
    for name in names:
        if "\\" in name or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name):
            raise InstrumentToolError("unsupported_wxs_name", f"a '.wxs' file name contains a backslash or control character: {name!r}.")
    folded: dict[str, str] = {}
    for name in names:
        key = name.casefold()
        if key in folded:
            raise InstrumentToolError(
                "wxs_case_collision",
                f"'.wxs' files {folded[key]!r} and {name!r} differ only in letter case, which Wine cannot distinguish.",
            )
        folded[key] = name
    return tuple(names)


def build_msi_command(entries: tuple[SnapshotEntry, ...], output: str) -> tuple[str, ...]:
    """The single fixed, server-owned WiX invocation (§6.4). No shell; `output`
    is the already-validated value and appears only after `-o`, which is
    always the last option."""
    sources = select_wxs_sources(entries)
    return (
        "wine",
        "wix",
        "build",
        *(f"{_WINDOWS_TREE_PATH}\\{name}" for name in sources),
        "-arch",
        "x64",
        "-pdbtype",
        "none",
        "-b",
        _WINDOWS_TREE_PATH,
        "-o",
        f"{_WINDOWS_TREE_PATH}\\{output.replace('/', chr(92))}",
    )


def validate_msi_result(content: bytes) -> str | None:
    """MSI format sanity (§6.4): non-empty with the OLE compound-file
    signature. Size bounds are enforced by the runner from the Spec."""
    if not content:
        return "the produced file is empty."
    if not content.startswith(MSI_RESULT_SIGNATURE):
        return "the produced file does not have the OLE/MSI signature."
    return None


MSI_TOOL_DEFINITION = InstrumentToolDefinition(
    tool_id=MSI_TOOL_ID,
    action=MSI_BUILD_ACTION,
    spec=MSI_RUNTIME_SPEC,
    result_mime_type=MSI_MIME_TYPE,
    validate_output=validate_msi_output,
    build_command=build_msi_command,
    validate_result=validate_msi_result,
)


async def run_msi_build(*, workspace_path: str, root: str, output: str) -> InstrumentToolOutcome:
    """Runs one `msi` attempt over the shared Isolated Tool Runner. The
    definition uses the module policy and installation image; no agent parameter can change
    the image, network, limits, command or environment."""
    return await run_instrument_tool(
        MSI_TOOL_DEFINITION, workspace_path=workspace_path, root=root, output=output,
        installation_toolchain="msi",
    )
