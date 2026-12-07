"""输出位置与硬上限 - 解析输出集合, 检查碎块数硬上限

切割, 部件转碎块与按 UV 岛拆分三条流程都要用, 放在这里而不是流程编排模块里,
避免子流程反向依赖编排模块
"""

import bpy

from ..constants import SHARD_LIMIT
from ..errors import MeshFractureError

# 超出碎块硬上限时的消息
LIMIT_MESSAGE = (
    "More than {limit} shards would be generated; lower First Cut Seeds, Sub-Cut Pieces or Rounds"
)


def _visible_collection(context, collection):
    """集合在当前视图层里是否可见; 视图层的集合树与 bpy.data 是两套结构, 必须按层节点判断

    context Blender 上下文
    collection 要判断的集合
    返回 可见为真
    """

    def visit(layer):
        """递归查找目标集合对应的层节点, 命中即可短路

        layer 视图层集合节点
        返回 找到可见的节点为真
        """
        return (layer.collection == collection and layer.is_visible) or any(
            visit(child) for child in layer.children
        )

    return visit(context.view_layer.layer_collection)


def output_collection(context, name, tracker):
    """解析输出集合: 空名用当前集合, 否则按名查找, 找不到时在当前集合下新建

    context Blender 上下文
    name 集合名, 空串表示当前集合
    tracker 回收账本, 新建的集合登记在里面
    返回 集合; 不可编辑或不可见时抛 MeshFractureError
    """
    collection = bpy.data.collections.get(name) if name else context.collection
    if collection is None:
        collection = tracker.track("collections", bpy.data.collections.new(name))
        context.collection.children.link(collection)
        context.view_layer.update()
    # 链接库里的集合不可写; 不可见的集合里新建的物体无法选中与求值
    if collection.library or not _visible_collection(context, collection):
        raise MeshFractureError(
            "Output collection must be editable and visible in the current view layer"
        )
    return collection


def check_limit(count):
    """碎块数超过硬上限时报错, 由调用方回收已经生成的数据

    count 碎块数或它的上界
    """
    if count > SHARD_LIMIT:
        raise MeshFractureError(LIMIT_MESSAGE, limit=SHARD_LIMIT)
