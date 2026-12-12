"""Turnkey verification script for real DockerSandboxRunner isolation & security checks."""

import subprocess
import sys
import tempfile
from pathlib import Path

from diffguard.config import DiffGuardConfig
from diffguard.sandbox.runner import DockerSandboxRunner, is_docker_available


def _ensure_sandbox_image(image_name: str, repo_root: Path) -> None:
    import docker

    client = docker.from_env()
    try:
        client.images.get(image_name)
        print(f"[OK] Found Docker sandbox image: {image_name}")
        return
    except Exception:
        print(f"[INFO] Building Docker image {image_name} from Dockerfile.sandbox ...")
        proc = subprocess.run(
            ["docker", "build", "-f", "Dockerfile.sandbox", "-t", image_name, "."],
            cwd=repo_root,
            check=False,
        )
        if proc.returncode != 0:
            raise SystemExit(f"Failed to build {image_name} (exit={proc.returncode})")


def main() -> None:
    if not is_docker_available():
        print(
            "[BLOCKED] Docker daemon is not running or Docker Desktop is not installed.\n"
            "Install Docker Desktop (WSL2 backend) and start it, then re-run:\n"
            "  uv run python scripts/verify_docker_sandbox.py"
        )
        raise SystemExit(1)

    project_root = Path(__file__).resolve().parent.parent
    cfg = DiffGuardConfig(sandbox_mode="docker", sandbox_timeout_sec=5)
    _ensure_sandbox_image(cfg.sandbox_image, project_root)

    with tempfile.TemporaryDirectory(prefix="diffguard_docker_verify_") as tmp:
        ws = Path(tmp)
        (ws / "src").mkdir()
        (ws / "tests").mkdir()
        (ws / "src" / "__init__.py").write_text("", encoding="utf-8")
        (ws / "src" / "sample.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )
        (ws / "tests" / "test_sample.py").write_text(
            "from src.sample import add\ndef test_add():\n    assert add(2, 3) == 5\n",
            encoding="utf-8",
        )

        with DockerSandboxRunner(ws, cfg) as sandbox:
            # 1. Normal pytest execution
            r1 = sandbox.run_pytest(tests=["tests/test_sample.py"], collect_coverage=True)
            assert r1.result.exit_code == 0, f"Expected pass, got {r1.result}"
            print(f"[PASS] 1. Container pytest execution passed ({r1.result.duration_ms}ms)")

            # 2. Read-only /workspace mount check
            ro_test = (
                "from pathlib import Path\n"
                "import pytest\n"
                "def test_workspace_is_readonly():\n"
                "    with pytest.raises(OSError):\n"
                "        Path('/workspace/src/hacked.txt').write_text('pwn')\n"
            )
            r2 = sandbox.run_pytest(
                tests=["tests/test_ro.py"],
                extra_files={"tests/test_ro.py": ro_test},
            )
            assert r2.result.exit_code == 0, f"Read-only check failed: {r2.result.stdout_tail}"
            print("[PASS] 2. Host repository mount `/workspace` verified read-only (:ro)")

            # 3. Network isolation check
            net_test = (
                "import socket, pytest\n"
                "def test_network_disabled():\n"
                "    with pytest.raises(OSError):\n"
                "        socket.create_connection(('1.1.1.1', 80), timeout=1)\n"
            )
            r3 = sandbox.run_pytest(
                tests=["tests/test_net.py"],
                extra_files={"tests/test_net.py": net_test},
            )
            assert r3.result.exit_code == 0, f"Network isolation failed: {r3.result.stdout_tail}"
            print("[PASS] 3. Network isolation (`network_disabled=True`) verified")

            # 4. Timeout hard kill check
            sleep_test = "import time\ndef test_hang():\n    time.sleep(10)\n"
            r4 = sandbox.run_pytest(
                tests=["tests/test_hang.py"],
                extra_files={"tests/test_hang.py": sleep_test},
                timeout_sec=2,
            )
            assert r4.result.timed_out is True, f"Timeout check failed: {r4.result}"
            print("[PASS] 4. Hard timeout kill (`timeout_sec=2`) verified")

    print("\nAll DockerSandboxRunner verification checks PASSED!")


if __name__ == "__main__":
    sys.exit(main())
