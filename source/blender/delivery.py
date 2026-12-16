"""FBX 的独立生产和回读, 不修改已交付的模型"""

import bpy

from ..common import asset
from ..framework.pipeline import stage_spec
from ..tools.GameExport.api import export_fbx
from ..tools.GameExport.constants import ANIM_RANGE_FULL
from ..tools.GameExport.core import fbx


def _hierarchy(armature):
    return {bone.name: bone.parent.name if bone.parent else None for bone in armature.data.bones}


def describe(root, args, folder, stem):
    """固定输出主干与目录, 路径只由当前作业决定"""
    config = stage_spec("export").normalize(
        {
            "engine": args["engine"],
            "directory": str(folder),
            "file_name": stem,
            "anim_range": ANIM_RANGE_FULL,
            "export_final_pose": args["final_pose"],
        }
    )
    values = stage_spec("export").schema.resolve(config)
    files = {}
    for take in fbx.takes(root, values):
        files[take.path.name] = {
            "bones": _hierarchy(take.armature),
            "frames": [f - take.shift for f in take.frames],
        }
    if args["final_pose"]:
        files[fbx.final_pose_path(root, values).name] = {"bones": {}, "frames": []}
    return config, files


def export(context, request, folder):
    lookup = asset.roots_by_id()
    roots = [lookup[ref][0] for ref in request["asset_refs"]]
    asset.validate(roots)
    files = {}
    configs = []
    for i, root in enumerate(roots):
        stem = "Destruction" if len(roots) == 1 else f"Destruction_{i + 1:02d}"
        config, planned = describe(root, request["arguments"], folder / "fbx", stem)
        if files.keys() & planned.keys():
            raise ValueError("Duplicate FBX name")
        configs.append(config)
        files.update(planned)
    if request["action"] == "export_plan":
        return {"files": files}
    if files != request["files"]:
        raise ValueError("Export targets changed")
    paths = [
        path
        for root, config in zip(roots, configs, strict=True)
        for path in export_fbx(context, root, config, overwrite=False)
    ]
    if sorted(p.name for p in paths) != sorted(files):
        raise ValueError("Unexpected export file set")
    return {"files": files}


def readback(request, folder):
    """导入每个文件前清空独立进程的现场, 防止上一个文件的数据掩盖缺失骨架"""
    observations = []
    for name, expected in request["files"].items():
        bpy.ops.wm.read_factory_settings(use_empty=True)
        path = folder.parent / "compute" / "fbx" / name
        outcome = bpy.ops.import_scene.fbx(filepath=str(path), anim_offset=0.0)
        meshes = [obj for obj in bpy.context.scene.objects if obj.type == "MESH"]
        rigs = [obj for obj in bpy.context.scene.objects if obj.type == "ARMATURE"]
        hierarchy = _hierarchy(rigs[0]) if rigs else {}
        action = rigs[0].animation_data.action if rigs and rigs[0].animation_data else None
        frames = [round(f) for f in action.frame_range] if action else []
        valid = (
            "FINISHED" in outcome
            and bool(meshes)
            and all(m.data.polygons for m in meshes)
            and len(rigs) == int(bool(expected["bones"]))
            and hierarchy == expected["bones"]
            and frames == expected["frames"]
        )
        observations.append(
            {
                "file": name,
                "source": "file_readback",
                "meshes": len(meshes),
                "bones": len(hierarchy),
                "frames": frames,
                "expected_frames": expected["frames"],
                "valid": valid,
            }
        )
    ok = bool(observations) and all(r["valid"] for r in observations)
    return {
        "verification": "passed" if ok else "failed",
        "observations": observations,
        "checks": [{"code": "FBX_READBACK", "status": "passed" if ok else "failed"}],
        "evidence": {"files": observations},
    }
