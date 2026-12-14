# DiffGuard

> **Fast Diff-Aware Precision Testing & AST Mutation Verifier for Python Developers and Coding Agents**  
> 专为 **Claude Code / Cursor / Antigravity 本地开发流** 与 **GitHub Actions 轻量门禁** 打造的零配置精准选测与 Diff 级 AST 变异校验工具

[![GitHub Actions](https://img.shields.io/badge/CI-GitHub%20Actions-2088FF?logo=githubactions&logoColor=white)](.github/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Checked with mypy & ruff](https://img.shields.io/badge/Quality-ruff%20%2B%20mypy-46C175)](pyproject.toml)

---

## 它到底解决什么真痛点？（拒绝玩具化功能堆砌）

今天写 Python 代码，你大概率已经在用 **Claude Code / Cursor / Copilot**。但日常开发中依然有三个靠大模型 Prompt 解决不了的硬伤：

1. **改完代码不知道该跑哪些测试**：本地 Agent 按文件名瞎猜 `pytest tests/test_xxx.py` 会漏掉跨模块调用方；跑全仓几千条测试又太慢。
2. **100% 行覆盖率 ≠ 有效测试（水断言与偷改断言）**：AI 最擅长写 `assert result is not None` 刷满覆盖率，漏掉 `>` 写成 `>=`、`and` 写成 `or` 的边界 Bug；一旦遇到 `AssertionError`，无约束 Agent 甚至会偷偷把断言改宽凑绿灯。
3. **传统变异测试（如 `mutmut`）太重太慢**：动辄全仓拷贝、跑几十分钟，根本没法在每次 `git commit` / `git push` 前用。

**DiffGuard 砍掉了所有花哨无用的本地 Web 看板和重运维后台，只专注做好一件事：**  
在 **几秒钟内**、**零 API 费用**、**零仓库文件拷贝** 的前提下，对你的未提交改动跑完 **精准选测 + 增量分支覆盖率 + 行级精准路由的 Diff AST 变异测试**，把每一个断言盲区的具体修法直接喂给你或你的本地 Coding Agent。

---

## 30 秒上手（零配置）

```bash
# 1. 在任意 Python Git 仓库一键初始化（自动配置 Claude Code / Cursor / Antigravity + 可选 pre-push 钩子）
diffguard init --pre-push

# 2. 改完代码（无需 commit，无需手动指定 --src-dir，无需提前跑 index），直接秒级体检：
diffguard check

# 大型仓库首次冷启动想跳过全量缓存预热、立即 3~8 秒出结果：
diffguard check --fast

# 输出紧凑的 Coding-Agent 指令格式（可直接喂给任意 CLI Agent）：
diffguard check --fast --format agent
```

---

## 核心日常工作流

### 1. 给 Claude Code / Cursor / Antigravity 装上“确定性防偷懒铁尺”（推荐，0 Token 额外成本）

运行 `diffguard init` 会自动在项目下非破坏性写入 `.mcp.json`（Claude Code）、`.cursor/mcp.json` 与 `.cursor/rules/diffguard.mdc`（Cursor）以及 `.agents/rules/diffguard.md`（Antigravity 自审工作区规则）。

挂载后，你的本地 Coding Agent 在写完代码后会自动调用 MCP 工具：
- `diffguard_mutation_hints`（`<200ms`，不跑 `pytest`）：静态扫描当前未提交 Diff，告诉 Agent 应该去改哪个既有 `tests/test_*.py` 文件，以及有哪些边界变异点需要断言；
- `diffguard_select_tests`：结合 Hunk 行号逆映射覆盖率缓存与 Import 作用域 `tree-sitter` 调用图，给出最小必跑测试集；
- `diffguard_check_diff`：执行受影响测试与行级路由变异测试，返回漏测行号与幸存变异体的 `kill_hint`（例如：`Assert the exact boundary input where both sides of used <= limit are equal`），逼迫本地 Agent 在既有测试文件里补齐真正高价值的边界断言。

### 2. 极速 CLI 命令速查（类 `ruff` 体验）

| 命令 | 用途说明 |
| :--- | :--- |
| `diffguard init [--pre-push]` | 一键生成 Claude Code / Cursor / Antigravity 自审配置与可选 Git `pre-push` 本地门禁（支持 `DIFFGUARD_SKIP=1` 临时跳过） |
| `diffguard check [--fast] [-f agent\|json]` | **主力命令**：对未提交工作区（含未 `git add` 的新 `.py` 文件）执行零 LLM 精准选测 + 增量覆盖 + 行级路由变异校验；首次全量运行自动预热 `.diffguard/cache/` |
| `diffguard select --working-tree --raw` | 仅输出受影响的 `pytest` 用例 ID（可直接管道喂给 `pytest`） |
| `diffguard fix [--dry-run]` | （可选，需配置 OpenAI 兼容 API Key）受控 AI 自愈补测：严禁篡改断言，通过 AST 将新测试**无损追加**至已有 `tests/test_*.py` |
| `diffguard run` | CI 门禁流水线入口（兼容 GitHub Actions，输出结构化 Markdown 报告与标准 `difflib` 修改补丁） |

### 3. GitHub Actions 轻量 PR 门禁（跨分支缓存，0 重复全量预跑）

在仓库新建 `.github/workflows/diffguard.yml`（`main` 分支自动缓存 `.diffguard/cache/`，PR 阶段秒级拉取基线索引选测；不配大模型密钥时自动以 `--no-ai` 零成本运行确定性门禁）：

```yaml
name: DiffGuard PR Gate

on:
  push:
    branches: [main]
  pull_request:
    branches: [main]

permissions:
  contents: read
  pull-requests: write

jobs:
  diffguard:
    uses: wanglijie050108/diffguard/.github/workflows/reusable-diffguard.yml@main
    with:
      sandbox_mode: "local"
      max_mutants: "20"
    secrets:
      DIFFGUARD_LLM_API_KEY: ${{ secrets.DIFFGUARD_LLM_API_KEY }}
      DIFFGUARD_LLM_BASE_URL: ${{ secrets.DIFFGUARD_LLM_BASE_URL }}
      DIFFGUARD_TIER1_MODEL: ${{ secrets.DIFFGUARD_TIER1_MODEL }}
      DIFFGUARD_TIER2_MODEL: ${{ secrets.DIFFGUARD_TIER2_MODEL }}
```

![DiffGuard GitHub PR Quality Gate Report](docs/assets/pr-gate-report.png)

---

## 为什么它能做到又快又准？（核心系统机制）

1. **零文件拷贝内存字节码覆盖（`sitecustomize` + `SourceFileLoader` Hook）**
   传统变异工具每次变异要么直接篡改宿主机源码（崩了就弄脏工作区），要么 `shutil.copytree` 整库拷贝几千个文件。DiffGuard 通过注入轻量的 `SourceFileLoader.get_code` 钩子在内存中动态编译变异文件（自动绕过宿主机 `__pycache__/*.pyc` 缓存），**0 仓库文件拷贝、100% 不触碰工作区源码**，万级文件仓库同样毫秒级启动。
2. **单行级精准测试路由 + 未覆盖行 `0ms` 短路（`MutantRunner`）**
   基线执行时同步提取 `(file, line) -> exact_tests` 动态上下文：
   - 落在**未覆盖行**上的变异体数学上必然幸存，直接 **`0ms` 短路标记 `SURVIVED`**（0 子进程开销）；
   - 落在**已覆盖行**上的变异体，不再拿选出的几百条回归用例全跑一遍，而是**只路由给真正执行过该行的那 1~5 条测试**（且同名直属单测优先排序 + `pytest -x` 首杀即停）。
3. **Hunk 行号逆映射与零配置自适应**
   - 从 Unified Diff Hunk 精确计算 `base_lookup_lines`，即使文件顶部插入几百行代码导致行号整体下移，也能在 `base` 覆盖率缓存中精准命中原函数测试。
   - 自动识别 `src/` 布局与扁平包布局（如 `httpx/`、`fastapi/`），自动探测目标仓库自身的 `.venv` 环境，首次运行自动预热覆盖率缓存。
4. **行为变更感知（Behavioral-Delta）Oracle 与 AST 无损测试融合**
   使用 `diffguard fix` 时，严格区分“既有测试失败（硬 `FAIL`）”与“修 Bug/改需求引起的预期新旧行为差异（自动纠偏重写新行为断言）”，并通过 Python `ast` 增量合并只追加缺失 `import` 与新 `test_*` 函数，100% 保护开发者既有测试。

---

## 实测性能与真实靶场数据

以下数据均在本地真实开源仓库（`pallets/click` 2,687 条测试、`encode/httpx` 1,404 条测试）实测采集，详细记录见 [`docs/BENCHMARK.md`](docs/BENCHMARK.md)：

| 核心指标 | 实测表现 |
| :--- | :--- |
| **CLI 冷启动耗时 (`diffguard --help`)** | 延迟加载优化后从 `1,098ms` 降至 **`296ms`**（提速 **3.7x**），并彻底移除 `fastapi`/`uvicorn` 等冗余依赖 |
| **`pallets/click` (`2,687` 用例) 零预热增量选测 + 12 变异体检** | `diffguard check --fast` 全链路（RTS + 增量分支覆盖 + 12 个 AST 变异体）仅需 **`8.1s`**（较传统拷贝+全子集执行 `35.2s` 提速 **4.3x**，**0 文件拷贝、0 Token**） |
| **Import 作用域静态调用图降噪 (`click`)** | 静态调用边精简 **`35.1%`**，`BytesIOCopy.flush` 同名误选从 `464` 降至 **`9`（-98.1%）** |
| **异步靶场 `encode/httpx`（5 历史提交）** | 平均 RTS 缩减 **`82.7%`**（最高 **`99.9%`**，`1/1,404`）；增量行覆盖率从 `76.7%` 补齐至 **`100.0%`**，变异得分提升至 **`89.3%`** |

---

## 文档索引

- **架构决策记录（ADR-001 ~ ADR-011）**：[`docs/ADR.md`](docs/ADR.md)
- **双开源靶场基准与消融实验报告**：[`docs/BENCHMARK.md`](docs/BENCHMARK.md)
