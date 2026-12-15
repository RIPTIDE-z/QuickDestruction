"""交互层 - 游戏导出的侧栏面板与导出算子, 接入统一配方同步"""

from typing import ClassVar

from bpy.props import BoolProperty, StringProperty
from bpy.types import Operator, Panel

from ...common import asset, busy
from ...common.status import CURRENT, export_status, rig_status
from ...common.translate import tr, tr_report
from ...framework import pipeline
from ...framework.contract import scene_settings
from ...framework.operators import ToolOperator
from ...framework.ui import (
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
from .api import export_fbx, export_paths, needs_directory
from .constants import ANIM_RANGE_BREAK, ANIM_RANGE_CUSTOM, CONTEXT, TOOL_ID
from .settings import ACTIVE_WHEN, SCHEMA, engine_edited

STATUS_ROWS = 6
MAIN_FIELDS = (
    "directory",
    "file_name",
    "engine",
    "anim_range",
    "break_lead",
    "range_start",
    "range_end",
    "export_final_pose",
)
AXIS_FIELDS = ("axis_forward", "axis_up", "apply_scale", "global_scale")

_param_active = active_rule(ACTIVE_WHEN)


def _visible_export_fields(owner):
    """按动画范围模式筛选需要显示的字段, 隐藏不相关的范围参数"""
    fields = ["directory", "file_name", "engine", "anim_range"]
    if owner.anim_range == ANIM_RANGE_BREAK:
        fields.append("break_lead")
    elif owner.anim_range == ANIM_RANGE_CUSTOM:
        fields.extend(("range_start", "range_end"))
    fields.append("export_final_pose")
    return tuple(fields)


def _draw_export_settings(layout, owner):
    """导出设置: 按范围模式动态隐藏无关字段, 自定义范围非法时即时提示"""
    draw_fields(layout, owner, SCHEMA, _visible_export_fields(owner), _param_active)
    if (
        owner.anim_range == ANIM_RANGE_CUSTOM
        and owner.range_end > 0
        and owner.range_start > owner.range_end
    ):
        layout.label(
            text="Range End must not be before Range Start", text_ctxt=CONTEXT, icon="ERROR"
        )


def _draw_axes(layout, owner):
    """轴向与缩放: 平级折叠子面板, 冲突轴向即时告警, 手动修改引擎预设时提示"""
    draw_fields(layout, owner, SCHEMA, AXIS_FIELDS, _param_active)
    if owner.axis_forward.lstrip("-") == owner.axis_up.lstrip("-"):
        layout.label(
            text="The forward and up axes must lie along different axes",
            text_ctxt=CONTEXT,
            icon="ERROR",
        )
    elif engine_edited(owner):
        layout.label(
            text="Values were edited after choosing the engine", text_ctxt=CONTEXT, icon="INFO"
        )


GROUPS = (
    ParamGroup("Export Settings", MAIN_FIELDS, draw=_draw_export_settings),
    ParamGroup("Axes and Scale", AXIS_FIELDS, draw=_draw_axes, closed=True),
)


class QD_GAME_EXPORT_OT_export(ToolOperator, Operator):
    """把选中资产的绑定导出成 FBX"""

    bl_idname = "qd_game_export.export"
    bl_label = "Export FBX"
    bl_description = "Write the rig of the selected assets to FBX files in the export directory"
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}

    __annotations__ = {
        "overwrite": BoolProperty(
            name="Overwrite",
            description="Replace files that already exist",
            default=False,
            options={"HIDDEN", "SKIP_SAVE"},
        ),
        "directory": StringProperty(
            name="Directory",
            description="Folder to write the FBX files to",
            subtype="DIR_PATH",
            options={"HIDDEN", "SKIP_SAVE"},
        ),
        "filter_folder": BoolProperty(default=True, options={"HIDDEN", "SKIP_SAVE"}),
    }

    def invoke(self, context, event):
        """目录定不下来时先选目录; 目标文件已存在时先弹确认对话框"""
        try:
            roots = asset.resolve(picked_objects(context))
            config = SCHEMA.read(scene_settings(context, TOOL_ID))
            if needs_directory(config):
                context.window_manager.fileselect_add(self)
                return {"RUNNING_MODAL"}
            found = [path for path in export_paths(roots, config) if path.exists()]
        except Exception as error:
            return self.fail(error)
        if not found or self.overwrite:
            return self.execute(context)
        self.overwrite = True
        message = tr(CONTEXT, "{count} files already exist and will be replaced", count=len(found))
        return context.window_manager.invoke_confirm(
            self,
            event,
            title=tr(CONTEXT, "Replace Files"),
            message=message,
            icon="WARNING",
        )

    def run(self, context):
        """逐个导出并报告文件数"""
        roots = asset.resolve(picked_objects(context))
        owner = scene_settings(context, TOOL_ID)
        if self.directory:
            owner.directory = self.directory
        config = SCHEMA.read(owner)
        export_paths(roots, config)
        files = []
        for root in roots:
            files.extend(export_fbx(context, root, config, self.overwrite))
        directory = files[0].parent if files else ""
        return tr_report(
            CONTEXT,
            "Exported {count} files to {directory}",
            count=len(files),
            directory=directory,
        )


def _draw_statuses(layout, context, roots):
    """绑定与导出状态; 单个资产时调用通用配方同步提示, 多资产超过阈值时折叠汇总"""
    if len(roots) == 1:
        root = roots[0]
        draw_stage_status(layout, tr(CONTEXT, "Rig"), rig_status(root, context.scene))
        draw_stage_status(layout, tr(CONTEXT, "Export"), export_status(root))
        draw_recipe_sync(layout, context, root, pipeline.STAGE_EXPORT)
        return
    if len(roots) <= STATUS_ROWS:
        for root in roots:
            draw_stage_status(layout, root.name, export_status(root))
        return
    current = sum(export_status(root).state == CURRENT for root in roots)
    text = tr(
        CONTEXT,
        "{current} of {count} assets have current exports",
        current=current,
        count=len(roots),
    )
    layout.label(text=text, translate=False, icon="INFO")


class QD_GAME_EXPORT_PT_main(ToolPanel, Panel):
    """游戏导出的侧栏主面板 - 资产摘要, 绑定与导出状态, 导出按钮; 参数在子面板里"""

    bl_label = "Game Export"
    bl_description = "Export the rigs built in the Rig panel as FBX files for game engines"
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"DEFAULT_CLOSED"}
    tool_id = TOOL_ID

    def draw(self, context):
        """资产与状态在上, 导出按钮突出"""
        layout = self.layout
        roots = draw_assets(layout, context)
        if roots:
            _draw_statuses(layout, context, roots)
        draw_busy_notice(layout)
        can_export = bool(roots) and all(
            rig_status(r, context.scene).state == CURRENT for r in roots
        )
        primary_button(
            layout, QD_GAME_EXPORT_OT_export.bl_idname, "EXPORT", can_export and not busy.busy()
        )


SUBPANELS = parameter_panels(QD_GAME_EXPORT_PT_main, SCHEMA, (), GROUPS, _param_active)
