"""Server Connection Credentials & Trusted SSH Transport ADR (docs/decisions/
server-connection-credentials-adr.md) §5.6: the master-key boundary and the
authenticated-encryption primitive for the Workspace-scoped `Credential`
entity.

This module is deliberately low-level infrastructure (ADR §5.1), not a
domain concept -- the same posture as the transport primitive in
`environment-operation-pilot-foundation-phase1-adr.md` §5.2. It owns
exactly three things:

- resolving the single active master key according to the explicit runtime
  mode contract (§5.6.1/§5.6.2), fail-closed when it is
  missing/unreadable/invalid (§5.6.3);
- encrypting one in-memory secret bundle to a single Fernet token
  (AES-128-CBC + HMAC-SHA256 encrypt-then-MAC -- authenticated encryption,
  never called "AEAD" here: Fernet takes no associated data, §5.6);
- decrypting a stored token back to the bundle, with a deterministic
  failure category for a corrupt token / wrong key.

The plaintext bundle exists only as a local value inside the caller; this
module never logs it, never logs the master key, never returns either in
an exception message. `CredentialStorageUnavailable`/`CredentialDecryptionError`
carry only fixed, secret-free text (§5.5.1, §7 INV-INJECTION /
INV-MASTER-KEY-OFF-ENV).
"""

from __future__ import annotations

import json
import logging
import os
import threading

from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger("uvicorn.error")

# §5.6.1: the subsystem runtime-mode flag (NOT a secret -- an ordinary
# `Environment=` value is fine for the flag itself). Default is `production`;
# absent/empty/unrecognized is treated as `production` (fail-safe). The dev
# path is unlocked ONLY by the exact literal `development`.
CREDENTIAL_MODE_ENV_VAR = "CRAFTCORE_CREDENTIAL_MODE"
CREDENTIAL_MASTER_KEY_ENV_VAR = "CRAFTCORE_CREDENTIAL_MASTER_KEY"
# §5.6.2: the systemd credential name. systemd exposes loaded credentials as
# files inside `$CREDENTIALS_DIRECTORY` (a service-private 0700 tmpfs dir),
# never as environment variables and never visible in /proc/<pid>/environ.
SYSTEMD_CREDENTIAL_NAME = "craftcore_credential_master_key"
SYSTEMD_CREDENTIALS_DIRECTORY_ENV_VAR = "CREDENTIALS_DIRECTORY"

_STORAGE_UNAVAILABLE_MESSAGE = "Credential storage is not configured on the server."
_DECRYPTION_FAILED_MESSAGE = "The stored credential secret could not be decrypted."


class CredentialStorageUnavailable(Exception):
    """§5.6.3: the master key for the active mode is
    missing/unreadable/invalid. Every credential-bearing entry point maps
    this to a fixed, safe response and performs zero SSH; the rest of the
    backend (chat, Stage 3 CRUD, legacy `credential_ref`, the global
    fallback key) keeps working and the server does not crash.

    `str(exc)` is always the fixed `_STORAGE_UNAVAILABLE_MESSAGE` -- it
    never names which source was probed or why it was invalid (§5.6.3).
    """

    def __init__(self) -> None:
        super().__init__(_STORAGE_UNAVAILABLE_MESSAGE)


class CredentialDecryptionError(Exception):
    """§5.6 failure behavior: one stored row's ciphertext is corrupt or was
    written under a different key. This row resolves fail-closed (zero
    SSH); other rows are unaffected. Fixed, secret-free text.
    """

    def __init__(self) -> None:
        super().__init__(_DECRYPTION_FAILED_MESSAGE)


def _resolve_mode() -> str:
    raw = os.environ.get(CREDENTIAL_MODE_ENV_VAR, "")
    return "development" if raw.strip() == "development" else "production"


def _read_systemd_credential_master_key() -> str | None:
    """Return the raw master-key text from the systemd credential file, or
    None when the file is absent/unreadable. §5.6.2: production reads ONLY
    from here.
    """
    directory = os.environ.get(SYSTEMD_CREDENTIALS_DIRECTORY_ENV_VAR, "").strip()
    if not directory:
        return None
    path = os.path.join(directory, SYSTEMD_CREDENTIAL_NAME)
    try:
        with open(path, "rb") as handle:
            return handle.read().decode("ascii", errors="strict").strip()
    except (OSError, UnicodeDecodeError):
        return None


def _coerce_fernet(raw_key: str | None) -> Fernet | None:
    if not raw_key:
        return None
    try:
        return Fernet(raw_key.encode("ascii"))
    except (ValueError, TypeError):
        return None


def _build_fernet() -> Fernet:
    """§5.6.2: resolve the active master key by mode and return a ready
    Fernet. Raise `CredentialStorageUnavailable` (fixed text, no detail)
    when the active mode cannot produce a valid key.
    """
    mode = _resolve_mode()
    systemd_key = _read_systemd_credential_master_key()

    if mode == "production":
        if os.environ.get(CREDENTIAL_MASTER_KEY_ENV_VAR):
            # §5.6.2: never read it in production, never log its value.
            logger.warning(
                "ignoring %s: credential mode is production", CREDENTIAL_MASTER_KEY_ENV_VAR
            )
        fernet = _coerce_fernet(systemd_key)
        if fernet is None:
            raise CredentialStorageUnavailable()
        return fernet

    # development: systemd credential file takes precedence if it happens to
    # be present, otherwise the environment variable. The dev mode never
    # substitutes a key on its own -- an absent/invalid key still fails
    # closed (§5.6.2).
    fernet = _coerce_fernet(systemd_key) or _coerce_fernet(
        os.environ.get(CREDENTIAL_MASTER_KEY_ENV_VAR)
    )
    if fernet is None:
        raise CredentialStorageUnavailable()
    return fernet


class CredentialEncryption:
    """Process-wide accessor for the credential master key. The resolved
    Fernet is cached after the first successful resolution; `reset_cache()`
    forces re-resolution (used by tests that vary the runtime-mode
    environment, and available operationally if the key file is
    provisioned after start).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._fernet: Fernet | None = None

    def reset_cache(self) -> None:
        with self._lock:
            self._fernet = None

    def _fernet_or_raise(self) -> Fernet:
        with self._lock:
            if self._fernet is None:
                self._fernet = _build_fernet()
            return self._fernet

    def is_available(self) -> bool:
        try:
            self._fernet_or_raise()
            return True
        except CredentialStorageUnavailable:
            return False

    def encrypt_bundle(self, bundle: dict[str, object]) -> bytes:
        """Serialize the in-memory secret bundle to UTF-8 JSON and encrypt
        it as a single Fernet token. Raises `CredentialStorageUnavailable`
        when the master key is not available for the active mode.
        """
        fernet = self._fernet_or_raise()
        plaintext = json.dumps(bundle, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        return fernet.encrypt(plaintext)

    def decrypt_bundle(self, ciphertext: bytes) -> dict[str, object]:
        """Inverse of `encrypt_bundle`. Raises `CredentialStorageUnavailable`
        when the master key is unavailable, and `CredentialDecryptionError`
        when this specific token is corrupt / was written under another key.
        """
        fernet = self._fernet_or_raise()
        try:
            plaintext = fernet.decrypt(bytes(ciphertext))
        except (InvalidToken, TypeError, ValueError) as exc:
            raise CredentialDecryptionError() from exc
        try:
            loaded = json.loads(plaintext.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise CredentialDecryptionError() from exc
        if not isinstance(loaded, dict):
            raise CredentialDecryptionError()
        return loaded


credential_encryption = CredentialEncryption()
