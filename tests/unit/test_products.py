"""纯 Python 回归: 非线性依赖、跨资产批次、插件冲突和证据不足时的发布判据"""

import json
import logging
from graphlib import CycleError

import pytest

from source.application.review import Reviewer
from source.domain.evidence import Fact, Probe, Profile, Rule
from source.domain.graph import ConfigurationConflict, Product, ProductGraph

LOG = logging.getLogger(__name__)


def test_independent_products():
    """任意注册顺序不应影响拓扑, 共享求解之前不能扩大单个资产的几何重算"""
    nodes = [
        Product("rig", ("bake",)),
        Product("uv", ("mesh",)),
        Product("bake", ("body",), shared=True),
        Product("body", ("mesh",)),
        Product("mesh"),
        Product("export", ("rig",), automatic=False),
    ]
    graph = ProductGraph(nodes)
    assert ProductGraph(reversed(nodes)).order == graph.order
    pending = graph.pending({"b": ["rig", "uv"], "a": ["rig", "uv"]}, {"a": {"body"}, "b": set()})
    LOG.info("仅 a 改物理, 两者共同模拟, 不能自动导出或重算 UV: %s", pending)
    assert pending == {"body": ("a",), "bake": ("a", "b"), "rig": ("a", "b")}
    with pytest.raises(ConfigurationConflict, match="bake"):
        graph.batches(pending, lambda _, member: {"member": member})
    config = {"frames": [1, 2]}
    batches = graph.batches(pending, lambda *_: config)
    config["frames"].append(3)
    assert json.loads(batches[1].recipe) == {"frames": [1, 2]}


def test_graph_errors():
    """拒绝缺失依赖、环、重复标识和隐式外部写入"""
    LOG.info("验证插件装配错误必须在执行前拒绝")
    with pytest.raises(CycleError):
        ProductGraph([Product("a", ("b",)), Product("b", ("a",))])
    for nodes in [
        [Product("a", ("b",))],
        [Product("a"), Product("a")],
        [Product("file", automatic=False), Product("a", ("file",))],
    ]:
        with pytest.raises(ValueError):
            ProductGraph(nodes)


@pytest.mark.parametrize(
    ("sample", "expected"),
    [
        (Fact(0, 1, 1), "passed"),
        (Fact(2, 1, 1), "failed"),
        (Fact(0, 0, 0), "inconclusive"),
        (Fact(0, 2, 3), "inconclusive"),
        (Fact(float("nan"), 1, 1), "inconclusive"),
    ],
)
def test_coverage(sample, expected):
    """接入一个不需要 Blender 的自定义观测器, 比较有效零值与无样本"""
    LOG.info("注入实测值 %s, 期待 %s", sample, expected)
    probe = Probe("test", lambda scope: ({"bad": scope}, []), ("bad",))
    profile = Profile("quality", ("test",), (Rule("bad", "eq", 0, "INVALID"),))
    report = Reviewer([probe], [profile]).review("quality", sample, "test")
    assert report["verification"] == expected
    json.dumps(report, allow_nan=False)
    with pytest.raises(ValueError, match="Duplicate"):
        Reviewer([probe, probe], [profile])
    with pytest.raises(ValueError, match="Missing"):
        Reviewer([], [profile])
