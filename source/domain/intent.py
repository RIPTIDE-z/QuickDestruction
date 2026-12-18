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
    """生成审阅帧图的文件名, 拒绝非法帧号或视角

    frame 非负整数帧号
    view 视角名称
    返回 形如 front_000010.png 的文件名
    """
    if type(frame) is not int or frame < 0 or view not in VIEWS:
        raise ValueError("Invalid frame or view")
    return f"{view}_{frame:06d}.png"


@dataclass(frozen=True)
class Input:
    """一个公开生产参数到工具字段的映射定义"""

    key: str
    product: str
    parameter: str
    schema: dict
    default: object


def choice(*values):
    """构造字符串枚举结构

    values 允许的取值
    返回 JSON 结构字典
    """
    return {"type": "string", "enum": list(values)}


def integer(low, high, description):
    """构造有范围的整数结构

    low 最小值
    high 最大值
    description 面向调用者的说明
    返回 JSON 结构字典
    """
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


def number(low=0, high=10000):
    """构造有范围的浮点数结构

    low 最小值, 默认 0
    high 最大值, 默认 10000
    返回 JSON 结构字典
    """
    return {"type": "number", "minimum": low, "maximum": high}


# 仅有显式覆盖时才写入, 保留材质预设和求解器自己的默认值
OVERRIDES = {
    "physics": {
        "density": number(1, 30000),
        "friction": number(0, 1),
        "restitution": number(0, 1),
        "linear_damping": number(0, 1),
        "angular_damping": number(0, 1),
        "resistance": number(0.01, 100),
        "anchor_height": number(),
        "collision_shape": choice("CONVEX_HULL", "MESH", "COMPOUND"),
        "margin_mode": choice("AUTO", "FIXED"),
        "margin": number(0, 1),
    },
    "simulation": {
        "quality": choice("PREVIEW", "FINAL"),
        "substeps": integer(1, 200, "每帧子步下限"),
        "solver_iterations": integer(1, 100, "求解迭代次数"),
        "time_scale": number(0.01, 10),
        "frame_start": integer(0, 9999, "首帧"),
    },
}
EXTRA = {k: v for group in OVERRIDES.values() for k, v in group.items()}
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
    for stage, options in OVERRIDES.items():
        if stage in result:
            result[stage].update({k: args[k] for k in options if k in args})
    return result


# 每种角色在界面上显示的字段, 按用途分组, 组与组之间留空; 与角色无关的字段不显示
# 分组依次是: 时间, 强度与衰减, 方向, 自转与随机; 弹道与区域各有自己的分组
ROLE_FIELDS = {
    "EXPLOSION": (
        ("frame", "wave_speed"),
        ("speed", "falloff", "core_ratio", "mass_response"),
        ("spread", "lift"),
        ("max_spin", "seed"),
    ),
    "PUSH": (
        ("frame", "wave_speed"),
        ("speed", "falloff", "core_ratio", "mass_response"),
        ("spread", "front_only"),
        ("max_spin", "seed"),
    ),
    "VORTEX": (
        ("frame", "wave_speed"),
        ("speed", "falloff", "core_ratio", "mass_response"),
        ("inward", "rise", "spread"),
        ("max_spin", "seed"),
    ),
    "CURVE_FLOW": (
        ("frame", "wave_speed"),
        ("speed", "falloff", "core_ratio", "mass_response"),
        ("tube_radius", "attraction", "spread"),
        ("max_spin", "seed"),
    ),
    "PROJECTILE": (
        ("frame", "bullet_speed", "penetration"),
        ("entry_radius", "entry_speed"),
        ("channel_radius", "channel_speed"),
        ("exit_radius", "exit_speed", "exit_spread"),
        ("spread", "falloff", "core_ratio", "mass_response"),
        ("max_spin", "seed"),
    ),
    "COLLIDER": (
        ("impact_scale", "contact_margin", "physical_collision", "collision_end_frame"),
        ("spread_radius", "wave_speed", "speed"),
        ("falloff", "core_ratio", "mass_response"),
        ("spread", "max_spin", "seed"),
    ),
    "ZONE": (("zone_action",),),
}


def force_fields(role):
    """MCP 服务、场景检查和编辑共用同一份公开字段"""
    return ["enabled", *(key for group in ROLE_FIELDS[role] for key in group)]
