# DiffGuard v3.5.1

> **Deterministic, Low-Token `HEAD` Counterfactual Test Verifier for Python Coding Agents**
> 面向 Claude Code / Cursor / Antigravity 的极速、低 Token、纯确定性 Python Diff 验证内核（**0 内置 LLM、0 Docker 依赖、原生 Windows + Linux/macOS、仅 1 个运行时依赖 `mcp>=1.9.0`**）

[![Release](https://img.shields.io/badge/Release-v3.5.1-0969DA)](pyproject.toml)
[![GitHub Actions](https://img.shields.io/badge/CI-GitHub%20Actions-2088FF?logo=githubactions&logoColor=white)](.github/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Checked with mypy & ruff](https://img.shields.io/badge/Quality-ruff%20%2B%20mypy-46C175)](pyproject.toml)

---

## 独立盲测主结果：`frozen80`（`N=80`，8 个 OSS 仓库，无 CRN）

完整配置、分仓/分 Tier 明细、Limitations 与历史演进附录见 [`docs/BENCHMARK.md`](docs/BENCHMARK.md) 第 17 节。

- **冻结版本与配置**：Commit `a04e9687` · `deepseek-chat (temp=0.0, max_turns=3)` · 全程 `--independent-turn1`（无共享 Turn-1）· `320/320` 干净运行 `0` 异常
- **数据集**：`tasks_v3_frozen80.json`（`validators=15, marshmallow=13, werkzeug=13, wtforms=10, attrs=8, python-dotenv=8, httpx=7, structlog=6`；Tier `A=33 / B=16 / C=31`；新仓 65 题与全部 200 道历史非 `validators` 题 **0 SHA 重叠**）

| 臂 | Caught / N | 捕获率 | Wilson 95% CI | 工具 P50 | 门禁 P50 | 墙钟 P50 | 均值 Token | 首轮未捕获救回率 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `A_VANILLA`（raw diff + pytest） | `55/80` | `68.75%` | `[57.93%, 77.85%]` | `2,744 ms` | `0 ms` | `16.73s` | `3,756` | `25/50 (50.0%)` |
| `A`（AST slice + pytest） | `59/80` | `73.75%` | `[63.18%, 82.14%]` | `2,676 ms` | `0 ms` | `17.51s` | `3,630` | `26/47 (55.3%)` |
| `A_HEAD`（AST slice + pytest + HEAD） | `60/80` | `75.00%` | `[64.52%, 83.19%]` | `5,512 ms` | `2,375 ms` | `20.16s` | `4,531` | `33/53 (62.3%)` |
| **`C2`（DiffGuard v3.5.0）** | **`66/80`** | **`82.50%`** | **`[72.74%, 89.28%]`** | **`2,914 ms`** | **`1,270 ms`** | **`17.55s`** | **`4,300`** | **`37/51 (72.5%)`** |

- **双侧精确 McNemar**：`A_VANILLA vs C2` **`+13.75pp`（13:2，`p = 0.0074`）** 统计显著；`A vs C2` **`+8.75pp`（9:2，`p = 0.0654`）**；`A_HEAD vs C2` **`+7.50pp`（8:2，`p = 0.1094`）**。
- **帕累托效率优势（对比 `A_HEAD`）**：工具 P50 快 **`1.89×`**（`2,914 vs 5,512 ms`），门禁 P50 快 **`1.87×`**（`1,270 vs 2,375 ms`），墙钟 P50 快 **`2.6s`**（`17.55s vs 20.16s`），平均 Token 更省（`4,300 vs 4,531`）。
- **纠偏漏斗**：`t1_new_failed` 为 `33/44 (75.0%)`；`t1_weak_oracle` 为 **`4/7 (57.1%)`**（对比 `A_HEAD 2/9 = 22.2%`，原生 pytest `0%`）。
- **跨仓与 Tier 表现**：8 个仓库中 `C2` 在 **7** 个取得第一或并列第一（突出：`wtforms 90% vs 60%`、`python-dotenv 100% vs 75%`、`Tier C 77.4% vs 64.5%`）。
- **诚实方法学边界**：`A vs C2 (p=0.0654)` 与 `A_HEAD vs C2 (p=0.1094)` 受限于 `N=80` 下仅 10–11 道分歧题的统计功效，未夸称为 `p < 0.05`；全部评测基于单模型 `deepseek-chat (temp=0.0)`。详见 [`docs/BENCHMARK.md`](docs/BENCHMARK.md) §17.4。

### v3.5.1 更新亮点（缺陷修复 + Tier C 并行提速 + `capsys` 兼容）

基于 `frozen80` 事后 0-LLM 复盘（[`docs/FAILURE_ANALYSIS_V35.md`](docs/FAILURE_ANALYSIS_V35.md)）完成 5 项高杠杆修复（完整数据见 [`docs/BENCHMARK.md`](docs/BENCHMARK.md) §18）：

- **修复 4 项内核/诊断缺陷**：`DG-OPEN-01` 剥离 `at 0x...>` 内存地址消除闭包 `DIFF_NOT_ASSERTED` 误报；`DG-OPEN-02` 堵住 `MIXED` diff 下缺失新增 helper 的假 `PASS`（`MIXED_DIFF_MODIFIED_NOT_CAUGHT`）；`DG-OPEN-03` 为 `Failed: DID NOT RAISE` 补充实际返回值 `returned=` 快照及局部 mock 的 `EXPECTED_ATTRS`；`DG-OPEN-05` 将 `-p no:capture` 改为 `-s`，恢复 `capsys` / `capfd` fixture 兼容。
- **Tier C 并行提速（`DG-OPEN-04`）**：`NEW`+`OLD` 并行（提前失败取消 `OLD`）、Standby 热备支持单次 `cold_once` 复用、`mut_1..3` + `trace` 并行、`UNREACHED` 时剔除无意义变异体，并增加独立 `--basetemp`。空载 0-LLM 单轮复现提速 **`2.72×–5.13×`**。
- **全新 4 仓独立盲测复验（`N=39`，与 `frozen80` 严格隔离）**：`pyjwt=12, sqlparse=12, tomlkit=12, idna=3`，`deepseek-chat (temp=0.0, --independent-turn1)`，`78/78` 干净运行：
  - **速度**：工具 P50 **`1,435 ms` vs `3,374 ms`（`2.35×` 快于 `A_HEAD`）**、工具 P95 **`3,524 ms` vs `5,852 ms`（`1.66×`）**、墙钟 P50 快 **`2.03s`**（`11.49s` vs `13.52s`）。
  - **准确率（诚实口径）**：`C2 32/39 (82.05%)` vs `A_HEAD 31/39 (79.49%)`（`+2.56pp`，`3:2`，双侧精确 McNemar `p = 1.0000`，样本量小未达显著）；Turn 2–3 综合救回率 `23/30 (76.7%)` vs `18/26 (69.2%)`。

---

## 核心架构（v3.5.1）

DiffGuard 采用 **JiTTest / Catching Tests（`HEAD` 反事实差分对拍）** 路线：用工作区新增测试同时运行当前代码（`NEW`）与 `HEAD` 旧版代码（`OLD`），确认测试在 `NEW` 通过且在 `OLD` 的 `call` 阶段真实失败，并叠加伪失败护栏与 Tier-1 边界变异兜底。

### 单仓双层架构（Progressive Tool Exposure）

1. **Layer 1（默认核心，`diffguard mcp`）**：仅暴露 **1 个工具 `diffguard_verify`**（紧凑 JSON Schema **`256` 字符**）。
   - **单次 `git` 快照 + 双层 LRU 缓存**：`git status --porcelain=v2 -z` + 批量 `git cat-file --batch` + 首尾裁剪 `SequenceMatcher(autojunk=False)`，Turn-2 仅改测试时 `git` 调用降至 **`1` 次**。
   - **中性 Standby 热进程池 + 三层安全切换**（原生 Windows + POSIX，**无 `os.fork()`**）：
     - **Tier A**：纯函数/方法体改动 → `fn.__code__` 原地热替换；
     - **Tier B**：涉及新增方法、`@cached_property`、`super()`、默认参数或装饰器 → 局部切片编译 + `setattr` / `__class__` 闭包重绑；
     - **Tier C（`COLD_ISOLATED`）**：模块顶层逻辑、元类/`__slots__`、带装饰器顶层函数，以及 `pluggy`/`pytest`/`_pytest` 宿主运行时包 → 临时影子目录 + `_ShadowMetaPathFinder`（兼容带 `src/__init__.py` 的 `src`-layout 仓库），**零覆写用户工作区**。
   - **自适应反馈信封（v3.5.0）**：`PASS` 严格保持极简单行 Delta DSL 与零额外开销；仅 `FAIL` / `WEAK_ORACLE` / `WARN` 输出紧凑多行结构化诊断（保留多行 `AssertionError` 差分缩进、非断言失败帧 locals、带 `loc` 的次要失败、多行 `if`/`while` 守卫运行时快照、浅层可变状态差分 `DIFF_STATE_NOT_ASSERTED`、Tier C 存活变异体对比及 `@property`/`@dataclass`/`with pytest.raises` 修复上下文）。
   - **确定性隔离与防假放行**：`_DontReadFromInput` 阻塞 stdin、`_CaptureBuf` 提供 `.buffer` 字节属性、pytest 9.x `_pending_conftests` 重入队、`_reset_asyncio_event_loop_if_loaded()` 防 `asyncio.run()` 污染 `get_event_loop()`、以及 `NO_ASSERTION` / `SIGNATURE_OR_SYMBOL_ABSENT_ON_HEAD` / `HEAD_COLLECTION_MASKED` 伪失败护栏。
2. **Layer 2（按需启用，Opt-in）**：纯静态 AST Micro-Slicer（`diffguard slice` / `diffguard mcp --with-context`），v3.5.0 自动检测测试风格（`pytest` / `unittest` / `mixed`），优先保留目标包与测试框架导入，杜绝在 `unittest.TestCase` 仓库产出孤立 `self.` 引用。

---

## 关键工程指标（v3.5.1）

| 指标 | v3.0.0 | v3.1.0 | v3.5.0 | **v3.5.1** |
| :--- | :---: | :---: | :---: | :---: |
| 运行时依赖（`pyproject.toml`） | `1` 个 | `1` 个 | `1` 个 | **`1` 个**（仅 `mcp>=1.9.0`） |
| 默认 MCP Tool Schema | `256c` | `256c` | `256c` | **`256c`**（`< 300c`，单工具 `diffguard_verify`） |
| 跨平台支持 / `os.fork()` | 原生 Win + POSIX / 无 | 原生 Win + POSIX / 无 | 原生 Win + POSIX / 无 | **原生 Win + POSIX / 无** |
| 单测与集成测试 | `25 passed` | `48 passed` | `80 passed` | **`89 passed`**（`ruff` + `mypy --strict` 零错误） |
| `src/diffguard/` 源码行数 | `4,669` LOC | `4,999` LOC | `6,742` LOC | `7,129` LOC（14 模块） |

---

## 快速上手

```bash
# 1. 初始化 Coding Agent 配置与可选 pre-push 钩子
diffguard init --pre-push

# 2. 对未提交改动执行 JiTTest 差分对拍验证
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
| `diffguard verify` | 主力验证命令：执行 `NEW + HEAD` 差分对拍、伪失败护栏与 Tier-1 边界变异 |
| `diffguard slice` | Layer 2 按需 CLI：输出外层变更函数、1-hop 签名与风格安全的纯静态 AST 微切片 |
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

## 生态定位对比

| 工具 / 路线 | 核心职责 | 与 DiffGuard 的边界 |
| :--- | :--- | :--- |
| **`pytest-testmon`** | 基于覆盖率依赖的增量测试选择（RTS） | 解决“跑哪些已有测试”；DiffGuard 聚焦“**新写的测试是否真能区分 `NEW` 与 `HEAD` 行为差异**” |
| **`diff-cover`** | 报告 diff 变更行的行/分支覆盖率 | 高覆盖不等于强断言（弱测试可 100% 覆盖仍通过 `HEAD`）；两者职责互补 |
| **`mutmut` v3** | 全量/模块级深度变异测试框架（依赖 `fork`） | 适合 CI 深度断言审计；DiffGuard 面向 **Windows+POSIX 原生回合内热态验证** |
| **`rpytest`** | 常驻守护进程加速 `pytest` 执行 | 聚焦通用测试加速；DiffGuard 在热进程之上叠加 **Tier A/B/C 代码热替换、`HEAD` 对拍与伪失败拦截** |
| **Meta JiTTest / ACH** | 论文级差分测试（JiTTest）与 LLM 语义故障生成（ACH） | DiffGuard 属 **0-LLM 工程化 JiTTest/Catching Tests** 路线，主打 **`256c` 单工具 MCP** |

---

## 文档索引

- **独立盲测 `frozen80` 报告、`v3.5.1` 复验、Limitations 与历史归档（v1–v3.4）**：[`docs/BENCHMARK.md`](docs/BENCHMARK.md)
- **`v3.5.0` `frozen80` 事后失败归因与跨版本缺陷档案**：[`docs/FAILURE_ANALYSIS_V35.md`](docs/FAILURE_ANALYSIS_V35.md)
- **v2.0 历史架构规格书**：[`docs/V2_RFC.md`](docs/V2_RFC.md)
- **架构决策记录（移除内置 LLM 自愈框架）**：[`docs/adr/001-remove-internal-healer.md`](docs/adr/001-remove-internal-healer.md)
