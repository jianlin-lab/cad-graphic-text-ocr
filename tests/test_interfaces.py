from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Any

import pytest

from cad_text_agent.models import BoundingBox, ProcessingResult, RecognitionRecord


class _FakePipeline:
    def inspect(self, input_path: Path, *, timeout_seconds: int = 300) -> dict[str, Any]:
        del timeout_seconds
        return {"provider": "fake", "source_path": input_path, "primitive_count": 3}

    def process(
        self,
        input_path: Path,
        output_dir: Path,
        options: Any,
    ) -> ProcessingResult:
        assert options.confidence_threshold == pytest.approx(0.8)
        output_path = output_dir / f"{input_path.stem}_converted{input_path.suffix}"
        output_path.write_bytes(input_path.read_bytes())
        result = ProcessingResult(
            input_path=input_path,
            output_path=output_path,
            provider="fake",
            records=[
                RecognitionRecord(
                    record_id="r1",
                    text="测试",
                    bbox=BoundingBox(0, 0, 5, 3),
                    confidence=0.9,
                    source_type="fake",
                )
            ],
            elapsed_seconds=0.01,
        )
        if options.keep_debug_artifacts:
            debug_dir = output_dir / f"{input_path.stem}_debug_test"
            debug_dir.mkdir(parents=True, exist_ok=True)
            raster_path = debug_dir / "r1.png"
            raster_path.write_bytes(b"fake-png")
            result.debug_dir = debug_dir
            result.records[0].metadata["raster_path"] = str(raster_path)
        return result


def test_cli_module_does_not_eagerly_import_pipeline() -> None:
    sys.modules.pop("cad_text_agent.pipeline", None)
    module = importlib.reload(importlib.import_module("cad_text_agent.cli"))

    assert module is not None
    assert "cad_text_agent.pipeline" not in sys.modules


def test_cli_help_describes_safe_original_action_and_debug_artifacts() -> None:
    from cad_text_agent.cli import build_parser

    help_text = build_parser().format_help()

    assert "可按句柄精确定位的模型空间图元" in help_text
    assert "块内展开笔画会保留并警告" in help_text
    assert "保留入选候选的调试 PNG" in help_text


def test_cli_processes_file_with_injected_pipeline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from cad_text_agent import cli

    source = tmp_path / "输入.dxf"
    source.write_text("0\nEOF\n", encoding="ascii")
    output = tmp_path / "output"
    monkeypatch.setattr(cli, "_load_pipeline_class", lambda: _FakePipeline)
    monkeypatch.setenv("CAD_TEXT_LOG_DIR", str(tmp_path / "logs"))

    exit_code = cli.main(
        [
            str(source),
            "--output-dir",
            str(output),
            "--confidence",
            "0.8",
            "--keep-debug",
            "--reports",
            "json,csv",
        ]
    )

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "处理成功" in captured.out
    assert "调试栅格：" in captured.out
    assert (output / "输入_converted.dxf").is_file()
    assert (output / "输入_report.json").is_file()
    assert (output / "输入_report.csv").is_file()


def test_cli_inspect_does_not_write_reports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from cad_text_agent import cli

    source = tmp_path / "input.dxf"
    source.write_text("0\nEOF\n", encoding="ascii")
    monkeypatch.setattr(cli, "_load_pipeline_class", lambda: _FakePipeline)
    monkeypatch.setenv("CAD_TEXT_LOG_DIR", str(tmp_path / "logs"))

    exit_code = cli.main([str(source), "--inspect", "--output-dir", str(tmp_path / "output")])

    assert exit_code == 0
    assert '"provider": "fake"' in capsys.readouterr().out
    assert not list((tmp_path / "output").glob("*_report.*"))


def test_gui_import_is_safe_without_creating_root() -> None:
    module = importlib.import_module("cad_text_agent.gui")

    assert hasattr(module, "CadTextAgentGUI")


def test_api_routes_and_processing_with_injected_pipeline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("fastapi")
    from cad_text_agent.api import create_app

    source = tmp_path / "input.dxf"
    source.write_text("0\nEOF\n", encoding="ascii")
    monkeypatch.setenv("CAD_TEXT_LOG_DIR", str(tmp_path / "logs"))
    app = create_app(
        pipeline_factory=_FakePipeline,
        base_output_dir=tmp_path / "output",
    )
    route_paths = {route.path for route in app.routes}

    assert {"/health", "/inspect", "/process", "/upload", "/docs"} <= route_paths
    process_route = next(route for route in app.routes if route.path == "/process")
    payload = process_route.endpoint(
        {
            "input_path": str(source),
            "options": {"confidence_threshold": 0.8, "keep_debug_artifacts": True},
            "report_formats": ["json"],
        }
    )
    assert payload["success"] is True
    assert payload["records"][0]["text"] == "测试"
    assert Path(payload["debug_dir"]).is_dir()
    assert Path(payload["records"][0]["metadata"]["raster_path"]).is_file()
    assert Path(payload["reports"]["json"]).is_file()
