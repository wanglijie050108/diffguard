"""Failure classifier enforcing strict Test Oracle isolation."""

import re

from diffguard.models.execution import FailureCategory, FailureDiagnosis, SandboxResult

_SYNTAX_IMPORT_PATTERNS = (
    "SyntaxError",
    "IndentationError",
    "TabError",
    "ImportError",
    "ModuleNotFoundError",
    "NameError",
)
_FIXTURE_PATTERNS = (
    "FixtureLookupError",
    "fixture '",
    "not found",
)
_MOCK_PATTERNS = (
    "does not have the attribute",
    "Invalid spec",
    "unittest.mock",
    "MagicMock",
    "mocker",
)
_CALL_SIG_TYPE_ERROR_RE = re.compile(
    r"TypeError: .*(positional argument|keyword argument|required positional|got an unexpected)"
)
_ASYNC_RUNNER_PATTERNS = (
    "async def functions are not natively supported",
    "install a suitable plugin for your async framework",
    "no running event loop",
    "Cannot run the event loop while another loop is running",
    "cannot be called from a running event loop",
    "was never awaited",
    "object coroutine can't be used",
    "TypeError: 'coroutine' object",
    "Unsupported backend",
)
_NETWORK_OFFLINE_PATTERNS = (
    "socket.gaierror",
    "Temporary failure in name resolution",
    "Name or service not known",
    "Network is unreachable",
    "Cannot assign requested address",
    "ConnectError",
    "ConnectionRefusedError",
    "Failed to resolve",
    "NewConnectionError",
    "MaxRetryError",
)


class FailureClassifier:
    """失败分类器：严格区分“可自愈测试错误”与“禁止篡改断言的疑似源码 Bug”。"""

    def classify(
        self,
        sandbox_result: SandboxResult,
        test_file_path: str,
        raw_failures: list[dict[str, str]],
    ) -> list[FailureDiagnosis]:
        if sandbox_result.timed_out:
            return [
                FailureDiagnosis(
                    category=FailureCategory.TIMEOUT,
                    failed_test_name=test_file_path,
                    error_summary="Sandbox execution timed out",
                    traceback_tail=sandbox_result.stderr_tail or sandbox_result.stdout_tail,
                    repairable=False,
                    suspected_source_bug=False,
                    reason="Execution exceeded timeout limit; possible infinite loop.",
                )
            ]

        if not raw_failures and sandbox_result.exit_code != 0:
            raw_failures = [
                {
                    "test_name": test_file_path,
                    "message": "Non-zero exit code from sandbox",
                    "traceback": sandbox_result.stdout_tail + "\n" + sandbox_result.stderr_tail,
                }
            ]

        diagnoses: list[FailureDiagnosis] = []
        test_basename = test_file_path.replace("\\", "/").rsplit("/", 1)[-1]

        for fail in raw_failures:
            test_name = fail.get("test_name", test_file_path)
            message = fail.get("message", "")
            tb = fail.get("traceback", "")
            combined = f"{message}\n{tb}"
            tail = "\n".join(combined.splitlines()[-25:])

            # 1. Test Oracle protection: AssertionError / DID NOT RAISE MUST NOT be auto-repaired!
            if (
                "AssertionError" in combined
                or re.search(r"(?m)^E\s+assert\b", combined)
                or "DID NOT RAISE" in combined
            ):
                diagnoses.append(
                    FailureDiagnosis(
                        category=FailureCategory.ASSERTION_MISMATCH,
                        failed_test_name=test_name,
                        error_summary=message or "AssertionError",
                        traceback_tail=tail,
                        repairable=False,
                        suspected_source_bug=True,
                        reason=(
                            "Test Oracle lock triggered: AssertionError detected. "
                            "Agent is strictly forbidden from altering assertions to force green."
                        ),
                    )
                )
                continue

            # 2a. Async runner marker missing or unawaited coroutine (repairable)
            if any(pat in combined for pat in _ASYNC_RUNNER_PATTERNS):
                diagnoses.append(
                    FailureDiagnosis(
                        category=FailureCategory.FIXTURE_OR_ENV,
                        failed_test_name=test_name,
                        error_summary=message or "Async test runner error",
                        traceback_tail=tail,
                        repairable=True,
                        suspected_source_bug=False,
                        reason=(
                            "Async test runner marker missing or coroutine not awaited; "
                            "decorate with repository async marker (e.g. @pytest.mark.anyio / "
                            "@pytest.mark.asyncio) or await properly."
                        ),
                    )
                )
                continue

            # 2b. Real network/socket attempt inside offline sandbox (repairable)
            if any(pat in combined for pat in _NETWORK_OFFLINE_PATTERNS):
                diagnoses.append(
                    FailureDiagnosis(
                        category=FailureCategory.MOCK_ERROR,
                        failed_test_name=test_name,
                        error_summary=message or "Offline sandbox network call error",
                        traceback_tail=tail,
                        repairable=True,
                        suspected_source_bug=False,
                        reason=(
                            "Test attempted a real network call inside offline sandbox "
                            "(network_disabled=True); replace live network I/O with an "
                            "in-memory mock/transport (e.g. httpx.MockTransport, AsyncMock, "
                            "monkeypatch)."
                        ),
                    )
                )
                continue

            # 2c. Mock setup/target errors (repairable)
            if any(pat in combined for pat in _MOCK_PATTERNS):
                diagnoses.append(
                    FailureDiagnosis(
                        category=FailureCategory.MOCK_ERROR,
                        failed_test_name=test_name,
                        error_summary=message or "Mock configuration error",
                        traceback_tail=tail,
                        repairable=True,
                        suspected_source_bug=False,
                        reason="Mock target path or spec mismatch in test code.",
                    )
                )
                continue

            # 3. Syntax / Import / Name errors (repairable)
            if any(pat in combined for pat in _SYNTAX_IMPORT_PATTERNS):
                diagnoses.append(
                    FailureDiagnosis(
                        category=FailureCategory.SYNTAX_OR_IMPORT,
                        failed_test_name=test_name,
                        error_summary=message or "Syntax or import error",
                        traceback_tail=tail,
                        repairable=True,
                        suspected_source_bug=False,
                        reason="Syntax, import path, or symbol name error in generated test.",
                    )
                )
                continue

            # 4. Fixture or call signature TypeError (repairable)
            if "FixtureLookupError" in combined or (
                "fixture '" in combined and "not found" in combined
            ):
                diagnoses.append(
                    FailureDiagnosis(
                        category=FailureCategory.FIXTURE_OR_ENV,
                        failed_test_name=test_name,
                        error_summary=message or "Pytest fixture error",
                        traceback_tail=tail,
                        repairable=True,
                        suspected_source_bug=False,
                        reason="Pytest fixture missing or misconfigured in test signature.",
                    )
                )
                continue

            if _CALL_SIG_TYPE_ERROR_RE.search(combined):
                diagnoses.append(
                    FailureDiagnosis(
                        category=FailureCategory.FIXTURE_OR_ENV,
                        failed_test_name=test_name,
                        error_summary=message or "Call signature TypeError",
                        traceback_tail=tail,
                        repairable=True,
                        suspected_source_bug=False,
                        reason="Function argument mismatch when invoking target from test.",
                    )
                )
                continue

            # 5. AttributeError originating in test file vs source module
            if "AttributeError" in combined:
                last_file_line = _find_last_traceback_file(combined)
                if test_basename in last_file_line or not last_file_line:
                    diagnoses.append(
                        FailureDiagnosis(
                            category=FailureCategory.SYNTAX_OR_IMPORT,
                            failed_test_name=test_name,
                            error_summary=message or "AttributeError in test",
                            traceback_tail=tail,
                            repairable=True,
                            suspected_source_bug=False,
                            reason="Attribute hallucination on imported module/object in test.",
                        )
                    )
                else:
                    diagnoses.append(
                        FailureDiagnosis(
                            category=FailureCategory.RUNTIME_CRASH,
                            failed_test_name=test_name,
                            error_summary=message or "Runtime AttributeError in source",
                            traceback_tail=tail,
                            repairable=False,
                            suspected_source_bug=True,
                            reason="Uncaught AttributeError raised inside source code under test.",
                        )
                    )
                continue

            # 6. Any other uncaught runtime crash inside source under test -> Suspected Source Bug
            diagnoses.append(
                FailureDiagnosis(
                    category=FailureCategory.RUNTIME_CRASH,
                    failed_test_name=test_name,
                    error_summary=message or "Uncaught runtime exception",
                    traceback_tail=tail,
                    repairable=False,
                    suspected_source_bug=True,
                    reason=(
                        "Uncaught runtime exception raised during test execution; "
                        "flagged for human review."
                    ),
                )
            )

        return diagnoses


def _find_last_traceback_file(text: str) -> str:
    matches = re.findall(r"([^\s:]+\.py):\d+", text)
    return matches[-1] if matches else ""
