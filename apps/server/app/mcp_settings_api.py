"""Metadata-only MCP Settings API under the existing operator web ingress."""
import json
from fastapi import APIRouter,Request,HTTPException
from .command_executor import SYSTEM_PATH,SubprocessCommandExecutor
from .platform_lifecycle import lifecycle_targets
from .mcp_settings_contract import McpSettingsError
from .mcp_settings_store import read_settings,save_settings
from .vault_secret_store import vault_secret_store

router=APIRouter(prefix="/api/settings/mcp",tags=["settings"])
command_executor=SubprocessCommandExecutor()

def api_error(exc):
    return HTTPException(exc.status,detail={"error_code":exc.code,"message":"MCP configuration operation failed."})

def unique_object(pairs):
    result={}
    for key,value in pairs:
        if key in result:
            raise ValueError
        result[key]=value
    return result

async def body(request,fields):
    try:
        raw=await request.body()
        if len(raw)>262144:
            raise ValueError
        parsed=json.loads(raw,object_pairs_hook=unique_object)
        if not isinstance(parsed,dict) or set(parsed)-set(fields):
            raise ValueError
        return parsed
    except (ValueError,UnicodeError):
        raise api_error(McpSettingsError()) from None

@router.get("")
async def get_settings():
    try:
        return await read_settings(vault_secret_store)
    except McpSettingsError as exc:
        raise api_error(exc) from None

@router.put("")
async def put_settings(request:Request):
    data=await body(request,{"expected_revision","expected_versions","profile","secrets"})
    if (not {"profile","expected_revision","expected_versions"}<=set(data)
            or not isinstance(data["profile"],dict)
            or "secrets" in data and not isinstance(data["secrets"],dict)):
        raise api_error(McpSettingsError())
    try:
        return await save_settings(vault_secret_store,expected_revision=data["expected_revision"],
            expected_versions=data["expected_versions"],profile=data["profile"],changes=data.get("secrets",{}))
    except McpSettingsError as exc:
        raise api_error(exc) from None

@router.post("/apply",status_code=202)
async def apply_settings(request:Request):
    data=await body(request,{"expected_revision"})
    if set(data)!={"expected_revision"} or type(data["expected_revision"]) is not int:
        raise api_error(McpSettingsError())
    try:
        snapshot=await read_settings(vault_secret_store,snapshot=True)
        if snapshot["revision"]!=data["expected_revision"]:
            raise McpSettingsError("stale_configuration",409)
        # Validated installation layout only; never a unit/command in the request.
        backend_unit,_=lifecycle_targets()
        unit=backend_unit.removesuffix("backend.service")+"mcp-remote.service"
        del snapshot
        result=await command_executor.run(["systemctl","restart",unit],timeout=10,
            env={"PATH":SYSTEM_PATH,"LANG":"C.UTF-8"})
        if result.timed_out or result.returncode!=0:
            raise McpSettingsError("apply_failed_saved_configuration_retained",503)
        return {"status":"restart_request_accepted","effective_configuration_verified":False}
    except McpSettingsError as exc:
        raise api_error(exc) from None
    except Exception:
        raise api_error(McpSettingsError("apply_failed_saved_configuration_retained",503)) from None
