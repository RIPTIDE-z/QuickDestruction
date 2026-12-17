"""独立进程中的动画观测, 同一视角使用整段运动的固定镜头"""

import colorsys
import hashlib
import json
import math
from array import array

import bpy
from mathutils import Quaternion, Vector

from ..common import asset, drivers, shards
from ..common.blender_context import evaluated_mesh
from ..common.status import (
    CURRENT,
    contacts,
    keyframe_issues,
    rig_status,
    scheduled,
    simulation_status,
)
from ..domain.intent import VIEWS, frame_file
from ..tools.Rig.api import skin_samples

# 投影面积小于该值 (像素平方) 的面视为亚像素碎片, 只作外边界参考而不要求必须画出
MIN_PROJECTED_AREA = 0.1


def _roots(request):
    """按资产引用取回并校验审阅用的根集合

    request 含 asset_refs 的请求字典
    返回 资产根集合列表
    """
    lookup = asset.roots_by_id()
    roots = [lookup[ref][0] for ref in request["asset_refs"]]
    asset.validate(roots)
    return roots


def describe(context, request):
    """只接受每个目标都具有可用轨迹的共同帧段, 不允许把不存在的帧钳到末帧"""
    roots = _roots(request)
    records = [asset.sim_record(root) for root in roots]
    if not all(records):
        raise ValueError("Bake the selected assets before animation review")
    for root in roots:
        state = rig_status if request["subject"] == "rig" else simulation_status
        status = state(root, context.scene)
        if status.state != CURRENT:
            raise ValueError(f"Outdated {request['subject']}: {root.name}, {status.reason}")
        if issues := drivers.collider_issues(context, asset.sim_record(root)):
            raise ValueError(f"Rebake collider inputs: {issues[0]}")
        if issues := keyframe_issues(root):
            raise ValueError(f"Invalid baked track: {issues[0]}")
    first = max(r["frame_start"] for r in records)
    last = min(r["frame_end"] for r in records)
    if (
        len({(r["frame_start"], r["frame_end"]) for r in records}) > 1
        and not {"start", "end"} <= request.keys()
    ):
        raise ValueError(f"Different bake ranges, specify a common interval within {first}..{last}")
    start = request.get("start", first)
    end = request.get("end", last)
    if not first <= start <= end <= last:
        raise ValueError(f"Expected frames within {first}..{last}")
    count = (end - start + 1) * len(request["views"])
    render = context.scene.render
    joint = request.get("include_colliders", False)
    if joint and not _colliders(context.scene):
        raise ValueError("No active mesh colliders")
    return {
        "start": start,
        "end": end,
        "views": request["views"],
        "subject": request["subject"],
        "resolution": request["resolution"],
        "fps": render.fps / render.fps_base,
        "include_colliders": joint,
        "frames": end - start + 1,
        "images": count,
        "skin_first": {
            shards.asset_of(root): asset.rig_record(root).get("show_frame") for root in roots
        }
        if request["subject"] == "rig"
        else {},
        "full_range": all((r["frame_start"], r["frame_end"]) == (start, end) for r in records),
    }


def _colliders(scene):
    """返回场景中启用的网格碰撞体驱动列表

    scene 场景
    返回 碰撞体物体列表
    """
    return [o for o in drivers.driver_objects(scene) if drivers.role_of(o) == drivers.COLLIDER]


def _subjects(context, roots, plan):
    """按审阅主题选出要渲染的碎块或蒙皮物体, 可附加碰撞体

    context Blender 上下文
    roots 资产根集合序列
    plan 审阅计划字典
    返回 待渲染物体列表
    """
    targets = _objects(roots, plan["subject"])
    if plan["include_colliders"]:
        targets.extend(_colliders(context.scene))
    return targets


def _objects(roots, subject):
    """返回指定审阅主题对应的物体

    roots 资产根集合序列
    subject 审阅主题, fragments 或 rig
    返回 物体列表
    """
    if subject == "rig":
        return [obj for root in roots for obj in asset.rig_objects(root)[1]]
    return [obj for root in roots for obj in asset.shards_of(root)]


def _bounds(objects, graph):
    """每帧仅用求值包围盒的八个角做取景, 不缓存全段网格"""
    corners = []
    for obj in objects:
        evaluated = obj.evaluated_get(graph)
        corners.extend(evaluated.matrix_world @ Vector(c) for c in evaluated.bound_box)
    if not corners or not all(math.isfinite(value) for p in corners for value in p):
        raise ValueError("Missing or invalid geometry bounds")
    return corners


def _range(points):
    """计算点集的轴对齐包围盒最小点与最大点

    points 世界坐标点列表
    返回 (low, high)
    """
    low = Vector(tuple(min(p[i] for p in points) for i in range(3)))
    high = Vector(tuple(max(p[i] for p in points) for i in range(3)))
    return low, high


def _frames(plan):
    """返回审阅计划覆盖的整数帧范围

    plan 审阅计划字典
    返回 range 对象
    """
    return range(plan["start"], plan["end"] + 1)


def _cameras(context, objects, plan, folder):
    """先扫描整段运动, 各视角在相机坐标系独立求边界, 播放中不追焦或缩放"""
    rotations = {view: (-Vector(VIEWS[view])).to_track_quat("-Z", "Y") for view in plan["views"]}
    extremes = {view: [] for view in rotations}
    for frame in _frames(plan):
        _cancel(folder)
        context.scene.frame_set(frame)
        points = _bounds(objects, context.evaluated_depsgraph_get())
        for view, rotation in rotations.items():
            transform = rotation.inverted().to_matrix()
            extremes[view].extend(_range([transform @ p for p in points]))
    cameras = {}
    for view, rotation in rotations.items():
        low, high = _range(extremes[view])
        size = high - low
        width = max(size.x, size.y) * 1.12
        if width <= 1e-6:
            raise ValueError("Degenerate preview bounds")
        cameras[view] = {
            "center": list(rotation @ ((low + high) * 0.5)),
            "ortho_scale": width,
            "distance": size.z * 0.5 + width,
            "rotation": list(rotation),
        }
    return cameras


def _set_mesh(obj, evaluated, graph, palette):
    """变形网格逐帧替换, 释放上一帧副本避免内存随帧数增长"""
    mesh = bpy.data.meshes.new_from_object(evaluated, depsgraph=graph)
    mesh.materials.clear()
    for mat in palette:
        mesh.materials.append(mat)
    origins = evaluated.data.attributes.get(shards.FACE_SHARD_ATTRIBUTE)
    for face in mesh.polygons:
        face.material_index = (
            max(0, origins.data[face.index].value) % len(palette) if len(palette) > 1 else 0
        )
        face.use_smooth = False
    if obj is None:
        return bpy.data.objects.new("Fragment", mesh)
    previous = obj.data
    obj.data = mesh
    bpy.data.meshes.remove(previous)
    return obj


def _color(index, collider=False):
    """为分色检查网格生成稳定的自发光颜色材质

    index 碎块或调色板序号
    collider 为真时使用醒目的碰撞体颜色
    返回 新建材质
    """
    mat = bpy.data.materials.new("Fragment")
    # Cycles 使用着色节点, 只设置视口颜色会得到整片灰色
    color = (*colorsys.hsv_to_rgb((index * 0.618 + 0.54) % 1, 0.82, 0.74), 1)
    if collider:
        color = (1.0, 0.12, 0.015, 1)
    mat.diffuse_color = color
    shader = next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
    shader.inputs["Base Color"].default_value = color
    shader.inputs["Roughness"].default_value = 0.8
    return mat


def _scene(resolution):
    """创建独立检查场景: 正交相机, 透明背景与确定性的 Workbench 材质色渲染

    Workbench 直接光栅化材质显示色, 薄片和窄投影不会被路径采样漏掉, 同一帧重复渲染结果一致
    resolution 输出边长像素
    返回 检查场景
    """
    scene = bpy.data.scenes.new("Inspection")
    camera = bpy.data.objects.new("Check Camera", bpy.data.cameras.new("Check Camera"))
    scene.collection.objects.link(camera)
    camera.data.type = "ORTHO"
    scene.camera = camera
    scene.render.engine = "BLENDER_WORKBENCH"
    shading = scene.display.shading
    shading.light = "STUDIO"
    shading.color_type = "MATERIAL"
    shading.show_shadows = False
    shading.show_cavity = False
    shading.show_object_outline = False
    shading.show_specular_highlight = False
    scene.render.resolution_x = scene.render.resolution_y = resolution
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_mode = "RGBA"
    scene.render.image_settings.color_depth = "8"
    scene.render.film_transparent = True
    return scene


def _cancel(folder):
    """在可中断点检查取消标记文件, 已取消时抛出异常

    folder 当前阶段目录
    """
    if (folder.parent / "cancel").exists():
        raise InterruptedError("cancelled")


def _place(camera, shot):
    """把相机放到固定镜头参数指定的位置与姿态

    camera 相机物体
    shot 镜头参数字典
    """
    rotation = Quaternion(shot["rotation"])
    camera.location = Vector(shot["center"]) + rotation @ Vector((0, 0, shot["distance"]))
    camera.rotation_euler = rotation.to_euler()
    camera.data.ortho_scale = shot["ortho_scale"]
    camera.data.clip_start = shot["ortho_scale"] * 0.001
    camera.data.clip_end = shot["distance"] * 3


def _pose(objects, copies, scene, graph):
    """普通刚体只更新世界矩阵, 蒙皮与带修改器的碎块按当前依赖图重新取网格"""
    for index, source in enumerate(objects):
        evaluated = source.evaluated_get(graph)
        if index >= len(copies):
            # 合并后的蒙皮网格按来源面着色, 整体底座没有碎块编号
            origins = source.data.attributes.get(shards.FACE_SHARD_ATTRIBUTE)
            count = min(64, 1 + max((v.value for v in origins.data), default=0)) if origins else 1
            collision = drivers.role_of(source) == drivers.COLLIDER
            palette = [_color(index + i, collision) for i in range(max(1, count))]
            obj = _set_mesh(None, evaluated, graph, palette)
            scene.collection.objects.link(obj)
            copies.append(obj)
        elif source.modifiers or source.data.shape_keys or source.data.animation_data:
            obj = copies[index]
            _set_mesh(obj, evaluated, graph, list(obj.data.materials))
        copies[index].matrix_world = evaluated.matrix_world.copy()


def _pixels(path, size):
    """读取落盘的 RGBA 图, 由前景透明度检查空图和贴边, 不以颜色数代替运动判断"""
    image = bpy.data.images.load(str(path), check_existing=False)
    try:
        if tuple(image.size) != (size, size) or image.channels != 4:
            raise ValueError("Invalid image dimensions or channels")
        pixels = array("f", [0]) * len(image.pixels)
        image.pixels.foreach_get(pixels)
        colors = set()
        low_x = low_y = size
        high_x = high_y = -1
        count = 0
        for i, opacity in enumerate(pixels[3::4]):
            if opacity < 0.1:
                continue
            count += 1
            y, x = divmod(i, size)
            low_x, high_x = min(x, low_x), max(x, high_x)
            low_y, high_y = min(y, low_y), max(y, high_y)
            if i % 11 == 0:
                rgb = pixels[4 * i : 4 * i + 3]
                if max(rgb) - min(rgb) > 0.15:
                    colors.add(tuple(round(c * 15) for c in rgb))
        return {
            "foreground_pixels": count,
            "color_bins": len(colors),
            "pixel_hash": hashlib.sha256(pixels).hexdigest(),
            "pixel_bounds": [low_x, low_y, high_x, high_y] if count else None,
            "touches_border": bool(
                count and (min(low_x, low_y) == 0 or max(high_x, high_y) == size - 1)
            ),
        }
    finally:
        bpy.data.images.remove(image)


def _draw(context, objects, plan, folder, sequence):
    """逐帧逐视角渲染检查图并记录进度事件

    context Blender 上下文
    objects 待渲染物体列表
    plan 审阅计划字典
    folder 输出目录
    sequence 为真时按帧命名输出, 否则输出单张 view.png
    返回 无
    """
    cameras = _cameras(context, objects, plan, folder)
    scene = _scene(plan["resolution"])
    copies = []
    done = 0
    for frame in _frames(plan):
        context.scene.frame_set(frame)
        _pose(objects, copies, scene, context.evaluated_depsgraph_get())
        for view, shot in cameras.items():
            _cancel(folder)
            _place(scene.camera, shot)
            file = frame_file(frame, view) if sequence else "view.png"
            scene.render.filepath = str(folder / file)
            if "FINISHED" not in bpy.ops.render.render(scene=scene.name, write_still=True):
                raise ValueError("Render cancelled")
            done += 1
            if sequence:
                with (folder / "events.jsonl").open("a", encoding="utf-8") as stream:
                    stream.write(
                        json.dumps(
                            {"done": done, "total": plan["images"], "frame": frame, "view": view}
                        )
                        + "\n"
                    )
    return cameras


def render(context, request, folder):
    """单帧和连续渲染使用同一求值路径, 单帧按当前姿态取景"""
    roots = _roots(request)
    if request["action"] == "animation":
        plan = describe(context, request)
        if plan != request["timeline"]:
            raise ValueError("Animation changed after planning")
        return {"cameras": _draw(context, _subjects(context, roots, plan), plan, folder, True)}
    view = request["view"]
    frame = request["frame"]
    plan = {"start": frame, "end": frame, "views": [view], "resolution": 512}
    shot = _draw(context, _objects(roots, "fragments"), plan, folder, False)[view]
    stats = _pixels(folder / "view.png", 512)
    if not stats["foreground_pixels"]:
        raise ValueError("Empty preview")
    return {
        "frame": frame,
        "view": view,
        **shot,
        "resolution": [512, 512],
        "framing": "evaluated_bounds",
        **stats,
        "image_status": "generated",
    }


def _projection(objects, graph, shot, size):
    """从原场景的求值顶点独立预测正交投影边界, 可发现渲染副本卡在旧帧

    返回 (显著面边界, 全部面边界): 显著面是投影面积不小于 MIN_PROJECTED_AREA 像素平方的面;
    光栅化器会跳过或亚像素抖动合并比这更小的薄片, 因此只要求像素前景包住显著面边界,
    同时不允许像素前景超出全部面边界
    """
    inverse = Quaternion(shot["rotation"]).inverted().to_matrix()
    scale = size / shot["ortho_scale"]
    offset = inverse @ Vector(shot["center"])
    full = [math.inf, math.inf, -math.inf, -math.inf]
    significant = [math.inf, math.inf, -math.inf, -math.inf]
    for obj in objects:
        with evaluated_mesh(obj, graph) as (evaluated, mesh):
            transform = inverse.to_4x4() @ evaluated.matrix_world
            projected = [transform @ vertex.co for vertex in mesh.vertices]
            for polygon in mesh.polygons:
                corners = [projected[index] for index in polygon.vertices]
                points = [
                    (
                        (corner.x - offset.x) * scale + size / 2,
                        (corner.y - offset.y) * scale + size / 2,
                    )
                    for corner in corners
                ]
                xs = [point[0] for point in points]
                ys = [point[1] for point in points]
                _grow(full, xs, ys)
                area = 0.0
                ax, ay = points[0]
                for index in range(1, len(points) - 1):
                    bx, by = points[index]
                    cx, cy = points[index + 1]
                    area += abs((bx - ax) * (cy - ay) - (cx - ax) * (by - ay)) * 0.5
                if area >= MIN_PROJECTED_AREA:
                    _grow(significant, xs, ys)
    return (
        [round(value) for value in significant],
        [round(value) for value in full],
    )


def _grow(box, xs, ys):
    """把一组像素坐标并入边界盒 (最小 x, 最小 y, 最大 x, 最大 y)"""
    box[0] = min(box[0], min(xs))
    box[1] = min(box[1], min(ys))
    box[2] = max(box[2], max(xs))
    box[3] = max(box[3], max(ys))


def _check_image(path, expected, size):
    """空图、越界、明显偏离实际姿态的画面均不能作为成功交付

    expected 为 (显著面边界, 全部面边界) 二元组
    """
    stats = _pixels(path, size)
    actual = stats["pixel_bounds"]
    significant, full = expected
    tol = max(3, size * 0.01)
    issues = []
    if not actual:
        issues.append("EMPTY_FRAME")
    elif stats["touches_border"]:
        issues.append("FRAME_CLIPPED")
    else:
        # 像素必须覆盖显著面: 前景左/下界不能晚于显著面, 右/上界不能早于显著面
        missing = max(
            actual[0] - significant[0],
            actual[1] - significant[1],
            significant[2] - actual[2],
            significant[3] - actual[3],
        )
        # 像素不能超出全部几何的投影范围
        outside = max(
            full[0] - actual[0],
            full[1] - actual[1],
            actual[2] - full[2],
            actual[3] - full[3],
        )
        if missing > tol or outside > tol:
            issues.append("PROJECTION_MISMATCH")
    delta = max(abs(a - b) for a, b in zip(actual, significant, strict=True)) if actual else None
    return {
        **stats,
        "expected_bounds": significant,
        "full_bounds": full,
        "edge_error_px": delta,
        "issues": issues,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def _skin_checks(context, roots, plan):
    """绑定检查覆盖请求内每个碎块可见帧, 其余帧只报告画面检查"""
    results = {frame: [] for frame in _frames(plan)}
    if plan["subject"] == "rig":
        for root in roots:
            for frame, sample in skin_samples(context, root, results).items():
                results[frame].append({"asset_ref": shards.asset_of(root), **sample})
    return results


def _motion(roots, graph):
    """对比求值姿态和每块碎块的静止姿态, 与当前选区和上一张图片无关"""
    count = 0
    moved = 0
    peak = 0.0
    drift = []
    for root in roots:
        anchors = set(asset.sim_record(root).get("anchored", ()))
        for i, obj in enumerate(asset.shards_of(root)):
            initial = asset.rest_matrix(obj)
            current = obj.evaluated_get(graph).matrix_world
            distance = (current.translation - initial.translation).length
            angle = initial.to_quaternion().rotation_difference(current.to_quaternion()).angle
            if not math.isfinite(distance + angle):
                raise ValueError("Non-finite transform")
            count += 1
            peak = max(peak, distance)
            if max(distance, angle) > shards.STATIC_EPSILON:
                moved += 1
                if i in anchors:
                    drift.append(obj.name)
    return {"shards": count, "displaced": moved, "max_distance_bu": peak, "anchor_drift": drift}


def _event_frames(roots, plan, read):
    """交接记录按原始帧号索引, 汇总时不重复累计各机位"""
    rows = {f: [] for f in _frames(plan)}
    for root in roots:
        recorded = read(asset.sim_record(root))
        if recorded is None:
            return None
        for event in recorded:
            if event["frame"] in rows:
                rows[event["frame"]].append({"asset_ref": shards.asset_of(root), **event})
    return rows


def verify(context, request, folder):
    """新进程重新打开源场景, 逐帧回读 PNG, 证据页保留全部帧而非仅抽样"""
    plan = request["timeline"]
    roots = _roots(request)
    if describe(context, request) != plan:
        raise ValueError("Animation changed before readback")
    objects = _subjects(context, roots, plan)
    events = _event_frames(roots, plan, contacts)
    planned = _event_frames(roots, plan, scheduled)
    colliders = _colliders(context.scene)
    skin = _skin_checks(context, roots, plan)
    rows = []
    last = {}
    samples = {}
    for frame in _frames(plan):
        _cancel(folder)
        context.scene.frame_set(frame)
        graph = context.evaluated_depsgraph_get()
        motion = _motion(roots, graph)
        samples[str(frame)] = {
            "frame": frame,
            "motion": motion,
            "contacts": events[frame] if events is not None else None,
            "scheduled": planned[frame] if planned is not None else None,
            "colliders": [
                {
                    "label": o.name,
                    "world_matrix": [
                        v for axis in o.evaluated_get(graph).matrix_world for v in axis
                    ],
                }
                for o in colliders
            ],
            "skin": skin[frame],
        }
        for view in plan["views"]:
            name = frame_file(frame, view)
            expected = _projection(objects, graph, request["cameras"][view], plan["resolution"])
            stats = _check_image(folder.parent / "compute" / name, expected, plan["resolution"])
            if motion["anchor_drift"]:
                stats["issues"].append("ANCHOR_DRIFT")
            if any(s["error_bu"] > s["tolerance_bu"] for s in skin[frame]):
                stats["issues"].append("SKIN_MISMATCH")
            row = {
                "frame": frame,
                "view": view,
                "file": name,
                **stats,
            }
            row["unchanged_pixels"] = last.get(view) == stats["pixel_hash"]
            last[view] = stats["pixel_hash"]
            rows.append(row)
            with (folder / "events.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(
                    json.dumps(
                        {"done": len(rows), "total": plan["images"], "frame": frame, "view": view}
                    )
                    + "\n"
                )
    return {"images": rows, "samples": samples}
