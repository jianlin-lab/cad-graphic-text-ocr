"""Environment-aware local configuration with no network-enabled defaults."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _optional_path(name: str) -> Path | None:
    value = os.getenv(name, "").strip().strip('"')
    return Path(value).expanduser().resolve() if value else None


@dataclass
class AppConfig:
    data_dir: Path = Path("data")
    output_dir: Path = Path("output")
    log_dir: Path = Path("logs")
    model_dir: Path = Path("models")
    autocad_console: Path | None = None
    odafc_executable: Path | None = None
    libredwg_dwgread: Path | None = None
    log_retention_days: int = 180

    @classmethod
    def from_env(cls) -> "AppConfig":
        return cls(
            data_dir=Path(os.getenv("CAD_TEXT_DATA_DIR", "data")).resolve(),
            output_dir=Path(os.getenv("CAD_TEXT_OUTPUT_DIR", "output")).resolve(),
            log_dir=Path(os.getenv("CAD_TEXT_LOG_DIR", "logs")).resolve(),
            model_dir=Path(os.getenv("CAD_TEXT_MODEL_DIR", "models")).resolve(),
            autocad_console=_optional_path("AUTOCAD_CORE_CONSOLE"),
            odafc_executable=_optional_path("ODA_FILE_CONVERTER"),
            libredwg_dwgread=_optional_path("LIBREDWG_DWGREAD"),
            log_retention_days=max(180, int(os.getenv("CAD_TEXT_LOG_RETENTION_DAYS", "180"))),
        )

    def ensure_directories(self) -> None:
        for path in (self.data_dir, self.output_dir, self.log_dir, self.model_dir):
            path.mkdir(parents=True, exist_ok=True)
