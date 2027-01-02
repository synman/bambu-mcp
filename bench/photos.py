"""The bench photos as one stream: SKZ and Javiai from a fetch folder, and a folder of our own frames.

photos(DIR, own) yields each photo once: its truth (failure, good or other), the share of the picture its biggest
labelled tangle covers and where that tangle's middle is (or None), and its bytes as they are in the file. Imports
nothing from the repo.
"""
from __future__ import annotations

import csv
import itertools
import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

log = logging.getLogger("bambu_mcp." + __name__)
MOMENT_S = 60
DROPPED_NOTES = ("drawn", "light test")
IMAGES = (".png", ".jpg", ".jpeg")
TRUTHS = ("failure", "good", "other")
OWN_META = ("printer_model", "filament", "plate", "chamber_light")


class PhotoError(RuntimeError):
    """A set the bench cannot score as it is. Its text is the plain message the run prints."""


@dataclass(frozen=True)
class Photo:
    id: str
    set: str
    print_id: str
    truth: str
    tangle: float | None
    load: Callable[[], bytes]
    own: dict | None = None  # our frames only: OWN_META
    place: tuple[float, float] | None = None  # the middle of the biggest tangle: share from the left, from the top


def _skz(root: Path) -> Iterator[Photo]:
    for split in ("test", "val"):
        for img in sorted(p for p in (root / "images" / split).glob("*") if p.suffix.lower() in IMAGES):
            text = (root / "labels" / split / (img.stem + ".txt")).read_text()
            rows = [[float(v) for v in line.split()] for line in text.splitlines() if line.strip()]  # class x y w h
            kinds = {int(r[0]) for r in rows}
            big = max((r for r in rows if int(r[0]) == 3), key=lambda r: r[3] * r[4], default=None)
            truth = "failure" if 3 in kinds else "other" if kinds - {0, 1, 2} else "good"
            yield Photo(f"skz/{img.stem}", "skz", img.stem.split("__")[0], truth, big and big[3] * big[4],
                        img.read_bytes, place=big and (big[1], big[2]))


def _javiai(root: Path) -> Iterator[Photo]:
    files = sorted((root / "javiai").rglob("*.parquet"))
    if not files:
        return
    try:
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise PhotoError("pyarrow is missing: install it to read the Javiai parquet file") from exc
    index = 0  # the id is the row number over the files in order, counted from 0
    for path in files:
        for row in pq.read_table(path).to_pylist():
            cats = set(row["objects"]["categories"])
            truth = "failure" if 3 in cats else "other" if 0 in cats else "good"
            data = row["image"]["bytes"]
            yield Photo(f"javiai/{index}", "javiai", str(row["image_id"]), truth, None, lambda data=data: data)
            index += 1


def _own(folder: Path) -> Iterator[Photo]:
    with (folder / "own.csv").open(newline="", encoding="utf-8") as fh:
        rows = [(r, datetime.fromisoformat(r["taken_at"].strip())) for r in csv.DictReader(fh)
                if r["note"].strip() not in DROPPED_NOTES]
    # A moment is one printer's frames within MOMENT_S of its first counted frame; in time order, the first counts.
    counted: set[int] = set()
    anchors: dict[str, datetime] = {}
    for idx in sorted(range(len(rows)), key=lambda i: (rows[i][0]["printer_model"], rows[i][1])):
        row, taken = rows[idx]
        anchor = anchors.get(row["printer_model"])
        if anchor is None or (taken - anchor).total_seconds() > MOMENT_S:
            anchors[row["printer_model"]] = taken
            counted.add(idx)
    if len(counted) < len(rows):
        log.warning("own frames: %d left out as the same moment as an earlier frame", len(rows) - len(counted))
    root, seen, listed_twice = folder.resolve(), set(), 0
    for idx in sorted(counted):  # file order
        row = rows[idx][0]
        rel, truth = row["file"].strip(), row["truth"].strip()
        if truth not in TRUTHS:
            raise PhotoError(f"own.csv: unknown truth {truth!r} for {rel}")
        if not (folder / rel).resolve().is_relative_to(root):
            raise PhotoError(f"own.csv: {rel} leaves the own folder")
        if rel in seen:
            listed_twice += 1
            continue
        seen.add(rel)
        meta = {k: row[k].strip() for k in OWN_META}
        yield Photo(f"own/{rel}", "own", f"{meta['printer_model']}/{meta['plate']}", truth, None,
                    (folder / rel).read_bytes, meta)
    if listed_twice:
        log.warning("own frames: %d listed twice in own.csv, the later lines left out", listed_twice)


def photos(root: Path, own: Path | None = None) -> Iterator[Photo]:
    """Every photo once. Two SKZ or Javiai photos with one id stop the run; our own duplicates are left out."""
    seen: set[str] = set()
    for photo in itertools.chain(_skz(root), _javiai(root), _own(own) if own else ()):
        if photo.id in seen:
            raise PhotoError(f"two photos share the id {photo.id}: the set cannot be scored as it is")
        seen.add(photo.id)
        yield photo
