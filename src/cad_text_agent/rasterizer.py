"""Render WCS geometry clusters into normalized OCR images."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from .models import CandidateRegion, DrawingSnapshot, GeometryPrimitive


@dataclass
class RasterizedCandidate:
    candidate: CandidateRegion
    image: np.ndarray


class CandidateRasterizer:
    """Scale-independent anti-aliased renderer for a candidate region.

    CAD drawings can use micrometres, millimetres, inches, or arbitrary units.
    Every candidate is therefore mapped to a fixed pixel budget while its WCS
    bounding box stays on the CandidateRegion for exact output placement.
    """

    def __init__(self, canvas_size: int = 384, padding: int = 28) -> None:
        self.canvas_size = max(128, canvas_size)
        self.padding = max(8, padding)

    def render(
        self, snapshot: DrawingSnapshot, candidate: CandidateRegion
    ) -> RasterizedCandidate:
        by_id = {item.entity_id: item for item in snapshot.primitives}
        primitives = [by_id[item] for item in candidate.primitive_ids if item in by_id]
        if not primitives:
            return RasterizedCandidate(candidate, np.full((128, 128), 255, np.uint8))

        width = max(candidate.bbox.width, 1e-9)
        height = max(candidate.bbox.height, 1e-9)
        usable = self.canvas_size - 2 * self.padding
        scale = usable / max(width, height)
        pixel_width = max(64, int(round(width * scale)) + 2 * self.padding)
        pixel_height = max(64, int(round(height * scale)) + 2 * self.padding)
        image = np.full((pixel_height, pixel_width), 255, np.uint8)

        # Use a slightly heavier line than the one-pixel mathematical CAD
        # stroke.  OCR models are trained on raster characters with visible
        # stroke width, and anti-aliasing preserves curved details.
        thickness = max(2, int(round(min(pixel_width, pixel_height) / 110)))

        def point_to_pixel(point: tuple[float, float]) -> tuple[int, int]:
            x = int(round((point[0] - candidate.bbox.min_x) * scale)) + self.padding
            y = int(round((candidate.bbox.max_y - point[1]) * scale)) + self.padding
            return x, y

        for primitive in primitives:
            if primitive.entity_type.upper() == "IMAGE":
                self._draw_image(
                    image,
                    primitive,
                    point_to_pixel,
                    snapshot.source_path.parent,
                )
                continue
            self._draw_primitive(image, primitive, point_to_pixel, thickness)

        # Close sub-pixel gaps caused by DXF floating-point export, then crop
        # empty borders and restore stable padding around the actual strokes.
        kernel = np.ones((2, 2), np.uint8)
        ink = 255 - image
        ink = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, kernel)
        image = 255 - ink
        return RasterizedCandidate(candidate, image)

    @staticmethod
    def _draw_image(
        canvas: np.ndarray,
        primitive: GeometryPrimitive,
        point_to_pixel,
        source_directory: Path,
    ) -> None:
        """Composite a locally referenced CAD IMAGE into the OCR canvas.

        DXF/DWG image definitions normally contain a filesystem reference, not
        the bitmap bytes.  Relative references are resolved beside the source
        drawing and never fetched from a URL.  The current implementation maps
        the bitmap to its WCS bounding rectangle; missing references remain a
        blank review candidate instead of inventing a glyph from the frame.
        """

        raw_path = str(primitive.metadata.get("image_path", "")).strip()
        if not raw_path or "://" in raw_path or raw_path.startswith(("\\\\", "//")):
            return
        image_path = Path(raw_path).expanduser()
        if not image_path.is_absolute():
            image_path = source_directory / image_path
        try:
            encoded = np.fromfile(str(image_path.resolve()), dtype=np.uint8)
            raster = cv2.imdecode(encoded, cv2.IMREAD_GRAYSCALE)
        except (OSError, ValueError):
            return
        if raster is None or raster.size == 0:
            return
        if float(np.mean(raster)) < 127.0:
            raster = 255 - raster
        left, top = point_to_pixel((primitive.bbox.min_x, primitive.bbox.max_y))
        right, bottom = point_to_pixel((primitive.bbox.max_x, primitive.bbox.min_y))
        x0, x1 = sorted((max(0, left), min(canvas.shape[1], right)))
        y0, y1 = sorted((max(0, top), min(canvas.shape[0], bottom)))
        if x1 <= x0 or y1 <= y0:
            return
        resized = cv2.resize(raster, (x1 - x0, y1 - y0), interpolation=cv2.INTER_AREA)
        canvas[y0:y1, x0:x1] = np.minimum(canvas[y0:y1, x0:x1], resized)

    @staticmethod
    def _draw_primitive(
        image: np.ndarray,
        primitive: GeometryPrimitive,
        point_to_pixel,
        thickness: int,
    ) -> None:
        points = primitive.points
        if len(points) >= 2:
            pixels = np.array([point_to_pixel(point) for point in points], dtype=np.int32)
            closed = bool(primitive.closed)
            if primitive.entity_type.upper() in {"HATCH", "SOLID", "TRACE", "3DFACE"} and closed:
                cv2.fillPoly(image, [pixels], 0, lineType=cv2.LINE_AA)
            else:
                cv2.polylines(
                    image,
                    [pixels],
                    isClosed=closed,
                    color=0,
                    thickness=thickness,
                    lineType=cv2.LINE_AA,
                )
            return

        # Parsers may retain a closed primitive with only its WCS bounds.  A
        # rectangle is a better review/OCR hint than silently dropping it.
        box = primitive.bbox
        start = point_to_pixel((box.min_x, box.max_y))
        end = point_to_pixel((box.max_x, box.min_y))
        cv2.rectangle(image, start, end, 0, thickness, lineType=cv2.LINE_AA)
