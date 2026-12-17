"""网格几何量 - 封闭性判定, 带符号体积与体积质心, 凸包体积, 射线奇偶的内外判定

网格破碎的求解策略与物理设置的质量计算共用
"""

import hashlib
from array import array

import bmesh
from mathutils import Vector

# 体积相对包围盒立方的下限: 低于它视为退化, 质心不可信
DEGENERATE_RATIO = 1e-9
# 判断点在不在网格里时的三条射线方向: 都不与坐标轴对齐, 彼此也不平行; 按多数票决定, 一条射线恰好擦过棱时不会判错
RAY_DIRECTIONS = tuple(
    Vector(direction).normalized()
    for direction in (
        (0.5773, 0.5774, 0.5776),
        (-0.6113, 0.4987, 0.6143),
        (0.4027, -0.7109, 0.5767),
    )
)
# 一条射线最多数的交点个数, 防止退化几何让射线反复命中同一处
RAY_HITS = 256
# 射线越过命中点的距离 = 网格包围盒对角线乘以该比例, 防止浮点误差让射线反复命中同一个面
RAY_STEP_RATIO = 1.0e-5
# 射线步长的下限, 包围盒极小时防止步长退化成零
RAY_STEP_MIN = 1.0e-9


def world_tree(mesh, matrix):
    """网格按世界矩阵变换后的求交树, 顶点与法线都在世界坐标里

    BVHTree.FromObject 返回的是物体的局部坐标, 与世界坐标的查询点混用会整体错位, 所以这里自己变换顶点
    mesh 网格数据, 顶点是局部坐标
    matrix 网格所属物体的世界矩阵
    返回 BVHTree
    """
    from mathutils.bvhtree import BVHTree

    vertices = [matrix @ vertex.co for vertex in mesh.vertices]
    return BVHTree.FromPolygons(vertices, [tuple(polygon.vertices) for polygon in mesh.polygons])


def ray_step(diagonal):
    """按包围盒对角线求射线越过命中点的距离

    diagonal 网格包围盒对角线
    返回 步长, 不小于 RAY_STEP_MIN
    """
    return max(diagonal * RAY_STEP_RATIO, RAY_STEP_MIN)


def point_inside(tree, point, step, counts=None):
    """点是否在封闭网格里: 三条射线各数交点奇偶, 按多数票决定

    切割的内外复核, 部件重叠检测与壳体朝向判定都用这一个判定
    tree 网格的求交树, 顶点与 point 同在它的坐标系里
    point 要判断的点
    step 射线越过命中点的距离, 用 ray_step 按包围盒尺度求出
    counts 可选的函数 counts(面序号) -> 是否计入穿越; 缺省时全部计入
    返回 在里面为真
    """
    votes = 0
    for direction in RAY_DIRECTIONS:
        crossings, last, origin = 0, None, point.copy()
        for _ in range(RAY_HITS):
            location, _normal, face, _distance = tree.ray_cast(origin, direction)
            if location is None:
                break
            # 挪过交点后浮点误差仍可能再次命中同一个面, 这样的命中也不计
            if face != last and (counts is None or counts(face)):
                crossings += 1
            last = face
            origin = location + direction * step
        votes += crossings % 2
    return votes * 2 > len(RAY_DIRECTIONS)


def is_not_closed(bm):
    """网格不封闭: 有开放边, 多面共边, 或仅顶点处相接的非流形

    布尔求解策略, 用户提示与质量计算共用这一个判定
    bm 要判定的 BMesh
    返回 不封闭为真
    """
    return any(not edge.is_manifold for edge in bm.edges) or any(
        not vert.is_manifold for vert in bm.verts
    )


def _extent(bm):
    """顶点包围盒的最大边长, 用作退化判定的尺度

    bm 要测量的 BMesh
    返回 三个轴向里最长的边长, 没有顶点时为 0
    """
    # 没有顶点时 max 会抛错, 先返回零
    if not bm.verts:
        return 0.0
    coords = [vert.co for vert in bm.verts]
    return max(max(co[axis] for co in coords) - min(co[axis] for co in coords) for axis in range(3))


def volume_centroid(bm):
    """带符号体积与体积质心, 坐标系与 bm 相同; 体积相对尺度接近零时质心为 None

    每个三角面与原点构成一个四面体, 累加它们的带符号体积与一阶矩; 网格整体绕序反向时体积为负,
    但质心是两者之比, 结果不变
    bm 要计算的 BMesh, 应当是封闭网格
    返回 (带符号体积, 体积质心 或 None)
    """
    total = 0.0
    moment = Vector()
    for loop_a, loop_b, loop_c in bm.calc_loop_triangles():
        a, b, c = loop_a.vert.co, loop_b.vert.co, loop_c.vert.co
        # 三个顶点与原点围成四面体, 体积等于标量三重积除以 6
        volume = a.dot(b.cross(c)) / 6.0
        total += volume
        # 四面体 (原点, a, b, c) 的质心是 (a + b + c) / 4
        moment += (a + b + c) * (volume / 4.0)
    # 体积相对包围盒立方过小时, 比值被噪声主导, 质心不可信
    if abs(total) <= DEGENERATE_RATIO * _extent(bm) ** 3:
        return total, None
    return total, moment / total


def vertex_mean(bm):
    """顶点平均位置, 退化网格的质心退路

    bm 要计算的 BMesh
    返回 顶点坐标的算术平均, 没有顶点时为原点
    """
    if not bm.verts:
        return Vector()
    return sum((vert.co for vert in bm.verts), Vector()) / len(bm.verts)


def convex_hull_volume(bm):
    """顶点凸包的体积, 不改动 bm; 网格不封闭时用它近似体积

    bm 要计算的 BMesh
    返回 凸包体积, 顶点少于 4 个时为 0
    """
    # 在一个临时 BMesh 里建凸包, 避免改动调用方的网格
    hull = bmesh.new()
    try:
        for vert in bm.verts:
            hull.verts.new(vert.co)
        # 少于 4 个点不能围成体
        if len(hull.verts) < 4:
            return 0.0
        bmesh.ops.convex_hull(hull, input=list(hull.verts))
        return abs(hull.calc_volume(signed=True))
    finally:
        hull.free()


def _buffer(digest, collection, name, kind, width=1):
    """批量读取数据写入摘要, 避免把百万顶点的坐标放进反馈消息"""
    values = array(kind, [0]) * (len(collection) * width)
    collection.foreach_get(name, values)
    digest.update(len(values).to_bytes(8))
    digest.update(values)


def geometry_digest(mesh, *, shape_only=False):
    """比较顶点、拓扑、材质分配和 UV, 不使用跨进程会变化的内存地址"""
    digest = hashlib.sha256()
    _buffer(digest, mesh.vertices, "co", "f", 3)
    _buffer(digest, mesh.edges, "vertices", "i", 2)
    _buffer(digest, mesh.loops, "vertex_index", "i")
    _buffer(digest, mesh.polygons, "loop_start", "i")
    if shape_only:
        return digest.hexdigest()
    _buffer(digest, mesh.polygons, "material_index", "i")
    for layer in mesh.uv_layers:
        digest.update(layer.name.encode())
        _buffer(digest, layer.uv, "vector", "f", 2)
    return digest.hexdigest()
