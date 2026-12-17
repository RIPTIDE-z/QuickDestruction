"""证据与判定: 判据独立于采集工具, 单项失败与覆盖不足分开报告"""

import math
from collections.abc import Callable
from dataclasses import asdict, dataclass
from operator import eq, ge, le


@dataclass(frozen=True)
class Fact:
    """一个实测值及其有效分母, 需要明细时通过证据引用展开"""

    value: int | float | bool | None
    checked: int
    total: int
    unit: str = "count"


@dataclass(frozen=True)
class Rule:
    """一条验收规则: 指标, 比较方式, 期望值与错误码"""

    metric: str
    operator: str
    expected: int | float | bool
    code: str

    def assess(self, fact: Fact):
        """采样不足或无效数值不能给出通过结论"""
        compare = {"eq": eq, "gte": ge, "lte": le}[self.operator]
        valid = (
            fact.value is not None and math.isfinite(fact.value) and 0 < fact.checked == fact.total
        )
        status = "inconclusive"
        if valid:
            status = "passed" if compare(fact.value, self.expected) else "failed"
        return {**asdict(self), "actual": fact.value, "status": status}


@dataclass(frozen=True)
class Probe:
    """采集函数只读取现场, 业务目标和实测结果绝不混用"""

    key: str
    collect: Callable
    metrics: tuple[str, ...]


@dataclass(frozen=True)
class Profile:
    """同一个测量结果可以用于多项验收策略"""

    key: str
    probes: tuple[str, ...]
    rules: tuple[Rule, ...]


def verdict(checks):
    """已证实的违规优先, 无检查或未能测量时拒绝自动发布"""
    states = {item["status"] for item in checks}
    if "failed" in states:
        return "failed"
    return "passed" if states == {"passed"} else "inconclusive"
