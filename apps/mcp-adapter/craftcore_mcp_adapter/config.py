"""Per-adapter-instance configuration.

Per docs/decisions/craftcore-mcp-integration-phase1-adr.md SS5.5/SS6: one
adapter instance is bound, at process launch, to exactly one CraftCore
Workspace for Class U consumers. Stdio reads its launch environment;
Remote MCP reads the protected backend snapshot. Phase 15 Class T explicit
targets and Class C durable owners remain authoritative for their operations.
"""

from __future__ import annotations

import os
import ipaddress
import re
from urllib.parse import urlsplit
from dataclasses import dataclass
from pathlib import Path

PROJECT_ID_ENV_VAR = "CRAFTCORE_MCP_PROJECT_ID"
WORKSPACE_ID_ENV_VAR = "CRAFTCORE_MCP_WORKSPACE_ID"
BACKEND_URL_ENV_VAR = "CRAFTCORE_BACKEND_URL"
DEFAULT_BACKEND_URL = "http://127.0.0.1:8000"

@dataclass(frozen=True)
class AdapterConfig:
    project_id: str
    workspace_id: str
    backend_url: str


def load_config(env: dict[str, str] | None = None) -> AdapterConfig:
    """Read the fixed Workspace binding and backend location from the
    process environment. Raises RuntimeError, before any MCP handshake
    happens, if the required Workspace identity is missing -- there is no
    default project_id/workspace_id, since defaulting would silently pick
    a Workspace the operator did not choose.
    """
    source = env if env is not None else os.environ

    project_id = source.get(PROJECT_ID_ENV_VAR, "").strip()
    workspace_id = source.get(WORKSPACE_ID_ENV_VAR, "").strip()
    backend_url = source.get(BACKEND_URL_ENV_VAR, DEFAULT_BACKEND_URL).strip() or DEFAULT_BACKEND_URL

    missing = [
        name
        for name, value in (
            (PROJECT_ID_ENV_VAR, project_id),
            (WORKSPACE_ID_ENV_VAR, workspace_id),
        )
        if not value
    ]
    if missing:
        raise RuntimeError(
            "CraftCore MCP adapter is missing required configuration: "
            + ", ".join(missing)
            + ". Each adapter instance must be configured, at process launch, "
            "for exactly one CraftCore Workspace (project_id, workspace_id) -- "
            "see docs/decisions/craftcore-mcp-integration-phase1-adr.md SS5.5 "
            "and apps/mcp-adapter/README.md."
        )

    return AdapterConfig(
        project_id=project_id,
        workspace_id=workspace_id,
        backend_url=backend_url.rstrip("/"),
    )



# Remote static fields come exclusively from the backend's protected snapshot.
# These technical installation settings are never selected by Settings input.
REMOTE_HOST="127.0.0.1"
DEFAULT_REMOTE_PORT=8001
REMOTE_PORT_ENV_VAR="CRAFTCORE_MCP_REMOTE_PORT"
OAUTH_STATE_FILE_ENV_VAR="CRAFTCORE_MCP_OAUTH_STATE_FILE"
BOOTSTRAP_SOCKET_ENV_VAR="CRAFTCORE_MCP_BOOTSTRAP_SOCKET"
MCP_SECRET_KEYS=("mcp_oauth_chatgpt_client_secret","mcp_oauth_claude_client_secret",
                 "mcp_oauth_authorize_passphrase","mcp_remote_bearer_token")

@dataclass(frozen=True,repr=False)
class OAuthClientConfig:
    client_id:str
    client_secret:str
    redirect_uris:tuple[str,...]

@dataclass(frozen=True,repr=False)
class OAuthConfig:
    claude_client:OAuthClientConfig
    chatgpt_client:OAuthClientConfig
    authorize_passphrase:str
    public_url:str
    state_file:str
    contexts:dict

@dataclass(frozen=True,repr=False)
class RemoteAdapterConfig:
    adapter:AdapterConfig
    bearer_token:str
    port:int
    oauth:OAuthConfig


def config_from_snapshot(snapshot,source):
    try:
        if (not isinstance(snapshot,dict) or set(snapshot)!={"schema_version","profile","revision","lineage","generations","secret_versions","secrets"}
                or type(snapshot["schema_version"]) is not int or snapshot["schema_version"]!=1
                or type(snapshot["revision"]) is not int or snapshot["revision"]<0
                or not isinstance(snapshot["lineage"],str) or not 1<=len(snapshot["lineage"])<=128):
            raise ValueError
        p=snapshot["profile"]
        s=snapshot["secrets"]
        g=snapshot["generations"]
        v=snapshot["secret_versions"]
        fields={"public_url","project_id","workspace_id","chatgpt_client_id","chatgpt_redirect_uris","claude_client_id","claude_redirect_uris"}
        if not isinstance(p,dict) or set(p)!=fields or not isinstance(s,dict) or set(s)!=set(MCP_SECRET_KEYS):
            raise ValueError
        if set(g)!={"chatgpt","claude"} or any(type(n) is not int or n<0 for n in g.values()):
            raise ValueError
        if set(v)!=set(MCP_SECRET_KEYS) or any(type(n) is not int or n<1 for n in v.values()):
            raise ValueError
        if any(not isinstance(value,str) or not value.strip() or len(value)>16384 or set(value.strip())<={"*","•"} or any(ord(c)<32 or ord(c)==127 for c in value) for value in s.values()) or len(set(s.values()))!=4:
            raise ValueError
        if any(not isinstance(p[k],str) or not 1<=len(p[k])<=2048 for k in fields if not k.endswith("_redirect_uris")):
            raise ValueError
        origin=validate_public_oauth_url(p["public_url"])
        if p["chatgpt_client_id"]==p["claude_client_id"]:
            raise ValueError
        clients={}
        contexts={}
        for slot in ("chatgpt","claude"):
            uris=p[slot+"_redirect_uris"]
            if not isinstance(uris,list) or not 1<=len(uris)<=16:
                raise ValueError
            for uri in uris:
                if not isinstance(uri,str) or not 1<=len(uri)<=2048 or any(c.isspace() or ord(c)<32 or c in "*#\\" for c in uri):
                    raise ValueError
                u=urlsplit(uri)
                validate_public_oauth_url("https://"+u.netloc)
                if u.scheme!="https" or u.username or u.password:
                    raise ValueError
            cid=p[slot+"_client_id"]
            clients[slot]=OAuthClientConfig(cid,s["mcp_oauth_"+slot+"_client_secret"],tuple(uris))
            contexts[cid]={"slot":slot,"client_id":cid,"lineage":snapshot["lineage"],"generation":g[slot],
                           "origin":origin,"resource":origin+"/mcp","project_id":p["project_id"],"workspace_id":p["workspace_id"]}
        port=int(source.get(REMOTE_PORT_ENV_VAR,str(DEFAULT_REMOTE_PORT)))
        state=source[OAUTH_STATE_FILE_ENV_VAR]
        if not 1<=port<=65535 or not Path(state).is_absolute():
            raise ValueError
        return RemoteAdapterConfig(AdapterConfig(p["project_id"],p["workspace_id"],source.get(BACKEND_URL_ENV_VAR,DEFAULT_BACKEND_URL).rstrip("/")),
            s["mcp_remote_bearer_token"],port,OAuthConfig(clients["claude"],clients["chatgpt"],
            s["mcp_oauth_authorize_passphrase"],origin,state,contexts))
    except (ValueError,TypeError,KeyError,AttributeError):
        raise RuntimeError("MCP bootstrap configuration is incomplete or invalid.") from None


def load_remote_config(env=None):
    import asyncio
    from .bootstrap import load_snapshot
    source=env if env is not None else os.environ
    try:
        path=source[BOOTSTRAP_SOCKET_ENV_VAR]
        if not Path(path).is_absolute() or not path.startswith("/run/"):
            raise ValueError
        snapshot=asyncio.run(load_snapshot(path))
        return config_from_snapshot(snapshot,source)
    except Exception:
        raise RuntimeError("MCP bootstrap unavailable or configuration invalid; configure Settings MCP and Apply.") from None

def validate_public_oauth_url(value: str | None) -> str:
    """Validate an explicit shared Remote MCP origin; stdio does not use it.

    Static origin syntax/public IP classification does not prevent DNS rebinding
    or prove runtime network safety, DNS ownership or TLS deployment. No DNS or
    other network requests are performed.
    """
    try:
        if not isinstance(value,str) or len(value)>2048 or any(ord(c)<32 or ord(c)==127 for c in value):
            raise ValueError
        raw = value.strip()
        url = urlsplit(raw)
        if (not raw or any(ch.isspace() or ord(ch) < 32 for ch in raw)
                or url.scheme != "https" or url.path not in ("", "/")
                or "?" in raw or "#" in raw or "\\" in raw):
            raise ValueError

        # Match the entire authority: urlsplit alone permits bracket suffixes
        # and empty ports. Percent escapes, userinfo and IPv6 zone IDs are not
        # part of this static public-origin contract.
        ipv6 = url.netloc.startswith("[")
        authority = re.fullmatch(
            r"\[([0-9A-Fa-f:.]+)\](?::([0-9]+))?" if ipv6
            else r"([A-Za-z0-9.-]+)(?::([0-9]+))?", url.netloc)
        if authority is None:
            raise ValueError
        host, port = authority.groups()
        if port is not None and not 1 <= int(port) <= 65535:
            raise ValueError
        try:
            address = ipaddress.IPv6Address(host) if ipv6 else ipaddress.IPv4Address(host)
        except ValueError:
            if ipv6:
                raise
            host = host.lower().removesuffix(".")
            labels = host.split(".")
            # DNS labels use ASCII LDH syntax; a public DNS final label starts
            # with a letter. Numeric-ending hosts must have passed the strict
            # IPv4 parser above: legacy short/octal/hex/integer forms never
            # fall through as DNS names. A single DNS root dot is supported.
            if (len(host) > 253 or len(labels) < 2 or not labels[-1]
                    or not ("a" <= labels[-1][0] <= "z")
                    or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                               for label in labels)):
                raise ValueError
            blocked = {"example.com", "example.org", "example.net", "localhost",
                       "invalid", "test", "example", "local", "internal"}
            if any(host == suffix or host.endswith("." + suffix) for suffix in blocked):
                raise ValueError
        else:
            if (not address.is_global or address.is_multicast or address.is_reserved
                    or address.is_loopback or address.is_link_local or address.is_unspecified):
                raise ValueError
            if isinstance(address, ipaddress.IPv6Address) and (
                    address.is_site_local or address.sixtofour is not None or address.teredo is not None):
                # Transition mechanisms may embed a non-public IPv4 endpoint.
                raise ValueError
        normalized_host=("["+address.compressed+"]" if ipv6 else str(address)) if "address" in locals() else host
        return "https://"+normalized_host+(":"+str(int(port)) if port and int(port)!=443 else "")
    except (ValueError, TypeError):
        raise ValueError("An explicit installation-owned HTTPS OAuth origin is required.") from None
