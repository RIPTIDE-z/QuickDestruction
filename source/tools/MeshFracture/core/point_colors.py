"""点域颜色 - 切割前存成面角副本, 收尾时换算回点域, 让碎块保留源网格的顶点色

Exact 布尔求交只把操作数上面角域与面域属性的值带到结果上, 点域属性的值不带, 碎块上的点域颜色
会变成胞体的默认值; 所以首次切割前在操作数上把每个点域颜色复制成一个面角副本, 递归时副本随父碎块传下去
收尾时每个顶点取它所在外表面面角的平均值; 外表面上原有顶点与切出的顶点的各面角值相同, 平均不改变它
只连着断面的顶点在体内, 没有源网格的颜色, 取同一块碎块里最近的外表面顶点的颜色
"""

from mathutils.kdtree import KDTree

from ..constants import POINT_COLOR_PREFIX, SOURCE_FACE_ATTRIBUTE


def _point_colors(mesh):
    """网格里的点域颜色属性名

    mesh 网格数据
    返回 名字列表
    """
    return [layer.name for layer in mesh.color_attributes if layer.domain == "POINT"]


def to_corners(mesh):
    """给每个点域颜色建一个面角副本, 每个面角取它所在顶点的颜色

    mesh 操作数网格, 原地修改
    """
    corner_verts = [0] * len(mesh.loops)
    mesh.loops.foreach_get("vertex_index", corner_verts)
    for name in _point_colors(mesh):
        source = mesh.color_attributes[name]
        flat = [0.0] * (4 * len(mesh.vertices))
        source.data.foreach_get("color", flat)
        copy = mesh.attributes.new(POINT_COLOR_PREFIX + name, source.data_type, "CORNER")
        copy.data.foreach_set(
            "color", [flat[4 * vert + channel] for vert in corner_verts for channel in range(4)]
        )


def _exterior_means(mesh, corners, exterior):
    """每个顶点在外表面面角上的平均颜色

    mesh 碎块网格
    corners 面角副本的平铺颜色, 每个面角四个分量
    exterior 每个面是否是外表面
    返回 {顶点下标: 颜色元组}, 只含连着外表面的顶点
    """
    corner_verts = [0] * len(mesh.loops)
    mesh.loops.foreach_get("vertex_index", corner_verts)
    starts = [0] * len(mesh.polygons)
    totals = [0] * len(mesh.polygons)
    mesh.polygons.foreach_get("loop_start", starts)
    mesh.polygons.foreach_get("loop_total", totals)
    sums, counts = {}, {}
    for face, (start, total) in enumerate(zip(starts, totals, strict=True)):
        if not exterior[face]:
            continue
        for loop in range(start, start + total):
            vert = corner_verts[loop]
            found = sums.setdefault(vert, [0.0, 0.0, 0.0, 0.0])
            for channel in range(4):
                found[channel] += corners[4 * loop + channel]
            counts[vert] = counts.get(vert, 0) + 1
    return {vert: tuple(value / counts[vert] for value in total) for vert, total in sums.items()}


def _restore_mesh(mesh):
    """把一块碎块的面角副本换算回点域颜色并删除副本

    mesh 碎块网格, 原地修改; 带着来源面序号, 0 是断面
    """
    faces = mesh.attributes[SOURCE_FACE_ATTRIBUTE]
    source_faces = [0] * len(mesh.polygons)
    faces.data.foreach_get("value", source_faces)
    exterior = [value != 0 for value in source_faces]
    for name in _point_colors(mesh):
        copy = mesh.attributes.get(POINT_COLOR_PREFIX + name)
        if copy is None or copy.domain != "CORNER":
            continue
        corners = [0.0] * (4 * len(mesh.loops))
        copy.data.foreach_get("color", corners)
        means = _exterior_means(mesh, corners, exterior)
        # 整块都在体内的碎块没有源网格的颜色可取, 保持原值
        if means:
            tree = KDTree(len(means))
            for vert in means:
                tree.insert(mesh.vertices[vert].co, vert)
            tree.balance()
            flat = []
            for vertex in mesh.vertices:
                found = means.get(vertex.index)
                if found is None:
                    found = means[tree.find(vertex.co)[1]]
                flat.extend(found)
            mesh.color_attributes[name].data.foreach_set("color", flat)
        mesh.attributes.remove(mesh.attributes[POINT_COLOR_PREFIX + name])
    # 对应的点域颜色已经不在的副本也要清掉, 不留在结果里; 先取名字, 删除会让属性引用失效
    for name in [a.name for a in mesh.attributes if a.name.startswith(POINT_COLOR_PREFIX)]:
        mesh.attributes.remove(mesh.attributes[name])


def restore(cells):
    """收尾时把全部碎块的点域颜色从面角副本换算回来; 必须在删除来源面序号之前调用

    cells 最终碎块与保留的父碎块
    """
    for cell in cells:
        mesh = cell.data
        if mesh.attributes.get(SOURCE_FACE_ATTRIBUTE) is None:
            continue
        _restore_mesh(mesh)
        mesh.update()
