"""Repository test style and fixture miner for Few-Shot alignment."""

import ast
import re
from pathlib import Path

from pydantic import BaseModel, Field

from diffguard.utils import normalize_repo_path


class RepositoryStyle(BaseModel):
    """提取自目标仓库的 pytest 夹具、Mock 习惯、异步规范与 Few-Shot 测试样例。"""

    fixtures: list[str] = Field(default_factory=list)
    fixture_definitions: list[str] = Field(default_factory=list)
    mock_style: str = "unittest.mock"  # "pytest-mock (mocker)" | "unittest.mock" | "none"
    async_framework: str = "none"  # "pytest-anyio" | "pytest-asyncio" | "none"
    async_marker: str = ""  # "@pytest.mark.anyio" | "@pytest.mark.asyncio" | ""
    io_mock_idioms: list[str] = Field(default_factory=list)
    few_shot_examples: list[str] = Field(default_factory=list)
    reference_test_files: list[str] = Field(default_factory=list)


_IO_MOCK_IDIOM_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bMockTransport\b"), "httpx.MockTransport"),
    (re.compile(r"\bAsyncMock\b"), "unittest.mock.AsyncMock"),
    (re.compile(r"\bmonkeypatch\b"), "monkeypatch"),
    (re.compile(r"\brespx\b"), "respx"),
    (re.compile(r"\bresponses\b"), "responses"),
    (re.compile(r"\baioresponses\b"), "aioresponses"),
    (re.compile(r"\bmocker\b"), "pytest-mock (mocker)"),
    (re.compile(r"(?:\bunittest\.mock\b|@patch\b|\bMagicMock\b)"), "unittest.mock"),
)


def _detect_async_framework(text: str) -> tuple[str, str]:
    if any(tok in text for tok in ("pytest.mark.anyio", "anyio_backend", "mark.anyio")):
        return "pytest-anyio", "@pytest.mark.anyio"
    if any(tok in text for tok in ("pytest.mark.asyncio", "asyncio_mode", "pytest-asyncio")):
        return "pytest-asyncio", "@pytest.mark.asyncio"
    return "none", ""


def _detect_io_mock_idioms(text: str) -> list[str]:
    idioms: list[str] = []
    for pattern, label in _IO_MOCK_IDIOM_RULES:
        if pattern.search(text):
            idioms.append(label)
    return idioms


def _is_async_test_node(node: ast.FunctionDef | ast.AsyncFunctionDef, snippet: str) -> bool:
    if isinstance(node, ast.AsyncFunctionDef):
        return True
    return "mark.anyio" in snippet or "mark.asyncio" in snippet


def _is_fixture_decorator(dec: ast.expr) -> bool:
    if isinstance(dec, ast.Name):
        return dec.id == "fixture"
    if isinstance(dec, ast.Attribute):
        return dec.attr == "fixture"
    if isinstance(dec, ast.Call):
        return _is_fixture_decorator(dec.func)
    return False


def _extract_fixtures_from_file(path: Path) -> tuple[list[str], list[str]]:
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source)
    except (OSError, SyntaxError):
        return [], []

    lines = source.splitlines()
    fixtures: list[str] = []
    definitions: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if any(_is_fixture_decorator(d) for d in node.decorator_list):
                args = [a.arg for a in node.args.args]
                sig_label = f"{node.name}({', '.join(args)})"
                fixtures.append(sig_label)
                start = (
                    min(d.lineno for d in node.decorator_list)
                    if node.decorator_list
                    else node.lineno
                )
                end = node.end_lineno or node.lineno
                if end - start + 1 <= 7:
                    snippet = "\n".join(lines[start - 1 : end])
                else:
                    body_start = node.body[0].lineno if node.body else node.lineno + 1
                    header = "\n".join(lines[start - 1 : body_start - 1])
                    snippet = f"{header}\n    ..."
                definitions.append(snippet)
    return fixtures, definitions


def _extract_test_functions(
    path: Path,
    limit: int,
    prefer_async: bool = False,
) -> tuple[list[str], str, tuple[str, str], list[str]]:
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source)
    except (OSError, SyntaxError):
        return [], "none", ("none", ""), []

    lines = source.splitlines()
    async_examples: list[str] = []
    sync_examples: list[str] = []
    async_info = _detect_async_framework(source)
    io_idioms = _detect_io_mock_idioms(source)
    uses_mocker = "pytest-mock (mocker)" in io_idioms
    uses_unittest_mock = "unittest.mock" in io_idioms

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
            "test_"
        ):
            start = (
                min(d.lineno for d in node.decorator_list) if node.decorator_list else node.lineno
            )
            end = node.end_lineno or node.lineno
            snippet = "\n".join(lines[start - 1 : end])
            if _is_async_test_node(node, snippet):
                async_examples.append(snippet)
            else:
                sync_examples.append(snippet)

    if prefer_async:
        examples = (async_examples + sync_examples)[:limit]
    else:
        examples = (sync_examples + async_examples)[:limit]

    if uses_mocker:
        mock_style = "pytest-mock (mocker)"
    elif uses_unittest_mock:
        mock_style = "unittest.mock"
    else:
        mock_style = "none"

    return examples, mock_style, async_info, io_idioms


class StyleMiner:
    """扫描目标仓库 conftest.py 与邻近测试文件，提取 Fixture 与 Mock 规范以对齐测试风格。"""

    def mine(
        self,
        repo_path: Path,
        target_file: str,
        max_examples: int = 3,
        prefer_async: bool = False,
    ) -> RepositoryStyle:
        resolved_root = repo_path.resolve()
        norm_target = normalize_repo_path(target_file)
        module_stem = Path(norm_target).stem

        # 1. Scan conftest.py files (also detect async markers & mock idioms)
        fixtures: list[str] = []
        fixture_defs: list[str] = []
        detected_async = ("none", "")
        observed_idioms: list[str] = []
        conftest_files = sorted(resolved_root.rglob("conftest.py"))
        for cf in conftest_files:
            if ".venv" in cf.parts or ".git" in cf.parts:
                continue
            names, defs = _extract_fixtures_from_file(cf)
            fixtures.extend(names)
            fixture_defs.extend(defs)
            try:
                cf_text = cf.read_text(encoding="utf-8", errors="replace")
            except OSError:
                cf_text = ""
            if detected_async[0] == "none":
                detected_async = _detect_async_framework(cf_text)
            for idiom in _detect_io_mock_idioms(cf_text):
                if idiom not in observed_idioms:
                    observed_idioms.append(idiom)

        # 2. Rank test files by name similarity to target module
        candidate_tests: list[Path] = []
        for tf in sorted(resolved_root.rglob("test_*.py")):
            if any(p in (".venv", ".git", ".diffguard", "build", "dist") for p in tf.parts):
                continue
            candidate_tests.append(tf)
        for tf in sorted(resolved_root.rglob("*_test.py")):
            if any(p in (".venv", ".git", ".diffguard", "build", "dist") for p in tf.parts):
                continue
            if tf not in candidate_tests:
                candidate_tests.append(tf)

        candidate_tests.sort(
            key=lambda p: (
                0 if module_stem in p.stem else 1,
                len(p.parts),
                p.as_posix(),
            )
        )

        examples: list[str] = []
        async_pool: list[str] = []
        sync_pool: list[str] = []
        ref_files: list[str] = []
        detected_mock = "none"

        for tf in candidate_tests:
            found, mock_style, async_info, file_idioms = _extract_test_functions(
                tf, limit=max_examples, prefer_async=prefer_async
            )
            if detected_async[0] == "none" and async_info[0] != "none":
                detected_async = async_info
            for idiom in file_idioms:
                if idiom not in observed_idioms:
                    observed_idioms.append(idiom)
            if detected_mock == "none" and mock_style != "none":
                detected_mock = mock_style
            if found:
                ref_files.append(normalize_repo_path(tf, resolved_root))
                for snippet in found:
                    if (
                        "async def " in snippet
                        or "mark.anyio" in snippet
                        or "mark.asyncio" in snippet
                    ):
                        async_pool.append(snippet)
                    else:
                        sync_pool.append(snippet)
            if prefer_async:
                if len(async_pool) >= max_examples:
                    break
            elif len(async_pool) + len(sync_pool) >= max_examples:
                break

        if prefer_async:
            examples = (async_pool + sync_pool)[:max_examples]
        else:
            examples = (sync_pool + async_pool)[:max_examples]

        # 3. Fallback to pyproject.toml / pytest.ini if async framework still unknown
        if detected_async[0] == "none":
            for cfg_name in ("pyproject.toml", "pytest.ini"):
                cfg_path = resolved_root / cfg_name
                if cfg_path.is_file():
                    try:
                        cfg_text = cfg_path.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        cfg_text = ""
                    cand_async = _detect_async_framework(cfg_text)
                    if cand_async[0] == "none" and "anyio" in cfg_text:
                        cand_async = ("pytest-anyio", "@pytest.mark.anyio")
                    if cand_async[0] != "none":
                        detected_async = cand_async
                        break

        return RepositoryStyle(
            fixtures=sorted(set(fixtures)),
            fixture_definitions=list(dict.fromkeys(fixture_defs)),
            mock_style=detected_mock,
            async_framework=detected_async[0],
            async_marker=detected_async[1],
            io_mock_idioms=observed_idioms,
            few_shot_examples=examples[:max_examples],
            reference_test_files=ref_files[:max_examples],
        )
