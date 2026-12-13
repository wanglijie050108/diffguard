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
from diffguard.utils import is_test_file_path, normalize_repo_path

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

_NOISE_BUILTIN_METHODS = frozenset(
    {
        "splitlines",
        "strip",
        "lstrip",
        "rstrip",
        "startswith",
        "endswith",
        "lower",
        "upper",
        "replace",
        "encode",
        "decode",
        "join",
        "format",
        "isdigit",
        "isalpha",
        "split",
        "rsplit",
        "count",
        "index",
    }
)
_AMBIGUOUS_CONTAINER_METHODS = frozenset(
    {
        "get",
        "pop",
        "update",
        "items",
        "keys",
        "values",
        "add",
        "discard",
        "append",
        "extend",
        "insert",
        "remove",
        "clear",
        "copy",
        "setdefault",
    }
)


def _module_variants_for_path(file_path: str) -> set[str]:
    """Return dotted module names for a repo-relative `.py` file (with/without `src.`)."""
    norm = normalize_repo_path(file_path)
    if not norm.endswith(".py"):
        return set()
    stem = norm[:-3]
    parts = stem.split("/")
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts:
        return set()
    variants = {".".join(parts)}
    if parts[0] == "src" and len(parts) > 1:
        variants.add(".".join(parts[1:]))
    return variants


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
        self._file_imports: dict[str, dict[str, str]] = {}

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

            if (
                self._file_hashes.get(rel_path) == file_hash
                and rel_path in self._file_symbols
                and rel_path in self._file_imports
            ):
                continue

            self._file_hashes[rel_path] = file_hash
            self._file_symbols[rel_path] = self.parser.extract_symbols(source, rel_path)
            self._file_calls[rel_path] = self.parser.extract_calls(source, rel_path)
            self._file_imports[rel_path] = self.parser.extract_imports(source, rel_path)

        # Drop deleted files from cache
        for stale_path in list(self._file_hashes.keys()):
            if stale_path not in current_rel_paths:
                self._file_hashes.pop(stale_path, None)
                self._file_symbols.pop(stale_path, None)
                self._file_calls.pop(stale_path, None)
                self._file_imports.pop(stale_path, None)

        self._rebuild_digraph()
        self.save_cache(target_cache)

    def _ancestor_conftests(self, file_path: str) -> list[str]:
        if not is_test_file_path(file_path):
            return []
        parts = normalize_repo_path(file_path).split("/")[:-1]
        conftest_candidates = ["conftest.py"]
        for i in range(1, len(parts) + 1):
            conftest_candidates.append("/".join([*parts[:i], "conftest.py"]))
        return [
            cf
            for cf in conftest_candidates
            if cf != file_path and (cf in self._file_imports or cf in self._file_symbols)
        ]

    def _effective_imports_for_edge(self, file_path: str, edge: CallEdge) -> dict[str, str]:
        merged = dict(self._file_imports.get(file_path, {}))
        conftests = self._ancestor_conftests(file_path)
        if not conftests:
            return merged

        callee = edge.callee_name
        top_root = callee.split(".", 1)[0] if "." in callee else callee
        for cf in conftests:
            cf_symbol_names = {s.symbol_name for s in self._file_symbols.get(cf, ())}
            if top_root in cf_symbol_names:
                merged.update(self._file_imports.get(cf, {}))
        return merged

    def _rebuild_digraph(self) -> None:
        self.graph = nx.DiGraph()
        self.symbols = {}

        by_simple_name: dict[str, list[str]] = {}
        by_qualified_name: dict[str, list[str]] = {}
        file_module_variants: dict[str, set[str]] = {}
        repo_top_modules: set[str] = set()

        for fp, sym_list in self._file_symbols.items():
            variants = _module_variants_for_path(fp)
            file_module_variants[fp] = variants
            for mod in variants:
                repo_top_modules.add(mod.split(".", 1)[0])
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

        for fp, edge_list in self._file_calls.items():
            for edge in edge_list:
                if edge.caller_id not in self.graph:
                    continue
                eff_imports = self._effective_imports_for_edge(fp, edge)
                targets = self._resolve_callee(
                    edge=edge,
                    file_imports=eff_imports,
                    by_qualified_name=by_qualified_name,
                    by_simple_name=by_simple_name,
                    file_module_variants=file_module_variants,
                    repo_top_modules=repo_top_modules,
                )
                for target_id in targets:
                    if target_id != edge.caller_id:
                        self.graph.add_edge(edge.caller_id, target_id, line_no=edge.line_no)

    def _matches_dotted_target(
        self,
        node_id: str,
        dotted_target: str,
        file_module_variants: dict[str, set[str]],
    ) -> bool:
        sym = self.symbols.get(node_id)
        if sym is None:
            return False
        variants = file_module_variants.get(sym.file_path, set())
        if dotted_target in variants:
            return True
        for mod in variants:
            prefix = f"{mod}."
            if dotted_target.startswith(prefix):
                rem = dotted_target[len(prefix) :]
                if rem == sym.qualified_name or rem == sym.symbol_name:
                    return True
        return False

    def _is_node_import_scoped(
        self,
        node_id: str,
        caller_file: str,
        file_imports: dict[str, str],
        file_module_variants: dict[str, set[str]],
    ) -> bool:
        sym = self.symbols.get(node_id)
        if sym is None:
            return False
        if sym.file_path == caller_file:
            return True
        target_variants = file_module_variants.get(sym.file_path, set())
        if not target_variants or not file_imports:
            return False

        for imported_target in file_imports.values():
            clean = imported_target[:-2] if imported_target.endswith(".*") else imported_target
            for mod in target_variants:
                if (
                    clean == mod
                    or clean.startswith(f"{mod}.")
                    or mod.startswith(f"{clean}.")
                    or mod == sym.file_path.replace("/", ".")
                ):
                    return True
        return False

    def _resolve_callee(
        self,
        edge: CallEdge,
        file_imports: dict[str, str],
        by_qualified_name: dict[str, list[str]],
        by_simple_name: dict[str, list[str]],
        file_module_variants: dict[str, set[str]],
        repo_top_modules: set[str],
    ) -> list[str]:
        callee = edge.callee_name

        # 1. Exact qualified match (e.g. `Cart.total` from `self.total()`)
        if callee in by_qualified_name:
            candidates = by_qualified_name[callee]
            if len(candidates) <= 1:
                return candidates
            scoped = [
                nid
                for nid in candidates
                if self._is_node_import_scoped(
                    nid, edge.file_path, file_imports, file_module_variants
                )
            ]
            return scoped if scoped else candidates

        # 2. Unqualified call (`foo(...)`)
        if "." not in callee:
            if callee in file_imports:
                target = file_imports[callee]
                orig_name = target.rsplit(".", 1)[-1]
                pool = by_simple_name.get(callee, []) + (
                    by_simple_name.get(orig_name, []) if orig_name != callee else []
                )
                matched = [
                    nid
                    for nid in pool
                    if self._matches_dotted_target(nid, target, file_module_variants)
                ]
                if matched:
                    return list(dict.fromkeys(matched))
                # Imported from external/stdlib (module root not in repo) -> do not cross-link
                top_mod = target.split(".", 1)[0]
                if top_mod not in repo_top_modules:
                    return []

            candidates = by_simple_name.get(callee, [])
            same_file = [
                nid
                for nid in candidates
                if self.symbols.get(nid) is not None
                and self.symbols[nid].file_path == edge.file_path
            ]
            if same_file:
                return same_file

            if file_imports:
                scoped = [
                    nid
                    for nid in candidates
                    if self._is_node_import_scoped(
                        nid, edge.file_path, file_imports, file_module_variants
                    )
                ]
                if scoped:
                    return scoped
            return candidates

        # 3. Dotted attribute call (`obj.method` or `mod.func`)
        prefix, short_name = callee.rsplit(".", 1)
        top_root = prefix.split(".", 1)[0]
        if prefix in file_imports or top_root in file_imports:
            mapped = file_imports.get(prefix)
            if mapped is not None:
                dotted_target = f"{mapped}.{short_name}"
            else:
                mapped_root = file_imports[top_root]
                rest = prefix[len(top_root) + 1 :]
                dotted_target = f"{mapped_root}.{rest}.{short_name}"

            pool = by_simple_name.get(short_name, [])
            matched = [
                nid
                for nid in pool
                if self._matches_dotted_target(nid, dotted_target, file_module_variants)
            ]
            if matched:
                return matched
            top_mod = dotted_target.split(".", 1)[0]
            if top_mod not in repo_top_modules:
                return []

        if short_name in _NOISE_BUILTIN_METHODS:
            return []

        candidates = by_simple_name.get(short_name, [])
        scoped = [
            nid
            for nid in candidates
            if self._is_node_import_scoped(nid, edge.file_path, file_imports, file_module_variants)
        ]
        if short_name in _AMBIGUOUS_CONTAINER_METHODS:
            return scoped
        if scoped:
            return scoped
        return candidates if len(candidates) <= 5 else []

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
            "file_imports": self._file_imports,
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
        self._file_imports = {
            fp: {str(k): str(v) for k, v in bindings.items()}
            for fp, bindings in raw.get("file_imports", {}).items()
        }

    @classmethod
    def load_cache(cls, cache_path: Path) -> "CallGraphEngine":
        engine = cls()
        engine._load_raw_cache(cache_path)
        engine._rebuild_digraph()
        return engine
