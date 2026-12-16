"""工具声明 - 物理设置的 ToolSpec 与 Stage 2 (physics) 声明"""

from pathlib import Path

from ...blender.observations import BODIES
from ...common.status import physics_status
from ...domain.evidence import Rule
from ...framework.contract import StageSpec, ToolSpec
from ...framework.pipeline import STAGE_PHYSICS
from .api import physics_steps
from .constants import TOOL_ID
from .core import apply as _apply
from .interaction import (
    PANELS,
    QD_PHYSICS_OT_apply,
    QD_PHYSICS_OT_clear_pinned,
    QD_PHYSICS_OT_pin,
    QD_PHYSICS_OT_remove,
    QD_PHYSICS_OT_reset_rest,
    QD_PHYSICS_OT_select_pinned,
    QD_PHYSICS_OT_unpin,
)
from .settings import SCHEMA, complete_config

STAGE = StageSpec(
    probes=(BODIES,),
    rules=(Rule("invalid_bodies", "eq", 0, "INVALID_BODY"),),
    stage_id=STAGE_PHYSICS,
    needs=("fracture",),
    label="Physics",
    tool_id=TOOL_ID,
    schema=SCHEMA,
    expand=complete_config,
    run_steps=physics_steps,
    clear=_apply.remove,
    status=lambda root, _scene: physics_status(root),
)

TOOL = ToolSpec(
    tool_id=TOOL_ID,
    locales=Path(__file__).with_name("locales"),
    classes=(
        QD_PHYSICS_OT_apply,
        QD_PHYSICS_OT_remove,
        QD_PHYSICS_OT_reset_rest,
        QD_PHYSICS_OT_pin,
        QD_PHYSICS_OT_unpin,
        QD_PHYSICS_OT_select_pinned,
        QD_PHYSICS_OT_clear_pinned,
        *PANELS,
    ),
    schema=SCHEMA,
    presets=True,
    stage=STAGE,
)
