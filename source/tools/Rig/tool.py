"""工具声明 - 绑定构建的 ToolSpec 与 Stage 4 (rig) 声明"""

from pathlib import Path

from ...common.status import rig_status
from ...domain.evidence import Rule
from ...framework.contract import StageSpec, ToolSpec
from ...framework.pipeline import STAGE_RIG
from .api import build_rig_steps, clear_rig_unlocked
from .constants import TOOL_ID
from .interaction import (
    SUBPANELS,
    QD_RIG_OT_build,
    QD_RIG_OT_check,
    QD_RIG_OT_clear,
    QD_RIG_PT_main,
    register_cache_hooks,
    unregister_cache_hooks,
)
from .observations import SKIN
from .settings import SCHEMA

STAGE = StageSpec(
    probes=(SKIN,),
    rules=(Rule("skin_ok", "eq", True, "SKIN_MISMATCH"),),
    stage_id=STAGE_RIG,
    needs=("simulation",),
    label="Rig",
    tool_id=TOOL_ID,
    schema=SCHEMA,
    run_steps=build_rig_steps,
    clear=clear_rig_unlocked,
    status=rig_status,
)

TOOL = ToolSpec(
    tool_id=TOOL_ID,
    locales=Path(__file__).with_name("locales"),
    classes=(QD_RIG_OT_build, QD_RIG_OT_check, QD_RIG_OT_clear, QD_RIG_PT_main, *SUBPANELS),
    schema=SCHEMA,
    presets=True,
    hooks=((register_cache_hooks, unregister_cache_hooks),),
    stage=STAGE,
)
