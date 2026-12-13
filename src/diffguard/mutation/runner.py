"""Concurrent incremental mutation runner with pytest `-x` fail-fast."""

from concurrent.futures import ThreadPoolExecutor

from diffguard.config import DiffGuardConfig
from diffguard.models.mutation import Mutant, MutantStatus, MutationSummary
from diffguard.mutation.generator import GeneratedMutant
from diffguard.sandbox.runner import BaseSandboxRunner


class MutantRunner:
    """并发变异测试执行器：联动 RTS 精准测试子集 + `pytest -x` 快速失败。"""

    def __init__(self, config: DiffGuardConfig | None = None) -> None:
        self.config = config or DiffGuardConfig()

    def run(
        self,
        mutants: list[GeneratedMutant],
        sandbox: BaseSandboxRunner,
        selected_tests: list[str] | None = None,
        extra_test_files: dict[str, str] | None = None,
        skipped_equivalent_count: int = 0,
    ) -> MutationSummary:
        """Execute generated mutants concurrently and aggregate `MutationSummary`."""
        if not mutants:
            return MutationSummary(
                total_generated=0,
                killed=0,
                survived=0,
                timeout_killed=0,
                skipped=skipped_equivalent_count,
                mutation_score=1.0,
                survived_mutants=[],
            )

        test_targets: list[str] | None
        if selected_tests is None:
            test_targets = None
        else:
            test_targets = list(selected_tests)
            if extra_test_files:
                for extra_path in extra_test_files:
                    if extra_path not in test_targets:
                        test_targets.append(extra_path)
            if not test_targets:
                test_targets = None

        def _evaluate_one(item: GeneratedMutant) -> Mutant:
            m = item.mutant
            # Validate syntax before launching sandbox
            try:
                compile(item.mutated_source, m.file_path, "exec")
            except SyntaxError:
                return m.model_copy(update={"status": MutantStatus.COMPILE_ERROR})

            exec_out = sandbox.run_pytest(
                tests=test_targets,
                extra_files=extra_test_files,
                file_overrides={m.file_path: item.mutated_source},
                collect_coverage=False,
                fail_fast=True,
                timeout_sec=self.config.sandbox_timeout_sec,
            )
            res = exec_out.result

            if res.timed_out:
                return m.model_copy(
                    update={
                        "status": MutantStatus.TIMEOUT,
                        "duration_ms": res.duration_ms,
                    }
                )
            # pytest exit codes: 0=all passed, 1=test failures (KILLED),
            # 2=interrupted/import error (KILLED), 3=internal error,
            # 4=CLI usage/not found, 5=no tests collected
            if res.exit_code in (4, 5):
                return m.model_copy(
                    update={
                        "status": MutantStatus.SURVIVED,
                        "duration_ms": res.duration_ms,
                    }
                )
            if res.exit_code != 0:
                killing_test = (
                    exec_out.raw_failures[0]["test_name"]
                    if exec_out.raw_failures
                    else (test_targets[0] if test_targets else "<pytest>")
                )
                return m.model_copy(
                    update={
                        "status": MutantStatus.KILLED,
                        "killing_test": killing_test,
                        "duration_ms": res.duration_ms,
                    }
                )
            return m.model_copy(
                update={
                    "status": MutantStatus.SURVIVED,
                    "duration_ms": res.duration_ms,
                }
            )

        max_workers = max(1, min(self.config.mutation_workers, len(mutants)))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            evaluated: list[Mutant] = list(pool.map(_evaluate_one, mutants))

        killed = sum(1 for m in evaluated if m.status == MutantStatus.KILLED)
        timeout_killed = sum(1 for m in evaluated if m.status == MutantStatus.TIMEOUT)
        survived_list = [m for m in evaluated if m.status == MutantStatus.SURVIVED]
        survived = len(survived_list)
        compile_err = sum(1 for m in evaluated if m.status == MutantStatus.COMPILE_ERROR)

        valid_total = killed + timeout_killed + survived
        score = ((killed + timeout_killed) / valid_total) if valid_total > 0 else 1.0

        return MutationSummary(
            total_generated=len(evaluated),
            killed=killed,
            survived=survived,
            timeout_killed=timeout_killed,
            skipped=skipped_equivalent_count + compile_err,
            mutation_score=round(score, 4),
            survived_mutants=survived_list,
        )
