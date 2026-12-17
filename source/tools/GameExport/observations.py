"""观测插件 - 游戏导出的验收采集器, 核对导出的本地文件是否完整存在"""

from pathlib import Path

from ...common import asset
from ...domain.evidence import Fact, Probe


def observe_export(scope):
    """本地文件检查只用于已授权的导出目录, 引擎兼容性需单独回读

    scope 观测作用域, 含上下文与资产根集合
    返回 (指标到 Fact 的映射, 文件名到文件大小的明细字典)
    """
    record = asset.export_record(scope.root) or {}
    paths = [Path(p) for p in record.get("files", ())]
    sizes = {p.name: p.stat().st_size if p.is_file() else 0 for p in paths}
    n = len(paths)
    return {
        "export_complete": Fact(bool(n and len(sizes) == n and all(sizes.values())), n, n, "bool")
    }, sizes


FILES = Probe("files", observe_export, ("export_complete",))
