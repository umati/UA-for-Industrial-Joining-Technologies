"""Unit tests for ``scripts/verify_junit_report.py``."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts import verify_junit_report


def test_verify_junit_report_accepts_pytest_vitest_and_playwright_shapes(tmp_path: Path) -> None:
    pytest_xml = tmp_path / "pytest-unit.xml"
    pytest_xml.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuites name="pytest tests">'
        '<testsuite name="pytest" tests="3" errors="0" failures="0" skipped="1">'
        '<testcase classname="a" name="t1"/>'
        '<testcase classname="a" name="t2"/>'
        '<testcase classname="a" name="t3"><skipped message="opt"/></testcase>'
        "</testsuite></testsuites>\n",
        encoding="utf-8",
    )
    vitest_xml = tmp_path / "vitest.xml"
    vitest_xml.write_text(
        '<?xml version="1.0" encoding="UTF-8" ?>'
        '<testsuites name="vitest tests" tests="2" failures="0" errors="0">'
        '<testsuite name="a.test.mjs" tests="2" failures="0" errors="0" skipped="0">'
        '<testcase classname="a.test.mjs" name="works 1"/>'
        '<testcase classname="a.test.mjs" name="works 2"/>'
        "</testsuite></testsuites>\n",
        encoding="utf-8",
    )
    playwright_xml = tmp_path / "playwright.xml"
    playwright_xml.write_text(
        '<testsuites id="" name="" tests="1" failures="0" skipped="0" errors="0">'
        '<testsuite name="smoke.spec.mjs" tests="1" failures="0" skipped="0" errors="0">'
        '<testcase name="loads" classname="smoke.spec.mjs"/>'
        "</testsuite></testsuites>\n",
        encoding="utf-8",
    )

    assert verify_junit_report.main([str(pytest_xml), "--label", "pytest"]) == 0
    assert verify_junit_report.main([str(vitest_xml), "--label", "vitest"]) == 0
    assert verify_junit_report.main([str(playwright_xml), "--label", "playwright"]) == 0


@pytest.mark.parametrize(
    ("xml_body", "expected_error"),
    [
        ("", "empty"),
        ('<testsuite tests="1" failures="0"><testcase name="a"/>', "malformed"),
        (
            '<!DOCTYPE testsuite [<!ENTITY xxe "bad">]><testsuite tests="1" failures="0"/>',
            "DTD/entity",
        ),
        ('<testsuite tests="-1" failures="0" errors="0" skipped="0"/>', "non-negative"),
        ('<testsuite tests="0" failures="0" errors="0" skipped="0"/>', "0 tests"),
        (
            '<testsuites tests="4" failures="0" errors="0" skipped="4">'
            '<testsuite tests="4" failures="0" errors="0" skipped="4"/></testsuites>',
            "all 4 test(s) were skipped",
        ),
        (
            '<testsuite tests="1" failures="0" errors="0">'
            '<testcase name="only_skip"><skipped message="env"/></testcase></testsuite>',
            "all 1 test(s) were skipped",
        ),
        (
            '<testsuites tests="2" failures="1" errors="0" skipped="0">'
            '<testsuite tests="2" failures="0" errors="0" skipped="0"/></testsuites>',
            "disagrees with child suites",
        ),
        (
            '<testsuite tests="2" failures="1" errors="0" skipped="0">'
            '<testcase name="a"/><testcase name="b"><failure/></testcase></testsuite>',
            "1 failure(s)",
        ),
        (
            '<testsuite tests="5" failures="0" errors="0" skipped="0">'
            '<testcase name="only_one"/></testsuite>',
            "disagrees with 1 <testcase>",
        ),
        (
            '<testsuites tests="1" failures="0" errors="0"/>',
            "0 <testsuite> elements",
        ),
        (
            '<testsuite tests="2" failures="0" errors="0" skip="2">'
            '<testcase name="a"><skipped/></testcase>'
            '<testcase name="b"><skipped/></testcase></testsuite>',
            "all 2 test(s) were skipped",
        ),
        (
            '<testsuite tests="1" failures="1" errors="0">'
            '<testsuite tests="1" failures="0" errors="0"><testcase name="a"/></testsuite>'
            "</testsuite>",
            "parent <testsuite> failures=1 disagrees with child suites (0)",
        ),
    ],
)
def test_verify_junit_report_fails_closed_on_invalid_or_unexecuted_reports(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    xml_body: str,
    expected_error: str,
) -> None:
    report = tmp_path / "bad.xml"
    report.write_text(xml_body, encoding="utf-8")
    rc = verify_junit_report.main([str(report), "--label", "docker-unit"])
    err = capsys.readouterr().err
    assert rc == 1
    assert expected_error in err


def test_verify_junit_report_fails_when_file_missing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = verify_junit_report.main([str(tmp_path / "missing.xml"), "--label", "docker-unit"])
    err = capsys.readouterr().err
    assert rc == 1
    assert "not found" in err
