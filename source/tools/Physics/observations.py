"""观测插件 - 物理设置的验收采集器, 读取刚体属性与世界成员并报告无效刚体"""

import math

from ...common import asset
from ...common.status import body_matches
from ...domain.evidence import Fact, Probe


def bodies(scope):
    """统计资产内无效刚体的数量, 同时核对刚体属性与刚体世界成员

    scope 观测作用域, 含上下文与资产根集合
    返回 (指标到 Fact 的映射, 每块碎块的明细列表)
    """
    rows = []
    pieces = asset.shards_of(scope.root)
    for obj, matches in zip(
        pieces, body_matches(scope.root, pieces, scope.context.scene), strict=True
    ):
        body = obj.rigid_body
        mass = body.mass if body else None
        valid = matches and mass is not None and math.isfinite(mass) and mass > 0
        rows.append(
            {
                "name": obj.name,
                "valid": valid,
                "settings_match": matches,
                "mass_kg": mass if mass is not None and math.isfinite(mass) else None,
                "shape": body.collision_shape if body else None,
            }
        )
    n = len(rows)
    return {"invalid_bodies": Fact(sum(not r["valid"] for r in rows), n, n)}, rows


BODIES = Probe("bodies", bodies, ("invalid_bodies",))
