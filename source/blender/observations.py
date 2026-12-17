"""Blender 实测插件: 在指定帧读取求值结果, 临时网格只存在于采集作用域"""

import hashlib
import json
import math
from array import array
from dataclasses import dataclass

from mathutils import Vector

from ..common import asset, drivers, geometry, shards
from ..common.blender_context import evaluated_mesh, mesh_edit
from ..common.status import CURRENT, body_matches, keyframe_issues, simulation_status
from ..domain.evidence import Fact, Probe


@dataclass(frozen=True)
class Scope:
    context: object
    root: object


def object_state(obj):
    """保护源和非目标的原始数据, 空间与材质名称也纳入比较"""
    return {
        "type": obj.type,
        "matrix": [v for row in obj.matrix_world for v in row],
        "mesh": geometry.geometry_digest(obj.data) if obj.type == "MESH" else None,
        "materials": [slot.material.name if slot.material else None for slot in obj.material_slots],
        "hidden": [obj.hide_viewport, obj.hide_render, obj.hide_get()],
    }


def fragment_ref(root, obj):
    """碎块引用绑定到交付版本, 不允许重切后复用旧路径"""
    key = (asset.revision(root), shards.asset_of(root), shards.path_of(obj))
    return hashlib.sha256(repr(key).encode()).hexdigest()


def _fragment(obj, graph):
    """按求值后的世界坐标检查无面网格和非有限坐标"""
    with evaluated_mesh(obj, graph) as (evaluated, mesh):
        matrix = evaluated.matrix_world.copy()
        valid = bool(mesh and mesh.polygons and mesh.vertices)
        finite = valid and all(
            math.isfinite(v) for vertex in mesh.vertices for v in matrix @ vertex.co
        )
        # 开放部件仍可用作薄壳, 对它们不编造体积
        volume = None
        open_edges = None
        if finite:
            with mesh_edit(mesh) as bm:
                open_edges = sum(not edge.is_manifold for edge in bm.edges)
                if not open_edges and not geometry.is_not_closed(bm):
                    volume = bm.calc_volume(signed=False) * abs(matrix.to_3x3().determinant())
        return {
            "volume_bu3": volume,
            "non_manifold_edges": open_edges,
            "world_bounds": [list(matrix @ Vector(c)) for c in evaluated.bound_box]
            if finite
            else None,
            "path": list(shards.path_of(obj)),
            "name": obj.name,
            "faces": len(mesh.polygons) if mesh else 0,
            "triangles": sum(p.loop_total - 2 for p in mesh.polygons) if mesh else 0,
            "valid": finite,
            "geometry": geometry.geometry_digest(mesh) if valid else None,
        }


def fragments(scope):
    """统计当前版本内的最终碎块, 不把调试点、父物体计入分母"""
    graph = scope.context.evaluated_depsgraph_get()
    rows = [
        {
            **_fragment(obj, graph),
            "fragment_ref": fragment_ref(scope.root, obj),
            "pinned": shards.is_pinned(obj),
        }
        for obj in asset.shards_of(scope.root)
    ]
    n = len(rows)
    valid = sum(row["valid"] for row in rows)
    closed = [row["volume_bu3"] for row in rows if row["volume_bu3"] is not None]
    # 集合本身始终检查一次, 零个对象也应明确判为数量不合格
    return {
        "valid_fragments": Fact(valid, 1, 1),
        "invalid_fragments": Fact(n - valid, n, n),
        "triangles": Fact(sum(row["triangles"] for row in rows), n, n),
        "closed_volume": Fact(sum(closed) if closed else None, len(closed), n, "BU³"),
    }, rows


def bodies(scope):
    rows = []
    pieces = asset.shards_of(scope.root)
    for obj, matches in zip(
        pieces, body_matches(scope.root, pieces, scope.context.scene), strict=True
    ):
        body = obj.rigid_body
        mass = body.mass if body else None
        valid = matches and mass is not None and math.isfinite(mass) and mass > 0
        rows.append(
            {
                "name": obj.name,
                "valid": valid,
                "settings_match": matches,
                "mass_kg": mass if mass is not None and math.isfinite(mass) else None,
                "shape": body.collision_shape if body else None,
            }
        )
    n = len(rows)
    return {"invalid_bodies": Fact(sum(not r["valid"] for r in rows), n, n)}, rows


def scheduled(record):
    return json.loads(record["scheduled_json"]) if "scheduled_json" in record else None


def contacts(record):
    """缺少事件记录的旧烘焙保持未知, 不能推断为零次接触"""
    return json.loads(record["contacts_json"]) if "contacts_json" in record else None


def playback(scope):
    """从实际播放变换独立计算运动, 不能把烘焙时的统计当作回放结果"""
    scene = scope.context.scene
    record = asset.sim_record(scope.root)
    if issues := keyframe_issues(scope.root) or drivers.collider_issues(scope.context, record):
        return {"motion_matches": Fact(False, 1, 1, "bool")}, {"issues": issues}
    pieces = asset.shards_of(scope.root)
    first, last = record["frame_start"], record["frame_end"]
    if not pieces or last <= first or last - first > 10000:
        return {"motion_matches": Fact(None, 0, len(pieces), "bool")}, []
    old = scene.frame_current, scene.frame_subframe
    starts = []
    anchored = set(record.get("anchored", ()))
    rows = [
        {
            "name": p.name,
            "path": list(shards.path_of(p)),
            "first_move": None,
            "anchored": i in anchored,
            "peak_distance": 0.0,
            "peak_angle": 0.0,
        }
        for i, p in enumerate(pieces)
    ]
    events = contacts(record)
    by_path = {tuple(event["path"]): event for event in events or ()}
    planned = scheduled(record)
    sources = {}
    for event in planned or ():
        sources.setdefault(tuple(event["path"]), []).append(event)
    for row in rows:
        row["contact"] = by_path.get(tuple(row["path"]))
        row["scheduled"] = sources.get(tuple(row["path"]), []) if planned is not None else None
    tracks = hashlib.sha256()
    try:
        for frame in range(first, last + 1):
            scene.frame_set(frame)
            graph = scope.context.evaluated_depsgraph_get()
            for index, piece in enumerate(pieces):
                world = piece.evaluated_get(graph).matrix_world
                tracks.update(array("f", (v for axis in world for v in axis)))
                location, rotation, _scale = world.decompose()
                if frame == first:
                    starts.append((location, rotation))
                origin, initial = starts[index]
                row = rows[index]
                distance = (location - origin).length
                angle = initial.rotation_difference(rotation).angle
                if not math.isfinite(distance + angle):
                    return {"motion_matches": Fact(None, 0, len(pieces), "bool")}, rows
                row["peak_distance"] = max(row["peak_distance"], distance)
                row["peak_angle"] = max(row["peak_angle"], angle)
                if row["first_move"] is None and max(distance, angle) > shards.STATIC_EPSILON:
                    row["first_move"] = frame
    finally:
        scene.frame_set(old[0], subframe=old[1])
    moved = sum(
        max(row["peak_distance"], row["peak_angle"]) > shards.STATIC_EPSILON for row in rows
    )
    n = len(rows) * (last - first + 1)
    stable = not any(r["anchored"] and r["first_move"] is not None for r in rows)
    current = simulation_status(scope.root, scene).state == CURRENT
    return {
        "motion_matches": Fact(current and stable and moved == record["moved"], n, n, "bool")
    }, {
        "frames": [first, last],
        "track_hash": tracks.hexdigest(),
        "contact_count": len(events) if events is not None else None,
        "contact_hash": hashlib.sha256(
            (record["contacts_json"] + record.get("scheduled_json", "")).encode()
        ).hexdigest()
        if events is not None
        else None,
        "anchored_stable": stable,
        "session": record["run"],
        "settings": asset.runs(scene).get(record["run"], {}).get("settings"),
        "moved": moved,
        "tracks": rows,
    }


GEOMETRY = Probe(
    "geometry", fragments, ("valid_fragments", "invalid_fragments", "triangles", "closed_volume")
)
BODIES = Probe("bodies", bodies, ("invalid_bodies",))
PLAYBACK = Probe("playback", playback, ("motion_matches",))
