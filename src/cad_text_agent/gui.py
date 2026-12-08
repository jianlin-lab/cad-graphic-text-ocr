"""Tkinter 本地桌面端：文件队列、选项、进度与识别结果复核。"""

from __future__ import annotations

import importlib
import inspect
import queue
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Type

from .config import AppConfig
from .logging_utils import configure_logging
from .models import JobOptions, ProcessingResult
from .reporting import generate_reports

try:  # 某些最小化 Python 环境未打包 Tk，但仍应允许导入 CLI/API。
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ImportError:  # pragma: no cover - 依赖于本机 Python 发行版
    tk = None  # type: ignore[assignment]
    filedialog = messagebox = ttk = None  # type: ignore[assignment]


SUPPORTED_INPUT_SUFFIXES = {".dwg", ".dxf"}
ACTION_LABEL_TO_VALUE = {
    "保留原图元": "preserve",
    "隐藏可精确映射图元": "hide",
    "删除可精确映射图元": "delete",
}


def _load_pipeline_class() -> Type[Any]:
    try:
        return importlib.import_module("cad_text_agent.pipeline").AgentPipeline
    except (ImportError, AttributeError) as exc:
        raise RuntimeError("核心处理流水线未安装完整。") from exc


@dataclass
class _QueueEntry:
    item_id: str
    path: Path


class CadTextAgentGUI:
    """不依赖网络的批量处理桌面界面。"""

    def __init__(self, root: Optional[Any] = None) -> None:
        if tk is None or ttk is None:
            raise RuntimeError("当前 Python 未安装 Tkinter，无法启动桌面界面。")
        self.root = root or tk.Tk()
        self.root.title("CAD 图形化文字识别智能体")
        self.root.geometry("1120x760")
        self.root.minsize(900, 620)

        self.config = AppConfig.from_env()
        self.config.ensure_directories()
        self.logger = configure_logging(
            self.config.log_dir,
            retention_days=self.config.log_retention_days,
            logger_name="cad_text_agent.gui",
        )
        self.entries: Dict[str, _QueueEntry] = {}
        self.events: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker: Optional[threading.Thread] = None
        self.close_when_finished = False

        self.output_dir_var = tk.StringVar(value=str(self.config.output_dir))
        self.confidence_var = tk.StringVar(value="0.72")
        self.action_var = tk.StringVar(value="保留原图元")
        self.entity_var = tk.StringVar(value="MTEXT")
        self.enable_ocr_var = tk.BooleanVar(value=True)
        self.review_markers_var = tk.BooleanVar(value=True)
        self.keep_debug_var = tk.BooleanVar(value=False)
        self.include_layers_var = tk.StringVar()
        self.exclude_layers_var = tk.StringVar()
        self.json_report_var = tk.BooleanVar(value=True)
        self.csv_report_var = tk.BooleanVar(value=True)
        self.txt_report_var = tk.BooleanVar(value=True)
        self.status_var = tk.StringVar(value="就绪：请添加 DWG 或 DXF 图纸。")
        self.progress_var = tk.DoubleVar(value=0.0)

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(100, self._drain_events)

    def _build_ui(self) -> None:
        assert ttk is not None
        container = ttk.Frame(self.root, padding=12)
        container.pack(fill="both", expand=True)
        container.columnconfigure(0, weight=1)
        container.rowconfigure(1, weight=3)
        container.rowconfigure(3, weight=2)

        toolbar = ttk.Frame(container)
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ttk.Button(toolbar, text="添加文件…", command=self.add_files).pack(side="left")
        ttk.Button(toolbar, text="添加文件夹…", command=self.add_folder).pack(side="left", padx=6)
        ttk.Button(toolbar, text="移除所选", command=self.remove_selected).pack(side="left")
        ttk.Button(toolbar, text="清空队列", command=self.clear_queue).pack(side="left", padx=6)
        self.start_button = ttk.Button(toolbar, text="开始识别", command=self.start_processing)
        self.start_button.pack(side="right")
        self.cancel_button = ttk.Button(
            toolbar, text="取消剩余任务", command=self.cancel_processing, state="disabled"
        )
        self.cancel_button.pack(side="right", padx=6)

        queue_frame = ttk.LabelFrame(container, text="处理队列", padding=8)
        queue_frame.grid(row=1, column=0, sticky="nsew")
        queue_frame.columnconfigure(0, weight=1)
        queue_frame.rowconfigure(0, weight=1)
        columns = ("path", "status", "count", "review", "elapsed", "output")
        self.queue_tree = ttk.Treeview(
            queue_frame, columns=columns, show="headings", selectmode="extended"
        )
        headings = {
            "path": "输入文件",
            "status": "状态",
            "count": "识别数",
            "review": "待复核",
            "elapsed": "耗时（秒）",
            "output": "输出图纸",
        }
        widths = {
            "path": 330,
            "status": 135,
            "count": 75,
            "review": 75,
            "elapsed": 90,
            "output": 300,
        }
        for column in columns:
            self.queue_tree.heading(column, text=headings[column])
            self.queue_tree.column(column, width=widths[column], minwidth=60, anchor="w")
        queue_scroll = ttk.Scrollbar(queue_frame, orient="vertical", command=self.queue_tree.yview)
        horizontal_scroll = ttk.Scrollbar(
            queue_frame, orient="horizontal", command=self.queue_tree.xview
        )
        self.queue_tree.configure(
            yscrollcommand=queue_scroll.set, xscrollcommand=horizontal_scroll.set
        )
        self.queue_tree.grid(row=0, column=0, sticky="nsew")
        queue_scroll.grid(row=0, column=1, sticky="ns")
        horizontal_scroll.grid(row=1, column=0, sticky="ew")

        options = ttk.LabelFrame(container, text="识别与输出选项", padding=8)
        options.grid(row=2, column=0, sticky="ew", pady=8)
        options.columnconfigure(1, weight=1)
        options.columnconfigure(5, weight=1)

        ttk.Label(options, text="输出目录").grid(row=0, column=0, sticky="w")
        ttk.Entry(options, textvariable=self.output_dir_var).grid(
            row=0, column=1, columnspan=4, sticky="ew", padx=(6, 6)
        )
        ttk.Button(options, text="选择…", command=self.choose_output_dir).grid(
            row=0, column=5, sticky="e"
        )

        ttk.Label(options, text="置信度阈值").grid(row=1, column=0, sticky="w", pady=(7, 0))
        ttk.Entry(options, width=9, textvariable=self.confidence_var).grid(
            row=1, column=1, sticky="w", padx=(6, 16), pady=(7, 0)
        )
        ttk.Label(options, text="原图元").grid(row=1, column=2, sticky="w", pady=(7, 0))
        ttk.Combobox(
            options,
            state="readonly",
            width=22,
            values=tuple(ACTION_LABEL_TO_VALUE),
            textvariable=self.action_var,
        ).grid(row=1, column=3, sticky="w", padx=(6, 16), pady=(7, 0))
        ttk.Label(options, text="输出实体").grid(row=1, column=4, sticky="w", pady=(7, 0))
        ttk.Combobox(
            options,
            state="readonly",
            width=9,
            values=("MTEXT", "TEXT"),
            textvariable=self.entity_var,
        ).grid(row=1, column=5, sticky="w", padx=(6, 0), pady=(7, 0))

        ttk.Label(options, text="仅处理图层").grid(row=2, column=0, sticky="w", pady=(7, 0))
        ttk.Entry(options, textvariable=self.include_layers_var).grid(
            row=2, column=1, sticky="ew", padx=(6, 16), pady=(7, 0)
        )
        ttk.Label(options, text="排除图层").grid(row=2, column=2, sticky="w", pady=(7, 0))
        ttk.Entry(options, textvariable=self.exclude_layers_var).grid(
            row=2, column=3, sticky="ew", padx=(6, 16), pady=(7, 0)
        )
        ttk.Label(options, text="（多个图层用逗号分隔）").grid(
            row=2, column=4, columnspan=2, sticky="w", pady=(7, 0)
        )

        toggles = ttk.Frame(options)
        toggles.grid(row=3, column=0, columnspan=6, sticky="ew", pady=(7, 0))
        ttk.Checkbutton(
            toggles,
            text="启用本地 OCR（缺模型则转人工复核）",
            variable=self.enable_ocr_var,
        ).pack(side="left")
        ttk.Checkbutton(toggles, text="生成复核标记", variable=self.review_markers_var).pack(
            side="left", padx=12
        )
        ttk.Checkbutton(
            toggles,
            text="保留候选调试图像",
            variable=self.keep_debug_var,
        ).pack(side="left")
        ttk.Label(toggles, text="报告：").pack(side="left", padx=(24, 4))
        ttk.Checkbutton(toggles, text="JSON", variable=self.json_report_var).pack(side="left")
        ttk.Checkbutton(toggles, text="CSV", variable=self.csv_report_var).pack(side="left", padx=6)
        ttk.Checkbutton(toggles, text="TXT", variable=self.txt_report_var).pack(side="left")

        result_frame = ttk.LabelFrame(container, text="识别明细", padding=8)
        result_frame.grid(row=3, column=0, sticky="nsew")
        result_frame.columnconfigure(0, weight=1)
        result_frame.rowconfigure(0, weight=1)
        result_columns = ("file", "text", "confidence", "review", "source", "bbox")
        self.result_tree = ttk.Treeview(result_frame, columns=result_columns, show="headings")
        result_headings = {
            "file": "来源图纸",
            "text": "识别文字",
            "confidence": "置信度",
            "review": "复核",
            "source": "来源类型",
            "bbox": "外接框 (min_x, min_y, max_x, max_y)",
        }
        result_widths = {
            "file": 150,
            "text": 260,
            "confidence": 85,
            "review": 60,
            "source": 100,
            "bbox": 300,
        }
        for column in result_columns:
            self.result_tree.heading(column, text=result_headings[column])
            self.result_tree.column(column, width=result_widths[column], anchor="w")
        result_scroll = ttk.Scrollbar(
            result_frame, orient="vertical", command=self.result_tree.yview
        )
        self.result_tree.configure(yscrollcommand=result_scroll.set)
        self.result_tree.grid(row=0, column=0, sticky="nsew")
        result_scroll.grid(row=0, column=1, sticky="ns")

        footer = ttk.Frame(container)
        footer.grid(row=4, column=0, sticky="ew", pady=(8, 0))
        footer.columnconfigure(0, weight=1)
        ttk.Label(footer, textvariable=self.status_var).grid(row=0, column=0, sticky="w")
        ttk.Progressbar(footer, variable=self.progress_var, maximum=100, length=280).grid(
            row=0, column=1, sticky="e", padx=(8, 0)
        )

    def add_files(self) -> None:
        assert filedialog is not None
        paths = filedialog.askopenfilenames(
            title="选择 DWG/DXF 图纸",
            filetypes=(("CAD 图纸", "*.dwg *.DWG *.dxf *.DXF"), ("所有文件", "*.*")),
        )
        self._add_paths(Path(path) for path in paths)

    def add_folder(self) -> None:
        assert filedialog is not None
        selected = filedialog.askdirectory(title="选择包含 CAD 图纸的文件夹")
        if not selected:
            return
        directory = Path(selected)
        self._add_paths(
            path
            for path in sorted(directory.iterdir())
            if path.suffix.lower() in SUPPORTED_INPUT_SUFFIXES
        )

    def _add_paths(self, paths: Any) -> None:
        existing = {entry.path for entry in self.entries.values()}
        added = 0
        for raw_path in paths:
            path = raw_path.expanduser().resolve()
            if not path.is_file() or path.suffix.lower() not in SUPPORTED_INPUT_SUFFIXES:
                continue
            if path in existing:
                continue
            item_id = self.queue_tree.insert("", "end", values=(str(path), "等待中", "", "", "", ""))
            self.entries[item_id] = _QueueEntry(item_id=item_id, path=path)
            existing.add(path)
            added += 1
        self.status_var.set(f"队列共 {len(self.entries)} 个文件，本次新增 {added} 个。")

    def remove_selected(self) -> None:
        if self._is_running():
            return
        for item_id in self.queue_tree.selection():
            self.entries.pop(item_id, None)
            self.queue_tree.delete(item_id)
        self.status_var.set(f"队列共 {len(self.entries)} 个文件。")

    def clear_queue(self) -> None:
        if self._is_running():
            return
        for item_id in tuple(self.entries):
            self.queue_tree.delete(item_id)
        self.entries.clear()
        for item_id in self.result_tree.get_children():
            self.result_tree.delete(item_id)
        self.progress_var.set(0)
        self.status_var.set("队列已清空。")

    def choose_output_dir(self) -> None:
        assert filedialog is not None
        selected = filedialog.askdirectory(
            title="选择输出目录", initialdir=self.output_dir_var.get() or str(Path.cwd())
        )
        if selected:
            self.output_dir_var.set(selected)

    @staticmethod
    def _layers(value: str) -> List[str]:
        return [item.strip() for item in value.replace("，", ",").split(",") if item.strip()]

    def _read_options(self) -> Tuple[Path, JobOptions, Tuple[str, ...]]:
        try:
            confidence = float(self.confidence_var.get())
        except ValueError as exc:
            raise ValueError("置信度阈值必须是 0 到 1 之间的数字") from exc
        output_dir = Path(self.output_dir_var.get()).expanduser().resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        formats = tuple(
            fmt
            for fmt, enabled in (
                ("json", self.json_report_var.get()),
                ("csv", self.csv_report_var.get()),
                ("txt", self.txt_report_var.get()),
            )
            if enabled
        )
        if not formats:
            raise ValueError("至少需要选择一种报告格式")
        options = JobOptions(
            confidence_threshold=confidence,
            original_action=ACTION_LABEL_TO_VALUE[self.action_var.get()],  # type: ignore[arg-type]
            output_entity=self.entity_var.get(),  # type: ignore[arg-type]
            review_markers=self.review_markers_var.get(),
            include_layers=self._layers(self.include_layers_var.get()),
            exclude_layers=self._layers(self.exclude_layers_var.get()),
            enable_ocr=self.enable_ocr_var.get(),
            ocr_languages=["ch_sim", "en"],
            keep_debug_artifacts=self.keep_debug_var.get(),
        )
        return output_dir, options, formats

    def start_processing(self) -> None:
        assert messagebox is not None
        if self._is_running():
            return
        if not self.entries:
            messagebox.showinfo("暂无任务", "请先添加至少一个 DWG 或 DXF 文件。")
            return
        try:
            output_dir, options, formats = self._read_options()
        except (ValueError, OSError) as exc:
            messagebox.showerror("选项无效", str(exc))
            return

        for entry in self.entries.values():
            self.queue_tree.set(entry.item_id, "status", "等待中")
            for column in ("count", "review", "elapsed", "output"):
                self.queue_tree.set(entry.item_id, column, "")
        for item_id in self.result_tree.get_children():
            self.result_tree.delete(item_id)
        self.progress_var.set(0)
        self.cancel_event.clear()
        self.start_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.status_var.set("正在初始化处理流水线…")
        entries = list(self.entries.values())
        self.worker = threading.Thread(
            target=self._worker_main,
            args=(entries, output_dir, options, formats),
            name="cad-text-agent-worker",
            daemon=True,
        )
        self.worker.start()

    def _worker_main(
        self,
        entries: List[_QueueEntry],
        output_dir: Path,
        options: JobOptions,
        formats: Tuple[str, ...],
    ) -> None:
        total = len(entries)
        progress_context: Dict[str, Any] = {"completed": 0, "name": ""}

        def pipeline_progress(message: str, fraction: float) -> None:
            self.events.put(
                (
                    "stage",
                    (
                        progress_context["name"],
                        message,
                        progress_context["completed"],
                        total,
                        fraction,
                    ),
                )
            )

        try:
            pipeline_class = _load_pipeline_class()
            try:
                accepts_progress = "progress_callback" in inspect.signature(
                    pipeline_class
                ).parameters
            except (TypeError, ValueError):
                accepts_progress = False
            pipeline = (
                pipeline_class(progress_callback=pipeline_progress)
                if accepts_progress
                else pipeline_class()
            )
        except Exception as exc:
            self.logger.exception("处理流水线初始化失败")
            self.events.put(("fatal", str(exc)))
            return

        completed = 0
        for entry in entries:
            if self.cancel_event.is_set():
                self.events.put(("cancelled_item", entry.item_id))
                continue
            self.events.put(("started", (entry.item_id, entry.path, completed, total)))
            progress_context["completed"] = completed
            progress_context["name"] = entry.path.name
            try:
                result = pipeline.process(entry.path, output_dir, options)
                if not isinstance(result, ProcessingResult):
                    raise TypeError("处理流水线返回了无效结果")
                generate_reports(result, output_dir, formats)
                self.events.put(("result", (entry.item_id, result)))
            except Exception as exc:
                self.logger.exception("处理图纸失败：%s", entry.path)
                self.events.put(("error", (entry.item_id, entry.path, str(exc))))
            completed += 1
            self.events.put(("progress", (completed, total)))
        self.events.put(("finished", self.cancel_event.is_set()))

    def _drain_events(self) -> None:
        try:
            while True:
                event, payload = self.events.get_nowait()
                self._handle_event(event, payload)
        except queue.Empty:
            pass
        finally:
            self.root.after(100, self._drain_events)

    def _handle_event(self, event: str, payload: Any) -> None:
        assert messagebox is not None
        if event == "started":
            item_id, path, completed, total = payload
            self.queue_tree.set(item_id, "status", "处理中")
            self.queue_tree.see(item_id)
            self.status_var.set(f"正在处理 {completed + 1}/{total}：{path.name}")
        elif event == "result":
            item_id, result = payload
            review_count = sum(record.needs_review for record in result.records)
            if not result.success:
                queue_status = "完成（有错误）"
            elif result.warnings:
                queue_status = f"成功（{len(result.warnings)} 条警告）"
            else:
                queue_status = "成功"
            self.queue_tree.set(item_id, "status", queue_status)
            self.queue_tree.set(item_id, "count", str(len(result.records)))
            self.queue_tree.set(item_id, "review", str(review_count))
            self.queue_tree.set(item_id, "elapsed", f"{result.elapsed_seconds:.2f}")
            self.queue_tree.set(item_id, "output", str(result.output_path or ""))
            for record in result.records:
                bbox = record.bbox
                self.result_tree.insert(
                    "",
                    "end",
                    values=(
                        result.input_path.name,
                        record.text,
                        f"{record.confidence:.1%}",
                        "是" if record.needs_review else "否",
                        record.source_type,
                        f"{bbox.min_x:.3f}, {bbox.min_y:.3f}, {bbox.max_x:.3f}, {bbox.max_y:.3f}",
                    ),
                )
        elif event == "error":
            item_id, path, message = payload
            self.queue_tree.set(item_id, "status", "失败")
            self.status_var.set(f"处理失败：{path.name}：{message}")
        elif event == "cancelled_item":
            self.queue_tree.set(payload, "status", "已取消")
        elif event == "progress":
            completed, total = payload
            self.progress_var.set(completed / max(total, 1) * 100)
        elif event == "stage":
            filename, message, completed, total, fraction = payload
            bounded_fraction = max(0.0, min(1.0, float(fraction)))
            self.progress_var.set((completed + bounded_fraction) / max(total, 1) * 100)
            self.status_var.set(f"{filename}：{message}")
        elif event == "fatal":
            self.start_button.configure(state="normal")
            self.cancel_button.configure(state="disabled")
            self.status_var.set(f"启动失败：{payload}")
            if self.close_when_finished:
                self.root.after_idle(self.root.destroy)
            else:
                messagebox.showerror("启动失败", str(payload))
        elif event == "finished":
            cancelled = bool(payload)
            self.start_button.configure(state="normal")
            self.cancel_button.configure(state="disabled")
            self.status_var.set("已取消剩余任务。" if cancelled else "队列处理完成。")
            if self.close_when_finished:
                self.root.after_idle(self.root.destroy)

    def cancel_processing(self) -> None:
        if self._is_running():
            self.cancel_event.set()
            self.cancel_button.configure(state="disabled")
            self.status_var.set("已请求取消；当前文件完成后将停止剩余任务。")

    def _is_running(self) -> bool:
        return self.worker is not None and self.worker.is_alive()

    def _on_close(self) -> None:
        assert messagebox is not None
        if not self._is_running():
            self.root.destroy()
            return
        if not messagebox.askyesno(
            "确认退出",
            "仍有图纸正在处理。要取消剩余任务，并在当前文件安全结束后退出吗？",
        ):
            return
        self.close_when_finished = True
        self.cancel_processing()
        self.start_button.configure(state="disabled")
        self.status_var.set("正在等待当前文件安全结束，结束后将自动退出…")

    def run(self) -> None:
        self.root.mainloop()


def main() -> int:
    try:
        application = CadTextAgentGUI()
        application.run()
        return 0
    except Exception as exc:
        # 在无图形环境中也给出可读信息，而不是 Tcl 调用栈。
        print(f"无法启动桌面界面：{exc}", file=__import__("sys").stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


__all__ = ["CadTextAgentGUI", "main"]
