# Camera by model, and what it can show

## Protocol by model

| Protocol | Models | Video |
|---|---|---|
| `rtsps` (port 322) | X1C, X1, X1E, X2D, P2S, H2S, H2D, H2D_PRO, H2C, H3C | The printer's own H.264, passed through. |
| `tcp_tls` (port 6000) | A1, A1_MINI, A2L, P1P, P1S | A JPEG still every 2 to 3 s. |
| `none` | any model not listed, including an unrecognized one | No camera: `no_camera`. |

H2D_PRO, H2C, X2D, H3C and A2L are assigned by the slicer's model data and are not tested on hardware.

`no_camera` for a printer that should have one most likely means the server did not recognize the model
(inference). Check the model with `get_printer_info`.

## Frame rate

- H2D: about 20 fps when idle and 30 while printing. Neither is a fault. Compare against the measured input rate
  (`packets_per_s` in the stream's `stats`), never a fixed number.
- A1 and P1: about one still every 2 to 3 s, so a "frozen" picture for a couple of seconds is normal.

## H2D view (measured; other models differ)

- The frame is 1680x1080. The camera is at the front left, about 75 mm above the bed surface height at the top of
  travel.
- With the bed near the top (about Z 2): the far left corner is visible, the far right corner is partly visible and
  often behind the toolhead at home, the near right corner is partly visible, and the near left corner is below the
  frame. The front edge of the plate is never in view at useful print heights.
- The top of the toolhead, with its light bar, is cut off when the toolhead is near the front, and returns as it moves
  back. This is the camera's framing: no setting or client recovers it.
- The carriage hides the nozzle tip along the left side and near the front left.
- A parked bed (far from the nozzle) shifts the whole plate in the picture, so pixel positions from one bed height do
  not carry to another. During a print the bed moves one layer at a time, so the view changes very little.

## A1 view

- The camera looks across the printer from the side. The left of the picture is the front of the bed and the right is
  the back. Turn it before you tell the user where something is.
- The bed slides, so the plate moves across the picture: to the right as the bed goes back, to the left as it comes
  forward.
- A smudge on the front edge near the middle can be the printer's own. The A1 start code heats the nozzle there and
  lays a short purge line along that edge before each print.

## Limits on judging a picture

- About 3 to 4 camera pixels per mm of plate. Single extrusion lines (about 0.4 mm) are not resolved, so a smooth
  looking surface can still be over-extruded. Stripe spacing in the image is not the real line spacing.
- Surface roughness seen by the camera depends on lamp angle and position on the plate. Compare only places lit the
  same way.
- Glare can hide a surface completely.
- Absence in one frame is not proof of absence: the thing may be hidden by the toolhead or outside the view. Say what
  you could not see.
- For filament flow tiles use the `flow-tile-judge` skill; touch and a close photo beat this camera.
