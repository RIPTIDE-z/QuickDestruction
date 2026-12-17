"""断面 UV - 把切割新生成的断面排进原物体 UV 方格的空闲区域, 便于在引擎里给断面单独铺材质

外表面保留源物体原有 UV 不变; 所有断面按法线主轴分成三组, 每组投影到另外两个轴张成的平面,
再以统一的缩放和网格对齐的位置放进 [0,1] 方格中没有被外表面 UV 占用的矩形区域
不同碎块的断面允许落在同一位置, 同一组共享同一套投影坐标; 不与外表面 UV 范围重叠
"""

import math

from ....common import shards

# 没有 UV 层时新建的 UV 层名
UV_NAME = "UVMap"
# 计算原物体 UV 占用和空闲矩形用的网格分辨率; 每格对应 1/128 的 UV 长度
ATLAS_GRID = 128
# 外表面 UV 占用区向外扩张的格数, 给纹理过滤留出安全边距
ATLAS_PADDING = 1
# 每个断面组之间至少保留的格数
GROUP_PADDING = 1
# 二分查找统一缩放系数的次数
SCALE_STEPS = 18


def interior_faces(mesh):
    """列出断面面属性为真的面

    mesh 网格数据
    返回 面序号列表; 网格没有这个属性时为 None
    """
    attribute = mesh.attributes.get(shards.INTERIOR_ATTRIBUTE)
    # 属性缺失或不在面域, 说明碎块不是由带断面标记的版本生成的
    if attribute is None or attribute.domain != "FACE":
        return None
    flags = [False] * len(mesh.polygons)
    attribute.data.foreach_get("value", flags)
    return [index for index, flag in enumerate(flags) if flag]


def _dominant_axis(normal):
    """法线绝对值最大的轴, 数值相同时取序号小的

    normal 面法线
    返回 轴序号 0, 1 或 2
    """
    return max(range(3), key=lambda axis: (abs(normal[axis]), -axis))


def _plane_axes(axis):
    """断面投影平面使用的两个坐标轴

    axis 法线主轴
    返回 (U 轴, V 轴)
    """
    return [index for index in range(3) if index != axis]


def _triangle_box(points, size):
    """三角形在 UV 网格上的包围盒, 已经裁剪到网格范围内

    points 三个 (u, v) 顶点
    size 网格分辨率
    返回 (x0, y0, x1, y1) 左闭右开; 完全在方格之外时返回 None
    """
    xs = [point[0] * size for point in points]
    ys = [point[1] * size for point in points]
    x0 = max(0, math.floor(min(xs)))
    x1 = min(size, math.ceil(max(xs)))
    y0 = max(0, math.floor(min(ys)))
    y1 = min(size, math.ceil(max(ys)))
    if x1 <= x0 or y1 <= y0:
        return None
    return x0, y0, x1, y1


def _inside_triangle(px, py, points, size):
    """点是否在三角形内, 以网格坐标判定

    px, py 像素坐标 (格中心)
    points 三个 (u, v) 顶点
    size 网格分辨率
    返回 在内部为真
    """
    ax, ay = points[0][0] * size, points[0][1] * size
    bx, by = points[1][0] * size, points[1][1] * size
    cx, cy = points[2][0] * size, points[2][1] * size
    d1 = (px - bx) * (ay - by) - (ax - bx) * (py - by)
    d2 = (px - cx) * (by - cy) - (bx - cx) * (py - cy)
    d3 = (px - ax) * (cy - ay) - (cx - ax) * (py - ay)
    has_negative = d1 < 0 or d2 < 0 or d3 < 0
    has_positive = d1 > 0 or d2 > 0 or d3 > 0
    return not (has_negative and has_positive)


def _mark_point(mask, point, size):
    """把一个 UV 点所在的网格格子标为占用; 点在方格之外时不处理

    mask 占用字节数组
    point (u, v)
    size 网格分辨率
    """
    if not (0.0 <= point[0] <= 1.0 and 0.0 <= point[1] <= 1.0):
        return
    x = min(size - 1, int(point[0] * size))
    y = min(size - 1, int(point[1] * size))
    mask[y * size + x] = 1


def _mark_edges(mask, points, size):
    """沿三角形三条边采样并标格, 补上光栅化可能漏掉的细长或退化的外表面 UV

    mask 占用字节数组
    points 三个 (u, v) 顶点
    size 网格分辨率
    """
    for index in range(3):
        start = points[index]
        end = points[(index + 1) % 3]
        _mark_point(mask, start, size)
        length = max(abs(end[0] - start[0]), abs(end[1] - start[1])) * size
        steps = max(1, math.ceil(length * 2))
        for step in range(steps + 1):
            ratio = step / steps if steps else 0.0
            point = (
                start[0] + (end[0] - start[0]) * ratio,
                start[1] + (end[1] - start[1]) * ratio,
            )
            _mark_point(mask, point, size)


def _rasterize_triangle(mask, points, size):
    """把一个 UV 三角形覆盖到的网格格子标为占用

    mask 占用字节数组, 长度 size * size
    points 三个 (u, v) 顶点
    size 网格分辨率
    """
    _mark_edges(mask, points, size)
    box = _triangle_box(points, size)
    if box is None:
        return
    x0, y0, x1, y1 = box
    for y in range(y0, y1):
        for x in range(x0, x1):
            if _inside_triangle(x + 0.5, y + 0.5, points, size):
                mask[y * size + x] = 1


def _dilate(mask, size, radius):
    """把占用区向外扩张指定格数

    mask 占用字节数组
    size 网格分辨率
    radius 扩张半径, 格
    返回 新的占用字节数组
    """
    if radius <= 0:
        return bytearray(mask)
    result = bytearray(mask)
    for y in range(size):
        for x in range(size):
            if not mask[y * size + x]:
                continue
            for offset_y in range(-radius, radius + 1):
                ny = y + offset_y
                if ny < 0 or ny >= size:
                    continue
                for offset_x in range(-radius, radius + 1):
                    nx = x + offset_x
                    if 0 <= nx < size:
                        result[ny * size + nx] = 1
    return result


def _layer_mask(mesh, interior_set, layer):
    """一个网格在一层 UV 上的外表面占用图, 未膨胀

    mesh 网格数据
    interior_set 断面面序号集合
    layer UV 层
    返回 占用字节数组
    """
    size = ATLAS_GRID
    mask = bytearray(size * size)
    mesh.calc_loop_triangles()
    uv = [0.0] * (2 * len(mesh.loops))
    layer.data.foreach_get("uv", uv)
    for triangle in mesh.loop_triangles:
        if triangle.polygon_index in interior_set:
            continue
        points = [
            (uv[2 * loop], uv[2 * loop + 1])
            for loop in (triangle.loops[0], triangle.loops[1], triangle.loops[2])
        ]
        _rasterize_triangle(mask, points, size)
    return mask


def _occupancy(meshes, layer_name):
    """多个网格在指定 UV 层上的外表面占用并集, 已膨胀安全边距

    meshes 参与外表面 UV 占用的网格数据序列, 通常是全部碎块与目标网格
    layer_name UV 层名
    返回 占用字节数组; 没有任何网格有这一层时返回空占用
    """
    size = ATLAS_GRID
    mask = bytearray(size * size)
    found = False
    for mesh in meshes:
        layer = mesh.uv_layers.get(layer_name)
        if layer is None:
            continue
        found = True
        interior = interior_faces(mesh)
        interior_set = set(interior or ())
        part = _layer_mask(mesh, interior_set, layer)
        for index, value in enumerate(part):
            if value:
                mask[index] = 1
    return _dilate(mask, size, ATLAS_PADDING) if found else mask


def _prefix_sum(mask, size):
    """占用图的二维前缀和, 用于 O(1) 查询矩形内是否有占用格

    mask 占用字节数组
    size 网格分辨率
    返回 (size + 1) x (size + 1) 的二维列表
    """
    prefix = [[0] * (size + 1) for _ in range(size + 1)]
    for y in range(size):
        row_total = 0
        previous = prefix[y]
        current = prefix[y + 1]
        base = y * size
        for x in range(size):
            row_total += mask[base + x]
            current[x + 1] = previous[x + 1] + row_total
    return prefix


def _rect_empty(prefix, x0, y0, width, height):
    """矩形区域在占用图中是否为空

    prefix 二维前缀和
    x0, y0 矩形左下角格坐标
    width, height 矩形宽高, 格
    返回 为空为真
    """
    x1, y1 = x0 + width, y0 + height
    total = prefix[y1][x1] - prefix[y0][x1] - prefix[y1][x0] + prefix[y0][x0]
    return total == 0


def _find_spot(prefix, size, options):
    """在占用图里按行列扫描找第一个能容纳任一朝向的空矩形

    prefix 占用图二维前缀和
    size 网格分辨率
    options [(rotated, cells_x, cells_y), ...] 候选朝向与格数
    返回 (x, y, rotated, cells_x, cells_y); 没有空位时为 None
    """
    for rotated, cells_x, cells_y in options:
        for y in range(size - cells_y + 1):
            for x in range(size - cells_x + 1):
                if _rect_empty(prefix, x, y, cells_x, cells_y):
                    return x, y, rotated, cells_x, cells_y
    return None


def _mark_rect(mask, size, x, y, cells_x, cells_y):
    """把已放置的矩形连同安全边距标为占用

    mask 占用字节数组
    size 网格分辨率
    x, y 矩形左下角格坐标
    cells_x, cells_y 矩形宽高, 格
    """
    x0 = max(0, x - GROUP_PADDING)
    x1 = min(size, x + cells_x + GROUP_PADDING)
    y0 = max(0, y - GROUP_PADDING)
    y1 = min(size, y + cells_y + GROUP_PADDING)
    for row in range(y0, y1):
        start = row * size
        mask[start + x0 : start + x1] = b"\x01" * (x1 - x0)


def _group_options(group, scale, size):
    """一组断面在指定缩放下可尝试的朝向与网格尺寸

    group 断面组字典
    scale 每布景单位对应的 UV 长度
    size 网格分辨率
    返回 [(rotated, cells_x, cells_y), ...]; 全部放不进方格时为空
    """
    options = []
    # 允许旋转 90 度, 让细长条也更容易放进空闲区域; 旋转不镜像纹理
    for rotated in (False, True):
        width = group["height"] if rotated else group["width"]
        height = group["width"] if rotated else group["height"]
        cells_x = max(1, math.ceil(width * scale * size))
        cells_y = max(1, math.ceil(height * scale * size))
        if cells_x <= size and cells_y <= size:
            options.append((rotated, cells_x, cells_y))
    return options


def _place_groups(groups, scale, size):
    """在给定缩放系数下, 用贪心方式把各组断面矩形放进空闲区域

    groups 断面组列表, 每项含 axis, width, height, mask, 按面积降序排列
    scale 每布景单位对应的 UV 长度
    size 网格分辨率
    返回 {axis: (x, y, rotated)} 的放置结果; 放不下时返回 None
    """
    mask = bytearray(groups[0]["mask"]) if groups else bytearray()
    placements = {}
    for group in groups:
        options = _group_options(group, scale, size)
        if not options:
            return None
        prefix = _prefix_sum(mask, size)
        spot = _find_spot(prefix, size, options)
        if spot is None:
            return None
        x, y, rotated, cells_x, cells_y = spot
        placements[group["axis"]] = (x, y, rotated)
        _mark_rect(mask, size, x, y, cells_x, cells_y)
    return placements


def _collect_groups(mesh, interior, positions, loop_vertex):
    """按法线主轴收集断面面序号并计算每组的二维投影范围

    mesh 网格数据
    interior 断面面序号列表
    positions 顶点坐标扁平列表
    loop_vertex 面角到顶点的映射
    返回 {axis: {"faces": [...], "width", "height", "min_first", "min_second", "max_first", "max_second"}}
    """
    groups = {}
    for face_index in interior:
        polygon = mesh.polygons[face_index]
        axis = _dominant_axis(polygon.normal)
        first, second = _plane_axes(axis)
        group = groups.setdefault(
            axis,
            {
                "axis": axis,
                "faces": [],
                "first": first,
                "second": second,
                "min_first": math.inf,
                "min_second": math.inf,
                "max_first": -math.inf,
                "max_second": -math.inf,
            },
        )
        group["faces"].append(face_index)
        for loop in range(polygon.loop_start, polygon.loop_start + polygon.loop_total):
            vertex = loop_vertex[loop]
            x = positions[3 * vertex + first]
            y = positions[3 * vertex + second]
            group["min_first"] = min(group["min_first"], x)
            group["max_first"] = max(group["max_first"], x)
            group["min_second"] = min(group["min_second"], y)
            group["max_second"] = max(group["max_second"], y)
    for group in groups.values():
        group["width"] = group["max_first"] - group["min_first"]
        group["height"] = group["max_second"] - group["min_second"]
    return groups


def _best_scale(ordered, limit, size):
    """求让全部断面组都能放进空闲区域的最大缩放系数

    ordered 按面积降序排列的断面组列表
    limit 每布景单位允许的最大 UV 长度
    size 网格分辨率
    返回 (缩放系数, {axis: (x, y, rotated)}); 放不下时返回 (0.0, None)
    """
    largest = max((max(item["width"], item["height"]) for item in ordered), default=0.0)
    if largest <= 0.0:
        return 0.0, None
    low, best, best_scale = 0.0, None, 0.0
    high = min(limit, 1.0 / largest)
    for _ in range(SCALE_STEPS):
        middle = (low + high) * 0.5
        placements = _place_groups(ordered, middle, size)
        if placements is None:
            high = middle
        else:
            low, best, best_scale = middle, placements, middle
    return best_scale, best


def _write_group(mesh, group, placement, scale, positions, loop_vertex, uv):
    """把一个断面组按放置结果写入 UV 数组

    mesh 网格数据
    group 断面组字典
    placement (x, y, rotated)
    scale 缩放系数
    positions 顶点坐标扁平列表
    loop_vertex 面角到顶点的映射
    uv 面角 UV 扁平列表, 原地改写
    返回 写入的面数
    """
    x, y, rotated = placement
    origin_u = x / ATLAS_GRID
    origin_v = y / ATLAS_GRID
    first, second = group["first"], group["second"]
    for face_index in group["faces"]:
        polygon = mesh.polygons[face_index]
        for loop in range(polygon.loop_start, polygon.loop_start + polygon.loop_total):
            vertex = loop_vertex[loop]
            coordinate_a = positions[3 * vertex + first] - group["min_first"]
            coordinate_b = positions[3 * vertex + second] - group["min_second"]
            if rotated:
                u = origin_u + (group["height"] - coordinate_b) * scale
                v = origin_v + coordinate_a * scale
            else:
                u = origin_u + coordinate_a * scale
                v = origin_v + coordinate_b * scale
            uv[2 * loop] = min(1.0, max(0.0, u))
            uv[2 * loop + 1] = min(1.0, max(0.0, v))
    return len(group["faces"])


def _pack_layer(mesh, groups, layer, positions, loop_vertex, limit, mask):
    """把一层 UV 的断面按共享图集排好并写回

    mesh 网格数据
    groups 按主轴分组的断面信息
    layer 要写入的 UV 层
    positions 顶点坐标扁平列表
    loop_vertex 面角到顶点的映射
    limit 每布景单位允许的最大 UV 长度
    mask 原物体外表面 UV 占用图, 已膨胀安全边距
    返回 写入的断面面数
    """
    ordered = [{**group, "mask": mask} for group in groups.values()]
    # 大面积组先放, 小面积或细长组后填空隙; 次序固定, 结果可复现
    ordered.sort(key=lambda item: (-(item["width"] * item["height"]), item["axis"]))
    if not ordered:
        return 0
    scale, placements = _best_scale(ordered, limit, ATLAS_GRID)
    if placements is None:
        return 0
    uv = [0.0] * (2 * len(mesh.loops))
    layer.data.foreach_get("uv", uv)
    written = 0
    for group in ordered:
        placement = placements.get(group["axis"])
        if placement is not None:
            written += _write_group(mesh, group, placement, scale, positions, loop_vertex, uv)
    layer.data.foreach_set("uv", uv)
    return written


def reference_occupancy(mesh, source=None, layer_name=None):
    """计算共享图集的外表面 UV 占用图

    优先使用源物体网格上的 UV, 没有源物体时退回到传入网格的外表面 UV
    mesh 待排布的蒙皮网格
    source 源物体网格数据, 可为 None
    layer_name UV 层名, 为 None 时取 mesh 的活动 UV 层名
    返回 (占用字节数组, 网格分辨率)
    """
    name = layer_name or (mesh.uv_layers.active.name if mesh.uv_layers else None)
    if name is None:
        return bytearray(ATLAS_GRID * ATLAS_GRID), ATLAS_GRID
    if source is not None:
        layer = source.uv_layers.get(name)
        if layer is not None:
            mask = _layer_mask(source, set(), layer)
            return _dilate(mask, ATLAS_GRID, ATLAS_PADDING), ATLAS_GRID
    layer = mesh.uv_layers.get(name)
    if layer is None:
        return bytearray(ATLAS_GRID * ATLAS_GRID), ATLAS_GRID
    mask = _layer_mask(mesh, set(interior_faces(mesh) or ()), layer)
    return _dilate(mask, ATLAS_GRID, ATLAS_PADDING), ATLAS_GRID


def pack_atlas(mesh, limit_scale=1.0, exterior_meshes=(), source_mesh=None):
    """给全部断面的 UV 生成共享图集

    先按法线主轴把断面分成最多三组, 每组把断面投影到垂直于主轴的平面;
    再从 UV 层里未被外表面占用的区域中, 为每组找一个轴对齐的空闲矩形,
    用统一缩放把三组一起摆进 [0,1] 方格, 组间保留安全边距
    已有 UV 层时只改断面的面角, 外表面 UV 原样保留; 没有 UV 层时新建一层
    占用区按全部碎块的外表面 UV 求并集, 避免同一资产拆成多段网格时
    某段的断面 UV 压到另一段的外表面 UV 上
    mesh 网格数据, 顶点已在世界坐标
    limit_scale 每布景单位允许的最大 UV 长度; 空闲区域够大时自动取放得下的最大值
    exterior_meshes 额外参与外表面占用计算的网格数据序列, 例如同一资产的其它碎块
    source_mesh 源物体的求值网格数据, 有它在时只用源物体外表面 UV 计算占用区域,
    不使用被切割后的碎块外表面, 避免外表面恰好占满 0-1 时被误判为无空闲区域
    返回 写入的面数; 没有断面属性或放不进空闲区域时为 0
    """
    interior = interior_faces(mesh)
    if not interior:
        return 0
    positions = [0.0] * (3 * len(mesh.vertices))
    mesh.vertices.foreach_get("co", positions)
    loop_vertex = [0] * len(mesh.loops)
    mesh.loops.foreach_get("vertex_index", loop_vertex)
    groups = _collect_groups(mesh, interior, positions, loop_vertex)
    if not groups:
        return 0
    created = not mesh.uv_layers
    layer = mesh.uv_layers.new(name=UV_NAME) if created else None
    if created:
        # 源网格没有 UV 时, 新建层的默认展开会占满 0-1 方格; 把这些默认值挪到方格之外,
        # 方格整体留给断面图集
        layer.data.foreach_set("uv", [-1.0, -1.0] * len(mesh.loops))
    references = [mesh, *(item for item in exterior_meshes if item is not mesh)]
    written = 0
    for current in mesh.uv_layers:
        if source_mesh is not None and source_mesh.uv_layers.get(current.name) is not None:
            mask = reference_occupancy(source_mesh, None, current.name)[0]
        else:
            mask = _occupancy(references, current.name)
        written = max(
            written,
            _pack_layer(mesh, groups, current, positions, loop_vertex, limit_scale, mask),
        )
    return written
