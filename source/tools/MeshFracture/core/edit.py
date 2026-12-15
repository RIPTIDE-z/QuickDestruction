"""碎块后编辑 - 对已有破碎资产执行单块中分切, 沿注解铅笔拟合直线切, 以及多碎块无缝合并

所有新建物体与网格都经 ObjectLedger 管理, 失败时自动回滚, 不留下半成品或破坏原碎块;
编辑完成后调用 naming.renumber_asset 统一重排资产内全部碎块的平铺编号与名称
"""

import math
from dataclasses import dataclass

import bmesh
import bpy
from mathutils import Matrix, Vector

from ....common import asset, shards
from ....common.blender_context import mesh_edit
from ....common.transaction import ObjectLedger
from ..constants import INTERIOR_VGROUP_NAME, SHARD_LIMIT
from ..errors import MeshFractureError
from . import boolean, cell_objects, cleanup, interior, islands, materials, naming, shard_objects

# 判定两块碎块内部断面互为面对面内缝的法线点积上限 (夹角约 10 度以内视为反向)
SEAM_NORMAL_DOT = -0.985
# 3x3 对称矩阵 Jacobi 特征分解的迭代轮数, 12 轮即可收敛到浮点精度
PCA_ITERATIONS = 12
# 铅笔笔画最小有效跨度, 小于它视为退化点无法拟合直线
MIN_STROKE_SPAN = 1e-5
# 切面构造的半空间盒相对碎块对角线的放大倍数, 保证完整包裹碎块
HALF_SPACE_SCALE = 4.0
# 内缝外推时的最小重叠余量, 确保相邻两块在 Exact Boolean UNION 中可靠相交
MIN_SEAM_OVERLAP = 1e-4

# 错误消息键 (按 MeshFracture 上下文翻译)
OBJECT_MODE_MESSAGE = "Switch to Object Mode to edit shards"
SELECT_SHARDS_MESSAGE = "Select shards of a fractured asset to edit"
SINGLE_ASSET_MESSAGE = "Select shards from a single fractured asset"
MERGE_COUNT_MESSAGE = "Select at least two shards of the same asset to merge"
NO_STROKE_MESSAGE = "Draw an annotation stroke before cutting along a pencil line"
SHORT_STROKE_MESSAGE = "The annotation stroke is too short to define a cut line"
NO_CUT_HIT_MESSAGE = "The cut plane did not intersect any selected shard"
LIMIT_EXCEEDED_MESSAGE = "Editing would exceed the limit of {limit} shards"


@dataclass(frozen=True)
class EditResult:
    """一次碎块后编辑的产出摘要"""

    # 所属资产根集合
    root: object
    # 本次编辑直接产出的新碎块 (选中它们方便继续编辑)
    created: tuple
    # 编辑并重排后资产的全部最终碎块
    all_shards: tuple
    # 实际发生切分或合并的旧碎块数
    affected: int


def _jacobi_eigenvectors(cov):
    """对 3x3 对称矩阵做 Jacobi 特征分解, 返回按特征值降序排列的 [(特征值, 单位特征向量), ...]

    使用纯 Python 3x3 旋转避免引入 numpy 外部依赖, 12 轮即可达到双精度收敛
    cov 3x3 对称矩阵 [[a00, a01, a02], ...]
    返回 [(value, Vector), ...]
    """
    a = [list(row) for row in cov]
    v = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
    for _ in range(PCA_ITERATIONS):
        # 每次消去绝对值最大的非对角元素
        p, q = max(((0, 1), (0, 2), (1, 2)), key=lambda pair: abs(a[pair[0]][pair[1]]))
        off = a[p][q]
        if abs(off) <= 1e-15:
            break
        diff = a[q][q] - a[p][p]
        tau = diff / (2.0 * off)
        t = (1.0 if tau >= 0.0 else -1.0) / (abs(tau) + math.hypot(1.0, tau))
        c = 1.0 / math.hypot(1.0, t)
        s = t * c
        app, aqq = a[p][p], a[q][q]
        a[p][p] = app - t * off
        a[q][q] = aqq + t * off
        a[p][q] = a[q][p] = 0.0
        for r in range(3):
            if r in (p, q):
                continue
            arp, arq = a[r][p], a[r][q]
            a[r][p] = a[p][r] = c * arp - s * arq
            a[r][q] = a[q][r] = s * arp + c * arq
        for r in range(3):
            vrp, vrq = v[r][p], v[r][q]
            v[r][p] = c * vrp - s * vrq
            v[r][q] = s * vrp + c * vrq
    pairs = [(a[i][i], Vector((v[0][i], v[1][i], v[2][i])).normalized()) for i in range(3)]
    pairs.sort(key=lambda item: item[0], reverse=True)
    return pairs


def pca_axes(points):
    """求一组 3D 点的质心与按方差降序排列的三条正交主轴

    points Vector 序列
    返回 (质心 Vector, (主轴1, 主轴2, 主轴3), (方差1, 方差2, 方差3))
    """
    count = len(points)
    center = sum(points, Vector()) / count
    cov = [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]
    for point in points:
        d = point - center
        for i in range(3):
            for j in range(i, 3):
                cov[i][j] += d[i] * d[j]
    for i in range(3):
        for j in range(i):
            cov[i][j] = cov[j][i]
    pairs = _jacobi_eigenvectors(cov)
    axes = tuple(item[1] for item in pairs)
    values = tuple(item[0] for item in pairs)
    return center, axes, values


def view_direction(context):
    """取当前 3D 视口的观察方向单位向量; 后台模式或无 3D 视口时返回 None

    context Blender 上下文
    返回 单位 Vector 或 None
    """
    region_3d = getattr(context, "region_data", None)
    if region_3d is not None and hasattr(region_3d, "view_rotation"):
        return (region_3d.view_rotation @ Vector((0.0, 0.0, -1.0))).normalized()
    window = getattr(context, "window", None)
    if window is None or window.screen is None:
        return None
    best = None
    best_size = -1
    for area in window.screen.areas:
        if area.type != "VIEW_3D":
            continue
        size = area.width * area.height
        space = area.spaces.active
        if size > best_size and space is not None and space.region_3d is not None:
            best_size = size
            best = space.region_3d
    if best is None:
        return None
    return (best.view_rotation @ Vector((0.0, 0.0, -1.0))).normalized()


def _latest_annotation_stroke(scene):
    """从活动注解层当前帧取出最后一条包含有效跨度的笔画

    与 sampling._annotation_points 保持一致, 取不晚于当前帧的最近关键帧而不是 active_frame 缓存
    scene Blender 场景
    返回 (关键帧对象, 笔画对象, 世界坐标点列表)
    """
    annotation = scene.annotation
    if annotation is None:
        raise MeshFractureError(NO_STROKE_MESSAGE)
    layers = annotation.layers
    if not 0 <= layers.active_index < len(layers):
        raise MeshFractureError(NO_STROKE_MESSAGE)
    held = [
        frame
        for frame in layers[layers.active_index].frames
        if frame.frame_number <= scene.frame_current
    ]
    if not held:
        raise MeshFractureError(NO_STROKE_MESSAGE)
    frame = max(held, key=lambda item: item.frame_number)
    if not frame.strokes:
        raise MeshFractureError(NO_STROKE_MESSAGE)
    for stroke in reversed(list(frame.strokes)):
        points = [point.co.copy() for point in stroke.points]
        if len(points) < 2:
            continue
        span = max((point - points[0]).length for point in points)
        if span >= MIN_STROKE_SPAN:
            return frame, stroke, points
    raise MeshFractureError(SHORT_STROKE_MESSAGE)


def _orthogonal_axis(direction):
    """返回一个与 direction 垂直的单位向量, 用作极端退化时的兜底法线"""
    helper = Vector((0.0, 0.0, 1.0)) if abs(direction.z) < 0.9 else Vector((1.0, 0.0, 0.0))
    return direction.cross(helper).normalized()


def annotation_plane(context, targets, *, view_dir=None):
    """把活动注解层的最新笔画拟合成近似直线, 结合视口视线或碎块薄轴构造切割平面

    context Blender 上下文
    targets 选中的碎块物体列表, 无视口时取其最薄主轴辅助定向
    view_dir 可选的显式观察方向 (供脚本/测试指定), 缺省从 3D 视口读取
    返回 (平面上一点 Vector, 单位法线 Vector, 注解帧对象, 笔画对象)
    """
    frame, stroke, points = _latest_annotation_stroke(context.scene)
    center, (line_dir, second_dir, _third_dir), _vars = pca_axes(points)
    direction = view_dir if view_dir is not None else view_direction(context)
    normal = None
    if direction is not None and direction.length > 1e-6:
        candidate = line_dir.cross(direction.normalized())
        if candidate.length > 1e-4:
            normal = candidate.normalized()
    # 后台模式或视线恰好与笔画平行时, 回退到待切碎块的最薄方向 (如玻璃厚度法线)
    if normal is None and targets:
        verts = [obj.matrix_world @ v.co for obj in targets for v in obj.data.vertices]
        if len(verts) >= 3:
            _c, (_a1, _a2, thin_axis), _v = pca_axes(verts)
            candidate = line_dir.cross(thin_axis)
            if candidate.length > 1e-4:
                normal = candidate.normalized()
    if normal is None:
        candidate = line_dir.cross(second_dir)
        normal = candidate.normalized() if candidate.length > 1e-4 else _orthogonal_axis(line_dir)
    return center, normal, frame, stroke


def bisect_plane_of(shard):
    """计算单块碎块的中分切割平面: 过顶点质心, 法线沿碎块最长的 PCA 主轴

    shard 碎块物体
    返回 (平面上一点 Vector, 单位法线 Vector)
    """
    verts = [shard.matrix_world @ vertex.co for vertex in shard.data.vertices]
    if not verts:
        raise MeshFractureError('Mesh "{name}" has no faces', name=shard.name)
    center, (longest, _mid, _short), _vars = pca_axes(verts)
    return center, longest


def validate_targets(context, objects, *, minimum=1):
    """校验待编辑的选中碎块: 物体模式, 全部为同一破碎资产的最终碎块且达到数量要求

    context Blender 上下文
    objects 候选物体序列
    minimum 所需最少碎块数
    返回 (资产根集合, 去重并按路径排序的碎块列表)
    """
    if context.mode != "OBJECT":
        raise MeshFractureError(OBJECT_MODE_MESSAGE)
    picked = []
    seen = set()
    for obj in objects:
        if obj is None or obj.name in seen:
            continue
        if (
            obj.type != "MESH"
            or shards.asset_of(obj) is None
            or shards.is_parent(obj)
            or shards.PATH_MARK not in obj
        ):
            raise MeshFractureError(SELECT_SHARDS_MESSAGE)
        seen.add(obj.name)
        picked.append(obj)
    if not picked:
        raise MeshFractureError(SELECT_SHARDS_MESSAGE)
    roots = asset.resolve(picked)
    if len(roots) != 1:
        raise MeshFractureError(SINGLE_ASSET_MESSAGE)
    if len(picked) < minimum:
        raise MeshFractureError(MERGE_COUNT_MESSAGE if minimum >= 2 else SELECT_SHARDS_MESSAGE)
    picked.sort(key=shards.path_of)
    return roots[0], picked


def _build_half_space_box(name, point, normal, size, template, material_index, smooth, tracker):
    """构造贴合切面 point 且沿 +normal 延伸的超大长方体网格, 面全部标记为隐藏以传递断面标记

    name 网格名
    point 切面上的基准点 (已含内缩偏移)
    normal 指向保留半空间的单位法线
    size 半空间盒的边长
    template 被切碎块物体, 用于复制材质槽
    material_index 新断面使用的材质槽编号
    smooth 新断面是否平滑着色
    tracker 回收账本
    返回 网格数据
    """
    axis_z = normal.normalized()
    axis_x = _orthogonal_axis(axis_z)
    axis_y = axis_z.cross(axis_x).normalized()
    half = size * 0.5
    # 局部盒在 Z 方向覆盖 [0, size], X/Y 覆盖 [-half, half], 变换到世界切面
    frame = Matrix(
        (
            (axis_x.x, axis_y.x, axis_z.x, point.x),
            (axis_x.y, axis_y.y, axis_z.y, point.y),
            (axis_x.z, axis_y.z, axis_z.z, point.z),
            (0.0, 0.0, 0.0, 1.0),
        )
    )
    mesh = tracker.track("meshes", bpy.data.meshes.new(name))
    for slot in template.material_slots:
        mesh.materials.append(slot.material)
    materials.append_interior_slot(mesh, template, material_index, tracker)
    slot_index = min(material_index, max(0, len(mesh.materials) - 1))
    bm = bmesh.new()
    try:
        bmesh.ops.create_cube(bm, size=1.0)
        scale_shift = Matrix.Translation((0.0, 0.0, half)) @ Matrix.Diagonal(
            (size, size, size, 1.0)
        )
        bm.transform(frame @ scale_shift)
        for face in bm.faces:
            face.material_index = slot_index
            face.smooth = smooth
            # 隐藏标记用于 Exact Boolean 后识别新生成的断面
            face.hide = True
        bm.to_mesh(mesh)
    finally:
        bm.free()
    mesh.update()
    return mesh


def _prepare_operand(shard, holder, tracker):
    """复制被切碎块为临时求交操作数, 把已有 qd_interior 面同步写入 face.hide 以便求交后保留

    shard 原碎块物体
    holder 临时链接的集合
    tracker 回收账本
    返回 临时操作数物体
    """
    copy_mesh = tracker.track("meshes", shard.data.copy())
    with mesh_edit(copy_mesh) as bm:
        layer = bm.faces.layers.bool.get(shards.INTERIOR_ATTRIBUTE)
        for face in bm.faces:
            face.hide = bool(face[layer]) if layer is not None else False
        bm.to_mesh(copy_mesh)
    copy_mesh.update()
    operand = tracker.track("objects", bpy.data.objects.new(f"QDEDIT_OP_{shard.name}", copy_mesh))
    operand.matrix_world = shard.matrix_world.copy()
    holder.objects.link(operand)
    return operand


def _dissolve_cut_faces(obj):
    """对单块新切出的碎块合并断面或外表面内的多余共面边, 严格保护材质, UV, 接缝与锐边"""
    with mesh_edit(obj.data) as bm:
        bm.normal_update()
        # 只合并两侧隐藏状态相同 (同为断面或同为外表面) 的边, 保护内外交界轮廓
        edges = [
            edge
            for edge in bm.edges
            if len(edge.link_faces) == 2 and edge.link_faces[0].hide == edge.link_faces[1].hide
        ]
        if edges:
            bmesh.ops.dissolve_limit(
                bm,
                angle_limit=cleanup.COPLANAR_ANGLE,
                edges=edges,
                delimit={"MATERIAL", "UV", "SEAM", "SHARP"},
            )
        bm.to_mesh(obj.data)
    obj.data.update()


def _bake_half_spaces(sides, modifiers, snapshot, depsgraph, shape, tracker):
    """求值并整理正负两个半空间求交结果, 返回 (非空碎块列表, 含多孤岛的碎块集合)"""
    produced = []
    multi = set()
    for cell, modifier in zip(sides, modifiers, strict=True):
        with boolean.validated_evaluation(cell, modifier, snapshot, depsgraph, shape) as evaluated:
            mesh = tracker.track("meshes", bpy.data.meshes.new_from_object(evaluated))
        old_mesh = cell.data
        cell.data = mesh
        cell.modifiers.remove(modifier)
        if old_mesh.users == 0:
            tracker.bury(old_mesh)
        parts = cleanup.weld_intersection(mesh, snapshot.weld_distance)
        if not mesh.polygons:
            shard_objects.discard_object(tracker, cell)
            continue
        if parts > 1:
            multi.add(cell)
        produced.append(cell)
    return produced, multi


def _cut_single_shard(context, shard, point, normal, margin, settings, holder, tracker):
    """用平面 (point, normal) 把一块碎块切为两半 (含间隙与孤岛拆分), 未相交时返回 None

    context Blender 上下文
    shard 原碎块物体
    point 世界空间平面上一点
    normal 世界空间平面单位法线
    margin 半间隙内缩量
    settings 破碎参数值
    holder 碎块所在的集合
    tracker 回收账本
    返回 新碎块列表; 平面未穿过该碎块 (仅单侧有几何或均为空) 时返回 None
    """
    snapshot = boolean.inspect_mesh(shard.name, shard.data, shard.matrix_world)
    size = max(snapshot.diagonal * HALF_SPACE_SCALE, 1.0)
    operand = _prepare_operand(shard, holder, tracker)
    sides = []
    modifiers = []
    for sign, tag in ((1.0, "pos"), (-1.0, "neg")):
        side_normal = normal * sign
        side_point = point + side_normal * margin
        box_mesh = _build_half_space_box(
            f"QDEDIT_{tag}_{shard.name}",
            side_point,
            side_normal,
            size,
            shard,
            settings.material_index,
            settings.use_smooth_faces,
            tracker,
        )
        cell = tracker.track("objects", bpy.data.objects.new(box_mesh.name, box_mesh))
        holder.objects.link(cell)
        cell_objects.sync_slot_links(shard, cell)
        modifier = cell.modifiers.new(name="Boolean", type="BOOLEAN")
        modifier.object = operand
        boolean.configure_intersection(modifier, snapshot)
        sides.append(cell)
        modifiers.append(modifier)
    context.view_layer.update()
    depsgraph = context.evaluated_depsgraph_get()
    shape = boolean.source_shape(operand, depsgraph, snapshot)
    produced, multi = _bake_half_spaces(sides, modifiers, snapshot, depsgraph, shape, tracker)
    shard_objects.discard_object(tracker, operand)
    # 切面没有真正把碎块分成两侧时放弃本次临时产物, 保持原碎块不动
    if len(produced) < 2:
        for cell in produced:
            shard_objects.discard_object(tracker, cell)
        return None
    if settings.use_island_split and multi:
        produced = islands.split_islands(produced, multi, tracker)
    for cell in produced:
        _dissolve_cut_faces(cell)
    if settings.use_recenter:
        shard_objects.recenter(produced)
    interior.finish_interior(produced, settings)
    return produced


def _shard_holder(root, shard):
    """取碎块当前所在的集合; 优先复用它自己的集合, 否则放进根集合下第一个子集合或根集合"""
    for collection in shard.users_collection:
        if collection == root or collection.name in root.children:
            return collection
    if root.children:
        return root.children[0]
    return root


def _discard_committed_objects(objects):
    """在编辑全部成功后批量移除被替换的旧碎块及其无主网格"""
    datas = {}
    for obj in objects:
        if obj.data is not None:
            datas[obj.data] = None
    if objects:
        bpy.data.batch_remove(objects)
    orphans = [data for data in datas if data.users == 0]
    if orphans:
        bpy.data.batch_remove(orphans)


def split_shards(context, root, targets, settings, *, plane=None):
    """切分选中碎块: plane 为 None 时逐块按各自最长轴中分, 否则按同一世界平面一刀切

    context Blender 上下文
    root 所属资产根集合
    targets 待切碎块列表
    settings 破碎参数值
    plane 可选 (point, normal) 世界切割平面
    返回 EditResult
    """
    existing = asset.shards_of(root)
    asset_id = shards.asset_of(root)
    source_name = asset.source_label(root)
    margin = asset.gap_of(root) * 0.5
    tracker = ObjectLedger()
    created = []
    replaced = []
    next_index = (
        max((shards.path_of(obj)[0] for obj in existing if shards.path_of(obj)), default=0) + 1
    )
    try:
        for shard in targets:
            cut_point, cut_normal = bisect_plane_of(shard) if plane is None else plane
            holder = _shard_holder(root, shard)
            pieces = _cut_single_shard(
                context, shard, cut_point, cut_normal, margin, settings, holder, tracker
            )
            if not pieces:
                continue
            if len(existing) - len(replaced) + len(created) + len(pieces) - 1 > SHARD_LIMIT:
                raise MeshFractureError(LIMIT_EXCEEDED_MESSAGE, limit=SHARD_LIMIT)
            pinned = shards.is_pinned(shard)
            owner_name = shard.get(shards.SOURCE_MARK) or source_name
            for piece in pieces:
                shards.mark(piece, owner_name, (next_index,), asset_id)
                next_index += 1
                if pinned:
                    shards.set_pinned(piece, True)
            created.extend(pieces)
            replaced.append(shard)
        if not created:
            raise MeshFractureError(NO_CUT_HIT_MESSAGE)
        tracker.flush()
    except Exception:
        tracker.rollback()
        raise
    _discard_committed_objects(replaced)
    all_shards = naming.renumber_asset(root, suffix=settings.shard_suffix, flatten_paths=True)
    return EditResult(root, tuple(created), tuple(all_shards), len(replaced))


def _world_interior_faces(mesh):
    """提取世界坐标网格中所有 qd_interior=True 的断面几何摘要: (面序号, 面心, 单位法线, 最小角, 最大角)"""
    layer_attr = mesh.attributes.get(shards.INTERIOR_ATTRIBUTE)
    if layer_attr is None:
        return []
    flags = [False] * len(mesh.polygons)
    layer_attr.data.foreach_get("value", flags)
    result = []
    verts = mesh.vertices
    for poly, is_interior in zip(mesh.polygons, flags, strict=True):
        if not is_interior or poly.normal.length <= 1e-9:
            continue
        coords = [verts[idx].co for idx in poly.vertices]
        low = Vector(tuple(min(p[a] for p in coords) for a in range(3)))
        high = Vector(tuple(max(p[a] for p in coords) for a in range(3)))
        result.append((poly.index, poly.center.copy(), poly.normal.normalized(), low, high))
    return result


def _boxes_overlap(low_a, high_a, low_b, high_b, pad):
    """两个轴对齐包围盒外扩 pad 后是否相交"""
    return all(low_a[i] - pad <= high_b[i] and low_b[i] - pad <= high_a[i] for i in range(3))


def _find_seam_pairs(meshes, gap):
    """找出多块碎块之间彼此面对面的内部断面配对, 返回 (每块需外推的面字典, 相邻碎块边集合)"""
    summaries = [_world_interior_faces(mesh) for mesh in meshes]
    tol = max(gap * 0.5, 1e-3)
    pad = gap + tol
    seam_faces = [{} for _ in meshes]
    adjacent = set()
    for i in range(len(meshes)):
        for j in range(i + 1, len(meshes)):
            for idx_a, center_a, normal_a, low_a, high_a in summaries[i]:
                for idx_b, center_b, normal_b, low_b, high_b in summaries[j]:
                    if normal_a.dot(normal_b) > SEAM_NORMAL_DOT:
                        continue
                    if not _boxes_overlap(low_a, high_a, low_b, high_b, pad):
                        continue
                    # 面 b 相对面 a 沿面 a 外法线的距离应接近切割间隙 gap
                    dist = (center_b - center_a).dot(normal_a)
                    if -tol <= dist <= gap + tol:
                        seam_faces[i][idx_a] = normal_a
                        seam_faces[j][idx_b] = normal_b
                        adjacent.add((i, j))
    return seam_faces, adjacent


def _push_seam_faces(mesh, face_normals, push):
    """把碎块中已配对的内缝面顶点沿各自去重后的外法线推进 push, 闭合相邻切割间隙"""
    if not face_normals or push <= 0.0:
        return
    with mesh_edit(mesh) as bm:
        bm.faces.ensure_lookup_table()
        # 顶点可能同时落在多条不同朝向的内缝面上, 按近似法线去重后逐方向叠加偏移
        vert_dirs = {}
        for face_idx, normal in face_normals.items():
            if face_idx >= len(bm.faces):
                continue
            for vert in bm.faces[face_idx].verts:
                bucket = vert_dirs.setdefault(vert, [])
                if all(existing.dot(normal) < 0.99 for existing in bucket):
                    bucket.append(normal)
        for vert, normals in vert_dirs.items():
            delta = Vector()
            for normal in normals:
                delta += normal * push
            vert.co += delta
        bm.normal_update()
        bm.to_mesh(mesh)
    mesh.update()


def _ensure_interior_attribute(mesh):
    """保证网格存在 qd_interior 布尔面属性, 以便 Exact Boolean UNION 准确传承断面标记"""
    if mesh.attributes.get(shards.INTERIOR_ATTRIBUTE) is None:
        mesh.attributes.new(shards.INTERIOR_ATTRIBUTE, "BOOLEAN", "FACE")


def _remap_mesh_materials(mesh, slots, order):
    """把单个网格的材质槽并入统一材质表并重写各面的材质索引"""
    remap = []
    for mat in mesh.materials:
        if mat not in slots:
            slots[mat] = len(order)
            order.append(mat)
        remap.append(slots[mat])
    for poly in mesh.polygons:
        if poly.material_index < len(remap):
            poly.material_index = remap[poly.material_index]
    mesh.materials.clear()
    for mat in order:
        mesh.materials.append(mat)


def _unify_materials(meshes):
    """把多块碎块的材质槽归并到统一顺序并重映射各面 material_index, 返回合并后的材质列表"""
    slots = {}
    order = []
    for mesh in meshes:
        if mesh.materials:
            _remap_mesh_materials(mesh, slots, order)
    # 没有任何材质的网格也补齐统一材质表, 保证布尔运算前后槽位一致
    for mesh in meshes:
        if order and not mesh.materials:
            for mat in order:
                mesh.materials.append(mat)
    return order


def _connected_groups(count, edges):
    """按相邻边把碎块序号划分为连通分量列表"""
    graph = {i: [] for i in range(count)}
    for a, b in edges:
        graph[a].append(b)
        graph[b].append(a)
    seen = set()
    groups = []
    for start in range(count):
        if start in seen:
            continue
        stack = [start]
        seen.add(start)
        group = []
        while stack:
            node = stack.pop()
            group.append(node)
            for nxt in graph[node]:
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        groups.append(sorted(group))
    return groups


def _join_meshes_plain(meshes, target_mesh):
    """把多份世界空间网格直接拼接进 target_mesh, 完整保留材质槽与 qd_interior 面属性"""
    bm = bmesh.new()
    try:
        for mesh in meshes:
            bm.from_mesh(mesh)
        bm.to_mesh(target_mesh)
    finally:
        bm.free()
    target_mesh.update()


def _union_group(context, group_meshes, holder, tracker):
    """用 Exact Boolean UNION 无缝融合一组相邻世界空间网格; 失败时安全回退为直接拼接"""
    if len(group_meshes) == 1:
        return group_meshes[0]
    base_mesh = tracker.track("meshes", group_meshes[0].copy())
    base_obj = tracker.track("objects", bpy.data.objects.new("QDEDIT_UNION_BASE", base_mesh))
    holder.objects.link(base_obj)
    for other_mesh in group_meshes[1:]:
        other_obj = tracker.track("objects", bpy.data.objects.new("QDEDIT_UNION_OP", other_mesh))
        holder.objects.link(other_obj)
        modifier = base_obj.modifiers.new(name="Boolean", type="BOOLEAN")
        modifier.operation = "UNION"
        modifier.solver = "EXACT"
        modifier.use_self = True
        modifier.use_hole_tolerant = True
        modifier.object = other_obj
        context.view_layer.update()
        depsgraph = context.evaluated_depsgraph_get()
        evaluated = base_obj.evaluated_get(depsgraph)
        try:
            merged_mesh = tracker.track("meshes", bpy.data.meshes.new_from_object(evaluated))
        except RuntimeError:
            merged_mesh = None
        base_obj.modifiers.remove(modifier)
        shard_objects.discard_object(tracker, other_obj)
        if merged_mesh is None or not merged_mesh.polygons:
            if merged_mesh is not None:
                tracker.bury(merged_mesh)
            # 极端非流形几何无法完成布尔并集时退回直接拼接, 保证不丢失任何碎块
            fallback = tracker.track("meshes", bpy.data.meshes.new("QDEDIT_UNION_FALLBACK"))
            for mat in group_meshes[0].materials:
                fallback.materials.append(mat)
            _join_meshes_plain(group_meshes, fallback)
            shard_objects.discard_object(tracker, base_obj)
            return fallback
        old = base_obj.data
        base_obj.data = merged_mesh
        if old.users == 0:
            tracker.bury(old)
    result_mesh = base_obj.data
    holder.objects.unlink(base_obj)
    tracker.bury(base_obj)
    return result_mesh


def _finalize_merged_mesh(obj, settings, weld_dist):
    """整理合并后的碎块网格: 焊接, 清理散元素, 合并共面内缝边, 刷新断面顶点组与锐边"""
    with mesh_edit(obj.data) as bm:
        bmesh.ops.remove_doubles(bm, verts=list(bm.verts), dist=weld_dist)
        cleanup.drop_loose(bm)
        bm.normal_update()
        layer = bm.faces.layers.bool.get(shards.INTERIOR_ATTRIBUTE)
        if layer is None:
            layer = bm.faces.layers.bool.new(shards.INTERIOR_ATTRIBUTE)
        # 只合并同为断面或同为外表面的共面边, 消除融合后留在平面的旧切割缝线
        edges = [
            edge
            for edge in bm.edges
            if len(edge.link_faces) == 2 and edge.link_faces[0][layer] == edge.link_faces[1][layer]
        ]
        if edges:
            bmesh.ops.dissolve_limit(
                bm,
                angle_limit=cleanup.COPLANAR_ANGLE,
                edges=edges,
                delimit={"MATERIAL", "UV", "SEAM", "SHARP"},
            )
        # 按 qd_interior 重建内外交界锐边与断面顶点组
        if settings.use_sharp_edges:
            for edge in bm.edges:
                if len({bool(face[layer]) for face in edge.link_faces}) == 2:
                    edge.smooth = False
        if settings.use_interior_vgroup:
            exterior = {vert for face in bm.faces if not face[layer] for vert in face.verts}
            group = obj.vertex_groups.get(INTERIOR_VGROUP_NAME)
            if group is None:
                group = obj.vertex_groups.new(name=INTERIOR_VGROUP_NAME)
            deform = bm.verts.layers.deform.verify()
            for vert in bm.verts:
                if vert not in exterior:
                    vert[deform][group.index] = 1.0
        bm.to_mesh(obj.data)
    obj.data.update()


def _mesh_bounds(mesh):
    """计算网格顶点的轴对齐包围盒 (最小角, 最大角)"""
    coords = [v.co for v in mesh.vertices]
    low = Vector(tuple(min(p[a] for p in coords) for a in range(3)))
    high = Vector(tuple(max(p[a] for p in coords) for a in range(3)))
    return low, high


def _add_overlapping_edges(world_meshes, adjacent):
    """即使切割间隙为 0, 也把包围盒直接接触或重叠的碎块对归入同一并集组"""
    boxes = [_mesh_bounds(mesh) for mesh in world_meshes]
    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            if (i, j) not in adjacent and _boxes_overlap(*boxes[i], *boxes[j], 1e-4):
                adjacent.add((i, j))


def merge_shards(context, root, targets, settings):
    """将同一资产中选中的两块及以上碎块无缝合并为一个碎块并重排名称

    相邻碎块之间面对面的内部断面会自动外推半个切割间隙后做 Exact Boolean UNION,
    从而消除原有缝隙且不改变外轮廓及与未合并碎块的缝隙
    context Blender 上下文
    root 所属资产根集合
    targets 待合并碎块列表 (至少 2 块)
    settings 破碎参数值
    返回 EditResult
    """
    asset_id = shards.asset_of(root)
    source_name = asset.source_label(root)
    gap = asset.gap_of(root)
    holder = _shard_holder(root, targets[0])
    tracker = ObjectLedger()
    try:
        world_meshes = []
        for shard in targets:
            mesh = tracker.track("meshes", shard.data.copy())
            mesh.transform(shard.matrix_world)
            _ensure_interior_attribute(mesh)
            world_meshes.append(mesh)
        materials_order = _unify_materials(world_meshes)
        seam_faces, adjacent = _find_seam_pairs(world_meshes, gap)
        if gap > 0.0:
            push = gap * 0.5 + max(gap * 0.05, MIN_SEAM_OVERLAP)
            for mesh, normals in zip(world_meshes, seam_faces, strict=True):
                _push_seam_faces(mesh, normals, push)
        _add_overlapping_edges(world_meshes, adjacent)
        groups = _connected_groups(len(world_meshes), adjacent)
        fused = [
            _union_group(context, [world_meshes[idx] for idx in group], holder, tracker)
            for group in groups
        ]
        final_mesh = tracker.track("meshes", bpy.data.meshes.new(f"QDEDIT_MERGED_{root.name}"))
        for mat in materials_order:
            final_mesh.materials.append(mat)
        _ensure_interior_attribute(final_mesh)
        _join_meshes_plain(fused, final_mesh)
        merged_obj = tracker.track("objects", bpy.data.objects.new(final_mesh.name, final_mesh))
        holder.objects.link(merged_obj)
        low, high = _mesh_bounds(final_mesh)
        weld_dist = max(boolean.bounds_diagonal(tuple(low), tuple(high)) * 1e-6, 1e-6)
        _finalize_merged_mesh(merged_obj, settings, weld_dist)
        if settings.use_recenter:
            shard_objects.recenter([merged_obj])
        # 给合并块分配严格大于现存路径首位的临时路径, 稍后由 renumber_asset 统一平铺重排
        existing = asset.shards_of(root)
        existing_max = (
            max((shards.path_of(obj)[0] for obj in existing if shards.path_of(obj)), default=0) + 1
        )
        owner_name = targets[0].get(shards.SOURCE_MARK) or source_name
        shards.mark(merged_obj, owner_name, (existing_max,), asset_id)
        if any(shards.is_pinned(shard) for shard in targets):
            shards.set_pinned(merged_obj, True)
        tracker.flush()
    except Exception:
        tracker.rollback()
        raise
    _discard_committed_objects(targets)
    all_shards = naming.renumber_asset(root, suffix=settings.shard_suffix, flatten_paths=True)
    return EditResult(root, (merged_obj,), tuple(all_shards), len(targets))
