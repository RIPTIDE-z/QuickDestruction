"""资产管线总览的标识与翻译上下文"""

from ...framework.contract import tool_context

# 工具标识: 同时作为类名前缀与算子前缀
TOOL_ID = "pipeline"
# 翻译上下文
CONTEXT = tool_context(TOOL_ID)
