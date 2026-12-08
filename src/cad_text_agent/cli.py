"""图形化 CAD 文字识别智能体的本地命令行入口。"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Type

from .config import AppConfig
from .logging_utils import configure_logging
from .models import JobOptions, ProcessingResult
from .reporting import SUPPORTED_REPORT_FORMATS, generate_reports

SUPPORTED_INPUT_SUFFIXES = {".dwg", ".dxf"}


class _ChineseArgumentParser(argparse.ArgumentParser):
    """使参数错误在命令行中保持中文前缀。"""

    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}：参数错误：{message}\n")

    def format_usage(self) -> str:
        return super().format_usage().replace("usage:", "用法：", 1)

    def format_help(self) -> str:
        return super().format_help().replace("usage:", "用法：", 1)


def build_parser() -> argparse.ArgumentParser:
    parser = _ChineseArgumentParser(
        prog="cad-text-agent",
        description=(
            "在本地识别 DWG/DXF 图纸中由线段、多段线等图形构成的文字，"
            "并输出可编辑文字及复核报告。"
        ),
        formatter_class=argparse.RawTextHelpFormatter,
        add_help=False,
    )
    parser._positionals.title = "位置参数"
    parser._optionals.title = "选项"
    parser.add_argument("-h", "--help", action="help", help="显示帮助并退出")
    parser.add_argument("输入文件", nargs="+", type=Path, help="要处理的 .dwg 或 .dxf 文件")
    parser.add_argument("-o", "--output-dir", type=Path, metavar="目录", help="输出目录")
    parser.add_argument(
        "--confidence",
        type=float,
        default=0.72,
        metavar="0-1",
        help="自动通过的最低置信度",
    )
    parser.add_argument(
        "--original-action",
        choices=("preserve", "hide", "delete"),
        default="preserve",
        help=(
            "输出副本中的原图元处置：preserve=保留；hide/delete=仅隐藏/删除"
            "可按句柄精确定位的模型空间图元；块内展开笔画会保留并警告"
        ),
    )
    parser.add_argument(
        "--output-entity",
        choices=("TEXT", "MTEXT"),
        default="MTEXT",
        help="输出 CAD 文字实体类型",
    )
    parser.add_argument(
        "--no-review-markers",
        action="store_true",
        help="不在输出图纸中生成待复核标记",
    )
    parser.add_argument(
        "--include-layer",
        action="append",
        default=[],
        metavar="图层",
        help="仅处理指定图层，可重复使用",
    )
    parser.add_argument(
        "--exclude-layer",
        action="append",
        default=[],
        metavar="图层",
        help="排除指定图层，可重复使用",
    )
    parser.add_argument("--no-ocr", action="store_true", help="禁用 OCR 复核阶段")
    parser.add_argument(
        "--ocr-languages",
        default="ch_sim,en",
        metavar="语言列表",
        help="逗号分隔的 OCR 语言",
    )
    parser.add_argument(
        "--max-candidates",
        type=int,
        default=2000,
        metavar="数量",
        help="单图最大候选区域数",
    )
    parser.add_argument("--timeout", type=int, default=300, metavar="秒", help="单图处理超时")
    parser.add_argument(
        "--keep-debug",
        action="store_true",
        help="保留入选候选的调试 PNG，并在结果中记录路径",
    )
    parser.add_argument(
        "--reports",
        default=",".join(SUPPORTED_REPORT_FORMATS),
        metavar="格式列表",
        help="逗号分隔的报告格式：json,csv,txt",
    )
    parser.add_argument(
        "--inspect",
        action="store_true",
        help="仅读取图纸元数据，不执行识别和写图",
    )
    parser.add_argument(
        "--version",
        action="version",
        version="%(prog)s 0.1.0",
        help="显示版本并退出",
    )
    return parser


def _load_pipeline_class() -> Type[Any]:
    """延迟导入重型处理流水线，使 ``--help`` 和报告工具能独立运行。"""

    try:
        module = importlib.import_module("cad_text_agent.pipeline")
        return module.AgentPipeline
    except (ImportError, AttributeError) as exc:
        raise RuntimeError("核心处理流水线未安装完整，请检查安装包。") from exc


def _json_default(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if is_dataclass(value):
        return asdict(value)
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if isinstance(value, (set, tuple)):
        return list(value)
    return str(value)


def _validate_input(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise ValueError(f"输入文件不存在：{resolved}")
    if resolved.suffix.lower() not in SUPPORTED_INPUT_SUFFIXES:
        raise ValueError(f"不支持的文件类型：{resolved.suffix or '无扩展名'}")
    return resolved


def _build_options(args: argparse.Namespace) -> JobOptions:
    languages = [item.strip() for item in args.ocr_languages.split(",") if item.strip()]
    if not languages and not args.no_ocr:
        raise ValueError("启用 OCR 时至少需要一种语言")
    if args.timeout < 1:
        raise ValueError("处理超时必须大于 0 秒")
    return JobOptions(
        confidence_threshold=args.confidence,
        original_action=args.original_action,
        output_entity=args.output_entity,
        review_markers=not args.no_review_markers,
        include_layers=list(args.include_layer),
        exclude_layers=list(args.exclude_layer),
        enable_ocr=not args.no_ocr,
        ocr_languages=languages,
        max_candidates=args.max_candidates,
        timeout_seconds=args.timeout,
        keep_debug_artifacts=args.keep_debug,
    )


def _print_result(result: ProcessingResult, report_paths: Dict[str, Path]) -> None:
    status = "成功" if result.success else "失败"
    review_count = sum(record.needs_review for record in result.records)
    print(
        f"处理{status}：{result.input_path.name}；"
        f"识别 {len(result.records)} 项，待复核 {review_count} 项，"
        f"耗时 {result.elapsed_seconds:.2f} 秒。"
    )
    if result.output_path:
        print(f"输出图纸：{result.output_path}")
    if result.debug_dir:
        print(f"调试栅格：{result.debug_dir}")
    for fmt, path in report_paths.items():
        print(f"{fmt.upper()} 报告：{path}")
    for warning in result.warnings:
        print(f"警告：{warning}", file=sys.stderr)
    for error in result.errors:
        print(f"错误：{error}", file=sys.stderr)


def run(args: argparse.Namespace) -> int:
    """执行已解析的命令行任务，返回进程退出码。"""

    try:
        config = AppConfig.from_env()
        output_dir = (args.output_dir or config.output_dir).expanduser().resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        logger = configure_logging(
            config.log_dir,
            retention_days=config.log_retention_days,
            logger_name="cad_text_agent.cli",
        )
    except Exception as exc:
        print(f"无法初始化本地目录或日志：{exc}", file=sys.stderr)
        return 2

    try:
        options = _build_options(args)
        # 在启动重型组件前校验格式，避免处理完才发现参数错误。
        formats = tuple(part.strip() for part in args.reports.split(",") if part.strip())
        unsupported = set(item.lower().lstrip(".") for item in formats) - set(
            SUPPORTED_REPORT_FORMATS
        )
        if unsupported:
            raise ValueError(f"不支持的报告格式：{'、'.join(sorted(unsupported))}")
        if not formats and not args.inspect:
            raise ValueError("至少需要一种报告格式")
    except ValueError as exc:
        print(f"参数错误：{exc}", file=sys.stderr)
        return 2

    try:
        pipeline = _load_pipeline_class()()
    except Exception as exc:
        logger.exception("处理流水线初始化失败")
        print(f"启动失败：{exc}", file=sys.stderr)
        return 2

    exit_code = 0
    total = len(args.输入文件)
    for index, raw_path in enumerate(args.输入文件, start=1):
        try:
            input_path = _validate_input(raw_path)
            print(f"[{index}/{total}] 正在处理：{input_path}")
            if args.inspect:
                metadata = pipeline.inspect(input_path, timeout_seconds=options.timeout_seconds)
                print(json.dumps(metadata, ensure_ascii=False, indent=2, default=_json_default))
                continue

            result = pipeline.process(input_path, output_dir, options)
            if not isinstance(result, ProcessingResult):
                raise TypeError("处理流水线返回了无效结果")
            report_paths = generate_reports(result, output_dir, formats)
            _print_result(result, report_paths)
            if not result.success:
                exit_code = 1
        except (KeyboardInterrupt, SystemExit):
            print("\n任务已由用户取消。", file=sys.stderr)
            return 130
        except Exception as exc:
            exit_code = 1
            logger.exception("处理文件失败：%s", raw_path)
            print(f"处理失败：{raw_path}：{exc}", file=sys.stderr)
    return exit_code


def main(argv: Optional[Sequence[str]] = None) -> int:
    """命令行入口；便于测试时直接传入参数数组。"""

    parser = build_parser()
    args = parser.parse_args(argv)
    return run(args)


if __name__ == "__main__":  # pragma: no cover - 打包后的命令行入口
    raise SystemExit(main())


__all__ = ["build_parser", "main", "run"]
