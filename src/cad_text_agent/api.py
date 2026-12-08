"""可选的本地 FastAPI 接口。

服务主程序固定绑定环回地址，不发起任何外部网络请求。FastAPI 是可选
依赖，因此导入本模块本身不会要求安装 Web 组件。
"""

import argparse
import asyncio
import importlib
import ipaddress
import json
import logging
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple, Type, Union

from .config import AppConfig
from .logging_utils import configure_logging
from .models import JobOptions, ProcessingResult
from .reporting import SUPPORTED_REPORT_FORMATS, generate_reports

PipelineFactory = Callable[[], Any]
SUPPORTED_INPUT_SUFFIXES = {".dwg", ".dxf"}


class _ChineseArgumentParser(argparse.ArgumentParser):
    def format_usage(self) -> str:
        return super().format_usage().replace("usage:", "用法：", 1)

    def format_help(self) -> str:
        return super().format_help().replace("usage:", "用法：", 1)

    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}：参数错误：{message}\n")


def _load_pipeline_class() -> Type[Any]:
    try:
        return importlib.import_module("cad_text_agent.pipeline").AgentPipeline
    except (ImportError, AttributeError) as exc:
        raise RuntimeError("核心处理流水线未安装完整。") from exc


def _default_pipeline_factory() -> Any:
    return _load_pipeline_class()()


def _job_options(values: Optional[Mapping[str, Any]]) -> JobOptions:
    source = dict(values or {})
    permitted = {
        "confidence_threshold",
        "original_action",
        "output_entity",
        "review_markers",
        "include_layers",
        "exclude_layers",
        "enable_ocr",
        "ocr_languages",
        "max_candidates",
        "timeout_seconds",
        "keep_debug_artifacts",
    }
    unknown = set(source) - permitted
    if unknown:
        raise ValueError(f"不支持的选项：{'、'.join(sorted(unknown))}")
    if "original_action" in source and source["original_action"] not in {
        "preserve",
        "hide",
        "delete",
    }:
        raise ValueError("original_action 必须是 preserve、hide 或 delete")
    if "output_entity" in source and source["output_entity"] not in {"TEXT", "MTEXT"}:
        raise ValueError("output_entity 必须是 TEXT 或 MTEXT")
    for name in ("include_layers", "exclude_layers", "ocr_languages"):
        if name in source and (
            not isinstance(source[name], list)
            or not all(isinstance(item, str) for item in source[name])
        ):
            raise ValueError(f"{name} 必须是字符串数组")
    for name in ("review_markers", "enable_ocr", "keep_debug_artifacts"):
        if name in source and not isinstance(source[name], bool):
            raise ValueError(f"{name} 必须是布尔值")
    for name in ("max_candidates", "timeout_seconds"):
        if name in source and (
            isinstance(source[name], bool)
            or not isinstance(source[name], int)
            or source[name] < 1
        ):
            raise ValueError(f"{name} 必须是正整数")
    if "confidence_threshold" in source and (
        isinstance(source["confidence_threshold"], bool)
        or not isinstance(source["confidence_threshold"], (int, float))
    ):
        raise ValueError("confidence_threshold 必须是 0 到 1 之间的数字")
    try:
        options = JobOptions(**source)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"识别选项无效：{exc}") from exc
    if options.timeout_seconds < 1:
        raise ValueError("timeout_seconds 必须是正整数")
    if options.enable_ocr and not options.ocr_languages:
        raise ValueError("启用 OCR 时 ocr_languages 不能为空")
    return options


def _report_formats(value: Any) -> Tuple[str, ...]:
    if value is None:
        return SUPPORTED_REPORT_FORMATS
    if isinstance(value, str):
        items = value.split(",")
    elif isinstance(value, (list, tuple)):
        items = value
    else:
        raise ValueError("报告格式必须是字符串或字符串数组")
    formats = tuple(str(item).strip().lower().lstrip(".") for item in items if str(item).strip())
    if not formats:
        raise ValueError("至少需要一种报告格式")
    unsupported = set(formats) - set(SUPPORTED_REPORT_FORMATS)
    if unsupported:
        raise ValueError(f"不支持的报告格式：{'、'.join(sorted(unsupported))}")
    return tuple(dict.fromkeys(formats))


def _input_path(value: Any) -> Path:
    if not isinstance(value, (str, Path)) or not str(value).strip():
        raise ValueError("缺少 input_path")
    path = Path(value).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"输入文件不存在：{path}")
    if path.suffix.lower() not in SUPPORTED_INPUT_SUFFIXES:
        raise ValueError(f"不支持的文件类型：{path.suffix or '无扩展名'}")
    return path


def _is_loopback_host(host: Optional[str]) -> bool:
    if host in (None, "", "localhost", "testclient", "testserver"):
        return True
    # IPv6 地址可能由 ASGI 服务器以方括号传入。
    candidate = host.strip("[]")
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


def create_app(
    *,
    pipeline_factory: Optional[PipelineFactory] = None,
    base_output_dir: Optional[Union[str, Path]] = None,
    max_upload_bytes: int = 512 * 1024 * 1024,
) -> Any:
    """创建仅用于本机调用的 FastAPI 应用。

    ``pipeline_factory`` 主要用于测试注入，也允许集成方为每个请求创建独立
    流水线实例。
    """

    try:
        from fastapi import FastAPI, HTTPException, Request
        from fastapi.encoders import jsonable_encoder
        from fastapi.exceptions import RequestValidationError
        from fastapi.responses import JSONResponse
    except ImportError as exc:  # pragma: no cover - 取决于可选依赖
        raise RuntimeError(
            "未安装 API 依赖，请执行：pip install 'cad-graph-text-agent[api]'"
        ) from exc

    if max_upload_bytes < 1:
        raise ValueError("max_upload_bytes 必须大于 0")

    config = AppConfig.from_env()
    output_root = Path(base_output_dir or config.output_dir).expanduser().resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    logger = configure_logging(
        config.log_dir,
        retention_days=config.log_retention_days,
        logger_name="cad_text_agent.api",
    )
    make_pipeline = pipeline_factory or _default_pipeline_factory

    app = FastAPI(
        title="CAD 图形化文字识别智能体",
        description="只在本机运行的 DWG/DXF 图形文字识别与转换接口。",
        version="0.1.0",
        docs_url="/docs",
        redoc_url=None,
    )

    @app.middleware("http")
    async def reject_non_local_requests(request: Request, call_next: Callable[..., Any]) -> Any:
        host = request.client.host if request.client else None
        if not _is_loopback_host(host):
            logger.warning("已拒绝非本机 API 请求：%s", host)
            return JSONResponse(status_code=403, content={"detail": "本服务仅允许本机访问"})
        return await call_next(request)

    @app.exception_handler(ValueError)
    async def value_error_handler(_request: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(FileNotFoundError)
    async def file_not_found_handler(_request: Request, exc: FileNotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(RequestValidationError)
    async def request_validation_handler(
        _request: Request, _exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={"detail": "请求 JSON 格式或字段类型无效"},
        )

    @app.get("/health", summary="健康检查")
    @app.get("/v1/health", summary="健康检查", include_in_schema=False)
    def health() -> Dict[str, Any]:
        return {
            "status": "正常",
            "service": "CAD 图形化文字识别智能体",
            "version": "0.1.0",
            "local_only": True,
        }

    def inspect_impl(body: Mapping[str, Any]) -> Any:
        path = _input_path(body.get("input_path"))
        try:
            metadata = make_pipeline().inspect(path)
            return jsonable_encoder({"input_path": str(path), "metadata": metadata})
        except (ValueError, FileNotFoundError):
            raise
        except Exception as exc:
            logger.exception("读取图纸元数据失败：%s", path)
            raise HTTPException(status_code=500, detail=f"读取图纸失败：{exc}") from exc

    @app.post("/inspect", summary="检查图纸元数据")
    @app.post("/v1/inspect", summary="检查图纸元数据", include_in_schema=False)
    def inspect_drawing(body: Dict[str, Any]) -> Any:
        return inspect_impl(body)

    def process_impl(body: Mapping[str, Any]) -> Any:
        path = _input_path(body.get("input_path"))
        requested_output = body.get("output_dir")
        if requested_output is not None and not isinstance(requested_output, (str, Path)):
            raise ValueError("output_dir 必须是本地路径字符串")
        destination = (
            Path(requested_output).expanduser().resolve() if requested_output else output_root
        )
        try:
            destination.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ValueError(f"无法创建输出目录：{destination}：{exc}") from exc
        options_value = body.get("options")
        if options_value is not None and not isinstance(options_value, Mapping):
            raise ValueError("options 必须是 JSON 对象")
        options = _job_options(options_value)
        formats = _report_formats(body.get("report_formats"))

        try:
            result = make_pipeline().process(path, destination, options)
            if not isinstance(result, ProcessingResult):
                raise TypeError("处理流水线返回了无效结果")
            generate_reports(result, destination, formats)
            return jsonable_encoder(result.to_dict())
        except (ValueError, FileNotFoundError):
            raise
        except Exception as exc:
            logger.exception("处理图纸失败：%s", path)
            raise HTTPException(status_code=500, detail=f"处理图纸失败：{exc}") from exc

    @app.post("/process", summary="识别并转换图纸")
    @app.post("/v1/process", summary="识别并转换图纸", include_in_schema=False)
    def process_drawing(body: Dict[str, Any]) -> Any:
        return process_impl(body)

    @app.post("/upload", summary="上传并处理图纸")
    @app.post("/v1/upload", summary="上传并处理图纸", include_in_schema=False)
    async def upload_drawing(request: Request) -> Any:
        """接受 multipart 上传；上传副本仅在临时目录中存在。"""

        try:
            form = await request.form()
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail="无法读取上传表单，请确认已安装 python-multipart。",
            ) from exc
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise HTTPException(status_code=400, detail="缺少上传文件字段 file")
        filename = Path(str(getattr(upload, "filename", "drawing.dxf"))).name
        suffix = Path(filename).suffix.lower()
        if suffix not in SUPPORTED_INPUT_SUFFIXES:
            raise HTTPException(status_code=400, detail=f"不支持的文件类型：{suffix or '无扩展名'}")

        options_raw = form.get("options", "{}")
        formats_raw = form.get("report_formats", ",".join(SUPPORTED_REPORT_FORMATS))
        try:
            options_mapping = json.loads(str(options_raw)) if options_raw else {}
            if not isinstance(options_mapping, dict):
                raise ValueError("options 必须是 JSON 对象")
        except (json.JSONDecodeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"options 无效：{exc}") from exc

        with tempfile.TemporaryDirectory(prefix="cad-text-agent-upload-") as temporary_dir:
            temporary_path = Path(temporary_dir) / filename
            size = 0
            # 使用分块写入限制内存和上传大小。
            with temporary_path.open("wb") as stream:
                while True:
                    chunk = await upload.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > max_upload_bytes:
                        raise HTTPException(
                            status_code=413,
                            detail=f"上传文件超过限制（{max_upload_bytes} 字节）",
                        )
                    stream.write(chunk)
            body = {
                "input_path": str(temporary_path),
                "output_dir": str(output_root),
                "options": options_mapping,
                "report_formats": str(formats_raw),
            }
            # CAD/OCR 处理是 CPU/子进程密集任务，避免阻塞 ASGI 事件循环。
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, process_impl, body)

    return app


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _ChineseArgumentParser(
        prog="cad-text-agent-api",
        description="启动仅限本机访问的 CAD 图形文字识别 API。",
        add_help=False,
    )
    parser._positionals.title = "位置参数"
    parser._optionals.title = "选项"
    parser.add_argument("-h", "--help", action="help", help="显示帮助并退出")
    parser.add_argument("--port", type=int, default=8765, metavar="端口", help="本地监听端口")
    parser.add_argument(
        "--output-dir", type=Path, metavar="目录", help="默认输出目录"
    )
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("端口必须位于 1–65535 之间")

    try:
        import uvicorn
    except ImportError:
        print(
            "未安装 API 依赖，请执行：pip install 'cad-graph-text-agent[api]'",
            file=sys.stderr,
        )
        return 2

    try:
        app = create_app(base_output_dir=args.output_dir)
    except Exception as exc:
        print(f"无法初始化本地 API：{exc}", file=sys.stderr)
        return 2
    logging.getLogger("cad_text_agent.api").info("本地 API 已启动，端口：%s", args.port)
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="info")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


__all__ = ["create_app", "main"]
