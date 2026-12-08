"""Lossless DXF reader/writer built directly on :mod:`ezdxf`."""

from __future__ import annotations

import math
import re
import shutil
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

import ezdxf
from ezdxf import bbox as ezdxf_bbox
from ezdxf.entities import DXFEntity
from ezdxf.enums import TextEntityAlignment
from ezdxf.lldxf.const import DXFError
from ezdxf.path import make_path

from cad_text_agent.models import (
    BoundingBox,
    DrawingSnapshot,
    ExistingText,
    GeometryPrimitive,
    JobOptions,
    RecognitionRecord,
)

from .base import (
    CONVERTED_LAYER,
    CadProvider,
    Deadline,
    ascii_temporary_directory,
    atomic_copy,
    fitted_mtext_layout,
)
from .errors import CadReadError, CadTimeoutError, CadWriteError

GEOMETRY_TYPES = frozenset(
    {
        "LINE",
        "ARC",
        "CIRCLE",
        "LWPOLYLINE",
        "POLYLINE",
        "SPLINE",
        "ELLIPSE",
        "HATCH",
        "SOLID",
        "IMAGE",
        "LEADER",
        "MLEADER",
        "MULTILEADER",
    }
)
TEXT_TYPES = frozenset({"TEXT", "MTEXT", "ATTRIB", "ATTDEF"})
MAX_FLATTENED_POINTS = 512
MAX_INSERT_DEPTH = 16
_HANDLE_PATTERN = re.compile(r"^[0-9A-Fa-f]+$")


def _xy(value: Any) -> tuple[float, float]:
    return float(value[0]), float(value[1])


def _finite_points(values: Iterable[Any]) -> list[tuple[float, float]]:
    points: list[tuple[float, float]] = []
    for value in values:
        try:
            point = _xy(value)
        except (IndexError, TypeError, ValueError):
            continue
        if math.isfinite(point[0]) and math.isfinite(point[1]):
            points.append(point)
    return points


def _bbox_from_points(points: Sequence[tuple[float, float]]) -> BoundingBox | None:
    if not points:
        return None
    return BoundingBox(
        min(item[0] for item in points),
        min(item[1] for item in points),
        max(item[0] for item in points),
        max(item[1] for item in points),
    )


def _entity_bbox(entity: DXFEntity, points: Sequence[tuple[float, float]]) -> BoundingBox | None:
    """Prefer ezdxf's curve-aware extents, falling back to sampled points."""

    try:
        extents = ezdxf_bbox.extents([entity], fast=True)
        if extents.has_data:
            values = (
                float(extents.extmin.x),
                float(extents.extmin.y),
                float(extents.extmax.x),
                float(extents.extmax.y),
            )
            if all(math.isfinite(item) for item in values):
                return BoundingBox(*values)
    except Exception:  # malformed entities must not abort an otherwise readable drawing
        pass
    return _bbox_from_points(points)


def _sample_path(entity: DXFEntity) -> list[tuple[float, float]]:
    try:
        values = _finite_points(make_path(entity).flattening(0.05, segments=8))
    except Exception:
        return []
    if len(values) <= MAX_FLATTENED_POINTS:
        return values
    # Preserve both endpoints and distribute the retained samples uniformly.
    final_index = len(values) - 1
    indexes = [
        round(index * final_index / (MAX_FLATTENED_POINTS - 1))
        for index in range(MAX_FLATTENED_POINTS)
    ]
    return [values[index] for index in indexes]


def _hatch_points(entity: DXFEntity) -> list[tuple[float, float]]:
    points: list[tuple[float, float]] = []
    try:
        boundary_paths = entity.paths  # type: ignore[attr-defined]
    except (AttributeError, TypeError):
        return points
    for boundary in boundary_paths:
        vertices = getattr(boundary, "vertices", None)
        if vertices is not None:
            points.extend(_finite_points(vertices))
            continue
        for edge in getattr(boundary, "edges", ()):  # edge-path HATCH
            for attribute in ("start", "end", "center"):
                value = getattr(edge, attribute, None)
                if value is not None:
                    points.extend(_finite_points([value]))
            points.extend(_finite_points(getattr(edge, "control_points", ())))
            points.extend(_finite_points(getattr(edge, "fit_points", ())))
    return points


def _solid_points(entity: DXFEntity) -> list[tuple[float, float]]:
    values = []
    for name in ("vtx0", "vtx1", "vtx2", "vtx3"):
        try:
            values.append(entity.dxf.get(name))
        except (AttributeError, ValueError):
            continue
    return _finite_points(values)


def _leader_points(entity: DXFEntity) -> list[tuple[float, float]]:
    if entity.dxftype() == "LEADER":
        return _finite_points(getattr(entity, "vertices", ()))
    points: list[tuple[float, float]] = []
    try:
        virtual_entities = entity.virtual_entities()
    except Exception:
        virtual_entities = ()
    for virtual in virtual_entities:
        virtual_type = virtual.dxftype()
        if virtual_type == "LINE":
            points.extend(_finite_points((virtual.dxf.start, virtual.dxf.end)))
        elif virtual_type in GEOMETRY_TYPES:
            points.extend(_primitive_points(virtual))
    return points


def _primitive_points(entity: DXFEntity) -> list[tuple[float, float]]:
    entity_type = entity.dxftype()
    if entity_type == "LINE":
        return _finite_points((entity.dxf.start, entity.dxf.end))
    if entity_type in {
        "ARC",
        "CIRCLE",
        "LWPOLYLINE",
        "POLYLINE",
        "SPLINE",
        "ELLIPSE",
    }:
        points = _sample_path(entity)
        if points:
            return points
    if entity_type == "LWPOLYLINE":
        return _finite_points(entity.get_points("xy"))  # type: ignore[attr-defined]
    if entity_type == "POLYLINE":
        return _finite_points(
            vertex.dxf.location for vertex in entity.vertices  # type: ignore[attr-defined]
        )
    if entity_type == "HATCH":
        return _hatch_points(entity)
    if entity_type == "SOLID":
        return _solid_points(entity)
    if entity_type == "IMAGE":
        try:
            return _finite_points(entity.boundary_path_wcs())  # type: ignore[attr-defined]
        except (AttributeError, TypeError, ValueError):
            return []
    if entity_type in {"LEADER", "MLEADER", "MULTILEADER"}:
        return _leader_points(entity)
    return []


def _metadata(entity: DXFEntity, *, insert_handle: str | None = None) -> dict[str, Any]:
    entity_type = entity.dxftype()
    value: dict[str, Any] = {}
    if insert_handle:
        value["expanded_from_insert"] = insert_handle
    try:
        if int(entity.dxf.get("invisible", 0)):
            value["invisible"] = True
    except (AttributeError, TypeError, ValueError):
        pass
    if entity_type == "CIRCLE":
        value["radius"] = float(entity.dxf.radius)
    elif entity_type == "ARC":
        value.update(
            radius=float(entity.dxf.radius),
            start_angle=float(entity.dxf.start_angle),
            end_angle=float(entity.dxf.end_angle),
        )
    elif entity_type == "ELLIPSE":
        value.update(
            ratio=float(entity.dxf.ratio),
            start_param=float(entity.dxf.start_param),
            end_param=float(entity.dxf.end_param),
        )
    elif entity_type == "HATCH":
        value["boundary_path_count"] = len(entity.paths)  # type: ignore[attr-defined]
    elif entity_type == "IMAGE":
        try:
            image_definition = entity.image_def  # type: ignore[attr-defined]
            value["image_path"] = str(image_definition.dxf.filename)
            value["pixel_size"] = [
                int(image_definition.dxf.image_size.x),
                int(image_definition.dxf.image_size.y),
            ]
        except (AttributeError, TypeError, ValueError):
            value["image_path"] = ""
    elif entity_type == "LEADER":
        for name in ("has_arrowhead", "path_type", "annotation_type", "has_hookline"):
            try:
                value[name] = int(entity.dxf.get(name))
            except (AttributeError, TypeError, ValueError):
                continue
    elif entity_type in {"MLEADER", "MULTILEADER"}:
        try:
            context = entity.context  # type: ignore[attr-defined]
            value["leader_count"] = len(context.leaders)
            if context.mtext is not None:
                value["text"] = str(context.mtext.default_content)
                value["content"] = str(context.mtext.default_content)
            if context.block is not None:
                value["has_block_content"] = True
        except (AttributeError, TypeError, ValueError):
            pass
    return value


def _is_closed(entity: DXFEntity) -> bool:
    entity_type = entity.dxftype()
    if entity_type in {"CIRCLE", "HATCH", "SOLID", "IMAGE"}:
        return True
    if entity_type in {"LWPOLYLINE", "POLYLINE"}:
        return bool(getattr(entity, "closed", False) or getattr(entity, "is_closed", False))
    if entity_type == "ELLIPSE":
        span = (float(entity.dxf.end_param) - float(entity.dxf.start_param)) % math.tau
        return math.isclose(span, 0.0, abs_tol=1e-9)
    return False


def _resolved_layer(entity: DXFEntity, inherited_layer: str | None) -> str:
    try:
        layer = str(entity.dxf.get("layer", "0"))
    except (AttributeError, ValueError):
        layer = "0"
    if layer == "0" and inherited_layer:
        return inherited_layer
    return layer


def _resolved_color(entity: DXFEntity, inherited_color: int | None) -> int | None:
    try:
        color = int(entity.dxf.get("color", 256))
    except (AttributeError, TypeError, ValueError):
        return inherited_color
    if color == 0 and inherited_color is not None:  # BYBLOCK
        return inherited_color
    return color


def _fallback_text_bbox(entity: DXFEntity) -> BoundingBox | None:
    try:
        insert = entity.dxf.insert
        text = str(getattr(entity, "text", None) or getattr(entity, "plain_text", lambda: "")())
        try:
            height_value = entity.dxf.get("height")
        except (AttributeError, ValueError):
            height_value = entity.dxf.get("char_height", 1.0)
        height = float(height_value)
    except (AttributeError, TypeError, ValueError):
        return None
    width = max(height * 0.6 * max(len(text), 1), height * 0.6)
    rotation = math.radians(float(entity.dxf.get("rotation", 0.0)))
    corners = ((0.0, 0.0), (width, 0.0), (width, height), (0.0, height))
    cosine, sine = math.cos(rotation), math.sin(rotation)
    values = [
        (
            float(insert.x) + x * cosine - y * sine,
            float(insert.y) + x * sine + y * cosine,
        )
        for x, y in corners
    ]
    return _bbox_from_points(values)


def _text_bbox(entity: DXFEntity) -> BoundingBox | None:
    return _entity_bbox(entity, ()) or _fallback_text_bbox(entity)


def _text_content(entity: DXFEntity) -> str:
    try:
        plain_text = getattr(entity, "plain_text", None)
        if callable(plain_text):
            return str(plain_text())
    except Exception:
        pass
    for name in ("text", "tag"):
        try:
            value = getattr(entity.dxf, name)
        except (AttributeError, ValueError):
            continue
        if value is not None:
            return str(value)
    return ""


def _text_insertion(entity: DXFEntity) -> tuple[float, float] | None:
    # AutoCAD rewrites group 10 for aligned TEXT/ATTRIB entities to the
    # calculated baseline origin. Their user-facing anchor remains group 11
    # (``align_point``). Returning group 10 made a center-anchored, rotated TEXT
    # appear displaced after a DWG save/read cycle even though CAD displayed it
    # correctly.
    if entity.dxftype() in {"TEXT", "ATTRIB", "ATTDEF"}:
        try:
            if int(entity.dxf.get("halign", 0)) or int(entity.dxf.get("valign", 0)):
                return _xy(entity.dxf.align_point)
        except (AttributeError, TypeError, ValueError):
            pass
    try:
        return _xy(entity.dxf.insert)
    except (AttributeError, TypeError, ValueError):
        return None


def _text_rotation(entity: DXFEntity) -> float:
    """Return TEXT/MTEXT orientation even when DXF stores a direction vector."""

    try:
        if entity.dxf.hasattr("rotation"):
            return float(entity.dxf.rotation) % 360.0
    except (AttributeError, TypeError, ValueError):
        pass
    try:
        direction = entity.dxf.text_direction
        return math.degrees(math.atan2(float(direction.y), float(direction.x))) % 360.0
    except (AttributeError, TypeError, ValueError):
        return 0.0


class _SnapshotBuilder:
    def __init__(self, source: Path, deadline: Deadline) -> None:
        self.source = source
        self.deadline = deadline
        self.primitives: list[GeometryPrimitive] = []
        self.text_boxes: list[BoundingBox] = []
        self.existing_texts: list[ExistingText] = []
        self.warnings: list[str] = []
        self._serial = 0

    def consume(
        self,
        entity: DXFEntity,
        *,
        inherited_layer: str | None = None,
        inherited_color: int | None = None,
        insert_handle: str | None = None,
        depth: int = 0,
    ) -> None:
        self.deadline.check()
        entity_type = entity.dxftype().upper()
        handle = str(getattr(entity.dxf, "handle", "") or "")
        source_handle = insert_handle or handle or None

        if entity_type in TEXT_TYPES:
            text_box = _text_bbox(entity)
            if text_box is not None:
                self._serial += 1
                self.text_boxes.append(text_box)
                entity_id = handle or f"{insert_handle or 'virtual'}:{entity_type}:{self._serial}"
                metadata: dict[str, Any] = {}
                if insert_handle:
                    metadata["expanded_from_insert"] = insert_handle
                self.existing_texts.append(
                    ExistingText(
                        entity_id=entity_id,
                        text=_text_content(entity),
                        bbox=text_box,
                        layer=_resolved_layer(entity, inherited_layer),
                        entity_type=entity_type,
                        insertion=_text_insertion(entity),
                        rotation_degrees=_text_rotation(entity),
                        metadata=metadata,
                    )
                )
            else:
                label = handle or "?"
                self.warnings.append(
                    f"Could not determine bounds for {entity_type} {label}."
                )
            return

        if entity_type == "INSERT":
            self._consume_insert(
                entity,
                inherited_layer=inherited_layer,
                inherited_color=inherited_color,
                insert_handle=source_handle,
                depth=depth,
            )
            return

        if entity_type not in GEOMETRY_TYPES:
            return

        points = _primitive_points(entity)
        entity_box = _entity_bbox(entity, points)
        if entity_box is None:
            self.warnings.append(
                f"Skipped {entity_type} {handle or '?'} because it has no 2D extent."
            )
            return
        self._serial += 1
        entity_id = handle or f"{insert_handle or 'virtual'}:{entity_type}:{self._serial}"
        primitive_type = "MLEADER" if entity_type == "MULTILEADER" else entity_type
        self.primitives.append(
            GeometryPrimitive(
                entity_id=entity_id,
                entity_type=primitive_type,
                layer=_resolved_layer(entity, inherited_layer),
                bbox=entity_box,
                points=points,
                closed=_is_closed(entity),
                color=_resolved_color(entity, inherited_color),
                source_handle=source_handle,
                metadata=_metadata(entity, insert_handle=insert_handle),
            )
        )

    def _consume_insert(
        self,
        entity: DXFEntity,
        *,
        inherited_layer: str | None,
        inherited_color: int | None,
        insert_handle: str | None,
        depth: int,
    ) -> None:
        handle = str(getattr(entity.dxf, "handle", "") or insert_handle or "?")
        layer = _resolved_layer(entity, inherited_layer)
        color = _resolved_color(entity, inherited_color)

        # ATTRIB entities do not appear in virtual_entities().
        for attribute in getattr(entity, "attribs", ()):
            self.consume(
                attribute,
                inherited_layer=layer,
                inherited_color=color,
                insert_handle=insert_handle or handle,
                depth=depth + 1,
            )

        if depth >= MAX_INSERT_DEPTH:
            self.warnings.append(f"INSERT {handle} exceeded the expansion depth limit.")
            self._add_insert_primitive(
                entity,
                layer,
                color,
                insert_handle or handle,
                expanded=False,
            )
            return

        skipped: list[str] = []

        def on_skipped(skipped_entity: DXFEntity, reason: str) -> None:
            skipped.append(f"{skipped_entity.dxftype()}: {reason}")

        try:
            virtual_entities = list(entity.virtual_entities(skipped_entity_callback=on_skipped))
        except Exception as exc:
            self.warnings.append(f"Could not expand INSERT {handle}: {exc}")
            self._add_insert_primitive(
                entity,
                layer,
                color,
                insert_handle or handle,
                expanded=False,
            )
            return
        if depth == 0:
            self._add_insert_primitive(
                entity,
                layer,
                color,
                insert_handle or handle,
                expanded=bool(virtual_entities),
            )
        if skipped:
            self.warnings.append(
                f"INSERT {handle} skipped unsupported content: {'; '.join(skipped)}"
            )
        if not virtual_entities:
            if depth > 0:
                self._add_insert_primitive(
                    entity,
                    layer,
                    color,
                    insert_handle or handle,
                    expanded=False,
                )
            return
        for child in virtual_entities:
            self.consume(
                child,
                inherited_layer=layer,
                inherited_color=color,
                insert_handle=insert_handle or handle,
                depth=depth + 1,
            )

    def _add_insert_primitive(
        self,
        entity: DXFEntity,
        layer: str,
        color: int | None,
        source_handle: str,
        *,
        expanded: bool,
    ) -> None:
        entity_box = _entity_bbox(entity, ())
        if entity_box is None:
            try:
                point = _xy(entity.dxf.insert)
            except (AttributeError, TypeError, ValueError):
                return
            entity_box = BoundingBox(point[0], point[1], point[0], point[1])
        try:
            insertion = _xy(entity.dxf.insert)
        except (AttributeError, TypeError, ValueError):
            insertion = entity_box.center
        try:
            name = str(entity.dxf.name)
        except (AttributeError, ValueError):
            name = ""
        self._serial += 1
        handle = str(getattr(entity.dxf, "handle", "") or "")
        self.primitives.append(
            GeometryPrimitive(
                entity_id=handle or f"{source_handle}:INSERT:{self._serial}",
                entity_type="INSERT",
                layer=layer,
                bbox=entity_box,
                points=[insertion],
                color=color,
                source_handle=source_handle,
                metadata={"expanded": expanded, "name": name, "block_name": name},
            )
        )


def _validate_dxf_source(path: Path, *, writing: bool = False) -> None:
    error_type = CadWriteError if writing else CadReadError
    if path.suffix.lower() != ".dxf":
        raise error_type(f"Expected a DXF file, got '{path.suffix or '<no extension>'}'.")
    if not path.exists():
        raise error_type(f"Drawing does not exist: {path}")
    if not path.is_file():
        raise error_type(f"Drawing path is not a file: {path}")


def _drawing_box(
    primitives: Sequence[GeometryPrimitive], text_boxes: Sequence[BoundingBox]
) -> BoundingBox | None:
    values = [item.bbox for item in primitives]
    values.extend(text_boxes)
    return BoundingBox.union(values) if values else None


def _record_height(record: RecognitionRecord) -> float:
    if record.text_height is not None and record.text_height > 0:
        return float(record.text_height)
    if record.bbox.height > 1e-9:
        return record.bbox.height
    estimated = record.bbox.width / max(len(record.text) * 0.6, 1.0)
    return max(estimated, 1.0)


def _record_width(record: RecognitionRecord) -> float:
    """Return the text-box extent along the rotated CAD baseline."""

    radians = math.radians(float(record.rotation_degrees) % 180.0)
    baseline_extent = (
        abs(math.cos(radians)) * record.bbox.width
        + abs(math.sin(radians)) * record.bbox.height
    )
    return max(baseline_extent, _record_height(record))


def _add_record(msp: Any, record: RecognitionRecord, options: JobOptions) -> None:
    if not record.text:
        return
    height = _record_height(record)
    insert = record.bbox.center
    attributes = {
        "layer": CONVERTED_LAYER,
        "rotation": float(record.rotation_degrees),
    }
    if options.output_entity == "TEXT":
        entity = msp.add_text(record.text, height=height, dxfattribs=attributes)
        entity.set_placement(insert, align=TextEntityAlignment.MIDDLE_CENTER)
    else:
        target_width = _record_width(record)
        content, reference_width = fitted_mtext_layout(
            record.text,
            height,
            target_width,
        )
        attributes.update(
            char_height=height,
            insert=insert,
            width=reference_width,
            attachment_point=5,
        )
        msp.add_mtext(content, dxfattribs=attributes)

    if options.review_markers and (
        record.needs_review or record.confidence < options.confidence_threshold
    ):
        box = record.bbox
        msp.add_lwpolyline(
            [
                (box.min_x, box.min_y),
                (box.max_x, box.min_y),
                (box.max_x, box.max_y),
                (box.min_x, box.max_y),
            ],
            close=True,
            dxfattribs={"layer": CONVERTED_LAYER, "color": 1},
        )


def _apply_original_action(
    document: Any,
    modelspace: Any,
    records: Sequence[RecognitionRecord],
    options: JobOptions,
) -> None:
    """Hide/delete only exact model-space handles in the output copy.

    Geometry expanded from an INSERT deliberately has synthetic IDs and is
    skipped.  Editing its block definition could alter unrelated insertions,
    while deleting the root INSERT could remove non-text geometry.  The
    pipeline reports those skipped primitives to the operator.
    """

    if options.original_action == "preserve":
        return
    handles = {
        primitive_id.upper()
        for record in records
        for primitive_id in record.primitive_ids
        if _HANDLE_PATTERN.fullmatch(primitive_id)
    }
    modelspace_owner = str(modelspace.block_record_handle).upper()
    for handle in sorted(handles):
        entity = document.entitydb.get(handle)
        if entity is None or not getattr(entity, "is_alive", True):
            continue
        owner = str(getattr(entity.dxf, "owner", "") or "").upper()
        if owner != modelspace_owner:
            continue
        if str(getattr(entity.dxf, "layer", "")).casefold() == CONVERTED_LAYER.casefold():
            continue
        if options.original_action == "hide":
            entity.dxf.invisible = 1
        else:
            modelspace.delete_entity(entity)


class DxfProvider(CadProvider):
    """Direct DXF backend.  Reads and writes copies with no format conversion."""

    name = "ezdxf"
    priority = 1000
    read_extensions = frozenset({".dxf"})
    write_extensions = frozenset({".dxf"})

    def read(self, path: Path, *, timeout_seconds: int = 300) -> DrawingSnapshot:
        source = Path(path).expanduser().resolve()
        _validate_dxf_source(source)
        deadline = Deadline(timeout_seconds, "DXF parsing")
        try:
            document = ezdxf.readfile(source)
        except (DXFError, OSError, ValueError) as exc:
            raise CadReadError(
                f"Unable to read DXF '{source.name}'. The file may be damaged or unsupported: {exc}"
            ) from exc

        builder = _SnapshotBuilder(source, deadline)
        try:
            for entity in document.modelspace():
                builder.consume(entity)
        except (CadReadError, CadTimeoutError):
            raise
        except Exception as exc:
            raise CadReadError(f"Unable to extract geometry from '{source.name}': {exc}") from exc
        deadline.check()
        layers = sorted({str(layer.dxf.name) for layer in document.layers}, key=str.casefold)
        return DrawingSnapshot(
            source_path=source,
            provider=self.name,
            primitives=builder.primitives,
            existing_text_boxes=builder.text_boxes,
            existing_texts=builder.existing_texts,
            drawing_bbox=_drawing_box(builder.primitives, builder.text_boxes),
            layers=layers,
            warnings=builder.warnings,
        )

    def write(
        self,
        source: Path,
        output: Path,
        records: Sequence[RecognitionRecord],
        options: JobOptions,
        *,
        timeout_seconds: int = 300,
    ) -> Path:
        source = Path(source).expanduser().resolve()
        output = Path(output).expanduser().resolve()
        _validate_dxf_source(source, writing=True)
        if output.suffix.lower() != ".dxf":
            raise CadWriteError(
                "DXF input must be written as DXF; format conversion is not allowed."
            )
        if source == output:
            raise CadWriteError(
                "Output must be a new file; the source drawing is never overwritten."
            )
        deadline = Deadline(timeout_seconds, "DXF writing")

        try:
            with ascii_temporary_directory() as temporary:
                working = temporary / "source.dxf"
                staged = temporary / "converted.dxf"
                shutil.copy2(source, working)
                document = ezdxf.readfile(working)
                if CONVERTED_LAYER not in document.layers:
                    document.layers.new(CONVERTED_LAYER, dxfattribs={"color": 7})
                modelspace = document.modelspace()
                _apply_original_action(document, modelspace, records, options)
                for record in records:
                    deadline.check()
                    _add_record(modelspace, record, options)
                deadline.check()
                document.saveas(staged)
                deadline.check()
                atomic_copy(staged, output)
        except (CadWriteError,):
            raise
        except (DXFError, OSError, ValueError) as exc:
            raise CadWriteError(f"Unable to write converted DXF '{output.name}': {exc}") from exc
        return output


# Common spelling retained for callers that prefer the backend name.
EzdxfProvider = DxfProvider
DXFProvider = DxfProvider
