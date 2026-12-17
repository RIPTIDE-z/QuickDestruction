"""交互层 - 物理设置的侧栏面板, 参数子面板与算子; 移除物理通过统一管线级联清理下游"""

from typing import ClassVar

from bpy.types import Operator, Panel

from ...common import asset, busy, shards
from ...common.blender_context import select_only
from ...common.status import CURRENT, physics_status
from ...common.translate import tr, tr_report
from ...framework import pipeline
from ...framework.contract import scene_settings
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
    insert_panel,
    parameter_panels,
    picked_objects,
    primary_button,
    selected_assets,
)
from .api import (
    apply_physics,
    clear_pinned,
    pin_shards,
    pinned_shards,
    reset_rest,
    unpin_shards,
)
from .constants import CONTEXT, TOOL_ID
from .settings import ACTIVE_WHEN, SCHEMA, material_edited

STATUS_ROWS = 6
_param_active = active_rule(ACTIVE_WHEN)

MATERIAL_ROWS = (
    "material",
    "density",
    "friction",
    "restitution",
    "linear_damping",
    "angular_damping",
    "resistance",
)


def _draw_material(layout, owner):
    """材料子面板: 材料下拉与各物理量; 选择材料后又手动改过数值时提示"""
    draw_fields(layout, owner, SCHEMA, MATERIAL_ROWS, _param_active)
    if material_edited(owner):
        layout.label(
            text="Values were edited after choosing the material", text_ctxt=CONTEXT, icon="INFO"
        )


GROUPS = (
    ParamGroup("Material", MATERIAL_ROWS, draw=_draw_material),
    ParamGroup(
        "Before Impact", (Expand("activation", labeled=False), "use_anchor_bottom", "anchor_height")
    ),
    ParamGroup("Collision", ("collision_shape", Expand("margin_mode"), "margin"), closed=True),
)


class QD_PHYSICS_OT_apply(ToolOperator, Operator):
    """按侧栏参数为选中的资产应用物理"""

    bl_idname = "qd_physics.apply"
    bl_label = "Apply Physics"
    bl_description = (
        "Give every shard of the selected assets a rigid body with the material below, "
        "move each origin to its center of mass and remember the rest pose"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}

    def run(self, context):
        """读取场景参数并应用, 报告碎块数与总质量"""
        roots = asset.resolve(picked_objects(context))
        data = SCHEMA.read(scene_settings(context, TOOL_ID))
        result = apply_physics(context, roots, data)
        message = tr_report(
            CONTEXT,
            "Applied physics to {count} shards, total mass {mass:.1f} kg",
            count=result.shards,
            mass=result.mass,
        )
        if result.open_meshes:
            message += " " + tr_report(
                CONTEXT,
                "({count} open shards used their convex hull volume)",
                count=result.open_meshes,
            )
        return message


class QD_PHYSICS_OT_remove(ToolOperator, Operator):
    """无损移除选中资产的物理设置并级联清理下游模拟与绑定"""

    bl_idname = "qd_physics.remove"
    bl_label = "Remove Physics"
    bl_description = (
        "Remove rigid bodies, restore shard origins and clear downstream simulation and rig "
        "results of the selected assets"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}

    def run(self, context):
        """通过统一管线回退到破碎阶段 (逆序清理导出, 绑定, 模拟与物理)"""
        roots = asset.resolve(picked_objects(context))
        count = sum(len(asset.shards_of(root)) for root in roots)
        pipeline.rollback_to(context, roots, pipeline.STAGE_FRACTURE)
        return tr_report(CONTEXT, "Removed physics from {count} shards", count=count)


class QD_PHYSICS_OT_reset_rest(ToolOperator, Operator):
    """把碎块当前的位置记为新的静止姿态"""

    bl_idname = "qd_physics.reset_rest"
    bl_label = "Set Rest Pose"
    bl_description = (
        "Remember where the shards are now as their rest pose, for example after moving "
        "some of them by hand; only allowed before simulating"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}

    def run(self, context):
        """重设静止姿态并报告碎块数"""
        count = reset_rest(context, asset.resolve(picked_objects(context)))
        return tr_report(CONTEXT, "Rest pose updated for {count} shards", count=count)


class QD_PHYSICS_OT_pin(ToolOperator, Operator):
    """把选中的碎块设为手动固定, 模拟时始终不动"""

    bl_idname = "qd_physics.pin"
    bl_label = "Pin Selected"
    bl_description = (
        "Fix the selected shards in place so they never move during simulation while still "
        "colliding with other shards"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}

    def run(self, context):
        """固定选中的碎块并报告块数"""
        count = pin_shards(picked_objects(context))
        return tr_report(CONTEXT, "Pinned {count} shards", count=count)


class QD_PHYSICS_OT_unpin(ToolOperator, Operator):
    """取消选中碎块的手动固定状态"""

    bl_idname = "qd_physics.unpin"
    bl_label = "Unpin Selected"
    bl_description = "Let the selected shards follow the asset's Before Impact behavior again"
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}

    def run(self, context):
        """取消选中碎块的固定并报告块数"""
        count = unpin_shards(picked_objects(context))
        if not count:
            return tr_report(CONTEXT, "None of the selected shards are pinned")
        return tr_report(CONTEXT, "Unpinned {count} shards", count=count)


class QD_PHYSICS_OT_select_pinned(ToolOperator, Operator):
    """选中当前资产里全部已手动固定的碎块"""

    bl_idname = "qd_physics.select_pinned"
    bl_label = "Select Pinned"
    bl_description = "Select all manually pinned shards of the selected assets"
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}

    def run(self, context):
        """选中已固定碎块; 没有时不改动选择"""
        found = pinned_shards(asset.resolve(picked_objects(context)))
        if not found:
            return tr_report(CONTEXT, "No shards are pinned")
        select_only(context, found, found[0])
        return tr_report(CONTEXT, "Selected {count} pinned shards", count=len(found))


class QD_PHYSICS_OT_clear_pinned(ToolOperator, Operator):
    """清除当前资产里全部碎块的手动固定状态"""

    bl_idname = "qd_physics.clear_pinned"
    bl_label = "Clear Pinned"
    bl_description = "Unpin every manually pinned shard of the selected assets"
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}

    def run(self, context):
        """清除固定标记并报告块数"""
        count = clear_pinned(asset.resolve(picked_objects(context)))
        if not count:
            return tr_report(CONTEXT, "No shards are pinned")
        return tr_report(CONTEXT, "Cleared {count} pinned shards", count=count)


def _material_name(identifier):
    """材料枚举项的界面名称"""
    items = SCHEMA.specs["material"][1]["items"]
    return next((name for key, name, _description in items if key == identifier), identifier)


def _mass_text(kilograms):
    """质量的显示文字: 一吨以上用吨, 否则用千克"""
    if kilograms >= 1000.0:
        return tr(CONTEXT, "{value:.1f} t", value=kilograms / 1000.0)
    return tr(CONTEXT, "{value:.1f} kg", value=kilograms)


def _draw_summary(layout, root):
    """已应用物理的资产摘要: 材料与总质量"""
    record = asset.physics_record(root)
    if record is None:
        return
    material = record.get("material")
    text = tr(
        CONTEXT,
        "{material}, {mass}",
        material=tr(CONTEXT, _material_name(material)) if material else tr(CONTEXT, "Custom"),
        mass=_mass_text(record.get("mass", 0.0)),
    )
    layout.label(text=text, translate=False, icon="PHYSICS")
    if record.get("open_meshes"):
        text = tr(
            CONTEXT,
            "{count} shards are not closed; their convex hull volume is used",
            count=record["open_meshes"],
        )
        layout.label(text=text, translate=False, icon="INFO")


def _draw_statuses(layout, context, roots):
    """逐个资产画出物理状态; 单个资产时调用通用配方同步提示"""
    if len(roots) == 1:
        draw_stage_status(layout, tr(CONTEXT, "Status"), physics_status(roots[0], context.scene))
        _draw_summary(layout, roots[0])
        draw_recipe_sync(layout, context, roots[0], pipeline.STAGE_PHYSICS)
        return
    if len(roots) <= STATUS_ROWS:
        for root in roots:
            draw_stage_status(layout, root.name, physics_status(root, context.scene))
        return
    current = sum(physics_status(root, context.scene).state == CURRENT for root in roots)
    text = tr(
        CONTEXT,
        "{current} of {count} assets have current physics",
        current=current,
        count=len(roots),
    )
    layout.label(text=text, translate=False, icon="INFO")


class QD_PHYSICS_PT_main(ToolPanel, Panel):
    """物理设置的侧栏主面板 - 资产摘要, 状态, 应用按钮; 参数在子面板里"""

    bl_label = "Physics"
    bl_description = "Rigid body material and behavior of fractured assets"
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"DEFAULT_CLOSED"}
    tool_id = TOOL_ID

    def draw(self, context):
        """资产与状态在上, 主按钮居中加高, 次要操作并排在下"""
        layout = self.layout
        roots = draw_assets(layout, context)
        if roots:
            _draw_statuses(layout, context, roots)
        draw_busy_notice(layout)
        idle = not busy.busy()
        ready = bool(roots) and idle
        has_physics = any(asset.physics_record(r) is not None for r in roots)
        can_reset_rest = bool(roots) and all(
            asset.physics_record(r) is not None and asset.sim_record(r) is None for r in roots
        )
        primary_button(layout, QD_PHYSICS_OT_apply.bl_idname, "PHYSICS", ready)
        row = layout.row(align=True)
        remove_row = row.row(align=True)
        remove_row.enabled = has_physics and idle
        remove_row.operator(QD_PHYSICS_OT_remove.bl_idname, icon="X")
        rest_row = row.row(align=True)
        rest_row.enabled = can_reset_rest and idle
        rest_row.operator(QD_PHYSICS_OT_reset_rest.bl_idname, icon="ARMATURE_DATA")


def _pinned_count(roots):
    """统计一组资产里已手动固定的碎块数"""
    try:
        return len(pinned_shards(roots))
    except asset.AssetError:
        return 0


class QD_PHYSICS_PT_pinned(ToolPanel, Panel):
    """手动固定碎块 - 选中哪些碎块就把哪些碎块钉在原地, 模拟时始终不动但参与碰撞"""

    bl_label = "Pinned Shards"
    bl_description = "Keep chosen shards fixed in place during simulation"
    bl_translation_context = CONTEXT
    bl_parent_id = "QD_PHYSICS_PT_main"

    def draw(self, context):
        """显示已固定块数, 提供固定, 取消固定, 选中已固定与清除按钮"""
        layout = self.layout
        roots, _reason = selected_assets(context)
        count = _pinned_count(roots) if roots else 0
        if not roots:
            layout.label(text="Select shards to pin them in place", text_ctxt=CONTEXT, icon="INFO")
        elif count:
            text = tr(CONTEXT, "{count} shards pinned", count=count)
            layout.label(text=text, translate=False, icon="PINNED")
        else:
            layout.label(text="No shards pinned", text_ctxt=CONTEXT, icon="UNPINNED")
        idle = not busy.busy()
        # 仅当选中物体中实际包含属于当前目标资产的最终碎块时才启用固定/取消固定, 避免仅选源物体时点击报错
        root_ids = {shards.asset_of(r) for r in roots}
        has_picked_shard = any(
            shards.asset_of(obj) in root_ids and not shards.is_parent(obj)
            for obj in picked_objects(context)
        )
        row = layout.row(align=True)
        pin_row = row.row(align=True)
        pin_row.enabled = bool(roots) and has_picked_shard and idle
        pin_row.operator(QD_PHYSICS_OT_pin.bl_idname, icon="PINNED")
        unpin_row = row.row(align=True)
        unpin_row.enabled = bool(roots) and has_picked_shard and count > 0 and idle
        unpin_row.operator(QD_PHYSICS_OT_unpin.bl_idname, icon="UNPINNED")
        row = layout.row(align=True)
        row.enabled = bool(roots) and count > 0 and idle
        row.operator(QD_PHYSICS_OT_select_pinned.bl_idname, icon="RESTRICT_SELECT_OFF")
        row.operator(QD_PHYSICS_OT_clear_pinned.bl_idname, icon="X")


SUBPANELS = parameter_panels(QD_PHYSICS_PT_main, SCHEMA, (), GROUPS, _param_active)
PANELS = (
    QD_PHYSICS_PT_main,
    *insert_panel(SUBPANELS, QD_PHYSICS_PT_pinned, before="QD_PHYSICS_PT_main_collision"),
)
