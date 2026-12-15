"""界面约定 - 工具面板基类, 标题栏预设入口, 参数绘制, 阶段状态, 配方同步与资产摘要

还包括按分组表生成参数子面板与弹出面板
"""

import re
from collections.abc import Callable
from typing import NamedTuple

from bpy.types import Panel

from ..common import asset, busy
from ..common.status import CURRENT, OUTDATED
from ..common.translate import tr
from . import pipeline, presets
from .constants import CONTEXT, SIDEBAR_CATEGORY
from .contract import scene_settings
from .operators import QD_OT_load_recipe

# 弹出面板的宽度, 单位是界面网格
POPOVER_WIDTH = 12
# 自绘字段的标签列占整行的比例, 与 Blender 分列布局的标签列宽度一致
LABEL_FACTOR = 0.4
# 阶段状态的图标: 已过期, 输入未变; 未完成不在表里, 取默认的空心圆
STATUS_ICONS = {OUTDATED: "ERROR", CURRENT: "CHECKMARK"}


class ToolPanel:
    """工具侧栏面板的公共设置 - 固定在 3D 视图侧栏的插件标签页, 带预设的工具在标题栏显示预设入口"""

    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = SIDEBAR_CATEGORY
    tool_id = None

    def draw_header_preset(self, context):
        """在面板标题栏右侧绘制预设入口, 不占面板内容的高度

        context Blender 上下文
        """
        if self.tool_id in presets.SCHEMAS:
            presets.draw_presets(self.layout, self.tool_id, scene_settings(context, self.tool_id))


class CheckGrid(NamedTuple):
    """一组布尔字段, 两列排开占满面板宽度, 省去分列布局左侧的空白"""

    fields: tuple


class Expand(NamedTuple):
    """一个枚举字段画成并排的按钮, 选项少又常切换时比下拉框直观"""

    field: str
    labeled: bool = True


class ParamGroup(NamedTuple):
    """一个参数子面板或弹出面板的声明"""

    title: str
    fields: tuple
    closed: bool = False
    popover: bool = False
    draw: Callable | None = None
    show: Callable | None = None
    draw_context: Callable | None = None


def field_keys(fields):
    """展开字段表里的全部字段名

    fields 字段表, 元素是字段名, CheckGrid 或 Expand
    返回 字段名列表, 保持表中的顺序
    """
    keys = []
    for item in fields:
        if isinstance(item, CheckGrid):
            keys.extend(item.fields)
        elif isinstance(item, Expand):
            keys.append(item.field)
        else:
            keys.append(item)
    return keys


def _draw_checks(layout, owner, keys, active):
    """两列排开一组布尔字段, 各自按 active 置灰

    layout 要绘制到的布局
    owner 持有字段的参数组
    keys 布尔字段名
    active 判断字段是否生效的函数 active(owner, key)
    """
    grid = layout.grid_flow(row_major=True, columns=2, even_columns=True)
    grid.use_property_split = False
    for key in keys:
        cell = grid.row()
        cell.active = active(owner, key)
        cell.prop(owner, key)


def active_rule(rules):
    """由生效条件表生成判断函数: 表里有条件的字段按条件判断, 其余字段总是生效

    rules {字段名: 条件函数 rule(owner)}
    返回 判断函数 active(owner, key)
    """

    def active(owner, key):
        """字段是否生效; 不生效时置灰但仍可编辑"""
        rule = rules.get(key)
        return rule is None or rule(owner)

    return active


def label_row(layout, text, *, text_ctxt="", translate=True):
    """自绘字段的一行: 左侧是右对齐的标签列, 右侧放控件

    layout 要绘制到的布局
    text 标签文字
    text_ctxt 标签的翻译上下文
    translate 为假时标签文字原样显示
    返回 右侧放控件的行
    """
    split = layout.split(factor=LABEL_FACTOR, align=True)
    label = split.row()
    label.alignment = "RIGHT"
    label.label(text=text, text_ctxt=text_ctxt, translate=translate)
    return split.row(align=True)


def _draw_vector(layout, owner, schema, key):
    """向量字段: 标签在左, 各分量在右侧并排一行"""
    row = label_row(layout, schema.specs[key][1]["name"], text_ctxt=schema.context)
    row.use_property_split = False
    row.prop(owner, key, text="")


def _draw_expanded(layout, owner, schema, key, labeled):
    """枚举字段: 全部选项并排成一组按钮"""
    if not labeled:
        row = layout.row()
        row.use_property_split = False
        row.prop(owner, key, expand=True)
        return
    row = label_row(layout, schema.specs[key][1]["name"], text_ctxt=schema.context)
    row.use_property_split = False
    row.prop(owner, key, expand=True)


def _draw_field(layout, owner, schema, key):
    """绘制一个字段"""
    if schema.specs[key][0].endswith("VectorProperty"):
        _draw_vector(layout, owner, schema, key)
    else:
        layout.prop(owner, key)


def draw_fields(layout, owner, schema, fields, active):
    """按字段表绘制: 字段名一行一个, 标签在左数值在右; active(owner, key) 为假的字段置灰"""
    column = layout.column()
    column.use_property_split = True
    column.use_property_decorate = False
    for item in fields:
        if isinstance(item, CheckGrid):
            _draw_checks(column, owner, item.fields, active)
            continue
        cell = column.column()
        if isinstance(item, Expand):
            cell.active = active(owner, item.field)
            _draw_expanded(cell, owner, schema, item.field, item.labeled)
            continue
        cell.active = active(owner, item)
        _draw_field(cell, owner, schema, item)


def draw_stage_status(layout, title, status):
    """阶段状态行: 左侧是已翻译的阶段名, 右侧是状态; 已过期时原因另起一行

    layout 要绘制到的布局
    title 已翻译的阶段名
    status Status
    """
    if status.state == CURRENT:
        text = tr(CONTEXT, "Inputs unchanged")
    elif status.state == OUTDATED:
        text = tr(CONTEXT, "Outdated")
    else:
        text = tr(CONTEXT, "Not done")
    column = layout.column(align=True)
    row = label_row(column, title, translate=False)
    row.label(text=text, translate=False, icon=STATUS_ICONS.get(status.state, "RADIOBUT_OFF"))
    if status.state == OUTDATED:
        reason = label_row(column, "", translate=False)
        reason.label(text=tr(CONTEXT, status.reason), translate=False)


def draw_busy_notice(layout, own_tag="", own_text=""):
    """有长任务运行时绘制统一提示: 匹配本面板任务标签显示专属文案, 否则显示通用提示

    layout 要绘制到的布局
    own_tag 本面板长任务标签 (空串表示本面板无独立长任务)
    own_text 本面板已翻译的专属提示文案 (由调用方通过 tr(CONTEXT, ...) 生成)
    """
    if not busy.busy():
        return
    if own_tag and own_text and busy.active_tag() == own_tag:
        layout.label(text=own_text, translate=False, icon="TIME")
        return
    layout.label(
        text="Another task is running, press Esc to cancel",
        text_ctxt=CONTEXT,
        icon="TIME",
    )


def draw_recipe_sync(layout, context, root, stage_id):
    """面板参数与单个资产该阶段已生效配方不一致时, 画出统一提示与一键载入按钮

    layout 要绘制到的布局
    context Blender 上下文
    root 资产根集合
    stage_id 阶段标识
    """
    if not pipeline.recipe_differs(context, root, stage_id):
        return
    box = layout.box()
    box.label(text="The panel differs from the applied settings", text_ctxt=CONTEXT, icon="INFO")
    row = box.row()
    row.enabled = not busy.busy()
    op = row.operator(QD_OT_load_recipe.bl_idname, icon="IMPORT")
    op.stage_id = stage_id


def primary_button(layout, operator, icon, enabled=True, *, text=""):
    """工具的主按钮: 启用时加高并取主题强调色, 禁用时取消按下态避免抢视觉焦点

    text 可选的已翻译按钮文案 (由调用方通过 tr(CONTEXT, ...) 生成), 为空时使用算子默认标题
    """
    column = layout.column()
    column.enabled = enabled
    column.scale_y = 1.4
    if text:
        column.operator(operator, text=text, translate=False, icon=icon, depress=enabled)
    else:
        column.operator(operator, icon=icon, depress=enabled)


def insert_panel(panels, panel, *, before):
    """把自定义子面板按类名显式插入到参数子面板序列中指定面板之前

    panels 面板类元组或列表
    panel 待插入的面板类
    before 目标参照面板的类名
    返回 插入后的面板类元组
    """
    ordered = list(panels)
    index = next(
        (idx for idx, cls in enumerate(ordered) if cls.__name__ == before),
        len(ordered),
    )
    ordered.insert(index, panel)
    return tuple(ordered)


def picked_objects(context):
    """面板作用的物体: 选中的物体, 没有选中时退回活动物体"""
    if context.selected_objects:
        return list(context.selected_objects)
    return [context.active_object] if context.active_object else []


def selected_assets(context):
    """当前选择对应的资产根集合

    context Blender 上下文
    返回 (根集合列表, 解析失败时已翻译的原因); 失败时列表为空
    """
    try:
        return asset.resolve(picked_objects(context)), ""
    except asset.AssetError as error:
        return [], tr(error.context or CONTEXT, error.message, **error.values)


def draw_assets(layout, context):
    """面板顶部的资产摘要: 一个资产写名字与碎块数, 多个写个数; 解析失败时写原因

    layout 要绘制到的布局
    context Blender 上下文
    返回 根集合列表
    """
    roots, reason = selected_assets(context)
    if roots and len(roots) == 1:
        try:
            count = len(asset.shards_of(roots[0]))
        except asset.AssetError as error:
            roots, reason = [], tr(error.context or CONTEXT, error.message, **error.values)
    if not roots:
        layout.label(text=reason, translate=False, icon="INFO")
        return roots
    if len(roots) == 1:
        text = tr(CONTEXT, "{name}: {count} shards", name=roots[0].name, count=count)
    else:
        text = tr(CONTEXT, "{count} assets selected", count=len(roots))
    layout.label(text=text, translate=False, icon="OUTLINER_COLLECTION")
    return roots


def _group_draw(tool_id, schema, group, active):
    """生成子面板的 draw"""

    def draw(self, context):
        """绘制本组字段"""
        owner = scene_settings(context, tool_id)
        if group.draw_context:
            group.draw_context(self.layout, owner, context)
            return
        if group.draw:
            group.draw(self.layout, owner)
            return
        draw_fields(self.layout, owner, schema, group.fields, active)

    return draw


def _group_poll(tool_id, group):
    """生成子面板的 poll"""

    def poll(_cls, context):
        """按参数组判断是否显示"""
        return context.scene is not None and group.show(scene_settings(context, tool_id))

    return classmethod(poll)


def _popover_row_draw(tool_id, context_name, popovers):
    """生成底部弹出按钮面板的 draw"""

    def draw(self, context):
        """并排绘制弹出按钮"""
        owner = scene_settings(context, tool_id)
        row = self.layout.row(align=True)
        for panel, group in popovers:
            if group.show is None or group.show(owner):
                row.popover(panel=panel.__name__, text=panel.bl_label, text_ctxt=context_name)

    return draw


def _panel_names(parent, groups):
    """由父面板与标题派生稳定的类名, Blender 按它记住折叠状态"""
    slugs = [
        re.sub(r"[^0-9a-z]+", "_", group.title.lower()).strip("_") or f"group{index}"
        for index, group in enumerate(groups)
    ]
    names = [f"{parent.__name__}_{slug}" for slug in slugs]
    footer = f"{parent.__name__}_popovers"
    duplicates = sorted({name for name in [*names, footer] if [*names, footer].count(name) > 1})
    if duplicates:
        raise ValueError(f"Group titles produce the same panel class name: {duplicates}")
    return names, footer


def _popover_panel(parent, schema, group, active, name):
    """生成弹出面板类: 不进侧栏, 只由底部按钮弹出"""
    namespace = {
        "bl_space_type": "VIEW_3D",
        "bl_region_type": "HEADER",
        "bl_label": group.title,
        "bl_translation_context": schema.context,
        "bl_ui_units_x": POPOVER_WIDTH,
        "draw": _group_draw(parent.tool_id, schema, group, active),
    }
    return type(name, (Panel,), namespace)


def parameter_panels(parent, schema, core, groups, active):
    """按分组表生成挂在 parent 下的参数子面板类与弹出面板类, 并检查每个参数恰好排布一次"""
    placed = [*core, *(key for group in groups for key in field_keys(group.fields))]
    if sorted(placed) != sorted(schema.specs):
        missing = sorted(set(schema.specs) - set(placed))
        repeated = sorted({key for key in placed if placed.count(key) > 1})
        extra = sorted(set(placed) - set(schema.specs))
        raise ValueError(f"Parameter layout mismatch: {missing=} {repeated=} {extra=}")
    names, footer_name = _panel_names(parent, groups)
    panels = []
    popovers = []
    for group, name in zip(groups, names, strict=True):
        if group.popover:
            popovers.append((_popover_panel(parent, schema, group, active, name), group))
            continue
        namespace = {
            "bl_label": group.title,
            "bl_parent_id": parent.__name__,
            "bl_translation_context": schema.context,
            "bl_options": {"DEFAULT_CLOSED"} if group.closed else set(),
            "draw": _group_draw(parent.tool_id, schema, group, active),
        }
        if group.show is not None:
            namespace["poll"] = _group_poll(parent.tool_id, group)
        panels.append(type(name, (ToolPanel, Panel), namespace))
    if popovers:
        footer = {
            "bl_label": "",
            "bl_parent_id": parent.__name__,
            "bl_options": {"HIDE_HEADER"},
            "draw": _popover_row_draw(parent.tool_id, schema.context, popovers),
        }
        panels.append(type(footer_name, (ToolPanel, Panel), footer))
    return (*(panel for panel, _group in popovers), *panels)
