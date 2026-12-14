"""Sandbox execution and failure diagnosis domain models."""

from enum import StrEnum

from pydantic import BaseModel, Field


class FailureCategory(StrEnum):
    """失败分类枚举：严格隔离可自愈错误与不可篡改断言的 Test Oracle 冲突。"""

    SYNTAX_OR_IMPORT = "syntax_or_import"  # 语法错误、导包错误、属性名幻觉 -> 可修
    FIXTURE_OR_ENV = "fixture_or_env"  # pytest fixture 缺失、依赖参数错 -> 可修
    MOCK_ERROR = "mock_error"  # mock 路径错误或返回值结构不对 -> 可修
    ASSERTION_MISMATCH = "assertion_mismatch"  # 断言失败 -> 严禁自动改断言
    TIMEOUT = "timeout"  # 死循环或耗时超限
    RUNTIME_CRASH = "runtime_crash"  # 源码抛出未捕获异常 -> 疑似源码 Bug


class FailureDiagnosis(BaseModel):
    """失败分类器的结构化诊断结论。"""

    category: FailureCategory
    failed_test_name: str
    error_summary: str
    traceback_tail: str
    repairable: bool  # False 表示禁止 Agent 篡改断言
    suspected_source_bug: bool = False  # True 表示高度疑似被测源码存在真实 Bug
    reason: str
    oracle_confidence: float | None = None
    differential_verified: bool | None = None
    behavioral_delta: bool = False


class SandboxResult(BaseModel):
    """Docker/本地沙箱单次执行结果。"""

    exit_code: int
    passed_count: int = 0
    failed_count: int = 0
    duration_ms: int
    stdout_tail: str = ""
    stderr_tail: str = ""
    timed_out: bool = False
    diagnoses: list[FailureDiagnosis] = Field(default_factory=list)
