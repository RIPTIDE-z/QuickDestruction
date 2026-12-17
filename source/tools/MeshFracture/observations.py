"""观测插件 - 网格破碎的验收采集器, 读取求值碎块并报告几何事实"""

import math

from mathutils import Vector

from ...common import asset, geometry, shards
from ...common.blender_context import evaluated_mesh, mesh_edit
from ...domain.evidence import Fact, Probe


def _fragment(obj, graph):
    """按求值后的世界坐标检查无面网格和非有限坐标

    obj 碎块物体
    graph 已求值的依赖图
    返回 单块碎块的测量字典
    """
    with evaluated_mesh(obj, graph) as (evaluated, mesh):
        matrix = evaluated.matrix_world.copy()
        valid = bool(mesh and mesh.polygons and mesh.vertices)
        finite = valid and all(
            math.isfinite(v) for vertex in mesh.vertices for v in matrix @ vertex.co
        )
        # 开放部件仍可用作薄壳, 对它们不编造体积
        volume = None
        open_edges = None
        if finite:
            with mesh_edit(mesh) as bm:
                open_edges = sum(not edge.is_manifold for edge in bm.edges)
                if not open_edges and not geometry.is_not_closed(bm):
                    volume = bm.calc_volume(signed=False) * abs(matrix.to_3x3().determinant())
        return {
            "volume_bu3": volume,
            "non_manifold_edges": open_edges,
            "world_bounds": [list(matrix @ Vector(c)) for c in evaluated.bound_box]
            if finite
            else None,
            "path": list(shards.path_of(obj)),
            "name": obj.name,
            "faces": len(mesh.polygons) if mesh else 0,
            "triangles": sum(p.loop_total - 2 for p in mesh.polygons) if mesh else 0,
            "valid": finite,
            "geometry": geometry.geometry_digest(mesh) if valid else None,
        }


def fragments(scope):
    """统计当前版本内的最终碎块, 不把调试点、父物体计入分母

    scope 观测作用域, 含上下文与资产根集合
    返回 (指标到 Fact 的映射, 每块碎块的明细列表)
    """
    graph = scope.context.evaluated_depsgraph_get()
    rows = [
        {
            **_fragment(obj, graph),
            "fragment_ref": asset.fragment_ref(scope.root, obj),
            "pinned": shards.is_pinned(obj),
        }
        for obj in asset.shards_of(scope.root)
    ]
    n = len(rows)
    valid = sum(row["valid"] for row in rows)
    closed = [row["volume_bu3"] for row in rows if row["volume_bu3"] is not None]
    # 集合本身始终检查一次, 零个对象也应明确判为数量不合格
    return {
        "valid_fragments": Fact(valid, 1, 1),
        "invalid_fragments": Fact(n - valid, n, n),
        "triangles": Fact(sum(row["triangles"] for row in rows), n, n),
        "closed_volume": Fact(sum(closed) if closed else None, len(closed), n, "BU³"),
    }, rows


GEOMETRY = Probe(
    "geometry", fragments, ("valid_fragments", "invalid_fragments", "triangles", "closed_volume")
)
