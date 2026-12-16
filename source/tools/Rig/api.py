"""阶段入口 - 绑定构建 (Stage 4): 构建绑定, 清除绑定与检查绑定"""

from dataclasses import asdict

from ...common import asset, busy
from ...domain.evidence import Fact
from .core import check as _check
from .core.build import Progress, RigResult
from .core.build import build_steps as _build_steps
from .settings import SCHEMA

__all__ = ("Progress", "RigResult", "build_rig", "build_rig_steps", "check", "clear_rig")


def observe_skin(scope):
    """重开后同时核对来源覆盖、蒙皮偏差和绑定结构"""
    root = scope.root
    record = asset.rig_record(root)
    frames = _check.frame_samples(*record["frames"], 5)
    measurement = _check.measure_skin(scope.context, root, frames)
    config = SCHEMA.resolve(asset.recipe_of(root, "rig"))
    issues = _check.check_rig(scope.context, root, config, sample_frames=0)
    valid = not any(i.level == _check.ERROR or i.code == "STALE" for i in issues)
    limit = _check.skin_tolerance(record)
    n = measurement.vertices_per_frame * len(measurement.frames)
    return {"skin_ok": Fact(valid and measurement.maximum <= limit, n, n, "bool")}, {
        **asdict(measurement),
        "tolerance": limit,
        "issues": [i.code for i in issues],
    }


def build_rig_steps(context, roots, config):
    """构建的生成器: 每个阶段产出一次 Progress; 调用方负责持有运行锁"""
    return _build_steps(context, list(roots), SCHEMA.resolve(config))


def build_rig(context, roots, config):
    """同步构建到底; 失败时场景回到构建之前, 旧绑定保留"""
    with busy.holding():
        return busy.drain(build_rig_steps(context, roots, config))


def clear_rig_unlocked(_context, roots):
    """内部无锁清理绑定, 供管线级联回退与持锁任务调度使用"""
    roots = list(roots)
    asset.validate(roots)
    removed = 0
    for root in roots:
        if asset.rig_record(root) is not None or asset.rig_collection(root) is not None:
            asset.discard_rig(root)
            removed += 1
    return removed


def clear_rig(context, roots):
    """删除资产的绑定导出集合, 绑定记录与导出记录; 模拟成果与碎块保持不动

    context Blender 上下文 (保留以对齐 StageSpec.clear 签名)
    roots 资产根集合序列
    返回 实际清理的资产数
    """
    busy.ensure_idle()
    return clear_rig_unlocked(context, roots)


def check(context, root, config, sample_frames=3):
    """检查资产的绑定"""
    busy.ensure_idle()
    asset.validate([root])
    return _check.check_rig(context, root, SCHEMA.resolve(config), sample_frames)
