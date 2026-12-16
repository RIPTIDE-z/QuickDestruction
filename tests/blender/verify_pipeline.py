"""统一管线, 无损回退与配方重建的 Blender 端到端回归测试

测试目的:
    验证全新重构的 StageSpec 管线调度, StageTransaction 原子事务, 严格逆序级联回退,
    物理质心原点无损还原 (含旋转/非均匀缩放/复合碰撞体子物体), 原地重切与故障保护,
    多物体 PARTS 代理源物体彻底回收, 多资产独立配方自动更新与存盘重开一键重建,
    以及长任务持锁与中途取消 (Esc) 的正确回滚行为

测试过程:
    1. 非均匀缩放旋转物体 5 阶段全流程 -> 逆序级联回退 -> 验证无损还原与一键更新
    2. 复合碰撞体子物体原点补偿与多资产混选移除隔离
    3. 选中碎块原地重切 (含故障注入零损伤) 与显式创建变体
    4. 多物体 PARTS 代理源物体彻底回收与原始多物体可见性恢复
    5. 多资产独立配方更新, 一键还原源物体 -> .blend 存盘重开 -> 一键重建 -> 彻底清除
    6. 持锁调用 export_steps 无锁重入冲突, 以及模拟烘焙中途关闭生成器立即中止回滚
    7. 跨 5 阶段通用 recipe_differs / qd.load_recipe 与 Pipeline / Rig / Fracture 算子接线

运行方式 (仓库根目录):
    <blender> -b --factory-startup --python-exit-code 1 --python tests/blender/verify_pipeline.py
"""

import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import check, cube, run_cases

import source
from source.common import asset, busy, rigidbody, shards
from source.common.blender_context import restore_selection
from source.common.status import CURRENT, NONE
from source.common.transaction import ObjectLedger
from source.framework import pipeline
from source.framework.contract import scene_settings
from source.tools.GameExport.api import export_fbx
from source.tools.MeshFracture import api as fracture_api
from source.tools.Physics import api as physics_api
from source.tools.Rig import api as rig_api
from source.tools.Simulation import api as sim_api


def _fresh_scene():
    """重建干净的出厂空场景并确保插件与阶段注册表已就绪"""
    bpy.ops.wm.read_factory_settings(use_empty=True)
    if not pipeline.STAGES:
        source.register()


def _drain(gen):
    """驱动生成器到底并返回其 StopIteration.value"""
    while True:
        try:
            next(gen)
        except StopIteration as stop:
            return stop.value


def _snapshot_geometry(root):
    """记录资产全部碎块的世界矩阵与世界顶点坐标, 用于核对无损还原"""
    snap = {}
    for obj in asset.shards_of(root):
        mw = obj.matrix_world.copy()
        snap[obj.name] = (mw, [mw @ v.co for v in obj.data.vertices])
    return snap


def _max_delta(snap_a, snap_b):
    """计算两份几何快照之间的最大顶点/位置偏差"""
    if set(snap_a) != set(snap_b):
        return float("inf")
    worst = 0.0
    for name, (mw_a, verts_a) in snap_a.items():
        mw_b, verts_b = snap_b[name]
        worst = max(worst, (mw_a.translation - mw_b.translation).length)
        if len(verts_a) != len(verts_b):
            return float("inf")
        for va, vb in zip(verts_a, verts_b, strict=True):
            worst = max(worst, (va - vb).length)
    return worst


def case_full_pipeline_lossless_rollback_and_update():
    """非均匀缩放旋转物体: 5 阶段全流程 -> 级联回退 -> 无损还原质心原点 -> 自动更新跳过 Export"""
    _fresh_scene()
    ctx = bpy.context
    obj = cube("RotatedPillar", half=1.0, location=(1.2, -0.8, 2.5))
    obj.rotation_euler = (0.4, -0.3, 0.7)
    obj.scale = (1.8, 0.7, 2.2)
    obj.hide_render = True
    obj.hide_set(False)
    ctx.view_layer.update()

    f_res = fracture_api.generate_fragments(
        ctx, [obj], {"first_cut_seeds": 6, "random_seed": 11, "hide_source": True}
    )
    root = f_res.source_to_asset[obj]
    # 新版资产将逻辑身份与作品版本分离, 生成时必须拥有两种不同的标识
    check("资产清单格式为 FORMAT=3", root.get(asset.FORMAT_MARK) == 3)
    check(
        "生成独立的作品版本",
        bool(asset.revision(root)) and asset.revision(root) != shards.asset_of(root),
    )
    check(
        "切割前源物体可见性快照完整保存",
        asset.source_state_of(root) == {"hide_viewport": False, "hide_render": True},
    )
    initial_geom = _snapshot_geometry(root)

    # 故意连续应用两次物理 (先 WOOD 再 CONCRETE), 验证 _qd_origin_shift 累计准确
    physics_api.apply_physics(ctx, [root], {"material": "WOOD"})
    physics_api.apply_physics(ctx, [root], {"material": "CONCRETE"})
    _drain(sim_api.bake_steps(ctx, [root], {"frame_start": 1, "frame_end": 10}))
    _drain(rig_api.build_rig_steps(ctx, [root], {"rig_mode": "SHARDS", "bind_still": True}))

    with tempfile.TemporaryDirectory() as tmp:
        paths = export_fbx(
            ctx, root, {"directory": tmp, "file_name": "rotated_pillar"}, overwrite=True
        )
        exported_file = Path(paths[0])
        check("5 阶段全流程产出 FBX 文件", exported_file.is_file())
        statuses = {s.stage_id: st.state for s, st in pipeline.stage_statuses(root, ctx.scene)}
        check(
            "全 5 阶段状态为 CURRENT",
            all(
                statuses[k] == CURRENT
                for k in ("fracture", "physics", "simulation", "rig", "export")
            ),
            str(statuses),
        )

        # 1) 回退到 simulation: 逆序清除 export 与 rig
        rb_sim = pipeline.rollback_to(ctx, [root], pipeline.STAGE_SIMULATION)
        check(
            "回退到 simulation 按逆序清除 export 与 rig",
            rb_sim.cleared_stages == (pipeline.STAGE_EXPORT, pipeline.STAGE_RIG),
            str(rb_sim.cleared_stages),
        )

        # 2) 重建 rig 后回退到 physics: 逆序清除 rig 与 simulation
        _drain(rig_api.build_rig_steps(ctx, [root], {"rig_mode": "SHARDS", "bind_still": True}))
        rb_phys = pipeline.rollback_to(ctx, [root], pipeline.STAGE_PHYSICS)
        check(
            "回退到 physics 按逆序清除 rig 与 simulation",
            rb_phys.cleared_stages == (pipeline.STAGE_RIG, pipeline.STAGE_SIMULATION),
            str(rb_phys.cleared_stages),
        )

        # 3) 回退到 fracture: 无损移除物理并还原旋转缩放碎块的原点与世界顶点
        rb_frac = pipeline.rollback_to(ctx, [root], pipeline.STAGE_FRACTURE)
        check(
            "回退到 fracture 精确清除 physics", rb_frac.cleared_stages == (pipeline.STAGE_PHYSICS,)
        )
        delta = _max_delta(initial_geom, _snapshot_geometry(root))
        check(f"旋转与非均匀缩放碎块无损还原原点与顶点 (max_delta={delta:.2e})", delta < 1e-4)
        check(
            "移除物理后刚体, 静止姿态与原点偏移标记全清除",
            all(
                s.rigid_body is None
                and asset.rest_matrix(s) is None
                and shards.origin_shift_of(s) is None
                for s in asset.shards_of(root)
            ),
        )

        # 4) 一键自动更新: 跑 physics -> simulation -> rig, 不自动覆盖磁盘上的 FBX
        mtime_before = exported_file.stat().st_mtime_ns
        with busy.holding():
            upd = _drain(pipeline.update_pipeline_steps(ctx, [root]))
        check(
            "update_pipeline_steps 自动更新 physics -> simulation -> rig 并跳过 export",
            upd.executed_stages
            == (pipeline.STAGE_PHYSICS, pipeline.STAGE_SIMULATION, pipeline.STAGE_RIG),
            str(upd.executed_stages),
        )
        check(
            "export (auto_update=False) 未重写磁盘文件",
            exported_file.stat().st_mtime_ns == mtime_before,
        )


def case_compound_children_lossless_and_multi_asset_isolation():
    """复合碰撞体直接子物体原点补偿与多资产混选移除隔离"""
    _fresh_scene()
    ctx = bpy.context
    obj_a = cube("CompBox", half=1.0, location=(0.0, 0.0, 2.0))
    obj_b = cube("HullBox", half=1.0, location=(5.0, 0.0, 2.0))
    root_a = fracture_api.generate_fragments(
        ctx, [obj_a], {"first_cut_seeds": 4, "random_seed": 3}
    ).source_to_asset[obj_a]
    root_b = fracture_api.generate_fragments(
        ctx, [obj_b], {"first_cut_seeds": 4, "random_seed": 4}
    ).source_to_asset[obj_b]

    # 给 root_a 每个碎块挂一个子块, 给 root_b 第一个碎块也挂一个用户自带刚体的子物体
    child_snaps_a = {}
    for index, shard in enumerate(asset.shards_of(root_a)):
        child = cube(f"PartA_{index}", half=0.2, location=(0.3, -0.2, 2.1))
        child.parent = shard
        child.matrix_parent_inverse = shard.matrix_world.inverted()
        ctx.view_layer.update()
        child_snaps_a[child.name] = child.matrix_world.copy()

    user_child = cube("UserChildB", half=0.2, location=(5.2, 0.0, 2.0))
    user_child.parent = asset.shards_of(root_b)[0]
    user_child.matrix_parent_inverse = asset.shards_of(root_b)[0].matrix_world.inverted()
    world, _ = rigidbody.ensure_world(ctx, ObjectLedger())
    rigidbody.link(world, [user_child])
    ctx.view_layer.update()

    # 分别应用 COMPOUND 与 CONVEX_HULL
    physics_api.apply_physics(ctx, [root_a], {"material": "STONE", "collision_shape": "COMPOUND"})
    physics_api.apply_physics(ctx, [root_b], {"material": "WOOD", "collision_shape": "CONVEX_HULL"})
    ctx.view_layer.update()

    applied_child_drift = max(
        (bpy.data.objects[name].matrix_world.translation - mw.translation).length
        for name, mw in child_snaps_a.items()
    )
    check(
        f"COMPOUND 应用物理移动父原点后, 子块世界位置纹丝不动 (drift={applied_child_drift:.2e})",
        applied_child_drift < 1e-4,
    )

    # 同时对 root_a 和 root_b 移除物理: root_a 子块刚体被删且位置精确不变, root_b 用户子物体刚体完好保留
    physics_api.remove_physics(ctx, [root_a, root_b])
    ctx.view_layer.update()
    restored_child_drift = max(
        (bpy.data.objects[name].matrix_world.translation - mw.translation).length
        for name, mw in child_snaps_a.items()
    )
    check(
        f"COMPOUND 移除物理还原原点后, 子块世界位置依旧精准 (drift={restored_child_drift:.2e})",
        restored_child_drift < 1e-4,
    )
    check(
        "COMPOUND 资产的子块刚体已清理",
        all(bpy.data.objects[name].rigid_body is None for name in child_snaps_a),
    )
    check(
        "混选移除时非 COMPOUND 资产的用户子物体刚体不受影响",
        user_child.rigid_body is not None,
    )


def case_inplace_rebuild_atomicity_and_variant():
    """默认原地重切 (含选中碎块重切, 故障注入零损伤) 与 replace_existing=False 创建变体"""
    _fresh_scene()
    ctx = bpy.context
    obj = cube("Wall", half=1.0, location=(0.0, 0.0, 1.5))
    root = fracture_api.generate_fragments(
        ctx, [obj], {"first_cut_seeds": 5, "random_seed": 1}
    ).source_to_asset[obj]
    orig_id = shards.asset_of(root)
    orig_name = root.name
    physics_api.apply_physics(ctx, [root], {"material": "WOOD"})
    _drain(sim_api.bake_steps(ctx, [root], {"frame_start": 1, "frame_end": 8}))
    _drain(rig_api.build_rig_steps(ctx, [root], {"rig_mode": "SHARDS", "bind_still": True}))
    orig_rev = int(root.get(asset.PHYSICS_REV_MARK, 0))
    orig_shards = {s.name for s in asset.shards_of(root)}

    # 注入切割核心故障, 验证旧资产零损伤
    with patch.object(fracture_api, "_run_cut", side_effect=RuntimeError("injected")):
        caught = False
        try:
            fracture_api.generate_fragments(
                ctx, [asset.shards_of(root)[0]], {"first_cut_seeds": 8, "random_seed": 2}
            )
        except RuntimeError:
            caught = True
        check("原地重切失败正确抛错", caught)
    check(
        "重切失败后旧资产 UUID 与碎块完整保留",
        shards.asset_of(root) == orig_id and {s.name for s in asset.shards_of(root)} == orig_shards,
    )
    check(
        "重切失败后旧 Rig 仍为 CURRENT",
        pipeline.stage_spec(pipeline.STAGE_RIG).status(root, ctx.scene).state == CURRENT,
    )

    # 选中碎块正常原地重切 (同时验证在持锁状态下 _swap_in_place 不会发生锁重入冲突)
    with busy.holding():
        res2 = _drain(
            fracture_api.fracture_steps(
                ctx,
                [asset.shards_of(root)[0]],
                {"first_cut_seeds": 8, "random_seed": 99},
                replace_existing=True,
            )
        )
    new_root = res2.source_to_asset[obj]
    check(
        "原地重切继承原 UUID 与根集合名称",
        shards.asset_of(new_root) == orig_id and new_root.name == orig_name,
    )
    check("原地重切保留物理修订计数", int(new_root.get(asset.PHYSICS_REV_MARK, 0)) >= orig_rev)
    check("旧碎块从场景彻底回收无泄漏", all(name not in bpy.data.objects for name in orig_shards))
    check(
        "下游阶段配方完整继承",
        all(
            asset.recipe_of(new_root, stage) is not None
            for stage in (pipeline.STAGE_PHYSICS, pipeline.STAGE_SIMULATION, pipeline.STAGE_RIG)
        ),
    )

    # 显式创建变体
    var_root = fracture_api.generate_fragments(
        ctx, [obj], {"first_cut_seeds": 4, "random_seed": 7}, replace_existing=False
    ).source_to_asset[obj]
    check("replace_existing=False 创建独立 UUID 变体", shards.asset_of(var_root) != orig_id)
    check("同一源物体可并存两个变体资产", len(asset.roots_of_source(obj)) == 2)


def case_multipart_proxy_lossless_revert():
    """多物体 PARTS 模式: 代理源物体彻底回收, 多个原始物体各自精确恢复可见性并选中"""
    _fresh_scene()
    ctx = bpy.context
    part_a = cube("PartA", half=0.6, location=(-1.2, 0.0, 1.0))
    part_b = cube("PartB", half=0.6, location=(1.2, 0.0, 1.0))
    part_a.hide_render = True
    part_a.hide_set(False)
    part_b.hide_render = False
    part_b.hide_set(False)

    res = fracture_api.convert_parts(ctx, [part_a, part_b], {"hide_source": True})
    root = res.source_to_asset[part_a]
    proxy = asset.source_of(root)
    proxy_name = proxy.name
    proxy_mesh_name = proxy.data.name
    check(
        "多物体 PARTS 生成带资产归属标记的内部代理源物体",
        shards.asset_of(proxy) == shards.asset_of(root),
    )
    check("代理源物体不混入资产碎块列表", proxy not in asset.shards_of(root))
    check("原始多物体均被隐藏", part_a.hide_get() and part_b.hide_get())

    # 选中多物体 PARTS 资产的碎块执行原地重切, 验证不会误把即将销毁的代理物体当作源物体
    orig_id = shards.asset_of(root)
    rebuilt = fracture_api.convert_parts(
        ctx, [asset.shards_of(root)[0]], {"hide_source": True}, replace_existing=True
    )
    root = rebuilt.source_to_asset[part_a]
    new_proxy = asset.source_of(root)
    check(
        "选中多物体 PARTS 碎块原地重切继承原 UUID 且旧代理彻底回收",
        shards.asset_of(root) == orig_id
        and proxy_name not in bpy.data.objects
        and proxy_mesh_name not in bpy.data.meshes
        and new_proxy is not None,
    )
    proxy_name = new_proxy.name
    proxy_mesh_name = new_proxy.data.name

    # 一键还原到源物体
    pipeline.revert_to_source(ctx, [root])
    check(
        "拆除资产后代理源物体与其网格彻底回收无泄漏",
        proxy_name not in bpy.data.objects and proxy_mesh_name not in bpy.data.meshes,
    )
    check("所有资产根集合已清空", not asset.roots_by_id())
    check(
        "原始多物体按各自原始可见性精确恢复",
        (not part_a.hide_get())
        and part_a.hide_render
        and (not part_b.hide_get())
        and (not part_b.hide_render),
    )
    check("原始多物体全部重新选中", part_a.select_get() and part_b.select_get())

    # 彻底清除多物体配方数据
    _assets, cleaned = pipeline.purge_source_data(ctx, [part_a, part_b])
    check(
        "purge_source_data 清理全部原始源物体配方",
        cleaned == 2 and not asset.all_recipes(part_a) and not asset.all_recipes(part_b),
    )


def case_multi_asset_recipes_save_reopen_and_rebuild():
    """多资产各自独立配方: 更新管线保持各自材料 -> 还原 -> .blend 存盘重开 -> 一键重建 -> 彻底清除"""
    _fresh_scene()
    ctx = bpy.context
    wall = cube("MultiWood", half=1.0, location=(-2.5, 0.0, 1.5))
    glass = cube("MultiGlass", half=1.0, location=(2.5, 0.0, 1.5))

    root_w = fracture_api.generate_fragments(
        ctx, [wall], {"first_cut_seeds": 4, "random_seed": 10}
    ).source_to_asset[wall]
    root_g = fracture_api.generate_fragments(
        ctx, [glass], {"first_cut_seeds": 6, "random_seed": 20}
    ).source_to_asset[glass]
    physics_api.apply_physics(ctx, [root_w], {"material": "WOOD"})
    physics_api.apply_physics(ctx, [root_g], {"material": "GLASS"})
    _drain(sim_api.bake_steps(ctx, [root_w, root_g], {"frame_start": 1, "frame_end": 8}))

    # 两个资产同时回退到 fracture, 再一起 update_pipeline_steps: 必须各自保留 WOOD 与 GLASS 配方
    pipeline.rollback_to(ctx, [root_w, root_g], pipeline.STAGE_FRACTURE)
    with busy.holding():
        _drain(pipeline.update_pipeline_steps(ctx, [root_w, root_g]))
    check(
        "多资产同时更新管线时各自保持独立物理配方 (WOOD / GLASS)",
        asset.recipe_of(root_w, pipeline.STAGE_PHYSICS)["material"] == "WOOD"
        and asset.recipe_of(root_g, pipeline.STAGE_PHYSICS)["material"] == "GLASS",
    )

    # 两个资产一键还原到源物体 -> 存盘重开 -> 按各自配方一键重建
    pipeline.revert_to_source(ctx, [root_w, root_g])
    with tempfile.TemporaryDirectory() as tmp:
        blend_path = str(Path(tmp) / "multi_rebuild.blend")
        bpy.ops.wm.save_as_mainfile(filepath=blend_path)
        bpy.ops.wm.open_mainfile(filepath=blend_path)
        re_w = bpy.data.objects["MultiWood"]
        re_g = bpy.data.objects["MultiGlass"]
        check(
            "存盘重开后两个源物体各自配方完好保留",
            asset.recipe_of(re_w, pipeline.STAGE_PHYSICS)["material"] == "WOOD"
            and asset.recipe_of(re_g, pipeline.STAGE_PHYSICS)["material"] == "GLASS"
            and asset.recipe_of(re_w, pipeline.STAGE_FRACTURE)["first_cut_seeds"] == 4
            and asset.recipe_of(re_g, pipeline.STAGE_FRACTURE)["first_cut_seeds"] == 6,
        )
        with busy.holding():
            rebuilt = _drain(pipeline.rebuild_from_source_steps(bpy.context, [re_w, re_g]))
        new_w = asset.roots_of_source(re_w)[0]
        new_g = asset.roots_of_source(re_g)[0]
        check(
            "多源物体一键重建完成且各自恢复独立物理与破碎配方",
            rebuilt.assets == 2
            and asset.recipe_of(new_w, pipeline.STAGE_PHYSICS)["material"] == "WOOD"
            and asset.recipe_of(new_g, pipeline.STAGE_PHYSICS)["material"] == "GLASS"
            and asset.recipe_of(new_w, pipeline.STAGE_FRACTURE)["first_cut_seeds"] == 4
            and asset.recipe_of(new_g, pipeline.STAGE_FRACTURE)["first_cut_seeds"] == 6,
        )
        removed_assets, cleaned_sources = pipeline.purge_source_data(
            bpy.context, [asset.shards_of(new_w)[0], asset.shards_of(new_g)[0]]
        )
        check(
            "彻底清除多资产与多源物体配方无残留",
            (removed_assets, cleaned_sources) == (2, 2)
            and not asset.roots_by_id()
            and not asset.all_recipes(re_w)
            and not asset.all_recipes(re_g),
        )


def case_locked_export_and_midflight_cancel():
    """持锁显式推进至 Export 无锁重入崩溃, 以及烘焙中途关闭生成器 (模拟 Esc) 立即回滚"""
    _fresh_scene()
    ctx = bpy.context
    obj = cube("CancelBox", half=1.0, location=(0.0, 0.0, 2.0))
    root = fracture_api.generate_fragments(
        ctx, [obj], {"first_cut_seeds": 5, "random_seed": 7}
    ).source_to_asset[obj]
    physics_api.apply_physics(ctx, [root], {"material": "CONCRETE"})
    # 写入一个长一点的 simulation 配方, 测试逐帧透传与中途取消
    asset.set_recipe(root, pipeline.STAGE_SIMULATION, {"frame_start": 1, "frame_end": 15})

    # 1) 推进 update_pipeline_steps 到模拟中途第 3 帧立即 close() 模拟 Esc 取消
    with busy.holding():
        gen = pipeline.update_pipeline_steps(ctx, [root], up_to=pipeline.STAGE_SIMULATION)
        seen_substeps = []
        for _ in range(3):
            progress = next(gen)
            seen_substeps.append((progress.stage_id, progress.sub_done, progress.sub_total))
        gen.close()
    check(
        "update_pipeline_steps 透传子阶段逐帧进度而非一次性阻塞",
        len(seen_substeps) == 3 and seen_substeps[-1][2] == 15,
        str(seen_substeps),
    )
    check(
        "中途取消后模拟阶段被 StageTransaction 完整回滚 (状态仍为 NONE 且无临时动作残留)",
        pipeline.stage_spec(pipeline.STAGE_SIMULATION).status(root, ctx.scene).state == NONE
        and not bpy.data.actions,
    )

    # 2) 持锁期间直接调用破碎公开同步入口必须被 BusyError 拒绝, 防止并发破坏长任务现场
    with busy.holding():
        blocked = False
        try:
            fracture_api.generate_fragments(ctx, [obj], {"first_cut_seeds": 4, "random_seed": 1})
        except busy.BusyError:
            blocked = True
        check("长任务持锁期间公开同步破碎入口被 BusyError 拦截", blocked)

    # 3) 持锁一路推进到 STAGE_EXPORT (使用 SWAP 模式同步验证双动作 Rig 的彻底清理)
    with tempfile.TemporaryDirectory() as tmp:
        asset.set_recipe(root, pipeline.STAGE_RIG, {"rig_mode": "SWAP", "bind_still": True})
        asset.set_recipe(
            root,
            pipeline.STAGE_EXPORT,
            {"directory": tmp, "file_name": "locked_export"},
        )
        with busy.holding():
            res = _drain(pipeline.update_pipeline_steps(ctx, [root], up_to=pipeline.STAGE_EXPORT))
        check(
            "持锁推进至 STAGE_EXPORT (SWAP 模式) 成功且无锁重入冲突",
            res.executed_stages
            == (pipeline.STAGE_SIMULATION, pipeline.STAGE_RIG, pipeline.STAGE_EXPORT)
            and (Path(tmp) / "locked_export_Idle.fbx").is_file()
            and (Path(tmp) / "locked_export_Destruction.fbx").is_file(),
            str(res.executed_stages),
        )
        # 彻底还原源物体, 核对 SWAP 模式的 Idle 动作, 破碎动作, 骨架与原物体网格副本零残留
        pipeline.revert_to_source(ctx, [root])
        check(
            "SWAP 模式完整还原后无骨架, 动作与孤立导出集合残留",
            not bpy.data.armatures and not bpy.data.actions and not asset.roots_by_id(),
        )


def case_recipe_sync_and_operators():
    """跨阶段通用 recipe_differs / qd.load_recipe 与各工具交互算子接线"""
    _fresh_scene()
    ctx = bpy.context
    obj = cube("OpBox", half=1.0, location=(0.0, 0.0, 2.0))
    root = fracture_api.generate_fragments(
        ctx, [obj], {"first_cut_seeds": 6, "random_seed": 42}
    ).source_to_asset[obj]
    physics_api.apply_physics(ctx, [root], {"material": "WOOD"})
    _drain(sim_api.bake_steps(ctx, [root], {"frame_start": 1, "frame_end": 10}))
    _drain(rig_api.build_rig_steps(ctx, [root], {"rig_mode": "SHARDS", "idle_length": 4}))

    first_shard = asset.shards_of(root)[0]
    restore_selection(ctx, [first_shard], first_shard)

    tweaks = [
        (pipeline.STAGE_FRACTURE, "first_cut_seeds", 15, 6),
        (pipeline.STAGE_PHYSICS, "material", "STONE", "WOOD"),
        (pipeline.STAGE_SIMULATION, "frame_end", 99, 10),
        (pipeline.STAGE_RIG, "idle_length", 12, 4),
    ]
    for stage_id, attr, dirty_val, expected_val in tweaks:
        spec = pipeline.stage_spec(stage_id)
        owner = scene_settings(ctx, spec.tool_id)
        setattr(owner, attr, dirty_val)
        check(
            f"{stage_id} 面板偏离配方时 recipe_differs=True",
            pipeline.recipe_differs(ctx, root, stage_id),
        )
        check(
            f"{stage_id} 调用 qd.load_recipe 返回 FINISHED",
            bpy.ops.qd.load_recipe(stage_id=stage_id) == {"FINISHED"},
        )
        check(
            f"{stage_id} 读回后恢复配方原值且 recipe_differs=False",
            getattr(owner, attr) == expected_val
            and not pipeline.recipe_differs(ctx, root, stage_id),
        )

    check(
        "qd_rig.clear 算子成功清除绑定",
        bpy.ops.qd_rig.clear() == {"FINISHED"}
        and pipeline.stage_spec(pipeline.STAGE_RIG).status(root, ctx.scene).state == NONE,
    )
    check(
        "qd_pipeline.rollback(target='fracture') 级联回退到破碎阶段",
        bpy.ops.qd_pipeline.rollback(target=pipeline.STAGE_FRACTURE) == {"FINISHED"}
        and pipeline.stage_spec(pipeline.STAGE_PHYSICS).status(root, ctx.scene).state == NONE
        and pipeline.stage_spec(pipeline.STAGE_FRACTURE).status(root, ctx.scene).state == CURRENT,
    )
    check(
        "qd_mesh_fracture.revert 算子还原到源物体并选中",
        bpy.ops.qd_mesh_fracture.revert() == {"FINISHED"}
        and not asset.roots_by_id()
        and obj.select_get(),
    )
    check(
        "qd_pipeline.purge 算子清除源物体历史配方",
        bpy.ops.qd_pipeline.purge() == {"FINISHED"} and not asset.all_recipes(obj),
    )


if __name__ == "__main__":
    run_cases(
        (
            case_full_pipeline_lossless_rollback_and_update,
            case_compound_children_lossless_and_multi_asset_isolation,
            case_inplace_rebuild_atomicity_and_variant,
            case_multipart_proxy_lossless_revert,
            case_multi_asset_recipes_save_reopen_and_rebuild,
            case_locked_export_and_midflight_cancel,
            case_recipe_sync_and_operators,
        )
    )
