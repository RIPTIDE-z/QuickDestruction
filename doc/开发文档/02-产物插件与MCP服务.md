# 产物插件与 MCP 服务

## 扩展边界

```mermaid
flowchart TD
    A[MCP 客户端] --> H[source.mcp_server 服务]
    G[Blender 登记文件] --> H
    H --> J[Store 受理和去重]
    J --> W[独立监督进程]
    W --> C[计算进程]
    W --> V[重开验证进程]
    C --> P[产物图及执行端口]
    G[侧栏与算子] --> P
    G --> R[Reviewer]
    V --> R
    P --> T[领域插件]
    T --> O[Blender 数据]
    R --> O
    V --> F[验收证据]
    F --> W
    W --> D[交付清单]
```

- `source/domain` 不依赖 bpy。`graph.ProductGraph` 表达直接依赖和同组求解，`intent` 负责生产参数的可选范围和映射，`evidence` 负责测量值、覆盖和规则。不要从领域层读取场景、文件或客户端连接。
- `source/application/review.py` 接收插件提供的采集器和配置。采集器只产出实测与明细，合格条件来自单独的规则。相同读数可以有不同验收策略。
- `source/blender` 读取场景、求值、执行、重开及文件回读。`source/tools` 保留领域特定计算、人机交互与各工具自己的验收观测器；`framework` 负责组合声明、界面基础设施，以及把场景配方绑定到纯规划器。验收观测器位于各工具的 `observations.py`，由 `application.review` 统一装配；`tools` 不导入 `blender`。
- `source/mcp_server` 依赖标准库和随包提供的纯定义，不加载 bpy；它只作为扩展内置服务分发。MCP 工具不开放文件登记、任意 RNA 修改、任意 Python 或输出路径参数。操作员在 Blender 面板登记当前已保存文件，文件引用只来自私有作业区；只处理同一用户的可信场景。不要把进程隔离当成处理恶意 blend 的安全沙箱。

## 新增产物、观测或反馈

1. 新产物在所属工具的 `tool.py` 中构造 StageSpec，给出 `stage_id`、直接前置 `needs`、Schema、状态函数、生成器、清理函数和验收声明。是否需要共同求解通过 `shared_run` 声明。有外部副作用的产物应设置 `auto_update=False`。工具经 `registration.TOOLS` 显式装配，避免扫描用户目录并执行未知代码。
2. 生成器接收已经解析的目标和冻结配方，由最外层持锁。用 yield 报告进度，用 return 返回成果，在 finally 中释放临时数据；不能根据进度推断提交结果。普通插件不应主动调用需要持锁的其他插件入口。
3. 采集器接收 Scope，返回两个值：第一项是指标名到 Fact 的映射，第二项是可序列化的证据明细。指标名必须与 Probe 的声明完全一致；每项必需指标都要声明 Rule。摘要默认不发送顶点数组，局部问题按主体、帧或路径展开。不要用名称代替资产身份。
4. 给现有产物新增检查时，只需补充它的 probes 和 rules；图会把必需检查传播给所有依赖目标。注册阶段会拒绝重名、缺失依赖、环、自动产物依赖显式产物、空检查以及未提供的指标；有外部磁盘副作用的阶段必须声明 `auto_update=False`，由调用方显式触发。
5. 新任务由 `source/mcp_server` 的 Tool 描述输入，再交给 Service.install 注册受信处理器；描述要写清当前用途、参数、写范围，以及失败后如何继续。新工具会出现在 stdio 与 HTTP 的 tools/list 中。纯查看操作不得偷偷触发重算。

### 最小观测器

```python
from source.domain.evidence import Fact, Probe, Rule


def measure(scope):
    # 例子只核对集合是否为空，真实检查按业务选择分母
    objects = scope.root.all_objects
    return {"object_count": Fact(len(objects), 1, 1)}, []


probe = Probe("inventory", measure, ("object_count",))
rule = Rule("object_count", "gte", 1, "EMPTY_COLLECTION")
```

把 probe 与 rule 分别加入对应的产物声明。在新场景中构造为空和非空两组，并另行测试覆盖不足的情况。若要引入新的比较方式，先在 domain 中明确数据类型、单位、非有限数和零样本行为。

## 交付和故障处理

本地工作区使用 SQLite 索引记录意图键、计划和状态。短事务串行化受理、取消和发布决定，不在数据库事务内进行 Blender 计算。每个作业目录保存独立请求、私有日志、写前基线与证据。监督进程持有单作业独占锁。重连查询时，只有检查到监督进程已失去锁且过了启动宽限期，才允许核对未完成记录。存在发布目录时按清单摘要和内容核对，不能把丢失响应当作应重跑的依据。

普通写操作在空目录中准备完整的 staged 集合。模型先由另一个 Blender 进程重开，FBX 另走空场景导入验证。通过后写清单和发布意图，在同一卷上移动整个目录。取消和目录交付由同一个事务协调。发现清单或文件变化时拒绝把产物作为派生输入。

状态、验证和发布分开看。`finished` 或进程退出 0 不能替代具体检查。MCP 服务保留监督日志以便开发者定位异常。客户端只接收结构化错误与受控结果，不能直接读取任意日志文件。

## 测试边界

`tests/unit/test_products.py` 用无 Blender 的分支图和自定义采集插件检查装配、传播、冲突与覆盖。`tests/unit/test_mcp.py` 覆盖协议、权限字段、并发幂等和取消。`tests/blender/verify_mcp.py` 由普通 Python 启动，创建双网格夹具后通过 `source/mcp_server/launch.py` 的 stdio 访问独立进程。该测试覆盖受控 MCP 客户端和内置服务，不能代替外部模型成功率评测。现有 Blender 界面测试继续单独运行。
