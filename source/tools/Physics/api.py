"""阶段入口 - 物理设置 (Stage 2): 应用物理, 无损移除物理, 重设静止姿态与手动固定碎块"""

from typing import NamedTuple

from ...common import busy
from .core import apply as _apply
from .core.apply import PhysicsResult
from .settings import SCHEMA, complete_config

__all__ = (
    "PhysicsResult",
    "Progress",
    "apply_physics",
    "clear_pinned",
    "physics_steps",
    "pin_shards",
    "pinned_shards",
    "remove_physics",
    "reset_rest",
    "unpin_shards",
)


class Progress(NamedTuple):
    """物理阶段推进进度"""

    done: int
    total: int


def physics_steps(context, roots, config):
    """物理阶段生成器: 供统一管线调度, 调用方负责持有运行锁

    context Blender 上下文
    roots 资产根集合序列
    config 配置字典, 缺失字段取默认值
    返回 生成器, 返回值为 PhysicsResult
    """
    yield Progress(0, 1)
    result = _apply.apply(context, list(roots), SCHEMA.resolve(complete_config(config)))
    yield Progress(1, 1)
    return result


def apply_physics(context, roots, config):
    """对资产应用物理: 建立刚体, 质心原点, 静止姿态, 按材料写入属性; 失败时撤回本次全部改动"""
    busy.ensure_idle()
    return _apply.apply(context, list(roots), SCHEMA.resolve(complete_config(config)))


def remove_physics(context, roots):
    """无损移除资产物理: 删除刚体, 还原质心原点, 清除静止姿态, 固定标记与物理记录"""
    busy.ensure_idle()
    return _apply.remove(context, list(roots))


def reset_rest(context, roots):
    """把碎块当前的位置记为新的静止姿态; 已有模拟成果时报错"""
    busy.ensure_idle()
    return _apply.reset_rest(context, list(roots))


def pin_shards(objects):
    """把选中的碎块设为手动固定, 模拟中始终不动并作为被动刚体参与碰撞"""
    busy.ensure_idle()
    return _apply.set_pinned(list(objects), True)[0]


def unpin_shards(objects):
    """取消选中碎块的手动固定状态"""
    busy.ensure_idle()
    return _apply.set_pinned(list(objects), False)[1]


def clear_pinned(roots):
    """清除资产里全部碎块的手动固定状态"""
    busy.ensure_idle()
    return _apply.clear_pinned(list(roots))


def pinned_shards(roots):
    """列出资产里全部已手动固定的碎块"""
    return _apply.pinned_shards(list(roots))
