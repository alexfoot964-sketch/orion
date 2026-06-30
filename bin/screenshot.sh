#!/bin/bash
OUT="${1:-$HOME/screenshot_$(date +%s).png}"
DISPLAY=:0 /home/alex/Orion/.venv/bin/python -c "
import mss, time, sys
fn = sys.argv[1] if len(sys.argv) > 1 else '/home/alex/screenshot_' + str(int(time.time())) + '.png'
with mss.mss() as s:
    s.shot(output=fn)
    print(fn)
" "$OUT"
