"""Anti-Flaky gate powered by multi-seed `pytest-randomly` shuffled re-runs."""

from pydantic import BaseModel

from diffguard.config import DiffGuardConfig
from diffguard.sandbox.runner import BaseSandboxRunner


class FlakyCheckResult(BaseModel):
    """反 Flaky 乱序复测门禁结果。"""

    passed: bool
    rounds_run: int
    failed_seed: int | None = None
    detail: str = ""


class FlakyGuard:
    """用 `pytest-randomly` 对拟采纳测试文件连续乱序执行 3 轮，拦截偶发脆弱测试。"""

    def __init__(self, config: DiffGuardConfig | None = None) -> None:
        self.config = config or DiffGuardConfig()

    def verify(
        self,
        test_file_path: str,
        test_code: str,
        sandbox: BaseSandboxRunner,
        companion_tests: list[str] | None = None,
    ) -> FlakyCheckResult:
        seeds = list(self.config.flaky_seeds[: self.config.flaky_rounds])
        while len(seeds) < self.config.flaky_rounds:
            seeds.append(1000 + len(seeds) * 111)

        targets = [test_file_path]
        if companion_tests:
            for tid in companion_tests:
                if not tid.startswith(f"{test_file_path}::") and tid != test_file_path:
                    targets.append(tid)
                if len(targets) >= 5:
                    break

        for idx, seed in enumerate(seeds, start=1):
            exec_out = sandbox.run_pytest(
                tests=targets,
                extra_files={test_file_path: test_code},
                extra_pytest_args=["-p", "randomly", f"--randomly-seed={seed}"],
            )
            res = exec_out.result
            if res.exit_code != 0 or res.timed_out:
                return FlakyCheckResult(
                    passed=False,
                    rounds_run=idx,
                    failed_seed=seed,
                    detail=(
                        f"Flaky failure detected on round {idx} (seed={seed}): "
                        f"{res.stdout_tail[-400:]}"
                    ),
                )

        return FlakyCheckResult(
            passed=True,
            rounds_run=len(seeds),
            failed_seed=None,
            detail=f"Passed {len(seeds)} randomized execution rounds (seeds={seeds})",
        )
