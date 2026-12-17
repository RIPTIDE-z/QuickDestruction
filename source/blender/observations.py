"""Blender 场景观测工具 - 供后台作业比较源物体与非目标物体的修改前状态"""

from ..common import geometry


def object_state(obj):
    """保护源和非目标的原始数据, 空间与材质名称也纳入比较

    obj 场景物体
    返回 可直接 JSON 序列化的状态字典
    """
    return {
        "type": obj.type,
        "matrix": [v for row in obj.matrix_world for v in row],
        "mesh": geometry.geometry_digest(obj.data) if obj.type == "MESH" else None,
        "materials": [slot.material.name if slot.material else None for slot in obj.material_slots],
        "hidden": [obj.hide_viewport, obj.hide_render, obj.hide_get()],
    }
