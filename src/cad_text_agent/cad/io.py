"""Provider-selecting facade for CAD reads, writes, and lightweight inspection."""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from cad_text_agent.config import AppConfig
from cad_text_agent.models import DrawingSnapshot, JobOptions, RecognitionRecord

from .base import SUPPORTED_EXTENSIONS, CadProvider
from .dwg import AutoCADCoreConsoleProvider, LibreDwgProvider, ODAFileConverterProvider
from .dxf import DxfProvider
from .errors import (
    CadIOError,
    CadProviderUnavailableError,
    CadReadError,
    CadTimeoutError,
    CadWriteError,
    UnsupportedCadFormatError,
)


class CadIO:
    """Select the safest installed provider for each operation.

    ``providers`` is injectable for deployments with another licensed CAD
    backend and for deterministic tests.  Default DWG order is AutoCAD Core
    Console, ODA File Converter, then LibreDWG.  Only AutoCAD advertises DWG
    writing because the other choices require a potentially lossy round-trip.
    """

    def __init__(
        self,
        config: AppConfig | None = None,
        *,
        providers: Sequence[CadProvider] | None = None,
    ) -> None:
        self.config = config or AppConfig.from_env()
        if providers is None:
            providers = (
                DxfProvider(),
                AutoCADCoreConsoleProvider(self.config),
                ODAFileConverterProvider(self.config),
                LibreDwgProvider(self.config),
            )
        self.providers = tuple(sorted(providers, key=lambda item: item.priority, reverse=True))

    def _validate_extension(self, path: Path) -> str:
        suffix = path.suffix.lower()
        if suffix not in SUPPORTED_EXTENSIONS:
            expected = ", ".join(sorted(SUPPORTED_EXTENSIONS))
            extension = path.suffix or "<no extension>"
            raise UnsupportedCadFormatError(
                f"Unsupported drawing format '{extension}'. Expected {expected}."
            )
        return suffix

    def candidates(
        self,
        path: Path,
        operation: Literal["read", "write"] = "read",
        *,
        output: Path | None = None,
    ) -> list[CadProvider]:
        source = Path(path)
        self._validate_extension(source)
        if operation == "read":
            return [provider for provider in self.providers if provider.can_read(source)]
        destination = output or source
        return [
            provider
            for provider in self.providers
            if provider.can_write(source, destination)
        ]

    def provider_for(
        self,
        path: Path,
        operation: Literal["read", "write"] = "read",
        *,
        output: Path | None = None,
    ) -> CadProvider:
        values = self.candidates(path, operation, output=output)
        if values:
            return values[0]
        source = Path(path)
        if source.suffix.lower() == ".dwg" and operation == "write":
            raise CadProviderUnavailableError(
                "No fidelity-preserving DWG writer is available. Install AutoCAD Core Console "
                "or set AUTOCAD_CORE_CONSOLE. The application will not silently create a lossy DWG."
            )
        raise CadProviderUnavailableError(
            f"No installed CAD provider can {operation} '{source.suffix or 'this file'}'."
        )

    def read(self, path: Path, *, timeout_seconds: int = 300) -> DrawingSnapshot:
        source = Path(path).expanduser().resolve()
        self._validate_extension(source)
        if not source.exists():
            raise CadReadError(f"Drawing does not exist: {source}")
        if not source.is_file():
            raise CadReadError(f"Drawing path is not a file: {source}")

        providers = self.candidates(source, "read")
        if not providers:
            if source.suffix.lower() == ".dwg":
                raise CadProviderUnavailableError(
                    "No DWG reader is installed. Configure AutoCAD Core Console, ODA File "
                    "Converter, or LibreDWG (AUTOCAD_CORE_CONSOLE, ODA_FILE_CONVERTER, "
                    "or LIBREDWG_DWGREAD)."
                )
            raise CadProviderUnavailableError("The ezdxf provider is unavailable.")

        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        started = time.monotonic()
        failures: list[str] = []
        for provider in providers:
            remaining = timeout_seconds - (time.monotonic() - started)
            if remaining <= 0:
                raise CadTimeoutError(
                    f"CAD reading timed out after {timeout_seconds} seconds while trying providers."
                )
            try:
                return provider.read(source, timeout_seconds=max(1, int(remaining)))
            except CadTimeoutError:
                raise
            except CadIOError as exc:
                failures.append(f"{provider.name}: {exc}")
        raise CadReadError(
            f"No installed provider could read '{source.name}'. " + " | ".join(failures)
        )

    def write(
        self,
        source: Path,
        output: Path,
        records: Sequence[RecognitionRecord],
        options: JobOptions,
    ) -> Path:
        source = Path(source).expanduser().resolve()
        output = Path(output).expanduser().resolve()
        source_suffix = self._validate_extension(source)
        output_suffix = self._validate_extension(output)
        if source_suffix != output_suffix:
            raise CadWriteError(
                f"Output must keep the source format ({source_suffix}); requested {output_suffix}."
            )
        if not source.exists():
            raise CadWriteError(f"Drawing does not exist: {source}")
        provider = self.provider_for(source, "write", output=output)
        return provider.write(
            source,
            output,
            records,
            options,
            timeout_seconds=options.timeout_seconds,
        )

    def inspect(self, path: Path, *, timeout_seconds: int = 300) -> dict[str, Any]:
        snapshot = self.read(path, timeout_seconds=timeout_seconds)
        type_counts = Counter(item.entity_type for item in snapshot.primitives)
        return {
            "source_path": str(snapshot.source_path),
            "provider": snapshot.provider,
            "primitive_count": len(snapshot.primitives),
            "existing_text_count": len(snapshot.existing_text_boxes),
            "entity_types": dict(sorted(type_counts.items())),
            "layers": list(snapshot.layers),
            "drawing_bbox": (
                snapshot.drawing_bbox.to_list() if snapshot.drawing_bbox is not None else None
            ),
            "warnings": list(snapshot.warnings),
        }


def open_drawing(
    path: Path,
    config: AppConfig | None = None,
    *,
    timeout_seconds: int = 300,
) -> DrawingSnapshot:
    """Convenience wrapper around :class:`CadIO.read`."""

    return CadIO(config).read(path, timeout_seconds=timeout_seconds)


def write_converted_drawing(
    source: Path,
    output: Path,
    records: Sequence[RecognitionRecord],
    options: JobOptions | None = None,
    config: AppConfig | None = None,
) -> Path:
    """Convenience wrapper around :class:`CadIO.write`."""

    return CadIO(config).write(source, output, records, options or JobOptions())
