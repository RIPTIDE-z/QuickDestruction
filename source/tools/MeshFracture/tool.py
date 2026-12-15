"""工具声明 - 网格破碎的 ToolSpec 与 Stage 1 (fracture) 声明"""

from pathlib import Path

from ...common.status import fracture_status
from ...framework.contract import StageSpec, ToolSpec
from ...framework.pipeline import STAGE_FRACTURE
from .api import clear_fracture, fracture_steps
from .constants import TOOL_ID
from .interaction import (
    SUBPANELS,
    QD_MESH_FRACTURE_OT_generate,
    QD_MESH_FRACTURE_OT_make_unique,
    QD_MESH_FRACTURE_OT_merge_shards,
    QD_MESH_FRACTURE_OT_parts,
    QD_MESH_FRACTURE_OT_renumber_shards,
    QD_MESH_FRACTURE_OT_revert,
    QD_MESH_FRACTURE_OT_split_bisect,
    QD_MESH_FRACTURE_OT_split_pencil,
    QD_MESH_FRACTURE_OT_uv_islands,
    QD_MESH_FRACTURE_PT_edit,
    QD_MESH_FRACTURE_PT_main,
)
from .settings import SCHEMA

STAGE = StageSpec(
    stage_id=STAGE_FRACTURE,
    order=1,
    label="Fracture",
    tool_id=TOOL_ID,
    schema=SCHEMA,
    run_steps=fracture_steps,
    clear=clear_fracture,
    status=lambda root, _scene: fracture_status(root),
)

TOOL = ToolSpec(
    tool_id=TOOL_ID,
    locales=Path(__file__).with_name("locales"),
    classes=(
        QD_MESH_FRACTURE_OT_generate,
        QD_MESH_FRACTURE_OT_parts,
        QD_MESH_FRACTURE_OT_uv_islands,
        QD_MESH_FRACTURE_OT_revert,
        QD_MESH_FRACTURE_OT_make_unique,
        QD_MESH_FRACTURE_OT_split_bisect,
        QD_MESH_FRACTURE_OT_split_pencil,
        QD_MESH_FRACTURE_OT_merge_shards,
        QD_MESH_FRACTURE_OT_renumber_shards,
        QD_MESH_FRACTURE_PT_main,
        QD_MESH_FRACTURE_PT_edit,
        *SUBPANELS,
    ),
    schema=SCHEMA,
    presets=True,
    stage=STAGE,
)
