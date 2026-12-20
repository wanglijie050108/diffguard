"""Git Diff and changed symbol domain models."""

from enum import StrEnum

from pydantic import BaseModel, Field


class ChangeType(StrEnum):
    """变更类型枚举。"""

    ADDED = "added"
    MODIFIED = "modified"
    DELETED = "deleted"


class ChangedSymbol(BaseModel):
    """被 PR 修改或新增的函数/方法/类。"""

    file_path: str
    symbol_name: str  # 例如 "OrderService.calculate_discount"
    symbol_type: str  # "function" | "method" | "class"
    start_line: int
    end_line: int
    changed_lines: list[int] = Field(default_factory=list)
    change_type: ChangeType


class FileDiff(BaseModel):
    """单个文件的变更摘要。"""

    file_path: str
    old_path: str | None = None
    change_type: ChangeType
    added_lines: list[int] = Field(default_factory=list)
    deleted_lines: list[int] = Field(default_factory=list)
    base_lookup_lines: list[int] = Field(
        default_factory=list,
        description="Base-revision anchor lines mapped from diff hunks for coverage lookup",
    )
    is_test_file: bool = False
    is_critical_config: bool = False  # 如 conftest.py / pyproject.toml / settings.py
    has_module_level_changes: bool = False  # 顶层全局变量/语句变更（触发保守回退）
    changed_symbols: list[ChangedSymbol] = Field(default_factory=list)
