"""Geometry-first graphical-text candidate detection.

The detector never classifies pixels by itself.  It finds compact groups of
non-text CAD entities, scores them with drawing context, and hands only the
best candidates to OCR.  This matters on mechanical drawings: rasterizing the
whole sheet at once makes small engraved labels unreadable and produces many
false positives from dimensions, section lines, and title blocks.

Algorithm overview
------------------
1. Native TEXT/MTEXT objects are excluded by the CAD reader and retained only
   as context.  Their content can still provide strong cues such as ``刻字``
   (engrave), ``镭雕`` (laser mark), or ``文字`` (text).
2. Small curve primitives are connected with an adaptive, scale-independent
   spatial grid.  Connectivity is layer-aware so overlapping part geometry is
   less likely to merge with a graphical glyph.
3. Components are scored by compactness, primitive count, relative size,
   text-like layer names, engraving instructions, leader endpoints, and block
   structure.  The OCR confidence remains the final semantic gate.

The implementation is deterministic and uses WCS bounding boxes throughout;
there is no dependency on screen zoom, paper size, or AutoCAD display state.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass
from statistics import median
from typing import Iterable

from .models import BoundingBox, CandidateRegion, DrawingSnapshot, GeometryPrimitive


_CURVE_TYPES = {
    "LINE",
    "ARC",
    "CIRCLE",
    "LWPOLYLINE",
    "POLYLINE",
    "SPLINE",
    "ELLIPSE",
    "HATCH",
    "SOLID",
    "TRACE",
    "3DFACE",
    "IMAGE",
}
_CONTEXT_TYPES = {"LEADER", "MLEADER"}
_TEXT_LAYER_RE = re.compile(
    r"(?:^|[_\-\s])"
    r"(text|txt|type|font|char|engrave|etch|laser|mark|note|die|punch|dxf_text)"
    r"(?:$|[_\-\s])"
    r"|文字|字码|刻字|雕刻|镭雕|雷雕|激光|蚀刻|打标|丝印",
    re.IGNORECASE,
)
_ENGRAVING_TERMS = (
    "刻字",
    "雕刻",
    "镭雕",
    "雷雕",
    "激光",
    "印字",
    "文字",
    "字码",
    "字迹",
    "字体",
    "图案",
    "请刻",
    "蚀刻",
    "打标",
    "丝印",
    "engrave",
    "engraving",
    "etch",
    "laser",
    "marking",
)


@dataclass
class DetectorSettings:
    """Tunable geometry thresholds expressed relative to drawing scale."""

    minimum_component_primitives: int = 2
    maximum_component_primitives: int = 1200
    maximum_primitive_fraction: float = 0.14
    maximum_component_fraction: float = 0.16
    minimum_component_fraction: float = 0.00002
    connection_gap_factor: float = 0.07
    minimum_geometry_score: float = 0.20
    nms_containment: float = 0.88


class _UnionFind:
    """Small path-compressed disjoint-set implementation for entity grouping."""

    def __init__(self, size: int) -> None:
        self.parent = list(range(size))
        self.rank = [0] * size

    def find(self, item: int) -> int:
        root = item
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[item] != item:
            parent = self.parent[item]
            self.parent[item] = root
            item = parent
        return root

    def union(self, left: int, right: int) -> None:
        a, b = self.find(left), self.find(right)
        if a == b:
            return
        if self.rank[a] < self.rank[b]:
            a, b = b, a
        self.parent[b] = a
        if self.rank[a] == self.rank[b]:
            self.rank[a] += 1


def _diagonal(box: BoundingBox) -> float:
    return math.hypot(box.width, box.height)


def _box_gap(a: BoundingBox, b: BoundingBox) -> float:
    """Euclidean separation; zero means boxes touch or overlap."""

    dx = max(a.min_x - b.max_x, b.min_x - a.max_x, 0.0)
    dy = max(a.min_y - b.max_y, b.min_y - a.max_y, 0.0)
    return math.hypot(dx, dy)


def _point_box_gap(point: tuple[float, float], box: BoundingBox) -> float:
    """Shortest distance from a WCS point to an axis-aligned box."""

    x, y = point
    dx = max(box.min_x - x, x - box.max_x, 0.0)
    dy = max(box.min_y - y, y - box.max_y, 0.0)
    return math.hypot(dx, dy)


def _containment(inner: BoundingBox, outer: BoundingBox) -> float:
    width = max(0.0, min(inner.max_x, outer.max_x) - max(inner.min_x, outer.min_x))
    height = max(0.0, min(inner.max_y, outer.max_y) - max(inner.min_y, outer.min_y))
    intersection = width * height
    return intersection / max(inner.area, 1e-12)


def _safe_layer_name(value: str) -> str:
    return value.strip().casefold()


class GeometryTextDetector:
    """Find text-like non-native geometry without mutating the drawing."""

    def __init__(self, settings: DetectorSettings | None = None) -> None:
        self.settings = settings or DetectorSettings()

    def detect(
        self,
        snapshot: DrawingSnapshot,
        *,
        include_layers: Iterable[str] = (),
        exclude_layers: Iterable[str] = (),
        max_candidates: int = 2000,
    ) -> list[CandidateRegion]:
        drawing_box = snapshot.drawing_bbox or self._derive_drawing_box(snapshot.primitives)
        if drawing_box is None or _diagonal(drawing_box) <= 0.0:
            return []

        drawing_diag = _diagonal(drawing_box)
        included = {_safe_layer_name(item) for item in include_layers if item.strip()}
        excluded = {_safe_layer_name(item) for item in exclude_layers if item.strip()}

        curves: list[GeometryPrimitive] = []
        leaders: list[GeometryPrimitive] = []
        inserts: list[GeometryPrimitive] = []
        for primitive in snapshot.primitives:
            layer_key = _safe_layer_name(primitive.layer)
            if included and layer_key not in included:
                continue
            if layer_key in excluded:
                continue

            kind = primitive.entity_type.upper()
            if kind in _CONTEXT_TYPES:
                leaders.append(primitive)
                continue
            if kind == "INSERT":
                inserts.append(primitive)
                continue
            if kind not in _CURVE_TYPES:
                continue
            span = _diagonal(primitive.bbox)
            # A sheet border or long centerline should not bridge otherwise
            # independent glyphs.  It remains in the source drawing untouched.
            if (
                span > drawing_diag * self.settings.maximum_primitive_fraction
                and kind != "IMAGE"
            ):
                continue
            if span <= drawing_diag * 1e-10:
                continue
            curves.append(primitive)

        if not curves:
            return []

        components = self._connected_components(curves, drawing_diag)
        structural_handles = self._structural_insert_handles(inserts, drawing_box)
        keyword_boxes = [
            item.bbox
            for item in snapshot.existing_texts
            if any(term.casefold() in item.text.casefold() for term in _ENGRAVING_TERMS)
            and str(item.metadata.get("expanded_from_insert", ""))
            not in structural_handles
        ]
        leader_anchors = self._leader_anchors(leaders, keyword_boxes, drawing_diag)
        frames = self._drawing_frames(inserts, drawing_box)

        candidates: list[CandidateRegion] = []
        for indices in components:
            if not indices:
                continue
            primitives = [curves[index] for index in indices]
            region_box = BoundingBox.union(item.bbox for item in primitives)
            score, debug = self._score_component(
                primitives,
                region_box,
                drawing_diag,
                keyword_boxes,
                leader_anchors,
                frames,
                structural_handles,
            )
            if score < self.settings.minimum_geometry_score:
                continue
            if len(primitives) > self.settings.maximum_component_primitives:
                continue
            candidates.append(
                CandidateRegion(
                    candidate_id="pending",
                    bbox=region_box,
                    primitive_ids=[item.entity_id for item in primitives],
                    source_types=sorted({item.entity_type for item in primitives}),
                    layers=sorted({item.layer for item in primitives}),
                    rotation_degrees=self._estimate_rotation(primitives),
                    geometry_score=score,
                    debug=debug,
                )
            )

        # Components from outline glyphs can be disconnected (for example the
        # dot above an "i" or two vertically stacked INSERT-derived contours).
        # A conservative second pass merges only aligned, same-layer regions.
        candidates = self._merge_aligned_fragments(candidates, drawing_diag)
        candidates.sort(key=lambda item: item.geometry_score, reverse=True)
        candidates = self._non_maximum_suppression(candidates)

        for index, candidate in enumerate(candidates[:max_candidates], 1):
            candidate.candidate_id = f"candidate-{index:05d}"
        return candidates[:max_candidates]

    @staticmethod
    def _derive_drawing_box(primitives: list[GeometryPrimitive]) -> BoundingBox | None:
        boxes = [item.bbox for item in primitives if _diagonal(item.bbox) > 0]
        return BoundingBox.union(boxes) if boxes else None

    def _connected_components(
        self, primitives: list[GeometryPrimitive], drawing_diag: float
    ) -> list[list[int]]:
        spans = sorted(_diagonal(item.bbox) for item in primitives)
        # The lower quartile represents strokes better than the median on a
        # sheet containing long part edges and short exploded glyph segments.
        base_span = spans[max(0, int(len(spans) * 0.25) - 1)]
        gap = max(base_span * self.settings.connection_gap_factor, drawing_diag * 1e-7)
        cell_size = max(base_span * 1.5, gap * 4.0, drawing_diag * 1e-5)
        union = _UnionFind(len(primitives))
        grid: dict[tuple[int, int], list[int]] = defaultdict(list)

        for index, primitive in enumerate(primitives):
            expanded = primitive.bbox.expand(gap)
            x0 = math.floor(expanded.min_x / cell_size)
            x1 = math.floor(expanded.max_x / cell_size)
            y0 = math.floor(expanded.min_y / cell_size)
            y1 = math.floor(expanded.max_y / cell_size)
            # Very large entities were removed above, but this cap also guards
            # malformed coordinates from exploding the spatial grid.
            if (x1 - x0 + 1) * (y1 - y0 + 1) > 4096:
                continue
            neighbours: set[int] = set()
            for x in range(x0, x1 + 1):
                for y in range(y0, y1 + 1):
                    neighbours.update(grid[(x, y)])
            for other_index in neighbours:
                other = primitives[other_index]
                # CAD glyph strokes normally share layer and visual intent.
                # Do not let touching geometry on another layer fuse regions.
                if _safe_layer_name(other.layer) != _safe_layer_name(primitive.layer):
                    continue
                if _box_gap(primitive.bbox, other.bbox) <= gap:
                    union.union(index, other_index)
            for x in range(x0, x1 + 1):
                for y in range(y0, y1 + 1):
                    grid[(x, y)].append(index)

        groups: dict[int, list[int]] = defaultdict(list)
        for index in range(len(primitives)):
            groups[union.find(index)].append(index)
        return list(groups.values())

    def _score_component(
        self,
        primitives: list[GeometryPrimitive],
        box: BoundingBox,
        drawing_diag: float,
        keyword_boxes: list[BoundingBox],
        leader_anchors: list[tuple[float, float]],
        frames: list[BoundingBox],
        structural_handles: set[str],
    ) -> tuple[float, dict[str, float | int | str]]:
        count = len(primitives)
        has_image = any(item.entity_type.upper() == "IMAGE" for item in primitives)
        relative_size = _diagonal(box) / drawing_diag
        if relative_size < self.settings.minimum_component_fraction:
            return 0.0, {"reason": "too_small"}
        if relative_size > self.settings.maximum_component_fraction and not has_image:
            return 0.0, {"reason": "too_large"}

        point_count = sum(max(2, len(item.points)) for item in primitives)
        layers = {item.layer for item in primitives}
        hinted_layer = any(_TEXT_LAYER_RE.search(item) for item in layers)
        if (
            count < self.settings.minimum_component_primitives
            and point_count < 8
            and not has_image
            and not hinted_layer
        ):
            return 0.0, {"reason": "insufficient_geometry"}
        count_score = min(1.0, math.log2(count + 1.0) / 5.0)
        point_score = min(1.0, math.log2(point_count + 1.0) / 7.0)

        # Useful text can be very small.  A soft log-space plateau rewards the
        # common 0.05%-5% sheet range without hard-coding drawing units.
        if has_image and relative_size > self.settings.maximum_component_fraction:
            size_score = max(0.25, 1.0 - 0.65 * relative_size)
        elif 0.0005 <= relative_size <= 0.055:
            size_score = 1.0
        elif relative_size < 0.0005:
            size_score = max(0.0, relative_size / 0.0005)
        else:
            size_score = max(0.0, 1.0 - (relative_size - 0.055) / 0.105)

        aspect = max(box.width, 1e-12) / max(box.height, 1e-12)
        if aspect < 0.025 or aspect > 40.0:
            return 0.0, {"reason": "degenerate_aspect", "aspect": aspect}
        if (
            (aspect < 0.12 or aspect > 8.33)
            and count <= 3
            and point_count < 16
        ):
            return 0.0, {"reason": "sparse_degenerate_shape", "aspect": aspect}
        if 0.15 <= aspect <= 15.0:
            aspect_score = 1.0
        elif 0.05 <= aspect < 0.15:
            # Avoid a hard cliff at the narrow-text boundary.  Isolated die
            # rails and punch slots often sit just above aspect 0.08 and used
            # to receive the same score as a compact glyph.
            aspect_score = 0.25 + 0.75 * ((aspect - 0.05) / 0.10)
        elif 15.0 < aspect <= 30.0:
            aspect_score = 0.25 + 0.75 * ((30.0 - aspect) / 15.0)
        else:
            aspect_score = 0.25
        source_bonus = 0.08 if len({item.entity_type for item in primitives}) <= 4 else 0.0
        image_bonus = 0.28 if has_image else 0.0
        layer_bonus = 0.38 if hinted_layer else 0.0

        expanded_handles = {
            str(item.metadata.get("expanded_from_insert", ""))
            for item in primitives
            if item.metadata.get("expanded_from_insert")
        }
        structural_child = bool(expanded_handles) and expanded_handles.issubset(
            structural_handles
        )

        context_score = self._context_proximity(box, keyword_boxes, drawing_diag)
        leader_score, leader_anchor_index = self._anchor_evidence(
            box, leader_anchors, drawing_diag
        )
        containing_frames = [
            index for index, frame in enumerate(frames) if _containment(box, frame) > 0.99
        ]
        frame_index = containing_frames[0] if containing_frames else -1
        frame_score = (
            0.08
            if not structural_child
            and frame_index >= 0
            else 0.0
        )
        structural_penalty = 0.24 if structural_child and not hinted_layer else 0.0

        # Geometry evidence is deliberately capped below one.  OCR confidence
        # later contributes the semantic evidence and rejects part contours.
        score = (
            0.20 * count_score
            + 0.16 * point_score
            + 0.18 * size_score
            + 0.08 * aspect_score
            + source_bonus
            + image_bonus
            + layer_bonus
            + 0.27 * context_score
            + 0.23 * leader_score
            + frame_score
            - structural_penalty
        )
        score = min(1.0, score)
        return score, {
            "primitive_count": count,
            "point_count": point_count,
            "relative_size": round(relative_size, 8),
            "aspect": round(aspect, 5),
            "text_layer": int(hinted_layer),
            "keyword_proximity": round(context_score, 5),
            "leader_proximity": round(leader_score, 5),
            "leader_anchor_index": leader_anchor_index,
            "frame_count": len(frames),
            "frame_index": frame_index,
            "contains_image": int(has_image),
            "structural_insert_child": int(structural_child),
            "structural_frame_count": len(structural_handles),
        }

    @staticmethod
    def _context_proximity(
        box: BoundingBox, keyword_boxes: list[BoundingBox], drawing_diag: float
    ) -> float:
        if not keyword_boxes:
            return 0.0
        distance = min(_box_gap(box, keyword) for keyword in keyword_boxes)
        return math.exp(-distance / max(drawing_diag * 0.035, 1e-12))

    @staticmethod
    def _anchor_evidence(
        box: BoundingBox, anchors: list[tuple[float, float]], drawing_diag: float
    ) -> tuple[float, int]:
        if not anchors:
            return 0.0, -1
        cx, cy = box.center
        distances = [math.hypot(cx - x, cy - y) for x, y in anchors]
        anchor_index = min(range(len(distances)), key=distances.__getitem__)
        return (
            math.exp(
                -distances[anchor_index] / max(drawing_diag * 0.018, 1e-12)
            ),
            anchor_index,
        )

    @staticmethod
    def _leader_anchors(
        leaders: list[GeometryPrimitive],
        keyword_boxes: list[BoundingBox],
        drawing_diag: float,
    ) -> list[tuple[float, float]]:
        # Dimension leaders are abundant on production drawings and are not
        # text evidence by themselves.  Only a leader whose annotation-side
        # endpoint is locally associated with an engraving instruction may
        # promote its opposite (arrow) endpoint.
        if not keyword_boxes:
            return []
        association_limit = max(drawing_diag * 0.04, 1e-12)
        associations: list[tuple[float, tuple[float, float]]] = []
        # Associate at most the nearest leader with each concrete instruction.
        # This prevents adjacent dimension leaders from inheriting the note's
        # semantics merely because they lie in the same part view.
        for keyword_box in keyword_boxes:
            best: tuple[float, tuple[float, float]] | None = None
            for leader in leaders:
                if not leader.points:
                    continue
                first, last = leader.points[0], leader.points[-1]
                if leader.entity_type.upper() == "LEADER":
                    # DXF LEADER vertex order is normative: the first vertex
                    # is the arrowhead and the last is the annotation side.
                    item = (_point_box_gap(last, keyword_box), first)
                else:
                    first_gap = _point_box_gap(first, keyword_box)
                    last_gap = _point_box_gap(last, keyword_box)
                    if first_gap < last_gap:
                        item = (first_gap, last)
                    else:
                        item = (last_gap, first)
                if best is None or item[0] < best[0]:
                    best = item
            if best is not None and best[0] <= association_limit:
                associations.append(best)

        anchors: list[tuple[float, float]] = []
        seen: set[tuple[int, int]] = set()
        for _gap, anchor in associations:
            key = (round(anchor[0] * 1_000_000), round(anchor[1] * 1_000_000))
            if key not in seen:
                seen.add(key)
                anchors.append(anchor)
        return anchors

    @staticmethod
    def _structural_insert_handles(
        inserts: list[GeometryPrimitive], drawing_box: BoundingBox
    ) -> set[str]:
        """Find repeated large sheet/title-block INSERT instances.

        Three or more frame-sized instances of the same block are treated as
        layout structure.  Their generic descendants are still retained for
        rendering, but repeated title-note text no longer supplies global OCR
        evidence and their geometry receives a conservative score penalty.
        """

        if drawing_box.area <= 0.0:
            return set()
        groups: dict[str, list[GeometryPrimitive]] = defaultdict(list)
        for item in inserts:
            area_fraction = item.bbox.area / drawing_box.area
            aspect = item.bbox.width / max(item.bbox.height, 1e-12)
            block_name = str(item.metadata.get("block_name", "")).strip().casefold()
            if (
                block_name
                and 0.003 <= area_fraction <= 0.55
                and 0.35 <= aspect <= 3.2
            ):
                groups[block_name].append(item)
        return {
            str(item.entity_id)
            for values in groups.values()
            if len(values) >= 3
            for item in values
        }

    @staticmethod
    def _drawing_frames(
        inserts: list[GeometryPrimitive], drawing_box: BoundingBox
    ) -> list[BoundingBox]:
        if drawing_box.area <= 0:
            return []
        possible = [
            item.bbox
            for item in inserts
            if 0.003 <= item.bbox.area / drawing_box.area <= 0.55
            and 0.35 <= item.bbox.width / max(item.bbox.height, 1e-12) <= 3.2
        ]
        selected: list[BoundingBox] = []
        for box in sorted(possible, key=lambda item: item.area, reverse=True):
            if any(_containment(box, current) > 0.92 for current in selected):
                continue
            selected.append(box)
        return selected if len(selected) >= 2 else []

    @staticmethod
    def _estimate_rotation(primitives: list[GeometryPrimitive]) -> float:
        angles: list[float] = []
        weights: list[float] = []
        for primitive in primitives:
            for start, end in zip(primitive.points, primitive.points[1:]):
                dx, dy = end[0] - start[0], end[1] - start[1]
                length = math.hypot(dx, dy)
                if length <= 1e-12:
                    continue
                angles.append(math.degrees(math.atan2(dy, dx)) % 180.0)
                weights.append(length)
        if not angles:
            return 0.0
        # Circular mean on doubled angles handles the 0° == 180° symmetry.
        x = sum(
            weight * math.cos(math.radians(angle * 2))
            for angle, weight in zip(angles, weights)
        )
        y = sum(
            weight * math.sin(math.radians(angle * 2))
            for angle, weight in zip(angles, weights)
        )
        return (math.degrees(math.atan2(y, x)) / 2.0) % 180.0

    def _merge_aligned_fragments(
        self, candidates: list[CandidateRegion], drawing_diag: float
    ) -> list[CandidateRegion]:
        if len(candidates) < 2:
            return candidates

        # Thin rectangular carriers around engraved labels are not glyphs.
        # Removing only low-complexity containers before line construction
        # prevents their large bbox from swallowing the actual characters.
        containers: set[int] = set()
        linear_types = {"LINE", "LWPOLYLINE", "POLYLINE"}
        for outer_index, outer in enumerate(candidates):
            if not set(outer.source_types).issubset(linear_types):
                continue
            if int(outer.debug.get("text_layer", 0)) == 1:
                continue
            if int(outer.debug.get("primitive_count", len(outer.primitive_ids))) > 32:
                continue
            outer_aspect = max(outer.bbox.width, outer.bbox.height) / max(
                min(outer.bbox.width, outer.bbox.height), 1e-12
            )
            if outer_aspect < 3.0:
                continue
            contained = [
                item
                for inner_index, item in enumerate(candidates)
                if inner_index != outer_index
                and item.bbox.area > 0.0
                and item.bbox.area < outer.bbox.area * 0.5
                and _containment(item.bbox, outer.bbox) >= 0.90
            ]
            if len(contained) < 2:
                continue
            inner_box = BoundingBox.union(item.bbox for item in contained)
            if inner_box.area > 0.0 and outer.bbox.area >= inner_box.area * 3.0:
                containers.add(outer_index)
        if containers:
            candidates = [
                item for index, item in enumerate(candidates) if index not in containers
            ]
            if len(candidates) < 2:
                return candidates

        union = _UnionFind(len(candidates))
        for left_index, left in enumerate(candidates):
            for right_index in range(left_index + 1, len(candidates)):
                right = candidates[right_index]
                if set(map(_safe_layer_name, left.layers)) != set(
                    map(_safe_layer_name, right.layers)
                ):
                    continue
                # Even an unusual carrier that escaped the pre-pass must not
                # be joined to a much smaller component it encloses.
                if (
                    _containment(left.bbox, right.bbox) >= 0.90
                    and right.bbox.area >= left.bbox.area * 3.0
                ) or (
                    _containment(right.bbox, left.bbox) >= 0.90
                    and left.bbox.area >= right.bbox.area * 3.0
                ):
                    continue
                lh, rh = max(left.bbox.height, 1e-12), max(right.bbox.height, 1e-12)
                lw, rw = max(left.bbox.width, 1e-12), max(right.bbox.width, 1e-12)
                height_ratio = max(lh, rh) / min(lh, rh)
                width_ratio = max(lw, rw) / min(lw, rw)
                horizontal_gap = max(
                    left.bbox.min_x - right.bbox.max_x,
                    right.bbox.min_x - left.bbox.max_x,
                    0.0,
                )
                vertical_gap = max(
                    left.bbox.min_y - right.bbox.max_y,
                    right.bbox.min_y - left.bbox.max_y,
                    0.0,
                )
                vertical_overlap = min(left.bbox.max_y, right.bbox.max_y) - max(
                    left.bbox.min_y, right.bbox.min_y
                )
                horizontal_overlap = min(left.bbox.max_x, right.bbox.max_x) - max(
                    left.bbox.min_x, right.bbox.min_x
                )
                line_context = max(
                    float(left.debug.get("leader_proximity", 0.0)),
                    float(right.debug.get("leader_proximity", 0.0)),
                ) >= 0.08 or max(
                    float(left.debug.get("keyword_proximity", 0.0)),
                    float(right.debug.get("keyword_proximity", 0.0)),
                ) >= 0.45
                line_gap_factor = 3.0 if line_context else 1.6
                same_line = (
                    height_ratio <= 2.4
                    and width_ratio <= 8.0
                    and vertical_overlap >= 0.25 * min(lh, rh)
                    and horizontal_gap <= line_gap_factor * max(lh, rh)
                )
                # Vertical outline text is common on die drawings.  Its
                # characters, dots and narrow strokes often arrive as
                # separate components on an otherwise generic layer.  Layer
                # names alone therefore cannot be the gate.  A nearby leader
                # endpoint or engraving keyword is equally useful evidence.
                # Horizontal overlap (rather than a width ratio) deliberately
                # lets a narrow punctuation/stem join full-width glyphs.
                text_layer = _TEXT_LAYER_RE.search(" ".join(left.layers)) is not None
                vertical_context = (
                    text_layer
                    or max(
                        float(left.debug.get("leader_proximity", 0.0)),
                        float(right.debug.get("leader_proximity", 0.0)),
                    )
                    >= 0.12
                    or max(
                        float(left.debug.get("keyword_proximity", 0.0)),
                        float(right.debug.get("keyword_proximity", 0.0)),
                    )
                    >= 0.45
                )
                center_delta = abs(left.bbox.center[0] - right.bbox.center[0])
                narrow_limit = 0.35 if text_layer else 0.12
                narrow_fragment = (
                    min(lw, rw) / max(lw, rw) <= narrow_limit
                    and horizontal_overlap >= 0.80 * min(lw, rw)
                    and center_delta <= 0.25 * max(lw, rw)
                )
                regular_column = width_ratio <= 2.4
                generic_glyph_scale = max(lw, rw) <= drawing_diag * 0.015
                vertical_gap_limit = (
                    1.5 * max(lh, rh)
                    if narrow_fragment
                    else (5.5 if vertical_context and not text_layer else 1.5)
                    * min(lw, rw)
                )
                stacked = (
                    horizontal_overlap >= 0.45 * min(lw, rw)
                    and center_delta <= 0.60 * max(lw, rw)
                    and (regular_column or narrow_fragment)
                    and (text_layer or generic_glyph_scale)
                    and vertical_gap <= vertical_gap_limit
                    and vertical_context
                )
                if same_line or stacked:
                    merged_box = BoundingBox.union((left.bbox, right.bbox))
                    if _diagonal(merged_box) <= (
                        drawing_diag * self.settings.maximum_component_fraction
                    ):
                        union.union(left_index, right_index)

        groups: dict[int, list[int]] = defaultdict(list)
        for index in range(len(candidates)):
            groups[union.find(index)].append(index)
        merged: list[CandidateRegion] = []
        for group in groups.values():
            items = [candidates[index] for index in group]
            if len(items) == 1:
                merged.append(items[0])
                continue
            merged.append(
                CandidateRegion(
                    candidate_id="pending",
                    bbox=BoundingBox.union(item.bbox for item in items),
                    primitive_ids=sorted(
                        {primitive_id for item in items for primitive_id in item.primitive_ids}
                    ),
                    source_types=sorted({kind for item in items for kind in item.source_types}),
                    layers=sorted({layer for item in items for layer in item.layers}),
                    rotation_degrees=median(item.rotation_degrees for item in items),
                    geometry_score=min(
                        1.0, max(item.geometry_score for item in items) + 0.04
                    ),
                    debug={
                        "merged_fragments": len(items),
                        "primitive_count": sum(len(item.primitive_ids) for item in items),
                        "text_layer": max(
                            int(item.debug.get("text_layer", 0)) for item in items
                        ),
                        "keyword_proximity": max(
                            float(item.debug.get("keyword_proximity", 0.0)) for item in items
                        ),
                        "leader_proximity": max(
                            float(item.debug.get("leader_proximity", 0.0)) for item in items
                        ),
                        "leader_anchor_index": max(
                            items,
                            key=lambda item: float(
                                item.debug.get("leader_proximity", 0.0)
                            ),
                        ).debug.get("leader_anchor_index", -1),
                        "frame_index": (
                            next(iter({int(item.debug.get("frame_index", -1)) for item in items}))
                            if len({int(item.debug.get("frame_index", -1)) for item in items})
                            == 1
                            else -1
                        ),
                        "frame_count": max(
                            int(item.debug.get("frame_count", 0)) for item in items
                        ),
                        "structural_frame_count": max(
                            int(item.debug.get("structural_frame_count", 0))
                            for item in items
                        ),
                    },
                )
            )
        return self._merge_repeated_lines(merged, drawing_diag)

    def _merge_repeated_lines(
        self, candidates: list[CandidateRegion], drawing_diag: float
    ) -> list[CandidateRegion]:
        """Combine a compact stack of repeated text-like rows into MTEXT."""

        if len(candidates) < 4:
            return candidates
        eligible = [
            index
            for index, item in enumerate(candidates)
            if int(item.debug.get("merged_fragments", 0)) >= 2
            and item.bbox.width / max(item.bbox.height, 1e-12) >= 1.5
        ]
        if len(eligible) < 4:
            return candidates

        union = _UnionFind(len(candidates))
        for position, left_index in enumerate(eligible):
            left = candidates[left_index]
            for right_index in eligible[position + 1 :]:
                right = candidates[right_index]
                if set(map(_safe_layer_name, left.layers)) != set(
                    map(_safe_layer_name, right.layers)
                ):
                    continue
                lw, rw = max(left.bbox.width, 1e-12), max(right.bbox.width, 1e-12)
                lh, rh = max(left.bbox.height, 1e-12), max(right.bbox.height, 1e-12)
                if max(lw, rw) / min(lw, rw) > 1.6:
                    continue
                if max(lh, rh) / min(lh, rh) > 1.6:
                    continue
                x_overlap = min(left.bbox.max_x, right.bbox.max_x) - max(
                    left.bbox.min_x, right.bbox.min_x
                )
                if x_overlap < 0.65 * max(lw, rw):
                    continue
                vertical_gap = max(
                    left.bbox.min_y - right.bbox.max_y,
                    right.bbox.min_y - left.bbox.max_y,
                    0.0,
                )
                if vertical_gap > 7.0 * max(lh, rh):
                    continue
                combined_box = BoundingBox.union((left.bbox, right.bbox))
                if _diagonal(combined_box) <= (
                    drawing_diag * self.settings.maximum_component_fraction
                ):
                    union.union(left_index, right_index)

        groups: dict[int, list[int]] = defaultdict(list)
        for index in range(len(candidates)):
            groups[union.find(index)].append(index)

        result: list[CandidateRegion] = []
        for indices in groups.values():
            items = [candidates[index] for index in indices]
            if len(items) < 4:
                result.extend(items)
                continue
            source_types = {value for item in items for value in item.source_types}
            primitive_total = sum(len(item.primitive_ids) for item in items)
            # Repeated rails and table hatching can also form aligned rows.
            # Genuine exploded glyph rows in the supplied engineering set mix
            # curve/line primitive kinds and remain well below this ceiling;
            # single-kind or multi-thousand-primitive groups are mechanical.
            has_semantic_context = any(
                int(item.debug.get("text_layer", 0)) == 1
                or float(item.debug.get("leader_proximity", 0.0)) >= 0.12
                for item in items
            )
            if (
                len(source_types) < 2
                or primitive_total > 1500
                or (not has_semantic_context and primitive_total < 100)
            ):
                result.extend(items)
                continue
            result.append(
                CandidateRegion(
                    candidate_id="pending",
                    bbox=BoundingBox.union(item.bbox for item in items),
                    primitive_ids=sorted(
                        {value for item in items for value in item.primitive_ids}
                    ),
                    source_types=sorted(source_types),
                    layers=sorted({value for item in items for value in item.layers}),
                    rotation_degrees=median(item.rotation_degrees for item in items),
                    geometry_score=min(
                        1.0, max(item.geometry_score for item in items) + 0.12
                    ),
                    debug={
                        "merged_fragments": sum(
                            int(item.debug.get("merged_fragments", 1)) for item in items
                        ),
                        "multiline_rows": len(items),
                        "text_pattern": 1,
                        "primitive_count": primitive_total,
                        "text_layer": max(
                            int(item.debug.get("text_layer", 0)) for item in items
                        ),
                        "keyword_proximity": max(
                            float(item.debug.get("keyword_proximity", 0.0))
                            for item in items
                        ),
                        "leader_proximity": max(
                            float(item.debug.get("leader_proximity", 0.0))
                            for item in items
                        ),
                        "leader_anchor_index": max(
                            items,
                            key=lambda item: float(
                                item.debug.get("leader_proximity", 0.0)
                            ),
                        ).debug.get("leader_anchor_index", -1),
                        "frame_index": (
                            next(iter({int(item.debug.get("frame_index", -1)) for item in items}))
                            if len({int(item.debug.get("frame_index", -1)) for item in items})
                            == 1
                            else -1
                        ),
                        "frame_count": max(
                            int(item.debug.get("frame_count", 0)) for item in items
                        ),
                        "structural_frame_count": max(
                            int(item.debug.get("structural_frame_count", 0))
                            for item in items
                        ),
                    },
                )
            )
        return result

    def _non_maximum_suppression(
        self, candidates: list[CandidateRegion]
    ) -> list[CandidateRegion]:
        selected: list[CandidateRegion] = []
        for candidate in candidates:
            duplicate = False
            for current in selected:
                if _containment(candidate.bbox, current.bbox) >= self.settings.nms_containment:
                    duplicate = True
                    break
                if (
                    _containment(current.bbox, candidate.bbox)
                    >= self.settings.nms_containment
                    and candidate.bbox.area >= current.bbox.area * 3.0
                ):
                    duplicate = True
                    break
            if not duplicate:
                selected.append(candidate)
        return selected
