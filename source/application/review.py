"""装配观测插件, 将实际读数和判据投影为机器可读报告"""

import math
from dataclasses import asdict
from types import MappingProxyType

from ..domain.evidence import verdict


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
