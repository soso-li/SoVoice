from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from sovoice.config import AppConfig
from sovoice.secret_store import (
    MacKeychainSecretStore,
    SecretStoreError,
    SecretStoreManager,
    TomlFileSecretStore,
)


def test_keychain_secret_is_passed_through_tty_not_command_line() -> None:
    calls = []

    def runner(arguments, **kwargs):
        calls.append((arguments, kwargs))
        return subprocess.CompletedProcess(arguments, 0, stdout="", stderr="")

    store = MacKeychainSecretStore(runner=runner)
    store.put("mac_keychain:test-reference", "sk-test-secret-value")

    arguments, kwargs = calls[0]
    assert "sk-test-secret-value" not in arguments
    assert arguments == ["/usr/bin/expect", "-f", "-"]
    assert "sk-test-secret-value" not in kwargs["input"]
    assert "password data for new item:" in kwargs["input"]
    assert "retype password for new item:" in kwargs["input"]


def test_file_store_round_trip_is_atomic_and_private(tmp_path: Path) -> None:
    path = tmp_path / "config" / "secrets.toml"
    store = TomlFileSecretStore(path)
    reference = "file:" + "a" * 32

    store.put(reference, "sk-test-secret-value")

    assert store.get(reference) == "sk-test-secret-value"
    assert path.stat().st_mode & 0o777 == 0o600
    assert list(path.parent.glob(f".{path.name}.*")) == []

    store.delete(reference)
    assert store.get(reference) is None


def test_file_store_refuses_overexposed_credentials(tmp_path: Path) -> None:
    path = tmp_path / "secrets.toml"
    path.write_text('[secrets]\n"file:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" = "secret"\n')
    path.chmod(0o644)

    with pytest.raises(SecretStoreError, match="0600, got 0644"):
        TomlFileSecretStore(path).get("file:" + "a" * 32)


def test_manager_defaults_to_explicit_file_backend(tmp_path: Path) -> None:
    config = AppConfig()
    config.secrets.file = str(tmp_path / "secrets.toml")
    manager = SecretStoreManager(base_dir=tmp_path, config=config)

    reference = manager.new_reference()
    manager.put(reference, "secret")

    assert reference.startswith("file:")
    assert manager.get(reference) == "secret"


def test_manager_rejects_os_auto_backend(tmp_path: Path) -> None:
    config = AppConfig()
    config.secrets.backend = "auto"

    with pytest.raises(SecretStoreError, match="file or mac_keychain"):
        SecretStoreManager(base_dir=tmp_path, config=config)
