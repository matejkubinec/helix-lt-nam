#!/bin/sh
# lt_ramrun.sh - run any Helix LT 3.80.0 custom .hxf/.l6ia from SDRAM without flashing.
# Requires the one-time minimal RAMSTUB image installed on the LT (helix-lt/ramstub.py).
# Quit HX Edit and Line 6 Updater first.
#
#   tools/lt_ramrun.sh helix-lt/build/Helix_LT_v3.80.0_NAM2_PERSONAL.hxf
#   tools/lt_ramrun.sh helix-lt/build/Helix_LT_v3.80.0_CANARY.hxf Helix_LT_v3.80.0_0x7d01f5efb.hxf
set -e
cd "$(dirname "$0")/.."
img=${1:?usage: tools/lt_ramrun.sh image.hxf|image.l6ia [stock.hxf] [extra hxf_ram.py flags...]}
stock=${2:-${HELIX_LT_HXF:-Helix_LT_v3.80.0_0x7d01f5efb.hxf}}
shift $(( $# >= 2 ? 2 : 1 ))
PY=${PYTHON:-.venv/bin/python}
[ -x "$PY" ] || PY=python3

"$PY" tools/lt_ram_trigger.py
for i in 1 2 3 4 5 6 7 8 9 10; do
    "$PY" tools/hxf_ram.py info >/dev/null 2>&1 && break
    sleep 1
done
"$PY" tools/hxf_ram.py run "$img" --stock "$stock" --keep-stub "$@"
