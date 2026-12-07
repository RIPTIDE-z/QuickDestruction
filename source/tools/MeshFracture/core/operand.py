"""首次切割的操作数 - 源物体求值网格的临时副本, 布尔求交只读这个副本, 源网格不被改写

副本上做这几件事:
    每个面记下来源面序号, 布尔求交把它带到碎块上, 最终合并共面面时据此只合并切割产生的边
    点域颜色存成面角副本, 原因见 point_colors.py
    只切选中部件时只保留选中的连通块与和它们嵌套的连通块, 其余连通块作为不切的部件交给调用方
    关闭填充时把嵌套的内层曲面翻向朝内, 原因见 common/hollow.py
    清掉面隐藏标记: 布尔结果里仍然隐藏的面才被当成断面
保留布尔修改器时修改器会一直引用操作数, 临时副本无处安放, 那时操作数就是源物体本身
"""

from dataclasses import dataclass, field

import bmesh
import bpy

from ....common.blender_context import mesh_edit
from ....common.hollow import reversed_faces
from ..constants import SOURCE_FACE_ATTRIBUTE
from ..errors import MeshFractureError
from ..settings import bakes_booleans, cuts_selected, hollows_source
from . import islands, point_colors, selection
from .shard_objects import discard_object

# 临时操作数的物体名前缀之后跟切割期临时名, 由回收账本负责回收
OPERAND_LABEL = "operand"
# 只切选中部件时没有选中的面
NO_SELECTION_MESSAGE = (
    'No faces of "{name}" are selected; select the parts to cut in Edit Mode, '
    "or turn off Cut Selected Parts"
)


@dataclass
class Operand:
    """首次切割的操作数与不切的部件"""

    # 操作数物体: 临时副本, 保留布尔修改器时就是源物体
    obj: object
    # 源物体求值后的世界矩阵, 也是不切部件网格的世界矩阵
    matrix: object
    # 不切的部件网格, 局部坐标与源物体相同; 按 cut_unsplit 分好组, 合成一块时只有一个
    loose: list = field(default_factory=list)


def _prepare_faces(bm, settings):
    """操作数的面: 关闭填充时翻转朝向与嵌套深度不符的封闭曲面, 并清掉隐藏标记

    bm 操作数的 BMesh, 原地修改
    settings 参数值
    """
    if hollows_source(settings):
        flipped = reversed_faces(bm)
        if flipped:
            bmesh.ops.reverse_faces(bm, faces=flipped)
    # 源面的隐藏标记不能带进操作数: 布尔结果里仍然隐藏的面才被当成断面
    for face in bm.faces:
        face.hide = False


def _write_source_faces(mesh):
    """给每个面写来源面序号: 源网格里的面下标加一, 0 留给断面

    mesh 源网格的求值副本, 原地修改
    """
    found = mesh.attributes.get(SOURCE_FACE_ATTRIBUTE)
    if found is not None:
        mesh.attributes.remove(found)
    layer = mesh.attributes.new(SOURCE_FACE_ATTRIBUTE, "INT", "FACE")
    layer.data.foreach_set("value", range(1, len(mesh.polygons) + 1))


def _groups(labels, count, chosen, unsplit):
    """按要切与不切重新分组: 0 组是要切的连通块, 其余每组是一个不切的部件

    labels 每个面所属连通块的序号
    count 连通块数
    chosen 要切的连通块序号集合
    unsplit 不切部件的处理方式, TOGETHER 时全部不切的连通块合成一组
    返回 (每个面的组序号列表, 组数)
    """
    mapping, groups = [0] * count, 1
    for component in range(count):
        if component in chosen:
            continue
        # 合成一块时全部不切的连通块都在 1 组, 否则按连通块序号依次编组, 顺序可复现
        if unsplit == "TOGETHER":
            mapping[component] = 1
            groups = 2
        else:
            mapping[component] = groups
            groups += 1
    return [mapping[label] for label in labels], groups


def _link_operand(context, mesh, matrix, batch):
    """用操作数网格建临时物体, 链接在场景根集合里才会进入依赖图

    context Blender 上下文
    mesh 操作数网格, 已登记在回收账本里
    matrix 世界矩阵
    batch ShardBatch, 提供回收账本与临时名
    返回 操作数物体
    """
    name = f"{batch.naming.temp_name()}_{OPERAND_LABEL}"
    mesh.name = name
    operand = batch.naming.tracker.track("objects", bpy.data.objects.new(name, mesh))
    operand.matrix_world = matrix
    context.scene.collection.objects.link(operand)
    return operand


def _split(whole, chosen, labels, count, settings, batch):
    """把求值副本拆成要切的操作数网格与不切的部件网格

    whole 写好来源面序号的求值副本, 不改动
    chosen 要切的连通块序号集合
    labels 每个面所属连通块的序号
    count 连通块数
    settings 参数值
    batch ShardBatch, 新网格登记在它的账本里
    返回 (操作数网格, 不切部件网格列表)
    """
    grouped, groups = _groups(labels, count, chosen, settings.cut_unsplit)
    meshes = [None] * groups

    def emit(index, bm):
        """把一组的 BMesh 写成网格, 材质列表与求值副本一致; 0 组是操作数

        index 组序号, 0 是操作数, 其余是不切部件的网格
        bm 这一组的 BMesh, 写出后不再使用
        """
        if index == 0:
            _prepare_faces(bm, settings)
        else:
            # 不切的部件成为碎块的外表面, 不能带着隐藏标记被当成断面
            for face in bm.faces:
                face.hide = False
        mesh = batch.new_mesh()
        bm.to_mesh(mesh)
        for material in whole.materials:
            mesh.materials.append(material)
        meshes[index] = mesh

    islands.split_by_labels(whole, grouped, groups, emit)
    return meshes[0], meshes[1:]


def first_operand(context, obj, depsgraph, batch, settings):
    """为源物体的首次切割准备操作数; 只切选中部件时一并分出不切的部件

    副本取自求值后的网格, 修改器栈的结果也一并带入; 面的选中状态也随求值副本带来
    副本与部件网格都登记在回收账本里, 失败时随回滚删除; 操作数在取回布尔结果后由 release_operand 丢弃
    context Blender 上下文
    obj 源物体
    depsgraph 求值用的依赖图
    batch 首次切割的 ShardBatch
    settings 参数值
    返回 Operand; 只切选中部件而没有选中的面时抛 MeshFractureError
    """
    evaluated = obj.evaluated_get(depsgraph)
    matrix = evaluated.matrix_world.copy()
    if not bakes_booleans(settings):
        return Operand(obj, matrix)
    tracker = batch.naming.tracker
    whole = tracker.track("meshes", bpy.data.meshes.new_from_object(evaluated))
    _write_source_faces(whole)
    # 布尔求交不带点域属性的值, 点域颜色先存成面角副本, 收尾时换算回来
    point_colors.to_corners(whole)
    chosen, labels, count = None, None, 0
    if cuts_selected(settings):
        labels, count = islands.face_labels(whole)
        selected = selection.selected_components(whole, labels)
        if not selected:
            raise MeshFractureError(NO_SELECTION_MESSAGE, name=obj.name)
        chosen = selection.with_nested(whole, labels, count, selected)
    # 全部切: 副本整个作为操作数
    if chosen is None or len(chosen) == count:
        with mesh_edit(whole) as bm:
            _prepare_faces(bm, settings)
            bm.to_mesh(whole)
        return Operand(_link_operand(context, whole, matrix, batch), matrix)
    mesh, loose = _split(whole, chosen, labels, count, settings, batch)
    # 求值副本已经拆完, 不再需要
    tracker.bury(whole)
    return Operand(_link_operand(context, mesh, matrix, batch), matrix, loose)


def release_operand(tracker, obj, operand):
    """布尔取回结果后丢弃临时副本; 操作数就是源物体本身时什么也不做

    tracker 回收账本
    obj 被切的物体
    operand 求交用的操作数物体
    """
    if operand is not obj:
        discard_object(tracker, operand)
