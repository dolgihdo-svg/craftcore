"""Server Connection Credentials & Trusted SSH Transport ADR §5.6 / §10:
the authenticated-encryption primitive and the explicit runtime-mode
master-key contract (blocker 3).
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cryptography.fernet import Fernet

from app.credential_encryption import (
    CREDENTIAL_MASTER_KEY_ENV_VAR,
    CREDENTIAL_MODE_ENV_VAR,
    SYSTEMD_CREDENTIAL_NAME,
    SYSTEMD_CREDENTIALS_DIRECTORY_ENV_VAR,
    CredentialDecryptionError,
    CredentialStorageUnavailable,
    credential_encryption,
)

_KEY_A = Fernet.generate_key().decode()
_KEY_B = Fernet.generate_key().decode()


class _Env:
    """Enter a clean, fully-controlled credential environment and reset the
    module cache on both entry and exit.
    """

    def __init__(self, **env: str) -> None:
        self._env = env

    def __enter__(self):
        base = {k: v for k, v in os.environ.items()
                if k not in {CREDENTIAL_MODE_ENV_VAR, CREDENTIAL_MASTER_KEY_ENV_VAR,
                             SYSTEMD_CREDENTIALS_DIRECTORY_ENV_VAR}}
        base.update(self._env)
        self._p = patch.dict(os.environ, base, clear=True)
        self._p.start()
        credential_encryption.reset_cache()
        return self

    def __exit__(self, *exc) -> None:
        self._p.stop()
        credential_encryption.reset_cache()


def _systemd_dir(key_text: str) -> str:
    d = tempfile.mkdtemp()
    with open(os.path.join(d, SYSTEMD_CREDENTIAL_NAME), "w") as handle:
        handle.write(key_text)
    return d


class EncryptionRoundtripTest(unittest.TestCase):
    def test_roundtrip_both_auth_types(self) -> None:
        with _Env(**{CREDENTIAL_MODE_ENV_VAR: "development", CREDENTIAL_MASTER_KEY_ENV_VAR: _KEY_A}):
            for bundle in (
                {"private_key": "-----BEGIN KEY-----\nabc\n", "passphrase": "pp"},
                {"password": "hunter2"},
            ):
                token = credential_encryption.encrypt_bundle(bundle)
                self.assertNotIn(b"hunter2", token)
                self.assertNotIn(b"BEGIN KEY", token)
                self.assertEqual(credential_encryption.decrypt_bundle(token), bundle)

    def test_two_encryptions_of_same_value_differ(self) -> None:
        with _Env(**{CREDENTIAL_MODE_ENV_VAR: "development", CREDENTIAL_MASTER_KEY_ENV_VAR: _KEY_A}):
            a = credential_encryption.encrypt_bundle({"password": "x"})
            b = credential_encryption.encrypt_bundle({"password": "x"})
            self.assertNotEqual(a, b)

    def test_corrupt_ciphertext_is_a_defined_failure(self) -> None:
        with _Env(**{CREDENTIAL_MODE_ENV_VAR: "development", CREDENTIAL_MASTER_KEY_ENV_VAR: _KEY_A}):
            token = credential_encryption.encrypt_bundle({"password": "x"})
            with self.assertRaises(CredentialDecryptionError):
                credential_encryption.decrypt_bundle(token[:-4] + b"AAAA")
            with self.assertRaises(CredentialDecryptionError):
                credential_encryption.decrypt_bundle(b"not-a-token")

    def test_wrong_key_cannot_decrypt(self) -> None:
        with _Env(**{CREDENTIAL_MODE_ENV_VAR: "development", CREDENTIAL_MASTER_KEY_ENV_VAR: _KEY_A}):
            token = credential_encryption.encrypt_bundle({"password": "x"})
        with _Env(**{CREDENTIAL_MODE_ENV_VAR: "development", CREDENTIAL_MASTER_KEY_ENV_VAR: _KEY_B}):
            with self.assertRaises(CredentialDecryptionError):
                credential_encryption.decrypt_bundle(token)

    def test_systemd_dev_and_env_dev_give_same_result(self) -> None:
        with _Env(**{CREDENTIAL_MODE_ENV_VAR: "development", CREDENTIAL_MASTER_KEY_ENV_VAR: _KEY_A}):
            token = credential_encryption.encrypt_bundle({"password": "abc"})
        with _Env(**{CREDENTIAL_MODE_ENV_VAR: "development",
                     SYSTEMD_CREDENTIALS_DIRECTORY_ENV_VAR: _systemd_dir(_KEY_A)}):
            self.assertEqual(credential_encryption.decrypt_bundle(token), {"password": "abc"})


class MasterKeyModeTest(unittest.TestCase):
    def test_production_with_valid_systemd_credential_is_available(self) -> None:
        with _Env(**{SYSTEMD_CREDENTIALS_DIRECTORY_ENV_VAR: _systemd_dir(_KEY_A)}):
            self.assertTrue(credential_encryption.is_available())
            token = credential_encryption.encrypt_bundle({"password": "p"})
            self.assertEqual(credential_encryption.decrypt_bundle(token), {"password": "p"})

    def test_production_without_systemd_credential_fails_closed(self) -> None:
        with _Env():
            self.assertFalse(credential_encryption.is_available())
            with self.assertRaises(CredentialStorageUnavailable):
                credential_encryption.encrypt_bundle({"password": "p"})

    def test_production_with_malformed_systemd_credential_fails_closed(self) -> None:
        with _Env(**{SYSTEMD_CREDENTIALS_DIRECTORY_ENV_VAR: _systemd_dir("not-base64!!")}):
            self.assertFalse(credential_encryption.is_available())

    def test_production_ignores_env_master_key_even_when_set(self) -> None:
        with _Env(**{CREDENTIAL_MASTER_KEY_ENV_VAR: _KEY_A}):
            # No systemd credential -> still fail closed; env key not consulted.
            self.assertFalse(credential_encryption.is_available())

    def test_env_key_without_development_mode_is_ignored(self) -> None:
        for mode in ("", "prod", "Production", "dev", "DEVELOPMENT"):
            with _Env(**{CREDENTIAL_MODE_ENV_VAR: mode, CREDENTIAL_MASTER_KEY_ENV_VAR: _KEY_A}):
                self.assertFalse(credential_encryption.is_available(), mode)

    def test_development_mode_with_env_key_is_available(self) -> None:
        with _Env(**{CREDENTIAL_MODE_ENV_VAR: "development", CREDENTIAL_MASTER_KEY_ENV_VAR: _KEY_A}):
            self.assertTrue(credential_encryption.is_available())

    def test_development_mode_without_key_fails_closed(self) -> None:
        with _Env(**{CREDENTIAL_MODE_ENV_VAR: "development"}):
            self.assertFalse(credential_encryption.is_available())

    def test_no_path_logs_or_returns_the_master_key_value(self) -> None:
        import logging

        with self.assertLogs("uvicorn.error", level="WARNING") as logs:
            with _Env(**{CREDENTIAL_MASTER_KEY_ENV_VAR: _KEY_A}):
                credential_encryption.is_available()
        joined = "\n".join(logs.output)
        self.assertNotIn(_KEY_A, joined)
        self.assertIn("ignoring", joined.lower())


if __name__ == "__main__":
    unittest.main()
