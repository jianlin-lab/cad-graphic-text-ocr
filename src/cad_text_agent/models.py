"""Stable data contracts shared by CAD, detection, OCR, reporting, and UI layers.

The pipeline deliberately exchanges plain dataclasses instead of CAD-library
objects.  This isolates the recognition algorithm from AutoCAD/LibreDWG/ezdxf
and makes every result serializable for JSON, CSV, the desktop UI, and the API.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Literal


@dataclass(frozen=True)
class BoundingBox:
    """Axis-aligned world-coordinate rectangle in the drawing's WCS."""

    min_x: float
    min_y: float
    max_x: float
    max_y: float

    def __post_init__(self) -> None:
        if self.max_x < self.min_x or self.max_y < self.min_y:
            raise ValueError("BoundingBox maxima must not be smaller than minima")

    @property
    def width(self) -> float:
        return self.max_x - self.min_x

    @property
    def height(self) -> float:
        return self.max_y - self.min_y

    @property
    def center(self) -> tuple[float, float]:
        return ((self.min_x + self.max_x) / 2.0, (self.min_y + self.max_y) / 2.0)

    @property
    def area(self) -> float:
        return self.width * self.height

    def expand(self, amount: float) -> "BoundingBox":
        return BoundingBox(
            self.min_x - amount,
            self.min_y - amount,
            self.max_x + amount,
            self.max_y + amount,
        )

    def intersects(self, other: "BoundingBox") -> bool:
        return not (
            self.max_x < other.min_x
            or self.min_x > other.max_x
            or self.max_y < other.min_y
            or self.min_y > other.max_y
        )

    @classmethod
    def union(cls, boxes: Iterable["BoundingBox"]) -> "BoundingBox":
        values = list(boxes)
        if not values:
            raise ValueError("At least one bounding box is required")
        return cls(
            min(item.min_x for item in values),
            min(item.min_y for item in values),
            max(item.max_x for item in values),
            max(item.max_y for item in values),
        )

    def to_list(self) -> list[float]:
        return [self.min_x, self.min_y, self.max_x, self.max_y]


@dataclass
class GeometryPrimitive:
    """A parser-neutral 2D entity used by candidate detection and rendering."""

    entity_id: str
    entity_type: str
    layer: str
    bbox: BoundingBox
    points: list[tuple[float, float]] = field(default_factory=list)
    closed: bool = False
    color: int | None = None
    source_handle: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ExistingText:
    """A native CAD text object retained as context but never OCR'd again."""

    entity_id: str
    text: str
    bbox: BoundingBox
    layer: str
    entity_type: str
    insertion: tuple[float, float] | None = None
    rotation_degrees: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class DrawingSnapshot:
    """Geometry and metadata extracted without mutating the source drawing."""

    source_path: Path
    provider: str
    primitives: list[GeometryPrimitive]
    existing_text_boxes: list[BoundingBox] = field(default_factory=list)
    existing_texts: list[ExistingText] = field(default_factory=list)
    drawing_bbox: BoundingBox | None = None
    layers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    working_dxf: Path | None = None


@dataclass
class CandidateRegion:
    """A geometry cluster that may represent one glyph, word, or text line."""

    candidate_id: str
    bbox: BoundingBox
    primitive_ids: list[str]
    source_types: list[str]
    layers: list[str]
    rotation_degrees: float = 0.0
    geometry_score: float = 0.0
    raster_path: Path | None = None
    debug: dict[str, Any] = field(default_factory=dict)


@dataclass
class RecognitionRecord:
    """One recognized region ready for review, export, and CAD insertion."""

    record_id: str
    text: str
    bbox: BoundingBox
    confidence: float
    source_type: str
    layers: list[str] = field(default_factory=list)
    rotation_degrees: float = 0.0
    text_height: float | None = None
    needs_review: bool = False
    primitive_ids: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["bbox"] = {
            "min_x": self.bbox.min_x,
            "min_y": self.bbox.min_y,
            "max_x": self.bbox.max_x,
            "max_y": self.bbox.max_y,
        }
        return value


@dataclass
class JobOptions:
    """User-controlled behavior; conservative defaults preserve source geometry."""

    confidence_threshold: float = 0.72
    original_action: Literal["preserve", "hide", "delete"] = "preserve"
    output_entity: Literal["TEXT", "MTEXT"] = "MTEXT"
    review_markers: bool = True
    include_layers: list[str] = field(default_factory=list)
    exclude_layers: list[str] = field(default_factory=list)
    enable_ocr: bool = True
    ocr_languages: list[str] = field(default_factory=lambda: ["ch_sim", "en"])
    max_candidates: int = 2000
    timeout_seconds: int = 300
    keep_debug_artifacts: bool = False

    def __post_init__(self) -> None:
        if not 0.0 <= self.confidence_threshold <= 1.0:
            raise ValueError("confidence_threshold must be between 0 and 1")
        if self.max_candidates < 1:
            raise ValueError("max_candidates must be positive")
        if self.timeout_seconds < 1:
            raise ValueError("timeout_seconds must be positive")


@dataclass
class ProcessingResult:
    """Complete outcome for a single input file."""

    input_path: Path
    output_path: Path | None
    provider: str
    records: list[RecognitionRecord]
    elapsed_seconds: float
    report_paths: dict[str, Path] = field(default_factory=dict)
    debug_dir: Path | None = None
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def success(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_path": str(self.input_path),
            "output_path": str(self.output_path) if self.output_path else None,
            "provider": self.provider,
            "elapsed_seconds": self.elapsed_seconds,
            "success": self.success,
            "records": [item.to_dict() for item in self.records],
            "reports": {key: str(value) for key, value in self.report_paths.items()},
            "debug_dir": str(self.debug_dir) if self.debug_dir else None,
            "warnings": self.warnings,
            "errors": self.errors,
        }
