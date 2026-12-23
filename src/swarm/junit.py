"""JUnit XML test reports (pytest `--junitxml`): summarise, judge, decide on flaky reruns.

Exit codes of untrusted test runs are not trusted (spec §8.3); the report is. Stdlib only and
no `from __future__` import: the sandbox prepends this file's source to the in-container
runner, which parses the report as root.

Test ids are `<classname>::<name>` as written in the report, e.g. `tests.test_calc::test_add`;
`[checks].flaky` uses the same form.
"""
import xml.etree.ElementTree as ET

MAX_IDS = 50
MAX_ID_BYTES = 200        # per failing test id
MAX_IDS_BYTES = 8 * 1024  # all failing ids together


def summarize(xml: bytes) -> dict:
    executed = failures = errors = skipped = collection_errors = 0
    failed: list[str] = []
    for case in ET.fromstring(xml).iter("testcase"):
        tags = {child.tag for child in case}
        if "skipped" in tags:
            skipped += 1
            continue
        executed += 1
        failures += "failure" in tags
        errors += "error" in tags
        if tags & {"failure", "error"}:
            failed.append(f"{case.get('classname', '')}::{case.get('name', '')}")
        collection_errors += "error" in tags and not case.get("classname")  # pytest's form
    return {"executed": executed, "failures": failures, "errors": errors, "skipped": skipped,
            "collection_errors": collection_errors, "failed_total": len(failed), **_capped(failed)}


def _capped(ids: list[str]) -> dict:
    """At most MAX_IDS ids of at most MAX_ID_BYTES each, MAX_IDS_BYTES in all."""
    out, total, truncated = [], 0, len(ids) > MAX_IDS
    for i in ids[:MAX_IDS]:
        raw = i.encode("utf-8")
        if len(raw) > MAX_ID_BYTES:
            i, truncated = raw[: MAX_ID_BYTES - 3].decode("utf-8", "ignore") + "...", True
        total += len(i.encode("utf-8"))
        if total > MAX_IDS_BYTES:
            truncated = True
            break
        out.append(i)
    return {"failed_ids": out, "ids_truncated": truncated}


def failure_reason(summary: dict | None, expected: int) -> str | None:
    """Why a run does not pass, or None if it does. Counts only: safe for hidden runs."""
    if summary is None:
        return "no test report"
    if "error" in summary:
        return f"bad test report: {summary['error']}"
    if summary["failures"] or summary["errors"]:
        return f"{summary['failures']} failed, {summary['errors']} errors"
    if summary["executed"] != expected:
        return f"executed {summary['executed']} tests, baseline executed {expected}"
    return None


def rerunnable(summary: dict | None, expected: int, flaky: tuple[str, ...]) -> bool:
    """Rerun only when the report is complete and every failing test is declared flaky."""
    if not summary or "error" in summary or summary["executed"] != expected:
        return False
    ids = summary["failed_ids"]
    if not ids or summary.get("ids_truncated") or summary["failed_total"] != len(ids):
        return False  # only a complete, exact list of failing ids can be checked against flaky
    return set(ids) <= set(flaky)
