"""工具声明 - 游戏导出的 ToolSpec 与 Stage 5 (export) 声明"""

from pathlib import Path

from ...common.status import export_status
from ...domain.evidence import Probe, Rule
from ...framework.contract import StageSpec, ToolSpec
from ...framework.pipeline import STAGE_EXPORT
from .api import clear_export_unlocked, export_steps, observe_export
from .constants import TOOL_ID
from .interaction import SUBPANELS, QD_GAME_EXPORT_OT_export, QD_GAME_EXPORT_PT_main
from .settings import SCHEMA, complete_config

STAGE = StageSpec(
    probes=(Probe("files", observe_export, ("export_complete",)),),
    rules=(Rule("export_complete", "eq", True, "INCOMPLETE_EXPORT"),),
    stage_id=STAGE_EXPORT,
    needs=("rig",),
    label="Export",
    tool_id=TOOL_ID,
    schema=SCHEMA,
    expand=complete_config,
    run_steps=export_steps,
    clear=clear_export_unlocked,
    status=lambda root, _scene: export_status(root),
    # 导出会写磁盘文件, 一键更新管线时默认不自动覆盖磁盘, 由用户显式导出
    auto_update=False,
)

TOOL = ToolSpec(
    tool_id=TOOL_ID,
    locales=Path(__file__).with_name("locales"),
    classes=(QD_GAME_EXPORT_OT_export, QD_GAME_EXPORT_PT_main, *SUBPANELS),
    schema=SCHEMA,
    presets=True,
    stage=STAGE,
)
