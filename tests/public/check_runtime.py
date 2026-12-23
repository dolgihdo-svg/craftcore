"""Run only on the exact public tree in an authorized isolated environment.

No lifespan startup, DB access, provider invocation or real backend HTTP calls.
Missing dependencies fail. This is not a confinement or installation test.
"""
from pathlib import Path
import asyncio
import json
import os
import sys

from check_source import ROLES, check, read_sources


def main():
    root = Path(__file__).resolve().parents[2]
    if check(read_sources(root)):
        raise RuntimeError("Public source contract must pass before runtime import")
    # Require the verification caller's dedicated unreachable configuration.
    if os.environ.get("DATABASE_URL") != "postgresql://probe:probe@127.0.0.1:1/craftcore_export_probe":
        raise RuntimeError("Dedicated unreachable probe configuration required")
    sys.path[:0] = [str(root / "apps/server"), str(root / "apps/mcp-adapter")]
    from app.main import app
    from app.role_execution import list_canonical_execution_roles, try_resolve_canonical_role
    from app.tool_invocation_registry import tool_invocation_registry
    from app.tool_invocation_declaration import instruction_text
    from app.tool_invocation_catalog import instruction_text as catalog_text
    from craftcore_mcp_adapter.backend_client import BackendClient
    from craftcore_mcp_adapter.config import AdapterConfig
    from craftcore_mcp_adapter.server import build_server
    import httpx
    import re
    forbidden = re.compile(r"/api/(?:targets|credentials|devices|device-operation-history|build-jobs|independent-console|tools/environment_ops)|/ws/(?:device|independent-console)|\b(?:device_ops|server_ops|environment_ops|list_devices|list_server_targets|managed_machine_destination)\b")
    def clean(value):
        if forbidden.search(json.dumps(value, default=str)):
            raise RuntimeError("Excluded public surface")
    if tuple(r.name for r in list_canonical_execution_roles()) != ROLES:
        raise RuntimeError("Role order mismatch")
    for role in ("Deployment", "Storage Audit", "Safe Cleanup", "Medical Analyst"):
        if try_resolve_canonical_role(role) is not None:
            raise RuntimeError("Excluded role resolved")
    clean(app.openapi())
    clean([getattr(route, "path", "") for route in app.routes])
    clean(instruction_text())
    clean(catalog_text())
    specs = tool_invocation_registry.list_specs()
    clean([(s.tool_id, s.action) for s in specs])
    if len(specs) != 24:
        raise RuntimeError("Action count mismatch")
    for tool in ("device_ops", "server_ops", "environment_ops"):
        for action in ("inspect", "execute", "propose_plan", "execute_step"):
            if tool_invocation_registry.get(tool, action) is not None:
                raise RuntimeError("Excluded action reachable")
    requests = []
    def no_backend(request):
        requests.append(request.method)
        raise RuntimeError("Unexpected backend request")
    async def checks():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://candidate.invalid") as http:
            for url in ("/api/devices", "/api/targets", "/api/credentials", "/api/build-jobs", "/api/independent-console/settings", "/api/tools/environment_ops/inspect"):
                for method in ("GET", "POST"):
                    if (await http.request(method, url)).status_code != 404:
                        raise RuntimeError("Excluded URL did not return 404")
        backend = BackendClient("http://127.0.0.1:1", transport=httpx.MockTransport(no_backend))
        try:
            from mcp import types
            for enabled, count in ((True, 32), (False, 28)):
                server = build_server(AdapterConfig("fixture-project", "fixture-workspace", "http://127.0.0.1:1"), backend, include_platform_global_tools=enabled)
                tools = await server.list_tools()
                clean([t.model_dump() for t in tools])
                if len(tools) != count:
                    raise RuntimeError("MCP Tool count mismatch")
                for name, arguments in (("send_chat_turn", {"message": "probe", "managed_machine_destination": None}),
                                        ("list_devices", {}), ("list_server_targets", {})):
                    requests.clear()
                    try:
                        await server.call_tool(name, arguments)
                    except Exception as exc:
                        expected = "not supported in this edition" if name == "send_chat_turn" else "Unknown tool"
                        if expected not in str(exc) or requests:
                            raise RuntimeError("Excluded MCP call reached backend or failed for an unrelated reason") from None
                    else:
                        raise RuntimeError("Excluded MCP call was accepted")
                handlers = server._mcp_server.request_handlers
                resources = await handlers[types.ListResourcesRequest](types.ListResourcesRequest(method="resources/list"))
                templates = await handlers[types.ListResourceTemplatesRequest](types.ListResourceTemplatesRequest(method="resources/templates/list"))
                clean(resources.model_dump())
                clean(templates.model_dump())
                if len(resources.root.resources) != 9 or len(templates.root.resourceTemplates) != 3:
                    raise RuntimeError("MCP resource count mismatch")
        finally:
            await backend.aclose()
    asyncio.run(checks())
    return {"status": "PASS", "roles": 9, "actions": 24, "mcp_tools": [32, 28], "build_browser_tti": "NOT_RUN"}


if __name__ == "__main__":
    try:
        report = main()
    except Exception as exc:
        # No exception text: import/config errors may contain sensitive bytes.
        report = {"status": "FAIL", "error_type": type(exc).__name__}
    print(json.dumps(report))
    raise SystemExit(0 if report["status"] == "PASS" else 1)
