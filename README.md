# DiffGuard

> **Diff-Aware Precision Testing & Agentic Mutation-Gated CI Engine**  
> 代码变更驱动的精准测试选择、受控 AI 自愈与增量变异门禁引擎

## 核心架构

1. **Diff 解析与符号定位 (`diff_engine/`)**：通过 `git diff --unified=0` + `unidiff` + Python `ast` 提取精确的变更行号与函数/方法/类区间。
2. **动静结合精准选测 (`impact/`)**：
   - `tree-sitter-python` + `NetworkX` 静态调用图（SHA256 文件哈希增量缓存 + 有界反向 BFS）
   - `coverage.py` 官方 API（`contexts_by_lineno`）动态行-测试反向索引
   - 高危配置（`conftest.py` / `pyproject.toml` / `settings.py` / 顶层 `__init__.py`）、模块顶层语句修改、索引缺失/过期时自动全量回退兜底。
3. **AST 上下文裁剪与风格对齐 (`context/`)**：按 `40% P0 / 35% P1 / 25% P2` Token 预算分层提取变更体、下游函数签名（剥离实现）与仓库 Fixture/Mock Few-Shot 示例。
4. **安全沙箱与受控自愈状态机 (`sandbox/` & `agent/`)**：
   - 支持无网/只读挂载/限资源的 `DockerSandboxRunner`（不可用时自动降级为隔离临时目录 `LocalSandboxRunner`）
   - **Test Oracle 隔离保护**：仅对语法/导包/Fixture/Mock 等测试侧错误执行最多 3 轮自愈；一旦命中 `AssertionError` 或源码运行时崩溃，立即锁死并停止篡改断言，标记为 `suspected_source_bug` 交由人工裁决
   - Tier-1 / Tier-2 分级路由与硬美元预算熔断。
5. **Diff 级增量 AST 变异门禁与反 Flaky (`mutation/`)**：
   - 自研 10 类 Python AST 单点变异算子（V1 7 类核心 + V1.5 3 类扩展），仅对 PR 变更行注入变异并过滤 Docstring / 日志 / 类型注解 / `__repr__` 等价噪音
   - 联动 RTS 最小测试子集 + `pytest -x` 并发执行
   - 幸存变异体反馈 AI 补强边界断言，并通过 3 轮 `pytest-randomly` 乱序复测拦截脆弱用例。

## 快速上手

```bash
# 安装依赖
uv sync --dev

# 1. 为目标仓库建立静态调用图 + 动态覆盖索引
uv run diffguard index --repo . --test-cmd "pytest"

# 2. 仅执行精准回归测试筛选
uv run diffguard select --repo . --base HEAD~1 --head HEAD --output selected.json

# 3. 执行完整门禁流水线（不调大模型时可加 --no-ai）
uv run diffguard run --repo . --base HEAD~1 --head HEAD --no-ai --report-out report.md
```

## 与手敲分支对比学习

- `main` 分支：完整的 DiffGuard V1.0 标准参考实现。
- `practice` 分支：你自己的手敲练习代码分支。

随时可以用以下命令对比两个分支的差异或切换回去继续手敲：

```bash
git checkout practice          # 切回你的手敲分支继续开发
git diff practice..main -- src/ # 对比某模块代码差异
```
