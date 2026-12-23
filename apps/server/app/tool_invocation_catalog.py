"""Agent-facing Tool Invocation catalog: the shared mechanical helper that
tells a chat agent *which* `tool_id`/`action` pairs are actually registered
and declarable right now, and what each one's own `params` contract
requires -- completing a gap in the already-accepted Agent Tool Invocation
Foundation, not revising it.

Discovery basis: an agent declared
`browser_media/capture_video` correctly in one turn, then, asked in the next
turn to send the produced Artifacts via Telegram, replied "Инструмент
Telegram в текущем сеансе недоступен" even though `telegram_bot/send_artifact`
was already registered, configured, and reachable. `tool_invocation_
declaration.py`'s own `augment_prompt()` only ever taught the agent the
*generic* ```toolinvocation``` block syntax -- never which `tool_id`/`action`
pairs exist -- so the agent had no way to know the action existed at all.
This module closes exactly that gap: an agent-facing description of the
currently registered actions, composed into the prompt the same way every
other `augment_prompt_with_*` helper already is.

A subsequent observation after this module first shipped: once the agent
could see the catalog, it
declared `{"tool_id": "telegram_bot/send_artifact", "action": "send_artifact",
...}` and was rejected `Unregistered tool_id/action` -- because `_describe_one()`
originally rendered each entry as a single visual token (`telegram_bot/
send_artifact`), while the declaration protocol
(`tool_invocation_declaration.py::augment_prompt()`) requires `tool_id` and
`action` as two separate JSON field values. The agent copied the whole visual
token into the `tool_id` field. `_describe_one()` now renders each field as
its own labeled `tool_id="..."` / `action="..."` pair -- the same `key="value"`
shape `workspace_artifact_catalog.py` already uses safely for `artifact_id`/
`filename`/etc. -- and the accompanying instruction says so explicitly, so
there is no longer a single joined token for the agent to copy verbatim.

No second, independently maintained copy of any Tool's contract is
introduced here. Every line `describe_registered_actions()` produces is
generated directly from `ToolInvocationRegistry.list_specs()` -- the exact
same `ToolInvocationActionSpec` entries `process_tool_invocation_batch()`
(tool_invocation_execution.py) already validates a declared entry against --
and each entry's own Pydantic `params_model`, introspected via
`model_json_schema()`, never hand-transcribed. If a params model ever
changes, this catalog changes with it automatically; there is nothing here
to keep in sync by hand.

Per agent-tool-invocation-foundation-adr.md SS6 ("The Tool Invocation
declaration protocol module -- a shared mechanical helper, not a new domain
entity"), this module is the same kind of shared mechanical helper as
`tool_invocation_declaration.py` itself: Execution (Run/Task)-adjacent
prompt-composition machinery, not a new domain concept, no new persistence,
no new execution path. It does not import, extend, or duplicate
`tool_invocation_declaration.py`'s own structural-parsing responsibility --
that module remains solely responsible for parsing a declared reply, exactly
as documented there; this module is solely responsible for describing, in
the prompt sent *before* the agent replies, what may legally be declared.
"""

from __future__ import annotations

from typing import Any

from .apk_tool_execution import APK_TOOL_ID
from .msi_tool_execution import MSI_TOOL_ID
from .tool_invocation_registry import ToolInvocationActionSpec, ToolInvocationRegistry, tool_invocation_registry
from .tool_registry import DEVICE_OPS_TOOL_ID, SERVER_OPS_TOOL_ID

# Boundary semantics explained once, generically, and reused for every
# action of that boundary -- never a Telegram-specific (or any other
# Tool-specific) hand-written explanation. `external`'s own PEO/Approve
# wording mirrors telegram-outbound-delivery-phase1-adr.md SS5.4/SS5.8
# without repeating Telegram's own name.
_BOUNDARY_NOTE: dict[str, str] = {
    "internal": (
        "executes immediately when declared, producing only a new Workspace Artifact or a "
        "read-only result inside this platform -- no separate human approval step"
    ),
    "external": (
        "never executes immediately: declaring it only prepares a Pending External Operation that "
        "a human must explicitly Approve before any external delivery happens; the destination is "
        "fixed by server configuration and can never be set through params"
    ),
}

# Telegram Bot Completion Notification ADR SS5.15: the one action whose
# approval policy is `trusted_operator_notification` is described
# truthfully -- it executes immediately, without a Pending External
# Operation and without pausing the turn. Derived from
# `spec.approval`, not hand-attached to a Tool name.
_TRUSTED_NOTIFICATION_NOTE = (
    "executes immediately when declared, delivering one short informational "
    "notification to the fixed operator-owned destination set by server configuration (never use it "
    "to announce task completion: the platform delivers that notification itself); it does "
    "NOT create a Pending External Operation and does NOT pause the turn for human approval -- "
    "declare at most one such entry per turn, and a turn declaring more than one is rejected in "
    "its entirety"
)

# Managed-Machine Governance and Device Connections
# (docs/decisions/managed-machine-governance-and-device-connections-adr.md)
# SS5.23/SS5.34: the one approval policy that executes an in-plan step
# inline against the Run's Device destination, with no per-step approval,
# within an already-approved managed-machine plan. Derived from
# `spec.approval`, never hand-attached to a Tool name.
_WITHIN_APPROVED_PLAN_NOTE = (
    "declarable ONLY while an approved managed-machine plan is active for this Chat Run; it "
    "executes inline through the one Device resolved for this Run, within the approved plan's "
    "semantic scope, with no separate per-step human approval; it requires an explicit "
    "managed-machine execution context (a resolved Run-scoped Device destination) or it is "
    "rejected fail-closed before any effect"
)

# Managed-Machine Governance and Device Connections
# (docs/decisions/managed-machine-governance-and-device-connections-adr.md)
# SS5.22/SS5.32 + apps/device-agent/internal/diagnose/diagnose.go:
# `device_ops/read_diagnose` runs ONE direct, read-only diagnostic
# executable on the Device -- it is NOT a shell. The Device Agent is the
# fail-closed authority and rejects the command BEFORE starting any OS
# process unless its leader is on a closed per-OS allowlist and every
# argument is on that command's closed read-only grammar. Real Windows E2E
# proved the gap this note closes: four `read_diagnose` attempts, all
# `result_status=error`, because the model emitted ordinary
# PowerShell/`cmd /c` syntax the Device Agent correctly refused ("it
# contains a shell metacharacter" / "\"cmd\" is not on the read-only
# allowlist"). The catalog must therefore tell the model the closed
# contract explicitly.
#
# DRIFT NOTE: the command names below duplicate the closed allowlists in
# diagnose.go (`allowedCommands()` / `posixCommands`). diagnose.go is the
# single source of truth and stays fail-closed; this list is advisory,
# model-facing prose only. `apps/server/tests/test_tool_invocation_catalog.py`
# pins the exact strings so any future divergence from the Device Agent's
# surface is caught here, and the Go side is pinned by
# `apps/device-agent/internal/diagnose/diagnose_test.go`.
_READ_DIAGNOSE_WINDOWS_COMMANDS: tuple[str, ...] = (
    "whoami",
    "systeminfo",
    "tasklist",
    "driverquery",
    "getmac",
)
_READ_DIAGNOSE_POSIX_COMMANDS: tuple[str, ...] = (
    "uname",
    "id",
    "whoami",
    "uptime",
    "nproc",
    "arch",
    "free",
    "vmstat",
    "w",
    "lscpu",
    "df",
    "lsblk",
    "getconf",
    "ps",
)
_READ_DIAGNOSE_MACOS_EXTRA_COMMANDS: tuple[str, ...] = ("sw_vers",)

_DEVICE_OPS_READ_DIAGNOSE_NOTE = (
    "executes a READ-ONLY Device diagnosis immediately when declared -- no separate human "
    "approval step; requires an explicit managed-machine execution context or it is rejected "
    "fail-closed before any effect. `command` MUST be ONE single, direct diagnostic command "
    "that the Device runs with NO shell: no pipelines, no `|`, no `>`/`<` redirection, no "
    "`;`/`&&`/`||` chaining, no `$(...)`/backtick command substitution, no `powershell`/`pwsh`/"
    "`Get-CimInstance` wrapper and no `cmd /c` wrapper. Any shell metacharacter, or a leading "
    "command that is not on the closed allowlist below, is rejected by the Device Agent before "
    "any process starts. Accepted commands -- Windows: "
    + ", ".join(_READ_DIAGNOSE_WINDOWS_COMMANDS)
    + "; Linux/POSIX: "
    + ", ".join(_READ_DIAGNOSE_POSIX_COMMANDS)
    + "; macOS: the Linux/POSIX set plus "
    + ", ".join(_READ_DIAGNOSE_MACOS_EXTRA_COMMANDS)
    + ". Only genuinely read-only flags of those commands are accepted (for example `systeminfo "
    "/fo list`, `tasklist /v`, `df -h`, `uname -a`); any argument that would change state, loop "
    "forever, or connect to another machine (`/s /u /p`) is rejected. To determine the installed "
    "Windows version/build, declare a direct `systeminfo` command -- never PowerShell, never "
    "`cmd`."
)

# Managed-Machine Governance and Device Connections
# (docs/decisions/managed-machine-governance-and-device-connections-adr.md)
# SS5.21b/SS5.22: a `device_ops` external `human_peo` action (propose_plan
# / revise_plan) is still Approve-gated, but -- unlike every other external
# Tool -- its destination is neither operator-configured Tool state nor an
# agent-declared param: it is the one Device already resolved for this
# Chat Run (SS5.21b). Without such a Device this Run cannot declare
# device_ops at all (SS5.21a backstop).
_DEVICE_OPS_HUMAN_PEO_NOTE = (
    "never executes immediately: declaring it only prepares a Pending External Operation that a "
    "human must explicitly Approve; it targets the one Device already resolved for this Chat Run "
    "(never a params-supplied or operator-configured destination), and it requires an explicit "
    "managed-machine execution context or it is rejected fail-closed before any effect"
)


# Agent-Driven Project Build Execution ADR §6.3/§6.4/§6.8: the agent-facing
# contract of the first-class `msi` Instrument Tool. The ONLY place the
# agent learns what `root` and `output` mean; the params themselves are still
# derived from the registered params_model. It states what the Tool does NOT
# take, because the agent must put build logic into Project files, not into
# params.
_MSI_BUILD_NOTE = (
    "builds ONE Windows Installer .msi from WiX sources that YOU have already written into the "
    "Project Workspace, and registers it as a new Workspace Artifact; it executes immediately when "
    "declared, in a disposable network-less container, with no separate human approval. `root` is a "
    "relative directory inside this Workspace (use \".\" for the whole Workspace; no absolute path, "
    "no \"..\", no symbolic links). The Tool compiles every `*.wxs` file found DIRECTLY inside "
    "`root` (no recursion, lowercase extension, at most 32) with a fixed, server-owned WiX command "
    "and 64-bit output. `output` is the relative path, under `root`, of the .msi the build creates: "
    "1-8 components of letters, digits, '.', '_' or '-', ending in \".msi\", and it must NOT already "
    "exist. All package logic belongs in your `.wxs` files; share values through `<?define?>` and "
    "`<?include?>` of `.wxi` files inside `root` -- there is no way to pass command-line options, "
    "defines, extensions, response files, environment variables, images or network settings, and "
    "they are never accepted. The input is a snapshot of the CURRENT Workspace state (uncommitted "
    "files included); no Git commit is required or created. On failure no Artifact is created and "
    "you receive the tail of the tool output so you can fix the Project and retry"
)


# Agent-Driven Project Build Execution ADR Revision 6 §6.5: the agent-facing
# contract of the first-class `apk` Instrument Tool. The only place the agent
# learns the environment's limits; the params themselves are still derived from
# the registered params_model. It states what the Tool does NOT take and what it
# cannot do (no network, no dependency download, no signing management).
_APK_BUILD_NOTE = (
    "builds ONE debug Android .apk from an Android/Gradle project that YOU have already written into "
    "the Project Workspace, and registers it as a new Workspace Artifact; it executes immediately when "
    "declared, in a disposable container WITHOUT any network, with no separate human approval. `root` "
    "is a relative directory inside this Workspace holding the Gradle project (use \".\" for the whole "
    "Workspace; no absolute path, no \"..\", no symbolic links). The Tool runs a fixed, server-owned "
    "`gradle --no-daemon --offline assembleDebug`; there is no way to choose a Gradle task, pass "
    "options, environment variables, an image, a repository, a URL or any network setting, and none "
    "is accepted. The Gradle Wrapper is ignored (Gradle is installed in the image). `output` is the "
    "relative path, under `root`, of the .apk the build creates (typically "
    "\"app/build/outputs/apk/debug/app-debug.apk\"): 1-8 components of letters, digits, '.', '_' or "
    "'-', ending in \".apk\", and it must NOT already exist -- do not keep generated `build/` "
    "directories in the Workspace. Environment: Android Gradle Plugin 8.x compatible with Gradle "
    "8.14.5 (verified: 8.13.2; AGP 9.x is not supported), JDK 17, the only installed Android platform "
    "is android-35 (`compileSdk 35`) with Build Tools 35.0.0; do not write `local.properties`. "
    "Repositories in the Project must be only `google()`, `mavenCentral()` and `gradlePluginPortal()` "
    "in their usual form. THE BUILD CAN USE ONLY DEPENDENCIES ALREADY PRESENT IN THE SERVER'S LOCAL, "
    "READ-ONLY DEPENDENCY MATERIAL, whose content you cannot see or change. If a dependency or plugin "
    "is missing the build fails; you can NOT download or add it, and must not try to work around this "
    "through this Tool: report the missing coordinates from the Gradle output to the operator and stop "
    "(Gradle usually names only the first missing dependency; the operator prepares the material "
    "outside this workflow, after which the Tool can be invoked again). Signing is whatever your "
    "Project's own Gradle configuration produces (by default a fresh debug key per build); the Tool "
    "only checks that the APK signature is technically valid (`apksigner verify`), plus `aapt2` and "
    "`zipalign` checks, and does not manage keys, does not require a particular certificate and does "
    "not guarantee that two separately built APKs can be installed over one another. Release "
    "signing, AAB, installing or running the APK are not supported. The input is a snapshot of the "
    "CURRENT Workspace state (uncommitted files included); no Git commit is required or created. On "
    "failure no Artifact is created and you receive the tail of the Gradle output so you can fix the "
    "Project and retry"
)


def describe_registered_actions(registry: ToolInvocationRegistry = tool_invocation_registry) -> str:
    """One line per currently-registered `(tool_id, action)`, each derived
    directly from that action's own `ToolInvocationActionSpec` -- never a
    hand-maintained second copy of any Tool's contract.
    """
    return "\n".join(_describe_one(spec) for spec in registry.list_specs())


_SERVER_OPS_WITHIN_APPROVED_PLAN_NOTE = (
    "declarable ONLY while an approved Server Target plan is active for this Chat Run; it executes "
    "inline through the one operator_owned Server Target resolved for this Run (over SSH/SFTP, "
    "performed by the trusted backend -- credentials are never exposed to you), within the "
    "approved plan's semantic scope and allowed_remote_roots, with no separate per-step human "
    "approval. A bare SSH Server Target has NO local capability enforcer: your command is never "
    "classified, and generic server_ops V1 does NOT authorize any operation whose intended effect "
    "is destruction or removal of remote stored data. put_file writes/replaces the CONTENT of one "
    "validated regular file under an approved allowed_remote_root -- it never deletes, unlinks, "
    "truncates-for-cleanup, or creates parent directories. Requires a resolved Run-scoped Server "
    "Target or it is rejected fail-closed before any effect"
)
_SERVER_OPS_DELETE_PATH_NOTE = (
    "declarable ONLY while an approved Server Target plan is active for this Chat Run AND the "
    "declared path/kind/recursive EXACTLY matches one proposed_deletions entry already approved "
    "in that plan's PEO -- the ONLY governed Server Target deletion mechanism; it executes inline "
    "through the one operator_owned Server Target resolved for this Run (over SFTP, performed by "
    "the trusted backend), with no separate per-step human approval for an in-scope declaration. "
    "An approved kind=\"directory\", recursive=true entry authorizes its whole structurally "
    "contained subtree in ONE declaration -- no per-descendant approval. execute_step and put_file "
    "NEVER authorize deletion, rotation, or truncation-as-cleanup. Any path/kind/recursive not "
    "literally present in the approved proposed_deletions is rejected fail-closed before any "
    "effect; expanding the scope requires revise_plan and a new PEO. Requires a resolved "
    "Run-scoped Server Target or it is rejected fail-closed before any effect"
)
_SERVER_OPS_HUMAN_PEO_NOTE = (
    "never executes immediately: declaring it only prepares a Pending External Operation that a "
    "human must explicitly Approve; it targets the one operator_owned Server Target already "
    "resolved for this Chat Run (never a params-supplied or operator-configured destination), and "
    "it requires an explicit managed-machine execution context or it is rejected fail-closed "
    "before any effect"
)
_SERVER_OPS_RECORD_VERIFICATION_NOTE = (
    "records an already-established verification outcome for this Server Target Run when declared "
    "-- no PEO, no separate approval, NOTHING is dispatched to the Server Target, no SSH/SFTP is "
    "performed, and it does not perform verification; requires an explicit managed-machine "
    "execution context or it is rejected fail-closed before any effect"
)


def _describe_one(spec: ToolInvocationActionSpec) -> str:
    if spec.tool_id == MSI_TOOL_ID:
        boundary_note = _MSI_BUILD_NOTE
    elif spec.tool_id == APK_TOOL_ID:
        boundary_note = _APK_BUILD_NOTE
    elif spec.tool_id == SERVER_OPS_TOOL_ID and spec.action == "delete_path":
        boundary_note = _SERVER_OPS_DELETE_PATH_NOTE
    elif spec.approval == "within_approved_plan" and spec.tool_id == SERVER_OPS_TOOL_ID:
        boundary_note = _SERVER_OPS_WITHIN_APPROVED_PLAN_NOTE
    elif spec.tool_id == SERVER_OPS_TOOL_ID and spec.action == "record_verification":
        boundary_note = _SERVER_OPS_RECORD_VERIFICATION_NOTE
    elif spec.tool_id == SERVER_OPS_TOOL_ID and spec.boundary == "external":
        boundary_note = _SERVER_OPS_HUMAN_PEO_NOTE
    elif spec.approval == "trusted_operator_notification":
        boundary_note = _TRUSTED_NOTIFICATION_NOTE
    elif spec.approval == "within_approved_plan":
        boundary_note = _WITHIN_APPROVED_PLAN_NOTE
    elif spec.tool_id == DEVICE_OPS_TOOL_ID and spec.boundary == "external":
        boundary_note = _DEVICE_OPS_HUMAN_PEO_NOTE
    elif spec.tool_id == DEVICE_OPS_TOOL_ID and spec.action == "record_verification":
        # ADR SS5.33.10c: internal, no PEO, no external effect, no Device
        # dispatch. It only records the applicable VERIFICATION phase
        # outcome to Device Operation History.
        boundary_note = (
            "records the outcome of the applicable verification phase to Device Operation History "
            "when declared -- no PEO, no separate approval, NOTHING is dispatched to the Device and "
            "no command is executed; it does not perform verification; requires an explicit "
            "managed-machine execution context or it is rejected fail-closed before any effect"
        )
    elif spec.tool_id == DEVICE_OPS_TOOL_ID and spec.action == "read_diagnose":
        boundary_note = _DEVICE_OPS_READ_DIAGNOSE_NOTE
    elif spec.tool_id == DEVICE_OPS_TOOL_ID:
        boundary_note = (
            "executes a READ-ONLY Device diagnosis when declared -- no separate human approval "
            "step; requires an explicit managed-machine execution context or it is rejected "
            "fail-closed before any effect"
        )
    else:
        boundary_note = _BOUNDARY_NOTE.get(spec.boundary, spec.boundary)
    # Two separately labeled `key="value"` fields, never a single `tool_id/
    # action` joined token -- a joined token is exactly what a real Chat Run
    # once copied verbatim into the declared `tool_id` field, producing an
    # `Unregistered tool_id/action` rejection (see module docstring, second
    # Discovery basis).
    return (
        f'- tool_id="{spec.tool_id}" action="{spec.action}" ({boundary_note}) -- '
        f"params: {_describe_params(spec.params_model)}"
    )


def _enum_values(field_schema: dict[str, Any]) -> list[Any] | None:
    """Generic: if a generated field JSON Schema constrains the value to a
    fixed set (a Pydantic `Literal`), return those allowed values --
    whether the `enum` sits directly on the field schema or inside an
    `anyOf`/`oneOf` branch (the `Literal[...] | None` shape). Returns None
    for any field with no such constraint, so ordinary fields render
    exactly as before.
    """
    direct = field_schema.get("enum")
    if isinstance(direct, list):
        return direct
    for combinator in ("anyOf", "oneOf"):
        branches = field_schema.get(combinator)
        if not isinstance(branches, list):
            continue
        collected: list[Any] = []
        for branch in branches:
            if isinstance(branch, dict) and isinstance(branch.get("enum"), list):
                collected.extend(branch["enum"])
        if collected:
            return collected
    return None


def _array_item_enum_values(field_schema: dict[str, Any]) -> list[Any] | None:
    """Generic: for an `array` field whose element schema constrains each
    item to a fixed set (a Pydantic `list[Literal[...]]` / `list[<StrEnum>]`,
    e.g. `capability_scope: list[DeviceOpsCapabilityGroup]`), return the
    allowed ITEM values. Returns None for `list[str]` and any array whose
    items carry no closed vocabulary, so ordinary free-text lists
    (`planned_actions`, `will_affect`, ...) render exactly as before.
    """
    items = field_schema.get("items")
    if not isinstance(items, dict):
        return None
    return _enum_values(items)


def _describe_params(params_model: type[Any]) -> str:
    schema = params_model.model_json_schema()
    properties = schema.get("properties", {})
    if not properties:
        return "{} (no fields)"
    required = set(schema.get("required", ()))
    fields: list[str] = []
    for name, field_schema in properties.items():
        field_type = field_schema.get("type", "string")
        state = "required" if name in required else "optional"
        entry = f'"{name}": {field_type}, {state}'
        enum_values = _enum_values(field_schema)
        if enum_values is not None:
            # A nullable Literal still exposes its real allowed string
            # values; JSON `null` itself is not rendered as an ordinary
            # semantic selector.
            allowed = ", ".join(f'"{value}"' for value in enum_values if value is not None)
            entry += f", one of [{allowed}]"
        elif field_type == "array":
            item_enum_values = _array_item_enum_values(field_schema)
            if item_enum_values is not None:
                # An array whose ITEMS use a closed vocabulary -- the model
                # must be told the per-item allowed values, not left to
                # invent free-text strings that pass the flat-array parser
                # but fail the registered per-action schema.
                allowed = ", ".join(
                    f'"{value}"' for value in item_enum_values if value is not None
                )
                entry += f", each one of [{allowed}]"
        fields.append(entry)
    return "{" + ", ".join(fields) + "}"


def instruction_text(*, registry: ToolInvocationRegistry = tool_invocation_registry) -> str | None:
    """The static, code-version-stable Tool catalog instruction (shared with
    the Stable Instruction Set renderer). None if nothing is registered,
    which never happens in practice today.
    """
    catalog = describe_registered_actions(registry)
    if not catalog:
        return None
    instruction = (
        "The following registered actions are declarable in the ```toolinvocation``` block above "
        "for this Chat Run right now. Never declare a tool_id/action pair that is not listed here, "
        "and never tell the user a capability is unavailable if it is listed here -- it is "
        "available:\n"
        f"{catalog}\n"
        "Each line's `tool_id=\"...\"` and `action=\"...\"` are two separate, independent values -- "
        "copy each quoted value into the declared entry's same-named JSON field exactly as shown. "
        "Never combine them into a single field, never insert a `/` or any other separator between "
        "them, and never copy the whole line's text into one field.\n"
        "`artifact_id`, where a params field above names it, always refers to an existing "
        "Workspace Artifact's id -- never a filename. Obtain it either from a same-batch "
        '"$<n>.artifact_id" correlation reference to an earlier entry in this same declared list, '
        "or from an id you already reliably know from this conversation. If the user names an "
        "Artifact only by filename and you do not already know its artifact_id, do not guess or "
        "invent one -- ask the user to identify or select the specific Artifact instead.\n"
        "`recipient_user_id`, where a params field above names it, always refers to a numeric "
        "Telegram user id already confirmed as a current private contact -- never guess or invent "
        "one. Obtain it either from a same-batch \"$<n>.telegram_user_id\" correlation reference to "
        "an earlier lookup_recipient entry's unique result in this same declared list, or from an id "
        "you already reliably know from this conversation."
    )
    return instruction


def augment_prompt(prompt: str, *, registry: ToolInvocationRegistry = tool_invocation_registry) -> str:
    """Composed into each runner's prompt the same way every other
    `augment_prompt_with_*` helper already is (e.g.
    `augment_prompt_with_outcome(augment_prompt_with_tool_invocation(...))`).
    No-op (returns `prompt` unchanged) if nothing is registered, which never
    happens in practice today but keeps this helper honest if it ever did.
    """
    instruction = instruction_text(registry=registry)
    if instruction is None:
        return prompt
    return f"{prompt}\n\n{instruction}"
