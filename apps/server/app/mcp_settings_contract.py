"""Backend MCP configuration contract (Public Distribution ADR §8.11)."""
import ipaddress
import re
from urllib.parse import urlsplit

MCP_SECRET_KEYS = (
    "mcp_oauth_chatgpt_client_secret", "mcp_oauth_claude_client_secret",
    "mcp_oauth_authorize_passphrase", "mcp_remote_bearer_token",
)
SNAPSHOT_SCHEMA_VERSION = 1
PROFILE_FIELDS = (
    "public_url", "project_id", "workspace_id", "chatgpt_client_id",
    "chatgpt_redirect_uris", "claude_client_id", "claude_redirect_uris",
)

class McpSettingsError(Exception):
    def __init__(self, code="invalid_configuration", status=422):
        self.code, self.status = code, status
        super().__init__("MCP configuration operation failed.")


def validate_origin(value):
    try:
        if not isinstance(value, str) or len(value) > 2048 or any(ord(c)<32 or ord(c)==127 for c in value):
            raise ValueError
        raw=value.strip()
        url=urlsplit(raw)
        if (not raw or any(ch.isspace() or ord(ch)<32 or ord(ch)==127 for ch in raw)
                or url.scheme != "https" or url.path not in ("", "/")
                or any(ch in raw for ch in ("?", "#", "\\"))):
            raise ValueError
        ipv6=url.netloc.startswith("[")
        match=re.fullmatch(r"\[([0-9A-Fa-f:.]+)\](?::([0-9]+))?" if ipv6
                          else r"([A-Za-z0-9.-]+)(?::([0-9]+))?", url.netloc)
        if not match:
            raise ValueError
        host, port=match.groups()
        if port is not None and not 1<=int(port)<=65535:
            raise ValueError
        try:
            address=ipaddress.IPv6Address(host) if ipv6 else ipaddress.IPv4Address(host)
        except ValueError:
            if ipv6:
                raise
            host=host.lower().removesuffix(".")
            labels=host.split(".")
            if (len(host)>253 or len(labels)<2 or not re.match(r"[a-z]", labels[-1])
                    or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", s) for s in labels)):
                raise ValueError
            blocked={"example.com", "example.net", "example.org", "example", "invalid", "test", "localhost", "local", "internal"}
            if any(host==s or host.endswith("."+s) for s in blocked):
                raise ValueError
        else:
            if (not address.is_global or address.is_multicast or address.is_reserved
                    or address.is_loopback or address.is_link_local or address.is_unspecified):
                raise ValueError
            if isinstance(address, ipaddress.IPv6Address) and (address.is_site_local or address.sixtofour or address.teredo):
                raise ValueError
            host="["+address.compressed+"]" if ipv6 else str(address)
        return "https://"+host+(":"+str(int(port)) if port and int(port)!=443 else "")
    except (ValueError, TypeError, OverflowError):
        raise McpSettingsError() from None


def validate_profile(data):
    if not isinstance(data, dict) or set(data)!=set(PROFILE_FIELDS):
        raise McpSettingsError()
    result={}
    for key in PROFILE_FIELDS:
        value=data[key]
        if key.endswith("_redirect_uris"):
            if not isinstance(value, list) or len(value)>16:
                raise McpSettingsError()
            for uri in value:
                try:
                    if (not isinstance(uri,str) or not 1<=len(uri)<=2048
                            or any(ch.isspace() or ord(ch)<32 or ord(ch)==127 for ch in uri)
                            or any(ch in uri for ch in ("*", "\\", "#"))):
                        raise ValueError
                    url=urlsplit(uri)
                    if url.scheme!="https" or not url.hostname or url.username or url.password or not url.port and url.netloc.endswith(":"):
                        raise ValueError
                    # Validate the callback authority, preserving exact URI bytes.
                    validate_origin("https://"+url.netloc)
                except (ValueError, McpSettingsError):
                    raise McpSettingsError() from None
            result[key]=sorted(set(value))
        else:
            if value is not None and (not isinstance(value,str) or len(value)>2048 or any(ord(c)<32 or ord(c)==127 for c in value)):
                raise McpSettingsError()
            result[key]=value.strip() or None if value is not None else None
    if result["public_url"]:
        result["public_url"]=validate_origin(result["public_url"])
    if result["chatgpt_client_id"] and result["chatgpt_client_id"]==result["claude_client_id"]:
        raise McpSettingsError()
    if bool(result["project_id"])!=bool(result["workspace_id"]):
        raise McpSettingsError()
    return result


def validate_secret(value):
    if (not isinstance(value,str) or not value.strip() or len(value)>16384
            or value.strip() in {"********", "••••••••"} or set(value.strip()) <= {"*", "•"}
            or any(ord(c)<32 or ord(c)==127 for c in value)):
        raise McpSettingsError()
    return value


def generations(old, new, changed_secrets, current):
    both=any(old[k]!=new[k] for k in ("public_url", "project_id", "workspace_id"))
    return {slot: current[slot]+int(both or any(old[k]!=new[k] for k in
                (slot+"_client_id", slot+"_redirect_uris"))
                or "mcp_oauth_"+slot+"_client_secret" in changed_secrets)
            for slot in ("chatgpt", "claude")}


def empty_profile():
    return {k: [] if k.endswith("_redirect_uris") else None for k in PROFILE_FIELDS}
