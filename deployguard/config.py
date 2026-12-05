"""Small validated application settings without import-time environment loading."""

import os
from pathlib import Path
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseModel):
    """Explicit settings override the two supported environment variables."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    database_path: Path = _PROJECT_ROOT / "data" / "deployguard.db"
    database_timeout_seconds: float = Field(default=5.0, gt=0)

    @field_validator("database_path", mode="before")
    @classmethod
    def validate_path_text(cls, value: Any) -> Any:
        if isinstance(value, str) and (not value.strip() or value == ":memory:"):
            raise ValueError("A nonempty file-backed database path is required")
        if isinstance(value, Path) and str(value) == ":memory:":
            raise ValueError("A file-backed database path is required")
        return value

    @field_validator("database_path")
    @classmethod
    def resolve_path(cls, value: Path) -> Path:
        return (value if value.is_absolute() else _PROJECT_ROOT / value).resolve()

    @field_validator("database_timeout_seconds", mode="before")
    @classmethod
    def reject_boolean_timeout(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("A numeric database timeout is required")
        return value

    @classmethod
    def from_env(cls) -> Self:
        """Read only known variables when the factory explicitly requests settings."""
        values: dict[str, str] = {}
        for field, variable in (
            ("database_path", "DEPLOYGUARD_DB_PATH"),
            ("database_timeout_seconds", "DEPLOYGUARD_DB_TIMEOUT_SECONDS"),
        ):
            if variable in os.environ:
                values[field] = os.environ[variable]
        return cls.model_validate(values)
