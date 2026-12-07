"""胞体构造 - 从包围盒与中垂面出发做半空间求交, 为每个种子点生成有界 Voronoi 凸体"""

from math import sqrt

from mathutils import Vector
from mathutils.geometry import points_in_planes

from ..constants import MARGIN_DIAGONAL_RATIO

# 初始包围盒向外扩出的距离, 保证只有一个种子点时胞体也有界
BOUNDS_MARGIN = 0.05
# points_in_planes 默认的共面容差
EPSILON_COPLANAR = 1e-4
# points_in_planes 默认的相交容差
EPSILON_ISECT = 1e-6


def _distance_shrink(scale):
    """有效距离与欧氏距离之比的下界; 三轴等权时为 1

    有效距离 = 欧氏距离乘连线方向与它按权重缩放后的方向夹角的余弦
    由 Kantorovich 不等式, 这个余弦不小于 2 sqrt(ab) / (a + b), a 与 b 是最小与最大权重
    scale 三轴权重, None 表示等权
    返回 比值的下界, 不大于 1
    """
    if scale is None:
        return 1.0
    low, high = min(scale), max(scale)
    return 2.0 * sqrt(low * high) / (low + high)


def effective_margin(margin, snapshot):
    """实际使用的切面内缩量: 设置值, 但不超过被切物体包围盒对角线乘 MARGIN_DIAGONAL_RATIO

    margin 设置的内缩量
    snapshot BooleanSource; 首次切割时它来自只含要切部件的操作数副本, 对角线可能小于整个源物体
    返回 内缩量, 世界单位
    """
    return min(margin, snapshot.diagonal * MARGIN_DIAGONAL_RATIO)


def _cell_vertices(center, points, base_planes, scale, margin, tolerances):
    """求一个种子点的胞体顶点, 顶点坐标相对种子点

    center 种子点
    points 全部种子点
    base_planes 包围盒的六个半空间
    scale 三轴权重, None 表示三轴等权
    margin 切面内缩量
    tolerances (共面容差, 相交容差), 都已按源物体的尺寸缩放
    返回 顶点列表; 切不出胞体时为空
    """
    coplanar, epsilon = tolerances
    # 把包围盒面的常数项平移到以此种子点为原点
    planes = [plane.copy() for plane in base_planes]
    for plane in planes:
        plane.w += plane.xyz.dot(center)
    vertices, _indices = points_in_planes(planes, coplanar, epsilon)
    # 剪枝半径的初值: 还没量出胞体大小, 不做提前收工
    distance_max = float("inf")
    shrink = _distance_shrink(scale)
    # 由近到远试邻居, 近处的邻居才会真正切到这个胞体
    for neighbor in sorted(points, key=lambda point: (point - center).length_squared):
        normal = neighbor - center
        length = normal.length
        if length == 0:
            # 种子点自身定不出中垂面
            continue
        # 有效距离不小于欧氏距离乘 shrink, 而欧氏距离随排序不减, 所以超过半径后其余邻居都切不到
        if length * shrink > distance_max:
            break
        if scale is not None:
            # 非等轴权重改变法线与有效距离, 按权重缩放后再定平面
            alternative = Vector(tuple(normal[i] * scale[i] for i in range(3)))
            length *= alternative.normalized().dot(normal.normalized())
            normal = alternative
        plane = normal.normalized().to_4d()
        # 中垂面位于连线中点; 切面内缩量让平面再往里挪, 相邻碎块之间留出缝隙
        plane.w = -length / 2.0 + margin
        planes.append(plane)
        vertices, indices = points_in_planes(planes, coplanar, epsilon)
        # 平面把胞体切空了: 之后的平面也不会让它重新出现
        if not vertices:
            break
        if len(indices) != len(planes):
            # 已经被切掉的平面不再参与后续求交
            planes = [planes[index] for index in indices]
        # 距离大于 2(R + 切面内缩量) 的邻居切不到半径为 R 的胞体
        radius = sqrt(max(v.length_squared for v in vertices))
        distance_max = 2.0 * (radius + margin) + max(radius, 1.0) * 1e-6
    return vertices


def points_as_bmesh_cells(points, scale, margin, snapshot):
    """为每个种子点求出胞体; 切不出胞体的种子点被丢弃

    points 已去重的世界坐标种子点
    scale 三轴权重
    margin 切面内缩量
    snapshot BooleanSource, 提供源物体的世界包围盒与尺度
    返回 [(种子点, 顶点列表), ...]
    """
    # 外扩距离与两个容差都是绝对长度, 小物体上会比物体本身还大, 所以随尺度缩小, 但不超过默认值
    factor = min(1.0, snapshot.diagonal)
    lo = [value - BOUNDS_MARGIN * factor for value in snapshot.minimum]
    hi = [value + BOUNDS_MARGIN * factor for value in snapshot.maximum]
    # 半空间用四分量向量表示: 前三维是法线, w 是常数项, 法线与坐标点积加 w 不大于 0 为内侧
    base_planes = [
        Vector((1, 0, 0, -hi[0])),
        Vector((-1, 0, 0, lo[0])),
        Vector((0, 1, 0, -hi[1])),
        Vector((0, -1, 0, lo[1])),
        Vector((0, 0, 1, -hi[2])),
        Vector((0, 0, -1, lo[2])),
    ]
    # 三轴权重相等时不改变平面构造, 走等轴快路径
    weights = None if scale[0] == scale[1] == scale[2] else tuple(scale)
    tolerances = (EPSILON_COPLANAR * factor, EPSILON_ISECT * factor)
    cells = []
    for center in points:
        vertices = _cell_vertices(center, points, base_planes, weights, margin, tolerances)
        if vertices:
            cells.append((center, list(vertices)))
    return cells
