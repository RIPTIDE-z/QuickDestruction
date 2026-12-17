"""资产契约 - 每个源物体的破碎结果是一个资产, 以源物体集合为根

身份, 清单, 阶段配方与各阶段的生效记录都写在根集合上
各工具只经由本模块解析, 校验与读写资产, 不直接拼写自定义属性名
资产身份是根集合上的 UUID, 碎块身份是 UUID 加路径; 名字只用于显示
还原到源物体时可将阶段配方暂存在源物体上, 以便改模后按历史配方一键重建
"""

import hashlib
import json
import uuid
from itertools import pairwise

import bpy
from mathutils import Matrix

from . import shards
from .errors import DomainError

# 根集合上的清单格式版本
FORMAT_MARK = "_qd_format"
# 根集合上的源物体引用, ID 指针型自定义属性, 源物体改名后仍然有效
SOURCE_REF_MARK = "_qd_source_ref"
# 根集合上的源物体原始可见性快照: 还原到源物体时按原样恢复视口与渲染可见性
SOURCE_STATE_MARK = "_qd_source_state"
# 根集合或源物体上的阶段配方字典: {stage_id: {参数名: 值}}
RECIPES_MARK = "_qd_recipes"
# 根集合上的切割间隙, 等于切面内缩量的 2 倍
GAP_MARK = "_qd_gap"
# 根集合上的空心标记: 切割时把源物体里嵌套的内层曲面当作空腔, 其余工具按同样方式理解源物体
HOLLOW_MARK = "_qd_hollow"
# 根集合上的物理生效记录: 应用物理时实际使用的配置与修订号
PHYSICS_MARK = "_qd_physics"
# 根集合上的物理修订号计数器: 只增不减, 移除物理时也不清空
PHYSICS_REV_MARK = "_qd_physics_rev"
# 根集合上的模拟成果记录: 所属会话与当时的物理修订号
SIM_MARK = "_qd_sim"
# 根集合上的模拟成果动作, ID 指针型自定义属性
SIM_ACTION_MARK = "_qd_sim_action"
# 场景上的模拟会话记录: 会话标识 -> 参与者与输入快照
RUNS_MARK = "_qd_sim_runs"
# 插件自有数据块上的阶段标记, 删除或替换前按资产标识与阶段一起核对归属
STAGE_MARK = "_qd_stage"
# 根集合上的绑定记录: 构建绑定时的模拟会话, 物理修订号, 构建参数摘要与产物统计
RIG_MARK = "_qd_rig"
# 根集合上的导出集合, ID 指针型自定义属性: 里面是骨架与蒙皮网格
RIG_COLLECTION_MARK = "_qd_rig_collection"
# 根集合上的导出记录: 对应的绑定与已写出的文件
EXPORT_MARK = "_qd_export"
# 骨架物体上的待机动作, ID 指针型自定义属性
IDLE_ACTION_MARK = "_qd_idle_action"
# 绑定产物 (导出集合, 骨架, 蒙皮网格, 动作) 的阶段标记值
RIG_STAGE = "rig"
# 弹体子物体上记下的原位置, 飞行动画写入前保存, 复位时放回
FLIGHT_REST_MARK = "_qd_flight_rest"
# 当前的清单格式版本
FORMAT = 3
REVISION_MARK = "_qd_revision"
PARENT_REVISION_MARK = "_qd_parent_revision"


def set_revision(root, revision_id, parent=None):
    """作品版本与资产身份分开, 派生副本保留对上次交付的引用"""
    root[REVISION_MARK] = revision_id
    if parent:
        root[PARENT_REVISION_MARK] = parent
    else:
        root.pop(PARENT_REVISION_MARK, None)


def revision(root):
    """读取资产的作品版本标识

    root 资产根集合
    返回 版本标识字符串; 旧资产没有该字段时为 None
    """
    return root.get(REVISION_MARK)


def fragment_ref(root, obj):
    """碎块引用绑定到交付版本, 不允许重切后复用旧路径

    root 资产根集合
    obj 碎块物体
    返回 十六进制引用字符串
    """
    key = (revision(root), shards.asset_of(root), shards.path_of(obj))
    return hashlib.sha256(repr(key).encode()).hexdigest()


# 没有选中任何资产时的消息
NO_ASSET_MESSAGE = "Select shards of a fractured asset"
# 资产集合被复制, 两个资产共用同一个标识时的消息
DUPLICATE_ASSET_MESSAGE = 'Asset "{name}" was duplicated; use Make Asset Unique in MeshFracture'
# 清单格式版本未知时的消息
FORMAT_MESSAGE = 'Asset "{name}" uses an unknown format; generate it again'
# 旧版本生成, 没有资产标识的碎块
LEGACY_MESSAGE = 'Shard "{name}" was made by an older version; generate it again'
# 碎块的资产根集合已经不存在
ORPHAN_MESSAGE = 'Shard "{name}" has lost its asset collection; generate it again'
# 一个源物体对应多个资产, 不按名字猜测
AMBIGUOUS_SOURCE_MESSAGE = 'Several assets come from "{name}"; select shards of one of them'
# 同一资产里有路径相同的碎块, 通常是复制了碎块
DUPLICATE_SHARDS_MESSAGE = 'Asset "{name}" contains copied shards; delete the copies first'


class AssetError(DomainError):
    """资产解析或校验失败 - 消息按框架上下文翻译"""


def capture_source_state(context, source):
    """记录源物体在隐藏前的视口与渲染可见性

    context Blender 上下文
    source 源物体
    返回 {"hide_render": bool, "hide_viewport": bool}
    """
    layer = context.view_layer.objects
    hidden = source.hide_get() if source.name in layer else False
    return {"hide_render": bool(source.hide_render), "hide_viewport": bool(hidden)}


def restore_source_visibility(context, source, state):
    """按快照恢复源物体的视口与渲染可见性; 若源物体未被链接到当前场景, 自动补链到场景根集合

    context Blender 上下文
    source 源物体, 为 None 时什么也不做
    state capture_source_state 记下的字典; 为 None 时默认恢复可见
    """
    if source is None:
        return
    if source.name not in context.scene.objects:
        context.scene.collection.objects.link(source)
    data = state or {"hide_render": False, "hide_viewport": False}
    source.hide_render = bool(data.get("hide_render", False))
    if source.name in context.view_layer.objects:
        source.hide_set(bool(data.get("hide_viewport", False)))


def create_asset(root, source, gap, hollow=False, *, asset_id=None, source_state=None):
    """给资产根集合写入资产清单

    root 资产根集合
    source 源物体
    gap 切割间隙, 等于切面内缩量的 2 倍
    hollow 切割时是否把嵌套的内层曲面当作空腔
    asset_id 指定复用已有资产标识; 为 None 时生成新 UUID
    source_state 源物体可见性快照字典, 可为 None
    返回 资产标识
    """
    identifier = uuid.uuid4().hex if asset_id is None else asset_id
    root[shards.ASSET_MARK] = identifier
    root[FORMAT_MARK] = FORMAT
    set_revision(root, uuid.uuid4().hex)
    # ID 指针引用源物体: 改名后仍然有效; 同时记下名字用于显示
    root[SOURCE_REF_MARK] = source
    root[shards.SOURCE_MARK] = source.name
    root[GAP_MARK] = float(gap)
    root[HOLLOW_MARK] = bool(hollow)
    if source_state is not None:
        set_source_state(root, source_state)
    return identifier


def source_state_of(root):
    """读出资产创建时记录的源物体可见性快照

    root 资产根集合
    返回 状态字典; 没有记录或解析失败时为 None
    """
    raw = root.get(SOURCE_STATE_MARK)
    if not isinstance(raw, str) or not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def set_source_state(root, state):
    """写入源物体可见性快照 (支持单源物体与多物体部件模式的成员快照列表)

    root 资产根集合
    state 状态字典
    """
    payload = {
        "hide_render": bool(state.get("hide_render", False)),
        "hide_viewport": bool(state.get("hide_viewport", False)),
    }
    members = state.get("members")
    if isinstance(members, list) and members:
        payload["members"] = [
            {
                "name": str(item["name"]),
                "hide_render": bool(item.get("hide_render", False)),
                "hide_viewport": bool(item.get("hide_viewport", False)),
            }
            for item in members
            if isinstance(item, dict) and item.get("name")
        ]
    root[SOURCE_STATE_MARK] = json.dumps(payload, sort_keys=True)


def source_objects_of(root):
    """返回拆除资产后应当恢复与选中的真实源物体列表

    单源资产返回 [source]; 多物体部件资产返回尚存的各原始源物体列表
    root 资产根集合
    返回 源物体列表
    """
    state = source_state_of(root) or {}
    members = state.get("members")
    if isinstance(members, list) and members:
        found = [bpy.data.objects.get(item["name"]) for item in members if item.get("name")]
        return [obj for obj in found if obj is not None]
    source = source_of(root)
    if source is not None and shards.asset_of(source) != shards.asset_of(root):
        return [source]
    return []


def _plain_recipe(values):
    """把配方字典转为可稳定 JSON 化的 Schema 数据形态: set 转有序 list, tuple 转 list

    values {参数名: 值}
    返回 纯 JSON 可序列化字典
    """
    clean = {}
    for key, value in values.items():
        if isinstance(value, set):
            clean[key] = sorted(value)
        elif isinstance(value, tuple):
            clean[key] = [float(item) if isinstance(item, float) else item for item in value]
        elif isinstance(value, list):
            clean[key] = list(value)
        elif isinstance(value, bool | int | float | str) or value is None:
            clean[key] = value
        else:
            clean[key] = str(value)
    return clean


def all_recipes(holder):
    """读出资产根集合或源物体上保存的全部阶段配方

    使用 JSON 字符串持久化, 避免 Blender IDProperty 把 bool 退化成 int 或拒绝字符串列表
    holder 资产根集合或源物体
    返回 {stage_id: {参数名: 值}}; 没有或解析失败时为空字典
    """
    raw = holder.get(RECIPES_MARK)
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def recipe_of(holder, stage_id):
    """读出单个阶段的已生效配方

    holder 资产根集合或源物体
    stage_id 阶段标识
    返回 参数字典; 没有记录时为 None
    """
    data = all_recipes(holder).get(stage_id)
    return dict(data) if isinstance(data, dict) else None


def set_recipe(holder, stage_id, values):
    """写入单个阶段的配方

    holder 资产根集合或源物体
    stage_id 阶段标识
    values 参数字典
    """
    recipes = all_recipes(holder)
    recipes[stage_id] = _plain_recipe(values)
    holder[RECIPES_MARK] = json.dumps(recipes, sort_keys=True)


def set_all_recipes(holder, recipes):
    """整体写入全部阶段配方

    holder 资产根集合或源物体
    recipes {stage_id: {参数名: 值}}
    """
    if not recipes:
        clear_recipes(holder)
        return
    clean = {stage_id: _plain_recipe(values) for stage_id, values in recipes.items()}
    holder[RECIPES_MARK] = json.dumps(clean, sort_keys=True)


def clear_recipes(holder):
    """清除资产根集合或源物体上的全部阶段配方

    holder 资产根集合或源物体
    """
    holder.pop(RECIPES_MARK, None)


def roots_by_id():
    """全部资产根集合, 按资产标识分组

    返回 {资产标识: [根集合, ...]}; 一个标识对应多个集合说明资产被复制过
    """
    index = {}
    # 资产根集合的特征是带资产标识的集合; 导出集合不带标识, 所以不会混进来
    for collection in bpy.data.collections:
        asset_id = shards.asset_of(collection)
        if asset_id is not None:
            index.setdefault(asset_id, []).append(collection)
    return index


def roots_of_source(source):
    """找出以指定源物体为源的全部资产根集合

    source 源物体
    返回 按名字排序的资产根集合列表
    """
    index = roots_by_id()
    found = _source_roots(source, index)
    found.sort(key=lambda root: root.name)
    return found


def _root_holding(obj, roots):
    """在同一标识的几个根集合里找出真正包含该物体的那个

    obj 物体
    roots 共用同一标识的根集合列表
    返回 包含物体的根集合; 只有一个时直接返回, 都不包含时取第一个
    """
    if len(roots) == 1:
        return roots[0]
    return next((root for root in roots if obj.name in root.all_objects), roots[0])


def _check_root(root, index):
    """核对资产根集合: 格式版本必须已知, 标识不能被别的集合共用

    root 资产根集合
    index roots_by_id 的结果
    """
    if root.get(FORMAT_MARK) != FORMAT:
        raise AssetError(FORMAT_MESSAGE, name=root.name)
    if len(index[shards.asset_of(root)]) > 1:
        raise AssetError(DUPLICATE_ASSET_MESSAGE, name=root.name)


def _source_roots(obj, index):
    """以该物体为源的资产根集合

    obj 源物体
    index roots_by_id 的结果
    返回 根集合列表
    """
    return [root for roots in index.values() for root in roots if root.get(SOURCE_REF_MARK) == obj]


def _root_of_object(obj, index):
    """一个选中物体对应的资产根集合

    obj 选中的物体
    index roots_by_id 的结果
    返回 根集合; 与资产无关的物体返回 None
    """
    asset_id = shards.asset_of(obj)
    if asset_id is not None:
        roots = index.get(asset_id)
        if not roots:
            raise AssetError(ORPHAN_MESSAGE, name=obj.name)
        return _root_holding(obj, roots)
    if shards.SOURCE_MARK in obj:
        raise AssetError(LEGACY_MESSAGE, name=obj.name)
    owners = _source_roots(obj, index)
    if len(owners) > 1:
        raise AssetError(AMBIGUOUS_SOURCE_MESSAGE, name=obj.name)
    return owners[0] if owners else None


def resolve(objects):
    """由选中的物体得到资产根集合列表

    选中碎块, 父碎块或唯一对应的源物体都能找到资产
    资产被复制, 格式未知, 旧版本碎块与失去根集合的碎块都直接报错, 不做含糊的推断
    objects 选中的物体序列
    返回 按名字排序的根集合列表; 没有找到任何资产时抛 AssetError
    """
    index = roots_by_id()
    found = {}
    for obj in objects:
        root = _root_of_object(obj, index)
        if root is not None:
            found[root.name] = root
    if not found:
        raise AssetError(NO_ASSET_MESSAGE)
    for root in found.values():
        _check_root(root, index)
    return [found[name] for name in sorted(found)]


def validate(roots):
    """核对显式给出的根集合: 必须是资产, 清单格式已知, 标识没有被别的集合共用

    roots 根集合序列
    """
    index = roots_by_id()
    for root in roots:
        if shards.asset_of(root) is None:
            raise AssetError(NO_ASSET_MESSAGE)
        _check_root(root, index)


def duplicated_root(obj):
    """判断物体所在的资产是否与别的集合共用标识

    obj 物体, 可以为 None
    返回 共用时是物体所在的根集合, 否则为 None
    """
    if obj is None:
        return None
    asset_id = shards.asset_of(obj)
    roots = roots_by_id().get(asset_id, []) if asset_id is not None else []
    return _root_holding(obj, roots) if len(roots) > 1 else None


def make_unique(root):
    """给复制出来的资产换一个新标识, 根集合与其中全部带旧标识的物体一起改写

    root 复制出来的资产根集合
    返回 新标识
    """
    old_id = shards.asset_of(root)
    new_id = uuid.uuid4().hex
    for obj in root.all_objects:
        if shards.asset_of(obj) == old_id:
            obj[shards.ASSET_MARK] = new_id
    root[shards.ASSET_MARK] = new_id
    set_revision(root, uuid.uuid4().hex, revision(root))
    # 复制品不继承原资产的各阶段成果, 也不继承下游阶段配方以外的运行态指针
    for key in (
        PHYSICS_MARK,
        PHYSICS_REV_MARK,
        SIM_MARK,
        SIM_ACTION_MARK,
        RIG_MARK,
        RIG_COLLECTION_MARK,
        EXPORT_MARK,
    ):
        root.pop(key, None)
    for obj in root.all_objects:
        if shards.asset_of(obj) == new_id:
            shards.clear_rest(obj)
            shards.clear_origin_shift(obj)
    return new_id


def shards_of(root):
    """资产的最终碎块, 不含保留下来的父碎块与调试物体

    root 资产根集合
    返回 按路径排序的碎块列表; 路径重复时抛 AssetError
    """
    asset_id = shards.asset_of(root)
    items = [
        obj
        for obj in root.all_objects
        if shards.asset_of(obj) == asset_id
        and shards.PATH_MARK in obj
        and not shards.is_parent(obj)
    ]
    items.sort(key=shards.path_of)
    for previous, current in pairwise(items):
        if shards.path_of(previous) == shards.path_of(current):
            raise AssetError(DUPLICATE_SHARDS_MESSAGE, name=root.name)
    return items


def owned_objects(root):
    """资产根集合树里属于本资产的全部物体 (含碎块, 父碎块与调试物体)

    root 资产根集合
    返回 物体列表
    """
    asset_id = shards.asset_of(root)
    return [obj for obj in root.all_objects if shards.asset_of(obj) == asset_id]


def source_of(root):
    """资产的源物体

    root 资产根集合
    返回 源物体; 源物体已被删除时为 None
    """
    return root.get(SOURCE_REF_MARK)


def flight_rest(obj):
    """弹体子物体飞行动画写入前的 location

    obj 弹体子物体
    返回 位置元组; 还没有记录时为 None
    """
    value = obj.get(FLIGHT_REST_MARK)
    return None if value is None else tuple(value)


def set_flight_rest(obj, location):
    """记下弹体子物体的原 location

    obj 弹体子物体
    location 动画写入前的位置
    """
    obj[FLIGHT_REST_MARK] = tuple(location)


def clear_flight_rest(obj):
    """去掉弹体子物体的原位置记录

    obj 弹体子物体
    """
    obj.pop(FLIGHT_REST_MARK, None)


def flight_rest_objects():
    """有原位置记录的全部物体

    返回 物体列表
    """
    return [obj for obj in bpy.data.objects if FLIGHT_REST_MARK in obj]


def gap_of(root):
    """资产的切割间隙

    root 资产根集合
    返回 间隙, 没有记录时为 0
    """
    return float(root.get(GAP_MARK, 0.0))


def hollow_of(root):
    """资产切割时是否把源物体里嵌套的内层曲面当作空腔

    root 资产根集合
    返回 是空心为真
    """
    return bool(root.get(HOLLOW_MARK, False))


def rest_matrix(shard):
    """碎块的静止姿态矩阵

    shard 碎块物体
    返回 4x4 世界矩阵; 还没有记录时为 None
    """
    values = shards.rest_of(shard)
    if values is None:
        return None
    return Matrix([values[0:4], values[4:8], values[8:12], values[12:16]])


def store_rest(shard, matrix):
    """把世界矩阵记为碎块的静止姿态

    shard 碎块物体
    matrix 世界矩阵
    """
    shards.set_rest(shard, [value for row in matrix for value in row])


def clear_rest(shard):
    """移除碎块的静止姿态记录

    shard 碎块物体
    """
    shards.clear_rest(shard)


def _record(holder, key):
    """读出一条字典型记录的副本

    holder 持有记录的数据块
    key 自定义属性名
    返回 普通字典; 没有记录时为 None
    """
    value = holder.get(key)
    return value.to_dict() if value is not None else None


def physics_record(root):
    """资产的物理生效记录: 应用时实际使用的配置与修订号

    root 资产根集合
    返回 记录字典; 没有应用过时为 None
    """
    return _record(root, PHYSICS_MARK)


def next_physics_rev(root):
    """取下一个物理修订号: 在根集合自己的计数器上递增, 移除物理后也不会回到旧值

    root 资产根集合
    返回 新的修订号, 从 1 开始
    """
    rev = int(root.get(PHYSICS_REV_MARK, 0)) + 1
    root[PHYSICS_REV_MARK] = rev
    return rev


def set_physics_record(root, record):
    """写入资产的物理生效记录

    root 资产根集合
    record 记录字典
    """
    root[PHYSICS_MARK] = record


def clear_physics_record(root):
    """移除物理生效记录; 修订号计数器保留

    root 资产根集合
    """
    root.pop(PHYSICS_MARK, None)


def sim_record(root):
    """资产的模拟成果记录

    root 资产根集合
    返回 记录字典; 没有成果时为 None
    """
    return _record(root, SIM_MARK)


def sim_action(root):
    """资产的模拟成果动作

    root 资产根集合
    返回 动作; 没有成果或动作已被删除时为 None
    """
    return root.get(SIM_ACTION_MARK)


def set_sim_result(root, record, action):
    """写入资产的模拟成果记录与动作引用

    root 资产根集合
    record 记录字典
    action 成果动作
    """
    root[SIM_MARK] = record
    root[SIM_ACTION_MARK] = action


def clear_sim_result(root):
    """移除资产的模拟成果记录与动作引用

    root 资产根集合
    """
    for key in (SIM_MARK, SIM_ACTION_MARK):
        root.pop(key, None)


def rig_record(root):
    """资产的绑定记录

    root 资产根集合
    返回 记录字典; 没有构建过时为 None
    """
    return _record(root, RIG_MARK)


def rig_collection(root):
    """资产的导出集合

    root 资产根集合
    返回 集合; 没有构建过或集合已被删除时为 None
    """
    return root.get(RIG_COLLECTION_MARK)


def source_label(root):
    """资产的名字主干: 源物体名, 源物体已删除时用根集合名; 导出物体, 集合与文件名都由它派生

    root 资产根集合
    返回 名字
    """
    return root.get(shards.SOURCE_MARK) or root.name


def rig_objects(root):
    """资产导出集合里的骨架与蒙皮网格

    root 资产根集合
    返回 (骨架列表, 网格列表), 各自按名字排序; 没有导出集合时为 None
    """
    collection = rig_collection(root)
    if collection is None:
        return None
    objects = sorted(collection.objects, key=lambda obj: obj.name)
    return (
        [obj for obj in objects if obj.type == "ARMATURE"],
        [obj for obj in objects if obj.type == "MESH"],
    )


def set_rig_result(root, record, collection):
    """写入资产的绑定记录与导出集合引用

    root 资产根集合
    record 记录字典
    collection 导出集合
    """
    root[RIG_MARK] = record
    root[RIG_COLLECTION_MARK] = collection


def clear_rig_result(root):
    """移除绑定记录, 导出集合引用与导出记录

    root 资产根集合
    """
    for key in (RIG_MARK, RIG_COLLECTION_MARK, EXPORT_MARK):
        root.pop(key, None)


def idle_action(armature):
    """骨架的待机动作

    armature 骨架物体
    返回 动作; 仅碎块的绑定没有待机动作, 为 None
    """
    return armature.get(IDLE_ACTION_MARK)


def set_idle_action(armature, action):
    """记下骨架的待机动作

    armature 骨架物体
    action 待机动作
    """
    armature[IDLE_ACTION_MARK] = action


def remove_rig_collection(collection, asset_id):
    """删除导出集合里属于本资产绑定阶段的物体, 以及因此不再有使用者的物体数据与动作

    只删带本资产绑定阶段标记的物体: 用户自己放进导出集合的物体与它们的数据原样保留;
    集合删空后一并删除, 还有用户的内容时留下
    collection 导出集合
    asset_id 资产标识
    """
    objects = [obj for obj in collection.objects if owned(obj, asset_id, RIG_STAGE)]
    linked = {}
    for obj in objects:
        animation = obj.animation_data.action if obj.animation_data else None
        items = (obj.data, animation, idle_action(obj))
        linked.update(dict.fromkeys(item for item in items if item is not None))
    if objects:
        bpy.data.batch_remove(objects)
    orphans = [item for item in linked if item.users == 0]
    if not collection.objects and not collection.children:
        orphans.append(collection)
    if orphans:
        bpy.data.batch_remove(orphans)


def discard_rig(root):
    """删除资产导出集合里的绑定产物, 并清除绑定与导出记录

    root 资产根集合
    """
    collection = rig_collection(root)
    clear_rig_result(root)
    if collection is not None:
        remove_rig_collection(collection, shards.asset_of(root))


def _descendant_collections(collection):
    """按后序遍历列出子集合 (不含自身), 便于先删空叶子集合再删父集合

    collection 起始集合
    返回 子集合列表
    """
    found = []
    for child in list(collection.children):
        found.extend(_descendant_collections(child))
        found.append(child)
    return found


def remove_asset_contents(root):
    """删除资产根集合下属于本资产的全部碎块, 父碎块, 调试物体与随之无用户的网格和空子集合

    用户手动放进根集合里的其他物体保持不动
    root 资产根集合
    返回 删除的物体数
    """
    objects = owned_objects(root)
    datas = {}
    for obj in objects:
        if obj.data is not None:
            datas[obj.data] = None
    if objects:
        bpy.data.batch_remove(objects)
    orphans = [data for data in datas if data.users == 0]
    if orphans:
        bpy.data.batch_remove(orphans)
    # 按后序删掉因移除碎块而变空的子集合
    for child in _descendant_collections(root):
        if not child.objects and not child.children:
            bpy.data.collections.remove(child)
    return len(objects)


def destroy_asset(context, root, *, keep_recipes=True):
    """彻底拆除破碎资产: 删除全部碎块与根集合, 清理剩余引用并恢复源物体可见性

    调用方应先按阶段逆序清完下游 (export -> rig -> simulation -> physics)
    context Blender 上下文
    root 资产根集合
    keep_recipes 为真且源物体仍存在时, 把资产上记录的阶段配方保存到源物体以便一键重建
    返回 (删除的碎块物体数, 源物体或 None)
    """
    source = source_of(root)
    state = source_state_of(root)
    recipes = all_recipes(root)
    real_sources = source_objects_of(root)
    # 防御性清理可能残留的导出集合与模拟动作引用
    discard_rig(root)
    removed = remove_asset_contents(root)
    # 清除资产根集合本身 (若用户没有额外放入其他物体则直接删除集合)
    if not root.objects and not root.children:
        bpy.data.collections.remove(root)
    else:
        for key in (
            shards.ASSET_MARK,
            FORMAT_MARK,
            REVISION_MARK,
            PARENT_REVISION_MARK,
            SOURCE_REF_MARK,
            SOURCE_STATE_MARK,
            RECIPES_MARK,
            shards.SOURCE_MARK,
            GAP_MARK,
            HOLLOW_MARK,
            PHYSICS_MARK,
            PHYSICS_REV_MARK,
            SIM_MARK,
            SIM_ACTION_MARK,
            RIG_MARK,
            RIG_COLLECTION_MARK,
            EXPORT_MARK,
        ):
            root.pop(key, None)
    prune_runs(context.scene)
    # 多物体部件模式按各原始成员的快照逐一恢复; 单源模式按根快照恢复
    members = (state or {}).get("members")
    if isinstance(members, list) and members:
        state_by_name = {item["name"]: item for item in members if item.get("name")}
        for obj in real_sources:
            restore_source_visibility(context, obj, state_by_name.get(obj.name))
            if keep_recipes and recipes:
                set_all_recipes(obj, recipes)
    elif real_sources:
        restore_source_visibility(context, real_sources[0], state)
        if keep_recipes and recipes:
            set_all_recipes(real_sources[0], recipes)
    return removed, (
        real_sources[0]
        if real_sources
        else (source if source in bpy.data.objects.values() else None)
    )


def export_record(root):
    """资产的导出记录

    root 资产根集合
    返回 记录字典; 没有导出过时为 None
    """
    return _record(root, EXPORT_MARK)


def set_export_record(root, record):
    """写入资产的导出记录

    root 资产根集合
    record 记录字典
    """
    root[EXPORT_MARK] = record


def clear_export_record(root):
    """清除资产的导出记录 (不删磁盘上的 FBX 文件)

    root 资产根集合
    """
    root.pop(EXPORT_MARK, None)


def owned(item, asset_id, stage):
    """判断插件自有的数据块是否属于给定资产与阶段; 删除或替换前用它核对归属

    item 数据块, 例如动作
    asset_id 资产标识
    stage 阶段标记值
    返回 属于为真
    """
    return shards.asset_of(item) == asset_id and item.get(STAGE_MARK) == stage


def claim(item, asset_id, stage):
    """把新建的数据块标记为属于给定资产与阶段

    item 数据块
    asset_id 资产标识
    stage 阶段标记值
    """
    item[shards.ASSET_MARK] = asset_id
    item[STAGE_MARK] = stage


def runs(scene):
    """场景上的模拟会话记录

    scene 场景
    返回 {会话标识: 记录}; 没有时为空字典
    """
    return _record(scene, RUNS_MARK) or {}


def set_runs(scene, records):
    """整体写回场景的模拟会话记录

    scene 场景
    records {会话标识: 记录}
    """
    scene[RUNS_MARK] = records


def add_run(scene, run_id, record):
    """登记一次模拟会话, 同时清掉已经没有资产引用的旧会话

    scene 场景
    run_id 会话标识
    record 会话记录
    """
    records = runs(scene)
    records[run_id] = record
    set_runs(scene, records)
    prune_runs(scene)


def prune_runs(scene):
    """只保留仍被某个资产的模拟记录引用的会话

    scene 场景
    """
    used = set()
    for roots in roots_by_id().values():
        for root in roots:
            record = sim_record(root)
            if record is not None:
                used.add(record.get("run"))
    set_runs(scene, {run_id: run for run_id, run in runs(scene).items() if run_id in used})
