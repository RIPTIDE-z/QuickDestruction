"""观测插件 - 绑定构建的验收采集器, 重开后核对来源覆盖, 蒙皮偏差与绑定结构"""

from dataclasses import asdict

from ...common import asset
from ...domain.evidence import Fact, Probe
from .core import check as _check
from .settings import SCHEMA


def observe_skin(scope):
    """重开后同时核对来源覆盖、蒙皮偏差和绑定结构

    scope 观测作用域, 含上下文与资产根集合
    返回 (指标到 Fact 的映射, 蒙皮测量明细字典)
    """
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


SKIN = Probe("skin", observe_skin, ("skin_ok",))
