"""Repository test style and fixture miner for Few-Shot alignment."""

import ast
from pathlib import Path

from pydantic import BaseModel, Field

from diffguard.utils import normalize_repo_path


class RepositoryStyle(BaseModel):
    """提取自目标仓库的 pytest 夹具、Mock 习惯与 Few-Shot 测试样例。"""

    fixtures: list[str] = Field(default_factory=list)
    fixture_definitions: list[str] = Field(default_factory=list)
    mock_style: str = "unittest.mock"  # "pytest-mock (mocker)" | "unittest.mock" | "none"
    few_shot_examples: list[str] = Field(default_factory=list)
    reference_test_files: list[str] = Field(default_factory=list)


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


def _extract_test_functions(path: Path, limit: int) -> tuple[list[str], str]:
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source)
    except (OSError, SyntaxError):
        return [], "none"

    lines = source.splitlines()
    examples: list[str] = []
    uses_mocker = "mocker" in source
    uses_unittest_mock = "unittest.mock" in source or "@patch" in source or "MagicMock" in source

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
            "test_"
        ):
            start = (
                min(d.lineno for d in node.decorator_list) if node.decorator_list else node.lineno
            )
            end = node.end_lineno or node.lineno
            snippet = "\n".join(lines[start - 1 : end])
            examples.append(snippet)
            if len(examples) >= limit:
                break

    if uses_mocker:
        mock_style = "pytest-mock (mocker)"
    elif uses_unittest_mock:
        mock_style = "unittest.mock"
    else:
        mock_style = "none"

    return examples, mock_style


class StyleMiner:
    """扫描目标仓库 conftest.py 与邻近测试文件，提取 Fixture 与 Mock 规范以对齐测试风格。"""

    def mine(
        self,
        repo_path: Path,
        target_file: str,
        max_examples: int = 3,
    ) -> RepositoryStyle:
        resolved_root = repo_path.resolve()
        norm_target = normalize_repo_path(target_file)
        module_stem = Path(norm_target).stem

        # 1. Scan conftest.py files
        fixtures: list[str] = []
        fixture_defs: list[str] = []
        conftest_files = sorted(resolved_root.rglob("conftest.py"))
        for cf in conftest_files:
            if ".venv" in cf.parts or ".git" in cf.parts:
                continue
            names, defs = _extract_fixtures_from_file(cf)
            fixtures.extend(names)
            fixture_defs.extend(defs)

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
        ref_files: list[str] = []
        detected_mock = "none"

        for tf in candidate_tests:
            needed = max_examples - len(examples)
            if needed <= 0:
                break
            found, mock_style = _extract_test_functions(tf, limit=needed)
            if found:
                examples.extend(found)
                ref_files.append(normalize_repo_path(tf, resolved_root))
                if detected_mock == "none" and mock_style != "none":
                    detected_mock = mock_style

        return RepositoryStyle(
            fixtures=sorted(set(fixtures)),
            fixture_definitions=list(dict.fromkeys(fixture_defs)),
            mock_style=detected_mock,
            few_shot_examples=examples[:max_examples],
            reference_test_files=ref_files,
        )
