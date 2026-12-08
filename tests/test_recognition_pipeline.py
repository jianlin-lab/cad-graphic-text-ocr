from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from cad_text_agent.config import AppConfig
from cad_text_agent.models import (
    BoundingBox,
    CandidateRegion,
    DrawingSnapshot,
    GeometryPrimitive,
    JobOptions,
)
from cad_text_agent.ocr import (
    EasyOCREngine,
    OCRResult,
    OCRUnavailableError,
    PaddleRecognitionEngine,
)
from cad_text_agent.pipeline import AgentPipeline


class FakeCadIO:
    def __init__(self, snapshot: DrawingSnapshot) -> None:
        self.snapshot = snapshot
        self.written_records = []

    def read(self, path: Path, *, timeout_seconds: int = 300) -> DrawingSnapshot:
        del path, timeout_seconds
        return self.snapshot

    def write(self, source, output, records, options):
        del source, options
        self.written_records = list(records)
        return output


class FakeDetector:
    def __init__(self, candidates: list[CandidateRegion]) -> None:
        self.candidates = candidates

    def detect(self, snapshot, **kwargs):
        del snapshot, kwargs
        return list(self.candidates)


class FakeRasterizer:
    def render(self, snapshot, candidate):
        del snapshot
        return SimpleNamespace(candidate=candidate, image=np.full((32, 32), 255, np.uint8))


class FakeOCR:
    def recognize(self, image: np.ndarray) -> OCRResult:
        del image
        return OCRResult(
            "R",
            0.95,
            "fake",
            {"rotation_ccw_degrees": 90, "variant": 0},
        )


class FailingOCR:
    def recognize(self, image: np.ndarray) -> OCRResult:
        del image
        raise OCRUnavailableError("inference stopped")


class _FakePaddleResult:
    def __init__(self, text: str, confidence: float) -> None:
        self.json = {"res": {"rec_text": text, "rec_score": confidence}}


class _FakePaddleModel:
    def __init__(self) -> None:
        self.calls = 0

    def predict(self, image):
        del image
        self.calls += 1
        if self.calls == 1:
            return [_FakePaddleResult("倒置", 0.2)]
        return [_FakePaddleResult("APEX-M 端子裁切", 0.95)]


def _candidate(index: int, score: float, *, semantic: bool) -> CandidateRegion:
    box = BoundingBox(index * 2.0, 0.0, index * 2.0 + 1.0, 1.0)
    return CandidateRegion(
        candidate_id=f"candidate-{index:05d}",
        bbox=box,
        primitive_ids=[f"P{index}"],
        source_types=["LINE"],
        layers=["text" if semantic else "0"],
        geometry_score=score,
        debug={"text_layer": int(semantic)},
    )


def test_paddle_recognition_prefers_the_confident_quadrant(tmp_path: Path) -> None:
    engine = PaddleRecognitionEngine(tmp_path / "unused")
    fake_model = _FakePaddleModel()
    engine._model = fake_model
    image = np.full((180, 40), 255, np.uint8)
    cv2.line(image, (10, 10), (30, 170), 0, 3)

    result = engine.recognize(image)

    assert fake_model.calls == 2
    assert result.text == "APEX-M 端子裁切"
    assert result.confidence == 0.95
    assert result.details["rotation_ccw_degrees"] == 270


def test_text_height_uses_dimension_perpendicular_to_quadrant_baseline() -> None:
    box = BoundingBox(10.0, 20.0, 14.0, 46.0)

    assert AgentPipeline._estimate_text_height(box, 0.0, "ABC") == pytest.approx(
        26.0
    )
    assert AgentPipeline._estimate_text_height(box, 90.0, "ABC") == pytest.approx(
        4.0
    )
    assert AgentPipeline._estimate_text_height(box, 270.0, "ABC") == pytest.approx(
        4.0
    )


def test_pipeline_prefers_explicit_text_layer_and_uses_ocr_rotation(tmp_path: Path) -> None:
    source = tmp_path / "drawing.dxf"
    source.write_text("placeholder", encoding="ascii")
    candidates = [*(_candidate(index, 0.773, semantic=True) for index in range(1, 7))]
    candidates.extend(_candidate(index, 0.728, semantic=False) for index in range(7, 9))
    primitives = [
        GeometryPrimitive(
            entity_id=item.primitive_ids[0],
            entity_type="LINE",
            layer=item.layers[0],
            bbox=item.bbox,
            points=[(item.bbox.min_x, 0.0), (item.bbox.max_x, 1.0)],
            source_handle=item.primitive_ids[0],
        )
        for item in candidates
    ]
    snapshot = DrawingSnapshot(source, "fake", primitives, drawing_bbox=BoundingBox(0, 0, 20, 5))
    cad_io = FakeCadIO(snapshot)
    pipeline = AgentPipeline(
        config=AppConfig(
            data_dir=tmp_path / "data",
            output_dir=tmp_path / "out",
            log_dir=tmp_path / "logs",
            model_dir=tmp_path / "models",
        ),
        cad_io=cad_io,
        detector=FakeDetector(candidates),  # type: ignore[arg-type]
        ocr_engine=FakeOCR(),  # type: ignore[arg-type]
    )
    pipeline.rasterizer = FakeRasterizer()  # type: ignore[assignment]

    result = pipeline.process(
        source,
        tmp_path / "result",
        JobOptions(keep_debug_artifacts=True),
    )

    assert result.success
    assert len(result.records) == 6
    assert all(record.rotation_degrees == 90.0 for record in result.records)
    assert len(cad_io.written_records) == 6
    assert any("8 个候选中保留 6 个" in warning for warning in result.warnings)
    assert result.debug_dir is not None
    assert len(list(result.debug_dir.glob("*.png"))) == 6
    assert all(record.metadata["raster_path"] for record in result.records)


def test_pipeline_turns_runtime_ocr_failure_into_review_record(tmp_path: Path) -> None:
    source = tmp_path / "drawing.dxf"
    source.write_text("placeholder", encoding="ascii")
    candidate = _candidate(1, 0.8, semantic=True)
    snapshot = DrawingSnapshot(source, "fake", [], drawing_bbox=candidate.bbox)
    cad_io = FakeCadIO(snapshot)
    pipeline = AgentPipeline(
        config=AppConfig(
            data_dir=tmp_path / "data",
            output_dir=tmp_path / "out",
            log_dir=tmp_path / "logs",
            model_dir=tmp_path / "models",
        ),
        cad_io=cad_io,
        detector=FakeDetector([candidate]),  # type: ignore[arg-type]
        ocr_engine=FailingOCR(),  # type: ignore[arg-type]
    )
    pipeline.rasterizer = FakeRasterizer()  # type: ignore[assignment]

    result = pipeline.process(source, tmp_path / "result")

    assert result.success
    assert result.records[0].text == "[待人工识别]"
    assert result.records[0].needs_review
    assert any("切换到人工复核" in warning for warning in result.warnings)


def test_outline_solidification_restores_filled_glyph_with_hole() -> None:
    image = np.full((100, 100), 255, np.uint8)
    cv2.rectangle(image, (10, 10), (90, 90), 0, 2)
    cv2.rectangle(image, (35, 35), (65, 65), 0, 2)

    solid = EasyOCREngine._solidify_outline(image)

    assert solid[20, 20] == 0
    assert solid[50, 50] == 255
    assert solid[5, 5] == 255


def test_easyocr_falls_back_to_intermediate_rotation_when_quadrants_fail() -> None:
    class ShapeAwareReader:
        def recognize(self, image, **kwargs):
            del kwargs
            height, width = image.shape[:2]
            if (height, width) in {(60, 100), (100, 60)}:
                return []
            return [([[0, 0], [width, 0], [width, height], [0, height]], "A", 0.91)]

    engine = EasyOCREngine()
    engine._reader = ShapeAwareReader()
    image = np.full((60, 100), 255, np.uint8)
    cv2.line(image, (15, 45), (85, 15), 0, 3)

    result = engine.recognize(image)

    assert result.text == "A"
    assert result.confidence == 0.91
    assert result.details["pre_rotation_ccw_degrees"] == 15
    assert result.details["rotation_ccw_degrees"] == 15
