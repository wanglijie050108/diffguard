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
_TEST_GROUP_NAMES = frozenset({"test", "tests", "testing", "dev"})


def _parse_requirements_file(path: Path) -> list[str]:
    specs: list[str] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return specs

    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(("-r ", "--requirement", "-e ")):
            continue
        # Strip inline comment
        if " #" in line:
            line = line.split(" #", 1)[0].strip()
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
        if isinstance(project, dict):
            raw_deps = project.get("dependencies", [])
            if isinstance(raw_deps, list):
                specs.extend(str(item).strip() for item in raw_deps if str(item).strip())

            opt_deps = project.get("optional-dependencies", {})
            if isinstance(opt_deps, dict):
                for group, items in opt_deps.items():
                    if group.lower() in _TEST_GROUP_NAMES and isinstance(items, list):
                        specs.extend(str(item).strip() for item in items if str(item).strip())

            proj_name = project.get("name")
            if isinstance(proj_name, str) and proj_name.strip():
                raw_ver = project.get("version")
                proj_ver = str(raw_ver).strip() if isinstance(raw_ver, str) else "0.0.0"
                pkg_meta = (proj_name.strip(), proj_ver or "0.0.0")

        dep_groups = data.get("dependency-groups", {})
        if isinstance(dep_groups, dict):
            for group, items in dep_groups.items():
                if group.lower() in _TEST_GROUP_NAMES and isinstance(items, list):
                    for item in items:
                        if isinstance(item, str) and item.strip():
                            specs.append(item.strip())

    for req_name in ("requirements.txt", "requirements-dev.txt", "requirements-test.txt"):
        req_file = resolved / req_name
        if req_file.is_file():
            specs.extend(_parse_requirements_file(req_file))

    dedup_specs = list(dict.fromkeys(specs))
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
