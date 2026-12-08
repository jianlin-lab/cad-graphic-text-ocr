from __future__ import annotations

from pathlib import Path

import ezdxf
import cv2
import numpy as np
import pytest
from ezdxf.math import Vec2

from cad_text_agent.cad import (
    CONVERTED_LAYER,
    CadIO,
    CadReadError,
    CadWriteError,
    DxfProvider,
)
from cad_text_agent.models import BoundingBox, JobOptions, RecognitionRecord
from cad_text_agent.detector import GeometryTextDetector
from cad_text_agent.rasterizer import CandidateRasterizer


def make_synthetic_dxf(path: Path) -> Path:
    document = ezdxf.new("R2010")
    document.layers.new("Symbols", dxfattribs={"color": 4})
    modelspace = document.modelspace()
    modelspace.add_line((0, 0), (4, 3), dxfattribs={"layer": "Geometry"})
    modelspace.add_arc((10, 10), radius=3, start_angle=0, end_angle=180)
    modelspace.add_circle((20, 5), radius=2)
    modelspace.add_lwpolyline(
        [(0, 20, 0.5), (5, 20, 0), (5, 25, 0)], format="xyb", close=True
    )
    modelspace.add_polyline2d([(10, 20), (12, 24), (15, 20)], close=True)
    modelspace.add_spline([(20, 20), (22, 25), (26, 21)])
    modelspace.add_ellipse((32, 20), major_axis=(4, 1), ratio=0.4)
    hatch = modelspace.add_hatch(color=2)
    hatch.paths.add_polyline_path(
        [(40, 20), (45, 20), (45, 24), (40, 24)], is_closed=True
    )
    modelspace.add_solid([(50, 20), (54, 20), (54, 24), (50, 24)])
    modelspace.add_leader([(50, 30), (54, 34), (58, 34)])
    multileader = modelspace.add_multileader_mtext("Standard")
    multileader.quick_leader("native note", Vec2(70, 30), Vec2(5, 5))
    modelspace.add_text("existing", height=2, dxfattribs={"insert": (0, 30)})
    modelspace.add_mtext(
        "existing mtext", dxfattribs={"insert": (20, 30), "char_height": 2, "width": 15}
    )

    block = document.blocks.new("GLYPH")
    block.add_line((0, 0), (3, 0))
    block.add_circle((1.5, 1.5), 1.0)
    block.add_text("block text", height=1, dxfattribs={"insert": (0, 3)})
    modelspace.add_blockref("GLYPH", (60, 20), dxfattribs={"layer": "Symbols"})
    document.saveas(path)
    return path


def test_dxf_reader_extracts_supported_geometry_and_text_boxes(tmp_path: Path) -> None:
    source = make_synthetic_dxf(tmp_path / "synthetic.dxf")

    snapshot = DxfProvider().read(source)

    entity_types = {item.entity_type for item in snapshot.primitives}
    assert {
        "LINE",
        "ARC",
        "CIRCLE",
        "LWPOLYLINE",
        "POLYLINE",
        "SPLINE",
        "ELLIPSE",
        "HATCH",
        "SOLID",
        "LEADER",
        "MLEADER",
        "INSERT",
    } <= entity_types
    assert len(snapshot.existing_text_boxes) == 3
    assert [item.text for item in snapshot.existing_texts] == [
        "existing",
        "existing mtext",
        "block text",
    ]
    assert snapshot.drawing_bbox is not None
    assert snapshot.drawing_bbox.min_x <= 0
    assert snapshot.drawing_bbox.max_x >= 63
    assert len({item.entity_id for item in snapshot.primitives}) == len(snapshot.primitives)
    assert all(item.points for item in snapshot.primitives)

    root_insert = next(item for item in snapshot.primitives if item.entity_type == "INSERT")
    assert root_insert.metadata["block_name"] == "GLYPH"
    assert root_insert.metadata["expanded"] is True

    expanded = [
        item for item in snapshot.primitives if item.metadata.get("expanded_from_insert")
    ]
    assert {item.entity_type for item in expanded} == {"LINE", "CIRCLE"}
    assert all(item.layer == "Symbols" for item in expanded)
    assert "Symbols" in snapshot.layers


def test_dxf_write_preserves_source_and_adds_text_and_review_marker(tmp_path: Path) -> None:
    source = make_synthetic_dxf(tmp_path / "source.dxf")
    source_bytes = source.read_bytes()
    output = tmp_path / "converted.dxf"
    records = [
        RecognitionRecord(
            record_id="ok",
            text="ABC中文",
            bbox=BoundingBox(1, 1, 9, 4),
            confidence=0.99,
            source_type="vector",
            rotation_degrees=12,
        ),
        RecognitionRecord(
            record_id="review",
            text="?",
            bbox=BoundingBox(11, 1, 14, 5),
            confidence=0.2,
            source_type="ocr",
            needs_review=True,
        ),
    ]

    result = CadIO().write(
        source,
        output,
        records,
        JobOptions(output_entity="MTEXT", confidence_threshold=0.75, review_markers=True),
    )

    assert result == output.resolve()
    assert source.read_bytes() == source_bytes
    converted = ezdxf.readfile(output)
    assert CONVERTED_LAYER in converted.layers
    modelspace = converted.modelspace()
    added_text = [
        entity
        for entity in modelspace
        if entity.dxftype() == "MTEXT" and entity.dxf.layer == CONVERTED_LAYER
    ]
    assert [entity.plain_text() for entity in added_text] == ["ABC中文", "?"]
    assert added_text[0].dxf.attachment_point == 5
    assert tuple(added_text[0].dxf.insert)[:2] == pytest.approx((5.0, 2.5))
    assert added_text[0].dxf.rotation == pytest.approx(12.0)
    markers = [
        entity
        for entity in modelspace
        if entity.dxftype() == "LWPOLYLINE"
        and entity.dxf.layer == CONVERTED_LAYER
        and entity.dxf.color == 1
    ]
    assert len(markers) == 1
    assert markers[0].closed

    original_geometry = len(DxfProvider().read(source).primitives)
    output_geometry = len(DxfProvider().read(output).primitives)
    assert output_geometry == original_geometry + 1  # review rectangle only; MTEXT is excluded


def test_dxf_mtext_width_follows_a_vertical_baseline(tmp_path: Path) -> None:
    source = make_synthetic_dxf(tmp_path / "source.dxf")
    output = tmp_path / "vertical.dxf"
    record = RecognitionRecord(
        record_id="vertical",
        text="APEX-M IM端子裁切",
        bbox=BoundingBox(10.0, 20.0, 14.0, 46.0),
        confidence=0.95,
        source_type="vector",
        rotation_degrees=270.0,
        text_height=4.0,
    )

    DxfProvider().write(source, output, [record], JobOptions(output_entity="MTEXT"))

    document = ezdxf.readfile(output)
    added = next(
        entity
        for entity in document.modelspace()
        if entity.dxftype() == "MTEXT" and entity.dxf.layer == CONVERTED_LAYER
    )
    assert added.dxf.width == pytest.approx(26.0)
    assert added.plain_text() == record.text
    assert "\\W" in added.text


def test_dxf_write_text_mode_and_safety_guards(tmp_path: Path) -> None:
    source = make_synthetic_dxf(tmp_path / "source.dxf")
    record = RecognitionRecord(
        record_id="one",
        text="A",
        bbox=BoundingBox(1, 1, 2, 3),
        confidence=1.0,
        source_type="vector",
        rotation_degrees=37.0,
    )
    output = tmp_path / "text-output.dxf"

    DxfProvider().write(
        source,
        output,
        [record],
        JobOptions(output_entity="TEXT", review_markers=False),
    )
    converted = ezdxf.readfile(output)
    added = [
        entity
        for entity in converted.modelspace()
        if entity.dxftype() == "TEXT" and entity.dxf.layer == CONVERTED_LAYER
    ]
    assert len(added) == 1
    assert added[0].get_align_enum().name == "MIDDLE_CENTER"
    assert tuple(added[0].dxf.align_point)[:2] == pytest.approx(record.bbox.center)
    assert added[0].dxf.rotation == pytest.approx(record.rotation_degrees)
    parsed_text = next(
        item for item in DxfProvider().read(output).existing_texts if item.text == "A"
    )
    assert parsed_text.insertion == pytest.approx(record.bbox.center)
    assert parsed_text.rotation_degrees == pytest.approx(record.rotation_degrees)

    with pytest.raises(CadWriteError, match="source drawing is never overwritten"):
        DxfProvider().write(source, source, [record], JobOptions())
    with pytest.raises(CadWriteError, match="source format"):
        CadIO().write(source, tmp_path / "wrong.dwg", [record], JobOptions())

    # A record without exact source handles cannot remove arbitrary geometry.
    DxfProvider().write(
        source,
        tmp_path / "preserved.dxf",
        [record],
        JobOptions(original_action="delete"),
    )


def test_dxf_write_can_hide_or_delete_exact_modelspace_geometry(tmp_path: Path) -> None:
    source = make_synthetic_dxf(tmp_path / "source.dxf")
    source_bytes = source.read_bytes()
    snapshot = DxfProvider().read(source)
    direct_line = next(
        item
        for item in snapshot.primitives
        if item.entity_type == "LINE" and item.entity_id == item.source_handle
    )
    block_line_handle = next(
        entity.dxf.handle
        for entity in ezdxf.readfile(source).blocks.get("GLYPH")
        if entity.dxftype() == "LINE"
    )
    expanded_line = next(
        item
        for item in snapshot.primitives
        if item.entity_type == "LINE" and item.metadata.get("expanded_from_insert")
    )
    record = RecognitionRecord(
        record_id="mapped",
        text="A",
        bbox=direct_line.bbox,
        confidence=1.0,
        source_type="vector",
        primitive_ids=[direct_line.entity_id, block_line_handle, expanded_line.entity_id],
    )

    hidden_path = tmp_path / "hidden.dxf"
    DxfProvider().write(
        source,
        hidden_path,
        [record],
        JobOptions(original_action="hide", review_markers=False),
    )
    hidden = ezdxf.readfile(hidden_path).entitydb.get(direct_line.entity_id)
    assert hidden is not None
    assert hidden.dxf.invisible == 1
    hidden_doc = ezdxf.readfile(hidden_path)
    assert hidden_doc.entitydb.get(block_line_handle) is not None
    assert hidden_doc.entitydb.get(expanded_line.source_handle) is not None

    deleted_path = tmp_path / "deleted.dxf"
    DxfProvider().write(
        source,
        deleted_path,
        [record],
        JobOptions(original_action="delete", review_markers=False),
    )
    deleted_doc = ezdxf.readfile(deleted_path)
    assert deleted_doc.entitydb.get(direct_line.entity_id) is None
    assert deleted_doc.entitydb.get(block_line_handle) is not None
    assert deleted_doc.entitydb.get(expanded_line.source_handle) is not None
    assert source.read_bytes() == source_bytes


def test_inspect_returns_serializable_summary(tmp_path: Path) -> None:
    source = make_synthetic_dxf(tmp_path / "inspect.dxf")

    result = CadIO().inspect(source)

    assert result["provider"] == "ezdxf"
    assert result["primitive_count"] >= 14
    assert result["existing_text_count"] == 3
    assert result["entity_types"]["LINE"] == 2
    assert len(result["drawing_bbox"]) == 4


def test_corrupt_dxf_has_friendly_error(tmp_path: Path) -> None:
    source = tmp_path / "damaged.dxf"
    source.write_text("this is not a drawing", encoding="ascii")

    with pytest.raises(CadReadError, match="damaged or unsupported"):
        DxfProvider().read(source)


def test_referenced_raster_image_is_a_local_ocr_candidate(tmp_path: Path) -> None:
    raster_path = tmp_path / "glyph.png"
    raster = np.full((40, 80), 255, np.uint8)
    cv2.putText(raster, "A", (12, 34), cv2.FONT_HERSHEY_SIMPLEX, 1.2, 0, 3, cv2.LINE_AA)
    assert cv2.imwrite(str(raster_path), raster)

    document = ezdxf.new("R2010")
    image_definition = document.add_image_def(str(raster_path), size_in_pixel=(80, 40))
    document.modelspace().add_image(
        image_definition,
        insert=(10, 20),
        size_in_units=(8, 4),
    )
    source = tmp_path / "image-text.dxf"
    document.saveas(source)

    snapshot = DxfProvider().read(source)
    image_primitive = next(
        primitive for primitive in snapshot.primitives if primitive.entity_type == "IMAGE"
    )
    assert Path(image_primitive.metadata["image_path"]) == raster_path
    candidates = GeometryTextDetector().detect(snapshot)
    assert len(candidates) == 1
    rendered = CandidateRasterizer().render(snapshot, candidates[0]).image
    assert rendered.min() == 0
    assert np.count_nonzero(rendered < 128) > 50
