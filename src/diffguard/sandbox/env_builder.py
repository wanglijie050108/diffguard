"""Dependency fingerprinting and cached Docker sandbox image builder."""

import hashlib
import json
import logging
import re
import shlex
import tempfile
import tomllib
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_MANIFEST_FILES = (
    "pyproject.toml",
    "uv.lock",
    "poetry.lock",
    "requirements.txt",
    "requirements-dev.txt",
    "requirements-test.txt",
)
_PRIMARY_TEST_GROUPS = frozenset({"test", "tests", "testing"})
_IGNORED_DEV_TOOLS = frozenset(
    {
        "ruff",
        "mypy",
        "pyright",
        "black",
        "flake8",
        "isort",
        "pre_commit",
        "pre_commit_uv",
        "tox",
        "tox_uv",
        "nox",
        "sphinx",
        "myst_parser",
        "sphinx_tabs",
        "sphinx_autobuild",
        "pallets_sphinx_themes",
        "sphinxcontrib_log_cabinet",
        "mkdocs",
        "mkdocs_material",
        "mkdocstrings",
        "mkdocstrings_python",
        "mkautodoc",
        "bandit",
        "twine",
        "build",
        "hatch",
        "hatchling",
        "types_requests",
        "types_setuptools",
        "coverage",
    }
)
_PREINSTALLED_SANDBOX_PKGS = frozenset({"pytest", "pytest_cov", "pytest_randomly", "coverage"})
_IGNORED_OPTIONAL_GROUPS = frozenset(
    {
        "doc",
        "docs",
        "docs-auto",
        "documentation",
        "lint",
        "typing",
        "typecheck",
        "style",
        "format",
        "pre-commit",
        "gha-update",
    }
)


def _should_include_spec(spec: str) -> bool:
    core = spec.split(";", 1)[0].strip()
    if not core:
        return False
    match = re.match(r"^([A-Za-z0-9._-]+)", core)
    if not match:
        return True
    pkg = _normalize_dist_name(match.group(1))
    if pkg in _IGNORED_DEV_TOOLS:
        return False
    has_pin = any(op in core for op in ("==", ">=", "<=", "~=", "!=", "<", ">", "@"))
    if pkg in _PREINSTALLED_SANDBOX_PKGS and not has_pin:
        return False
    return True


def _parse_requirements_file(path: Path) -> list[str]:
    specs: list[str] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return specs

    for raw in lines:
        line = raw.strip()
        if (
            not line
            or line.startswith("#")
            or line.startswith(("-r ", "--requirement", "-e ", "--editable", ".", "/", "git+"))
        ):
            continue
        # Strip inline comment and --hash=... suffixes
        if " #" in line:
            line = line.split(" #", 1)[0].strip()
        if "--hash=" in line:
            line = re.sub(r"\s+--hash=\S+", "", line).strip()
        if line.endswith("\\"):
            line = line[:-1].strip()
        if line:
            specs.append(line)
    return specs


def _normalize_dist_name(name: str) -> str:
    return re.sub(r"[-_.]+", "_", name.strip()).lower()


def compute_dependency_fingerprint(
    repo_path: Path,
    base_image: str = "diffguard-sandbox:latest",
) -> tuple[str, list[str], tuple[str, str] | None]:
    """Compute dependency fingerprint, pip specs, and optional `(pkg_name, version)`.

    Returns `("", [], None)` when the repository contains no Python dependency manifests,
    keeping lightweight synthetic test repositories fast with zero image overhead.
    """
    resolved = repo_path.resolve()
    present_manifests: list[Path] = []
    for rel in _MANIFEST_FILES:
        candidate = resolved / rel
        if candidate.is_file():
            present_manifests.append(candidate)

    if not present_manifests:
        return "", [], None

    specs: list[str] = []
    pkg_meta: tuple[str, str] | None = None
    hasher = hashlib.sha256()
    hasher.update(base_image.encode("utf-8"))

    pyproject = resolved / "pyproject.toml"
    if pyproject.is_file():
        try:
            raw_toml = pyproject.read_bytes()
            data = tomllib.loads(raw_toml.decode("utf-8", errors="replace"))
        except (OSError, tomllib.TOMLDecodeError):
            data = {}

        project = data.get("project", {})
        opt_deps = project.get("optional-dependencies", {}) if isinstance(project, dict) else {}
        dep_groups = data.get("dependency-groups", {})

        has_primary_test_group = any(
            isinstance(grp, str) and grp.lower() in _PRIMARY_TEST_GROUPS
            for mapping in (opt_deps, dep_groups)
            if isinstance(mapping, dict)
            for grp in mapping
        )
        allowed_groups = (
            _PRIMARY_TEST_GROUPS if has_primary_test_group else (*_PRIMARY_TEST_GROUPS, "dev")
        )

        if isinstance(project, dict):
            raw_deps = project.get("dependencies", [])
            if isinstance(raw_deps, list):
                specs.extend(str(item).strip() for item in raw_deps if str(item).strip())

            proj_name = project.get("name")
            norm_proj_name = (
                _normalize_dist_name(proj_name)
                if isinstance(proj_name, str) and proj_name.strip()
                else ""
            )

            if isinstance(opt_deps, dict):
                for group, items in opt_deps.items():
                    grp_l = str(group).lower()
                    include_group = grp_l in allowed_groups or (
                        grp_l not in _IGNORED_OPTIONAL_GROUPS
                        and not grp_l.startswith(("doc", "lint", "typ"))
                    )
                    if include_group and isinstance(items, list):
                        for item in items:
                            item_str = str(item).strip()
                            if not item_str:
                                continue
                            # Skip self-referential extras (e.g. `all = ["pkg[http2]"]`)
                            m_pkg = re.match(r"^([A-Za-z0-9._-]+)", item_str)
                            if (
                                norm_proj_name
                                and m_pkg
                                and _normalize_dist_name(m_pkg.group(1)) == norm_proj_name
                            ):
                                continue
                            specs.append(item_str)

            if isinstance(proj_name, str) and proj_name.strip():
                raw_ver = project.get("version")
                proj_ver = str(raw_ver).strip() if isinstance(raw_ver, str) else "0.0.0"
                pkg_meta = (proj_name.strip(), proj_ver or "0.0.0")

        if isinstance(dep_groups, dict):
            for group, items in dep_groups.items():
                if str(group).lower() in allowed_groups and isinstance(items, list):
                    for item in items:
                        if isinstance(item, str) and item.strip():
                            specs.append(item.strip())

    for req_name in ("requirements.txt", "requirements-dev.txt", "requirements-test.txt"):
        req_file = resolved / req_name
        if req_file.is_file():
            specs.extend(_parse_requirements_file(req_file))

    dedup_specs = [s for s in dict.fromkeys(specs) if _should_include_spec(s)]
    for manifest in present_manifests:
        hasher.update(manifest.name.encode("utf-8"))
        try:
            hasher.update(manifest.read_bytes())
        except OSError:
            pass
    hasher.update(json.dumps({"specs": dedup_specs, "pkg": pkg_meta}, sort_keys=True).encode())

    return hasher.hexdigest(), dedup_specs, pkg_meta


def _build_env_dockerfile(
    base_image: str,
    specs: list[str],
    pkg_meta: tuple[str, str] | None,
) -> str:
    lines = [f"FROM {base_image}", "USER root"]
    if specs:
        quoted = " ".join(shlex.quote(spec) for spec in specs)
        lines.append(f"RUN pip install --no-cache-dir {quoted}")
    if pkg_meta is not None:
        raw_name, version = pkg_meta
        dist_dir = f"{_normalize_dist_name(raw_name)}-{version}.dist-info"
        meta_content = f"Metadata-Version: 2.1\nName: {raw_name}\nVersion: {version}\n"
        py_snippet = (
            "import pathlib, site; "
            "sp = pathlib.Path(site.getsitepackages()[0]); "
            f"d = sp / {dist_dir!r}; "
            "d.mkdir(parents=True, exist_ok=True); "
            f"(d / 'METADATA').write_text({meta_content!r}, encoding='utf-8'); "
            "(d / 'INSTALLER').write_text('diffguard\\n', encoding='utf-8')"
        )
        lines.append(f"RUN python -c {shlex.quote(py_snippet)}")
    lines.append("USER 1000:1000")
    return "\n".join(lines) + "\n"


def ensure_repo_sandbox_image(
    repo_path: Path,
    base_image: str,
    docker_client: Any,
) -> str:
    """Build or reuse a dependency-layered Docker image `diffguard-env:<hash12>`.

    Falls back cleanly to `base_image` if no manifests exist or if image building fails.
    """
    fingerprint, specs, pkg_meta = compute_dependency_fingerprint(repo_path, base_image=base_image)
    if not fingerprint or (not specs and pkg_meta is None):
        return base_image

    tag = f"diffguard-env:{fingerprint[:12]}"
    try:
        docker_client.images.get(tag)
        return tag
    except Exception:
        pass

    dockerfile_text = _build_env_dockerfile(base_image, specs, pkg_meta)
    try:
        with tempfile.TemporaryDirectory(prefix="diffguard_img_ctx_") as ctx_dir:
            (Path(ctx_dir) / "Dockerfile").write_text(dockerfile_text, encoding="utf-8")
            docker_client.images.build(path=ctx_dir, tag=tag, rm=True)
        return tag
    except Exception as exc:
        logger.warning(
            "Failed to build dependency-cached sandbox image %s (%s); falling back to %s.",
            tag,
            exc,
            base_image,
        )
        return base_image
