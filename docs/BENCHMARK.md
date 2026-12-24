# DiffGuard Benchmark & Ablation Report

本文档记录 `DiffGuard` 在真实开源靶场仓库 **`pallets/click`** 上的实测基准数据（所有数据均直接由 [run_ablation.py](../benchmarks/run_ablation.py) 与 [verify_llm_live.py](../scripts/verify_llm_live.py) 实测采集，落盘于 `benchmarks/results/rts_click.json` 与 `benchmarks/results/ablation_click.json`，无任何人工编造或外推数值）。

---

## 1. 测试环境与复现命令

- **操作系统 / 运行时**: Windows + Python 3.12 (`uv` 虚拟环境)
- **靶场仓库**: `pallets/click`（纯 Python、含 2,687~2,728 条活跃 `pytest` 用例及大量 `@pytest.mark.parametrize` 参数化组合）
- **沙箱模式**:
  - `pallets/click` 8 提交 RTS/变异基线跑分：`LocalSandboxRunner`（隔离临时工作区 + 独立 `PYTHONPATH`）
  - Docker 安全沙箱真机验收：`DockerSandboxRunner`（Docker Engine `29.10.1` / WSL2 + `diffguard-sandbox:latest`）
- **复现命令**:
  ```powershell
  uv run python benchmarks/run_ablation.py `
    --repo benchmarks/repos/click `
    --src-dir src/click `
    --mode rts `
    --limit 8 `
    --max-mutants 12 `
    --output benchmarks/results/rts_click.json
  ```

---

## 2. `pallets/click` 真实历史提交 RTS 与增量变异实测（8 个提交，无 LLM 调用）

### 2.1 全量 vs 纯静态 RTS vs 动静融合 RTS 对比表

| Commit | 提交摘要 | 仓库总用例数 | 纯静态 BFS 选中 (缩减率) | 动静融合 RTS 选中 (缩减率) | 全量兜底触发 & 原因 | 全量耗时 (ms) | RTS 耗时 (ms) | RTS 通过 |
| :--- | :--- | ---: | ---: | ---: | :--- | ---: | ---: | :---: |
| `b55b5e23` | Remove more deprecated functionality | 2,720 | 0 (100.0%) | 2,720 (0.0%) | **Yes** (`docs/conf.py` 模块顶层代码变更) | 10,966 | 10,966 | ✅ |
| `4b302e62` | Remove BaseCommand, MultiCommand... | 2,728 | 0 (100.0%) | 2,728 (0.0%) | **Yes** (`src/click/__init__.py` 高危顶层包入口) | 11,343 | 11,343 | ✅ |
| `7a81527c` | Apply patches, add tests, fix typos... | 2,688 | 431 (84.0%) | 2,688 (0.0%) | **Yes** (`src/click/_utils.py` 模块顶层代码变更) | 11,339 | 11,339 | ✅ |
| `1ef22c0d` | Move methods to invocation order. | 2,688 | 93 (96.5%) | **1,433 (46.7%)** | No | 10,321 | **8,214** | ✅ |
| `0ba0f958` | Factor into `_scan_tokens`. | 2,688 | 439 (83.7%) | **1,459 (45.7%)** | No | 11,044 | **8,283** | ✅ |
| `4e32cda7` | Use dataclass for tables. | 2,688 | 380 (85.9%) | **1,346 (49.9%)** | No | 10,673 | **8,361** | ✅ |
| `0fde8db3` | Factor out `assign_args`. | 2,687 | 439 (83.7%) | **1,459 (45.7%)** | No | 6,902 | **4,997** | ✅ |
| `c12397bc` | Convert `_build_opt_tables` to static method. | 2,687 | 11 (99.6%) | **20 (99.3%)** | No | 6,801 | **1,448** | ✅ |

**核心观察结论**：
1. **为什么必须做“动静融合”而不能只靠 `tree-sitter` 静态调用图？**
   在 `1ef22c0d`（修改 `src/click/core.py`）中，纯静态调用图仅找到 `93` 条测试，漏掉了大量通过实例属性派发/上下文对象间接触发的核心解析用例；而叠加 `coverage.py` 动态行级索引后精准扩展到 `1,433` 条（缩减 `46.7%`），全部通过无遗漏。
2. **局部重构的高收益场景**：
   在 `c12397bc`（方法静态化改造）中，融合 RTS 仅选中 **20 / 2,687 条测试（缩减率 `99.26%`）**，单次测试耗时从 `6,801ms` 降至 `1,448ms`（提速 **`78.7%`**）。
3. **三条高危兜底规则准确生效**：
   `b55b5e23`（修改 `docs/conf.py` 顶层）、`4b302e62`（修改 `src/click/__init__.py`）、`7a81527c`（修改 `_utils.py` 顶层全局代码）均如期触发全量回退（`fallback_full_run=True`），守住召回底线。

---

### 2.2 Diff 级增量 AST 变异测试实测（V1 7 类核心算子，每提交上限 12 个变异体）

| Commit | 生成变异体 | Killed | Timeout Killed | Survived | 等价/噪音跳过 | 变异得分 (Score) | 耗时 (ms) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `7a81527c` | 12 | 11 | 0 | 1 | 2 | **91.67%** | 37,049 |
| `1ef22c0d` | 12 | 10 | 0 | 2 | 1 | **83.33%** | 33,771 |
| `0ba0f958` | 12 | 10 | 1 | 1 | 1 | **91.67%** | 57,405 |
| `4e32cda7` | 11 | 11 | 0 | 0 | 1 | **100.00%** | 21,716 |
| `0fde8db3` | 12 | 11 | 0 | 1 | 1 | **91.67%** | 19,238 |
| **合计 (5 个含可执行变更提交)** | **59** | **53** | **1** | **5** | **6** | **91.53%** | **169,179** |

**在 `pallets/click` 中真实检出的 5 个幸存变异体（断言盲区样本）**：
1. `7a81527c` — `src/click/core.py:2799` `[BranchConstantFlip_ToTrue]`  
   ``if 'consume_value' in cls.__dict__:`` → ``if True:``
2. `1ef22c0d` — `src/click/core.py:1487` `[BoolOpInvert_AndToOr]`  
   ``param.is_bool_flag and param.secondary_opts`` → ``param.is_bool_flag or param.secondary_opts``
3. `1ef22c0d` — `src/click/core.py:1487` `[BranchConstantFlip_ToTrue]`  
   ``if param.is_bool_flag and param.secondary_opts:`` → ``if True:``
4. `0ba0f958` — `src/click/core.py:1674` `[BoolOpInvert_AndToOr]`  
   ``looking_opt is not None and looking_opt_name is not None`` → ``looking_opt is not None or looking_opt_name is not None``
5. `0fde8db3` — `src/click/core.py:1661` `[BoundaryCompareSwap_GtToGtE]`  
   ``p.nargs > 0`` → ``p.nargs >= 0``（未显式区分 `p.nargs == 0` 边界）

> 注：`b55b5e23` 与 `4b302e62` 主要删除废弃代码（无新增可执行 AST 行），`c12397bc` 仅调整 `@staticmethod` 装饰器签名，故未生成新增行变异体。

---

## 3. 真实开源仓库联调踩坑与工程修复记录

将 `DiffGuard` 直接指向 `pallets/click` 实跑时暴露并修复了以下 4 个典型真实工程边界问题（均已补充单测回归）：
1. **标准库名冲突遮蔽 (`src/click/types.py`)**：此前 `PYTHONPATH` 将 `src/click` 注入路径，导致 Python 启动加载 `site` -> `functools` -> `types` 时误导入 `click/types.py` 崩溃；已修正为仅前置仓库顶层 `src/` 与根目录。
2. **宿主 `.venv` pytest 插件污染外部仓库**：`pallets/click` 在 `pyproject.toml` 中开启了 `filterwarnings = ["error"]`，会被 `DiffGuard` 环境中安装的 `pytest-asyncio` 弃用警告与 `pytest-randomly` 乱序打断；已在基线/索引/变异沙箱命令中默认附加 `-p no:randomly -W ignore::pytest.PytestDeprecationWarning`（仅 `FlakyGuard` 显式启用 `-p randomly`）。
3. **带竖线 `|` 的参数化用例 ID 截断**：`click` 包含 `test_choice_usage_rendering[choices4-[TEXT|INTEGER]]`，`coverage.py` 记录的上下文为 `...|[TEXT|INTEGER]]|run`，原 `split("|", 1)` 错误截断导致 `pytest` 报 `exit_code=4 (ERROR: not found)`；已修复为 `rsplit("|", 1)` 仅剥离末尾阶段后缀 `|run`/`|setup`/`|teardown`。
4. **Windows 命令行 32KB 上限与 `pytest` 退出码误判**：选中上千条参数化用例时通过 `@targets.txt` 参数文件传递绕开 `WinError 206`，并在 `MutantRunner` 中禁止将 `pytest` 退出码 `4/5`（参数未命中/无用例运行）误算为 `KILLED`。

---

## 4. 真实 Docker 安全沙箱真机验收结果（Docker Engine `29.10.1` / WSL2）

通过 [verify_docker_sandbox.py](../scripts/verify_docker_sandbox.py) 构建 [Dockerfile.sandbox](../Dockerfile.sandbox)（镜像 `diffguard-sandbox:latest`，基于 `python:3.12-slim`，非 root `1000:1000`）并对 `DockerSandboxRunner` 进行了真机验证：

| 验证项 | 验证内容 | 实测结果 |
| :--- | :--- | :---: |
| **1. 容器内正常测试执行** | 预热休眠容器 + `docker exec` 执行 `pytest`（覆盖率采集） | ✅ 通过 (`1,146ms` / `1,154ms`) |
| **2. 只读挂载防篡改** | 宿主机源码挂载至 `/workspace:ro`，容器内尝试写入文件触发 `OSError` | ✅ 通过 |
| **3. 网络隔离 (`network_disabled=True`)** | 容器内尝试 `socket.create_connection(('1.1.1.1', 80))` 被内核网络命名空间阻断 | ✅ 通过 |
| **4. 硬超时强杀与容器自愈** | 执行 `time.sleep(10)` 配合 `timeout_sec=2`，`container.kill()` 触发 `exit_code=137`，引擎准确识别 `timed_out=True` 并回收重建 | ✅ 通过 |
| **5. 跨系统覆盖率与并发变异** | Linux 容器内生成的 `.coverage` 回传 Windows 宿主机计算增量覆盖率（`66.7%`，精确指出第 3 行未覆盖）及并发变异（2 killed, 3 survived） | ✅ 通过 |
| **6. 容器残留检查** | `docker ps -a --filter ancestor=diffguard-sandbox:latest` | ✅ 0 个残留容器 |

> **真实联调修复记录**：初跑 Check 4 时发现 `docker-py` 在 `container.kill()` 后 `exec_run` 会返回 `exit_code=137` 而非抛出异常，导致 `timed_out` 未置 `True` 且容器退出；已在 [runner.py](../src/diffguard/sandbox/runner.py) 中补充 `threading.Event` 超时标记、容器锁与强杀后自动移除重建逻辑，并新增单测回归。

---

## 5. 真实大模型端到端联调与 G0 vs G1 vs G2 消融实验

### 5.1 单次真实大模型 + Docker 沙箱全链路联调

通过 [verify_llm_live.py](../scripts/verify_llm_live.py) 连接真实大模型（`tier1=deepseek-chat`、`tier2=deepseek-reasoner`）及 Docker 安全沙箱（`sandbox_mode="auto"` -> `diffguard-sandbox:latest`）验证完整 PR 门禁流程：

```powershell
uv run --no-sync python -u scripts/verify_llm_live.py
```

- **门禁结果**：`PASS`（耗时 `24s`）
- **增量覆盖率**：行覆盖率 `100.0%`、分支覆盖率 `100.0%`
- **增量变异得分**：`100.0% (9/9)`
- **大模型消耗**：`2,085` tokens（约 `$0.0005`）
- **状态机轨迹**：`['GENERATE_DRAFT', 'ACCEPTED']`（0 残留 Docker 容器）

---

### 5.2 `pallets/click` 真实历史 PR 消融实验（G0 vs G1 vs G2，5 样本）

**实验配置与复现命令**：
- **模型路由**：Tier-1 = `deepseek-chat`，Tier-2 = `deepseek-reasoner`（实验关闭 Prompt Cache：`enable_prompt_cache=False`，单 PR 预算上限 `$0.30`，单次变异体上限 `12`，`sandbox_mode=local`）
- **样本筛选策略**：在 `pallets/click` 历史非合并提交中依次检查修改 `src/click` 且伴随 `tests/` 变更的提交，在独立 `git worktree` 中将 `tests/` 回退到 `commit~1`；扫描前 `12` 个候选提交，自动跳过 `7` 个因删除/破坏旧 API 导致 `commit~1` 原有用例即失败的提交，在 **`5` 个基线可跑通的历史 PR** 上完成对照（完整原始结果见 `benchmarks/results/ablation_click.json`）：

```powershell
uv run --no-sync python -u benchmarks/run_ablation.py `
  --repo benchmarks/repos/click `
  --src-dir src/click `
  --mode ablation `
  --limit 5 `
  --max-mutants 12 `
  --budget-usd 0.30 `
  --output benchmarks/results/ablation_click.json
```

#### 汇总对比表（Mean / P90）

| 实验组 | 策略配置 | 可执行 / 门禁通过率 | 增量行覆盖率 (Mean / P90) | 变异得分 (Mean / P90) | 平均 Token / 成本 | 平均耗时 (ms) |
| :--- | :--- | :---: | :---: | :---: | :---: | ---: |
| **G0 (Baseline)** | 裸调 LLM（截断源码直接提问，无 AST 裁剪 / 自愈 / 变异） | **20.0%** (1/5) | `97.81%` / `100.00%` | `79.17%` / `100.00%` | `8,520.8` / `$0.0037` | 39,307 |
| **G1 (受控自愈组)** | 动静 RTS + AST 分层裁剪 + 受控修复 + Test Oracle 锁（无变异闭环） | **80.0%** (4/5) | **`99.81%`** / `100.00%` | **`98.33%`** / `100.00%` | **`7,785.2`** / `$0.0360` | 49,882 |
| **G2 (完整系统)** | G1 + 增量 AST 变异闭环 + 3 轮乱序反 Flaky Guard | **60.0%** (3/5) | **`99.81%`** / `100.00%` | **`98.33%`** / `100.00%` | `9,768.0` / `$0.0283` | 51,953 |

#### 逐提交明细表

| Commit | 提交摘要 | G0 (通过 / 覆盖 / 变异 / 成本) | G1 (门禁 / 覆盖 / 变异 / 成本) | G2 (门禁 / 覆盖 / 变异 / 成本) |
| :--- | :--- | :--- | :--- | :--- |
| `0fde8db3` | `Factor out assign_args.` | ❌ / `100.0%` / `91.7%` / `$0.0053` | ✅ `PASS` / `100.0%` / `91.7%` / `$0.0000` | ❌ `FAIL` / `100.0%` / `91.7%` / `$0.0223` |
| `9016a2b6` | `Factor command parser into function...` | ❌ / `99.1%` / `91.7%` / `$0.0022` | ❌ `FAIL` / `99.1%` / `100.0%` / `$0.1787` | ❌ `FAIL` / `99.1%` / `100.0%` / `$0.1182` |
| `7e2545f4` | `Fix name clash after normalization...` | ❌ / `90.0%` / `12.5%` / `$0.0053` | ✅ `PASS` / `100.0%` / `100.0%` / `$0.0013` | ✅ `PASS` / `100.0%` / `100.0%` / `$0.0011` |
| `34e513b4` | `Drop Sentinel.__copy__ and __deepcopy__...` | ✅ / `100.0%` / `100.0%` / `$0.0006` | ✅ `PASS` / `100.0%` / `100.0%` / `$0.0000` | ✅ `PASS` / `100.0%` / `100.0%` / `$0.0000` |
| `88477208` | `Use t.Self and catch_warnings()...` | ❌ / `100.0%` / `100.0%` / `$0.0051` | ✅ `PASS` / `100.0%` / `100.0%` / `$0.0000` | ✅ `PASS` / `100.0%` / `100.0%` / `$0.0000` |

#### 关键观察与真实边界案例分析

1. **代表性盲区补全案例（`7e2545f4`）**：  
   回退 PR 原有测试后，回归基线的增量行覆盖率仅 `90.0%`、变异得分仅 `12.5%`。**G0** 直接截断大文件 `src/click/core.py` 导致输出 JSON 截断崩溃，未能产出任何有效用例；而 **G1 与 G2** 借助 AST 精确切片上下文一次生成即通过（`GENERATE_DRAFT -> ACCEPTED`，仅消耗 `4,870~5,236` tokens / `$0.0011~$0.0013`），将增量行覆盖率从 `90.0%` 提升至 **`100.0%`**，变异得分从 **`12.5%` 跃升至 `100.0%`**。
2. **AST 切片 + 零冗余早退显著降低无效调用**：  
   **G0** 在 `5` 个提交中有 `4` 个失败（`3` 次大文件超长导致 JSON 截断或尾部多字符解析失败、`2` 次生成断言/只读属性错误如 `DID NOT RAISE IndexError`、`AttributeError`）。相反，**G1 / G2** 在 `34e513b4` 与 `88477208` 上通过基线增量覆盖率 `100.0%` + 变异得分 `100.0%` 早退机制实现了 **`0 Token / $0.0000`** 跳过。
3. **如实记录 G2 的 Test Oracle Lock 触发（为何 G2 门禁通过率低于 G1）**：  
   - 在 `0fde8db3`（内部方法重构）中，原有回归测试已达 `100.0%` 行覆盖率，**G1** 直接 `PASS`（`$0.0000`）；但有 `1` 个变异体幸存（`91.7%`），因此 **G2** 进入变异补强闭环尝试补充边界测试，生成的测试在断言内部 `assign_args` 行为时失败并触发 **`SUSPECTED_BUG_FOUND`（Test Oracle Lock）**，系统按设计拒绝篡改断言并返回 `FAIL`。
   - 在 `9016a2b6`（跨 3 个模块的重构与去循环导入）中，**G1 与 G2** 均成功合入 2 份 AI 测试（其中 G2 触发了一次 `REPAIR -> ACCEPTED` 自动修复），并将变异得分从 G0 的 `91.7%` 提升至 **`100.0%`**；但在剩余模块生成时触发了 Test Oracle Lock 并路由至 `Tier-2 deepseek-reasoner` 做 `ORACLE_REVIEW`（也导致该单提交成本集中到 `$0.1182~$0.1787`），最终门禁标记 `FAIL`。
   - 这一现象真实印证了 `ADR-004` 与 `ADR-005` 的权衡：严格不改断言与高能力 Tier-2 复核能彻底杜绝“AI 偷偷放宽断言欺骗绿灯”，但在复杂内部重构提交中会产生更高的 Tier-2 审查成本与保守拦截。

---

## 6. V1.0 vs V1.1 工业级强化前后实测对比验证

针对真实企业工程落地的 5 项核心升级（参见 `ADR-007`），通过 [verify_v11_improvements.py](../scripts/verify_v11_improvements.py) 与 [run_ablation.py](../benchmarks/run_ablation.py) 进行了 5 组前后对照实测（原始数据落盘于 `benchmarks/results/v11_experiments.json` 与 `benchmarks/results/ablation_click_v11.json`）：

```powershell
# 实验 1~4：Docker 依赖镜像、工作区复用池、CallGraph 消歧、多包 + 类/DTO 切片真 LLM 实测
uv run --no-sync python -u scripts/verify_v11_improvements.py

# 实验 5：同一批 pallets/click 5 个历史提交 V1.1 版 G1/G2 正面对照
uv run --no-sync python -u benchmarks/run_ablation.py `
  --repo benchmarks/repos/click `
  --src-dir src/click `
  --mode ablation `
  --commits 0fde8db3,9016a2b6,7e2545f4,34e513b4,88477208 `
  --groups G1,G2 `
  --max-mutants 12 `
  --budget-usd 0.30 `
  --output benchmarks/results/ablation_click_v11.json
```

### 6.1 实验 1：Docker 依赖与包元数据自动分层缓存（`DockerSandboxRunner`, `network_disabled=True`）

| 测试工程 | V1.0 裸镜像结果 | V1.1 冷构建 + 离线执行 | V1.1 热缓存复用启动 |
| :--- | :--- | :--- | :--- |
| **含 PyPI 依赖 `six>=1.16` + `dg-sample==0.2.0`** | ❌ `exit=2`（`collection failure`，缺 `six` 与元数据） | ✅ **`exit=0`** (`1/1 passed`，构建+启动 `8,009ms`，执行 `1,069ms`) | ✅ **`exit=0`**（`start=298ms`，**提速 26.9x**） |
| **`pallets/click` `tests/test_basic.py` (120 用例)** | ✅ `exit=0` (`120/120 passed`, `2,683ms`) | ✅ **`exit=0`**（过滤非测试 linter 后冷构建 `5,029ms`，执行 `1,892ms`） | ✅ **`exit=0`**（`start=295ms`，**提速 17.0x**） |

### 6.2 实验 2：工作区复用池 vs 每次整库硬拷贝（`pallets/click` `179` 文件，16 次并发沙箱运行，4 Workers）

| 方案 | 整库拷贝次数 | 累计拷贝文件数 | 累计纯拷贝 I/O 耗时 (ms) | 总墙钟耗时 (ms) | 用例通过 |
| :--- | ---: | ---: | ---: | ---: | :---: |
| **V1.0 每次独立复制 (`_copy_repo_tree`)** | 16 | 2,864 | 3,469 | 8,349 | ✅ (16/16) |
| **V1.1 `_WorkspacePool` (4 槽单文件还原)** | **4 (-75.0%)** | **716 (-75.0%)** | **777 (4.46x 更低)** | **7,104 (`1.18x`)** | ✅ (16/16) |

> **说明**：`pallets/click` 仓库仅 `179` 个文件，总墙钟时间主要消耗在 `16` 次 `pytest` 解释器冷启动；但纯拷贝 I/O 耗时实测已降低 **4.46 倍（`3,469ms -> 777ms`）**，在数千文件规模的业务仓库中收益会成倍放大。

### 6.3 实验 3：Import 作用域静态 Call Graph & 内置方法降噪（`pallets/click`, 2,057 节点）

- **全仓调用边规模**：从 V1.0 的 **`9,699` 条边** 裁剪至 V1.1 的 **`6,292` 条边（消除 `35.13%` 噪音边）**。
- **`src/click/` 符号平均静态误选测试数（313 个有命中符号）**：从 **`166.2` 条** 降至 **`108.6` 条（`-34.7%`）**。
- **典型高频同名噪音降幅样本**：

| 源码符号 | V1.0 静态误选数 | V1.1 静态误选数 | 消歧/降噪幅度 |
| :--- | ---: | ---: | :---: |
| `src/click/testing.py::BytesIOCopy.flush` | 464 | **9** | **-98.1%** |
| `src/click/_termui_impl.py::_PagerWriter.flush` | 464 | **38** | **-91.8%** |
| `src/click/_termui_impl.py::_PagerWriter.write` | 451 | **28** | **-93.8%** |
| `src/click/_winconsole.py::_WindowsConsoleWriter.write` | 451 | **35** | **-92.2%** |
| `src/click/termui.py::prompt` | 418 | **5** | **-98.8%** |

### 6.4 实验 4：多包 `utils.py` 防重名 + 所属类 `__init__`/DTO/夹具切片（真 LLM 实测）

模拟同一 PR 同时修改 `src/auth/utils.py`、`src/pay/utils.py` 与 `src/orders/service.py::OrderService.checkout(req: CheckoutRequest)`（依赖未修改的 `OrderService.__init__(merchant_code, surcharge_cents)` 与跨文件 `@dataclass CheckoutRequest`、`conftest.py` 夹具）：

| 对比维度 | V1.0（仅方法体 + stem 命名） | V1.1（类骨架/DTO/夹具切片 + 包路径命名） |
| :--- | :---: | :---: |
| **生成测试保留数 / 目标模块数** | `2 / 3`（`auth/utils` 与 `pay/utils` **撞名覆盖 `1` 份**） | **`3 / 3`**（`auth_utils` / `pay_utils` / `orders_service`，**0 碰撞**） |
| **增量行覆盖率** | `68.75%` | **`100.0%`**（+31.25 pct） |
| **门禁结果 & 成本** | 覆盖不足 | **`PASS`**（0 轮返工，`3,373` tokens / `$0.001135`） |

### 6.5 实验 5：`pallets/click` 同批 5 提交 G1/G2 复测（V1.0 vs V1.1）

| 指标 | V1.0 (G1 / G2) | V1.1 (G1 / G2) | 变化说明 |
| :--- | :---: | :---: | :--- |
| **G1+G2 误报 Oracle-Lock 拦截总数** | **3 次** (`9016a2b6` G1/G2 + `0fde8db3` G2) | **0 次** (`0/5` + `0/5`) | **误报拦截清零（-100%）** |
| **G1 平均成本 / 平均耗时** | `$0.0360` / `49,882ms` | **`$0.0168` (-53.3%)** / **`39,497ms` (-20.8%)** | 差分鉴谎大幅压减 Tier-2 开销与耗时 |
| **G2 门禁通过率** | `60.0%` (3/5) | **`80.0%`** (4/5, **+20 pct**) | `0fde8db3` 与 `9016a2b6` 均转绿 |

**逐提交亮点与如实短板记录**：
1. **`0fde8db3`（G2 质与态双提升）**：V1.0 G2 因 AI 误解内部 `assign_args` 误报 `FAIL`（变异得分 `91.7%`）；V1.1 G2 不仅通过（`PASS`），还在增强上下文帮助下成功击杀幸存变异体，将变异得分从 **`91.7%` 提升至 `100.0%`**（`GENERATE_DRAFT -> ACCEPTED -> MUTATION_GUIDED_GEN`）。
2. **`9016a2b6`（G1/G2 双双转绿降本）**：V1.0 G1 与 G2 均因剩余模块误报 Oracle Lock 失败（耗时 `140.3s` / `129.4s`，成本 `$0.1787` / `$0.1182`）；V1.1 下 G1 与 G2 **全部转为 `PASS`**，单提交成本分别降至 **`$0.0388`（-78.3%）** 与 **`$0.0269`（-77.2%）**，耗时缩短 **`41.0%` / `34.4%`**。
3. **如实暴露的新短板（`7e2545f4`）**：本次 V1.1 复测中 `deepseek-chat` 在 `7e2545f4` 上产出的初稿出现断言误判，V1.1 差分鉴谎正确将其判定为 `ORACLE_DISMISSED` 并安全丢弃（未误报 Source Bug）；但由于当前状态机在 `ORACLE_DISMISSED` 后直接终止而不是携带“非 Bug 反馈”重生成一次，导致该提交退回至基线低变异得分 `12.5%` 而触发变异门槛 `FAIL`（而 V1.0 那次恰好首次采样直接命中）。这一发现指明了下一阶段的直接优化方向：对 `ORACLE_DISMISSED` 增加 1 轮带修正提示的重新生成机会。

---

## 7. V1.2 实测验证：`ORACLE_DISMISSED` 受控重生成、异步/外部 I-O 攻关与第二异构靶场 `encode/httpx`

本阶段完成两项核心升级并全部通过真机离线 Docker（`network_disabled=True`）+ 真实 DeepSeek（`deepseek-chat` / `deepseek-reasoner`）实测，复现脚本为 [verify_v12_async_and_httpx.py](../scripts/verify_v12_async_and_httpx.py)（原始报告落盘于 `benchmarks/results/v12_async_httpx_report.json`）：

```powershell
uv run --no-sync python scripts/verify_v12_async_and_httpx.py
```

### 7.1 任务 A：`ORACLE_DISMISSED` 后最多 1 次全新重生成（`REGENERATE_AFTER_DISMISS`）

- **状态机机制**：在 `ControlledHealingAgent.generate_and_heal` 中新增 `REGENERATE_AFTER_DISMISS` 状态与 `max_regen_after_dismiss=1` 上限——仅当差分鉴谎/复核明确将误判归类为 `ORACLE_DISMISSED`（AI 误解既有接口契约，而非源码回归）时，携带简短误解原因让模型从头重写 1 份新测试；对于差分实锤回归（`differential_verified=True`）或疑似源码 Bug（`SUSPECTED_BUG_FOUND`）依然死守 Test Oracle 隔离铁律，绝不重生成或篡改断言。
- **真机实测结果**：
  1. **`pallets/click@7e2545f4` 回归验证**：在完整 `7e2545f4~1` 离线 Docker 覆盖率索引下，G2 门禁结果为 **`PASS`**（增量行覆盖率 **`100.0%`**，变异得分 **`100.0%` (`8/8`)**，耗时 `103,993ms`，成本 `$0.0000`）。
  2. **离线异步对照实验（Exp B）实测触发链路**：V1.1 遗留分类器组真机轨迹记录为 `['GENERATE_DRAFT', 'ORACLE_DISMISSED', 'REGENERATE_AFTER_DISMISS', 'SUSPECTED_BUG_FOUND']`，实证该机制严格按上限仅重生成 `1` 次并在二次冲突时安全停机，无死循环；同时单测 `test_regenerate_after_oracle_dismissed_recovers_and_caps_at_one` 验证了“驳回后重生成转绿”、“上限封顶 1 次”与“实锤回归绝不重生成”三条边界。

### 7.2 改进 #6：异步 `async/await` 与外部 I/O 自动 Mock（断网 Docker `network_disabled=True` 实测）

构建含 `async def fetch_user_tier(client: httpx.AsyncClient, user_id: str)` 及多状态码分支的异步 HTTP 客户端仓库（邻近测试使用 `@pytest.mark.anyio` 与 `httpx.MockTransport`），在完全断网（`network_disabled=True`）Docker 容器中以真实 DeepSeek 对比：

| 实验组 | 沙箱网络状态 | 结果 | 状态机轨迹 | 结论说明 |
| :--- | :---: | :---: | :--- | :--- |
| **V1.1 基线（无异步/I-O 提示 + 旧分类器）** | `network_disabled=True` | ❌ `accepted=False` | `GENERATE_DRAFT -> ORACLE_DISMISSED -> REGENERATE_AFTER_DISMISS -> SUSPECTED_BUG_FOUND` | 缺少断网/异步框架约束，且旧分类器将异步/断网错误误判为不可修 `RUNTIME_CRASH` |
| **V1.2 异步与 I/O 增强版（AST + StyleMiner + 断网约束）** | `network_disabled=True` | ✅ **`accepted=True`** | **`GENERATE_DRAFT -> ACCEPTED`** | 自动识别 `async/await` + `httpx` + `@pytest.mark.anyio` + `httpx.MockTransport`，**首稿一次通过（0 轮返工）** |
| **故障注入 #1：缺失 `@pytest.mark.anyio` 标记** | `network_disabled=True` | ✅ **`accepted=True`** | `FIXTURE_OR_ENV` 自愈通过 | `FailureClassifier` 正确判为 `repairable=True`，DeepSeek 自动补齐异步标记跑通 |
| **故障注入 #2：未打桩直连外网触发 `httpx.ConnectError`** | `network_disabled=True` | ✅ **`accepted=True`** | `MOCK_ERROR` 自愈通过 | `FailureClassifier` 正确判为 `repairable=True`，DeepSeek 自动改用内存替身在断网沙箱跑通 |

### 7.3 第二真实异构开源靶场：`encode/httpx`（5 历史提交，断网 Docker G0/G1/G2 实测）

#### 异构仓库接入实录（真实暴露并修复的 3 处底层沙箱问题）
1. **运行时可选依赖分层构建（`env_builder.py`）**：`httpx` 将 `h2`、`socksio`、`brotli`、`zstandard`、`click`/`rich` 声明在 `pyproject.toml` 的 `[project.optional-dependencies]` 而非 `dependencies`。升级 `env_builder.py` 自动纳入非 `docs`/`lint`/`typing` 的运行时特性分组并过滤自引用 extra 后，`diffguard-env:4ca36d8f84a6` 镜像下 `tests/client/test_async_client.py` 从 `48/52`（4 项缺 `h2`）提升至 **`52/52` 全绿（`2,260ms`）**。
2. **`filterwarnings = ["error"]` 与覆盖率告警冲突（`runner.py`）**：`httpx` 开启了严格告警即报错，触发 `coverage.exceptions.CoverageWarning` 导致测试未启动即崩溃。在开启覆盖率采集时追加 `-W ignore::coverage.exceptions.CoverageWarning` 后，全仓 `1,417` 条测试在断网容器内跑通 **`1,413` 条**（仅 3 条显式标记 `@pytest.mark.network` 的外网代理用例和 1 条新版 `click` 弃用告警失败）。
3. **大选测集 `@targets.txt` 缺陷修复与通用 `sandbox_pytest_args` 配置（`runner.py` / `config.py`）**：修复了 RTS 选中 `>15` 条测试时误用 `@targets.txt`（`pytest` 不支持 `@file` 参数语法导致 `exit=4`）的隐藏 Bug，改为 `<=200` 条直传、`>200` 条通过 `python -c` 调用 `pytest.main(...)` 读取；同时新增通用 `sandbox_pytest_args` 配置，本实测严格按照 `httpx` 官方 `pyproject.toml` 的离线构建约定传入 `["-m", "not network"]`。

#### 5 个真实历史提交 G0 / G1 / G2 实测汇总表（断网 Docker + 真实 DeepSeek）

| Commit（改动物与异步属性） | RTS 选测 / 全仓（缩减率） | 组别 | 增量行覆盖率 | 变异得分（击杀/生成） | 门禁 | Tokens / 成本 | 耗时 (ms) |
| :--- | :---: | :---: | ---: | :---: | :---: | ---: | ---: |
| **`6d852d3`** `httpx/_client.py` (`async=True`, `AsyncClient.send` timeout) | `313 / 846` (`63.0%`) | G0 / G1 / G2 | `100.0%` / `100.0%` / `100.0%` | `100.0%` (`2/2`) 全组一致 | `PASS` / `PASS` / `PASS` | `0` / `$0.0000` | `32.0s` / `31.7s` / `33.7s` |
| **`ca51b45`** `httpx/_client.py` (`async=True`, `Client`/`AsyncClient` 同步) | `374 / 839` (`55.4%`) | G0 | `50.0%` | `100.0%` (`2/3`*) | `WARN` | `0` / `$0.0000` | `145,832` |
| | | G1 | **`100.0%`** (+50.0 pct) | `100.0%` (`2/3`*) | **`PASS`** | `5,561` / `$0.0011` | `180,014` |
| | | G2 | **`100.0%`** (+50.0 pct) | `100.0%` (`2/3`*) | **`PASS`** | `5,830` / `$0.0013` | `178,925` |
| **`cabd1c0`** `httpx/_client.py` (`app=` 弃用提示) | `31 / 843` (`96.3%`) | G0 / G1 | `100.0%` / `100.0%` | `80.0%` (`4/5`) | `PASS` / `PASS` | `0` / `$0.0000` | `19.4s` / `19.7s` |
| | | G2 | `100.0%` | `80.0%` (`4/5`) | `WARN` | `36,909` / `$0.1182` | `77,025` |
| **`12be5c4`** `_config.py` + `_transports/default.py` (`socks5h`) | `1 / 1,404` (**`99.9%`**) | G0 / G1 | `100.0%` / `100.0%` | `50.0%` (`3/6`) | `WARN` / `WARN` | `0` / `$0.0000` | `19.3s` / `19.3s` |
| | | G2 | `100.0%` | **`66.7%`** (`4/6`, +16.7 pct) | `WARN` | `37,553` / `$0.1265` | `130,333` |
| **`ce7e14d`** `httpx/_config.py` (`verify` 字符串校验) | `12 / 1,404` (**`99.1%`**) | G0 | `33.3%` | `50.0%` (`1/2`) | `FAIL` | `0` / `$0.0000` | `11,835` |
| | | G1 | **`100.0%`** (+66.7 pct) | **`100.0%`** (`1/2`*) | **`PASS`** | `1,821` / `$0.0005` | `145,953` |
| | | G2 | **`100.0%`** (+66.7 pct) | **`100.0%`** (`1/2`*) | **`PASS`** | `1,779` / `$0.0005` | `147,737` |

> *注：变异得分按有效执行分母 `killed / (killed + survived)` 计算（当个别变异体因超时/跳过未落入 `survived` 时，分母小于总生成数）。

#### 核心结论与如实短板分析
1. **异构异步靶场端到端跑通且收益显著**：
   - **RTS 选测平均缩减 `82.7%`**（最高达 **`99.9%`**，`1/1,404`）。
   - **增量行覆盖率均值**：从 G0 基线 **`76.7%`** 提升至 G1/G2 **`100.0%`（+23.3 pct）**；其中异步提交 `ca51b45` 以 `$0.0011` 成本从 `50.0% (WARN)` 补全至 `100.0% (PASS)`，`ce7e14d` 以 `$0.0005` 成本从 `33.3% (FAIL)` 逆转为 `100.0% (PASS)`。
   - **平均变异得分**：从 G0 **`76.0%`** 提升至 G1 **`86.0%`（+10.0 pct）**、G2 **`89.3%`（+13.3 pct）**，且 G1/G2 **均实现 `0 FAIL`**（G1 通过率 `80.0%`，总成本仅 `$0.0016`）。
   - **变异补强实战效果（`12be5c4`）**：G2 变异导引成功额外击杀 1 个幸存变异体，将 `socks5h` 代理配置的变异得分从 `50.0% (3/6)` 推升至 **`66.7% (4/6)`**。
2. **如实暴露的新优化点（`cabd1c0` G2 过度补强降级）**：
   - `cabd1c0` 在 G0/G1 阶段已满足 `100.0%` 行覆盖与 `80.0% (4/5)` 变异得分（已超过 `75%` `PASS` 门槛）；但当前流水线在 G2 模式下仍会对剩余的 `1` 个幸存变异体触发昂贵的 Tier-2 补强（消耗 `36,909` tokens / `$0.1182`），且补强稿触发中等置信度复核反将门禁从 `PASS` 降级为 `WARN`。
   - **明确下一版改进方向**：当当前变异得分已达到 `min_mutation_score_pass`（`75%`）时，应支持跳过非必要的 Tier-2 变异补强（或仅保留不降级门禁的增量补强），以大幅节省 Tier-2 成本并杜绝“已达标却因过度补强转 `WARN`”的现象。

---

## 8. DiffGuard v2.0 外部真值等预算三臂评测（114 Runs，2026 Post-Cutoff）

> **声明与口径边界**：本节记录 **DiffGuard v2.0（纯确定性验证内核 + MCP）** 的最新外部真值评测结果，与第 1–7 节的 **v1 历史归档数据**严格区分。样本范围限定为 **2026 年 CLI/打包/终端渲染类真实开源修复（20 题）与 6 个私有匿名业务模块（6 题）**，不代表全语言或复杂分布式后端仓库的普遍表现。

### 8.1 实验协议与复现信息
- **任务清单**：[v2_tasks.json](../benchmarks/v2_tasks.json)（26 题：`click: 6`、`packaging: 6`、`typer: 6`、`rich: 2` + `private: 6`；已将多补丁整理提交 `click_7a81527c` 替换为单目的修复 `click_07c909f2`）
- **公开排除日志**：[exclusion_log.csv](../benchmarks/exclusion_log.csv)（共 **241 条**记录，如实记录 `httpx` 无 2026 符合条件源码修复、`pydantic` 因 `pydantic-core==2.50.0` 与 `.venv` `2.50.5` 不匹配中止，以及 `click_7a81527c` 替换原因）
- **统一预算与约束**：`deepseek-chat @ https://api.deepseek.com/v1`，`temperature=0.0`，`max_turns=3`，单次墙钟上限 `180s`，总预算熔断 `--max-budget-usd 9.0`，剥离 commit message 与真值测试，统一采用 `append_only_ast_validated` 补丁策略
- **三组对照**：
  - **Arm A**：原生 `pytest` + 通用 self-review prompt
  - **Arm B**：`pytest --cov --cov-branch` 增量 diff 行/分支缺口 + 结构化边界检查清单
  - **Arm C**：`diffguard_mutation_hints` + `diffguard_check_diff`（真实 `DiffGuardMCPServer`，`max_mutants=12`，`time_budget_sec=30`）
- **规模与总费用**：`26 × 3 × 1 + 6 × 3 × 2 (k=3)` = **114 runs**；**`0` errors、`0` timeouts、`100%` `fixed_passed`**；实测累计费用 **`$0.566042`**（远低于 `$9.0` 熔断上限）。
- **原始结果产物**：`benchmarks/results/v2_runs/*.json`、`benchmarks/results/v2_summary.json`、`benchmarks/results/v2_results.csv`（均可通过 `benchmarks/analyze_v2_results.py` 复现）。

### 8.2 主表一：OSS 2026 真实 Bugfix（20 题，`rep=1..k` 共 28 runs/臂）

| 组别 | 全部 Runs 捕获率 (caught/runs) | 首轮 `rep=1` 捕获率 (caught/20) | 平均完成轮次 | 超时 / 截断次数 | 墙钟 P50 / P90 | 工具 / LLM 均值耗时 | 平均 Prompt 字符 / Tokens | 累计费用 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Arm A** (原生 `pytest`) | `57.1%` (`16/28`) | `50.0%` (`10/20`) | `2.75` | `0` / `0` | `15.7s` / `42.2s` | `6.1s` / `7.8s` | `12,178` / `13,975` | `$0.1714` |
| **Arm B** (`pytest --cov`) | `42.9%` (`12/28`) | `40.0%` (`8/20`) | `2.71` | `0` / `0` | `20.9s` / `64.5s` | `16.0s` / `7.3s` | `10,649` / `12,986` | `$0.1563` |
| **Arm C** (DiffGuard MCP) | `53.6%` (`15/28`) | **`55.0%` (`11/20`)** | `2.93` | `0` / **`28`** | `51.7s` / `115.7s` | `50.3s` / `5.3s` | `13,825` / `12,649` | **`$0.1263`** |

**OSS（20 题，`rep=1`）双侧精确 McNemar 检验**：
- **C vs A**：`rate_a=50.0%` → `rate_b=55.0%`，`n01=3`（C 胜）、`n10=2`（A 胜），`discordant=5`，**`p = 1.0000`**，费用差 `-$0.0424`，均值延迟差 `+37.2s`
- **C vs B**：`rate_a=40.0%` → `rate_b=55.0%`，`n01=5`（C 胜）、`n10=2`（B 胜），`discordant=7`，**`p = 0.4531`**，费用差 `-$0.0120`，均值延迟差 `+30.0s`
- **B vs A**：`rate_a=50.0%` → `rate_b=40.0%`，`n01=2`（B 胜）、`n10=4`（A 胜），`discordant=6`，**`p = 0.6875`**，费用差 `-$0.0304`，均值延迟差 `+7.3s`

### 8.3 主表二：私有匿名业务模块（6 题，`rep=1..k` 共 10 runs/臂）

| 组别 | 全部 Runs 捕获率 (caught/runs) | 首轮 `rep=1` 捕获率 (caught/6) | 平均完成轮次 | 超时 / 截断次数 | 墙钟 P50 / P90 | 工具 / LLM 均值耗时 | 平均 Prompt 字符 / Tokens | 累计费用 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Arm A** (原生 `pytest`) | `70.0%` (`7/10`) | `83.3%` (`5/6`) | `2.20` | `0` / `0` | `8.1s` / `11.6s` | `0.9s` / `5.7s` | `5,259` / `6,444` | `$0.0312` |
| **Arm B** (`pytest --cov`) | `90.0%` (`9/10`) | `83.3%` (`5/6`) | `2.10` | `0` / `0` | `7.3s` / `10.0s` | `1.3s` / `4.8s` | `5,135` / `5,661` | `$0.0275` |
| **Arm C** (DiffGuard MCP) | `90.0%` (`9/10`) | `83.3%` (`5/6`) | `3.00` | `0` / `0` | `24.2s` / `28.8s` | `14.1s` / `6.9s` | `11,060` / `13,371` | `$0.0534` |

**Private（6 题，`rep=1`）双侧精确 McNemar 检验**：
- **C vs A**：`rate_a=83.3%` → `rate_b=83.3%`，`n01=0`、`n10=0`，`discordant=0`，**`p = 1.0000`**（*零分歧提示：配对结果完全一致*），费用差 `+$0.0089`，均值延迟差 `+10.7s`
- **C vs B**：`rate_a=83.3%` → `rate_b=83.3%`，`n01=1`、`n10=1`，`discordant=2`，**`p = 1.0000`**，费用差 `+$0.0123`，均值延迟差 `+11.4s`
- **B vs A**：`rate_a=83.3%` → `rate_b=83.3%`，`n01=1`、`n10=1`，`discordant=2`，**`p = 1.0000`**，费用差 `-$0.0034`，均值延迟差 `-0.7s`

### 8.4 方差采样表（`k=3`，6 题）

| 组别 | `pass@3` | `pass^3` | 一致性 (consistency) |
| :--- | :---: | :---: | :---: |
| **Arm A** | `66.7%` | `50.0%` | `83.3%` |
| **Arm B** | `66.7%` | **`66.7%`** | **`100.0%`** |
| **Arm C** | `66.7%` | `50.0%` | `83.3%` |

**逐题明细（`[r1, r2, r3]`）**：
- `click_07c909f2`：`A=[1,1,1]`, `B=[1,1,1]`, `C=[1,1,1]`
- `packaging_f91ea793`：`A=[1,1,1]`, `B=[0,0,0]`, `C=[0,0,0]`
- `priv_01_tiered_billing`：`A=[0,0,0]`, `B=[1,1,1]`, `C=[0,1,1]`
- `priv_03_rbac_policy`：`A=[1,1,1]`, `B=[1,1,1]`, `C=[1,1,1]`
- `rich_73ee8232`：`A=[0,1,1]`, `B=[1,1,1]`, `C=[1,1,1]`
- `typer_b9b2fb21`：`A=[0,0,0]`, `B=[0,0,0]`, `C=[0,0,0]`

### 8.5 诚实结论与瓶颈分析
1. **未达统计显著性**：在当前 `20` 道 OSS 题与 `6` 道私有题规模下，**DiffGuard (Arm C) 与 Arm A/B 的回归捕获率差异均未达到统计显著性**（OSS `rep=1` C vs A `p=1.0000`、C vs B `p=0.4531`；Private `rep=1` 三组均为 `83.3%`）。因此**不应宣称 DiffGuard 已显著超越原生 `pytest` 或 `pytest --cov`**。
2. **明确观察到的真实工程权衡**：
   - 在 OSS `rep=1` 中，Arm C 获得了数值最高的捕获率（`55.0%` vs `50.0%` / `40.0%`）和最低的 LLM 成本（`$0.1263` vs `$0.1714` / `$0.1563`，28 runs），但工具侧墙钟耗时明显高于 A/B（P50 `51.7s` vs `15.7s` / `20.9s`），且 **28 次截断事件分布在 11 次运行中**（17 次未截断，3 次 1 轮截断，2 次 2 轮截断，6 次 3 轮截断）。
   - 这直接指向下一步最高收益的工程优化：在本地冷启动未预热场景下压缩 `diffguard_check_diff` 的变异评估延迟，避免每轮都触达 `30s` 截断上限。
3. **如实记录方法学限制**：采用 `append_only_ast_validated` 补丁策略（不允许直接重构已有测试函数）；Arm C 因包含结构化 `kill_hint` 与 `exemplars`，总 prompt 字符数高于 A/B（OSS 均值 `13,825` vs `12,178` / `10,649`）。

---

## 9. DiffGuard v2.1 性能优化与 OSS 20 题 Arm C 对照验证

### 9.1 优化动机（0-LLM 五阶段打点）
基于第 8 节数据的只读 0-LLM 五阶段耗时排查（3 道代表题：`typer_dfb21ad0`、`click_7e2545f4`、`click_f58ca3e8`）定位到两个真实瓶颈：
1. **主瓶颈（占单轮冷启动 `74.2%–91.2%`）**：`FALLBACK_FULL` 在无动态覆盖率缓存时于 `diffguard_check_diff` 内默认触发全仓 `pytest --cov`（`25.2s–29.2s` vs 目标局部 `1.7s–9.8s`），吃光 `time_budget_sec=30` 导致 Top 5 最慢运行全部产出 `MUTATION_SUMMARY: score=None`。
2. **次要开销**：跨轮重复冷建 SQLite `CallGraph`（`1.4s–1.9s`）与变异体子进程输出开销。

对应最小改动（未改动 `diff_engine/*`、`mutation/generator.py`、`mutation/operators.py` 等 `<1s` 非瓶颈模块）：
- MCP `diffguard_check_diff` 默认启用 `ON_DEMAND_LOCAL` 局部覆盖率采集（严禁静默全仓回退），无关联测试时显式返回 `NO_COVERAGE` 并 0ms 短路；
- 源码 diff 内容哈希未变时内存复用 `CallGraphEngine`（跨轮命中耗时 `<1ms`）；
- 变异体执行强制附带 `-x --tb=no -q` 并支持 1–4 worker 受控并行。

### 9.2 OSS 20 题（`rep=1`）配对对照主表
原始结果产物：`benchmarks/results/v21_oss_arm_c_runs/*.json`、`benchmarks/results/v21_oss_paired_summary.json`（未覆盖 `v2_runs/` 114 条历史记录）。

| 组别 | 捕获率 (`caught/20`) | `fixed` | 平均轮次 | 超时 / 截断次数 | 墙钟 P50 / P90 | 均值墙钟 / 工具 / LLM | 均值 Tokens | 累计费用 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Arm A** (原生 `pytest`) | `50.0%` (`10/20`) | `20/20` | `2.70` | `0` / `0` | `15.69s` / `41.34s` | `21.12s` / `5.74s` / `8.58s` | `15,210` | `$0.1379` |
| **Arm B** (`pytest --cov`) | `40.0%` (`8/20`) | `20/20` | `2.70` | `0` / `0` | `20.92s` / `59.81s` | `28.40s` / `15.38s` / `6.33s` | `12,637` | `$0.1075` |
| **Arm C (v2.0)** | `55.0%` (`11/20`) | `20/20` | `2.90` | `0` / `17`（`8` 题） | `47.87s` / `110.51s` | `58.37s` / `46.09s` / `5.72s` | `13,079` | `$0.0955` |
| **Arm C (v2.1)** | **`60.0%` (`12/20`)** | `20/20` | `2.90` | `0` / **`7`（`3` 题）** | **`22.52s` / `76.56s`** | `35.32s` / `24.25s` / `5.82s` | `13,030` | **`$0.0934`** |

- **延迟降幅**：P50 墙钟耗时较 v2.0 下降 **53%**（`47.87s → 22.52s`），均值工具耗时下降 **47%**（`46.09s → 24.25s`），且费用为四组最低（**`$0.0934`**）。
- **仓库拆分**：**Click / Typer / Rich（14 题）** 截断由 `8 题 / 17 次` 清零至 **`0 题 / 0 次`**（如 `click_f58ca3e8` `159.0s → 8.9s`、`typer_4e70e62d` `122.7s → 30.1s`、`click_07c909f2` `109.2s → 19.2s`、`typer_8e75bc35` `108.4s → 24.6s` 且 `caught 0→1`）；剩余全部 `7` 次截断均集中在 **`packaging` 的 3 道题**（见 9.4）。

### 9.3 双侧精确 McNemar 配对检验（OSS 20 题，`rep=1`）

| 配对（`B vs A`） | `n` | `n01`（后胜） | `n10`（前胜） | 分歧对 | 精确 `p` | 捕获率差 | 累计费用差 | 均值墙钟差 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`C_v21 vs A`** | `20` | `3` | `1` | `4` | **`0.6250`** | `+10.0%` | `-$0.0445` | `+14.20s` |
| **`C_v21 vs B`** | `20` | `6` | `2` | `8` | **`0.2891`** | `+20.0%` | `-$0.0141` | `+6.92s` |
| **`C_v21 vs C_v20`** | `20` | `2` | `1` | `3` | **`1.0000`** | `+5.0%` | `-$0.0021` | `-23.05s` |
| `C_v20 vs A` | `20` | `3` | `2` | `5` | `1.0000` | `+5.0%` | `-$0.0424` | `+37.25s` |
| `C_v20 vs B` | `20` | `5` | `2` | `7` | `0.4531` | `+15.0%` | `-$0.0120` | `+29.97s` |
| `B vs A` | `20` | `2` | `4` | `6` | `0.6875` | `-10.0%` | `-$0.0304` | `+7.28s` |

> **诚实口径**：`C_v21` 在数值上领先 Arm A（`+10.0%`）与 Arm B（`+20.0%`）且费用最低，但所有配对检验均满足 **`p >= 0.2891`**，**未达到统计显著性**，不得宣称统计显著胜出。

### 9.4 `packaging` 0-LLM 根因排查、3 项最小修复与已知边界
在 20 题对照中，`packaging_f91ea793`（`+94.6s`、`trunc 0→3`）与 `packaging_0efe21aa`（`+67.4s`、`trunc 0→3`）出现耗时退化。经 0-LLM 只读分阶段打点确认根因并完成 3 项最小修复（未重跑付费实验）：

1. **`pyproject.toml` `fail_under = 100` 误判基线失败**：`packaging` 在 `f91ea793:pyproject.toml` 中配置了全仓 `fail_under = 100`，导致局部 `--cov` 即使 7,923 条用例全过仍返回 `rc=1`。
   - **修复**：在 `collect_coverage=True` 命令中默认附加 `--cov-fail-under=0`（若未显式指定 `--cov-fail-under`）。
2. **收集错误假杀死漏洞**：`v2.0` 全仓因缺少 `hypothesis` / `pretend` / `tomli_w` 在 `0.18s` 触发收集报错，pytest `-x` 返回 `exit_code=1` 被旧裁决器误判为 `KILLED`，造出虚假的 `mutation_score=1.0` 和“0 截断、很快”的错觉。
   - **修复**：在 `classify_mutant_outcome` / `_is_collection_error` 中识别 `passed_count == 0` 下的收集阶段错误，严格裁定为 `INVALID`（禁止计入 `KILLED`）。
   - **0-LLM 验收**：`v20_fallback` 下 `packaging_f91ea793` 由虚假 `score=1.0` 纠正为 `invalid=6, killed=0, score=None`；`packaging_0efe21aa` 由虚假 `score=1.0` 纠正为 `invalid=2, killed=0, score=None`。
3. **大参数化文件 `--cov-context=test` 超时**：`tests/test_markers.py`（2,507 用例）与 `tests/test_requirements.py`（5,416 用例）共 7,923 条参数化用例，纯 pytest 仅需 `4.96s`，但叠加 `--cov-context=test` 后暴涨至 `32.60s > 30s`，触发 `rc=124` 强杀且无法写缓存，造成每轮重复超时。
   - **修复**：`ON_DEMAND_LOCAL` 只要存在可运行的 `changed_test_files` 即优先仅运行改动测试文件；包含 `>= 2` 个整文件或剩余预算 `< 18s` 时跳过 `--cov-context=test`；单文件 `cov_context=True` 超时后自动降级重试 `cov_context=False`。
   - **0-LLM 验收**：`turn0_cold`（双文件）降至 `21.94s`（`f91ea793`）/ `15.97s`（`0efe21aa`），均 `rc=0`、`trunc=False`、`score=1.0`；`turn1_markers` 降至 `16.71s` / `17.14s`，均 `rc=0`、`trunc=False`、`baseline_failures=0`。

- **已知遗留边界**：单文件 `tests/test_requirements.py`（5,415 条参数化用例）首次尝试 `cov_context=True` 超时（`16.1s`）后降级重试 `cov_context=False`（实测 `8.6s–9.1s`），在 `30s` 预算下仍存在擦边超时风险（`packaging_f91ea793` 在 `31.80s` 完成 `trunc=False`；`packaging_0efe21aa` 重试配额仅剩 `9s`，实测 `9.09s` 触发 `rc=124` / `trunc=True`）。

---

## 10. DiffGuard v2.2 0-LLM 诊断、写放大根治与诚实信号实测

### 10.1 Step 0 漏检归因（0 次 LLM 调用，决定不新增 AST 算子）
对第 9 节 OSS 20 题中 v2.1 Arm C 漏检的 8 题进行只读源码 diff 与 0-LLM 干跑归因：

| 主因桶 | 题数 | 占比 | 代表题目 |
| :--- | :---: | :---: | :--- |
| `A_ZERO_MUTANTS` | `3` | `37.5%` | `click_047adef2`（保序重构）、`rich_39ee57df`（嵌套渲染循环）、`typer_dfb21ad0`（仅新增 kwargs） |
| `B_ALL_KILLED_STILL_ESCAPED` | `1` | `12.5%` | `packaging_5a7d3386`（删除子条件 `or "===" in token.text`） |
| `C_HINT_GIVEN_AGENT_FAILED` | `3` | `37.5%` | `rich_73ee8232`、`typer_06fce7dc`、`typer_b9b2fb21` |
| `D_TRUNCATED_OR_NO_SIGNAL` | `1` | `12.5%` | `packaging_f91ea793`（`trunc=3`，次因：延迟求值语义盲区） |

- `A_ZERO_MUTANTS + B_ALL_KILLED_STILL_ESCAPED` 共 `4` 题且形态高度碎片化，仅 `typer_dfb21ad0` 可对应通用低噪音 kwargs 算子，**不足以支撑在 v2.2 新增 AST 算子**；因此保持 `src/diffguard/mutation/operators.py`（11 个算子）不变，改为暴露显式盲区信号 `NO_APPLICABLE_MUTANTS`。

### 10.2 `IndexStore.update_from_coverage_file` 写放大根治（`click_7e2545f4`）
Step 0 打点确认该阶段主瓶颈在 SQLite 写入（Turn 1 占 `71.45%`、Turn 2 占 `80.87%`），而非 `.coverage` 读取（`10.40%` / `7.28%`）。v2.2 在 `ON_DEMAND_LOCAL` 非 clean baseline 轮次仅落盘变更源码文件的 `added_lines | base_lookup_lines`，0-LLM 实测对比如下（编辑 `tests/test_options.py` 加探针）：

| 指标 | v2.1 改动前 | v2.2 改动后 | 变化 |
| :--- | :---: | :---: | :---: |
| Turn 1 入库耗时（冷库） | `5.0945s` | **`0.5459s`** | **`-89.3%`（`9.3×`）** |
| Turn 2 入库耗时（暖库） | `6.4726s` | **`0.6660s`** | **`-89.7%`（`9.7×`）** |
| `file_coverage` 写入行数 | `486,001` | **`4,554`**（仅 30 个 diff 目标行） | **`-99.06%`（`106.7×`）** |
| `.diffguard/index.db` 体积 | `272.5 MB` | **`4.84 MB`** | **`-98.22%`（`56.3×`）** |
| 变异精度 | `ON_DEMAND_LOCAL` | `line=0.9, branch=0.8333`, no-op 探针 `1/7/0 (0.125)` | 无精度回退，完整保留 `src/click/core.py:1419/1424/1425` 存活提示 |

### 10.3 其他可靠性与可观测性修复（已通过 0-LLM 与单测验收）
- **0 候选诚实信号**：`typer_dfb21ad0` 在 `diffguard_mutation_hints` 与 `diffguard_check_diff` 均返回 `mutation_status="NO_APPLICABLE_MUTANTS"` 与 `semantic_blind_spot_hint`（`summary_reasons` 与 Markdown 报告同步透出）。
- **MCP 可观测性**：响应新增 `diffguard_version` 与 `package_path`，避免误调旧版插件环境。
- **受限环境 `%TEMP%` 回退**：当 `tempfile.gettempdir()` 不可写或静默回落至仓库目录内时，`LocalSandboxRunner` 主动回退至 `<repo>/.diffguard/tmp` 并在结束时自动清理。
- **CLI `<250ms` 启动优化**：`diffguard/__init__.py` 将 `importlib.metadata.version()` 改为按需惰性读取并缓存（原顶层导入占 `138.5ms`）。

### 10.4 Token 成本效率、覆盖率分层与评测边界披露（v2.3 Roadmap 备忘）

**Token 与费用结构（OSS 20 题，`rep=1`，`deepseek-chat` 无缓存折扣全价估算）**：

| 组别 | 捕获 | `prompt_tokens` | `completion_tokens` | `cached_tokens` | 累计费用 | 较 Arm A 费用差 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| Arm A（原生 `pytest`） | `10/20` | `236,959` | `67,232` | 未记录 | `$0.1379` | — |
| Arm B（`pytest --cov`） | `8/20` | `205,401` | `47,346` | 未记录 | `$0.1075` | `-22.0%` |
| Arm C (v2.0) | `11/20` | `231,560` | `30,021` | 未记录 | `$0.0955` | `-30.7%` |
| **Arm C (v2.1)** | **`12/20`** | `232,845` | **`27,757`（`-58.7%` vs A）** | 未记录 | **`$0.0934`** | **`-32.3%`** |

- 差价 `97.5%` 来自输出 Token（单价 `$1.10/1M` 为输入 `$0.27/1M` 的 `4.07×`）：Arm C (`v2.1`) 输出 Token 较 Arm A 减少 `58.7%`，使总费用降为四组最低（`$0.0934`）。

**按 0-LLM 基线 Diff 行覆盖率分层捕获率（OSS 20 题，`rep=1`）**：

| 覆盖率分组 | 题数 | Arm A | Arm B | Arm C (v2.0) | Arm C (v2.1) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| 高覆盖（`>=80%`） | `10` | `60.0%` (`6/10`) | `40.0%` (`4/10`)* | `60.0%` (`6/10`) | `60.0%` (`6/10`) |
| 低覆盖（`<80%`） | `7` | `42.9%` (`3/7`) | `57.1%` (`4/7`) | `57.1%` (`4/7`) | **`71.4%` (`5/7`)** |
| 无独立可执行新增行（`None`） | `3` | `33.3%` (`1/3`) | `0.0%` (`0/3`) | `33.3%` (`1/3`) | `33.3%` (`1/3`) |

> **诚实口径与评测边界披露**：所有配对双侧精确 McNemar 检验均满足 **`p >= 0.2891`**（未达统计显著）。\*同时如实披露：历史 `v2_runs/` 中 Arm B 在 4 道高覆盖 `packaging` 题上未传 `--cov-fail-under=0`，触发了仓库 `pyproject.toml` 的 `fail_under = 100`，导致测试全过仍返回 `rc=1` 并被回滚。

**v2.3 Roadmap 备忘（v2.2 暂不实现、不改动当前基准脚本）**：
1. 基准公平性对齐：为 Arm B 补充 `--cov-fail-under=0` 后再做独立对比重验；
2. MCP `test_exemplars` 增强：向本地 Agent 提供更贴合目标测试文件夹具/调用方式的示例以降低 API 幻觉写挂率。

---

## 11. v2.3 Clean Controlled Benchmark & v2.3.1 Negative Ablation

本节记录 `v2.3`（`dc43f68` / `e14ceeb`，`diffguard==2.3.0`）的干净同日三组对照盲测结果，以及针对 Turn 1 前置注入 `test_exemplars` 的 `v2.3.1` 受控负结果消融。全部实验参数统一为 `model=deepseek-chat`、`temperature=0.0`、`max_turns=3`、`rep=1`，覆盖 `benchmarks/v2_tasks.json` 中全部 20 道 OSS 真实修复任务。原始单题 JSON 按 `.gitignore` 约定仅保留于本地 `benchmarks/results/v23_oss_clean_runs/` 与 `v231_oss_arm_c_runs/`（未覆盖 `v2_runs/` 与 `v21_oss_*`）。

### 11.1 Arm B 公平性勘误与复核

- **勘误**：v2.1 历史 `v2_runs/` 中 Arm B 的 `pytest --cov` 命令漏传 `--cov-fail-under=0`，导致 `packaging` 仓库触发 `pyproject.toml` 中的 `fail_under = 100`，即使测试全过也返回 `rc=1` 并被误回滚。
- **修复与复核**：v2.3 在 `_build_arm_b_cov_cmd` 补齐 `--cov-fail-under=0` 并同日重跑 60/60 干净三组对照。复核 `packaging` 全部 6 题：
  - `packaging_0efe21aa` 由 `MISS -> CATCH`（实测 `7921 passed, 1 skipped`，`rb=0/1`，误回滚彻底消除）；
  - 其余 4 题回滚（`5a7d3386`: `9 failed`、`8efde605`: `1 failed`、`a03bde12`: `5 failed`、`f91ea793`: `1 failed`）均为真实测试失败，**0 例**因 `fail_under=100` 误回滚；
  - `packaging_cd91074b` 在 Arm A 与 Arm B 均 3 轮未产出闭合代码块（`ctok=24,576`、`tool=0.0s`）。

### 11.2 v2.3 三组干净主表（`v23_oss_clean_runs/`，60/60）

| 指标 | Arm A（原生 `pytest`） | Arm B（修复版 `--cov-fail-under=0`） | Arm C（v2.3） |
| :--- | :---: | :---: | :---: |
| 总捕获率 | **`11/20 (55.0%)`** | `8/20 (40.0%)` | **`11/20 (55.0%)`**\* |
| 双侧精确 McNemar `p` | — | `B vs A`: `p=0.3750`（不显著） | `C vs A`: `p=1.0000`（不显著，2 胜 2 负）<br>`C vs B`: `p=0.4531`（不显著，5 胜 2 负） |
| 全量 `prompt_tokens`（vs A） | `216,726` | `205,152 (-5.3%)` | `214,603 (-1.0%)` |
| 全量 `completion_tokens`（vs A） | `53,627` | `51,125 (-4.7%)` | **`24,556 (-54.2%)`** |
| 全量 API 费用（vs A） | `$0.1175` | `$0.1116 (-5.0%)` | **`$0.0850 (-27.7%)`** |
| **19 题 `ctok`**（剔除 `packaging_cd91074b`） | `29,051` | `26,549 (-8.6%)` | **`20,911 (-28.0%)`** |
| **19 题费用**（剔除 `packaging_cd91074b`） | `$0.0805` | `$0.0746 (-7.3%)` | **`$0.0742 (-7.9%)`** |
| 累计 `tool_elapsed_sec` P50 / P95 / 均值 | `2.52s / 10.88s / 3.59s` | `5.16s / 23.96s / 8.35s` | `8.24s / 31.72s / 10.82s` |
| 末轮回滚率（`rb_final / 20`） | `6/20 (30.0%)` | `9/20 (45.0%)` | `6/20 (30.0%)` |
| 全轮次回滚总次数 | `23` | `30` | `26` |

- **\*异常披露**：`packaging_0efe21aa__C__r1` 在 Turn 1 发生 1 次 DeepSeek API `ReadTimeout`（`turns=1, cost=$0.0, fixed=False, caught=False`）；按有效完成题口径为 `11/19`。
- **离群题与成本诚实披露**：`packaging_cd91074b` 在 Arm A 与 Arm B 各消耗 `ctok=24,576` / `$0.0370`（`tool=0.0s`，3 轮未闭合代码块），Arm C 消耗 `ctok=3,645` / `$0.0108`，**单一离群题即贡献了 A vs C 约 81% 的费用差（`$0.0262 / $0.0325`）**。剔除该单题后，其余 19 题估算费用基本持平（Arm A `$0.0805` vs Arm C `$0.0742`）；因此不应将结果表述为“跨任务普遍大幅省钱”，“输出 Token 下降趋势”仅作为当前单模型小样本下的观察项，尚待多模型与更大样本继续验证。
- **统计显著性边界**：全部配对双侧精确 McNemar 检验均满足 **`p >= 0.3750`**，**未达 `p < 0.05` 统计显著**。
- **本地工具性能演进（v2.1 → v2.3 Arm C）**：
  - 累计 `tool_elapsed_sec`：P50 **`13.14s → 8.24s (-37.3%)`**、P95 **`109.03s → 31.72s (-70.9%)`**、均值 **`24.25s → 10.82s (-55.4%)`**（剔除 `packaging_0efe21aa` 后单题最大工具耗时亦由 `108.93s` 降至 `33.37s`）。
  - 自适应覆盖率与缓存：评估轮次中 `cov_context_used=False` 触发占比 **`40.0%`（`8/20`）**；Turn 2+ 跨轮 `KILLED` 缓存单题最高命中 **`12`** 个（`click_07c909f2` Turn 2 工具耗时由 **`6.40s` 降至 `2.41s`**）。
  - `check` 阶段懒触发 `test_exemplars`：`14/20 (70.0%)` 评估轮、`9/20` 题触发，均值 **`570.4`** 字符、最大 **`855`** 字符（始终 `<= 1,200`）。

### 11.3 v2.3.1 受控负结果消融（Why We Rejected Upfront Turn-1 Exemplar Injection）

- **实验动机**：排查 v2.3 `turn_logs` 发现 5 道题（`click_047adef2`、`packaging_5a7d3386`、`typer_06fce7dc`、`typer_dfb21ad0`、`packaging_cd91074b`）因 3 轮 `pytest` 全挂回滚从未进入 `diffguard_check_diff`，导致 `test_exemplars` 在这 5 题上全程为 `0` 字符。为此设计受控消融 `v2.3.1`：将 `test_exemplars` 前移至 Turn 1 `diffguard_mutation_hints`（先经 0-LLM 先验门禁确认 5/5 均取得 `290–641` 字符真实范例），仅重跑 Arm C 20 题（`v231_oss_arm_c_runs/`，`20/20` 零超时、零重试，总费用 `$0.0908`）。
- **实测对比（v2.3 vs v2.3.1 Arm C）**：

| 指标 | Arm C（v2.3，仅 `check` 懒触发） | Arm C（v2.3.1，Turn 1 前置注入） | 变化 |
| :--- | :---: | :---: | :---: |
| 总捕获率 | **`11/20 (55.0%)`**（含 1 次超时） | `10/20 (50.0%)`（0 超时） | `-1`（McNemar `p=1.0000`） |
| 全量 `prompt_tokens` | **`214,603`** | `247,619` | **`+15.4%`** |
| 全量 `completion_tokens` | `24,556` | `21,794` | `-11.2%` |
| 19 题费用（剔除 `packaging_cd91074b`） | **`$0.0742`**（vs A `-7.9%`） | `$0.0803`（vs A `-0.2%`） | 费用优势被抵消 |
| 5 道原 `3/3` 回滚题捕获转化 | `0/5` | **`0/5`**（仅 `click_047adef2` / `packaging_5a7d3386` 回滚降至 `1/2`、`1/3`） | 0 翻盘 |
| 逐题得失 | — | 增益：`packaging_0efe21aa`（无超时恢复 `CATCH`）<br>退化：**`rich_73ee8232`**（`rb=2/2`）、**`typer_8e75bc35`**（`rb=1/3`） | 净 `-1` |

- **工程结论**：
  1. 无条件在 Turn 1 前置注入 `test_exemplars` 虽打破了 Catch-22（`hints_exemplars_chars` 覆盖 `20/20` 题、均值 `626.5` 字符，且 `cov_context_used=False` 升至 `12/22=54.5%`、跨轮缓存命中增至 `20`），但**并未提升捕获率**（5 道原 `3/3` 回滚题 `0/5` 翻盘），反而引入旧断言锚定噪音（`rich_73ee8232` 等 2 题退化）并拉高 `prompt_tokens +15.4%` 抵消 19 题成本优势。
  2. 因此 **v2.3 正式版拒绝 Turn 1 无条件注入**：保留 `target_test_files` 与纯静态符号发现 `_discover_static_test_files` 能力，但将 `diffguard_mutation_hints` 的范例输出收敛为 **`include_exemplars: bool = False` 按需开关**，基准脚本恢复 v2.3 干净对照协议（仅保留 `turn_logs` 观测与单次瞬时 `ReadTimeout` 重试保护），守住确定性验证内核的最小上下文边界。

---

## 12. DiffGuard v2.4 正确性修复、亚秒级快路径与评测校准（0-LLM 实测）

本节记录 `v2.4` Phase 1–3 的 0-LLM 确定性工程改进与实测验证（**0 次 LLM API 调用**；未改动 `src/diffguard/mutation/operators.py`）。

### 12.1 Phase 1（`d4ebeb9`）：P0 门禁正确性与入口预算收口
1. **废除暖缓存免跑放行权**：取消历史 `mutant_kill_cache` 命中即跳过执行判 `KILLED` 的行为（`cached_killed_total=0`），每次 `KILLED` / `PASS` 均须来自本轮真实执行；`conftest.py` 或共享依赖变化时显式保留局部范围降级原因。
2. **解耦历史路由与当轮覆盖率**：`IndexStore` 历史覆盖仅用于已执行行的测试排序，严禁回填当轮 `line_coverage` / `uncovered_lines_by_file` 或将 `NO_COVERAGE` 洗白为 `SURVIVED`。
3. **无分支诚实返回 `N/A`**：变更行可测分支总数 `total_branches == 0` 时，`branch_coverage` 返回 `None`（Markdown 渲染为 `N/A`，门禁不误报）。
4. **入口 `deadline` 全流程约束**：将请求级 `deadline` 前移至管道入口并移除越界下限，剩余预算不足时提前收口返回 `PARTIAL` / `truncated=True`。

### 12.2 Phase 2 & 2.5（`50271e0` + 微修）：快路径引擎与 0-LLM 实测
- **核心机制**：`FAST_ADDED_NODEIDS` 精确新增测试快路径（绕过冷建 `CallGraph`，存在未跑原有测试时诚实降级为 `PARTIAL_FAST_NODEID_SCOPE`）、预热一次性空白温进程池（`warm_worker.py`，仅预导入 `pytest` + 标准库、用完即 `os._exit(0)`）、PEP 669 `sys.monitoring` 增量行命中、函数体 `Mutant Schemata`（`schemata.py`，含基线行号映射与 6 条安全回退红线）。
- **Phase 2.5 打点与两处纯浪费微修**（`click_7e2545f4`，温探针缓存命中）：
  1. `warm_worker.py` 在 `current != 0` 变异体失败时不再调用 `call.excinfo.getrepr(style="short")`，同时 `orchestrator.py` 在快路径 `pytest_args` 附加 `--tb=no`（基线失败仍由插件直接提取完整 traceback）：变异环总耗时 **`1,302.00ms → 26.00ms`（`-98.0%`）**；
  2. `schemata.py` 由整文件 `ast.parse`（8× 全解析 130KB `core.py` 约 `123ms`）改为仅切片解析目标函数体（含自动回退全文件解析）：`build_schemata_plan` **`230.18ms → 102.05ms`（`-55.7%`）**。

**0-LLM 5 次重复实测表（`DiffGuardMCPServer.diffguard_check_diff`，温进程就绪前台）**：

| 真实 OSS 题目 | Phase 2 初版 P50 / P95 | Phase 2.5 微修后 P50 / P95 | 变异环 P50 | `sys.monitoring` 行覆盖 | 逐变异体等价率（状态+异常类型） | 门禁作用域 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `click_7e2545f4`（8 变异体） | `2,998.34ms` / `3,338.09ms` | **`1,651.09ms` / `1,904.28ms`** (`-44.9%`) | `1,302ms → 26ms` | `100%` 一致（`1.0`） | **`8/8 (100%)`** | `PARTIAL` (`FAST_ADDED_NODEIDS`) |
| `packaging_5a7d3386`（4 变异体） | `1,036.35ms` / `1,103.87ms` | **`817.92ms` / `915.07ms`** (`-21.1%`) | `199ms → 4ms` | `100%` 一致（`1.0`） | **`4/4 (100%)`** | `WARN` (`FAST_ADDED_NODEIDS`) |

> 注：`packaging_5a7d3386` 的 Phase 1 基线（禁用快路径/温进程/Schemata）P50 为 `12,586.00ms`（Phase 2.5 提速约 **`15.4×`**）。`click_7e2545f4` 其余开销主要来自 130KB 大文件固有成本（`MutantGenerator` ~`393ms`、`detect_deleted_logic_alerts` ~`260ms`、`DiffContext` ~`161ms`、pytest 启动收集 ~`560ms`），按实测剪枝原则不做过度工程化。

### 12.3 Phase 3：报错驱动修复上下文、Benchmark 校准与隔离边界收紧
1. **失败态最小修复上下文（`src/diffguard/sandbox/error_context.py`）**：纯 AST/stdlib，仅在基线测试失败时触发（成功路径与首轮 `hints` 绝不注入，总计 `<=800` 字符，严禁附带任何旧测试断言）：覆盖 `TypeError`（真实函数/方法签名与默认值）、`ImportError`/`AttributeError`（模块 `__all__`/公开导出与类公开方法）、`fixture '...' not found`（父目录链 `conftest.py` fixture 与 `scope`）。
2. **Benchmark 脚本与真值计分 5 项校准**（`benchmarks/screen_dataset.py`、`benchmarks/run_v2_benchmark.py`、`benchmarks/analyze_v2_results.py`）：
   - 全量回退修复提交触及的**全部**测试文件及测试资产（0-LLM 核验：`click_71f2bafa` 无 `test_style.py` 差异、`typer_dfb21ad0` 已清除 `tests/assets/type_error_rich.py`）；
   - 协议已指定唯一目标测试文件时，不在 hints 提示中输出冲突的 `TARGET_TEST_FILES`（产品侧亦标注为可选建议路径）；
   - 格式化器完整透传 `mutation_status`、`semantic_blind_spot_hint`、`truncated`、`execution_scope`、`unrun_scope_note` 与 `repair_context`，0 变异体且 0 删除告警时显式输出“未验证行为差异（盲区）”，绝不折叠为 `score=None`；
   - 真值计分改为轻量 pytest 节点级插件：仅当同一新增 `nodeid`（排除同名函数遮蔽）在修复版通过且在旧版 **`call` 阶段**稳定失败才计 `caught=True`（空 `pass` + 旧版 `setup` `TypeError` 最小反例实测判定 `caught=False` / `setup_error`）；
   - 重试时累计保留每次尝试的 Token、估算费用与墙钟/工具/LLM 耗时（含 `attempts` 明细）。
3. **本地 `audit-ro` 隔离边界澄清**：明确将其定位为**面向可信仓库的防误写保护与导入时代码替换**；Python 官方 `sys.addaudithook` 不适合作为安全沙箱，普通无替换基线不挂载该钩子，不可信代码应运行在独立受限环境中。

---

## 13. v2.4 Calibrated 3-Arm OSS Benchmark (`5d47e13`, 20 Tasks)

本节记录 `v2.4` 校准后的同批次三臂盲测实测结果（提交 `5d47e13`，`model=deepseek-chat`、`temperature=0.0`、`max_turns=3`、`rep=1`，20 道 OSS 真实修复任务共 `60/60` 零异常、`0` `DataError`、`0` `pluggy` 帧、`0` 截断、`0` API 超时）。原始 JSON 按 `.gitignore` 规则保存在本地 `benchmarks/results/v2.4_calibrated/`（未修改历史 `v2_summary.json` / `v2_results.csv`）。

### 13.1 与历史 v2.3 评测协议的关键差异

为消除 v2.3 中已审计出的评测偏差，本轮采用以下更严格的协议（**两代数值不可直接混为一谈**）：
1. **彻底回退测试资产**：修复提交新增/修改的全部测试文件及辅助资源（如 `click_71f2bafa` 额外测试文件、`typer_dfb21ad0` `tests/assets/`）均回退至父提交。
2. **消除路径冲突与透传盲区**：协议指定唯一目标测试文件时不再在 `hints` 中输出冲突的 `TARGET_TEST_FILES`；格式化器完整透传 `mutation_status`、`execution_scope`、`unrun_scope_note`、`truncated`、`semantic_blind_spot_hint` 与 `repair_context`。
3. **严格节点级真值计分**：仅当同一新增 `nodeid`（排除同名函数遮蔽）在修复版通过、且在父提交旧源码的 **`call` 阶段**稳定失败，才计入 `caught=True`（`setup_error`/`collection_error`/`timeout` 单独归类）。
4. **隔离 `.coveragerc` 对齐**：在 `LocalSandboxRunner` 与 Arm B 中统一对齐 `branch=True` 与 `parallel=True`（根治 `typer_dfb21ad0` 子进程 `coverage run` 导致的 `DataError`）。
5. **执行范围差异披露**：Arm A / B 运行 `TARGET_TEST_FILES`（整目标测试文件）；Arm C 直连 `diffguard_check_diff`（无预检整文件跑测），命中白名单的 10 题走 `FAST_ADDED_NODEIDS`（仅跑新增 `nodeid`），其余 10 题走 `ON_DEMAND_LOCAL`。

### 13.2 主表（全量 20 题、去离群 19 题与共同完成 7 题）

| 样本 / 臂 | 严格 `call` 捕获数 (率) | 工具耗时 P50 / P95 | 总墙钟 P50 / P95 | 输入 Token | 输出 Token | 总估算费用 (USD) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **全量 20 题 — Arm A**（原生 `pytest`） | **10/20 (50.0%)** | `2.74s` / `13.11s` | `15.18s` / `69.35s` | 226,823 | 58,354 | `$0.1254` |
| **全量 20 题 — Arm B**（`pytest --cov --cov-fail-under=0`） | **10/20 (50.0%)** | `8.69s` / `30.45s` | `16.40s` / `48.30s` | 184,847 | 24,134 | `$0.0765` |
| **全量 20 题 — Arm C**（v2.4 `diffguard_check_diff`） | **8/20 (40.0%)** | `7.22s` / `18.35s` | `20.35s` / `38.07s` | 242,940 | 31,961 | `$0.1008` |
| *剔除 `packaging_cd91074b`（19 题）— Arm A* | `10/19 (52.6%)` | — | — | 189,911 | 33,778 | `$0.0884` |
| *剔除 `packaging_cd91074b`（19 题）— Arm B* | `10/19 (52.6%)` | — | — | 165,354 | 19,316 | `$0.0659` |
| *剔除 `packaging_cd91074b`（19 题）— Arm C* | `7/19 (36.8%)` | — | — | 216,608 | 27,446 | `$0.0887` |
| *三臂共同完成 7 题¹ — Arm A* | `5/7 (71.4%)` | `1.34s` / `4.89s` | `8.61s` / `18.95s` | 41,545 | 5,471 | `$0.0172` |
| *三臂共同完成 7 题¹ — Arm B* | `7/7 (100.0%)` | `3.37s` / `11.53s` | `9.67s` / `24.84s` | 40,094 | 4,139 | `$0.0154` |
| *三臂共同完成 7 题¹ — Arm C* | `6/7 (85.7%)` | `7.82s` / `16.86s` | `18.04s` / `33.09s` | 61,698 | 7,387 | `$0.0248` |

¹ 共同完成题（三臂均无报错、无超时、`fixed_passed=True` 且 `added_nodeids_count > 0`）：`click_07c909f2`、`click_71f2bafa`、`click_f58ca3e8`、`packaging_0efe21aa`、`rich_39ee57df`、`typer_4e70e62d`、`typer_8e75bc35`。

- **精确双侧 McNemar 检验**：`C vs A`: `p = 0.6875`（`n01=2, n10=4`）；`C vs B`: `p = 0.6875`（`n01=2, n10=4`）；`B vs A`: `p = 1.0000`（`n01=4, n10=4`）。**未达到统计显著差异**。
- **Arm C 分作用域单轮工具耗时**：`FAST_ADDED_NODEIDS` 命中 `10/20` 题（`26/48` 轮次），单轮工具 P50 **`1.308s`**、P95 `2.151s`、max `2.328s`；`ON_DEMAND_LOCAL` 命中 `10/20` 题（`22/48` 轮次），单轮工具 P50 `5.157s`、P95 `9.562s`、max `10.965s`。
- **真值分类分布**：三臂均 `0` 例 `setup_error` 与 `0` 例 `collection_error`。`caught_call_failure` / `no_added_nodeids` / `passed_on_buggy` / `timeout` 分别为：Arm A `10/6/3/1`、Arm B `10/8/2/0`、Arm C `8/10/2/0`。

### 13.3 三项核心诚实结论

1. **成本与离群值**：全量 20 题中单一离群题 `packaging_cd91074b` 占 Arm A 总费用的 **29.5%**（`$0.0370 / $0.1254`），占 `C - A` 费用差（`-$0.0247`）的 **101.0%**（`-$0.0249`）。剔除该题后，其余 19 题 Arm C（`$0.0887`）与 Arm A（`$0.0884`）成本基本持平，**均高于 Arm B（`$0.0659`）**。共同完成 7 题中 Arm C 多出的 `+20,153`（vs A，+48.5%）/ `+21,604`（vs B，+53.9%）输入 Token 主要源于 3 题多跑 1 轮迭代（占约 67%–72%）及单题 `click_07c909f2` 的 Turn 1 长 `mutation_hints`（占约 20%–25%）。
2. **最大瓶颈是盲写可运行率而非变异算子**：在无代码搜索能力的盲写场景下，Arm C 有 `10/20` 题全轮回滚导致 `no_added_nodeids`（`33/48` 轮次 `SKIPPED_BASELINE_FAILED`），而 Arm A / B 分别为 `6/20` 与 `8/20`。在通过基线验证的题目中，Arm C 捕获 **`8/10`**，与 Arm A（`10/13`）及 Arm B（`10/12`）处于同一区间；`FAST_ADDED_NODEIDS` 失败轮次已核验保留了完整文件路径、精确行号与 `E   ...` 异常行，无 `--tb=no` 丢栈问题。
3. **校准后发现并已在 `v2.4.0` 修复的 2 处 0-LLM 缺陷（未重跑旧 20 题以防过拟合）**：
   - **`error_context.py` `--showlocals` 误匹配**：`packaging_5a7d3386` 3 轮的 `InvalidRequirement` 报错因 pytest `--showlocals` 打印 `<[AttributeError(...) raised in repr()]>` 被 `_CLS_ATTR_RE` 误触发（258c 无关类方法），而 `typer_b9b2fb21` 唯一有效的 1 次 `TypeError` 触发确实在下一轮修好了签名。`v2.4.0` 已过滤 `raised in repr()` 行并收窄 `_CLS_ATTR_RE` 匹配范围。
   - **测试文件纯新增 `import` 拦截**：诊断显示 10 道 `ON_DEMAND_LOCAL` 回退题中有 **6/10** 仅因测试文件顶部纯新增 `import` 被 `_lines_strictly_inside_spans` 误杀（其余 3 题改了 `pyproject.toml` 命中 `is_critical_config`，1 题改了源码模块级常量）。`v2.4.0` 已放行纯新增、非通配符、不遮蔽已有符号的测试 `import` 语句，经 0-LLM 静态探针核验 6/6 全部转为 `eligible=True`（20 题理论快路径覆盖率由 `10/20` 升至 **`16/20`**）。**为避免针对同一 20 题过拟合调参，本轮未对旧 20 题重跑付费基准。**
