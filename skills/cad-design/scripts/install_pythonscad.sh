#!/usr/bin/env bash
# Build the PythonSCAD engine with exact STEP export on this Mac, then check it.
# The steps and flags are the ones in references/pythonscad-build.md.
set -euo pipefail

PINNED_COMMIT=30634633395d8ef97c6da05820cd037a8de50472
REFUSAL="install_pythonscad: this build is proven only on an Apple Silicon Mac with Homebrew. Nothing was changed."
DIR="$HOME/.bambu-mcp/pythonscad"
FORCE=0
SKIP_BREW=0
HELP=0

usage() {
  cat <<'EOF'
Usage: install_pythonscad.sh [--dir DIR] [--force] [--skip-brew] [--help]

Builds the PythonSCAD engine with exact STEP export on this Mac, then checks it.
  --dir DIR     source and build go in DIR (default: $HOME/.bambu-mcp/pythonscad)
  --force       rebuild even if DIR already holds a finished build; removes DIR/build only
  --skip-brew   do not run brew install (for a Mac that already has the packages)
  --help        show this text and exit
Needs Apple Silicon, Homebrew and about 500 MB of disk. Never asks for an administrator password and edits no shell profile.
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --help) HELP=1; shift ;;
    --dir) DIR="${2:?install_pythonscad: --dir needs a folder}"; shift 2 ;;
    --force) FORCE=1; shift ;;
    --skip-brew) SKIP_BREW=1; shift ;;
    *) echo "install_pythonscad: unknown option: $1" >&2; exit 2 ;;
  esac
done

if [ "$(uname -s)" != "Darwin" ] || [ "$(uname -m)" != "arm64" ]; then
  echo "$REFUSAL" >&2
  exit 2
fi
if ! command -v brew >/dev/null 2>&1; then
  echo "$REFUSAL" >&2
  exit 2
fi
if [ "$HELP" -eq 1 ]; then
  usage
  exit 0
fi

case "$DIR" in /*) ;; *) DIR="$PWD/$DIR" ;; esac
ENGINE="$DIR/build/PythonSCAD.app/Contents/MacOS/PythonSCAD"
SRC="$DIR/pythonscad-src"

# Print one STEP export line and fail unless it starts with the required prefix.
expect_export() {  # run name, required prefix, captured output
  local line
  line=$(printf '%s\n' "$3" | grep -m 1 '^STEP export: ' || true)
  echo "${line:-STEP export: (no line)}"
  case "$line" in
    "$2"*) ;;
    *)
      echo "install_pythonscad: the $1 run is wrong: expected a line starting \"$2\"." >&2
      exit 1 ;;
  esac
}

# Run the engine and print its output. A failing engine names the run and its code, then stops.
run_engine() {  # run name, then the engine command
  local name="$1" out rc=0
  shift
  out=$("$@" 2>&1) || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "install_pythonscad: the $name run failed with code $rc. The engine's last lines:" >&2
    printf '%s\n' "$out" | tail -n 5 >&2
    exit "$rc"
  fi
  printf '%s\n' "$out"
}

step_check() {  # engine path
  local engine="$1" plate edit off
  mkdir -p "$DIR/check"
  cd "$DIR/check"
  printf '$fn=90;\ndifference(){ cube([40,30,5]); translate([10,15,-1]) cylinder(d=8,h=7); }\n' > plate.scad
  printf '$fn=90;\nunion(){ import("%s/plate.step"); translate([28,15,4]) cylinder(d=10,h=8); }\n' "$PWD" > edit.scad
  plate=$(run_engine plate.step "$engine" --enable=occt -o plate.step plate.scad)
  expect_export plate.step "STEP export: exact" "$plate"
  edit=$(run_engine edit.step "$engine" --enable=occt -o edit.step edit.scad)
  expect_export edit.step "STEP export: exact" "$edit"
  off=$(run_engine off.step "$engine" -o off.step plate.scad)
  expect_export off.step "STEP export: segmented" "$off"
}

if [ -x "$ENGINE" ] && [ "$FORCE" -eq 0 ]; then
  echo "install_pythonscad: already built at $ENGINE"
  step_check "$ENGINE"
  echo "install_pythonscad: ready, engine at $ENGINE"
  exit 0
fi
if [ "$FORCE" -eq 1 ]; then
  rm -rf "$DIR/build"
fi

if [ "$SKIP_BREW" -eq 0 ]; then
  export HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_INSTALL_UPGRADE=1 HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK=1
  brew install bison boost cairo cgal cmake double-conversion eigen flex fontconfig freetype \
    gettext glew glib gmp harfbuzz hidapi libffi libxml2 libzip mpfr nettle ninja \
    opencascade opencsg pkgconf python@3.12 ragel
fi

mkdir -p "$DIR"
if [ ! -d "$SRC/.git" ]; then
  git init -q "$SRC"
  git -C "$SRC" remote add origin https://github.com/pythonscad/pythonscad.git
fi
git -C "$SRC" fetch -q --depth 1 origin "$PINNED_COMMIT"
git -C "$SRC" checkout -q FETCH_HEAD
git -C "$SRC" submodule update -q --init --recursive --depth 1

cd "$DIR"
cmake -S pythonscad-src -B build -G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_PREFIX_PATH=/opt/homebrew \
  -DOPENSCAD_VERSION=2026.12.27 -DENABLE_OCCT=ON -DHEADLESS=ON -DNULLGL=ON \
  -DENABLE_TESTS=OFF -DEXPERIMENTAL=ON -DENABLE_PYTHON=ON -DPYTHON_VERSION=3.12 \
  -DPython3_EXECUTABLE=/opt/homebrew/opt/python@3.12/bin/python3.12 \
  -DENABLE_CDR=OFF -DUSE_MIMALLOC=OFF -DENABLE_GAMEPAD=OFF -DUSE_CCACHE=OFF
cmake --build build -j8

step_check "$ENGINE"
echo "install_pythonscad: ready, engine at $ENGINE"
