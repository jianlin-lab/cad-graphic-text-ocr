"""Offline OCR adapters for normalized graphical-text candidates."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import cv2
import numpy as np

_ENGINEERING_ALLOWLIST = (
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    "+-×÷=<>%ØΦφ∅°±.()/[]_:#"
)


@dataclass(frozen=True)
class OCRResult:
    text: str
    confidence: float
    engine: str
    details: dict[str, object]


class OCREngine(Protocol):
    def recognize(self, image: np.ndarray) -> OCRResult: ...


class OCRUnavailableError(RuntimeError):
    """Raised when local model files are absent and downloads are disabled."""


def _clean_text(value: str) -> str:
    # OCR engines sometimes inject control/newline characters into a single
    # tight candidate.  Preserve engineering punctuation but normalize spaces.
    value = value.replace("\x00", " ").strip()
    value = re.sub(r"[\t\r\n ]+", " ", value)
    return value


class PaddleRecognitionEngine:
    """Offline PP-OCR recognition-only adapter for pre-cropped CAD regions.

    Candidate detection already supplies a tight text box, so the much larger
    Paddle detection model is unnecessary.  Loading only the recognition model
    is both faster and, on exploded Chinese/Latin outlines, substantially more
    reliable than treating the whole crop as one EasyOCR token.
    """

    _cache: dict[str, object] = {}
    _lock = threading.Lock()

    def __init__(self, model_dir: Path) -> None:
        self.model_dir = model_dir
        self._model = None

    def _runtime_model_dir(self) -> Path:
        """Return an ASCII-only mirror for Paddle's Windows C++ runtime.

        Paddle Inference can fail to open JSON/model files below a Unicode
        Windows path.  The source delivery may legitimately live in a Chinese
        directory, so model assets are copied once into the local temp cache.
        Each file is replaced atomically and validated by size before reuse.
        """

        try:
            str(self.model_dir.resolve()).encode("ascii")
            return self.model_dir.resolve()
        except UnicodeEncodeError:
            pass
        stage_root = Path(
            os.environ.get("CAD_TEXT_PADDLE_STAGE_DIR", tempfile.gettempdir())
        ).expanduser()
        try:
            str(stage_root.resolve()).encode("ascii")
        except UnicodeEncodeError as exc:
            raise OCRUnavailableError(
                "PaddleOCR 在 Windows 上需要 ASCII 模型缓存路径；请设置 "
                "CAD_TEXT_PADDLE_STAGE_DIR。"
            ) from exc
        parameter_file = self.model_dir / "inference.pdiparams"
        target = (
            stage_root
            / "cad_text_agent_models"
            / f"PP-OCRv6_medium_rec-{parameter_file.stat().st_size}"
        )
        for source in self.model_dir.rglob("*"):
            relative = source.relative_to(self.model_dir)
            destination = target / relative
            if source.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.is_file() and destination.stat().st_size == source.stat().st_size:
                continue
            temporary = destination.with_name(
                f".{destination.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            try:
                shutil.copy2(source, temporary)
                os.replace(temporary, destination)
            finally:
                temporary.unlink(missing_ok=True)
        return target

    def _load_model(self):
        if self._model is not None:
            return self._model
        required = (
            self.model_dir / "inference.json",
            self.model_dir / "inference.pdiparams",
        )
        if not all(path.is_file() for path in required):
            raise OCRUnavailableError(
                "本地 PaddleOCR 识别模型不完整；需要 inference.json 与 "
                "inference.pdiparams。"
            )
        runtime_model_dir = self._runtime_model_dir()
        key = str(runtime_model_dir.resolve())
        with self._lock:
            if key in self._cache:
                self._model = self._cache[key]
                return self._model
            # Explicit local paths plus this flag prevent PaddleX from probing
            # model hosts.  No drawing pixels or metadata leave the machine.
            os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")
            try:
                import paddlex
            except Exception as exc:  # pragma: no cover - optional dependency
                raise OCRUnavailableError(
                    "未安装 PaddleOCR/PaddleX；请执行 pip install -e .[ocr]"
                ) from exc
            try:
                try:
                    model = paddlex.create_model(
                        "PP-OCRv6_medium_rec",
                        model_dir=key,
                        enable_mkldnn=False,
                    )
                except TypeError:
                    # Some compatible PaddleX releases do not expose the
                    # runtime switch.  The local model path and network-disable
                    # flag remain mandatory in either case.
                    model = paddlex.create_model(
                        "PP-OCRv6_medium_rec",
                        model_dir=key,
                    )
            except Exception as exc:  # pragma: no cover - runtime dependent
                raise OCRUnavailableError(
                    "本地 PaddleOCR 模型无法初始化；将尝试 EasyOCR 后备。"
                ) from exc
            self._cache[key] = model
            self._model = model
            return model

    @staticmethod
    def _payload(result: object) -> tuple[str, float]:
        value = getattr(result, "json", result)
        if callable(value):
            value = value()
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                return "", 0.0
        if not isinstance(value, dict):
            return "", 0.0
        body = value.get("res", value)
        if not isinstance(body, dict):
            return "", 0.0
        text = _clean_text(str(body.get("rec_text", "")))
        try:
            confidence = float(body.get("rec_score", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        return text, max(0.0, min(1.0, confidence))

    @staticmethod
    def _tight_crop(image: np.ndarray) -> np.ndarray:
        ink = image < 220
        rows, columns = np.where(ink)
        if not len(rows):
            return image
        # The rasterizer already adds a generous exterior margin.  Paddle's
        # recognizer is sensitive to reintroducing too much of it on very long
        # mixed-language lines, so retain only a small anti-aliasing guard.
        padding = 4
        return image[
            max(0, int(rows.min()) - padding) : min(
                image.shape[0], int(rows.max()) + padding + 1
            ),
            max(0, int(columns.min()) - padding) : min(
                image.shape[1], int(columns.max()) + padding + 1
            ),
        ]

    @classmethod
    def _token_crops(cls, image: np.ndarray) -> list[np.ndarray]:
        """Split only on whitespace much wider than an ordinary glyph gap."""

        ink = image < 220
        rows, _columns = np.where(ink)
        if not len(rows):
            return []
        active = np.any(ink, axis=0)
        runs: list[list[int]] = []
        start: int | None = None
        for index, present in enumerate(active):
            if bool(present) and start is None:
                start = index
            if start is not None and (not bool(present) or index == len(active) - 1):
                runs.append([start, index if not bool(present) else index + 1])
                start = None
        ink_height = int(rows.max() - rows.min() + 1)
        merge_gap = max(4, int(round(ink_height * 0.45)))
        merged: list[list[int]] = []
        for run in runs:
            if merged and run[0] - merged[-1][1] <= merge_gap:
                merged[-1][1] = run[1]
            else:
                merged.append(run.copy())
        if not 2 <= len(merged) <= 12:
            return []
        padding = max(4, int(round(ink_height * 0.15)))
        y0 = max(0, int(rows.min()) - padding)
        y1 = min(image.shape[0], int(rows.max()) + padding + 1)
        return [
            image[
                y0:y1,
                max(0, left - padding) : min(image.shape[1], right + padding),
            ]
            for left, right in merged
        ]

    @classmethod
    def _predict_crop(cls, model: object, image: np.ndarray) -> tuple[str, float]:
        bgr = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
        try:
            results = list(model.predict(bgr))  # type: ignore[attr-defined]
        except Exception as exc:  # pragma: no cover - runtime dependent
            raise OCRUnavailableError("PaddleOCR 本地推理失败。") from exc
        values = [cls._payload(result) for result in results]
        return max(values, key=lambda value: value[1], default=("", 0.0))

    def recognize(self, image: np.ndarray) -> OCRResult:
        model = self._load_model()
        gray = image if image.ndim == 2 else cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        gray = cv2.normalize(gray, None, 0, 255, cv2.NORM_MINMAX)
        if float(np.mean(gray)) < 127.0:
            gray = 255 - gray
        gray = self._tight_crop(gray)
        height, width = gray.shape[:2]
        if height > width * 1.25:
            rotations = (90, 270)
        elif width > height * 1.25:
            rotations = (0, 180)
        else:
            rotations = (0, 90, 180, 270)

        best = OCRResult("", 0.0, "paddleocr", {"rotation_ccw_degrees": 0})
        best_rotated: np.ndarray | None = None
        for rotation in rotations:
            rotated = np.rot90(gray, rotation // 90).copy()
            text, confidence = self._predict_crop(model, rotated)
            if text and confidence > best.confidence:
                best_rotated = rotated
                best = OCRResult(
                    text,
                    confidence,
                    "paddleocr",
                    {
                        "rotation_ccw_degrees": rotation,
                        "model": "PP-OCRv6_medium_rec",
                        "recognition_only": True,
                        "token_count": 1,
                    },
                )

        if best_rotated is not None:
            crops = self._token_crops(best_rotated)
            token_values = [self._predict_crop(model, crop) for crop in crops]
            if token_values and all(text for text, _confidence in token_values):
                weights = [max(1, len(text.replace(" ", ""))) for text, _ in token_values]
                combined_confidence = sum(
                    confidence * weight
                    for (_text, confidence), weight in zip(token_values, weights)
                ) / sum(weights)
                combined_text = _clean_text(" ".join(text for text, _ in token_values))
                # Large whitespace is deterministic CAD layout evidence.  A
                # tokenized pass may have slightly lower neural confidence
                # while avoiding cross-token hallucinations (for example
                # reading a standalone ``N`` as ``IN``), so allow a small
                # confidence margin in its favour.
                if combined_confidence >= best.confidence - 0.08:
                    details = dict(best.details)
                    details.update(
                        token_count=len(token_values),
                        token_confidences=[
                            round(confidence, 6) for _text, confidence in token_values
                        ],
                    )
                    best = OCRResult(
                        combined_text,
                        combined_confidence,
                        "paddleocr",
                        details,
                    )
        return best


class EasyOCREngine:
    """EasyOCR adapter configured for strictly local inference.

    ``download_enabled=False`` is intentional: drawing processing must not
    transmit data or surprise the operator with network access.  Model files
    are installed explicitly during deployment and validated at startup.
    """

    _cache: dict[tuple[tuple[str, ...], str, bool], object] = {}
    _lock = threading.Lock()

    def __init__(
        self,
        languages: list[str] | None = None,
        model_dir: Path | None = None,
        gpu: bool = False,
    ) -> None:
        self.languages = languages or ["ch_sim", "en"]
        self.model_dir = model_dir
        self.gpu = gpu
        self._reader = None

    def _load_reader(self):
        if self._reader is not None:
            return self._reader
        key = (tuple(self.languages), str(self.model_dir or ""), self.gpu)
        with self._lock:
            if key in self._cache:
                self._reader = self._cache[key]
                return self._reader
            try:
                import easyocr
            except Exception as exc:  # pragma: no cover - optional dependency
                raise OCRUnavailableError(
                    "未安装 EasyOCR；请执行 pip install -e .[ocr]"
                ) from exc

            kwargs: dict[str, object] = {
                "lang_list": self.languages,
                "gpu": self.gpu,
                "download_enabled": False,
                "verbose": False,
            }
            if self.model_dir is not None:
                self.model_dir.mkdir(parents=True, exist_ok=True)
                kwargs["model_storage_directory"] = str(self.model_dir)
            try:
                reader = easyocr.Reader(**kwargs)
            except Exception as exc:  # pragma: no cover - model/environment dependent
                raise OCRUnavailableError(
                    "本地 OCR 模型不可用。请按用户指南安装 ch_sim 与 en 模型；程序不会自动联网下载。"
                ) from exc
            self._cache[key] = reader
            self._reader = reader
            return reader

    def recognize(self, image: np.ndarray) -> OCRResult:
        reader = self._load_reader()
        variants = self._variants(image)
        best = OCRResult("", 0.0, "easyocr", {"variant": -1})

        def evaluate(
            rotated: np.ndarray,
            *,
            variant_index: int,
            quadrant_rotation: int,
            pre_rotation: int,
            current: OCRResult,
        ) -> OCRResult:
            best_local = current
            total_rotation = (pre_rotation + quadrant_rotation) % 360
            for allowlist_name, allowlist in (
                ("multilingual", None),
                ("engineering-ascii", _ENGINEERING_ALLOWLIST),
            ):
                try:
                    height, width = rotated.shape[:2]
                    # Candidate detection has already produced a tight WCS
                    # box. Calling the recognizer directly avoids running
                    # CRAFT again.
                    rows = reader.recognize(
                        rotated,
                        horizontal_list=[[0, width, 0, height]],
                        free_list=[],
                        detail=1,
                        paragraph=False,
                        decoder="greedy",
                        batch_size=1,
                        workers=0,
                        allowlist=allowlist,
                        rotation_info=None,
                        contrast_ths=0.05,
                        adjust_contrast=0.7,
                        filter_ths=0.001,
                    )
                except TypeError:
                    # Older EasyOCR versions expose fewer tuning parameters.
                    rows = reader.readtext(
                        rotated, detail=1, paragraph=False, allowlist=allowlist
                    )
                if not rows:
                    continue
                ordered = sorted(
                    rows,
                    key=lambda row: (
                        min(point[1] for point in row[0]),
                        min(point[0] for point in row[0]),
                    ),
                )
                text = _clean_text(" ".join(str(row[1]) for row in ordered))
                if not text:
                    continue
                weights = [max(1, len(str(row[1]).strip())) for row in ordered]
                confidence = sum(
                    float(row[2]) * weight for row, weight in zip(ordered, weights)
                ) / sum(weights)
                if confidence > best_local.confidence:
                    best_local = OCRResult(
                        text,
                        max(0.0, min(1.0, confidence)),
                        "easyocr",
                        {
                            "variant": variant_index,
                            "rotation_ccw_degrees": total_rotation,
                            "pre_rotation_ccw_degrees": pre_rotation,
                            "allowlist": allowlist_name,
                            "segments": len(rows),
                        },
                    )
            return best_local

        for index, variant in enumerate(variants):
            for rotation in (0, 90, 180, 270):
                rotated = np.rot90(variant, rotation // 90).copy()
                best = evaluate(
                    rotated,
                    variant_index=index,
                    quadrant_rotation=rotation,
                    pre_rotation=0,
                    current=best,
                )

        # Standard engineering drawings overwhelmingly use quadrant text.  If
        # that pass is uncertain, try five intermediate deskew angles on the
        # strongest outline-filled raster only.  This covers arbitrary 15°
        # increments without multiplying the normal high-confidence runtime.
        if best.confidence < 0.78 and variants:
            for pre_rotation in (15, 30, 45, 60, 75):
                deskewed = self._rotate_bound(variants[0], pre_rotation)
                for quadrant_rotation in (0, 90, 180, 270):
                    rotated = np.rot90(deskewed, quadrant_rotation // 90).copy()
                    best = evaluate(
                        rotated,
                        variant_index=0,
                        quadrant_rotation=quadrant_rotation,
                        pre_rotation=pre_rotation,
                        current=best,
                    )
        return best

    @staticmethod
    def _rotate_bound(image: np.ndarray, degrees_ccw: float) -> np.ndarray:
        """Rotate a raster counter-clockwise while retaining all four corners."""

        height, width = image.shape[:2]
        center = (width / 2.0, height / 2.0)
        matrix = cv2.getRotationMatrix2D(center, degrees_ccw, 1.0)
        cosine = abs(matrix[0, 0])
        sine = abs(matrix[0, 1])
        output_width = max(1, int(round(height * sine + width * cosine)))
        output_height = max(1, int(round(height * cosine + width * sine)))
        matrix[0, 2] += output_width / 2.0 - center[0]
        matrix[1, 2] += output_height / 2.0 - center[1]
        return cv2.warpAffine(
            image,
            matrix,
            (output_width, output_height),
            flags=cv2.INTER_CUBIC,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=255,
        )

    @staticmethod
    def _variants(image: np.ndarray) -> list[np.ndarray]:
        gray = image if image.ndim == 2 else cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        gray = cv2.normalize(gray, None, 0, 255, cv2.NORM_MINMAX)
        if float(np.mean(gray)) < 127.0:
            gray = 255 - gray
        _, otsu = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        solid = EasyOCREngine._solidify_outline(otsu)
        adaptive = cv2.adaptiveThreshold(
            gray,
            255,
            cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            cv2.THRESH_BINARY,
            31,
            7,
        )
        variants: list[np.ndarray] = []
        for value in (solid, gray, adaptive):
            if not any(np.array_equal(value, current) for current in variants):
                variants.append(value)
        return variants

    @staticmethod
    def _solidify_outline(image: np.ndarray) -> np.ndarray:
        """Turn exploded font outlines into the filled glyph OCR expects.

        A CAD text outline is commonly represented by an outer closed contour
        and one or more inner contours.  Thin raster lines create two contour
        boundaries per mathematical outline.  Filling every root contour and
        then clearing depth 3, 7, ... restores the even-odd glyph silhouette
        (for example the bowl hole in ``R``) while leaving open line art alone.
        """

        ink = 255 - image
        contours, hierarchy = cv2.findContours(
            ink, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE
        )
        if hierarchy is None or not contours:
            return image
        depths: list[int] = []
        for index in range(len(contours)):
            depth = 0
            parent = int(hierarchy[0][index][3])
            while parent != -1:
                depth += 1
                parent = int(hierarchy[0][parent][3])
            depths.append(depth)
        # Without at least four nested raster boundaries there is no evidence
        # of an exploded outline pair; filling could turn a mechanical loop
        # into a false glyph.
        if max(depths, default=0) < 3:
            return image
        output = np.full_like(image, 255)
        for index, depth in enumerate(depths):
            if depth == 0:
                cv2.drawContours(output, contours, index, 0, cv2.FILLED)
            elif depth % 4 == 3:
                cv2.drawContours(output, contours, index, 255, cv2.FILLED)
        return output


class ReviewOnlyOCREngine:
    """Safe fallback that creates review records instead of inventing text."""

    def recognize(self, image: np.ndarray) -> OCRResult:
        del image
        return OCRResult("[待人工识别]", 0.0, "review-only", {"reason": "OCR unavailable"})
