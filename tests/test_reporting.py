from __future__ import annotations

import csv
import json
import os
import time
from pathlib import Path

import pytest

from cad_text_agent.logging_utils import cleanup_old_logs, configure_logging
from cad_text_agent.models import BoundingBox, ProcessingResult, RecognitionRecord
from cad_text_agent.reporting import ReportWriter, generate_reports


def _result(tmp_path: Path) -> ProcessingResult:
    source = tmp_path / "测试图.dxf"
    source.write_text("0\nEOF\n", encoding="ascii")
    output = tmp_path / "测试图_converted.dxf"
    output.write_text("0\nEOF\n", encoding="ascii")
    debug_dir = tmp_path / "测试图_debug_test"
    debug_dir.mkdir()
    raster_path = debug_dir / "rec-1.png"
    raster_path.write_bytes(b"fake-png")
    return ProcessingResult(
        input_path=source,
        output_path=output,
        provider="test-provider",
        records=[
            RecognitionRecord(
                record_id="rec-1",
                text="消火栓 A-01",
                bbox=BoundingBox(1.25, 2.5, 9.75, 7.0),
                confidence=0.93,
                source_type="polyline_text",
                layers=["消防", "ANNOTATION"],
                rotation_degrees=90.0,
                text_height=4.5,
                needs_review=False,
                primitive_ids=["A1", "A2"],
                metadata={"raster_path": str(raster_path)},
            ),
            RecognitionRecord(
                record_id="rec-2",
                text="待确认",
                bbox=BoundingBox(-2.0, -1.0, 3.0, 2.0),
                confidence=0.51,
                source_type="line_text",
                needs_review=True,
            ),
        ],
        elapsed_seconds=1.2345,
        debug_dir=debug_dir,
        warnings=["存在一条低置信度记录"],
    )


def test_generate_all_reports_preserves_chinese_and_schema(tmp_path: Path) -> None:
    result = _result(tmp_path)

    paths = generate_reports(result, tmp_path / "reports")

    assert set(paths) == {"json", "csv", "txt"}
    assert result.report_paths == paths
    assert all(path.is_file() for path in paths.values())

    raw_json = paths["json"].read_text(encoding="utf-8")
    payload = json.loads(raw_json)
    assert "消火栓 A-01" in raw_json
    assert "\\u6d88\\u706b" not in raw_json
    assert payload["schema_version"] == "1.0"
    assert payload["success"] is True
    assert payload["records"][0]["bbox"]["max_x"] == 9.75
    assert payload["debug_dir"] == str(result.debug_dir)
    assert payload["records"][0]["metadata"]["raster_path"].endswith("rec-1.png")
    assert set(payload["reports"]) == {"json", "csv", "txt"}

    with paths["csv"].open("r", encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 2
    assert rows[0]["text"] == "消火栓 A-01"
    assert rows[0]["layers"] == "消防 | ANNOTATION"
    assert rows[1]["needs_review"] == "True"

    text_report = paths["txt"].read_text(encoding="utf-8")
    assert "处理状态：成功" in text_report
    assert "识别数量：2" in text_report
    assert "待复核数量：1" in text_report
    assert f"调试图像目录：{result.debug_dir}" in text_report
    assert "候选图像：" in text_report
    assert "存在一条低置信度记录" in text_report


def test_generate_reports_is_idempotent_and_supports_subset(tmp_path: Path) -> None:
    result = _result(tmp_path)
    writer = ReportWriter(tmp_path / "reports", formats="json,txt,json")

    first = writer.write(result, stem="审核结果")
    first_content = {key: path.read_bytes() for key, path in first.items()}
    second = writer.write(result, stem="审核结果")

    assert first == second
    assert set(second) == {"json", "txt"}
    assert {key: path.read_bytes() for key, path in second.items()} == first_content


def test_report_stem_cannot_escape_output_directory(tmp_path: Path) -> None:
    result = _result(tmp_path)

    paths = generate_reports(result, tmp_path / "reports", "json", stem="../outside:name")

    assert paths["json"].parent == (tmp_path / "reports").resolve()
    assert paths["json"].name == "_outside_name.json"


@pytest.mark.parametrize("formats", ["", [], "json,pdf"])
def test_invalid_report_formats_do_not_create_reports(tmp_path: Path, formats: object) -> None:
    result = _result(tmp_path)

    with pytest.raises(ValueError):
        generate_reports(result, tmp_path / "reports", formats)  # type: ignore[arg-type]

    assert not (tmp_path / "reports").exists()
    assert result.report_paths == {}


def test_cleanup_old_logs_only_removes_owned_expired_files(tmp_path: Path) -> None:
    old_log = tmp_path / "cad_text_agent.log.2025-01-01"
    current_log = tmp_path / "cad_text_agent.log"
    unrelated = tmp_path / "another-application.log"
    for path in (old_log, current_log, unrelated):
        path.write_text("log", encoding="utf-8")
    now = time.time()
    old_timestamp = now - 181 * 24 * 60 * 60
    os.utime(old_log, (old_timestamp, old_timestamp))
    os.utime(unrelated, (old_timestamp, old_timestamp))

    removed = cleanup_old_logs(tmp_path, retention_days=180, now=now)

    assert removed == [old_log]
    assert not old_log.exists()
    assert current_log.exists()
    assert unrelated.exists()


def test_configure_logging_is_idempotent(tmp_path: Path) -> None:
    logger_name = f"cad_text_agent.test.{time.time_ns()}"

    first = configure_logging(tmp_path, logger_name=logger_name, retention_days=180)
    second = configure_logging(tmp_path, logger_name=logger_name, retention_days=180)

    assert first is second
    file_handlers = [handler for handler in first.handlers if hasattr(handler, "baseFilename")]
    assert len(file_handlers) == 1
    first.info("中文日志")
    for handler in first.handlers:
        handler.flush()
        handler.close()
    assert "中文日志" in (tmp_path / "cad_text_agent.log").read_text(encoding="utf-8")
