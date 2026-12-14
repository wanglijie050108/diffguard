"""Concurrent incremental mutation runner with pytest `-x` fail-fast."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from diffguard.config import DiffGuardConfig
from diffguard.models.mutation import Mutant, MutantStatus, MutationSummary
from diffguard.mutation.generator import GeneratedMutant
from diffguard.sandbox.runner import BaseSandboxRunner
from diffguard.utils import normalize_repo_path


def _prioritize_line_tests(source_file: str, tests: list[str]) -> list[str]:
    """Order direct unit tests matching `test_<stem>.py` first so `pytest -x` kills fastest."""
    stem = Path(source_file).stem
    preferred_names = {f"test_{stem}.py", f"{stem}_test.py"}
    return sorted(
        tests,
        key=lambda tid: (0 if Path(tid.split("::", 1)[0]).name in preferred_names else 1, tid),
    )


class MutantRunner:
    """并发变异测试执行器：行级覆盖精确路由 + 未覆盖行 0ms 短路 + `pytest -x` 快速失败。"""

    def __init__(self, config: DiffGuardConfig | None = None) -> None:
        self.config = config or DiffGuardConfig()

    def run(
        self,
        mutants: list[GeneratedMutant],
        sandbox: BaseSandboxRunner,
        selected_tests: list[str] | None = None,
        extra_test_files: dict[str, str] | None = None,
        skipped_equivalent_count: int = 0,
        total_candidates: int | None = None,
        sampled: bool = False,
        uncovered_lines_by_file: dict[str, list[int]] | None = None,
        line_to_tests_by_file: dict[str, dict[int, list[str]]] | None = None,
    ) -> MutationSummary:
        """Execute generated mutants concurrently and aggregate `MutationSummary`."""
        eff_candidates = total_candidates if total_candidates is not None else len(mutants)
        if not mutants:
            return MutationSummary(
                total_generated=0,
                total_candidates=eff_candidates,
                sampled=sampled,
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

        uncovered_sets: dict[str, set[int]] = {
            normalize_repo_path(fp): set(lines)
            for fp, lines in (uncovered_lines_by_file or {}).items()
        }
        norm_line_routes: dict[str, dict[int, list[str]]] = {
            normalize_repo_path(fp): {
                int(ln): _prioritize_line_tests(fp, tids) for ln, tids in line_map.items()
            }
            for fp, line_map in (line_to_tests_by_file or {}).items()
        }

        def _evaluate_one(item: GeneratedMutant) -> Mutant:
            m = item.mutant
            norm_fp = normalize_repo_path(m.file_path)

            # Fast path 1: A mutant on a completely uncovered line cannot possibly be killed
            # unless new ephemeral extra_test_files were added after baseline coverage.
            if not extra_test_files and m.line_no in uncovered_sets.get(norm_fp, set()):
                hint = m.kill_hint
                if hint and not hint.startswith("[Uncovered line]"):
                    hint = f"[Uncovered line] Execute line {m.line_no} first, then: {hint}"
                return m.model_copy(
                    update={
                        "status": MutantStatus.SURVIVED,
                        "duration_ms": 0,
                        "kill_hint": hint,
                    }
                )

            # Validate syntax before launching sandbox
            try:
                compile(item.mutated_source, m.file_path, "exec")
            except SyntaxError:
                return m.model_copy(update={"status": MutantStatus.COMPILE_ERROR})

            # Fast path 2: Route mutant ONLY to the exact tests that executed `m.line_no`
            per_line_targets = norm_line_routes.get(norm_fp, {}).get(m.line_no)
            effective_targets: list[str] | None
            if per_line_targets:
                routed_list = list(per_line_targets)
                if extra_test_files:
                    for extra_path in extra_test_files:
                        if extra_path not in routed_list:
                            routed_list.append(extra_path)
                effective_targets = routed_list
            else:
                effective_targets = test_targets

            exec_out = sandbox.run_pytest(
                tests=effective_targets,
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
            total_candidates=eff_candidates,
            sampled=sampled,
            killed=killed,
            survived=survived,
            timeout_killed=timeout_killed,
            skipped=skipped_equivalent_count + compile_err,
            mutation_score=round(score, 4),
            survived_mutants=survived_list,
        )
