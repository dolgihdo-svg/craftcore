"""One MCP transaction coordinator for Settings and the four Standard writers.

Uses the composed Vault connection and encryption primitive; never resolves
MCP fields from environment. Metadata reads do not decrypt. Runtime reads use
one repeatable-read snapshot. All profile/secret writers serialize on row 1.
"""
import uuid
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from .credential_encryption import credential_encryption, CredentialStorageUnavailable, CredentialDecryptionError
from .mcp_settings_contract import (MCP_SECRET_KEYS, SNAPSHOT_SCHEMA_VERSION, McpSettingsError,
    empty_profile, validate_profile, validate_secret, generations)

async def initialize_mcp_profile(connection):
    await connection.execute("""CREATE TABLE IF NOT EXISTS mcp_configuration (
        singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
        profile jsonb NOT NULL, revision bigint NOT NULL CHECK(revision>=0),
        lineage text NOT NULL, generations jsonb NOT NULL,
        secret_versions jsonb NOT NULL)""")
    await connection.execute("""INSERT INTO mcp_configuration
        (singleton,profile,revision,lineage,generations,secret_versions)
        VALUES(true,%s,0,%s,%s,%s) ON CONFLICT DO NOTHING""",
        (Jsonb(empty_profile()), str(uuid.uuid4()), Jsonb({"chatgpt":0,"claude":0}),
         Jsonb({key:None for key in MCP_SECRET_KEYS})))

async def _profile(connection, lock=False):
    async with connection.cursor(row_factory=dict_row) as cursor:
        await cursor.execute("SELECT * FROM mcp_configuration WHERE singleton=true"+(" FOR UPDATE" if lock else ""))
        row=await cursor.fetchone()
    if row is None:
        raise McpSettingsError("configuration_unavailable",503)
    # Stored JSON is validated before metadata serialization too: a malformed
    # restore must not expose unknown fields on the ordinary Settings GET.
    try:
        if (validate_profile(row["profile"]) != row["profile"]
                or type(row["revision"]) is not int or row["revision"]<0
                or not isinstance(row["lineage"],str) or not 1<=len(row["lineage"])<=128
                or not isinstance(row["generations"],dict) or set(row["generations"])!={"chatgpt","claude"}
                or any(type(v) is not int or v<0 for v in row["generations"].values())
                or not isinstance(row["secret_versions"],dict) or set(row["secret_versions"])!=set(MCP_SECRET_KEYS)
                or any(v is not None and (type(v) is not int or v<1) for v in row["secret_versions"].values())):
            raise McpSettingsError()
    except (McpSettingsError,KeyError,TypeError):
        raise McpSettingsError("configuration_inconsistent",503) from None
    return row

async def _secrets(connection, plaintext=False):
    columns="standard_key,secret_version,updated_at"+(",secret_ciphertext" if plaintext else "")
    async with connection.cursor(row_factory=dict_row) as cursor:
        await cursor.execute("SELECT "+columns+" FROM vault_secrets WHERE kind='standard' AND standard_key=ANY(%s)", (list(MCP_SECRET_KEYS),))
        return {r["standard_key"]:r for r in await cursor.fetchall()}


def _metadata(row, secrets):
    versions={key:secrets[key]["secret_version"] if key in secrets else None for key in MCP_SECRET_KEYS}
    if versions!=row["secret_versions"]:
        raise McpSettingsError("configuration_inconsistent",503)
    missing=[k for k,v in row["profile"].items() if not v]+[k for k in MCP_SECRET_KEYS if k not in secrets]
    return {"profile":row["profile"], "revision":row["revision"], "secret_versions":versions,
            "secrets":{key:{"configured":key in secrets,"version":versions[key]} for key in MCP_SECRET_KEYS},
            "complete":not missing, "missing":missing,
            "application_state":"effective_configuration_not_verified"}

async def read_settings(vault, *, snapshot=False):
    try:
        async with await vault._connect() as connection:
            await connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            row=await _profile(connection)
            secrets=await _secrets(connection, plaintext=snapshot)
            result=_metadata(row,secrets)
            if not snapshot:
                return result
            if not result["complete"]:
                raise McpSettingsError("configuration_incomplete",409)
            profile=validate_profile(row["profile"])
            _validate_binding(profile)
            values={key:validate_secret(credential_encryption.decrypt_bundle(bytes(secrets[key]["secret_ciphertext"])).get("value"))
                    for key in MCP_SECRET_KEYS}
            _validate_independent(values)
            return {"schema_version":SNAPSHOT_SCHEMA_VERSION, "profile":profile,
                    "revision":row["revision"], "lineage":row["lineage"],
                    "generations":row["generations"], "secret_versions":row["secret_versions"], "secrets":values}
    except (psycopg.Error,OSError,CredentialStorageUnavailable,CredentialDecryptionError):
        raise McpSettingsError("configuration_unavailable",503) from None


def _validate_binding(profile):
    if profile["project_id"]:
        from .project_store import ProjectStore
        if ProjectStore().get_workspace(profile["project_id"],profile["workspace_id"]) is None:
            raise McpSettingsError("invalid_binding")


def _validate_independent(values):
    present=list(values.values())
    if len(set(present))!=len(present):
        raise McpSettingsError("independent_secrets_required")

async def save_settings(vault, *, expected_revision, expected_versions, profile=None, changes=None):
    changes={} if changes is None else changes
    if (type(expected_revision) is not int or expected_revision<0 or not isinstance(expected_versions,dict)
            or set(expected_versions)!=set(MCP_SECRET_KEYS)
            or any(v is not None and (type(v) is not int or v<1) for v in expected_versions.values())
            or not isinstance(changes,dict)
            or set(changes)-set(MCP_SECRET_KEYS)):
        raise McpSettingsError()
    # Explicit replacement envelope only. Clearing is not offered: Vault has no
    # destructive clear contract; omission retains. Never turn a UI mask into a key.
    values={}
    for key, change in changes.items():
        if not isinstance(change,dict) or set(change)!={"replace"}:
            raise McpSettingsError()
        values[key]=validate_secret(change["replace"])
    validated=validate_profile(profile) if profile is not None else None
    if validated is not None:
        _validate_binding(validated)
    try:
        # Prepare every requested ciphertext before any DML.
        ciphertexts={key:credential_encryption.encrypt_bundle({"value":value}) for key,value in values.items()}
        async with await vault._connect() as connection:
            row=await _profile(connection,lock=True)
            existing=await _secrets(connection,plaintext=bool(values))
            metadata=_metadata(row,existing)
            if row["revision"]!=expected_revision or metadata["secret_versions"]!=expected_versions:
                raise McpSettingsError("stale_configuration",409)
            new=validated if validated is not None else row["profile"]
            if values:
                # Independence must include retained secrets, in this transaction.
                retained={key:validate_secret(credential_encryption.decrypt_bundle(bytes(r["secret_ciphertext"])).get("value"))
                          for key,r in existing.items() if key not in values}
                _validate_independent(retained | values)
            versions=dict(row["secret_versions"])
            for key,ciphertext in ciphertexts.items():
                versions[key]=(versions[key] or 0)+1
                await connection.execute("""INSERT INTO vault_secrets
                    (id,kind,standard_key,secret_ciphertext,secret_version)
                    VALUES(%s,'standard',%s,%s,%s)
                    ON CONFLICT(standard_key) WHERE standard_key IS NOT NULL DO UPDATE SET
                    secret_ciphertext=EXCLUDED.secret_ciphertext,secret_version=EXCLUDED.secret_version,updated_at=now()""",
                    (str(uuid.uuid4()),key,ciphertext,versions[key]))
            updated_generations=generations(row["profile"],new,values,row["generations"])
            await connection.execute("""UPDATE mcp_configuration SET profile=%s,revision=revision+1,
                generations=%s,secret_versions=%s WHERE singleton=true""",
                (Jsonb(new),Jsonb(updated_generations),Jsonb(versions)))
            result=_metadata(await _profile(connection),await _secrets(connection))
        return result
    except (psycopg.Error,OSError,CredentialStorageUnavailable,CredentialDecryptionError):
        raise McpSettingsError("configuration_unavailable",503) from None
