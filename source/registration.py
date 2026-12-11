"""扩展装配 - 汇总工具声明, 生成场景参数组与挂载参数组, 注册统一管线阶段并校验唯一性

按顺序注册, 并在失败或停用时逆序回滚
"""

import re
import traceback

import bpy
from bpy.props import PointerProperty
from bpy.types import Operator, PropertyGroup

from .common.localization import DEFAULT_CONTEXT, build_translations
from .framework import operators, pipeline, presets
from .framework.constants import CONTEXT, LOCALES, SIDEBAR_CATEGORY
from .tools.Drivers.tool import TOOL as DRIVERS
from .tools.GameExport.tool import TOOL as GAME_EXPORT
from .tools.MeshFracture.tool import TOOL as MESH_FRACTURE
from .tools.Physics.tool import TOOL as PHYSICS
from .tools.Pipeline.tool import TOOL as PIPELINE
from .tools.Rig.tool import TOOL as RIG
from .tools.Simulation.tool import TOOL as SIMULATION

# 工具清单: 元组顺序即注册顺序, 也就是侧栏里面板的上下顺序; 管线总览排在最顶部
TOOLS = (PIPELINE, MESH_FRACTURE, PHYSICS, DRIVERS, SIMULATION, RIG, GAME_EXPORT)

# 已完成的注册步骤的逆操作, 停用时逆序执行
_undo_steps = []


def _settings_classes():
    """按参数规格生成各工具的参数组

    返回 类元组, 最后一个是挂到场景上的参数根, 它的字段指向前面各工具的参数组
    """
    groups = {}
    for tool in TOOLS:
        if tool.schema is None:
            continue
        annotations = tool.schema.definitions()
        if tool.presets:
            annotations["preset_name"] = presets.current_preset_property()
        groups[tool.tool_id] = type(
            f"QD_PG_{tool.tool_id}", (PropertyGroup,), {"__annotations__": annotations}
        )
    fields = {tool_id: PointerProperty(type=cls) for tool_id, cls in groups.items()}
    return (*groups.values(), type("QD_PG_settings", (PropertyGroup,), {"__annotations__": fields}))


def _attachment_classes():
    """按各工具的挂载声明生成属性组"""
    result = []
    for tool in TOOLS:
        for attachment in tool.attachments:
            name = f"QD_PG_{tool.tool_id}_{attachment.attribute.removeprefix('qd_')}"
            annotations = attachment.schema.definitions()
            result.append(
                (attachment, type(name, (PropertyGroup,), {"__annotations__": annotations}))
            )
    return result


def _check_attachments():
    """检查挂载声明: 属性名以 qd_ 开头, 同一类型上不能重名"""
    seen = set()
    for tool in TOOLS:
        for attachment in tool.attachments:
            if not attachment.attribute.startswith("qd_"):
                raise ValueError(f"Attachment {attachment.attribute} must use the qd_ prefix")
            key = (attachment.owner, attachment.attribute)
            if key in seen:
                raise ValueError(f"Duplicate attachment: {attachment.attribute}")
            seen.add(key)


def _idname(cls):
    """类的 bl_idname; 未显式声明时 Blender 取类名, 继承来的不算"""
    return cls.__dict__.get("bl_idname", cls.__name__)


def _check_prefix(cls, class_prefix, operator_prefix):
    """类名与算子 ID 必须带规定的前缀, 减少与其他插件撞车"""
    if not cls.__name__.startswith(class_prefix):
        raise ValueError(f"Class {cls.__name__} must use the {class_prefix} prefix")
    if issubclass(cls, Operator) and not _idname(cls).startswith(operator_prefix):
        raise ValueError(
            f"Operator {_idname(cls)} of class {cls.__name__} must use the {operator_prefix} prefix"
        )


def _check(framework_classes):
    """在改动 Blender 状态之前拒绝不合规的工具声明"""
    _check_attachments()
    for tool in TOOLS:
        if not re.fullmatch(r"[a-z][a-z0-9_]*", tool.tool_id):
            raise ValueError(f"Invalid tool_id: {tool.tool_id!r}")
        if tool.presets and tool.schema is None:
            raise ValueError(f"Tool {tool.tool_id} declares presets without a schema")
        for cls in tool.classes:
            _check_prefix(cls, f"QD_{tool.tool_id.upper()}_", f"qd_{tool.tool_id}.")
    for cls in framework_classes:
        _check_prefix(cls, "QD_", "qd.")
    classes = (*framework_classes, *(cls for tool in TOOLS for cls in tool.classes))
    for label, values in (
        ("tool_id", [tool.tool_id for tool in TOOLS]),
        ("class", [cls.__name__ for cls in classes]),
        ("bl_idname", [_idname(cls) for cls in classes]),
    ):
        duplicates = sorted({value for value in values if values.count(value) > 1})
        if duplicates:
            raise ValueError(f"Duplicate {label}: {', '.join(duplicates)}")


def _translations():
    """合并框架与各工具的语言文件, 侧栏分类名另外登记到默认上下文"""
    modules = [(CONTEXT, LOCALES), *((tool.context, tool.locales) for tool in TOOLS)]
    translations = build_translations(modules)
    for table in translations.values():
        if (CONTEXT, SIDEBAR_CATEGORY) in table:
            table[DEFAULT_CONTEXT, SIDEBAR_CATEGORY] = table[CONTEXT, SIDEBAR_CATEGORY]
    return translations


def _class_step(cls):
    """注册一个类的步骤与它的逆操作"""
    return lambda: bpy.utils.register_class(cls), lambda: bpy.utils.unregister_class(cls)


def _attach_step(attachment, cls):
    """把挂载参数组挂到目标类型上的步骤与它的逆操作"""
    return (
        lambda: setattr(attachment.owner, attachment.attribute, PointerProperty(type=cls)),
        lambda: delattr(attachment.owner, attachment.attribute),
    )


def _release(applied):
    """尽量完成所有逆操作"""
    failed = []
    first_error = None
    for undo in reversed(applied):
        try:
            undo()
        except Exception as error:
            traceback.print_exc()
            failed.append(undo)
            if first_error is None:
                first_error = error
    failed.reverse()
    return failed, first_error


def register():
    """注册翻译, 类, 场景指针, 管线阶段与预设登记, 任一步失败都逆序回滚"""
    if _undo_steps:
        raise RuntimeError("QuickDestruction is already registered")
    settings = _settings_classes()
    attached = _attachment_classes()
    groups = (*settings, *(cls for _attachment, cls in attached))
    framework_classes = (*groups, *presets.CLASSES, *operators.FRAMEWORK_OPERATORS)
    _check(framework_classes)
    classes = (*framework_classes, *(cls for tool in TOOLS for cls in tool.classes))
    preset_tools = {tool.tool_id: tool.schema for tool in TOOLS if tool.presets}
    stage_specs = tuple(tool.stage for tool in TOOLS if tool.stage is not None)
    translations = _translations()
    steps = (
        (
            lambda: bpy.app.translations.register(__package__, translations),
            lambda: bpy.app.translations.unregister(__package__),
        ),
        *(_class_step(cls) for cls in classes),
        (
            lambda: setattr(bpy.types.Scene, "qd_settings", PointerProperty(type=settings[-1])),
            lambda: delattr(bpy.types.Scene, "qd_settings"),
        ),
        *(_attach_step(attachment, cls) for attachment, cls in attached),
        *(hook for tool in TOOLS for hook in tool.hooks),
        (lambda: presets.SCHEMAS.update(preset_tools), presets.SCHEMAS.clear),
        (lambda: pipeline.register_stages(stage_specs), pipeline.clear_stages),
    )
    applied = []
    try:
        for action, undo in steps:
            action()
            applied.append(undo)
    except Exception:
        failed, _error = _release(applied)
        _undo_steps.extend(failed)
        raise
    _undo_steps.extend(applied)


def unregister():
    """按注册的逆序撤销全部步骤, 有失败的逆操作时抛出第一个错误"""
    applied = list(_undo_steps)
    _undo_steps.clear()
    failed, error = _release(applied)
    _undo_steps.extend(failed)
    if error is not None:
        raise error
