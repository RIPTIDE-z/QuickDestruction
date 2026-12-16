"""版本化的碎块选择与驱动计划预览, 不把用户的实时选择当成目标"""

from ..common import asset, impulse, rigidbody, shards
from ..tools.Drivers.api import compile_assets
from ..tools.MeshFracture.api import merge_shards, split_shards
from ..tools.Physics.api import pin_shards, unpin_shards
from .observations import fragment_ref

EDITORS = {"pin": pin_shards, "unpin": unpin_shards}


def targets(roots, edit):
    mapping = {
        fragment_ref(root, obj): (root, obj) for root in roots for obj in asset.shards_of(root)
    }
    refs = edit["fragments"]
    if not refs or any(ref not in mapping for ref in refs):
        raise ValueError("Expired or unknown fragment reference")
    found = [mapping[ref] for ref in refs]
    owners = {root for root, _ in found}
    if len(owners) != 1:
        raise ValueError("Edit one asset at a time")
    root = found[0][0]
    if edit["operation"] == "merge" and not 2 <= len(found) < len(asset.shards_of(root)):
        raise ValueError("Merge at least two fragments and leave at least two in the result")
    return root, [obj for _, obj in found]


def apply(context, roots, edit):
    """只在未发布的独立候选中编辑, 生成前后成员对应便于核查"""
    _, items = targets(roots, edit)
    operation = edit["operation"]
    if operation in EDITORS:
        EDITORS[operation](items)
        if not all(shards.is_pinned(obj) == (operation == "pin") for obj in items):
            raise ValueError("Pin state mismatch")
        return
    function = split_shards if operation == "split" else merge_shards
    result = function(context, items)
    if not result.created or result.affected != len(edit["fragments"]):
        raise ValueError("Not all selected fragments were edited")


def predict(context, roots, simulation):
    """时间参数从生效配方取得, 不从 GUI 面板回退"""
    timing = impulse.Timing(
        frame_start=simulation.get("frame_start", 0),
        dt=rigidbody.frame_seconds(context.scene, simulation.get("time_scale", 1.0)),
    )
    rows = []
    for root, compiled in zip(roots, compile_assets(context, roots, timing=timing), strict=True):
        plans = [compiled.plan.shards[info.key] for info in compiled.infos]
        events = [event.frame for plan in plans for event in plan.events]
        rows.append(
            {
                "asset_ref": shards.asset_of(root),
                "shards": len(plans),
                "affected": sum(bool(p.events) for p in plans),
                "first_event": min(events, default=None),
                "last_event": max(events, default=None),
            }
        )
    return {
        "prediction": rows,
        "dt": float(timing.dt),
        "frame_start": timing.frame_start,
        "baked": False,
    }
