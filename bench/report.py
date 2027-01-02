"""Tables and the pass line from a run.py OUT.jsonl.

Usage: report.py OUT.jsonl [--compare OLD.jsonl ...] [--json FILE]. Exit 1 when a part of the pass line is NOT MET.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

LOW, HIGH = 0.38, 0.78
TANGLE = (("under 2%", 0.0, 0.02), ("2 to 8%", 0.02, 0.08), ("over 8%", 0.08, 1.01))
PLACES = (("left", 0, 0.0, 1 / 3), ("middle across", 0, 1 / 3, 2 / 3), ("right", 0, 2 / 3, 1.01),
          ("upper", 1, 0.0, 1 / 3), ("middle down", 1, 1 / 3, 2 / 3), ("lower", 1, 2 / 3, 1.01))
FIELDS = ("printer_model", "filament", "plate", "chamber_light")
COMPARE_MAX = 15


def load(paths: list[Path]) -> list[dict]:
    """Each id's last line: a later run replaces an earlier line for the same photo."""
    last: dict[str, dict] = {}
    for path in paths:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                last[row["id"]] = row
    return list(last.values())


def rate(rows: list[dict], truth: str, t: float) -> tuple[int, int]:
    scores = [r["score"] for r in rows if r["truth"] == truth]
    return sum(s >= t for s in scores), len(scores)


def fmt(n: int, m: int) -> str:
    return f"{n} of {m} ({100 * n / m if m else 0:.1f}%)"


def both(part: list[dict]) -> str:
    return ", ".join(f"at {t:.2f} catch {fmt(*rate(part, 'failure', t))}, false {fmt(*rate(part, 'good', t))}"
                     for t in (LOW, HIGH))


def changed_sides(rows: list[dict], old: list[dict]) -> list[tuple[str, float, float]]:
    """SKZ failures on the other side of 0.38 from the first bench (whose score is the sum of its confidences)."""
    before = {r["id"]: sum(box[0] for box in r["det"]) for r in old if r["set"] == "skz"}
    return [(r["id"], before[r["id"].removeprefix("skz/")], r["score"]) for r in rows
            if r["set"] == "skz" and r["truth"] == "failure" and "score" in r
            and r["id"].removeprefix("skz/") in before
            and (before[r["id"].removeprefix("skz/")] >= LOW) != (r["score"] >= LOW)]


def render(rows: list[dict], changed) -> list[str]:
    ok = [r for r in rows if "error" not in r]
    skz = [r for r in ok if r["set"] == "skz"]
    fails = [r for r in skz if r["truth"] == "failure"]
    all_tag = f"skz, {len({r['print_id'] for r in skz})} prints, one lab camera"
    fail_tag = f"skz failures, {len({r['print_id'] for r in fails})} prints, one lab camera"
    out = [f"lines {len(rows)}, errors {len(rows) - len(ok)}"]
    for name in ("skz", "javiai", "own"):
        group = [r for r in ok if r["set"] == name]
        if not group:
            continue
        tag = all_tag if name == "skz" else name
        out.append(f"{tag}: {both(group)}")
        band = ((truth, *(rate(group, truth, t) for t in (LOW, HIGH))) for truth in ("failure", "good"))
        out.append(f"{tag}, score from {LOW:.2f} to under {HIGH:.2f}: "
                   + ", ".join(f"{truth} {fmt(low[0] - high[0], low[1])}" for truth, low, high in band))
        for truth in ("failure", "good", "other"):
            scores = [r["score"] for r in group if r["truth"] == truth]
            if scores:
                out.append(f"{tag} median score of {truth}: {statistics.median(scores):.3f} of {len(scores)}")
        for field in (FIELDS if name == "own" else ()):
            for value in sorted({str(r["own"][field]) for r in group}):
                out.append(f"own {field} {value}: {both([r for r in group if str(r['own'][field]) == value])}")
    for name, lo, hi in TANGLE:
        part = [r for r in fails if lo <= r["tangle"] < hi]
        out.append(f"{fail_tag}, failures with tangle {name}: catch at 0.38 {fmt(*rate(part, 'failure', LOW))}")
    placed = [r for r in fails if r.get("place")]
    for name, axis, lo, hi in PLACES:
        part = [r for r in placed if lo <= r["place"][axis] < hi]
        out.append(f"{fail_tag}, tangle in the {name} third of the picture: catch at 0.38 "
                   f"{fmt(*rate(part, 'failure', LOW))}")
    if len(placed) < len(fails):
        out.append(f"{fail_tag}, left out of the thirds, no place in the run file: {len(fails) - len(placed)}")
    goods = [r for r in skz if r["truth"] == "good"]
    good_tag = f"skz good photos, {len({r['print_id'] for r in goods})} prints, one lab camera"
    for tag, part, word in ((fail_tag, fails, "caught"), (good_tag, goods, "falsely called")):
        by_print: dict[str, list[float]] = defaultdict(list)
        for r in part:
            by_print[r["print_id"]].append(r["score"])
        for t in (LOW, HIGH):
            n = sum(any(s >= t for s in scores) for scores in by_print.values())
            out.append(f"{tag}, prints {word} in at least one photo at {t:.2f}: {fmt(n, len(by_print))}")
    for name in ("skz", "javiai", "own"):
        for truth in ("failure", "good"):
            part = [r for r in ok if r["set"] == name and r["truth"] == truth and "views" in r]
            if part:
                full = [r["score"] >= LOW for r in part]
                alone = [max(r["views"]) >= LOW for r in part]
                either = [f or a for f, a in zip(full, alone)]
                cells = ", ".join(f"{k} {fmt(sum(v), len(v))}" for k, v in
                                  (("full frame", full), ("views alone", alone), ("either", either)))
                out.append(f"{name} {truth} at 0.38, {'catch' if truth == 'failure' else 'false'}: {cells}")
    if changed is not None:
        out.append(f"compare: {len(changed)} SKZ failures changed side at 0.38")
        out += [f"  {rid}: first bench {old:.3f}, now {new:.3f}" for rid, old, new in changed]
    return out


def checks(rows: list[dict], changed=None) -> list[tuple[str, bool]]:
    ok = [r for r in rows if "error" not in r]
    errors = len(rows) - len(ok)
    skz = [r for r in ok if r["set"] == "skz"]
    n, m = rate(skz, "failure", LOW)
    fn, fm = rate(skz, "good", LOW)
    jn, jm = rate([r for r in ok if r["set"] == "javiai"], "failure", LOW)
    out = [
        (f"SKZ catch at 0.38: {fmt(n, m)}, need 55% or more of at least 300 failures", n * 100 >= 55 * m and m >= 300),
        (f"SKZ false at 0.38: {fmt(fn, fm)}, need at most 2 of at least 270 good", fn <= 2 and fm >= 270),
        (f"Javiai catch at 0.38: {fmt(jn, jm)}, need 51% or more of at least 45 failures",
         jn * 100 >= 51 * jm and jm >= 45),
        (f"no errors: {errors} error line(s)", errors == 0),
    ]
    if changed is not None:
        out.append((f"compare: {len(changed)} SKZ failures changed side, need {COMPARE_MAX} or fewer",
                    len(changed) <= COMPARE_MAX))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Tables and the pass line from a bench run.")
    ap.add_argument("out", type=Path)
    ap.add_argument("--compare", type=Path, nargs="+", help="the first bench's obico.*.jsonl files")
    ap.add_argument("--json", type=Path, help="also write the lines and the checks here")
    args = ap.parse_args(argv)
    rows = load([args.out])
    changed = changed_sides(rows, load(args.compare)) if args.compare else None
    passed = checks(rows, changed)
    lines = render(rows, changed) + [""] + [f"{text}: {'met' if met else 'NOT MET'}" for text, met in passed]
    print("\n".join(lines))
    if args.json:
        doc = {"lines": lines, "checks": [{"text": text, "met": met} for text, met in passed]}
        args.json.write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")
    return 0 if all(met for _, met in passed) else 1


if __name__ == "__main__":
    sys.exit(main())
