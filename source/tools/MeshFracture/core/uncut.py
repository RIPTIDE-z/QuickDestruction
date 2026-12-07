"""不切的部件 - 只切选中部件时其余连通块原样成为碎块: 并入最近的碎块, 各自成块或合成一块

在全部切割与递归结束之后才放进来, 所以递归不会再切它们
几何原样保留, 来源面序号与点域颜色副本也一起带着, 收尾时与切出的碎块一样处理
部件与别的碎块互相穿插时只检测不修复, 交给调用方告警: 模拟里重叠的碰撞体会被猛地推开
"""

import bmesh
import bpy
from mathutils import Vector
from mathutils.bvhtree import BVHTree

from ....common.blender_context import vertex_coordinates
from . import cell_objects, materials, overlap, shard_objects

# 重叠检测用的暂存网格名
SCRATCH_NAME = "QDTMP_overlap"


def _world_bounds(mesh, matrix):
    """网格的世界空间包围盒, 直接从顶点算

    不用物体的 bound_box: 递归期间碎块所在的集合被排除出视图层, 没求值过的物体的 bound_box 不可信
    mesh 网格数据, 局部坐标
    matrix 世界矩阵
    返回 (最小角点, 最大角点)
    """
    flat = vertex_coordinates(mesh)
    points = [matrix @ Vector(flat[index : index + 3]) for index in range(0, len(flat), 3)]
    low = tuple(min(point[axis] for point in points) for axis in range(3))
    high = tuple(max(point[axis] for point in points) for axis in range(3))
    return low, high


def _touching(first, second):
    """两个包围盒是否接触

    first 包围盒 (最小角点, 最大角点)
    second 包围盒
    返回 接触为真
    """
    return all(
        first[0][axis] <= second[1][axis] and second[0][axis] <= first[1][axis] for axis in range(3)
    )


def _overlapping(items, cells, tracker):
    """部件与包围盒碰得到的碎块之间, 以及部件之间互相穿插或包住的对

    items [(网格, 世界矩阵), ...] 要检查的部件
    cells 切出的碎块
    tracker 回收账本, 暂存网格用完登记为待删
    返回 [(部件序号, 部件序号或碎块), ...]: 另一方是部件时为序号, 是碎块时为碎块物体
    """
    boxes = [_world_bounds(mesh, matrix) for mesh, matrix in items]
    # 只把包围盒碰得到部件的碎块交给重叠检测, 其余碎块不花求交代价
    nearby = [
        cell
        for cell in cells
        if any(_touching(_world_bounds(cell.data, cell.matrix_world), box) for box in boxes)
    ]
    scratch = tracker.track("meshes", bpy.data.meshes.new(SCRATCH_NAME))
    try:
        pairs = overlap.find_overlaps(
            [*items, *((cell.data, cell.matrix_world) for cell in nearby)],
            scratch,
            set(range(len(items))),
        )
    finally:
        tracker.bury(scratch)
    count = len(items)
    # 序号较小的一方总是部件; 另一方在部件之后的是碎块
    return [
        (first, second if second < count else nearby[second - count]) for first, second in pairs
    ]


def _pairs(found, owner_of):
    """把部件之间与部件和碎块之间的重叠换成碎块对, 去掉同一块碎块自己与自己的

    found _overlapping 的结果
    owner_of 部件序号 -> 它所在的碎块
    返回 ((碎块, 碎块), ...), 按名字去重
    """
    result, seen = [], set()
    for first, second in found:
        a = owner_of(first)
        b = owner_of(second) if isinstance(second, int) else second
        key = tuple(sorted((a.name, b.name)))
        if a is b or key in seen:
            continue
        seen.add(key)
        result.append((a, b))
    return tuple(result)


def _world_tree(cells):
    """全部碎块表面在世界坐标里的求交树

    cells 碎块物体列表
    返回 (BVHTree, 树内面序号到碎块序号的映射)
    """
    coords, polygons, owner = [], [], []
    for index, cell in enumerate(cells):
        matrix = cell.matrix_world
        offset = len(coords)
        coords.extend(matrix @ vertex.co for vertex in cell.data.vertices)
        for polygon in cell.data.polygons:
            polygons.append([offset + vertex for vertex in polygon.vertices])
            owner.append(index)
    return BVHTree.FromPolygons(coords, polygons), owner


def _nearest(mesh, matrix, tree, owner):
    """离部件最近的碎块: 取部件全部顶点到碎块表面的最近距离

    mesh 部件网格, 局部坐标
    matrix 部件的世界矩阵
    tree _world_tree 的求交树
    owner 树内面序号到碎块序号的映射
    返回 碎块序号; 找不到时为 None
    """
    best = None
    for vertex in mesh.vertices:
        location, _normal, face, distance = tree.find_nearest(matrix @ vertex.co)
        if location is not None and (best is None or distance < best[0]):
            best = (distance, owner[face])
    return None if best is None else best[1]


def _join(cell, meshes, matrix):
    """把部件网格换到碎块的局部坐标后追加进碎块网格

    cell 收到部件的碎块, 网格原地修改
    meshes 部件网格列表, 原地变换
    matrix 部件的世界矩阵
    """
    local = cell.matrix_world.inverted() @ matrix
    bm = bmesh.new()
    try:
        bm.from_mesh(cell.data)
        for mesh in meshes:
            mesh.transform(local)
            # 读入非空的 BMesh 时是追加几何, 同名的数据层合在一起
            bm.from_mesh(mesh)
        bm.to_mesh(cell.data)
    finally:
        bm.free()
    cell.data.update()


def _attach(loose, matrix, cells, settings, tracker):
    """每个部件并入离它最近的碎块; 先查重叠, 并入之后部件就分不出来了

    loose 部件网格列表, 局部坐标; 并入后登记为待删
    matrix 部件的世界矩阵
    cells 碎块物体列表, 网格原地修改
    settings 参数值, 用到重设原点
    tracker 回收账本
    返回 互相重叠的碎块对; 部件与收到它的碎块之间的接触不算
    """
    tree, owner = _world_tree(cells)
    targets = [_nearest(mesh, matrix, tree, owner) for mesh in loose]
    found = _overlapping([(mesh, matrix) for mesh in loose], cells, tracker)
    pairs = _pairs(found, lambda index: cells[targets[index]])
    received = {}
    for mesh, target in zip(loose, targets, strict=True):
        received.setdefault(target, []).append(mesh)
    for target, meshes in received.items():
        _join(cells[target], meshes, matrix)
    for mesh in loose:
        tracker.bury(mesh)
    # 并入部件后顶点平均位置变了, 原点跟着重设
    if settings.use_recenter:
        shard_objects.recenter([cells[target] for target in sorted(received)])
    return pairs


def place(loose, matrix, cells, naming, settings, start):
    """把不切的部件放进结果: 按 cut_unsplit 并入最近的碎块, 或者建成新碎块

    新碎块与切出的碎块同一个样式: 材质槽与链接方式, 断面材质槽, 碎块标记与资产标识
    loose 部件网格列表, 局部坐标, 已按 cut_unsplit 分好组
    matrix 部件的世界矩阵, 即源物体求值后的世界矩阵
    cells 切出的最终碎块, 并入时原地修改
    naming NamingPlan, 提供源物体, 回收账本与首次切割的批次
    settings 参数值
    start 新碎块的第一个序号, 接在首次切割的碎块之后
    返回 (新建的碎块列表, 互相重叠的碎块对)
    """
    if not loose or not cells:
        return [], ()
    tracker = naming.tracker
    if settings.cut_unsplit == "ATTACH":
        return [], _attach(loose, matrix, cells, settings, tracker)
    source = naming.source
    batch = naming.first_batch()
    created = []
    for mesh in loose:
        # 断面材质索引指向最后一个槽之后时, 碎块多一个断面材质槽, 与切出的碎块一致
        materials.append_interior_slot(mesh, source, settings.material_index, tracker)
        cell = batch.new_object(mesh, matrix.translation)
        cell.matrix_world = matrix
        cell_objects.sync_slot_links(source, cell)
        created.append(cell)
    if settings.use_recenter:
        shard_objects.recenter(created)
    batch.number(created, start)
    found = _overlapping([(cell.data, cell.matrix_world) for cell in created], cells, tracker)
    return created, _pairs(found, lambda index: created[index])
