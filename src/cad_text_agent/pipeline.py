"""End-to-end orchestration for one local CAD recognition job."""

from __future__ import annotations

import logging
import math
import os
import time
import unicodedata
import uuid
from collections import Counter
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Callable

from PIL import Image

from .config import AppConfig
from .detector import GeometryTextDetector
from .models import (
    BoundingBox,
    CandidateRegion,
    JobOptions,
    ProcessingResult,
    RecognitionRecord,
)
from .ocr import (
    EasyOCREngine,
    OCREngine,
    OCRUnavailableError,
    PaddleRecognitionEngine,
    ReviewOnlyOCREngine,
)
from .rasterizer import CandidateRasterizer

LOGGER = logging.getLogger("cad_text_agent.pipeline")
ProgressCallback = Callable[[str, float], None]


def _available_output_path(directory: Path, source: Path) -> Path:
    """Choose a deterministic new filename without overwriting prior output."""

    base = directory / f"{source.stem}_converted{source.suffix.lower()}"
    if not base.exists():
        return base
    for index in range(2, 10_000):
        candidate = directory / f"{source.stem}_converted_{index}{source.suffix.lower()}"
        if not candidate.exists():
            return candidate
    return directory / (
        f"{source.stem}_converted_{datetime.now().strftime('%Y%m%d-%H%M%S')}_"
        f"{uuid.uuid4().hex[:8]}{source.suffix.lower()}"
    )


class AgentPipeline:
    """Coordinates CAD parsing, geometry detection, OCR, writing, and reports.

    Dependencies are injectable so automated tests can use an in-memory CAD
    provider and deterministic OCR engine.  Production defaults are loaded
    lazily; importing the package never starts AutoCAD or loads neural models.
    """

    def __init__(
        self,
        config: AppConfig | None = None,
        cad_io=None,
        detector: GeometryTextDetector | None = None,
        ocr_engine: OCREngine | None = None,
        progress_callback: ProgressCallback | None = None,
    ) -> None:
        self.config = config or AppConfig.from_env()
        self.config.ensure_directories()
        self._cad_io = cad_io
        self.detector = detector or GeometryTextDetector()
        self._ocr_engine = ocr_engine
        self.rasterizer = CandidateRasterizer()
        self.progress_callback = progress_callback

    @property
    def cad_io(self):
        if self._cad_io is None:
            from .cad import CadIO

            self._cad_io = CadIO(self.config)
        return self._cad_io

    def _progress(self, message: str, fraction: float) -> None:
        LOGGER.info("%s (%.0f%%)", message, fraction * 100.0)
        if self.progress_callback is not None:
            self.progress_callback(message, max(0.0, min(1.0, fraction)))

    def _resolve_ocr(self, options: JobOptions, warnings: list[str]) -> OCREngine:
        if not options.enable_ocr:
            return ReviewOnlyOCREngine()
        if self._ocr_engine is not None:
            return self._ocr_engine

        paddle_model_dir = (
            self.config.model_dir / "paddleocr" / "PP-OCRv6_medium_rec"
        )
        if (paddle_model_dir / "inference.pdiparams").is_file():
            engine = PaddleRecognitionEngine(paddle_model_dir)
            try:
                engine._load_model()  # Validate once before an expensive CAD job.
            except OCRUnavailableError as exc:
                warnings.append(f"{exc} 已切换到 EasyOCR 后备。")
            else:
                self._ocr_engine = engine
                return engine

        engine = self._resolve_easy_ocr(options, warnings)
        self._ocr_engine = engine
        return engine

    def _resolve_easy_ocr(
        self,
        options: JobOptions,
        warnings: list[str],
    ) -> OCREngine:
        """Build the strictly local EasyOCR fallback or a review-only engine."""

        local_model_dir = self.config.model_dir / "easyocr"
        # Passing an empty custom directory prevents EasyOCR from using a
        # correctly preinstalled default cache.  Use it only when it contains
        # actual model weights; downloads remain disabled in either case.
        model_dir = local_model_dir if any(local_model_dir.glob("*.pth")) else None
        engine = EasyOCREngine(options.ocr_languages, model_dir=model_dir, gpu=False)
        try:
            engine._load_reader()  # Validate once before an expensive CAD job.
        except OCRUnavailableError as exc:
            warnings.append(str(exc))
            return ReviewOnlyOCREngine()
        return engine

    def _recognize_with_runtime_fallback(
        self,
        engine: OCREngine,
        image,
        options: JobOptions,
        warnings: list[str],
    ):
        """Keep a single candidate inference failure from aborting the CAD job."""

        current = engine
        while True:
            try:
                return current.recognize(image), current
            except OCRUnavailableError as exc:
                if isinstance(current, PaddleRecognitionEngine):
                    warnings.append(f"{exc} 已在当前任务切换到 EasyOCR 后备。")
                    current = self._resolve_easy_ocr(options, warnings)
                    continue
                warnings.append(f"{exc} 已在当前任务切换到人工复核。")
                current = ReviewOnlyOCREngine()
                return current.recognize(image), current

    @staticmethod
    def _estimate_text_height(
        bbox: BoundingBox,
        rotation_degrees: float,
        text: str,
    ) -> float:
        """Estimate CAD character height from an axis-aligned WCS box.

        For quadrant text the short dimension perpendicular to the baseline is
        exact.  At arbitrary angles the oriented rectangle can normally be
        recovered algebraically; close to 45 degrees that system is singular,
        so text length provides a conservative fallback estimate.
        """

        width = max(bbox.width, 1e-9)
        height = max(bbox.height, 1e-9)
        angle = math.radians(rotation_degrees % 180.0)
        cosine = abs(math.cos(angle))
        sine = abs(math.sin(angle))
        determinant = cosine * cosine - sine * sine
        if abs(determinant) >= 0.18:
            recovered = (height * cosine - width * sine) / determinant
            if recovered > 1e-9:
                return min(max(recovered, min(width, height) * 0.15), max(width, height))

        units = 0.0
        for character in text:
            if character.isspace():
                units += 0.35
            elif unicodedata.east_asian_width(character) in {"W", "F"}:
                units += 1.0
            elif character.isalnum():
                units += 0.62
            else:
                units += 0.45
        estimated = math.hypot(width, height) / math.sqrt(max(1.0, units) ** 2 + 1.0)
        return max(1e-9, min(min(width, height), estimated))

    @staticmethod
    def shortlist_candidates(
        candidates: list[CandidateRegion],
        include_layers: list[str],
        drawing_bbox: BoundingBox | None = None,
    ) -> tuple[list[CandidateRegion], str | None]:
        """Apply the production evidence band used before expensive OCR."""

        if not candidates or include_layers:
            return candidates, None
        # If the drawing explicitly labels a layer as text/engraving, that is
        # stronger evidence than similarly compact mechanical contours.  A
        # leader or nearby engraving instruction remains a valid override for
        # text kept on a generic layer.
        drawing_diagonal = (
            math.hypot(drawing_bbox.width, drawing_bbox.height)
            if drawing_bbox is not None
            else 0.0
        )

        def has_semantic_evidence(item: CandidateRegion) -> bool:
            if int(item.debug.get("text_layer", 0)) == 1:
                return True
            if int(item.debug.get("text_pattern", 0)) == 1:
                return True
            # Leader anchors have already been paired one-to-one with a
            # concrete engraving instruction.  A modest spatial score is now
            # meaningful and selects the indicated view without admitting
            # unrelated dimension leaders.
            if float(item.debug.get("leader_proximity", 0.0)) >= 0.12:
                return True
            if float(item.debug.get("keyword_proximity", 0.0)) < 0.45:
                return False
            relative_size = (
                math.hypot(item.bbox.width, item.bbox.height) / drawing_diagonal
                if drawing_diagonal > 0.0
                else float(item.debug.get("relative_size", 0.0))
            )
            # A nearby instruction alone must not promote a large connected
            # mechanical frame.  5.5% is the detector's existing upper bound
            # for the common text-size plateau; explicit text layers and
            # leader endpoints remain exempt.
            return 0.0 < relative_size <= 0.055

        structural_frame_count = max(
            (int(item.debug.get("structural_frame_count", 0)) for item in candidates),
            default=0,
        )
        frame_groups: dict[int, list[CandidateRegion]] = {}
        if structural_frame_count >= 3:
            for item in candidates:
                frame_index = int(item.debug.get("frame_index", -1))
                if frame_index >= 0:
                    frame_groups.setdefault(frame_index, []).append(item)

        if frame_groups:
            # Repeated-sheet/model layouts need local evidence bands: a high
            # score in one view must not suppress a smaller label in another.
            # Keep every explicit semantic candidate; when a frame has none,
            # retain one geometry fallback for OCR instead of every hole or
            # title-cell contour.  This bounds runtime without assuming that
            # every drawing globally has only one text region.
            def has_strong_frame_evidence(item: CandidateRegion) -> bool:
                return (
                    int(item.debug.get("text_layer", 0)) == 1
                    or int(item.debug.get("text_pattern", 0)) == 1
                    or float(item.debug.get("leader_proximity", 0.0)) >= 0.12
                )

            selected: list[CandidateRegion] = []
            for values in frame_groups.values():
                semantic = [item for item in values if has_strong_frame_evidence(item)]
                selected.extend(semantic or [max(values, key=lambda item: item.geometry_score)])
            selected.extend(
                item
                for item in candidates
                if int(item.debug.get("frame_index", -1)) < 0
                and has_strong_frame_evidence(item)
            )
            unique = {item.candidate_id: item for item in selected}
            shortlisted = sorted(
                unique.values(), key=lambda item: item.geometry_score, reverse=True
            )
        else:
            peak = candidates[0].geometry_score
            cutoff = max(0.48, peak - (0.18 if peak >= 0.80 else 0.15))
            shortlisted = [item for item in candidates if item.geometry_score >= cutoff]
            semantic_shortlist = [
                item for item in shortlisted if has_semantic_evidence(item)
            ]
            if semantic_shortlist and max(
                item.geometry_score for item in semantic_shortlist
            ) >= 0.70:
                shortlisted = semantic_shortlist

        # A concrete note/leader pair denotes one target region.  Keep the
        # strongest spatially associated candidate per arrow instead of also
        # OCR'ing every nearby hole, rail, and carrier edge.
        leader_groups: dict[int, list[CandidateRegion]] = {}
        without_leader: list[CandidateRegion] = []
        for item in shortlisted:
            anchor_index = int(item.debug.get("leader_anchor_index", -1))
            if (
                anchor_index >= 0
                and float(item.debug.get("leader_proximity", 0.0)) >= 0.12
            ):
                leader_groups.setdefault(anchor_index, []).append(item)
            else:
                without_leader.append(item)
        if leader_groups:
            leader_winners = [
                max(
                    values,
                    key=lambda item: (
                        float(item.debug.get("leader_proximity", 0.0)),
                        item.geometry_score,
                    ),
                )
                for values in leader_groups.values()
            ]
            shortlisted = sorted(
                [*without_leader, *leader_winners],
                key=lambda item: item.geometry_score,
                reverse=True,
            )
        warning = None
        if len(shortlisted) < len(candidates):
            warning = (
                f"几何预筛从 {len(candidates)} 个候选中保留 "
                f"{len(shortlisted)} 个高证据区域"
            )
        return shortlisted, warning

    def inspect(
        self, input_path: Path | str, *, timeout_seconds: int = 300
    ) -> dict[str, object]:
        """Return parser/drawing metadata without detection or writes."""

        path = Path(input_path).expanduser().resolve()
        snapshot = self.cad_io.read(path, timeout_seconds=timeout_seconds)
        return {
            "path": str(path),
            "provider": snapshot.provider,
            "layers": snapshot.layers,
            "primitive_count": len(snapshot.primitives),
            "primitive_types": dict(Counter(item.entity_type for item in snapshot.primitives)),
            "native_text_count": len(snapshot.existing_texts),
            "drawing_bbox": (
                snapshot.drawing_bbox.to_list() if snapshot.drawing_bbox is not None else None
            ),
            "warnings": snapshot.warnings,
        }

    def process(
        self,
        input_path: Path | str,
        output_dir: Path | str | None = None,
        options: JobOptions | None = None,
    ) -> ProcessingResult:
        """Process one DXF/DWG and return a structured, never-silent outcome."""

        started = time.perf_counter()
        job = options or JobOptions()
        deadline = started + float(job.timeout_seconds)
        source = Path(input_path).expanduser().resolve()
        destination_dir = (
            Path(output_dir).expanduser().resolve() if output_dir else self.config.output_dir
        )
        destination_dir.mkdir(parents=True, exist_ok=True)
        output_path = _available_output_path(destination_dir, source)
        warnings: list[str] = []
        errors: list[str] = []
        records: list[RecognitionRecord] = []
        debug_dir: Path | None = None
        provider = "unavailable"

        try:
            if not source.is_file():
                raise FileNotFoundError(f"输入文件不存在：{source}")
            if source.suffix.casefold() not in {".dxf", ".dwg"}:
                raise ValueError("仅支持 .dxf 与 .dwg 文件")

            self._progress("读取并解析 CAD 文件", 0.05)
            snapshot = self.cad_io.read(source, timeout_seconds=job.timeout_seconds)
            provider = snapshot.provider
            warnings.extend(snapshot.warnings)

            self._progress("检测图形化文字候选区域", 0.22)
            candidates = self.detector.detect(
                snapshot,
                include_layers=job.include_layers,
                exclude_layers=job.exclude_layers,
                max_candidates=job.max_candidates,
            )
            if not candidates:
                warnings.append("未检测到满足几何规则的图形化文字候选区域")
            else:
                # The detector intentionally has high recall.  Reserve neural
                # recognition for the production evidence band so title-block
                # cells do not dominate runtime.
                candidates, shortlist_warning = self.shortlist_candidates(
                    candidates, job.include_layers, snapshot.drawing_bbox
                )
                if shortlist_warning:
                    warnings.append(shortlist_warning)

            self._progress("加载本地 OCR 模型", 0.30)
            ocr = self._resolve_ocr(job, warnings)
            if job.keep_debug_artifacts and candidates:
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                debug_dir = destination_dir / f"{source.stem}_debug_{stamp}_{uuid.uuid4().hex[:8]}"
                debug_dir.mkdir(parents=True, exist_ok=False)
            total = max(1, len(candidates))
            for index, candidate in enumerate(candidates):
                if time.perf_counter() >= deadline:
                    raise TimeoutError(
                        f"单图处理超过 {job.timeout_seconds} 秒，已在下一个候选前安全停止"
                    )
                raster = self.rasterizer.render(snapshot, candidate)
                if debug_dir is not None:
                    raster_path = debug_dir / f"{candidate.candidate_id}.png"
                    temporary_raster = debug_dir / f".{candidate.candidate_id}.tmp.png"
                    try:
                        Image.fromarray(raster.image).save(temporary_raster, format="PNG")
                        os.replace(temporary_raster, raster_path)
                        candidate.raster_path = raster_path
                    except OSError as exc:
                        temporary_raster.unlink(missing_ok=True)
                        warnings.append(
                            f"无法保存候选 {candidate.candidate_id} 的调试栅格：{exc}"
                        )
                recognized, ocr = self._recognize_with_runtime_fallback(
                    ocr,
                    raster.image,
                    job,
                    warnings,
                )
                self._ocr_engine = ocr
                text = recognized.text.strip()

                # Geometry confidence controls whether a region is a plausible
                # drawing object; OCR confidence controls what it says.  Keep
                # them separate in metadata, while a conservative blend drives
                # automatic conversion and manual-review marking.
                semantic_confidence = recognized.confidence if text else 0.0
                combined = 0.82 * semantic_confidence + 0.18 * candidate.geometry_score
                if not text:
                    text = "[待人工识别]"
                if semantic_confidence < 0.10 and candidate.geometry_score < 0.62:
                    # Low evidence on both axes is more likely a part contour
                    # than text.  It remains available in debug artifacts but
                    # is not written into the drawing as invented content.
                    continue

                # The rasterizer preserves WCS orientation, and the OCR
                # adapters test the engineering-text quadrants.  Prefer the
                # winning OCR direction over the detector's principal-axis estimate:
                # a glyph such as ``R`` has an asymmetric outline whose PCA
                # angle is not its intended CAD baseline angle.
                ocr_rotation = recognized.details.get("rotation_ccw_degrees")
                if isinstance(ocr_rotation, (int, float)):
                    output_rotation = float(ocr_rotation) % 360.0
                else:
                    output_rotation = candidate.rotation_degrees
                text_height = self._estimate_text_height(
                    candidate.bbox,
                    output_rotation,
                    text,
                )

                record = RecognitionRecord(
                    record_id=f"text-{len(records) + 1:05d}",
                    text=text,
                    bbox=candidate.bbox,
                    confidence=max(0.0, min(1.0, combined)),
                    source_type="+".join(candidate.source_types),
                    layers=candidate.layers,
                    rotation_degrees=output_rotation,
                    text_height=text_height,
                    needs_review=combined < job.confidence_threshold,
                    primitive_ids=candidate.primitive_ids,
                    metadata={
                        "candidate_id": candidate.candidate_id,
                        "geometry_score": candidate.geometry_score,
                        "ocr_confidence": semantic_confidence,
                        "ocr_engine": recognized.engine,
                        "ocr_details": recognized.details,
                        "detector_debug": candidate.debug,
                        "raster_path": (
                            str(candidate.raster_path) if candidate.raster_path else None
                        ),
                    },
                )
                records.append(record)
                self._progress(
                    f"本地识别 {index + 1}/{len(candidates)}",
                    0.30 + 0.43 * ((index + 1) / total),
                )

            self._progress("写入标准 CAD 文本与复核标记", 0.78)
            if job.original_action != "preserve":
                primitive_by_id = {item.entity_id: item for item in snapshot.primitives}
                selected_ids = {
                    primitive_id
                    for record in records
                    for primitive_id in record.primitive_ids
                }
                skipped = sum(
                    1
                    for primitive_id in selected_ids
                    if primitive_id not in primitive_by_id
                    or primitive_by_id[primitive_id].source_handle != primitive_id
                )
                if skipped:
                    warnings.append(
                        f"{skipped} 个块内展开图元无法安全{('隐藏' if job.original_action == 'hide' else '删除')}，"
                        "已在输出副本中保留；仅处理可精确映射的模型空间图元"
                    )
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                raise TimeoutError(f"单图处理超过 {job.timeout_seconds} 秒，未开始写图")
            write_options = replace(job, timeout_seconds=max(1, int(remaining)))
            self.cad_io.write(source, output_path, records, write_options)

            result = ProcessingResult(
                input_path=source,
                output_path=output_path,
                provider=provider,
                records=records,
                elapsed_seconds=time.perf_counter() - started,
                debug_dir=debug_dir,
                warnings=warnings,
                errors=errors,
            )
            # Report formats are selected by the caller (CLI/GUI/API).  Keeping
            # the core pipeline format-neutral prevents an operator requesting
            # JSON-only output from receiving unwanted CSV/TXT side files.
            self._progress("整理结构化识别结果", 0.91)
            self._progress("处理完成", 1.0)
            return result
        except Exception as exc:
            errors.append(str(exc))
            LOGGER.exception("CAD recognition job failed: %s", source)
            return ProcessingResult(
                input_path=source,
                output_path=None,
                provider=provider,
                records=records,
                elapsed_seconds=time.perf_counter() - started,
                debug_dir=debug_dir,
                warnings=warnings,
                errors=errors,
            )
