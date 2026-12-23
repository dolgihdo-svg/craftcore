"""Explicit Database Configuration and Test PostgreSQL Isolation ADR, Phase A:
execution context, application configuration and construction/redaction
contracts of `app/database_config.py`.

DB-FREE. No test here opens a PostgreSQL connection, needs a Test
PostgreSQL, reads `CRAFTCORE_TEST_DATABASE_*`, or imports `app.main` /
any Store. Every environment is an explicit mapping, never a mutation of
`os.environ`. The only subprocesses are plain `python` interpreters that
import `app.database_config` (they exist because an in-process test always
runs under a unittest run, which is exactly the evidence that must not turn
into an application context).
"""

import asyncio
import copy
import os
import pickle
import re
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

SERVER_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVER_DIR))

from app import database_config as dbc  # noqa: E402
from app.database_config import ExecutionContext  # noqa: E402

# Fixture URLs are built from parts and use invented credentials on
# reserved `.invalid` hosts: nothing here is, or can be assembled into, a
# real database target.
APP_URL = "postgresql://app_user:pw-not-real@app-pg.invalid:6000/app_db"
PRODUCTION_LIKE_URL = "postgresql://" + "svc_user:pw-not-real@" + "127.0.0.1:5433/" + "ai_business_platform"


@contextmanager
def fresh_process_state(*, unittest_run_detected: bool | None = None):
    """A pristine `_ProcessState`; optionally also force the runner
    detection, to exercise the non-test branches in-process."""
    with patch.object(dbc, "_STATE", dbc._ProcessState()):
        if unittest_run_detected is None:
            yield
        else:
            with patch.object(dbc, "_detect_unittest_run", return_value=unittest_run_detected):
                yield


class _ExplodingEnviron(Mapping):
    """Proves the environment is not read: any access fails the test."""

    def __getitem__(self, key):  # pragma: no cover - must not run
        raise AssertionError(f"environment variable {key!r} was read")

    def get(self, key, default=None):  # pragma: no cover - must not run
        raise AssertionError(f"environment variable {key!r} was read")

    def __iter__(self):  # pragma: no cover - must not run
        raise AssertionError("environment was iterated")

    def __len__(self):  # pragma: no cover - must not run
        raise AssertionError("environment was measured")


def run_python(args: list[str], *, cwd: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    child_env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(SERVER_DIR),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    child_env.update(env or {})
    return subprocess.run(
        [sys.executable, *args],
        cwd=cwd,
        env=child_env,
        capture_output=True,
        text=True,
        timeout=60,
    )


class ClassifyExecutionContextTest(unittest.TestCase):
    """The pure fail-closed decision table (ADR §5.12 C2)."""

    def _classify(self, run: bool, registered: bool, asserted: bool) -> ExecutionContext:
        return dbc.classify_execution_context(
            dbc.ContextEvidence(
                test_run_detected=run, test_context_registered=registered, application_asserted=asserted
            )
        )

    def test_full_matrix(self) -> None:
        expected = {
            (False, False, False): ExecutionContext.UNKNOWN,
            (False, False, True): ExecutionContext.APPLICATION,
            (True, False, False): ExecutionContext.SERVER_TEST,
            (False, True, False): ExecutionContext.SERVER_TEST,
            (True, True, False): ExecutionContext.SERVER_TEST,
            # Test evidence always wins over an application assertion (C2.1).
            (True, False, True): ExecutionContext.SERVER_TEST,
            (False, True, True): ExecutionContext.SERVER_TEST,
            (True, True, True): ExecutionContext.SERVER_TEST,
        }
        for (run, registered, asserted), context in expected.items():
            with self.subTest(run=run, registered=registered, asserted=asserted):
                self.assertIs(self._classify(run, registered, asserted), context)

    def test_no_evidence_is_unknown_never_application(self) -> None:
        self.assertIs(self._classify(False, False, False), ExecutionContext.UNKNOWN)


class RealRunnerEvidenceTest(unittest.IsolatedAsyncioTestCase):
    """The real detector, against the real unittest run executing this very
    test, in the forms the ADR requires (discover / dotted module / file)."""

    def test_this_run_is_detected_as_server_test(self) -> None:
        with fresh_process_state():
            self.assertTrue(dbc._detect_unittest_run())
            self.assertIs(dbc.current_execution_context(), ExecutionContext.SERVER_TEST)

    async def test_detected_inside_a_coroutine_of_the_async_runner(self) -> None:
        with fresh_process_state():
            self.assertIs(dbc.current_execution_context(), ExecutionContext.SERVER_TEST)

    async def test_detected_from_a_worker_thread_of_the_run(self) -> None:
        with fresh_process_state():
            context = await asyncio.to_thread(dbc.current_execution_context)
            self.assertIs(context, ExecutionContext.SERVER_TEST)

    def test_detected_from_a_plain_thread_started_by_a_test(self) -> None:
        result: list[ExecutionContext] = []
        with fresh_process_state():
            worker = threading.Thread(target=lambda: result.append(dbc.current_execution_context()))
            worker.start()
            worker.join()
        self.assertEqual(result, [ExecutionContext.SERVER_TEST])

    def test_runner_evidence_is_the_unittest_runner_modules_not_the_unittest_package(self) -> None:
        self.assertNotIn("unittest.mock", dbc._UNITTEST_RUNNER_MODULES)
        self.assertNotIn("unittest", dbc._UNITTEST_RUNNER_MODULES)


class ExecutionContextStateTest(unittest.TestCase):
    """Registration and the positive application assertion, with the runner
    detection forced off so the non-test branches can be reached in-process."""

    def test_a_fresh_process_without_evidence_is_unknown(self) -> None:
        with fresh_process_state(unittest_run_detected=False):
            self.assertIs(dbc.current_execution_context(), ExecutionContext.UNKNOWN)

    def test_positive_assertion_makes_it_an_application_process(self) -> None:
        with fresh_process_state(unittest_run_detected=False):
            dbc.assert_application_entrypoint()
            self.assertIs(dbc.current_execution_context(), ExecutionContext.APPLICATION)

    def test_explicit_registration_makes_it_a_server_test_process(self) -> None:
        with fresh_process_state(unittest_run_detected=False):
            dbc.register_server_test_context()
            self.assertIs(dbc.current_execution_context(), ExecutionContext.SERVER_TEST)

    def test_assertion_is_refused_and_records_nothing_when_a_test_run_is_detected(self) -> None:
        with fresh_process_state(unittest_run_detected=True):
            with self.assertRaises(dbc.DatabaseCapabilityRefusedError) as raised:
                dbc.assert_application_entrypoint()
            self.assertEqual(raised.exception.reason, "application_assertion_in_server_test_context")
            self.assertFalse(dbc._STATE.application_asserted)

    def test_assertion_is_refused_after_explicit_registration(self) -> None:
        with fresh_process_state(unittest_run_detected=False):
            dbc.register_server_test_context()
            with self.assertRaises(dbc.DatabaseCapabilityRefusedError):
                dbc.assert_application_entrypoint()
            self.assertFalse(dbc._STATE.application_asserted)

    def test_registering_after_an_assertion_still_ends_up_server_test(self) -> None:
        with fresh_process_state(unittest_run_detected=False):
            dbc.assert_application_entrypoint()
            dbc.register_server_test_context()
            self.assertIs(dbc.current_execution_context(), ExecutionContext.SERVER_TEST)

    def test_a_valid_database_url_alone_is_not_an_application_context(self) -> None:
        with fresh_process_state(unittest_run_detected=False):
            self.assertIs(dbc.current_execution_context(), ExecutionContext.UNKNOWN)
            with self.assertRaises(dbc.DatabaseCapabilityRefusedError) as raised:
                dbc.issue_application_database_config({"DATABASE_URL": APP_URL})
            self.assertEqual(raised.exception.reason, "application_config_refused_in_unknown_context")


class ApplicationDatabaseConfigTest(unittest.TestCase):
    """ADR §5.1: explicit, validated, no fallback, controlled refusals."""

    @contextmanager
    def application_process(self):
        with fresh_process_state(unittest_run_detected=False):
            dbc.assert_application_entrypoint()
            yield

    def test_explicit_valid_url_is_issued(self) -> None:
        with self.application_process():
            config = dbc.issue_application_database_config({"DATABASE_URL": APP_URL})
        self.assertIsInstance(config, dbc.ApplicationDatabaseConfig)
        self.assertEqual(config.url, APP_URL)

    def test_keyword_conninfo_is_accepted_too(self) -> None:
        conninfo = "host=app-pg.invalid port=6000 dbname=app_db user=app_user password=pw-not-real"
        with self.application_process():
            self.assertEqual(dbc.issue_application_database_config({"DATABASE_URL": conninfo}).url, conninfo)

    def test_surrounding_whitespace_is_stripped(self) -> None:
        with self.application_process():
            config = dbc.issue_application_database_config({"DATABASE_URL": f"  {APP_URL}\n"})
        self.assertEqual(config.url, APP_URL)

    def test_missing_configuration_is_a_controlled_refusal_with_no_fallback(self) -> None:
        with self.application_process():
            for environ in ({}, {"DATABASE_URL": ""}, {"DATABASE_URL": "   \n"}):
                with self.subTest(environ=environ):
                    with self.assertRaises(dbc.MissingDatabaseConfigurationError) as raised:
                        dbc.issue_application_database_config(environ)
                    self.assertEqual(raised.exception.reason, "application_database_url_missing")

    def test_test_database_variables_are_not_an_application_source(self) -> None:
        environ = {
            "CRAFTCORE_TEST_DATABASE_URL": "postgresql://t:pw-not-real@test-pg.invalid:6543/craftcore_test_x",
            "CRAFTCORE_TEST_DATABASE_NAME": "craftcore_test_x",
        }
        with self.application_process():
            with self.assertRaises(dbc.MissingDatabaseConfigurationError):
                dbc.issue_application_database_config(environ)

    def test_malformed_configuration_is_a_controlled_refusal_that_does_not_echo_the_value(self) -> None:
        secret_fragment = "pw-not-real-secret"
        for value in (f"definitely not a conninfo {secret_fragment}", f"host=a port=1 {secret_fragment}"):
            with self.subTest(value=value), self.application_process():
                with self.assertRaises(dbc.InvalidDatabaseConfigurationError) as raised:
                    dbc.issue_application_database_config({"DATABASE_URL": value})
                self.assertNotIn(secret_fragment, str(raised.exception))

    def test_a_url_without_an_explicit_database_is_refused(self) -> None:
        with self.application_process():
            with self.assertRaises(dbc.InvalidDatabaseConfigurationError) as raised:
                dbc.issue_application_database_config({"DATABASE_URL": "postgresql://u:pw-not-real@app-pg.invalid:6000"})
            self.assertEqual(raised.exception.reason, "application_database_url_no_dbname")

    def test_server_test_context_never_gets_an_application_config(self) -> None:
        """T8, Phase A structural form: a test process cannot turn itself
        into an application process, and an inherited valid DATABASE_URL does
        not change that."""
        environ = {"DATABASE_URL": APP_URL}
        with fresh_process_state(unittest_run_detected=True):
            with self.assertRaises(dbc.DatabaseCapabilityRefusedError):
                dbc.assert_application_entrypoint()  # the startup-like path
            with self.assertRaises(dbc.DatabaseCapabilityRefusedError) as raised:
                dbc.issue_application_database_config(environ)
            self.assertEqual(raised.exception.reason, "application_config_refused_in_server_test_context")

    def test_context_is_decided_before_the_environment_is_read(self) -> None:
        for detected in (True, False):  # server-test, unknown
            with self.subTest(unittest_run_detected=detected), fresh_process_state(unittest_run_detected=detected):
                with self.assertRaises(dbc.DatabaseCapabilityRefusedError):
                    dbc.issue_application_database_config(_ExplodingEnviron())

    def test_issuing_does_not_mutate_the_process_environment(self) -> None:
        before = dict(os.environ)
        with self.application_process():
            dbc.issue_application_database_config({"DATABASE_URL": APP_URL})
        self.assertEqual(dict(os.environ), before)


class ConfigObjectContractTest(unittest.TestCase):
    """Immutability, redaction, and issuer-only construction."""

    def _application_config(self) -> dbc.ApplicationDatabaseConfig:
        with fresh_process_state(unittest_run_detected=False):
            dbc.assert_application_entrypoint()
            return dbc.issue_application_database_config({"DATABASE_URL": APP_URL})

    def test_objects_are_immutable(self) -> None:
        config = self._application_config()
        with self.assertRaises(AttributeError):
            config.url = "x"  # type: ignore[misc]
        with self.assertRaises(AttributeError):
            config.extra = 1  # type: ignore[attr-defined]
        with self.assertRaises(AttributeError):
            del config.url  # type: ignore[misc]

    def test_repr_and_str_never_contain_credentials(self) -> None:
        config = self._application_config()
        for text in (repr(config), str(config), f"{config}"):
            self.assertNotIn("pw-not-real", text)
            self.assertNotIn("app_user", text)
            self.assertIn("app_db", text)

    def test_direct_construction_is_refused(self) -> None:
        with self.assertRaises(dbc.DatabaseCapabilityRefusedError) as raised:
            dbc.ApplicationDatabaseConfig(url=APP_URL)
        self.assertEqual(raised.exception.reason, "direct_construction_refused")
        with self.assertRaises(dbc.DatabaseCapabilityRefusedError):
            dbc.ApplicationDatabaseConfig(url=APP_URL, _issuer=object())
        with self.assertRaises(dbc.DatabaseCapabilityRefusedError):
            dbc.VerifiedTestDatabaseConfig(url=APP_URL, database_name="craftcore_test_x")
        with self.assertRaises(dbc.DatabaseCapabilityRefusedError):
            dbc.VerifiedTestDatabaseConfig(url=APP_URL, database_name="craftcore_test_x", _issuer=object())
        # Positional construction is refused by the same guard, not left to a TypeError.
        with self.assertRaises(dbc.DatabaseCapabilityRefusedError):
            dbc.VerifiedTestDatabaseConfig(APP_URL, "craftcore_test_x")  # type: ignore[misc]
        with self.assertRaises(dbc.DatabaseCapabilityRefusedError):
            dbc.ApplicationDatabaseConfig(APP_URL)  # type: ignore[misc]

    def test_application_config_cannot_be_serialised_or_copied(self) -> None:
        """Review finding 1: a capability object must not be transferable to
        a process with a different (or no) execution context."""
        config = self._application_config()
        for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
            with self.subTest(protocol=protocol):
                with self.assertRaises(dbc.DatabaseCapabilityRefusedError) as raised:
                    pickle.dumps(config, protocol=protocol)
                self.assertEqual(raised.exception.reason, "config_serialization_refused")
        for duplicate in (copy.copy, copy.deepcopy):
            with self.subTest(duplicate=duplicate.__name__):
                with self.assertRaises(dbc.DatabaseCapabilityRefusedError):
                    duplicate(config)
        with self.assertRaises(dbc.DatabaseCapabilityRefusedError):
            config.__reduce__()
        with self.assertRaises(dbc.DatabaseCapabilityRefusedError):
            config.__reduce_ex__(2)

    def test_a_crafted_pickle_stream_cannot_reconstruct_a_capability_object(self) -> None:
        """No serialisation is offered, so a stream that asks the unpickler
        for a bare instance (GLOBAL + NEWOBJ, which calls `cls.__new__(cls)`)
        is refused by the issuer-only construction guard."""
        for name in ("ApplicationDatabaseConfig", "VerifiedTestDatabaseConfig"):
            with self.subTest(cls=name):
                crafted = b"\x80\x02capp.database_config\n" + name.encode() + b"\n)\x81."
                with self.assertRaises(dbc.DatabaseCapabilityRefusedError) as raised:
                    pickle.loads(crafted)
                self.assertEqual(raised.exception.reason, "direct_construction_refused")

    def test_a_reconstructor_stream_can_at_most_create_an_empty_unusable_shell(self) -> None:
        """A stream calling `copyreg._reconstructor` reaches `object.__new__`
        directly, past `cls.__new__`. What it can yield carries no
        capability: no URL, and it cannot be populated through the pickle
        BUILD path (`__setattr__` is refused). Filling one in would need an
        arbitrary-callable stream, i.e. deliberate forging -- outside the
        accidental-misconfiguration threat model (ADR §2.3)."""
        for name in ("ApplicationDatabaseConfig", "VerifiedTestDatabaseConfig"):
            with self.subTest(cls=name):
                crafted = (
                    b"\x80\x02ccopyreg\n_reconstructor\n(capp.database_config\n"
                    + name.encode()
                    + b"\nc__builtin__\nobject\nNtR."
                )
                try:
                    shell = pickle.loads(crafted)
                except dbc.DatabaseConfigurationError:
                    continue  # refused outright is equally acceptable
                self.assertFalse(hasattr(shell, "_url"))
                with self.assertRaises(AttributeError):
                    shell.url
                with self.assertRaises(AttributeError):
                    shell._url = APP_URL

    def test_no_restore_or_unpickle_path_exists(self) -> None:
        """The removed `_restore_*` functions were the bypass: nothing in the
        module or on the config classes may rebuild a capability object."""
        pattern = re.compile(r"restore|unpickle|deserial|rebuild|from_pickle|from_url|from_str", re.IGNORECASE)
        self.assertEqual([name for name in dir(dbc) if pattern.search(name)], [])
        for cls in (dbc.ApplicationDatabaseConfig, dbc.VerifiedTestDatabaseConfig):
            with self.subTest(cls=cls.__name__):
                self.assertEqual([name for name in dir(cls) if pattern.search(name)], [])
                self.assertNotIn("__setstate__", dir(cls))

    def test_a_config_cannot_be_carried_into_a_process_without_context(self) -> None:
        """End to end: the parent has a valid application config but cannot
        hand it over -- the only thing that could cross is a refusal."""
        with fresh_process_state(unittest_run_detected=False):
            dbc.assert_application_entrypoint()
            config = dbc.issue_application_database_config({"DATABASE_URL": APP_URL})
            with self.assertRaises(dbc.DatabaseCapabilityRefusedError):
                pickle.dumps(config)


class ModuleContractTest(unittest.TestCase):
    """ADR §5.1.4: no built-in URL or fallback anywhere in the central
    module; Phase A is purely additive."""

    def test_module_source_has_no_builtin_url_default_or_environment_fallback(self) -> None:
        source = Path(dbc.__file__).read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"postgres(ql)?://", source))
        self.assertNotIn("DEFAULT_DATABASE_URL", source)
        self.assertNotIn("getenv", source)
        self.assertNotIn("change-me", source)

    def test_known_production_identity_is_deny_only_metadata(self) -> None:
        self.assertEqual(dbc.KNOWN_PRODUCTION_DATABASE_NAME, "ai_business_platform")
        self.assertEqual(dbc.KNOWN_PRODUCTION_LOOPBACK_PORT, 5433)
        # No user/password, no assembled URL: only a name and a port.
        public = {name for name in dir(dbc) if "PRODUCTION" in name}
        self.assertEqual(public, {"KNOWN_PRODUCTION_DATABASE_NAME", "KNOWN_PRODUCTION_LOOPBACK_PORT"})

    def test_public_marker_and_keys_are_the_adr_contract(self) -> None:
        self.assertEqual(dbc.TEST_DATABASE_MARKER, "craftcore-test-database:v1")
        self.assertEqual(dbc.TEST_DATABASE_URL_ENV, "CRAFTCORE_TEST_DATABASE_URL")
        self.assertEqual(dbc.TEST_DATABASE_NAME_ENV, "CRAFTCORE_TEST_DATABASE_NAME")
        self.assertEqual(dbc.APPLICATION_DATABASE_URL_ENV, "DATABASE_URL")


class ProcessLevelContextTest(unittest.TestCase):
    """Real, separate interpreters: the only place the application branch and
    the three unittest invocation forms can be observed as they really run.
    Configuration is only issued/parsed; nothing connects to anything."""

    AMBIENT = {"DATABASE_URL": APP_URL}

    def test_t7_positive_assertion_issues_a_config_in_a_plain_process_that_imported_unittest(self) -> None:
        code = textwrap.dedent(
            """
            import os, sys
            import unittest, unittest.mock  # a library importing unittest is NOT test evidence
            from app import database_config as dc

            assert dc.current_execution_context() is dc.ExecutionContext.UNKNOWN
            try:
                dc.issue_application_database_config()
            except dc.DatabaseCapabilityRefusedError as exc:
                print("before-assertion:", exc.reason)

            dc.assert_application_entrypoint()
            assert dc.current_execution_context() is dc.ExecutionContext.APPLICATION
            config = dc.issue_application_database_config()
            print("issued:", config.url == os.environ["DATABASE_URL"], repr(config))

            try:
                dc.issue_verified_test_database_config(open_connection=lambda url: 1 / 0)
            except dc.DatabaseCapabilityRefusedError as exc:
                print("test-config:", exc.reason)
            print("no-app-main:", "app.main" not in sys.modules)
            """
        )
        with tempfile.TemporaryDirectory() as tmp:
            result = run_python(["-c", code], cwd=tmp, env=self.AMBIENT)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertIn("before-assertion: application_config_refused_in_unknown_context", lines)
        self.assertTrue(any(line.startswith("issued: True ") for line in lines), lines)
        self.assertNotIn("pw-not-real", result.stdout)
        self.assertIn("test-config: test_config_refused_in_application_context", lines)
        self.assertIn("no-app-main: True", lines)

    def test_t6_importing_the_module_creates_no_capability_and_pulls_in_no_store(self) -> None:
        code = textwrap.dedent(
            """
            import sys
            from app import database_config as dc

            print("state:", dc._STATE.application_asserted, dc._STATE.test_context_registered,
                  dc._STATE.verified_test_configs)
            print("context:", dc.current_execution_context().value)
            try:
                dc.issue_application_database_config()
            except dc.DatabaseCapabilityRefusedError as exc:
                print("refused:", exc.reason)
            leaked = sorted(m for m in sys.modules if m.startswith("app.") and m != "app.database_config")
            print("other-app-modules:", leaked)
            """
        )
        with tempfile.TemporaryDirectory() as tmp:
            result = run_python(["-c", code], cwd=tmp, env=self.AMBIENT)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertIn("state: False False {}", lines)
        self.assertIn("context: unknown", lines)
        self.assertIn("refused: application_config_refused_in_unknown_context", lines)
        self.assertIn("other-app-modules: []", lines)

    def test_adhoc_script_with_an_inherited_database_url_is_refused(self) -> None:
        """The real-world shape of the old bypass: a plain script that
        inherited a DATABASE_URL. No assertion -> no capability."""
        code = textwrap.dedent(
            """
            from app import database_config as dc
            try:
                dc.issue_application_database_config()
            except dc.DatabaseCapabilityRefusedError as exc:
                print("refused:", exc.reason)
            """
        )
        with tempfile.TemporaryDirectory() as tmp:
            result = run_python(["-c", code], cwd=tmp, env=self.AMBIENT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("refused: application_config_refused_in_unknown_context", result.stdout)

    PROBE = textwrap.dedent(
        """
        import threading
        import unittest

        from app import database_config as dc


        class Probe(unittest.TestCase):
            def test_probe(self):
                self.assertIs(dc.current_execution_context(), dc.ExecutionContext.SERVER_TEST)
                with self.assertRaises(dc.DatabaseCapabilityRefusedError):
                    dc.assert_application_entrypoint()
                with self.assertRaises(dc.DatabaseCapabilityRefusedError):
                    dc.issue_application_database_config()  # ambient DATABASE_URL is set
                seen = []
                worker = threading.Thread(target=lambda: seen.append(dc.current_execution_context()))
                worker.start()
                worker.join()
                self.assertEqual(seen, [dc.ExecutionContext.SERVER_TEST])


        if __name__ == "__main__":
            unittest.main()
        """
    )

    def _run_probe(self, form: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            tests_dir = Path(tmp) / "tests"
            tests_dir.mkdir()
            (tests_dir / "test_probe.py").write_text(self.PROBE, encoding="utf-8")
            args = {
                "discover": ["-m", "unittest", "discover", "tests"],
                "dotted": ["-m", "unittest", "tests.test_probe"],
                "file": [str(tests_dir / "test_probe.py")],
            }[form]
            return run_python(args, cwd=tmp, env=self.AMBIENT)

    def test_unittest_discover_form_is_server_test(self) -> None:
        result = self._run_probe("discover")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("OK", result.stderr)

    def test_unittest_dotted_module_form_is_server_test(self) -> None:
        result = self._run_probe("dotted")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("OK", result.stderr)

    def test_raw_test_file_form_is_server_test(self) -> None:
        result = self._run_probe("file")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("OK", result.stderr)


if __name__ == "__main__":
    unittest.main()
