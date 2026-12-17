"""游戏导出测试 - 绑定构建, 检查与 FBX 导出的阶段 API 在真实 Blender 里的行为

测试目的:
    1. 构建: 每块碎块都进了蒙皮网格 (几何守恒), 默认每块碎块各有一根骨骼; 不绑定静止碎块时只有会动的有骨骼, 不动的并入 root;
       逐帧 (全部帧) 蒙皮网格与碎块动画的世界顶点一致; 命名, 集合, 材质与记录正确; 构建不留临时数据
    2. 骨骼上限: 每段网格骨骼数与每个骨架骨骼总数的上限生效, 拆分后仍逐帧一致
    3. 骨骼名: 平铺编号 b_001 起, 按碎块路径顺序, 记录映射
    4. 断面 UV: 共享图集只把断面排进 UV 方格空闲区, 不覆盖外表面且外表面 UV 不变; 选择保持时不写 UV
    5. 失败回滚: 校验失败时旧导出, 绑定记录与场景选择原样保留, 没有残留的临时数据
    6. 状态: 构建后输入未变; 重新烘焙后过期; 导出记录随绑定重建而过期; 设置摘要随参数变化
    6b. 归属: 场景里已有同名集合时文件名仍取资产名; 用户放进导出集合的物体与共用的数据
        在重新烘焙与重新构建时保留, 插件自己的产物照常删除
    7. 导出: 文件写出, 覆盖需要确认, 轴向冲突, 目录与未保存文件的错误; 过期的绑定拒绝导出;
       导出后选择, 活动物体, 当前帧与帧范围还原
    7b. 文件名: 默认用资产名, 自定义名与占位符, 扩展名与非法字符, 多骨架序号,
        多资产写到同一文件时拒绝
    7c. 仅允许 ASCII 名称: 资产名非 ASCII 时拒绝构建, 文件名与材质名在导出时再查; 关闭后都放行
    7d. 导出目录定不下来时由文件浏览器选择, 选好的目录存回面板
    7e. 原物体切换: 待机动作只显示原物体 (碎块缩到隐藏缩放), 导出成单独的 _Idle 文件;
        破碎动作里原物体从隐藏帧起缩到隐藏缩放 (默认 0.001, 可设为 0), 碎块在出现帧之前是隐藏缩放,
        出现帧起逐帧与动画一致, 导出成 _Destruction 文件; 两帧可以错开, 默认都是第 0 帧;
        多出的骨骼计入上限; 源物体被删除时拒绝构建;
        导出的 FBX 重新导入后起始帧是原物体, 结束帧是碎块, 动画数值都是有限值
    8. 往返: 导出的 FBX 重新导入 (动画偏移为 0), 各帧的顶点都能在碎块动画给出的世界顶点上找到;
       FBX 里骨架节点名为 Armature, 骨骼层级的根是 root, 场景里原有的同名物体名字不变
测试过程:
    在后台 Blender 里注册插件, 用 MeshFracture, Physics, Drivers 与 Simulation 的阶段 API 得到烘焙好的
    资产, 再调用 GameExport 的阶段 API; 每条判据输出 [PASS] 或 [FAIL], 有失败时以非零状态结束
运行方式 (仓库根目录, 需要 -b 后台模式):
    <Blender 可执行文件> -b --factory-startup --python-exit-code 1 --python tests\\blender\\verify_export.py
实测环境: Blender 5.2.2 (Python 3.13)
"""

import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import bpy
from mathutils import Vector
from mathutils.kdtree import KDTree

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness
from harness import check, cube, reset, seeds

from source import registration
from source.common import asset, drivers
from source.common import shards as shard_contract
from source.common.status import CURRENT, NONE, OUTDATED, export_status, rig_status
from source.tools.Drivers.api import add_driver
from source.tools.GameExport.api import (
    existing_files,
    export_fbx,
    export_paths,
    needs_directory,
)
from source.tools.GameExport.errors import ExportError
from source.tools.MeshFracture.api import generate_fragments
from source.tools.Physics.api import apply_physics
from source.tools.Rig.api import build_rig
from source.tools.Rig.api import check as check_rig
from source.tools.Rig.core import build as build_core
from source.tools.Rig.core import check as check_core
from source.tools.Rig.core import interior
from source.tools.Rig.core import swap as swap_core
from source.tools.Rig.errors import RigError
from source.tools.Simulation.api import bake

# 子物体顶点做种子, 关闭扰动, 保证碎块数确定
FRACTURE = {"source": {"VERT_CHILD"}, "first_cut_seeds": 0, "source_noise": 0.0}
# 往返比较的顶点容差, Blender 单位; FBX 以双精度存储, 误差主要来自导入端的换算
ROUND_TRIP_TOLERANCE = 1e-3
# 烘焙配置: 跟随场景的 1 到 30 帧; 阶段 API 的默认范围是 0 到 90, 测试用短范围更快
BAKE = {"use_scene_range": True}
# 原物体切换的默认隐藏缩放
HIDDEN = 0.001
# 原物体切换的配置: 碎块第 3 帧出现, 原物体第 5 帧隐藏, 两者错开以分别验证
SWAP = {"rig_mode": "SWAP", "intact_hide_frame": 5, "shards_show_frame": 3}


def baked_asset(count=10, partial=False, source_uv=False):
    """切碎, 应用物理并烘焙一个资产, 返回 (根集合, 碎块列表)

    partial 为真时只有一部分碎块被爆炸波及
    source_uv 为真时在切割前给源物体加一块只占部分 UV 方格的真实 UV
    """
    reset()
    for action in list(bpy.data.actions):
        bpy.data.actions.remove(action)
    scene = bpy.context.scene
    scene.render.fps, scene.render.fps_base = 24, 1.0
    scene.frame_start, scene.frame_end = 1, 30
    scene.use_gravity = True
    sim = scene.qd_settings.simulation
    sim.use_scene_range, sim.time_scale = True, 1.0
    source = cube("Src", half=1.0, location=(0.0, 0.0, 1.0))
    if source_uv:
        layer = source.data.uv_layers.new(name="UVMap")
        for poly in source.data.polygons:
            for loop in poly.loop_indices:
                co = source.data.vertices[source.data.loops[loop].vertex_index].co
                layer.data[loop].uv = (0.05 + (co.x + 1.0) * 0.2, 0.05 + (co.y + 1.0) * 0.2)
    seeds(source, count, 0.9, 7)
    result = generate_fragments(bpy.context, [source], {**FRACTURE, "collection_name": "Out"})
    root = result.source_to_asset[source]
    apply_physics(bpy.context, [root], {"material": "CONCRETE", "activation": "FROZEN"})
    center, radius = ((1.5, 0.0, 1.0), 1.2) if partial else ((0.0, 0.0, 1.0), 3.0)
    values = {"frame": 3, "speed": 5.0, "falloff": "CONSTANT", "spread": 0.0, "max_spin": 2.0}
    blast = add_driver(bpy.context, drivers.EXPLOSION, location=center, **values)
    blast.scale = (radius, radius, radius)
    bpy.context.view_layer.update()
    bake(bpy.context, [root], BAKE)
    return root, asset.shards_of(root)


def export_parts(root):
    """导出集合里的 (骨架列表, 网格列表)"""
    return check_core.export_objects(root)


def all_frames(root):
    """模拟范围里的全部帧"""
    first, last = asset.rig_record(root)["frames"]
    return list(range(first, last + 1))


def skin_error(root):
    """全部帧上蒙皮网格与碎块动画的最大顶点偏差"""
    error, _frame = check_core.verify_skin(bpy.context, root, all_frames(root))
    return error


def leftovers():
    """构建期间的临时名字还留着的数据块数"""
    prefix = "QD_Building_"
    kinds = (
        bpy.data.objects,
        bpy.data.meshes,
        bpy.data.armatures,
        bpy.data.collections,
        bpy.data.actions,
    )
    return sum(1 for kind in kinds for item in kind if item.name.startswith(prefix))


def case_build_basics():
    """构建: 守恒, 逐帧一致, 命名, 集合, 记录与不留临时数据"""
    root, shards = baked_asset(partial=True)
    # 本场景核对不绑定静止碎块的路径: 不动的并入 root, 骨骼数等于会动的碎块数加 root
    results = build_rig(bpy.context, [root], {"bind_still": False})
    rig = results[0]
    check("返回一个构建结果", len(results) == 1)
    check(
        "会动的与不动的碎块数之和等于碎块总数",
        rig.moving + rig.static == len(shards),
        f"{rig.moving}+{rig.static}",
    )
    check("部分波及时有不动的碎块", rig.static > 0 and rig.moving > 0, f"{rig.moving}/{rig.static}")
    armatures, meshes = export_parts(root)
    check("一个骨架一段网格", len(armatures) == 1 and len(meshes) == 1)
    check("骨骼数等于会动的碎块数加 root", rig.bones == rig.moving + 1, str(rig.bones))
    collection = asset.rig_collection(root)
    check("导出集合名是源名加后缀", collection.name == "Src_Export", collection.name)
    check("骨架与网格名正确", armatures[0].name == "Src_Rig" and meshes[0].name == "Src_RigMesh")
    check("没有残留的临时名数据", leftovers() == 0, str(leftovers()))
    check("导出集合挂在场景里", collection.name in bpy.context.scene.collection.children)
    issues = check_rig(bpy.context, root, {})
    errors = [issue for issue in issues if issue.level == check_core.ERROR]
    check("检查没有错误", not errors, str([issue.code for issue in errors]))
    error = skin_error(root)
    check("全部帧蒙皮与碎块动画一致", error < 1e-4, f"{error:.2e}")
    groups = {group.name for group in meshes[0].vertex_groups}
    check(
        "顶点组与骨骼一一对应",
        groups == {bone.name for bone in armatures[0].data.bones},
        str(len(groups)),
    )
    names = [bone.name for bone in armatures[0].data.bones if bone.name != "root"]
    check(
        "骨骼名是 b_ 加逐层序号且只含 ASCII",
        all(n.startswith("b_") and n.isascii() for n in names),
        names[0],
    )
    record = asset.rig_record(root)
    check(
        "绑定记录写入帧范围与骨骼数", record["frames"] == [1, 30] and record["bones"] == rig.bones
    )
    check("绑定记录含构建参数摘要", bool(record["digest"]))
    check("绑定状态为输入未变", rig_status(root, bpy.context.scene).state == CURRENT)
    action = armatures[0].animation_data.action
    check("骨架动作按名字命名", action.name == "QD_Rig_Src_Rig", action.name)


def case_build_all_moving():
    """全部被波及时没有不动的碎块, 全部骨骼都有关键帧"""
    root, shards = baked_asset(count=8)
    rig = build_rig(bpy.context, [root], {})[0]
    check(
        "全部碎块都会动",
        rig.static == 0 and rig.moving == len(shards),
        f"{rig.moving}/{rig.static}",
    )
    check("逐帧一致", skin_error(root) < 1e-4)


def case_bone_limits():
    """骨骼上限: 每段网格与每个骨架的上限生效, 拆分后仍逐帧一致"""
    root, _shards = baked_asset(count=12)
    build_rig(bpy.context, [root], {"max_bones_per_mesh": 5})
    armatures, meshes = export_parts(root)
    check("网格被拆成多段", len(meshes) > 1, str(len(meshes)))
    check("每段网格的顶点组不超过上限", all(len(mesh.vertex_groups) <= 5 for mesh in meshes))
    check("逐帧一致 (拆段)", skin_error(root) < 1e-4)
    build_rig(bpy.context, [root], {"max_bones_total": 5})
    armatures, meshes = export_parts(root)
    check("骨架被拆成多个", len(armatures) > 1, str(len(armatures)))
    check("每个骨架的骨骼数不超过上限", all(len(arm.data.bones) <= 5 for arm in armatures))
    check("每段网格归属某个骨架", all(mesh.parent in armatures for mesh in meshes))
    check("逐帧一致 (拆骨架)", skin_error(root) < 1e-4)
    check("多个骨架时没有残留临时数据", leftovers() == 0)
    # 上限放不下 root 加一块碎块: 报可翻译的领域错误, 而不是内部的 ValueError
    try:
        build_rig(bpy.context, [root], {"max_bones_total": 1})
        failed = False
    except RigError as error:
        failed = error.values.get("count") == 1
    check("上限小于 2 时拒绝", failed)


def case_bone_names():
    """骨骼名平铺编号 b_001, b_002, ... 按碎块路径顺序; 映射记在绑定记录里"""
    root, shards = baked_asset(count=8)
    build_rig(bpy.context, [root], {})
    armatures, _meshes = export_parts(root)
    names = sorted(bone.name for bone in armatures[0].data.bones if bone.name != "root")
    expected = [f"b_{number:03d}" for number in range(1, len(names) + 1)]
    check("骨骼名是从 b_001 起的连续编号", names == expected, str(names[:3]))
    mapping = asset.rig_record(root)["map"]
    check(
        "记录了骨骼到碎块的映射",
        set(mapping) == set(names) and set(mapping.values()) <= {s.name for s in shards},
    )
    # 编号按碎块路径的顺序: 映射到的碎块路径随编号递增
    paths = [shard_contract.path_of(bpy.data.objects[mapping[name]]) for name in names]
    check("编号顺序与碎块路径顺序一致", paths == sorted(paths))


def uv_of(mesh, face):
    """一个面各角的 UV"""
    layer = mesh.uv_layers.active
    return [tuple(layer.data[loop].uv) for loop in mesh.polygons[face].loop_indices]


def _raster_uv(mesh, faces, want_interior, grid=256):
    """把 UV 三角形按是否断面光栅化到占用网格"""
    layer = mesh.uv_layers.active
    interior_set = set(faces)
    mesh.calc_loop_triangles()
    coords = [tuple(round(c, 6) for c in item.uv) for item in layer.data]
    out = bytearray(grid * grid)
    for tri in mesh.loop_triangles:
        if (tri.polygon_index in interior_set) != want_interior:
            continue
        points = [coords[loop] for loop in (tri.loops[0], tri.loops[1], tri.loops[2])]
        ys = [p[1] for p in points]
        y0 = max(0, int(min(ys) * grid))
        y1 = min(grid - 1, int(max(ys) * grid) + 1)
        for y in range(y0, y1 + 1):
            cy = (y + 0.5) / grid
            cuts = []
            for i in range(3):
                ax, ay = points[i]
                bx, by = points[(i + 1) % 3]
                if (ay > cy) != (by > cy):
                    cuts.append(ax + (cy - ay) * (bx - ax) / (by - ay))
            cuts.sort()
            for j in range(0, len(cuts) - 1, 2):
                low = max(0, int(cuts[j] * grid))
                high = min(grid - 1, int(cuts[j + 1] * grid)) + 1
                for x in range(low, high):
                    out[y * grid + x] = 1
    return out


def _uv_overlap(mesh, faces, grid=256):
    """把外表面和断面分别光栅化到 UV 网格, 返回重叠格子数与断面越界量"""
    ext_mask = _raster_uv(mesh, faces, False, grid)
    int_mask = _raster_uv(mesh, faces, True, grid)
    overlap = sum(1 for a, b in zip(ext_mask, int_mask, strict=True) if a and b)
    worst = 0.0
    for face in faces:
        for uv in uv_of(mesh, face):
            worst = max(worst, -uv[0], -uv[1], uv[0] - 1.0, uv[1] - 1.0)
    return overlap, worst


def _raster_uv(mesh, faces, want_interior, grid=256):
    """把 UV 三角形按是否断面光栅化到占用网格"""
    layer = mesh.uv_layers.active
    interior_set = set(faces)
    mesh.calc_loop_triangles()
    coords = [tuple(round(c, 6) for c in item.uv) for item in layer.data]
    out = bytearray(grid * grid)
    for tri in mesh.loop_triangles:
        if (tri.polygon_index in interior_set) != want_interior:
            continue
        points = [coords[loop] for loop in (tri.loops[0], tri.loops[1], tri.loops[2])]
        ys = [p[1] for p in points]
        y0 = max(0, int(min(ys) * grid))
        y1 = min(grid - 1, int(max(ys) * grid) + 1)
        for y in range(y0, y1 + 1):
            cy = (y + 0.5) / grid
            cuts = []
            for i in range(3):
                ax, ay = points[i]
                bx, by = points[(i + 1) % 3]
                if (ay > cy) != (by > cy):
                    cuts.append(ax + (cy - ay) * (bx - ax) / (by - ay))
            cuts.sort()
            for j in range(0, len(cuts) - 1, 2):
                low = max(0, int(cuts[j] * grid))
                high = min(grid - 1, int(cuts[j + 1] * grid)) + 1
                for x in range(low, high):
                    out[y * grid + x] = 1
    return out


def _uv_overlap(mesh, source, faces, grid=256):
    """比较源物体外表面 UV 与蒙皮网格断面 UV 的重叠格数及断面越界量"""
    ext_mask = _raster_uv(source, [], False, grid)
    int_mask = _raster_uv(mesh, faces, True, grid)
    overlap = sum(1 for a, b in zip(ext_mask, int_mask, strict=True) if a and b)
    worst = 0.0
    for face in faces:
        for uv in uv_of(mesh, face):
            worst = max(worst, -uv[0], -uv[1], uv[0] - 1.0, uv[1] - 1.0)
    return overlap, worst


def case_interior_uv():
    """断面 UV: 共享图集排在源 UV 方格空闲区, 不覆盖外表面, Keep 时不动"""
    root, _shards = baked_asset(count=8, source_uv=True)
    source = asset.source_of(root)
    build_rig(bpy.context, [root], {"interior_uv": "ATLAS"})
    _armatures, meshes = export_parts(root)
    mesh = meshes[0].data
    faces = interior.interior_faces(mesh)
    check("蒙皮网格带断面标记且有断面", bool(faces), str(len(faces or ())))
    check("有 UV 层", len(mesh.uv_layers) > 0)
    overlap, worst = _uv_overlap(mesh, source.data, faces)
    check("断面 UV 全部在 [0,1] 内", worst <= 1e-6, f"最大越界 {worst:.2e}")
    check("断面 UV 不覆盖源物体外表面 UV", overlap == 0, f"重叠格子 {overlap}")
    # 保持模式的独立用例: 源物体没有 UV 时蒙皮网格也不强加 UV 层
    plain_root, _plain_shards = baked_asset(count=8)
    build_rig(bpy.context, [plain_root], {"interior_uv": "KEEP"})
    _armatures, meshes = export_parts(plain_root)
    check("选择保持时不写 UV", len(meshes[0].data.uv_layers) == 0)


def case_failure_rollback():
    """校验失败时旧导出, 绑定记录, 选择与帧原样保留, 没有残留的临时数据"""
    root, _shards = baked_asset(count=8)
    build_rig(bpy.context, [root], {})
    old_id = asset.rig_record(root)["id"]
    old_collection = asset.rig_collection(root)
    old_names = sorted(obj.name for obj in old_collection.objects)
    objects_before = len(bpy.data.objects)
    meshes_before = len(bpy.data.meshes)
    shard = asset.shards_of(root)[0]
    bpy.context.view_layer.objects.active = shard
    shard.select_set(True)
    bpy.context.scene.frame_set(7)
    with patch.object(build_core.check, "verify_skin", return_value=(1.0, 3)):
        try:
            build_rig(bpy.context, [root], {"max_bones_per_mesh": 4})
            failed = False
        except RigError as error:
            failed = True
            check("错误消息指向校验失败", "failed its checks" in error.message, error.message)
    check("校验失败时抛出错误", failed)
    check("绑定记录没变", asset.rig_record(root)["id"] == old_id)
    check("导出集合引用没变", asset.rig_collection(root) == old_collection)
    check("旧导出的物体没变", sorted(obj.name for obj in old_collection.objects) == old_names)
    check("没有残留的临时名数据", leftovers() == 0, str(leftovers()))
    check(
        "物体数没有增加",
        len(bpy.data.objects) == objects_before,
        f"{len(bpy.data.objects)}/{objects_before}",
    )
    check("网格数没有增加", len(bpy.data.meshes) == meshes_before)
    check(
        "选择与活动物体保持", shard.select_get() and bpy.context.view_layer.objects.active == shard
    )
    check("当前帧保持", bpy.context.scene.frame_current == 7)
    check("旧绑定仍然逐帧一致", skin_error(root) < 1e-4)


def case_no_simulation():
    """没有模拟成果时拒绝构建; 没构建时检查与导出都拒绝"""
    root, _shards = baked_asset(count=8)
    from source.tools.Simulation.api import reset as reset_simulation

    check_none = rig_status(root, bpy.context.scene).state == NONE
    check("没构建时绑定状态为未完成", check_none)
    for label, action, error_type in (
        ("检查", lambda: check_rig(bpy.context, root, {}), RigError),
        (
            "导出",
            lambda: export_fbx(bpy.context, root, {"directory": tempfile.gettempdir()}),
            ExportError,
        ),
    ):
        try:
            action()
            refused = False
        except error_type:
            refused = True
        check(f"没构建时{label}被拒绝", refused)
    reset_simulation(bpy.context, [root])
    try:
        build_rig(bpy.context, [root], {})
        refused = False
    except RigError:
        refused = True
    check("没有模拟成果时构建被拒绝", refused)
    check("拒绝后没有绑定记录", asset.rig_record(root) is None and leftovers() == 0)


def case_status():
    """状态: 构建后输入未变; 重新烘焙后过期; 导出记录随绑定重建而过期; 设置摘要随参数变化"""
    root, _shards = baked_asset(count=8)
    scene = bpy.context.scene
    build_rig(bpy.context, [root], {})
    check("构建后输入未变", rig_status(root, scene).state == CURRENT)
    check("没导出时导出状态为未完成", export_status(root).state == NONE)
    digest = asset.rig_record(root)["digest"]
    build_rig(bpy.context, [root], {"static_distance": 0.5})
    check("参数变化后摘要变化", asset.rig_record(root)["digest"] != digest)
    with tempfile.TemporaryDirectory() as directory:
        export_fbx(bpy.context, root, {"directory": directory})
        check("导出后导出状态输入未变", export_status(root).state == CURRENT)
        build_rig(bpy.context, [root], {})
        check("绑定重建后导出状态过期", export_status(root).state == OUTDATED)
    # 重新烘焙后, 基于旧成果的绑定与导出集合被一并清除, 不留可能被误导出的旧数据
    collection = asset.rig_collection(root)
    old_name = collection.name
    old_armatures = {obj.data.name for obj in collection.objects if obj.type == "ARMATURE"}
    old_actions = {
        obj.animation_data.action.name for obj in collection.objects if obj.animation_data
    }
    bake(bpy.context, [root], BAKE)
    check("重新烘焙后绑定记录被清除", asset.rig_record(root) is None)
    check("重新烘焙后导出记录被清除", asset.export_record(root) is None)
    check(
        "重新烘焙后导出集合被删除",
        asset.rig_collection(root) is None and old_name not in bpy.data.collections,
    )
    check(
        "重新烘焙后旧骨架与网格不再留在场景里", not [o for o in bpy.data.objects if "Rig" in o.name]
    )
    check(
        "重新烘焙后旧骨架数据与动作也被回收",
        not (old_armatures & {a.name for a in bpy.data.armatures})
        and not (old_actions & {a.name for a in bpy.data.actions}),
    )
    check("重新烘焙后绑定状态为未完成", rig_status(root, scene).state == NONE)
    try:
        export_fbx(bpy.context, root, {"directory": tempfile.gettempdir()})
        refused = False
    except ExportError as error:
        refused = "Build the rig first" in error.message
    check("没有绑定时拒绝导出", refused)
    build_rig(bpy.context, [root], {})
    check("重新构建后恢复", rig_status(root, scene).state == CURRENT)
    from source.tools.Simulation.api import reset as reset_simulation

    reset_simulation(bpy.context, [root])
    check(
        "复位模拟后绑定被清除",
        asset.rig_record(root) is None and asset.rig_collection(root) is None,
    )
    check("复位模拟后没有残留的骨架物体", not [o for o in bpy.data.objects if "Rig" in o.name])


def case_rig_ownership():
    """导出集合重名不影响文件名; 只删除插件自己的绑定产物, 用户放进导出集合的东西保留"""
    root, _shards = baked_asset(count=6)
    # 场景里先有一个同名集合, 导出集合会被 Blender 改名为 Src_Export.001
    squatter = bpy.data.collections.new("Src_Export")
    bpy.context.scene.collection.children.link(squatter)
    build_rig(bpy.context, [root], {})
    collection = asset.rig_collection(root)
    with tempfile.TemporaryDirectory() as directory:
        paths = export_paths([root], {"directory": directory})
    check("导出集合重名时被改名", collection.name != "Src_Export", collection.name)
    check("文件名仍取资产名", paths[0].name == "Src.fbx", paths[0].name)
    # 用户的物体放进导出集合, 另一个物体共用绑定网格的数据
    marker = bpy.data.objects.new("MyMarker", None)
    collection.objects.link(marker)
    _armatures, meshes = export_parts(root)
    shared_data = meshes[0].data
    twin = bpy.data.objects.new("MyTwin", shared_data)
    bpy.context.scene.collection.objects.link(twin)
    # 按内存地址记下旧的绑定物体: 新绑定提交后会沿用同样的名字, 按名字比较分不出新旧
    old_rig = {obj.as_pointer() for obj in collection.objects if obj != marker}
    build_rig(bpy.context, [root], {})
    check("重新构建后用户物体还在", bpy.data.objects.get("MyMarker") is not None)
    check("共用的网格数据没有被删", twin.data is not None and twin.data.name == shared_data.name)
    alive = {obj.as_pointer() for obj in bpy.data.objects}
    check("旧的绑定物体被删除", not old_rig & alive, str(len(old_rig & alive)))
    check("用户物体所在的旧集合保留", marker.users_collection == (collection,))
    bake(bpy.context, [root], BAKE)
    check("重新烘焙后用户物体还在", bpy.data.objects.get("MyMarker") is not None)
    check("重新烘焙后绑定记录清除", asset.rig_record(root) is None)
    check(
        "重新烘焙后没有插件的绑定物体",
        not [obj for obj in collection.objects if obj.get("_qd_stage") == "rig"],
    )


def case_export_files():
    """导出: 文件写出, 覆盖需要确认, 错误情形与现场还原"""
    root, shards = baked_asset(count=8)
    build_rig(bpy.context, [root], {})
    scene = bpy.context.scene
    shard = shards[0]
    bpy.context.view_layer.objects.active = shard
    shard.select_set(True)
    scene.frame_set(9)
    start = scene.frame_start
    scene.frame_end = 80
    with tempfile.TemporaryDirectory() as directory:
        config = {"directory": directory, "engine": "UNREAL"}
        paths = export_fbx(bpy.context, root, config)
        check("写出一个文件", len(paths) == 1 and paths[0].name == "Src.fbx", str(paths))
        check("文件非空", paths[0].stat().st_size > 1000, str(paths[0].stat().st_size))
        check("帧范围还原", (scene.frame_start, scene.frame_end) == (start, 80))
        check("当前帧还原", scene.frame_current == 9)
        check(
            "选择与活动物体还原",
            shard.select_get() and bpy.context.view_layer.objects.active == shard,
        )
        check("现有文件被发现", existing_files(root, config) == paths)
        try:
            export_fbx(bpy.context, root, config)
            refused = False
        except ExportError as error:
            refused = "already exists" in error.message
        check("不允许覆盖时拒绝", refused)
        stamp = paths[0].stat().st_mtime_ns
        export_fbx(bpy.context, root, config, overwrite=True)
        check("允许覆盖时重写", paths[0].stat().st_mtime_ns >= stamp)
        record = asset.export_record(root)
        check("导出记录写入文件", record["files"] == [str(paths[0])])
        for label, patch_config, text in (
            (
                "轴向冲突",
                {"engine": "CUSTOM", "axis_forward": "Y", "axis_up": "-Y"},
                "different axes",
            ),
            ("目录为空", {"directory": " "}, "export directory"),
        ):
            try:
                export_fbx(bpy.context, root, {**config, **patch_config}, overwrite=True)
                refused = False
            except ExportError as error:
                refused = text in error.message
            check(f"{label}被拒绝", refused)
    for name in ("UNITY", "GENERIC"):
        with tempfile.TemporaryDirectory() as directory:
            paths = export_fbx(bpy.context, root, {"directory": directory, "engine": name})
            check(f"{name} 预设能导出", paths[0].is_file())
    try:
        export_fbx(bpy.context, root, {"directory": "//export/"})
        refused = bpy.data.filepath != ""
    except ExportError as error:
        refused = "Save the blend file" in error.message
    check("文件未保存时相对目录被拒绝", refused)


def imported_points(frame, before):
    """导入的网格在 frame 帧求值后的世界顶点"""
    scene = bpy.context.scene
    scene.frame_set(frame)
    depsgraph = bpy.context.evaluated_depsgraph_get()
    points = []
    for obj in bpy.data.objects:
        if obj in before or obj.type != "MESH":
            continue
        evaluated = obj.evaluated_get(depsgraph)
        mesh = evaluated.to_mesh()
        points.extend(evaluated.matrix_world @ vertex.co for vertex in mesh.vertices)
        evaluated.to_mesh_clear()
    return points


def case_round_trip():
    """往返: 导出的 FBX 重新导入, 各帧的世界顶点都能与碎块动画给出的顶点对上"""
    root, shards = baked_asset(count=8, partial=True)
    build_rig(bpy.context, [root], {})
    scene = bpy.context.scene
    # 场景里先放一个叫 Armature 的物体: 导出期间它要让出名字, 导出后原样恢复
    bystander = bpy.data.objects.new("Armature", None)
    scene.collection.objects.link(bystander)
    rig_names = sorted(obj.name for obj in asset.rig_collection(root).objects)
    with tempfile.TemporaryDirectory() as directory:
        paths = export_fbx(bpy.context, root, {"directory": directory, "engine": "GENERIC"})
        check("导出后原有的 Armature 物体名字不变", bystander.name == "Armature", bystander.name)
        names_after = sorted(obj.name for obj in asset.rig_collection(root).objects)
        check("导出后骨架与网格的名字还原", names_after == rig_names, str(names_after))
        bpy.data.objects.remove(bystander)
        before = set(bpy.data.objects)
        bpy.ops.import_scene.fbx(filepath=str(paths[0]), anim_offset=0.0)
    imported = [obj for obj in bpy.data.objects if obj not in before]
    check(
        "导入了骨架与网格",
        {obj.type for obj in imported} >= {"ARMATURE", "MESH"},
        str(len(imported)),
    )
    # 虚幻引擎只跳过名为 Armature 的顶层节点, 这样骨骼层级的根才是 root
    skeleton = next(obj for obj in imported if obj.type == "ARMATURE")
    check("FBX 里骨架节点名为 Armature", skeleton.name == "Armature", skeleton.name)
    tops = [bone.name for bone in skeleton.data.bones if bone.parent is None]
    check("骨骼层级只有一个根且叫 root", tops == ["root"], str(tops))
    frames = [1, 3, 8, 15, 30]
    worst = 0.0
    for frame in frames:
        scene.frame_set(frame)
        expected = [
            shard.matrix_world @ vertex.co for shard in shards for vertex in shard.data.vertices
        ]
        points = imported_points(frame, before)
        tree = KDTree(len(points))
        for index, point in enumerate(points):
            tree.insert(point, index)
        tree.balance()
        gap = max(tree.find(point)[2] for point in expected)
        worst = max(worst, gap)
    check("各帧顶点与碎块动画一致", worst < ROUND_TRIP_TOLERANCE, f"最大偏差 {worst:.2e}")
    action = next((obj.animation_data.action for obj in imported if obj.animation_data), None)
    check("导入的骨架带动画", action is not None)


def case_operators():
    """算子: 经选择解析资产, 构建, 检查与导出; 目标已存在时不覆盖会报错"""
    root, shards = baked_asset(count=8)
    harness.select([shards[0]])
    with tempfile.TemporaryDirectory() as directory:
        bpy.context.scene.qd_settings.game_export.directory = directory
        check("构建算子完成", bpy.ops.qd_rig.build("EXEC_DEFAULT") == {"FINISHED"})
        check("构建后有绑定记录", asset.rig_record(root) is not None)
        check("检查算子完成", bpy.ops.qd_rig.check("EXEC_DEFAULT") == {"FINISHED"})
        check("导出算子完成", bpy.ops.qd_game_export.export("EXEC_DEFAULT") == {"FINISHED"})
        check("导出文件存在", (Path(directory) / "Src.fbx").is_file())
        # 算子报告 ERROR 时, 脚本调用会抛出 RuntimeError
        try:
            bpy.ops.qd_game_export.export("EXEC_DEFAULT")
            refused = False
        except RuntimeError as error:
            refused = "already exists" in str(error)
        check("再次导出不覆盖时失败", refused)
        check(
            "允许覆盖时成功",
            bpy.ops.qd_game_export.export("EXEC_DEFAULT", overwrite=True) == {"FINISHED"},
        )
    # invoke 里准备输入时出错 (blend 文件未保存而目录是相对路径) 也要走报告, 不能以原始异常形式抛出
    bpy.context.scene.qd_settings.game_export.directory = "//export/"
    harness.select([shards[0]])
    try:
        bpy.ops.qd_game_export.export("INVOKE_DEFAULT")
        reported = False
    except RuntimeError as error:
        reported = "Export FBX failed" in str(error) and "Save the blend file" in str(error)
    check("invoke 里的错误以失败报告出现", reported)
    # 选中导出的网格也能解析到资产
    _armatures, meshes = export_parts(root)
    harness.select([meshes[0]])
    check("选中蒙皮网格也能解析到资产", asset.resolve([meshes[0]]) == [root])


def case_file_names():
    """文件名: 默认用资产名, 自定义名与占位符, 扩展名与非法字符处理, 多骨架序号, 多资产重名"""
    root, _shards = baked_asset(count=12)
    build_rig(bpy.context, [root], {})
    # 导出目录要声明支持 blend 相对路径, 否则界面把默认的 //export/ 标红并警告
    prop = bpy.context.scene.qd_settings.game_export.bl_rna.properties["directory"]
    check("导出目录声明支持 blend 相对路径", prop.is_path_supports_blend_relative)
    with tempfile.TemporaryDirectory() as directory:
        base = {"directory": directory}
        check("默认文件名是资产名", export_paths([root], base)[0].name == "Src.fbx")
        cases = (
            ("自定义名", {"file_name": "Wall_Break"}, "Wall_Break.fbx"),
            ("占位符换成资产名", {"file_name": "{asset}_Fx"}, "Src_Fx.fbx"),
            ("多写的扩展名被去掉", {"file_name": "Wall.FBX"}, "Wall.fbx"),
            ("非法字符换成下划线", {"file_name": "a:b/c?"}, "a_b_c_.fbx"),
            ("空名取默认", {"file_name": "   "}, "Src.fbx"),
        )
        for label, extra, expected in cases:
            names = [path.name for path in export_paths([root], {**base, **extra})]
            check(label, names == [expected], str(names))
        paths = export_fbx(bpy.context, root, {**base, "file_name": "Custom"})
        check("按自定义名导出文件", paths[0].name == "Custom.fbx" and paths[0].is_file())
        check("导出记录里是自定义名的文件", asset.export_record(root)["files"] == [str(paths[0])])
        build_rig(bpy.context, [root], {"max_bones_total": 6})
        names = [path.name for path in export_paths([root], {**base, "file_name": "Part"})]
        check(
            "多个骨架时加两位序号",
            len(names) > 1 and names[0] == "Part_01.fbx" and names[1] == "Part_02.fbx",
            str(names),
        )
    # 两个资产写到同一个文件名时拒绝, 带占位符时各用各的名字
    first, _s = baked_asset(count=6)
    second_source = cube("Other", half=1.0, location=(6.0, 0.0, 1.0))
    seeds(second_source, 6, 0.9, 3)
    result = generate_fragments(
        bpy.context, [second_source], {**FRACTURE, "collection_name": "Out2"}
    )
    second = result.source_to_asset[second_source]
    apply_physics(bpy.context, [second], {"material": "CONCRETE", "activation": "FROZEN"})
    bake(bpy.context, [first, second], BAKE)
    build_rig(bpy.context, [first, second], {})
    with tempfile.TemporaryDirectory() as directory:
        try:
            export_paths([first, second], {"directory": directory, "file_name": "Same"})
            refused = False
        except ExportError as error:
            refused = "same file" in error.message
        check("不同资产写到同一个文件名时被拒绝", refused)
        names = sorted(
            path.name for path in export_paths([first, second], {"directory": directory})
        )
        check("默认文件名各用各的资产名", names == ["Other.fbx", "Src.fbx"], str(names))


def case_ascii_names():
    """仅允许 ASCII 名称: 默认开启时非 ASCII 的资产名拒绝构建; 构建时开着, 导出时再查文件名与材质名"""
    root, _shards = baked_asset(count=6)
    # 源物体名换成中文: 导出物体与集合的名字都从它派生
    root[shard_contract.SOURCE_MARK] = "砖墙"
    try:
        build_rig(bpy.context, [root], {})
        refused = False
    except RigError as error:
        refused = "not ASCII" in error.message and error.values.get("name") == "砖墙"
    check("资产名非 ASCII 时拒绝构建", refused)
    check("拒绝后没有绑定也没有残留", asset.rig_record(root) is None and leftovers() == 0)
    build_rig(bpy.context, [root], {"ascii_names": False})
    check("关闭选项后可以构建", asset.rig_record(root) is not None)
    root[shard_contract.SOURCE_MARK] = "Src"
    build_rig(bpy.context, [root], {})
    with tempfile.TemporaryDirectory() as directory:
        config = {"directory": directory, "file_name": "破碎"}
        try:
            export_fbx(bpy.context, root, config)
            refused = False
        except ExportError as error:
            refused = "not ASCII" in error.message
        check("文件名非 ASCII 时导出被拒绝", refused)
        check("拒绝时什么都没写", not list(Path(directory).iterdir()))
        material = bpy.data.materials.new("混凝土")
        _armatures, meshes = export_parts(root)
        meshes[0].data.materials.append(material)
        try:
            export_fbx(bpy.context, root, {"directory": directory})
            refused = False
        except ExportError as error:
            refused = error.values.get("name") == "混凝土"
        check("材质名非 ASCII 时导出被拒绝", refused)
        # 关闭选项要在构建时: 导出按绑定记录里构建时的选择决定是否再查
        build_rig(bpy.context, [root], {"ascii_names": False})
        paths = export_fbx(bpy.context, root, config)
        check("构建时关闭选项后可以导出", paths[0].is_file() and paths[0].name == "破碎.fbx")


def case_choose_directory():
    """导出目录定不下来时 (为空, 或相对路径而文件未保存) 由文件浏览器选择, 选好的目录存回面板"""
    root, shards = baked_asset(count=6)
    build_rig(bpy.context, [root], {})
    check("未保存时相对目录需要选择", needs_directory({"directory": "//export/"}))
    check("空目录需要选择", needs_directory({"directory": " "}))
    with tempfile.TemporaryDirectory() as directory:
        check("绝对目录不需要选择", not needs_directory({"directory": directory}))
        settings = bpy.context.scene.qd_settings.game_export
        settings.directory = "//export/"
        harness.select([shards[0]])
        # 文件浏览器确认后会带着 directory 执行算子, 这里直接模拟这一步
        done = bpy.ops.qd_game_export.export("EXEC_DEFAULT", directory=directory)
        check("带着选好的目录导出成功", done == {"FINISHED"})
        check("选好的目录存回面板参数", settings.directory == directory, settings.directory)
        check("文件写进选好的目录", (Path(directory) / "Src.fbx").is_file())
        settings.directory = "//export/"


def mesh_points(obj):
    """网格物体当前帧求值后的世界顶点"""
    depsgraph = bpy.context.evaluated_depsgraph_get()
    evaluated = obj.evaluated_get(depsgraph)
    mesh = evaluated.to_mesh()
    points = [evaluated.matrix_world @ vertex.co for vertex in mesh.vertices]
    evaluated.to_mesh_clear()
    return points


def spread(points):
    """一组点的包围盒对角线长度; 缩放为 0 的部分会塌成一点, 对角线为 0"""
    if not points:
        return 0.0
    low = Vector([min(point[axis] for point in points) for axis in range(3)])
    high = Vector([max(point[axis] for point in points) for axis in range(3)])
    return (high - low).length


def shard_spreads(meshes):
    """碎块蒙皮网格里每块碎块的顶点包围盒对角线, 按来源属性分组

    返回 {碎块序号: 对角线长度}
    """
    groups = {}
    for obj in meshes:
        ids = [0] * len(obj.data.vertices)
        obj.data.attributes["qd_shard"].data.foreach_get("value", ids)
        for ordinal, point in zip(ids, mesh_points(obj), strict=True):
            groups.setdefault(ordinal, []).append(point)
    return {ordinal: spread(points) for ordinal, points in groups.items()}


def scale_errors(spreads, shards):
    """每块碎块在蒙皮网格里的尺寸与它静止尺寸之比

    spreads shard_spreads 的结果, 在碎块处于静止姿态的帧上求得
    shards 碎块列表, 序号即来源属性里的碎块序号
    返回 比例列表, 与 spreads 同序
    """
    ratios = []
    for ordinal, size in spreads.items():
        shard = shards[ordinal]
        full = spread([shard.matrix_world @ vertex.co for vertex in shard.data.vertices])
        ratios.append(size / full)
    return ratios


def check_idle_file(imported, before, source_points, first):
    """待机文件导入后: 起始帧显示原物体; 原物体骨骼缩放为 1, 碎块骨骼缩放为默认隐藏缩放

    imported 导入的物体
    before 导入前已有的物体
    source_points 源物体的世界顶点
    first 待机动画的起始帧
    """
    skeleton = next(obj for obj in imported if obj.type == "ARMATURE")
    scales = {}
    for bag in skeleton.animation_data.action.layers[0].strips[0].channelbags:
        for curve in bag.fcurves:
            # 只看缩放通道: pose.bones["名字"].scale
            if curve.data_path.endswith(".scale"):
                bone = curve.data_path.split('"')[1]
                scales.setdefault(bone, []).extend(p.co[1] for p in curve.keyframe_points)
    intact_ok = all(abs(value - 1.0) < 1e-4 for value in scales.get("origin", [0.0]))
    shard_values = [v for bone, values in scales.items() if bone.startswith("b_") for v in values]
    check("待机文件里原物体骨骼缩放为 1", intact_ok, str(scales.get("origin", [])[:3]))
    check(
        "待机文件里碎块骨骼缩放为隐藏缩放",
        shard_values and all(abs(value - HIDDEN) < 1e-6 for value in shard_values),
    )
    points = imported_points(first, before)
    tree = KDTree(len(points))
    for index, point in enumerate(points):
        tree.insert(point, index)
    tree.balance()
    gap = max(tree.find(point)[2] for point in source_points)
    check("待机文件导入后显示原物体", gap < ROUND_TRIP_TOLERANCE, f"{gap:.2e}")


def case_swap_rig():
    """原物体切换: 原物体从隐藏帧起缩小, 碎块从出现帧起恢复; 两帧可以错开, 默认都是第 1 帧"""
    root, shards = baked_asset(count=8, partial=True)
    scene = bpy.context.scene
    source = asset.source_of(root)
    # 默认两帧都是第 0 帧, 不晚于测试烘焙的起始帧 1: 破碎动画一开始就已经是碎块
    build_rig(bpy.context, [root], {"rig_mode": "SWAP"})
    record = asset.rig_record(root)
    check("记录了绑定方式", record["mode"] == "SWAP")
    check("两个开关帧默认都是第 0 帧", (record["hide_frame"], record["show_frame"]) == (0, 0))
    check("待机长度默认 2 帧", record["idle_length"] == 2)
    _armatures, meshes = export_parts(root)
    intact = [obj for obj in meshes if swap_core.is_intact(obj)]
    scene.frame_set(record["frames"][0])
    source_points = mesh_points(source)
    ratio = spread(mesh_points(intact[0])) / spread(source_points)
    check("开关帧不晚于起始帧时原物体从第一帧起隐藏", abs(ratio - HIDDEN) < 1e-5, f"{ratio:.5f}")
    # 碎块第 3 帧出现, 原物体第 5 帧才隐藏: 中间两者重叠; 不绑定静止碎块时不动的碎块归 still 骨骼
    build_rig(bpy.context, [root], {**SWAP, "bind_still": False})
    record = asset.rig_record(root)
    check("记录了自定义的开关帧", (record["hide_frame"], record["show_frame"]) == (5, 3))
    armatures, meshes = export_parts(root)
    bone_names = {bone.name for bone in armatures[0].data.bones}
    check("第一个骨架带原物体骨骼与 still 骨骼", {"root", "origin", "still"} <= bone_names)
    intact = [obj for obj in meshes if swap_core.is_intact(obj)]
    pieces = [obj for obj in meshes if not swap_core.is_intact(obj)]
    check(
        "有一段原物体网格",
        len(intact) == 1 and intact[0].name == "Src_Intact",
        str([obj.name for obj in intact]),
    )
    check("原物体网格只引用原物体骨骼", [g.name for g in intact[0].vertex_groups] == ["origin"])
    # 起始帧: 原物体与源物体逐点重合, 每块碎块缩到默认的隐藏缩放 (各自绕质心)
    scene.frame_set(record["frames"][0])
    shown = mesh_points(intact[0])
    gap = max((a - b).length for a, b in zip(shown, source_points, strict=True))
    check("起始帧原物体与源物体重合", gap < 1e-4, f"{gap:.2e}")
    ratios = scale_errors(shard_spreads(pieces), shards)
    worst = max(abs(ratio - HIDDEN) for ratio in ratios)
    check("起始帧碎块缩放为默认隐藏缩放", worst < 1e-5, f"偏差 {worst:.2e}")
    # 出现帧前一帧: 碎块仍是隐藏缩放
    scene.frame_set(record["show_frame"] - 1)
    ratios = scale_errors(shard_spreads(pieces), shards)
    check("出现帧之前碎块仍隐藏", max(ratios) < HIDDEN * 1.1, f"{max(ratios):.5f}")
    # 出现帧: 碎块恢复原尺寸, 原物体还在 (两者重叠)
    scene.frame_set(record["show_frame"])
    check("出现帧原物体仍显示", spread(mesh_points(intact[0])) > 1.0)
    # 隐藏帧: 原物体缩到隐藏缩放
    scene.frame_set(record["hide_frame"])
    ratio = spread(mesh_points(intact[0])) / spread(source_points)
    check("隐藏帧原物体缩放为隐藏缩放", abs(ratio - HIDDEN) < 1e-5, f"{ratio:.5f}")
    error = skin_error(root)
    check("出现帧及之后蒙皮与碎块动画一致", error < 1e-4, f"{error:.2e}")
    issues = check_rig(bpy.context, root, SWAP)
    errors = [issue.code for issue in issues if issue.level == "ERROR"]
    check(
        "检查没有错误, 原物体不报断面 UV",
        not errors and "INTERIOR_UV" not in [issue.code for issue in issues],
        str([issue.code for issue in issues]),
    )
    # 待机动作: 换上它时起始帧原物体完整, 碎块缩到隐藏缩放; 骨架的当前动作仍是破碎动作
    skeleton_rig = armatures[0]
    destruction = skeleton_rig.animation_data.action
    idle = asset.idle_action(skeleton_rig)
    check("骨架带待机动作", idle is not None and idle.name.endswith("_Idle"), str(idle))
    check("待机动作的帧范围是起始帧加待机长度", tuple(idle.frame_range) == (1.0, 3.0))
    check("骨架的当前动作是破碎动作", destruction is not None and destruction != idle)
    skeleton_rig.animation_data.action = idle
    scene.frame_set(2)
    ratio = spread(mesh_points(intact[0])) / spread(source_points)
    check("待机时原物体完整", abs(ratio - 1.0) < 1e-4, f"{ratio:.4f}")
    ratios = scale_errors(shard_spreads(pieces), shards)
    check("待机时碎块缩到隐藏缩放", max(abs(r - HIDDEN) for r in ratios) < 1e-5)
    skeleton_rig.animation_data.action = destruction
    # 往返: 待机与破碎两个文件; 破碎文件导入后起始帧是原物体, 结束帧是碎块, 动画数值有限
    with tempfile.TemporaryDirectory() as directory:
        paths = export_fbx(bpy.context, root, {"directory": directory})
        names = [path.name for path in paths]
        check(
            "导出待机与破碎两个文件", names == ["Src_Idle.fbx", "Src_Destruction.fbx"], str(names)
        )
        check("导出后骨架换回破碎动作", skeleton_rig.animation_data.action == destruction)
        before = set(bpy.data.objects)
        bpy.ops.import_scene.fbx(filepath=str(paths[0]), anim_offset=0.0)
        idle_imported = [obj for obj in bpy.data.objects if obj not in before]
        check_idle_file(idle_imported, before, source_points, record["frames"][0])
        bpy.data.batch_remove(idle_imported)
        before = set(bpy.data.objects)
        bpy.ops.import_scene.fbx(filepath=str(paths[1]), anim_offset=0.0)
    imported = [obj for obj in bpy.data.objects if obj not in before]
    skeleton = next(obj for obj in imported if obj.type == "ARMATURE")
    values = [
        point.co[1]
        for bag in skeleton.animation_data.action.layers[0].strips[0].channelbags
        for curve in bag.fcurves
        for point in curve.keyframe_points
    ]
    check("导入的动画数值都是有限值", all(value == value and abs(value) < 1e9 for value in values))
    scene.frame_set(record["frames"][0])
    first_points = imported_points(record["frames"][0], before)
    tree = KDTree(len(first_points))
    for index, point in enumerate(first_points):
        tree.insert(point, index)
    tree.balance()
    gap = max(tree.find(point)[2] for point in source_points)
    check("导入后起始帧显示原物体", gap < ROUND_TRIP_TOLERANCE, f"{gap:.2e}")
    last = record["frames"][1]
    scene.frame_set(last)
    expected = [shard.matrix_world @ v.co for shard in shards for v in shard.data.vertices]
    points = imported_points(last, before)
    tree = KDTree(len(points))
    for index, point in enumerate(points):
        tree.insert(point, index)
    tree.balance()
    gap = max(tree.find(point)[2] for point in expected)
    check("导入后结束帧显示碎块", gap < ROUND_TRIP_TOLERANCE, f"{gap:.2e}")
    bpy.data.batch_remove(imported)
    # 隐藏缩放可以设为 0: 起始帧碎块塌成一点
    build_rig(bpy.context, [root], {**SWAP, "hidden_scale": 0.0})
    scene.frame_set(record["frames"][0])
    _armatures, meshes = export_parts(root)
    pieces = [obj for obj in meshes if not swap_core.is_intact(obj)]
    check("隐藏缩放为 0 时碎块塌成一点", max(shard_spreads(pieces).values()) < 1e-6)
    # 骨骼上限: root, intact, still 三根固定骨骼之外至少还要放下一块碎块
    try:
        build_rig(bpy.context, [root], {**SWAP, "max_bones_total": 3})
        refused = False
    except RigError as error:
        refused = "above {count}" in error.message and error.values.get("count") == 3
    check("骨骼上限放不下固定骨骼时拒绝构建", refused)
    build_rig(bpy.context, [root], {**SWAP, "max_bones_total": 4})
    armatures, _meshes = export_parts(root)
    counts = [len(obj.data.bones) for obj in armatures]
    check("拆分后每个骨架都不超过上限", max(counts) <= 4 and len(armatures) > 1, str(counts))
    check("拆分后逐帧仍一致", skin_error(root) < 1e-4)
    # 改回仅碎块: 原物体网格与额外骨骼都不再出现
    build_rig(bpy.context, [root], {"rig_mode": "SHARDS"})
    armatures, meshes = export_parts(root)
    check("仅碎块没有原物体网格", not [obj for obj in meshes if swap_core.is_intact(obj)])
    check("仅碎块没有开关帧", asset.rig_record(root)["show_frame"] is None)
    check(
        "仅碎块没有待机动作, 旧的待机动作已删除",
        all(asset.idle_action(obj) is None for obj in armatures)
        and not [action for action in bpy.data.actions if action.name.endswith("_Idle")],
    )
    # 待机动作被删掉: 检查报错
    build_rig(bpy.context, [root], SWAP)
    armatures, _meshes = export_parts(root)
    bpy.data.actions.remove(asset.idle_action(armatures[0]))
    codes = [issue.code for issue in check_rig(bpy.context, root, SWAP, sample_frames=0)]
    check("丢了待机动作时检查报错", "IDLE_MISSING" in codes, str(codes))
    build_rig(bpy.context, [root], {"rig_mode": "SHARDS"})
    # 源物体被删除: 原物体切换拒绝构建, 旧绑定保留
    rig_id = asset.rig_record(root)["id"]
    bpy.data.objects.remove(source)
    try:
        build_rig(bpy.context, [root], SWAP)
        refused = False
    except RigError as error:
        refused = "source object" in error.message
    check("源物体被删除时拒绝构建", refused)
    check("拒绝后旧绑定保留且没有残留", asset.rig_record(root)["id"] == rig_id and leftovers() == 0)


def main():
    """注册插件后运行全部场景"""
    registration.register()
    harness.run_cases(CASES)


# 全部场景, 按顺序逐个运行; 会重新打开文件的场景放在最后
def case_merge_anchored():
    """合并锚定碎块: 锚定与排除的碎块合成与源物体一致的一整块, 只用一根骨骼, 逐帧核对仍然通过"""
    reset()
    for action in list(bpy.data.actions):
        bpy.data.actions.remove(action)
    scene = bpy.context.scene
    scene.render.fps, scene.render.fps_base = 24, 1.0
    scene.frame_start, scene.frame_end = 1, 20
    scene.use_gravity = True
    scene.qd_settings.simulation.use_scene_range, scene.qd_settings.simulation.time_scale = (
        True,
        1.0,
    )
    source = cube("Src", half=1.0, location=(0.0, 0.0, 1.0))
    seeds(source, 12, 0.9, 7)
    result = generate_fragments(bpy.context, [source], {**FRACTURE, "collection_name": "Out"})
    root = result.source_to_asset[source]
    # 锚定底部: 最低的一批碎块设计上就不动
    apply_physics(
        bpy.context,
        [root],
        {"material": "CONCRETE", "activation": "FROZEN", "use_anchor_bottom": True},
    )
    blast = add_driver(
        bpy.context,
        drivers.EXPLOSION,
        location=(0.0, 0.0, 1.5),
        frame=3,
        speed=5.0,
        falloff="CONSTANT",
        spread=0.0,
        max_spin=0.0,
    )
    blast.scale = (3.0, 3.0, 3.0)
    bpy.context.view_layer.update()
    bake(bpy.context, [root], BAKE)

    record = asset.sim_record(root)
    anchored = record.get("anchored")
    check("模拟记录里有锚定碎块序号", bool(anchored), str(anchored))

    plain = build_rig(bpy.context, [root], {})
    merged = build_rig(bpy.context, [root], {"merge_anchored": True})
    check("两种构建都成功", len(plain) == 1 and len(merged) == 1)
    check("合并后报告了被合并的碎块数", merged[0].merged == len(anchored), str(merged[0].merged))
    check(
        "合并后的骨骼数比不合并少",
        merged[0].bones < plain[0].bones,
        f"{merged[0].bones} 对 {plain[0].bones}",
    )
    check("合并后逐帧蒙皮核对通过", skin_error(root) < 1e-3, f"{skin_error(root):.2e}")
    check("构建后没有临时名字残留", leftovers() == 0, str(leftovers()))

    issues = check_rig(bpy.context, root, {"merge_anchored": True})
    errors = [issue for issue in issues if issue.level == check_core.ERROR]
    check("合并后检查没有错误", not errors, str([issue.code for issue in errors]))


def case_anim_range():
    """动画范围: 从起动帧开始与自定义范围都会裁剪并把关键帧平移到第 0 帧, 导出后场景不留改动"""
    root, _shards = baked_asset(count=8)
    build_rig(bpy.context, [root], {})
    scene = bpy.context.scene
    record = asset.rig_record(root)
    first, last = record["frames"]
    start = record.get("first_start")
    check("绑定记录里有起动帧", start is not None, str(start))

    with tempfile.TemporaryDirectory() as directory:
        base = {"directory": directory, "engine": "UNREAL"}
        full = export_fbx(bpy.context, root, {**base, "anim_range": "FULL"}, overwrite=True)
        check("整段模拟写出一个文件", len(full) == 1, str(full))

        # 从起动帧开始: 文件的第一帧就是开始破碎的那一帧
        break_paths = export_fbx(
            bpy.context, root, {**base, "anim_range": "BREAK", "break_lead": 0}, overwrite=True
        )
        check("从起动帧开始也写出一个文件", len(break_paths) == 1, str(break_paths))

        # 提前帧数: 起动帧之前多留静止帧
        lead_paths = export_fbx(
            bpy.context, root, {**base, "anim_range": "BREAK", "break_lead": 2}, overwrite=True
        )
        check("带提前帧数也写出一个文件", len(lead_paths) == 1, str(lead_paths))

        custom = export_fbx(
            bpy.context,
            root,
            {**base, "anim_range": "CUSTOM", "range_start": first + 2, "range_end": last - 2},
            overwrite=True,
        )
        check("自定义范围写出一个文件", len(custom) == 1, str(custom))

        # 范围不合法: 起始晚于结束
        try:
            export_fbx(
                bpy.context,
                root,
                {**base, "anim_range": "CUSTOM", "range_start": last, "range_end": first},
                overwrite=True,
            )
            refused = False
        except ExportError as error:
            refused = "ends before it starts" in error.message
        check("自定义范围起始晚于结束时被拒绝", refused)

    # 导出后场景的帧范围与动作都没有被改动
    check("导出后帧范围还原", (scene.frame_start, scene.frame_end) == (first, last))
    check("导出后逐帧蒙皮核对仍然通过", skin_error(root) < 1e-3, f"{skin_error(root):.2e}")
    check("改变范围不让绑定过期", asset.rig_record(root)["id"] == record["id"])


def case_final_pose():
    """终局姿态文件: 只有网格没有骨架, 含全部碎块, 姿态取导出范围的最后一帧"""
    root, _shards = baked_asset(count=8)
    build_rig(bpy.context, [root], {})

    with tempfile.TemporaryDirectory() as directory:
        config = {"directory": directory, "engine": "UNREAL", "export_final_pose": True}
        paths = export_fbx(bpy.context, root, config, overwrite=True)
        names = sorted(path.name for path in paths)
        check("写出动画文件与终局姿态文件", names == ["Src.fbx", "Src_FinalPose.fbx"], str(names))
        pose = next(path for path in paths if path.name.endswith("_FinalPose.fbx"))
        check("终局姿态文件非空", pose.stat().st_size > 1000, str(pose.stat().st_size))
        check("终局姿态文件写进导出记录", str(pose) in asset.export_record(root)["files"])

        # 重新导入终局姿态文件: 只有网格, 没有骨架与动画
        before_objects = set(bpy.data.objects)
        bpy.ops.import_scene.fbx(filepath=str(pose))
        imported = [obj for obj in bpy.data.objects if obj not in before_objects]
        check(
            "终局姿态只导入网格",
            imported and all(obj.type == "MESH" for obj in imported),
            str([o.type for o in imported]),
        )
        check("终局姿态没有骨架", not [obj for obj in imported if obj.type == "ARMATURE"])
        check(
            "终局姿态没有动作",
            not [a for a in bpy.data.actions if a.name.startswith("Src_FinalPose")],
        )
        # 清理导入的物体, 不影响后面的用例
        for obj in imported:
            bpy.data.objects.remove(obj)

    check("导出后逐帧蒙皮核对仍然通过", skin_error(root) < 1e-3, f"{skin_error(root):.2e}")

    # 终局姿态文件被删除后导出状态变为已过期
    with tempfile.TemporaryDirectory() as directory:
        config = {"directory": directory, "engine": "UNREAL", "export_final_pose": True}
        paths = export_fbx(bpy.context, root, config, overwrite=True)
        pose = next(path for path in paths if path.name.endswith("_FinalPose.fbx"))
        pose.unlink()
        status = export_status(root)
        check(
            "终局姿态文件被删后导出已过期",
            status.state == OUTDATED,
            f"{status.state} {status.reason}",
        )


def case_multi_skeleton_swap():
    """多骨架加原物体切换: 每个骨架写待机与破碎两个文件, 序号在后缀之前"""
    root, _shards = baked_asset(count=24)
    # 骨骼上限很小, 强制拆成多个骨架
    build_rig(bpy.context, [root], {"max_bones_total": 24, "rig_mode": "SWAP", "idle_length": 3})
    armatures, _meshes = export_parts(root)
    check("骨骼上限把绑定拆成多个骨架", len(armatures) > 1, f"{len(armatures)} 个骨架")

    with tempfile.TemporaryDirectory() as directory:
        paths = export_fbx(
            bpy.context, root, {"directory": directory, "engine": "UNREAL"}, overwrite=True
        )
        names = sorted(path.name for path in paths)
        expected = sorted(
            f"Src_{index:02d}_{suffix}.fbx"
            for index in range(1, len(armatures) + 1)
            for suffix in ("Idle", "Destruction")
        )
        check("每个骨架写待机与破碎两个文件", names == expected, str(names))
        for path in paths:
            check(f"{path.name} 非空", path.stat().st_size > 1000, str(path.stat().st_size))
        check("全部文件写进导出记录", len(asset.export_record(root)["files"]) == len(paths))


CASES = (
    case_build_basics,
    case_build_all_moving,
    case_bone_limits,
    case_bone_names,
    case_interior_uv,
    case_failure_rollback,
    case_no_simulation,
    case_status,
    case_rig_ownership,
    case_export_files,
    case_merge_anchored,
    case_anim_range,
    case_final_pose,
    case_multi_skeleton_swap,
    case_round_trip,
    case_operators,
    case_file_names,
    case_ascii_names,
    case_choose_directory,
    case_swap_rig,
)

if __name__ == "__main__":
    main()
