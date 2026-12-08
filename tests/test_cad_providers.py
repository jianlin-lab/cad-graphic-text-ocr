from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from cad_text_agent.cad import (
    CadIO,
    CadProvider,
    CadProviderUnavailableError,
    CadTimeoutError,
    CadWriteError,
    DxfProvider,
)
from cad_text_agent.cad.base import run_process
from cad_text_agent.cad.dwg import _write_injection_script
from cad_text_agent.models import BoundingBox, DrawingSnapshot, JobOptions, RecognitionRecord


class FakeDwgProvider(CadProvider):
    read_extensions = frozenset({".dwg"})
    write_extensions = frozenset()

    def __init__(self, name: str, priority: int) -> None:
        self.name = name
        self.priority = priority
        self.read_count = 0

    def read(self, path: Path, *, timeout_seconds: int = 300) -> DrawingSnapshot:
        self.read_count += 1
        return DrawingSnapshot(path, self.name, [])

    def write(
        self,
        source: Path,
        output: Path,
        records: Sequence[RecognitionRecord],
        options: JobOptions,
        *,
        timeout_seconds: int = 300,
    ) -> Path:
        raise CadWriteError("read only")


def test_cad_io_uses_highest_priority_available_provider(tmp_path: Path) -> None:
    drawing = tmp_path / "drawing.dwg"
    drawing.write_bytes(b"dummy")
    low = FakeDwgProvider("low", 10)
    high = FakeDwgProvider("high", 20)

    result = CadIO(providers=[low, high]).read(drawing)

    assert result.provider == "high"
    assert high.read_count == 1
    assert low.read_count == 0


def test_dwg_write_never_falls_back_to_lossy_dxf_round_trip(tmp_path: Path) -> None:
    drawing = tmp_path / "drawing.dwg"
    drawing.write_bytes(b"dummy")

    with pytest.raises(CadProviderUnavailableError, match="fidelity-preserving"):
        CadIO(providers=[DxfProvider()]).write(
            drawing,
            tmp_path / "converted.dwg",
            [],
            JobOptions(),
        )


def test_run_process_disables_shell_and_translates_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, object] = {}

    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured.update(kwargs)
        return subprocess.CompletedProcess(args[0], 0, "ok", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    run_process(["converter", "input.dwg"], cwd=tmp_path, timeout_seconds=3, operation="test")
    assert captured["shell"] is False
    assert captured["timeout"] == 3

    def fake_timeout(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired("converter", 3)

    monkeypatch.setattr(subprocess, "run", fake_timeout)
    with pytest.raises(CadTimeoutError, match="timed out after 3 seconds"):
        run_process(
            ["converter", "input.dwg"], cwd=tmp_path, timeout_seconds=3, operation="test"
        )


@pytest.mark.parametrize(
    ("action", "expected"),
    [("hide", "(60 . 1)"), ("delete", "(entdel cad-text-ent)")],
)
def test_dwg_script_limits_original_action_to_exact_handles(
    tmp_path: Path, action: str, expected: str
) -> None:
    script = tmp_path / "inject.scr"
    record = RecognitionRecord(
        record_id="one",
        text="A",
        bbox=BoundingBox(1, 2, 3, 4),
        confidence=1.0,
        source_type="vector",
        primitive_ids=["1A2B", "virtual:LINE:1"],
    )

    _write_injection_script(
        script,
        tmp_path / "done.ok",
        [record],
        JobOptions(original_action=action),  # type: ignore[arg-type]
    )
    content = script.read_text(encoding="utf-8-sig")
    assert '(handent "1A2B")' in content
    assert "virtual:LINE:1" not in content
    assert '*Model_Space' in content
    assert "cad-text-ms-begin" in content
    assert "(assoc 330 (entget cad-text-ms-begin))" in content
    assert "(eq (cdr (assoc 330" in content
    assert expected in content


def test_dwg_script_mtext_width_follows_a_vertical_baseline(tmp_path: Path) -> None:
    script = tmp_path / "inject.scr"
    record = RecognitionRecord(
        record_id="vertical",
        text="APEX-M IM端子裁切",
        bbox=BoundingBox(10.0, 20.0, 14.0, 46.0),
        confidence=1.0,
        source_type="vector",
        rotation_degrees=90.0,
        text_height=4.0,
    )

    _write_injection_script(script, tmp_path / "done.ok", [record], JobOptions())

    content = script.read_text(encoding="utf-8-sig")
    assert "(cons 40 4) (cons 41 26)" in content
    assert '(strcat "{" (chr 92) "W' in content
