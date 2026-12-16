"""Blender 实测插件: 在指定帧读取求值结果, 临时网格只存在于采集作用域"""

import hashlib
import math
from array import array
from dataclasses import dataclass

from bpy_extras import anim_utils
from mathutils import Vector

from ..common import asset, geometry, shards
from ..common.blender_context import evaluated_mesh, mesh_edit
from ..common.status import CURRENT, simulation_status
from ..domain.evidence import Fact, Probe


@dataclass(frozen=True)
class Scope:
    context: object
    root: object


def _buffer(digest, collection, name, kind, width=1):
    """批量读取数据写入摘要, 避免把百万顶点的坐标放进反馈消息"""
    values = array(kind, [0]) * (len(collection) * width)
    collection.foreach_get(name, values)
    digest.update(len(values).to_bytes(8))
    digest.update(values)


def geometry_digest(mesh):
    """比较顶点、拓扑、材质分配和 UV, 不使用跨进程会变化的内存地址"""
    digest = hashlib.sha256()
    _buffer(digest, mesh.vertices, "co", "f", 3)
    _buffer(digest, mesh.edges, "vertices", "i", 2)
    _buffer(digest, mesh.loops, "vertex_index", "i")
    _buffer(digest, mesh.polygons, "loop_start", "i")
    _buffer(digest, mesh.polygons, "material_index", "i")
    for layer in mesh.uv_layers:
        digest.update(layer.name.encode())
        _buffer(digest, layer.uv, "vector", "f", 2)
    return digest.hexdigest()


def object_state(obj):
    """保护源和非目标的原始数据, 空间与材质名称也纳入比较"""
    return {
        "type": obj.type,
        "matrix": [v for row in obj.matrix_world for v in row],
        "mesh": geometry_digest(obj.data) if obj.type == "MESH" else None,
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
            "geometry": geometry_digest(mesh) if valid else None,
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
    for obj in asset.shards_of(scope.root):
        body = obj.rigid_body
        mass = body.mass if body else None
        valid = mass is not None and math.isfinite(mass) and mass > 0
        rows.append(
            {
                "name": obj.name,
                "valid": valid,
                "mass_kg": mass if valid else None,
                "shape": body.collision_shape if body else None,
            }
        )
    n = len(rows)
    return {"invalid_bodies": Fact(sum(not r["valid"] for r in rows), n, n)}, rows


def _missing_sample(piece, action, first, last):
    """检查七个变换通道的每个采样时刻, 避免插值掩盖中间丢帧"""
    data = piece.animation_data
    if not data or not data.action:
        # 静止碎块有意不写曲线, 有动作的数量另与烘焙记录核对
        return None
    if data.action != action or not data.action_slot:
        return {"reason": "ACTION_SLOT_MISMATCH", "frame": first}
    bag = anim_utils.action_get_channelbag_for_slot(action, data.action_slot)
    curves = {(c.data_path, c.array_index): c for c in bag.fcurves} if bag else {}
    for path, width in (("location", 3), ("rotation_quaternion", 4)):
        for axis in range(width):
            curve = curves.get((path, axis))
            points = curve.keyframe_points if curve else ()
            bad = _first_bad_frame(points, first, last)
            if bad is not None:
                return {"reason": "INVALID_KEYFRAME", "frame": bad, "channel": path, "axis": axis}
    return None


def _first_bad_frame(points, first, last):
    """缺失、重复、偏离整数帧及非有限坐标都不能当作完整烘焙"""
    if not points:
        return first
    values = array("f", [0]) * (2 * len(points))
    points.foreach_get("co", values)
    for i in range(min(len(points), last - first + 1)):
        if values[2 * i] != first + i or not math.isfinite(values[2 * i + 1]):
            return first + i
    if len(points) != last - first + 1:
        return first + len(points)
    return None


def keyframe_issues(root):
    """独立检查动作槽归属、移动块数量和采样覆盖, 返回首个异常位置"""
    record = asset.sim_record(root)
    action = asset.sim_action(root)
    if not record or not action:
        return [{"reason": "NO_BAKE"}]
    issues = []
    slots = set()
    for piece in asset.shards_of(root):
        if issue := _missing_sample(piece, action, record["frame_start"], record["frame_end"]):
            issues.append({"name": piece.name, **issue})
        elif piece.animation_data and piece.animation_data.action:
            handle = piece.animation_data.action_slot.handle
            if handle in slots:
                issues.append({"name": piece.name, "reason": "DUPLICATE_SLOT"})
            slots.add(handle)
    if len(slots) != record["moved"]:
        issues.append({"reason": "TRACK_COUNT", "expected": record["moved"], "actual": len(slots)})
    return issues


def playback(scope):
    """从实际播放变换独立计算运动, 不能把烘焙时的统计当作回放结果"""
    scene = scope.context.scene
    record = asset.sim_record(scope.root)
    if issues := keyframe_issues(scope.root):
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
