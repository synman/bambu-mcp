# Bench: how often the detector catches a failed print, and cries wolf

Anyone can repeat the measurement. It runs the code the server runs, `camera.detector.detect` and the sum in
`camera.failure_view.marked`, behind a picture route of its own that hands each picture out once, as the server's
does. It measures single photos, not the trend over a print, and it has no photo of our own printers failing.

## Sources and licences

- SKZ (`DasKunststoffZentrumSKZ/Errors_Additive_Manufacturing_Plattform_Cam`, pinned revision): licence `cc`,
  as its dataset page states it.
- Javiai (`Javiai/failures-3D-print`): no licence stated on its page.

No photo is in this repo. `fetch.py` writes them to a folder outside it.

## Needs

- The bambu-mcp virtualenv (Pillow, numpy), and `pyarrow` only to read the Javiai parquet file.
- `BAMBU_MCP_DETECTOR_URL` set to the detector, and optionally `BAMBU_MCP_DETECTOR_TOKEN_FILE`.
- Our own frames, if any: a folder with an `own.csv` of your pictures (`--own`).

## Commands

    python3 bench/fetch.py DIR                                   # SKZ and Javiai
    python3 bench/fetch.py DIR --model URL --model-sha256 HEX    # the detector model, checked by sha256
    python3 bench/run.py DIR OUT.jsonl [--own FOLDER] [--views] [--limit N] [--port P] [--host NAME]
    python3 bench/report.py OUT.jsonl [--compare OLD.jsonl ...] [--json FILE]
    python3 run_tests.py test_bench.py                           # no network, no real detector

`run.py` binds the picture route on 127.0.0.1 for a loopback `--host`, and on all addresses otherwise. A run
started again counts each photo once, by its last line; a photo whose last line is an error is run again.
`report.py` exits 1 when a part of the pass line is NOT MET.

## Pass line

`report.py` prints these parts, each met or NOT MET, and exits 1 when one is not met:

- SKZ catch at 0.38: need 55% or more of at least 300 failures
- SKZ false at 0.38: need at most 2 of at least 270 good
- Javiai catch at 0.38: need 51% or more of at least 45 failures
- no errors in the run
- compare, with `--compare`: need 15 or fewer SKZ failures that changed side at 0.38

## Result

Run on 2027-01-02 against the detector image `ghcr.io/thespaghettidetective/obico-ml-api-cpu`, tag
`2026.12.28-g49d1f0d6`: 830 photos, no errors. Every part of the pass line is met.

| Photos | At 0.38 | At 0.78 |
|---|---|---|
| SKZ failures caught | 177 of 308 (57.5%) | 120 of 308 (39.0%) |
| SKZ good photos called failing | 1 of 280 (0.4%) | 1 of 280 (0.4%) |
| Javiai failures caught | 26 of 48 (54.2%) | 21 of 48 (43.8%) |
| Javiai good photos called failing | 0 of 18 | 0 of 18 |
| Good photos of our own two printers called failing | 0 of 120 | 0 of 120 |
| SKZ failed prints caught in at least one photo | 35 of 41 (85.4%) | 30 of 41 (73.2%) |
| SKZ prints with good photos, called failing in at least one of them | 1 of 48 (2.1%) | 1 of 48 (2.1%) |

- The size of the tangle decides. At 0.38 it caught 67 of 181 failures (37.0%) where the tangle covers under 2% of
  the picture, 93 of 107 (86.9%) at 2 to 8%, and 17 of 20 (85.0%) over 8%.
- It catches over all of the picture where there were tangles to catch. By the middle of the biggest tangle: 57 of 93
  (61.3%) in the lower third, 120 of 215 (55.8%) in the middle third, 53 of 82 (64.6%) in the left third. No SKZ failure
  sits in the upper or the right third, so those two are not measured.
- Crops of the picture add catches and false calls. With the crops beside the full picture, SKZ goes to 213 of 308
  (69.2%) caught and 4 of 280 (1.4%) false. The server judges the full picture only.
- Against an earlier run of the same detector, 7 SKZ failures changed side at 0.38.
- Between the two limits, where the server also weighs the print's own average, sit 57 of 308 SKZ failures (18.5%)
  and 5 of 48 Javiai failures (10.4%), and no good photo.
- It says nothing about our own printers failing: no such photo was in the run.
- No photo is labelled as showing tree supports, which can look like a tangle. A false call on them is not measured.
