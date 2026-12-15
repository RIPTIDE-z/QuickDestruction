"""命名计划 - 最终碎块按平铺序号统一命名 (001 起, 总数不少于 1000 时用 0001 起), 保留的父碎块按层收纳

切割期间碎块的内部身份仍由树状路径记录, 以便保留父子追溯关系;
对用户展示的最终碎块名字一律平铺为单层序号, 例如 Cube_cell_001, Cube_cell_002
集合结构: <源物体> 下是 <源物体>_Shards
保留父碎块时另有 <源物体>_Parents 与其中的 <源物体>_Parents_L<层>
"""

from dataclasses import dataclass

import bpy

from ....common import asset, shards
from ....framework.pipeline import STAGE_FRACTURE
from ..settings import hollows_source

# 切割期临时名的前缀, 最终名字由 apply_names 统一分配
TEMP_NAME_PREFIX = "QDTMP_"
# 重命名过渡用的临时前缀, 先全部改到临时名再赋最终名, 避免序号前移时触发 Blender 的 .001 后缀
RENUMBER_TEMP_PREFIX = "QDRENUM_"
# 源物体集合下碎块集合名的后缀
SHARDS_SUFFIX = "_Shards"
# 源物体集合下父碎块集合名的后缀
PARENTS_SUFFIX = "_Parents"
# 名字里源物体名最多占的 UTF-8 字节数
# Blender 5.2+ 的数据块名上限是 255 字节, 留足后缀与序号的空间
# 超出时 Blender 会截断名字, 截断后撞名由 Blender 加后缀区分
SOURCE_NAME_BYTES = 64
# 默认序号最小位数: 总数小于 1000 时为 3 位 (001), 不少于 1000 时自动升为 4 位 (0001) 及以上
MIN_INDEX_DIGITS = 3


def index_digits(total):
    """按碎块总数决定平铺编号位数: 小于 1000 用 3 位 (001), 达到 1000 用 4 位 (0001)

    total 最终碎块总数
    返回 编号位数
    """
    return max(MIN_INDEX_DIGITS, len(str(max(1, int(total)))))


def format_shard_name(source_name, suffix, index, total):
    """拼出单块最终碎块的平铺名字: <源名>_<后缀>_<平铺序号>, 空后缀省略

    source_name 源物体名
    suffix 碎块名后缀
    index 1 起的平铺序号
    total 资产最终碎块总数, 用于决定位数
    返回 碎块名
    """
    label = NamingPlan.short_label(source_name)
    digits = index_digits(total)
    number = f"{index:0{digits}d}"
    return "_".join(part for part in (label, suffix, number) if part)


def _rename_pairs(pairs):
    """两阶段安全改名: 先全改唯一临时名再写最终名, 避免资产内序号前移或重排时出现 .001 后缀

    pairs [(物体, 目标名), ...]
    """
    for offset, (obj, _target) in enumerate(pairs, 1):
        temp = f"{RENUMBER_TEMP_PREFIX}{offset:06d}"
        obj.name = temp
        if obj.data is not None:
            obj.data.name = f"{temp}_mesh"
    for obj, target in pairs:
        obj.name = target
        if obj.data is not None:
            obj.data.name = f"{target}_mesh"


def renumber_asset(root, suffix=None, *, flatten_paths=False):
    """重新平铺命名资产内的全部最终碎块, 供碎块编辑后或手动重排使用

    root 资产根集合
    suffix 碎块后缀; 为 None 时从资产破碎配方读取, 缺省为 "cell"
    flatten_paths 为真时同时把全部最终碎块的内部路径重排为连续单层 (1,), (2,), ...
    返回 重命名后的碎块列表
    """
    items = asset.shards_of(root)
    if not items:
        return []
    if suffix is None:
        recipe = asset.recipe_of(root, STAGE_FRACTURE) or {}
        suffix = str(recipe.get("shard_suffix", "cell"))
    source_name = asset.source_label(root)
    asset_id = shards.asset_of(root)
    total = len(items)
    pairs = []
    for index, obj in enumerate(items, 1):
        if flatten_paths:
            shards.mark(obj, obj.get(shards.SOURCE_MARK) or source_name, (index,), asset_id)
        pairs.append((obj, format_shard_name(source_name, suffix, index, total)))
    _rename_pairs(pairs)
    return items


@dataclass(frozen=True)
class ShardBatch:
    """一次切割产出的碎块的身份"""

    # 所属源物体的命名计划, 也提供回收账本与集合
    naming: "NamingPlan"
    # 被切物体的路径: 空元组是源物体本身, 否则是父碎块的路径
    path: tuple

    @property
    def first(self):
        """是否为源物体的首次切割

        返回 首次切割为真
        """
        return not self.path

    def new_mesh(self, name=None):
        """新建网格并登记到回收账本

        name 网格名, 为 None 时用切割期的临时名, 最终名字由 apply_names 统一分配
        返回 网格数据
        """
        name = self.naming.temp_name() if name is None else name
        return self.naming.tracker.track("meshes", bpy.data.meshes.new(name))

    def new_object(self, mesh, location, name=None):
        """用网格建碎块物体并链接进落点集合; 标记在切割结束后由 number 写入

        mesh 碎块的网格数据
        location 物体的位置
        name 物体名, 为 None 时取网格名
        返回 碎块物体
        """
        obj = self.naming.tracker.track("objects", bpy.data.objects.new(name or mesh.name, mesh))
        self.naming.landing.objects.link(obj)
        obj.location = location
        return obj

    def number(self, cells, start=1):
        """按顺序给本批碎块编号, 在被切物体的路径后追加序号并写入碎块标记与资产标识

        cells 本批碎块物体, 按顺序给序号
        start 第一块的序号; 只切选中部件时不切的部件接在切出的碎块之后编号
        """
        for index, cell in enumerate(cells, start):
            naming = self.naming
            shards.mark(cell, naming.source_name, (*self.path, index), naming.asset_id)


class NamingPlan:
    """一个源物体的命名与集合 - 最终碎块都在碎块集合里, 保留的父碎块按层收纳"""

    def __init__(self, source, collection, settings, tracker, gap=None, hollow=None):
        """记录命名参数, 在输出集合下建立源物体集合与碎块集合, 并把源物体集合登记为资产根

        source 源物体
        collection 输出集合, 源物体集合建在它下面
        settings 参数值
        tracker 回收账本
        gap 资产记录的切割间隙, 为 None 时取切面内缩量的 2 倍
        hollow 资产是否把内层曲面当作空腔, 为 None 时由参数决定
        """
        source_name = source.name
        # 源物体, 不切的部件建成碎块时要按它补断面材质槽与材质链接方式
        self.source = source
        # 源物体名在首次切割前固定, 标记里记录完整名
        self.source_name = source_name
        # 名字里用的源物体名, 按 UTF-8 字节截短, 不截断多字节字符
        self.label = self.short_label(source_name)
        # 碎块名后缀, 只用于碎块名
        self.suffix = settings.shard_suffix
        # 本次运行的回收账本
        self.tracker = tracker
        # 切割期临时名计数器
        self.temp_counter = 0
        # 源物体集合, 本源的全部产物都在它下面; 调试几何也放在这里
        self.root = self._new_collection(self.label, collection)
        # 资产标识: 源物体集合就是资产根, 切割间隙是切面内缩量的 2 倍
        # 同时记下是否把内层曲面当作空腔: 绑定构建从源物体取静止整体时要按同样的方式理解它
        # 部件转碎块没有切割间隙, 也不涉及空腔, 由调用方指定
        gap = 2.0 * settings.margin if gap is None else gap
        hollow = hollows_source(settings) if hollow is None else hollow
        self.asset_id = asset.create_asset(self.root, source, gap, hollow)
        # 碎块集合, 切割中与最终的碎块都在这里
        self.shards = self._new_collection(f"{self.label}{SHARDS_SUFFIX}", self.root)
        # 新建的碎块落进的集合, 默认是碎块集合; 递归期间隔离模块会临时改指工作集合
        self.landing = self.shards
        # 已被细分但保留下来的父碎块, 与碎块一起统一命名
        self.parents = []
        # 父碎块的总集合, 第一次保留父碎块时才建立
        self.parents_root = None
        # 各层父碎块的集合: 层号 -> 集合, 按需建立
        self.parent_levels = {}

    def _new_collection(self, name, parent):
        """新建集合, 登记到回收账本并链接到 parent 下

        name 集合名
        parent 父集合
        返回 新集合
        """
        collection = self.tracker.track("collections", bpy.data.collections.new(name))
        parent.children.link(collection)
        return collection

    @staticmethod
    def short_label(name):
        """名字里用的物体名: 按 UTF-8 字节截短, 不截断多字节字符

        name 物体名
        返回 截短后的名字
        """
        return name.encode("utf-8")[:SOURCE_NAME_BYTES].decode("utf-8", "ignore")

    def name_of(self, index, total, owner=None):
        """平铺序号对应的最终碎块名: 物体名, 后缀与平铺序号用下划线连接

        index 1 起的平铺序号
        total 资产最终碎块总数
        owner 碎块名里使用的物体名, 为 None 时用源物体名; 选中多个物体转碎块时是各部件自己的物体名
        返回 碎块名, 空后缀被省略
        """
        source = self.source_name if owner is None else owner
        return format_shard_name(source, self.suffix, index, total)

    def parent_name_of(self, path, total):
        """保留下来的父碎块名: 带 P<层> 标记, 避免与平铺后的最终碎块重名

        path 父碎块路径
        total 保留的父碎块总数
        返回 父碎块名
        """
        digits = index_digits(total)
        numbers = (f"{index:0{digits}d}" for index in path)
        level_tag = f"P{len(path)}"
        return "_".join(part for part in (self.label, self.suffix, level_tag, *numbers) if part)

    def first_batch(self):
        """源物体首次切割的批次

        返回 ShardBatch
        """
        return ShardBatch(self, ())

    def next_batch(self, parent):
        """递归细分 parent 的批次, 路径取自它的碎块标记

        parent 被细分的父碎块
        返回 ShardBatch
        """
        return ShardBatch(self, tuple(parent[shards.PATH_MARK]))

    def _parent_collection(self, level):
        """第 level 层父碎块的集合, 按需建立总集合与层集合

        level 层级, 首次切割为 1
        返回 集合
        """
        if self.parents_root is None:
            self.parents_root = self._new_collection(f"{self.label}{PARENTS_SUFFIX}", self.root)
        if level not in self.parent_levels:
            name = f"{self.label}{PARENTS_SUFFIX}_L{level}"
            self.parent_levels[level] = self._new_collection(name, self.parents_root)
        return self.parent_levels[level]

    def keep_parent(self, parent):
        """把已被细分的碎块移进它所在层的父碎块集合并加上标记, 此后它不再参与递归

        parent 被细分后保留下来的碎块
        """
        holder = self._parent_collection(parent[shards.LEVEL_MARK])
        # 先链接再解除原集合, 物体始终至少属于一个集合
        holder.objects.link(parent)
        for collection in parent.users_collection:
            if collection is not holder:
                collection.objects.unlink(parent)
        shards.mark_parent(parent)
        self.parents.append(parent)

    def temp_name(self):
        """切割期的临时名, 最终名字由路径决定

        返回 形如 QDTMP_000001 的名字
        """
        self.temp_counter += 1
        return f"{TEMP_NAME_PREFIX}{self.temp_counter:06d}"

    def final_name(self, number, total=1, owner=None):
        """部件转碎块的碎块名: 平铺单层编号, 创建时就能确定最终位数与名称

        number 碎块序号, 从 1 起
        total 本批碎块总数, 用于决定 3 位 (001) 还是 4 位 (0001)
        owner 部件自己的物体名, 为 None 时用源物体名; 多个物体时碎块名跟随各自的物体
        返回 物体名; 网格名是它加 _mesh, 与 apply_names 的结果一致
        """
        return self.name_of(number, total, owner)

    def apply_names(self, objects):
        """全部切割结束后统一平铺命名: 最终碎块按 001/0001 连续编号, 父碎块带层前缀防重名

        objects 碎块与保留的父碎块
        """
        finals = [obj for obj in objects if not shards.is_parent(obj)]
        parents = [obj for obj in objects if shards.is_parent(obj)]
        # 按路径排序保证同批切割每次得到的编号顺序确定可复现
        finals.sort(key=shards.path_of)
        total = len(finals)
        pairs = [(obj, self.name_of(index, total)) for index, obj in enumerate(finals, 1)]
        parent_total = len(parents)
        pairs.extend(
            (obj, self.parent_name_of(shards.path_of(obj), parent_total)) for obj in parents
        )
        _rename_pairs(pairs)
