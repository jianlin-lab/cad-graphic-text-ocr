"""Shared provider contracts and safe process/file helpers."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
import unicodedata
import uuid
from abc import ABC, abstractmethod
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from cad_text_agent.models import DrawingSnapshot, JobOptions, RecognitionRecord

from .errors import CadTimeoutError

CONVERTED_LAYER = "Text_Converted_Layer"
SUPPORTED_EXTENSIONS = frozenset({".dxf", ".dwg"})


def fitted_mtext_layout(
    text: str,
    char_height: float,
    target_width: float,
) -> tuple[str, float]:
    """Return fitted MTEXT content and its detected reference-box width.

    CAD text metrics depend on the installed font.  An East-Asian-aware unit
    estimate is sufficient to decide when a single OCR line cannot fit its
    detected baseline.  The reference rectangle stays at the detected width;
    AutoCAD performs the final font rendering locally.
    """

    if not text or char_height <= 0.0 or target_width <= 0.0:
        return text, target_width
    if any(character in text for character in "\\{};"):
        # Do not introduce formatting around content that already resembles an
        # MTEXT control sequence; preserving literal operator text is safer.
        return text, target_width
    longest_units = 0.0
    for line in text.splitlines() or [text]:
        units = 0.0
        for character in line:
            if character.isspace():
                units += 0.40
            elif unicodedata.east_asian_width(character) in {"W", "F"}:
                units += 1.05
            elif character.isalnum():
                units += 0.90
            else:
                units += 0.65
        longest_units = max(longest_units, units)
    # Leave a small safety margin because SHX and system-font metrics vary.
    natural_width = longest_units * char_height * 1.08
    if natural_width <= target_width * 1.02:
        return text, target_width
    width_factor = max(0.10, min(1.0, target_width / natural_width))
    content = "{\\W" + format(width_factor, ".6g") + ";" + text + "}"
    return content, target_width


class CadProvider(ABC):
    """Interface implemented by a concrete CAD backend.

    Providers intentionally return model dataclasses, never backend objects.  A
    provider's ``priority`` is used only after checking availability and format
    support; larger numbers win.
    """

    name = "unknown"
    priority = 0
    read_extensions: frozenset[str] = frozenset()
    write_extensions: frozenset[str] = frozenset()

    @property
    def available(self) -> bool:
        return True

    def can_read(self, path: Path) -> bool:
        return self.available and path.suffix.lower() in self.read_extensions

    def can_write(self, source: Path, output: Path) -> bool:
        suffix = source.suffix.lower()
        return (
            self.available
            and suffix == output.suffix.lower()
            and suffix in self.write_extensions
        )

    @abstractmethod
    def read(self, path: Path, *, timeout_seconds: int = 300) -> DrawingSnapshot:
        """Extract a provider-neutral snapshot without mutating ``path``."""

    @abstractmethod
    def write(
        self,
        source: Path,
        output: Path,
        records: Sequence[RecognitionRecord],
        options: JobOptions,
        *,
        timeout_seconds: int = 300,
    ) -> Path:
        """Write converted text while preserving the source drawing."""


class Deadline:
    """Cheap cooperative deadline for in-process DXF work."""

    def __init__(self, seconds: int | float, operation: str) -> None:
        if seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self._expires = time.monotonic() + float(seconds)
        self._operation = operation

    def check(self) -> None:
        if time.monotonic() > self._expires:
            raise CadTimeoutError(
                f"{self._operation} timed out. Try a larger timeout or a smaller drawing."
            )


def run_process(
    args: Sequence[str | os.PathLike[str]],
    *,
    cwd: Path,
    timeout_seconds: int,
    operation: str,
) -> subprocess.CompletedProcess[str]:
    """Run a CAD executable without a shell and normalize timeout failures."""

    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    try:
        return subprocess.run(
            [os.fspath(item) for item in args],
            cwd=os.fspath(cwd),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout_seconds,
            check=False,
            shell=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise CadTimeoutError(
            f"{operation} timed out after {timeout_seconds} seconds. "
            "The external CAD process was stopped."
        ) from exc


def process_error(result: subprocess.CompletedProcess[str]) -> str:
    """Return a compact, non-empty diagnostic from an external process."""

    detail = (result.stderr or result.stdout or "").strip()
    if len(detail) > 1200:
        detail = detail[-1200:]
    return detail or f"process exited with code {result.returncode}"


def _ascii_temp_root() -> Path:
    """Pick an existing writable ASCII-only root for fragile CAD programs."""

    candidates = [Path(tempfile.gettempdir())]
    if os.name == "nt":
        candidates.extend([Path("C:/Windows/Temp"), Path("C:/Temp")])
    else:
        candidates.append(Path("/tmp"))
    for candidate in candidates:
        try:
            if str(candidate.resolve()).isascii():
                candidate.mkdir(parents=True, exist_ok=True)
                probe = candidate / f"cad_probe_{uuid.uuid4().hex}.tmp"
                probe.touch()
                probe.unlink()
                return candidate
        except OSError:
            continue
    raise OSError(
        "No writable ASCII-only temporary directory is available for the CAD converter."
    )


@contextmanager
def ascii_temporary_directory() -> Iterator[Path]:
    """Create an isolated ASCII-path workspace and always remove it."""

    root = _ascii_temp_root()
    with tempfile.TemporaryDirectory(prefix="cad_text_", dir=root) as value:
        path = Path(value)
        # The prefix and generated suffix are ASCII; keep this assertion close
        # to subprocess use so future changes cannot silently regress it.
        if not str(path.resolve()).isascii():
            raise OSError("CAD converter temporary path must contain ASCII characters only.")
        yield path


def atomic_copy(source: Path, output: Path) -> None:
    """Copy ``source`` over ``output`` without exposing a partially written file."""

    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.parent / f".{output.name}.{uuid.uuid4().hex}.tmp"
    try:
        shutil.copy2(source, temporary)
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
