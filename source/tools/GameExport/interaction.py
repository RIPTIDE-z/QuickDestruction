"""交互层 - 游戏导出的侧栏面板与导出算子, 接入统一配方同步"""

from typing import ClassVar

from bpy.props import BoolProperty, StringProperty
from bpy.types import Operator, Panel

from ...common import asset, busy
from ...common.status import export_status, rig_status
from ...common.translate import tr, tr_report
from ...framework import pipeline
from ...framework.contract import scene_settings
from ...framework.operators import ToolOperator
from ...framework.ui import (
    ParamGroup,
    ToolPanel,
    active_rule,
    draw_assets,
    draw_fields,
    draw_recipe_sync,
    draw_stage_status,
    parameter_panels,
    picked_objects,
    primary_button,
)
from .api import export_fbx, export_paths, needs_directory
from .constants import CONTEXT, TOOL_ID
from .settings import ACTIVE_WHEN, SCHEMA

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
AXES_ID = "qd_game_export_axes"

_param_active = active_rule(ACTIVE_WHEN)


def _draw_settings(layout, owner):
    """导出设置: 目录, 文件名与引擎在上, 轴向与缩放收进默认收起的折叠区"""
    draw_fields(layout, owner, SCHEMA, MAIN_FIELDS, _param_active)
    header, body = layout.panel(AXES_ID, default_closed=True)
    header.label(text="Axes and Scale", text_ctxt=CONTEXT)
    if body is not None:
        draw_fields(body, owner, SCHEMA, AXIS_FIELDS, _param_active)


GROUPS = (ParamGroup("Export Settings", (*MAIN_FIELDS, *AXIS_FIELDS), draw=_draw_settings),)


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
    """绑定与导出状态; 单个资产时调用通用配方同步提示"""
    if len(roots) == 1:
        root = roots[0]
        draw_stage_status(layout, tr(CONTEXT, "Rig"), rig_status(root, context.scene))
        draw_stage_status(layout, tr(CONTEXT, "Export"), export_status(root))
        draw_recipe_sync(layout, context, root, pipeline.STAGE_EXPORT)
        return
    for root in roots:
        draw_stage_status(layout, root.name, export_status(root))


class QD_GAME_EXPORT_PT_main(ToolPanel, Panel):
    """游戏导出的侧栏主面板 - 资产摘要, 绑定与导出状态, 导出按钮; 参数在子面板里"""

    bl_label = "Game Export"
    bl_description = "Export the rigs built in the Rig panel as FBX files for game engines"
    bl_translation_context = CONTEXT
    tool_id = TOOL_ID

    def draw(self, context):
        """资产与状态在上, 导出按钮突出"""
        layout = self.layout
        roots = draw_assets(layout, context)
        if roots:
            _draw_statuses(layout, context, roots)
        primary_button(
            layout, QD_GAME_EXPORT_OT_export.bl_idname, "EXPORT", bool(roots) and not busy.busy()
        )


SUBPANELS = parameter_panels(QD_GAME_EXPORT_PT_main, SCHEMA, (), GROUPS, _param_active)
