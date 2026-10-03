from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from typing import Protocol
from uuid import uuid4

from .config import AppConfig


KEYCHAIN_SCHEME = "mac_keychain"
FILE_SCHEME = "file"
KEYCHAIN_SERVICE = "com.sovoice.analysis-provider"
_REFERENCE_RE = re.compile(
    rf"(?:{FILE_SCHEME}|{KEYCHAIN_SCHEME}):[0-9a-f]{{32}}"
)


class SecretStoreError(RuntimeError):
    pass


class SecretStore(Protocol):
    scheme: str

    def put(self, reference: str, secret: str) -> None: ...

    def get(self, reference: str) -> str | None: ...

    def delete(self, reference: str) -> None: ...


def validate_secret_reference(value: object) -> str:
    reference = str(value or "").strip()
    if reference and not _REFERENCE_RE.fullmatch(reference):
        raise ValueError("secret reference is invalid")
    return reference


def _validate_secret(reference: str, secret: str) -> None:
    if not reference or ":" not in reference:
        raise ValueError("secret reference is invalid")
    if not secret:
        raise ValueError("secret must not be empty")
    if any(character in secret for character in ("\x00", "\r", "\n")):
        raise ValueError("secret must be a single line")


class MacKeychainSecretStore:
    scheme = KEYCHAIN_SCHEME

    def __init__(self, *, runner=None) -> None:
        if sys.platform != "darwin" and runner is None:
            raise SecretStoreError("macOS Keychain is unavailable on this platform")
        self._runner = runner or subprocess.run

    def _run(self, arguments: list[str], *, input_text: str | None = None):
        return self._runner(
            ["/usr/bin/security", *arguments],
            input=input_text,
            text=True,
            capture_output=True,
            check=False,
        )

    @staticmethod
    def _missing(result) -> bool:
        return result.returncode == 44 or "could not be found" in str(
            result.stderr or ""
        ).lower()

    @staticmethod
    def _require_success(result) -> None:
        if result.returncode != 0:
            detail = str(result.stderr or result.stdout or "").strip()
            raise SecretStoreError(
                "macOS Keychain operation failed"
                + (f": {detail}" if detail else f" (exit {result.returncode})")
            )

    def put(self, reference: str, secret: str) -> None:
        _validate_secret(reference, secret)
        reference_hex = reference.encode("utf-8").hex()
        secret_hex = secret.encode("utf-8").hex()
        script = f"""\
log_user 0
set timeout 10
set reference [encoding convertfrom utf-8 [binary format H* {{{reference_hex}}}]]
set secret [encoding convertfrom utf-8 [binary format H* {{{secret_hex}}}]]
spawn /usr/bin/security add-generic-password -U -s {{{KEYCHAIN_SERVICE}}} -a $reference -l {{SoVoice analysis provider API key}} -w
expect {{
  -exact "password data for new item:" {{}}
  timeout {{ exit 124 }}
  eof {{ exit 1 }}
}}
send -- "$secret\\r"
expect {{
  -exact "retype password for new item:" {{}}
  timeout {{ exit 124 }}
  eof {{ exit 1 }}
}}
send -- "$secret\\r"
expect {{
  eof {{}}
  timeout {{ exit 124 }}
}}
set result [wait]
exit [lindex $result 3]
"""
        result = self._runner(
            ["/usr/bin/expect", "-f", "-"],
            input=script,
            text=True,
            capture_output=True,
            check=False,
        )
        self._require_success(result)

    def get(self, reference: str) -> str | None:
        result = self._run(
            [
                "find-generic-password",
                "-s",
                KEYCHAIN_SERVICE,
                "-a",
                reference,
                "-w",
            ]
        )
        if self._missing(result):
            return None
        self._require_success(result)
        return str(result.stdout or "").rstrip("\r\n")

    def delete(self, reference: str) -> None:
        result = self._run(
            [
                "delete-generic-password",
                "-s",
                KEYCHAIN_SERVICE,
                "-a",
                reference,
            ]
        )
        if self._missing(result):
            return
        self._require_success(result)


class TomlFileSecretStore:
    scheme = FILE_SCHEME

    def __init__(self, path: Path) -> None:
        self.path = path.expanduser()

    def _load(self, *, missing_ok: bool = False) -> dict[str, str]:
        if self.path.is_symlink():
            raise SecretStoreError(f"credential file must not be a symlink: {self.path}")
        try:
            mode = self.path.stat().st_mode & 0o777
            if mode != 0o600:
                raise SecretStoreError(
                    f"credential file permissions must be 0600, got {mode:04o}: {self.path}"
                )
            with self.path.open("rb") as handle:
                raw = tomllib.load(handle)
        except FileNotFoundError:
            if missing_ok:
                return {}
            raise
        values = raw.get("secrets")
        if not isinstance(values, dict) or any(
            not isinstance(reference, str) or not isinstance(secret, str)
            for reference, secret in values.items()
        ):
            raise SecretStoreError(
                f"credential file must contain a [secrets] string table: {self.path}"
            )
        return dict(values)

    def _write(self, values: Mapping[str, str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        contents = "[secrets]\n" + "".join(
            f"{json.dumps(reference)} = {json.dumps(secret)}\n"
            for reference, secret in sorted(values.items())
        )
        descriptor, temporary_name = tempfile.mkstemp(
            dir=self.path.parent,
            prefix=f".{self.path.name}.",
        )
        temporary_path = Path(temporary_name)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                descriptor = -1
                handle.write(contents)
                handle.flush()
                os.fsync(handle.fileno())
            temporary_path.replace(self.path)
            self.path.chmod(0o600)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            temporary_path.unlink(missing_ok=True)

    def put(self, reference: str, secret: str) -> None:
        _validate_secret(reference, secret)
        values = self._load(missing_ok=True)
        values[reference] = secret
        self._write(values)

    def get(self, reference: str) -> str | None:
        return self._load().get(reference)

    def delete(self, reference: str) -> None:
        values = self._load(missing_ok=True)
        if reference in values:
            del values[reference]
            self._write(values)


class SecretStoreManager:
    def __init__(
        self,
        *,
        base_dir: Path,
        config: AppConfig,
    ) -> None:
        self.base_dir = base_dir
        self.config = config
        self._stores: dict[str, SecretStore] = {}
        self._store(self._default_scheme())

    def _default_scheme(self) -> str:
        selected = str(self.config.secrets.backend or "").strip().lower()
        if selected not in {FILE_SCHEME, KEYCHAIN_SCHEME}:
            raise SecretStoreError("secrets.backend must be file or mac_keychain")
        return selected

    def _store(self, scheme: str) -> SecretStore:
        existing = self._stores.get(scheme)
        if existing is not None:
            return existing
        if scheme == FILE_SCHEME:
            file_name = str(self.config.secrets.file or "").strip()
            if not file_name:
                raise SecretStoreError("secrets.file must not be empty")
            configured = Path(file_name).expanduser()
            path = configured if configured.is_absolute() else self.base_dir / configured
            store: SecretStore = TomlFileSecretStore(path)
        elif scheme == KEYCHAIN_SCHEME:
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                raise SecretStoreError(
                    "macOS Keychain is only available in an interactive session"
                )
            store: SecretStore = MacKeychainSecretStore()
        else:
            raise SecretStoreError("secret reference uses an unsupported store")
        self._stores[scheme] = store
        return store

    @staticmethod
    def _scheme(reference: str) -> str:
        scheme, separator, _ = str(reference or "").partition(":")
        if not separator:
            raise SecretStoreError("secret reference is invalid")
        return scheme

    def new_reference(self) -> str:
        return f"{self._default_scheme()}:{uuid4().hex}"

    def put(self, reference: str, secret: str) -> None:
        self._store(self._scheme(reference)).put(reference, secret)

    def get(self, reference: str) -> str | None:
        return self._store(self._scheme(reference)).get(reference)

    def delete(self, reference: str) -> None:
        self._store(self._scheme(reference)).delete(reference)


def secret_store_manager(base_dir: Path, config: AppConfig) -> SecretStoreManager:
    return SecretStoreManager(base_dir=base_dir, config=config)
