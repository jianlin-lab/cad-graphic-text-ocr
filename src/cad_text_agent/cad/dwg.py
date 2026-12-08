"""Optional DWG providers with a lossless-write policy.

DWG is proprietary, so this module never pretends that a DXF round-trip is a
lossless writer.  ODA File Converter and LibreDWG are read-only fallbacks.  A
DWG output is produced only by opening a byte-for-byte source copy in AutoCAD
Core Console, adding entities in place, and saving that same DWG.
"""

from __future__ import annotations

import math
import os
import re
import shutil
from collections.abc import Iterable, Sequence
from pathlib import Path

from cad_text_agent.config import AppConfig
from cad_text_agent.models import DrawingSnapshot, JobOptions, RecognitionRecord

from .base import (
    CONVERTED_LAYER,
    CadProvider,
    ascii_temporary_directory,
    atomic_copy,
    fitted_mtext_layout,
    process_error,
    run_process,
)
from .dxf import DxfProvider
from .errors import CadReadError, CadWriteError


def _configured_executable(path: Path | None) -> Path | None:
    if path is None:
        return None
    candidate = Path(path).expanduser()
    try:
        candidate = candidate.resolve()
    except OSError:
        pass
    return candidate if candidate.is_file() else None


def _which(names: Iterable[str]) -> Path | None:
    for name in names:
        value = shutil.which(name)
        if value:
            return Path(value).resolve()
    return None


def discover_autocad_core_console(configured: Path | None = None) -> Path | None:
    """Find ``accoreconsole`` without invoking or modifying AutoCAD."""

    explicit = _configured_executable(configured)
    if explicit:
        return explicit
    on_path = _which(("accoreconsole.exe", "accoreconsole"))
    if on_path:
        return on_path
    if os.name != "nt":
        return None
    roots = [
        os.getenv("ProgramFiles", ""),
        os.getenv("ProgramW6432", ""),
        os.getenv("ProgramFiles(x86)", ""),
    ]
    matches: list[Path] = []
    for root_value in roots:
        if not root_value:
            continue
        autodesk = Path(root_value) / "Autodesk"
        try:
            matches.extend(autodesk.glob("AutoCAD */accoreconsole.exe"))
        except OSError:
            continue
    # Prefer the newest installation. AutoCAD directory names normally sort by year.
    existing = [item.resolve() for item in matches if item.is_file()]
    if not existing:
        return None
    return sorted(existing, key=lambda item: str(item).casefold(), reverse=True)[0]


def discover_oda_file_converter(configured: Path | None = None) -> Path | None:
    explicit = _configured_executable(configured)
    if explicit:
        return explicit
    return _which(("ODAFileConverter.exe", "ODAFileConverter"))


def discover_libredwg_dwgread(configured: Path | None = None) -> Path | None:
    explicit = _configured_executable(configured)
    if explicit:
        return explicit
    return _which(("dwgread.exe", "dwgread"))


def _validate_dwg(path: Path, *, writing: bool = False) -> None:
    error_type = CadWriteError if writing else CadReadError
    if path.suffix.lower() != ".dwg":
        raise error_type(f"Expected a DWG file, got '{path.suffix or '<no extension>'}'.")
    if not path.exists():
        raise error_type(f"Drawing does not exist: {path}")
    if not path.is_file():
        raise error_type(f"Drawing path is not a file: {path}")


def _snapshot_from_converted_dxf(
    converted: Path,
    original: Path,
    provider_name: str,
    timeout_seconds: int,
) -> DrawingSnapshot:
    snapshot = DxfProvider().read(converted, timeout_seconds=timeout_seconds)
    snapshot.source_path = original
    snapshot.provider = provider_name
    # The converted file resides in a temporary directory and must not escape
    # as a dangling path. Callers only consume the dataclass geometry.
    snapshot.working_dxf = None
    return snapshot


def _lisp_path(path: Path) -> str:
    return str(path.resolve()).replace("\\", "/")


def _lisp_string(value: str, *, mtext: bool = False) -> str:
    value = value.replace("\\", "\\\\").replace('"', '\\"')
    if mtext:
        value = value.replace("\r\n", "\\\\P").replace("\r", "\\\\P").replace("\n", "\\\\P")
    else:
        value = value.replace("\r", " ").replace("\n", " ")
    # AutoLISP strings cannot safely carry literal control characters.
    return "".join(character if ord(character) >= 32 else " " for character in value)


def _number(value: float) -> str:
    number = float(value)
    if not math.isfinite(number):
        raise CadWriteError("Recognition coordinates must be finite numbers.")
    if abs(number) < 5e-15:
        number = 0.0
    return format(number, ".15g")


def _record_height(record: RecognitionRecord) -> float:
    if record.text_height is not None and record.text_height > 0:
        return float(record.text_height)
    if record.bbox.height > 1e-9:
        return record.bbox.height
    return max(record.bbox.width / max(len(record.text) * 0.6, 1.0), 1.0)


def _record_width(record: RecognitionRecord) -> float:
    """Return the text-box extent along the rotated CAD baseline."""

    radians = math.radians(float(record.rotation_degrees) % 180.0)
    baseline_extent = (
        abs(math.cos(radians)) * record.bbox.width
        + abs(math.sin(radians)) * record.bbox.height
    )
    return max(baseline_extent, _record_height(record))


def _lisp_entity(record: RecognitionRecord, options: JobOptions) -> list[str]:
    if not record.text:
        return []
    center_x, center_y = record.bbox.center
    x = _number(center_x)
    y = _number(center_y)
    height = _number(_record_height(record))
    radians = _number(math.radians(float(record.rotation_degrees)))
    if options.output_entity == "TEXT":
        text = _lisp_string(record.text)
        expression = (
            "(entmakex (list '(0 . \"TEXT\") '(100 . \"AcDbEntity\") "
            f"(cons 8 \"{CONVERTED_LAYER}\") '(100 . \"AcDbText\") "
            f"(cons 10 (list {x} {y} 0.0)) (cons 40 {height}) "
            f"(cons 1 \"{text}\") (cons 50 {radians}) "
            f"(cons 72 1) (cons 11 (list {x} {y} 0.0)) (cons 73 2)))"
        )
    else:
        target_width = _record_width(record)
        content, reference_width = fitted_mtext_layout(
            record.text,
            _record_height(record),
            target_width,
        )
        if content == record.text:
            text_expression = f'"{_lisp_string(record.text, mtext=True)}"'
        else:
            # AutoLISP consumes an unknown ``\W`` escape, while a quoted
            # double-backslash can survive as two entity characters.  Build
            # the one MTEXT control slash with ``chr`` to make the result
            # deterministic across LISPSYS/code-page settings.
            control, _separator, _body = content.partition(";")
            control_tail = control[2:]
            escaped_body = _lisp_string(record.text, mtext=True)
            text_expression = (
                '(strcat "{" (chr 92) "'
                + control_tail
                + ";"
                + escaped_body
                + '}")'
            )
        width = _number(reference_width)
        expression = (
            "(entmakex (list '(0 . \"MTEXT\") '(100 . \"AcDbEntity\") "
            f"(cons 8 \"{CONVERTED_LAYER}\") '(100 . \"AcDbMText\") "
            f"(cons 10 (list {x} {y} 0.0)) (cons 40 {height}) (cons 41 {width}) "
            f"(cons 71 5) (cons 1 {text_expression}) (cons 50 {radians})))"
        )
    expressions = [expression]
    if options.review_markers and (
        record.needs_review or record.confidence < options.confidence_threshold
    ):
        box = record.bbox
        coordinates = (
            (box.min_x, box.min_y),
            (box.max_x, box.min_y),
            (box.max_x, box.max_y),
            (box.min_x, box.max_y),
        )
        vertices = " ".join(
            f"(cons 10 (list {_number(px)} {_number(py)}))" for px, py in coordinates
        )
        expressions.append(
            "(entmakex (list '(0 . \"LWPOLYLINE\") '(100 . \"AcDbEntity\") "
            f"(cons 8 \"{CONVERTED_LAYER}\") (cons 62 1) "
            "'(100 . \"AcDbPolyline\") (cons 90 4) (cons 70 1) "
            f"{vertices}))"
        )
    return expressions


def _write_injection_script(
    path: Path,
    marker: Path,
    records: Sequence[RecognitionRecord],
    options: JobOptions,
) -> None:
    lines = [
        "(vl-load-com)",
        (
            f"(if (not (tblsearch \"LAYER\" \"{CONVERTED_LAYER}\")) "
            "(entmakex (list '(0 . \"LAYER\") '(100 . \"AcDbSymbolTableRecord\") "
            f"'(100 . \"AcDbLayerTableRecord\") (cons 2 \"{CONVERTED_LAYER}\") "
            "(cons 70 0) (cons 62 7) (cons 6 \"CONTINUOUS\"))))"
        ),
    ]
    if options.original_action != "preserve":
        # Handle values originate from the analysis DXF generated by AutoCAD
        # and are stable when the copied DWG is reopened.  Restrict mutations
        # to entities owned directly by *Model_Space; block-definition members
        # are intentionally preserved to avoid changing unrelated INSERTs.
        handles = sorted(
            {
                primitive_id.upper()
                for record in records
                for primitive_id in record.primitive_ids
                if re.fullmatch(r"[0-9A-Fa-f]+", primitive_id)
            }
        )
        # tblobjname returns the BLOCK-begin entity, while graphical entities'
        # group 330 points at its owning BLOCK_RECORD. Resolve that owner before
        # comparing entity names; comparing directly with the BLOCK entity makes
        # every exact-handle mutation a no-op in real AutoCAD drawings.
        lines.extend(
            [
                '(setq cad-text-ms-begin (tblobjname "BLOCK" "*Model_Space"))',
                (
                    "(setq cad-text-ms (if cad-text-ms-begin "
                    "(cdr (assoc 330 (entget cad-text-ms-begin))) nil))"
                ),
            ]
        )
        for handle in handles:
            lines.extend(
                [
                    f'(setq cad-text-ent (handent "{handle}"))',
                    (
                        "(if (and cad-text-ent "
                        "(eq (cdr (assoc 330 (entget cad-text-ent))) cad-text-ms)) "
                        "(progn "
                        + (
                            "(setq cad-text-data (entget cad-text-ent)) "
                            "(entmod (append (vl-remove (assoc 60 cad-text-data) "
                            "cad-text-data) (list '(60 . 1))))"
                            if options.original_action == "hide"
                            else "(entdel cad-text-ent)"
                        )
                        + "))"
                    ),
                ]
            )
    for record in records:
        lines.extend(_lisp_entity(record, options))
    marker_value = _lisp_path(marker)
    lines.extend(
        [
            '(command "_.QSAVE")',
            f'(setq cad-text-marker (open "{marker_value}" "w"))',
            (
                '(if cad-text-marker (progn (write-line "ok" cad-text-marker) '
                "(close cad-text-marker)))"
            ),
            "(princ)",
            "_.QUIT",
        ]
    )
    # Send the AutoLISP expressions directly as the /s script. This avoids
    # weakening SECURELOAD or depending on the temporary directory being in
    # TRUSTEDPATHS. UTF-8 with BOM keeps Chinese recognition output intact in
    # current AutoCAD LISPSYS engines.
    path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")


# Backwards-compatible private name retained for tests/integrations that used
# an early preview of this module.
_write_injection_lisp = _write_injection_script


class AutoCADCoreConsoleProvider(CadProvider):
    """Preferred DWG reader and the only fidelity-preserving DWG writer."""

    name = "AutoCAD Core Console"
    priority = 300
    read_extensions = frozenset({".dwg"})
    write_extensions = frozenset({".dwg"})

    def __init__(
        self,
        config: AppConfig | None = None,
        *,
        executable: Path | None = None,
    ) -> None:
        config = config or AppConfig.from_env()
        self.executable = discover_autocad_core_console(executable or config.autocad_console)

    @property
    def available(self) -> bool:
        return self.executable is not None and self.executable.is_file()

    def read(self, path: Path, *, timeout_seconds: int = 300) -> DrawingSnapshot:
        source = Path(path).expanduser().resolve()
        _validate_dwg(source)
        if not self.available:
            raise CadReadError(
                "AutoCAD Core Console is not installed or configured. "
                "Set AUTOCAD_CORE_CONSOLE to accoreconsole.exe."
            )
        with ascii_temporary_directory() as temporary:
            working = temporary / "source.dwg"
            converted = temporary / "source.dxf"
            marker = temporary / "converted.ok"
            script = temporary / "convert.scr"
            shutil.copy2(source, working)
            # AutoCAD Core Console deliberately does not expose the full
            # desktop ActiveX application object, so ``vlax-get-acad-object``
            # returns nil in a real headless session.  Drive the native SAVEAS
            # command instead.  FILEDIA=0 selects the command-line prompts;
            # ``_DXF`` is the locale-independent option and 16 is precision.
            # The isolated temporary paths are ASCII-only, avoiding legacy
            # script-codepage failures while the user's original can be Unicode.
            script.write_text(
                "\n".join(
                    [
                        "FILEDIA",
                        "0",
                        "CMDECHO",
                        "0",
                        "_.SAVEAS",
                        "_DXF",
                        "16",
                        str(converted.resolve()),
                        f'(setq cad-text-marker (open "{_lisp_path(marker)}" "w"))',
                        (
                            '(if cad-text-marker (progn (write-line "ok" cad-text-marker) '
                            "(close cad-text-marker)))"
                        ),
                        "(princ)",
                        "_.QUIT",
                    ]
                )
                + "\n",
                encoding="ascii",
            )
            result = run_process(
                [self.executable, "/i", working, "/s", script],  # type: ignore[list-item]
                cwd=temporary,
                timeout_seconds=timeout_seconds,
                operation="AutoCAD DWG import",
            )
            if result.returncode != 0 or not marker.exists() or not converted.is_file():
                raise CadReadError(
                    "AutoCAD could not convert the DWG for analysis: " + process_error(result)
                )
            return _snapshot_from_converted_dxf(
                converted, source, self.name, timeout_seconds
            )

    def write(
        self,
        source: Path,
        output: Path,
        records: Sequence[RecognitionRecord],
        options: JobOptions,
        *,
        timeout_seconds: int = 300,
    ) -> Path:
        source = Path(source).expanduser().resolve()
        output = Path(output).expanduser().resolve()
        _validate_dwg(source, writing=True)
        if output.suffix.lower() != ".dwg":
            raise CadWriteError("DWG input must be written as DWG; lossy conversion is disabled.")
        if source == output:
            raise CadWriteError(
                "Output must be a new file; the source drawing is never overwritten."
            )
        if not self.available:
            raise CadWriteError(
                "Writing DWG safely requires AutoCAD Core Console. Install AutoCAD or set "
                "AUTOCAD_CORE_CONSOLE; ODA/LibreDWG DXF round-trips are intentionally disabled."
            )
        with ascii_temporary_directory() as temporary:
            working = temporary / "converted.dwg"
            script = temporary / "inject.scr"
            marker = temporary / "injected.ok"
            # This byte-for-byte copy is the only DWG that AutoCAD mutates.
            shutil.copy2(source, working)
            _write_injection_script(script, marker, records, options)
            result = run_process(
                [self.executable, "/i", working, "/s", script],  # type: ignore[list-item]
                cwd=temporary,
                timeout_seconds=timeout_seconds,
                operation="AutoCAD DWG writing",
            )
            if result.returncode != 0 or not marker.exists() or not working.is_file():
                raise CadWriteError(
                    "AutoCAD could not inject converted text into the DWG: " + process_error(result)
                )
            try:
                atomic_copy(working, output)
            except OSError as exc:
                raise CadWriteError(f"Unable to create DWG output '{output.name}': {exc}") from exc
        return output


class ODAFileConverterProvider(CadProvider):
    """Read-only DWG-to-DXF fallback using ODA File Converter."""

    name = "ODA File Converter"
    priority = 200
    read_extensions = frozenset({".dwg"})
    write_extensions = frozenset()

    def __init__(
        self,
        config: AppConfig | None = None,
        *,
        executable: Path | None = None,
    ) -> None:
        config = config or AppConfig.from_env()
        self.executable = discover_oda_file_converter(executable or config.odafc_executable)

    @property
    def available(self) -> bool:
        return self.executable is not None and self.executable.is_file()

    def read(self, path: Path, *, timeout_seconds: int = 300) -> DrawingSnapshot:
        source = Path(path).expanduser().resolve()
        _validate_dwg(source)
        if not self.available:
            raise CadReadError(
                "ODA File Converter is not installed or configured. "
                "Set ODA_FILE_CONVERTER to its executable."
            )
        with ascii_temporary_directory() as temporary:
            input_directory = temporary / "in"
            output_directory = temporary / "out"
            input_directory.mkdir()
            output_directory.mkdir()
            working = input_directory / "source.dwg"
            shutil.copy2(source, working)
            result = run_process(
                [
                    self.executable,  # type: ignore[list-item]
                    input_directory,
                    output_directory,
                    "ACAD2018",
                    "DXF",
                    "0",
                    "1",
                    "*.DWG",
                ],
                cwd=temporary,
                timeout_seconds=timeout_seconds,
                operation="ODA DWG import",
            )
            converted_files = list(output_directory.glob("*.dxf")) + list(
                output_directory.glob("*.DXF")
            )
            if result.returncode != 0 or not converted_files:
                raise CadReadError(
                    "ODA File Converter could not open the DWG: " + process_error(result)
                )
            return _snapshot_from_converted_dxf(
                converted_files[0], source, self.name, timeout_seconds
            )

    def write(
        self,
        source: Path,
        output: Path,
        records: Sequence[RecognitionRecord],
        options: JobOptions,
        *,
        timeout_seconds: int = 300,
    ) -> Path:
        del source, output, records, options, timeout_seconds
        raise CadWriteError(
            "ODA File Converter is read-only here because a DXF round-trip could lose DWG data."
        )


class LibreDwgProvider(CadProvider):
    """Read-only fallback backed by GNU LibreDWG's ``dwgread`` command."""

    name = "LibreDWG"
    priority = 100
    read_extensions = frozenset({".dwg"})
    write_extensions = frozenset()

    def __init__(
        self,
        config: AppConfig | None = None,
        *,
        executable: Path | None = None,
    ) -> None:
        config = config or AppConfig.from_env()
        self.executable = discover_libredwg_dwgread(executable or config.libredwg_dwgread)

    @property
    def available(self) -> bool:
        return self.executable is not None and self.executable.is_file()

    def read(self, path: Path, *, timeout_seconds: int = 300) -> DrawingSnapshot:
        source = Path(path).expanduser().resolve()
        _validate_dwg(source)
        if not self.available:
            raise CadReadError(
                "LibreDWG dwgread is not installed or configured. "
                "Set LIBREDWG_DWGREAD to the executable."
            )
        with ascii_temporary_directory() as temporary:
            working = temporary / "source.dwg"
            converted = temporary / "source.dxf"
            shutil.copy2(source, working)
            result = run_process(
                [self.executable, "-O", "DXF", "-o", converted, working],  # type: ignore[list-item]
                cwd=temporary,
                timeout_seconds=timeout_seconds,
                operation="LibreDWG import",
            )
            if result.returncode != 0 or not converted.is_file():
                raise CadReadError("LibreDWG could not open the DWG: " + process_error(result))
            return _snapshot_from_converted_dxf(
                converted, source, self.name, timeout_seconds
            )

    def write(
        self,
        source: Path,
        output: Path,
        records: Sequence[RecognitionRecord],
        options: JobOptions,
        *,
        timeout_seconds: int = 300,
    ) -> Path:
        del source, output, records, options, timeout_seconds
        raise CadWriteError(
            "LibreDWG is read-only here because a DXF round-trip could lose DWG data."
        )


# Friendly aliases used in some integration code.
AutoCADProvider = AutoCADCoreConsoleProvider
LibreDWGProvider = LibreDwgProvider
