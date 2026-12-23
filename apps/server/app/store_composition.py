"""Explicit Database Configuration and Test PostgreSQL Isolation ADR
(docs/decisions/explicit-database-configuration-and-test-postgresql-
isolation-adr.md, Accepted Revision 2) -- Phase B, stage B1: the Store
composition core.

A DB-backed module-level name (`device_store`, `chats`, ...) used to be a
real Store that read `DATABASE_URL` (or a built-in default) at import. It
becomes a `StoreHandle`: a module-level compatibility surface that carries
NO database capability until `bind_all(config)` is called explicitly with a
typed configuration object from `database_config` (ADR §5.2, §5.12 C1).

The handle is deliberately dumb:

* it never reads the environment, never calls an issuer, never decides
  whether the process is an application or a test, never proves a Test DB
  and never connects. All of that belongs to `database_config` (Phase A);
* the only code here that chooses an issuer is `compose_*` below -- one
  explicit function per composition boundary, called by application
  startup or by a DB test's bootstrap, never by a Store call;
* registering a handle never binds it. A handle created after a
  composition stays unbound until the next explicit `bind_all`.

Contract of an unbound handle (this is what keeps existing DB-free tests
working):

* a name that is a method of the Store class returns a patchable
  placeholder; CALLING the placeholder raises `DatabaseNotComposedError`;
* `_database_url` raises `DatabaseNotComposedError`;
* any other name is an ordinary `AttributeError`, so `getattr(h, x, None)`
  and `hasattr` keep their normal meaning.

A bound handle delegates attribute reads to the real Store. Its writable
surface is deliberately tiny: ONLY the methods of the Store class can be
replaced or restored through a handle (`patch.object(handle, "m", ...)`,
`handle.m = fake`, `del handle.m`), and a replacement of a bound handle
lands on the real Store, so the Store's own `self.m()` calls see it --
exactly what patching the singleton instance did. Nothing else can be
written or deleted through a handle: not the internal composition state
(`_sh_*`), not `_database_url` (read-only after the bind, loud before it),
not any data or unknown attribute. Otherwise a handle would be a mutable
namespace through which a Store, a class or a database URL could be
injected without `bind_all` (ADR §5.12 C1). A handle captured before the
bind (a default argument, a module-level alias) is the same object as the
module-level name and sees the Store after the bind.

The future Store contract this core is written for is `Store(config)` with
an `ApplicationDatabaseConfig` or a `VerifiedTestDatabaseConfig`. No
existing Store is migrated by this module (that is B2).

There is deliberately NO public reset or rebind-to-another-database API:
a process cannot switch a bound Store to a different database.
"""

from __future__ import annotations

import threading
from types import MappingProxyType
from typing import Any, Mapping

from .database_config import (
    ApplicationDatabaseConfig,
    DatabaseCapabilityRefusedError,
    ExecutionContext,
    ProofConnectionOpener,
    VerifiedTestDatabaseConfig,
    assert_application_entrypoint,
    current_execution_context,
    issue_application_database_config,
    issue_verified_test_database_config,
)

DatabaseConfig = ApplicationDatabaseConfig | VerifiedTestDatabaseConfig


def database_url_from_config(config: object) -> str:
    """The runtime URL of an ALREADY ISSUED typed configuration.

    The one thing every DB-backed Store constructor does with its argument
    (`Store(config)`, ADR §5.1.3). Only a concrete `ApplicationDatabaseConfig`
    or `VerifiedTestDatabaseConfig` is accepted -- not a `str`, `None`, a
    dict or an object that merely has a `.url`. It reads no environment,
    issues nothing, decides no context and proves nothing: whether the
    process may hold this configuration was decided where it was issued and
    is enforced again by `bind_all`."""
    if not isinstance(config, (ApplicationDatabaseConfig, VerifiedTestDatabaseConfig)):
        raise DatabaseCapabilityRefusedError(
            "store_config_type_refused",
            "A DB-backed Store requires an ApplicationDatabaseConfig or a VerifiedTestDatabaseConfig.",
        )
    return config.url


class DatabaseNotComposedError(Exception):
    """A DB-backed Store was used before an explicit, permitted composition.

    Deliberately NOT a `psycopg` error, an `OSError` or a
    `DatabaseConfigurationError`: it must stay distinguishable from "the
    database is unreachable" and from a configuration refusal, and must
    never be mistaken for either by a catch block. The message names only
    the Store and the member, never a URL."""

    reason = "store_not_composed"

    def __init__(self, store_name: str, member: str | None = None) -> None:
        subject = store_name if member is None else f"{store_name}.{member}"
        super().__init__(f"{subject}: the DB-backed Store was used before database composition.")


class _UnboundStoreMethod:
    """What an unbound handle returns for a Store method. Patchable and
    replaceable; calling it is the fail-closed act."""

    def __init__(self, store_name: str, method: str) -> None:
        self._store_name = store_name
        self._method = method

    def __call__(self, *args: object, **kwargs: object) -> Any:
        raise DatabaseNotComposedError(self._store_name, self._method)

    def __repr__(self) -> str:
        return f"<unbound Store method {self._store_name}.{self._method}>"


_INTERNAL_NAMES = frozenset({"_sh_store_class", "_sh_store", "_sh_overrides"})


def _is_store_method(store_class: type, name: str) -> bool:
    """The only names a handle lets external code replace or restore: the
    (non-dunder) callables of the Store class, private ones such as
    `_connect` included. The `_sh_` prefix is reserved for the handle."""
    if name.startswith("_sh_") or (name.startswith("__") and name.endswith("__")):
        return False
    return callable(getattr(store_class, name, None))


def _mutation_refused(store_class: type, name: str) -> DatabaseCapabilityRefusedError:
    # The message names the attribute only -- never the value being written.
    return DatabaseCapabilityRefusedError(
        "handle_mutation_refused",
        f"{store_class.__name__} handle: only Store methods can be replaced or restored "
        f"through a handle; {name!r} is not one.",
    )


class StoreHandle:
    """Module-level compatibility handle for one DB-backed Store class.

    Its composition-internal state lives in three slots and is set only by
    this module's own code (`__init__`, `_publish_store`) through
    `object.__setattr__`; the public attribute protocol below never writes
    it, and nothing on the handle binds it. The handle has no `__dict__` of
    its own: `handle.__dict__` is a read-only view of the method overrides
    (`unittest.mock` reads it to tell a local attribute from an inherited
    one), so `vars(handle)[...]` cannot inject anything either.

    Overrides exist only for an UNBOUND handle (a DB-free test patching a
    Store method before any composition); once bound, a replacement lands on
    the real Store. Only Store methods are ever overridden, and an override
    is only ever served for a Store-method name."""

    __slots__ = _INTERNAL_NAMES

    def __init__(self, store_class: type) -> None:
        if not isinstance(store_class, type):
            raise TypeError("StoreHandle requires a Store class")
        object.__setattr__(self, "_sh_store_class", store_class)
        object.__setattr__(self, "_sh_store", None)
        object.__setattr__(self, "_sh_overrides", {})
        _COMPOSITION.register(self)

    @property
    def __dict__(self) -> Mapping[str, Any]:  # type: ignore[override]
        return MappingProxyType(self._sh_overrides)

    # -- attribute protocol -----------------------------------------------------

    def __getattr__(self, name: str) -> Any:
        # Reached only when normal lookup fails (the class has no Store names).
        if name in _INTERNAL_NAMES:  # not initialised (copy/unpickle): no recursion
            raise AttributeError(name)
        store_class = self._sh_store_class
        if name in self._sh_overrides and _is_store_method(store_class, name):
            return self._sh_overrides[name]
        store = self._sh_store
        if store is not None:
            return getattr(store, name)
        if name == "_database_url":
            raise DatabaseNotComposedError(store_class.__name__, name)
        if _is_store_method(store_class, name):
            return _UnboundStoreMethod(store_class.__name__, name)
        raise AttributeError(f"{store_class.__name__!r} object has no attribute {name!r}")

    def __setattr__(self, name: str, value: object) -> None:
        if not _is_store_method(self._sh_store_class, name):
            raise _mutation_refused(self._sh_store_class, name)
        store = self._sh_store
        if store is not None and name not in self._sh_overrides:
            setattr(store, name, value)  # patching the handle == patching the Store
        else:
            self._sh_overrides[name] = value  # unbound (or already overridden on the handle)

    def __delattr__(self, name: str) -> None:
        if not _is_store_method(self._sh_store_class, name):
            raise _mutation_refused(self._sh_store_class, name)
        if name in self._sh_overrides:
            del self._sh_overrides[name]
        elif self._sh_store is not None:
            delattr(self._sh_store, name)
        else:
            raise AttributeError(name)

    def __repr__(self) -> str:
        state = "unbound" if self._sh_store is None else "bound"
        return f"<StoreHandle {self._sh_store_class.__name__} {state}>"


def _build_store(handle: StoreHandle, config: DatabaseConfig) -> Any:
    """Composition-internal: construct (not publish) the real Store."""
    return handle._sh_store_class(config)


def _publish_store(handle: StoreHandle, store: Any) -> None:
    """Composition-internal: the ONLY writer of `_sh_store` after `__init__`.
    A module-level function, not a handle method, so nothing reachable
    through a handle can call it."""
    object.__setattr__(handle, "_sh_store", store)


class _Composition:
    """Process-scoped registry + the active configuration. One object so
    DB-free tests can swap it wholesale (there is no production reset)."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.handles: list[StoreHandle] = []
        self.config: DatabaseConfig | None = None

    def register(self, handle: StoreHandle) -> None:
        # Registration is bookkeeping only: it never binds and never issues.
        with self.lock:
            self.handles.append(handle)


_COMPOSITION = _Composition()


def bind_all(config: DatabaseConfig) -> None:
    """Bind every registered, still-unbound handle to a real Store built from
    `config`.

    * Only a typed `ApplicationDatabaseConfig` / `VerifiedTestDatabaseConfig`
      is accepted, and only in the matching execution context (ADR §5.11,
      §5.12); anything else is a refusal before anything is built.
    * Two phases: every Store is constructed locally first; only when all
      constructors succeeded are the handles published. A failing
      constructor leaves every handle exactly as it was.
    * The same database identity again is idempotent (bound handles are
      kept -- no second Store -- and handles registered since are bound).
      A different identity is refused before anything is published.
    """
    if not isinstance(config, (ApplicationDatabaseConfig, VerifiedTestDatabaseConfig)):
        raise DatabaseCapabilityRefusedError(
            "bind_config_type_refused",
            "Stores can only be bound to an ApplicationDatabaseConfig or a VerifiedTestDatabaseConfig.",
        )
    context = current_execution_context()
    expected = (
        ExecutionContext.APPLICATION
        if isinstance(config, ApplicationDatabaseConfig)
        else ExecutionContext.SERVER_TEST
    )
    if context is not expected:
        raise DatabaseCapabilityRefusedError(
            "bind_config_context_mismatch",
            f"A {type(config).__name__} cannot be bound in a {context.value} execution context.",
        )
    composition = _COMPOSITION
    with composition.lock:
        active = composition.config
        if active is not None and active.url != config.url:
            raise DatabaseCapabilityRefusedError(
                "bind_identity_conflict",
                "The Stores are already bound to a different database; a process cannot switch databases.",
            )
        pending = [handle for handle in composition.handles if handle._sh_store is None]
        built = [(handle, _build_store(handle, config)) for handle in pending]  # phase 1: may raise, publishes nothing
        for handle, store in built:  # phase 2: cannot fail
            _publish_store(handle, store)
        if active is None:
            composition.config = config


def composed_database_config() -> DatabaseConfig:
    """The typed configuration the Stores were bound to. Never reads the
    environment and never re-runs an issuer."""
    config = _COMPOSITION.config
    if config is None:
        raise DatabaseNotComposedError("database composition")
    return config


def compose_server_test_stores(
    *,
    environ: Mapping[str, str] | None = None,
    open_connection: ProofConnectionOpener | None = None,
) -> None:
    """Server-test composition: a `VerifiedTestDatabaseConfig` from the
    Phase A issuer (context, explicit CRAFTCORE_TEST_*, static deny,
    bounded read-only proof), then `bind_all`. `environ` and
    `open_connection` are the issuer's own seams, passed through."""
    bind_all(issue_verified_test_database_config(environ=environ, open_connection=open_connection))


def compose_stores_for_application_startup(
    *,
    environ: Mapping[str, str] | None = None,
    open_connection: ProofConnectionOpener | None = None,
) -> None:
    """The composition path of application startup (ADR §5.12 C3 / T8).

    In a server-test process the very same path composes from a
    `VerifiedTestDatabaseConfig` -- an `ApplicationDatabaseConfig` is never
    issued there, whatever `DATABASE_URL` is inherited. Otherwise this is
    the application entrypoint: the positive application assertion, then
    the `ApplicationDatabaseConfig` issuer."""
    if current_execution_context() is ExecutionContext.SERVER_TEST:
        compose_server_test_stores(environ=environ, open_connection=open_connection)
        return
    assert_application_entrypoint()
    bind_all(issue_application_database_config(environ=environ))


__all__ = [
    "DatabaseConfig",
    "DatabaseNotComposedError",
    "StoreHandle",
    "bind_all",
    "compose_server_test_stores",
    "compose_stores_for_application_startup",
    "composed_database_config",
    "database_url_from_config",
]
