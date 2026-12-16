"""阶段入口 - 新建驱动物体, 或把已有的物体设为驱动; 计划预览与受影响的碎块

参数经驱动规格校验后写入; 计划预览与模拟烘焙用同一个编译函数, 所以看到的初始条件就是实际使用的
"""

import bmesh
import bpy

from ...common import asset, drivers, impulse, planning, rigidbody, shards
from .constants import (
    CURVE_POINTS,
    CURVE_ROLES,
    DISPLAY_TYPES,
    DRIVER_COLLECTION,
    OBJECT_NAMES,
)
from .errors import DriverError


def driver_collection(scene):
    """取场景里放驱动物体的集合, 没有时新建并链接到场景根集合

    scene 场景
    返回 驱动集合
    """
    collection = bpy.data.collections.get(DRIVER_COLLECTION)
    if collection is None:
        collection = bpy.data.collections.new(DRIVER_COLLECTION)
    # 集合可能存在但没链接进当前场景 (例如换了场景), 补链接
    if collection.name not in scene.collection.children:
        scene.collection.children.link(collection)
    return collection


def default_frame(context):
    """新驱动的起动帧: 当前帧, 但不早于烘焙起始帧之后的第一帧; 烘焙起始帧取模拟烘焙的设置

    起始帧是静止姿态, 起动最早在它的下一帧, 与烘焙时的起动帧钳制一致
    context Blender 上下文
    返回 帧号
    """
    return max(plan_timing(context).frame_start + 1, context.scene.frame_current)


def _new_object(role):
    """新建角色对应的物体: 曲线方向是一条三点折线, 其余是显示类型合适的空物体

    role 驱动角色
    返回 新建的物体, 还没有链接进任何集合
    """
    name = OBJECT_NAMES[role]
    # 曲线方向要曲线物体: 一条三点的多段线, 用户再拖动控制点
    if role == drivers.CURVE_FLOW:
        data = bpy.data.curves.new(name, "CURVE")
        data.dimensions = "3D"
        spline = data.splines.new("POLY")
        spline.points.add(len(CURVE_POINTS) - 1)
        for point, co in zip(spline.points, CURVE_POINTS, strict=True):
            point.co = (*co, 1.0)
        return bpy.data.objects.new(name, data)
    # 碰撞体要网格物体: 新建一个默认代理立方体供用户 K 帧或替换网格
    if role == drivers.COLLIDER:
        data = bpy.data.meshes.new(name)
        bm = bmesh.new()
        try:
            bmesh.ops.create_cube(bm, size=0.5)
            bm.to_mesh(data)
        finally:
            bm.free()
        return bpy.data.objects.new(name, data)
    # 其余角色是空物体, 显示类型 (球, 箭头, 圆环, 立方体) 就是作用范围的形状
    obj = bpy.data.objects.new(name, None)
    obj.empty_display_type = DISPLAY_TYPES[role]
    obj.empty_display_size = 1.0
    return obj


# 新建或首次转换为碰撞体时的推荐扩散初值, 开箱即可呈现明显的波前扩散效果
COLLIDER_DEFAULTS = {"wave_speed": 8.0, "speed": 2.0}


def add_driver(context, role, *, location=None, **params):
    """在 location 处新建一个驱动物体, 默认放在 3D 游标处; params 是驱动参数, 经规格校验后写入

    参数不合法时新建的物体与数据一并删除, 不留下半成品
    context Blender 上下文
    role 驱动角色
    location 放置的位置, 缺省取 3D 游标
    params 驱动参数, 缺省的字段取规格默认值, 起动帧缺省取 default_frame
    返回 新建的驱动物体
    """
    if role not in OBJECT_NAMES:
        raise DriverError("Unknown driver type")
    scene = context.scene
    obj = _new_object(role)
    obj.location = scene.cursor.location if location is None else location
    driver_collection(scene).objects.link(obj)
    extras = COLLIDER_DEFAULTS if role == drivers.COLLIDER else {}
    values = {"role": role, "frame": default_frame(context), **extras, **params}
    try:
        drivers.DRIVER_SCHEMA.write(getattr(obj, drivers.ATTRIBUTE), values)
    except Exception:
        # 参数不合法: 删除刚建的物体与其新建的数据块, 再把原异常抛出
        data = obj.data
        bpy.data.objects.remove(obj)
        if data is not None and data.users == 0:
            bpy.data.batch_remove([data])
        raise
    return obj


def _check_target(obj, role):
    """物体的类型要与角色匹配: 碰撞体只能用非碎块网格, 曲线方向用曲线, 弹道空物体与曲线都行, 其余用空物体

    obj 要设为驱动的物体, 可以为 None
    role 驱动角色
    """
    if role not in OBJECT_NAMES:
        raise DriverError("Unknown driver type")
    if role == drivers.COLLIDER:
        if obj is None or obj.type != "MESH" or shards.asset_of(obj) is not None:
            raise DriverError("Select a mesh object (not a shard) to use as a collider")
        return
    if role == drivers.CURVE_FLOW and (obj is None or obj.type != "CURVE"):
        raise DriverError("Select a curve to use as a driver of this type")
    if role == drivers.PROJECTILE and (obj is None or obj.type not in ("EMPTY", "CURVE")):
        raise DriverError("Select an empty or a curve to use as a projectile")
    # 其余角色 (爆炸, 推力, 旋涡, 区域) 只能用空物体
    if role not in CURVE_ROLES and (obj is None or obj.type != "EMPTY"):
        raise DriverError("Select an empty to use as a driver")


def make_driver(obj, role):
    """把已有的物体设为驱动, 空物体的显示类型改成与角色一致; 首次设为碰撞体时填入推荐扩散初值

    obj 要设为驱动的物体
    role 驱动角色
    返回 obj 本身
    """
    _check_target(obj, role)
    # 空物体的显示类型决定作用范围的形状, 要与角色一致
    if obj.type == "EMPTY":
        obj.empty_display_type = DISPLAY_TYPES[role]
    previous = drivers.role_of(obj)
    values = {"role": role}
    if role == drivers.COLLIDER and previous != drivers.COLLIDER:
        values.update(COLLIDER_DEFAULTS)
    drivers.DRIVER_SCHEMA.write(getattr(obj, drivers.ATTRIBUTE), values)
    return obj


def remove_driver(obj):
    """删除或解除驱动: 网格碰撞体只取消驱动角色以保护用户模型, 空物体与曲线驱动从场景移除

    obj 要移除的驱动物体, 含停用的驱动
    """
    # 只处理驱动: 防止列表过期时误动同名的普通物体
    role = drivers.role_of(obj)
    if role == drivers.NONE:
        raise DriverError('"{name}" is not a driver', name=obj.name)
    # 碰撞体通常是用户自己 K 了动画的角色或道具模型, 只解除驱动角色而不删除物体本身
    if role == drivers.COLLIDER:
        drivers.DRIVER_SCHEMA.write(getattr(obj, drivers.ATTRIBUTE), {"role": drivers.NONE})
        return
    # 先解除子物体的父级并保持世界姿态: 直接删除父物体会让子物体跳回父级空间里的位置
    for child in obj.children:
        world = child.matrix_world.copy()
        child.parent = None
        child.matrix_world = world
    data = obj.data
    bpy.data.objects.remove(obj)
    # 曲线驱动的曲线数据没有别的使用者时一并删除, 不留孤儿数据
    if data is not None and data.users == 0:
        bpy.data.batch_remove([data])


def plan_timing(context):
    """预览用的时间换算: 起始帧与时间缩放取模拟烘焙的设置, 与烘焙一致

    context Blender 上下文
    返回 impulse.Timing
    """
    scene = context.scene
    start, scale = rigidbody.bake_timing(scene)
    return impulse.Timing(frame_start=start, dt=rigidbody.frame_seconds(scene, scale))


def compile_assets(context, roots, refresh=True, *, timing=None):
    """用场景里启用的驱动编译各资产的计划; 资产还没有应用物理时报错

    context Blender 上下文
    roots 资产根集合序列
    refresh 为真时先刷新视图层, 脚本改过的变换才是最新的; 视口绘制回调里不能刷新, 传 False
    返回 [AssetPlan]
    """
    asset.validate(roots)
    for root in roots:
        if asset.physics_record(root) is None:
            raise DriverError('Apply physics to "{name}" first', name=root.name)
    if refresh:
        context.view_layer.update()
    snapshots = [drivers.snapshot(obj) for obj in drivers.driver_objects(context.scene)]
    depsgraph = context.evaluated_depsgraph_get()
    if timing is None:
        timing = plan_timing(context)
    return [planning.compile_asset(root, snapshots, timing, depsgraph) for root in roots]


def plan_preview(context, roots):
    """各资产的计划初始条件, 与模拟烘焙编译同一个函数

    碎块路径是 shards.path_of 给出的逐层序号元组; 事件是起动时给出的速度, 不是最终轨迹
    context Blender 上下文
    roots 资产根集合序列
    返回 {资产标识: {碎块路径: ShardPlan}}
    """
    result = {}
    for root, item in zip(roots, compile_assets(context, roots), strict=True):
        result[shards.asset_of(root)] = {
            shards.path_of(shard): item.plan.shards[info.key]
            for shard, info in zip(item.shards, item.infos, strict=True)
        }
    return result


def affected_shards(context, roots):
    """计划里有起动事件的碎块: 驱动会让它们动起来的碎块

    context Blender 上下文
    roots 资产根集合序列
    返回 碎块物体列表
    """
    found = []
    for item in compile_assets(context, roots):
        for shard, info in zip(item.shards, item.infos, strict=True):
            if item.plan.shards[info.key].events:
                found.append(shard)
    return found
