"""Abstract parser interface for multi-language static call graph extraction."""

from abc import ABC, abstractmethod

from diffguard.models.graph import CallEdge, SymbolDef


class AbstractCodeParser(ABC):
    """静态代码解析抽象基类（预留 Go/Java/TS 等多语言扩展接缝）。"""

    language_name: str = "unknown"

    @abstractmethod
    def extract_symbols(self, source: str, file_path: str) -> list[SymbolDef]:
        """Extract all function, method, and class symbol definitions from source."""

    @abstractmethod
    def extract_calls(self, source: str, file_path: str) -> list[CallEdge]:
        """Extract all function/method call edges within source."""

    def extract_imports(self, source: str, file_path: str) -> dict[str, str]:
        """Return `{local_name_or_alias: resolved_module_or_symbol}` import bindings."""
        return {}
