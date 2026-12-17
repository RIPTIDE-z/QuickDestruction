"""碰撞体驱动解算 - 逐帧检测动画网格与冻结碎块的接触, 实时解冻被撞碎块并按中心波前向外扩散

使用方式:
    1. prepare_bodies 在烘焙会话开始前将开启 physical_collision 的碰撞体临时作为动画被动刚体加入刚体世界
    2. ColliderTracker 在 _run 逐帧推进中调用 step(frame, depsgraph), 返回当前帧需要交接的 交接记录列表
    3. 触碰任意碎块前, 全部冻结碎块保持 kinematic=True 纹丝不动; 直接碰到的碎块按碰撞体局部速度立刻飞出,
       周边扩散半径内的碎块按 wave_speed 延迟向外波纹解冻
"""

import math
import random
from dataclasses import dataclass
from typing import NamedTuple

from mathutils import Vector
from mathutils.bvhtree import BVHTree

from ....common import drivers, impulse, rigidbody, shards
from ....common.blender_context import evaluated_mesh, mesh_edit, vertex_coordinates
from ....common.geometry import is_not_closed, point_inside
from ..errors import SimulationError

# 连续扫掠单帧最多切分的子步数, 防止高速穿过薄玻璃时漏判接触同时控制耗时上限
MAX_SWEEP_SUBSTEPS = 8
# 触发连续扫掠的最小步长基准, 世界单位
MIN_SWEEP_STEP = 0.04
# 扩散波方向里撞击体前进方向与径向扩散方向的混合权重 (顺穿透飞出并向四周张开)
WAVE_FORWARD_WEIGHT = 0.6
WAVE_RADIAL_WEIGHT = 0.4


@dataclass
class _ShardProxy:
    """参与碰撞体检测的一块静止碎块代理"""

    participant: object
    key: str
    asset_id: str
    center: Vector
    low: Vector
    high: Vector
    world_verts: list
    polygons: list
    mass: float
    tree: BVHTree | None = None

    def bvh(self):
        """惰性构建碎块世界坐标求交树, 仅粗包围盒命中时才创建"""
        if self.tree is None:
            self.tree = BVHTree.FromPolygons(self.world_verts, self.polygons)
        return self.tree


@dataclass
class _ColliderState:
    """单个碰撞体网格的驱动快照, 封闭性, 碰撞开关状态与上一帧世界顶点"""

    snapshot: drivers.DriverSnapshot
    obj: object
    closed: bool | None = None
    collision_disabled: bool = False
    prev_verts: list | None = None
    prev_polygons: list | None = None
    prev_center: Vector | None = None


def collider_snapshots(snapshots):
    """从驱动快照列表里筛选出全部碰撞体驱动"""
    return [item for item in snapshots if item.role == drivers.COLLIDER]


def _restore_collections(body, original):
    """把刚体的 20 位碰撞层布尔数组恢复为会话前的原始值"""
    for idx, flag in enumerate(original):
        body.collision_collections[idx] = flag


def prepare_bodies(context, session, scratch):
    """烘焙期间把开启真实碰撞的碰撞体网格临时设为动画被动刚体, 结束时由 scratch 完整还原

    context Blender 上下文
    session 模拟会话
    scratch 会话临时变更日志
    """
    world = session.world
    scene = session.scene
    for item in collider_snapshots(session.snapshots):
        if not item.physical_collision:
            continue
        obj = scene.objects.get(item.name)
        if obj is None or obj.type != "MESH":
            continue
        had_body = obj.rigid_body is not None
        was_linked = rigidbody.in_world(world, obj)
        if not had_body:
            rigidbody.link(world, [obj])
            scratch.add(lambda o=obj: rigidbody.remove_bodies(context, [o]))
        elif not was_linked:
            rigidbody.link(world, [obj])
            scratch.add(lambda o=obj: rigidbody.unlink(world, [o]))
        body = obj.rigid_body
        if body is None:
            continue
        if had_body:
            saved_cols = tuple(body.collision_collections)
            scratch.add(lambda b=body, cols=saved_cols: _restore_collections(b, cols))
        scratch.set(body, "enabled", True)
        scratch.set(body, "type", "PASSIVE")
        scratch.set(body, "kinematic", True)
        scratch.set(body, "collision_shape", "MESH")
        scratch.set(body, "mesh_source", "DEFORM")
        # 开启碰撞边际增强薄玻璃与开放角色网格的 Bullet 推开稳定性, 减少高速穿模
        scratch.set(body, "use_margin", True)
        scratch.set(body, "collision_margin", min(max(item.contact_margin, 0.005), 0.04))


def _world_mesh_data(obj, depsgraph, samples, *, check_closed=False):
    """取出物体在当前帧求值后的世界顶点, 面索引列表, 质心与可选封闭性判定"""
    with evaluated_mesh(obj, depsgraph) as (evaluated, mesh):
        if mesh is None or not mesh.vertices or not mesh.polygons:
            raise SimulationError(
                "Empty evaluated collider: {name} at frame {frame}",
                name=obj.name,
                frame=depsgraph.scene.frame_current,
            )
        closed = False
        if check_closed:
            with mesh_edit(mesh) as bm:
                closed = not is_not_closed(bm)
        matrix = evaluated.matrix_world
        samples.setdefault(obj.name, []).append(drivers.collider_sample(mesh, matrix))
        flat = vertex_coordinates(mesh)
        verts = [matrix @ Vector(flat[idx : idx + 3]) for idx in range(0, len(flat), 3)]
        polygons = [tuple(poly.vertices) for poly in mesh.polygons]
    center = sum(verts, Vector()) / len(verts)
    return verts, polygons, center, closed


def _bounds(verts, pad=0.0):
    """计算一组世界顶点的轴对齐包围盒并向外扩展 pad"""
    low = Vector(tuple(min(p[axis] for p in verts) - pad for axis in range(3)))
    high = Vector(tuple(max(p[axis] for p in verts) + pad for axis in range(3)))
    return low, high


def _boxes_overlap(low_a, high_a, low_b, high_b):
    """两个轴对齐包围盒是否相交"""
    return all(low_a[i] <= high_b[i] and low_b[i] <= high_a[i] for i in range(3))


def _proxy_of(participant):
    """为冻结碎块构造静态世界几何代理"""
    shard = participant.shard
    mesh = shard.data
    matrix = participant.rest
    flat = vertex_coordinates(mesh)
    verts = [matrix @ Vector(flat[idx : idx + 3]) for idx in range(0, len(flat), 3)]
    polygons = [tuple(poly.vertices) for poly in mesh.polygons]
    low, high = _bounds(verts)
    body = shard.rigid_body
    return _ShardProxy(
        participant=participant,
        key=shards.motion_key(shard, matrix.translation),
        asset_id=participant.asset_id,
        center=matrix.translation.copy(),
        low=low,
        high=high,
        world_verts=verts,
        polygons=polygons,
        mass=body.mass if body is not None else 0.0,
    )


def _reference_masses(proxies):
    """按资产统计碎块质量中位数, 供质量响应系数使用"""
    by_asset = {}
    for proxy in proxies:
        by_asset.setdefault(proxy.asset_id, []).append(proxy)
    result = {}
    for asset_id, group in by_asset.items():
        infos = [
            impulse.ShardInfo(key=item.key, center=tuple(item.center), lowest=0.0, mass=item.mass)
            for item in group
        ]
        result[asset_id] = impulse.reference_mass(infos)
    return result


def _contact_hit(proxy, tree, margin, step_eps, *, closed=True):
    """判定碎块是否与碰撞体求交树发生接触, 相交或被包裹; 命中时返回 (接触点, 命中面序号或 None)"""
    # 先测质心到碰撞体表面的最近距离 (最快路径)
    nearest, _normal, face_index, _dist = tree.find_nearest(proxy.center, margin)
    if nearest is not None:
        return nearest, face_index
    # 再测面-面重叠 (覆盖薄玻璃与大碎块角点先被撞到的情形)
    pairs = proxy.bvh().overlap(tree)
    if pairs:
        _own_face, col_face = next(iter(pairs))
        return proxy.center.copy(), col_face
    # 存在接触容差时再测碎块各顶点到碰撞体表面的距离
    if margin > 0.0:
        for vert in proxy.world_verts:
            hit, _norm, f_idx, _d = tree.find_nearest(vert, margin)
            if hit is not None:
                return hit, f_idx
    # 奇偶射线法仅对封闭流形有效; 开放角色网格跳过内部判定, 防止孔洞引发误触发
    if closed and point_inside(tree, proxy.center, step_eps):
        return proxy.center.copy(), None
    return None, None


def _first_hit(proxy, trees, margin, step_eps, *, closed=True):
    """沿连续扫掠子步求交树列表依次检测, 返回首次命中的 (接触点, 命中面序号)"""
    for tree in trees:
        hit_point, face_index = _contact_hit(proxy, tree, margin, step_eps, closed=closed)
        if hit_point is not None:
            return hit_point, face_index
    return None, None


def _local_velocity(state, curr_verts, curr_polygons, curr_center, face_index, dt):
    """连续两帧的拓扑已经核对, 无接触面索引时使用质心速度"""
    if face_index is not None and 0 <= face_index < len(curr_polygons):
        indices = curr_polygons[face_index]
        if indices:
            disp = sum((curr_verts[i] - state.prev_verts[i] for i in indices), Vector()) / len(
                indices
            )
            return disp / dt
    if state.prev_center is not None:
        return (curr_center - state.prev_center) / dt
    return Vector()


def _delay_frames(distance, wave_speed, dt):
    """波前走过 distance 需要的延迟帧数; wave_speed <= 0 表示同帧立即扩散"""
    if wave_speed <= 0.0:
        return 0
    return max(0, math.ceil(distance / wave_speed / dt - impulse.CEIL_SLACK))


def _direct_event(driver, proxy, hit_velocity, collider_center, reference, frame):
    """计算被碰撞体直接碰到的碎块获得的起动事件"""
    rng = random.Random(f"{driver.seed}:collider_direct:{proxy.key}")
    gain = impulse.mass_factor(driver.mass_response, proxy.mass, reference)
    speed = hit_velocity.length * driver.impact_scale * gain
    if hit_velocity.length > impulse.TINY:
        base_dir = tuple(hit_velocity.normalized())
    else:
        radial = impulse.normalize(impulse.sub(tuple(proxy.center), tuple(collider_center)))
        base_dir = radial or impulse.random_unit(rng)
        speed = driver.speed * gain
    direction = impulse.cone(base_dir, driver.spread, rng)
    velocity = impulse.scale(direction, speed)
    spin = impulse.scale(impulse.random_unit(rng), driver.max_spin)
    return impulse.Event(frame, velocity, spin)


def _wave_event(driver, proxy, source_point, hit_velocity, distance, reference, target_frame):
    """计算周边扩散半径内碎块在波前到达时获得的起动事件"""
    if driver.spread_radius <= 0.0:
        return None
    u = distance / driver.spread_radius
    factor = impulse.falloff_factor(u, driver.core_ratio, driver.falloff)
    if factor <= 0.0:
        return None
    rng = random.Random(f"{driver.seed}:collider_wave:{proxy.key}")
    radial = impulse.normalize(impulse.sub(tuple(proxy.center), tuple(source_point)))
    if hit_velocity.length > impulse.TINY:
        forward = tuple(hit_velocity.normalized())
        if radial is not None:
            mixed = impulse.add(
                impulse.scale(forward, WAVE_FORWARD_WEIGHT),
                impulse.scale(radial, WAVE_RADIAL_WEIGHT),
            )
            base_dir = impulse.normalize(mixed) or forward
        else:
            base_dir = forward
    else:
        base_dir = radial or impulse.random_unit(rng)
    direction = impulse.cone(base_dir, driver.spread, rng)
    gain = factor * impulse.mass_factor(driver.mass_response, proxy.mass, reference)
    velocity = impulse.scale(direction, driver.speed * gain)
    spin = impulse.scale(impulse.random_unit(rng), driver.max_spin * factor)
    return impulse.Event(target_frame, velocity, spin)


def safe_handoff_event(walls, participant, matrix, event, is_direct):
    """对碰撞体触发的起动事件做受阻判定; 直接被撞碎块若因侧向/自转卡在邻块缝里则回退纯前进推出

    大块薄玻璃带随机偏斜或自转时容易被紧邻静止碎块卡死速度, 留在原位会被穿行的碰撞体穿模;
    回退为纯沿前进方向推出可顺滑脱离平面, 既不穿邻块又不被碰撞体追上穿透
    walls Walls 实例
    participant 参与碎块
    matrix 碎块当前世界矩阵
    event 碰撞体生成的原始起动事件
    is_direct 是否为碰撞体直接接触触发
    返回 最终可安全交接的 Event
    """
    limited = walls.limit(participant, matrix, event)
    if not is_direct:
        return limited
    orig_v = Vector(event.velocity)
    if orig_v.length <= impulse.TINY:
        return limited
    forward = orig_v.normalized()
    # 前进分量保留过半说明已顺利脱离, 直接沿用
    if Vector(limited.velocity).dot(forward) >= orig_v.length * 0.5:
        return limited
    # 去掉侧向与自转只保留沿碰撞体前进方向的纯平移, 再次受阻校验确保不穿环境墙
    pure = impulse.Event(event.frame, tuple(orig_v), (0.0, 0.0, 0.0))
    retried = walls.limit(participant, matrix, pure)
    if Vector(retried.velocity).dot(forward) > Vector(limited.velocity).dot(forward):
        return retried
    return limited


class Handoff(NamedTuple):
    """交给安全约束前的原始事件及接触来源"""

    participant: object
    event: object
    direct: bool
    driver: str
    point: tuple
    contact_frame: int


class ColliderTracker:
    """烘焙会话期间的碰撞体在线接触与中心波前扩散跟踪器"""

    def __init__(self, session):
        """绑定参与的冻结碎块与启用的碰撞体驱动

        session 模拟会话
        """
        self.dt = session.dt
        self.samples = {}
        self._colliders = []
        for snap in collider_snapshots(session.snapshots):
            obj = session.scene.objects.get(snap.name)
            if obj is not None and obj.type == "MESH":
                self._colliders.append(_ColliderState(snap, obj))
        self.active = bool(self._colliders)
        self._proxies = []
        self._by_id = {}
        self._by_asset = {}
        # 已有静态首次事件的碎块若在更早帧被预编译事件起动, 由 mark_triggered 排除重复交接
        self._triggered = set()
        # 波前排期: id(participant) -> (目标帧, Event)
        self._pending = {}
        # 只记录实际交接的事件, 未到期或被直接接触抢先的波前不算命中
        self.events = {}
        if not self.active:
            return
        for participant in session.participants:
            if participant.plan.mode != impulse.FROZEN:
                continue
            proxy = _proxy_of(participant)
            self._proxies.append(proxy)
            self._by_id[id(participant)] = proxy
            self._by_asset.setdefault(proxy.asset_id, []).append(proxy)
        self._references = _reference_masses(self._proxies)

    def mark_triggered(self, participant):
        """把已经由静态事件交接过的碎块记为已触发, 防止后续碰撞体重复写入交接"""
        pid = id(participant)
        self._triggered.add(pid)
        self._pending.pop(pid, None)

    def _sweep_trees(self, state, curr_verts, curr_polygons):
        """构造当前帧 (以及高速运动时的扫掠子步) 的碰撞体世界 BVH 树列表"""
        margin = state.snapshot.contact_margin
        max_move = max(
            ((c - p).length for c, p in zip(curr_verts, state.prev_verts, strict=True)),
            default=0.0,
        )
        step_size = max(margin, MIN_SWEEP_STEP)
        substeps = min(MAX_SWEEP_SUBSTEPS, max(1, math.ceil(max_move / step_size)))
        low_a, high_a = _bounds(state.prev_verts, margin)
        low_b, high_b = _bounds(curr_verts, margin)
        sweep_low = Vector(tuple(min(low_a[i], low_b[i]) for i in range(3)))
        sweep_high = Vector(tuple(max(high_a[i], high_b[i]) for i in range(3)))
        trees = []
        for step in range(1, substeps + 1):
            fraction = step / substeps
            if fraction >= 1.0:
                interp = curr_verts
            else:
                interp = [
                    p.lerp(c, fraction) for p, c in zip(state.prev_verts, curr_verts, strict=True)
                ]
            trees.append(BVHTree.FromPolygons(interp, curr_polygons))
        return sweep_low, sweep_high, trees

    def _schedule_wave(self, driver, origin_proxy, hit_point, hit_velocity, frame):
        """以刚被碰到的碎块接触点为波源, 按 spread_radius 与 wave_speed 排期同资产周边未起动碎块"""
        if driver.spread_radius <= 0.0:
            return
        reference = self._references.get(origin_proxy.asset_id, 0.0)
        for other in self._by_asset.get(origin_proxy.asset_id, ()):
            pid = id(other.participant)
            if pid in self._triggered:
                continue
            distance = (other.center - hit_point).length
            if distance > driver.spread_radius:
                continue
            target_frame = frame + _delay_frames(distance, driver.wave_speed, self.dt)
            event = _wave_event(
                driver, other, hit_point, hit_velocity, distance, reference, target_frame
            )
            if event is None:
                continue
            existing = self._pending.get(pid)
            # 多个触碰点同时扩散时, 每块碎块取最早到达的波前
            if existing is None or target_frame < existing[0]:
                self._pending[pid] = (target_frame, event, driver.name, tuple(hit_point), frame)

    def prime(self, depsgraph):
        """在起始帧之前预采样上一帧 (frame_start - 1) 的碰撞体几何, 使第 0 帧即可触发接触与扩散

        depsgraph 已求值至 frame_start - 1 的依赖图
        """
        if not self.active:
            return
        for state in self._colliders:
            verts, polygons, center, closed = _world_mesh_data(
                state.obj, depsgraph, self.samples, check_closed=True
            )
            state.closed = closed
            state.prev_verts, state.prev_polygons, state.prev_center = verts, polygons, center

    def sync_collisions(self, frame):
        """在求值 frame 帧前同步各碰撞体的 Bullet 碰撞层: 超过 collision_end_frame 后关闭真实碰撞

        Blender 5.x 中对 PASSIVE 刚体设 enabled=False 或中途 unlink 不会停止碰撞,
        清空全部 20 位 collision_collections 才能在不改动用户动作曲线的前提下立即关闭碰撞
        frame 即将求值的目标帧号
        """
        if not self.active:
            return
        for state in self._colliders:
            end_frame = state.snapshot.collision_end_frame
            if (
                state.collision_disabled
                or not state.snapshot.physical_collision
                or end_frame < 0
                or frame <= end_frame
            ):
                continue
            body = state.obj.rigid_body
            if body is not None:
                for idx in range(len(body.collision_collections)):
                    body.collision_collections[idx] = False
            state.collision_disabled = True

    def _detect_collider(self, state, frame, depsgraph):
        """对单个碰撞体执行当前帧扫掠接触检测并排期中心波前, 返回直接命中的 交接记录列表"""
        # 超过碰撞结束帧后不再产生新的直接撞击触发, 仅让此前已排期的波前自由释放
        end_frame = state.snapshot.collision_end_frame
        if end_frame >= 0 and frame > end_frame:
            return []
        verts, polygons, center, _closed = _world_mesh_data(
            state.obj, depsgraph, self.samples, check_closed=False
        )
        # 点数相同仍可能重排面索引, 无法证明对应关系时拒绝生成伪扫掠
        if len(verts) != len(state.prev_verts) or polygons != state.prev_polygons:
            raise SimulationError(
                "Collider topology changed: {name} at frame {frame}",
                name=state.obj.name,
                frame=frame,
            )
        sweep_low, sweep_high, trees = self._sweep_trees(state, verts, polygons)
        driver = state.snapshot
        step_eps = max((sweep_high - sweep_low).length * 1e-5, 1e-6)
        ready = []
        direct_hits = []
        for proxy in self._proxies:
            pid = id(proxy.participant)
            if pid in self._triggered or not _boxes_overlap(
                sweep_low, sweep_high, proxy.low, proxy.high
            ):
                continue
            hit_point, face_index = _first_hit(
                proxy, trees, driver.contact_margin, step_eps, closed=bool(state.closed)
            )
            if hit_point is None:
                continue
            velocity = _local_velocity(state, verts, polygons, center, face_index, self.dt)
            reference = self._references.get(proxy.asset_id, 0.0)
            event = _direct_event(driver, proxy, velocity, center, reference, frame)
            self._triggered.add(pid)
            self._pending.pop(pid, None)
            ready.append(
                Handoff(proxy.participant, event, True, driver.name, tuple(hit_point), frame)
            )
            direct_hits.append((proxy, hit_point, velocity))
        # 先把本帧全部直接命中的碎块标为已触发, 再为未直接命中的周边碎块排波前
        for proxy, hit_point, velocity in direct_hits:
            self._schedule_wave(driver, proxy, hit_point, velocity, frame)
        state.prev_verts, state.prev_polygons, state.prev_center = verts, polygons, center
        return ready

    def _pop_due_waves(self, frame):
        """取出所有到达或早于 frame 帧的扩散波前事件"""
        if not self._pending:
            return []
        due = [pid for pid, (target, *_) in self._pending.items() if target <= frame]
        ready = []
        for pid in due:
            _target, event, name, point, origin_frame = self._pending.pop(pid)
            proxy = self._by_id.get(pid)
            if pid not in self._triggered and proxy is not None:
                self._triggered.add(pid)
                ready.append(Handoff(proxy.participant, event, False, name, point, origin_frame))
        return ready

    def step(self, frame, depsgraph):
        """推进到 frame 帧后的碰撞检测与波前派发, 返回本帧应立刻交接的 交接记录列表

        frame 当前帧号
        depsgraph 已求值至 frame 帧的依赖图
        返回参与者、事件、直接命中标记、驱动名、接触点和接触帧
        """
        if not self.active:
            return []
        ready = []
        for state in self._colliders:
            ready.extend(self._detect_collider(state, frame, depsgraph))
        ready.extend(self._pop_due_waves(frame))
        return ready
