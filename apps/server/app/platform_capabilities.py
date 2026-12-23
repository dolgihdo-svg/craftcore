"""Platform Capabilities loader (docs/decisions/platform-capabilities-adr.md
SS4.2-SS4.4/SS8/SS10).

Reads and structurally validates the one canonical, read-only catalog of
what CraftCore can do *now*: `docs/platform-capabilities.json`. The file is
re-read and re-validated on every call -- no cache, no watcher -- so an edit
takes effect without a backend restart. A missing or malformed file raises
`PlatformCapabilitiesError`; the caller must turn that into a server error
and never serve partial data (an empty catalog would read as "nothing is
supported").

The catalog is descriptive only (ADR SS4.9): nothing here, and no caller,
may use it for an authorization, gateway, role, PEO, or routing decision.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[3]
PLATFORM_CAPABILITIES_PATH = _REPO_ROOT / "docs" / "platform-capabilities.json"

_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
_ACCESS_CHANNELS = frozenset({"ui", "mcp", "agent", "api"})
_DOMAIN_KEYS = frozenset({"id", "title", "capabilities"})
_CAPABILITY_REQUIRED_KEYS = frozenset({"id", "name", "description", "access"})
_CAPABILITY_KEYS = _CAPABILITY_REQUIRED_KEYS | {"limits"}


class PlatformCapabilitiesError(Exception):
    """The canonical catalog is missing or structurally invalid."""


class UnknownPlatformCapabilityDomain(KeyError):
    """No domain with the requested id exists in the catalog."""

    def __init__(self, domain_id: str, valid_domain_ids: list[str]) -> None:
        super().__init__(domain_id)
        self.domain_id = domain_id
        self.valid_domain_ids = valid_domain_ids


def _require_text(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PlatformCapabilitiesError(f"{where} must be a non-empty string.")
    return value


def _require_id(value: Any, where: str) -> str:
    text = _require_text(value, where)
    if not _ID_PATTERN.match(text):
        raise PlatformCapabilitiesError(f"{where} must be a snake_case identifier, got {text!r}.")
    return text


def _require_string_list(value: Any, where: str) -> None:
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise PlatformCapabilitiesError(f"{where} must be an array of non-empty strings.")


def _validate_capability(capability: Any, where: str) -> str:
    if not isinstance(capability, dict):
        raise PlatformCapabilitiesError(f"{where} must be an object.")
    missing = _CAPABILITY_REQUIRED_KEYS - capability.keys()
    if missing:
        raise PlatformCapabilitiesError(f"{where} is missing required field(s): {sorted(missing)}.")
    unknown = capability.keys() - _CAPABILITY_KEYS
    if unknown:
        raise PlatformCapabilitiesError(f"{where} has unsupported field(s): {sorted(unknown)}.")
    capability_id = _require_id(capability["id"], f"{where}.id")
    _require_text(capability["name"], f"{where}.name")
    _require_text(capability["description"], f"{where}.description")
    access = capability["access"]
    if not isinstance(access, dict) or not access:
        raise PlatformCapabilitiesError(f"{where}.access must be an object with at least one channel.")
    for channel, identifiers in access.items():
        if channel not in _ACCESS_CHANNELS:
            raise PlatformCapabilitiesError(
                f"{where}.access has unsupported channel {channel!r}; allowed: {sorted(_ACCESS_CHANNELS)}."
            )
        _require_string_list(identifiers, f"{where}.access.{channel}")
    if "limits" in capability:
        _require_string_list(capability["limits"], f"{where}.limits")
    return capability_id


def _validate_catalog(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, dict) or set(data.keys()) != {"domains"}:
        raise PlatformCapabilitiesError("Catalog root must be an object with exactly one field, 'domains'.")
    domains = data["domains"]
    if not isinstance(domains, list) or not domains:
        raise PlatformCapabilitiesError("'domains' must be a non-empty array.")
    seen_domain_ids: set[str] = set()
    for domain_index, domain in enumerate(domains):
        where = f"domains[{domain_index}]"
        if not isinstance(domain, dict) or domain.keys() != _DOMAIN_KEYS:
            raise PlatformCapabilitiesError(f"{where} must be an object with exactly {sorted(_DOMAIN_KEYS)}.")
        domain_id = _require_id(domain["id"], f"{where}.id")
        if domain_id in seen_domain_ids:
            raise PlatformCapabilitiesError(f"Duplicate domain id {domain_id!r}.")
        seen_domain_ids.add(domain_id)
        _require_text(domain["title"], f"{where}.title")
        capabilities = domain["capabilities"]
        if not isinstance(capabilities, list) or not capabilities:
            raise PlatformCapabilitiesError(f"{where}.capabilities must be a non-empty array.")
        seen_capability_ids: set[str] = set()
        for capability_index, capability in enumerate(capabilities):
            capability_id = _validate_capability(capability, f"{where}.capabilities[{capability_index}]")
            if capability_id in seen_capability_ids:
                raise PlatformCapabilitiesError(f"Duplicate capability id {capability_id!r} in domain {domain_id!r}.")
            seen_capability_ids.add(capability_id)
    return domains


def load_platform_capability_domains(path: Path | None = None) -> list[dict[str, Any]]:
    """Read and validate the canonical file; return its domains as in the file."""
    target = path if path is not None else PLATFORM_CAPABILITIES_PATH
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise PlatformCapabilitiesError("Platform capabilities catalog could not be read.") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise PlatformCapabilitiesError("Platform capabilities catalog is not valid JSON.") from exc
    return _validate_catalog(data)


def get_platform_capabilities_index(path: Path | None = None) -> dict[str, Any]:
    """ADR SS4.4 index: per domain `id`, `title`, and each capability's `id`/`name` only."""
    domains = load_platform_capability_domains(path)
    return {
        "domains": [
            {
                "id": domain["id"],
                "title": domain["title"],
                "capabilities": [
                    {"id": capability["id"], "name": capability["name"]} for capability in domain["capabilities"]
                ],
            }
            for domain in domains
        ]
    }


def get_platform_capability_domain(domain_id: str, path: Path | None = None) -> dict[str, Any]:
    """ADR SS4.4: one domain exactly as in the file, or `UnknownPlatformCapabilityDomain`."""
    domains = load_platform_capability_domains(path)
    for domain in domains:
        if domain["id"] == domain_id:
            return domain
    raise UnknownPlatformCapabilityDomain(domain_id, [domain["id"] for domain in domains])
