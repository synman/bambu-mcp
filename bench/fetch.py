"""Fetch the bench sets (SKZ, Javiai) and a detector model into a folder outside the repo.

Usage: fetch.py DIR [--set skz|javiai] [--model URL --model-sha256 HEX]
A file lands whole or not at all; files already there are skipped. Exit 1 when a listing or a file failed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException
from pathlib import Path

log = logging.getLogger("bambu_mcp." + __name__)
HUB = "https://huggingface.co"
SKZ = "DasKunststoffZentrumSKZ/Errors_Additive_Manufacturing_Plattform_Cam"
SKZ_REV = "ca192db90b68cd5df4f8a0adcd7dbb9c1b8699fa"
SKZ_PREFIXES = ("images/test/", "images/val/", "labels/test/", "labels/val/")
JAVIAI = "Javiai/failures-3D-print"
REPO_ROOT = Path(__file__).resolve().parents[1]
TRIES = 4


def _read(url: str, wait: float) -> tuple[bytes | None, str]:
    """Read url, trying TRIES times with a longer wait each time. Returns (bytes, "") or (None, last error name)."""
    error = ""
    for attempt in range(TRIES):
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                return resp.read(), ""
        except (OSError, HTTPException) as exc:  # an HTTP error is OSError, a cut-off body HTTPException
            error = type(exc).__name__
            log.warning("fetch: try %d failed: %s", attempt + 1, error)
            if attempt + 1 < TRIES:
                time.sleep(wait * (attempt + 1))
    return None, error


def _listing(url: str, name: str, wait: float, problems: list[str]) -> dict | None:
    data, error = _read(url, wait)
    if data is None:
        problems.append(f"FAILED {name}: no answer after {TRIES} tries ({error})")
        return None
    try:
        return json.loads(data)
    except ValueError:
        problems.append(f"FAILED {name}: the answer is not JSON")
        return None


def _download(url: str, dest: Path, root: Path, wait: float, sha256: str | None = None) -> str | None:
    """Fetch url into dest. Returns the failure text, or None when the file is there."""
    if not dest.resolve().is_relative_to(root.resolve()) or dest.resolve() == root.resolve():
        return "the path leaves the folder"
    if dest.exists():
        return None
    data, error = _read(url, wait)
    if data is None:
        return f"no answer after {TRIES} tries ({error})"
    if sha256 and hashlib.sha256(data).hexdigest() != sha256:
        return "the checksum does not match"
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    try:
        part.write_bytes(data)
        os.replace(part, dest)
    except OSError as exc:  # a full disk: name the file and leave no part behind
        part.unlink(missing_ok=True)
        return f"the write failed ({type(exc).__name__})"
    return None


def fetch(out: Path, sets: list[str], model: str | None, model_sha: str | None,
          base: str = HUB, wait: float = 5.0) -> int:
    out.mkdir(parents=True, exist_ok=True)
    jobs: list[tuple[str, str, Path, str | None]] = []  # name, url, dest, sha256
    problems: list[str] = []
    q = urllib.parse.quote
    if "skz" in sets:
        meta = _listing(f"{base}/api/datasets/{SKZ}/revision/{SKZ_REV}", "skz listing", wait, problems) or {}
        for s in meta.get("siblings", []):
            name = s.get("rfilename", "")
            if name.startswith(SKZ_PREFIXES):
                jobs.append((name, f"{base}/datasets/{SKZ}/resolve/{SKZ_REV}/{q(name)}", out / name, None))
    if "javiai" in sets:
        meta = _listing(f"{base}/api/datasets/{JAVIAI}", "javiai listing", wait, problems)
        files = [s.get("rfilename", "") for s in (meta or {}).get("siblings", [])]
        parquet = [f for f in files if f.endswith(".parquet")]
        if meta is not None and len(parquet) != 1:
            problems.append(f"FAILED javiai: expected one parquet file, found {len(parquet)}")
        elif meta is not None:
            rev, name = meta.get("sha", "main"), parquet[0]
            (out / "javiai").mkdir(parents=True, exist_ok=True)
            (out / "javiai" / "REVISION").write_text(rev + "\n", encoding="utf-8")
            url = f"{base}/datasets/{JAVIAI}/resolve/{rev}/{q(name)}"
            jobs.append((f"javiai/{name}", url, out / "javiai" / name, None))
    if model:
        name = Path(urllib.parse.urlsplit(model).path).name or "model.bin"
        jobs.append((f"model/{name}", model, out / "model" / name, model_sha))
    with ThreadPoolExecutor(8) as pool:
        results = pool.map(lambda job: (job[0], _download(job[1], job[2], out, wait, job[3])), jobs)
        problems += [f"FAILED {name}: {reason}" for name, reason in results if reason]
    for line in problems:
        print(line, file=sys.stderr)
    print(f"{len(jobs)} files wanted, {len(problems)} failed")
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Fetch the bench sets and a detector model.")
    ap.add_argument("dir", type=Path)
    ap.add_argument("--set", dest="sets", action="append", choices=("skz", "javiai"), help="default both")
    ap.add_argument("--model", help="address of the detector model file")
    ap.add_argument("--model-sha256", help="its sha256; a file that does not match is not kept")
    args = ap.parse_args(argv)
    sha = (args.model_sha256 or "").lower() or None
    if bool(args.model) != bool(sha):
        ap.error("--model and --model-sha256 come together")
    if sha and not re.fullmatch(r"[0-9a-f]{64}", sha):
        ap.error("--model-sha256 must be 64 hex characters")
    out = args.dir.resolve()
    if out.is_relative_to(REPO_ROOT):
        ap.error("DIR is inside the repo; choose a folder outside it")
    return fetch(out, args.sets or ["skz", "javiai"], args.model, sha)


if __name__ == "__main__":
    sys.exit(main())
