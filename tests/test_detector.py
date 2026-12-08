from __future__ import annotations

from cad_text_agent.detector import GeometryTextDetector
from cad_text_agent.models import BoundingBox, CandidateRegion, GeometryPrimitive


def _candidate(
    index: int,
    box: BoundingBox,
    *,
    leader: float = 0.0,
    primitives: int = 12,
) -> CandidateRegion:
    return CandidateRegion(
        candidate_id=f"c{index}",
        bbox=box,
        primitive_ids=[f"p{index}-{part}" for part in range(primitives)],
        source_types=["LINE", "LWPOLYLINE"],
        layers=["0"],
        geometry_score=0.7,
        debug={
            "primitive_count": primitives,
            "leader_proximity": leader,
            "keyword_proximity": 0.0,
            "text_layer": 0,
        },
    )


def test_vertical_generic_layer_fragments_merge_only_with_local_context() -> None:
    detector = GeometryTextDetector()
    contextual = [
        _candidate(1, BoundingBox(0.0, 0.0, 4.0, 2.0), leader=0.55),
        _candidate(2, BoundingBox(1.9, 2.4, 2.1, 4.0), leader=0.48, primitives=4),
        _candidate(3, BoundingBox(0.1, 4.4, 4.1, 6.5), leader=0.35),
    ]

    merged = detector._merge_aligned_fragments(contextual, drawing_diag=400.0)

    assert len(merged) == 1
    assert merged[0].bbox == BoundingBox(0.0, 0.0, 4.1, 6.5)
    assert merged[0].debug["merged_fragments"] == 3

    isolated = [
        _candidate(4, BoundingBox(10.0, 0.0, 14.0, 2.0)),
        _candidate(5, BoundingBox(10.0, 2.4, 14.0, 4.4)),
    ]
    assert len(detector._merge_aligned_fragments(isolated, drawing_diag=100.0)) == 2


def test_low_complexity_carrier_is_not_merged_into_its_glyphs() -> None:
    detector = GeometryTextDetector()
    carrier = _candidate(1, BoundingBox(0.0, 0.0, 40.0, 6.0), primitives=4)
    left = _candidate(2, BoundingBox(10.0, 2.0, 12.0, 4.0), leader=0.6)
    right = _candidate(3, BoundingBox(14.0, 2.0, 16.0, 4.0), leader=0.6)

    merged = detector._merge_aligned_fragments(
        [carrier, left, right], drawing_diag=100.0
    )

    assert len(merged) == 1
    assert "p1-0" not in merged[0].primitive_ids
    assert merged[0].bbox == BoundingBox(10.0, 2.0, 16.0, 4.0)


def test_only_nearest_leader_is_associated_with_each_instruction() -> None:
    keyword = BoundingBox(10.0, 10.0, 20.0, 20.0)
    target_leader = GeometryPrimitive(
        entity_id="target",
        entity_type="LEADER",
        layer="0",
        bbox=BoundingBox(0.0, 0.0, 10.0, 15.0),
        points=[(0.0, 0.0), (10.0, 15.0)],
    )
    nearby_dimension = GeometryPrimitive(
        entity_id="dimension",
        entity_type="LEADER",
        layer="0",
        bbox=BoundingBox(9.0, 20.5, 30.0, 30.0),
        points=[(30.0, 30.0), (15.0, 20.5)],
    )

    anchors = GeometryTextDetector._leader_anchors(
        [nearby_dimension, target_leader], [keyword], drawing_diag=100.0
    )

    assert anchors == [(0.0, 0.0)]
