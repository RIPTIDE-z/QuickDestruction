"""工具声明 - 模拟烘焙的 ToolSpec 与 Stage 3 (simulation) 声明"""

from pathlib import Path

from ...blender.observations import PLAYBACK
from ...common.status import simulation_status
from ...domain.evidence import Rule
from ...framework.contract import StageSpec, ToolSpec
from ...framework.pipeline import STAGE_SIMULATION
from .api import bake_steps
from .constants import TOOL_ID
from .core.reset import reset as _reset_unlocked
from .interaction import (
    SUBPANELS,
    QD_SIMULATION_OT_add_ground,
    QD_SIMULATION_OT_bake,
    QD_SIMULATION_OT_reset,
    QD_SIMULATION_PT_main,
    register_cache_hooks,
    unregister_cache_hooks,
)
from .settings import SCHEMA

STAGE = StageSpec(
    probes=(PLAYBACK,),
    rules=(Rule("motion_matches", "eq", True, "PLAYBACK_MISMATCH"),),
    stage_id=STAGE_SIMULATION,
    needs=("physics",),
    label="Simulation",
    tool_id=TOOL_ID,
    schema=SCHEMA,
    run_steps=bake_steps,
    clear=_reset_unlocked,
    status=simulation_status,
    # 模拟阶段要求多资产在同一刚体世界里协同碰撞, 不按配方拆批
    shared_run=True,
)

TOOL = ToolSpec(
    tool_id=TOOL_ID,
    locales=Path(__file__).with_name("locales"),
    classes=(
        QD_SIMULATION_OT_bake,
        QD_SIMULATION_OT_reset,
        QD_SIMULATION_OT_add_ground,
        QD_SIMULATION_PT_main,
        *SUBPANELS,
    ),
    schema=SCHEMA,
    presets=True,
    hooks=((register_cache_hooks, unregister_cache_hooks),),
    stage=STAGE,
)
