# How the two numbers are built

## anomaly_score

Weighted sum, each signal scaled to 0-1, weights renormalised to sum to 1, capped at 1.

| Signal | Base weight | Scaled as |
|---|---|---|
| diff | 0.35 | mean absolute pixel difference / 255 |
| strand | 0.25 | line response / strand cap |
| local_var | 0.20 | (mean 8x8 standard deviation - 20) / 40, at least 0 |
| edge | 0.12 | edge density / 0.3 |
| hot_pct | 0.08 | share of bright pixels |

An H2 series camera has its own ranges, because its frame, lamp glare and moving gantry read high on a good
print. Each signal is (value - start) / (full - start), held to 0-1. The strand cap below is not used there.

| H2 signal | Start | Full | Highest seen on a good print |
|---|---|---|---|
| diff | 0.26 | 0.60 | 0.256 |
| strand | 0.18 | 0.30 | 0.197 |
| local_var | 18 | 38 | 18.0 |
| edge | 0.055 | 0.115 | 0.055 |
| hot_pct | 0.47 | 1.0 | 0.467 |

Measured on one H2D and one print, layer 1. Those frames score 0.04 or less, or 0.05 for TPU. With 40 loops of strand drawn
over such frames, about half warn when the loops are the part's green and all warn when they are white. No real
failure has been scored yet.
Other series count from zero, as in the first table. With no reference frame the diff term is 0 and its weight is not handed on.
TPU raises any score to at least 0.05.

| Nozzle (mm) | Strand cap |
|---|---|
| up to 0.2 | 0.30 |
| up to 0.4 | 0.50 |
| up to 0.6 | 0.65 |
| larger | 0.80 |

Cap is x1.15 on H2 and X1 series and x0.85 on A1. A larger cap means a lower strand term.

Weight changes before renormalising:

| Condition | Change |
|---|---|
| filament luminance under 64 | hot x0.25 |
| luminance 64-127 | hot x0.65 |
| luminance 128-191 | hot x1.0 |
| luminance 192 and up | hot x1.5 |
| H2, X1, P1, P2 with door and lid closed | hot x1.10 |
| A1 series | hot x0.20 |
| P1 without a chamber sensor | hot x0.90 |
| chamber light on | hot x1.15 |
| door or lid open | hot x0.75 |
| progress under 5% | diff x0.5 |
| speed SPORT | diff x0.92 |
| speed LUDICROUS | diff x0.82 |
| stage 1, 4, 7, 13, 14, 19, 22, 24, 36 | diff dropped |
| stage 17 | hot x0.75 |

The stage rows matter only to `analyze_active_job`; the monitor does not analyse those stages at all.

## success_probability = 1 - failure probability

Failure = base x printer x remaining hazard x camera ratio x environment x humidity x stability x
settings, capped at 1.

### Material base rate and humidity tier

| Material | Enclosed | Open | Humidity tier | Hazard curve |
|---|---|---|---|---|
| PLA | 0.02 | 0.05 | 1 | front |
| PLA+ | 0.02 | 0.05 | 1 | front |
| PETG | 0.05 | 0.08 | 2 | front |
| PETG-HF | 0.05 | 0.08 | 2 | front |
| ABS | 0.10 | 0.35 | 3 | front |
| ASA | 0.10 | 0.30 | 3 | front |
| HIPS | 0.08 | 0.20 | 2 | front |
| TPU | 0.15 | 0.20 | 1 | distributed |
| TPE | 0.18 | 0.22 | 1 | distributed |
| TPU95A | 0.15 | 0.20 | 1 | distributed |
| PA | 0.15 | 0.38 | 4 | mixed |
| PA12 | 0.15 | 0.38 | 4 | mixed |
| PAHT | 0.18 | 0.40 | 4 | mixed |
| PC | 0.20 | 0.50 | 3 | front |
| PC+ABS | 0.15 | 0.40 | 3 | front |
| PVA | 0.15 | 0.20 | 4 | distributed |
| PLA-CF | 0.03 | 0.07 | 1 | front |
| PETG-CF | 0.05 | 0.10 | 2 | front |
| ABS-GF | 0.10 | 0.35 | 3 | front |
| PA-CF | 0.12 | 0.35 | 3 | mixed |
| PA6-CF | 0.12 | 0.35 | 3 | mixed |
| anything else | 0.08 | 0.15 | 2 | front |

The type is matched by longest prefix, so PCTG is scored as PC and PA6-GF as PA. No active spool means
"anything else". Enclosed = printer has a chamber sensor and door and lid are closed. With a sensor and
door or lid open, the base is halfway between the two columns. Without a sensor, the open column.

### Printer and progress

| Series | Multiplier |
|---|---|
| H2 | 0.85 |
| X1 | 0.90 |
| P1, P2, others | 1.00 |
| A1 | 1.20 |

Distributed-curve materials get a further x0.75 on H2 or with a TPU high-flow nozzle.

| Progress | Hazard left (front) |
|---|---|
| 0% | 1.00 |
| 15% | 0.40 |
| 50% | 0.15 |
| 85% and later | 0.05 |

Linear between rows. Distributed: 1 - progress. Mixed: 0.6 front + 0.4 distributed. Layer number is not
used, only progress percent.

### Camera ratio

| Score | Ratio |
|---|---|
| below warning | score / warning, at least 0.30 |
| warning to critical | 1.5 rising to 3.0 |
| critical and above | 3.0 rising to at most 8.0 |

### Environment

| Condition | Multiplier |
|---|---|
| enclosed | 0.90 |
| door or lid open | 1.20 |
| nozzle within 3 C of target | 0.90 |
| nozzle more than 10 C off | 1.30 |
| bed more than 5 C off | 1.15 |
| bed more than 10 C off | 1.30 |
| ABS, ASA, PA, PC family with chamber under 30 C | 1.20 |
| PLA family with chamber over 50 C | 1.15 |

No chamber penalty above 30 C is not "warm enough for ABS": 40 C or more is the usual working figure,
50-55 C better (engineering estimates). The H2D slicer profile targets 65 C for ABS.

### Humidity (AMS humidity index: 1 wet, 5 dry, 0 unknown)

| Tier | 0 | 1 | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|---|
| 0 | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 |
| 1 | 1.00 | 1.30 | 1.15 | 1.05 | 1.00 | 0.92 |
| 2 | 1.00 | 1.60 | 1.35 | 1.15 | 1.00 | 0.88 |
| 3 | 1.00 | 2.00 | 1.65 | 1.30 | 1.05 | 0.85 |
| 4 | 1.00 | 2.80 | 2.20 | 1.60 | 1.15 | 0.80 |

The external spool has no humidity reading (index 0).

### Stability

| Stable verdict | Multiplier |
|---|---|
| none yet (fewer than 3 samples, or `analyze_active_job`) | 1.00 |
| clean | 0.65 |
| warning, score in the lower half of the band | 0.85 |
| warning, score in the upper half | 1.05 |
| critical | 1.00 |

### Slicer settings that reach the model

| Setting | Multiplier |
|---|---|
| no brim | 1.10 + 0.05 x humidity tier |
| mouse ear brim | 0.92 |
| raft (replaces the brim rows) | 0.72 |
| normal supports | 1.05 |
| tree supports | 1.12 |
| infill under 10% | 1.15 |
| infill 10% to under 20% | 1.05 |
| infill 40% or more | 0.95 |
| first layer 0.25 mm or thicker | 0.92 |
| 1 wall loop | 1.15 |
| 2 wall loops | 1.05 |

With no settings loaded, none of these apply. Speed level affects only the diff weight above; it is not a
probability factor.

## Worked values (failure probability, H2 enclosed, no temps, settings or humidity)

| Material | Progress | Score | Stable | Failure |
|---|---|---|---|---|
| PLA | 50% | 1.0 | critical | 0.0184 |
| PLA | 90% | 1.0 | critical | 0.0061 |
| ABS | 2% | 1.0 | critical | 0.563 |
| ABS | 90% | 1.0 | critical | 0.0306 |

Even a frame scored 1.0 reads 98% success on PLA half way through.

## decision_confidence

| Term | Weight | Counts in full when |
|---|---|---|
| samples in window | 0.30 | 5 samples (scaled below) |
| camera available | 0.25 | not stage gated |
| print settings | 0.15 | loaded (half otherwise) |
| humidity | 0.10 | index 1-5 (0.7 of it otherwise) |
| progress | 0.10 | 5% or more (scaled below) |
| filament type | 0.10 | known (half otherwise) |

## factor_contributions

`material`, `platform`, `progress`, `anomaly`, `thermal`, `humidity`, `stability`, `settings`, each 0-1 for
a radar chart. They are not shares of the result and do not add up. `progress` is the hazard left, so it
is high early.
