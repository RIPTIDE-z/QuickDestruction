"""交互层 - 物理设置的侧栏面板, 参数子面板与算子; 算子作用于选中物体所属的资产"""

from typing import ClassVar

from bpy.types import Operator, Panel

from ...common import asset
from ...common.blender_context import select_only
from ...common.status import CURRENT, physics_status
from ...common.translate import tr, tr_report
from ...framework.contract import scene_settings
from ...framework.operators import ToolOperator
from ...framework.ui import (
    Expand,
    ParamGroup,
    ToolPanel,
    active_rule,
    draw_assets,
    draw_fields,
    draw_stage_status,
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
    remove_physics,
    reset_rest,
    unpin_shards,
)
from .constants import CONTEXT, TOOL_ID
from .errors import PhysicsError
from .settings import ACTIVE_WHEN, SCHEMA, material_edited

# 多个资产时逐个列出状态的上限, 更多时只写汇总
STATUS_ROWS = 6


# 参数的生效条件: 条件不成立时置灰但仍可编辑; 规则与计算层共用, 见 settings.ACTIVE_WHEN
_param_active = active_rule(ACTIVE_WHEN)


# 材料子面板里的字段: 材料在前, 后面是它联动写入的物理量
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
    """材料子面板: 材料下拉与各物理量; 选择材料后又手动改过数值时提示, 以免误以为仍是预设值

    layout 要绘制到的布局
    owner 参数组
    """
    draw_fields(
        layout,
        owner,
        SCHEMA,
        MATERIAL_ROWS,
        _param_active,
    )
    # 改过数值后材料项仍显示原材料名, 提示用户这些值已不是预设值
    if material_edited(owner):
        layout.label(
            text="Values were edited after choosing the material", text_ctxt=CONTEXT, icon="INFO"
        )


# 参数分组: 材料与受击前状态最常调整, 默认展开; 碰撞边距很少改动, 默认收起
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
        """读取场景参数并应用, 报告碎块数与总质量

        context Blender 上下文
        返回 报告文字
        """
        roots = asset.resolve(picked_objects(context))
        data = SCHEMA.read(scene_settings(context, TOOL_ID))
        result = apply_physics(context, roots, data)
        message = tr_report(
            CONTEXT,
            "Applied physics to {count} shards, total mass {mass:.1f} kg",
            count=result.shards,
            mass=result.mass,
        )
        # 有不封闭的碎块时说明它们的体积是怎么算的
        if result.open_meshes:
            message += " " + tr_report(
                CONTEXT,
                "({count} open shards used their convex hull volume)",
                count=result.open_meshes,
            )
        return message


class QD_PHYSICS_OT_load_applied(ToolOperator, Operator):
    """把选中资产已应用的物理设置读回面板"""

    bl_idname = "qd_physics.load_applied"
    bl_label = "Load Applied Settings"
    bl_description = (
        "Show the settings the selected asset was applied with in this panel, to review or "
        "adjust them"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}

    def run(self, context):
        """只接受一个已应用物理的资产, 生效记录里的字段整体写回面板

        context Blender 上下文
        返回 报告文字
        """
        roots = asset.resolve(picked_objects(context))
        # 多个资产的设置可能不同, 读回哪一份有歧义, 所以只接受一个
        record = asset.physics_record(roots[0]) if len(roots) == 1 else None
        if record is None:
            raise PhysicsError("Select one asset with physics applied")
        values = {key: record[key] for key in SCHEMA.specs if key in record}
        SCHEMA.write(scene_settings(context, TOOL_ID), values)
        return tr_report(CONTEXT, 'Loaded the applied settings of "{name}"', name=roots[0].name)


class QD_PHYSICS_OT_remove(ToolOperator, Operator):
    """删除选中资产的刚体数据"""

    bl_idname = "qd_physics.remove"
    bl_label = "Remove Physics"
    bl_description = (
        "Delete the rigid bodies of the selected assets; origins and rest poses are kept"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}

    def run(self, context):
        """删除刚体并报告碎块数

        context Blender 上下文
        返回 报告文字
        """
        count = remove_physics(context, asset.resolve(picked_objects(context)))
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
        """重设静止姿态并报告碎块数

        context Blender 上下文
        返回 报告文字
        """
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
        """固定选中的碎块并报告块数

        context Blender 上下文
        返回 报告文字
        """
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
        """取消选中碎块的固定并报告块数

        context Blender 上下文
        返回 报告文字
        """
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
        """选中已固定碎块; 没有时不改动选择

        context Blender 上下文
        返回 报告文字
        """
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
        """清除固定标记并报告块数

        context Blender 上下文
        返回 报告文字
        """
        count = clear_pinned(asset.resolve(picked_objects(context)))
        if not count:
            return tr_report(CONTEXT, "No shards are pinned")
        return tr_report(CONTEXT, "Cleared {count} pinned shards", count=count)


def _differs(owner, root):
    """面板上的设置与资产已应用的设置是否不同; 没有应用过时不算不同

    owner 参数组
    root 资产根集合
    返回 不同为真
    """
    record = asset.physics_record(root)
    if record is None:
        return False
    current = SCHEMA.read(owner)
    # 浮点数留一点容差; 只比较记录里有的字段 (旧记录可能缺字段)
    return any(
        abs(value - record[key]) > 1e-6 if isinstance(value, float) else value != record[key]
        for key, value in current.items()
        if key in record
    )


def _material_name(identifier):
    """材料枚举项的界面名称

    identifier 材料标识
    返回 英文名称, 找不到时返回标识本身
    """
    items = SCHEMA.specs["material"][1]["items"]
    return next((name for key, name, _description in items if key == identifier), identifier)


def _mass_text(kilograms):
    """质量的显示文字: 一吨以上用吨, 否则用千克

    kilograms 质量, kg
    返回 已翻译的文字
    """
    if kilograms >= 1000.0:
        return tr(CONTEXT, "{value:.1f} t", value=kilograms / 1000.0)
    return tr(CONTEXT, "{value:.1f} kg", value=kilograms)


def _draw_summary(layout, root):
    """已应用物理的资产摘要: 材料与总质量; 有不封闭的碎块时说明体积的算法

    layout 要绘制到的布局
    root 资产根集合
    """
    record = asset.physics_record(root)
    if record is None:
        return
    # 旧格式的记录可能没有 material 字段: 面板绘制期不能抛 KeyError, 缺字段时只显示质量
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
    """逐个资产画出物理状态; 单个资产时面板与已应用的设置不同则提示并给出读取按钮

    layout 要绘制到的布局
    context Blender 上下文
    roots 选中的资产根集合
    """
    # 一个资产: 状态, 摘要, 面板与已应用设置不同时给出读回按钮
    if len(roots) == 1:
        draw_stage_status(layout, tr(CONTEXT, "Status"), physics_status(roots[0]))
        _draw_summary(layout, roots[0])
        if _differs(scene_settings(context, TOOL_ID), roots[0]):
            box = layout.box()
            box.label(
                text="The panel differs from the applied settings", text_ctxt=CONTEXT, icon="INFO"
            )
            box.operator(QD_PHYSICS_OT_load_applied.bl_idname, icon="IMPORT")
        return
    # 少量几个资产: 每个资产一行状态
    if len(roots) <= STATUS_ROWS:
        for root in roots:
            draw_stage_status(layout, root.name, physics_status(root))
        return
    # 很多资产: 逐个列出会占满侧栏, 只写个数
    current = sum(physics_status(root).state == CURRENT for root in roots)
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
    tool_id = TOOL_ID

    def draw(self, context):
        """资产与状态在上, 主按钮居中加高, 次要操作并排在下

        context Blender 上下文
        """
        layout = self.layout
        roots = draw_assets(layout, context)
        if roots:
            _draw_statuses(layout, context, roots)
        primary_button(layout, QD_PHYSICS_OT_apply.bl_idname, "PHYSICS", bool(roots))
        row = layout.row(align=True)
        row.enabled = bool(roots)
        row.operator(QD_PHYSICS_OT_remove.bl_idname, icon="X")
        row.operator(QD_PHYSICS_OT_reset_rest.bl_idname, icon="ARMATURE_DATA")


def _pinned_count(roots):
    """统计一组资产里已手动固定的碎块数; 资产路径异常时返回 0, 不让绘制期抛异常

    roots 资产根集合列表
    返回 已固定碎块数
    """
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
        """显示已固定块数, 提供固定, 取消固定, 选中已固定与清除按钮

        context Blender 上下文
        """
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
        row = layout.row(align=True)
        row.enabled = bool(roots)
        row.operator(QD_PHYSICS_OT_pin.bl_idname, icon="PINNED")
        row.operator(QD_PHYSICS_OT_unpin.bl_idname, icon="UNPINNED")
        row = layout.row(align=True)
        row.enabled = bool(roots) and count > 0
        row.operator(QD_PHYSICS_OT_select_pinned.bl_idname, icon="RESTRICT_SELECT_OFF")
        row.operator(QD_PHYSICS_OT_clear_pinned.bl_idname, icon="X")


# 参数子面板: 挂在主面板下, 按分组顺序排列
SUBPANELS = parameter_panels(QD_PHYSICS_PT_main, SCHEMA, (), GROUPS, _param_active)
# 全部面板的注册顺序: 主面板在上, 固定碎块排在受击前状态之后, 默认收起的碰撞排在最后
PANELS = (QD_PHYSICS_PT_main, *SUBPANELS[:-1], QD_PHYSICS_PT_pinned, SUBPANELS[-1])
