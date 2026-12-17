"""交互层 - 模拟烘焙的侧栏面板与算子; 复位通过统一管线级联清理下游绑定与导出"""

from typing import ClassVar

import bpy
from bpy.app.handlers import persistent
from bpy.types import Operator, Panel

from ...common import asset, busy, shards
from ...common.status import (
    CURRENT,
    drivers_signature,
    physics_status,
    scene_signature,
    simulation_status,
)
from ...common.translate import tr, tr_report
from ...framework import pipeline
from ...framework.contract import scene_settings
from ...framework.longtask import LongTaskOperator
from ...framework.operators import ToolOperator
from ...framework.ui import (
    Expand,
    ParamGroup,
    ToolPanel,
    active_rule,
    draw_assets,
    draw_busy_notice,
    draw_fields,
    draw_recipe_sync,
    draw_stage_status,
    parameter_panels,
    picked_objects,
    primary_button,
)
from .api import add_ground, bake_steps
from .constants import CONTEXT, SUBSTEP_LIMIT, TOOL_ID
from .core.session import suggestion
from .settings import ACTIVE_WHEN, FINAL, SCHEMA, frame_range

STATUS_ROWS = 6
FRAME_RANGE_FIELDS = ("use_scene_range", "frame_start", "frame_end")


def _draw_frame_range(layout, owner, context):
    """帧范围子面板: 跟随场景时显示当前场景帧范围, 自定义非法范围时即时提示"""
    draw_fields(layout, owner, SCHEMA, FRAME_RANGE_FIELDS, _param_active)
    if owner.use_scene_range:
        scene = context.scene
        text = tr(
            CONTEXT,
            "Scene range: {start} to {end}",
            start=scene.frame_start,
            end=scene.frame_end,
        )
        layout.label(text=text, translate=False, icon="INFO")
    elif owner.frame_end <= owner.frame_start:
        layout.label(text="End Frame must be after Start Frame", text_ctxt=CONTEXT, icon="ERROR")


GROUPS = (
    ParamGroup("Frame Range", FRAME_RANGE_FIELDS, draw_context=_draw_frame_range),
    ParamGroup(
        "Solver",
        (Expand("quality"), "substeps", "solver_iterations", "time_scale"),
        closed=True,
    ),
)

_param_active = active_rule(ACTIVE_WHEN)


def _report_text(result):
    """烘焙完成的报告: 帧数, 碎块数, 耗时与动过的块数"""
    text = tr_report(
        CONTEXT,
        "Baked {frames} frames for {count} shards in {seconds:.1f} s; {moved} of them moved",
        frames=result.frames,
        count=result.shards,
        seconds=result.seconds,
        moved=result.moved,
    )
    if result.clamped:
        text += " " + tr_report(
            CONTEXT,
            "({count} start frames were moved to the frame after Start Frame)",
            count=result.clamped,
        )
    if result.raised:
        text += " " + tr_report(
            CONTEXT, "(Substeps raised to {count} for final quality)", count=result.substeps
        )
    if result.capped:
        text += " " + tr_report(
            CONTEXT,
            "(The suggested substeps are above the limit of {count}; fast shards may still "
            "pass through thin ones)",
            count=SUBSTEP_LIMIT,
        )
    if result.blocked:
        text += " " + tr_report(
            CONTEXT,
            "({count} starts were held back by frozen or fixed bodies; Sleeping lets impacts pass on)",
            count=result.blocked,
        )
    return text


class QD_SIMULATION_OT_bake(LongTaskOperator, Operator):
    """把选中的资产放在一起模拟, 逐帧烘焙成关键帧"""

    bl_idname = "qd_simulation.bake"
    bl_label = "Bake Simulation"
    bl_description = (
        "Simulate the selected assets together and bake their motion into keyframes; "
        "press Esc to cancel and restore the scene"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}
    task_tag = "simulation"

    def begin(self, context):
        """读完选中的资产与面板参数, 返回烘焙的生成器"""
        roots = asset.resolve(picked_objects(context))
        data = SCHEMA.read(scene_settings(context, TOOL_ID))
        return bake_steps(context, roots, data)

    def report_text(self, result):
        """烘焙完成的报告"""
        return _report_text(result)

    def progress_text(self, progress):
        """状态栏的进度文字"""
        return tr(
            CONTEXT,
            "Baking frame {done} of {total}, press Esc to cancel",
            done=progress.done,
            total=progress.total,
        )

    def cancelled_text(self):
        """取消后的报告"""
        return tr_report(CONTEXT, "Bake cancelled; the scene was restored")


class QD_SIMULATION_OT_reset(ToolOperator, Operator):
    """删除选中资产的模拟成果并级联清理下游绑定, 碎块回到静止姿态"""

    bl_idname = "qd_simulation.reset"
    bl_label = "Reset Simulation"
    bl_description = (
        "Delete the baked motion and downstream rig of the selected assets and put the shards "
        "back to their rest pose"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}

    def run(self, context):
        """通过统一管线回退到物理阶段"""
        roots = asset.resolve(picked_objects(context))
        count = sum(len(asset.shards_of(root)) for root in roots)
        pipeline.rollback_to(context, roots, pipeline.STAGE_PHYSICS)
        return tr_report(CONTEXT, "Reset {count} shards to their rest pose", count=count)


class QD_SIMULATION_OT_add_ground(ToolOperator, Operator):
    """在选中资产的最低点下方添加有厚度的静态刚体地面"""

    bl_idname = "qd_simulation.add_ground"
    bl_label = "Add Ground"
    bl_description = (
        "Add a thick static rigid body ground just below the selected assets, "
        "or fit the existing one to them"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}

    def run(self, context):
        """添加或重新对齐地面并报告顶面高度"""
        result = add_ground(context, asset.resolve(picked_objects(context)))
        if result.created:
            return tr_report(
                CONTEXT, "Added a ground with its top at height {top:.2f}", top=result.top
            )
        return tr_report(CONTEXT, "Moved the ground to height {top:.2f}", top=result.top)


_SUGGESTION = {"key": None, "value": (0, False)}


def clear_cache():
    """清空子步建议缓存, 供切换文件或注销插件时释放旧场景引用"""
    _SUGGESTION["key"] = None
    _SUGGESTION["value"] = (0, False)


@persistent
def _clear_on_load(*_args):
    """打开其他 blend 文件前清空缓存, 防止跨文件命中陈旧子步建议"""
    clear_cache()


def register_cache_hooks():
    """注册文件加载前缓存清理钩子并清空当前缓存"""
    clear_cache()
    if _clear_on_load not in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.append(_clear_on_load)


def unregister_cache_hooks():
    """注销文件加载前缓存清理钩子并释放缓存"""
    if _clear_on_load in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.remove(_clear_on_load)
    clear_cache()


def _suggested(context, roots, owner):
    """选中资产的子步建议值; 只在输入变化后重新计算"""
    revisions = tuple(
        (shards.asset_of(root), (asset.physics_record(root) or {}).get("rev")) for root in roots
    )
    start, end = frame_range(owner, context.scene)
    key = (
        revisions,
        drivers_signature(context.scene),
        scene_signature(context.scene),
        start,
        end,
        owner.time_scale,
    )
    if _SUGGESTION["key"] != key:
        _SUGGESTION["key"] = key
        _SUGGESTION["value"] = suggestion(context, roots, owner)
    return _SUGGESTION["value"]


def _draw_participants(layout, context, roots):
    """这次烘焙会碰到什么: 选中的资产数, 环境刚体数与其他资产数"""
    world = context.scene.rigidbody_world
    if world is None or world.collection is None:
        return
    taking = {shards.asset_of(root) for root in roots}
    environment, others = 0, set()
    for obj in world.collection.objects:
        asset_id = shards.asset_of(obj)
        if asset_id is None:
            environment += 1
        elif asset_id not in taking:
            others.add(asset_id)
    if environment:
        text = tr(
            CONTEXT,
            "{assets} assets and {bodies} other rigid bodies take part",
            assets=len(roots),
            bodies=environment,
        )
    else:
        text = tr(CONTEXT, "{assets} assets take part", assets=len(roots))
    layout.label(text=text, translate=False, icon="OUTLINER_COLLECTION")
    if others:
        text = tr(
            CONTEXT,
            "{count} other assets are moved out of the rigid body world while baking",
            count=len(others),
        )
        layout.label(text=text, translate=False, icon="INFO")


def _draw_suggestion(layout, context, roots):
    """子步建议: 比设定值高时提示"""
    owner = scene_settings(context, TOOL_ID)
    wanted, capped = _suggested(context, roots, owner)
    if wanted <= owner.substeps:
        return
    text = tr(CONTEXT, "Suggested substeps: {count}", count=wanted)
    layout.label(text=text, translate=False, icon="ERROR" if capped else "INFO")
    if owner.quality != FINAL:
        layout.label(text="Set Quality to Final to use it", text_ctxt=CONTEXT)


def _draw_statuses(layout, context, roots):
    """逐个资产画出模拟状态; 单个资产时调用通用配方同步提示"""
    statuses = [simulation_status(root, context.scene) for root in roots]
    if len(roots) == 1:
        draw_stage_status(layout, tr(CONTEXT, "Status"), statuses[0])
        draw_recipe_sync(layout, context, roots[0], pipeline.STAGE_SIMULATION)
    elif len(roots) <= STATUS_ROWS:
        for root, status in zip(roots, statuses, strict=True):
            draw_stage_status(layout, root.name, status)
    else:
        current = sum(status.state == CURRENT for status in statuses)
        text = tr(
            CONTEXT,
            "{current} of {count} assets have current simulations",
            current=current,
            count=len(roots),
        )
        layout.label(text=text, translate=False, icon="INFO")


class QD_SIMULATION_PT_main(ToolPanel, Panel):
    """模拟烘焙的侧栏主面板 - 资产摘要, 状态, 烘焙与复位按钮; 参数在子面板里"""

    bl_label = "Simulation"
    bl_description = "Simulate fractured assets with their drivers and bake the motion"
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"DEFAULT_CLOSED"}
    tool_id = TOOL_ID

    def draw(self, context):
        """资产与状态在上, 然后是添加地面, 加高的烘焙按钮与复位"""
        layout = self.layout
        roots = draw_assets(layout, context)
        if roots:
            _draw_statuses(layout, context, roots)
            _draw_participants(layout, context, roots)
            _draw_suggestion(layout, context, roots)
        draw_busy_notice(layout, "simulation", tr(CONTEXT, "Baking, press Esc to cancel"))
        idle = not busy.busy()
        # 添加地面只需已有物理记录; 烘焙要求前置物理处于 CURRENT, 与会话校验保持一致
        has_physics = bool(roots) and all(asset.physics_record(r) is not None for r in roots)
        can_bake = bool(roots) and all(
            physics_status(r, context.scene).state == CURRENT for r in roots
        )
        has_sim = any(
            asset.sim_record(r) is not None or asset.sim_action(r) is not None for r in roots
        )
        row = layout.row()
        row.enabled = has_physics and idle
        row.operator(QD_SIMULATION_OT_add_ground.bl_idname, icon="MESH_PLANE")
        primary_button(
            layout, QD_SIMULATION_OT_bake.bl_idname, "RENDER_ANIMATION", can_bake and idle
        )
        row = layout.row()
        row.enabled = has_sim and idle
        row.operator(QD_SIMULATION_OT_reset.bl_idname, icon="LOOP_BACK")


SUBPANELS = parameter_panels(QD_SIMULATION_PT_main, SCHEMA, (), GROUPS, _param_active)
