# Fans by model

Source: Bambu Lab's published fan overview. The server reports every fan field for every model, so
0 percent can simply mean the fan is not there.

| Fan | Field | Models |
|---|---|---|
| Hotend (heatbreak) | `heatbreak_pct` | all |
| Part cooling | `part_cooling_pct` | all |
| Auxiliary part cooling | `aux_pct` | H2, P1P, P1S, P2S, X1 series |
| Chamber regulator / exhaust | `exhaust_pct` | H2, X1 series, P1S, P2S |
| Chamber heat circulation | `circulation_pct` | H2 only |
| Toolhead enhanced cooling (add-on) | `enhanced_cooling_pct` | H2 with the module fitted |

- A1 and A1 mini: part and hotend fans only.
- A P1P with the enclosure kit still reports itself as a P1P.

## Serial prefix to model

The server infers the model from the first three characters of the serial number.

| Prefix | Model | Prefix | Model |
|---|---|---|---|
| 00M | X1C | 093 | H2S |
| 00W | X1 | 094 | H2D |
| 03W | X1E | 239 | H2D_PRO |
| 01S | P1P | 31B | H2C |
| 01P | P1S | 20P | X2D |
| 030 | A1_MINI | 32X | H3C |
| 039 | A1 | 26A | A2L |
| 22E | P2S | other | UNKNOWN |
