import hashlib
import json
import os
import shutil
import stat
import subprocess
import threading
from datetime import datetime, timezone
from uuid import UUID, uuid4

import nacl.signing
import pytest

from swarm import receipts
from swarm.bill import Bill, BillLine, Tokens
from swarm.grader import GradeResult, Stage
from swarm.receipts import SignedReceipt
from tests.task_factory import CALC_FIXED, HIDDEN_MARKER, bugfix_task, diff_for

JOB_ID = UUID("11111111-2222-3333-4444-555555555555")
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
PRIVATE_LOG_MARKER = "PRIVATE-LOG-MARKER-91c2"


# ---- canonical_json ----

def test_canonical_json_is_sorted_compact_utf8():
    assert receipts.canonical_json({"b": 1, "a": [True, None, "é"], "c": {"y": 2, "x": 1.5}}) == \
        '{"a":[true,null,"é"],"b":1,"c":{"x":1.5,"y":2}}'.encode()


def test_canonical_json_deterministic_regardless_of_insertion_order():
    assert receipts.canonical_json({"a": 1, "b": 2}) == receipts.canonical_json({"b": 2, "a": 1})


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf")])
def test_canonical_json_rejects_non_finite_floats(bad):
    with pytest.raises(ValueError):
        receipts.canonical_json({"x": [bad]})


@pytest.mark.parametrize("bad", [uuid4(), NOW, b"bytes", {1: "int key"}, {1, 2}, object()])
def test_canonical_json_rejects_non_json_values(bad):
    with pytest.raises(TypeError):
        receipts.canonical_json({"x": bad})


def test_canonical_json_round_trips_floats():
    obj = {"r": 0.1 + 0.2, "s": [1e-9, 123456.789]}
    assert receipts.canonical_json(json.loads(receipts.canonical_json(obj))) == receipts.canonical_json(obj)


# ---- keys ----

def mode(p) -> int:
    return stat.S_IMODE(os.stat(p).st_mode)


def test_key_created_with_private_permissions(tmp_path):
    key = receipts.load_or_create_key(tmp_path)
    assert isinstance(key, nacl.signing.SigningKey)
    assert mode(tmp_path / "keys") == 0o700
    assert mode(tmp_path / "keys" / "receipt.ed25519") == 0o600
    assert receipts.load_or_create_key(tmp_path).encode() == key.encode()
    assert [p.name for p in (tmp_path / "keys").iterdir()] == ["receipt.ed25519"]  # no temp files left


def test_key_refuses_group_or_other_readable_file(tmp_path):
    receipts.load_or_create_key(tmp_path)
    os.chmod(tmp_path / "keys" / "receipt.ed25519", 0o640)
    with pytest.raises(receipts.KeyFileError, match="chmod 600"):
        receipts.load_or_create_key(tmp_path)


def test_key_refuses_open_directory(tmp_path):
    receipts.load_or_create_key(tmp_path)
    os.chmod(tmp_path / "keys", 0o755)
    with pytest.raises(receipts.KeyFileError, match="chmod 700"):
        receipts.load_or_create_key(tmp_path)


def test_key_refuses_symlink_and_bad_size(tmp_path):
    keys = tmp_path / "keys"
    keys.mkdir(mode=0o700)
    target = tmp_path / "elsewhere"
    target.write_bytes(b"x" * 32)
    os.chmod(target, 0o600)
    (keys / "receipt.ed25519").symlink_to(target)
    with pytest.raises(receipts.KeyFileError):
        receipts.load_or_create_key(tmp_path)
    (keys / "receipt.ed25519").unlink()
    (keys / "receipt.ed25519").write_bytes(b"short")
    os.chmod(keys / "receipt.ed25519", 0o600)
    with pytest.raises(receipts.KeyFileError) as e:
        receipts.load_or_create_key(tmp_path)
    assert "short" not in str(e.value)


def test_concurrent_key_creation_agrees(tmp_path):
    out: list[bytes] = []
    threads = [threading.Thread(target=lambda: out.append(receipts.load_or_create_key(tmp_path).encode()))
               for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(out) == 8 and len(set(out)) == 1


# ---- payload ----

@pytest.fixture
def task(tmp_path):
    return bugfix_task(tmp_path / "t", "swarm-task-python:3")[0]


def make_bill(auth_mode="api", shadow=0) -> Bill:
    line = BillLine(UUID(int=1), "explore", "claude", "succeeded", ("claude-sonnet-4-5",), Tokens(10, 20, 30, 40),
                    3, 1, 1_000_000, 44_875, 0, 955_125, shadow, Tokens(1, 2, 0, 0) if shadow else Tokens())
    grade = BillLine(UUID(int=2), "grade", "grader", "succeeded", (), Tokens(), 0, 0, 1_000_000, 12_345, 0, 987_655)
    return Bill((line, grade), 57_220, 0, shadow, 5_000_000, JOB_ID, auth_mode, 1_000_000, 1_000_000,
                1_000_000, 2_000_000, 1_942_780)


def make_grade(perf=False) -> GradeResult:
    private = {"hidden": {"executed": 2, "failures": 0, "errors": 0, "skipped": 0, "expected": 2}}
    stages = [Stage("gate", True, {"changes": [], "reason": None}),
              Stage("visible", True, {"executed": 1, "seconds": 0.25}),
              Stage("hidden", True, {"passed": True})]
    if perf:
        private["perf"] = {"bench": "final", "pairs": 3, "warmup_runs": 1, "seed": 4242, "median_ratio": 0.5,
                           "ci_low": 0.4, "ci_high": 0.6, "mem_ratio": 1.0, "reason": "ok",
                           "base_seconds": [0.2, 0.21, 0.2], "cand_seconds": [0.1, 0.1, 0.11]}
        stages.append(Stage("perf", True, {"bench": "final", "outcome": "pass"}))
    return GradeResult("final", "pass", tuple(stages), "ev" * 32, f"{PRIVATE_LOG_MARKER} {HIDDEN_MARKER}", private)


def job_row(auth_mode="api") -> dict:
    return {"id": JOB_ID, "tenant": "t1", "agent": "claude", "auth_mode": auth_mode, "model": "claude-sonnet-4-5",
            "rate_card_version": "v1", "cap_micros": 5_000_000, "grading_reserve_micros": 1_000_000,
            "deadline": NOW, "created_at": NOW, "state": "settling"}


def payload_for(task, patch=b"diff", grade=None, bill=None, auth_mode="api", **kw):
    args = dict(job=job_row(auth_mode), task=task, image_digest="sha256:" + "ab" * 32,
                candidate_digest=hashlib.sha256(patch).hexdigest() if patch is not None else None,
                evaluator_version="ev" * 32, grade=grade if grade is not None else make_grade(),
                bill=bill or make_bill(auth_mode), outcome="accepted", reason=None,
                timestamps={"created_at": NOW, "closed_at": "2026-12-21T12:30:00Z"})
    args.update(kw)
    return receipts.build_payload(**args)


def test_payload_fields(task):
    p = payload_for(task)
    assert p["receipt_version"] == receipts.RECEIPT_VERSION
    assert p["job_id"] == str(JOB_ID)
    assert p["task"]["name"] == "calc-fix" and p["task"]["digest"] == task.digest
    assert p["task"]["base_commit"] == task.base_commit
    assert p["task"]["image"] == "swarm-task-python:3" and p["task"]["image_digest"] == "sha256:" + "ab" * 32
    assert p["candidate_patch_digest"] == hashlib.sha256(b"diff").hexdigest()
    assert p["evaluator_version"] == "ev" * 32
    assert p["verdict"] == "pass" and p["outcome"] == "accepted" and p["outcome_reason"] is None
    assert [s["name"] for s in p["grade"]["stages"]] == ["gate", "visible", "hidden"]
    assert p["private"]["hidden"]["executed"] == 2
    assert p["sample_counts"]["visible_tests"] == 1 and p["sample_counts"]["hidden_tests"] == 2
    assert p["bootstrap_seed"] is None
    assert p["usage"]["real"]["charged_micros"] == 57_220
    assert p["usage"]["real"]["tokens"] == {"input": 10, "output": 20, "cache_read": 30, "cache_write": 40}
    assert p["usage"]["shadow"]["cost_micros"] == 0
    assert p["auth_mode"] == "api"
    assert p["timestamps"] == {"created_at": "2026-12-21T12:00:00Z", "closed_at": "2026-12-21T12:30:00Z"}
    receipts.canonical_json(p)  # JSON-safe


def test_payload_of_a_round_says_how_much_is_proven_and_what_it_ran_with(task):
    from dataclasses import replace

    from swarm.grader import Stage
    grade = make_grade()
    had = replace(grade, stages=(*grade.stages, Stage("environment", True, {"key": "k", "digest": "abc", "ok": True, "reason": ""})))
    asked = [{"n": n, "words": "x", "proof": "test", "state": s, "why": ""} for n, s in enumerate(("proven", "unproven", "proven"), 1)]
    p = payload_for(task, grade=had, asked=asked)
    assert p["proven"] == {"proven": 2, "of": 3} and p["environment"] == "abc" and "packages that the project names" in receipts.render_replay(p)
    old = payload_for(task, grade=grade)
    assert not {"proven", "environment", "requirements"} & set(old) and "note:" not in receipts.render_replay(old)          # as it always was


def test_payload_never_contains_private_log(task):
    data = receipts.canonical_json(payload_for(task, grade=make_grade(perf=True))).decode()
    assert PRIVATE_LOG_MARKER not in data and HIDDEN_MARKER not in data
    assert "private_log" not in data


def test_payload_perf_seed_and_samples(task):
    p = payload_for(task, grade=make_grade(perf=True))
    assert p["bootstrap_seed"] == 4242
    assert p["sample_counts"]["perf_pairs"] == 3 and p["sample_counts"]["perf_warmup_runs"] == 1
    assert p["sample_counts"]["bootstrap_resamples"] == 10_000
    assert p["timing_sha256"] == hashlib.sha256(
        receipts.canonical_json(receipts.timing_from_grade(make_grade(perf=True)))).hexdigest()


def test_payload_owner_subscription_is_labelled_and_shadow_separate(task):
    p = payload_for(task, auth_mode="owner_subscription", bill=make_bill("owner_subscription", shadow=777))
    assert p["auth_mode"] == "owner_subscription"
    assert "owner_subscription" in p["auth_label"] and "not billed" in p["auth_label"]
    assert p["usage"]["shadow"]["cost_micros"] == 777
    assert p["usage"]["shadow"]["tokens"]["output"] == 2
    assert p["usage"]["real"]["charged_micros"] == 57_220  # shadow never folded into charges


def test_payload_without_grade_or_candidate(task):
    p = receipts.build_payload(job=job_row(), task=task, image_digest="sha256:x", candidate_digest=None,
                               evaluator_version=None, grade=None, bill=make_bill(), outcome="no_candidate",
                               reason="two sessions without improvement", timestamps={})
    assert p["verdict"] is None and p["grade"] is None and p["private"] == {}
    assert p["candidate_patch_digest"] is None and p["timing_sha256"] is None
    assert p["outcome"] == "no_candidate" and p["outcome_reason"] == "two sessions without improvement"


# ---- sign / verify ----

def test_sign_and_verify(task, tmp_path):
    key = receipts.load_or_create_key(tmp_path / "home")
    r = receipts.sign(key, payload_for(task))
    assert r.payload["public_key"] == r.public_key
    assert receipts.verify(r)
    assert SignedReceipt.from_dict(json.loads(json.dumps(r.to_dict()))) == r


def test_verify_detects_tampering(task, tmp_path):
    key = receipts.load_or_create_key(tmp_path / "home")
    r = receipts.sign(key, payload_for(task))
    changed = dict(r.payload, outcome="rejected")
    assert not receipts.verify(SignedReceipt(changed, r.signature, r.public_key))
    other = nacl.signing.SigningKey.generate()
    forged = receipts.sign(other, {k: v for k, v in r.payload.items() if k != "public_key"})
    assert receipts.verify(forged)                            # self-consistent ...
    assert not receipts.verify(forged, public_key=r.public_key)  # ... but not by the trusted key
    assert not receipts.verify(SignedReceipt(r.payload, forged.signature, r.public_key))
    assert not receipts.verify(SignedReceipt(r.payload, "!!not base64", r.public_key))


def test_sign_refuses_mismatched_public_key(task, tmp_path):
    key = receipts.load_or_create_key(tmp_path / "home")
    with pytest.raises(ValueError):
        receipts.sign(key, dict(payload_for(task), public_key="AAAA"))


# ---- bundle ----

@pytest.fixture
def bundle(task, tmp_path):
    def _make(patch=b"diff --git a/x b/x\n", grade=None, dest=None):
        key = receipts.load_or_create_key(tmp_path / "home")
        grade = grade or make_grade(perf=True)
        r = receipts.sign(key, payload_for(task, patch=patch, grade=grade))
        return receipts.write_bundle(dest or tmp_path / "bundle", r, patch, make_bill(),
                                     receipts.timing_from_grade(grade), task), r
    return _make


def test_bundle_files_and_verify(bundle):
    path, r = bundle()
    assert sorted(p.name for p in path.iterdir()) == [
        "bill.json", "digests.json", "patch.diff", "receipt.json", "replay.sh", "timing.json"]
    assert receipts.verify_bundle(path) == []
    assert receipts.verify_bundle(path, public_key=r.public_key) == []
    digests = json.loads((path / "digests.json").read_text())
    assert set(digests) == {"bill.json", "patch.diff", "receipt.json", "replay.sh", "timing.json"}
    assert os.access(path / "replay.sh", os.X_OK)
    assert json.loads((path / "timing.json").read_text())["base_seconds"] == [0.2, 0.21, 0.2]


def test_bundle_without_patch_or_timing(task, tmp_path):
    key = receipts.load_or_create_key(tmp_path / "home")
    r = receipts.sign(key, payload_for(task, patch=None, grade=make_grade()))
    path = receipts.write_bundle(tmp_path / "b", r, None, make_bill(), None, task)
    assert sorted(p.name for p in path.iterdir()) == ["bill.json", "digests.json", "receipt.json", "replay.sh"]
    assert receipts.verify_bundle(path) == []


def test_write_bundle_refuses_inconsistent_inputs(task, tmp_path):
    key = receipts.load_or_create_key(tmp_path / "home")
    r = receipts.sign(key, payload_for(task, patch=b"one"))
    with pytest.raises(ValueError, match="patch"):
        receipts.write_bundle(tmp_path / "b1", r, b"two", make_bill(), None, task)
    with pytest.raises(ValueError, match="bill"):
        receipts.write_bundle(tmp_path / "b2", r, b"one", make_bill("owner_subscription", 5), None, task)
    with pytest.raises(ValueError, match="timing"):
        receipts.write_bundle(tmp_path / "b3", r, b"one", make_bill(), {"base_seconds": [1.0]}, task)


def test_write_bundle_is_rewritable(bundle, tmp_path):
    path, _ = bundle()
    path2, _ = bundle(dest=path)  # crash-retry rewrites the same directory
    assert path2 == path and receipts.verify_bundle(path) == []


def _edit_json(p, fn):
    d = json.loads(p.read_text())
    fn(d)
    p.write_text(json.dumps(d))


@pytest.mark.parametrize("tamper,expect", [
    (lambda p: _edit_json(p / "receipt.json", lambda d: d["payload"].update(outcome="rejected")), "signature"),
    (lambda p: _edit_json(p / "receipt.json", lambda d: d.update(signature=d["signature"][::-1])), "signature"),
    (lambda p: (p / "patch.diff").write_bytes(b"diff --git a/y b/y\n"), "patch.diff"),
    (lambda p: _edit_json(p / "bill.json", lambda d: d["totals"].update(charged_micros=1)), "bill.json"),
    (lambda p: _edit_json(p / "timing.json", lambda d: d.update(base_seconds=[9.0])), "timing.json"),
    (lambda p: (p / "replay.sh").write_text("#!/bin/sh\nexit 0\n"), "replay.sh"),
    (lambda p: _edit_json(p / "digests.json", lambda d: d.update({"bill.json": "0" * 64})), "bill.json"),
    (lambda p: (p / "extra.txt").write_text("hi"), "extra.txt"),
    (lambda p: (p / "timing.json").unlink(), "timing.json"),
    (lambda p: (p / "patch.diff").unlink(), "patch.diff"),
    (lambda p: (p / "digests.json").unlink(), "digests.json"),
    (lambda p: (p / "receipt.json").write_text("{not json"), "receipt.json"),
])
def test_verify_bundle_detects_tampering(bundle, tamper, expect):
    path, _ = bundle()
    tamper(path)
    problems = receipts.verify_bundle(path)
    assert problems and any(expect in p for p in problems), problems


def test_verify_bundle_detects_consistent_rewrite_of_bill_and_digests(bundle):
    """Rewriting bill.json AND its digest still fails: the signed payload pins bill_sha256."""
    path, _ = bundle()
    _edit_json(path / "bill.json", lambda d: d["totals"].update(charged_micros=1))
    _edit_json(path / "digests.json",
               lambda d: d.update({"bill.json": hashlib.sha256((path / "bill.json").read_bytes()).hexdigest()}))
    assert any("bill.json" in p for p in receipts.verify_bundle(path))


def test_verify_bundle_with_untrusted_key(bundle, tmp_path):
    path, _ = bundle()
    other = nacl.signing.SigningKey.generate()
    assert receipts.verify_bundle(path, public_key=receipts.public_key_b64(other)) != []


def test_verify_bundle_checks_the_expected_job_id(bundle):
    """M6: a valid bundle of job A copied to job B's place fails when job B's id is expected."""
    path, r = bundle()
    assert receipts.verify_bundle(path, job_id=r.payload["job_id"]) == []
    problems = receipts.verify_bundle(path, job_id="00000000-0000-0000-0000-000000000001")
    assert any("job" in p and r.payload["job_id"] in p for p in problems), problems


# ---- replay (real Docker) ----

def run_replay(bundle_dir, task_root, tmp_path):
    env = {**os.environ, "TMPDIR": str(tmp_path)}
    return subprocess.run(["sh", str(bundle_dir / "replay.sh"), str(task_root)], capture_output=True,
                          text=True, env=env, timeout=300)


@pytest.mark.docker
def test_replay_passes_with_fix_and_fails_without(task_image, tmp_path):
    if shutil.which("docker") is None:
        pytest.skip("docker CLI not found")
    task, repo = bugfix_task(tmp_path / "task", task_image)
    patch = diff_for(repo, {"src/calc.py": CALC_FIXED})
    key = receipts.load_or_create_key(tmp_path / "home")
    work = tmp_path / "replay-tmp"
    work.mkdir()

    fixed = receipts.write_bundle(tmp_path / "fixed", receipts.sign(key, payload_for(task, patch=patch)),
                                  patch, make_bill(), receipts.timing_from_grade(make_grade()), task)
    assert receipts.verify_bundle(fixed) == []
    r = run_replay(fixed, task.root, work)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "1 passed" in r.stdout

    base = receipts.write_bundle(tmp_path / "base", receipts.sign(key, payload_for(task, patch=None)),
                                 None, make_bill(), None, task)
    r = run_replay(base, task.root, work)
    assert r.returncode != 0
    assert "1 failed" in r.stdout
    assert list(work.iterdir()) == []  # temp dirs cleaned up
