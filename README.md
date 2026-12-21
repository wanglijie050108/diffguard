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
3. **字节偏移等换行 AST 变异 + `audit-ro` 只读沙箱**：
   - 基于 `tree-sitter` 字节偏移补丁，保持行号零漂移并通过 `compile()` 预检，支持 4 档分层采样（CLI 默认 `max_mutants=20`，MCP 默认 `12`）与 `-x --tb=no -q` 受控并行（1–4 workers）。
   - 通过 `sitecustomize.py` 链式加载与 `sys.addaudithook` 侧信道审计实现零拷贝本地只读隔离；受限环境下若 `%TEMP%` 不可写或静默回落至仓库内，自动改用 `<repo>/.diffguard/tmp` 并在结束后清理。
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

在统一等预算约束下（`deepseek-chat`、`temperature=0.0`、`max_turns=3`、单次 `180s` 上限、`append_only_ast_validated` 补丁策略）：

| 基准集合 | Arm A（原生 `pytest`） | Arm B（修复版 `pytest --cov --cov-fail-under=0`） | Arm C（v2.3 MCP） | 双侧精确 McNemar 检验 |
| :--- | :---: | :---: | :---: | :--- |
| **OSS 2026 真实修复**（20 题，`rep=1`） | `55.0%` (`11/20`) / `$0.1175` / 工具 P50 `2.52s` | `40.0%` (`8/20`) / `$0.1116` / 工具 P50 `5.16s` | `55.0%` (`11/20`\* ) / **`$0.0850`** / 工具 P50 `8.24s` | `C vs A`: `p=1.0000`; `C vs B`: `p=0.4531`（**未达统计显著**） |
| **私有匿名业务模块**（6 题，`rep=1`，v2.0 历史） | `83.3%` (`5/6`) / P50 `8.1s` | `83.3%` (`5/6`) / P50 `7.3s` | `83.3%` (`5/6`) / P50 `24.2s` | `C vs A`: `p=1.0000`（零分歧）; `C vs B`: `p=1.0000` |

- **v2.3 本地工具性能演进（v2.1 → v2.3 Arm C）**：通过自适应 `cov_context` 与跨轮 `KILLED` 变异体缓存，累计工具耗时 **P50 `13.14s → 8.24s (-37.3%)`**、**P95 `109.03s → 31.72s (-70.9%)`**、**均值 `24.25s → 10.82s (-55.4%)`**；`cov_context=False` 触发 `40.0%`（`8/20` 评估轮），`click_07c909f2` Turn 2 命中 `12` 个缓存变异体（`6.40s → 2.41s`）。
- **Token 成本与离群值诚实披露（OSS 20 题，`rep=1`）**：v2.3 全量 `completion_tokens` 较 Arm A 降低 **54.2%**（`24,556` vs `53,627`）、总费用降低 **27.7%**（`$0.0850` vs `$0.1175`）。其中 `packaging_cd91074b` 为离群题（Arm A/B 各消耗 `$0.0370` 未闭合代码块，Arm C `$0.0108`）；剔除该单题后 19 题对照为 `ctok -28.0%`、费用 `$0.0742` vs Arm A `$0.0805`（`-7.9%`）。\*Arm C 在 `packaging_0efe21aa` 遇 1 次 API `ReadTimeout`（有效完成 `11/19`）。
- **受控负结果消融（v2.3.1）**：尝试在 Turn 1 `diffguard_mutation_hints` 无条件前置注入 `test_exemplars` 后，5 道原 `3/3` 回滚题转化率为 `0/5`，反而导致 `prompt_tokens +15.4%` 并出现 2 题退化（`10/20`）。因此已将 hints 范例收敛为 `include_exemplars=False` 按需开关，详见 [`docs/BENCHMARK.md`](docs/BENCHMARK.md) 第 11.3 节。
- **不夸大胜率**：在当前 20 道 OSS 题与 6 道私有题规模下，所有配对检验 **`p >= 0.3750`**，**未达到统计显著性**，不应宣称 DiffGuard 已显著超越原生 `pytest` 或 `pytest --cov`。

### 适用边界与已知局限
- **样本范围**：外部真值基准限定于 2026 年 CLI/打包/终端渲染类 Python 修复（`click`、`packaging`、`typer`、`rich`）与 6 个私有匿名业务模块；`httpx` 无符合条件的 2026 源码修复，`pydantic` 因 `pydantic-core` 版本强锁未纳入。
- **超大参数化测试文件**：如 `packaging/tests/test_requirements.py`（5,415 条用例），v2.3 通过冷/暖轮通用规模阈值跳过 `--cov-context=test` 并注入 diff 新增测试 `nodeid`；同时已为 Arm B 基准脚本补齐 `--cov-fail-under=0`，彻底消除 `packaging` 误回滚（历史 v2.1 `v2_runs/` 的 Arm B 公平性勘误见 [`docs/BENCHMARK.md`](docs/BENCHMARK.md) 第 11.1 节）。
- **诚实降级**：在冷启动无索引且无匹配关联测试时，返回 `NO_COVERAGE` / `PARTIAL` 而非静默绿灯 `PASS`；含纯删除 hunk 的改动会触发 `DeletionAudit` 告警并降级 `WARN`；0 候选变异体的 Python diff 会显式标注 `NO_APPLICABLE_MUTANTS` 而非静默空白。

---

## 文档索引

- **基准评测与排查报告（含 v1 归档与 v2.0/v2.1 实测）**：[`docs/BENCHMARK.md`](docs/BENCHMARK.md)
- **v2.0 冻结架构规格书**：[`docs/V2_RFC.md`](docs/V2_RFC.md)
- **架构决策记录（移除内置 LLM 自愈框架）**：[`docs/adr/001-remove-internal-healer.md`](docs/adr/001-remove-internal-healer.md)
