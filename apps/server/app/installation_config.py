"""Public Distribution ADR §5.7.1 S-8/S-9, §7.2 and §7.10.

Installation-owned configuration, not an edition switch. Public service templates
must set CRAFTCORE_INSTALL_STATE_FILE to their selected protected state file.
Without it the existing private defaults remain unchanged. Import has no I/O.
A7 owns writing the state atomically after verification; consumers only read it.
"""
from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

INSTALL_STATE_FILE_ENV = "CRAFTCORE_INSTALL_STATE_FILE"
UNIT_PREFIX_ENV = "CRAFTCORE_SYSTEMD_UNIT_PREFIX"
_MAX_STATE_BYTES = 16 * 1024 * 1024
_PUBLIC_RELEASES_ROOT = Path("/opt/craftcore/releases")
_RELEASE_VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
_IMAGE_REFERENCE = re.compile(r"[a-z0-9]+(?:[._:/-][a-z0-9]+)*(?::[A-Za-z0-9_][A-Za-z0-9_.-]*)?")
_IMAGE_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


class InstallationConfigurationError(RuntimeError):
    """Fail closed without disclosing file contents or parser exceptions."""


@dataclass(frozen=True)
class InstallationLayout:
    state_file: Path | None
    unit_prefix: str
    secret_paths: tuple[Path, ...]
    product_root: Path
    agent_state_root: Path


def installation_layout() -> InstallationLayout:
    raw = os.environ.get(INSTALL_STATE_FILE_ENV)
    state_file = None
    if raw is not None:
        candidate = Path(raw)
        if (not raw or not candidate.is_absolute() or ".." in candidate.parts
                or candidate.as_posix() != raw or any(ord(ch) < 32 for ch in raw)
                or candidate.name != "install-state.json"):
            raise InstallationConfigurationError("CRAFTCORE_INSTALL_STATE_FILE must be an absolute install-state.json path.")
        # Keep lexical paths here: resolve/overlap checks belong to confinement;
        # the state reader rejects symlinks before opening any bytes.
        state_file = candidate
    prefix = os.environ.get(UNIT_PREFIX_ENV, "craftcore-" if state_file else "ai-platform-")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*-", prefix):
        raise InstallationConfigurationError("Invalid CRAFTCORE_SYSTEMD_UNIT_PREFIX; a literal unit prefix ending in '-' is required.")
    secrets = (Path("/etc/craftcore"),)
    backup_root = Path("/var/backups/craftcore")
    if state_file is not None and state_file.exists():
        state = _read_state(state_file)
        if state["schema"] in (2,3):
            paths = state["settings"]["paths"]
            secrets = (Path(paths["config"]),)
            backup_root = Path(paths["backups"])
    if state_file is not None:
        # The JSON Project/Workspace registry is installation state too. Keep it
        # in a narrow protected directory, never in the immutable release or
        # directly under the broadly host-readable state parent.
        secrets += (state_file.parent / "mcp", state_file, backup_root,
                    state_file.parent / "platform", state_file.parent / "telegram-mtproto",
                    state_file.parent / "upgrade", state_file.parent / "telegram-mtproto.stage",
                    state_file.parent / "lifecycle")
    # Both root-service editions keep generated OAuth tokens here. This path
    # must be masked from same-UID Product Runs even without install-state.
    token_state_root = Path("/var/lib") / prefix.removesuffix("-") / "mcp"
    if token_state_root not in secrets:
        secrets += (token_state_root,)
    return InstallationLayout(
        state_file=state_file,
        unit_prefix=prefix,
        secret_paths=secrets,
        product_root=state_file.parent / "products" if state_file else Path("/opt/craftcore-products"),
        agent_state_root=state_file.parent / "agent-state" if state_file else Path("/opt/craftcore-agent-state"),
    )


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _read_owned_json(path: Path, *, private: bool = False) -> dict:
    try:
        # An install-state is trusted installation input, never Workspace data.
        # Refuse aliases, special files, oversized data and writable/unowned
        # inputs. Check parent ownership too, so a file cannot be substituted.
        for parent in path.parents:
            st = parent.lstat()
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0:
                raise ValueError("unsafe parent")
            if st.st_mode & 0o022 and not (st.st_mode & stat.S_ISVTX):
                raise ValueError("writable parent")
            if private and parent == path.parent and (stat.S_IMODE(st.st_mode) != 0o700 or st.st_gid != 0):
                raise ValueError("unsafe evidence directory")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            st = os.fstat(stream.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022 or st.st_nlink != 1:
                raise ValueError("unsafe state file")
            if private and (stat.S_IMODE(st.st_mode) != 0o600 or st.st_gid != 0):
                raise ValueError("unsafe evidence file")
            if st.st_size > _MAX_STATE_BYTES:
                raise ValueError("oversized state")
            data = stream.read(_MAX_STATE_BYTES + 1)
            if len(data) > _MAX_STATE_BYTES:
                raise ValueError("oversized state")
        state = json.loads(data, object_pairs_hook=_unique_object)
        if not isinstance(state, dict):
            raise ValueError("invalid metadata")
        return state
    except (OSError, ValueError, UnicodeError, RecursionError):
        raise InstallationConfigurationError("Installation metadata is missing, unsafe or invalid; run craftcore doctor.") from None


def _validate_application(value):
    from urllib.parse import urlsplit
    if not isinstance(value, dict) or set(value) != {"chat_execution_timeout_seconds", "telegram_target_chat_id", "wordpress_base_url", "wordpress_username"}:
        raise ValueError('Unknown or missing application setting; credentials belong in Vault.')
    timeout = value['chat_execution_timeout_seconds']
    if type(timeout) is not int or not 60 <= timeout <= 86400:
        raise ValueError('Chat execution timeout must be an integer from 60 to 86400.')
    target = value['telegram_target_chat_id']
    if target is not None and (not isinstance(target, str) or not re.fullmatch(r'(?:-?[0-9]+|@[A-Za-z0-9_]{5,32})', target)):
        raise ValueError('Invalid operator Telegram destination.')
    address, username = value['wordpress_base_url'], value['wordpress_username']
    if (address is None) != (username is None):
        raise ValueError('WordPress URL and username must both be set or both null.')
    if address is not None:
        if not isinstance(address, str) or len(address) > 4096 or any(ord(c) < 33 or ord(c) == 127 or not c.isprintable() for c in address):
            raise ValueError('Invalid WordPress HTTPS URL.')
        try:
            parsed = urlsplit(address)
            port = parsed.port
        except ValueError:
            raise ValueError('Invalid WordPress HTTPS URL.') from None
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment or '\\' in address):
            raise ValueError('WordPress requires an absolute HTTPS URL without credentials, query or fragment.')
        if not isinstance(username, str) or not 1 <= len(username) <= 128 or not username.isprintable():
            raise ValueError('Invalid WordPress username.')
    return value


def _read_state(path: Path, *, prospective_bytes: bytes | None = None) -> dict:
    try:
        if prospective_bytes is None:
            state = _read_owned_json(path)
        else:
            if not isinstance(prospective_bytes,bytes) or len(prospective_bytes)>_MAX_STATE_BYTES:
                raise ValueError("invalid prospective state")
            state = json.loads(prospective_bytes,object_pairs_hook=_unique_object)
            if not isinstance(state,dict):raise ValueError("invalid prospective state")
        if type(state.get("schema")) is not int or state["schema"] not in (1,2,3):
            raise ValueError("unsupported schema")
        if not isinstance(state.get("toolchains"), dict):
            raise ValueError("invalid toolchains")
        if state["schema"] in (2,3):
            if any(state.get(key) is not None for key in ("directory_intent","settings_reload_old")):
                raise ValueError("configuration publication is unsettled")
            intent = state.get("configuration_intent")
            if intent is not None and (state["schema"] != 3 or not isinstance(intent,dict)
                    or intent.get("phase") != "startup" or intent.get("desired") != state.get("settings")
                    or intent.get("desired_revision") != state.get("config_revision")
                    or intent.get("command_pending") is not None):
                raise ValueError("configuration publication is unsettled")
            restored = state.get("restore_intent")
            if restored is not None and (not isinstance(restored,dict) or restored.get("phase") != "startup"
                    or restored.get("target_instance") != state.get("instance")
                    or restored.get("desired_settings") != state.get("settings")):
                raise ValueError("Restore publication is unsettled")
            if prospective_bytes is None and _read_owned_json(path, private=True) != state:
                raise ValueError("changed state")
            settings = state.get("settings")
            if not isinstance(settings,dict) or set(settings) != ({"ports","paths","application"} if state["schema"] == 3 else {"ports","paths"}):
                raise ValueError("invalid initial settings")
            if state["schema"] == 3:
                application = _validate_application(settings["application"])
                if (type(state.get("config_revision")) is not int or state["config_revision"] < 1
                        or not isinstance(application, dict)
                        or set(application) != {"chat_execution_timeout_seconds", "telegram_target_chat_id", "wordpress_base_url", "wordpress_username"}
                        or type(application["chat_execution_timeout_seconds"]) is not int
                        or not 60 <= application["chat_execution_timeout_seconds"] <= 86400):
                    raise ValueError("invalid application configuration")
            paths,ports=settings["paths"],settings["ports"]
            if not isinstance(paths,dict) or set(paths) != {"root","config","state","backups","launcher"}:
                raise ValueError("invalid configured paths")
            if not isinstance(ports,dict) or set(ports) != {"web","backend","mcp","mcp_proxy","postgres"}:
                raise ValueError("invalid configured ports")
            if any(type(value) is not int or not 1024 <= value <= 65535 for value in ports.values()):
                raise ValueError("invalid configured endpoint")
            selected=[]
            for raw in paths.values():
                if not isinstance(raw,str) or not re.fullmatch(r"/[A-Za-z0-9_./-]+",raw):
                    raise ValueError("invalid configured path")
                candidate=Path(raw)
                if str(candidate) != raw or raw == "/" or ".." in candidate.parts or any(candidate == other or candidate in other.parents or other in candidate.parents for other in selected):
                    raise ValueError("overlapping configured paths")
                selected.append(candidate)
            if Path(paths["state"]) != path.parent or state.get("postgres_port") != ports["postgres"]:
                raise ValueError("configured state identity mismatch")
        elif "settings" in state:
            raise ValueError("settings require the new reader contract")
        return state
    except (OSError, ValueError, UnicodeError, RecursionError, InstallationConfigurationError):
        raise InstallationConfigurationError("Installation state is missing, unsafe or invalid; run craftcore doctor and repair the installation state.") from None


def retained_mtproto_roots(layout: InstallationLayout) -> tuple[Path, ...]:
    """Only the retained U/R source, never an arbitrary metadata-supplied mask.

    The release marker survives subsequent switches in install-state. Existing
    relocation completion/intent is also recognized, so losing just one record
    cannot silently turn a retained secret into an ordinary host-readable path.
    No session bytes are opened and no state is written here.
    """
    if layout.state_file is None:
        return ()
    try:
        state = _read_state(layout.state_file)
        evidence = layout.state_file.parent / "upgrade"
        record = evidence / "mtproto-relocation.json"
        intent = evidence / "mtproto-relocation.intent.json"
        pending = evidence / "mtproto-relocation.next.json"
        stage = layout.state_file.parent / "telegram-mtproto.stage"
        if any(p.exists() or p.is_symlink() for p in (pending, stage)):
            raise ValueError("incomplete relocation")
        marked = "mtproto_retained_release" in state
        has_evidence = any(p.exists() or p.is_symlink() for p in (record, intent))
        if not has_evidence:
            if marked and state["mtproto_retained_release"] is None and state.get("mtproto_layout") == "persistent-v1":
                return ()  # explicit fresh-install declaration, not missing history
            if not marked and state.get("mtproto_layout") != "persistent-v1":
                return ()  # active legacy root is already protected
            raise ValueError("missing retained-location evidence")
        if state.get("mtproto_layout") != "persistent-v1":
            raise ValueError("inconsistent session authority")
        data = _read_owned_json(record, private=True)
        version = data.get("source_version")
        if (not isinstance(version, str) or len(version) > 128 or not _RELEASE_VERSION.fullmatch(version)
                or (marked and state["mtproto_retained_release"] != version)
                or type(data.get("format")) is not int or data["format"] != 1
                or data.get("status") != "completed" or data.get("one_way") is not True
                or data.get("destination") != str(layout.state_file.parent / "telegram-mtproto")
                or not isinstance(data.get("source_inventory"), dict)
                or data["source_identity"]["release"]["version"] != version):
            raise ValueError("inconsistent retained identity")
        releases = Path(state["settings"]["paths"]["root"])/"releases" if state["schema"] in (2,3) else _PUBLIC_RELEASES_ROOT
        root = releases / version / "apps/server/.telegram_mtproto_session"
        if data.get("source") != str(root) or root.resolve() != root:
            raise ValueError("untrusted retained path")
        # Absence is valid only for an originally absent/empty session. The
        # lexical root is still protected against Workspace adoption/future use.
        protected_root = root
        for parent in (root, *root.parents):
            try:
                st = parent.lstat()
            except FileNotFoundError:
                if parent == root and not data["source_inventory"]:
                    # No legacy directory existed: mask its validated existing
                    # server parent so bwrap never creates a mountpoint on the
                    # read-only host, and prospective Workspace adoption is denied.
                    protected_root = root.parent
                    continue
                raise
            if (not stat.S_ISDIR(st.st_mode) or st.st_uid != 0
                    or (st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX)
                    or (parent == root and (stat.S_IMODE(st.st_mode) != 0o700 or st.st_gid != 0))):
                raise ValueError("unsafe retained path")
        return (protected_root,)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        raise InstallationConfigurationError("Retained MTProto protection cannot be established; run craftcore doctor and inspect protected relocation evidence.") from None


def toolchain_image(component: str, *, fallback_reference: str, fallback_digest: str) -> tuple[str, str]:
    """Resolve once per attempt; absence of explicit installation configuration
    is the only legacy fallback. No toolchain I/O happens on module import.
    Extra A7 metadata (recipe/tools/checksums/date) is not execution authority.
    """
    if component not in {"apk", "msi"}:
        raise InstallationConfigurationError("Unknown installation toolchain component.")
    path = installation_layout().state_file
    if path is None:
        return fallback_reference, fallback_digest
    entry = _read_state(path)["toolchains"].get(component)
    if entry is None:
        raise InstallationConfigurationError(f"{component.upper()} toolchain is not installed; run craftcore toolchain install {component}.")
    if not isinstance(entry, dict):
        raise InstallationConfigurationError("Invalid installed toolchain identity; run craftcore doctor.")
    reference, digest = entry.get("image_reference"), entry.get("image_digest")
    if not isinstance(reference, str) or not _IMAGE_REFERENCE.fullmatch(reference) or len(reference) > 255:
        raise InstallationConfigurationError("Invalid installed toolchain image reference; run craftcore doctor.")
    if not isinstance(digest, str) or not _IMAGE_DIGEST.fullmatch(digest):
        raise InstallationConfigurationError("Invalid installed toolchain image digest; run craftcore doctor.")
    return reference, digest


def installed_mtproto_root() -> Path | None:
    """U/R R1 installed authority only; absence of install context is legacy.

    No filesystem writes, app initialization or legacy fallback after selection.
    """
    path = installation_layout().state_file
    if path is None:
        return None
    state = _read_state(path)
    if state.get("mtproto_layout") != "persistent-v1":
        raise InstallationConfigurationError("Installed MTProto session layout is not persistence-aware; use the verified offline upgrade prerequisite.")
    root = path.parent / "telegram-mtproto"
    for parent in (root, *root.parents):
        st = parent.lstat()
        if (not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or st.st_gid != 0
                or st.st_mode & 0o022 or (parent == root and stat.S_IMODE(st.st_mode) != 0o700)):
            raise InstallationConfigurationError("Unsafe installed session boundary; no fallback or repair.")
    return root
