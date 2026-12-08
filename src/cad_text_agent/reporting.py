"""识别结果报告导出。

该模块只依赖公共数据模型，不依赖 CAD 解析器或 OCR 引擎。因此命令行、
桌面界面和 API 可以共用完全相同的 JSON、CSV 和纯文本输出。
"""

from __future__ import annotations

import csv
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, TextIO, Tuple, Union

from .models import ProcessingResult, RecognitionRecord

SUPPORTED_REPORT_FORMATS = ("json", "csv", "txt")

CSV_FIELDS = (
    "record_id",
    "text",
    "confidence",
    "needs_review",
    "source_type",
    "layers",
    "rotation_degrees",
    "text_height",
    "min_x",
    "min_y",
    "max_x",
    "max_y",
    "primitive_ids",
)


def _atomic_text_writer(path: Path, *, encoding: str = "utf-8") -> TextIO:
    """创建一个与目标同目录的临时文件。

    调用者完成写入后必须通过 ``_commit_text_writer`` 提交。这样中途崩溃
    不会把旧报告截断成半个文件。
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    return tempfile.NamedTemporaryFile(
        mode="w",
        encoding=encoding,
        newline="",
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
        delete=False,
    )


def _commit_text_writer(stream: TextIO, path: Path) -> None:
    temporary_path = Path(stream.name)
    try:
        stream.flush()
        os.fsync(stream.fileno())
        stream.close()
        os.replace(temporary_path, path)
    except Exception:
        try:
            stream.close()
        finally:
            temporary_path.unlink(missing_ok=True)
        raise


def _normalise_formats(formats: Union[Iterable[str], str]) -> Tuple[str, ...]:
    if isinstance(formats, str):
        formats = formats.split(",")
    selected: List[str] = []
    for raw_value in formats:
        value = raw_value.strip().lower().lstrip(".")
        if not value:
            continue
        if value not in SUPPORTED_REPORT_FORMATS:
            supported = "、".join(SUPPORTED_REPORT_FORMATS)
            raise ValueError(f"不支持的报告格式：{raw_value}；可用格式：{supported}")
        if value not in selected:
            selected.append(value)
    if not selected:
        raise ValueError("至少需要选择一种报告格式")
    return tuple(selected)


def _safe_stem(value: str) -> str:
    """将用户可控的文件名限定为单个安全的路径段。"""

    safe = "".join("_" if char in '<>:"/\\|?*\x00' else char for char in value).strip(" .")
    return safe or "result"


def _default_report_stem(result: ProcessingResult) -> str:
    """Keep report variants aligned with collision-safe output filenames."""

    input_stem = result.input_path.stem
    if result.output_path is not None:
        output_stem = result.output_path.stem
        prefix = f"{input_stem}_converted"
        if output_stem.startswith(prefix):
            return f"{input_stem}_report{output_stem[len(prefix):]}"
    return f"{input_stem}_report"


def _available_report_stem(directory: Path, stem: str, formats: Tuple[str, ...]) -> str:
    if not any((directory / f"{stem}.{fmt}").exists() for fmt in formats):
        return stem
    for index in range(2, 10_000):
        candidate = f"{stem}_{index}"
        if not any((directory / f"{candidate}.{fmt}").exists() for fmt in formats):
            return candidate
    raise FileExistsError("报告目录中同名结果过多，请更换输出目录")


def _json_payload(result: ProcessingResult) -> Dict[str, Any]:
    payload = result.to_dict()
    # 版本号使后续模型扩展时，消费端仍能明确区分报告结构。
    return {"schema_version": "1.0", **payload}


def _json_default(value: Any) -> Any:
    """序列化 metadata 中常见的路径和数值包装类型。"""

    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (set, tuple)):
        return list(value)
    scalar = getattr(value, "item", None)
    if callable(scalar):
        return scalar()
    raise TypeError(f"无法序列化的 JSON 值：{type(value).__name__}")


def _record_row(record: RecognitionRecord) -> Dict[str, Any]:
    return {
        "record_id": record.record_id,
        "text": record.text,
        "confidence": f"{record.confidence:.6f}",
        "needs_review": record.needs_review,
        "source_type": record.source_type,
        "layers": " | ".join(record.layers),
        "rotation_degrees": f"{record.rotation_degrees:.6f}",
        "text_height": "" if record.text_height is None else f"{record.text_height:.6f}",
        "min_x": f"{record.bbox.min_x:.6f}",
        "min_y": f"{record.bbox.min_y:.6f}",
        "max_x": f"{record.bbox.max_x:.6f}",
        "max_y": f"{record.bbox.max_y:.6f}",
        "primitive_ids": " | ".join(record.primitive_ids),
    }


def write_json_report(result: ProcessingResult, path: Union[str, Path]) -> Path:
    """以 UTF-8 JSON 写入一份完整的机器可读报告。"""

    destination = Path(path).expanduser().resolve()
    stream = _atomic_text_writer(destination)
    try:
        json.dump(
            _json_payload(result),
            stream,
            ensure_ascii=False,
            indent=2,
            default=_json_default,
        )
        stream.write("\n")
        _commit_text_writer(stream, destination)
    except Exception:
        if not stream.closed:
            stream.close()
        Path(stream.name).unlink(missing_ok=True)
        raise
    return destination


def write_csv_report(result: ProcessingResult, path: Union[str, Path]) -> Path:
    """以 UTF-8 BOM CSV 写入识别明细，便于直接用 Excel 查看。"""

    destination = Path(path).expanduser().resolve()
    stream = _atomic_text_writer(destination, encoding="utf-8-sig")
    try:
        writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(_record_row(record) for record in result.records)
        _commit_text_writer(stream, destination)
    except Exception:
        if not stream.closed:
            stream.close()
        Path(stream.name).unlink(missing_ok=True)
        raise
    return destination


def write_text_report(result: ProcessingResult, path: Union[str, Path]) -> Path:
    """写入面向人工复核的中文纯文本摘要。"""

    destination = Path(path).expanduser().resolve()
    review_count = sum(record.needs_review for record in result.records)
    lines = [
        "CAD 图形化文字识别报告",
        "=" * 32,
        f"输入文件：{result.input_path}",
        f"输出文件：{result.output_path or '未生成'}",
        f"解析提供器：{result.provider or '未知'}",
        f"处理状态：{'成功' if result.success else '失败'}",
        f"耗时：{result.elapsed_seconds:.3f} 秒",
        f"识别数量：{len(result.records)}",
        f"待复核数量：{review_count}",
        f"调试图像目录：{result.debug_dir or '未保留'}",
        "",
    ]

    if result.warnings:
        lines.append("警告：")
        lines.extend(f"- {message}" for message in result.warnings)
        lines.append("")
    if result.errors:
        lines.append("错误：")
        lines.extend(f"- {message}" for message in result.errors)
        lines.append("")

    lines.append("识别明细：")
    if not result.records:
        lines.append("（无识别记录）")
    for index, record in enumerate(result.records, start=1):
        bbox = record.bbox
        lines.extend(
            [
                f"{index}. {record.text}",
                f"   记录 ID：{record.record_id}",
                f"   置信度：{record.confidence:.2%}",
                f"   是否需复核：{'是' if record.needs_review else '否'}",
                f"   来源类型：{record.source_type}",
                f"   图层：{'、'.join(record.layers) if record.layers else '未标注'}",
                (
                    "   外接框："
                    f"({bbox.min_x:.6f}, {bbox.min_y:.6f}) - "
                    f"({bbox.max_x:.6f}, {bbox.max_y:.6f})"
                ),
            ]
        )
        raster_path = record.metadata.get("raster_path")
        if raster_path:
            lines.append(f"   候选图像：{raster_path}")

    stream = _atomic_text_writer(destination)
    try:
        stream.write("\n".join(lines))
        stream.write("\n")
        _commit_text_writer(stream, destination)
    except Exception:
        if not stream.closed:
            stream.close()
        Path(stream.name).unlink(missing_ok=True)
        raise
    return destination


def generate_reports(
    result: ProcessingResult,
    output_dir: Union[str, Path],
    formats: Union[Iterable[str], str] = SUPPORTED_REPORT_FORMATS,
    *,
    stem: Optional[str] = None,
) -> Dict[str, Path]:
    """为单个处理结果生成多种报告，并更新 ``result.report_paths``。

    路径在任何文件写入前一次性确定，所以 JSON 报告也会包含同批次
    其他报告的绝对路径。
    """

    selected = _normalise_formats(formats)
    directory = Path(output_dir).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    report_stem = _safe_stem(stem or _default_report_stem(result))
    # An explicit stem is an explicit request to refresh that report and keeps
    # ReportWriter idempotent.  Automatic names are collision-safe so two
    # independently processed drawings never overwrite one another.
    if stem is None:
        report_stem = _available_report_stem(directory, report_stem, selected)
    planned = {fmt: directory / f"{report_stem}.{fmt}" for fmt in selected}
    result.report_paths.update(planned)

    writers = {
        "json": write_json_report,
        "csv": write_csv_report,
        "txt": write_text_report,
    }
    completed: Dict[str, Path] = {}
    try:
        for fmt in selected:
            completed[fmt] = writers[fmt](result, planned[fmt])
    except Exception:
        # 不宣称未完成的报告已生成，但保留已安全落盘的文件。
        result.report_paths = {
            key: value
            for key, value in result.report_paths.items()
            if key not in planned or key in completed
        }
        raise
    return completed


class ReportWriter:
    """可配置的报告写入器，便于 GUI 和 API 注入相同导出策略。"""

    def __init__(
        self,
        output_dir: Union[str, Path],
        formats: Union[Iterable[str], str] = SUPPORTED_REPORT_FORMATS,
    ) -> None:
        self.output_dir = Path(output_dir).expanduser().resolve()
        self.formats = _normalise_formats(formats)

    def write(
        self, result: ProcessingResult, *, stem: Optional[str] = None
    ) -> Dict[str, Path]:
        return generate_reports(result, self.output_dir, self.formats, stem=stem)


# 向后兼容的语义化别名，也方便外部集成时阅读。
export_reports = generate_reports


__all__ = [
    "CSV_FIELDS",
    "SUPPORTED_REPORT_FORMATS",
    "ReportWriter",
    "export_reports",
    "generate_reports",
    "write_csv_report",
    "write_json_report",
    "write_text_report",
]
