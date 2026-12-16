"""阶段入口 - 网格破碎 (Stage 1): 切割, 部件转碎块, UV 岛拆分, 原地重建与还原源物体

支持默认 1:1 原地重建 (保留资产 UUID, 源物体原始可见性与下游阶段配方, 失败时旧资产完好无损),
也支持 replace_existing=False 创建同源变体; clear_fracture 配合 pipeline.revert_to_source
实现从任意下游阶段干净退回到未切割的源物体状态
"""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import NamedTuple

import bpy

from ...common import asset, busy, shards
from ...common.blender_context import preserve_selection
from ...framework import pipeline
from .core import diagnosis, edit, naming, parts, uv_split
from .core.pipeline import run as _run_cut
from .errors import MeshFractureError
from .settings import SCHEMA

# 选中已有资产重切但源物体已被删除时的错误消息
MISSING_SOURCE_MESSAGE = 'Cannot rebuild "{name}" because its source object was deleted'


class Progress(NamedTuple):
    """破碎阶段推进进度"""

    done: int
    total: int


@dataclass(frozen=True)
class MeshFractureResult:
    """产物与来源映射 - 对象由 Blender 数据库持有"""

    # 本次生成的碎块物体; 容器只读, 物体本身仍可编辑
    shards: tuple
    # 源物体到它名下碎块的只读映射
    source_to_shards: Mapping
    # 源物体到它的资产根集合的只读映射, 后续工具按资产工作
    source_to_asset: Mapping
    # 编排耗时, 不含此后的界面刷新与选择恢复
    seconds: float
    # 应当封闭却没有封闭的碎块; 只有按 UV 岛拆分会填写
    open_shards: tuple = ()
    # 按 UV 岛拆分时被拆开的连通块数与连通块总数
    split_parts: int = 0
    total_parts: int = 0
    # 互相重叠的碎块对 [(碎块, 碎块), ...]
    overlaps: tuple = ()


def source_issues(context, sources):
    """切割前的源网格体检

    context Blender 上下文
    sources 源物体或已有资产碎块序列, 非网格物体被忽略
    返回 {源物体: 问题集合}, 只包含有问题的网格物体
    """
    meshes, _existing = resolve_targets(sources, replace_existing=True)
    depsgraph = context.evaluated_depsgraph_get()
    found = {}
    for obj in meshes:
        if obj.type != "MESH":
            continue
        issues = diagnosis.mesh_issues(obj, depsgraph)
        if issues:
            found[obj] = issues
    return found


def _resolve_one_target(item, index, replace_existing):
    """把单个物体或资产根集合解析为 ([真实源物体, ...], 可替换的旧资产根集合或 None)"""
    if isinstance(item, bpy.types.Collection):
        found = asset.source_objects_of(item)
        if not found:
            raise MeshFractureError(MISSING_SOURCE_MESSAGE, name=item.name)
        return found, (item if replace_existing else None)
    asset_id = shards.asset_of(item)
    if asset_id is not None:
        roots = index.get(asset_id)
        if not roots:
            raise asset.AssetError(asset.ORPHAN_MESSAGE, name=item.name)
        if len(roots) > 1:
            raise asset.AssetError(asset.DUPLICATE_ASSET_MESSAGE, name=roots[0].name)
        found = asset.source_objects_of(roots[0])
        if not found:
            raise MeshFractureError(MISSING_SOURCE_MESSAGE, name=roots[0].name)
        return found, (roots[0] if replace_existing else None)
    if item.type != "MESH":
        return [], None
    owners = asset.roots_of_source(item) if replace_existing else []
    return [item], (owners[0] if len(owners) == 1 else None)


def resolve_targets(objects, *, replace_existing=True):
    """把选中的物体或资产根集合归一化为待破碎的源网格列表与可原地替换的旧资产映射

    支持三种输入: 源网格物体, 已有资产的碎块/父碎块, 或资产根集合 (来自管线调度)
    多物体 PARTS 资产会展开为全部真实原始源物体, 避免误把内部代理物体当作源物体重切
    objects 物体或集合序列
    replace_existing 为真时对已有唯一关联资产的源物体执行原地重建
    返回 (源物体列表, {源物体: 旧资产根集合})
    """
    index = asset.roots_by_id()
    sources, existing, seen = [], {}, set()
    for item in objects:
        if item is None:
            continue
        found, old_root = _resolve_one_target(item, index, replace_existing)
        for src in found:
            if src.name not in seen:
                seen.add(src.name)
                sources.append(src)
            if old_root is not None:
                existing[src] = old_root
    return sources, existing


def _member_state(saved, name):
    """从旧资产的可见性快照里提取单个源物体的原始可见性 (兼容单源与多源 members)"""
    if saved is None:
        return None
    members = saved.get("members")
    if isinstance(members, list):
        for item in members:
            if isinstance(item, dict) and item.get("name") == name:
                return {
                    "hide_render": bool(item.get("hide_render", False)),
                    "hide_viewport": bool(item.get("hide_viewport", False)),
                }
        return None
    return {
        "hide_render": bool(saved.get("hide_render", False)),
        "hide_viewport": bool(saved.get("hide_viewport", False)),
    }


def _capture_states(context, sources, existing):
    """在执行切割与隐藏之前记录各源物体的原始可见性快照; 已有旧资产时沿用其初始快照

    context Blender 上下文
    sources 源物体列表
    existing {源物体: 旧资产根集合}
    返回 {源物体: 状态字典}
    """
    states = {}
    for src in sources:
        old = existing.get(src)
        saved = _member_state(asset.source_state_of(old), src.name) if old is not None else None
        states[src] = saved if saved is not None else asset.capture_source_state(context, src)
    return states


def _retag_asset_id(root, new_id):
    """把资产根集合及其名下全部自有物体的资产标识改写为指定 UUID

    root 资产根集合
    new_id 目标 UUID
    """
    old_id = shards.asset_of(root)
    if old_id == new_id:
        return
    for obj in root.all_objects:
        if shards.asset_of(obj) == old_id:
            obj[shards.ASSET_MARK] = new_id
    root[shards.ASSET_MARK] = new_id


def _swap_in_place(context, old_root, new_root):
    """提交新资产取代旧资产: 清空旧下游与旧碎块, 继承原 UUID, 名字, 物理修订计数与下游配方

    context Blender 上下文
    old_root 被替换的旧资产根集合
    new_root 刚生成完毕的新资产根集合
    """
    old_id = shards.asset_of(old_root)
    old_name = old_root.name
    old_rev = int(old_root.get(asset.PHYSICS_REV_MARK, 0))
    old_recipes = asset.all_recipes(old_root)
    old_state = asset.source_state_of(old_root)
    # 若管线已注册则严格逆序清理所有下游阶段产物 (export -> rig -> simulation -> physics)
    if pipeline.STAGES:
        pipeline.rollback_unlocked(context, [old_root], pipeline.STAGE_FRACTURE)
    # 删除旧资产的碎块与旧根集合本身 (不回写源物体配方, 下游配方直接继承到新根)
    asset.destroy_asset(context, old_root, keep_recipes=False)
    # 新资产继承原 UUID, 保持外围身份连续
    _retag_asset_id(new_root, old_id)
    new_root.name = old_name
    if old_rev:
        new_root[asset.PHYSICS_REV_MARK] = old_rev
    if old_state is not None:
        asset.set_source_state(new_root, old_state)
    # 保留除 fracture 以外的下游阶段配方, 方便一键更新整条管线
    for stage_id, values in old_recipes.items():
        if stage_id != pipeline.STAGE_FRACTURE:
            asset.set_recipe(new_root, stage_id, values)


def _finalize_assets(context, by_asset, existing, states, recipe_data):
    """给全部新建资产写入可见性快照与破碎配方, 并完成原地重建的旧资产替换

    context Blender 上下文
    by_asset {源物体: 新资产根集合}
    existing {源物体: 旧资产根集合}
    states {源物体: 源物体原始可见性快照}
    recipe_data 本次生效的完整破碎配方字典
    """
    # 按新资产根集合分组, 以便多物体合并为单个资产 (PARTS 模式) 时记录全部原始成员的可见性快照
    by_root = {}
    for src, new_root in by_asset.items():
        by_root.setdefault(new_root, []).append(src)
    for new_root, srcs in by_root.items():
        if len(srcs) > 1:
            members = [{"name": src.name, **states[src]} for src in srcs if src in states]
            if members:
                asset.set_source_state(
                    new_root,
                    {
                        "hide_render": members[0]["hide_render"],
                        "hide_viewport": members[0]["hide_viewport"],
                        "members": members,
                    },
                )
        elif srcs[0] in states:
            asset.set_source_state(new_root, states[srcs[0]])
        asset.set_recipe(new_root, pipeline.STAGE_FRACTURE, recipe_data)
        old_root = existing.get(srcs[0])
        if old_root is not None and old_root != new_root:
            _swap_in_place(context, old_root, new_root)


def _recipe_dict(settings):
    """从已校验的 Values 构造完整破碎配方字典"""
    return {key: getattr(settings, key) for key in SCHEMA.specs}


def _generate_unlocked(context, sources, config, *, rng=None, replace_existing=True):
    """切割显式 sources 的无锁实现 (供公开入口与持锁管线调度共用)"""
    full = {"method": "CUT", **config}
    settings = SCHEMA.resolve(full)
    targets, existing = resolve_targets(sources, replace_existing=replace_existing)
    states = _capture_states(context, targets, existing)
    with preserve_selection(context):
        created, by_source, by_asset, seconds, overlaps = _run_cut(context, targets, settings, rng)
    _finalize_assets(context, by_asset, existing, states, _recipe_dict(settings))
    if settings.hide_source:
        hide_sources(context, by_source)
    return MeshFractureResult(
        tuple(created),
        MappingProxyType(by_source),
        MappingProxyType(by_asset),
        seconds,
        overlaps=overlaps,
    )


def generate_fragments(context, sources, config, *, rng=None, replace_existing=True):
    """切割显式 sources 并在返回或失败时恢复原选择

    replace_existing 为真且源物体已有唯一资产时执行 1:1 原地重建 (失败时旧资产不受影响)
    context Blender 上下文, 物体模式
    sources 源物体, 碎块或资产根集合序列
    config 参数字典
    rng 显式指定的共享随机流; 缺省时每个源各自按 random_seed 建立
    replace_existing 为真时原地替换已有资产, 为假时新建独立变体
    返回 MeshFractureResult
    """
    busy.ensure_idle()
    return _generate_unlocked(context, sources, config, rng=rng, replace_existing=replace_existing)


def _parts_unlocked(context, sources, config, *, replace_existing=True):
    """部件转碎块的无锁实现 (供公开入口与持锁管线调度共用)"""
    full = {"method": "PARTS", **config}
    settings = SCHEMA.resolve(full)
    targets, existing = resolve_targets(sources, replace_existing=replace_existing)
    states = _capture_states(context, targets, existing)
    with preserve_selection(context):
        outcome = parts.run(context, targets, settings)
    _finalize_assets(context, outcome.source_to_asset, existing, states, _recipe_dict(settings))
    if settings.hide_source:
        hide_sources(context, outcome.source_to_shards)
    return MeshFractureResult(
        tuple(outcome.shards),
        MappingProxyType(outcome.source_to_shards),
        MappingProxyType(outcome.source_to_asset),
        outcome.seconds,
        overlaps=outcome.overlaps,
    )


def convert_parts(context, sources, config, *, replace_existing=True):
    """把模型自带的部件直接当作碎块, 不切割; 输出与 generate_fragments 一致的资产

    context Blender 上下文, 物体模式
    sources 源物体, 碎块或资产根集合序列
    config 参数字典
    replace_existing 为真时原地替换已有资产, 为假时新建独立变体
    返回 MeshFractureResult
    """
    busy.ensure_idle()
    return _parts_unlocked(context, sources, config, replace_existing=replace_existing)


def _uv_unlocked(context, sources, config, *, replace_existing=True):
    """按 UV 岛拆分的无锁实现 (供公开入口与持锁管线调度共用)"""
    full = {"method": "UV_ISLANDS", **config}
    settings = SCHEMA.resolve(full)
    targets, existing = resolve_targets(sources, replace_existing=replace_existing)
    states = _capture_states(context, targets, existing)
    with preserve_selection(context):
        outcome = uv_split.run(context, targets, settings)
    _finalize_assets(context, outcome.source_to_asset, existing, states, _recipe_dict(settings))
    if settings.hide_source:
        hide_sources(context, outcome.source_to_shards)
    return MeshFractureResult(
        tuple(outcome.shards),
        MappingProxyType(outcome.source_to_shards),
        MappingProxyType(outcome.source_to_asset),
        outcome.seconds,
        outcome.open_shards,
        outcome.split_parts,
        outcome.total_parts,
    )


def convert_uv_islands(context, sources, config, *, replace_existing=True):
    """把每个源物体按 UV 岛拆成碎块, 不切割; 输出与 generate_fragments 一致的资产

    context Blender 上下文, 物体模式
    sources 源物体, 碎块或资产根集合序列
    config 参数字典
    replace_existing 为真时原地替换已有资产, 为假时新建独立变体
    返回 MeshFractureResult
    """
    busy.ensure_idle()
    return _uv_unlocked(context, sources, config, replace_existing=replace_existing)


def fracture_steps(context, targets, config, *, replace_existing=True):
    """统一破碎阶段生成器: 按 config['method'] 调度切割, 部件或 UV 岛拆分

    供管线一键更新与模态任务统一调用, 调用方负责持有运行锁
    context Blender 上下文
    targets 源物体, 碎块或资产根集合序列
    config 参数字典
    replace_existing 为真时原地替换已有资产
    返回 生成器, 返回值为 MeshFractureResult
    """
    method = config.get("method", "CUT")
    yield Progress(0, 1)
    if method == "PARTS":
        result = _parts_unlocked(context, targets, config, replace_existing=replace_existing)
    elif method == "UV_ISLANDS":
        result = _uv_unlocked(context, targets, config, replace_existing=replace_existing)
    else:
        result = _generate_unlocked(context, targets, config, replace_existing=replace_existing)
    yield Progress(1, 1)
    return result


def clear_fracture(context, roots):
    """Stage 1 清理: 拆除资产碎块与根集合, 恢复源物体原始可见性并保留配方在源物体上

    由 framework.pipeline.rollback_to 在清理完全部下游阶段后调用
    context Blender 上下文
    roots 资产根集合序列
    返回 删除的碎块物体总数
    """
    total = 0
    for root in list(roots):
        removed, _source = asset.destroy_asset(context, root, keep_recipes=True)
        total += removed
    return total


def revert_to_source(context, roots):
    """一键将资产还原到未切割的源物体状态 (自动逆序清理全部下游阶段)

    context Blender 上下文
    roots 资产根集合序列
    返回 RollbackResult
    """
    if pipeline.STAGES:
        return pipeline.revert_to_source(context, roots)
    clear_fracture(context, roots)
    return pipeline.RollbackResult(pipeline.STAGE_SOURCE, (pipeline.STAGE_FRACTURE,))


def hide_sources(context, sources):
    """在视口与渲染里隐藏源物体; 不在当前视图层里的源物体只隐藏渲染

    context Blender 上下文
    sources 源物体序列
    """
    layer = context.view_layer.objects
    for obj in sources:
        obj.hide_render = True
        if obj.name in layer:
            obj.hide_set(True)


def make_asset_unique(obj):
    """obj 所在的资产与别的集合共用标识时, 给 obj 所在的那份换一个新标识

    obj 资产里的物体, 通常是活动物体
    返回 换了标识的根集合; obj 不属于被复制的资产时抛 MeshFractureError
    """
    root = asset.duplicated_root(obj)
    if root is None:
        raise MeshFractureError("The active object is not part of a duplicated asset")
    asset.make_unique(root)
    return root


def _has_downstream(root):
    """资产是否已存在需要回退的物理或更下游阶段记录"""
    return any(
        (
            asset.physics_record(root) is not None,
            asset.sim_record(root) is not None,
            asset.rig_record(root) is not None,
            asset.export_record(root) is not None,
        )
    )


def _edit_settings(root, config):
    """合并资产已保存的破碎配方与调用方覆盖参数, 保证后编辑与原资产材质/后缀/断面规则一致"""
    merged = {}
    saved = asset.recipe_of(root, pipeline.STAGE_FRACTURE)
    if isinstance(saved, dict):
        # 只保留当前 Schema 仍存在的字段, 兼容旧 blend 文件里的已移除字段
        merged.update({key: value for key, value in saved.items() if key in SCHEMA.specs})
    if config:
        merged.update({key: value for key, value in config.items() if key in SCHEMA.specs})
    return SCHEMA.resolve(merged)


def _prepare_edit(context, root, config):
    """先验证参数, 仅拆除依赖几何的产物, 保留碎块手工固定语义"""
    settings = _edit_settings(root, config)
    if _has_downstream(root) and pipeline.STAGES:
        # 显式移除物理会清空固定标记, 但编辑必须让新碎块按父级规则继承
        pinned = [obj for obj in asset.shards_of(root) if shards.is_pinned(obj)]
        try:
            pipeline.rollback_to(context, [root], pipeline.STAGE_FRACTURE)
        finally:
            for obj in pinned:
                shards.set_pinned(obj, True)
    return settings


def split_shards(
    context,
    objects,
    config=None,
    *,
    mode="BISECT",
    plane=None,
    view_dir=None,
    clear_stroke=False,
):
    """对选中碎块执行中分切或沿注解铅笔拟合直线一刀切, 完成后自动重排全资产平铺名称

    若资产已应用物理或下游阶段, 自动先回退到破碎阶段无损还原原点后再切割
    context Blender 上下文, 物体模式
    objects 选中的碎块物体序列
    config 可选参数覆盖字典 (缺省沿用资产的破碎配方)
    mode "BISECT" 按碎块最长轴中分, "PENCIL" 沿注解铅笔笔画拟合直线切割
    plane 可选显式世界平面 (point, normal), 给出时直接使用
    view_dir 可选观察方向 Vector, 仅在 mode="PENCIL" 时辅助定向切面
    clear_stroke 为真且为铅笔切割时, 切割成功后移除本次使用的笔画
    返回 edit.EditResult
    """
    busy.ensure_idle()
    root, targets = edit.validate_targets(context, objects, minimum=1)
    stroke_holder = None
    cut_plane = plane
    if cut_plane is None and mode == "PENCIL":
        point, normal, frame, stroke = edit.annotation_plane(context, targets, view_dir=view_dir)
        cut_plane = (point, normal)
        stroke_holder = (frame, stroke)
    # 校验全部通过后再回退下游, 避免因无笔画等输入错误误删已有的物理与模拟成果
    settings = _prepare_edit(context, root, config)
    with preserve_selection(context):
        result = edit.split_shards(context, root, targets, settings, plane=cut_plane)
    if clear_stroke and stroke_holder is not None:
        frame, stroke = stroke_holder
        if stroke in list(frame.strokes):
            frame.strokes.remove(stroke)
    return result


def merge_shards(context, objects, config=None):
    """将同一资产中选中的两块及以上碎块无缝合并为一块, 并自动重排全资产平铺名称

    若资产已应用物理或下游阶段, 自动先回退到破碎阶段无损还原原点后再合并
    context Blender 上下文, 物体模式
    objects 选中的碎块物体序列 (至少 2 块)
    config 可选参数覆盖字典 (缺省沿用资产的破碎配方)
    返回 edit.EditResult
    """
    busy.ensure_idle()
    root, targets = edit.validate_targets(context, objects, minimum=2)
    settings = _prepare_edit(context, root, config)
    with preserve_selection(context):
        return edit.merge_shards(context, root, targets, settings)


def renumber_shards(_context, roots, suffix=None):
    """按平铺规则 (001 / 0001) 重新计算指定资产全部碎块的名称

    _context Blender 上下文 (保留统一接口签名)
    roots 资产根集合序列
    suffix 可选碎块后缀; 为 None 时取各资产自己的破碎配方后缀
    返回 重命名的碎块总数
    """
    busy.ensure_idle()
    roots = list(roots)
    asset.validate(roots)
    total = 0
    for root in roots:
        total += len(naming.renumber_asset(root, suffix=suffix, flatten_paths=False))
    return total
