# Credits

## text-to-cad

The plugin's 3D design skill was inspired by text-to-cad,
https://github.com/earthtojake/text-to-cad, MIT License, copyright 2026
Thompson Labs Inc. No code or text of it is copied. These seven ideas were
taken from it, in our own words:

1. Start from the task. A table sends each kind of ask to one first step.
2. A number comes from the geometry, never from a picture. Pictures judge shape and placement only.
3. Check each change the way that change can be checked. A check that could not run proved nothing.
4. Trust a check only after it failed once on a planted fault.
5. Ask "can it be made" only when a process is named. Here the process is always FDM printing, so the check always runs.
6. Never invent slicer presets. Use the user's own saved project.
7. The hand-off says what was made, what was checked, what no check covered and every assumption.

What this project does differently: OpenSCAD model files run by PythonSCAD,
no server or viewer of its own for design, no usage stats, and a print goes
through this server only after the user says yes.

## PythonSCAD

PythonSCAD, https://github.com/pythonscad/pythonscad, GPL. It is the design
engine. This repo does not ship it. The user's machine builds it from source.

## Libraries

The libraries this server uses are listed in the Dependencies section of
[README.md](README.md#dependencies).
