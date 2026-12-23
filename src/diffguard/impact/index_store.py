"""Single-writer SQLite content-addressed index store (`.diffguard/index.db`).

Schema (Frozen v2.0 RFC P0-3):
- `file_coverage(rel_path, blob_sha256, lineno, test_nodeid, test_file, updated_at)`
- `test_file_state(test_file PRIMARY KEY, test_blob_sha256, updated_at)`
- `dirty_snapshots(rel_path PRIMARY KEY, blob_sha256, source_bytes, updated_at)`
- `test_metrics(test_nodeid PRIMARY KEY, duration_ms, updated_at)`
- `index_meta(key PRIMARY KEY, value)`

Concurrency invariant: ONLY the main orchestrator process opens/writes `index.db`.
Mutant worker subprocesses NEVER touch this database.
"""

import ast
import difflib
import hashlib
import sqlite3
import subprocess
import time
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

from coverage import CoverageData

from diffguard.models.diff import FileDiff
from diffguard.utils import clean_coverage_context_test_id, normalize_repo_path

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS file_coverage (
    rel_path TEXT NOT NULL,
    blob_sha256 TEXT NOT NULL,
    lineno INTEGER NOT NULL,
    test_nodeid TEXT NOT NULL,
    test_file TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (rel_path, blob_sha256, lineno, test_nodeid)
);
CREATE INDEX IF NOT EXISTS idx_file_coverage_blob
    ON file_coverage (rel_path, blob_sha256);
CREATE INDEX IF NOT EXISTS idx_file_coverage_test_file
    ON file_coverage (test_file);

CREATE TABLE IF NOT EXISTS test_file_state (
    test_file TEXT PRIMARY KEY,
    test_blob_sha256 TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS dirty_snapshots (
    rel_path TEXT PRIMARY KEY,
    blob_sha256 TEXT NOT NULL,
    source_bytes BLOB NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS test_metrics (
    test_nodeid TEXT PRIMARY KEY,
    duration_ms INTEGER NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS index_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS call_graph_files (
    rel_path TEXT PRIMARY KEY,
    mtime_ns INTEGER NOT NULL,
    st_size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    symbols_json TEXT NOT NULL,
    calls_json TEXT NOT NULL,
    imports_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS mutant_kill_cache (
    source_file_sha256 TEXT NOT NULL,
    mutant_key TEXT NOT NULL,
    killing_test_nodeid TEXT NOT NULL,
    killing_test_func_sha256 TEXT NOT NULL,
    test_file_non_test_sha256 TEXT NOT NULL,
    diffguard_version TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (source_file_sha256, mutant_key, diffguard_version)
);
"""


def sha256_bytes(data: bytes) -> str:
    """Return hex SHA-256 digest normalized for CRLF/LF consistency across Git & disk."""
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def file_sha256(path: Path) -> tuple[str, bytes] | None:
    """Read file bytes and return `(sha256_hex, raw_bytes)`, or `None` if missing."""
    if not path.is_file():
        return None
    data = path.read_bytes()
    return sha256_bytes(data), data


_MUTANT_CACHE_KEY_VERSION = "v2"


def build_mutant_cache_key(
    file_path: str,
    line_no: int,
    end_line: int | None,
    operator_name: str,
    original_code: str,
    mutated_code: str,
    *,
    source_file_sha256: str = "",
    mutated_source_sha256: str = "",
    start_byte: int | None = None,
    end_byte: int | None = None,
) -> str:
    """Build a versioned SHA-256 key uniquely identifying a mutant transformation."""
    norm_fp = normalize_repo_path(file_path)
    end_ln = end_line if end_line is not None else line_no
    sb = "" if start_byte is None else str(start_byte)
    eb = "" if end_byte is None else str(end_byte)
    payload = "\x1f".join(
        [
            _MUTANT_CACHE_KEY_VERSION,
            norm_fp,
            source_file_sha256,
            str(line_no),
            str(end_ln),
            sb,
            eb,
            operator_name,
            original_code,
            mutated_code,
            mutated_source_sha256,
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _strip_param_suffix(part: str) -> str:
    return part.split("[", 1)[0].strip()


def resolve_killing_test_location(
    repo_path: Path,
    killing_test: str,
) -> tuple[str, str | None, str | None] | None:
    """Resolve pytest path-style or JUnit dotted `killing_test` to `(rel_file, cls, func)`."""
    raw = str(killing_test or "").strip()
    if not raw or raw.startswith("<"):
        return None
    resolved_root = repo_path.resolve()
    parts = raw.split("::")
    head = parts[0].strip()
    if not head:
        return None

    rel_file: str | None = None
    class_name: str | None = None
    func_name: str | None = None

    if head.endswith(".py"):
        cand = normalize_repo_path(head)
        if (resolved_root / cand).is_file():
            rel_file = cand
            qual = [_strip_param_suffix(p) for p in parts[1:] if p.strip()]
            if len(qual) >= 2:
                class_name = qual[-2]
                func_name = qual[-1]
            elif len(qual) == 1:
                func_name = qual[0]
    else:
        # Handle JUnit XML dotted classname style: `tests.test_x` or `tests.test_x.TestCls`
        segs = [s for s in head.split(".") if s]
        if segs:
            cand_mod = normalize_repo_path("/".join(segs) + ".py")
            if (resolved_root / cand_mod).is_file():
                rel_file = cand_mod
            elif len(segs) >= 2:
                cand_cls_mod = normalize_repo_path("/".join(segs[:-1]) + ".py")
                if (resolved_root / cand_cls_mod).is_file():
                    rel_file = cand_cls_mod
                    class_name = segs[-1]
        if rel_file is not None:
            qual = [_strip_param_suffix(p) for p in parts[1:] if p.strip()]
            if len(qual) >= 2:
                class_name = qual[-2]
                func_name = qual[-1]
            elif len(qual) == 1:
                func_name = qual[0]

    if rel_file is None:
        return None
    return rel_file, class_name, func_name


def _is_test_func_node(node: ast.stmt) -> bool:
    return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
        "test_"
    )


def _compute_file_ast_cache_parts(
    source_bytes: bytes,
    rel_file: str,
) -> tuple[str, dict[tuple[str | None, str], str]] | None:
    """Return `(non_test_sha256, {(class_name, func_name): func_sha256})` for a test module."""
    try:
        tree = ast.parse(source_bytes.decode("utf-8", errors="replace"), filename=rel_file)
    except SyntaxError:
        return None

    non_test_parts: list[str] = []
    func_hashes: dict[tuple[str | None, str], str] = {}

    for stmt in tree.body:
        if _is_test_func_node(stmt):
            assert isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
            func_hashes[(None, stmt.name)] = sha256_bytes(
                ast.dump(stmt, include_attributes=False).encode("utf-8")
            )
            continue
        if isinstance(stmt, ast.ClassDef):
            non_test_body: list[ast.stmt] = []
            for sub in stmt.body:
                if _is_test_func_node(sub):
                    assert isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef))
                    func_hashes[(stmt.name, sub.name)] = sha256_bytes(
                        ast.dump(sub, include_attributes=False).encode("utf-8")
                    )
                else:
                    non_test_body.append(sub)
            skeleton = ast.ClassDef(
                name=stmt.name,
                bases=stmt.bases,
                keywords=stmt.keywords,
                body=non_test_body or [ast.Pass()],
                decorator_list=stmt.decorator_list,
                type_params=getattr(stmt, "type_params", []),
            )
            non_test_parts.append(ast.dump(skeleton, include_attributes=False))
            continue
        non_test_parts.append(ast.dump(stmt, include_attributes=False))

    non_test_sha = sha256_bytes("\x00".join(non_test_parts).encode("utf-8"))
    return non_test_sha, func_hashes


def compute_test_cache_fingerprints(
    repo_path: Path,
    killing_test: str,
    *,
    _file_cache: dict[str, tuple[str, tuple[str, dict[tuple[str | None, str], str]] | None]]
    | None = None,
) -> tuple[str, str, str] | None:
    """Return `(canonical_nodeid, func_sha256, non_test_sha256)` with conservative file fallback."""
    loc = resolve_killing_test_location(repo_path, killing_test)
    if loc is None:
        return None
    rel_file, class_name, func_name = loc

    cached = _file_cache.get(rel_file) if _file_cache is not None else None
    if cached is None:
        info = file_sha256(repo_path / rel_file)
        if info is None:
            return None
        whole_sha, raw_bytes = info
        ast_parts = _compute_file_ast_cache_parts(raw_bytes, rel_file)
        cached = (whole_sha, ast_parts)
        if _file_cache is not None:
            _file_cache[rel_file] = cached

    whole_sha, ast_parts = cached
    if func_name is not None and ast_parts is not None:
        non_test_sha, func_hashes = ast_parts
        func_sha = func_hashes.get((class_name, func_name))
        if func_sha is not None:
            canonical = (
                f"{rel_file}::{class_name}::{func_name}"
                if class_name is not None
                else f"{rel_file}::{func_name}"
            )
            return canonical, func_sha, non_test_sha

    # Conservative fallback: any byte change anywhere in the file invalidates this entry.
    return rel_file, whole_sha, whole_sha


def is_working_tree_clean(repo_path: Path) -> bool:
    """Return True iff `repo_path` is a Git repo with no dirty files outside `.diffguard/`."""
    if not (repo_path / ".git").exists():
        return False
    proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        return False
    for raw_line in proc.stdout.splitlines():
        if len(raw_line) < 4:
            continue
        rel = raw_line[3:].strip().replace("\\", "/").strip('"')
        if rel == ".diffguard" or rel.startswith(".diffguard/"):
            continue
        return False
    return True


def _map_line_coverage_via_difflib(
    prev_bytes: bytes,
    curr_bytes: bytes,
    prev_line_map: dict[int, list[str]],
) -> dict[int, list[str]]:
    """Map coverage lines from `prev_bytes` onto `curr_bytes` without guessing pure inserts."""
    if not prev_line_map:
        return {}
    prev_lines = prev_bytes.decode("utf-8", errors="replace").splitlines()
    curr_lines = curr_bytes.decode("utf-8", errors="replace").splitlines()
    matcher = difflib.SequenceMatcher(None, prev_lines, curr_lines, autojunk=False)
    mapped: dict[int, list[str]] = {}
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for offset in range(i2 - i1):
                old_ln = i1 + offset + 1
                new_ln = j1 + offset + 1
                hits = prev_line_map.get(old_ln)
                if hits:
                    mapped[new_ln] = list(hits)
        elif tag == "replace":
            # Only map overlapping line positions inside a modified block (no insert guessing)
            shared = min(i2 - i1, j2 - j1)
            for offset in range(shared):
                old_ln = i1 + offset + 1
                new_ln = j1 + offset + 1
                hits = prev_line_map.get(old_ln)
                if hits:
                    mapped[new_ln] = list(hits)
    return mapped


class IndexStore:
    """Content-addressed per-file coverage & metrics store backed by WAL SQLite."""

    def __init__(self, repo_path: Path, db_path: Path | None = None) -> None:
        self.repo_path = repo_path.resolve()
        self.db_path = db_path or (self.repo_path / ".diffguard" / "index.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=3.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=3000;")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(_SCHEMA_SQL)
            conn.commit()
        finally:
            conn.close()

    def get_meta(self, key: str) -> str | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT value FROM index_meta WHERE key = ?", (key,)).fetchone()
            return str(row[0]) if row else None
        finally:
            conn.close()

    def set_meta(self, key: str, value: str) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                (key, value),
            )
            conn.commit()
        finally:
            conn.close()

    def detect_changed_test_files(self, candidate_test_files: Iterable[str]) -> list[str]:
        """Return normalized test file paths whose current SHA-256 differs from cached state."""
        normalized = sorted({normalize_repo_path(p) for p in candidate_test_files if p})
        if not normalized:
            return []
        conn = self._connect()
        try:
            changed: list[str] = []
            for tf in normalized:
                info = file_sha256(self.repo_path / tf)
                if info is None:
                    continue
                curr_sha, _ = info
                row = conn.execute(
                    "SELECT test_blob_sha256 FROM test_file_state WHERE test_file = ?",
                    (tf,),
                ).fetchone()
                if row is None or str(row[0]) != curr_sha:
                    changed.append(tf)
            return changed
        finally:
            conn.close()

    def update_from_coverage_file(
        self,
        cov_file: Path,
        *,
        updated_test_files: Iterable[str] | None = None,
        dirty_source_files: Iterable[str] | None = None,
        is_clean_baseline: bool = False,
        head_commit: str | None = None,
        target_lines_by_file: dict[str, set[int]] | None = None,
    ) -> dict[str, dict[int, list[str]]]:
        """Persist per-file content-addressed coverage rows without polluting baseline SHAs."""
        if not cov_file.is_file():
            return {}

        now = time.time()
        norm_updated_tests = {normalize_repo_path(tf) for tf in (updated_test_files or ())}
        norm_dirty_sources = {normalize_repo_path(sf) for sf in (dirty_source_files or ())}
        norm_target_lines: dict[str, set[int]] | None = None
        if target_lines_by_file is not None:
            norm_target_lines = {
                normalize_repo_path(fp): {int(ln) for ln in lines}
                for fp, lines in target_lines_by_file.items()
                if lines
            }

        extracted: dict[str, dict[int, list[str]]] = {}
        rows_to_insert: list[tuple[str, str, int, str, str, float]] = []
        dirty_snaps: list[tuple[str, str, bytes, float]] = []
        seen_dirty: set[str] = set()

        has_dynamic_contexts = False
        if norm_target_lines is None or norm_target_lines:
            cov_data = CoverageData(basename=str(cov_file))
            cov_data.read()
            has_dynamic_contexts = any(str(c).strip() for c in cov_data.measured_contexts())

            for measured_file in cov_data.measured_files():
                rel_path = normalize_repo_path(measured_file, self.repo_path)
                allowed_lines: set[int] | None = None
                if norm_target_lines is not None:
                    allowed_lines = norm_target_lines.get(rel_path)
                    if not allowed_lines:
                        continue
                info = file_sha256(self.repo_path / rel_path)
                if info is None:
                    continue
                blob_sha, raw_bytes = info
                contexts_by_line = cov_data.contexts_by_lineno(measured_file)
                if not contexts_by_line:
                    continue

                per_file: dict[int, list[str]] = {}
                for line_no, raw_contexts in contexts_by_line.items():
                    ln_int = int(line_no)
                    if allowed_lines is not None and ln_int not in allowed_lines:
                        continue
                    cleaned = sorted(
                        {
                            tid
                            for raw_ctx in raw_contexts
                            if (tid := clean_coverage_context_test_id(raw_ctx)) is not None
                        }
                    )
                    if not cleaned:
                        continue
                    per_file[ln_int] = cleaned
                    for tid in cleaned:
                        test_file = normalize_repo_path(tid.split("::", 1)[0])
                        rows_to_insert.append((rel_path, blob_sha, ln_int, tid, test_file, now))

                if per_file:
                    extracted[rel_path] = per_file
                    if rel_path in norm_dirty_sources and rel_path not in seen_dirty:
                        seen_dirty.add(rel_path)
                        dirty_snaps.append((rel_path, blob_sha, raw_bytes, now))

        if rows_to_insert:
            has_dynamic_contexts = True

        test_state_rows: list[tuple[str, str, float]] = []
        for tf in sorted(norm_updated_tests):
            info = file_sha256(self.repo_path / tf)
            if info is not None:
                test_state_rows.append((tf, info[0], now))

        conn = self._connect()
        try:
            # Replace stale rows for updated test files ONLY when this coverage file actually
            # carried dynamic per-test contexts; never wipe valid mappings on cov_context=False.
            if has_dynamic_contexts:
                if is_clean_baseline:
                    for tf in sorted(norm_updated_tests):
                        conn.execute("DELETE FROM file_coverage WHERE test_file = ?", (tf,))
                else:
                    curr_sha_cache: dict[str, str | None] = {}
                    for tf in sorted(norm_updated_tests):
                        existing_pairs = conn.execute(
                            "SELECT DISTINCT rel_path, blob_sha256 FROM file_coverage "
                            "WHERE test_file = ?",
                            (tf,),
                        ).fetchall()
                        for raw_rel, raw_sha in existing_pairs:
                            rel_key = str(raw_rel)
                            if rel_key not in curr_sha_cache:
                                disk_info = file_sha256(self.repo_path / rel_key)
                                curr_sha_cache[rel_key] = disk_info[0] if disk_info else None
                            if curr_sha_cache[rel_key] == str(raw_sha):
                                conn.execute(
                                    "DELETE FROM file_coverage "
                                    "WHERE test_file = ? AND rel_path = ? AND blob_sha256 = ?",
                                    (tf, rel_key, str(raw_sha)),
                                )
            if rows_to_insert:
                conn.executemany(
                    "INSERT OR REPLACE INTO file_coverage "
                    "(rel_path, blob_sha256, lineno, test_nodeid, test_file, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    rows_to_insert,
                )
            if test_state_rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO test_file_state "
                    "(test_file, test_blob_sha256, updated_at) VALUES (?, ?, ?)",
                    test_state_rows,
                )
            if dirty_snaps:
                conn.executemany(
                    "INSERT OR REPLACE INTO dirty_snapshots "
                    "(rel_path, blob_sha256, source_bytes, updated_at) VALUES (?, ?, ?, ?)",
                    dirty_snaps,
                )
            if is_clean_baseline and head_commit:
                conn.execute(
                    "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                    ("indexed_commit", head_commit),
                )
            conn.commit()
        finally:
            conn.close()

        return extracted

    def _query_blob_coverage(self, rel_path: str, blob_sha256: str) -> dict[int, list[str]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT lineno, test_nodeid FROM file_coverage "
                "WHERE rel_path = ? AND blob_sha256 = ?",
                (rel_path, blob_sha256),
            ).fetchall()
        finally:
            conn.close()
        if not rows:
            return {}
        out: dict[int, set[str]] = {}
        for ln, tid in rows:
            out.setdefault(int(ln), set()).add(str(tid))
        return {ln: sorted(tids) for ln, tids in out.items()}

    def _load_base_bytes(self, rel_path: str, base_ref: str) -> bytes | None:
        if not (self.repo_path / ".git").exists():
            return None
        proc = subprocess.run(
            ["git", "show", f"{base_ref}:{rel_path}"],
            cwd=self.repo_path,
            capture_output=True,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout

    def lookup_file_coverage(
        self,
        file_diff: FileDiff,
        base_ref: str = "HEAD",
    ) -> dict[int, list[str]]:
        """3-tier content-addressed lookup:

        1. Exact `(rel_path, H_curr)` match.
        2. Latest `dirty_snapshots` `(rel_path, H_prev)` + `difflib` reverse mapping.
        3. `git diff -M` `(old_path or rel_path, H_base)` + `difflib` reverse mapping.
        """
        rel_path = normalize_repo_path(file_diff.file_path)
        curr_info = file_sha256(self.repo_path / rel_path)
        if curr_info is None:
            return {}
        curr_sha, curr_bytes = curr_info

        # Tier 1: exact current content hash
        exact = self._query_blob_coverage(rel_path, curr_sha)
        if exact:
            return exact

        # Tier 2: latest dirty snapshot for sequential edits (Edit 1 -> Edit 2)
        conn = self._connect()
        try:
            snap_row = conn.execute(
                "SELECT blob_sha256, source_bytes FROM dirty_snapshots WHERE rel_path = ?",
                (rel_path,),
            ).fetchone()
        finally:
            conn.close()
        if snap_row is not None:
            prev_sha = str(snap_row[0])
            prev_bytes = bytes(snap_row[1])
            prev_cov = self._query_blob_coverage(rel_path, prev_sha)
            if prev_cov:
                return _map_line_coverage_via_difflib(prev_bytes, curr_bytes, prev_cov)

        # Tier 3: git base revision (respecting rename `old_path`)
        base_rel = normalize_repo_path(file_diff.old_path or rel_path)
        base_bytes = self._load_base_bytes(base_rel, base_ref)
        if base_bytes is not None:
            base_sha = sha256_bytes(base_bytes)
            base_cov = self._query_blob_coverage(base_rel, base_sha)
            if base_cov:
                return _map_line_coverage_via_difflib(base_bytes, curr_bytes, base_cov)

        return {}

    def upsert_test_durations_ms(self, durations: dict[str, int]) -> None:
        if not durations:
            return
        now = time.time()
        rows = [(str(k), max(0, int(v)), now) for k, v in durations.items()]
        conn = self._connect()
        try:
            conn.executemany(
                "INSERT OR REPLACE INTO test_metrics (test_nodeid, duration_ms, updated_at) "
                "VALUES (?, ?, ?)",
                rows,
            )
            conn.commit()
        finally:
            conn.close()

    def get_test_durations_ms(self) -> dict[str, int]:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT test_nodeid, duration_ms FROM test_metrics").fetchall()
            return {str(nid): int(ms) for nid, ms in rows}
        finally:
            conn.close()

    def count_test_metrics_for_files(self, test_files: Iterable[str]) -> int:
        """Count distinct historical `test_metrics` nodeids belonging to `test_files`."""
        norm_files = sorted({normalize_repo_path(tf) for tf in test_files if tf})
        if not norm_files:
            return 0
        conn = self._connect()
        try:
            matched: set[str] = set()
            for tf in norm_files:
                rows = conn.execute(
                    "SELECT test_nodeid FROM test_metrics WHERE test_nodeid LIKE ?",
                    (f"{tf}::%",),
                ).fetchall()
                for (nid,) in rows:
                    matched.add(str(nid))
            return len(matched)
        finally:
            conn.close()

    def list_covering_test_files(
        self,
        file_diffs: Iterable[FileDiff],
        base_ref: str = "HEAD",
    ) -> list[str]:
        """Return existing test files covering changed source files, ordered by hit frequency."""
        counts: Counter[str] = Counter()
        for fd in file_diffs:
            if fd.is_test_file or not fd.file_path.endswith(".py"):
                continue
            cov_map = self.lookup_file_coverage(fd, base_ref=base_ref)
            for tids in cov_map.values():
                for tid in tids:
                    tf = normalize_repo_path(tid.split("::", 1)[0])
                    if (self.repo_path / tf).is_file():
                        counts[tf] += 1
        return [tf for tf, _ in sorted(counts.items(), key=lambda item: (-item[1], item[0]))]

    def lookup_cached_killed_mutants(
        self,
        source_file_sha256: str,
        mutant_keys: Iterable[str],
        diffguard_version: str,
    ) -> dict[str, str]:
        """Return `{mutant_key: killing_test_nodeid}` for still-valid cached KILLED entries."""
        keys = sorted({str(k) for k in mutant_keys if k})
        if not source_file_sha256 or not keys:
            return {}
        placeholders = ",".join("?" for _ in keys)
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT mutant_key, killing_test_nodeid, killing_test_func_sha256, "
                "test_file_non_test_sha256 FROM mutant_kill_cache "
                f"WHERE source_file_sha256 = ? AND diffguard_version = ? "
                f"AND mutant_key IN ({placeholders})",
                (source_file_sha256, diffguard_version, *keys),
            ).fetchall()
        finally:
            conn.close()
        if not rows:
            return {}

        file_cache: dict[str, tuple[str, tuple[str, dict[tuple[str | None, str], str]] | None]] = {}
        hits: dict[str, str] = {}
        for m_key, k_nid, stored_func_sha, stored_non_test_sha in rows:
            fp = compute_test_cache_fingerprints(self.repo_path, str(k_nid), _file_cache=file_cache)
            if fp is None:
                continue
            _canon_nid, curr_func_sha, curr_non_test_sha = fp
            if curr_func_sha == str(stored_func_sha) and curr_non_test_sha == str(
                stored_non_test_sha
            ):
                hits[str(m_key)] = str(k_nid)
        return hits

    def upsert_mutant_kill_cache(
        self,
        entries: list[tuple[str, str, str, str, str, str]],
    ) -> None:
        """Persist verified KILLED entries `(src_sha, mut_key, nid, func_sha, nt_sha, ver)`."""
        if not entries:
            return
        now = time.time()
        conn = self._connect()
        try:
            conn.executemany(
                "INSERT OR REPLACE INTO mutant_kill_cache "
                "(source_file_sha256, mutant_key, killing_test_nodeid, "
                "killing_test_func_sha256, test_file_non_test_sha256, "
                "diffguard_version, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(*entry, now) for entry in entries],
            )
            conn.commit()
        finally:
            conn.close()

    def prune_stale_blobs(self, max_age_days: int = 7) -> int:
        """Delete coverage blob rows older than `max_age_days` days."""
        cutoff = time.time() - (max_age_days * 86400.0)
        conn = self._connect()
        try:
            cur = conn.execute("DELETE FROM file_coverage WHERE updated_at < ?", (cutoff,))
            conn.commit()
            return int(cur.rowcount or 0)
        finally:
            conn.close()

    def load_call_graph_entries(self) -> dict[str, tuple[int, int, str, str, str, str]]:
        """Load cached call graph file entries as `{rel_path: (mtime_ns, st_size, sha, ...)}`."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT rel_path, mtime_ns, st_size, sha256, "
                "symbols_json, calls_json, imports_json FROM call_graph_files"
            ).fetchall()
            return {
                str(r[0]): (
                    int(r[1]),
                    int(r[2]),
                    str(r[3]),
                    str(r[4]),
                    str(r[5]),
                    str(r[6]),
                )
                for r in rows
            }
        finally:
            conn.close()

    def save_call_graph_delta(
        self,
        upserts: list[tuple[str, int, int, str, str, str, str]],
        deleted_paths: list[str],
    ) -> bool:
        """Persist only changed/deleted call-graph entries; skip write transaction if empty."""
        if not upserts and not deleted_paths:
            return False
        now = time.time()
        conn = self._connect()
        try:
            if deleted_paths:
                conn.executemany(
                    "DELETE FROM call_graph_files WHERE rel_path = ?",
                    [(p,) for p in deleted_paths],
                )
            if upserts:
                conn.executemany(
                    "INSERT OR REPLACE INTO call_graph_files "
                    "(rel_path, mtime_ns, st_size, sha256, symbols_json, calls_json, "
                    "imports_json, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [(*row, now) for row in upserts],
                )
            conn.commit()
            return True
        finally:
            conn.close()

    def lookup_base_line_coverage(
        self,
        rel_path: str,
        base_ref: str,
        lines: Iterable[int],
    ) -> list[str]:
        """Look up baseline tests that covered `lines` in `base_ref:rel_path`."""
        target_lines = sorted({int(ln) for ln in lines if ln >= 1})
        if not target_lines:
            return []
        norm_rel = normalize_repo_path(rel_path)
        base_bytes = self._load_base_bytes(norm_rel, base_ref)
        if base_bytes is None:
            return []
        base_sha = sha256_bytes(base_bytes)
        cov_map = self._query_blob_coverage(norm_rel, base_sha)
        if not cov_map:
            return []
        hits: set[str] = set()
        for ln in target_lines:
            for tid in cov_map.get(ln, ()):
                hits.add(tid)
        return sorted(hits)
