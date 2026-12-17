"""物理应用 - 为资产的碎块建立刚体, 把原点移到体积质心, 记录静止姿态, 按材料逐块写入刚体属性

使用统一的 StageTransaction 保证失败时完整撤回
记录累计质心原点平移向量 (_qd_origin_shift), 使移除物理时能无损还原网格原点与物体矩阵
"""

import json
from dataclasses import dataclass

from mathutils import Matrix, Vector

from ....common import asset, rigidbody, status
from ....common import shards as shard_marks
from ....common.blender_context import mesh_edit, vertex_coordinates
from ....common.geometry import convex_hull_volume, is_not_closed, vertex_mean, volume_centroid
from ....common.transaction import StageTransaction
from ....framework.pipeline import STAGE_PHYSICS
from ..constants import CHILD_SHAPE, MASS_MIN
from ..errors import PhysicsError
from ..settings import SCHEMA

# 质心偏移不超过碎块尺寸乘以该比例时视为已在质心, 不再移动原点
ORIGIN_EPSILON = 1e-7


@dataclass(frozen=True)
class PhysicsResult:
    """一次应用的结果"""

    shards: int
    mass: float
    open_meshes: int
    degenerate: int


@dataclass
class _Tally:
    """应用过程中的累计量"""

    shards: int = 0
    mass: float = 0.0
    open_meshes: int = 0
    degenerate: int = 0


def _measure(shard):
    """在网格局部坐标里量出体积与质心; 不封闭的网格用凸包体积"""
    with mesh_edit(shard.data) as bm:
        closed = not is_not_closed(bm)
        volume, centroid = volume_centroid(bm)
        degenerate = closed and centroid is None
        if not closed:
            volume = convex_hull_volume(bm)
        if not closed or centroid is None:
            centroid = vertex_mean(bm)
        return abs(volume), centroid.copy(), closed, degenerate


def _local_size(shard):
    """碎块网格在局部坐标里的最大尺寸; 空网格按 1 处理"""
    flat = vertex_coordinates(shard.data)
    if not flat:
        return 1.0
    return max(max(flat[axis::3]) - min(flat[axis::3]) for axis in range(3)) or 1.0


def _restore_shift(shard, previous):
    """把碎块的原点偏移记录还原为 previous (None 时清除)"""
    if previous is None:
        shard_marks.clear_origin_shift(shard)
    else:
        shard_marks.set_origin_shift(shard, previous)


def _move_origin(shard, centroid, tx):
    """把原点移到质心, 世界几何不变, 并累加记录偏移向量供移除物理时无损还原

    若碎块带有直接子物体 (如复合碰撞体子块), 同步补偿子物体的 matrix_parent_inverse 保持其世界位姿不变
    """
    size = _local_size(shard)
    if shard.data.users > 1 or centroid.length <= ORIGIN_EPSILON * size:
        return
    mesh = shard.data
    shift = centroid.copy()
    mesh.transform(Matrix.Translation(-shift))
    tx.mutations.add(lambda m=mesh, c=shift: m.transform(Matrix.Translation(c)))
    tx.mutations.set(shard, "matrix_world", shard.matrix_world @ Matrix.Translation(shift))
    # 直接子物体的世界矩阵依赖父物体矩阵: 反向补偿 matrix_parent_inverse 使子物体世界位置纹丝不动
    compensation = Matrix.Translation(-shift)
    for child in shard.children:
        tx.mutations.set(child, "matrix_parent_inverse", compensation @ child.matrix_parent_inverse)
    previous = shard_marks.add_origin_shift(shard, shift)
    tx.mutations.add(lambda s=shard, p=previous: _restore_shift(s, p))


def _restore_origin(shard):
    """按 _qd_origin_shift 无损还原碎块的网格顶点, 物体世界矩阵与直接子物体的父逆矩阵"""
    shift = shard_marks.origin_shift_of(shard)
    if shift is None:
        return
    delta = Vector(shift)
    if shard.data is not None and shard.data.users == 1 and delta.length > 0.0:
        shard.data.transform(Matrix.Translation(delta))
        shard.matrix_world = shard.matrix_world @ Matrix.Translation(-delta)
        compensation = Matrix.Translation(delta)
        for child in shard.children:
            child.matrix_parent_inverse = compensation @ child.matrix_parent_inverse
    shard_marks.clear_origin_shift(shard)


def _write_body(shard, mass, values, tx):
    """按材料写入刚体属性, 每项先记入事务写前快照"""
    body = shard.rigid_body
    tx.mutations.set(body, "collision_shape", values.collision_shape)
    tx.mutations.set(body, "mass", mass)
    tx.mutations.set(body, "friction", values.friction)
    tx.mutations.set(body, "restitution", values.restitution)
    tx.mutations.set(body, "linear_damping", values.linear_damping)
    tx.mutations.set(body, "angular_damping", values.angular_damping)
    fixed = values.margin_mode == "FIXED"
    tx.mutations.set(body, "use_margin", fixed)
    if fixed:
        tx.mutations.set(body, "collision_margin", values.margin)


def _record_rest(shard, tx):
    """首次应用时把当前世界矩阵记为静止姿态; 已有静止姿态的碎块保持不变"""
    if asset.rest_matrix(shard) is not None:
        return
    asset.store_rest(shard, shard.matrix_world)
    tx.mutations.add(lambda s=shard: asset.clear_rest(s))


def _compound_parts(shards):
    """复合形状要拼合的子块: 碎块的直接子物体里能当刚体的网格"""
    return [child for shard in shards for child in shard.children if child.type == "MESH"]


def _check_shape(shards, values):
    """要求复合形状的碎块都有子块"""
    if values.collision_shape != "COMPOUND":
        return
    for shard in shards:
        if not _compound_parts([shard]):
            raise PhysicsError(
                'Shard "{name}" has no child mesh for the compound shape', name=shard.name
            )


def _build_parts(context, world, shards, values, tx):
    """为复合形状的子块建立刚体数据"""
    if values.collision_shape != "COMPOUND":
        return
    parts = _compound_parts(shards)
    if not parts:
        return
    fresh = [part for part in parts if part.rigid_body is None]
    rigidbody.link(world, fresh)
    rigidbody.unlink(world, fresh)
    tx.mutations.add(lambda: rigidbody.remove_bodies(context, fresh))
    for part in fresh:
        body = part.rigid_body
        if body is not None:
            tx.mutations.set(body, "collision_shape", CHILD_SHAPE)


def _shard_mass(shard, volume, values, unit_cube):
    """碎块质量: 局部体积乘以物体变换的体积比与单位比例的立方, 再乘以密度"""
    stretch = abs(shard.matrix_world.to_3x3().determinant())
    return max(MASS_MIN, volume * stretch * unit_cube * values.density)


def _restore_recipe(root, previous):
    """将资产上的物理配方恢复为 previous"""
    if previous is None:
        recipes = asset.all_recipes(root)
        recipes.pop(STAGE_PHYSICS, None)
        asset.set_all_recipes(root, recipes)
    else:
        asset.set_recipe(root, STAGE_PHYSICS, previous)


def _record(root, shards, values, tx, summary, world):
    """写入资产的物理生效记录与阶段配方, 修订号在上一次的基础上加一"""
    previous = asset.physics_record(root)
    previous_recipe = asset.recipe_of(root, STAGE_PHYSICS)
    recipe = {key: getattr(values, key) for key in SCHEMA.specs}
    record = dict(recipe)
    record["rev"] = asset.next_physics_rev(root)
    record["shards"] = len(shards)
    record["membership_json"] = json.dumps([rigidbody.in_world(world, o) for o in shards])
    record["bodies_json"] = json.dumps([status.body_signature(o) for o in shards])
    record["mass"], record["open_meshes"] = summary
    if previous is None:
        tx.mutations.add(lambda r=root: asset.clear_physics_record(r))
    else:
        tx.mutations.add(lambda r=root, p=previous: asset.set_physics_record(r, p))
    tx.mutations.add(lambda r=root, p=previous_recipe: _restore_recipe(r, p))
    asset.set_physics_record(root, record)
    asset.set_recipe(root, STAGE_PHYSICS, recipe)


def _apply_asset(context, world, root, shards, values, tx, tally):
    """处理一个资产: 建立刚体, 移原点, 记静止姿态, 写属性, 写生效记录与配方"""
    fresh = [shard for shard in shards if shard.rigid_body is None]
    outside = [shard for shard in shards if not rigidbody.in_world(world, shard)]
    rigidbody.link(world, fresh)
    tx.mutations.add(lambda f=fresh: rigidbody.remove_bodies(context, f))
    rigidbody.unlink(world, outside)
    _build_parts(context, world, shards, values, tx)
    unit_cube = rigidbody.unit_scale(context.scene) ** 3
    mass_total, open_total = 0.0, 0
    for shard in shards:
        volume, centroid, closed, degenerate = _measure(shard)
        _move_origin(shard, centroid, tx)
        _record_rest(shard, tx)
        mass = _shard_mass(shard, volume, values, unit_cube)
        _write_body(shard, mass, values, tx)
        tally.shards += 1
        tally.mass += mass
        tally.open_meshes += not closed
        tally.degenerate += degenerate
        mass_total += mass
        open_total += not closed
    _record(root, shards, values, tx, (mass_total, open_total), world)


def apply(context, roots, values):
    """对一组资产应用物理; 失败时由 StageTransaction 原子撤回全部改动"""
    asset.validate(roots)
    rigidbody.check_cache(context.scene)
    context.view_layer.update()
    targets = [(root, asset.shards_of(root)) for root in roots]
    for root, shards in targets:
        if not shards:
            raise PhysicsError('Asset "{name}" has no shards', name=root.name)
        _check_shape(shards, values)
    tally = _Tally()
    with StageTransaction() as tx:
        world, created = rigidbody.ensure_world(context, tx.ledger)
        if created:
            tx.mutations.add(lambda: rigidbody.remove_world(context))
        for root, shards in targets:
            _apply_asset(context, world, root, shards, values, tx, tally)
        tx.commit()
    return PhysicsResult(tally.shards, tally.mass, tally.open_meshes, tally.degenerate)


def remove(context, roots):
    """无损移除资产物理: 删除刚体, 还原质心原点, 清除静止姿态, 固定标记与物理记录

    单调递增的物理修订号计数器保留, 确保重新应用物理后依赖它的记录仍能感知变化
    context Blender 上下文
    roots 资产根集合列表
    返回 处理的碎块数
    """
    asset.validate(roots)
    shards = []
    parts = []
    # 按各资产实际生效的碰撞形状决定是否清理子块刚体, 不影响混选的其他非复合资产
    for root in roots:
        items = asset.shards_of(root)
        shards.extend(items)
        if (asset.physics_record(root) or {}).get("collision_shape") == "COMPOUND":
            parts.extend(_compound_parts(items))
    rigidbody.remove_bodies(context, [*shards, *parts])
    for shard in shards:
        _restore_origin(shard)
        asset.clear_rest(shard)
        shard_marks.set_pinned(shard, False)
    for root in roots:
        asset.clear_physics_record(root)
    return len(shards)


def _bump_rev(root):
    """已应用物理时把物理修订号加一, 让依赖它的模拟成果, 绑定与预览缓存自动感知变化"""
    record = asset.physics_record(root)
    if record is None:
        return
    record["rev"] = asset.next_physics_rev(root)
    asset.set_physics_record(root, record)


def _selected_shards(objects):
    """从选中物体里筛出最终碎块并按所属资产分组"""
    roots = asset.resolve(objects)
    valid = {root.name: set(asset.shards_of(root)) for root in roots}
    selected = {root.name: [] for root in roots}
    seen = set()
    for obj in objects:
        if id(obj) in seen:
            continue
        seen.add(id(obj))
        for root in roots:
            if obj in valid[root.name]:
                selected[root.name].append(obj)
                break
    groups = [(root, selected[root.name]) for root in roots if selected[root.name]]
    if not groups:
        raise PhysicsError("Select the shards to pin or unpin")
    return groups


def set_pinned(objects, pinned=True):
    """把选中的碎块设为手动固定或取消固定; 实际发生变化的资产递增物理修订号"""
    groups = _selected_shards(objects)
    total, changed = 0, 0
    for root, items in groups:
        asset_changed = 0
        for shard in items:
            if shard_marks.is_pinned(shard) != pinned:
                shard_marks.set_pinned(shard, pinned)
                asset_changed += 1
        if asset_changed:
            _bump_rev(root)
        total += len(items)
        changed += asset_changed
    return total, changed


def clear_pinned(roots):
    """清除资产里全部碎块的手动固定状态; 有改动的资产递增物理修订号"""
    asset.validate(roots)
    total = 0
    for root in roots:
        changed = 0
        for shard in asset.shards_of(root):
            if shard_marks.is_pinned(shard):
                shard_marks.set_pinned(shard, False)
                changed += 1
        if changed:
            _bump_rev(root)
            total += changed
    return total


def pinned_shards(roots):
    """列出资产里全部已手动固定的碎块"""
    asset.validate(roots)
    return [
        shard for root in roots for shard in asset.shards_of(root) if shard_marks.is_pinned(shard)
    ]


def reset_rest(context, roots):
    """把碎块当前的世界矩阵记为新的静止姿态, 物理修订号加一, 依赖它的模拟随之过期"""
    asset.validate(roots)
    for root in roots:
        if asset.physics_record(root) is None:
            raise PhysicsError('Apply physics to "{name}" first', name=root.name)
        if asset.sim_record(root) is not None:
            raise PhysicsError('Reset the simulation of "{name}" first', name=root.name)
    context.view_layer.update()
    count = 0
    for root in roots:
        shards = asset.shards_of(root)
        for shard in shards:
            asset.store_rest(shard, shard.matrix_world)
        _bump_rev(root)
        count += len(shards)
    return count
