"""交互层 - 顶部资产管线总览面板, 一键更新/按配方重建, 级联回退菜单与彻底清除算子"""

import json
import sys
from pathlib import Path
from typing import ClassVar

import bpy
from bpy.props import StringProperty
from bpy.types import Menu, Operator, Panel

from ...common import asset, busy
from ...common.translate import tr, tr_report
from ...framework import pipeline
from ...framework.constants import CONTEXT as FRAMEWORK_CONTEXT
from ...framework.longtask import LongTaskOperator
from ...framework.mcp_config import (
    HTTP_HOST,
    HTTP_PORT,
    ensure_http_token,
    http_mcp_config,
    http_start_command,
    http_url,
    mcp_config,
    package_root_for,
    start_command,
    state_path,
    token_path,
)
from ...framework.operators import ToolOperator
from ...framework.ui import (
    ToolPanel,
    draw_busy_notice,
    draw_stage_status,
    picked_objects,
    primary_button,
    selected_assets,
)
from ...mcp_server.service import register_file
from .api import inspect_geometry
from .constants import CONTEXT, TOOL_ID


def _recipe_sources(context):
    """从当前选中物体里找出尚未破碎但保留了历史配方的网格源物体

    context Blender 上下文
    返回 源物体列表
    """
    found = []
    seen = set()
    for obj in picked_objects(context):
        if obj is None or obj.type != "MESH" or obj.name in seen:
            continue
        if asset.all_recipes(obj):
            seen.add(obj.name)
            found.append(obj)
    return found


class QD_PIPELINE_OT_inspect(ToolOperator, Operator):
    """由用户触发求值, 面板绘制时不扫描网格"""

    bl_idname = "qd_pipeline.inspect"
    bl_label = "Inspect Geometry"
    bl_description = "Measure evaluated fragments and report invalid meshes in the selected assets"
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"INTERNAL"}

    def run(self, context):
        """对选中资产运行几何采集并报告有效, 无效碎块与三角形数量"""
        busy.ensure_idle()
        for root, result in inspect_geometry(context, picked_objects(context)):
            metrics = {row["metric"]: row["value"] for row in result["observations"]}
            level = "INFO" if result["verification"] == "passed" else "WARNING"
            self.report(
                {level},
                tr_report(
                    CONTEXT,
                    "{name}: {valid} valid fragments, {invalid} invalid, {triangles} triangles",
                    name=root.name,
                    valid=metrics["valid_fragments"],
                    invalid=metrics["invalid_fragments"],
                    triangles=metrics["triangles"],
                ),
            )


def _mcp_launch_paths():
    """拼出扩展内置 MCP 服务所需的解释器、启动器、工作区和 Blender 路径

    Blender 上下文不参与路径推导
    返回 (Python 路径, launch.py 路径, 工作区目录, Blender 路径)
    """
    root = package_root_for(__file__)
    launch = root / "mcp_server" / "launch.py"
    if not launch.is_file():
        raise FileNotFoundError(str(launch))
    # 作业目录放在当前用户的 Blender 配置目录下, 不依赖当前 blend 文件所在路径
    workspace = bpy.utils.user_resource("CONFIG", path="QuickDestruction/mcp-jobs", create=True)
    return sys.executable, launch, workspace, bpy.app.binary_path


class QD_PIPELINE_OT_copy_mcp_config(ToolOperator, Operator):
    """把可直接粘贴到 MCP 客户端的 JSON 配置复制到剪贴板"""

    bl_idname = "qd_pipeline.copy_mcp_config"
    bl_label = "Copy MCP Config"
    bl_description = (
        "Copy a ready-to-paste configuration for the embedded QuickDestruction MCP server"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"INTERNAL"}

    def run(self, context):
        """生成并复制 MCP 配置 JSON"""
        python, launch, workspace, blender = _mcp_launch_paths()
        context.window_manager.clipboard = mcp_config(python, launch, workspace, blender)
        return tr_report(CONTEXT, "Copied MCP configuration to clipboard")


class QD_PIPELINE_OT_register_mcp_input(ToolOperator, Operator):
    """登记当前已保存的 blend 文件供 MCP 检查, 工具不接收任意路径"""

    bl_idname = "qd_pipeline.register_mcp_input"
    bl_label = "Register Blend for MCP"
    bl_description = (
        "Register the saved current blend file for an MCP client without exposing its path"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"INTERNAL"}

    def run(self, context):
        """把当前已保存的文件写入私有作业区并复制不透明引用"""
        path = Path(bpy.data.filepath)
        if not path.is_file() or path.suffix.lower() != ".blend":
            return tr_report(CONTEXT, "Save the blend file before registering it for MCP")
        _python, _launch, workspace, blender = _mcp_launch_paths()
        entry = register_file(workspace, path, blender)
        context.window_manager.clipboard = json.dumps(entry, ensure_ascii=False)
        return tr_report(CONTEXT, "Copied MCP input reference to clipboard")


class QD_PIPELINE_OT_copy_start_command(ToolOperator, Operator):
    """把可直接粘贴到 PowerShell 运行的 MCP stdio 启动命令复制到剪贴板"""

    bl_idname = "qd_pipeline.copy_start_command"
    bl_label = "Copy Start Command"
    bl_description = (
        "Copy a PowerShell command that starts the embedded QuickDestruction MCP server"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"INTERNAL"}

    def run(self, context):
        """生成并复制 MCP stdio 启动命令"""
        python, launch, workspace, blender = _mcp_launch_paths()
        context.window_manager.clipboard = start_command(python, launch, workspace, blender)
        return tr_report(CONTEXT, "Copied MCP start command to clipboard")


def _http_connection(workspace):
    """读取已有 HTTP 服务状态或生成默认连接参数

    workspace 作业工作区目录
    返回 (URL, token 文件路径, token)
    """
    workspace = Path(workspace)
    state_file = state_path(workspace)
    if state_file.is_file():
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
            url = state["url"]
            token_file = Path(state.get("token_file", token_path(workspace)))
        except (OSError, ValueError, KeyError, TypeError):
            url, token_file = http_url(HTTP_HOST, HTTP_PORT), token_path(workspace)
    else:
        url, token_file = http_url(HTTP_HOST, HTTP_PORT), token_path(workspace)
    token = ensure_http_token(token_file)
    return url, token_file, token


class QD_PIPELINE_OT_copy_http_config(ToolOperator, Operator):
    """把可直接粘贴到支持 HTTP MCP 的客户端配置复制到剪贴板"""

    bl_idname = "qd_pipeline.copy_http_config"
    bl_label = "Copy HTTP MCP Config"
    bl_description = "Copy an HTTP MCP client configuration with the local URL and Bearer token"
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"INTERNAL"}

    def run(self, context):
        """生成并复制 HTTP MCP 配置 JSON, 必要时创建本地 token"""
        _python, _launch, workspace, _blender = _mcp_launch_paths()
        url, _token_file, token = _http_connection(workspace)
        context.window_manager.clipboard = http_mcp_config(url, token)
        return tr_report(CONTEXT, "Copied HTTP MCP configuration to clipboard")


class QD_PIPELINE_OT_copy_http_start_command(ToolOperator, Operator):
    """把启动常驻 HTTP MCP 服务的命令复制到剪贴板"""

    bl_idname = "qd_pipeline.copy_http_start_command"
    bl_label = "Copy HTTP Start Command"
    bl_description = "Copy a PowerShell command that starts the local HTTP MCP service"
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"INTERNAL"}

    def run(self, context):
        """生成并复制 HTTP 服务启动命令"""
        python, launch, workspace, blender = _mcp_launch_paths()
        context.window_manager.clipboard = http_start_command(
            python, launch, workspace, blender, host=HTTP_HOST, port=HTTP_PORT
        )
        return tr_report(CONTEXT, "Copied HTTP start command to clipboard")


class QD_PIPELINE_OT_update(LongTaskOperator, Operator):
    """按资产已保存配方顺序自动更新全部过期阶段, 或对已还原的源物体一键按配方重建"""

    bl_idname = "qd_pipeline.update"
    bl_label = "Update Pipeline"
    bl_description = (
        "Run outdated or pending stages in order using saved recipes, or rebuild selected "
        "source objects from their saved recipes; press Esc to cancel"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}
    task_tag = "pipeline"

    def begin(self, context):
        """选中破碎资产时自动更新过期阶段; 选中带配方的源物体时从源物体按配方重建"""
        roots, _reason = selected_assets(context)
        if roots:
            return pipeline.update_pipeline_steps(context, roots)
        sources = _recipe_sources(context)
        if sources:
            return pipeline.rebuild_from_source_steps(context, sources)
        raise pipeline.PipelineError("Select a fractured asset or a source mesh with saved recipes")

    def report_text(self, result):
        """更新完成后的汇总报告"""
        return tr_report(
            CONTEXT,
            "Updated {assets} assets across {stages} stages",
            assets=result.assets,
            stages=len(result.executed_stages),
        )

    def progress_text(self, progress):
        """状态栏进度提示"""
        return tr(
            CONTEXT,
            "Updating pipeline ({done}/{total}), press Esc to cancel",
            done=progress.done,
            total=progress.total,
        )

    def cancelled_text(self):
        """取消后的报告"""
        return tr_report(CONTEXT, "Pipeline update cancelled; the scene was restored")


class QD_PIPELINE_OT_rollback(ToolOperator, Operator):
    """按阶段顺序逆序级联回退到指定目标阶段"""

    bl_idname = "qd_pipeline.rollback"
    bl_label = "Rollback Stage"
    bl_description = (
        "Cleanly roll back the selected assets to an earlier stage and clear all downstream stages"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}

    __annotations__ = {
        # 回退目标阶段标识: source | fracture | physics | simulation
        "target": StringProperty(
            name="Target Stage",
            description="Pipeline stage to roll back to",
            default=pipeline.STAGE_SOURCE,
            options={"HIDDEN", "SKIP_SAVE"},
        ),
    }

    def run(self, context):
        """解析选中资产并执行级联回退"""
        roots = asset.resolve(picked_objects(context))
        result = pipeline.rollback_to(context, roots, self.target)
        if self.target == pipeline.STAGE_SOURCE:
            return tr_report(
                CONTEXT,
                "Reverted {count} assets to their source objects",
                count=len(roots),
            )
        return tr_report(
            CONTEXT,
            "Rolled back {count} assets, cleared {stages} stages",
            count=len(roots),
            stages=len(result.cleared_stages),
        )


def _rollback_available(roots, target):
    """按选中资产实际已完成的最高阶段判断某个回退目标是否有可清理产物

    roots 资产根集合列表
    target 回退目标阶段标识
    返回 有可清理产物时为真
    """
    if not roots:
        return False
    if target == pipeline.STAGE_SOURCE:
        return True
    has_rig = any(
        asset.rig_record(r) is not None or asset.rig_collection(r) is not None for r in roots
    )
    if target == pipeline.STAGE_SIMULATION:
        return has_rig
    has_sim = has_rig or any(
        asset.sim_record(r) is not None or asset.sim_action(r) is not None for r in roots
    )
    if target == pipeline.STAGE_PHYSICS:
        return has_sim
    return has_sim or any(asset.physics_record(r) is not None for r in roots)


class QD_PIPELINE_MT_rollback(Menu):
    """级联回退目标菜单: 从清除绑定一路到还原源物体, 仅启用有对应产物的目标"""

    bl_idname = "QD_PIPELINE_MT_rollback"
    bl_label = "Rollback To"
    bl_description = "Choose a pipeline stage to roll back to"
    bl_translation_context = CONTEXT

    def draw(self, context):
        """按回退深度由浅到深列出目标阶段, 无对应产物的项置灰禁用"""
        layout = self.layout
        roots, _reason = selected_assets(context)
        items = (
            (
                pipeline.STAGE_SIMULATION,
                tr(CONTEXT, "Clear Rig (Keep Simulation)"),
                "ARMATURE_DATA",
            ),
            (pipeline.STAGE_PHYSICS, tr(CONTEXT, "Reset Simulation (Keep Physics)"), "LOOP_BACK"),
            (pipeline.STAGE_FRACTURE, tr(CONTEXT, "Remove Physics (Keep Shards)"), "PHYSICS"),
            (
                pipeline.STAGE_SOURCE,
                tr(CONTEXT, "Revert to Source (Remove Shards)"),
                "RECOVER_LAST",
            ),
        )
        for target, label, icon in items:
            row = layout.row()
            row.enabled = _rollback_available(roots, target)
            op = row.operator(
                QD_PIPELINE_OT_rollback.bl_idname,
                text=label,
                translate=False,
                icon=icon,
            )
            op.target = target


class QD_PIPELINE_OT_purge(ToolOperator, Operator):
    """彻底拆除选中资产并清除源物体上保存的全部插件配方数据"""

    bl_idname = "qd_pipeline.purge"
    bl_label = "Purge Data"
    bl_description = (
        "Remove all fractured assets and clear saved plugin recipes from their source objects"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}

    def invoke(self, context, event):
        """会同时移除资产并清空历史配方, 交互调用先弹确认框避免误删"""
        return context.window_manager.invoke_confirm(
            self,
            event,
            title=tr(CONTEXT, "Purge Plugin Data"),
            message=tr(
                CONTEXT,
                "Remove selected fractured assets and clear saved plugin recipes from their "
                "source objects?",
            ),
            icon="WARNING",
        )

    def run(self, context):
        """拆除资产并清理源物体配方"""
        removed_assets, cleaned_sources = pipeline.purge_source_data(
            context, picked_objects(context)
        )
        if not removed_assets and not cleaned_sources:
            return tr_report(CONTEXT, "Nothing to purge on the selected objects")
        return tr_report(
            CONTEXT,
            "Purged {assets} assets and {sources} source recipes",
            assets=removed_assets,
            sources=cleaned_sources,
        )


def _stage_title(stage_id, fallback):
    """把阶段标识映射成可被 AST 提取并翻译的显示名"""
    titles = {
        pipeline.STAGE_FRACTURE: tr(CONTEXT, "Fracture"),
        pipeline.STAGE_PHYSICS: tr(CONTEXT, "Physics"),
        pipeline.STAGE_SIMULATION: tr(CONTEXT, "Simulation"),
        pipeline.STAGE_RIG: tr(CONTEXT, "Rig"),
        pipeline.STAGE_EXPORT: tr(CONTEXT, "Export"),
    }
    return titles.get(stage_id, fallback)


def _draw_single_asset(layout, context, root):
    """单个资产的 5 阶段紧凑状态条"""
    box = layout.box()
    for spec, status in pipeline.stage_statuses(root, context.scene):
        draw_stage_status(box, _stage_title(spec.stage_id, spec.label), status)


class QD_PIPELINE_PT_main(ToolPanel, Panel):
    """顶部资产管线总览面板 - 统一查看阶段状态, 一键更新/重建, 级联回退与还原源物体"""

    bl_label = "Destruction Pipeline"
    bl_description = (
        "Overview of all destruction stages with one-click update, cascade rollback and source "
        "restore"
    )
    bl_translation_context = CONTEXT
    tool_id = TOOL_ID

    def draw(self, context):
        """绘制目标摘要, 阶段状态条与统一管线操作按钮"""
        layout = self.layout
        roots, reason = selected_assets(context)
        recipe_sources = [] if roots else _recipe_sources(context)
        running = busy.busy()
        if roots:
            if len(roots) == 1:
                try:
                    count = len(asset.shards_of(roots[0]))
                    title = tr(CONTEXT, "{name}: {count} shards", name=roots[0].name, count=count)
                except asset.AssetError:
                    title = roots[0].name
                layout.label(text=title, translate=False, icon="OUTLINER_COLLECTION")
                _draw_single_asset(layout, context, roots[0])
            else:
                text = tr(CONTEXT, "{count} assets selected", count=len(roots))
                layout.label(text=text, translate=False, icon="OUTLINER_COLLECTION")
                up_to_date = sum(
                    not pipeline.pending_stages([root], context.scene) for root in roots
                )
                summary = tr(
                    CONTEXT,
                    "{up_to_date} of {count} assets are up to date",
                    up_to_date=up_to_date,
                    count=len(roots),
                )
                layout.label(
                    text=summary,
                    translate=False,
                    icon="CHECKMARK" if up_to_date == len(roots) else "INFO",
                )
        elif recipe_sources:
            text = tr(
                CONTEXT,
                "{count} source objects with saved recipes",
                count=len(recipe_sources),
            )
            layout.label(text=text, translate=False, icon="OBJECT_DATA")
        elif reason and reason != tr(FRAMEWORK_CONTEXT, asset.NO_ASSET_MESSAGE):
            layout.label(text=reason, translate=False, icon="ERROR")
        else:
            layout.label(
                text="Select a fractured asset or a source with recipes",
                text_ctxt=CONTEXT,
                icon="INFO",
            )
        draw_busy_notice(layout, "pipeline", tr(CONTEXT, "Task running, press Esc to cancel"))
        has_pending = bool(roots) and bool(pipeline.pending_stages(roots, context.scene))
        can_update = (has_pending or bool(recipe_sources)) and not running
        primary_button(layout, QD_PIPELINE_OT_update.bl_idname, "FILE_REFRESH", can_update)
        row = layout.row(align=True)
        row.enabled = bool(roots) and not running
        row.operator(QD_PIPELINE_OT_inspect.bl_idname, icon="VIEWZOOM")
        row.menu(QD_PIPELINE_MT_rollback.bl_idname, icon="LOOP_BACK")
        revert = row.operator(
            QD_PIPELINE_OT_rollback.bl_idname,
            text="Revert to Source",
            text_ctxt=CONTEXT,
            icon="RECOVER_LAST",
        )
        revert.target = pipeline.STAGE_SOURCE
        row = layout.row()
        row.enabled = bool(roots or recipe_sources) and not running
        row.operator(QD_PIPELINE_OT_purge.bl_idname, icon="TRASH")
        mcp_row = layout.row(align=True)
        mcp_row.operator(QD_PIPELINE_OT_register_mcp_input.bl_idname, icon="FILE_TICK")
        mcp_row.operator(QD_PIPELINE_OT_copy_mcp_config.bl_idname, icon="COPYDOWN")
        mcp_row.operator(QD_PIPELINE_OT_copy_start_command.bl_idname, icon="CONSOLE")
        http_row = layout.row(align=True)
        http_row.operator(QD_PIPELINE_OT_copy_http_config.bl_idname, icon="URL")
        http_row.operator(QD_PIPELINE_OT_copy_http_start_command.bl_idname, icon="PLAY")
