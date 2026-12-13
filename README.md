# DiffGuard

> **Diff-Aware Precision Testing & Agentic Mutation-Gated CI Engine**  
> 代码变更驱动的精准选测、断网沙箱受控 AI 自愈、Diff 级增量变异门禁与轻量质量看板

[![GitHub Actions](https://img.shields.io/badge/CI-GitHub%20Actions-2088FF?logo=githubactions&logoColor=white)](.github/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Checked with mypy & ruff](https://img.shields.io/badge/Quality-ruff%20%2B%20mypy-46C175)](pyproject.toml)

---

## 为什么做 DiffGuard？

传统 CI 面临三个高频痛点：**每次改几行代码都要跑全仓测试**、**AI 盲目生成单测常出现幻觉甚至篡改断言凑绿灯**、**只盯行覆盖率容易被无断言水单测刷高指标**。  
DiffGuard 围绕 **PR Diff** 构建了一套闭环质量门禁流水线：只跑受影响测试、在完全断网沙箱内做受控自愈、再用 Diff 级增量变异测试校验断言真实有效性。

```mermaid
flowchart LR
    A["Git Diff (AST 符号定位)"] --> B["动静融合 RTS 选测"]
    B --> C["增量覆盖率 + AST 分层上下文"]
    C --> D["断网 Docker 沙箱 + 受控自愈 FSM"]
    D --> E["Diff 级 11 类 AST 变异 + 反 Flaky"]
    E --> F["风险分级门禁 + SQLite/FastAPI 看板"]
```

---

## 实景效果：云端 PR 审查 & V2.0 独立看板

### 1. GitHub PR 云端自动审查
以下为 [PR #1](https://github.com/wanglijie050108/diffguard/pull/1) 真实触发 GitHub Actions 云端流水线的机器人报告截图：全仓 59 条测试仅选测 **1 条（缩减 98.3%）**，由 DeepSeek 自动补齐漏测分支，仅花费 **`$0.0006`** 将增量行/分支覆盖率与变异得分全部拉满至 **`100.0%`（20/20 击杀）**，同时导出 `ai_tests.patch` 供一键应用：

![DiffGuard GitHub PR Quality Gate Report](docs/assets/pr-gate-report.png)

### 2. V2.0 本地/团队独立质量控制台（`diffguard serve`）
以下为本地运行 `diffguard serve` 后的暗黑看板实景截图：聚合 KPI 指标、历史流水线列表、**`Download ai_tests.patch` 一键下载补丁**，以及 `Agent FSM Trace` 完整可观测轨迹（真实记录了 `deepseek-chat` 初稿误判 → `deepseek-reasoner` 差分鉴谎 `ORACLE_DISMISSED` → `REGENERATE_AFTER_DISMISS` 全新重生成并 `ACCEPTED` 通过的过程）：

![DiffGuard V2.0 Web Console](docs/assets/dashboard-console.png)

---

## 核心能力与 V1.0 ~ V2.0 演进亮点

1. **Diff 解析与符号定位 (`diff_engine/`)**
   - 通过 `git diff --unified=0` + `unidiff` + Python `ast` 精确提取新增/修改行号与所属函数/方法/类区间。
2. **Import 作用域感知的动静融合 RTS (`impact/`)**
   - **动态主干**：基于 `coverage.py` 官方 API（`--cov-context=test`）构建行到测试反向映射。
   - **静态超集补充**：`tree-sitter-python` + `NetworkX` 解析导入表、`conftest.py` 夹具及 `self./cls.` 作用域，过滤内置容器方法噪音后通过有界反向 BFS 捕获新增代码调用方。
   - **三条安全全量兜底**：命中高危配置（`conftest.py`、`pyproject.toml`、顶层 `__init__.py` 等）、修改模块顶层语句、或索引失效/超期自动回退全量。
3. **上下文工程与异步/外部 I-O 自动 Mock (`context/`)**
   - `40% P0 / 35% P1 / 25% P2` Token 预算分层注入：单文件 Diff + 所属类 `__init__` 骨架、跨文件入参/返回值数据模型、仓库夹具定义与防重名生成路径。
   - 自动扫描 `async/await` 与外部 I/O 库（`httpx`、`requests`、`sqlalchemy`、`redis`、`socket` 等），通过 `StyleMiner` 识别 `@pytest.mark.anyio` / `@pytest.mark.asyncio` 与 Mock 惯用法（如 `httpx.MockTransport`、`AsyncMock`、`aioresponses`），在断网约束下强制使用内存替身。
4. **分层断网 Docker 沙箱与受控自愈 FSM (`sandbox/` & `agent/`)**
   - **安全隔离 + 分层缓存**：构建阶段按依赖指纹缓存 `diffguard-env:<hash12>`，执行期严格 `network_disabled=True`、只读挂载与非 root 用户；`_WorkspacePool` + `_OverlayUndoLog` 复用工作区，超强杀后自动重建；无 Docker 时自动降级隔离本地 `LocalSandboxRunner`。
   - **差分 Test Oracle 鉴谎**：遇到 `AssertionError` 严禁 AI 自动改断言；先针对 `base_ref` 差分重放（Base 过而 Head 挂 → 实锤回归直接 `FAIL`；Base 同挂 → 结合 Tier-2 置信度执行 `ORACLE_DISMISSED` 并允许最多 `1` 次 `REGENERATE_AFTER_DISMISS` 全新重生成）。
   - **分级路由与预算熔断**：Tier-1 处理初稿与首轮环境/异步/Mock 修复，Tier-2 攻坚疑难修复、Oracle 研判与边界变异补强，硬上限 `$max_cost_usd_per_pr` 兜底。
5. **11 类 AST 变异引擎、安全补强与分级门禁 (`mutation/` & `pipeline/`)**
   - **11 类 Diff 级单点 AST 算子**：7 类 V1 核心算子 + `NumberOffset`（含 `bool` 排除）、`ExceptionSwallow`、`MemberBreakSkip` 及成员删减算子 `CollectionMembershipDrop`（狙击 `in / not in` 集合元素改动）。
   - **无注释等价过滤 + 透明人工核验**：自动跳过 Docstring、`logger`/`print`、类型注解、`__repr__`/`__str__`，以及 `else: assert False` / `assert_never` / `AssertionError` / `NotImplementedError` 不可达分支的 `ToTrue` 假雷；支持 AI 汇报 `equivalent_mutants` 证明并在报告独立展示（绝不自动免除扣分）。
   - **安全补强与风险分级门禁**：已达 `PASS` 后的变异补强实行“只增不减”策略，失败草稿绝不反噬降级原 `PASS`；支持 `critical_path_patterns` 为高危核心目录自动抬高覆盖率与变异门槛；所有 AI 测试均须通过 3 轮 `pytest-randomly` 乱序防 Flaky 门禁。
6. **V2.0 轻量平台与 GitHub Webhook (`server/` & `cli/`)**
   - `diffguard run` 自动将运行指标、Agent 轨迹、变异体结果及补丁内容落盘至本地 SQLite WAL；
   - `diffguard serve` 一键启动 **FastAPI + OpenAPI `/docs` + 零外部依赖网页看板（含 Git 仓库防呆校验与 `ai_tests.patch` 一键下载）+ HMAC-SHA256 校验的 GitHub PR Webhook**。

---

## 真实基准与双开源靶场实测数据

以下数据 100% 来自真机离线 Docker（`network_disabled=True`）与真实 DeepSeek API 运行日志，完整实验过程与诚实短板复盘见 [`docs/BENCHMARK.md`](docs/BENCHMARK.md)：

| 实验项目 | 核心实测结果 |
| :--- | :--- |
| **分层镜像缓存与启动提速** | 带第三方依赖 `six` 项目热缓存启动 **`298ms`（提速 26.9x）**；`pallets/click` 热缓存 **`295ms`（提速 17.0x）** |
| **工作区复用池 I/O 优化 (`_WorkspacePool`)** | `click` 16 次并发沙箱整库拷贝从 `16 次 (2,864 文件)` 降至 **`4 次 (716 文件，-75%)`**，I/O 耗时降低 **`4.46x`** (`3,469ms -> 777ms`) |
| **Import 作用域 Call Graph 降噪 (`click`)** | 全仓静态边从 `9,699` 精简至 **`6,292`（-35.13%）**，`BytesIOCopy.flush` 误选从 `464` 降至 **`9`（-98.1%）** |
| **第一靶场 `pallets/click` V1.1 消融（5 历史提交）** | G1+G2 误报 Oracle-Lock 拦截从 `3 次` **清零为 `0 次`**；G2 通过率从 `60.0%` 升至 **`80.0%`**；`9016a2b6` 成本直降 **`77%~78%`** |
| **第二异步异构靶场 `encode/httpx`（5 历史提交）** | 平均 RTS 缩减 **`82.7%`**（最高 **`99.9%`**，`1/1,404`）；增量行覆盖均值 **`76.7% -> 100.0%`**；变异得分均值 **`76.0% -> 89.3%`**；G1/G2 **`0 FAIL`**（G1 总成本仅 **`$0.0016`**） |

---

## 5 分钟快速接入

### 方式 A：其他 GitHub 仓库一键接入 PR 自动审查

在目标仓库新建 `.github/workflows/diffguard.yml`（仓库默认从 GitHub 直装最新 `diffguard`，无需预先发布 PyPI）：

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
      src_dir: "src"
      sandbox_mode: "local"
      sandbox_timeout_sec: "120"
      max_mutants: "20"
      budget_usd: "0.30"
      # 可选：为高危路径自动提高门禁标准
      # critical_path_patterns: '["src/pay/*", "src/auth/*"]'
    secrets:
      DIFFGUARD_LLM_API_KEY: ${{ secrets.DIFFGUARD_LLM_API_KEY }}
      DIFFGUARD_LLM_BASE_URL: ${{ secrets.DIFFGUARD_LLM_BASE_URL }}
      DIFFGUARD_TIER1_MODEL: ${{ secrets.DIFFGUARD_TIER1_MODEL }}
      DIFFGUARD_TIER2_MODEL: ${{ secrets.DIFFGUARD_TIER2_MODEL }}
```

> 若未配置 `DIFFGUARD_LLM_API_KEY`，工作流会自动切换 `--no-ai` 模式，零成本运行精准选测与增量变异门禁。

### 方式 B：本地 CLI 完整工作流 + V2.0 Web 看板

```powershell
# 安装依赖
uv sync --dev

# 1. 建立静态调用图 + 动态覆盖映射索引
uv run --no-sync diffguard index --repo . --src-dir src/diffguard --test-cmd "pytest"

# 2. 仅执行精准回归测试筛选
uv run --no-sync diffguard select --repo . --base HEAD~1 --head HEAD --output selected.json

# 3. 执行完整门禁流水线（不调大模型时加 --no-ai；结果自动写入 .diffguard/diffguard.db）
uv run --no-sync diffguard run --repo . --base HEAD~1 --head HEAD --report-out report.md --export-patch ai_tests.patch

# 4. 启动 V2.0 FastAPI 看板与 GitHub Webhook 服务
uv run --no-sync diffguard serve --host 127.0.0.1 --port 8000
```

启动 `diffguard serve` 后访问：
- 质量门禁可视化看板：`http://127.0.0.1:8000/`
- OpenAPI 交互文档：`http://127.0.0.1:8000/docs`
- Webhook 接入端点：`POST http://<host>:8000/api/v1/webhooks/github`（配置 `DIFFGUARD_GITHUB_WEBHOOK_SECRET` 后自动启用 HMAC-SHA256 验签）

---

## 文档与学习参考

- **架构决策记录（ADR-001 ~ ADR-009）**：[`docs/ADR.md`](docs/ADR.md)
- **双靶场基准与消融实验报告**：[`docs/BENCHMARK.md`](docs/BENCHMARK.md)
- **分支对照学习**：
  - `main` 分支：完整 V1.3 + V2.0 工程实现
  - `practice` 分支：保留手敲练习版本用于逐模块对照学习（`git diff practice..main -- src/`）
