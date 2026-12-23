"""Public source/dependency contract. No application import, DB or network.

The mapping installs this file as tests/public/check_source.py. Checks accept
bytes for focused synthetic tests; main reads only declared source locations.
This is complementary to scanner, runtime probe, Vite and TTI evidence.
"""
from __future__ import annotations
import ast
import json
from pathlib import Path
import re

ROLES = ("Discovery", "ADR", "ADR Review", "Commit", "Implementation",
         "Implementation Review", "Browser Verification", "Documentation", "Prompt")
ROLE_FILES = ("discovery", "adr", "adr-review", "commit", "implementation",
              "implementation-review", "browser-verification", "documentation", "prompt")
PRIVATE_MODULE = re.compile(r"^(?:device_|independent_console|server_ops|server_operation|target_|environment_op|credential_(?:store|api|ssh|known)|build_job|build_operator|build_executor_runner|managed_machine_|private_integration|private_role_definitions)")


def check(files: dict[str, bytes]) -> list[str]:
    issues = []
    def require(condition, message):
        if not condition:
            issues.append(message)
    for path in files:
        require(path != "apps/mcp-adapter/craftcore_mcp_adapter/managed_machine_mcp.py", "private MCP module: " + path)
        require(not path.startswith(("apps/web/src/private/", "apps/web/private-build/", "apps/device-agent/")), "private source: " + path)
        if path.startswith("apps/server/app/"):
            require(not PRIVATE_MODULE.match(Path(path).stem), "private module: " + path)
    for stem in ROLE_FILES:
        require("roles/" + stem + ".md" in files, "missing public role: " + stem)
    require({p for p in files if p.startswith("roles/") and p.endswith(".md")} == {"roles/" + s + ".md" for s in ROLE_FILES}, "role file inventory differs")
    for path in ("AGENTS.md", "apps/server/app/installation_config.py", "apps/server/app/main.py", "docker-compose.yml"):
        require(path in files, "missing runtime input: " + path)
    for path, data in files.items():
        if path.endswith(".py"):
            try:
                ast.parse(data, filename=path)
            except (SyntaxError, ValueError):
                issues.append("Python syntax: " + path)
    try:
        tree = ast.parse(files["apps/server/app/role_execution.py"])
        definitions = next(ast.literal_eval(n.value) for n in tree.body
                           if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)
                           and n.target.id == "_PUBLIC_ROLE_DEFINITIONS")
        require(tuple(name for name, _ in definitions) == ROLES, "role definition order differs")
    except (KeyError, StopIteration, ValueError, SyntaxError):
        issues.append("missing/invalid public role definitions")
    try:
        package = json.loads(files["package.json"])
        web = json.loads(files["apps/web/package.json"])
        lock = json.loads(files["package-lock.json"])
        for item in (package, web):
            for command in item.get("scripts", {}).values():
                require("private" not in command, "private script in public manifest")
        require(package["workspaces"] == ["apps/web"], "unexpected workspace layout")
        for name in ("react", "react-dom", "@xterm/xterm", "@xterm/addon-fit"):
            require(name in web["dependencies"], "missing shared dependency: " + name)
        for key in ("dependencies", "devDependencies"):
            require(lock["packages"]["apps/web"].get(key, {}) == web.get(key, {}), "workspace lock mismatch: " + key)
        require(lock["packages"][""].get("workspaces") == package["workspaces"], "root lock mismatch")
        requirements = files["apps/server/requirements.txt"].decode()
        require(not re.search(r"(?m)^asyncssh(?:[=<>!~]|$)", requirements), "private dependency")
        names = set(re.findall(r"(?m)^([A-Za-z0-9_-]+)(?:\[|[=<>!~])", requirements))
        require({"fastapi", "uvicorn", "websockets", "playwright", "pydantic", "psycopg", "python-multipart", "telethon", "cryptography", "bcrypt"} <= names, "shared backend dependency missing")
    except (KeyError, ValueError, TypeError, UnicodeError):
        issues.append("missing/invalid dependency manifests")
    return issues


def read_sources(root: Path) -> dict[str, bytes]:
    # Deliberately no runtime data, environment files, node_modules or build outputs.
    paths = [root / p for p in ("AGENTS.md", "package.json", "package-lock.json", "docker-compose.yml", "apps/server/requirements.txt")]
    for directory in ("roles", "apps/server/app", "apps/mcp-adapter/craftcore_mcp_adapter", "apps/web/src", "apps/web/private-build", "apps/device-agent"):
        base = root / directory
        if base.exists():
            paths.extend(p for p in base.rglob("*") if p.suffix in {".py", ".md", ".ts", ".tsx", ".go"})
    paths.append(root / "apps/web/package.json")
    result = {}
    for path in paths:
        if path.is_symlink():
            raise ValueError("Source symlink refused")
        if path.is_file():
            result[path.relative_to(root).as_posix()] = path.read_bytes()
    return result


if __name__ == "__main__":
    try:
        issues = check(read_sources(Path(__file__).resolve().parents[2]))
        print(json.dumps({"status": "FAIL" if issues else "PASS", "issues": issues,
                          "runtime_browser_tti": "NOT_RUN"}))
        raise SystemExit(1 if issues else 0)
    except (OSError, ValueError):
        print('{"status":"FAIL","error":"source input refused"}')
        raise SystemExit(1)
