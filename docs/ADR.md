# DiffGuard Architecture Decision Records (ADR)

本文档记录 `DiffGuard` 在设计与实现过程中做出的关键架构决策、备选方案对比（Trade-offs）以及长期工程后果，供代码演进与技术复盘使用。

---

## ADR-001: 动静融合精准测试选择（`coverage.py` 动态行级映射 + `tree-sitter` 静态调用图 + 安全兜底）

- **状态**: Accepted（已实现于 `src/diffguard/impact/`）
- **背景**:
  单纯运行全量测试在大型仓库中耗时过长；但若仅依赖静态语法树构建调用图（Call Graph），在 Python 这种强动态语言中会因 `self.service.pay()` 实例属性派发、同名方法消歧、装饰器注册路由、`getattr` 反射与依赖注入产生严重的漏报（False Negatives）。
- **决策**:
  采用三层融合架构（`ImpactSelector`）：
  1. **动态主干（`coverage_map.py`）**：利用 `coverage.py` 官方公开 API `CoverageData.contexts_by_lineno()`（基于 `--cov-context=test`）构建 `(file_path, line_no) -> set[test_node_id]` 反向索引，保住历史代码路径的召回率。
  2. **静态超集补充（`python_parser.py` + `call_graph.py`）**：基于 `tree-sitter-python`（具备局部语法容错与多语言扩展接缝 `AbstractCodeParser`）与 `NetworkX.DiGraph` 维护增量文件哈希缓存的调用图，通过有界反向 BFS（默认 `max_depth=4`）捕获**新增函数或此前未覆盖路径**的调用方。
  3. **三条不可妥协的安全回退规则（Fallback）**：
     - 修改命中高危配置/共享夹具（`conftest.py`、`pyproject.toml`、`settings.py`、顶层 `__init__.py`）；
     - 修改落在模块顶层全局语句区；
     - 动态覆盖率索引缺失或落后当前 `HEAD` 超过 `max_index_commit_lag`（默认 50 个提交）。
- **取舍与后果**:
  - **优点**: 既避免了纯静态分析在 Python 动态特性上的漏报，又避免了耦合 `coverage.py` 私有 SQLite 表结构（升级版本不崩溃）；通过 `@targets.txt` 参数文件绕开了 Windows 命令行 32KB 长度上限。
  - **缺点**: 需要定期在主干执行一次 `diffguard index` 刷新基线覆盖矩阵；高频底层工具函数修改可能触发保守超集扩张。

---

## ADR-002: 自研 Diff 级增量 `ast.NodeTransformer` 变异引擎 vs 直接集成 `mutmut`

- **状态**: Accepted（已实现于 `src/diffguard/mutation/`）
- **背景**:
  全量变异测试工具（如 `mutmut`）默认面向全仓库逐行生成并执行变异体，在中等以上项目中往往需要数十分钟甚至数小时，无法嵌入 PR 门禁。同时 `mutmut` 跨平台（尤其 Windows + 自定义 Docker 沙箱）集成与按 Diff 行粒度控制不够灵活。
- **决策**:
  基于 Python 标准库 `ast.NodeTransformer` + `ast.unparse()` 自研 Diff 级单点变异引擎：
  - **严格限定变更行**：只针对 PR `added_lines` 范围内的 AST 节点做 `copy.deepcopy` 单点克隆变异；
  - **10 类算子分层实现**：7 类 V1 核心算子（`BoundaryCompareSwap`、`EqualitySwap`、`BoolOpInvert`、`UnaryNotDrop`、`ArithmeticSwap`、`BranchConstantFlip`、`ReturnNoneMutator`）+ 3 类 V1.5 扩展算子（`NumberOffset` 含 `bool` 子类排除保护、`ExceptionSwallow`、`MemberBreakSkip`）；
  - **等价变异降噪**：在生成阶段自动过滤 Docstring、`logger.*`/`logging.*`/`print(...)`、类型注解、`__repr__`/`__str__` 与 `TYPE_CHECKING` 块；
  - **极速执行**：联动 RTS 精准测试子集 + `pytest -x`（Fail-Fast）+ `ThreadPoolExecutor` 并发沙箱执行。
- **取舍与后果**:
  - **优点**: 增量变异体数量与 PR Diff 规模成正比（通常 5~30 个而非数千个），单 PR 变异门禁可在秒级至分钟级完成，且与 Docker/Local 沙箱天然解耦。
  - **缺点**: 算子聚焦最易出现缺陷的表达式与分支语义，不替代夜跑级全仓深度变异分析。

---

## ADR-003: 手写受控有限状态机（FSM）vs 引入 LangChain / AutoGen 等重型 Agent 框架

- **状态**: Accepted（已实现于 `src/diffguard/agent/state_machine.py`）
- **背景**:
  通用 Agent 框架往往以黑盒 ReAct 循环自主调用工具，难以对状态流转边界、重试次数、模型升级点以及“禁止修改断言”施加硬约束，且引入大量冗余依赖与调试复杂度。
- **决策**:
  手写显式枚举有限状态机 `ControlledHealingAgent`（状态：`GENERATE_DRAFT -> SANDBOX_RUN -> CLASSIFY_FAILURE -> REPAIR -> MUTATION_GUIDED_GEN -> SUSPECTED_BUG_FOUND / ACCEPTED / FAILED_TERMINATE`），并记录结构化可观测轨迹 `AgentStepTrace`。
- **取舍与后果**:
  - **优点**: 流程 100% 确定性可控（最大修复 3 轮、变异补强 2 轮、硬美元熔断），任何异常路径可单测复现。
  - **缺点**: 若未来需要开放式多工具探索（如自主跨仓搜索文档），需在状态机内显式新增状态节点。

---

## ADR-004: 务实型 Test Oracle 隔离保护（严禁 AI 自动修改断言凑绿灯）

- **状态**: Accepted（已实现于 `src/diffguard/agent/classifier.py`）
- **背景**:
  AI 辅助生成测试最致命的反模式是“盲目自愈作弊”——测试执行报 `AssertionError` 时，如果把报错堆栈交回给 LLM 让其修到全绿，模型往往会修改 `assert` 期望值去迎合错误源码，从而掩盖真实 Bug。另一方面，在缺少完备形式化规格（PRD）时，AI 算错预期导致的 `AssertionError` 误报同样普遍。
- **决策**:
  在 `FailureClassifier` 中将失败严格分为两类：
  - **可自愈测试侧错误（`repairable=True`）**：`SYNTAX_OR_IMPORT`、`FIXTURE_OR_ENV`、`MOCK_ERROR`、测试侧 `AttributeError` 与调用签名 `TypeError`。
  - **不可自动篡改的 Oracle 冲突（`repairable=False`）**：`ASSERTION_MISMATCH` 与源码内部 `RUNTIME_CRASH`。一旦命中，**立即锁死并终止修复循环**，仅可选调用 Tier-2 模型给出只读语义置信度评估（`OracleReviewPayload`），原样在 PR 报告中挂起并标记 `suspected_source_bug=True` 交由研发人工裁决。
- **取舍与后果**:
  - **优点**: 彻底杜绝“AI 篡改断言掩盖缺陷”的信任危机；将 AI 定位为“高置信线索提供者”而非“全自动仲裁者”。
  - **缺点**: 当 AI 自己理解错业务语义产生 `AssertionError` 时，不会自动重生成新测试，需要研发人工确认或微调上下文。

---

## ADR-005: 预热强化 Docker 沙箱 + 隔离本地子进程降级策略

- **状态**: Accepted（已实现于 `src/diffguard/sandbox/runner.py`）
- **背景**:
  AI 生成代码与被注入变异体的源码均属于不可信执行体，直接在宿主机执行可能产生文件系统破坏、环境变量外泄或死循环拖垮 CI Runner。但同时开发者本地（如未安装 Docker Desktop 的 Windows 开发机）也需要流畅运行测试与开发调试。
- **决策**:
  定义统一抽象基类 `BaseSandboxRunner`：
  - **生产/CI 默认（`DockerSandboxRunner`）**：`network_disabled=True`、宿主机仓库 `:ro` 只读挂载、非 `root` 用户（`1000:1000`）、内存 `512m` / CPU 1 核 / `pids_limit=128` 限制、预热休眠容器 + `docker exec` 并发复用 + 超时 `container.kill()` 强杀。
  - **无 Docker 降级（`LocalSandboxRunner`）**：将仓库复制到独立 `TemporaryDirectory`（不触碰宿主机工作区），将隔离目录的 `src/` 置于 `PYTHONPATH` 首位（防止 editable-install 宿主机包遮蔽变异源码），并排除包内子目录（如 `src/click`）防止模块名（如 `types.py`）遮蔽 Python 标准库。
- **取舍与后果**:
  - **优点**: 兼顾生产容器级安全隔离与本地零门槛可测试性；`LocalSandboxRunner` 在 `pallets/click` 实测中验证了可安全隔离执行并发变异体。
  - **缺点**: `LocalSandboxRunner` 仅提供文件系统复制与超时隔离，不具备内核级禁网与 cgroup 内存隔离，生产环境应始终启用 Docker 模式。

---

## ADR-006: 模型分级路由、硬美元成本熔断与 Prompt 哈希缓存

- **状态**: Accepted（已实现于 `src/diffguard/agent/router.py` & `llm_client.py`）
- **背景**:
  全流程无差别调用顶级推理模型会导致单 PR 成本过高、吞吐下降，而大 PR 反复修复还可能触发 Token 账单失控。
- **决策**:
  - **Tier-1 轻量模型**：负责测试初稿生成与首轮简单语法/导包修复；
  - **Tier-2 强推理模型**：仅在首轮修复失败升级、Test Oracle 语义复核以及针对幸存变异体的边界断言构造时触发；
  - **硬预算熔断（`BudgetExceededError`）**与 **SHA256 Prompt 磁盘缓存**，超限立即优雅降级输出已通过门禁的部分成果。
- **取舍与后果**:
  - **优点**: 在保证边界攻坚质量的同时大幅压低平均每 PR 的 LLM 开销，并确保消融实验与重复测试可快速命中缓存。

---

## ADR-007: V1.1 工业级强化（工作区复用池、依赖镜像分层、差分 Oracle 分级与作用域感知分析）

- **状态**: Accepted（已实现于 `sandbox/runner.py`、`sandbox/env_builder.py`、`agent/state_machine.py`、`pipeline/gate.py`、`impact/call_graph.py`、`context/slicer.py`）
- **背景**:
  在完成 `pallets/click` 实测与消融实验后，真实大型企业仓库与复杂业务代码暴露出四类核心工程瓶颈：
  1. 每次沙箱执行都整库硬拷贝（`_copy_repo_tree`），大仓库多变异并发会引发磁盘 I/O 爆炸；
  2. 基础裸镜像缺少被测仓库的第三方依赖，无法在完全断网容器中运行真实业务测试；
  3. 仅依赖 `AssertionError` 一刀切拦截 `FAIL`，会在 AI 误解内部私有函数契约（如 `click` `0fde8db3`）时产生误报阻塞并拉高 Tier-2 审查成本；
  4. 静态调用图 `.get()` 同名爆炸、AST 切片缺少所属类 `__init__`/入参数据模型与 Fixture 实体、以及 `utils.py` 生成路径同名覆盖。
- **决策**:
  1. **线程安全工作区复用池（`_WorkspacePool`）**：按 `mutation_workers` 惰性初始化有限工作目录槽位，单次执行只通过 `_OverlayUndoLog` 记录并字节级还原被修改/新增文件（超时强杀标记为 `poisoned` 时整槽重建），彻底消除重复整库拷贝。
  2. **依赖指纹分层镜像缓存（`env_builder.py`）**：解析 `pyproject.toml` / `requirements*.txt` / 锁文件生成 SHA256 指纹，缓存命中直接复用 `diffguard-env:<hash12>`；构建阶段联网安装依赖，运行期依然保持 `network_disabled=True`。
  3. **差分 Test Oracle 鉴谎与分级门禁**：遇到 `AssertionError` 时依然严禁 AI 改断言，先在沙箱针对 `base_ref` 进行差分重放（Base 通过而 Head 失败 → 100% 实锤回归直接 `FAIL` 且免调 Tier-2；Base 同样失败 → 结合 `max_oracle_reviews_per_pr` 与置信度阈值，低置信直接 `ORACLE_DISMISSED` 安全丢弃，中等置信降级 `WARN` 提示人工核查）。
  4. **作用域感知 Call Graph & Enriched AST Context & 防重名路径**：提取文件及祖先 `conftest.py` 导入表与 `self./cls.` 类作用域，过滤容器/字符串内置方法噪音；P0 注入所属类 `__init__`/类属性骨架与单文件 Diff，P1 补充入参/返回值数据模型定义，P2 附带夹具定义片段，并以包路径前缀生成防冲突测试文件名（如 `tests/test_diffguard_auth_utils.py`）。

---

## ADR-008: V1.2–V1.3 离线异步/I-O 打桩、无注释等价过滤、安全补强与分级门禁

- **状态**: Accepted（已实现于 `context/`、`agent/`、`mutation/`、`pipeline/`、`reporters/`）
- **背景**:
  在接入第二个异构靶场 `encode/httpx` 与自审复盘后，系统暴露出四类工程瓶颈：
  1. 在 `network_disabled=True` 断网容器内，AI 经常因未识别仓库异步框架标记或未用内存替身导致 `ConnectError` / 协程未等待报错；
  2. `ORACLE_DISMISSED` 误解既有契约后直接终止导致单测缺失，而 `12be5c4` 与 `cabd1c0` 分别暴露“仅靠注释识别不可达防御分支不通用”与“已 `PASS` 后的变异补强失败草稿反噬降级门禁”问题；
  3. 统一固定 `75%` 变异及格线对核心业务路径偏宽松，而一味逼迫 AI 杀死数学等价变异体又会诱发低质量强行测试。
- **决策**:
  1. **AST 异步/外部 I-O 识别与断网分类器**：`ASTContextSlicer` 与 `StyleMiner` 联合提取 `async/await`、外部 I-O 库、仓库异步标记与 Mock 惯用法（单词边界正则消除 `aioresponses`/`responses` 碰撞），注入断网约束；`FailureClassifier` 将缺失异步插件/未打桩断网错误标为可修复 `FIXTURE_OR_ENV`/`MOCK_ERROR`。
  2. **可控一次重生成（`REGENERATE_AFTER_DISMISS`）**：仅在明确判定 `ORACLE_DISMISSED`（非源码回归）时允许携带纠偏提示重写最多 `1` 份新测试。
  3. **无注释不可达语法过滤 + `CollectionMembershipDrop`（第 11 类算子）**：在 `BranchConstantFlip` 中无需依赖注释直接过滤 `else: assert False / assert_never / AssertionError / NotImplementedError` 对应的 `ToTrue` 假雷；新增 `in / not in` 集合元素删减算子精准狙击成员变更。
  4. **安全补强 + 风险分级门禁 + 透明等价证明**：若变异补强前主门禁已达 `PASS`，非差分回归的补强失败草稿自动丢弃（`SAFE_REINFORCEMENT_DISCARDED`）以保住原 `PASS`；支持 `critical_path_patterns` 对高危模块自动切换更高覆盖/变异阈值；允许 AI 汇报 `equivalent_mutants` 证明并仅在 Markdown 报告透明展示，**绝不自动剔除计分分母**。
- **取舍与后果**:
  - **优点**: 在 `encode/httpx` 5 历史提交实测达到 `100.0%` 平均增量行覆盖、`89.3%` 平均变异得分与 `0 FAIL`；同时守住核心高危目录严格度与门禁稳定性。
  - **缺点**: 对 `else: raise ValueError(...)` 这类语法上与合法校验完全同构的跨文件不可达分支，仍保留给人工结合报告中的 `Suspected Equivalent Mutants` 声明快速裁决，避免静态误删真检查。

---

## ADR-009: V2.0 轻量 Web 平台（FastAPI + SQLite WAL + 零外部依赖看板）

- **状态**: Accepted（已实现于 `src/diffguard/server/` 与 `cli/main.py`）
- **背景**:
  V1.x 流水线已可通过 CLI 与 GitHub Actions 在每次 PR 独立运转，但团队与项目展示场景仍需要持久化的历史门禁台账、Agent 状态机步进回放、幸存变异体追踪以及自动化 Webhook 触发入口；同时单机/小团队部署不应强依赖 Redis 与 PostgreSQL 运维门槛。
- **决策**:
  实现内嵌于 `diffguard serve` 的轻量自包含 Web 平台：
  1. **SQLite WAL 规范化存储（`server/db.py`）**：采用 TDD 6.5.1 契约表结构（`pipeline_runs`、`agent_traces`、`mutants`），开启 `WAL` 与线程锁并发读写；`diffguard run` 默认将每次本地/CI 结果同步写入 `.diffguard/diffguard.db`。
  2. **FastAPI 异步服务与 HMAC Webhook（`server/app.py`）**：提供 `POST /api/v1/runs`（返回 `202 Accepted` + `run_id` 并通过 `asyncio.Semaphore` 限流后台执行）、`GET /api/v1/runs/{run_id}`、`/traces`、`/mutants`、`/api/v1/stats` 及校验 `X-Hub-Signature-256` 的 `POST /api/v1/webhooks/github`。
  3. **零外部依赖自包含看板（`server/dashboard.py`）**：单页暗色主题 HTML/CSS/JS 看板，支持离线展示 KPI 指标、触发新任务表单与 Agent/Mutant 详情抽屉，不依赖 CDN 与 Node 构建链。
- **取舍与后果**:
  - **优点**: 单命令 `diffguard serve` 即可零运维启动完整质量效能平台，同时通过清晰的 `RunStore` 与任务派发边界保留了未来平滑迁移至 PostgreSQL + Redis/ARQ 集群的扩展接口。
  - **缺点**: 单机 SQLite + 进程内后台任务适用于中小并发与演示/团队自托管场景，多节点水平扩展时仍需替换为集中式数据库与独立 Worker 队列。
