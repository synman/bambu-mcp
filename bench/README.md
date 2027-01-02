# Bench: how often the detector catches a failed print, and cries wolf

Anyone can repeat the measurement. It runs the code the server runs: `camera.detector.detect`, the one-use
picture route, and the sum in `camera.failure_view.marked`. It measures single photos, not the trend over a print,
and it has no photo of our own printers failing.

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

| Result |
|---|
| not run yet |
