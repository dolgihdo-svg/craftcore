"""Public Distribution ADR §5.7.1 seam S-1(a): structural guard of the neutral
`command_executor` module.

`SubprocessCommandExecutor` was extracted from `independent_console.py`, whose
structural guard (`test_independent_console_spawn_boundary.py`) used to cover
its single process-creation site. This module keeps that coverage at the new
location -- it is registered in `STRUCTURALLY_GUARDED_MODULES` of
`test_product_run_launch_boundary_regression.py` -- and is at least as
restrictive: exactly one direct spawn, argv passed as a list, an explicit
`env`, `stdin` closed, no shell, no foreign process modules, no application
imports at all (the module must stay importable without Independent Console or
any managed-machine module).

The detector is a function over a source string, so the meta-tests can prove it
rejects realistic regressions without re-running the suite. DB-free; the only
process started is the harmless fixed command in the behaviour tests.
Private import-path and suite-registration checks live in
test_independent_console_spawn_boundary.py, outside the public export."""

import ast
import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import command_executor
from app.command_executor import SYSTEM_PATH, CommandResult, SubprocessCommandExecutor

APP_DIR = Path(__file__).resolve().parents[1] / "app"
MODULE = "command_executor.py"
SOURCE = (APP_DIR / MODULE).read_text()

DIRECT_SPAWN = {
    "create_subprocess_exec", "create_subprocess_shell", "Popen", "system", "popen", "fork", "forkpty",
    "posix_spawn", "posix_spawnp", "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv", "spawnve", "spawnvp",
    "spawnvpe", "execl", "execle", "execlp", "execlpe", "execv", "execve", "execvp", "execvpe",
    "check_output", "check_call", "getoutput", "getstatusoutput",
}
FORBIDDEN_IMPORTS = {"subprocess", "pty", "multiprocessing", "ctypes", "pexpect", "sh"}
# The module's complete import set: standard library only.
ALLOWED_IMPORTS = {"__future__", "asyncio", "os", "tempfile", "dataclasses", "typing"}


def _callee(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    if isinstance(call.func, ast.Name):
        return call.func.id
    return None


def violations(source: str) -> list[str]:
    """Every way `source` departs from the guarded shape of the executor module."""
    tree = ast.parse(source)
    found: list[str] = []
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]

    spawns = [c for c in calls if _callee(c) in DIRECT_SPAWN]
    if [_callee(c) for c in spawns] != ["create_subprocess_exec"]:
        found.append(f"process-creation primitives: {[_callee(c) for c in spawns]}")
    else:
        keywords = {k.arg: k.value for k in spawns[0].keywords}
        if "env" not in keywords:
            found.append("spawn without an explicit env")
        if "stdin" not in keywords or ast.unparse(keywords["stdin"]) != "asyncio.subprocess.DEVNULL":
            found.append("spawn without stdin=DEVNULL")
        if "shell" in keywords:
            found.append("spawn with shell=")
        if not any(isinstance(a, ast.Starred) for a in spawns[0].args):
            found.append("argv is not passed as a list")
        owner = _enclosing(tree, spawns[0])
        if owner != "SubprocessCommandExecutor.run":
            found.append(f"spawn is enclosed by {owner!r}")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            names = {(node.module or "").split(".")[0] if node.level == 0 else f"<relative:{node.module}>"}
        else:
            continue
        if names & FORBIDDEN_IMPORTS:
            found.append(f"forbidden import {sorted(names & FORBIDDEN_IMPORTS)}")
        if names - ALLOWED_IMPORTS:
            found.append(f"import outside the standard-library set {sorted(names - ALLOWED_IMPORTS)}")
    if any(k.arg == "shell" for c in calls for k in c.keywords):
        found.append("a shell= argument appears")
    for forbidden in ("os.system", "create_subprocess_shell"):
        if forbidden in source:
            found.append(f"{forbidden} appears")
    return found


def _enclosing(tree: ast.Module, target: ast.AST) -> str | None:
    def walk(node: ast.AST, stack: list[str]) -> str | None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            stack = stack + [node.name]
        if node is target:
            return ".".join(stack)
        for child in ast.iter_child_nodes(node):
            result = walk(child, stack)
            if result is not None:
                return result
        return None

    return walk(tree, [])


class CommandExecutorStructureTest(unittest.TestCase):
    def test_the_module_satisfies_every_guarded_invariant(self) -> None:
        self.assertEqual(violations(SOURCE), [])

    def test_the_public_surface_is_exactly_the_four_extracted_definitions(self) -> None:
        tree = ast.parse(SOURCE)
        defined = set()
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                defined.add(node.name)
            elif isinstance(node, ast.Assign):
                defined |= {t.id for t in node.targets if isinstance(t, ast.Name)}
        self.assertEqual(defined, {"SYSTEM_PATH", "CommandResult", "CommandExecutor", "SubprocessCommandExecutor"})

    def test_the_executor_has_exactly_one_method_the_run_wrapper(self) -> None:
        tree = ast.parse(SOURCE)
        (cls,) = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "SubprocessCommandExecutor"]
        methods = [n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        self.assertEqual(methods, ["run"])


class CommandExecutorSensitivityTest(unittest.TestCase):
    """Each mutation is a realistic regression the guard must reject."""

    def assertRejected(self, source: str, why: str) -> None:
        self.assertNotEqual(violations(source), [], f"the guard accepted: {why}")

    def mutate(self, old: str, new: str) -> str:
        self.assertEqual(SOURCE.count(old), 1, old)
        return SOURCE.replace(old, new)

    def test_rejects_a_second_direct_spawn(self) -> None:
        extra = (
            "\n\nasync def sneaky(argv):\n"
            "    return await asyncio.create_subprocess_exec(*argv, env={}, stdin=asyncio.subprocess.DEVNULL)\n"
        )
        self.assertRejected(SOURCE + extra, "second spawn")

    def test_rejects_shell_execution_and_foreign_process_modules(self) -> None:
        self.assertRejected(SOURCE + "\n\nasync def sneaky(c):\n    return await asyncio.create_subprocess_shell(c)\n", "shell spawn")
        self.assertRejected(SOURCE + "\n\ndef sneaky(c):\n    os.system(c)\n", "os.system")
        self.assertRejected(self.mutate("import asyncio\n", "import asyncio\nimport subprocess\n"), "subprocess import")
        self.assertRejected(self.mutate("                env=dict(env),\n", "                env=dict(env),\n                shell=True,\n"), "shell=True")

    def test_rejects_an_inherited_environment_or_open_stdin(self) -> None:
        self.assertRejected(self.mutate("                env=dict(env),\n", ""), "no explicit env")
        self.assertRejected(self.mutate("asyncio.subprocess.DEVNULL", "asyncio.subprocess.PIPE"), "stdin not closed")

    def test_rejects_a_command_string_instead_of_an_argv_list(self) -> None:
        self.assertRejected(self.mutate("*argv,", "argv,"), "argv not splatted")

    def test_rejects_an_application_import(self) -> None:
        self.assertRejected(self.mutate("import asyncio\n", "import asyncio\nfrom .independent_console import SYSTEM_PATH as _X\n"), "import of Independent Console")
        self.assertRejected(self.mutate("import asyncio\n", "import asyncio\nfrom .pty_process import start_pty_process\n"), "any application import")

    def test_rejects_a_spawn_moved_out_of_the_run_wrapper(self) -> None:
        extra = (
            "\n\nclass Other:\n    async def go(self, argv):\n"
            "        return await asyncio.create_subprocess_exec(*argv, env={}, stdin=asyncio.subprocess.DEVNULL)\n"
        )
        removed = SOURCE.replace("asyncio.create_subprocess_exec(", "asyncio.sleep(0, ", 1)
        self.assertRejected(removed + extra, "spawn relocated out of SubprocessCommandExecutor.run")


class NeutralityTest(unittest.TestCase):
    """The seam's purpose: Platform Control must not reach Independent Console."""

    @staticmethod
    def _app_imports(name: str) -> set[str]:
        out: set[str] = set()
        for node in ast.walk(ast.parse((APP_DIR / f"{name}.py").read_text())):
            if isinstance(node, ast.ImportFrom):
                if node.level == 1 and node.module:
                    out.add(node.module.split(".")[0])
                elif node.level == 1:
                    out |= {alias.name for alias in node.names}
                elif node.module and node.module.startswith("app."):
                    out.add(node.module.split(".")[1])
            elif isinstance(node, ast.Import):
                out |= {alias.name.split(".")[1] for alias in node.names if alias.name.startswith("app.")}
        return {m for m in out if (APP_DIR / f"{m}.py").exists()}

    def _closure(self, name: str) -> set[str]:
        seen: set[str] = set()
        todo = [name]
        while todo:
            current = todo.pop()
            for dep in self._app_imports(current):
                if dep not in seen:
                    seen.add(dep)
                    todo.append(dep)
        return seen

    def test_platform_lifecycle_does_not_depend_on_independent_console_even_transitively(self) -> None:
        closure = self._closure("platform_lifecycle")
        self.assertEqual({m for m in closure if m.startswith("independent_console")}, set(), sorted(closure))
        self.assertIn("command_executor", self._app_imports("platform_lifecycle"))

    def test_platform_lifecycle_takes_exactly_the_executor_names_from_the_neutral_module(self) -> None:
        names = {
            alias.name
            for node in ast.walk(ast.parse((APP_DIR / "platform_lifecycle.py").read_text()))
            if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module == "command_executor"
            for alias in node.names
        }
        self.assertEqual(names, {"SYSTEM_PATH", "CommandExecutor", "SubprocessCommandExecutor"})

    def test_the_neutral_module_imports_nothing_from_the_application(self) -> None:
        self.assertEqual(self._app_imports("command_executor"), set())


class SubprocessBehaviourTest(unittest.IsolatedAsyncioTestCase):
    """The moved executor behaves as before, on harmless fixed commands."""

    async def test_runs_with_only_the_explicit_environment_and_captures_output(self) -> None:
        result = await SubprocessCommandExecutor().run(["/usr/bin/env"], timeout=10, env={"ONLY": "this", "PATH": SYSTEM_PATH})
        self.assertEqual(result.returncode, 0)
        self.assertFalse(result.timed_out)
        self.assertEqual(sorted(result.stdout.split()), ["ONLY=this", f"PATH={SYSTEM_PATH}"])

    async def test_reports_the_exit_code_and_stderr(self) -> None:
        result = await SubprocessCommandExecutor().run(["/bin/sh", "-c", "echo oops >&2; exit 3"], timeout=10, env={"PATH": SYSTEM_PATH})
        self.assertEqual((result.returncode, result.stdout, result.stderr.strip(), result.timed_out), (3, "", "oops", False))

    async def test_stdin_is_closed(self) -> None:
        result = await SubprocessCommandExecutor().run(["/bin/sh", "-c", "cat; echo done"], timeout=10, env={"PATH": SYSTEM_PATH})
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "done"))

    async def test_a_timeout_kills_the_whole_process_group(self) -> None:
        loop = asyncio.get_running_loop()
        start = loop.time()
        result = await SubprocessCommandExecutor().run(["/bin/sh", "-c", "sleep 30 & sleep 30"], timeout=0.3, env={"PATH": SYSTEM_PATH})
        self.assertTrue(result.timed_out)
        self.assertLess(loop.time() - start, 10)
        self.assertNotEqual(result.returncode, 0)

    async def test_output_is_bounded(self) -> None:
        result = await SubprocessCommandExecutor().run(
            ["/bin/sh", "-c", "head -c 200000 /dev/zero | tr '\\0' x"], timeout=10, env={"PATH": SYSTEM_PATH}
        )
        self.assertEqual(len(result.stdout), 64 * 1024)


if __name__ == "__main__":
    unittest.main()
