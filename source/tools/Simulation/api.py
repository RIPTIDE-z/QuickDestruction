"""阶段入口 - 模拟烘焙 (Stage 3): 烘焙, 复位与预设地面"""

from ...common import busy
from .core.bake import Progress, SimulationResult
from .core.bake import bake_steps as _bake_steps
from .core.ground import GroundResult
from .core.ground import add_ground as _add_ground
from .core.reset import reset as _reset
from .settings import SCHEMA

__all__ = (
    "GroundResult",
    "Progress",
    "SimulationResult",
    "add_ground",
    "bake",
    "bake_steps",
    "reset",
)


def bake_steps(context, roots, config):
    """烘焙的生成器: 每推进一帧产出 Progress; 调用方负责持有运行锁"""
    return _bake_steps(context, list(roots), SCHEMA.resolve(config))


def bake(context, roots, config):
    """同步烘焙到底; 失败时场景回到烘焙之前"""
    with busy.holding():
        return busy.drain(bake_steps(context, roots, config))


def reset(context, roots):
    """删除资产的模拟成果, 碎块回到静止姿态"""
    busy.ensure_idle()
    return _reset(context, list(roots))


def add_ground(context, roots):
    """在资产最低点下方添加有厚度的静态刚体地面, 已有时重新对齐"""
    busy.ensure_idle()
    return _add_ground(context, list(roots))
