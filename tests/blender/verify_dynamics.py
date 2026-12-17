"""动力学测试 - 物理设置, 破坏驱动与模拟烘焙的阶段 API 在真实 Blender 里的行为

测试目的:
    1. 物理应用: 每块碎块建立凸包刚体, 质量等于世界体积乘以密度, 原点移到体积质心而世界几何不动,
       静止姿态只在首次记录, 刚体世界成员不变, 生效记录与状态正确
    2. 单位与变换: 物体缩放与场景单位比例都计入质量; 不封闭的碎块改用凸包体积并计数
    3. 重复应用不再移动原点; 中途失败时属性, 原点, 静止姿态与新建的刚体全部撤回
    4. 移除物理与重设静止姿态; 刚体被删除后状态变为已过期
    5. 材料下拉的联动: 选择材料写入物理量, 手改后仍保留材料并提示, 预设载入与回滚时后写的物理量生效
    6. 破坏驱动: 新建驱动的外观, 集合与默认起动帧; 只有空物体能设为驱动; 快照的作用空间与摘要;
       列表里的删除按钮删掉驱动, 子物体保持世界位置, 曲线数据不留孤儿, 普通物体不会被删
    7. 交接精度: 普通, 慢动作, 快动作与分数帧率下起动后第一个动力学帧的速度等于计划速度
    8. 激活方式: 范围外的冻结碎块与锚定碎块全程不动且没有动画;
        自由下落的碎块被再交接后速度等于计划值
    8a. 驱动角色: 旋涡绕轴转, 区域排除, 锚定与覆盖, 曲线方向的折线与切线速度, 弹道的入口坑, 通道,
        出口坑, 穿透预算, 材料阻力, 事件时刻, 飞行动画与复位, 质量响应, 受影响的碎块与计划预览
    8b. 受阻: 起动被冻结邻块, 锚定碎块或环境地面挡住时, 速度去掉朝向墙的分量, 不再塞进去后被顶出
        反向的高速; 反弹不随子步数放大; 休眠的邻块是动态刚体, 不受影响;
        均匀推力下整面墙同帧同速不互相挡路
    9. 会话: 多个资产一起模拟会相互碰撞, 未参与的资产临时移出并恢复, 环境刚体参与但属性不变
    10. 取消与失败: 推进中取消, 写成果与提交阶段失败, 场景都回到烘焙之前, 上一次的成果保留
    11. 状态: 驱动, 帧率, 重新应用物理, 同会话资产与环境刚体的变化都给出对应的过期原因
    11b. 质量档与子步建议: 终稿提高子步, 上限截断并说明; 物理记录的总质量与穿透阻力
    12. 守卫: 复位, 外来动画, 运行锁, 起止帧校验, 有成果时禁止重设静止姿态;
        两次烘焙逐位一致; 保存重开后成果仍在
测试过程:
    在后台 Blender 里注册插件, 用 MeshFracture 的阶段 API 切出碎块, 再调用各工具的阶段 API;
    每条判据输出 [PASS] 或 [FAIL], 有失败时以非零状态结束
运行方式 (仓库根目录, 需要 -b 后台模式):
    <Blender 可执行文件> -b --factory-startup --python-exit-code 1 --python tests\\blender\\verify_dynamics.py
实测环境: Blender 5.2.2 (Python 3.13)
"""

import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import bpy
from bpy_extras import anim_utils
from mathutils import Matrix, Vector

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness
from harness import check, cube, reset, seeds, volume

from source import registration
from source.common import asset, busy, drivers
from source.common import busy as sim_task
from source.common.status import (
    CURRENT,
    NONE,
    OUTDATED,
    environment_signature,
    physics_status,
    simulation_status,
)
from source.tools.Drivers.api import (
    add_driver,
    affected_shards,
    make_driver,
    plan_preview,
    remove_driver,
)
from source.tools.Drivers.errors import DriverError
from source.tools.Drivers.preview import preview_lines
from source.tools.MeshFracture.api import generate_fragments
from source.tools.Physics.api import apply_physics, remove_physics, reset_rest
from source.tools.Physics.core import apply as physics_core
from source.tools.Physics.settings import SCHEMA as PHYSICS_SCHEMA
from source.tools.Physics.settings import material_edited
from source.tools.Simulation.api import add_ground, bake, bake_steps
from source.tools.Simulation.api import reset as reset_simulation
from source.tools.Simulation.core import blocking
from source.tools.Simulation.core import ground as sim_ground_module
from source.tools.Simulation.core import keys as sim_keys
from source.tools.Simulation.core import session as sim_session
from source.tools.Simulation.settings import SCHEMA as SIM_SCHEMA

# 子物体顶点做种子, 关闭扰动, 保证碎块数确定
FRACTURE = {"source": {"VERT_CHILD"}, "first_cut_seeds": 0, "source_noise": 0.0}
# 混凝土的默认物理配置
CONCRETE = {"material": "CONCRETE", "density": 2400.0}


def fractured(name="Src", count=8, location=(0.0, 0.0, 0.0), scale=1.0):
    """切出一个资产, 返回 (资产根集合, 碎块列表)"""
    source = cube(name, half=scale, location=location)
    seeds(source, count, 0.9 * scale, 7)
    result = generate_fragments(bpy.context, [source], {**FRACTURE, "collection_name": "Out"})
    root = result.source_to_asset[source]
    return root, asset.shards_of(root)


def world_bounds(objects):
    """一组物体世界顶点的包围盒, 用于核对几何没有移动"""
    points = [obj.matrix_world @ vertex.co for obj in objects for vertex in obj.data.vertices]
    return tuple(f(point[axis] for point in points) for f in (min, max) for axis in range(3))


def local_centroid(shard):
    """网格局部坐标里的体积质心, 原点已在质心时接近零"""
    from source.common.blender_context import mesh_edit
    from source.common.geometry import volume_centroid

    with mesh_edit(shard.data) as bm:
        return volume_centroid(bm)[1]


def members(scene):
    """刚体世界当前的成员名集合"""
    world = scene.rigidbody_world
    if world is None or world.collection is None:
        return set()
    return {obj.name for obj in world.collection.objects}


def case_physics_apply():
    """物理应用: 凸包刚体, 质量, 质心原点, 世界几何, 静止姿态, 世界成员与生效记录"""
    reset()
    root, shards = fractured()
    before = world_bounds(shards)
    result = apply_physics(bpy.context, [root], CONCRETE)
    check("每块碎块都有刚体", all(shard.rigid_body for shard in shards))
    check("碰撞形状是凸包", all(s.rigid_body.collision_shape == "CONVEX_HULL" for s in shards))
    errors = [abs(s.rigid_body.mass - volume(s) * 2400.0) / (volume(s) * 2400.0) for s in shards]
    # 质量按三角化后的带符号体积计算, 对照值用 calc_volume 按面法线计算, 两者对略不平面的多边形面
    # 有 1e-4 量级的差异; 刚体质量以单精度保存, 总质量按相对误差比较
    check("质量等于世界体积乘以密度", max(errors) < 2e-4, f"最大相对误差 {max(errors):.2e}")
    total = sum(s.rigid_body.mass for s in shards)
    check("返回的总质量等于各块之和", abs(result.mass - total) / total < 1e-6)
    offsets = [local_centroid(shard).length for shard in shards]
    check("原点在体积质心", max(offsets) < 1e-6, f"{max(offsets):.2e}")
    after = world_bounds(shards)
    check("世界几何没有移动", max(abs(a - b) for a, b in zip(before, after, strict=True)) < 1e-6)
    rests = [asset.rest_matrix(shard) for shard in shards]
    check(
        "静止姿态等于当前世界矩阵",
        all(r == s.matrix_world for r, s in zip(rests, shards, strict=True)),
    )
    check("刚体世界成员没有增加", not members(bpy.context.scene) & {s.name for s in shards})
    record = asset.physics_record(root)
    check("生效记录写入修订号 1 与碎块数", record["rev"] == 1 and record["shards"] == len(shards))
    check("生效记录保存材料", record["material"] == "CONCRETE")
    check("物理状态为输入未变", physics_status(root, bpy.context.scene).state == CURRENT)


def case_physics_units():
    """物体缩放与场景单位比例计入质量; 不封闭的碎块改用凸包体积"""
    reset()
    root, shards = fractured()
    apply_physics(bpy.context, [root], CONCRETE)
    base = shards[0].rigid_body.mass
    shards[0].scale = (2.0, 2.0, 2.0)
    bpy.context.view_layer.update()
    apply_physics(bpy.context, [root], CONCRETE)
    check("放大 2 倍后质量变为 8 倍", abs(shards[0].rigid_body.mass / base - 8.0) < 1e-4)
    bpy.context.scene.unit_settings.scale_length = 0.1
    apply_physics(bpy.context, [root], CONCRETE)
    check("单位比例 0.1 时质量乘以 0.001", abs(shards[0].rigid_body.mass / base - 0.008) < 1e-6)
    bpy.context.scene.unit_settings.scale_length = 1.0
    mesh = shards[1].data
    import bmesh

    bm = bmesh.new()
    bm.from_mesh(mesh)
    bm.faces.ensure_lookup_table()
    bmesh.ops.delete(bm, geom=[bm.faces[0]], context="FACES_ONLY")
    bm.to_mesh(mesh)
    bm.free()
    result = apply_physics(bpy.context, [root], CONCRETE)
    check("不封闭的碎块被计数", result.open_meshes == 1, str(result.open_meshes))
    check("不封闭的碎块质量为正", shards[1].rigid_body.mass > 0.001)


def case_physics_reapply():
    """重复应用不再移动原点, 静止姿态不变, 修订号递增"""
    reset()
    root, shards = fractured()
    apply_physics(bpy.context, [root], CONCRETE)
    matrices = [shard.matrix_world.copy() for shard in shards]
    rests = [asset.rest_matrix(shard) for shard in shards]
    apply_physics(bpy.context, [root], {"material": "WOOD"})
    check("原点没有再移动", all(m == s.matrix_world for m, s in zip(matrices, shards, strict=True)))
    check(
        "静止姿态没有改变",
        all(r == asset.rest_matrix(s) for r, s in zip(rests, shards, strict=True)),
    )
    check("修订号递增为 2", asset.physics_record(root)["rev"] == 2)
    check("只给材料时其余物理量取该材料的值", abs(shards[0].rigid_body.friction - 0.6) < 1e-6)
    apply_physics(bpy.context, [root], {"material": "WOOD", "friction": 0.3})
    check("显式给出的物理量优先于材料", abs(shards[0].rigid_body.friction - 0.3) < 1e-6)


def case_physics_rollback():
    """中途失败时撤回属性, 原点, 静止姿态, 新建的刚体与新建的刚体世界"""
    reset()
    root, shards = fractured()
    if bpy.context.scene.rigidbody_world is not None:
        bpy.ops.rigidbody.world_remove()
    matrices = [shard.matrix_world.copy() for shard in shards]
    coords = [[vertex.co.copy() for vertex in shard.data.vertices] for shard in shards]
    original = physics_core._write_body
    calls = []

    def flaky(shard, mass, values, log):
        """第 3 块碎块写属性时失败"""
        calls.append(shard)
        if len(calls) == 3:
            raise RuntimeError("injected physics failure")
        original(shard, mass, values, log)

    with patch.object(physics_core, "_write_body", flaky):
        try:
            apply_physics(bpy.context, [root], CONCRETE)
            check("注入的失败会抛出", False)
        except RuntimeError as error:
            check("注入的失败会抛出", "injected" in str(error), str(error))
    check("新建的刚体都被删除", not any(shard.rigid_body for shard in shards))
    check("原点都已恢复", all(m == s.matrix_world for m, s in zip(matrices, shards, strict=True)))
    restored = all(
        (vertex.co - old).length < 1e-6
        for shard, olds in zip(shards, coords, strict=True)
        for vertex, old in zip(shard.data.vertices, olds, strict=True)
    )
    check("网格坐标都已恢复", restored)
    check("没有残留的静止姿态", all(asset.rest_matrix(shard) is None for shard in shards))
    check("没有残留的生效记录", asset.physics_record(root) is None)
    check("本次新建的刚体世界已删除", bpy.context.scene.rigidbody_world is None)


def case_physics_remove_and_rest():
    """移除物理, 重设静止姿态, 刚体被删除后状态为已过期"""
    reset()
    root, shards = fractured()
    apply_physics(bpy.context, [root], CONCRETE)
    moved = shards[0].matrix_world.translation + Vector((0.0, 0.0, 1.0))
    # 故意不刷新依赖图: 重设静止姿态要自己刷新, 否则记下的是移动前的世界矩阵
    shards[0].location += Vector((0.0, 0.0, 1.0))
    count = reset_rest(bpy.context, [root])
    check("重设静止姿态处理全部碎块", count == len(shards))
    gap = (asset.rest_matrix(shards[0]).translation - moved).length
    check("脚本移动后不刷新直接重设, 静止姿态等于移动后的位置", gap < 1e-6, gap)
    check("重设后修订号加一", asset.physics_record(root)["rev"] == 2)
    bpy.data.objects.remove(shards[1])
    check("碎块数变化后物理已过期", physics_status(root, bpy.context.scene).state == OUTDATED)
    remove_physics(bpy.context, [root])
    remaining = asset.shards_of(root)
    check("移除后没有刚体", not any(shard.rigid_body for shard in remaining))
    check("移除后状态为未完成", physics_status(root, bpy.context.scene).state == NONE)
    check("移除后无损清除静止姿态", asset.rest_matrix(remaining[0]) is None)


def case_material_link():
    """材料下拉的联动, 手改提示, 预设写入顺序与回滚"""
    reset()
    owner = bpy.context.scene.qd_settings.physics
    owner.material = "WOOD"
    check("选择木材写入密度 600", abs(owner.density - 600.0) < 1e-6)
    owner.density = 700.0
    check("手改数值后材料保持木材", owner.material == "WOOD")
    check("手改数值后提示已修改", material_edited(owner))
    PHYSICS_SCHEMA.write(owner, {"material": "GLASS", "density": 3000.0})
    check("预设里的数值覆盖材料联动的值", abs(owner.density - 3000.0) < 1e-6)
    check("预设里没给的数值取材料的值", abs(owner.friction - 0.4) < 1e-6)
    before = PHYSICS_SCHEMA.read(owner)
    try:
        PHYSICS_SCHEMA.write(owner, {"material": "METAL", "density": "heavy"})
    except Exception:
        pass
    check("写入失败时参数保持不变", PHYSICS_SCHEMA.read(owner) == before)


def case_drivers():
    """新建驱动, 只有空物体能设为驱动, 快照的作用空间与摘要"""
    reset()
    scene = bpy.context.scene
    scene.frame_current = 20
    obj = add_driver(bpy.context, drivers.EXPLOSION, location=(1.0, 2.0, 3.0))
    check("爆炸驱动显示为球", obj.empty_display_type == "SPHERE")
    check("驱动放进 QD_Drivers 集合", obj.users_collection[0].name == "QD_Drivers")
    check("默认起动帧取当前帧", obj.qd_driver.frame == 20)
    check("驱动出现在启用列表里", drivers.driver_objects(scene) == [obj])
    obj.scale = (2.0, 2.0, 2.0)
    bpy.context.view_layer.update()
    snap = drivers.snapshot(obj)
    from source.common.impulse import length, transform_point

    edge = transform_point(snap.inverse, (3.0, 2.0, 3.0))
    check("范围边缘映射到单位距离", abs(length(edge) - 1.0) < 1e-6, str(edge))
    check("作用半径按缩放显示", abs(drivers.range_radius(obj) - 2.0) < 1e-6)
    before = drivers.digest([snap])
    obj.location.x += 0.5
    bpy.context.view_layer.update()
    check("移动驱动后摘要改变", drivers.digest([drivers.snapshot(obj)]) != before)
    obj.qd_driver.enabled = False
    check("停用的驱动不在启用列表里", drivers.driver_objects(scene) == [])
    check("停用的驱动仍在全部列表里", drivers.all_drivers(scene) == [obj])
    try:
        make_driver(cube("Mesh"), drivers.PUSH)
        check("网格不能设为驱动", False)
    except DriverError as error:
        check("网格不能设为驱动", "empty" in error.message)
    empty = bpy.data.objects.new("Plain", None)
    scene.collection.objects.link(empty)
    make_driver(empty, drivers.PUSH)
    check("空物体设为推力后显示为箭头", empty.empty_display_type == "SINGLE_ARROW")
    # 删除: 经列表里的删除算子删掉带子物体的驱动, 子物体留在原来的世界位置
    child = bpy.data.objects.new("Child", None)
    scene.collection.objects.link(child)
    child.parent = empty
    empty.location = (4.0, 0.0, 0.0)
    child.location = (0.0, 1.0, 0.0)
    bpy.context.view_layer.update()
    world = child.matrix_world.translation.copy()
    done = bpy.ops.qd_drivers.delete(name="Plain")
    check("删除算子执行成功", done == {"FINISHED"})
    check("驱动物体被删除", bpy.data.objects.get("Plain") is None)
    bpy.context.view_layer.update()
    kept = (child.matrix_world.translation - world).length
    check("子物体解除父级并保持世界位置", child.parent is None and kept < 1e-6, f"{kept:.2e}")
    # 曲线驱动: 曲线数据没有别的使用者时一并删除
    flow = add_driver(bpy.context, drivers.CURVE_FLOW, location=(0.0, 0.0, 0.0))
    data_name = flow.data.name
    remove_driver(flow)
    check("曲线驱动的曲线数据一并删除", bpy.data.curves.get(data_name) is None)
    # 普通物体不是驱动, 直接调用删除也会被拒绝
    try:
        remove_driver(child)
        check("普通物体不会被当成驱动删除", False)
    except DriverError as error:
        check("普通物体不会被当成驱动删除", "not a driver" in error.message)
    check("被拒绝的物体还在", bpy.data.objects.get("Child") is not None)


def sim_scene(gravity=True, fps=24, fps_base=1.0, end=40):
    """清空场景并设好帧范围与重力; 模拟用场景的帧范围"""
    reset()
    for action in list(bpy.data.actions):
        bpy.data.actions.remove(action)
    scene = bpy.context.scene
    scene.render.fps, scene.render.fps_base = fps, fps_base
    scene.frame_start, scene.frame_end = 1, end
    scene.use_gravity = gravity
    sim = scene.qd_settings.simulation
    sim.use_scene_range, sim.time_scale = True, 1.0
    return scene


def physical(name, location=(0.0, 0.0, 1.0), count=10, activation="FROZEN", **extra):
    """切出一个资产并应用物理, 返回 (根集合, 碎块列表)"""
    root, shards = fractured(name, count=count, location=location)
    config = {"material": "CONCRETE", "activation": activation, **extra}
    apply_physics(bpy.context, [root], config)
    return root, shards


def explosion(location, radius, frame=5, **params):
    """在 location 放一个半径 radius 的爆炸驱动, 默认关闭随机锥角与自转, 便于核对速度"""
    values = {"frame": frame, "speed": 6.0, "falloff": "CONSTANT", "spread": 0.0, "max_spin": 0.0}
    obj = add_driver(bpy.context, drivers.EXPLOSION, location=location, **{**values, **params})
    obj.scale = (radius, radius, radius)
    bpy.context.view_layer.update()
    return obj


def plans(roots):
    """不改动场景地编译计划, 返回 {碎块名: ShardPlan}"""
    session = sim_session.build(bpy.context, roots, SIM_SCHEMA.resolve({}))
    return {participant.shard.name: participant.plan for participant in session.participants}


def position(shard, frame):
    """回放到 frame 帧时碎块的世界位置; 烘焙后碎块不在刚体世界里, 可以任意跳帧"""
    bpy.context.scene.frame_set(frame)
    return shard.matrix_world.translation.copy()


def keyed(shard):
    """碎块成果动作里的全部关键帧坐标, 用于逐位比较"""
    data = shard.animation_data
    if data is None or data.action is None:
        return ()
    bag = anim_utils.action_get_channelbag_for_slot(data.action, data.action_slot)
    return tuple(tuple(point.co) for curve in bag.fcurves for point in curve.keyframe_points)


def displaced(shard, frame):
    """碎块在 frame 帧离静止位置的距离"""
    return (position(shard, frame) - asset.rest_matrix(shard).translation).length


def message_of(error):
    """领域错误的消息键, 其他异常的文字"""
    return getattr(error, "message", str(error))


def check_handoff(fps, fps_base, time_scale):
    """无重力时起动后第一个动力学帧的速度等于计划速度, 速度按模拟秒计"""
    scene = sim_scene(gravity=False, fps=fps, fps_base=fps_base)
    scene.qd_settings.simulation.time_scale = time_scale
    # 关闭阻尼: 阻尼会在第一个动力学帧里削减速度; 均匀推力让碎块同速平移, 彼此没有相对运动,
    # 接触不会干扰速度, 这里核对的是交接本身
    root, shards = physical("Wall", linear_damping=0.0, angular_damping=0.0)
    values = {"frame": 5, "speed": 6.0, "falloff": "CONSTANT", "spread": 0.0, "max_spin": 0.0}
    push = add_driver(bpy.context, drivers.PUSH, location=(0.0, 0.0, 1.0), **values)
    push.rotation_euler = (0.0, 1.5707963267948966, 0.0)
    push.scale = (5.0, 5.0, 5.0)
    bpy.context.view_layer.update()
    session = sim_session.build(bpy.context, [root], SIM_SCHEMA.resolve({"time_scale": time_scale}))
    expected = {p.shard.name: p.plan for p in session.participants}
    bake(bpy.context, [root], {"time_scale": time_scale})
    dt = time_scale * fps_base / fps
    worst = 0.0
    for shard in shards:
        event = expected[shard.name].events[0]
        speed = (position(shard, event.frame + 2) - position(shard, event.frame + 1)) / dt
        worst = max(worst, (speed - Vector(event.velocity)).length)
    return worst


def case_bake_handoff():
    """交接精度: 普通, 慢动作, 快动作与分数帧率下起动速度都等于计划速度"""
    for fps, base, scale in ((24, 1.0, 1.0), (24, 1.0, 0.5), (24, 1.0, 2.0), (24, 1.001, 1.0)):
        worst = check_handoff(fps, base, scale)
        label = f"起动速度等于计划速度 fps={fps} base={base} scale={scale}"
        check(label, worst < 1e-3, f"{worst:.2e}")


def case_bake_frozen_anchor():
    """范围外的冻结碎块与锚定的碎块全程不动, 不带动画; 范围内的碎块被炸开"""
    scene = sim_scene()
    root, shards = physical("Wall", use_anchor_bottom=True, anchor_height=0.3)
    # 爆炸放在顶部, 上抛足够大, 被波及的碎块都向上飞出, 不会被下方冻结的碎块挡住
    explosion((0.0, 0.0, 1.7), 0.7, lift=2.0)
    expected = plans([root])
    result = bake(bpy.context, [root], {})
    anchored = [s for s in shards if expected[s.name].mode == "ANCHORED"]
    idle = [s for s in shards if expected[s.name].mode == "FROZEN" and not expected[s.name].events]
    hit = [s for s in shards if expected[s.name].events]
    counts = f"{len(anchored)} {len(idle)} {len(hit)}"
    check("有锚定, 未波及与被波及三类碎块", bool(anchored and idle and hit), counts)
    still = all(keyed(s) == () and displaced(s, 40) < 1e-6 for s in anchored + idle)
    check("锚定与未波及的碎块全程不动且没有动画", still)
    # 冻结的邻居不可撞动: 被炸起的碎块撞上它会停下, 所以只要求被波及的都带动画, 且确有碎块飞远
    check("被波及的碎块都带烘焙动画", all(keyed(s) for s in hit))
    farthest = max(displaced(s, 40) for s in hit)
    check("确有被波及的碎块飞出 1 米以上", farthest > 1.0, f"{farthest:.2f}")
    check("报告的动过块数与被波及块数一致", result.moved == len(hit), f"{result.moved} {len(hit)}")
    check("烘焙后碎块都已移出刚体世界", not members(scene) & {s.name for s in shards})
    check("烘焙后刚体数据保留", all(s.rigid_body for s in shards))
    check("烘焙后模拟状态为输入未变", simulation_status(root, scene).state == CURRENT)


def tracks(shards, frames):
    """逐帧回放, 返回 {碎块名: [各帧世界位置]}; 烘焙后碎块不在刚体世界里, 可以任意跳帧"""
    result = {shard.name: [] for shard in shards}
    for frame in frames:
        bpy.context.scene.frame_set(frame)
        for shard in shards:
            result[shard.name].append(shard.matrix_world.translation.copy())
    return result


def axis_speeds(series, axis, dt):
    """所有碎块沿 axis 的逐帧速度里最大的正值与最大的负值"""
    speeds = [
        (track[index + 1][axis] - track[index][axis]) / dt
        for track in series.values()
        for index in range(len(track) - 1)
    ]
    return max(speeds), min(speeds)


def push_wall(substeps=10, activation="FROZEN"):
    """切一面墙, 爆炸中心在 -x 面外, 范围只够到靠近 -x 面的碎块, 它们被推向没被波及的内部 (+x)

    返回 (烘焙结果, 逐帧位置, 每帧模拟秒)
    """
    sim_scene(gravity=False)
    root, shards = physical("Wall", count=14, activation=activation)
    explosion((-1.3, 0.0, 1.0), 1.0)
    result = bake(bpy.context, [root], {"substeps": substeps})
    return result, tracks(shards, range(1, 41)), 1.0 / 24.0


def case_scaled_scan():
    """用等价世界半径的两种局部几何检查起动采样, 包含镜像与相邻整数格"""
    print("核对采样步长不受应用缩放与否的影响")
    samples = []
    probe = object.__new__(blocking.Walls)
    for radius, scale in ((1.0, 1.0), (100.0, 0.01), (100.0, -0.01)):
        geom = blocking.Geometry([], [], [], radius)
        with patch.object(blocking.Walls, "_blocked", return_value=None) as hit:
            probe._scan(geom, Matrix.Scale(scale, 4), None, [], 1.5)
            samples.append([c.args[-1] for c in hit.call_args_list])
    check(
        "应用、未应用、镜像缩放的世界采样点一致",
        samples[0] == samples[1] == samples[2] and len(samples[0]) == 8,
        str(samples),
    )
    with patch.object(blocking.Walls, "_blocked", return_value=None) as hit:
        probe._refine(None, None, None, [], (1, 2, None))
        check("相邻格不重复采样", not hit.called)


def case_bake_blocked():
    """受阻: 冻结邻块, 锚定碎块与环境地面挡住起动时不再被顶出反向高速; 休眠邻块与均匀推力不受影响

    判据中的 1.5 m/s 容限: 去掉法向分量后允许的残余反弹只来自弹性与 2% 的缩小量,
    修复前同一场景反向速度约 -21 m/s, 子步 60 时约 -91 m/s
    """
    for substeps in (10, 60):
        result, series, dt = push_wall(substeps)
        _forward, backward = axis_speeds(series, 0, dt)
        check(
            f"子步 {substeps}: 起动被冻结邻块挡住并计入报告",
            result.blocked > 0,
            str(result.blocked),
        )
        check(
            f"子步 {substeps}: 向内推的碎块没有被顶出反向高速", backward > -1.5, f"{backward:.2f}"
        )
    result, series, dt = push_wall(activation="SLEEPING")
    forward, backward = axis_speeds(series, 0, dt)
    check("休眠邻块是动态刚体, 起动不受阻", result.blocked == 0, str(result.blocked))
    check(
        "休眠的碎块传递推力, 没有反向",
        forward > 3.0 and backward > -1.5,
        f"{forward:.2f} {backward:.2f}",
    )

    # 环境地面: 整面墙被向下推, 压在不动的地面上, 不能被顶起来
    sim_scene()
    ground = cube("Ground", half=5.0, location=(0.0, 0.0, -5.0))
    root, shards = physical("Wall", count=14)
    bpy.context.scene.rigidbody_world.collection.objects.link(ground)
    ground.rigid_body.type = "PASSIVE"
    values = {"frame": 5, "speed": 6.0, "falloff": "CONSTANT", "spread": 0.0, "max_spin": 0.0}
    push = add_driver(bpy.context, drivers.PUSH, location=(0.0, 0.0, 1.0), **values)
    push.rotation_euler = (3.141592653589793, 0.0, 0.0)
    push.scale = (5.0, 5.0, 5.0)
    bpy.context.view_layer.update()
    result = bake(bpy.context, [root], {})
    series = tracks(shards, range(1, 41))
    up, _down = axis_speeds(series, 2, 1.0 / 24.0)
    check("向下推的起动被环境地面挡住并计入报告", result.blocked > 0, str(result.blocked))
    check("被压在地面上的碎块没有被顶起来", up < 1.5, f"{up:.2f}")
    lowest = min(point.z for track in series.values() for point in track)
    check("碎块没有穿过环境地面", lowest > -0.5, f"{lowest:.3f}")


def case_bake_rehandoff():
    """自由下落中的碎块被后来的驱动再交接: 水平速度等于计划值, 模拟不重置"""
    sim_scene(gravity=True)
    damping = {"linear_damping": 0.0, "angular_damping": 0.0}
    root, shards = physical("Wall", location=(0.0, 0.0, 6.0), activation="FREE", **damping)
    values = {"frame": 10, "speed": 5.0, "falloff": "CONSTANT", "spread": 0.0, "max_spin": 0.0}
    push = add_driver(bpy.context, drivers.PUSH, location=(0.0, 0.0, 4.0), **values)
    push.rotation_euler = (0.0, 1.5707963267948966, 0.0)
    push.scale = (10.0, 10.0, 10.0)
    bpy.context.view_layer.update()
    expected = plans([root])
    result = bake(bpy.context, [root], {})
    check("每块碎块各再交接一次", result.rehandoffs == len(shards), f"{result.rehandoffs}")
    dt = 1.0 / 24.0
    worst = 0.0
    for shard in shards:
        event = expected[shard.name].events[0]
        speed = (position(shard, event.frame + 2) - position(shard, event.frame + 1)) / dt
        worst = max(worst, abs(speed.x - event.velocity[0]), abs(speed.y - event.velocity[1]))
    check("再交接后的水平速度等于计划值", worst < 1e-3, f"{worst:.2e}")
    fallen = all(position(s, 9).z < asset.rest_matrix(s).translation.z - 0.1 for s in shards)
    check("再交接前已经下落, 模拟没有重置", fallen)


def case_bake_rehandoff_keeps_momentum():
    """再交接叠加在当前速度上: 自由下落的碎块被水平推力推一下后继续下落, 竖直速度没有被重置"""
    sim_scene(gravity=True)
    damping = {"linear_damping": 0.0, "angular_damping": 0.0}
    root, shards = physical("Wall", location=(0.0, 0.0, 30.0), activation="FREE", **damping)
    values = {"frame": 10, "speed": 5.0, "falloff": "CONSTANT", "spread": 0.0, "max_spin": 0.0}
    push = add_driver(bpy.context, drivers.PUSH, location=(0.0, 0.0, 30.0), **values)
    push.rotation_euler = (0.0, 1.5707963267948966, 0.0)
    push.scale = (10.0, 10.0, 10.0)
    bpy.context.view_layer.update()
    bake(bpy.context, [root], {})
    dt = 1.0 / 24.0
    before = (position(shards[0], 9).z - position(shards[0], 8).z) / dt
    after = (position(shards[0], 15).z - position(shards[0], 14).z) / dt
    check("推之前在下落", before < -2.0, f"{before:.2f}")
    # 替换语义会把竖直速度重置为零, 之后只剩 5 帧重力: 约 -2.0
    # 叠加语义保留下落动量, 更慢地不会超过推之前
    check(
        "推之后竖直速度没有被重置, 仍在加速下落",
        after < before - 0.5,
        f"{before:.2f} -> {after:.2f}",
    )


def case_bake_consecutive_events():
    """连续两帧的事件都生效: 第 5 帧向 +X 推, 第 6 帧向 +Y 推, 之后速度是两者之和"""
    sim_scene(gravity=False)
    damping = {"linear_damping": 0.0, "angular_damping": 0.0}
    root, shards = physical("Wall", activation="SLEEPING", **damping)
    base = {"speed": 4.0, "falloff": "CONSTANT", "spread": 0.0, "max_spin": 0.0}
    along_x = add_driver(bpy.context, drivers.PUSH, location=(0.0, 0.0, 1.0), frame=5, **base)
    along_x.rotation_euler = (0.0, 1.5707963267948966, 0.0)
    along_x.scale = (10.0, 10.0, 10.0)
    along_y = add_driver(
        bpy.context, drivers.PUSH, location=(0.0, 0.0, 1.0), frame=6, **{**base, "speed": 3.0}
    )
    along_y.rotation_euler = (-1.5707963267948966, 0.0, 0.0)
    along_y.scale = (10.0, 10.0, 10.0)
    bpy.context.view_layer.update()
    result = bake(bpy.context, [root], {})
    check("每块碎块各被起动两次", result.rehandoffs == 2 * len(shards), f"{result.rehandoffs}")
    dt = 1.0 / 24.0
    worst = 0.0
    for shard in shards:
        speed = (position(shard, 12) - position(shard, 11)) / dt
        worst = max(worst, abs(speed.x - 4.0), abs(speed.y - 3.0), abs(speed.z))
    check("第二次起动没有被丢掉, 速度是两次之和", worst < 0.05, f"{worst:.3f}")


def case_bake_partners():
    """同一会话的资产互相依赖: 其中一个被复位或单独重新烘焙后, 另一个显示已过期"""
    scene = sim_scene()
    left, _left_shards = physical("Left", location=(-1.5, 0.0, 1.0))
    right, _right_shards = physical("Right", location=(1.5, 0.0, 1.0))
    explosion((0.0, 0.0, 1.0), 3.0)
    bake(bpy.context, [left, right], {})
    check(
        "一起烘焙后两个都是输入未变",
        all(simulation_status(r, scene).state == CURRENT for r in (left, right)),
    )
    reset_simulation(bpy.context, [right])
    status = simulation_status(left, scene)
    check(
        "伙伴被复位后左边已过期",
        status.reason == "Another asset of the same simulation changed",
        str(status),
    )
    bake(bpy.context, [left, right], {})
    bake(bpy.context, [left], {})
    status = simulation_status(right, scene)
    check(
        "伙伴单独重新烘焙后右边已过期",
        status.reason == "Another asset of the same simulation changed",
        str(status),
    )
    check("单独重新烘焙的左边是输入未变", simulation_status(left, scene).state == CURRENT)


def case_audit_guards():
    """入口守卫: 碎块带父级时拒绝烘焙; API 直接给复制的资产拒绝; 烘焙进行时物理入口拒绝"""
    scene = sim_scene()
    root, shards = physical("Wall")
    explosion((0.0, 0.0, 1.0), 3.0)
    rig = bpy.data.objects.new("Rig", None)
    bpy.context.collection.objects.link(rig)
    shards[0].parent = rig
    expect_error("碎块带父级时拒绝烘焙", lambda: bake(bpy.context, [root], {}), "has a parent")
    shards[0].parent = None
    copy = root.copy()
    scene.collection.children.link(copy)
    expect_error(
        "API 直接给复制的资产时拒绝烘焙", lambda: bake(bpy.context, [root], {}), "duplicated"
    )
    expect_error(
        "应用物理同样拒绝", lambda: apply_physics(bpy.context, [root], CONCRETE), "duplicated"
    )
    expect_error("移除物理同样拒绝", lambda: remove_physics(bpy.context, [root]), "duplicated")
    bpy.data.collections.remove(copy)
    sim_task.claim(sim_task.ensure_idle)
    try:
        for label, call in (
            ("应用物理", lambda: apply_physics(bpy.context, [root], CONCRETE)),
            ("移除物理", lambda: remove_physics(bpy.context, [root])),
            ("重设静止姿态", lambda: reset_rest(bpy.context, [root])),
        ):
            expect_error(f"烘焙进行时拒绝{label}", call, "Another task")
    finally:
        sim_task.release(sim_task.ensure_idle)
    check(
        "锁释放后物理入口恢复", apply_physics(bpy.context, [root], CONCRETE).shards == len(shards)
    )


def case_bake_session():
    """多资产会话: 一起模拟会相互碰撞; 未参与的资产临时移出并恢复; 环境刚体参与但属性不变"""
    scene = sim_scene()
    # 地面足够大: 碎块以 12 m/s 飞 40 帧约 20 m, 不能从边缘掉下去
    ground = cube("Ground", half=60.0, location=(0.0, 0.0, -60.0))
    # 左边用自由资产: 冻结的碎块被自己没波及的冻结邻块挡住, 飞不到右边, 受阻另有用例
    left, left_shards = physical("Left", location=(-1.2, 0.0, 1.0), activation="FREE")
    right, right_shards = physical("Right", location=(1.2, 0.0, 1.0), activation="SLEEPING")
    _other, other_shards = physical("Other", location=(0.0, 8.0, 1.0), activation="FREE")
    world = scene.rigidbody_world
    world.collection.objects.link(ground)
    ground.rigid_body.type = "PASSIVE"
    for shard in other_shards:
        world.collection.objects.link(shard)
    explosion((-2.6, 0.0, 1.0), 1.8, speed=12.0, lift=0.0)
    before = environment_signature(scene)
    bake(bpy.context, [left, right], {})
    same = asset.sim_record(left)["run"] == asset.sim_record(right)["run"]
    check("两个资产记在同一个会话里", same)
    hit = [s for s in right_shards if displaced(s, 40) > 0.01]
    check("右边休眠的资产被左边飞来的碎块撞动", bool(hit), f"{len(hit)}")
    back = all(s.name in world.collection.objects for s in other_shards)
    check("未参与的资产恢复到刚体世界里", back)
    check("未参与的资产没有被烘焙", all(keyed(s) == () for s in other_shards))
    check("环境刚体留在刚体世界里", "Ground" in world.collection.objects)
    check("环境刚体的签名不变", environment_signature(scene) == before)
    lowest = min(position(s, 40).z for s in left_shards)
    check("碎块落在环境地面上而没有穿过", lowest > -0.5, f"{lowest:.3f}")


def case_bake_cancel():
    """取消: 推进到一半关闭生成器, 场景回到烘焙之前, 上一次的成果原样保留"""
    scene = sim_scene()
    root, shards = physical("Wall")
    explosion((0.0, 0.0, 1.0), 3.0)
    bake(bpy.context, [root], {})
    old_action = asset.sim_action(root)
    old_keys = [keyed(s) for s in shards]
    world = scene.rigidbody_world
    substeps = world.substeps_per_frame
    scene.frame_set(17)
    steps = bake_steps(bpy.context, [root], {"substeps": 25})
    for _index in range(12):
        next(steps)
    check("推进中碎块在刚体世界里", all(s.name in world.collection.objects for s in shards))
    steps.close()
    check("取消后碎块移出刚体世界", not members(scene) & {s.name for s in shards})
    check("取消后世界设置恢复", world.substeps_per_frame == substeps)
    check("取消后回到原来的帧", scene.frame_current == 17)
    check("取消后上一次的成果动作还在", asset.sim_action(root) == old_action)
    check("取消后碎块仍用上一次的关键帧", [keyed(s) for s in shards] == old_keys)
    names = [action.name for action in bpy.data.actions]
    check("取消后没有残留的临时动作", names == [old_action.name], str(names))


def case_bake_failures():
    """写成果与提交两个阶段注入失败: 场景回到烘焙之前, 旧成果保留"""

    def broken(*_args, **_kwargs):
        """注入的失败"""
        raise RuntimeError("injected bake failure")

    for label, target, name in (("写成果", sim_keys, "write_track"), ("提交", asset, "add_run")):
        scene = sim_scene()
        root, shards = physical("Wall")
        explosion((0.0, 0.0, 1.0), 3.0)
        bake(bpy.context, [root], {})
        old_action = asset.sim_action(root)
        old_keys = [keyed(s) for s in shards]
        with patch.object(target, name, broken):
            try:
                bake(bpy.context, [root], {"substeps": 20})
                check(f"{label}失败会抛出", False)
            except RuntimeError as error:
                check(f"{label}失败会抛出", "injected" in str(error))
        check(f"{label}失败后旧成果动作保留", asset.sim_action(root) == old_action)
        check(f"{label}失败后碎块仍用旧关键帧", [keyed(s) for s in shards] == old_keys)
        names = [action.name for action in bpy.data.actions]
        check(f"{label}失败后没有残留动作", names == [old_action.name], str(names))
        check(f"{label}失败后碎块不在刚体世界里", not members(scene) & {s.name for s in shards})
        state = simulation_status(root, scene).state
        check(f"{label}失败后状态仍为输入未变", state == CURRENT, state)


def case_bake_status():
    """过期原因: 驱动, 场景帧率, 重新应用物理, 同一会话的另一个资产, 环境刚体"""
    scene = sim_scene()
    left, _left = physical("Left", location=(-1.5, 0.0, 1.0))
    right, _right = physical("Right", location=(1.5, 0.0, 1.0))
    driver = explosion((0.0, 0.0, 1.0), 3.0)
    # 故意不刷新依赖图: 烘焙要自己刷新, 否则计划用旧位置, 烘焙后马上显示驱动已变
    driver.location.y += 0.2
    bake(bpy.context, [left, right], {})
    after = simulation_status(left, scene)
    check("脚本移动驱动后不刷新直接烘焙, 烘焙后为输入未变", after.state == CURRENT, after)

    def reason():
        """左边资产的过期原因"""
        return simulation_status(left, scene).reason

    driver.location.x += 0.3
    bpy.context.view_layer.update()
    check("移动驱动后过期", reason() == "Drivers changed", reason())
    driver.location.x -= 0.3
    bpy.context.view_layer.update()
    check("移回原处后恢复为输入未变", simulation_status(left, scene).state == CURRENT)
    scene.render.fps = 30
    check("改帧率后过期", reason() == "Frame rate, units or gravity changed", reason())
    scene.render.fps = 24
    apply_physics(bpy.context, [right], {"material": "WOOD"})
    expected = "Another asset of the same simulation changed"
    check("同一会话的另一个资产重新应用物理后过期", reason() == expected, reason())
    apply_physics(bpy.context, [left], {"material": "WOOD"})
    check("自己重新应用物理后过期", reason() == "Physics was applied again", reason())
    bake(bpy.context, [left, right], {})
    box = cube("Box", location=(0.0, 0.0, -3.0))
    scene.rigidbody_world.collection.objects.link(box)
    check("加入新的环境刚体后过期", reason() == "Other rigid bodies changed", reason())


def expect_error(label, call, fragment):
    """调用 call, 期望抛出消息包含 fragment 的错误"""
    try:
        call()
        check(label, False, "没有报错")
    except Exception as error:
        check(label, fragment in message_of(error), message_of(error))


def case_bake_reset_and_guards():
    """复位, 外来动画, 运行锁, 起止帧校验, 已有成果时禁止重设静止姿态"""
    scene = sim_scene()
    root, shards = physical("Wall")
    explosion((0.0, 0.0, 1.0), 3.0)
    bake(bpy.context, [root], {})
    expect_error(
        "有模拟成果时拒绝重设静止姿态",
        lambda: reset_rest(bpy.context, [root]),
        "Reset the simulation",
    )
    count = reset_simulation(bpy.context, [root])
    check("复位处理全部碎块", count == len(shards))
    check("复位后没有成果动作", asset.sim_action(root) is None and not bpy.data.actions)
    check("复位后碎块回到静止姿态", all(s.matrix_world == asset.rest_matrix(s) for s in shards))
    check("复位后模拟状态为未完成", simulation_status(root, scene).state == NONE)
    check("复位后会话记录被清理", asset.runs(scene) == {})
    shards[0].keyframe_insert("location", frame=1)
    expect_error("碎块带外来动画时拒绝", lambda: bake(bpy.context, [root], {}), "own animation")
    shards[0].animation_data_clear()
    custom = {"use_scene_range": False, "frame_start": 30, "frame_end": 30}
    expect_error("结束帧不晚于起始帧时拒绝", lambda: bake(bpy.context, [root], custom), "End Frame")
    sim_task.claim(sim_task.ensure_idle)
    try:
        expect_error("已有任务时拒绝", lambda: bake(bpy.context, [root], {}), "Another task")
    finally:
        sim_task.release(sim_task.ensure_idle)


def case_bake_deterministic():
    """同一场景烘焙两次关键帧逐位一致"""
    sim_scene()
    root, shards = physical("Wall")
    explosion((0.0, 0.0, 1.0), 3.0, spread=0.4, max_spin=6.0)
    bake(bpy.context, [root], {})
    first = [keyed(s) for s in shards]
    bake(bpy.context, [root], {})
    check("两次烘焙的关键帧逐位一致", [keyed(s) for s in shards] == first)


def case_bake_persistence():
    """保存并重新打开后, 成果动作, 会话记录与状态都还在"""
    sim_scene()
    root, shards = physical("Wall")
    explosion((0.0, 0.0, 1.0), 3.0)
    bake(bpy.context, [root], {})
    name, moved_at = root.name, position(shards[0], 30)
    path = Path(tempfile.mkdtemp(prefix="qd_sim_")) / "sim.blend"
    bpy.ops.wm.save_as_mainfile(filepath=str(path), copy=True)
    bpy.ops.wm.open_mainfile(filepath=str(path))
    reopened = bpy.data.collections[name]
    scene = bpy.context.scene
    check("重开后成果动作还在", asset.sim_action(reopened) is not None)
    check("重开后状态为输入未变", simulation_status(reopened, scene).state == CURRENT)
    shard = asset.shards_of(reopened)[0]
    check("重开后回放位置不变", (position(shard, 30) - moved_at).length < 1e-6)


def speeds_over_time(shards, frames, dt):
    """所有碎块逐帧的速度大小里的最大值, 用来核对没有凭空出现的高速"""
    series = tracks(shards, frames)
    return max(
        (track[index + 1] - track[index]).length / dt
        for track in series.values()
        for index in range(len(track) - 1)
    )


def case_roles_vortex():
    """旋涡: 计划里的速度沿绕轴的切向, 没有轴向分量; 休眠的碎块烘焙后确实绕轴逆时针转"""
    sim_scene(gravity=False)
    root, shards = physical("Wall", count=14, activation="SLEEPING")
    swirl = add_driver(
        bpy.context,
        drivers.VORTEX,
        location=(0.0, 0.0, 1.0),
        frame=5,
        speed=6.0,
        falloff="CONSTANT",
        spread=0.0,
        max_spin=0.0,
    )
    swirl.scale = (5.0, 5.0, 5.0)
    bpy.context.view_layer.update()
    expected = plans([root])
    worst_axial, worst_speed = 0.0, 0.0
    for shard in shards:
        events = expected[shard.name].events
        if not events:
            continue
        worst_axial = max(worst_axial, abs(events[0].velocity[2]))
        worst_speed = max(worst_speed, abs(Vector(events[0].velocity).length - 6.0))
    check("旋涡的速度没有轴向分量", worst_axial < 1e-6, f"{worst_axial:.2e}")
    check("旋涡的速度大小等于设定", worst_speed < 1e-6, f"{worst_speed:.2e}")
    bake(bpy.context, [root], {})
    counter, total = 0, 0
    center = Vector((0.0, 0.0, 1.0))
    for shard in shards:
        rest = asset.rest_matrix(shard).translation - center
        moved = position(shard, 7) - asset.rest_matrix(shard).translation
        if moved.length < 1e-4 or rest.xy.length < 1e-3:
            continue
        total += 1
        counter += (rest.x * moved.y - rest.y * moved.x) > 0.0
    check("多数碎块绕轴逆时针转", total > 3 and counter / total > 0.8, f"{counter}/{total}")


def case_roles_zone():
    """区域: 排除的碎块不参与, 不带动画, 停在原位; 锚定的不动; 休眠覆盖改了激活方式; 不给速度"""
    sim_scene(gravity=False)
    root, shards = physical("Wall", count=14, activation="SLEEPING")
    exclude = add_driver(
        bpy.context, drivers.ZONE, location=(-1.0, 0.0, 1.0), zone_action="EXCLUDE"
    )
    exclude.scale = (0.5, 0.5, 0.5)
    anchor = add_driver(bpy.context, drivers.ZONE, location=(1.0, 0.0, 1.0), zone_action="ANCHOR")
    anchor.scale = (0.5, 0.5, 0.5)
    explosion((0.0, 0.0, 1.0), 4.0, speed=6.0)
    expected = plans([root])
    modes = {name: plan.mode for name, plan in expected.items()}
    excluded = [s for s in shards if modes[s.name] == "EXCLUDED"]
    anchored = [s for s in shards if modes[s.name] == "ANCHORED"]
    check("区域排除了一部分碎块", bool(excluded), str(len(excluded)))
    check("区域锚定了一部分碎块", bool(anchored), str(len(anchored)))
    check(
        "被排除与锚定的碎块没有起动事件",
        all(not expected[s.name].events for s in excluded + anchored),
    )
    result = bake(bpy.context, [root], {})
    check("报告里有被排除的碎块数", result.excluded == len(excluded), f"{result.excluded}")
    still = all(keyed(s) == () and displaced(s, 40) < 1e-6 for s in excluded + anchored)
    check("被排除与锚定的碎块没有动画, 停在原位", still)
    check("没有被区域排除或锚定的碎块被炸开", result.moved > 0, str(result.moved))
    check(
        "烘焙后被排除的碎块也不在刚体世界里",
        not members(bpy.context.scene) & {s.name for s in shards},
    )
    # 休眠覆盖: 区域里的碎块按休眠参与, 区域外按资产默认 (冻结)
    sim_scene(gravity=False)
    root, shards = physical("Wall", count=14)
    override = add_driver(
        bpy.context, drivers.ZONE, location=(-1.0, 0.0, 1.0), zone_action="SLEEPING"
    )
    override.scale = (0.9, 0.9, 0.9)
    bpy.context.view_layer.update()
    kinds = {plan.mode for plan in plans([root]).values()}
    check("休眠覆盖只改区域内的激活方式", kinds == {"SLEEPING", "FROZEN"}, str(kinds))


def case_roles_curve_flow():
    """曲线方向: 新建与转换的类型检查, 贝塞尔与多段线读成折线, 速度沿切线, 管半径取倒角深度"""
    sim_scene(gravity=False)
    created = add_driver(bpy.context, drivers.CURVE_FLOW, location=(0.0, 0.0, 1.0))
    check("新建的曲线方向驱动是曲线物体", created.type == "CURVE")
    check("新建的曲线有三个控制点", len(drivers.snapshot(created).path) == 3)
    box = cube("Box")
    empty = bpy.data.objects.new("Plain", None)
    bpy.context.collection.objects.link(empty)
    expect_error("曲线方向不能设在网格上", lambda: make_driver(box, drivers.CURVE_FLOW), "curve")
    expect_error(
        "曲线方向不能设在空物体上", lambda: make_driver(empty, drivers.CURVE_FLOW), "curve"
    )
    expect_error("弹道不能设在网格上", lambda: make_driver(box, drivers.PROJECTILE), "projectile")
    expect_error("旋涡不能设在曲线上", lambda: make_driver(created, drivers.VORTEX), "empty")
    # 贝塞尔: 端点是控制点的世界坐标, 点数是分辨率加一, 倒角深度乘缩放是管半径
    data = bpy.data.curves.new("Bezier", "CURVE")
    data.dimensions = "3D"
    data.bevel_depth = 0.25
    spline = data.splines.new("BEZIER")
    spline.bezier_points.add(1)
    for point, co in zip(spline.bezier_points, ((0.0, 0.0, 0.0), (4.0, 0.0, 0.0)), strict=True):
        point.co = co
        point.handle_left_type = point.handle_right_type = "VECTOR"
    obj = bpy.data.objects.new("Bezier", data)
    obj.location = (1.0, 2.0, 3.0)
    obj.scale = (2.0, 2.0, 2.0)
    bpy.context.collection.objects.link(obj)
    make_driver(obj, drivers.CURVE_FLOW)
    bpy.context.view_layer.update()
    snap = drivers.snapshot(obj)
    check(
        "贝塞尔读成分辨率加一个点", len(snap.path) == spline.resolution_u + 1, str(len(snap.path))
    )
    check("折线起点是第一个控制点的世界坐标", Vector(snap.path[0]) == Vector((1.0, 2.0, 3.0)))
    check(
        "折线终点是最后一个控制点的世界坐标",
        (Vector(snap.path[-1]) - Vector((9.0, 2.0, 3.0))).length < 1e-5,
    )
    check("管半径取倒角深度乘缩放", abs(snap.tube_radius - 0.5) < 1e-6, f"{snap.tube_radius}")
    # 一排碎块: 速度沿曲线的切线 (+X), 离曲线更远的碎块在管外; 先删掉上面建的驱动, 免得速度叠加
    for leftover in (created, obj):
        bpy.data.objects.remove(leftover)
    root, shards = physical("Wall", count=14)
    flow = add_driver(
        bpy.context,
        drivers.CURVE_FLOW,
        location=(-2.0, 0.0, 1.0),
        frame=5,
        speed=5.0,
        falloff="CONSTANT",
        spread=0.0,
        max_spin=0.0,
        tube_radius=0.4,
    )
    flow.data.splines[0].points[0].co = (0.0, 0.0, 0.0, 1.0)
    flow.data.splines[0].points[1].co = (2.0, 0.0, 0.0, 1.0)
    flow.data.splines[0].points[2].co = (4.0, 0.0, 0.0, 1.0)
    bpy.context.view_layer.update()
    expected = plans([root])
    hit = [plan.events[0].velocity for plan in expected.values() if plan.events]
    check("曲线管内的碎块被起动", 0 < len(hit) < len(shards), f"{len(hit)}")
    check(
        "速度沿曲线的切线",
        all(abs(v[0] - 5.0) < 1e-6 and abs(v[1]) < 1e-6 and abs(v[2]) < 1e-6 for v in hit),
    )


def case_projectile():
    """弹道: 入口坑, 通道, 出口坑与穿透预算; 材料阻力; 事件时刻; 飞行动画与复位; 源物体缺失报错"""
    sim_scene(gravity=False, end=60)
    root, shards = physical("Wall", count=40, activation="SLEEPING")
    params = {
        "frame": 3,
        "bullet_speed": 24.0,
        "falloff": "CONSTANT",
        "spread": 0.0,
        "max_spin": 0.0,
        "entry_radius": 0.5,
        "channel_radius": 0.3,
        "exit_radius": 0.6,
    }
    bullet = add_driver(
        bpy.context, drivers.PROJECTILE, location=(-3.0, 0.0, 1.0), penetration=0.3, **params
    )
    bullet.rotation_euler = (0.0, 1.5707963267948966, 0.0)
    # 先刷新: 父逆矩阵要用旋转之后的世界矩阵算, 否则子物体的起点会偏
    bpy.context.view_layer.update()
    slug = cube("Slug", half=0.05, location=(-3.0, 0.0, 1.0))
    slug.parent = bullet
    slug.matrix_parent_inverse = bullet.matrix_world.inverted()
    bpy.context.view_layer.update()
    session = sim_session.build(bpy.context, [root], SIM_SCHEMA.resolve({}))
    flight = session.flights[bullet.name][0]
    kinds = [strike.kind for strike in flight.strikes]
    check(
        "混凝土厚墙: 只有入口坑与通道, 子弹停在墙里",
        kinds == ["ENTRY", "CHANNEL"] and flight.stop_arc is not None,
        str(kinds),
    )
    check("子弹停在入口之后 0.3 处", abs(flight.stop_arc - 2.3) < 1e-3, f"{flight.stop_arc}")
    entry = flight.strikes[0]
    check("入口在墙面上", abs(entry.start[0] + 1.0) < 1e-4, f"{entry.start}")
    check("入口坑把碎块抛回外侧", entry.direction[0] < -0.99, f"{entry.direction}")
    expected = {p.shard.name: p.plan for p in session.participants}
    movers = [name for name, plan in expected.items() if plan.events]
    check(
        "只有入口坑与通道范围内的碎块被起动",
        0 < len(movers) < len(shards) / 2,
        f"{len(movers)}/{len(shards)}",
    )
    frames = {expected[name].events[0].frame for name in movers}
    check(
        "起动帧由弹速换算: 入口坑在第 5 帧, 通道不晚于第 6 帧",
        min(frames) == 3 + 2 and max(frames) <= 3 + 3,
        str(sorted(frames)),
    )
    result = bake(bpy.context, [root], {})
    check("烘焙后有碎块被打动", result.moved > 0, str(result.moved))
    # 飞行动画: 发射帧之前停在原位, 之后沿路径飞到停点, 停下后保持
    positions = {}
    for frame in (1, 3, 6, 50):
        bpy.context.scene.frame_set(frame)
        positions[frame] = slug.matrix_world.translation.copy()
    check(
        "发射帧之前弹体在起点",
        abs(positions[1].x + 3.0) < 1e-4 and abs(positions[3].x + 3.0) < 1e-4,
    )
    check(
        "弹体飞到停点并保持",
        abs(positions[6].x + 0.7) < 1e-3 and abs(positions[50].x + 0.7) < 1e-3,
        f"{positions[6].x}",
    )
    check("烘焙写出了飞行动作", bool(flight_actions()))
    reset_simulation(bpy.context, [root])
    bpy.context.scene.frame_set(30)
    check(
        "复位后弹体回到起点且没有动画",
        abs(slug.matrix_world.translation.x + 3.0) < 1e-4 and slug.animation_data.action is None,
    )
    check("复位后飞行动作被删除", not flight_actions())
    # 薄板打穿: 预算足够时有出口坑, 子弹继续飞
    bullet.qd_driver.penetration = 5.0
    bpy.context.view_layer.update()
    session = sim_session.build(bpy.context, [root], SIM_SCHEMA.resolve({}))
    flight = session.flights[bullet.name][0]
    kinds = [strike.kind for strike in flight.strikes]
    check(
        "预算足够时打穿并有出口坑",
        kinds == ["ENTRY", "CHANNEL", "EXIT"] and flight.stop_arc is None,
        str(kinds),
    )
    check("出口在墙的另一面", abs(flight.strikes[-1].start[0] - 1.0) < 1e-4)
    # 材料阻力: 金属把同样的预算消耗得更快
    bullet.qd_driver.penetration = 0.3
    apply_physics(bpy.context, [root], {"material": "METAL", "activation": "SLEEPING"})
    bpy.context.view_layer.update()
    session = sim_session.build(bpy.context, [root], SIM_SCHEMA.resolve({}))
    stop = session.flights[bullet.name][0].stop_arc
    check("金属阻力 4: 停在入口之后 0.075 处", abs(stop - 2.075) < 1e-3, f"{stop}")
    # 源物体被删除时报错
    source = asset.source_of(root)
    bpy.data.objects.remove(source)
    expect_error(
        "源物体被删除时弹道报错",
        lambda: sim_session.build(bpy.context, [root], SIM_SCHEMA.resolve({})),
        "source object",
    )


def flight_actions():
    """场景里的飞行动作"""
    return [action for action in bpy.data.actions if action.name.startswith("QD_Flight_")]


def case_mass_response():
    """质量响应: 同样的位置与衰减下, 比中位数轻的碎块更快, 重的更慢; 为 0 时全部相同"""
    sim_scene(gravity=False)
    root, shards = physical("Wall", count=14)
    explosion((0.0, 0.0, 1.0), 4.0, speed=6.0, mass_response=1.0)
    expected = plans([root])
    masses = {s.name: s.rigid_body.mass for s in shards}
    light = min(masses, key=masses.get)
    heavy = max(masses, key=masses.get)
    speed = {name: Vector(expected[name].events[0].velocity).length for name in (light, heavy)}
    check("轻的碎块比重的快", speed[light] > speed[heavy], f"{speed}")
    check(
        "系数限制在 0.1 到 10 倍之间",
        0.6 - 1e-3 <= speed[heavy] and speed[light] <= 60.0 + 1e-3,
        f"{speed}",
    )
    flat = plans_with(root, mass_response=0.0)
    speeds = {round(Vector(p.events[0].velocity).length, 4) for p in flat.values() if p.events}
    check("响应为 0 时速度只取决于距离", len(speeds) == 1, f"{len(speeds)} 种速度")


def plans_with(root, **changes):
    """改写场景里第一个驱动的参数后重新编译计划"""
    obj = drivers.driver_objects(bpy.context.scene)[0]
    drivers.DRIVER_SCHEMA.write(getattr(obj, drivers.ATTRIBUTE), changes)
    bpy.context.view_layer.update()
    return plans([root])


def case_quality_and_substeps():
    """质量档: 终稿把子步提高到建议值并记在报告里, 上限截断时说明; 预览按设定; 状态仍为输入未变"""
    scene = sim_scene(gravity=False)
    root, _shards = physical("Wall", count=14)
    explosion((0.0, 0.0, 1.0), 3.0, speed=40.0)
    draft = bake(bpy.context, [root], {"substeps": 1})
    check("预览档按设定的子步烘焙", draft.substeps == 1 and not draft.raised)
    final = bake(bpy.context, [root], {"substeps": 1, "quality": "FINAL"})
    check(
        "终稿档提高了子步",
        final.raised and final.substeps == min(200, final.suggested) > 1,
        f"{final.substeps} {final.suggested}",
    )
    check("提高后的子步没有被截断", not final.capped)
    check(
        "子步足够时终稿不改动设定",
        not bake(bpy.context, [root], {"substeps": 200, "quality": "FINAL"}).raised,
    )
    check("终稿烘焙后状态为输入未变", simulation_status(root, scene).state == CURRENT)
    explosion((0.0, 0.0, 1.0), 3.0, speed=5000.0)
    huge = bake(bpy.context, [root], {"substeps": 1, "quality": "FINAL"})
    check(
        "建议值超过上限时截断并说明",
        huge.capped and huge.substeps == 200,
        f"{huge.substeps} {huge.suggested}",
    )
    sim_scene(gravity=False)
    root, _shards = physical("Wall", count=14)
    check("没有驱动时没有建议值", bake(bpy.context, [root], {"quality": "FINAL"}).suggested == 0)


def case_affected_and_preview():
    """受影响的碎块与计划预览: 与烘焙编译的计划一致; 箭头线段数与颜色; 没应用物理时报错"""
    sim_scene(gravity=False)
    root, shards = physical("Wall", count=14)
    explosion((-1.3, 0.0, 1.0), 1.0, wave_speed=12.0)
    expected = plans([root])
    found = affected_shards(bpy.context, [root])
    check(
        "受影响的碎块就是计划里有事件的碎块",
        {s.name for s in found} == {n for n, p in expected.items() if p.events},
    )
    preview = plan_preview(bpy.context, [root])
    entries = preview[next(iter(preview))]
    check("计划预览按碎块路径列出计划", len(entries) == len(shards), f"{len(entries)}")
    lines = preview_lines(bpy.context, [root], 0.1, True)
    check(
        "每块受影响的碎块一根箭头 (箭杆加两条头部线)",
        len(lines) == 3 * len(found),
        f"{len(lines)} {len(found)}",
    )
    colors = {tuple(round(c, 3) for c in line[2]) for line in lines}
    check("按起动时刻着色时有渐变色", len(colors) > 1, str(len(colors)))
    plain = {tuple(line[2]) for line in preview_lines(bpy.context, [root], 0.1, False)}
    check("不按时间着色时是单色", len(plain) == 1)
    shafts = sorted((Vector(line[1]) - Vector(line[0])).length for line in lines[0::3])
    wanted = sorted(
        0.1 * Vector(p.events[0].velocity).length for p in expected.values() if p.events
    )
    check(
        "箭杆长度等于速度乘箭头比例",
        all(abs(a - b) < 1e-6 for a, b in zip(shafts, wanted, strict=True)),
    )
    remove_physics(bpy.context, [root])
    expect_error(
        "没应用物理时受影响的碎块报错",
        lambda: affected_shards(bpy.context, [root]),
        "Apply physics",
    )


def case_physics_summary_and_resistance():
    """物理记录里有总质量与不封闭数; 穿透阻力随材料联动写入并记录"""
    reset()
    root, shards = fractured()
    apply_physics(bpy.context, [root], {"material": "METAL"})
    record = asset.physics_record(root)
    total = sum(s.rigid_body.mass for s in shards)
    check(
        "记录里的总质量等于各碎块质量之和",
        abs(record["mass"] - total) < 1e-6 * total,
        f"{record['mass']} {total}",
    )
    check("金属的穿透阻力是 4", record["resistance"] == 4.0)
    check("记录里有不封闭的碎块数", record["open_meshes"] == 0)
    apply_physics(bpy.context, [root], {"material": "CONCRETE"})
    check("换成混凝土后穿透阻力是 1", asset.physics_record(root)["resistance"] == 1.0)
    apply_physics(bpy.context, [root], {"material": "CUSTOM", "resistance": 2.5})
    check("自定义材料保留给定的穿透阻力", asset.physics_record(root)["resistance"] == 2.5)


def case_bake_partial_and_multi():
    """部分覆盖与多驱动: 两个驱动先后波及同一面冻结的墙, 不出现凭空的高速

    休眠碎块再被推向冻结的墙时受阻
    """
    sim_scene(gravity=False)
    root, shards = physical("Wall", count=14)
    explosion((-1.3, 0.0, 1.0), 1.0, frame=5)
    explosion((-1.3, 0.0, 1.0), 1.4, frame=9, speed=4.0)
    result = bake(bpy.context, [root], {})
    fastest = speeds_over_time(shards, range(1, 41), 1.0 / 24.0)
    check("两个驱动叠加后没有高于驱动速度之和的碎块", fastest < 6.0 + 4.0 + 1.0, f"{fastest:.2f}")
    check("冻结的墙里被挡住的起动计入报告", result.blocked > 0, str(result.blocked))
    # 途中起动: 休眠的碎块先被推出去, 之后又被第二个驱动推向右边冻结的墙
    sim_scene(gravity=False)
    mover, mover_shards = physical("Mover", location=(-1.2, 0.0, 1.0), activation="SLEEPING")
    wall, wall_shards = physical("Wall", location=(1.2, 0.0, 1.0))
    explosion((-2.6, 0.0, 1.0), 1.8, frame=4, speed=6.0)
    explosion((-2.6, 0.0, 1.0), 1.8, frame=14, speed=6.0)
    result = bake(bpy.context, [mover, wall], {})
    check("途中起动撞上冻结的墙时受阻", result.blocked > 0, str(result.blocked))
    check("冻结的墙全程不动", all(displaced(s, 40) < 1e-6 for s in wall_shards))
    fastest = speeds_over_time(mover_shards, range(1, 41), 1.0 / 24.0)
    check("途中受阻后没有凭空的高速", fastest < 6.0 * 2 + 2.0, f"{fastest:.2f}")


def case_ground():
    """预设地面: 有厚度的静态盒体刚体, 顶面贴齐资产最低点, 重复添加只重新对齐

    失败撤回, 模拟里碎块落在地面上
    """
    sim_scene(gravity=True, end=48)
    scene = bpy.context.scene
    root, shards = physical("Wall", location=(2.0, 1.0, 3.0), activation="FREE")
    lowest = min((asset.rest_matrix(s) @ v.co).z for s in shards for v in s.data.vertices)
    before_objects = len(bpy.data.objects)
    result = add_ground(bpy.context, [root])
    ground = result.ground
    check("新建了一块地面", result.created and ground.name == "QD_Ground")
    check("地面是被动刚体", ground.rigid_body.type == "PASSIVE")
    check("碰撞形状是盒体", ground.rigid_body.collision_shape == "BOX")
    check("地面在刚体世界里", ground.name in scene.rigidbody_world.collection.objects)
    check("地面在场景里可见", ground.name in scene.collection.objects)
    top = max(v.co.z for v in ground.data.vertices) + ground.location.z
    bottom = min(v.co.z for v in ground.data.vertices) + ground.location.z
    check("顶面与资产最低点齐平", abs(top - lowest) < 1e-5, f"{top:.4f}/{lowest:.4f}")
    check("地面有厚度", abs((top - bottom) - 1.0) < 1e-5, f"{top - bottom:.3f}")
    check("地面水平范围覆盖资产", result.size >= 200.0, f"{result.size:.1f}")
    check("物体缩放保持 1", tuple(ground.scale) == (1.0, 1.0, 1.0))
    again = add_ground(bpy.context, [root])
    check("重复添加不再新建", not again.created and again.ground == ground)
    grounds = [obj for obj in bpy.data.objects if "_qd_ground" in obj]
    check("场景里只有一块地面", len(grounds) == 1 and len(bpy.data.objects) == before_objects + 1)
    check(
        "重新对齐后旧网格被回收",
        not [m for m in bpy.data.meshes if m.users == 0 and m.name.startswith("QD_Ground")],
    )
    # 地面作为环境刚体让模拟成果在它变化时过期, 碎块自由下落后停在地面上
    result_bake = bake(bpy.context, [root], {})
    check("烘焙能带地面一起完成", result_bake.moved > 0)
    scene.frame_set(48)
    lowest_after = min((s.matrix_world @ v.co).z for s in shards for v in s.data.vertices)
    check(
        "自由下落的碎块没有穿过地面", lowest_after > top - 0.1, f"{lowest_after:.3f} 对 {top:.3f}"
    )
    check("烘焙后状态为输入未变", simulation_status(root, scene).state == CURRENT)
    ground.location.z -= 0.5
    check("移动地面后模拟成果过期", simulation_status(root, scene).state == OUTDATED)
    # 失败时撤回: 没有刚体世界的场景里添加失败, 不留下世界与物体
    reset_simulation(bpy.context, [root])
    for obj in list(bpy.data.objects):
        if "_qd_ground" in obj:
            bpy.data.objects.remove(obj)
    # 测试自己删掉地面物体后网格成了孤立数据, 先清掉, 下面才能判断失败有没有留下网格
    for mesh in [m for m in bpy.data.meshes if m.name.startswith("QD_Ground")]:
        bpy.data.meshes.remove(mesh)
    count = len(bpy.data.objects)
    with patch.object(sim_ground_module.rigidbody, "link", side_effect=RuntimeError("injected")):
        try:
            add_ground(bpy.context, [root])
            failed = False
        except RuntimeError:
            failed = True
    check("注入失败时抛出", failed)
    check("失败后没有残留地面", len(bpy.data.objects) == count)
    check(
        "失败后没有残留地面网格", not [m for m in bpy.data.meshes if m.name.startswith("QD_Ground")]
    )
    # 守卫: 有长任务在运行时拒绝
    with sim_task.holding():
        try:
            add_ground(bpy.context, [root])
            refused = False
        except busy.BusyError:
            refused = True
    check("有任务运行时拒绝添加地面", refused)


def horizontal_median(shards, frame):
    """碎块在 frame 帧相对静止位置的水平位移的中位数"""
    bpy.context.scene.frame_set(frame)
    moved = []
    for shard in shards:
        delta = shard.matrix_world.translation - asset.rest_matrix(shard).translation
        moved.append(Vector((delta.x, delta.y, 0.0)).length)
    return sorted(moved)[len(moved) // 2]


def case_blast_with_spin():
    """整块被爆炸覆盖且带自转时, 冻结碎块仍然飞出去: 紧贴的碎块转动扫进彼此不能把平移速度压到零"""
    results = {}
    for activation in ("FROZEN", "SLEEPING"):
        sim_scene(gravity=True, end=48)
        root, shards = physical("Blast", location=(0.0, 0.0, 1.0), count=40, activation=activation)
        add_ground(bpy.context, [root])
        # 默认的随机锥角与最大自转, 不是核对速度时用的零值
        explosion((0.0, 0.0, 1.0), 4.0, frame=10, spread=0.2617994, max_spin=6.2831853)
        result = bake(bpy.context, [root], {})
        results[activation] = horizontal_median(shards, 48)
        check(f"{activation} 烘焙完成且碎块都动了", result.moved == len(shards), str(result.moved))
    check("冻结碎块被炸出相当的距离", results["FROZEN"] > 3.0, f"{results['FROZEN']:.2f} m")
    check(
        "冻结与休眠的飞出距离同一量级",
        results["FROZEN"] > 0.5 * results["SLEEPING"],
        f"{results['FROZEN']:.2f} / {results['SLEEPING']:.2f} m",
    )


def case_projectile_off_origin():
    """弹道: 源物体不在原点或有旋转缩放时, 入口与出口的世界坐标仍然正确

    修复前求交树用源物体的局部坐标而路径点是世界坐标, 源物体一离开原点命中位置就整体错位;
    现有弹道用例的源物体在原点, 掩盖了这个问题
    """
    for label, location, rotation, scale in (
        ("平移到 x=5", (5.0, 0.0, 1.0), (0.0, 0.0, 0.0), 1.0),
        ("平移加绕 Z 转 45 度", (5.0, 0.0, 1.0), (0.0, 0.0, 0.7853981633974483), 1.0),
        ("平移加缩放 2 倍", (5.0, 0.0, 1.0), (0.0, 0.0, 0.0), 2.0),
    ):
        sim_scene(gravity=False, end=20)
        source = cube("Wall", half=scale, location=location)
        source.rotation_euler = rotation
        seeds(source, 20, 0.9 * scale, 7)
        bpy.context.view_layer.update()
        result = generate_fragments(bpy.context, [source], {**FRACTURE, "collection_name": "Out"})
        root = result.source_to_asset[source]
        apply_physics(bpy.context, [root], {"material": "CONCRETE", "activation": "SLEEPING"})

        bullet = add_driver(
            bpy.context,
            drivers.PROJECTILE,
            location=(location[0] - 6.0, 0.0, location[2]),
            penetration=10.0,
            frame=3,
            bullet_speed=24.0,
            falloff="CONSTANT",
            spread=0.0,
            max_spin=0.0,
        )
        bullet.rotation_euler = (0.0, 1.5707963267948966, 0.0)
        bpy.context.view_layer.update()

        session = sim_session.build(bpy.context, [root], SIM_SCHEMA.resolve({}))
        flight = session.flights[bullet.name][0]
        entry = next(s for s in flight.strikes if s.kind == "ENTRY")
        leaving = next((s for s in flight.strikes if s.kind == "EXIT"), None)
        # 源物体朝 X 方向的半宽: 未旋转时是 scale, 绕 Z 转 45 度时是 scale 乘根号 2
        half = scale * (1.4142135623730951 if rotation[2] else 1.0)
        check(
            f"{label}: 入口点在源物体朝 -X 的表面上",
            abs(entry.start[0] - (location[0] - half)) < 1e-3,
            f"入口 {entry.start}, 期望 x={location[0] - half:.3f}",
        )
        check(
            f"{label}: 出口点在源物体朝 +X 的表面上",
            leaving is not None and abs(leaving.start[0] - (location[0] + half)) < 1e-3,
            f"出口 {leaving.start if leaving else None}, 期望 x={location[0] + half:.3f}",
        )


def case_zero_scale_driver():
    """零缩放或零显示尺寸的驱动被拒绝, 而不是把作用范围变成整个场景或让方向计算崩溃"""
    sim_scene(gravity=False, end=10)
    root, _shards = physical("Wall", count=8, activation="FROZEN")
    normal = explosion((0.0, 0.0, 1.0), 2.0)
    check("正常缩放的驱动快照成功", drivers.snapshot(normal) is not None)

    for label, apply in (
        ("某轴缩放为 0", lambda obj: setattr(obj, "scale", (0.0, 1.0, 1.0))),
        ("全部缩放为 0", lambda obj: setattr(obj, "scale", (0.0, 0.0, 0.0))),
        ("显示尺寸为 0", lambda obj: setattr(obj, "empty_display_size", 0.0)),
    ):
        obj = explosion((0.0, 0.0, 1.0), 2.0)
        apply(obj)
        bpy.context.view_layer.update()
        expect_error(f"{label} 的驱动被拒绝", lambda o=obj: drivers.snapshot(o), "zero scale")

    # 负缩放是合法的: 范围取绝对值, 轴向跟着翻转
    negative = explosion((0.0, 0.0, 1.0), 2.0)
    negative.scale = (-2.0, -2.0, -2.0)
    bpy.context.view_layer.update()
    snapshot = drivers.snapshot(negative)
    check("负缩放的驱动仍然可用", snapshot.axis[2] < -0.99, str(snapshot.axis))

    # 烘焙时遇到退化的驱动按领域错误报告, 不崩溃
    broken = explosion((0.0, 0.0, 1.0), 2.0)
    broken.scale = (0.0, 1.0, 1.0)
    bpy.context.view_layer.update()
    expect_error("烘焙拒绝退化的驱动", lambda: bake(bpy.context, [root], {}), "zero scale")


def case_physics_rev_survives_removal():
    """移除物理后重新应用, 修订号不回退, 模拟状态判为已过期而不是输入未变"""
    sim_scene(gravity=False, end=10)
    root, _shards = physical("Wall", count=8, activation="FROZEN")
    explosion((0.0, 0.0, 1.0), 2.0)
    first = asset.physics_record(root)["rev"]
    bake(bpy.context, [root], {})
    check("烘焙后状态为输入未变", simulation_status(root, bpy.context.scene).state == CURRENT)

    remove_physics(bpy.context, [root])
    check("移除物理后没有生效记录", asset.physics_record(root) is None)

    # 换一个材料重新应用: 质量与摩擦都变了, 修订号必须比上一次大
    apply_physics(bpy.context, [root], {"material": "METAL"})
    second = asset.physics_record(root)["rev"]
    check("重新应用后修订号递增", second > first, f"{first} -> {second}")

    status = simulation_status(root, bpy.context.scene)
    check(
        "改材料后模拟判为已过期而不是输入未变",
        status.state == OUTDATED,
        f"{status.state} {status.reason}",
    )

    revisions = []
    for _ in range(3):
        apply_physics(bpy.context, [root], {"material": "CONCRETE"})
        revisions.append(asset.physics_record(root)["rev"])
    check("连续应用的修订号单调递增", revisions == sorted(set(revisions)), str(revisions))


def case_ground_normals_face_out():
    """预设地面的六个面法线朝外, 朝下的起动被地面挡住并计入报告

    修复前绕序让法线全部朝内, 起动受阻判定把朝下的起动误判成没有顶着墙
    """
    sim_scene(gravity=False, end=10)
    root, _shards = physical("Wall", count=8, activation="FROZEN")
    added = add_ground(bpy.context, [root])
    mesh = added.ground.data
    outward = []
    for polygon in mesh.polygons:
        center = sum((mesh.vertices[index].co for index in polygon.vertices), Vector()) / len(
            polygon.vertices
        )
        outward.append(polygon.normal.dot(center.normalized()) > 0.0)
    check("预设地面六个面的法线都朝外", all(outward), str(outward))

    # 整面墙被向下推, 压在地面上
    push = add_driver(
        bpy.context,
        drivers.PUSH,
        location=(0.0, 0.0, 1.0),
        frame=5,
        speed=6.0,
        falloff="CONSTANT",
        spread=0.0,
        max_spin=0.0,
    )
    push.rotation_euler = (3.141592653589793, 0.0, 0.0)
    push.scale = (5.0, 5.0, 5.0)
    bpy.context.view_layer.update()
    result = bake(bpy.context, [root], {})
    check("向下推的起动被预设地面挡住并计入报告", result.blocked > 0, str(result.blocked))

    scene = bpy.context.scene
    lowest = float("inf")
    for frame in (5, 6, 8):
        scene.frame_set(frame)
        lowest = min(
            lowest, min(shard.matrix_world.translation.z for shard in asset.shards_of(root))
        )
    check("碎块没有被推进地面以下", lowest > added.top - 1.0, f"{lowest:.3f} 对 {added.top:.3f}")


def main():
    """注册插件后运行全部场景"""
    registration.register()
    harness.run_cases(CASES)


# 全部场景, 按顺序逐个运行; 会重新打开文件的场景放在最后
CASES = (
    case_physics_apply,
    case_physics_units,
    case_physics_reapply,
    case_physics_rollback,
    case_physics_remove_and_rest,
    case_material_link,
    case_drivers,
    case_bake_handoff,
    case_bake_frozen_anchor,
    case_bake_blocked,
    case_scaled_scan,
    case_bake_partial_and_multi,
    case_bake_rehandoff,
    case_bake_rehandoff_keeps_momentum,
    case_bake_consecutive_events,
    case_bake_partners,
    case_audit_guards,
    case_bake_session,
    case_bake_cancel,
    case_bake_failures,
    case_bake_status,
    case_bake_reset_and_guards,
    case_roles_vortex,
    case_roles_zone,
    case_roles_curve_flow,
    case_projectile,
    case_projectile_off_origin,
    case_zero_scale_driver,
    case_physics_rev_survives_removal,
    case_ground_normals_face_out,
    case_mass_response,
    case_quality_and_substeps,
    case_affected_and_preview,
    case_physics_summary_and_resistance,
    case_bake_deterministic,
    case_ground,
    case_blast_with_spin,
    # 会重新打开文件, 放在最后
    case_bake_persistence,
)

main()
