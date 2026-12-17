"""管线总览的公开操作 - 对选中资产运行几何验收并返回报告"""

from ...application.review import Scope, assemble
from ...common import asset
from ...framework import pipeline


def inspect_geometry(context, objects):
    """对源物体或碎块所属资产执行破碎阶段几何验收

    context Blender 上下文
    objects 选中的物体序列, 解析为所属资产根集合
    返回 每项资产的 (资产根集合, 验收报告) 列表
    """
    roots = asset.resolve(objects)
    inspector = assemble(pipeline.ordered_stages(), pipeline.product_graph)
    return [
        (root, inspector.review(pipeline.STAGE_FRACTURE, Scope(context, root), "live_evaluated"))
        for root in roots
    ]
