"""Opt-in Linux data leases for two pinned PGM snapshots or synthetic probes. No installer."""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from time import monotonic

# Reuse the pinned, bounded OCR runner in this trusted source checkout. Do not use PATH
# to locate tools, or read a PDF, its workspace, a plugin, or a component installation.
_ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_ROOT / "src"), str(_ROOT / "examples/pdf_region_receipt")]
from inspect_region import BlockedError, _local_root, local, read, require, sha
from ocr_crop import _DATA, _PINS, _run

_ENGINE = Path("/usr/bin/tesseract")
_MODEL = Path(_DATA) / "eng.traineddata"
_SIZE = 4_113_088
_CAP = 4 << 20
_ENGINE_BYTES = 51_536
_CODES = ("2048", "3264", "4261")
_DIGITS = {
    "0": (14, 17, 17, 17, 17, 17, 14),
    "1": (4, 12, 4, 4, 4, 4, 14),
    "2": (14, 17, 1, 2, 4, 8, 31),
    "3": (30, 1, 1, 14, 1, 1, 30),
    "4": (2, 6, 10, 18, 31, 2, 2),
    "6": (14, 16, 16, 30, 17, 17, 14),
    "8": (14, 17, 17, 14, 17, 17, 14),
}
_SCOPE = {"scope": "local_eng_data_only", "market_verified": False, "installed": False,
          "persistent": False, "access_control": False}


def _pgm(code: str) -> bytes:
    require(code in _CODES, "invalid_code")
    rows = []
    for row in range(7):
        bits = (255 if not _DIGITS[d][row] & mask else 0 for d in code for mask in (16, 8, 4, 2, 1, 0, 0))
        stripe = b"".join(bytes([bit]) * 6 for bit in bits)
        rows.append((b"\xff" * 22 + stripe + b"\xff" * 22) * 8)
    edge = b"\xff" * (22 * 212)
    return b"P5\n212 100\n255\n" + edge + b"".join(rows) + edge


_HEADER = b"P5\n212 100\n255\n"
_LENGTH = len(_HEADER) + 21200


def _inputs(selected):
    if isinstance(selected, str):
        require(len(selected) <= 64, "invalid_samples")
        codes = json.loads(selected)
        require(isinstance(codes, list) and len(codes) == 2 and codes[0] != codes[1]
                and all(type(s) is str and s in _CODES for s in codes), "invalid_samples")
        payloads = [_pgm(v) for v in codes]
        return "synthetic", [{"code": c} for c in codes], payloads, lambda: None

    name, *pins = selected
    require(sys.platform == "linux" and 0 < len(os.fsencode(name)) <= 2048 and str(Path(name)) == name
            and len(pins) == 2 and pins[0] != pins[1] and all(re.fullmatch("[0-9a-f]{64}", v) for v in pins),
            "invalid_pair")
    root = Path(name)
    parent = _private(root, 0o700)
    base = Path(os.environ.get("TMPDIR") or "/tmp")
    _local_root(base)
    require(not base.is_relative_to(root), "input_cannot_be_temp")
    files = (root / "A.pgm", root / "B.pgm")
    stamps = [local(path, _LENGTH) for path in files]

    def verify():
        require(_private(root, 0o700) == parent)
        with os.scandir(root) as members:
            for index, member in enumerate(members):
                require(index < 2 and member.name in {"A.pgm", "B.pgm"}, "unexpected_input")
        result = []
        for path, stamp, pin in zip(files, stamps, pins, strict=True):
            info = path.lstat()
            require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) in (0o400, 0o600))
            data = read(path, _LENGTH, pin, stamp)
            require(len(data) == _LENGTH and data.startswith(_HEADER), "unsupported_pgm")
            result.append(data)
        require(_private(root, 0o700) == parent and [local(path, _LENGTH) for path in files] == stamps)
        return result

    # A digest alone does not grant access. Bind the confirmation to this directory and
    # these two versions, without printing any local path, stat tuple or input pixels.
    identity = sha(json.dumps([name, parent, stamps]).encode())
    return "local_pair", [{"pair": identity}, {"pair": identity}], verify(), verify


def _selection(selected):
    kind, details, payloads, verify = _inputs(selected)
    plan = {
        **_SCOPE, "schema": 1, "engine": "/usr/bin/tesseract",
        "engine_sha256": _PINS["/usr/bin/tesseract"], "model": _DATA + "/eng.traineddata",
        "model_sha256": _PINS[_DATA + "/eng.traineddata"], "model_bytes": _SIZE, "max_payload_bytes": _CAP,
        "max_calls": 4, "temporary": True, "inputs": kind, "pgm_shape": [212, 100],
        "samples": [{"project": k, "pgm_sha256": sha(data), **detail}
                    for k, data, detail in zip(("A", "B"), payloads, details, strict=True)],
    }
    report = {"status": "preview" if sys.platform == "linux" else "unsupported", "ocr_executed": False,
              "plan": plan, "approval_sha256": sha(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode())}
    return report, payloads, verify


def preview(selected):
    return _selection(selected)[0]


def _system(path, size):
    _local_root(path.parent)
    stamp = local(path, size)
    require(stamp[2] == size and all(not p.lstat().st_mode & 0o022 for p in (path, *path.parents))
            and all(not os.access(p, os.W_OK) for p in (path, *path.parents) if p != Path("/")),
            "untrusted_system_asset")
    return stamp


def _private(path, mode):
    _local_root(path)
    s = path.lstat()
    require(s.st_uid == os.geteuid() and stat.S_IMODE(s.st_mode) == mode, "private_directory")
    return local(path)


@contextmanager
def _snapshot():
    """One publisher in a fresh directory. No adoption of persistent data or unknown references."""
    base = Path(os.environ.get("TMPDIR") or "/tmp")
    _local_root(base)
    for p in (base, *base.parents):
        s = p.lstat()
        require(s.st_uid in (0, os.geteuid()) and (not s.st_mode & 0o022 or s.st_mode & stat.S_ISVTX),
                "untrusted_temp_parent")
    model = _system(_MODEL, _SIZE)
    engine = _system(_ENGINE, _ENGINE_BYTES)
    read(_ENGINE, _ENGINE_BYTES, _PINS[str(_ENGINE)], engine)
    with tempfile.TemporaryDirectory(prefix="oc-lease-", dir=base) as tmp:
        root = Path(tmp)
        _private(root, 0o700)
        fs = os.statvfs(root)
        require(_SIZE <= _CAP and fs.f_bavail * fs.f_frsize >= _SIZE, "insufficient_space")
        digest = _PINS[str(_MODEL)]
        destination = root / digest
        destination.mkdir(mode=0o700)
        _private(destination, 0o700)
        parent = _private(root, 0o700)
        # A new language name prevents falling back to the normal system 'eng' model.
        alias = "oc_" + secrets.token_hex(12)
        path = destination / (alias + ".traineddata")
        directory = os.open(destination, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            require(os.path.samestat(destination.lstat(), os.fstat(directory)), "directory_changed")
            blob = read(_MODEL, _SIZE, digest, model)
            fd = os.open(".pending", os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600, dir_fd=directory)
            with os.fdopen(fd, "wb") as out:
                require(out.write(blob) == _SIZE)
                out.flush()
                os.fchmod(out.fileno(), 0o400)
                os.fsync(out.fileno())
            del blob
            pending = destination / ".pending"
            read(pending, _SIZE, digest, local(pending, _SIZE))
            os.link(".pending", path.name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
            os.unlink(".pending", dir_fd=directory)
            os.fchmod(directory, 0o500)
            os.fsync(directory)
            sealed = _private(destination, 0o500)
            stamp = local(path, _SIZE)

            def check():
                require(_private(root, 0o700) == parent and _private(destination, 0o500) == sealed)
                require(os.path.samestat(destination.lstat(), os.fstat(directory)))
                with os.scandir(directory) as files:
                    item = next(files, None)
                    require(item is not None and item.name == path.name and next(files, None) is None,
                            "unexpected_member")
                info = path.lstat()
                require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o400)
                read(path, _SIZE, digest, stamp)
                require(_system(_MODEL, _SIZE) == model and _system(_ENGINE, _ENGINE_BYTES) == engine)
                read(_ENGINE, _ENGINE_BYTES, _PINS[str(_ENGINE)], engine)

            check()
            yield path, check
            check()
        finally:
            try:
                os.fchmod(directory, 0o700)
            finally:
                os.close(directory)


@contextmanager
def _lease(path, check, grants, project):
    """The single coordinator owns the locks across each bounded native call."""
    import fcntl

    require(project in grants, "revoked")
    check()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as handle:
        fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        require(os.path.samestat(path.lstat(), os.fstat(handle.fileno())))
        check()
        yield
        check()


def _idle(path):
    import fcntl

    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


def _invoke(path, sample, stop, payload, *, missing=False):
    require(sha(payload) == sample["pgm_sha256"])
    args = ["stdin", "stdout", "--tessdata-dir", str(path.parent), "-l", path.stem + ("_absent" if missing else ""),
            "--oem", "1", "--psm", "7"]
    start = monotonic()
    result = _run("tesseract", args, payload, 128, stop)
    end = monotonic()
    require(not missing and re.fullmatch(rb"[A-Za-z0-9][A-Za-z0-9 -]{0,63}\n", result), "unexpected_ocr")
    entry = {"project": sample["project"], "output_sha256": sha(result), "elapsed_ms": round(1000 * (end - start), 3)}
    if "code" in sample:
        require(result == sample["code"].encode() + b"\n", "unexpected_ocr")
        entry["text"] = sample["code"]
    return entry, start, end


def run(selected, digest):
    plan, (left, right), verify = _selection(selected)
    require(plan["status"] == "preview" and plan["approval_sha256"] == digest, "approval_mismatch")
    a, b = plan["plan"]["samples"]
    start = monotonic()
    stop = start + 18
    verify()
    with _snapshot() as (path, check):
        # This extra negative control must not silently succeed using the default language.
        try:
            probe = _pgm("2048")
            _invoke(path, {"pgm_sha256": sha(probe)}, stop, probe, missing=True)
        except BlockedError as exc:
            if str(exc) != "tool_failed":
                raise
        else:
            raise BlockedError("missing_alias_accepted")
        check()
        grants = {"A", "B"}
        with _lease(path, check, grants, "B"):
            with _lease(path, check, grants, "A"), ThreadPoolExecutor(max_workers=2) as pool:
                fa = pool.submit(_invoke, path, a, stop, left)
                fb = pool.submit(_invoke, path, b, stop, right)
                first, t1, t2 = fa.result()
                second, u1, u2 = fb.result()
            grants.remove("A")
            try:
                with _lease(path, check, grants, "A"):
                    raise BlockedError("revocation_failed")
            except BlockedError as exc:
                if str(exc) != "revoked":
                    raise
            require(not _idle(path), "lost_lease")
        with _lease(path, check, grants, "B"):
            verify()
            retry, _, _ = _invoke(path, b, stop, right)
            require(second["output_sha256"] == retry["output_sha256"])
            grants.remove("B")
            require(not _idle(path), "lost_lease")
        check()
        require(not grants and _idle(path), "busy")
        allocated = path.stat().st_blocks * 512
    verify()
    require(monotonic() <= stop, "time_budget")
    return {**_SCOPE, "status": "verified", "approval_sha256": digest, "ocr_executed": True,
            "model_sha256": plan["plan"]["model_sha256"], "published_files": 1,
            "published_bytes": _SIZE, "allocated_payload_bytes": allocated,
            "missing_alias_failed": True, "revoked_a": True, "active_b_blocked_exclusive_lock": True,
            "overlap_ms": round(max(0, min(t2, u2) - max(t1, u1)) * 1000, 3),
            "elapsed_ms": round((monotonic() - start) * 1000, 3), "observations": [first, second, retry]}


def main(args):
    try:
        if args[:1] == ["--samples"] and len(args) in (2, 5):
            selected, rest = args[1], args[2:]
        else:
            require(len(args) in (6, 9) and args[:6:2] == ["--inputs", "--a-sha256", "--b-sha256"],
                    "invalid_arguments")
            selected, rest = tuple(args[1:6:2]), args[6:]
        if rest:
            require(rest[:2] == ["--approve-local-ocr", "--approval-sha256"], "invalid_arguments")
            result = run(selected, rest[2])
        elif sys.platform != "linux":
            result = {"status": "unsupported", "ocr_executed": False, **_SCOPE}
        else:
            result = preview(selected)
    except KeyboardInterrupt:
        print(json.dumps({"status": "cancelled", "ocr_executed": None, **_SCOPE}))
        return 130
    except (ValueError, OSError, subprocess.SubprocessError, RuntimeError):
        print(json.dumps({"status": "refused", "ocr_executed": None, **_SCOPE}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
