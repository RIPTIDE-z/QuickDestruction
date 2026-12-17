# 开发与验证

## 环境

- 开发环境以 Python 3.13 为基准，运行 `uv sync --python 3.13` 安装 `ruff`、`pytest` 和 Blender 类型桩。
- 插件源码在 `source/`，最低兼容版本为 Blender 5.2（`blender_manifest.toml` 中 `blender_version_min = "5.2.0"`），可以直接使用 Python 3.13 语法和标准库。
- `tmp/` 不纳入版本控制：临时测试脚本放在 `tmp/script`，测试输出放在 `tmp/output_tmp`。正式测试脚本的增删遵循 [agents.md](../../agents.md)。

## 代码检查

每次修改代码后，在仓库根目录依次运行：

```powershell
uv run ruff format .
uv run ruff check --fix .
uv run ruff check .
uv run ruff format .
```

第 3 步仍有需要手动修复的告警时，修复后重复检查直到全部通过。ruff 配置包含圈复杂度上限 10 与函数参数个数上限 8。

## 注释规范

代码注释统一用中文，只使用 ASCII 标点，句末不加句号，不写行尾注释（写在代码上一行）。注释说明作用、实现思路和原因，不复述语法。

| 位置 | 要求 |
| --- | --- |
| 模块 | 文档字符串说明职责与关键约束 |
| 类 | 文档字符串说明职责 |
| 常量、类属性、数据类与具名元组字段 | 上方一行注释，注明含义、单位或范围（同类常量可共用一行） |
| 函数与方法 | 首行说明用途与特殊行为，每个参数占一行写“名字 含义”，有返回值时末行写“返回 ...” |
| 函数内部 | 按逻辑段写注释，分支、循环和关键判断说明原因 |
| 异常与回退 | 说明捕获原因及回退策略 |

示例：

```python
def bone_name(number):
    """会动碎块的骨骼名: b_ 加从 1 开始的顺序号, 例如 b_001; 只含 ASCII

    number 从 0 开始的顺序号
    返回 骨骼名
    """
```

单行宽度不超过 100 列（中文按两列计），过长时手动换行。Blender 约定属性（如 `bl_idname`、`bl_label`）不逐项注释。

## 测试

完整测试会从普通 Python 启动 `tests/blender/verify_agent.py`。它通过标准输入输出连接本地宿主，由真实 Blender 进程负责创建场景、计算、渲染、导出和回读，不需要打开用户文件。单独运行时可用 `uv run python tests/blender/verify_agent.py $blender`。

在仓库根目录运行总入口脚本，依次执行单元测试和全部 Blender 集成、界面测试；任一项失败时退出码为 1：

```powershell
$blender = 'C:\Program Files\Blender Foundation\Blender 5.2\blender.exe'
uv run python scripts/run_tests.py $blender
```

本机 `uv run` 触发 trampoline 异常时，改用虚拟环境解释器直接执行：

```powershell
.\.venv\Scripts\python.exe scripts/run_tests.py $blender
.\.venv\Scripts\python.exe -m pytest -q
```

`run_tests.py` 支持 `--skip-unit`（跳过单元测试）和 `--skip-ui`（跳过会弹出窗口的界面测试）。也可以单独运行任意测试脚本：

```powershell
& $blender -b --factory-startup --python-exit-code 1 --python tests\blender\verify_dynamics.py
& $blender --enable-event-simulate --factory-startup --python-exit-code 1 --python tests\blender\verify_ui_draw.py
```

| 测试 | 运行方式 | 覆盖内容 |
| --- | --- | --- |
| `tests/unit` | pytest，脱离 Blender | 参数规格与默认值、预设信封、语言文件覆盖与规范、材料/引擎联动、细分预算分配、碎块标记（含原点偏移）、冲量模型与驱动契约、弹道计算、产品图与验收覆盖、宿主协议与权限、分层与 `_qd_` 键守卫 |
| `verify_fracture.py` | 后台 Blender | 体积守恒、可复现、断面收尾、命名与集合、回滚、输入边界、重设原点、保留父块、种子上限、孤岛拆分、面合并、材质数据层、布尔策略、隔离、分批切割与资产身份 |
| `verify_inputs.py` | 后台 Blender | 源网格体检（不封闭与自相交）与各类切割种子来源及回退 |
| `verify_operator.py` | 后台 Blender | 生成算子、预设读写删、插件注册回滚、挂载参数组与注销重试 |
| `verify_dynamics.py` | 后台 Blender | 预设地面、物理应用与撤回、材料联动、驱动与交接精度、冻结与锚定、旋涡/区域/曲线/弹道/质量响应、子步建议、起动受阻、途中再交接、多资产会话与环境刚体、取消与失败回滚、过期原因、复位与守卫、确定性与保存重开 |
| `verify_export.py` | 后台 Blender | 绑定守恒、全帧蒙皮一致、命名与集合、动静分类、骨骼拆分、断面盒投影 UV、校验回滚、过期状态、FBX 导出与重导入逐帧顶点比对 |
| `verify_uv_split.py` | 后台 Blender | 合成薄壳 UV 岛配对、同心环侧壁、衬里与双面过滤、三层选择、缺口告警、编辑模式失败恢复、耗时、侧壁条带 UV 展开与盒投影跳过 |
| `verify_pipeline.py` | 后台 Blender | 统一管线与事务闭环：非均匀缩放旋转无损原点还原、复合碰撞体子块补偿、1:1 原地重切与故障保护、多物体 `PARTS` 代理回收与全源物体恢复、多资产独立配方与存盘重开一键重建、运行锁与中途取消回滚、通用 `qd.load_recipe` 与算子接线 |
| `verify_agent.py` | 宿主 Python + 后台 Blender | 通过标准输入输出连接本地宿主与独立 Blender 进程，覆盖工具发现, 构建与派生, 证据翻页, 局部编辑, 图片, 对比, FBX 回读, 复核, 取消, 试验与选中 |
| `verify_ui_draw.py` | 真实窗口（不加 `-b`，需 `--enable-event-simulate`） | 全部面板/子面板/弹出面板真实绘制、按页切换工具逐页绘制、绘制期写 ID 拒绝、源网格问题弹窗、模态烘焙启停与锁释放、计划预览真实绘制、按 Esc / 载入文件 / 停用插件时的撤回与资源释放 |

- 单元测试只导入不依赖 Blender 的模块。虚拟环境虽然装了类型桩，但 `import bpy` 能成功并不代表可以在脱离 Blender 的情况下运行。
- 后台脚本共用 `tests/blender/harness.py`，通过判据为退出码 0 且输出 `ALL PASS`。
- `verify_ui_draw.py` 的绘制入口由 `registration.TOOLS` 自动推导，新增工具或面板会自动纳入覆盖。

## 测速

`scripts/bench_pipeline.py` 在后台 Blender 中按指定碎块规模跑完“切割 -> 应用物理 -> 爆炸驱动 -> 烘焙 60 帧”并打印各阶段耗时：

```powershell
& $blender -b --factory-startup --python-exit-code 1 --python scripts\bench_pipeline.py -- 100 300 1000
```

## 打包与安装

在仓库根目录运行：

```powershell
.\install.bat $blender /nopause
```

也可先设置 `$env:BLENDER = $blender` 再运行 `.\install.bat /nopause`。省略 `/nopause` 时脚本结束会等待按键。仅打包不安装时加 `-package`（生成 ZIP 到仓库根目录，输出 `PACKAGE SUCCEEDED`）。

如需避免覆盖本机已有配置，可将 `BLENDER_USER_CONFIG`、`BLENDER_USER_EXTENSIONS`、`BLENDER_USER_SCRIPTS` 与 `BLENDER_USER_DATAFILES` 指向 `tmp/output_tmp` 下的临时目录。

`install.bat` 顺序执行三步：
1. `extension build` 将 `source/` 打包到临时目录；
2. `extension install-file -r user_default -e` 安装并启用扩展；
3. 运行 `scripts/install_verify.py` 核对安装目录与包内文件逐字节一致、无残留包外文件（`__pycache__` 除外），且扩展已启用并成功注册。

由于 `extension install-file` 出错时退出码仍可能为 0，安装结果以 `INSTALL SUCCEEDED` 且退出码为 0 为准。重装不会清除存放在扩展用户目录下的预设文件。单独打包可直接运行 `& $blender -c extension build --source-dir=./source`。
