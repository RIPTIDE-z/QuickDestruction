"""交互层 - 网格破碎侧栏面板, 参数子面板, 原地生成/重建, 新建变体与还原源物体算子"""

from typing import ClassVar

import bpy
from bpy.props import BoolProperty
from bpy.types import Operator, Panel

from ...common import asset, busy
from ...common.blender_context import restore_selection
from ...common.translate import tr, tr_report
from ...framework import pipeline
from ...framework.contract import scene_settings
from ...framework.operators import ToolOperator
from ...framework.ui import (
    CheckGrid,
    Expand,
    ParamGroup,
    ToolPanel,
    active_rule,
    draw_fields,
    draw_recipe_sync,
    label_row,
    parameter_panels,
    picked_objects,
    primary_button,
    selected_assets,
)
from .api import (
    convert_parts,
    convert_uv_islands,
    generate_fragments,
    make_asset_unique,
    revert_to_source,
    source_issues,
)
from .constants import CONTEXT, TOOL_ID
from .core.diagnosis import NOT_CLOSED, SELF_INTERSECTING
from .settings import ACTIVE_WHEN, SCHEMA


def _draw_source(layout, owner):
    """切割种子来源子面板"""
    column = layout.column(align=True)
    verts, particles = tr(CONTEXT, "Verts"), tr(CONTEXT, "Particles")
    own = label_row(column, tr(CONTEXT, "Own"), translate=False)
    own.prop_enum(owner, "source", "VERT_OWN", text=verts, translate=False)
    own.prop_enum(owner, "source", "PARTICLE_OWN", text=particles, translate=False)
    children = label_row(column, tr(CONTEXT, "Children"), translate=False)
    children.prop_enum(owner, "source", "VERT_CHILD", text=verts, translate=False)
    children.prop_enum(owner, "source", "PARTICLE_CHILD", text=particles, translate=False)
    annotation = label_row(column, tr(CONTEXT, "Special"), translate=False)
    annotation.prop_enum(owner, "source", "PENCIL", text="Annotation Pencil", text_ctxt=CONTEXT)


UV_FIELDS = ("uv_map", "use_uv_selected", Expand("uv_unsplit"), "strip_uv_scale")
SELECTED_FIELDS = ("use_cut_selected", Expand("cut_unsplit"))


def _draw_selected(layout, owner):
    """切割页的选中部件子面板"""
    draw_fields(layout, owner, SCHEMA, SELECTED_FIELDS, _param_active)
    if owner.use_cut_selected:
        layout.label(text="Uses the faces selected in Edit Mode", text_ctxt=CONTEXT, icon="INFO")


def _draw_uv(layout, owner):
    """按 UV 岛拆分子面板"""
    draw_fields(layout, owner, SCHEMA, UV_FIELDS, _param_active)
    if owner.use_uv_selected:
        layout.label(text="Uses the faces selected in Edit Mode", text_ctxt=CONTEXT, icon="INFO")


def _page(*methods):
    """分组的显示条件: 破碎方式是 methods 之一时显示"""
    return lambda owner: owner.method in methods


GROUPS = (
    ParamGroup("Seed Source", ("source",), draw=_draw_source, show=_page("CUT")),
    ParamGroup(
        "Cut Parameters",
        (
            "first_cut_seeds",
            "recursion_clamp",
            "source_noise",
            "random_seed",
            "margin",
            CheckGrid(("use_fill",)),
        ),
        show=_page("CUT"),
    ),
    ParamGroup(
        "Recursive Shatter",
        (
            "recursion",
            "sub_cut_pieces",
            "recursion_chance",
            "recursion_chance_select",
            "use_keep_parents",
        ),
        show=_page("CUT"),
    ),
    ParamGroup(
        "Selected Parts",
        SELECTED_FIELDS,
        draw=_draw_selected,
        closed=True,
        show=_page("CUT"),
    ),
    ParamGroup("Cell Shape", ("cell_scale",), closed=True, show=_page("CUT")),
    ParamGroup(
        "From UV Islands",
        UV_FIELDS,
        draw=_draw_uv,
        show=_page("UV_ISLANDS"),
    ),
    ParamGroup(
        "Interior & Shards",
        (
            "material_index",
            CheckGrid(("use_smooth_faces", "use_sharp_edges", "use_interior_vgroup")),
            CheckGrid(("use_island_split", "use_recenter")),
        ),
        closed=True,
    ),
    ParamGroup(
        "Output",
        ("collection_name", "hide_source", "shard_suffix", "shard_index_padding"),
        popover=True,
    ),
    ParamGroup(
        "Debug",
        ("use_debug_redraw", "use_debug_points", "use_debug_bool"),
        popover=True,
        show=_page("CUT"),
    ),
)

FIELD_METHODS = {
    "material_index": {"CUT", "PARTS", "UV_ISLANDS"},
    "use_smooth_faces": {"CUT", "UV_ISLANDS"},
    "use_sharp_edges": {"CUT", "UV_ISLANDS"},
    "use_interior_vgroup": {"CUT", "PARTS", "UV_ISLANDS"},
    "use_island_split": {"CUT"},
}

_cut_active = active_rule(ACTIVE_WHEN)


def _param_active(owner, key):
    """字段是否生效"""
    if owner.method not in FIELD_METHODS.get(key, {owner.method}):
        return False
    return owner.method != "CUT" or _cut_active(owner, key)


METHOD_MODES = {"CUT": {"OBJECT"}, "PARTS": {"OBJECT"}, "UV_ISLANDS": {"OBJECT", "EDIT_MESH"}}
SELECTED_CUT_MODES = {"OBJECT", "EDIT_MESH"}


def _modes(owner):
    """当前参数下生成按钮接受的模式"""
    if owner.method == "CUT" and owner.use_cut_selected:
        return SELECTED_CUT_MODES
    return METHOD_MODES[owner.method]


def _can_apply(context, owner):
    """当前模式能执行当前破碎方式且选中了可编辑网格 (或已有破碎资产) 时启用生成按钮"""
    return (
        context.mode in _modes(owner)
        and context.scene is not None
        and any(obj.type == "MESH" for obj in context.selected_editable_objects)
    )


def _leave_edit_mode():
    """编辑模式里的面选择要回到物体模式才写进网格数据"""
    if bpy.context.mode != "EDIT_MESH":
        return False
    bpy.ops.object.mode_set(mode="OBJECT")
    return True


DIALOG_WIDTH = 420
OVERLAP_NAMES_SHOWN = 5


def _overlap_warning(operator, message, overlaps):
    """有互相重叠的碎块时把成功信息升级成警告并列出前几对"""
    if not overlaps:
        return message
    names = ", ".join(f"{a.name} / {b.name}" for a, b in overlaps[:OVERLAP_NAMES_SHOWN])
    if len(overlaps) > OVERLAP_NAMES_SHOWN:
        names += ", ..."
    operator.report(
        {"WARNING"},
        message
        + " "
        + tr_report(
            CONTEXT,
            "{count} pairs of shards overlap and may push each other apart in the "
            "simulation: {names}",
            count=len(overlaps),
            names=names,
        ),
    )
    return None


class QD_MESH_FRACTURE_OT_generate(ToolOperator, Operator):
    """按侧栏参数切割选中的网格 (或原地重建选中资产), 保留源物体并支持撤销"""

    bl_idname = "qd_mesh_fracture.generate"
    bl_label = "Generate Fragments"
    bl_description = (
        "Generate fragments from selected editable meshes, or rebuild an existing asset in "
        "place; source objects are kept and, by default, hidden"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}
    issues: ClassVar[list] = []
    from_edit: ClassVar[bool] = False

    __annotations__ = {
        # 为真时跳过原地替换, 为同一源物体创建一个新的独立变体资产
        "create_variant": BoolProperty(
            name="Create Variant",
            description="Create a new independent fractured asset instead of replacing the existing one",
            default=False,
            options={"HIDDEN", "SKIP_SAVE"},
        ),
    }

    def invoke(self, context, _event):
        """源网格不封闭或自相交时先弹窗说明后果, 由用户决定是否继续"""
        self.from_edit = _leave_edit_mode()
        try:
            found = source_issues(context, context.selected_editable_objects)
        except Exception as error:
            self._back_to_edit()
            return self.fail(error)
        if not found:
            return self.execute(context)
        self.issues = [
            (obj.name, NOT_CLOSED in issues, SELF_INTERSECTING in issues)
            for obj, issues in found.items()
        ]
        return context.window_manager.invoke_props_dialog(
            self,
            width=DIALOG_WIDTH,
            title=tr(CONTEXT, "Source Mesh Problems"),
            confirm_text=tr(CONTEXT, "Cut Anyway"),
            translate=False,
        )

    def _back_to_edit(self):
        """从编辑模式进来的回到编辑模式"""
        if self.from_edit:
            bpy.ops.object.mode_set(mode="EDIT")
            self.from_edit = False

    def cancel(self, _context):
        """在问题提示框里取消时回到原来的模式"""
        self._back_to_edit()

    def draw(self, _context):
        """弹窗内容: 列出有问题的物体, 说明后果与建议"""
        layout = self.layout
        column = layout.column(align=True)
        for name, not_closed, intersecting in self.issues:
            row = column.row()
            row.alignment = "LEFT"
            row.label(text=name, icon="ERROR", translate=False)
            if not_closed:
                row.label(text="Not closed", text_ctxt=CONTEXT)
            if intersecting:
                row.label(text="Self-intersecting", text_ctxt=CONTEXT)
        column = layout.column(align=True)
        column.label(text="Meshes that are not closed have no clear inside:", text_ctxt=CONTEXT)
        column.label(text="shards can have holes or open faces.", text_ctxt=CONTEXT)
        column.label(
            text="Self-intersecting parts can make the cut lose geometry.", text_ctxt=CONTEXT
        )
        column.separator()
        column.label(
            text="Close holes or use Voxel Remesh first for clean results.", text_ctxt=CONTEXT
        )

    def run(self, context):
        """读取场景参数调用阶段 API, 成功后选中本次生成的碎块"""
        self.from_edit = _leave_edit_mode() or self.from_edit
        data = SCHEMA.read(scene_settings(context, TOOL_ID))
        try:
            result = generate_fragments(
                context,
                context.selected_editable_objects,
                data,
                replace_existing=not self.create_variant,
            )
        except Exception:
            self._back_to_edit()
            raise
        restore_selection(context, result.shards, result.shards[0])
        message = tr_report(
            CONTEXT,
            "Created {count} shards in {seconds:.2f} s",
            count=len(result.shards),
            seconds=result.seconds,
        )
        return _overlap_warning(self, message, result.overlaps)


class QD_MESH_FRACTURE_OT_parts(ToolOperator, Operator):
    """把模型自带的部件直接当作碎块, 不切割"""

    bl_idname = "qd_mesh_fracture.parts"
    bl_label = "Use Parts as Shards"
    bl_description = (
        "Turn the parts the model already has into shards without cutting: the connected "
        "parts of one selected mesh, or each of several selected objects"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}

    __annotations__ = {
        "create_variant": BoolProperty(
            name="Create Variant",
            description="Create a new independent fractured asset instead of replacing the existing one",
            default=False,
            options={"HIDDEN", "SKIP_SAVE"},
        ),
    }

    def run(self, context):
        """读取场景参数调用阶段 API, 成功后选中本次生成的碎块"""
        data = SCHEMA.read(scene_settings(context, TOOL_ID))
        result = convert_parts(
            context,
            context.selected_editable_objects,
            data,
            replace_existing=not self.create_variant,
        )
        restore_selection(context, result.shards, result.shards[0])
        message = tr_report(
            CONTEXT,
            "Created {count} shards from parts in {seconds:.2f} s",
            count=len(result.shards),
            seconds=result.seconds,
        )
        return _overlap_warning(self, message, result.overlaps)


class QD_MESH_FRACTURE_OT_uv_islands(ToolOperator, Operator):
    """把每个 UV 岛当作一块碎片, 不切割"""

    bl_idname = "qd_mesh_fracture.uv_islands"
    bl_label = "Split by UV Islands"
    bl_description = (
        "Turn each UV island of the selected meshes into a shard without cutting; matching "
        "outer and inner islands of a thin shell are joined and closed with side walls"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}

    __annotations__ = {
        "create_variant": BoolProperty(
            name="Create Variant",
            description="Create a new independent fractured asset instead of replacing the existing one",
            default=False,
            options={"HIDDEN", "SKIP_SAVE"},
        ),
    }

    def run(self, context):
        """读取场景参数调用阶段 API, 成功后选中本次生成的碎块"""
        from_edit = _leave_edit_mode()
        data = SCHEMA.read(scene_settings(context, TOOL_ID))
        try:
            result = convert_uv_islands(
                context,
                context.selected_editable_objects,
                data,
                replace_existing=not self.create_variant,
            )
        except Exception:
            if from_edit:
                bpy.ops.object.mode_set(mode="EDIT")
            raise
        restore_selection(context, result.shards, result.shards[0])
        message = tr_report(
            CONTEXT,
            "Created {count} shards from UV islands, {split} of {parts} parts split, "
            "in {seconds:.2f} s",
            count=len(result.shards),
            split=result.split_parts,
            parts=result.total_parts,
            seconds=result.seconds,
        )
        if not result.open_shards:
            return message
        names = ", ".join(shard.name for shard in result.open_shards)
        self.report(
            {"WARNING"},
            message
            + " "
            + tr_report(
                CONTEXT,
                "{count} shards could not be closed: {names}",
                count=len(result.open_shards),
                names=names,
            ),
        )
        return None


class QD_MESH_FRACTURE_OT_revert(ToolOperator, Operator):
    """清除选中资产的破碎及全部下游成果, 还原到未切割的源物体状态 (保留配方便于重建)"""

    bl_idname = "qd_mesh_fracture.revert"
    bl_label = "Revert to Source"
    bl_description = (
        "Remove shards and all downstream stages of the selected assets, restore the source "
        "objects and keep saved recipes for rebuilding"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}

    def run(self, context):
        """级联清理选中资产并还原源物体"""
        roots = asset.resolve(picked_objects(context))
        outcome = revert_to_source(context, roots)
        return tr_report(
            CONTEXT,
            "Reverted {count} assets to their source objects",
            count=len(roots) or len(outcome.restored_sources),
        )


class QD_MESH_FRACTURE_OT_make_unique(ToolOperator, Operator):
    """给复制出来的资产换一个新标识, 原资产保持不变"""

    bl_idname = "qd_mesh_fracture.make_unique"
    bl_label = "Make Asset Unique"
    bl_description = (
        "Give the duplicated asset of the active object its own identity; its physics and "
        "simulation results are cleared and must be applied again"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}

    def run(self, context):
        """改写活动物体所在资产的标识"""
        root = make_asset_unique(context.active_object)
        return tr_report(CONTEXT, 'Asset "{name}" now has its own identity', name=root.name)


def _draw_duplicate_warning(layout, context):
    """活动物体所在的资产被复制过时, 提示原因并给出改正按钮"""
    root = asset.duplicated_root(context.active_object)
    if root is None:
        return
    box = layout.box()
    box.label(text="This asset was duplicated", text_ctxt=CONTEXT, icon="ERROR")
    box.label(text="Other tools refuse to work on it until it is unique", text_ctxt=CONTEXT)
    box.operator(QD_MESH_FRACTURE_OT_make_unique.bl_idname, icon="DUPLICATE")


class QD_MESH_FRACTURE_PT_main(ToolPanel, Panel):
    """网格破碎的侧栏主面板 - 生成/原地重建, 新建变体与还原源物体; 全部参数在子面板"""

    bl_label = "MeshFracture"
    bl_description = "Cut selected meshes into fragments with a Voronoi pattern"
    bl_translation_context = CONTEXT
    tool_id = TOOL_ID

    def draw(self, context):
        """破碎方式切换, 主操作按钮, 变体与还原按钮, 以及配方同步提示"""
        layout = self.layout
        owner = scene_settings(context, TOOL_ID)
        row = layout.row()
        row.use_property_split = False
        row.prop(owner, "method", expand=True)
        method = owner.method
        running = busy.busy()
        ready = _can_apply(context, owner)
        operator, icon = METHOD_BUTTONS[method]
        primary_button(layout, operator.bl_idname, icon, ready and not running)
        roots, _reason = selected_assets(context)
        if roots:
            row = layout.row(align=True)
            row.enabled = not running
            variant = row.operator(
                operator.bl_idname, text="New Variant", text_ctxt=CONTEXT, icon="DUPLICATE"
            )
            variant.create_variant = True
            row.operator(QD_MESH_FRACTURE_OT_revert.bl_idname, icon="LOOP_BACK")
            if len(roots) == 1:
                draw_recipe_sync(layout, context, roots[0], pipeline.STAGE_FRACTURE)
        if not ready and "EDIT_MESH" in _modes(owner):
            layout.label(
                text="Select editable mesh objects in Object or Edit Mode",
                text_ctxt=CONTEXT,
                icon="INFO",
            )
        elif not ready:
            layout.label(
                text="Select editable mesh objects in Object Mode", text_ctxt=CONTEXT, icon="INFO"
            )
        _draw_duplicate_warning(layout, context)


METHOD_BUTTONS = {
    "CUT": (QD_MESH_FRACTURE_OT_generate, "MOD_EXPLODE"),
    "PARTS": (QD_MESH_FRACTURE_OT_parts, "OUTLINER_OB_GROUP_INSTANCE"),
    "UV_ISLANDS": (QD_MESH_FRACTURE_OT_uv_islands, "UV_ISLANDSEL"),
}

SUBPANELS = parameter_panels(QD_MESH_FRACTURE_PT_main, SCHEMA, ("method",), GROUPS, _param_active)
