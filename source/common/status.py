"""阶段状态 - 由资产上记录的生效配置与场景现状判定全部 5 个阶段成果, 面板显示与重跑判断共用

状态只有三种: 未完成 (NONE), 已过期 (OUTDATED, 附原因), 输入未变 (CURRENT)
判定只读数据, 不写任何东西, 可以在绘制期调用
"""

import hashlib
import json
import math
from array import array
from pathlib import Path
from typing import NamedTuple

from . import asset, drivers, shards

# 三种状态: 未完成, 已过期, 输入未变
NONE = "NONE"
OUTDATED = "OUTDATED"
CURRENT = "CURRENT"

# 物理过期原因: 碎块数与应用时不同
SHARD_COUNT_MESSAGE = "The number of shards changed"
# 物理过期原因: 有碎块的刚体数据被删除
LOST_BODY_MESSAGE = "Some shards lost their rigid body"
BODY_DRIFT_MESSAGE = "Rigid body settings changed or missing, reapply physics"
SLOT_DRIFT_MESSAGE = "Baked action slot changed or missing"
BINDING_DRIFT_MESSAGE = "Baked samples, events or rest state changed"
# 资产本身不可用
INVALID_ASSET_MESSAGE = "The asset is not usable"


class Status(NamedTuple):
    """一个阶段的状态"""

    # NONE, OUTDATED 或 CURRENT
    state: str
    # 已过期时的原因, 英文消息键, 按框架上下文翻译
    reason: str = ""


def fracture_status(root):
    """资产的破碎状态: 有合法碎块为输入未变, 无碎块为未完成, 路径重复为已过期

    root 资产根集合
    返回 Status
    """
    try:
        pieces = asset.shards_of(root)
    except asset.AssetError:
        return Status(OUTDATED, INVALID_ASSET_MESSAGE)
    return Status(CURRENT) if pieces else Status(NONE)


def _baseline(record, key, kind):
    """旧记录缺项或损坏时拒绝复用, 不让面板绘制抛出 JSON 异常"""
    try:
        value = json.loads(record.get(key, ""))
    except (ValueError, TypeError):
        return kind()
    return value if isinstance(value, kind) else kind()


def body_signature(piece):
    """记录实际写入的刚体设置, 临时求解时启用的开关在事务退出后恢复"""
    body = piece.rigid_body
    if not body:
        return None
    fields = "type enabled kinematic collision_shape mesh_source use_deform mass friction restitution linear_damping angular_damping use_margin collision_margin use_deactivation use_start_deactivated deactivate_linear_velocity deactivate_angular_velocity"
    values = [getattr(body, key) for key in fields.split()]
    # 路径相同但局部几何改变也会改变碰撞形状和质量依据
    from .geometry import geometry_digest

    values.append(geometry_digest(piece.data, shape_only=True))
    if body.collision_shape == "COMPOUND":
        for child in sorted(piece.children, key=lambda obj: obj.name):
            if child.type == "MESH":
                values.append(
                    (
                        child.name,
                        tuple(v for row in child.matrix_basis for v in row),
                        geometry_digest(child.data, shape_only=True),
                        child.rigid_body.collision_shape if child.rigid_body else None,
                    )
                )
    return hashlib.sha256(
        repr((tuple(shards.path_of(piece)), values, tuple(body.collision_collections))).encode()
    ).hexdigest()


def body_matches(root, pieces, scene):
    """碎块刚体属性与刚体世界成员关系是否仍与生效记录一致

    root 资产根集合
    pieces 资产碎块序列
    scene 场景, 用于核对刚体世界成员关系
    返回 每块碎块是否一致的布尔列表
    """
    from . import rigidbody

    record = asset.physics_record(root) or {}
    expected = _baseline(record, "bodies_json", list)
    members = _baseline(record, "membership_json", list)
    return [
        i < len(expected)
        and expected[i] == body_signature(piece)
        and piece.rigid_body is not None
        and scene.rigidbody_world is not None
        and i < len(members)
        and members[i] == rigidbody.in_world(scene.rigidbody_world, piece)
        for i, piece in enumerate(pieces)
    ]


def physics_status(root, scene):
    """资产的物理状态: 没有生效记录为未完成; 碎块数、刚体属性或世界成员变了为已过期

    root 资产根集合
    scene 场景
    返回 Status
    """
    record = asset.physics_record(root)
    if record is None:
        return Status(NONE)
    try:
        pieces = asset.shards_of(root)
    except asset.AssetError:
        return Status(OUTDATED, INVALID_ASSET_MESSAGE)
    if record.get("shards") != len(pieces):
        return Status(OUTDATED, SHARD_COUNT_MESSAGE)
    if any(piece.rigid_body is None for piece in pieces):
        return Status(OUTDATED, LOST_BODY_MESSAGE)
    if not all(body_matches(root, pieces, scene)):
        return Status(OUTDATED, BODY_DRIFT_MESSAGE)
    return Status(CURRENT)


# 模拟过期原因: 物理已过期
PHYSICS_OUTDATED_MESSAGE = "Physics is outdated"
# 模拟过期原因: 烘焙之后又应用过物理
PHYSICS_REAPPLIED_MESSAGE = "Physics was applied again"
# 模拟过期原因: 场景里找不到这次模拟的会话记录
RUN_MISSING_MESSAGE = "The simulation record is missing"
# 模拟过期原因: 一起模拟的另一个资产变了或不在了
PARTNER_MESSAGE = "Another asset of the same simulation changed"
# 模拟过期原因: 驱动变了
DRIVERS_MESSAGE = "Drivers changed"
# 模拟过期原因: 场景里其他刚体变了
ENVIRONMENT_MESSAGE = "Other rigid bodies changed"
# 模拟过期原因: 帧率, 单位或重力变了
SCENE_MESSAGE = "Frame rate, units or gravity changed"

# 绑定过期原因: 资产没有模拟成果
RIG_NO_SIMULATION_MESSAGE = "The simulation was deleted"
# 绑定过期原因: 绑定之后又烘焙过
RIG_SIMULATION_CHANGED_MESSAGE = "The simulation was baked again"
# 绑定过期原因: 模拟本身已过期
RIG_SIMULATION_OUTDATED_MESSAGE = "The simulation is outdated"
# 绑定过期原因: 导出集合被删除
RIG_COLLECTION_MISSING_MESSAGE = "The export collection is missing"
# 导出过期原因: 绑定之后又重建过
EXPORT_RIG_REBUILT_MESSAGE = "The rig was built again"
# 导出过期原因: 写出的文件不见了
EXPORT_FILE_MISSING_MESSAGE = "An exported file is missing"


def _number(value):
    """签名里的浮点数格式, 与驱动摘要相同的量化规则

    value 浮点数
    返回 量化后的字符串
    """
    return drivers.quantize(value)


def _hash(parts):
    """一组字符串的摘要

    parts 字符串序列
    返回 十六进制摘要字符串
    """
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()


def scene_signature(scene):
    """影响模拟结果的场景设置: 帧率, 帧率基数, 单位比例, 重力向量与重力开关

    scene 场景
    返回 摘要字符串
    """
    gravity = ",".join(_number(value) for value in scene.gravity)
    unit = scene.unit_settings.scale_length
    render = scene.render
    return _hash(
        [str(render.fps), _number(render.fps_base), _number(unit), gravity, str(scene.use_gravity)]
    )


def environment_signature(scene):
    """刚体世界里不属于任何资产的刚体: 名字, 自身变换与主要刚体属性

    scene 场景
    返回 摘要字符串; 没有刚体世界时为空串
    """
    world = scene.rigidbody_world
    if world is None or world.collection is None:
        return ""
    parts = []
    for obj in sorted(world.collection.objects, key=lambda item: item.name):
        if shards.asset_of(obj) is not None or drivers.role_of(obj) == drivers.COLLIDER:
            continue
        matrix = ",".join(_number(value) for row in obj.matrix_basis for value in row)
        body = obj.rigid_body
        values = (
            ()
            if body is None
            else (
                body.type,
                body.collision_shape,
                body.enabled,
                body.kinematic,
                _number(body.mass),
                _number(body.friction),
                _number(body.restitution),
            )
        )
        parts.append(f"{obj.name}:{matrix}:{values}")
    return _hash(parts)


def drivers_signature(scene):
    """场景里启用中的驱动的摘要

    scene 场景
    返回 摘要字符串
    """
    return drivers.digest([drivers.snapshot(obj) for obj in drivers.driver_objects(scene)])


def scheduled(record):
    """读出模拟记录里的计划排期; 旧烘焙缺字段时返回 None 表示未知

    record 模拟成果记录
    返回 事件列表或 None
    """
    return json.loads(record["scheduled_json"]) if "scheduled_json" in record else None


def contacts(record):
    """读出模拟记录里的动态交接; 缺少事件记录的旧烘焙返回 None, 不能推断为零次接触

    record 模拟成果记录
    返回 事件列表或 None
    """
    return json.loads(record["contacts_json"]) if "contacts_json" in record else None


def simulation_binding(root, record):
    """会话绑定每个资产的固定标志、静止基线、采样和交接记录"""
    digest = hashlib.sha256()
    for piece in asset.shards_of(root):
        rest = asset.rest_matrix(piece)
        digest.update(
            repr(
                (
                    tuple(shards.path_of(piece)),
                    shards.is_pinned(piece),
                    tuple(v for row in rest for v in row) if rest else None,
                )
            ).encode()
        )
    for key in (
        "frame_start",
        "frame_end",
        "moved",
        "anchored",
        "scheduled_json",
        "contacts_json",
        "slots_json",
        "tracks_json",
        "colliders_json",
    ):
        digest.update(str(record.get(key)).encode())
        digest.update(b"\0")
    return digest.hexdigest()


def _run_issue(run, run_id, scene):
    """会话里任一参与资产不在了, 物理修订号与会话记录不同, 或已不再保留这次会话的成果

    run 会话记录
    run_id 会话标识
    返回 首个不一致原因, 全部一致时返回空字符串
    """

    index = asset.roots_by_id()
    for asset_id, revision in run.get("assets", {}).items():
        roots = index.get(asset_id)
        if not roots or len(roots) != 1:
            return PARTNER_MESSAGE
        record = asset.physics_record(roots[0])
        if (
            record is None
            or record.get("rev") != revision
            or physics_status(roots[0], scene).state != CURRENT
        ):
            return PARTNER_MESSAGE
        result = asset.sim_record(roots[0])
        if result is None or result.get("run") != run_id:
            return PARTNER_MESSAGE
        if run.get("bindings", {}).get(asset_id) != simulation_binding(roots[0], result):
            return BINDING_DRIFT_MESSAGE
    return ""


def _run_status(run, run_id, scene):
    """会话层面的过期判定: 参与资产, 驱动, 环境刚体与场景设置

    run 会话记录
    run_id 会话标识
    scene 场景
    返回 Status; 记录缺字段或驱动读不出来时判为已过期, 不让绘制期抛异常
    """
    if issue := _run_issue(run, run_id, scene):
        return Status(OUTDATED, issue)
    try:
        if run["drivers"] != drivers_signature(scene):
            return Status(OUTDATED, DRIVERS_MESSAGE)
        if run["environment"] != environment_signature(scene):
            return Status(OUTDATED, ENVIRONMENT_MESSAGE)
        if run["scene"] != scene_signature(scene):
            return Status(OUTDATED, SCENE_MESSAGE)
    except (KeyError, drivers.DriverError):
        return Status(OUTDATED, DRIVERS_MESSAGE)
    return Status(CURRENT)


CHANNELS = {"location": 3, "rotation_quaternion": 4}


def read_curves(piece):
    """从物体实际绑定的动作槽批量读取通道, 供验收与骨架构建共用"""
    from bpy_extras import anim_utils

    data = piece.animation_data
    if not data or not data.action or not data.action_slot:
        return None
    bag = anim_utils.action_get_channelbag_for_slot(data.action, data.action_slot)
    curves = {}
    for curve in bag.fcurves if bag else ():
        key = (curve.data_path, curve.array_index)
        if curve.mute or curve.modifiers or key in curves:
            return None
        flat = array("f", [0]) * (2 * len(curve.keyframe_points))
        curve.keyframe_points.foreach_get("co", flat)
        curves[key] = flat
    return curves


def pose_digest(location, rotation):
    """原始求解和关键帧都按 Blender 单精度表示, 等价四元数取同一符号"""
    sign = 1 if max(rotation, key=abs) >= 0 else -1
    values = array("f", (v or 0.0 for v in (*location, *(sign * q for q in rotation))))
    return hashlib.blake2b(values, digest_size=16).hexdigest()


def _track_issue(piece, action, expected, first, last):
    """核对单块碎块的动作归属, 变换通道与求解样本是否一致

    piece 碎块物体
    action 期望的成果动作
    expected 该碎块的期望基线条目
    first 起始帧
    last 结束帧
    返回 首个问题字典或 None
    """
    data = piece.animation_data
    if (
        piece.parent
        or piece.constraints
        or (data and (data.drivers or any(not t.mute for t in data.nla_tracks)))
    ):
        return {"reason": "UNEXPECTED_TRANSFORM_SOURCE"}
    if (
        any(piece.delta_location)
        or any(v != 1 for v in piece.delta_scale)
        or any(piece.delta_rotation_euler)
        or tuple(piece.delta_rotation_quaternion) != (1, 0, 0, 0)
    ):
        return {"reason": "UNEXPECTED_DELTA_TRANSFORM"}
    if not expected["poses"]:
        rest = asset.rest_matrix(piece)
        if (
            (data and data.action)
            or rest is None
            or any(
                abs(a - b) > 1e-5
                for x, y in zip(rest, piece.matrix_world, strict=True)
                for a, b in zip(x, y, strict=True)
            )
        ):
            return {"reason": "STATIC_DRIFT"}
        return None
    if (
        not data
        or data.action != action
        or not data.action_slot
        or data.action_slot.identifier != expected["slot"]
        or piece.rotation_mode != "QUATERNION"
    ):
        return {"reason": "ACTION_SLOT_MISMATCH", "frame": first}
    rest = asset.rest_matrix(piece)
    if rest is None or (piece.scale - rest.decompose()[2]).length > 1e-5:
        return {"reason": "SCALE_DRIFT"}
    return _sample_issue(read_curves(piece), expected, first, last)


def _sample_issue(curves, expected, first, last):
    """逐帧比较曲线采样值与求解样本摘要

    curves 通道字典
    expected 期望基线条目
    first 起始帧
    last 结束帧
    返回 首个问题字典或 None
    """
    if not curves or len(curves) != 7:
        return {"reason": "INVALID_CHANNELS"}
    for path, width in CHANNELS.items():
        for axis in range(width):
            flat = curves.get((path, axis), ())
            for i in range(last - first + 1):
                if (
                    2 * i + 1 >= len(flat)
                    or flat[2 * i] != first + i
                    or not math.isfinite(flat[2 * i + 1])
                ):
                    return {
                        "reason": "INVALID_KEYFRAME",
                        "frame": first + i,
                        "channel": path,
                        "axis": axis,
                    }
            if len(flat) != 2 * (last - first + 1):
                return {"reason": "EXTRA_KEYFRAME", "frame": last + 1}
    for i, frame in enumerate(range(first, last + 1)):
        values = [
            [curves[path, j][2 * i + 1] for j in range(width)] for path, width in CHANNELS.items()
        ]
        if pose_digest(*values) != expected["poses"][32 * i : 32 * i + 32]:
            return {"reason": "POSE_MISMATCH", "frame": frame}
    return None


def keyframe_issues(root):
    """以碎块路径查找写动作前的求解样本, 禁止从待验收动作反推期望值"""
    record = asset.sim_record(root)
    action = asset.sim_action(root)
    if not record or not action:
        return [{"reason": "NO_BAKE"}]
    expected = _baseline(record, "tracks_json", dict)
    pieces = asset.shards_of(root)
    if len(expected) != len(pieces):
        return [{"reason": "MISSING_TRACK_BASELINE"}]
    issues = []
    slots = set()
    for piece in pieces:
        row = expected.get(str(tuple(shards.path_of(piece))))
        if row is None:
            return [{"reason": "UNKNOWN_SHARD", "name": piece.name}]
        if issue := _track_issue(piece, action, row, record["frame_start"], record["frame_end"]):
            issues.append({"name": piece.name, **issue})
        elif row["poses"]:
            slots.add(row["slot"])
    if len(slots) != record["moved"]:
        issues.append({"reason": "TRACK_COUNT", "expected": record["moved"], "actual": len(slots)})
    return issues


def simulation_status(root, scene):
    """资产的模拟状态: 没有成果为未完成; 物理过期或重新应用, 会话输入变化时为已过期

    root 资产根集合
    scene 场景
    返回 Status
    """
    record = asset.sim_record(root)
    if record is None or asset.sim_action(root) is None:
        return Status(NONE)
    if physics_status(root, scene).state != CURRENT:
        return Status(OUTDATED, PHYSICS_OUTDATED_MESSAGE)
    if asset.physics_record(root).get("rev") != record.get("physics_rev"):
        return Status(OUTDATED, PHYSICS_REAPPLIED_MESSAGE)
    # 面板只核对槽位归属, 全帧对照留给构建与回读
    slots = _baseline(record, "slots_json", dict)
    for piece in asset.shards_of(root):
        data = piece.animation_data
        slot = data.action_slot.identifier if data and data.action and data.action_slot else ""
        if slots.get(str(tuple(shards.path_of(piece)))) != slot:
            return Status(OUTDATED, SLOT_DRIFT_MESSAGE)
    run = asset.runs(scene).get(record.get("run"))
    if run is None or shards.asset_of(root) not in run.get("assets", {}):
        return Status(OUTDATED, RUN_MISSING_MESSAGE)
    return _run_status(run, record.get("run"), scene)


def rig_status(root, scene):
    """资产的绑定状态: 没有构建为未完成; 模拟成果变了或不在了, 物理重新应用过, 导出集合被删为已过期

    root 资产根集合
    scene 场景
    返回 Status
    """
    record = asset.rig_record(root)
    if record is None:
        return Status(NONE)
    if asset.rig_collection(root) is None:
        return Status(OUTDATED, RIG_COLLECTION_MISSING_MESSAGE)
    result = asset.sim_record(root)
    if result is None or asset.sim_action(root) is None:
        return Status(OUTDATED, RIG_NO_SIMULATION_MESSAGE)
    if result.get("run") != record.get("run"):
        return Status(OUTDATED, RIG_SIMULATION_CHANGED_MESSAGE)
    physics = asset.physics_record(root)
    if physics is None or physics.get("rev") != record.get("physics_rev"):
        return Status(OUTDATED, PHYSICS_REAPPLIED_MESSAGE)
    if simulation_status(root, scene).state != CURRENT:
        return Status(OUTDATED, RIG_SIMULATION_OUTDATED_MESSAGE)
    return Status(CURRENT)


def export_status(root):
    """资产的导出状态: 没有导出为未完成; 绑定重建过或文件不见了为已过期

    root 资产根集合
    返回 Status
    """
    record = asset.export_record(root)
    if record is None:
        return Status(NONE)
    rig = asset.rig_record(root)
    if rig is None or rig.get("id") != record.get("rig"):
        return Status(OUTDATED, EXPORT_RIG_REBUILT_MESSAGE)
    if any(not Path(path).is_file() for path in record.get("files", ())):
        return Status(OUTDATED, EXPORT_FILE_MISSING_MESSAGE)
    return Status(CURRENT)
