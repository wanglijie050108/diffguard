# DiffGuard v3.0.0

> **Deterministic, Low-Token `HEAD` Counterfactual Test Verifier for Python Coding Agents**
> 面向 Claude Code / Cursor / Antigravity 的极速、低 Token、纯确定性 Python Diff 验证内核（**0 内置 LLM、0 Docker 依赖、原生 Windows + Linux/macOS**）

[![GitHub Actions](https://img.shields.io/badge/CI-GitHub%20Actions-2088FF?logo=githubactions&logoColor=white)](.github/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Checked with mypy & ruff](https://img.shields.io/badge/Quality-ruff%20%2B%20mypy-46C175)](pyproject.toml)

---

## 定位与核心架构

DiffGuard v3.0.0 采用 **JiTTest / Catching Tests（`HEAD` 反事实差分对拍）** 路线（区别于 Meta ACH 的 LLM 语义变异生成）：用工作区新增测试同时运行当前代码（`NEW`）与 `HEAD` 旧版代码（`OLD`），确认测试**在 `NEW` 通过且在 `OLD` 的 `call` 阶段真实失败**，并内置伪失败护栏与 Tier-1 边界变异兜底。

### 单仓双层架构（Progressive Tool Exposure）

1. **Layer 1（默认核心，`diffguard mcp`）**：仅暴露 **1 个工具 `diffguard_verify`**（紧凑 JSON Schema **`256` 字符**），返回单行 Delta DSL（`PASS` / `WARN` / `WEAK_ORACLE` / `FAIL`），避免拖累已具备读文件能力的 Coding Agent 上下文预算。
   - **中性 Standby 热进程池 + 三层安全切换**（无 `os.fork()`，原生支持 Windows 与 POSIX）：
     - **Tier A**：纯函数/方法体改动 → `fn.__code__` 原地热替换；
     - **Tier B**：涉及新增方法、`@cached_property`、`super()`、默认参数或装饰器 → 局部切片编译 + `setattr` / `__class__` 闭包重绑 / 顶层函数原地替换；
     - **Tier C（`COLD_ISOLATED`）**：模块顶层逻辑、元类/`__slots__`、带装饰器顶层函数等 → 临时影子目录 + `_ShadowMetaPathFinder`（`sys.meta_path[0]` 拦截 pytest `prepend` 模式），**零覆写用户工作区**。
   - **防假放行护栏**：
     - `NO_ASSERTION` 检查：无断言测试直接判 `WEAK_ORACLE`；
     - `SIGNATURE_OR_SYMBOL_ABSENT_ON_HEAD` 伪失败拦截：新增符号/参数在 `HEAD` 触发 `AttributeError` / `NameError` / `ImportError` / 签名 `TypeError` 时，不误判为有效 `OLD=FAIL`，自动转交 Tier-1 AST 边界变异验证；
     - 失败态精简 `repair_context`：`--tb=no` 下直接从 `call.excinfo` 提取异常类型、文件/行号、摘要与 1-hop 签名/fixture 提示。
2. **Layer 2（按需启用，Opt-in）**：纯静态 AST Micro-Slicer，通过 `diffguard slice` CLI 或 `diffguard mcp --with-context`（追加 `diffguard_context`，`294` 字符 Schema）按需挂载，默认关闭。

---

## v2.4.0 → v3.0.0 工程瘦身指标

| 指标 | v2.4.0 | **v3.0.0** | 变化 |
| :--- | :---: | :---: | :---: |
| 源码净行数（`src/diffguard/`） | `14,316` LOC | **`4,669` LOC**（13 模块） | **`-67.4%`** |
| 运行时依赖（`pyproject.toml`） | `10` 个 | **`1` 个**（仅 `mcp>=1.9.0`） | **`-90.0%`**（纯 stdlib `argparse` CLI） |
| CLI 冷启动（`diffguard --help`，5 次中位） | `545 ms` | **`124 ms`** | **`4.4×` 更快** |
| MCP 默认工具面 | `4` 工具 | **`1` 工具**（`diffguard_verify`, `256c`） | 协议税大幅压缩 |
| 热态单轮内核（`pool.verify`, `reused_worker=True`） | `1,308 ms` (`FAST_ADDED_NODEIDS` 工具 P50) | **`61–174 ms` P50**（vs 冷影子 `A_HEAD` `1,267–1,294 ms`） | **`7×–21×` 快于冷影子对拍**¹ |
| 跨平台进程隔离 | 本地沙箱 / Docker | 原生 Windows（`taskkill /F /T`）+ POSIX（`os.killpg`） | 0 Docker、0 `fork` |

¹ 端到端 `gate_ms`（`388–556 ms`）含每轮重复调用 `analyze_repo_diff`（`git diff` + AST 解析 ~`300–400 ms`），该项已列入 v3.1 缓存优化候选。

---

## 快速上手

```bash
# 1. 初始化 Coding Agent 配置与可选 pre-push 钩子
diffguard init --pre-push

# 2. 对未提交改动执行 JiTTest 差分对拍验证（输出单行 Delta DSL）
diffguard verify --repo . --base HEAD

# 3. 按需提取纯静态 AST 微切片上下文（Layer 2 Opt-in）
diffguard slice --repo . --test tests/test_target.py

# 4. 启动官方 stdio MCP Server（默认仅暴露 diffguard_verify；加 --with-context 启用 diffguard_context）
diffguard mcp
```

### CLI 命令一览

| 命令 | 用途说明 |
| :--- | :--- |
| `diffguard init [--pre-push]` | 生成 `.mcp.json`、`.cursor/`、`.agents/rules/diffguard.md` 与可选 Git `pre-push` 钩子 |
| `diffguard verify` | 主力验证命令：执行 `NEW + HEAD` 差分对拍、伪失败护栏与 Tier-1 边界变异，输出单行 Delta DSL |
| `diffguard slice` | Layer 2 按需 CLI：输出外层变更函数、1-hop 签名与目标测试相关骨架的纯静态 AST 微切片 |
| `diffguard mcp [--with-context]` | 启动 `stdio` MCP Server（默认仅 `diffguard_verify`；`--with-context` 额外挂载 `diffguard_context`） |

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
      max_mutants: "3"
      timeout_sec: "60"
```

---

## 客观生态定位对比

DiffGuard v3.0.0 **不试图替代**成熟的选测、覆盖率或全量变异框架，而是聚焦 Coding Agent 回合内的低延迟差分验证门禁：

| 工具 / 路线 | 核心职责 | 与 DiffGuard v3.0.0 的边界 |
| :--- | :--- | :--- |
| **`pytest-testmon`** | 基于覆盖率依赖的增量测试选择（RTS） | 解决“跑哪些已有测试”；DiffGuard 聚焦“**新写的测试是否真能区分 `NEW` 与 `HEAD` 行为差异**”，不替代 RTS |
| **`diff-cover`** | 报告 diff 变更行的行/分支覆盖率 | 高覆盖不等于强断言（弱测试可 100% 覆盖仍通过 `HEAD`）；两者职责互补 |
| **`mutmut` v3** | 全量/模块级深度变异测试框架（依赖 `fork`） | 适合 CI 深度断言审计；DiffGuard 避开 `os.fork()` 与全量变异，面向 **Windows+POSIX 原生回合内热态验证** |
| **`rpytest`** | 常驻守护进程加速 `pytest` 执行 | 聚焦通用测试加速；DiffGuard 在热进程之上叠加 **Tier A/B/C 代码热替换、`HEAD` 对拍与伪失败拦截** |
| **`mutaprobe`** | 面向 Diff 的变异测试探针 | 同样聚焦增量变异；DiffGuard v3.0 将 `HEAD` 反事实对拍作为主判据、Tier-1 变异作为新符号/纯功能兜底 |
| **Meta JiTTest / ACH** | 论文级差分测试（JiTTest）与 LLM 语义故障生成（ACH） | DiffGuard 属 **0-LLM 工程化 JiTTest/Catching Tests** 路线（不做 ACH LLM 变异），主打单工具 **`256c` MCP** 低 Token 协议 |

---

## 基准实测摘要（诚实口径）

完整数据、统计检验、成因核查与逐题失败归因见 [`docs/BENCHMARK.md`](docs/BENCHMARK.md) 第 14 节（提交 `867d67e`，`deepseek-chat`、`temperature=0.0`、`max_turns=3`、`rep=1`，**128/128 零异常，总花费 `$0.1437`**）。

| 数据集 | `A` (`pytest_only`) | `A_HEAD` (`pytest_plus_head`) | `C1` (`v3_pure_mutation`) | `C2` (`v3_full_bugfix`) | 双侧精确 McNemar `p` |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **`v3_oss20`**（旧 20 题） | `14/20 (70.0%)` | `14/20 (70.0%)` | `14/20 (70.0%)` | **`14/20 (70.0%)`** (`2,437` tok/题) | 全部 `p = 1.0` |
| **`v3_holdout12`**（留出 12 题全集） | `7/12 (58.3%)` | `8/12 (66.7%)` | `8/12 (66.7%)` | **`8/12 (66.7%)`** (`2,021` tok/题) | 全部 `p = 1.0` |
| **`v3_holdout_2026_only`**（前 9 道 2026） | `6/9 (66.7%)` | `7/9 (77.8%)` | `7/9 (77.8%)` | **`7/9 (77.8%)`** (`1,834` tok/题) | 全部 `p = 1.0` |

**三项诚实结论**：
1. **收益分层归因**：相比 `v2.4_calibrated`（`Arm A` `50%` / `14,259` tok，`Arm C` `40%` / `13,745` tok），`v3_oss20` 的 **`50% → 70%` 与 `-82.3%` Token 降幅（`13,745 → 2,437`）主要源于共享底座与 v3.0 整体重构**（AST Micro-Slicer + 函数级粒度保留 + 确定性零 Token 早退 + `256c` 单工具协议）。
2. **内核真实净价值**：在严格对称的 `A_HEAD vs C2` 上，32 题合并捕获率完全一致（`22/32 = 68.75%`，`discordant=0`），`C2` 凭借热进程池将单轮纯验证内核压至 **`61–174 ms`**（对比 `A_HEAD` 冷影子 `1,267–1,294 ms` 快 **`7×–21×`**），且在关闭 `HEAD` 的新功能模式（`C1`）下亦保持 `22/32` 捕获率。
3. **口径透明披露**：`v3_holdout12` / `v3_oss20` 中 `A` 轮次与 Token 高于 `C2` 主要源自 `PARTIAL_RETAINED` 停止条件不对称（4 题占 `holdout12` 差额的 `105.5%`，2 题占 `oss20` 差额的 `91.5%`）及 `rep=1` Turn-1 采样方差，**不应将其宣传为内核自身的 `-35%` / `-14.7%` Token 降幅**；所有 McNemar 检验均 `p = 1.0`（未达统计显著）。

### 已知局限与 v3.1 路线图
- **混合提交的收集期 `ImportError` 边界**（`typer_1edb5992`）：新增 helper 被测试文件顶层 `import` 时，`HEAD` 在收集期报 `ImportError`，回退 Tier-1 变异放行可能掩盖同提交旧逻辑行为回归。
- **`analyze_repo_diff` 重复开销**：当前每轮重复执行 `git diff` + AST 解析占端到端 `gate_ms` 约 `300–400 ms`，v3.1 计划按 `(HEAD_sha, src_mtime/hash)` 缓存以逼近 `<150 ms` 端到端热态响应。
- **盲写生成上限与 `rep=1` 方差**：详细归因见 [`docs/BENCHMARK.md`](docs/BENCHMARK.md) §14.6。

---

## 文档索引

- **基准评测与消融报告（含 v1/v2 历史归档与 v3.0 公平四臂实测）**：[`docs/BENCHMARK.md`](docs/BENCHMARK.md)
- **v2.0 历史架构规格书**：[`docs/V2_RFC.md`](docs/V2_RFC.md)
- **架构决策记录（移除内置 LLM 自愈框架）**：[`docs/adr/001-remove-internal-healer.md`](docs/adr/001-remove-internal-healer.md)
