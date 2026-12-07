"""种子采样 - 从顶点, 粒子系统与注解层收集世界空间种子点, 按上限随机截取, 并给种子加扰动"""

from dataclasses import dataclass
from math import cos, sin, sqrt, tau

from mathutils import Vector

from ....common.blender_context import evaluated_mesh
from ....common.errors import require_finite
from ..errors import NON_FINITE_MESSAGE, MeshFractureError


def _vertex_points(item, depsgraph):
    """一个物体的世界空间顶点: 网格取原始顶点, 曲线等可转换类型取求值几何

    item 物体
    depsgraph 求值用的依赖图
    返回 世界坐标的点列表; 不支持的类型为空
    """
    if item.type == "MESH":
        return [item.matrix_world @ v.co for v in item.data.vertices]
    if item.type not in {"CURVE", "SURFACE", "FONT", "META"}:
        return []
    # 这些类型没有可直接读取的顶点, 先求值成临时网格, 用完立即释放
    with evaluated_mesh(item, depsgraph) as (_evaluated, mesh):
        return [] if mesh is None else [item.matrix_world @ v.co for v in mesh.vertices]


def _particle_points(item, depsgraph):
    """一个物体全部粒子系统的粒子位置, 已经是世界空间坐标

    item 物体
    depsgraph 求值用的依赖图
    返回 世界坐标的点列表
    """
    # 没有粒子系统就不必求值; 递归期间已完成的碎块不在依赖图里, 也不能求值
    if not item.particle_systems:
        return []
    evaluated = item.evaluated_get(depsgraph)
    return [
        particle.location.copy()
        for system in getattr(evaluated, "particle_systems", ())
        for particle in system.particles
    ]


def _annotation_points(scene):
    """场景活动注解层在当前帧的笔画点

    当前帧取帧号不大于当前帧的最近一帧, 与注解保持上一帧的显示规则一致
    不读图层的 active_frame: 它是视口重绘时才刷新的缓存, 脚本调用时会是旧帧或空
    scene 场景
    返回 世界坐标的点列表
    """
    annotation = scene.annotation
    if annotation is None:
        return []
    layers = annotation.layers
    # 活动层用 active_index 取; 新建的图层会成为活动层
    if not 0 <= layers.active_index < len(layers):
        return []
    held = [
        frame
        for frame in layers[layers.active_index].frames
        if frame.frame_number <= scene.frame_current
    ]
    # 当前帧之前没有任何关键帧: 注解在这一帧不显示
    if not held:
        return []
    frame = max(held, key=lambda item: item.frame_number)
    return [point.co.copy() for stroke in frame.strokes for point in stroke.points]


def points_from_object(context, depsgraph, obj, source):
    """按来源选项收集世界空间种子点; 勾选多个来源时取并集, 顺序固定

    context Blender 上下文
    depsgraph 求值用的依赖图
    obj 源物体
    source 来源选项集合, 取 VERT_OWN, VERT_CHILD, PARTICLE_OWN, PARTICLE_CHILD, PENCIL
    返回 世界坐标的点列表
    """
    points = []
    if "VERT_OWN" in source:
        points.extend(_vertex_points(obj, depsgraph))
    if "VERT_CHILD" in source:
        # 只取直接子物体, 不递归到孙物体
        for child in obj.children:
            points.extend(_vertex_points(child, depsgraph))
    if "PARTICLE_OWN" in source:
        points.extend(_particle_points(obj, depsgraph))
    if "PARTICLE_CHILD" in source:
        for child in obj.children:
            points.extend(_particle_points(child, depsgraph))
    if "PENCIL" in source:
        points.extend(_annotation_points(context.scene))
    return points


def random_unit_vector(rng):
    """用调用方的随机流在单位球面均匀采样, 不使用 mathutils 的全局随机状态

    rng random.Random 实例
    返回 单位向量
    """
    # 先在 [-1, 1] 上取 z, 再在圆周上取角度, 得到球面上的均匀分布
    z = rng.uniform(-1.0, 1.0)
    angle = rng.uniform(0.0, tau)
    # max 保证浮点误差下开方不出现负数
    radius = sqrt(max(0.0, 1.0 - z * z))
    return Vector((radius * cos(angle), radius * sin(angle), z))


def sample_points(context, obj, settings, depsgraph=None):
    """取来源的全部候选点, 为空则回退自身顶点; 不消耗随机流, 规划递归时也用它估算块数

    没有给依赖图时现取一个; 现取会立即求值所有待处理的修改器, 批量切割时要传入已经取好的依赖图
    context Blender 上下文
    obj 源物体
    settings 参数值
    depsgraph 求值用的依赖图, 可以为 None
    返回 世界坐标的点列表
    """
    if depsgraph is None:
        depsgraph = context.evaluated_depsgraph_get()
    points = points_from_object(context, depsgraph, obj, settings.source)
    # 选定的来源没有点 (例如没有子物体): 回退到自身顶点, 保证至少有种子
    if not points:
        points = points_from_object(context, depsgraph, obj, {"VERT_OWN"})
    return points


@dataclass(frozen=True)
class Region:
    """只切选中部件时种子所在的范围: 只取落在包围盒里的候选点"""

    # 世界空间包围盒的最小角点与最大角点
    minimum: tuple
    maximum: tuple
    # 判断落在包围盒里时放宽的距离, 让恰好在边界上的顶点也算在里面
    tolerance: float
    # 包围盒里一个候选点也没有时改用的点, 即要切部件自己的世界顶点
    fallback: list

    def contains(self, point):
        """点是否落在放宽后的包围盒里

        point 世界坐标的点
        返回 落在里面为真
        """
        return all(
            self.minimum[axis] - self.tolerance
            <= point[axis]
            <= self.maximum[axis] + self.tolerance
            for axis in range(3)
        )


def seed_points(context, obj, settings, limit, rng, depsgraph=None, region=None):
    """采样种子点: 取候选点, 超过 limit 时随机截断, 精确去重并检查有限性

    给了 region 时先去掉范围外的候选点: 范围外的种子只会切出空交集, 还会占用种子上限
    context Blender 上下文
    obj 源物体
    settings 参数值
    limit 种子数上限, 0 表示全部保留
    rng 局部随机流
    depsgraph 求值用的依赖图, 可以为 None
    region Region, 为 None 时不限范围
    返回 世界坐标的点列表
    """
    points = sample_points(context, obj, settings, depsgraph)
    if region is not None:
        points = [point for point in points if region.contains(point)] or list(region.fallback)
    if limit and limit < len(points):
        # 先打乱再截断, 得到随机子集而不是前 N 个
        rng.shuffle(points)
        points = points[:limit]
    # 精确去重: 按小数位取整会丢掉小尺寸物体的真实点
    points = list({tuple(point): point for point in points}.values())
    # 快照只检查源物体的顶点, 这里检查粒子, 子物体与注解等来源的种子点
    require_finite((points,), MeshFractureError, NON_FINITE_MESSAGE)
    return points


def scatter_points(points, scale, source_noise, rng):
    """种子扰动: 每个种子点沿随机方向位移, 半径在 0 到上限之间均匀取值; 强度为 0 时不消耗随机流

    points 世界坐标的种子点
    scale 物体尺度, 扰动半径的基准
    source_noise 扰动强度, 0 到 1
    rng 局部随机流
    返回 扰动后的点列表
    """
    if not source_noise:
        return points
    return [
        point + random_unit_vector(rng) * (source_noise * scale * 0.5 * rng.random())
        for point in points
    ]
