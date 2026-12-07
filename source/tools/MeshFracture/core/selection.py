"""选中部件 - 从编辑模式里的面选择得到要切的连通块, 互相嵌套的封闭曲面随选中的一起切

空心壳由外层与内层两张封闭曲面组成, 两层是两个连通块; 只选中其中一层时, 另一层会原样留下,
与切出的碎块互相穿插, 所以包住选中连通块的封闭连通块, 以及被它包住的连通块都一并切
"""

from mathutils import Vector
from mathutils.bvhtree import BVHTree

from ....common.hollow import RAY_DIRECTIONS, RAY_HITS

# 射线越过命中点的距离 = 网格包围盒对角线乘以该比例, 防止浮点误差让射线反复命中同一个面
RAY_STEP_RATIO = 1.0e-5


def selected_components(mesh, labels):
    """含有选中面的连通块

    mesh 网格数据, 面的选中状态来自编辑模式
    labels 每个面所属连通块的序号
    返回 连通块序号集合
    """
    flags = [False] * len(mesh.polygons)
    mesh.polygons.foreach_get("select", flags)
    return {labels[index] for index, flag in enumerate(flags) if flag}


class _Components:
    """各连通块的面, 包围盒与封闭性, 求交树在第一次用到时才建"""

    def __init__(self, mesh, labels, count):
        """一次读出全部面的顶点与边, 按连通块归类

        mesh 网格数据
        labels 每个面所属连通块的序号
        count 连通块数
        """
        # 局部坐标的顶点, 全部连通块共用
        flat = [0.0] * (3 * len(mesh.vertices))
        mesh.vertices.foreach_get("co", flat)
        self.coords = [Vector(flat[index : index + 3]) for index in range(0, len(flat), 3)]
        # 面角的顶点与边, 以及每个面的面角范围; 批量读取比逐个访问快得多
        corner_verts = [0] * len(mesh.loops)
        corner_edges = [0] * len(mesh.loops)
        mesh.loops.foreach_get("vertex_index", corner_verts)
        mesh.loops.foreach_get("edge_index", corner_edges)
        starts = [0] * len(mesh.polygons)
        totals = [0] * len(mesh.polygons)
        mesh.polygons.foreach_get("loop_start", starts)
        mesh.polygons.foreach_get("loop_total", totals)
        # 每个连通块的面, 每个面是顶点下标列表
        self.polygons = [[] for _ in range(count)]
        # 每条边被几个面使用, 封闭曲面的每条边正好两个
        uses = [0] * len(mesh.edges)
        # 每个连通块用到的边; 连通块按共边划分, 一条边只属于一个连通块
        edges = [[] for _ in range(count)]
        for face, (start, total) in enumerate(zip(starts, totals, strict=True)):
            owner = labels[face]
            self.polygons[owner].append(corner_verts[start : start + total])
            for edge in corner_edges[start : start + total]:
                uses[edge] += 1
                edges[owner].append(edge)
        # 封闭: 每条边正好连接两个面
        self.closed = [all(uses[edge] == 2 for edge in found) for found in edges]
        # 包围盒最小角与最大角
        self.bounds = []
        for polygons in self.polygons:
            points = [self.coords[index] for polygon in polygons for index in polygon]
            low = Vector(tuple(min(point[axis] for point in points) for axis in range(3)))
            high = Vector(tuple(max(point[axis] for point in points) for axis in range(3)))
            self.bounds.append((low, high))
        # 射线步长按整个网格的尺度
        sizes = [
            max(co[axis] for co in self.coords) - min(co[axis] for co in self.coords)
            for axis in range(3)
        ]
        self.step = max(Vector(sizes).length * RAY_STEP_RATIO, 1.0e-9)
        # 已建的求交树: 连通块序号 -> 树
        self.trees = {}

    def _tree(self, index):
        """连通块的求交树, 按需建立

        index 连通块序号
        返回 BVHTree
        """
        if index not in self.trees:
            self.trees[index] = BVHTree.FromPolygons(self.coords, self.polygons[index])
        return self.trees[index]

    def _contains_box(self, outer, inner):
        """outer 的包围盒是否包住 inner 的包围盒

        outer 外层连通块序号
        inner 内层连通块序号
        返回 包住为真
        """
        low_o, high_o = self.bounds[outer]
        low_i, high_i = self.bounds[inner]
        return all(low_o[axis] <= low_i[axis] and high_i[axis] <= high_o[axis] for axis in range(3))

    def encloses(self, outer, inner):
        """封闭连通块 outer 是否包住 inner: 从 inner 的一个顶点出发数穿过 outer 的次数, 三条射线按多数票

        inner 与 outer 不共边, 表面不穿插时一个顶点就能代表整个连通块
        outer 外层连通块序号
        inner 内层连通块序号
        返回 包住为真
        """
        if outer == inner or not self.closed[outer] or not self._contains_box(outer, inner):
            return False
        tree = self._tree(outer)
        point = self.coords[self.polygons[inner][0][0]]
        votes = 0
        for direction in RAY_DIRECTIONS:
            crossings, last, origin = 0, None, point.copy()
            for _ in range(RAY_HITS):
                location, _normal, face, _distance = tree.ray_cast(origin, direction)
                if location is None:
                    break
                # 挪过交点后浮点误差仍可能再次命中同一个面, 这样的命中不计
                if face != last:
                    crossings += 1
                last = face
                origin = location + direction * self.step
            votes += crossings % 2
        return votes * 2 > len(RAY_DIRECTIONS)


def with_nested(mesh, labels, count, selected):
    """把与选中连通块互相嵌套的连通块加进来, 一直扩到不再增加

    嵌套指一个封闭连通块包住另一个连通块; 两个方向都算: 选中内层时外层也要切, 选中外层时内层也要切
    mesh 网格数据
    labels 每个面所属连通块的序号
    count 连通块数
    selected 选中的连通块序号集合
    返回 要切的连通块序号集合
    """
    chosen = set(selected)
    # 全部连通块都已选中时不必判断嵌套
    if len(chosen) == count:
        return chosen
    components = _Components(mesh, labels, count)
    frontier = list(chosen)
    while frontier:
        current = frontier.pop()
        for other in range(count):
            if other in chosen:
                continue
            if components.encloses(current, other) or components.encloses(other, current):
                chosen.add(other)
                frontier.append(other)
    return chosen
