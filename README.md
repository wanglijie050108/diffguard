# DiffGuard

> **Deterministic Diff-Aware Test Selection & AST Mutation Verifier for Python Developers and Coding Agents**
> 轻量、纯确定性的 Python Diff 验证内核（**CLI + 官方 MCP Server，0 内置 LLM、0 Docker 依赖**）

[![GitHub Actions](https://img.shields.io/badge/CI-GitHub%20Actions-2088FF?logo=githubactions&logoColor=white)](.github/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Checked with mypy & ruff](https://img.shields.io/badge/Quality-ruff%20%2B%20mypy-46C175)](pyproject.toml)

---

## 定位与设计边界

DiffGuard v2.x 移除了内置的 LLM 自愈框架与 Docker 沙箱（详见 [ADR-001](docs/adr/001-remove-internal-healer.md)），专注做好一件事：**用零 API 成本、零全仓拷贝的确定性工具，帮开发者和本地 Coding Agent（Claude Code / Cursor / Antigravity）验证未提交 Diff 的测试有效性**。

核心机制：
1. **统一 `DiffContext`**：同时服务 CLI、`PipelineOrchestrator` 与 MCP Server，支持未提交工作区、`--staged`、`--ci` 及 `git diff -M` 重命名感知，自动探测 `src/` 或扁平包布局与目标仓库 `.venv`。
2. **混合 RTS 与 `ON_DEMAND_LOCAL` 局部覆盖率**：
   - `.diffguard/index.db`（SQLite WAL 内容寻址缓存，CRLF/LF 归一化，单写防冲突）存储文件覆盖率、耗时与 `call_graph_files` 调用图。
   - 跨轮复用内存 `CallGraphEngine`（源码 diff 哈希未变时命中耗时 `<1ms`）。
   - MCP `diffguard_check_diff` 默认采用 `ON_DEMAND_LOCAL` 局部覆盖率采集（优先运行改动测试文件，严禁在无缓存时静默回退全仓；无任何关联测试时显式返回 `NO_COVERAGE` / `PARTIAL`）；v2.2 起该模式下 `IndexStore` 仅落盘变更源码文件的 diff 变更行，避免整文件宽表写放大（实测 `click_7e2545f4`：`file_coverage` `486,001 → 4,554` 行、`index.db` `272.5 MB → 4.84 MB`、入库耗时 `5.09s/6.47s → 0.55s/0.67s`）。
3. **字节偏移等换行 AST 变异 + 本地防误写保护（`audit-ro`）**：
   - 基于 `tree-sitter` 字节偏移补丁，保持行号零漂移并通过 `compile()` 预检，支持 4 档分层采样（CLI 默认 `max_mutants=20`，MCP 默认 `12`）与 `-x --tb=no -q` 受控并行（1–4 workers）。
   - `audit-ro` 模式通过 `sitecustomize.py` 链式加载实现导入时代码替换，并挂载 `sys.addaudithook` 作为**面向可信仓库的防误写保护**（普通无替换基线不挂载该钩子）。Python 官方文档明确指出 `sys.addaudithook` 不适合作为安全沙箱；**不可信代码应运行在独立受限环境中**。受限环境下若 `%TEMP%` 不可写或静默回落至仓库内，自动改用 `<repo>/.diffguard/tmp` 并在结束后清理。
   - 严格 7 级裁决：`UNSAFE_LOCAL > TIMEOUT > INVALID > NO_TESTS > HOOK_MISSED > KILLED > SURVIVED`，**绝不将收集错误（含 `-x` 返回 `exit_code=1`）或超时计入 `KILLED`**。
   - 当 `.py` 变更命中 0 个候选变异体（如仅改 kwargs、保序容器重构等）时，显式返回 `NO_APPLICABLE_MUTANTS` 与 `semantic_blind_spot_hint`，提示补充行为级边界断言。
4. **懒加载官方 MCP Server**：基于 `mcp` SDK 的异步低级 `Server` + `stdio_server`，支持进度上报；`diffguard_mutation_hints` 与 `diffguard_check_diff` 响应暴露 `diffguard_version` 与 `package_path` 便于识别运行包版本。CLI 导入阶段不加载 `mcp` / `starlette` / `importlib.metadata`（版本信息按需惰性读取并缓存）。

---

## 快速上手

```bash
# 1. 一键初始化 Claude Code / Cursor / Antigravity 配置与可选 pre-push 钩子
diffguard init --pre-push

# 2. 对未提交改动执行零 LLM 确定性体检（RTS + 增量分支覆盖 + AST 变异校验）
diffguard check

# 3. 仅静态选测模式（无动态覆盖率缓存时跳过全仓回退，诚实返回 PARTIAL / LOW_STATIC_ONLY）
diffguard check --static-only --format agent
```

### CLI 命令速查

| 命令 | 用途说明 |
| :--- | :--- |
| `diffguard init [--pre-push]` | 生成 `.mcp.json`、`.cursor/`、`.agents/rules/diffguard.md` 与可选 Git `pre-push` 钩子 |
| `diffguard check [--static-only\|--fast] [--ci] [--policy audit-ro\|worktree\|off] [-f rich\|agent\|json\|markdown]` | **主力命令**：运行受影响测试、增量行/分支覆盖率与 Diff AST 变异裁决（`--fast` 为 `--static-only` 兼容别名） |
| `diffguard select --working-tree [--static-only] [--raw]` | 仅输出受影响的 `pytest` 用例 ID（可管道传给 `pytest`） |
| `diffguard index` | 构建或刷新 `.diffguard/index.db` 与动态覆盖率映射 |
| `diffguard mcp` | 启动官方 `stdio` MCP Server（工具：`diffguard_mutation_hints`、`diffguard_select_tests`、`diffguard_check_diff`、`diffguard_index_repo`） |
| `diffguard run` | CI 门禁流水线入口（输出 Markdown 报告与标准补丁） |

### MCP 工具（本地 Coding Agent）
- `diffguard_mutation_hints`（静态 `tree-sitter` 扫描，不跑 `pytest`）：返回变更符号、推荐编辑的既有测试文件、边界 `kill_hint` 与删除逻辑告警 `deleted_logic_alerts`（`include_exemplars=False` 默认关闭以控制上下文体积，按需传 `True` 返回 `<=1,200` 字符测试骨架）。
- `diffguard_select_tests`：混合动态覆盖率 + 静态调用图反向 BFS 选测，返回 `recall_confidence` 与归一化 `exemplars`。
- `diffguard_check_diff`：默认 `ON_DEMAND_LOCAL` 局部覆盖率 + 变异校验（可选 `allow_full_fallback`、`mutation_workers: 1..4`、`time_budget_sec`）。
- `diffguard_index_repo`：预热 `.diffguard/index.db` 与动态覆盖率索引。

### GitHub Actions 轻量门禁（0 LLM 依赖）

```yaml
name: DiffGuard PR Gate

on:
  pull_request:
    branches: [main]

permissions:
  contents: read
  pull-requests: write

jobs:
  diffguard:
    uses: wanglijie050108/diffguard/.github/workflows/reusable-diffguard.yml@main
    with:
      policy: "audit-ro"
      max_mutants: "20"
```

---

## 实测基准结论（克制、诚实口径）

完整数据、排错记录、负结果消融与排除日志见 [`docs/BENCHMARK.md`](docs/BENCHMARK.md) 第 8–11 节与 [`benchmarks/exclusion_log.csv`](benchmarks/exclusion_log.csv)（241 条公开排除记录）。

在统一等预算约束下（`deepseek-chat`、`temperature=0.0`、`max_turns=3`、`rep=1`、`append_only_ast_validated` 补丁策略）：

| 基准集合 | Arm A（原生 `pytest`） | Arm B（`pytest --cov --cov-fail-under=0`） | Arm C（DiffGuard MCP） | 双侧精确 McNemar 检验 |
| :--- | :---: | :---: | :---: | :--- |
| **v2.4 校准 OSS 2026**（`5d47e13`，20 题，`rep=1`） | `50.0%` (`10/20`) / `$0.1254` / 工具 P50 `2.74s` | `50.0%` (`10/20`) / **`$0.0765`** / 工具 P50 `8.69s` | `40.0%` (`8/20`) / `$0.1008` / 工具 P50 `7.22s` | `C vs A`: `p=0.6875`; `C vs B`: `p=0.6875`（**未达统计显著**） |
| **v2.3 历史 OSS 2026**（20 题，`rep=1`，旧协议） | `55.0%` (`11/20`) / `$0.1175` / 工具 P50 `2.52s` | `40.0%` (`8/20`) / `$0.1116` / 工具 P50 `5.16s` | `55.0%` (`11/20`\* ) / `$0.0850` / 工具 P50 `8.24s` | `C vs A`: `p=1.0000`; `C vs B`: `p=0.4531`（**未达统计显著**） |
| **私有匿名业务模块**（6 题，`rep=1`，v2.0 历史） | `83.3%` (`5/6`) / P50 `8.1s` | `83.3%` (`5/6`) / P50 `7.3s` | `83.3%` (`5/6`) / P50 `24.2s` | `C vs A`: `p=1.0000`（零分歧）; `C vs B`: `p=1.0000` |

- **v2.4.0 确定性引擎与核心亮点（0-LLM 实测）**：
  - **P0 门禁正确性**：废除暖缓存免跑放行权（`cached_killed_total=0`，每次 `KILLED`/`PASS` 均须来自本轮真实执行）、彻底解耦历史 `IndexStore` 选测路由与当轮实测覆盖率、无分支变更诚实返回 `branch_coverage=None`（`N/A`），并将请求级 `deadline` 前移至入口且取消越界下限；隔离 `.coveragerc` 对齐 `branch=True`/`parallel=True`，根治子进程 `coverage run` 的 `DataError`。
  - **亚秒级快路径**：`FAST_ADDED_NODEIDS` 精确新增测试快路径（绕过冷建 `CallGraph`，未跑完原有测试时诚实降级为 `PARTIAL_FAST_NODEID_SCOPE`）、预热一次性空白温进程池、PEP 669 `sys.monitoring` 增量行命中、函数体 `Mutant Schemata`（含基线行号映射与 6 条安全回退红线）。5 次 0-LLM 前台实测：`packaging_5a7d3386` P50 **`817.92ms`** / P95 `915.07ms`（Phase 1 基线 `12,586ms`），`click_7e2545f4` P50 **`1,651.09ms`** / P95 `1,904.28ms`（逐变异体裁决 **100% 等价**）。在 `v2.4` 校准基准中，`FAST_ADDED_NODEIDS` 单轮工具 P50 为 **`1.308s`**（`26/48` 轮），显著快于 `ON_DEMAND_LOCAL` 的 `5.157s` 与 Arm B 的整跑 P50 `8.69s`。
  - **失败态最小修复上下文**：新增仅在基线失败时触发的 `repair_context`（纯 AST、`<=800` 字符、严禁附带旧断言）；`v2.4.0` 已修复 `--showlocals` `raised in repr()` 误匹配，并允许测试文件纯新增、非通配符且不遮蔽已有符号的 `import` 语句（0-LLM 静态探针将 20 题快路径覆盖率从 `10/20` 提升至 `16/20`）。
- **v2.4 校准基准诚实结论（`5d47e13`，`60/60` 零异常）**：
  - **执行范围差异**：Arm A/B 运行目标测试文件；Arm C 直连 `diffguard_check_diff`（10 题走 `FAST_ADDED_NODEIDS`，10 题走 `ON_DEMAND_LOCAL`）。
  - **成本与离群值**：`packaging_cd91074b` 单题占 Arm A 总费用 **29.5%**（`$0.0370 / $0.1254`），占 `C - A` 费用差（`-$0.0247`）的 **101.0%**；剔除该单题后，其余 19 题 Arm C（`$0.0887`）与 Arm A（`$0.0884`）基本持平，**均高于 Arm B（`$0.0659`）**。共同完成 7 题中 Arm C 输入 Token 较高主要源于 3 题多跑 1 轮迭代与单题 `click_07c909f2` 首轮长 `mutation_hints`。
  - **瓶颈归因**：盲写无搜索场景下的最大瓶颈仍是新增测试可运行率（Arm C `10/20` 题全轮回滚 `no_added_nodeids`；通过基线的 10 题中捕获 `8/10`，与 A `10/13`、B `10/12` 处于同一区间）。校准后修复的两处 0-LLM 缺陷未对旧 20 题重跑付费基准以防过拟合。
- **历史 v2.3 背景**：全量估算费用差额同样高度受单题离群项 `packaging_cd91074b` 影响（贡献约 81% 费用差），剔除后 19 题基本持平（`$0.0805` vs `$0.0742`）。\*Arm C 在 `packaging_0efe21aa` 遇 1 次 API `ReadTimeout`（有效完成 `11/19`）。完整演进与两代协议差异见 [`docs/BENCHMARK.md`](docs/BENCHMARK.md) 第 11–13 节。
- **受控负结果消融（v2.3.1）**：尝试在 Turn 1 `diffguard_mutation_hints` 无条件前置注入 `test_exemplars` 后，5 道原 `3/3` 回滚题转化率为 `0/5`，反而导致 `prompt_tokens +15.4%` 并出现 2 题退化（`10/20`）。因此已将 hints 范例收敛为 `include_exemplars=False` 按需开关，详见 [`docs/BENCHMARK.md`](docs/BENCHMARK.md) 第 11.3 节。
- **不夸大胜率**：在当前 20 道 OSS 题与 6 道私有题规模下，所有配对检验均未达到统计显著性（v2.4 `p >= 0.6875`，v2.3 `p >= 0.3750`），不应宣称 DiffGuard 已显著超越原生 `pytest` 或 `pytest --cov`。

### 适用边界与已知局限
- **样本范围**：外部真值基准限定于 2026 年 CLI/打包/终端渲染类 Python 修复（`click`、`packaging`、`typer`、`rich`）与 6 个私有匿名业务模块；`httpx` 无符合条件的 2026 源码修复，`pydantic` 因 `pydantic-core` 版本强锁未纳入。
- **超大参数化测试文件**：如 `packaging/tests/test_requirements.py`（5,415 条用例），v2.3 通过冷/暖轮通用规模阈值跳过 `--cov-context=test` 并注入 diff 新增测试 `nodeid`；同时已为 Arm B 基准脚本补齐 `--cov-fail-under=0`，彻底消除 `packaging` 误回滚（历史 v2.1 `v2_runs/` 的 Arm B 公平性勘误见 [`docs/BENCHMARK.md`](docs/BENCHMARK.md) 第 11.1 节）。
- **诚实降级**：在冷启动无索引且无匹配关联测试时，返回 `NO_COVERAGE` / `PARTIAL` 而非静默绿灯 `PASS`；含纯删除 hunk 的改动会触发 `DeletionAudit` 告警并降级 `WARN`；0 候选变异体的 Python diff 会显式标注 `NO_APPLICABLE_MUTANTS` 而非静默空白。

---

## 文档索引

- **基准评测与排查报告（含 v1 归档与 v2.0/v2.1 实测）**：[`docs/BENCHMARK.md`](docs/BENCHMARK.md)
- **v2.0 冻结架构规格书**：[`docs/V2_RFC.md`](docs/V2_RFC.md)
- **架构决策记录（移除内置 LLM 自愈框架）**：[`docs/adr/001-remove-internal-healer.md`](docs/adr/001-remove-internal-healer.md)
