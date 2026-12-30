"""Signed receipts and result bundles (spec §8.6).

A receipt is an Ed25519 signature over `canonical_json(payload)`. The payload pins everything
the bundle carries, so the signature covers the whole bundle:
    candidate_patch_digest = sha256(patch.diff)
    bill_sha256            = sha256(canonical_json(bill.to_dict()))      (bill.json)
    timing_sha256          = sha256(canonical_json(timing))              (timing.json, perf only)
    task.*                 -> replay.sh is re-rendered from the payload and compared byte for byte
digests.json lists sha256 of every other file, for a quick integrity check without the key.

`verify` / `verify_bundle` check that a receipt is signed by the public key it names; pass the
service's known `public_key` to also check *who* signed it (the trust anchor).

The key lives at <home>/keys/receipt.ed25519 (raw 32-byte seed, 0600, directory 0700). Key
material is never logged or put in exception messages.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import shlex
import stat
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

import nacl.exceptions
import nacl.signing

from swarm.bill import Bill
from swarm.grader import GradeResult
from swarm.stats import RESAMPLES
from swarm import sources
from swarm.tasks import Task

RECEIPT_VERSION = 1
KEY_FILE = "receipt.ed25519"
SEED_BYTES = 32
FILES = ("receipt.json", "patch.diff", "bill.json", "timing.json", "replay.sh", "digests.json")
AUTH_LABELS = {
    "api": "api: metered through the swarm gateway and billed",
    "owner_subscription": ("owner_subscription: the owner's own CLI login on the owner's machine; "
                           "usage is shadow-priced only, not billed, and excluded from experiments"),
    "mixed": ("mixed: some sessions were metered through the swarm gateway and billed, others used the "
              "owner's own CLI login (shadow-priced, not billed); excluded from experiments"),
}
TIMING_KEYS = ("bench", "pairs", "warmup_runs", "seed", "median_ratio", "ci_low", "ci_high", "mem_ratio",
               "reason", "base_seconds", "cand_seconds")


class KeyFileError(Exception):
    pass


# ---- canonical JSON ----

def _check(obj: Any, path: str = "$") -> None:
    if obj is None or isinstance(obj, (bool, str)):
        return
    if isinstance(obj, int):
        return
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"non-finite float at {path}")
        return
    if isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            _check(v, f"{path}[{i}]")
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            if not isinstance(k, str):
                raise TypeError(f"non-string key {k!r} at {path}")
            _check(v, f"{path}.{k}")
        return
    raise TypeError(f"not JSON-safe: {type(obj).__name__} at {path}")


def canonical_json(obj: Any) -> bytes:
    """Deterministic JSON: sorted keys, no whitespace, UTF-8, finite floats only.

    Only dict (str keys), list/tuple, str, int, float, bool and None are accepted; convert
    UUIDs and datetimes to strings first (see `jsonable`). Money values are ints by convention.
    """
    _check(obj)
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def iso_z(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError("naive datetime in a receipt")
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def jsonable(obj: Any) -> Any:
    """UUID -> str, datetime -> ISO-8601 UTC with Z, Path -> str, tuple -> list, recursively."""
    if isinstance(obj, UUID):
        return str(obj)
    if isinstance(obj, datetime):
        return iso_z(obj)
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, dict):
        return {str(k): jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [jsonable(v) for v in obj]
    return obj


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---- keys ----

def _private_mode(st: os.stat_result, what: str, fix: str) -> None:
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise KeyFileError(f"{what} is accessible by group or others "
                           f"(mode {stat.S_IMODE(st.st_mode):o}); run `{fix}` and retry")


def _read_key(path: Path) -> nacl.signing.SigningKey:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as e:
        raise KeyFileError(f"cannot open receipt key {path} (it must be a regular file, not a link): "
                           f"{e.strerror}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise KeyFileError(f"receipt key {path} is not a regular file")
        _private_mode(st, f"receipt key {path}", f"chmod 600 {path}")
        seed = os.read(fd, SEED_BYTES + 1)
    finally:
        os.close(fd)
    if len(seed) != SEED_BYTES:
        raise KeyFileError(f"receipt key {path} is malformed (expected a {SEED_BYTES}-byte seed)")
    return nacl.signing.SigningKey(seed)


def load_or_create_key(home: Path) -> nacl.signing.SigningKey:
    """The service's receipt signing key, created on first use.

    Creates <home>/keys (0700) and <home>/keys/receipt.ed25519 (0600) atomically: the seed is
    written to a private temp file and linked into place, so a concurrent creator or a crash
    never leaves a partial key. Refuses a key file or directory readable by group or others.
    """
    keys = Path(home) / "keys"
    keys.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(keys)
    if not stat.S_ISDIR(st.st_mode):
        raise KeyFileError(f"{keys} is not a directory")
    _private_mode(st, f"key directory {keys}", f"chmod 700 {keys}")
    path = keys / KEY_FILE
    if not os.path.lexists(path):
        fd, tmp = tempfile.mkstemp(dir=keys, prefix=".receipt-")  # 0600
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(nacl.signing.SigningKey.generate().encode())
                f.flush()
                os.fsync(f.fileno())
            try:
                os.link(tmp, path)          # atomic; fails if another creator won
            except FileExistsError:
                pass
        finally:
            os.unlink(tmp)
        dir_fd = os.open(keys, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    return _read_key(path)


def public_key_b64(key: nacl.signing.SigningKey) -> str:
    return base64.b64encode(key.verify_key.encode()).decode()


# ---- payload ----

def timing_from_grade(grade: GradeResult | None) -> dict | None:
    """Perf timing record for timing.json (from the grade's private detail), None if no perf."""
    if grade is None or "perf" not in grade.private_detail:
        return None
    perf = grade.private_detail["perf"]
    return jsonable({k: perf[k] for k in TIMING_KEYS if k in perf})


def _digest_json(obj: Any) -> str:
    return sha256_hex(canonical_json(obj))


def _sample_counts(grade: GradeResult | None) -> dict:
    counts: dict[str, Any] = {}
    if grade is None:
        return counts
    for s in grade.stages:
        if s.name == "visible" and "executed" in s.detail:
            counts["visible_tests"] = s.detail["executed"]
    hidden = grade.private_detail.get("hidden", {})
    if hidden.get("executed") is not None:
        counts["hidden_tests"] = hidden["executed"]
    perf = grade.private_detail.get("perf")
    if perf is not None:
        counts["perf_pairs"] = len(perf.get("cand_seconds", ())) or perf.get("pairs")
        counts["perf_warmup_runs"] = perf.get("warmup_runs")
        if "median_ratio" in perf:
            counts["bootstrap_resamples"] = RESAMPLES
    return counts


def build_payload(*, job: dict, task: Task | None, image_digest: str | None, candidate_digest: str | None,
                  evaluator_version: str | None, grade: GradeResult | None, bill: Bill,
                  outcome: str, reason: str | None, timestamps: dict, asked: Sequence[dict] = ()) -> dict:
    """The receipt payload (spec §8.6). JSON-safe; `sign` adds `public_key`.

    `grade.private_detail` goes under "private": a receipt belongs to the requester, so it may
    carry hidden-derived counts and final perf statistics. `grade.private_log` (raw hidden-test
    and bench output) is never included.

    `asked`: what the person asked for, each with its state (requirements.states). A round has them, other jobs do not. How many
    are proven stands beside it: the verdict alone does not say so.

    `task` is None when the task folder cannot be loaded or no longer matches the job's
    task_digest (outcome_reason task_unavailable / task_changed): the task block then carries
    only what the job row knows (digest, path); the other fields are empty strings.
    """
    auth_mode = job["auth_mode"]
    perf = grade.private_detail.get("perf", {}) if grade is not None else {}
    timing = timing_from_grade(grade)
    bill_dict = bill.to_dict()
    real = {"charged_micros": bill.total_charged, "absorbed_micros": bill.total_absorbed,
            "grading_charged_micros": bill.grading_charged,
            "requests": sum(x.requests for x in bill.lines),
            "estimated_requests": sum(x.estimated for x in bill.lines),
            "tokens": _sum_tokens(x.tokens for x in bill.lines)}
    shadow = {"cost_micros": bill.shadow_total, "tokens": _sum_tokens(x.shadow_tokens for x in bill.lines),
              "note": "priced for reporting only; never charged"}
    payload = {
        "receipt_version": RECEIPT_VERSION,
        "job_id": str(job["id"]),
        "tenant": job.get("tenant"),
        "agent": job.get("agent"),
        "model": job.get("model"),
        "strategy": job.get("strategy"),
        "auth_mode": auth_mode,
        "auth_label": AUTH_LABELS.get(auth_mode, auth_mode),
        "sources": [{"name": s.name, "kind": s.kind, "agent": s.agent, "model": s.model, "supplier": s.supplier}
                    for s in sources.job_sources(job)],
        "rate_card_version": job.get("rate_card_version"),
        "task": {
            "name": task.name, "kind": task.kind, "digest": task.digest, "base_commit": task.base_commit,
            "image": task.image, "image_digest": image_digest,
            "path": str(job.get("task_path") or task.root.resolve()), "repo": task.repo,
            "checks": {"build": task.checks.build, "visible_tests": task.checks.visible_tests},
        } if task is not None else {
            "name": "", "kind": None, "digest": job["task_digest"], "base_commit": "",
            "image": "", "image_digest": image_digest, "path": str(job.get("task_path") or ""), "repo": "",
            "checks": {"build": "", "visible_tests": ""},
        },
        "candidate_patch_digest": candidate_digest,
        "evaluator_version": evaluator_version or (grade.evaluator_version if grade is not None else None),
        "verdict": grade.verdict if grade is not None else None,
        "grade": None if grade is None else {
            "mode": grade.mode, "verdict": grade.verdict,
            "stages": [{"name": s.name, "ok": s.ok, "detail": s.detail} for s in grade.stages]},
        "private": dict(grade.private_detail) if grade is not None else {},
        "sample_counts": _sample_counts(grade),
        "bootstrap_seed": perf.get("seed"),
        "outcome": outcome,
        "outcome_reason": reason,
        "usage": {"real": real, "shadow": shadow, "cap_micros": bill.cap,
                  "grading_reserve_micros": bill.reserve_micros},
        "bill_sha256": _digest_json(bill_dict),
        "timing_sha256": None if timing is None else _digest_json(timing),
        "timestamps": dict(timestamps),
    }
    if asked:
        payload["requirements"] = list(asked)
        payload["proven"] = {"proven": sum(r["state"] == "proven" for r in asked), "of": len(asked)}
    if env := next((s.detail for s in grade.stages if s.name == "environment"), None) if grade is not None else None:
        payload["environment"] = env.get("digest")      # of the installed packages that the final check ran with
    payload = jsonable(payload)
    canonical_json(payload)  # fail here, not at signing time, if anything is not JSON-safe
    return payload


def _sum_tokens(items) -> dict[str, int]:
    total = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
    for t in items:
        for k, v in t.to_dict().items():
            total[k] += v
    return total


# ---- signing ----

@dataclass(frozen=True)
class SignedReceipt:
    payload: dict
    signature: str      # base64 Ed25519 signature over canonical_json(payload)
    public_key: str     # base64 Ed25519 verify key (also inside the payload)

    @property
    def verdict(self) -> str | None:
        return self.payload.get("verdict")

    @property
    def candidate_digest(self) -> str | None:
        return self.payload.get("candidate_patch_digest")

    def to_dict(self) -> dict:
        return {"payload": self.payload, "signature": self.signature, "public_key": self.public_key}

    @classmethod
    def from_dict(cls, d: dict) -> SignedReceipt:
        return cls(d["payload"], d["signature"], d["public_key"])


def sign(key: nacl.signing.SigningKey, payload: dict) -> SignedReceipt:
    pub = public_key_b64(key)
    if payload.get("public_key", pub) != pub:
        raise ValueError("payload names a different public key than the signing key")
    payload = {**payload, "public_key": pub}
    sig = key.sign(canonical_json(payload)).signature
    return SignedReceipt(payload, base64.b64encode(sig).decode(), pub)


def _verify_problems(receipt: SignedReceipt, public_key: str | None) -> list[str]:
    if public_key is not None and receipt.public_key != public_key:
        return ["signature: signed by an untrusted public key"]
    if not isinstance(receipt.payload, dict) or receipt.payload.get("public_key") != receipt.public_key:
        return ["signature: payload public_key does not match the receipt's public_key"]
    try:
        vk = nacl.signing.VerifyKey(base64.b64decode(receipt.public_key, validate=True))
        vk.verify(canonical_json(receipt.payload), base64.b64decode(receipt.signature, validate=True))
    except (binascii.Error, ValueError, TypeError, nacl.exceptions.BadSignatureError,
            nacl.exceptions.CryptoError):
        return ["signature: invalid signature over the payload"]
    return []


def verify(receipt: SignedReceipt, public_key: str | None = None) -> bool:
    """True iff the signature over the canonical payload is valid for the receipt's key (and, if
    `public_key` is given, that key is the trusted one)."""
    return not _verify_problems(receipt, public_key)


# ---- bundle ----

def _safe(text: Any) -> str:
    """For comments in replay.sh: no newlines or shell-significant characters."""
    return "".join(c if c.isalnum() or c in "._:-" else "_" for c in str(text))


def render_replay(payload: dict) -> str:
    """replay.sh, rendered only from signed payload fields (so verify_bundle can re-render it)."""
    t = payload["task"]
    q = shlex.quote
    cmd = f"{t['checks']['build']} && {t['checks']['visible_tests']}"
    # not in the receipts of before, whose script stays as it was
    bare = 'echo "replay: note: the check also had the packages that the project names; they are not installed here" >&2\n' if payload.get("environment") else ""
    return f"""#!/bin/sh
# Replay of swarm job {_safe(payload['job_id'])} (task {_safe(t['name'])}, outcome {_safe(payload['outcome'])}).
# Re-applies patch.diff to the base commit in an empty directory and runs the task's build and
# visible tests inside the task image with no network.  Usage: sh replay.sh [TASK_FOLDER]
set -eu
TASK_PATH=${{1:-{q(t['path'])}}}
REPO={q(t['repo'])}
case "$REPO" in /*) ;; *) REPO="$TASK_PATH/$REPO" ;; esac
BASE_COMMIT={q(t['base_commit'])}
IMAGE={q(t['image'])}
IMAGE_DIGEST={q(str(t['image_digest']))}
HERE=$(cd "$(dirname "$0")" && pwd)
WORK=$(mktemp -d "${{TMPDIR:-/tmp}}/swarm-replay.XXXXXX")
trap 'rm -rf "$WORK"' EXIT
trap 'exit 130' INT TERM
ID=$(docker image inspect --format '{{{{.Id}}}}' "$IMAGE" 2>/dev/null || true)
if [ "$ID" != "$IMAGE_DIGEST" ]; then
  echo "replay: warning: $IMAGE is ${{ID:-missing}}, the receipt recorded $IMAGE_DIGEST" >&2
fi
{bare}git -C "$REPO" cat-file -e "$BASE_COMMIT^{{commit}}"
git -C "$REPO" archive "$BASE_COMMIT" | tar -x -C "$WORK"
if [ -s "$HERE/patch.diff" ]; then
  (cd "$WORK" && GIT_CEILING_DIRECTORIES=$(dirname "$WORK") git apply "$HERE/patch.diff")
fi
docker run --rm --network none --user "$(id -u):$(id -g)" -e HOME=/tmp \\
  -v "$WORK:/work" -w /work "$IMAGE" sh -c {q(cmd)}
"""


def _atomic_write(path: Path, data: bytes, mode: int = 0o644) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _pretty(obj: Any) -> bytes:
    return (json.dumps(obj, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()


def write_bundle(dest: Path, receipt: SignedReceipt, patch: bytes | None, bill: Bill,
                 timing: dict | None, task: Task | None) -> Path:
    """Write the result bundle into directory `dest` (created; rewritable for crash retries).

    Refuses inputs that do not match what the receipt signed (patch digest, bill, timing, task).
    """
    p = receipt.payload
    if not verify(receipt):
        raise ValueError("receipt signature does not verify")
    if task is not None and p["task"]["digest"] != task.digest:   # None: task folder unavailable
        raise ValueError("task does not match the receipt")
    if patch is None:
        if p["candidate_patch_digest"] is not None:
            raise ValueError("receipt names a candidate patch but none was given")
    elif sha256_hex(patch) != p["candidate_patch_digest"]:
        raise ValueError("patch does not match the receipt's candidate_patch_digest")
    bill_dict = bill.to_dict()
    if _digest_json(bill_dict) != p["bill_sha256"]:
        raise ValueError("bill does not match the receipt's bill_sha256")
    timing = jsonable(timing) if timing is not None else None
    if (None if timing is None else _digest_json(timing)) != p["timing_sha256"]:
        raise ValueError("timing does not match the receipt's timing_sha256")

    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    files: dict[str, tuple[bytes, int]] = {
        "receipt.json": (_pretty(receipt.to_dict()), 0o644),
        "bill.json": (_pretty(bill_dict), 0o644),
        "replay.sh": (render_replay(p).encode(), 0o755),
    }
    if patch is not None:
        files["patch.diff"] = (patch, 0o644)
    if timing is not None:
        files["timing.json"] = (_pretty(timing), 0o644)
    for name in FILES:  # a rewrite must not leave files from an earlier attempt behind
        if name not in files and name != "digests.json":
            (dest / name).unlink(missing_ok=True)
    for name, (data, mode) in files.items():
        _atomic_write(dest / name, data, mode)
    digests = {name: sha256_hex(data) for name, (data, _) in files.items()}
    _atomic_write(dest / "digests.json", _pretty(digests))
    return dest


def _load_json(path: Path) -> Any:
    return json.loads(path.read_bytes().decode("utf-8"))


def verify_bundle(path: Path, public_key: str | None = None, job_id: str | None = None) -> list[str]:
    """Problems found in a bundle; [] means the signature and every file check out.

    Checks: receipt signature (and trusted key if given); the signed job_id equals `job_id` if
    given (a valid bundle of another job is not this job's result); digests.json lists exactly
    the other files and each digest matches; patch.diff, bill.json, timing.json and replay.sh
    match what the signed payload pins.
    """
    path = Path(path)
    if not path.is_dir():
        return [f"{path}: not a directory"]
    problems: list[str] = []
    present = {p.name for p in path.iterdir()}
    for extra in sorted(present - set(FILES)):
        problems.append(f"{extra}: unexpected file in bundle")

    try:
        receipt = SignedReceipt.from_dict(_load_json(path / "receipt.json"))
    except (OSError, ValueError, KeyError, TypeError) as e:
        return problems + [f"receipt.json: unreadable ({type(e).__name__})"]
    problems += _verify_problems(receipt, public_key)
    p = receipt.payload
    if job_id is not None and (not isinstance(p, dict) or str(p.get("job_id")) != str(job_id)):
        signed = p.get("job_id") if isinstance(p, dict) else None
        problems.append(f"receipt.json: signed for job {signed}, expected job {job_id}")

    try:
        digests = _load_json(path / "digests.json")
        if not isinstance(digests, dict):
            raise ValueError
    except (OSError, ValueError):
        problems.append("digests.json: missing or unreadable")
        digests = {}
    listed = set(digests)
    for name in sorted((present & set(FILES)) - {"digests.json"} - listed):
        if digests:
            problems.append(f"{name}: not listed in digests.json")
    for name in sorted(listed):
        f = path / name
        if name not in FILES or name == "digests.json":
            problems.append(f"digests.json: lists unexpected file {name}")
        elif not f.is_file():
            problems.append(f"{name}: listed in digests.json but missing")
        elif sha256_hex(f.read_bytes()) != digests[name]:
            problems.append(f"{name}: digest mismatch")

    def read(name: str) -> bytes | None:
        f = path / name
        return f.read_bytes() if f.is_file() else None

    try:
        patch = read("patch.diff")
        want = p.get("candidate_patch_digest")
        if want is not None and patch is None:
            problems.append("patch.diff: missing, but the receipt names a candidate patch")
        elif patch is not None and sha256_hex(patch) != want:
            problems.append("patch.diff: does not match the signed candidate_patch_digest")

        for name, key in (("bill.json", "bill_sha256"), ("timing.json", "timing_sha256")):
            data, want = read(name), p.get(key)
            if data is None:
                if want is not None:
                    problems.append(f"{name}: missing, but the receipt pins {key}")
                continue
            try:
                ok = want is not None and _digest_json(json.loads(data.decode("utf-8"))) == want
            except (ValueError, TypeError):
                ok = False
            if not ok:
                problems.append(f"{name}: does not match the signed {key}")

        replay = read("replay.sh")
        if replay is None:
            problems.append("replay.sh: missing")
        elif replay != render_replay(p).encode():
            problems.append("replay.sh: differs from the script the receipt describes")
    except (KeyError, TypeError, AttributeError):
        problems.append("receipt.json: payload is missing required fields")
    return problems
