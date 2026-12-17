"""装配观测插件, 将实际读数和判据投影为机器可读报告"""

import math
from dataclasses import asdict, dataclass
from types import MappingProxyType

from ..domain.evidence import Profile, verdict


@dataclass(frozen=True)
class Scope:
    """一次观测的作用域: Blender 上下文与所属资产根集合

    context Blender 上下文
    root 资产根集合
    """

    context: object
    root: object


def indexed(items):
    """拒绝同名插件覆盖或装配顺序改变语义"""
    result = {}
    for item in items:
        if not item.key or item.key in result:
            raise ValueError(f"Duplicate plugin: {item.key}")
        result[item.key] = item
    return MappingProxyType(result)


class Reviewer:
    """构造时校验指标覆盖, 每次检查只运行指定的采集器"""

    def __init__(self, probes, profiles):
        self.probes = indexed(probes)
        self.profiles = indexed(profiles)
        for profile in self.profiles.values():
            available = set()
            for name in profile.probes:
                if name not in self.probes:
                    raise ValueError(f"Missing probe: {name}")
                for metric in self.probes[name].metrics:
                    if metric in available:
                        raise ValueError(f"Ambiguous metric: {metric}")
                    available.add(metric)
            if not profile.rules:
                raise ValueError(f"Empty profile: {profile.key}")
            for rule in profile.rules:
                if rule.metric not in available or rule.operator not in {"eq", "gte", "lte"}:
                    raise ValueError(f"Invalid check: {rule.code}")

    def review(self, profile_key, scope, source):
        """明细与摘要分离, 只向摘要写入有限数值"""
        profile = self.profiles[profile_key]
        facts = {}
        evidence = {}
        for name in profile.probes:
            probe = self.probes[name]
            values, details = probe.collect(scope)
            if set(values) != set(probe.metrics):
                raise ValueError(f"Unexpected observations: {name}")
            facts.update(values)
            evidence[name] = details
        checks = [rule.assess(facts[rule.metric]) for rule in profile.rules]
        observations = [
            {"metric": name, "source": source, **asdict(fact)} for name, fact in facts.items()
        ]
        for row in [*observations, *checks]:
            key = "actual" if "actual" in row else "value"
            if isinstance(row[key], float) and not math.isfinite(row[key]):
                row[key] = None
        return {
            "profile": profile.key,
            "verification": verdict(checks),
            "observations": observations,
            "checks": checks,
            "evidence": evidence,
        }


def assemble(specs, graph_builder):
    """按注册阶段的观测声明构造验收器, 供界面与后台作业共用

    specs StageSpec 序列, 必须已按依赖排序
    graph_builder 构造并返回 ProductGraph 的函数
    返回 已装配的 Reviewer
    """
    graph = graph_builder(specs)
    profiles = []
    probes = []
    for spec in specs:
        if not spec.probes or not spec.rules:
            raise ValueError(f"Missing observations for {spec.stage_id}")
        needed = graph.dependencies([spec.stage_id])
        chain = [item for item in specs if item.stage_id in needed]
        profiles.append(
            Profile(
                spec.stage_id,
                tuple(p.key for item in chain for p in item.probes),
                tuple(r for item in chain for r in item.rules),
            )
        )
        probes.extend(spec.probes)
    return Reviewer(probes, profiles)
