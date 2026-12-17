"""版本化的碎块选择与驱动计划预览, 不把用户的实时选择当成目标"""

import math
from itertools import pairwise

from bpy_extras.anim_utils import action_get_channelbag_for_slot
from mathutils import Vector

from ..common import asset, drivers, impulse, rigidbody, shards
from ..domain.intent import force_fields
from ..tools.Drivers.api import add_driver, compile_assets, make_driver
from ..tools.MeshFracture.api import merge_shards, split_shards
from ..tools.Physics.api import pin_shards, unpin_shards

EDITORS = {"pin": pin_shards, "unpin": unpin_shards}


def targets(roots, edit):
    """按碎块引用解析编辑目标, 引用必须属于当前版本且只涉及一个资产

    roots 资产根集合序列
    edit 含 operation 与 fragments 的编辑描述
    返回 (资产根集合, 碎块列表)
    """
    mapping = {
        asset.fragment_ref(root, obj): (root, obj)
        for root in roots
        for obj in asset.shards_of(root)
    }
    refs = edit["fragments"]
    if not refs or any(ref not in mapping for ref in refs):
        raise ValueError("Expired or unknown fragment reference")
    found = [mapping[ref] for ref in refs]
    owners = {root for root, _ in found}
    if len(owners) != 1:
        raise ValueError("Edit one asset at a time")
    root = found[0][0]
    if edit["operation"] == "merge" and not 2 <= len(found) < len(asset.shards_of(root)):
        raise ValueError("Merge at least two fragments and leave at least two in the result")
    return root, [obj for _, obj in found]


def apply(context, roots, edit):
    """只在未发布的独立候选中编辑, 生成前后成员对应便于核查"""
    _, items = targets(roots, edit)
    operation = edit["operation"]
    if operation in EDITORS:
        EDITORS[operation](items)
        if not all(shards.is_pinned(obj) == (operation == "pin") for obj in items):
            raise ValueError("Pin state mismatch")
        return
    function = split_shards if operation == "split" else merge_shards
    result = function(context, items)
    if not result.created or result.affected != len(edit["fragments"]):
        raise ValueError("Not all selected fragments were edited")


def can_bind(obj):
    """筛掉资产内部对象和不可编辑的外链, 动画与修改器不妨碍作为碰撞体求值"""
    return (
        obj.type in {"MESH", "CURVE", "EMPTY"}
        and not obj.library
        and obj.is_editable
        and not shards.asset_of(obj)
        and not asset.roots_of_source(obj)
        and (obj.type != "MESH" or bool(obj.data.polygons))
    )


def inventory(scene, reference):
    """保留禁用的角色, 便于在派生版本中按原引用重新启用"""
    rows = []
    for obj in drivers.all_drivers(scene):
        role = drivers.role_of(obj)
        settings = getattr(obj, drivers.ATTRIBUTE)
        rows.append(
            {
                "object_ref": reference(obj.name),
                "label": obj.name,
                "role": role,
                "enabled": settings.enabled,
                "params": {k: getattr(settings, k) for k in force_fields(role) if k != "enabled"},
                "digest": drivers.digest([drivers.snapshot(obj)]) if settings.enabled else None,
            }
        )
    return rows


def _prepare_motion(obj, spec):
    """只在隔离副本写入明确指定的独立物体, 不向上游骨架或共享动作写关键帧"""
    if (
        obj.parent
        or obj.constraints
        or obj.rigid_body
        or obj.delta_location.length
        or any(obj.delta_rotation_euler)
        or tuple(obj.delta_rotation_quaternion) != (1, 0, 0, 0)
    ):
        raise ValueError(
            "Motion requires an independent mesh without constraints or delta transforms"
        )
    if obj.animation_data:
        ad = obj.animation_data
        if ad.drivers or ad.nla_tracks or (ad.action and not spec.get("replace_motion")):
            raise ValueError(
                "Existing action requires replace_motion, NLA and drivers cannot be replaced"
            )
        obj.animation_data_clear()


def _motion(obj, spec):
    """为独立碰撞体写入线性关键帧动作, 并在写入后回读核对

    obj 目标物体
    spec 含 motion 关键帧列表的驱动描述
    返回 无
    """
    _prepare_motion(obj, spec)
    keys = spec["motion"]
    if any(a["frame"] >= b["frame"] for a, b in pairwise(keys)):
        raise ValueError("Motion frames must strictly increase")
    rotate = "rotation" in keys[0]
    if any(("rotation" in k) != rotate for k in keys):
        raise ValueError("Supply XYZ radians at every key or none")
    if rotate:
        obj.rotation_mode = "XYZ"
    for k in keys:
        obj.location = k["location"]
        obj.keyframe_insert(data_path="location", frame=k["frame"])
        if rotate:
            obj.rotation_euler = k["rotation"]
            obj.keyframe_insert(data_path="rotation_euler", frame=k["frame"])
    ad = obj.animation_data
    for curve in action_get_channelbag_for_slot(ad.action, ad.action_slot).fcurves:
        for point in curve.keyframe_points:
            point.interpolation = "LINEAR"
        curve.update()


def check_motion(obj, keys):
    """比较落盘动作的实际通道与请求, 不用计划参数代替回读"""
    ad = obj.animation_data
    bag = action_get_channelbag_for_slot(ad.action, ad.action_slot)
    channels = {"location": "location"}
    if "rotation" in keys[0]:
        channels["rotation_euler"] = "rotation"
    for path, field in channels.items():
        for axis in range(3):
            curve = bag.fcurves.find(path, index=axis)
            if not curve or len(curve.keyframe_points) != len(keys):
                raise ValueError("Missing motion channel")
            for point, k in zip(curve.keyframe_points, keys, strict=True):
                if (
                    point.co.x != k["frame"]
                    or point.interpolation != "LINEAR"
                    or not math.isclose(
                        curve.evaluate(k["frame"]), k[field][axis], abs_tol=1e-5, rel_tol=1e-6
                    )
                ):
                    raise ValueError(f"Motion mismatch at {k['frame']}")


def _new_force(context, spec, start):
    """按创建参数在场景中新建空物体, 曲线或弹道类驱动器

    context Blender 上下文
    spec 驱动描述
    start 模拟起始帧
    返回 新建的驱动物体
    """
    role = spec["role"]
    if "points" in spec:
        if role not in drivers.PATH_ROLES or {"location", "axis", "radius"} & spec.keys():
            raise ValueError("World points require a curve or projectile without a transform")
        points = spec["points"]
        if any((Vector(a) - Vector(b)).length < 1e-6 for a, b in pairwise(points)):
            raise ValueError("Degenerate curve segment")
        obj = add_driver(context, drivers.CURVE_FLOW, location=(0, 0, 0), frame=start + 1)
        obj.data.splines.clear()
        spline = obj.data.splines.new("POLY")
        spline.points.add(len(points) - 1)
        for pt, co in zip(spline.points, points, strict=True):
            pt.co = (*co, 1)
        return make_driver(obj, role)
    if role in {drivers.COLLIDER, drivers.CURVE_FLOW} or "location" not in spec:
        raise ValueError(
            "Supply object_ref for a collider, points for a curve, location for an empty"
        )
    obj = add_driver(context, role, location=spec["location"], frame=start + 1)
    if "radius" in spec:
        if role == drivers.PROJECTILE:
            raise ValueError("Use entry_radius, channel_radius and exit_radius")
        obj.empty_display_size = spec["radius"]
    if "axis" in spec:
        axis = Vector(spec["axis"])
        if axis.length < 1e-6:
            raise ValueError("Zero direction")
        obj.rotation_euler = axis.to_track_quat("Z", "Y").to_euler()
    return obj


def _bind(obj, spec, sources):
    """把已有场景物体角色绑定为指定驱动并核对适用范围

    obj 已有物体或 None
    spec 驱动描述
    sources 本次破碎源物体名称集合
    返回 写入角色参数后的物体
    """
    if obj is None or not can_bind(obj) or obj.name in sources:
        raise ValueError("Invalid driver reference or overlapping fracture target")
    if {"axis", "points", "location", "radius"} & spec.keys():
        raise ValueError("Existing objects retain their transforms, use motion for collider keys")
    role = spec["role"]
    if drivers.role_of(obj) not in {drivers.NONE, role}:
        raise ValueError("Cannot change the role of an existing driver")
    if role == drivers.COLLIDER and (obj.type != "MESH" or obj.rigid_body):
        raise ValueError("Use a mesh without an existing rigid body")
    if role == drivers.PROJECTILE and obj.type not in {"CURVE", "EMPTY"}:
        raise ValueError("Projectile requires an empty or curve")
    if role == drivers.CURVE_FLOW and obj.type != "CURVE":
        raise ValueError("Curve required")
    if role not in {*drivers.PATH_ROLES, drivers.COLLIDER} and obj.type != "EMPTY":
        raise ValueError("Empty required")
    return make_driver(obj, role)


def configure(context, specs, reference, sources, start, end):
    """先解析全部快照引用, 不允许同一对象在一个计划中被重复修改"""
    candidates = {reference(o.name): o for o in context.view_layer.objects}
    touched = set()
    motions = {}
    for spec in specs:
        role = spec["role"]
        params = spec.get("params", {})
        if invalid := params.keys() - set(force_fields(role)):
            raise ValueError(f"{role}: invalid fields {sorted(invalid)}")
        if "frame" in params and not start <= params["frame"] < end:
            raise ValueError("Event must start within the simulation before its end")
        if "object_ref" in spec:
            obj = _bind(candidates.get(spec["object_ref"]), spec, sources)
        else:
            obj = _new_force(context, spec, start)
        if obj.name in touched:
            raise ValueError("Duplicate driver target")
        touched.add(obj.name)
        if "motion" in spec or "replace_motion" in spec:
            if role != drivers.COLLIDER or "motion" not in spec:
                raise ValueError("Only a collider can receive motion keys")
            _motion(obj, spec)
            motions[obj.name] = spec["motion"]
            check_motion(obj, spec["motion"])
        drivers.DRIVER_SCHEMA.write(getattr(obj, drivers.ATTRIBUTE), params)
    if specs:
        context.scene.frame_set(context.scene.frame_current)
        context.view_layer.update()
    return motions


def predict(context, roots, simulation):
    """时间参数从生效配方取得, 不从 GUI 面板回退"""
    timing = impulse.Timing(
        frame_start=simulation.get("frame_start", 0),
        dt=rigidbody.frame_seconds(context.scene, simulation.get("time_scale", 1.0)),
    )
    dynamic = [
        obj.name
        for obj in drivers.driver_objects(context.scene)
        if drivers.role_of(obj) == drivers.COLLIDER
    ]
    rows = []
    for root, compiled in zip(roots, compile_assets(context, roots, timing=timing), strict=True):
        plans = [compiled.plan.shards[info.key] for info in compiled.infos]
        events = [event.frame for plan in plans for event in plan.events]

        # 末帧交接没有后续求解步, 仅列入排期
        def effective(frame):
            """判断事件帧是否在有效求解窗口内, 末帧交接不计入有效位移

            frame 事件帧号
            返回 有效为真
            """
            return timing.frame_start <= frame < simulation.get("frame_end", 90)

        affected = sum(any(effective(e.frame) for e in plan.events) for plan in plans)
        rows.append(
            {
                "asset_ref": shards.asset_of(root),
                "scheduled_total": sum(bool(p.events) for p in plans),
                "outside_window_events": sum(not effective(f) for f in events),
                "shards": len(plans),
                "affected": None if dynamic else affected,
                "scheduled_affected": affected,
                "first_event": min(events, default=None),
                "last_event": max(events, default=None),
            }
        )
    return {
        "prediction": rows,
        "coverage": "requires_bake" if dynamic else "scheduled_only",
        "dynamic_colliders": dynamic,
        "dt": float(timing.dt),
        "frame_start": timing.frame_start,
        "frame_end": simulation.get("frame_end", 90),
        "baked": False,
    }
