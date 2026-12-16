"""产物依赖与批次规划, 输入仅包含资产标识、状态和已展开的配置"""

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from graphlib import TopologicalSorter
from types import MappingProxyType


@dataclass(frozen=True)
class Product:
    """一项产物的直接依赖, 独立分支不因注册顺序而相互失效"""

    key: str
    needs: tuple[str, ...] = ()
    automatic: bool = True
    shared: bool = False


@dataclass(frozen=True)
class Batch:
    """将参数冻结为规范 JSON, 执行期间不再引用可变的面板或场景对象"""

    product: str
    members: tuple[str, ...]
    recipe: str


class ConfigurationConflict(ValueError):
    """共同计算必须对所有参与者使用同一配置"""

    def __init__(self, product, members):
        self.product = product
        self.members = members
        super().__init__(f"Conflicting settings for {product}: {', '.join(members)}")


class ProductGraph:
    """装配时验证依赖并排序, 查询和执行共享同一份图"""

    def __init__(self, products: Iterable[Product]):
        nodes = {}
        for node in products:
            if not node.key or node.key in nodes or node.key == "source":
                raise ValueError(f"Invalid or duplicate product: {node.key}")
            nodes[node.key] = node
        # graphlib 会自动创建缺失节点, 提前检查才能发现插件漏注册
        edges = {}
        for key, node in sorted(nodes.items()):
            missing = set(node.needs).difference(nodes)
            if missing:
                raise ValueError(f"Missing dependencies of {key}: {sorted(missing)}")
            if node.automatic and any(not nodes[parent].automatic for parent in node.needs):
                raise ValueError(f"Automatic product depends on explicit operation: {key}")
            edges[key] = sorted(node.needs)
        self.nodes = MappingProxyType(nodes)
        self.order = tuple(TopologicalSorter(edges).static_order())

    def dependencies(self, goals: Iterable[str]) -> set[str]:
        """向上收集目标本身及其全部前置产物"""
        required = set(goals)
        if unknown := required.difference(self.nodes):
            raise ValueError(f"Unknown products: {sorted(unknown)}")
        for key in reversed(self.order):
            if key in required:
                required.update(self.nodes[key].needs)
        return required

    def pending(self, goals: Mapping[str, Iterable[str]], dirty: Mapping[str, set[str]]):
        """按资产分别传播变化, 只有共同求解节点才向同组其他资产扩散"""
        needed = {member: self.dependencies(targets) for member, targets in goals.items()}
        changed = {member: set() for member in needed}
        result = {}
        for key in self.order:
            node = self.nodes[key]
            group = sorted(member for member, targets in needed.items() if key in targets)
            rebuild = [
                member
                for member in group
                if key in dirty[member] or not changed[member].isdisjoint(node.needs)
            ]
            if not rebuild:
                continue
            members = tuple(group if node.shared else rebuild)
            result[key] = members
            for member in members:
                changed[member].add(key)
        return result

    def batches(self, pending, resolve):
        """先完成全图参数校验, 再允许执行第一项写操作"""
        result = []
        for key in self.order:
            if key not in pending:
                continue
            groups = {}
            for member in pending[key]:
                recipe = json.dumps(resolve(key, member), sort_keys=True, allow_nan=False)
                groups.setdefault(recipe, []).append(member)
            if self.nodes[key].shared and len(groups) > 1:
                raise ConfigurationConflict(key, pending[key])
            result.extend(Batch(key, tuple(members), recipe) for recipe, members in groups.items())
        return tuple(result)
