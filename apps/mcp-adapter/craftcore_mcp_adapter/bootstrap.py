"""Fixed, bounded UDS operation; no TCP or env-secret fallback.

httpx 0.28.1 / httpcore 1.0.9 AnyIO stream supports get_extra_info('socket').
The pinned transport's network backend checks SO_PEERCRED BEFORE returning
a connected stream; headers and response data cannot cross an unchecked peer.
"""
import asyncio
import os
from pathlib import Path
import socket
import stat
import struct
import httpx
from httpcore._backends.anyio import AnyIOBackend
from .backend_client import BackendClient

class BootstrapDenied(RuntimeError):
    def __init__(self):
        super().__init__("MCP bootstrap denied.")


def endpoint_identity(path):
    p=Path(path)
    if not p.is_absolute() or ".." in p.parts:
        raise BootstrapDenied()
    for parent in p.parents:
        st=parent.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid!=os.geteuid() or st.st_mode & 0o022:
            raise BootstrapDenied()
    st=p.lstat()
    if (stat.S_IMODE(p.parent.stat().st_mode)!=0o700 or not stat.S_ISSOCK(st.st_mode)
            or st.st_uid!=os.geteuid() or st.st_gid!=os.getegid() or stat.S_IMODE(st.st_mode)!=0o600):
        raise BootstrapDenied()
    return st.st_dev,st.st_ino

class PeerBackend(AnyIOBackend):
    async def connect_tcp(self,*args,**kwargs):
        raise BootstrapDenied()

    async def connect_unix_socket(self,path,timeout=None,socket_options=None):
        before=endpoint_identity(path)
        stream=await super().connect_unix_socket(path,timeout,socket_options)
        try:
            sock=stream.get_extra_info("socket")
            pid,uid,gid=struct.unpack("3i",sock.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
            if pid<=0 or uid!=os.geteuid() or gid!=os.getegid() or endpoint_identity(path)!=before:
                raise BootstrapDenied()
            if sock.get_inheritable():
                raise BootstrapDenied()
            return stream
        except BaseException:
            await stream.aclose()
            raise

async def load_snapshot(path,*,deadline=8):
    loop=asyncio.get_running_loop()
    end=loop.time()+deadline
    while True:
        # Retry only absent/not-yet-listening backend; never bad permissions,
        # peers, schema, decryption failures or incomplete configuration.
        transport=httpx.AsyncHTTPTransport(uds=path,retries=0)
        transport._pool._network_backend=PeerBackend()
        client=BackendClient("http://mcp-bootstrap",timeout=2,transport=transport)
        try:
            async with asyncio.timeout(max(0.01,end-loop.time())):
                return await client.get_bootstrap_snapshot()
        except (FileNotFoundError,ConnectionRefusedError,httpx.ConnectError):
            if loop.time()>=end:
                raise BootstrapDenied() from None
            await asyncio.sleep(min(0.2,max(0,end-loop.time())))
        except Exception:
            raise BootstrapDenied() from None
        finally:
            await client.aclose()
