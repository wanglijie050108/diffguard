"""NetworkX static call graph builder, SHA256 incremental cache, and reverse BFS."""

import hashlib
import json
from collections import deque
from collections.abc import Iterable
from pathlib import Path

import networkx as nx

from diffguard.impact.parser_base import AbstractCodeParser
from diffguard.impact.python_parser import PythonTreeSitterParser
from diffguard.models.graph import CallEdge, SymbolDef
from diffguard.utils import normalize_repo_path

IGNORED_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".diffguard",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "build",
        "dist",
        "node_modules",
    }
)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _iter_python_files(repo_path: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(repo_path.rglob("*.py")):
        rel_parts = path.relative_to(repo_path).parts
        if any(part in IGNORED_DIRS or part.endswith(".egg-info") for part in rel_parts):
            continue
        files.append(path)
    return files


class CallGraphEngine:
    """基于 NetworkX DiGraph 的仓库静态调用图引擎（支持文件 SHA256 增量缓存与有界反向 BFS）。"""

    def __init__(self, parser: AbstractCodeParser | None = None) -> None:
        self.parser: AbstractCodeParser = parser or PythonTreeSitterParser()
        self.graph: nx.DiGraph = nx.DiGraph()
        self.symbols: dict[str, SymbolDef] = {}
        self._file_hashes: dict[str, str] = {}
        self._file_symbols: dict[str, list[SymbolDef]] = {}
        self._file_calls: dict[str, list[CallEdge]] = {}

    @staticmethod
    def default_cache_path(repo_path: Path) -> Path:
        return repo_path / ".diffguard" / "cache" / "graph.json"

    def build(self, repo_path: Path, cache_path: Path | None = None) -> None:
        """Scan `repo_path` incrementally using SHA256 file hashes and build DiGraph."""
        resolved_root = repo_path.resolve()
        target_cache = cache_path or self.default_cache_path(resolved_root)
        if target_cache.is_file():
            self._load_raw_cache(target_cache)

        py_files = _iter_python_files(resolved_root)
        current_rel_paths: set[str] = set()

        for file_path in py_files:
            rel_path = normalize_repo_path(file_path, resolved_root)
            current_rel_paths.add(rel_path)
            source = file_path.read_text(encoding="utf-8", errors="replace")
            file_hash = _sha256_text(source)

            if self._file_hashes.get(rel_path) == file_hash and rel_path in self._file_symbols:
                continue

            self._file_hashes[rel_path] = file_hash
            self._file_symbols[rel_path] = self.parser.extract_symbols(source, rel_path)
            self._file_calls[rel_path] = self.parser.extract_calls(source, rel_path)

        # Drop deleted files from cache
        for stale_path in list(self._file_hashes.keys()):
            if stale_path not in current_rel_paths:
                self._file_hashes.pop(stale_path, None)
                self._file_symbols.pop(stale_path, None)
                self._file_calls.pop(stale_path, None)

        self._rebuild_digraph()
        self.save_cache(target_cache)

    def _rebuild_digraph(self) -> None:
        self.graph = nx.DiGraph()
        self.symbols = {}

        by_simple_name: dict[str, list[str]] = {}
        by_qualified_name: dict[str, list[str]] = {}

        for sym_list in self._file_symbols.values():
            for sym in sym_list:
                self.symbols[sym.node_id] = sym
                self.graph.add_node(
                    sym.node_id,
                    file_path=sym.file_path,
                    symbol_name=sym.symbol_name,
                    qualified_name=sym.qualified_name,
                    symbol_type=sym.symbol_type,
                    is_test=sym.is_test,
                )
                by_simple_name.setdefault(sym.symbol_name, []).append(sym.node_id)
                by_qualified_name.setdefault(sym.qualified_name, []).append(sym.node_id)

        for edge_list in self._file_calls.values():
            for edge in edge_list:
                if edge.caller_id not in self.graph:
                    continue
                targets = self._resolve_callee(edge, by_qualified_name, by_simple_name)
                for target_id in targets:
                    if target_id != edge.caller_id:
                        self.graph.add_edge(edge.caller_id, target_id, line_no=edge.line_no)

    @staticmethod
    def _resolve_callee(
        edge: CallEdge,
        by_qualified_name: dict[str, list[str]],
        by_simple_name: dict[str, list[str]],
    ) -> list[str]:
        callee = edge.callee_name
        if callee in by_qualified_name:
            return by_qualified_name[callee]
        short_name = callee.rsplit(".", 1)[-1]
        if callee in by_simple_name:
            return by_simple_name[callee]
        # Conservative super-set: link matching simple names when receiver type is dynamic
        return by_simple_name.get(short_name, [])

    def get_all_test_node_ids(self) -> list[str]:
        """Return sorted list of all test node IDs discovered statically in the repo."""
        return sorted(nid for nid, sym in self.symbols.items() if sym.is_test)

    def get_callees(self, node_id: str) -> list[SymbolDef]:
        """Return downstream SymbolDef objects directly called by `node_id`."""
        if node_id not in self.graph:
            return []
        out: list[SymbolDef] = []
        for succ in self.graph.successors(node_id):
            sym = self.symbols.get(succ)
            if sym is not None:
                out.append(sym)
        return out

    def reverse_bfs(
        self,
        target_node_ids: Iterable[str],
        max_depth: int = 4,
    ) -> dict[str, tuple[str, int]]:
        """Perform bounded reverse BFS (`callee -> caller`) to locate affected test nodes.

        Returns mapping `{test_node_id: (matched_source_symbol, hop_distance)}`.
        Includes cycle protection via `visited` set and hop bounding via `max_depth`.
        """
        hits: dict[str, tuple[str, int]] = {}
        for seed in target_node_ids:
            if seed not in self.graph:
                continue
            visited: set[str] = {seed}
            queue: deque[tuple[str, int]] = deque([(seed, 0)])

            while queue:
                current, depth = queue.popleft()
                sym = self.symbols.get(current)
                if sym is not None and sym.is_test:
                    prev = hits.get(current)
                    if prev is None or depth < prev[1]:
                        hits[current] = (seed, depth)

                if depth >= max_depth:
                    continue

                for caller in self.graph.predecessors(current):
                    if caller not in visited:
                        visited.add(caller)
                        queue.append((caller, depth + 1))

        return hits

    def save_cache(self, cache_path: Path) -> None:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "file_hashes": self._file_hashes,
            "file_symbols": {
                fp: [s.model_dump() for s in syms] for fp, syms in self._file_symbols.items()
            },
            "file_calls": {
                fp: [e.model_dump() for e in edges] for fp, edges in self._file_calls.items()
            },
        }
        cache_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _load_raw_cache(self, cache_path: Path) -> None:
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        self._file_hashes = dict(raw.get("file_hashes", {}))
        self._file_symbols = {
            fp: [SymbolDef.model_validate(item) for item in items]
            for fp, items in raw.get("file_symbols", {}).items()
        }
        self._file_calls = {
            fp: [CallEdge.model_validate(item) for item in edges]
            for fp, edges in raw.get("file_calls", {}).items()
        }

    @classmethod
    def load_cache(cls, cache_path: Path) -> "CallGraphEngine":
        engine = cls()
        engine._load_raw_cache(cache_path)
        engine._rebuild_digraph()
        return engine
