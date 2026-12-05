#!/usr/bin/env python3
"""Strict, XXE-safe JUnit XML execution verifier for CI and Docker test steps.

Fails closed (exit 1) when a required JUnit XML report is missing, empty,
malformed, truncated, contains DTD/entity declarations, has negative or
inconsistent counts (including parent/child suite contradictions), declares
tests without matching ``<testsuite>``/``<testcase>`` entries, contains
failures/errors, or has zero executed passing tests (including all-skipped runs).
"""

from __future__ import annotations

import argparse
import re
import sys
import xml.parsers.expat
from dataclasses import dataclass, field
from pathlib import Path

_NON_NEG_INT_RE = re.compile(r"^\d+$")


@dataclass(frozen=True)
class JUnitReportCounts:
    tests: int
    failures: int
    errors: int
    skipped: int

    @property
    def passed(self) -> int:
        return self.tests - self.failures - self.errors - self.skipped


@dataclass
class _SuiteNode:
    declared_tests: int | None
    declared_failures: int | None
    declared_errors: int | None
    declared_skipped: int | None
    children: list[_SuiteNode] = field(default_factory=list)
    direct_cases: int = 0
    direct_failures: int = 0
    direct_errors: int = 0
    direct_skipped: int = 0


def _parse_non_neg_int(
    attrs: dict[str, str],
    key: str,
    *,
    required: bool = False,
) -> int | None:
    raw = attrs.get(key)
    if raw is None:
        if required:
            raise ValueError(f"missing required JUnit attribute {key!r}")
        return None
    stripped = raw.strip()
    if not _NON_NEG_INT_RE.fullmatch(stripped):
        raise ValueError(f"invalid non-negative integer for JUnit attribute {key!r}: {raw!r}")
    return int(stripped)


def _parse_combined_skip_attrs(attrs: dict[str, str]) -> int | None:
    """Parse ``skipped``, ``skip``, and ``disabled`` attributes consistently."""
    vals = [
        _parse_non_neg_int(attrs, key) for key in ("skipped", "skip", "disabled") if key in attrs
    ]
    present = [v for v in vals if v is not None]
    return sum(present) if present else None


def _reconcile_suite_node(node: _SuiteNode) -> JUnitReportCounts:
    """Recursively validate a ``<testsuite>`` (leaf or nested parent) against its children."""
    if node.children:
        child_totals = [_reconcile_suite_node(child) for child in node.children]
        agg_tests = sum(c.tests for c in child_totals) + node.direct_cases
        agg_failures = sum(c.failures for c in child_totals) + node.direct_failures
        agg_errors = sum(c.errors for c in child_totals) + node.direct_errors
        agg_skipped = sum(c.skipped for c in child_totals) + node.direct_skipped
        for label, declared, expected in (
            ("tests", node.declared_tests, agg_tests),
            ("failures", node.declared_failures, agg_failures),
            ("errors", node.declared_errors, agg_errors),
            ("skipped", node.declared_skipped, agg_skipped),
        ):
            if declared is not None and declared != expected:
                raise ValueError(
                    f"parent <testsuite> {label}={declared} "
                    f"disagrees with child suites ({expected})"
                )
        if agg_failures + agg_errors + agg_skipped > agg_tests:
            raise ValueError("parent <testsuite> outcome sum exceeds tests")
        return JUnitReportCounts(agg_tests, agg_failures, agg_errors, agg_skipped)

    declared_tests = node.declared_tests
    if declared_tests is not None and node.direct_cases > 0 and declared_tests != node.direct_cases:
        raise ValueError(
            f"<testsuite> tests={declared_tests} disagrees with "
            f"{node.direct_cases} <testcase> entries"
        )
    suite_tests = declared_tests if declared_tests is not None else node.direct_cases
    suite_failures = max(node.declared_failures or 0, node.direct_failures)
    suite_errors = max(node.declared_errors or 0, node.direct_errors)
    suite_skipped = max(node.declared_skipped or 0, node.direct_skipped)
    if suite_failures + suite_errors + suite_skipped > suite_tests:
        raise ValueError(
            "<testsuite> outcome sum "
            f"({suite_failures + suite_errors + suite_skipped}) exceeds tests ({suite_tests})"
        )
    return JUnitReportCounts(suite_tests, suite_failures, suite_errors, suite_skipped)


def parse_and_validate_junit_xml(path: Path) -> JUnitReportCounts:
    """Strictly parse a JUnit XML file with expat and validate full tree consistency."""
    if not path.is_file():
        raise ValueError(f"JUnit XML report not found: {path}")
    raw = path.read_bytes()
    if not raw.strip():
        raise ValueError(f"JUnit XML report is empty: {path}")

    root_tag: str | None = None
    root_attrs: dict[str, str] = {}
    top_suites: list[_SuiteNode] = []
    suite_stack: list[_SuiteNode] = []
    testcase_stack: list[dict[str, bool]] = []

    def _forbid_dtd(*_args: object) -> None:
        raise ValueError("DTD/entity declarations are forbidden in JUnit XML")

    def _forbid_external_entity(*_args: object) -> int:
        raise ValueError("DTD/entity declarations are forbidden in JUnit XML")

    def _start_element(name: str, attrs: dict[str, str]) -> None:
        nonlocal root_tag, root_attrs
        local = name.rsplit("}", 1)[-1].lower()
        norm_attrs = {k.lower(): v for k, v in attrs.items()}
        if root_tag is None:
            root_tag = local
            if local not in {"testsuite", "testsuites"}:
                raise ValueError(f"unexpected JUnit root element <{local}>")
            root_attrs = norm_attrs

        if local == "testsuite":
            node = _SuiteNode(
                declared_tests=_parse_non_neg_int(norm_attrs, "tests"),
                declared_failures=_parse_non_neg_int(norm_attrs, "failures"),
                declared_errors=_parse_non_neg_int(norm_attrs, "errors"),
                declared_skipped=_parse_combined_skip_attrs(norm_attrs),
            )
            if suite_stack:
                suite_stack[-1].children.append(node)
            else:
                top_suites.append(node)
            suite_stack.append(node)
        elif local == "testcase":
            if not suite_stack:
                raise ValueError("<testcase> found outside <testsuite>")
            suite_stack[-1].direct_cases += 1
            testcase_stack.append({"failed": False, "errored": False, "skipped": False})
        elif testcase_stack:
            if local == "failure":
                testcase_stack[-1]["failed"] = True
            elif local == "error":
                testcase_stack[-1]["errored"] = True
            elif local == "skipped":
                testcase_stack[-1]["skipped"] = True

    def _end_element(name: str) -> None:
        local = name.rsplit("}", 1)[-1].lower()
        if local == "testcase" and testcase_stack:
            state = testcase_stack.pop()
            if suite_stack:
                if state["failed"]:
                    suite_stack[-1].direct_failures += 1
                elif state["errored"]:
                    suite_stack[-1].direct_errors += 1
                elif state["skipped"]:
                    suite_stack[-1].direct_skipped += 1
        elif local == "testsuite" and suite_stack:
            suite_stack.pop()

    parser = xml.parsers.expat.ParserCreate()
    parser.StartDoctypeDeclHandler = _forbid_dtd
    parser.EntityDeclHandler = _forbid_dtd
    parser.UnparsedEntityDeclHandler = _forbid_dtd
    parser.ExternalEntityRefHandler = _forbid_external_entity
    parser.StartElementHandler = _start_element
    parser.EndElementHandler = _end_element

    try:
        parser.Parse(raw, True)
    except xml.parsers.expat.ExpatError as exc:
        raise ValueError(f"malformed JUnit XML ({path.name}): {exc}") from exc

    if root_tag is None:
        raise ValueError(f"JUnit XML has no root element: {path}")

    if not top_suites:
        if root_tag == "testsuites":
            r_tests = _parse_non_neg_int(root_attrs, "tests") or 0
            r_failures = _parse_non_neg_int(root_attrs, "failures") or 0
            r_errors = _parse_non_neg_int(root_attrs, "errors") or 0
            r_skipped = _parse_combined_skip_attrs(root_attrs) or 0
            if r_tests > 0:
                raise ValueError(
                    f"root <testsuites> declares tests={r_tests} with 0 <testsuite> elements"
                )
            if r_failures > 0 or r_errors > 0 or r_skipped > 0:
                raise ValueError("root <testsuites> outcome sum exceeds declared tests")
            return JUnitReportCounts(0, 0, 0, 0)
        raise ValueError(f"JUnit XML contains no <testsuite> elements: {path}")

    reconciled = [_reconcile_suite_node(suite) for suite in top_suites]
    total_tests = sum(r.tests for r in reconciled)
    total_failures = sum(r.failures for r in reconciled)
    total_errors = sum(r.errors for r in reconciled)
    total_skipped = sum(r.skipped for r in reconciled)

    if root_tag == "testsuites":
        for attr, expected in (
            ("tests", total_tests),
            ("failures", total_failures),
            ("errors", total_errors),
        ):
            root_val = _parse_non_neg_int(root_attrs, attr)
            if root_val is not None and root_val != expected:
                raise ValueError(
                    f"root <testsuites> {attr}={root_val} disagrees with child suites ({expected})"
                )
        combined_root_skipped = _parse_combined_skip_attrs(root_attrs)
        if combined_root_skipped is not None and combined_root_skipped != total_skipped:
            raise ValueError(
                f"root <testsuites> skipped={combined_root_skipped} disagrees with "
                f"child suites ({total_skipped})"
            )

    return JUnitReportCounts(total_tests, total_failures, total_errors, total_skipped)


def verify_junit_report(path: Path, *, label: str | None = None) -> JUnitReportCounts:
    """Validate that a JUnit XML report is well-formed and has passing executed tests."""
    display = label or path.name
    counts = parse_and_validate_junit_xml(path)
    if counts.failures > 0 or counts.errors > 0:
        raise ValueError(
            f"{display}: JUnit report recorded {counts.failures} failure(s) "
            f"and {counts.errors} error(s)"
        )
    if counts.tests <= 0:
        raise ValueError(f"{display}: JUnit report recorded 0 tests")
    if counts.passed <= 0:
        raise ValueError(
            f"{display}: all {counts.tests} test(s) were skipped "
            f"({counts.skipped} skipped, 0 passed)"
        )
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify that a JUnit XML report exists, is valid, and executed passing tests.",
    )
    parser.add_argument("path", type=Path, help="Path to the JUnit XML report file")
    parser.add_argument("--label", default=None, help="Human-readable suite label for diagnostics")
    args = parser.parse_args(argv)
    display = args.label or args.path.name
    try:
        counts = verify_junit_report(args.path, label=display)
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    print(
        f"[OK] {display}: {counts.passed} passed, {counts.skipped} skipped ({counts.tests} total)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
