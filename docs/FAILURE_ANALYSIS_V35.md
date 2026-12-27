# DiffGuard v3.5.0 失败归因与跨版本缺陷档案（`frozen80` 0-LLM 复盘）

> **状态更新（`v3.5.1`）**：本文记录的 `DG-OPEN-01..04`（以及 `v3.5.1` Gate 2 预检新发现的 `DG-OPEN-05`：`capsys`/`capfd` `-p no:capture` 兼容修复）均已在 **`v3.5.1`** 中修复并完成验证，详见 [`BENCHMARK.md`](BENCHMARK.md) §18。
>
> **文档定位**：在 `v3.5.0` 正式冻结发布后，对 `frozen80`（`N=80`，`320/320` 干净运行）全部原始轨迹进行的 **0-LLM 只读复盘**，并将 `v3.1.0 → v3.5.0` 已修复缺陷与新发现开放项沉淀为统一索引，供后续 `v3.6+` 排期参考。
>
> **原始数据来源**：
> - `benchmarks/results/v3_stat_study/v35_frozen80_4arm/results.json`
> - `benchmarks/results/v3_stat_study/v35_frozen80_4arm/summary.json`
> - `docs/BENCHMARK.md`（§16–§17 历史演进与 `frozen80` 独立主表）
> - 实验配置：冻结运行时 commit `a04e968`（发布为 `v3.5.0`），`deepseek-chat (temperature=0.0, max_turns=3)`，`--independent-turn1`，`8` 个 OSS 仓库（`Tier A=33 / B=16 / C=31`，合计 `N=80`）。
>
> **防污染声明（严格遵守）**：`v3.5.0` 已在本复盘前完成封存与 Release 发布；因 `frozen80` 的失败日志现已被人工审阅，**未来基于本文档做出的任何 `v3.6+` 改动，均必须在全新未接触的冻结留出集上验证，严禁将 `frozen80` 再次作为盲测集报告**。同时，`v3.1.0 → v3.4` 历史 `dev60` / `holdout80` / `N=200` 均属迭代诊断集，不与 `frozen80` 混算。

---

## 一、`frozen80` 全部 `C2=0` 失败样本定量归因（`14 / 80`）

`v3.5.0`（`C2`）在 `frozen80` 上捕获 `66/80 (82.50%)`，共 `14` 道未捕获（其中 `10` 道 `passed_on_buggy`、`3` 道 `no_passing_tests`、`1` 道 `fixed_failed`）。

### 1.1 根因频次汇总表（互斥分类，合计 `14 / 14 = 100%`）

| 根因大类 | 频次 | 占 `C2=0` 比例 | 包含样本 | 关键说明 |
| :--- | :---: | :---: | :--- | :--- |
| **1. 确定性内核缺陷 / 裁决策略漏洞** | `2` | `14.3%` | `attrs_88e2896c`, `httpx_9ae170a9` | `attrs_88e2896c` 占 `A_HEAD > C2` 全部失血（`1/2 = 50%`）；`httpx_9ae170a9` 为 `MIXED` diff 假 `PASS` |
| **2. 诊断信号与上下文切片盲区** | `4` | `28.6%` | `validators_4db9c176`, `validators_d9ec2ff6`, `marshmallow_252090c7`, `wtforms_9d28a1e1` | `DID NOT RAISE` 缺返回值快照 `3/14 (21.4%)`（注：`validators_9110f54a` 首轮也受此影响）；mock/fixture 属性试错 `1/14 (7.1%)` |
| **3. 复杂业务语义 / 3 轮预算耗尽** | `6` | `42.9%` | `marshmallow_19ca8dce`, `validators_9110f54a`, `validators_f3f880bc`, `validators_f8c4a0f0`, `werkzeug_884437ae`, `marshmallow_94234acd` | 含 `5` 道全臂 `0/4` 难题 + `1` 道 `C2` 诊断准确但未收敛的 `marshmallow_94234acd`（`A`/`A_HEAD` 胜） |
| **4. 非内核因素（输出格式 / GT 全文件差异）** | `2` | `14.3%` | `validators_25fcef05`, `structlog_79032b3f` | `validators_25fcef05` 3 轮均未输出 fenced Python 代码块（`tool=0ms`）；`structlog_79032b3f` 4 臂均单测 `PASS` 但 GT 全文件 `fixed_failed` |
| **合计** | **`14`** | **`100.0%`** | — | — |

### 1.2 14 道 `C2=0` 逐题明细表

| # | `task_id` | Tier | 其他胜出臂 | `t1_status` | 轮次 | `total_tool_ms` | `gt_failure_category` | 关键日志摘录 | 根因分类 |
| :---: | :--- | :---: | :--- | :--- | :---: | ---: | :--- | :--- | :--- |
| 1 | `attrs_88e2896c` | A | `A_HEAD` | `t1_weak_oracle` | 3 | `4,904` | `passed_on_buggy` | T1–T3 均报 `DIFF_NOT_ASSERTED: _make_cached_property_getattr returned NEW=<function wrapper.<locals>.__getattr__ at 0x...> vs OLD=<function ... at 0x...>` | **内核缺陷**（`hot_worker.py:1493` 未归一化内存地址指针，`repr` 差异触发假阳性误判） |
| 2 | `httpx_9ae170a9` | B | 无 (`0/4`) | `t1_new_failed` | 2 | `1,240` | `passed_on_buggy` | T2 `PASS \| NEW_SYMBOL_MUTANTS_KILLED (SIGNATURE_OR_SYMBOL_ABSENT_ON_HEAD:NameError missing added symbol 'is_safe' on HEAD) \| boundary=3/3` | **裁决漏洞**（`_kernel_shared.py:248-250` 在 `MIXED` diff 下因新增 helper `is_safe` 缺失于 `HEAD` 而放行 `PASS`，未验证被修改的既有入口 `quote`） |
| 3 | `validators_4db9c176` | C | `A_VANILLA` | `t1_new_failed` | 3 | `3,855` | `no_passing_tests` | T1–T3 均报 `Failed: DID NOT RAISE ValidationError`，`locals=valid='a3f4b2'`，无返回值提示 | **诊断盲区**（`DID NOT RAISE` 缺实际返回值快照，模型 3 轮未切换 `validators` 返回 `ValidationError` 对象的断言写法） |
| 4 | `validators_d9ec2ff6` | C | `A_VANILLA` | `t1_new_failed` | 3 | `4,433` | `no_passing_tests` | T1/T3 报 `DID NOT RAISE ValidationError`；T2 试错 `is False` 报 `ValidationError(...) is False` 后又退回 `pytest.raises` | **诊断盲区**（同上，`DID NOT RAISE` 未展示返回对象类型与值，导致来回摇摆） |
| 5 | `marshmallow_252090c7` | A | 无 (`0/4`) | `t1_new_failed` | 3 | `3,642` | `passed_on_buggy` | T1–T3 均报 `Failed: DID NOT RAISE ValidationError`（`with pytest.raises(ValidationError)`），`diff_cov=1/1 ALL_HIT` | **诊断盲区**（`DID NOT RAISE` 未展示实际返回结果，模型 3 轮原地重复） |
| 6 | `wtforms_9d28a1e1` | B | 无 (`0/4`) | `t1_new_failed` | 3 | `1,666` | `passed_on_buggy` | T1 `AttributeError: 'Field' object has no attribute 'id'`；T2 `AttributeError: 'Field' object has no attribute '_value'`；T3 才进入断言差异 `checked="False"` | **上下文盲区**（手工构造 mock `Field` 缺少所需属性，前 2 轮耗在补属性） |
| 7 | `marshmallow_19ca8dce` | B | 无 (`0/4`) | `t1_new_failed` | 3 | `3,981` | `passed_on_buggy` | T1 `ValidationError`；T2 `{'const': None} == {'const': 'foo'}`；T3 `WEAK_ORACLE` (`SIDE_EFFECT_NOT_ASSERTED: Constant.__init__ ...`) | **语义/轮次耗尽**（4 臂全败，Turn 3 才首次通过 `NEW` 并进入 `WEAK_ORACLE`） |
| 8 | `marshmallow_94234acd` | B | `A`, `A_HEAD` | `t1_new_failed` | 3 | `1,415` | `passed_on_buggy` | T1–T3 均已给出精确 `AssertionError` diff、`locals` 及 `also_failed`（T2 `TypeError: object of type 'NoneType' has no len()`），模型仍未收口 | **语义/轮次耗尽**（诊断信号完整，`C2` 与 `A_HEAD` 在 Turn 3 的断言预期分歧） |
| 9 | `validators_9110f54a` | C | 无 (`0/4`) | `t1_new_failed` | 3 | `9,772` | `passed_on_buggy` | T1 `DID NOT RAISE ValidationError`；T2–T3 转为 `COLD_WEAK_ORACLE: test passed identically on both NEW and HEAD` | **语义/轮次耗尽**（4 臂全败；注：T1 也消耗在 `DID NOT RAISE` 无返回值快照） |
| 10 | `validators_f3f880bc` | C | 无 (`0/4`) | `t1_new_failed` | 3 | `9,696` | `passed_on_buggy` | T1 `ValidationError(...) is False`；T2 `COLD_WEAK_ORACLE (boundary=3/3)`；T3 `assert <function url at 0x...> is url` | **语义/轮次耗尽**（4 臂全败，模型未区分 `url` 错误返回语义与包装引用） |
| 11 | `validators_f8c4a0f0` | C | 无 (`0/4`) | `t1_weak_oracle` | 3 | `21,644` | `passed_on_buggy` | T1–T3 均精准报出 `survived=L92:BoolOp_OrToAnd(not value or re.search(...) -> not value and re.search(...))`，模型仍未构造区分输入 | **语义/轮次耗尽**（4 臂全败；同时暴露 Tier C 串行变异耗时 `21.6s`） |
| 12 | `werkzeug_884437ae` | A | 无 (`0/4`) | `t1_new_failed` | 3 | `3,715` | `passed_on_buggy` | T1/T3 断言预期错误；T2 `SAME_OUTPUT: MapAdapter.build returned identical '/foo' on NEW & OLD` | **语义/轮次耗尽**（4 臂全败，`MapAdapter` URL 构建布尔逻辑复杂） |
| 13 | `validators_25fcef05` | C | `A` | `t1_new_failed` | 3 | `0` | `no_passing_tests` | T1–T3 均 `SYNTAX_ERROR: empty or missing ```python ... ``` code block`（`A_VANILLA` 与 `A_HEAD` 同样 `tool=0ms`） | **非内核因素**（LLM 输出格式失败，DiffGuard 未被调用） |
| 14 | `structlog_79032b3f` | C | 无 (`0/4`) | `t1_weak_oracle` | 1 | `4,370` | `fixed_failed` | 4 臂均在 T1 通过隔离的 2 条新增测试（`C2` 为 `CAUGHT_HEAD_DIFF`、`A_HEAD` 为 `OLD_FAILED`），但 GT 全文件 `tests/test_output.py` 失败 | **非内核因素**（单测隔离与全文件 GT 差异；`[待验证假设]` 全局 `WRITE_LOCKS = WeakKeyDictionary()` 与文件内其他测试存在共享状态/GC 交互） |

---

## 二、`t1_weak_oracle` 子集全量复盘（`7 / 80`：`4` 救回 vs `3` 未救回）

| 状态 | `task_id` | Tier | 终局轮次 | 关键反馈与机理 |
| :---: | :--- | :---: | :---: | :--- |
| **救回** | `marshmallow_f07eadc8` | C | T2 | T1 报 `WEAK_ORACLE \| diff_cov=0/2 UNREACHED: src/marshmallow/validate.py:107` + `COLD_WEAK_ORACLE` → T2 直接覆盖变更行并捕获 `HEAD` 差异 |
| **救回** | `python-dotenv_c68e78fe` | C | T2 | T1 报 `WEAK_ORACLE \| diff_cov=7/8 PARTIAL; unreached: src/dotenv/main.py:40` + `COLD_WEAK_ORACLE` → T2 补测未到达分支并捕获差异 |
| **救回** | `werkzeug_afc4ea7b` | A | T2 | T1 报 `SAME_OUTPUT: Headers.__str__ returned identical 'X-Test: 1\r\nX-Test: 2\r\n\r\n' on NEW & OLD` → T2 构造分歧输入通过 |
| **救回** | `wtforms_b51f66d3` | A | T3 | T1–T2 均报 `SIDE_EFFECT_NOT_ASSERTED: FieldList._rename_entry executed changed line(s) and returned None` → T3 改为断言副作用通过 |
| **未救回** | `attrs_88e2896c` | A | T3 | **内核缺陷（`DG-OPEN-01`）**：`DIFF_NOT_ASSERTED` 误报函数对象内存地址 `0x...` 不同 |
| **未救回** | `structlog_79032b3f` | C | T1 | **非内核因素**：4 臂 T1 均在隔离单测 `PASS`，但 GT 全文件 `tests/test_output.py` `fixed_failed`（`[待验证假设]` 共享 `WRITE_LOCKS` 交互） |
| **未救回** | `validators_f8c4a0f0` | C | T3 | **模型未收敛**：T1–T3 均已给出精确存活变异体 `L92:BoolOp_OrToAnd`，模型 3 轮未写出区分输入；单题耗时 `21,644ms` |

**小结**：`C2` 在 `t1_weak_oracle` 的救回率为 **`4/7 (57.1%)`**（对比 `A_HEAD 2/9 = 22.2%`、`A 0/5`、`A_VANILLA 0/7`）。若剔除 `DG-OPEN-01` 假阳性与非内核 `structlog` 全文件 GT 差异，当前诊断信号本身对剩余可救样本展现出明显指向性。

---

## 三、优势护城河复盘（`C2=1 & A_HEAD=0`，`8 / 80`）

> 未来做重构或拆分 `hot_worker.py` 时，必须守住以下 `8` 题体现的 `3` 类有效机制。

| 赢球机制 | 数量 | 样本列表 | `C2` 关键作用 |
| :--- | :---: | :--- | :--- |
| **`t1_weak_oracle` 诊断救回** | `3` | `marshmallow_f07eadc8` (C), `python-dotenv_c68e78fe` (C), `wtforms_b51f66d3` (A) | Tier C `diff_cov UNREACHED/PARTIAL` + `COLD_WEAK_ORACLE` 救回 2 题；Tier A `SIDE_EFFECT_NOT_ASSERTED` 救回 1 题（`A_HEAD` 全败） |
| **`t1_new_failed` 多行自适应诊断** | `4` | `python-dotenv_bad5771c` (C), `validators_31a670b6` (C), `werkzeug_f88164a2` (B), `wtforms_996ae17f` (B) | `TypeError` 参数缺失、`AssertionError` 精确左右值/locals、以及 T2 `NEVER_CALLED` → T3 断言收口（注：`validators_31a670b6` 中 `C2` 在 GT 下有效捕获） |
| **独立 Turn-1 直接捕获** | `1` | `wtforms_ae8f4b41` (A) | `C2` Turn 1 直接 `CAUGHT_HEAD_DIFF (boundary=1/1)`；`A_HEAD` 在 `--independent-turn1` 下最终 `passed_on_buggy` |

---

## 四、性能耗时实测打点与瓶颈定位

### 4.1 按 Tier 拆分实测耗时（`frozen80`，中位数 P50）

| Tier | `n` | `C2` 工具 P50 | `C2` 门禁 P50 | `A_HEAD` 工具 P50 | 加速比 (`A_HEAD / C2`) |
| :---: | :---: | ---: | ---: | ---: | :---: |
| **A** | `33` | `1,466 ms` | `1,466 ms` | `5,864 ms` | **`4.00×`** |
| **B** | `16` | `1,592 ms` | `1,592 ms` | `5,938 ms` | **`3.73×`** |
| **C** | `31` | `4,519 ms` | `4,519 ms` | `4,846 ms` | **`1.07×`** |

### 4.2 `C2` 最慢 Top 10 样本（`10 / 10` 均为 Tier C）

| 排名 | `task_id` | Tier | 终局 | 轮次 | `total_tool_ms` | `gate_ms_total` | `wall_ms` |
| :---: | :--- | :---: | :---: | :---: | ---: | ---: | ---: |
| 1 | `validators_f8c4a0f0` | C | `False` | 3 | `21,644 ms` | `21,644 ms` | `34,817 ms` |
| 2 | `python-dotenv_c68e78fe` | C | `True` | 2 | `12,900 ms` | `12,900 ms` | `28,909 ms` |
| 3 | `marshmallow_f07eadc8` | C | `True` | 2 | `9,924 ms` | `9,924 ms` | `29,143 ms` |
| 4 | `validators_9110f54a` | C | `False` | 3 | `9,772 ms` | `9,772 ms` | `19,879 ms` |
| 5 | `attrs_5d6d21aa` | C | `True` | 2 | `9,760 ms` | `9,760 ms` | `26,229 ms` |
| 6 | `validators_f3f880bc` | C | `False` | 3 | `9,696 ms` | `9,696 ms` | `22,107 ms` |
| 7 | `werkzeug_9bdec46f` | C | `True` | 3 | `8,087 ms` | `8,087 ms` | `29,798 ms` |
| 8 | `werkzeug_795f4eaf` | C | `True` | 2 | `6,940 ms` | `6,940 ms` | `23,884 ms` |
| 9 | `python-dotenv_6bdf86ad` | C | `True` | 3 | `5,972 ms` | `5,972 ms` | `23,424 ms` |
| 10 | `werkzeug_f54fe980` | C | `True` | 2 | `5,887 ms` | `5,887 ms` | `25,424 ms` |

### 4.3 真实瓶颈定位

- Tier A/B 热进程路径已经非常快（`1.47–1.59s`，相比 `A_HEAD` 快 **`3.7×–4.0×`**），**绝对耗时拖尾几乎全部来自 Tier C**。
- 根因位于 `src/diffguard/daemon_pool.py:691-710`：当 Tier C 进入 `WEAK_ORACLE` 时，`_run_cold_once()` 在单轮内**串行**拉起最多 `6` 个冷启动 Python 子进程（`NEW` + `OLD` + `settrace` 覆盖率 + 最多 `3` 个整模块 Tier-1 变异体），因此在 `validators_f8c4a0f0` 这种 3 轮都触发 `COLD_WEAK_ORACLE` 的题目上累计达到 `21.6s`。

---

## 五、跨版本结构化缺陷总档案（`v3.1.0 → v3.5.0`）

> 历史行来源标注为「诊断集（`dev60` / `holdout80` / `N=200`）」；新增开放项来源标注为「独立盲测 `frozen80` 事后复盘」。

| ID | 发现版本 / 来源集 | 典型样本 | 症状 | 根因 | 修复版本与文件 | 状态 |
| :--- | :--- | :--- | :--- | :--- | :--- | :---: |
| `DG-FIX-01` | `v3.1.0` / `dev60` 诊断集 | 多个交互式用例 | 子进程读 stdin 挂死 | 热子进程未隔离标准输入 | `v3.2`（`hot_worker.py` `_DontReadFromInput`） | `FIXED` |
| `DG-FIX-02` | `v3.1.0` / `dev60` 诊断集 | pytest 9.x 多轮测试 | Turn 2 报 `FixtureLookupError` | pytest 9.x `FixtureManager._pending_conftests` 状态耗尽 | `v3.2`（`hot_worker.py` `_pending_conftests` 重入队） | `FIXED` |
| `DG-FIX-03` | `v3.3` / `holdout80` 诊断集 | `pluggy` 相关 (`4/9`) | 预加载包遮蔽工作区被测代码 | 热进程提前导入 `pytest`/`pluggy` 污染模块表 | `v3.3`（延迟 `_get_pytest()` + 按 `preloaded_pkgs` 绑定进程） | `FIXED` |
| `DG-FIX-04` | `v3.4` / `N=200` 诊断集 | `pluggy_3d5417a4` | Turn 2 `setup` 崩溃（`assert not self._finalizers`） | 热变异 `PluginManager` 污染宿主 pytest `SetupState` | `v3.5.0`（`daemon_pool.py` `_PYTEST_HOST_RUNTIME_PKGS` 路由 `COLD_ISOLATED`） | `FIXED` |
| `DG-FIX-05` | `v3.4` / `N=200` 诊断集 | `tenacity_78c8d4bc` | 异步测试在 `OLD` 上假阳性 `CAUGHT_HEAD_DIFF` | `asyncio.run()` 清空默认 event loop policy | `v3.5.0`（`hot_worker.py` `_reset_asyncio_event_loop_if_loaded()`） | `FIXED` |
| `DG-FIX-06` | `v3.4` / `N=200` 诊断集 | `packaging_0a85b41e` | Py3.12 多行 `if`/`while` 缺失 `guard=` 追踪 | Py3.12 字节码只触发内部行，不触发首行 | `v3.5.0`（`hot_worker.py` 监控 `range(g_ln, g_end + 1)`） | `FIXED` |
| `DG-FIX-07` | `v3.4` / `validators` 隔离 | `validators` (`0/15`) | GT 与 `A_HEAD` 跑 `OLD` 时仍加载 `NEW` | `src/__init__.py` + `pyproject.toml pythonpath=["src"]` 欺骗映射 | `v3.5.0`（`utils.py` `is_src_layout_root()` + 显式 `-o pythonpath=`） | `FIXED` |
| `DG-FIX-08` | `v3.4` / `unittest` 仓 | `cachetools`, `more-itertools` | 首轮切片残留孤立 `self.` 触发 `NameError` | 切片器未区分 `pytest` 顶层函数与 `unittest.TestCase` | `v3.5.0`（`slicer.py` `_detect_test_style()`, `_contains_orphan_self()`） | `FIXED` |
| `DG-FIX-09` | `v3.5.0` Gate 2 预检 | `structlog_79032b3f` | 导入期读取 `sys.stdout.buffer` 抛 `AttributeError` |  stdout 捕获缓冲未提供只读 `.buffer` 属性 | `v3.5.0`（`hot_worker.py` `_CaptureBuf` 只读 `@property buffer -> io.BytesIO`） | `FIXED` |
| `DG-FIX-10` | `v3.4` / `N=200` 诊断集 | 多道 Tier C `WEAK_ORACLE` | 弱断言无诊断、变异体提示缺失 | Tier C 冷路径未跑整模块 Tier-1 变异体 | `v3.5.0`（`daemon_pool.py` `COLD_WEAK_ORACLE` + `verify_dsl.py` 自适应信封） | `FIXED` |
| `DG-OPEN-01` | `v3.5.0` / `frozen80` 复盘 | `attrs_88e2896c` | `WEAK_ORACLE` 误报 `DIFF_NOT_ASSERTED`（占 `A_HEAD > C2` 的 `50%`） | `hot_worker.py:1493` 直接比较含 `at 0x[0-9a-fA-F]+>` 地址的 `repr` | 待修（`hot_worker.py:1493`） | `OPEN` |
| `DG-OPEN-02` | `v3.5.0` / `frozen80` 复盘 | `httpx_9ae170a9` | `MIXED` diff 假 `PASS`（`NEW_SYMBOL_MUTANTS_KILLED`） | `_kernel_shared.py:248-250` 因新增 helper `is_safe` 缺失于 `HEAD` 直接放行，未校验被改既有入口 `quote` | 待修（`_kernel_shared.py:248-250`） | `OPEN` |
| `DG-OPEN-03` | `v3.5.0` / `frozen80` 复盘 | `validators_4db9c176`, `validators_d9ec2ff6`, `marshmallow_252090c7` | 连续 2–3 轮卡在 `Failed: DID NOT RAISE ...` | 反馈仅报未抛异常，未捕获并展示 `with pytest.raises(...)` 代码块实际返回值与类型 | 待修（`hot_worker.py` / `slicer.py`） | `OPEN` |
| `DG-OPEN-04` | `v3.5.0` / `frozen80` 复盘 | `validators_f8c4a0f0` 等 Top 10 最慢题 | Tier C 工具 P50 `4,519ms`（最慢 `21.6s`） | `daemon_pool.py:691-710` 串行执行最多 `6` 个冷 Python 子进程 | 待修（`daemon_pool.py:691-710`） | `OPEN` |
| `DG-OPEN-05` | `v3.5.0` / `frozen80` 复盘 | `structlog_79032b3f` | 4 臂隔离单测均 `PASS`，但 GT 全文件 `tests/test_output.py` `fixed_failed` | `[待验证假设]` 全局 `WRITE_LOCKS = WeakKeyDictionary()` 与文件内已有测试产生跨用例共享状态/GC 交互 | 待验证（评测底座 / 隔离验证） | `OPEN` |

---

## 六、证据驱动的下一步优化路线图（按 ROI 排序）

### P0：确定性内核 Bug（改动小、无副作用、直接堵住失血口）
1. **`DG-OPEN-01`（`hot_worker.py:1493`）**：在 `DIFF_NOT_ASSERTED` 比较前归一化/剥离 ` at 0x[0-9a-fA-F]+>` 内存地址（或过滤纯对象身份 `repr`），消除闭包/函数返回值的假阳性对比。
2. **`DG-OPEN-02`（`_kernel_shared.py:248-250`）**：收紧 `MIXED` diff（`has_modified_existing=True`）裁决——当 `SIGNATURE_OR_SYMBOL_ABSENT_ON_HEAD` 仅源于测试调用了新增辅助符号（如 `is_safe`）时，不得直接通过 `NEW_SYMBOL_MUTANTS_KILLED` 放行 `PASS`，需确认被修改的既有入口（如 `quote`）也在 `HEAD` 上被区分验证。

### P1：高频诊断杠杆与 Tier C 性能加速
3. **`DG-OPEN-03`（`DID NOT RAISE` 返回值快照）**：针对 `Failed: DID NOT RAISE ...` 场景，捕获并展示 `with pytest.raises(...)` 语句体内的实际返回值与类型（例如 `got ValidationError(...) instead of raising`），直接打断 `validators` / `marshmallow` 类 3 轮空转；同步评估在 `slicer.py` 中补充 `1` 行仓库断言习惯样例。
4. **`DG-OPEN-04`（Tier C `COLD_WEAK_ORACLE` 提速）**：在 `daemon_pool.py:691-710` 中，① 若 `diff_cov == 0`（`UNREACHED`）直接跳过变异体运行（零信息增益）；② 最多 `3` 个独立冷变异子进程改为 `ThreadPoolExecutor(max_workers=3)` 并行执行，预计可显著压缩 Tier C P50 与 `21.6s` 拖尾。

### P2：工程健壮性与可信度拓展（先降风险、再拓泛化）
5. **跨模型与功效验证**：在**全新未接触**的冻结基准集（建议 `N >= 100`）上验证 `Claude` / `Gemini` / `GPT` 等多模型表现，重点确认 `A` / `A_HEAD` vs `C2` 能否在更充分的功效下突破 `p < 0.05`。
6. **模块拆分降复杂度**：在保持当前 `80` 个单测零行为变更的前提下，逐步拆分 `hot_worker.py`（`2,216` LOC），降低后续维护与回归成本。

### 明确不做（防过度工程）
- **不为 `0/4` 复杂语义题堆仓库特判**：如 `validators_f8c4a0f0`（已精确提示 `L92:BoolOp_OrToAnd`）、`werkzeug_884437ae`、`marshmallow_19ca8dce` 属于模型推理/业务理解边界，加脆弱规则只会提高维护成本和过拟合风险。
- **不在验证内核内引入第二层 LLM**：保持 DiffGuard `0-LLM`、确定性、`256c` Schema 与单依赖（`mcp>=1.9.0`）的核心定位。
