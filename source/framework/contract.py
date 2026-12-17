"""工具契约 - ToolSpec 描述一个子工具, StageSpec 描述一个管线阶段

只有 tool_id 是身份, 场景字段与翻译上下文都由它派生
管线调度层经由 StageSpec 统一驱动各阶段的执行, 清理, 配方同步与状态判定, 工具之间不互相导入
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..common.schema import Schema
from ..domain.evidence import Probe, Rule
from .constants import CONTEXT


def tool_context(tool_id):
    """工具的翻译上下文: 各工具互不干扰, 同一英文可以有不同译法

    tool_id 工具标识
    返回 形如 QuickDestruction.<tool_id> 的上下文字符串
    """
    return f"{CONTEXT}.{tool_id}"


def scene_settings(context, tool_id):
    """取工具在当前场景的参数组

    context Blender 上下文
    tool_id 工具标识, 同时是场景参数根上的字段名
    返回 该工具的参数组
    """
    return getattr(context.scene.qd_settings, tool_id)


@dataclass(frozen=True)
class Attachment:
    """挂在某类数据块上的参数组, 例如每个驱动物体自己的参数; 注册层按规格生成属性组并挂上指针"""

    # 挂载目标, 是 Blender 的数据块类型, 例如 bpy.types.Object
    owner: type
    # 挂在目标上的属性名, 必须以 qd_ 开头
    attribute: str
    # 参数规格; 规格的翻译上下文决定界面文字的译文来源
    schema: Schema


@dataclass(frozen=True)
class StageSpec:
    """一个破坏管线阶段的声明 - 由工具提供, 注册层登记到 framework.pipeline"""

    # 阶段唯一标识: "fracture" | "physics" | "simulation" | "rig" | "export"
    stage_id: str
    # 声明直接依赖, 界面排列不决定计算顺序
    needs: tuple[str, ...]
    # 阶段显示名称 (英文原键, 按框架上下文翻译)
    label: str
    # 所属工具标识, 用来读写场景参数组与翻译上下文
    tool_id: str
    # 参数规格, 兼作配方读写与差异比对依据
    schema: Schema
    # 执行本阶段的生成器函数 (context, roots, config) -> Generator[Progress, None, Any]
    run_steps: Callable
    # 清理本阶段产物的函数 (context, roots) -> int
    clear: Callable
    # 状态判定函数 (root, scene) -> Status
    status: Callable
    # 一键更新管线时是否自动包含本阶段 (导出会写磁盘, 默认不自动包含)
    auto_update: bool = True
    # 为真时多资产必须合并到同一批次协同运行 (如刚体模拟), 否则按各自配方分组运行
    shared_run: bool = False
    # 领域预设先展开, 再统一做类型和范围校验
    expand: Callable = dict
    # 插件自己声明观测与判据, 装配层按依赖合并, 不让 Agent 客户端猜测检查项
    probes: tuple[Probe, ...] = ()
    rules: tuple[Rule, ...] = ()

    def normalize(self, config):
        """生成与面板无关、可以冻结到计划的完整配方"""
        return self.schema.read(self.schema.resolve(self.expand(config)))


@dataclass(frozen=True)
class ToolSpec:
    """一个子工具的声明 - 注册层据此生成参数组, 登记预设, 翻译与管线阶段, 并注册交互类"""

    # 唯一身份: 小写下划线命名, 同时是场景参数组的字段名与预设子目录名
    tool_id: str
    # 工具自带的语言文件目录
    locales: Path
    # 要注册的算子, 面板与菜单类; 元组顺序即注册顺序, 也是侧栏里面板的上下顺序
    classes: tuple = ()
    # 参数规格; 为 None 表示没有场景参数组, 也没有预设
    schema: Schema | None = None
    # 为真时参数组附带预设名字段, 并获得通用预设界面
    presets: bool = False
    # 挂在其他数据块类型上的参数组, 例如驱动物体的参数
    attachments: tuple = ()
    # 注册时执行, 注销时撤销的钩子: (启动函数, 停止函数) 的元组
    hooks: tuple = ()
    # 管线阶段声明; 非线性阶段工具 (例如 Drivers, Pipeline) 为 None
    stage: StageSpec | None = None

    @property
    def context(self):
        """本工具的翻译上下文

        返回 由 tool_id 派生的上下文字符串
        """
        return tool_context(self.tool_id)


def validate_stage_observations(specs):
    """注册阶段前检查每个阶段都声明了观测器与判据

    specs StageSpec 序列
    """
    for spec in specs:
        if not spec.probes or not spec.rules:
            raise ValueError(f"Missing observations for {spec.stage_id}")
