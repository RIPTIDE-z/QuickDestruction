"""阶段入口 - 游戏导出 (Stage 5): 将绑定导出为 FBX 并记录导出配方"""

from pathlib import Path
from typing import NamedTuple

from ...common import asset, busy
from ...common.names import first_non_ascii
from ...common.status import CURRENT, rig_status
from ...domain.evidence import Fact
from ...framework.pipeline import STAGE_EXPORT
from .core import fbx
from .errors import ExportError
from .settings import SCHEMA, complete_config

__all__ = (
    "Progress",
    "clear_export",
    "existing_files",
    "export_fbx",
    "export_paths",
    "export_steps",
    "needs_directory",
)

STALE_MESSAGE = "The rig is outdated; build it again"
NON_ASCII_MESSAGE = (
    'Name "{name}" is not ASCII; rename it or turn off ASCII Names Only in the rig settings'
)


class Progress(NamedTuple):
    """导出阶段推进进度"""

    done: int
    total: int


def _values(config):
    """补全引擎联动后校验并得到只读参数值"""
    return SCHEMA.resolve(complete_config(config))


def existing_files(root, config):
    """导出会写到的文件里已经存在的"""
    return fbx.existing_files(root, _values(config))


def export_paths(roots, config):
    """一组资产导出会写到的全部文件路径"""
    return fbx.all_targets(list(roots), _values(config))


def needs_directory(config):
    """导出目录是否还定不下来"""
    return fbx.directory_missing(_values(config))


def _export_one(context, root, values, overwrite):
    """导出单个资产的绑定并写入导出记录与配方 (调用方负责运行锁)"""
    asset.validate([root])
    record = asset.rig_record(root)
    if record is None:
        raise ExportError(fbx.NOT_BUILT_MESSAGE)
    if rig_status(root, context.scene).state != CURRENT:
        raise ExportError(STALE_MESSAGE)
    if record.get("ascii"):
        bad = first_non_ascii(fbx.export_names(root, values))
        if bad is not None:
            raise ExportError(NON_ASCII_MESSAGE, name=bad)
    paths = fbx.export_files(context, root, values, overwrite)
    asset.set_export_record(root, {"rig": record["id"], "files": [str(path) for path in paths]})
    asset.set_recipe(root, STAGE_EXPORT, {key: getattr(values, key) for key in SCHEMA.specs})
    return paths


def observe_export(scope):
    """本地文件检查只用于已授权的导出目录, 引擎兼容性需单独回读"""
    record = asset.export_record(scope.root) or {}
    paths = [Path(p) for p in record.get("files", ())]
    sizes = {p.name: p.stat().st_size if p.is_file() else 0 for p in paths}
    n = len(paths)
    return {
        "export_complete": Fact(bool(n and len(sizes) == n and all(sizes.values())), n, n, "bool")
    }, sizes


def export_fbx(context, root, config, overwrite=False):
    """导出资产的绑定; 没有构建或绑定已过期时拒绝导出"""
    busy.ensure_idle()
    return _export_one(context, root, _values(config), overwrite)


def export_steps(context, roots, config, *, overwrite=False):
    """导出阶段生成器: 供管线显式调度使用, 调用方持有运行锁"""
    roots = list(roots)
    values = _values(config)
    # 必须在第一份文件落盘之前排除整个批次的冲突
    paths = fbx.all_targets(roots, values)
    if not overwrite:
        for path in paths:
            if path.exists():
                raise ExportError(fbx.EXISTS_MESSAGE, path=str(path))
    total = len(roots)
    written = []
    for index, root in enumerate(roots):
        yield Progress(index, total)
        written.extend(_export_one(context, root, values, overwrite))
    yield Progress(total, total)
    return written


def clear_export_unlocked(_context, roots):
    """内部无锁清除导出记录, 供管线级联回退与持锁任务调度使用"""
    roots = list(roots)
    asset.validate(roots)
    cleared = 0
    for root in roots:
        if asset.export_record(root) is not None:
            asset.clear_export_record(root)
            cleared += 1
    return cleared


def clear_export(context, roots):
    """清除资产上的导出记录 (不删除磁盘上已写出的 FBX 文件)"""
    busy.ensure_idle()
    return clear_export_unlocked(context, roots)
