"""Parsers for pytest JUnit XML reports and collection-error stdout fallbacks."""

import re
import xml.etree.ElementTree as ET
from pathlib import Path

_SUMMARY_PASSED_RE = re.compile(r"(\d+)\s+passed")
_SUMMARY_FAILED_RE = re.compile(r"(\d+)\s+failed")
_SUMMARY_ERROR_RE = re.compile(r"(\d+)\s+errors?")


def parse_junit_xml(xml_path: Path) -> tuple[int, int, list[dict[str, str]]]:
    """Parse pytest `--junitxml` output into `(passed_count, failed_count, failures)`."""
    if not xml_path.is_file():
        return 0, 0, []

    try:
        tree = ET.parse(xml_path)
    except ET.ParseError:
        return 0, 0, []

    root = tree.getroot()
    testcases = list(root.iter("testcase"))

    passed = 0
    failed = 0
    failures: list[dict[str, str]] = []

    for tc in testcases:
        classname = tc.attrib.get("classname", "")
        name = tc.attrib.get("name", "unknown_test")
        full_name = f"{classname}::{name}" if classname else name

        failure_el = tc.find("failure")
        error_el = tc.find("error")
        skipped_el = tc.find("skipped")

        if failure_el is not None or error_el is not None:
            failed += 1
            el = failure_el if failure_el is not None else error_el
            assert el is not None
            failures.append(
                {
                    "test_name": full_name,
                    "message": el.attrib.get("message", ""),
                    "traceback": el.text or "",
                }
            )
        elif skipped_el is None:
            passed += 1

    return passed, failed, failures


def parse_junit_durations_ms(xml_path: Path) -> dict[str, int]:
    """Parse per-test durations in milliseconds from a pytest `--junitxml` file."""
    if not xml_path.is_file():
        return {}
    try:
        tree = ET.parse(xml_path)
    except ET.ParseError:
        return {}

    durations: dict[str, int] = {}
    root = tree.getroot()
    for tc in root.iter("testcase"):
        classname = tc.attrib.get("classname", "").strip()
        name = tc.attrib.get("name", "").strip()
        raw_time = tc.attrib.get("time", "")
        if not name or not raw_time:
            continue
        try:
            ms = max(0, int(round(float(raw_time) * 1000)))
        except ValueError:
            continue
        if classname:
            durations[f"{classname}::{name}"] = ms
            # Also store normalized pytest path-style key when classname maps to a test module
            parts = classname.split(".")
            if parts:
                py_key = "/".join(parts) + f".py::{name}"
                durations[py_key] = ms
                if len(parts) >= 2:
                    class_key = "/".join(parts[:-1]) + f".py::{parts[-1]}::{name}"
                    durations[class_key] = ms
        else:
            durations[name] = ms
    return durations


def parse_pytest_stdout_fallback(
    stdout: str,
    stderr: str,
    default_test_name: str = "<collection>",
) -> tuple[int, int, list[dict[str, str]]]:
    """Fallback parser when JUnit XML has 0 testcases (e.g. collection SyntaxError/ImportError)."""
    combined = f"{stdout}\n{stderr}".strip()
    passed_m = _SUMMARY_PASSED_RE.search(combined)
    failed_m = _SUMMARY_FAILED_RE.search(combined)
    error_m = _SUMMARY_ERROR_RE.search(combined)

    passed = int(passed_m.group(1)) if passed_m else 0
    failed = (int(failed_m.group(1)) if failed_m else 0) + (int(error_m.group(1)) if error_m else 0)

    failures: list[dict[str, str]] = []
    if failed > 0 or (passed == 0 and combined):
        # Extract the most informative lines from pytest output
        tail_lines = combined.splitlines()[-60:]
        tail = "\n".join(tail_lines)
        summary_line = ""
        for line in reversed(tail_lines):
            if line.startswith("E   ") or "Error" in line or "Exception" in line:
                summary_line = line.strip()
                break
        if not summary_line and tail_lines:
            summary_line = tail_lines[-1].strip()
        failures.append(
            {
                "test_name": default_test_name,
                "message": summary_line,
                "traceback": tail,
            }
        )
        if failed == 0:
            failed = 1

    return passed, failed, failures
