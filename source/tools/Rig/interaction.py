"""交互层 - 绑定构建的侧栏面板与算子; 支持独立清除绑定与统一配方同步"""

from typing import ClassVar

import bpy
from bpy.app.handlers import persistent
from bpy.types import Operator, Panel

from ...common import asset, busy
from ...common.status import CURRENT, rig_status, simulation_status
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
from .api import build_rig_steps, check
from .constants import CONTEXT, TOOL_ID
from .core.check import ERROR, issue_text
from .settings import ACTIVE_WHEN, SCHEMA, SWAP

STATUS_ROWS = 6
ISSUE_ROWS = 5
COMMON_MAIN_FIELDS = (Expand("rig_mode"), "bind_still", "merge_anchored")
SWAP_FIELDS = ("hidden_scale", "idle_length", "intact_hide_frame", "shards_show_frame")
MAIN_FIELDS = (*COMMON_MAIN_FIELDS, *SWAP_FIELDS)
DETAIL_GROUPS = (
    ("static_distance", "static_angle"),
    ("max_bones_per_mesh", "max_bones_total"),
    (Expand("interior_uv"), "interior_uv_scale"),
    ("ascii_names",),
)

_ISSUES = {}
_param_active = active_rule(ACTIVE_WHEN)


def clear_cache():
    """清空检查结果缓存, 供切换文件或注销插件时释放旧数据"""
    _ISSUES.clear()


@persistent
def _clear_on_load(*_args):
    """打开其他 blend 文件前清空绑定检查结果, 避免残留跨文件旧问题"""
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


def _draw_main_settings(layout, owner):
    """绑定设置: 原物体切换专属字段仅在原物体切换模式下显示, 避免默认模式大片灰区"""
    fields = MAIN_FIELDS if owner.rig_mode == SWAP else COMMON_MAIN_FIELDS
    draw_fields(layout, owner, SCHEMA, fields, _param_active)


def _draw_details(layout, owner):
    """详细设置: 平级折叠子面板, 按用途分组留空"""
    for index, group in enumerate(DETAIL_GROUPS):
        if index:
            layout.separator()
        draw_fields(layout, owner, SCHEMA, group, _param_active)


GROUPS = (
    ParamGroup("Rig Settings", MAIN_FIELDS, draw=_draw_main_settings),
    ParamGroup(
        "Details",
        tuple(item for group in DETAIL_GROUPS for item in group),
        draw=_draw_details,
        closed=True,
    ),
)


def _rig_id(root):
    """资产当前绑定的标识"""
    record = asset.rig_record(root)
    return None if record is None else record.get("id")


def _remember(root, issues):
    """缓存一个资产当前绑定的检查结果"""
    rig_id = _rig_id(root)
    if rig_id is not None:
        _ISSUES[rig_id] = issues


def _issue_summary(issues):
    """检查结果的汇总文字: 错误数与警告数"""
    errors = sum(issue.level == ERROR for issue in issues)
    return tr_report(
        CONTEXT,
        "{errors} errors, {warnings} warnings",
        errors=errors,
        warnings=len(issues) - errors,
    )


def _build_report(results):
    """构建完成的报告"""
    bones = sum(result.bones for result in results)
    seconds = sum(result.seconds for result in results)
    issues = tuple(issue for result in results for issue in result.issues)
    return tr_report(
        CONTEXT,
        "Built {count} rigs with {bones} bones in {seconds:.1f} s; {summary}",
        count=len(results),
        bones=bones,
        seconds=seconds,
        summary=_issue_summary(issues),
    )


class QD_RIG_OT_build(LongTaskOperator, Operator):
    """为选中的资产构建骨架与蒙皮网格"""

    bl_idname = "qd_rig.build"
    bl_label = "Build Rig"
    bl_description = (
        "Build a skeleton and skinned meshes from the baked simulation of the selected "
        "assets; press Esc to cancel and restore the scene"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}
    task_tag = "rig"

    def begin(self, context):
        """读完选中的资产与面板参数, 返回构建的生成器"""
        roots = asset.resolve(picked_objects(context))
        data = SCHEMA.read(scene_settings(context, TOOL_ID))
        return build_rig_steps(context, roots, data)

    def report_text(self, result):
        """构建完成的报告; 顺便缓存各资产的检查结果"""
        for item in result:
            _ISSUES[item.rig_id] = item.issues
        return _build_report(result)

    def progress_text(self, progress):
        """状态栏的进度文字"""
        return tr(
            CONTEXT,
            "Building rig, stage {done} of {total}, press Esc to cancel",
            done=progress.done,
            total=progress.total,
        )

    def cancelled_text(self):
        """取消后的报告"""
        return tr_report(CONTEXT, "Build cancelled; the scene was restored")


class QD_RIG_OT_clear(ToolOperator, Operator):
    """删除选中资产的绑定导出集合与绑定记录, 保留模拟成果与碎块"""

    bl_idname = "qd_rig.clear"
    bl_label = "Clear Rig"
    bl_description = (
        "Remove the built skeleton, skinned meshes and export records of the selected assets "
        "while keeping the baked simulation"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}

    def run(self, context):
        """经由统一管线回退到模拟阶段"""
        roots = asset.resolve(picked_objects(context))
        pipeline.rollback_to(context, roots, pipeline.STAGE_SIMULATION)
        return tr_report(CONTEXT, "Cleared rigs for {count} assets", count=len(roots))


class QD_RIG_OT_check(ToolOperator, Operator):
    """检查选中资产的绑定"""

    bl_idname = "qd_rig.check"
    bl_label = "Check Rig"
    bl_description = "Check that the rig matches the shards frame by frame and fits the bone limits"
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"INTERNAL"}

    def run(self, context):
        """检查每个资产并缓存结果, 报告问题汇总"""
        roots = asset.resolve(picked_objects(context))
        config = SCHEMA.read(scene_settings(context, TOOL_ID))
        found = []
        for root in roots:
            issues = check(context, root, config)
            _remember(root, issues)
            found.extend(issues)
        return tr_report(
            CONTEXT,
            "Checked {count} rigs: {summary}",
            count=len(roots),
            summary=_issue_summary(found),
        )


def _draw_summary(layout, root):
    """单个资产的上次构建摘要"""
    record = asset.rig_record(root)
    if record is None:
        return
    text = tr(
        CONTEXT,
        "{armatures} skeletons, {meshes} meshes, {bones} bones, {static} still shards",
        armatures=record["armatures"],
        meshes=record["meshes"],
        bones=record["bones"],
        static=record["static"],
    )
    layout.label(text=text, translate=False, icon="ARMATURE_DATA")
    merged = record.get("merged")
    if merged:
        text = tr(
            CONTEXT, "{count} anchored shards merged into one piece", count=len(merged["shards"])
        )
        layout.label(text=text, translate=False, icon="AUTOMERGE_ON")
    if record.get("idle_length") is not None:
        text = tr(
            CONTEXT,
            "Idle {length} frames; destruction: intact hides at {hide}, shards show at {show}",
            length=record["idle_length"],
            hide=record["hide_frame"],
            show=record["show_frame"],
        )
        layout.label(text=text, translate=False, icon="MOD_EXPLODE")


def _draw_issues(layout, root):
    """单个资产当前绑定上一次检查的问题"""
    issues = _ISSUES.get(_rig_id(root))
    if issues is None:
        return
    if not issues:
        layout.label(text="No problems found", text_ctxt=CONTEXT, icon="CHECKMARK")
        return
    for issue in issues[:ISSUE_ROWS]:
        icon = "ERROR" if issue.level == ERROR else "INFO"
        layout.label(text=issue_text(issue), translate=False, icon=icon)
    if len(issues) > ISSUE_ROWS:
        text = tr(CONTEXT, "{count} more problems", count=len(issues) - ISSUE_ROWS)
        layout.label(text=text, translate=False)


def _draw_statuses(layout, context, roots):
    """绑定状态; 单个资产时调用通用配方同步提示"""
    scene = context.scene
    if len(roots) == 1:
        root = roots[0]
        draw_stage_status(layout, tr(CONTEXT, "Rig"), rig_status(root, scene))
        _draw_summary(layout, root)
        _draw_issues(layout, root)
        draw_recipe_sync(layout, context, root, pipeline.STAGE_RIG)
        return
    if len(roots) <= STATUS_ROWS:
        for root in roots:
            draw_stage_status(layout, root.name, rig_status(root, scene))
        return
    current = sum(rig_status(root, scene).state == CURRENT for root in roots)
    text = tr(
        CONTEXT,
        "{current} of {count} assets have current rigs",
        current=current,
        count=len(roots),
    )
    layout.label(text=text, translate=False, icon="INFO")


class QD_RIG_PT_main(ToolPanel, Panel):
    """绑定构建的侧栏主面板 - 资产摘要, 状态, 构建, 检查与清除按钮"""

    bl_label = "Rigging"
    bl_description = "Build a skeleton and skinned meshes from the baked simulation"
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"DEFAULT_CLOSED"}
    tool_id = TOOL_ID

    def draw(self, context):
        """资产与状态在上, 构建按钮突出, 检查与清除并排在下"""
        layout = self.layout
        roots = draw_assets(layout, context)
        if roots:
            _draw_statuses(layout, context, roots)
        draw_busy_notice(layout, "rig", tr(CONTEXT, "Building, press Esc to cancel"))
        idle = not busy.busy()
        scene = context.scene
        can_build = bool(roots) and all(simulation_status(r, scene).state == CURRENT for r in roots)
        can_check = bool(roots) and all(asset.rig_record(r) is not None for r in roots)
        has_rig = any(
            asset.rig_record(r) is not None or asset.rig_collection(r) is not None for r in roots
        )
        primary_button(layout, QD_RIG_OT_build.bl_idname, "ARMATURE_DATA", can_build and idle)
        row = layout.row(align=True)
        check_row = row.row(align=True)
        check_row.enabled = can_check and idle
        check_row.operator(QD_RIG_OT_check.bl_idname, icon="CHECKMARK")
        clear_row = row.row(align=True)
        clear_row.enabled = has_rig and idle
        clear_row.operator(QD_RIG_OT_clear.bl_idname, icon="X")


SUBPANELS = parameter_panels(QD_RIG_PT_main, SCHEMA, (), GROUPS, _param_active)
