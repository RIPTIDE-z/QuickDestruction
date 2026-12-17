"""观测插件 - 模拟烘焙的验收采集器, 从实际播放变换独立测量运动与事件"""

import hashlib
import math
from array import array

from ...common import asset, drivers, shards
from ...common.status import (
    CURRENT,
    contacts,
    keyframe_issues,
    scheduled,
    simulation_status,
)
from ...domain.evidence import Fact, Probe


def playback(scope):
    """从实际播放变换独立计算运动, 不能把烘焙时的统计当作回放结果

    scope 观测作用域, 含上下文与资产根集合
    返回 (指标到 Fact 的映射, 播放明细字典)
    """
    scene = scope.context.scene
    record = asset.sim_record(scope.root)
    if issues := keyframe_issues(scope.root) or drivers.collider_issues(scope.context, record):
        return {"motion_matches": Fact(False, 1, 1, "bool")}, {"issues": issues}
    pieces = asset.shards_of(scope.root)
    first, last = record["frame_start"], record["frame_end"]
    if not pieces or last <= first or last - first > 10000:
        return {"motion_matches": Fact(None, 0, len(pieces), "bool")}, []
    old = scene.frame_current, scene.frame_subframe
    starts = []
    anchored = set(record.get("anchored", ()))
    rows = [
        {
            "name": p.name,
            "path": list(shards.path_of(p)),
            "first_move": None,
            "anchored": i in anchored,
            "peak_distance": 0.0,
            "peak_angle": 0.0,
        }
        for i, p in enumerate(pieces)
    ]
    events = contacts(record)
    by_path = {tuple(event["path"]): event for event in events or ()}
    planned = scheduled(record)
    sources = {}
    for event in planned or ():
        sources.setdefault(tuple(event["path"]), []).append(event)
    for row in rows:
        row["contact"] = by_path.get(tuple(row["path"]))
        row["scheduled"] = sources.get(tuple(row["path"]), []) if planned is not None else None
    tracks = hashlib.sha256()
    try:
        for frame in range(first, last + 1):
            scene.frame_set(frame)
            graph = scope.context.evaluated_depsgraph_get()
            for index, piece in enumerate(pieces):
                world = piece.evaluated_get(graph).matrix_world
                tracks.update(array("f", (v for axis in world for v in axis)))
                location, rotation, _scale = world.decompose()
                if frame == first:
                    starts.append((location, rotation))
                origin, initial = starts[index]
                row = rows[index]
                distance = (location - origin).length
                angle = initial.rotation_difference(rotation).angle
                if not math.isfinite(distance + angle):
                    return {"motion_matches": Fact(None, 0, len(pieces), "bool")}, rows
                row["peak_distance"] = max(row["peak_distance"], distance)
                row["peak_angle"] = max(row["peak_angle"], angle)
                if row["first_move"] is None and max(distance, angle) > shards.STATIC_EPSILON:
                    row["first_move"] = frame
    finally:
        scene.frame_set(old[0], subframe=old[1])
    moved = sum(
        max(row["peak_distance"], row["peak_angle"]) > shards.STATIC_EPSILON for row in rows
    )
    n = len(rows) * (last - first + 1)
    stable = not any(r["anchored"] and r["first_move"] is not None for r in rows)
    current = simulation_status(scope.root, scene).state == CURRENT
    return {
        "motion_matches": Fact(current and stable and moved == record["moved"], n, n, "bool")
    }, {
        "frames": [first, last],
        "track_hash": tracks.hexdigest(),
        "contact_count": len(events) if events is not None else None,
        "contact_hash": hashlib.sha256(
            (record["contacts_json"] + record.get("scheduled_json", "")).encode()
        ).hexdigest()
        if events is not None
        else None,
        "anchored_stable": stable,
        "session": record["run"],
        "settings": asset.runs(scene).get(record["run"], {}).get("settings"),
        "moved": moved,
        "tracks": rows,
    }


PLAYBACK = Probe("playback", playback, ("motion_matches",))
