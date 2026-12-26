# DiffGuard v3.1.0

> **Deterministic, Low-Token `HEAD` Counterfactual Test Verifier for Python Coding Agents**
> 面向 Claude Code / Cursor / Antigravity 的极速、低 Token、纯确定性 Python Diff 验证内核（**0 内置 LLM、0 Docker 依赖、原生 Windows + Linux/macOS**）

[![GitHub Actions](https://img.shields.io/badge/CI-GitHub%20Actions-2088FF?logo=githubactions&logoColor=white)](.github/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Checked with mypy & ruff](https://img.shields.io/badge/Quality-ruff%20%2B%20mypy-46C175)](pyproject.toml)

---

## 定位与核心架构

DiffGuard v3.1.0 采用 **JiTTest / Catching Tests（`HEAD` 反事实差分对拍）** 路线（区别于 Meta ACH 的 LLM 语义变异生成）：用工作区新增测试同时运行当前代码（`NEW`）与 `HEAD` 旧版代码（`OLD`），确认测试**在 `NEW` 通过且在 `OLD` 的 `call` 阶段真实失败**，并内置伪失败护栏与 Tier-1 边界变异兜底。

### 单仓双层架构（Progressive Tool Exposure）

1. **Layer 1（默认核心，`diffguard mcp`）**：仅暴露 **1 个工具 `diffguard_verify`**（紧凑 JSON Schema **`256` 字符**），返回单行 Delta DSL（`PASS` / `WARN` / `WEAK_ORACLE` / `FAIL`），避免拖累已具备读文件能力的 Coding Agent 上下文预算。
   - **单次 `git` 快照 + 双层 LRU 缓存（v3.1）**：以 `git status --porcelain=v2 -z --branch --untracked-files=all` + 批量二进制 `git cat-file --batch` + 首尾裁剪 `SequenceMatcher(autojunk=False)` 替换 9+ 次顺序 `git` 调用，Turn 2 仅改叶子测试时 `git` 调用降至 **`1` 次**，同机实测 `analyze_repo_diff` 提速 **`5.37×–8.14×`**。
   - **中性 Standby 热进程池 + 空闲 TTL + 三层安全切换**（无 `os.fork()`，原生支持 Windows 与 POSIX）：
     - `DaemonPool` 默认 `idle_timeout_sec=600.0`（`_in_flight` / `_generation` 防竞态，锁外回收并等待 `_standby_thread` 退出，一次性 CLI 传 `None`）；
     - **Tier A**：纯函数/方法体改动 → `fn.__code__` 原地热替换；
     - **Tier B**：涉及新增方法、`@cached_property`、`super()`、默认参数或装饰器 → 局部切片编译 + `setattr` / `__class__` 闭包重绑 / 顶层函数原地替换；
     - **Tier C（`COLD_ISOLATED`）**：模块顶层逻辑、元类/`__slots__`、带装饰器顶层函数等 → 临时影子目录 + `_ShadowMetaPathFinder`（`sys.meta_path[0]` 拦截 pytest `prepend` 模式），**零覆写用户工作区**。
   - **防假放行护栏**：
     - `NO_ASSERTION` 检查：无断言测试直接判 `WEAK_ORACLE`；
     - `SIGNATURE_OR_SYMBOL_ABSENT_ON_HEAD` 伪失败拦截：新增符号/参数在 `HEAD` 触发 `AttributeError` / `NameError` / `ImportError` / 签名 `TypeError` 时，不误判为有效 `OLD=FAIL`，并在 `OLD` 上非短路继续执行兄弟测试、按修改文件优先的轮询策略分配 Tier-1 变异预算；
     - **`HEAD_COLLECTION_MASKED` 混合提交保护（v3.1）**：当 `diff_kind=MIXED` 且测试顶层 `import` 新增符号导致 `HEAD` 收集期 `ImportError` 遮蔽兄弟测试时，直接判 `WEAK_ORACLE` 并提示将 `import` 移入测试函数体；
     - 失败态精简 `repair_context`：`--tb=no` 下直接从 `call.excinfo` 提取异常类型、文件/行号、摘要与 1-hop 签名/fixture 提示；
     - `diffguard init` 拒覆畸形 `.mcp.json`，并通过 `git rev-parse --git-path hooks` 兼容 `git worktree`。
2. **Layer 2（按需启用，Opt-in）**：纯静态 AST Micro-Slicer，通过 `diffguard slice` CLI 或 `diffguard mcp --with-context`（追加 `diffguard_context`，`294` 字符 Schema）按需挂载，默认关闭。

---

## v2.4.0 → v3.0.0 → v3.1.0 工程指标

| 指标 | v2.4.0 | v3.0.0 | **v3.1.0** |
| :--- | :---: | :---: | :---: |
| 源码净行数（`src/diffguard/`） | `14,316` LOC | `4,669` LOC（13 模块） | **`4,999` LOC**（14 模块，含 `_kernel_shared.py`） |
| 运行时依赖（`pyproject.toml`） | `10` 个 | `1` 个（`mcp>=1.9.0`） | **`1` 个**（仅 `mcp>=1.9.0`） |
| CLI 冷启动（`diffguard --help`，5 次中位） | `545 ms` | `124 ms` | **`207.5 ms`**（`< 250 ms`） |
| MCP 默认工具面 | `4` 工具 | `1` 工具（`256c`） | **`1` 工具**（`diffguard_verify`, `256c`） |
| Turn-2 `git` 调用 / `analyze_repo_diff`（Windows 同口径） | — | `9–10` 次 / `708–988 ms` | **`1` 次 / `121–132 ms`**（**`5.37×–8.14×`**） |
| 热态单轮内核（`pool.verify`, `reused_worker=True`） | `1,308 ms`（工具 P50） | `61–174 ms` P50 | `compile` 命中缓存 `1.0–1.2 ms`，`new+old+mut` `10.2–17.5 ms` |
| 单测与覆盖率 | — | 25 passed | **48 passed**，总覆盖率 **`64%`**（`cli/main.py` 96%，`cli/init_setup.py` 92%） |
| 跨平台进程隔离 / CI | 本地沙箱 / Docker | 原生 Windows + POSIX | 原生 Windows + POSIX + **Node 24 CI**（`checkout@v7`, `setup-uv@v10.4.2`） |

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

### 已解决项（v3.1.0）与仍存局限
- ✅ **已解决 — 混合提交收集期 `ImportError` 遮蔽（`typer_1edb5992`）**：已上线 `diff_kind=MIXED` + `HEAD_COLLECTION_MASKED`（判 `WEAK_ORACLE` 并提示内移 `import`）、`OLD` 伪失败非短路与修改文件优先轮询变异。
- ✅ **已解决 — `analyze_repo_diff` 重复 `git` 子进程开销**：已合并为单次 `status --porcelain=v2` + `cat-file --batch` + 双层 LRU 缓存，Turn-2 `git` 调用降至 `1` 次（`708–988 ms → 121–132 ms`）。
- ✅ **已解决 — `DaemonPool` 常驻空闲回收与 `init` 边界**：默认 `600s` 空闲 TTL、`init_setup` 拒覆畸形 `.mcp.json` 与 worktree hook 路径兼容、CI 升级至 Node 24。
- **仍存局限**：① 本机 Windows 单次 `git.exe` 启动物理下限约 `69–110 ms`，且大测试文件（含重插件 venv）的 `perform_collect` 仍主导端到端 Turn-2 耗时（`377–679 ms`）；② 无交互盲写场景下 `deepseek-chat` 的生成上限与 `rep=1` 采样方差见 [`docs/BENCHMARK.md`](docs/BENCHMARK.md) §14.6。

### v3.4 大规模统计显著性研究（`N=200` 有效 / `N=215` 总计，11 开源仓库）

完整数据与分仓库分层分析见 [`docs/BENCHMARK.md`](docs/BENCHMARK.md) §16（总 API 花费 `$2.3883` / 约 ¥17.43 RMB 未缓存上界，严控在 ¥20 预算内）：

- **`A_VANILLA` → `A` → `A_HEAD` → `C2 (v3.4)`**（`N=200` 有效开源修复，10 仓库）：**`72.0% → 77.5% → 81.0% → 82.0%`**。
- **显著超越基线**：`A_VANILLA vs C2` **`+10.0pp`（27 胜 / 7 负），双侧精确 McNemar `p = 0.00082`**；仅对比**纯验证器净收益** `A vs C2` 亦达 **`+4.5pp`（12 胜 / 3 负），`p = 0.03516 < 0.05`**。
- **更快更省**：`C2` 工具耗时 P50 **`833 ms`**（较 `A_HEAD` 快 **`3.03×`**），端到端墙钟 P50 **`7,202 ms`**（四臂最快），`t1_new_failed` 修复率 **`71.8%`**（`A_VANILLA` `61.9%` / `A` `67.1%`），`t1_weak_oracle` 救回率 **`20.0%`**（`A`/`A_VANILLA` 均为 `0%`）。
- **诚实边界**：`pytest`-native 8 仓单调提升（`70.3% → 83.1%`）；`unittest.TestCase` 风格仓库（`cachetools`、`more-itertools`）下微切片样例含 `self.` 会诱导误写，需后续对 `TestCase` 风格做适配。

---

## 文档索引

- **基准评测与消融报告（含 v1/v2 历史归档与 v3.0 公平四臂实测）**：[`docs/BENCHMARK.md`](docs/BENCHMARK.md)
- **v2.0 历史架构规格书**：[`docs/V2_RFC.md`](docs/V2_RFC.md)
- **架构决策记录（移除内置 LLM 自愈框架）**：[`docs/adr/001-remove-internal-healer.md`](docs/adr/001-remove-internal-healer.md)
