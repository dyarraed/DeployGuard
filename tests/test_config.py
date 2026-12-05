"""Configuration validation and side-effect-free import/factory checks."""

from collections.abc import Iterator
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from pydantic import ValidationError
import pytest

from deployguard.config import Settings
from deployguard.main import create_app

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def temporary_path() -> Iterator[Path]:
    base = (ROOT / ".tmp").resolve()
    base.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="config-test-", dir=base) as directory:
        path = Path(directory).resolve()
        assert path.is_relative_to(base)
        yield path / "orders.db"


def test_default_settings_do_not_create_database() -> None:
    settings = Settings()
    assert settings.database_path == ROOT / "data/deployguard.db"
    assert settings.database_timeout_seconds == 5.0
    assert not (ROOT / "data").exists()


@pytest.mark.parametrize("value", [0, -1, True, False, float("inf"), float("-inf"), float("nan"), "", "bad"])
def test_invalid_timeout(value: object) -> None:
    with pytest.raises(ValidationError):
        Settings(database_timeout_seconds=value)


@pytest.mark.parametrize("value", [0.05, 1, "2.5"])
def test_valid_timeout(value: object) -> None:
    assert Settings(database_timeout_seconds=value).database_timeout_seconds == float(value)


@pytest.mark.parametrize("value", ["", " ", "\t", ":memory:", Path(":memory:")])
def test_invalid_database_path(value: object) -> None:
    with pytest.raises(ValidationError):
        Settings(database_path=value)


def test_unknown_setting_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(debug=True)


def test_settings_are_immutable() -> None:
    settings = Settings()
    with pytest.raises(ValidationError):
        settings.database_timeout_seconds = 10


def test_relative_path_is_anchored_without_creation(
    temporary_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        patch.chdir(temporary_path.parent)
        assert Settings(database_path="data/orders.db").database_path == ROOT / "data/orders.db"
    assert not (ROOT / "data").exists()


def test_environment_is_read_only_when_requested(
    temporary_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEPLOYGUARD_DB_PATH", str(temporary_path))
    monkeypatch.setenv("DEPLOYGUARD_DB_TIMEOUT_SECONDS", "0.25")
    settings = Settings.from_env()
    assert settings.database_path == temporary_path
    assert settings.database_timeout_seconds == 0.25
    assert not temporary_path.exists()


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "0", "-1", "false", ""])
def test_invalid_environment_timeout(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEPLOYGUARD_DB_TIMEOUT_SECONDS", value)
    with pytest.raises(ValidationError):
        Settings.from_env()


def test_explicit_settings_override_even_invalid_environment(
    temporary_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEPLOYGUARD_DB_PATH", " ")
    monkeypatch.setenv("DEPLOYGUARD_DB_TIMEOUT_SECONDS", "invalid")
    settings = Settings(database_path=temporary_path, database_timeout_seconds=0.5)
    app = create_app(settings)
    assert app.state.settings is settings
    assert not temporary_path.exists()


def test_factory_uses_current_environment_without_database_access(
    temporary_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEPLOYGUARD_DB_PATH", str(temporary_path))
    monkeypatch.setenv("DEPLOYGUARD_DB_TIMEOUT_SECONDS", "0.5")
    app = create_app()
    assert app.state.settings.database_path == temporary_path
    assert app.state.settings.database_timeout_seconds == 0.5
    assert not temporary_path.exists()


def test_import_does_not_read_invalid_settings_or_create_file(temporary_path: Path) -> None:
    environment = dict(os.environ)
    environment["DEPLOYGUARD_DB_PATH"] = str(temporary_path)
    environment["DEPLOYGUARD_DB_TIMEOUT_SECONDS"] = "invalid"
    code = (
        "from deployguard.main import create_app; "
        "print('Import succeeded without loading environment settings')"
    )
    result = subprocess.run(
        [sys.executable, "-B", "-W", "always", "-c", code],
        cwd=ROOT, env=environment, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert "Import succeeded" in result.stdout
    assert not temporary_path.exists()
