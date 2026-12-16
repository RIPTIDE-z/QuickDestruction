"""跨入口生产参数: 领域字段名、适用产物、约束与生效规则放在同一处"""

from dataclasses import dataclass

# 工具清单和 Blender 相机共用世界坐标视向, 不允许用任意字符串拼输出路径
VIEWS = {
    "front": (0, -1, 0),
    "back": (0, 1, 0),
    "top": (0, 0, 1),
    "bottom": (0, 0, -1),
    "left": (-1, 0, 0),
    "right": (1, 0, 0),
    "iso": (1, -1.4, 0.85),
    "rear_iso": (-1, 1.4, 0.85),
}


def frame_file(frame, view):
    if type(frame) is not int or frame < 0 or view not in VIEWS:
        raise ValueError("Invalid frame or view")
    return f"{view}_{frame:06d}.png"


@dataclass(frozen=True)
class Input:
    key: str
    product: str
    parameter: str
    schema: dict
    default: object


def choice(*values):
    return {"type": "string", "enum": list(values)}


def integer(low, high, description):
    return {"type": "integer", "minimum": low, "maximum": high, "description": description}


# 这里选择可复现的生产子集, 保留各工具更细的 GUI 编辑参数
FIELDS = (
    Input("method", "fracture", "method", choice("CUT", "PARTS", "UV_ISLANDS"), "CUT"),
    Input("seed", "fracture", "random_seed", integer(0, 2147483647, "局部随机种子"), 0),
    Input(
        "seed_limit",
        "fracture",
        "first_cut_seeds",
        integer(2, 5000, "首轮种子上限, 不等于最终碎块数"),
        100,
    ),
    Input(
        "material",
        "physics",
        "material",
        choice("CONCRETE", "WOOD", "GLASS", "METAL", "BRICK", "STONE", "CERAMIC", "SHELL"),
        "CONCRETE",
    ),
    Input("activation", "physics", "activation", choice("FREE", "FROZEN", "SLEEPING"), "FREE"),
    Input("anchor_bottom", "physics", "use_anchor_bottom", {"type": "boolean"}, False),
    Input("end_frame", "simulation", "frame_end", integer(1, 10000, "从第 0 帧烘焙到该帧"), 90),
    Input("rig_mode", "rig", "rig_mode", choice("SHARDS", "SWAP"), "SHARDS"),
)
PARAMETERS = {field.key: field.schema for field in FIELDS}
TARGETS = choice("fracture", "physics", "simulation", "rig")


def recipes(args, products):
    """只展开目标所需的参数, 领域预设交给对应插件补全"""
    result = {key: {} for key in products}
    for field in FIELDS:
        if field.product in result:
            result[field.product][field.parameter] = args.get(field.key, field.default)
    if "fracture" in result:
        result["fracture"].update(
            source=["VERT_OWN"], recursion=0, recursion_clamp=0, hide_source=True
        )
    if "simulation" in result:
        result["simulation"].update(frame_start=0, quality="FINAL")
    return result
