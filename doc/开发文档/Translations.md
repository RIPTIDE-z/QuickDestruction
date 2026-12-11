# 翻译维护

框架与每个工具各自维护语言文件，每种语言对应一个 JSON 文件：

| 模块 | 路径 | 翻译上下文 |
| --- | --- | --- |
| 框架与 `common` | `source/framework/locales/<locale>.json` | `QuickDestruction` |
| 各工具 | `source/tools/<Tool>/locales/<locale>.json` | `QuickDestruction.<tool_id>` |

- `common` 中的报错消息与状态原因使用框架上下文，写在框架的语言文件里。
- 挂载到其他数据块上的参数规格（如 `common/drivers.py` 的 `DRIVER_SCHEMA`）使用所属工具的上下文，译文写在该工具的语言文件里，并在该工具的 `settings.OBJECT_SCHEMAS` 中列出规格供自动检查读取。

## 文件格式

```json
{
  "locale": "zh_HANS",
  "interface": {"First Cut Seeds": "首次切割种子数"},
  "tooltips": {"Most seeds the first cut uses, ...": "首次切割最多使用的种子数……"}
}
```

- 键为代码里的英文原文，UTF-8 编码，文件名与 `locale` 字段一致。
- `interface` 收录标题、参数名、枚举项名、按钮与界面文案、报告和异常消息，注册在模块独立上下文下，不同工具对同一英文可以有不同译法。
- `tooltips` 收录参数说明、枚举项说明与 `bl_description`。Blender 在默认上下文 `*` 中查找悬停提示，因此该组注册到 `*`，所有模块的同键译文必须一致。
- 侧栏标签 `QuickDestruction` 写在框架文件的 `interface` 中，由装配层额外注册到 `*`。
- 译文里的格式化占位符（如 `{name}`、`{seconds:.2f}`）的名称、数量与格式必须与英文原文完全一致。

## 运行期行为与自动检查

运行期加载器采取宽容策略：跳过格式损坏的文件或占位符不匹配的条目并在控制台告警，缺失的译文自动回退到英文。

开发期由 `tests/unit/test_locales.py` 做严格校验（随 `pytest` 运行）：

- **结构检查**：禁止重复键，顶层仅允许 `locale`、`interface`、`tooltips` 三项，`locale` 与文件名一致，译文非空，占位符匹配，且跨模块 `tooltips` 无冲突。
- **覆盖与陈旧检查**：通过导入 `settings.SCHEMA`、`settings.OBJECT_SCHEMAS` 及 AST 扫描源码提取所有待翻译文字（含 `bl_label`、`bl_description`、字面量 `text=`、`tr`/`tr_report` 字面量消息、`DomainError` 子类消息、模块级 `*_MESSAGE` 常量、`ParamGroup` 标题及 `*Property` 的 `name`/`description`）。缺少译文或存在代码不再使用的陈旧键都会报错。
- **写法约束**：
  - 布局调用中的字面量 `text=` 必须显式传 `text_ctxt`，或设 `translate=False`；
  - `tr` 与 `tr_report` 第一个参数必须传模块常量 `CONTEXT`；
  - 带 `bl_label` 的类必须同时声明 `bl_description`，防止 Blender 将中文文档字符串当作悬停提示。

## 日常维护

- **新增语言**：为框架与每个工具各复制一份 JSON，更新文件名、`locale` 与译文。
- **新增界面文字**：界面文字调用 `tr(CONTEXT, message, **values)`，报告文字调用 `tr_report(CONTEXT, message, **values)`（遵守 Blender 独立的“翻译报告”开关）；改完后运行 `pytest` 按缺失列表补齐译文即可。
