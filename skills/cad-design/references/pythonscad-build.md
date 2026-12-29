# Build PythonSCAD with exact STEP on macOS

Exact STEP writes real curved faces. Released PythonSCAD (up to 1.2.2) and OpenSCAD cannot. You build the engine on
your own Mac. The plugin ships this recipe, not a program.

## What you get, and what you do not

- A headless `PythonSCAD` command line program. Exact STEP only with `--enable=occt`.
- **Not portable:** it links libraries in `/opt/homebrew`, so build on each machine.
- **Experimental:** merged 2026-12-18 ([PR 1214](https://github.com/pythonscad/pythonscad/pull/1214)). No 3MF, no PNG.

## Needs

| Need | Tested with |
|---|---|
| macOS on Apple Silicon | 26.7.1, arm64 |
| Command Line Tools (`xcode-select --install`) and [Homebrew](https://brew.sh) | clang 21.0.0, Homebrew 7.0.22 |
| About 500 MB of disk for source and build | 424 MB used |

The Homebrew step was never replayed on a fresh Mac. Steps 2 to 4 were replayed in an empty folder on 2026-12-27.

## Run the script

Run `scripts/install_pythonscad.sh` of this skill with `bash`, by the full path `SKILL.md` gives under "What you
need". A plugin path variable is not filled in inside this file, so do not copy one from here.

| Flag | Effect |
|---|---|
| `--dir DIR` | Source and build go in `DIR`. Default `$HOME/.bambu-mcp/pythonscad` |
| `--force` | Rebuild over a finished build. Removes `DIR/build` only |
| `--skip-brew` | Skip `brew install`, for a Mac that has the packages |
| `--help` | Print usage and exit |

It refuses anything but Apple Silicon with Homebrew, never asks for a password and never edits a shell profile. It
ends with three `STEP export:` lines and `ready`.

## The same steps by hand

1. Packages, from any folder:

```bash
export HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_INSTALL_UPGRADE=1 HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK=1
brew install bison boost cairo cgal cmake double-conversion eigen flex fontconfig freetype \
  gettext glew glib gmp harfbuzz hidapi libffi libxml2 libzip mpfr nettle ninja \
  opencascade opencsg pkgconf python@3.12 ragel
```

2. Source at the tested commit, in an empty folder:

```bash
git init -q pythonscad-src && cd pythonscad-src
git remote add origin https://github.com/pythonscad/pythonscad.git
git fetch -q --depth 1 origin 30634633395d8ef97c6da05820cd037a8de50472
git checkout -q FETCH_HEAD
git submodule update -q --init --recursive --depth 1
```

3. Configure and build, inside `pythonscad-src`:

```bash
cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_PREFIX_PATH=/opt/homebrew \
  -DOPENSCAD_VERSION=2026.12.27 -DENABLE_OCCT=ON -DHEADLESS=ON -DNULLGL=ON \
  -DENABLE_TESTS=OFF -DEXPERIMENTAL=ON -DENABLE_PYTHON=ON -DPYTHON_VERSION=3.12 \
  -DPython3_EXECUTABLE=/opt/homebrew/opt/python@3.12/bin/python3.12 \
  -DENABLE_CDR=OFF -DUSE_MIMALLOC=OFF -DENABLE_GAMEPAD=OFF -DUSE_CCACHE=OFF
cmake --build build -j8
```

`-DENABLE_OCCT=ON` adds exact STEP and is off by default. `-DOPENSCAD_VERSION` is needed because a shallow copy has no
tags. The build took about 90 seconds on 8 jobs. It worked if there is no `FAILED` and `build/PythonSCAD.app` exists.

4. Check, inside `pythonscad-src`. It makes a plate with a hole, writes STEP, reads it back and adds a post:

```bash
S="$PWD/build/PythonSCAD.app/Contents/MacOS/PythonSCAD"
mkdir -p check && cd check
printf '$fn=90;\ndifference(){ cube([40,30,5]); translate([10,15,-1]) cylinder(d=8,h=7); }\n' > plate.scad
printf '$fn=90;\nunion(){ import("%s/plate.step"); translate([28,15,4]) cylinder(d=10,h=8); }\n' "$PWD" > edit.scad
"$S" --enable=occt -o plate.step plate.scad
"$S" --enable=occt -o edit.step edit.scad
"$S" -o off.step plate.scad
cd ..
```

Expect `STEP export: exact (B-Rep)` for `plate.step` (1 cylindrical face) and `edit.step` (2 cylindrical faces), and
`STEP export: segmented (PolySet)` for `off.step`, because the switch was left out.

A hand build sits in `pythonscad-src/build`, not where the script puts it. Point `BAMBU_CAD_ENGINE` at that program.

## Daily use

```bash
"$HOME/.bambu-mcp/pythonscad/build/PythonSCAD.app/Contents/MacOS/PythonSCAD" --enable=occt -o part.step part.scad
```

**Read the `STEP export:` line every time.** `segmented` means flat faces, even with exit code 0. A good line looks like
`STEP export: exact (B-Rep): 1 solid, 7 faces (6 planar, 1 cylindrical)`.

| In your `.scad` | Result in STEP |
|---|---|
| `cube`, `cylinder`, `sphere`, union, difference, intersection, straight `linear_extrude`, `rotate_extrude` | Exact |
| any `$fn` on the call, e.g. `cylinder(..., $fn=6)` | Flat sided prism, on purpose. Set `$fn` at the top for round curves |
| `polyhedron` | Flat faces |
| `hull`, `minkowski`, twist, rounded booleans, imported STL or mesh | **The whole file** falls back to flat faces |
| `import("x.step")` | Exact, and you can cut or add to it |

Plain OpenSCAD cannot open a file that imports STEP. Keep STEP edits in their own `.scad` file.

## Edit a STEP file someone sent you

Save it next to `edit.scad`, import it and cut:

```openscad
$fn=90;
difference(){ import("received.step"); translate([30,15,-1]) cylinder(d=6,h=20); }
```

Run the engine with `--enable=occt -o edited.step edit.scad` and read the line. Use the file's own coordinates. Only a
single-solid part was tested. If it says `segmented`, remove parts until it says `exact`; the last part removed is the
cause.

## Update or remove

- **Update:** in `pythonscad-src`, repeat step 2 with the new commit, delete `build`, redo steps 3 and 4. The script
  rebuilds its pinned commit with `--force`.
- **Remove:** delete the `DIR` folder (default `~/.bambu-mcp/pythonscad`). Homebrew packages stay.

## When it fails

| Symptom | Cause and fix |
|---|---|
| `Version string '3063463' doesn't match expected format` | Add `-DOPENSCAD_VERSION=2026.12.27`, delete `build/CMakeCache.txt`, configure again |
| `No available formula with the name "lib3mf"` | Leave `lib3mf` out of `brew install` |
| `STEP export: segmented` | Missing `--enable=occt`, or the model uses something in the flat rows above |
| Program stops starting after `brew upgrade` | Delete `build`, then redo step 3 |
| The script says `the ... run is wrong` | Read the `STEP export:` line it printed for that run, then the table above |

## Licence

PythonSCAD is GPL-2 with a linking exception (`COPYING`). Using the tool and its output is fine. Shipping the program
inside another package would bring GPL duties, so such a package should point users here and not bundle it.
