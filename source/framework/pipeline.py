"""统一管线与回退框架 - 基于注册的 StageSpec 调度阶段执行, 级联回退, 配方同步与一键更新

所有阶段工具在注册时把自己的 StageSpec 登记进 STAGES, 工具之间零互导:
    - rollback_to(context, roots, target_stage) 按顺序逆序清理 > target_stage 的全部阶段
    - revert_to_source(context, roots) 回退到 STAGE_SOURCE, 拆除资产并恢复源物体原始可见性
    - purge_source_data(context, objects) 拆除资产并清除源物体残留的阶段配方属性
    - update_pipeline_steps(context, roots) 按资产配方从最早过期阶段顺次自动更新到目标阶段
    - rebuild_from_source_steps(context, sources) 按源物体保留的历史配方从零一键重建资产
    - recipe_differs / load_recipe 为全部 5 个阶段提供统一的面板与资产配方比对与读回
"""

import json
from dataclasses import dataclass
from typing import NamedTuple

from ..common import asset, busy, shards
from ..common.blender_context import restore_selection
from ..common.errors import DomainError
from ..common.status import CURRENT, NONE
from .contract import scene_settings

# 虚拟第 0 阶段: 尚未切割的原始源物体
STAGE_SOURCE = "source"
# 五个有序管线阶段标识
STAGE_FRACTURE = "fracture"
STAGE_PHYSICS = "physics"
STAGE_SIMULATION = "simulation"
STAGE_RIG = "rig"
STAGE_EXPORT = "export"

# 已注册的阶段表: stage_id -> StageSpec, 由 registration 在注册与注销时维护
STAGES = {}

# 未注册指定阶段时的错误消息
UNKNOWN_STAGE_MESSAGE = 'Unknown pipeline stage "{stage}"'
# 选中的源物体没有历史配方且无可重建对象时的错误消息
NO_REBUILD_TARGET_MESSAGE = "Select editable mesh objects with saved recipes or fractured assets"
# 没有需要更新的过期阶段时的错误消息
UP_TO_DATE_MESSAGE = "All selected assets are already up to date"
# 资产上没有对应阶段配方时的错误消息
NO_RECIPE_MESSAGE = 'Asset "{name}" has no saved settings for this stage'


class PipelineError(DomainError):
    """管线调度与回退失败 - 消息按框架上下文翻译"""


class StageProgress(NamedTuple):
    """跨阶段长任务的统一进度 (兼容 LongTaskOperator, 并透传当前阶段内部子步)"""

    # 已完成阶段数
    done: int
    # 总阶段数
    total: int
    # 当前正在执行的阶段标识
    stage_id: str = ""
    # 当前阶段内部已完成步数 (如烘焙当前帧)
    sub_done: int = 0
    # 当前阶段内部总步数
    sub_total: int = 0


@dataclass(frozen=True)
class RollbackResult:
    """一次级联回退的结果"""

    # 回退目标阶段标识
    target: str
    # 实际执行过清理的阶段标识元组 (按清理逆序)
    cleared_stages: tuple
    # 还原到源物体时恢复可见性的源物体元组
    restored_sources: tuple = ()


@dataclass(frozen=True)
class PipelineUpdateResult:
    """一次管线自动更新或按配方重建的结果"""

    # 处理的资产根集合数
    assets: int
    # 实际执行过的阶段标识元组 (按执行顺序)
    executed_stages: tuple


def register_stages(specs):
    """登记全部工具声明的阶段并校验标识与顺序号唯一

    specs StageSpec 序列
    """
    STAGES.clear()
    seen_orders = set()
    for spec in sorted(specs, key=lambda item: item.order):
        if spec.stage_id in STAGES:
            raise ValueError(f"Duplicate stage_id: {spec.stage_id}")
        if spec.order in seen_orders or spec.order < 1:
            raise ValueError(f"Invalid or duplicate stage order: {spec.order}")
        seen_orders.add(spec.order)
        STAGES[spec.stage_id] = spec


def clear_stages():
    """清空阶段注册表, 停用扩展时调用"""
    STAGES.clear()


def ordered_stages():
    """按 order 升序返回已注册的全部 StageSpec

    返回 StageSpec 元组
    """
    return tuple(sorted(STAGES.values(), key=lambda item: item.order))


def stage_spec(stage_id):
    """按标识取已注册的 StageSpec

    stage_id 阶段标识
    返回 StageSpec; 不存在时抛 PipelineError
    """
    spec = STAGES.get(stage_id)
    if spec is None:
        raise PipelineError(UNKNOWN_STAGE_MESSAGE, stage=stage_id)
    return spec


def stage_order(stage_id):
    """返回阶段顺序号; STAGE_SOURCE 对应 0

    stage_id 阶段标识
    返回 整数顺序号
    """
    if stage_id == STAGE_SOURCE:
        return 0
    return stage_spec(stage_id).order


def stage_statuses(root, scene):
    """返回一个资产在全部已注册阶段上的 (StageSpec, Status) 列表

    root 资产根集合
    scene 场景
    返回 [(StageSpec, Status), ...]
    """
    return [(spec, spec.status(root, scene)) for spec in ordered_stages()]


def highest_active_order(root, scene):
    """资产当前已有产物的最高阶段顺序号 (含已过期但产物仍在的阶段)

    root 资产根集合
    scene 场景
    返回 整数顺序号, 无任何产物时为 0
    """
    highest = 0
    for spec in ordered_stages():
        if spec.status(root, scene).state != NONE:
            highest = spec.order
    return highest


def _values_equal(left, right):
    """比较面板值与配方值是否一致, 浮点数留 1e-6 容差

    left 面板当前值
    right 配方保存值
    返回 一致为真
    """
    if isinstance(left, float) and isinstance(right, int | float):
        return abs(left - float(right)) <= 1e-6
    if isinstance(left, tuple | list) and isinstance(right, tuple | list):
        return len(left) == len(right) and all(
            _values_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    return left == right


def recipe_differs(context, root, stage_id):
    """当前场景面板参数与资产上该阶段已生效配方是否存在差异

    context Blender 上下文
    root 资产根集合
    stage_id 阶段标识
    返回 不同为真; 没有配方或阶段未注册时为假
    """
    spec = STAGES.get(stage_id)
    if spec is None:
        return False
    saved = asset.recipe_of(root, stage_id)
    if saved is None:
        return False
    current = spec.schema.read(scene_settings(context, spec.tool_id))
    return any(
        not _values_equal(value, saved[key]) for key, value in current.items() if key in saved
    )


def load_recipe(context, root, stage_id):
    """把资产上某个阶段已生效的配方写回对应工具的场景面板

    context Blender 上下文
    root 资产根集合
    stage_id 阶段标识
    返回 资产根集合名称
    """
    asset.validate([root])
    spec = stage_spec(stage_id)
    saved = asset.recipe_of(root, stage_id)
    if saved is None:
        raise PipelineError(NO_RECIPE_MESSAGE, name=root.name)
    values = {key: saved[key] for key in spec.schema.specs if key in saved}
    spec.schema.write(scene_settings(context, spec.tool_id), values)
    return root.name


def rollback_unlocked(context, roots, target_stage):
    """内部无锁级联回退, 供持锁长任务与原地重切调用

    target_stage 为 STAGE_SOURCE 时按 export -> rig -> simulation -> physics -> fracture 全部清理,
    恢复源物体原始可见性并选中源物体;
    为其他阶段时只清理 order > target_order 的全部下游阶段
    context Blender 上下文
    roots 资产根集合序列
    target_stage 目标阶段标识
    返回 RollbackResult
    """
    roots = list(roots)
    asset.validate(roots)
    cutoff = stage_order(target_stage)
    # 提前记录全部真实源物体 (兼容单源与多物体 PARTS), 彻底拆除资产后用于恢复选择
    sources = []
    seen = set()
    for root in roots:
        for src in asset.source_objects_of(root):
            if src.name not in seen:
                seen.add(src.name)
                sources.append(src)
    cleared = []
    # 从高阶到低阶严格逆序清理, 避免下游失去前置依赖或残留孤立引用
    for spec in reversed(ordered_stages()):
        if spec.order <= cutoff:
            continue
        active = any(spec.status(root, context.scene).state != NONE for root in roots)
        # 尚无产物的阶段跳过清理; 回到 STAGE_SOURCE 时即使碎块已被手动删空也要拆掉根集合
        if not active and spec.stage_id != STAGE_FRACTURE:
            continue
        removed = spec.clear(context, roots)
        if active or removed:
            cleared.append(spec.stage_id)
    restored = ()
    if target_stage == STAGE_SOURCE:
        visible = [src for src in sources if src.name in context.view_layer.objects]
        if visible:
            restore_selection(context, visible, visible[0])
        restored = tuple(sources)
    return RollbackResult(target_stage, tuple(cleared), restored)


def rollback_to(context, roots, target_stage):
    """按阶段顺序逆序级联回退到指定目标阶段

    context Blender 上下文
    roots 资产根集合序列
    target_stage 目标阶段标识
    返回 RollbackResult
    """
    busy.ensure_idle()
    return rollback_unlocked(context, roots, target_stage)


def revert_to_source(context, roots):
    """一键把破碎资产还原到未切割的源物体状态 (保留阶段配方在源物体上以便重跑)

    context Blender 上下文
    roots 资产根集合序列
    返回 RollbackResult
    """
    return rollback_to(context, roots, STAGE_SOURCE)


def _collect_purge_targets(objects):
    """收集待彻底清除的资产根集合与关联源物体 (各自按名称去重)"""
    roots, sources = {}, {}
    index = asset.roots_by_id()
    for obj in objects:
        if obj is None:
            continue
        asset_id = shards.asset_of(obj)
        if asset_id is not None:
            matched = index.get(asset_id, [])
            if matched:
                roots[matched[0].name] = matched[0]
            continue
        for items in index.values():
            for owner in items:
                if obj in asset.source_objects_of(owner):
                    roots[owner.name] = owner
        sources[obj.name] = obj
    for root in roots.values():
        for src in asset.source_objects_of(root):
            sources[src.name] = src
    return list(roots.values()), list(sources.values())


def purge_source_data(context, objects):
    """彻底清除选中对象关联的破碎资产与源物体上保存的全部插件配方

    objects 选中的物体序列 (可以是碎块, 也可以是已还原的源物体)
    返回 (拆除的资产数, 清理的源物体数)
    """
    busy.ensure_idle()
    roots, sources = _collect_purge_targets(objects)
    if roots:
        rollback_unlocked(context, roots, STAGE_SOURCE)
    cleaned = 0
    for src in sources:
        if asset.all_recipes(src):
            asset.clear_recipes(src)
            cleaned += 1
    return len(roots), cleaned


def _saved_recipe(spec, saved, fallback):
    """过滤历史配方里已废弃的旧字段, 避免旧 blend 文件在管线更新或一键重建时触发参数报错"""
    if not isinstance(saved, dict):
        return fallback
    return {key: saved[key] for key in spec.schema.specs if key in saved}


def _stage_batches(context, roots, spec, use_panel):
    """为阶段构造 (目标列表, 参数字典) 执行批次

    shared_run 为真 (如模拟) 时全部资产合并同一批次协同运行;
    否则按各资产已保存配方分组, 确保多资产各自保持独立材料/绑定配方
    context Blender 上下文
    roots 资产根集合列表
    spec StageSpec
    use_panel 为真时强制读取当前场景面板
    返回 [(资产根列表, 配置字典), ...]
    """
    panel_cfg = spec.schema.read(scene_settings(context, spec.tool_id))
    if use_panel:
        return [(roots, panel_cfg)]
    if spec.shared_run:
        saved = asset.recipe_of(roots[0], spec.stage_id)
        return [(roots, _saved_recipe(spec, saved, panel_cfg))]
    groups = {}
    order = []
    for root in roots:
        saved = asset.recipe_of(root, spec.stage_id)
        cfg = _saved_recipe(spec, saved, panel_cfg)
        key = json.dumps(cfg, sort_keys=True)
        if key not in groups:
            groups[key] = ([], cfg)
            order.append(key)
        groups[key][0].append(root)
    return [groups[key] for key in order]


def _target_order(roots, scene, up_to):
    """计算自动更新需要推进到的目标阶段顺序号

    roots 资产根集合列表
    scene 场景
    up_to 显式目标阶段标识; 为 None 时推进到资产已有产物或配方的最高自动阶段
    返回 整数顺序号
    """
    if up_to is not None:
        return stage_order(up_to)
    auto_max = max((spec.order for spec in ordered_stages() if spec.auto_update), default=0)
    goal = 0
    for root in roots:
        goal = max(goal, min(highest_active_order(root, scene), auto_max))
        # 原地重切之后下游产物已被清, 按已保存配方恢复到上次走过的最高自动阶段
        for stage_id in asset.all_recipes(root):
            spec = STAGES.get(stage_id)
            if spec is not None and spec.auto_update:
                goal = max(goal, spec.order)
    return goal


def _stages_needing_run(roots, scene, goal):
    """筛选出需要执行的阶段列表: 一旦某个阶段为 NONE 或 OUTDATED, 它及之后到 goal 的阶段都要按序运行

    roots 资产根集合列表
    scene 场景
    goal 目标阶段顺序号
    返回 StageSpec 列表
    """
    planned = []
    dirty = False
    for spec in ordered_stages():
        if spec.order > goal:
            break
        if not spec.auto_update and spec.order != goal:
            continue
        needs = dirty or any(spec.status(root, scene).state != CURRENT for root in roots)
        if needs:
            planned.append(spec)
            dirty = True
    return planned


def pending_stages(roots, scene, *, up_to=None):
    """查询一组资产在自动更新时实际需要执行的阶段列表 (只读, 可在界面绘制期调用)

    roots 资产根集合序列
    scene 场景
    up_to 显式目标阶段标识; 为 None 时推进到资产已有产物或配方的最高自动阶段
    返回 StageSpec 列表; 为空表示全部阶段均已最新
    """
    roots = list(roots)
    if not roots or not STAGES:
        return []
    return _stages_needing_run(roots, scene, _target_order(roots, scene, up_to))


def _drive_stage_steps(spec, context, targets, config, done, total):
    """驱动单个阶段的生成器并逐拍透传子步进度, 确保按 Esc 取消时立即关闭子生成器并回滚

    spec StageSpec
    context Blender 上下文
    targets 源物体列表或资产根集合列表
    config 本次使用的参数字典
    done 当前已完成的阶段数
    total 总阶段数
    返回 阶段生成器返回值
    """
    steps = spec.run_steps(context, targets, config)
    try:
        while True:
            try:
                sub = next(steps)
            except StopIteration as stop:
                return stop.value
            yield StageProgress(
                done,
                total,
                spec.stage_id,
                getattr(sub, "done", 0),
                getattr(sub, "total", 0),
            )
    finally:
        steps.close()


def _run_planned(context, roots, planned, *, use_panel, done_offset, total):
    """按阶段顺序依次执行 planned 中的阶段, 透传子阶段进度以便随时取消"""
    executed = []
    for index, spec in enumerate(planned):
        done = done_offset + index
        for batch_roots, config in _stage_batches(context, roots, spec, use_panel):
            yield from _drive_stage_steps(spec, context, batch_roots, config, done, total)
        executed.append(spec.stage_id)
        yield StageProgress(done + 1, total, spec.stage_id)
    return executed


def update_pipeline_steps(context, roots, *, up_to=None, use_panel=False):
    """按顺序自动更新所有过期或未完成的阶段, 生成器逐拍产出 StageProgress

    调用方负责持有运行锁
    context Blender 上下文
    roots 资产根集合序列
    up_to 目标阶段标识; 为 None 时自动更新到资产最高已达/已配阶段 (不含 export)
    use_panel 为真时改用面板当前参数而不是资产保存的配方
    返回 生成器, 返回值是 PipelineUpdateResult
    """
    roots = list(roots)
    asset.validate(roots)
    goal = _target_order(roots, context.scene, up_to)
    planned = _stages_needing_run(roots, context.scene, goal)
    if not planned:
        raise PipelineError(UP_TO_DATE_MESSAGE)
    executed = yield from _run_planned(
        context, roots, planned, use_panel=use_panel, done_offset=0, total=len(planned)
    )
    return PipelineUpdateResult(len(roots), tuple(executed))


def _fracture_batches(context, meshes, saved_by_source, fracture_spec):
    """按各源物体保存的破碎配方分组, 使不同配方的多源物体各自按原配方重建"""
    panel_cfg = fracture_spec.schema.read(scene_settings(context, fracture_spec.tool_id))
    groups = {}
    order = []
    for obj in meshes:
        cfg = _saved_recipe(fracture_spec, saved_by_source[obj].get(STAGE_FRACTURE), panel_cfg)
        key = json.dumps(cfg, sort_keys=True)
        if key not in groups:
            groups[key] = ([], cfg)
            order.append(key)
        groups[key][0].append(obj)
    return [groups[key] for key in order]


def _restore_downstream_recipes(result, saved_by_source):
    """把源物体上保存的下游阶段配方复制回新建资产根集合"""
    for src, root in result.source_to_asset.items():
        for stage_id, values in saved_by_source.get(src, {}).items():
            if stage_id != STAGE_FRACTURE:
                asset.set_recipe(root, stage_id, values)


def rebuild_from_source_steps(context, sources, *, up_to=None):
    """对已还原的源物体按其保存的历史配方从零一键重建整条管线

    调用方负责持有运行锁
    context Blender 上下文
    sources 网格源物体序列
    up_to 显式目标阶段标识; 为 None 时按配方记录的最高自动阶段重建
    返回 生成器, 返回值是 PipelineUpdateResult
    """
    meshes = [obj for obj in sources if obj is not None and obj.type == "MESH"]
    if not meshes:
        raise PipelineError(NO_REBUILD_TARGET_MESSAGE)
    fracture_spec = stage_spec(STAGE_FRACTURE)
    saved_by_source = {obj: asset.all_recipes(obj) for obj in meshes}
    roots = []
    all_shards = []
    seen_roots = set()
    # 按各源物体自己的破碎配方分组执行第 1 阶段
    for batch_meshes, cfg in _fracture_batches(context, meshes, saved_by_source, fracture_spec):
        result = yield from _drive_stage_steps(fracture_spec, context, batch_meshes, cfg, 0, 1)
        _restore_downstream_recipes(result, saved_by_source)
        all_shards.extend(result.shards)
        for root in result.source_to_asset.values():
            if root.name not in seen_roots:
                seen_roots.add(root.name)
                roots.append(root)
    # 重建出碎块后选中新碎块, 避免源物体隐藏后选区落空
    if all_shards:
        restore_selection(context, all_shards, all_shards[0])
    # 按各资产恢复后的配方顺次推进后续自动阶段
    goal = _target_order(roots, context.scene, up_to)
    planned = [spec for spec in _stages_needing_run(roots, context.scene, goal) if spec.order > 1]
    total = 1 + len(planned)
    yield StageProgress(1, total, STAGE_FRACTURE)
    rest_executed = yield from _run_planned(
        context, roots, planned, use_panel=False, done_offset=1, total=total
    )
    return PipelineUpdateResult(len(roots), (STAGE_FRACTURE, *rest_executed))
