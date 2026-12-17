"""烘焙流程 - 写入会话设置与交接关键帧, 逐帧推进并采样, 写成烘焙动作后经 StageTransaction 提交

四条事务轨道各司其职:
    - tx.scratch   会话临时世界设置, 世界成员, 刚体开关与原始帧号 (无论成败必然还原)
    - tx.mutations 碎块动画, 位姿, 资产模拟记录与配方 (仅失败或取消时撤回)
    - tx.ledger    临时动作, 成果动作与飞行动作 (仅失败或取消时回收)
    - tx.retire    提交成功后安全删除临时动作, 过期飞行动作, 旧成果动作与旧绑定
"""

import json
import traceback
import uuid
from dataclasses import dataclass, replace
from time import perf_counter
from typing import NamedTuple

import bpy
from mathutils import Vector

from ....common import asset, impulse, rigidbody, shards, status
from ....common.shards import STATIC_EPSILON
from ....common.transaction import StageTransaction
from ....framework.pipeline import STAGE_SIMULATION
from ..constants import PENDING_PREFIX, PENDING_STAGE, RESULT_PREFIX, STAGE
from ..settings import SCHEMA
from . import collider, flight, keys
from .session import build


class Progress(NamedTuple):
    """推进进度: 已推进的帧数与总帧数"""

    done: int
    total: int


@dataclass(frozen=True)
class SimulationResult:
    """一次烘焙的结果"""

    run_id: str
    frames: int
    shards: int
    moved: int
    rehandoffs: int
    clamped: int
    blocked: int
    frozen: int
    excluded: int
    substeps: int
    raised: bool
    suggested: int
    capped: bool
    seconds: float


def _set_world(session, scratch):
    """会话期间的世界设置: 帧范围与求解设置; 点缓存起止帧按不会被互相钳制的顺序写入"""
    world, settings = session.world, session.settings
    scratch.set(world, "enabled", True)
    scratch.set(world, "substeps_per_frame", settings["substeps"])
    scratch.set(world, "solver_iterations", settings["solver_iterations"])
    scratch.set(world, "time_scale", settings["time_scale"])
    cache = world.point_cache
    order = ("frame_start", "frame_end")
    if session.frame_start >= cache.frame_end:
        order = ("frame_end", "frame_start")
    for name in order:
        scratch.set(cache, name, getattr(session, name))


def _exclude_others(session, scratch):
    """刚体世界里不参与本次会话的资产碎块临时移出, 结束时再放回"""
    taking = {
        participant.shard.name for participant in session.participants if not _excluded(participant)
    }
    members = session.world.collection.objects
    for obj in list(members):
        if shards.asset_of(obj) is not None and obj.name not in taking:
            members.unlink(obj)
            scratch.add(lambda obj=obj: members.link(obj))


def _excluded(participant):
    """被区域排除的碎块: 不进刚体世界, 不带动画, 停在静止姿态"""
    return participant.plan.mode == impulse.EXCLUDED


def _static(participant, *, has_colliders=False):
    """整段都不会动的碎块: 被排除的, 锚定的, 以及无碰撞体驱动时没有任何起动事件的冻结碎块"""
    mode = participant.plan.mode
    if mode in (impulse.ANCHORED, impulse.EXCLUDED):
        return True
    return mode == impulse.FROZEN and not participant.plan.events and not has_colliders


def _set_body(participant, scratch, *, has_colliders=False):
    """按激活方式设置刚体"""
    if _excluded(participant):
        return
    body = participant.shard.rigid_body
    mode = participant.plan.mode
    scratch.set(body, "enabled", True)
    scratch.set(
        body, "type", "PASSIVE" if _static(participant, has_colliders=has_colliders) else "ACTIVE"
    )
    scratch.set(body, "kinematic", mode == impulse.FROZEN)
    scratch.set(body, "use_deactivation", True)
    scratch.set(body, "use_start_deactivated", mode == impulse.SLEEPING)


def _prepare_shard(participant, pending, session, mutations, *, has_colliders=False):
    """碎块回到静止姿态, 改用四元数旋转, 绑定临时动作并写下起始帧与预先确定的首次交接"""
    shard = participant.shard
    keys.remember_animation(shard, mutations)
    mutations.set(shard, "rotation_mode", "QUATERNION")
    mutations.set(shard, "matrix_world", participant.rest.copy())
    if _static(participant, has_colliders=has_colliders):
        shard.animation_data_create().action = None
        return
    location, rotation, _scale = participant.rest.decompose()
    frozen = participant.plan.mode == impulse.FROZEN
    curves = keys.bind(shard, pending, kinematic=True)
    keys.key_kinematic(curves, session.frame_start, frozen)
    keys.key_pose(curves, session.frame_start, location, rotation)
    events = participant.plan.events
    if frozen and events:
        event = session.walls.first_event(participant)
        keys.key_handoff(curves, event.frame, location, rotation, event, session.dt)
    participant.curves = curves


def _prepare(context, session, tx, *, has_colliders=False):
    """写入会话期间的全部设置, 返回 {资产标识: 临时动作}"""
    _set_world(session, tx.scratch)
    _exclude_others(session, tx.scratch)
    pending = {}
    for root in session.roots:
        action = tx.track("actions", bpy.data.actions.new(PENDING_PREFIX + root.name))
        asset.claim(action, shards.asset_of(root), PENDING_STAGE)
        pending[shards.asset_of(root)] = action
    for participant in session.participants:
        _set_body(participant, tx.scratch, has_colliders=has_colliders)
        _prepare_shard(
            participant,
            pending[participant.asset_id],
            session,
            tx.mutations,
            has_colliders=has_colliders,
        )
    ordered = [
        participant.shard for participant in session.participants if not _excluded(participant)
    ]
    # 只撤回本次临时链接, 保留会话前已在世界中的成员
    added = [o for o in ordered if not rigidbody.in_world(session.world, o)]
    tx.scratch.add(lambda: rigidbody.unlink(session.world, added))
    rigidbody.link(session.world, added)
    if has_colliders:
        collider.prepare_bodies(context, session, tx.scratch)
    return pending


def _online_events(session, *, has_colliders=False):
    """推进途中才写的交接: 冻结碎块的第二次及以后的事件, 其他激活方式的全部事件"""
    schedule = {}
    for participant in session.participants:
        events = participant.plan.events
        if _static(participant, has_colliders=has_colliders):
            continue
        if participant.plan.mode == impulse.FROZEN:
            events = events[1:]
        for event in events:
            schedule.setdefault(event.frame, []).append((participant, event))
    return schedule


def _static_first_frames(session):
    """预编译了首次事件的冻结碎块按首次事件帧分组, 供碰撞体跟踪器在到期时跳过重复触发"""
    by_frame = {}
    for participant in session.participants:
        if participant.plan.mode == impulse.FROZEN and participant.plan.events:
            by_frame.setdefault(participant.plan.events[0].frame, []).append(participant)
    return by_frame


def _sample(samples, participant):
    """记下碎块当前的位置与朝向, 四元数与上一帧保持同一符号"""
    location, rotation, _scale = participant.shard.matrix_world.decompose()
    track = samples[participant.shard.name]
    if track[1] and rotation.dot(track[1][-1]) < 0.0:
        rotation = -rotation
    track[0].append(location)
    track[1].append(rotation)


def _carry_motion(samples, participant, matrix, event, dt):
    """途中起动的事件叠加在碎块当时的速度上"""
    track = samples.get(participant.shard.name)
    if not track or not track[0]:
        return event
    velocity, spin = keys.motion(track[0][-1], track[1][-1], matrix, dt)
    return replace(
        event,
        velocity=tuple(Vector(event.velocity) + velocity),
        spin=tuple(Vector(event.spin) + spin),
    )


def _apply_collider_frame(context, session, tracker, first_frames, frame):
    """处理单帧的碰撞体在线触发与交接写入, 返回本帧新增的交接次数"""
    for participant in first_frames.get(frame, ()):
        tracker.mark_triggered(participant)
    triggered = tracker.step(frame, context.evaluated_depsgraph_get())
    # 先将本帧所有新触发的碎块全部从静止墙中释放, 避免同帧起飞的邻块互相误挡
    for participant, *_ in triggered:
        session.walls.release(participant, frame)
    for participant, event, is_direct, name, point, origin_frame in triggered:
        matrix = participant.shard.matrix_world
        event = collider.safe_handoff_event(session.walls, participant, matrix, event, is_direct)
        # 记录安全约束之后实际交给求解器的速度, 与后续实测位移分开
        tracker.events.setdefault(participant.asset_id, []).append(
            {
                "driver": name,
                "frame": frame,
                "contact_frame": origin_frame,
                "point": point,
                "kind": "direct" if is_direct else "wave",
                "path": shards.path_of(participant.shard),
                "velocity": tuple(event.velocity),
                "spin": tuple(event.spin),
            }
        )
        location, rotation, _scale = matrix.decompose()
        keys.key_handoff(participant.curves, frame, location, rotation, event, session.dt)
    return len(triggered)


def _run(context, session, tracker):
    """逐帧推进: 先求值这一帧, 再处理到期的静态再交接与碰撞体实时触发, 最后采样; 每帧产出进度"""
    scene = session.scene
    has_colliders = tracker.active
    schedule = _online_events(session, has_colliders=has_colliders)
    first_frames = _static_first_frames(session) if has_colliders else {}
    sampled = [
        participant
        for participant in session.participants
        if not _static(participant, has_colliders=has_colliders)
    ]
    samples = {participant.shard.name: ([], []) for participant in sampled}
    total = session.frame_end - session.frame_start + 1
    rehandoffs = 0
    if has_colliders:
        # 预采样起始帧前一帧的碰撞体位姿, 使碰撞体在起始帧 (如第 0 帧) 接触时也能立刻算出速度并触发
        scene.frame_set(session.frame_start - 1)
        tracker.prime(context.evaluated_depsgraph_get())
    for index, frame in enumerate(range(session.frame_start, session.frame_end + 1)):
        if has_colliders:
            # 在 Bullet 求值本帧之前关闭已到期的碰撞体碰撞层, 使该帧起碎块彻底自由扩散
            tracker.sync_collisions(frame)
        scene.frame_set(frame)
        for participant, event in schedule.get(frame, ()):
            matrix = participant.shard.matrix_world
            event = _carry_motion(samples, participant, matrix, event, session.dt)
            event = session.walls.limit(participant, matrix, event)
            location, rotation, _scale = matrix.decompose()
            keys.key_handoff(participant.curves, frame, location, rotation, event, session.dt)
            rehandoffs += 1
        if has_colliders:
            rehandoffs += _apply_collider_frame(context, session, tracker, first_frames, frame)
        for participant in sampled:
            _sample(samples, participant)
        yield Progress(index + 1, total)
    return samples, rehandoffs


def _moved(track):
    """整段采样里是否离开过第一帧的位姿"""
    locations, rotations = track
    first_location, first_rotation = locations[0], rotations[0]
    return any(
        (location - first_location).length > STATIC_EPSILON
        or first_rotation.rotation_difference(rotation).angle > STATIC_EPSILON
        for location, rotation in zip(locations, rotations, strict=True)
    )


def _write_results(session, samples, ledger):
    """为每个资产建烘焙动作, 动过的碎块写逐帧关键帧, 没动的碎块不带动画停在静止姿态"""
    finals = {}
    for root in session.roots:
        asset_id = shards.asset_of(root)
        action = ledger.track("actions", bpy.data.actions.new(RESULT_PREFIX + root.name))
        asset.claim(action, asset_id, STAGE)
        finals[asset_id] = action
    frames = list(range(session.frame_start, session.frame_end + 1))
    moved = dict.fromkeys(finals, 0)
    expected = {key: {} for key in finals}
    for participant in session.participants:
        shard = participant.shard
        track = samples.get(shard.name)
        row = {"poses": "", "slot": ""}
        expected[participant.asset_id][str(tuple(shards.path_of(shard)))] = row
        if track is not None and _moved(track):
            # 先保存求解样本的指纹, 再写曲线, 避免把错误的写入当作基线
            row["poses"] = "".join(
                status.pose_digest(loc, rot) for loc, rot in zip(*track, strict=True)
            )
            keys.write_track(shard, finals[participant.asset_id], frames, *track)
            row["slot"] = shard.animation_data.action_slot.identifier
            moved[participant.asset_id] += 1
            continue
        shard.animation_data_create().action = None
        shard.matrix_world = participant.rest
    return finals, moved, expected


def _restore_sim_recipe(root, previous):
    """恢复资产上记录的模拟阶段配方"""
    if previous is None:
        recipes = asset.all_recipes(root)
        recipes.pop(STAGE_SIMULATION, None)
        asset.set_all_recipes(root, recipes)
    else:
        asset.set_recipe(root, STAGE_SIMULATION, previous)


def _remember_records(session, mutations):
    """提交前记下各资产的模拟记录, 配方与场景会话记录, 提交中途失败时恢复"""
    runs = asset.runs(session.scene)
    mutations.add(lambda: asset.set_runs(session.scene, runs))
    for root in session.roots:
        record, action = asset.sim_record(root), asset.sim_action(root)
        previous_recipe = asset.recipe_of(root, STAGE_SIMULATION)
        if record is None:
            mutations.add(lambda root=root: asset.clear_sim_result(root))
        else:
            mutations.add(lambda r=root, rec=record, act=action: asset.set_sim_result(r, rec, act))
        mutations.add(lambda r=root, p=previous_recipe: _restore_sim_recipe(r, p))


def _anchored_ordinals(session):
    """每个资产里设计上静止的碎块序号: 被手动固定, 底部锚定, 区域锚定或区域排除的"""
    ordinals = {}
    counts = {}
    for item in session.participants:
        found = ordinals.setdefault(item.asset_id, [])
        position = counts.get(item.asset_id, 0)
        counts[item.asset_id] = position + 1
        if item.plan.mode in (impulse.ANCHORED, impulse.EXCLUDED):
            found.append(position)
    return ordinals


def _write_commit(session, finals, moved, values, mutations, tracker, expected):
    """写入会话与资产的模拟记录及配方, 让各资产指向新成果动作"""
    _remember_records(session, mutations)
    run_id = uuid.uuid4().hex
    anchored = _anchored_ordinals(session)
    # 保留同帧合并前的来源供排查, 计划事件并不保证运动
    scheduled = {}
    for item in session.participants:
        for frame, name, role in item.plan.scheduled:
            if frame <= session.frame_end:
                scheduled.setdefault(item.asset_id, []).append(
                    {
                        "path": shards.path_of(item.shard),
                        "frame": frame,
                        "driver": name,
                        "role": role,
                    }
                )
    recipe = {key: getattr(values, key) for key in SCHEMA.specs}
    revisions = {}
    for root in session.roots:
        revisions[shards.asset_of(root)] = asset.physics_record(root)["rev"]
    old_actions = []
    for root in session.roots:
        asset_id = shards.asset_of(root)
        old_actions.append((asset.sim_action(root), asset_id))
        record = {
            "run": run_id,
            "tracks_json": json.dumps(expected[asset_id], separators=(",", ":")),
            "slots_json": json.dumps({k: r["slot"] for k, r in expected[asset_id].items()}),
            "colliders_json": json.dumps(tracker.samples),
            "physics_rev": revisions[asset_id],
            "frame_start": session.frame_start,
            "frame_end": session.frame_end,
            "moved": moved[asset_id],
            "anchored": anchored[asset_id],
            "scheduled_json": json.dumps(
                scheduled.get(asset_id, []), separators=(",", ":"), ensure_ascii=False
            ),
            "contacts_json": json.dumps(
                tracker.events.get(asset_id, []), allow_nan=False, separators=(",", ":")
            ),
        }
        asset.set_sim_result(root, record, finals[asset_id])
        asset.set_recipe(root, STAGE_SIMULATION, recipe)
    bindings = {
        shards.asset_of(r): status.simulation_binding(r, asset.sim_record(r)) for r in session.roots
    }
    run = {
        "assets": revisions,
        "bindings": bindings,
        **session.signatures,
        "settings": session.settings,
    }
    asset.add_run(session.scene, run_id, run)
    return run_id, old_actions


def _remove_action(action):
    """删除一个动作, 失败时只打印堆栈"""
    try:
        bpy.data.actions.remove(action)
    except Exception:
        traceback.print_exc()


def _schedule_retirements(tx, session, finals, pending, flights, old_actions):
    """把临时动作, 过期飞行动作, 旧成果动作与旧绑定登记到事务提交后淘汰队列"""
    for action in pending.values():
        tx.retire(lambda a=action: _remove_action(a))
    tx.retire(lambda: [_remove_action(a) for a in flight.stale(session.scene, flights)])
    for action, asset_id in old_actions:
        stale = action is not None and action not in finals.values()
        if stale and asset.owned(action, asset_id, STAGE):
            tx.retire(lambda a=action: _remove_action(a))
    for root in session.roots:
        tx.retire(lambda r=root: asset.discard_rig(r))


def bake_steps(context, roots, values):
    """烘焙的生成器: 每推进一帧产出一次 Progress; 中途关闭时由 StageTransaction 撤回全部改动"""
    started = perf_counter()
    session = build(context, roots, values)
    tracker = collider.ColliderTracker(session)
    has_colliders = tracker.active
    original_frame = session.scene.frame_current
    with StageTransaction() as tx:
        # 原始当前帧登记在 scratch 最底部, 退出时晚于临时世界撤回执行
        tx.scratch.add(lambda: session.scene.frame_set(original_frame))
        pending = _prepare(context, session, tx, has_colliders=has_colliders)
        samples, rehandoffs = yield from _run(context, session, tracker)
        finals, moved, expected = _write_results(session, samples, tx.ledger)
        flights = flight.write(session, tx.ledger, tx.mutations)
        run_id, old_actions = _write_commit(
            session, finals, moved, values, tx.mutations, tracker, expected
        )
        _schedule_retirements(tx, session, finals, pending, flights, old_actions)
        tx.commit()
    frames = session.frame_end - session.frame_start + 1
    frozen_count = sum(
        1
        for item in session.participants
        if item.plan.mode == impulse.FROZEN
        and (
            (not has_colliders and not item.plan.events)
            or (
                has_colliders
                and (item.shard.name not in samples or not _moved(samples[item.shard.name]))
            )
        )
    )
    return SimulationResult(
        run_id=run_id,
        frames=frames,
        shards=len(session.participants),
        moved=sum(moved.values()),
        rehandoffs=rehandoffs,
        clamped=session.clamped,
        blocked=session.walls.blocked,
        frozen=frozen_count,
        excluded=sum(1 for item in session.participants if _excluded(item)),
        substeps=session.settings["substeps"],
        raised=session.settings["substeps"] > session.settings["requested"],
        suggested=session.suggested,
        capped=session.capped,
        seconds=perf_counter() - started,
    )
