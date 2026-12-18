# 使用本地 Agent 工具

QuickDestruction 自带本地 Agent 宿主。安装插件后，在 3D 视图侧栏的“破坏管线”面板底部点击“复制 MCP 配置”或“复制启动命令”，即可通过 stdio 把配置粘贴到 MCP 客户端或 PowerShell；也可以点击“复制 HTTP MCP 配置”旁配“复制 HTTP 启动命令”使用本地常驻 HTTP 服务。不需要另外部署后端。

## 一键接入 MCP

1. 安装并重启 Blender，加载要处理的场景。
2. 打开 3D 视图侧栏的 QuickDestruction 标签页，在“破坏管线”面板底部点击“复制 MCP 配置”。
3. 把剪贴板里的 JSON 粘贴到支持 MCP stdio 的客户端。配置中的命令会指向当前 Blender 自带的 Python、插件内的 `agent/launch.py`、当前 Blender 可执行文件和默认作业目录。
4. 客户端启动 MCP 服务后，工具列表会包含 `qd_inspect`、`qd_plan_*`、`qd_run`、`qd_job` 等入口。

也可以点击“复制启动命令”，在 PowerShell 中运行后，把该进程作为 stdio 服务交给外部客户端，或自己用命令行测试：

```powershell
# 在 Blender 面板点击“复制启动命令”，然后在 PowerShell 中粘贴并回车
```

### 常驻 HTTP MCP 服务

需要多个 AI 客户端连接同一个本地服务时：

1. 点击“复制 HTTP 启动命令”，在 PowerShell 中运行。默认只监听 `127.0.0.1:8765`，MCP 端点为 `http://127.0.0.1:8765/mcp`；服务会把实际 URL 和 token 文件路径写入工作区 `.http-state.json`，token 在 `.http-token`。
2. 点击“复制 HTTP MCP 配置”，把生成的 JSON（其中 `url` 指向 `/mcp`，并带有本地 `Authorization: Bearer <token>` 头）粘贴到支持 Streamable HTTP 的 MCP 客户端。
3. 每个请求都会检查 token、Host 和 Origin；默认只允许本机访问。多个客户端共享同一个 `--workspace`，同一工作区提交时仍按 `BUSY` 限制为单计算作业。

## 使用前准备

- 需要 Python 3.13 和 Blender 5.2。使用插件自带的 Blender 即可，不需要单独安装 Python 环境。
- 准备一个只有一个场景、一个视图层的自包含 `.blend`。源网格应当有面、封闭且不自相交，并选择本地、独立、未隐藏的原始网格；先处理父级、修改器、形态键、外链和已有刚体。
- 已有驱动会影响计算结果。不要打开不受信任的文件；禁用自动脚本不能隔离文件系统。
- 作业和证据保存在当前用户的 Blender 配置目录下的 `QuickDestruction/agent-jobs`，默认不会自动清理。

## 基本流程

1. 用“复制启动命令”或 MCP 配置启动宿主。
2. 先通过 `qd_inspect` 检查场景，选择 `sources` 中的源物体。
3. 用 `qd_plan_fracture` 只做切割，或用 `qd_plan_build` 构建物理、模拟和绑定。计划有效期为 15 分钟。
4. 用新的 `request_key` 调用 `qd_run` 提交计划；同一个键可用于查询和重试。
5. 用 `qd_job` 查看状态，直到作业不再是 `accepted`、`running`、`verifying` 或 `cancel_requested`。检查 `execution`、`verification`、`publication` 和 `checks`。
6. 通过 `qd_verify` 复核已有成果，通过 `qd_compare` 比较两份同条件成果；需要动画审阅时使用 `qd_plan_animation` 和 `qd_frame` 或 `qd_view`。
7. 需要导出时使用 `qd_plan_export`，生成独立的 FBX 作业。

一个工作区同时只接受一个计算作业。计划过期或输入文件改变时，重新检查和规划。取消用 `qd_cancel`，以 `qd_job` 的最终状态为准。

## 工具一览

| 工具 | 用途 |
|---|---|
| `qd_inspect` | 检查场景来源、驱动和已有资产 |
| `qd_plan_fracture` | 规划单源切割 |
| `qd_plan_build` | 构建切割、物理、模拟或绑定 |
| `qd_plan_update` | 在已发布版本上派生更新 |
| `qd_plan_edit` | 对碎块进行拆分、合并、固定或取消固定 |
| `qd_plan_animation` | 规划逐帧、多视角的动画审阅 |
| `qd_frame` | 读取已审阅作业中的单帧图片和实测数据 |
| `qd_view` | 对已发布模型生成单帧预览 |
| `qd_plan_export` | 规划 FBX 导出 |
| `qd_run` | 提交计划 |
| `qd_job` | 查询作业状态和证据 |
| `qd_cancel` | 请求取消尚未发布的作业 |
| `qd_verify` | 独立复核已发布模型 |
| `qd_compare` | 比较两份成果 |
| `qd_plan_experiment` / `qd_plan_select` | 受控多候选试验与选择 |

工具参数、证据字段、碰撞判读、逐帧审阅和故障处理等完整参考见[Agent 宿主与 MCP 参考](../开发文档/03-Agent宿主.md)。

## 注意

- 模型不会拿到任意登记路径、执行任意脚本或覆盖原文件的工具；首次登记输入由操作员在本地执行。
- 后台读取磁盘版本，看不到未保存的 Blender 编辑。
- 产物发布前会经过独立重开验证；`job_state = succeeded` 不等于 `verification = passed`，需要分别查看。
- 旧握手 MCP 客户端请使用“复制启动命令”走 CLI，或查看开发文档中的兼容说明。
