"""Explicit Database Configuration and Test PostgreSQL Isolation ADR
(docs/decisions/explicit-database-configuration-and-test-postgresql-
isolation-adr.md, Accepted Revision 2) -- Phase A: the central
configuration / execution-context foundation.

This module is the ONE place where PostgreSQL configuration is read from
the environment and validated (ADR §5.1.4). It is deliberately additive:
in Phase A nothing in the application imports it, no Store uses it, and
the Store-local default-URL / environment-fallback sites are untouched
(they are Phase B). Importing this module reads no environment variable,
opens no connection and issues no configuration object.

Two typed configuration objects exist, and exactly two issuers (ADR §5.12
C1):

* `ApplicationDatabaseConfig` -- issued by
  `issue_application_database_config()` from the explicit `DATABASE_URL`,
  only in an `application` execution context (§5.1, §5.3).
* `VerifiedTestDatabaseConfig` -- issued by
  `issue_verified_test_database_config()` from the explicit
  `CRAFTCORE_TEST_DATABASE_URL` + `CRAFTCORE_TEST_DATABASE_NAME`, only in a
  `server-test` execution context and only after a static layer (naming
  contract + Known Production DB Identity deny) AND a bounded read-only
  server-side proof (`current_database()` + the
  `craftcore-test-database:v1` marker) (§5.6, §5.7). It NEVER reads
  `DATABASE_URL` as a source: an inherited `DATABASE_URL` is at most a
  deny-signal (§5.7, §5.11).

Execution context (§5.12 C2) is fail-closed and decided BEFORE any DB
environment variable is read:

1. test evidence -> `server-test`, and `ApplicationDatabaseConfig` is not
   issued to anyone. Test evidence is either an unittest run on the stack
   of ANY thread of this process (see `_detect_unittest_run`) or an
   explicit `register_server_test_context()`;
2. otherwise `application` ONLY after the positive
   `assert_application_entrypoint()`;
3. otherwise `unknown`, and every DB capability is refused.

Threat model (ADR §2.3): accidental operator/test misconfiguration -- not
someone who deliberately forges the context or edits this module.

This module contains no built-in database URL of any kind and no fallback
(ADR §5.1.4). The Known Production DB Identity below is deny-only metadata
(a database name and a loopback port); it cannot be assembled into a
connection string.
"""

from __future__ import annotations

import enum
import inspect
import ipaddress
import os
import re
import sys
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Mapping

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo

# -- configuration keys and non-secret constants (ADR §5.1.4 "allowed") --------

APPLICATION_DATABASE_URL_ENV = "DATABASE_URL"
TEST_DATABASE_URL_ENV = "CRAFTCORE_TEST_DATABASE_URL"
TEST_DATABASE_NAME_ENV = "CRAFTCORE_TEST_DATABASE_NAME"

TEST_DATABASE_MARKER = "craftcore-test-database:v1"
TEST_DATABASE_NAME_PATTERN = re.compile(r"^craftcore_test_[a-z0-9_]{1,40}$")

# Known Production DB Identity (ADR §5.7 deny contract): structured,
# non-secret, deny-only. Never a connection target.
KNOWN_PRODUCTION_DATABASE_NAME = "ai_business_platform"
KNOWN_PRODUCTION_LOOPBACK_PORT = 5433

_LOOPBACK = "loopback"
_DEFAULT_POSTGRES_PORT = 5432

# The ONLY statement the verification connection ever executes (ADR §5.7):
# one read of the server-side database name and its shared-catalog comment
# (the marker). No DDL, no DML, no function with side effects.
_TEST_DATABASE_PROOF_SQL = (
    "SELECT current_database(), shobj_description(d.oid, 'pg_database') "
    "FROM pg_database AS d WHERE d.datname = current_database()"
)
# Bounds for the verification connection (ADR §5.7 "bounded read-only").
# `default_transaction_read_only` is defence in depth next to the
# connection-level read-only transaction.
_PROOF_CONNECT_TIMEOUT_SECONDS = 5
_PROOF_SESSION_OPTIONS = (
    "-c default_transaction_read_only=on "
    "-c statement_timeout=5000 "
    "-c lock_timeout=2000 "
    "-c idle_in_transaction_session_timeout=10000"
)
_PROOF_APPLICATION_NAME = "craftcore-test-database-proof"


# -- controlled configuration errors --------------------------------------------


class DatabaseConfigurationError(Exception):
    """Base of every controlled DB configuration refusal. `reason` is a
    stable machine-readable code. Messages never contain a database URL,
    a password, a raw environment value or driver exception text."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class MissingDatabaseConfigurationError(DatabaseConfigurationError):
    """A required explicit configuration value is absent or blank."""


class InvalidDatabaseConfigurationError(DatabaseConfigurationError):
    """An explicit configuration value is present but malformed,
    incomplete or conflicting."""


class DatabaseCapabilityRefusedError(DatabaseConfigurationError):
    """DB capability refused: wrong/unknown execution context, or a typed
    configuration object constructed outside its issuer."""


class RejectedTestDatabaseError(DatabaseConfigurationError):
    """A Test DB target was rejected by the static layer or the
    server-side proof (ADR §5.7)."""


# -- execution context (ADR §5.12 C2) --------------------------------------------


class ExecutionContext(enum.Enum):
    """`ServerTestExecutionContext` of ADR §3.3/§5.12: which kind of process
    this is. Process-scoped state, not an entity."""

    APPLICATION = "application"
    SERVER_TEST = "server-test"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ContextEvidence:
    test_run_detected: bool
    test_context_registered: bool
    application_asserted: bool


def classify_execution_context(evidence: ContextEvidence) -> ExecutionContext:
    """Pure, fail-closed decision table (ADR §5.12 C2). Test evidence always
    wins over an application assertion; without either the context is
    `unknown`, never a default to `application`."""
    if evidence.test_run_detected or evidence.test_context_registered:
        return ExecutionContext.SERVER_TEST
    if evidence.application_asserted:
        return ExecutionContext.APPLICATION
    return ExecutionContext.UNKNOWN


class _ProcessState:
    """Process-scoped mutable state. Kept in one object so tests can swap it
    for a fresh one without touching module globals one by one."""

    def __init__(self) -> None:
        self.test_context_registered = False
        self.application_asserted = False
        self.verified_test_configs: dict[tuple[str, str], VerifiedTestDatabaseConfig] = {}


_STATE = _ProcessState()

# The runner modules whose frames prove "a unittest run is in progress".
# Deliberately NOT `unittest.mock` / `unittest.util`: those can legitimately
# be imported or called outside a test run, and merely importing `unittest`
# (which loads `runner`/`main` modules) is no evidence at all.
_UNITTEST_RUNNER_MODULES = frozenset(
    {
        "unittest.__main__",
        "unittest.main",
        "unittest.runner",
        "unittest.loader",
        "unittest.suite",
        "unittest.case",
        "unittest.async_case",
    }
)


def _detect_unittest_run() -> bool:
    """True when ANY thread's current call stack contains a unittest runner
    frame. A unittest run keeps those frames on the main thread's stack for
    its whole duration, whichever way it was started (`python -m unittest
    discover ...`, `python -m unittest tests.test_x`, `python test_x.py`
    with `unittest.main()`), and the check is independent of which thread
    asks -- a worker thread inside a test is still inside that run.

    Fail-closed: if the interpreter cannot expose frames, the process
    cannot be shown to be a non-test process, so this reports True."""
    current_frames = getattr(sys, "_current_frames", None)
    if current_frames is None:
        return True
    frames = current_frames()
    try:
        for top in frames.values():
            frame = top
            while frame is not None:
                if frame.f_globals.get("__name__") in _UNITTEST_RUNNER_MODULES:
                    return True
                frame = frame.f_back
        return False
    finally:
        del frames


def current_execution_context() -> ExecutionContext:
    return classify_execution_context(
        ContextEvidence(
            test_run_detected=_detect_unittest_run(),
            test_context_registered=_STATE.test_context_registered,
            application_asserted=_STATE.application_asserted,
        )
    )


def register_server_test_context() -> None:
    """Explicit positive test evidence: this process is a server-test
    process (ADR §5.12 C2.1, registration). Process-scoped and never
    cleared. A test process needs no registration when it is run by
    unittest -- the run itself is detected -- so this is for a
    non-unittest harness that deliberately wants a Test DB."""
    _STATE.test_context_registered = True


def assert_application_entrypoint() -> None:
    """The positive application-entrypoint assertion (ADR §5.12 C2.2).

    To be called exactly once by the application's own startup path, never
    by import. Refused -- and nothing is asserted -- when the process has
    test evidence, so a test that runs application startup can never turn
    its process into an `application` one (ADR §5.12 C2.1 / T8)."""
    context = current_execution_context()
    if context is ExecutionContext.SERVER_TEST:
        raise DatabaseCapabilityRefusedError(
            "application_assertion_in_server_test_context",
            "The application entrypoint cannot be asserted in a server-test process.",
        )
    _STATE.application_asserted = True


# -- typed configuration objects --------------------------------------------------


class _IssuerToken:
    """Private construction capability: only this module's issuers hold it."""


_ISSUER = _IssuerToken()


def _describe_endpoint(url: str) -> str:
    """Non-secret description (database name and endpoint only) for repr."""
    try:
        params = conninfo_to_dict(url)
    except (psycopg.Error, ValueError):
        return "unparseable"
    return (
        f"dbname={params.get('dbname', '?')!r} "
        f"endpoint={params.get('host', '?')}:{params.get('port', '?')}"
    )


class _IssuedDatabaseConfig:
    """Immutable, redacting, NON-TRANSFERABLE base. `url` is the only
    credential-bearing value and never appears in `repr`.

    A configuration object exists only because one of this module's issuers
    created it in this process, in the execution context that issuer
    checked. Therefore:

    * every construction path passes `__new__`, which requires the private
      issuer token -- a direct call, `copy`, and the `cls.__new__(cls)` a
      crafted pickle stream would use are all refused;
    * the object cannot be serialised (`pickle`, `copy`): a serialised
      capability could be restored in a process with a different or no
      context, bypassing the issuer, the context check and the proof. How a
      spawned worker obtains its own configuration is a Phase B question and
      must preserve those semantics."""

    __slots__ = ("_url",)

    def __new__(cls, *args: object, **kwargs: object):
        if kwargs.get("_issuer") is not _ISSUER:
            raise DatabaseCapabilityRefusedError(
                "direct_construction_refused",
                f"{cls.__name__} can only be issued by the central database configuration boundary.",
            )
        return super().__new__(cls)

    def __init__(self, url: str) -> None:
        object.__setattr__(self, "_url", url)

    @property
    def url(self) -> str:
        return self._url

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(f"{type(self).__name__} is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"{type(self).__name__} is immutable")

    def __reduce_ex__(self, protocol: object) -> tuple[Any, ...]:
        raise DatabaseCapabilityRefusedError(
            "config_serialization_refused",
            f"{type(self).__name__} cannot be serialised or copied; it is issued per process.",
        )

    def __reduce__(self) -> tuple[Any, ...]:
        return self.__reduce_ex__(None)

    def __repr__(self) -> str:
        return f"{type(self).__name__}({_describe_endpoint(self._url)})"

    __str__ = __repr__


class ApplicationDatabaseConfig(_IssuedDatabaseConfig):
    """Validated explicit application PostgreSQL configuration (ADR §5.1).
    Authorises only the production/development application process."""

    __slots__ = ()

    def __init__(self, *, url: str, _issuer: object = None) -> None:
        super().__init__(url)


class VerifiedTestDatabaseConfig(_IssuedDatabaseConfig):
    """A Test PostgreSQL target that passed the static layer and the
    server-side identity proof (ADR §5.6/§5.7). The only DB capability a
    server-test process may hold (ADR §5.11)."""

    __slots__ = ("_database_name",)

    def __init__(self, *, url: str, database_name: str, _issuer: object = None) -> None:
        super().__init__(url)
        object.__setattr__(self, "_database_name", database_name)

    @property
    def database_name(self) -> str:
        return self._database_name

    def with_options(self, options: str) -> VerifiedTestDatabaseConfig:
        """The same verified database with extra libpq session `options`
        (for example a Vault scratch `search_path`). Endpoint, database and
        credentials are unchanged, so no new proof is needed."""
        if not isinstance(options, str) or not options.strip():
            raise InvalidDatabaseConfigurationError(
                "test_database_options_invalid", "Session options must be a non-empty string."
            )
        return VerifiedTestDatabaseConfig(
            url=make_conninfo(self._url, options=options),
            database_name=self._database_name,
            _issuer=_ISSUER,
        )


# -- conninfo parsing ---------------------------------------------------------------


def _parse_conninfo(value: str, *, reason: str, subject: str) -> dict[str, str]:
    """Parse with libpq's own parser (explicit keys only: no PG* environment
    defaults are merged in). Driver error text is never propagated -- it can
    quote a fragment of the string."""
    try:
        return dict(conninfo_to_dict(value))
    except (psycopg.Error, ValueError):
        raise InvalidDatabaseConfigurationError(
            reason, f"{subject} is not a valid PostgreSQL connection string."
        ) from None


def _application_conninfo_params(value: str) -> dict[str, str]:
    params = _parse_conninfo(
        value,
        reason="application_database_url_malformed",
        subject=APPLICATION_DATABASE_URL_ENV,
    )
    if not params.get("dbname", "").strip():
        raise InvalidDatabaseConfigurationError(
            "application_database_url_no_dbname",
            f"{APPLICATION_DATABASE_URL_ENV} must name a database explicitly.",
        )
    return params


def _read_env(environ: Mapping[str, str] | None, key: str) -> str | None:
    source = os.environ if environ is None else environ
    value = source.get(key)
    if value is None:
        return None
    value = value.strip()
    return value or None


# -- application issuer (ADR §5.1 / §5.3) ---------------------------------------------


def issue_application_database_config(
    environ: Mapping[str, str] | None = None,
) -> ApplicationDatabaseConfig:
    """The single application selection point. The execution context is
    decided first; `DATABASE_URL` is read only in an `application` context,
    so a server-test or unknown process never even looks at it. Absence or
    malformation is a controlled error before any connection exists; there
    is no fallback of any kind."""
    context = current_execution_context()
    if context is not ExecutionContext.APPLICATION:
        raise DatabaseCapabilityRefusedError(
            f"application_config_refused_in_{context.value.replace('-', '_')}_context",
            f"ApplicationDatabaseConfig is not issued in a {context.value} execution context.",
        )
    url = _read_env(environ, APPLICATION_DATABASE_URL_ENV)
    if url is None:
        raise MissingDatabaseConfigurationError(
            "application_database_url_missing",
            f"{APPLICATION_DATABASE_URL_ENV} is not set; there is no default database.",
        )
    _application_conninfo_params(url)
    return ApplicationDatabaseConfig(url=url, _issuer=_ISSUER)


# -- Test DB static layer (ADR §5.7) ---------------------------------------------------


def _host_key(host: str) -> str:
    """Normalise a host so loopback spellings compare equal. Unix socket
    directories are local too."""
    normalised = host.strip().lower()
    if normalised in ("", "localhost") or normalised.startswith("/"):
        return _LOOPBACK
    try:
        address = ipaddress.ip_address(normalised.strip("[]"))
    except ValueError:
        return normalised
    return _LOOPBACK if address.is_loopback or address.is_unspecified else normalised


def _endpoints(params: Mapping[str, str]) -> set[tuple[str, int]]:
    """Every (host, port) a conninfo could connect to. `host` and `hostaddr`
    are both considered (either may be the effective one) and multi-value
    lists are expanded, which can only over-match -- the safe direction for
    a deny check. Raises ValueError on a non-numeric port."""
    hosts = [
        entry
        for key in ("host", "hostaddr")
        for entry in (params.get(key) or "").split(",")
        if key in params
    ] or [""]
    ports = [int(entry) for entry in (params.get("port") or "").split(",") if entry.strip()] or [
        _DEFAULT_POSTGRES_PORT
    ]
    return {(_host_key(host), port) for host in hosts for port in ports}


def _ambient_identity(ambient_database_url: str | None) -> tuple[str, set[tuple[str, int]]] | None:
    """Non-secret identity (database name + endpoints) of an inherited
    `DATABASE_URL`. Used ONLY as a deny-signal (ADR §5.7); a value that
    does not parse simply yields no signal and never authorises anything."""
    if not ambient_database_url or not ambient_database_url.strip():
        return None
    try:
        params = dict(conninfo_to_dict(ambient_database_url.strip()))
        return params.get("dbname", ""), _endpoints(params)
    except (psycopg.Error, ValueError):
        return None


def _validate_test_target(
    url: str,
    declared_name: str,
    *,
    ambient_database_url: str | None,
) -> dict[str, str]:
    """Static layer: everything that can be refused before any connection.
    PASSING IS NEVER AUTHORISATION -- only the server-side proof authorises
    (ADR §5.7 "static deny is only a first layer")."""
    params = _parse_conninfo(
        url,
        reason="test_database_url_malformed",
        subject=TEST_DATABASE_URL_ENV,
    )
    if "service" in params:
        raise InvalidDatabaseConfigurationError(
            "test_database_url_uses_service",
            f"{TEST_DATABASE_URL_ENV} must not delegate the endpoint to a connection service.",
        )
    for key in ("host", "port", "dbname"):
        if not params.get(key, "").strip():
            raise InvalidDatabaseConfigurationError(
                "test_database_url_incomplete",
                f"{TEST_DATABASE_URL_ENV} must state host, port and dbname explicitly.",
            )
    if any("," in params.get(key, "") for key in ("host", "hostaddr", "port")):
        raise InvalidDatabaseConfigurationError(
            "test_database_url_multi_host",
            f"{TEST_DATABASE_URL_ENV} must name exactly one endpoint.",
        )
    try:
        endpoints = _endpoints(params)
        port = int(params["port"])
    except ValueError:
        raise InvalidDatabaseConfigurationError(
            "test_database_url_port_invalid", f"{TEST_DATABASE_URL_ENV} has a non-numeric port."
        ) from None
    if not 0 < port < 65536:
        raise InvalidDatabaseConfigurationError(
            "test_database_url_port_invalid", f"{TEST_DATABASE_URL_ENV} has an out-of-range port."
        )

    database = params["dbname"].strip()
    if database != declared_name:
        raise RejectedTestDatabaseError(
            "test_database_name_conflict",
            f"The database in {TEST_DATABASE_URL_ENV} does not match {TEST_DATABASE_NAME_ENV}.",
        )

    # Known Production DB Identity -- deny only (ADR §5.7).
    if database == KNOWN_PRODUCTION_DATABASE_NAME or declared_name == KNOWN_PRODUCTION_DATABASE_NAME:
        raise RejectedTestDatabaseError(
            "deny_known_production_database_name",
            "The Test DB target names the known production database.",
        )
    if (_LOOPBACK, KNOWN_PRODUCTION_LOOPBACK_PORT) in endpoints:
        raise RejectedTestDatabaseError(
            "deny_known_production_endpoint",
            "The Test DB target is the known production PostgreSQL endpoint.",
        )
    # An inherited DATABASE_URL is an additional deny-signal only (ADR §5.7,
    # §5.11): its identity is never a source and never a permission.
    ambient = _ambient_identity(ambient_database_url)
    if ambient is not None:
        ambient_name, ambient_endpoints = ambient
        if ambient_name == database or endpoints & ambient_endpoints:
            raise RejectedTestDatabaseError(
                "deny_ambient_database_url_identity",
                f"The Test DB target matches the identity of the inherited {APPLICATION_DATABASE_URL_ENV}.",
            )

    if not TEST_DATABASE_NAME_PATTERN.fullmatch(database):
        raise RejectedTestDatabaseError(
            "test_database_name_contract",
            "The Test DB name does not follow the craftcore_test_* naming contract.",
        )
    return params


# -- Test DB server-side proof (ADR §5.7) ----------------------------------------------

ProofConnectionOpener = Callable[[str], AbstractContextManager[Any]]


@contextmanager
def _open_proof_connection(
    url: str, *, connect_fn: Callable[..., Any] | None = None
) -> Iterator[Any]:
    """The real verification connection: one bounded connection whose
    transaction is never committed. `connect_fn` exists only so the bounds
    can be checked without a database."""
    connect = psycopg.connect if connect_fn is None else connect_fn
    connection = connect(
        url,
        connect_timeout=_PROOF_CONNECT_TIMEOUT_SECONDS,
        options=_PROOF_SESSION_OPTIONS,
        application_name=_PROOF_APPLICATION_NAME,
        autocommit=False,
    )
    try:
        yield connection
    finally:
        try:
            connection.rollback()
        except Exception:  # noqa: BLE001 -- closing must still happen
            pass
        connection.close()


def _prove_test_database_identity(
    url: str, declared_name: str, open_connection: ProofConnectionOpener
) -> None:
    """Server-side proof: a read-only transaction that runs exactly
    `_TEST_DATABASE_PROOF_SQL` and compares the answer with the declaration.
    Nothing else is ever executed on this connection: no DDL, no DML, no
    Store `initialize()`, no cleanup (ADR §5.7 "exact first-connection
    boundary")."""
    try:
        with open_connection(url) as connection:
            connection.read_only = True
            rows = connection.execute(_TEST_DATABASE_PROOF_SQL).fetchall()
    except Exception as exc:  # noqa: BLE001 -- any failure is a refusal
        raise RejectedTestDatabaseError(
            "test_database_proof_failed",
            f"The Test DB identity proof could not be completed ({type(exc).__name__}).",
        ) from None

    try:
        ((actual_name, marker),) = rows  # exactly one row of exactly two values
    except (TypeError, ValueError):
        raise RejectedTestDatabaseError(
            "test_database_proof_malformed", "The Test DB identity proof returned an unexpected result."
        ) from None
    if not isinstance(actual_name, str) or not (marker is None or isinstance(marker, str)):
        raise RejectedTestDatabaseError(
            "test_database_proof_malformed", "The Test DB identity proof returned an unexpected result."
        )
    if actual_name != declared_name:
        raise RejectedTestDatabaseError(
            "test_database_proof_name_mismatch",
            "The server-side database name does not match the declared Test DB name.",
        )
    if marker is None:
        raise RejectedTestDatabaseError(
            "test_database_marker_missing", "The database carries no Test DB marker."
        )
    if marker != TEST_DATABASE_MARKER:
        raise RejectedTestDatabaseError(
            "test_database_marker_mismatch", "The database carries a wrong Test DB marker."
        )


# -- Test DB issuer (ADR §5.6) ---------------------------------------------------------


def issue_verified_test_database_config(
    *,
    environ: Mapping[str, str] | None = None,
    open_connection: ProofConnectionOpener | None = None,
) -> VerifiedTestDatabaseConfig:
    """The single issuer of `VerifiedTestDatabaseConfig`. On demand, cached
    per process for an unchanged (URL, name) declaration -- but the static
    layer is re-run on every call and only its success permits a cache hit.

    Order (each step refuses before the next runs, and a connection is only
    ever opened by the last one): execution context -> explicit
    `CRAFTCORE_TEST_DATABASE_URL`/`_NAME` -> static layer -> process cache
    (a hit returns here) -> bounded read-only proof. `DATABASE_URL` is read
    only as a deny-signal inside the static layer. `open_connection` is the
    narrow seam for tests."""
    context = current_execution_context()
    if context is not ExecutionContext.SERVER_TEST:
        raise DatabaseCapabilityRefusedError(
            f"test_config_refused_in_{context.value}_context",
            f"VerifiedTestDatabaseConfig is issued only in a server-test context, not {context.value}.",
        )
    url = _read_env(environ, TEST_DATABASE_URL_ENV)
    if url is None:
        raise MissingDatabaseConfigurationError(
            "test_database_url_missing", f"{TEST_DATABASE_URL_ENV} is not set."
        )
    declared_name = _read_env(environ, TEST_DATABASE_NAME_ENV)
    if declared_name is None:
        raise MissingDatabaseConfigurationError(
            "test_database_name_missing", f"{TEST_DATABASE_NAME_ENV} is not set."
        )

    # Every request -- cache hit or not -- first passes the CURRENT static
    # layer, including the current inherited-`DATABASE_URL` deny-signal. A
    # cached proof therefore never outlives a newly created deny condition.
    _validate_test_target(
        url,
        declared_name,
        ambient_database_url=_read_env(environ, APPLICATION_DATABASE_URL_ENV),
    )
    cached = _STATE.verified_test_configs.get((url, declared_name))
    if cached is not None:
        return cached  # static layer just passed; the server-side proof is not repeated

    _prove_test_database_identity(
        url, declared_name, _open_proof_connection if open_connection is None else open_connection
    )
    config = VerifiedTestDatabaseConfig(url=url, database_name=declared_name, _issuer=_ISSUER)
    _STATE.verified_test_configs[(url, declared_name)] = config
    return config


__all__ = [
    "APPLICATION_DATABASE_URL_ENV",
    "ApplicationDatabaseConfig",
    "ContextEvidence",
    "DatabaseCapabilityRefusedError",
    "DatabaseConfigurationError",
    "ExecutionContext",
    "InvalidDatabaseConfigurationError",
    "KNOWN_PRODUCTION_DATABASE_NAME",
    "KNOWN_PRODUCTION_LOOPBACK_PORT",
    "MissingDatabaseConfigurationError",
    "RejectedTestDatabaseError",
    "TEST_DATABASE_MARKER",
    "TEST_DATABASE_NAME_ENV",
    "TEST_DATABASE_URL_ENV",
    "VerifiedTestDatabaseConfig",
    "assert_application_entrypoint",
    "classify_execution_context",
    "current_execution_context",
    "issue_application_database_config",
    "issue_verified_test_database_config",
    "register_server_test_context",
]
