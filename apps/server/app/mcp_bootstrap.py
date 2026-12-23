"""Restricted, peer-authorized ASGI listener. Never mounted on the TCP app.

Root-service deployment only: UID/GID alone do not prove an executable. The
0700 directory, 0600 socket, kernel credentials and Product Run mount masks
form the boundary; host root compromise is outside the Vault threat model.
"""
import asyncio
import contextlib
import json
import logging
import os
from pathlib import Path
import socket
import stat
import struct
import uvicorn
from uvicorn.protocols.http.h11_impl import H11Protocol
from .installation_config import InstallationConfigurationError, installation_layout
from .mcp_settings_contract import McpSettingsError
from .mcp_settings_store import read_settings
from .vault_secret_store import vault_secret_store

logger=logging.getLogger(__name__)
_listener=None
_task=None
_socket=None
_identity=None


def bootstrap_path():
    prefix=installation_layout().unit_prefix
    return Path("/run")/(prefix+"mcp")/"bootstrap.sock"


def check_parent(path):
    for parent in path.parents:
        st=parent.lstat()
        if (not stat.S_ISDIR(st.st_mode) or st.st_uid!=os.geteuid()
                or st.st_mode & 0o022):
            raise PermissionError("Unsafe MCP bootstrap directory.")
    if stat.S_IMODE(path.parent.stat().st_mode)!=0o700:
        raise PermissionError("Unsafe MCP bootstrap directory.")


def peer_allowed(sock):
    try:
        pid,uid,gid=struct.unpack("3i",sock.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
        return pid>0 and uid==os.geteuid() and gid==os.getegid()
    except (OSError,ValueError,AttributeError):
        return False


class InternalConfig(uvicorn.Config):
    def configure_logging(self):
        # A second Config must never change the core server's global loggers.
        pass

    def load(self):
        super().load()
        # No proxy-header/debug middleware on the secret-bearing app, even
        # when the ordinary server runs with ASGI TRACE diagnostics enabled.
        self.loaded_app=self.app


class PeerProtocol(H11Protocol):
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.access_log=False

    def connection_made(self,transport):
        super().connection_made(transport)
        self._peer_allowed=peer_allowed(transport.get_extra_info("socket"))
        if not self._peer_allowed:
            transport.abort()

    def data_received(self,data):
        if getattr(self,"_peer_allowed",False):
            super().data_received(data)


async def bootstrap_app(scope,receive,send):
    # This object is passed ONLY to the peer-checked socket server.
    status=404
    payload={"error_code":"bootstrap_denied"}
    if (scope["type"]=="http" and scope["method"]=="GET"
            and scope.get("raw_path")==b"/mcp-snapshot" and not scope["query_string"]
            and not any(k in {b"transfer-encoding",b"upgrade"} or (k==b"content-length" and v!=b"0") for k,v in scope["headers"])):
        try:
            async with asyncio.timeout(5):
                payload=await read_settings(vault_secret_store,snapshot=True)
            status=200
        except McpSettingsError as exc:
            status=exc.status
            payload={"error_code":exc.code}
        except Exception:
            status=503
            payload={"error_code":"configuration_unavailable"}
    body=json.dumps(payload,separators=(",",":")).encode()
    await send({"type":"http.response.start","status":status,"headers":[
        (b"content-type",b"application/json"),(b"cache-control",b"no-store"),
        (b"content-length",str(len(body)).encode()),(b"connection",b"close")]})
    await send({"type":"http.response.body","body":body})


async def start_bootstrap():
    global _listener,_task,_socket,_identity
    try:
        path=bootstrap_path()
        # RuntimeDirectory is provisioned by systemd; never create or follow a
        # caller-owned tree and never unlink a pre-existing socket on startup.
        if os.geteuid()!=0:
            raise PermissionError
        check_parent(path)
        sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        sock.set_inheritable(False)
        try:
            sock.bind(str(path))
            os.chmod(path,0o600,follow_symlinks=False)
            st=path.lstat()
            if not stat.S_ISSOCK(st.st_mode) or st.st_uid!=os.geteuid() or stat.S_IMODE(st.st_mode)!=0o600:
                raise PermissionError
            sock.listen(16)
            config=InternalConfig(bootstrap_app,http=PeerProtocol,lifespan="off",ws="none",access_log=False,
                                  log_level=None,log_config=None,proxy_headers=False,interface="asgi3",
                                  timeout_keep_alive=1,limit_concurrency=16)
            server=uvicorn.Server(config)
            server.capture_signals=lambda:contextlib.nullcontext()
            _socket=sock
            _identity=(st.st_dev,st.st_ino)
            _listener=server
            _task=asyncio.create_task(server.serve(sockets=[sock]))
        except BaseException:
            sock.close()
            raise
    except Exception:
        # Bootstrap is optional to platform health, never log exception repr.
        logger.warning("MCP bootstrap unavailable; core backend remains available.")


async def stop_bootstrap():
    global _task,_listener
    if _listener is not None:
        _listener.should_exit=True
    if _task is not None:
        try:
            await asyncio.wait_for(_task,5)
        except (Exception,asyncio.CancelledError):
            _task.cancel()
    if _socket is not None:
        _socket.close()
    try:
        path=bootstrap_path()
        st=path.lstat()
        if (st.st_dev,st.st_ino)==_identity:
            path.unlink()
    except (OSError, InstallationConfigurationError):
        pass
    _task=_listener=None
