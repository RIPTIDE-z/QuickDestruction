"""工具声明 - 顶部资产管线总览面板"""

from pathlib import Path

from ...framework.contract import ToolSpec
from .constants import TOOL_ID
from .interaction import (
    QD_PIPELINE_MT_rollback,
    QD_PIPELINE_OT_copy_http_config,
    QD_PIPELINE_OT_copy_http_start_command,
    QD_PIPELINE_OT_copy_mcp_config,
    QD_PIPELINE_OT_copy_start_command,
    QD_PIPELINE_OT_inspect,
    QD_PIPELINE_OT_purge,
    QD_PIPELINE_OT_register_mcp_input,
    QD_PIPELINE_OT_rollback,
    QD_PIPELINE_OT_update,
    QD_PIPELINE_PT_main,
)

TOOL = ToolSpec(
    tool_id=TOOL_ID,
    locales=Path(__file__).with_name("locales"),
    classes=(
        QD_PIPELINE_OT_inspect,
        QD_PIPELINE_OT_copy_mcp_config,
        QD_PIPELINE_OT_copy_start_command,
        QD_PIPELINE_OT_register_mcp_input,
        QD_PIPELINE_OT_copy_http_config,
        QD_PIPELINE_OT_copy_http_start_command,
        QD_PIPELINE_OT_update,
        QD_PIPELINE_OT_rollback,
        QD_PIPELINE_OT_purge,
        QD_PIPELINE_MT_rollback,
        QD_PIPELINE_PT_main,
    ),
)
