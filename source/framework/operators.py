"""算子约定 - 工具算子的公共执行流程与通用配方读回算子"""

import traceback
from typing import ClassVar

from bpy.props import StringProperty
from bpy.types import Operator

from ..common import asset
from ..common.errors import DomainError
from ..common.translate import tr_report
from . import pipeline
from .constants import CONTEXT


def failure_text(operator, error):
    """把异常换成报告文本: 领域错误按自己的上下文翻译, 其余异常原样展示

    operator 出错的算子, 提供操作名与它的翻译上下文
    error 捕获到的异常
    返回 形如 "<操作> failed: <原因>" 的已翻译文本
    """
    if isinstance(error, DomainError):
        values = {
            key: tr_report(error.terms[key], value) if key in error.terms else value
            for key, value in error.values.items()
        }
        detail = tr_report(error.context or CONTEXT, error.message, **values)
    else:
        detail = str(error)
    operation = tr_report(operator.bl_translation_context, operator.bl_label)
    return tr_report(CONTEXT, "{operation} failed: {detail}", operation=operation, detail=detail)


class ToolOperator:
    """工具算子的公共执行流程 - 子类实现 run, 这里把结果与异常转成可翻译的报告"""

    @classmethod
    def poll(cls, context):
        """公共基线守卫: 至少存在当前场景才允许调用"""
        return context.scene is not None

    def fail(self, error):
        """报告失败并取消本次操作; invoke 里准备输入时出错也走这里

        error 捕获到的异常
        返回 {"CANCELLED"}
        """
        if not isinstance(error, DomainError):
            traceback.print_exc()
        self.report({"ERROR"}, failure_text(self, error))
        return {"CANCELLED"}

    def execute(self, context):
        """执行 run 并报告结果, 失败时取消本次操作

        context Blender 上下文
        返回 {"FINISHED"} 或 {"CANCELLED"}
        """
        try:
            message = self.run(context)
        except Exception as error:
            return self.fail(error)
        if message:
            self.report({"INFO"}, message)
        return {"FINISHED"}


class QD_OT_load_recipe(ToolOperator, Operator):
    """把选中资产某个阶段已生效的配方参数写回该阶段的侧栏面板"""

    bl_idname = "qd.load_recipe"
    bl_label = "Load Applied Settings"
    bl_description = (
        "Load the settings last applied to the selected asset for this stage back into the panel"
    )
    bl_translation_context = CONTEXT
    bl_options: ClassVar[set[str]] = {"UNDO", "INTERNAL"}

    __annotations__ = {
        # 目标阶段标识, 由面板按钮传入
        "stage_id": StringProperty(
            name="Stage",
            description="Pipeline stage whose applied settings should be loaded",
            default="",
            options={"HIDDEN", "SKIP_SAVE"},
        ),
    }

    def run(self, context):
        """解析唯一选中资产并写回该阶段配方

        context Blender 上下文
        返回 报告文字
        """
        selected = (
            list(context.selected_objects)
            if context.selected_objects
            else ([context.active_object] if context.active_object else [])
        )
        roots = asset.resolve(selected)
        if len(roots) != 1:
            raise pipeline.PipelineError("Select one asset to load its applied settings")
        name = pipeline.load_recipe(context, roots[0], self.stage_id)
        return tr_report(CONTEXT, 'Loaded the applied settings of "{name}"', name=name)


# 框架级公共算子类, 由 registration 统一注册
FRAMEWORK_OPERATORS = (QD_OT_load_recipe,)
