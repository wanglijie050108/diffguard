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
