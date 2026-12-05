#!/usr/bin/env bash
# Smoke-test an already running integrated Dash with its paired Coach.
# Read-only requests. Can also run against an isolated Compose installation.
set -euo pipefail
base=${1:-http://127.0.0.1:8787}
base=${base%/}
coach="$base/api/v1/coach"
curl --max-time 10 -fsS "$base/tts" >/dev/null
curl --max-time 10 -fsS "$coach/health" | python -c 'import json,sys; assert isinstance(json.load(sys.stdin),dict)'
curl --max-time 10 -fsS "$coach/state" | python -c 'import json,sys; assert isinstance(json.load(sys.stdin)["connected"],bool)'
curl --max-time 10 -fsS "$coach/tts/config" | python -c 'import json,sys; assert isinstance(json.load(sys.stdin),dict)'
clip=$(curl --max-time 10 -fsS "$coach/voicepack" | python -c 'import json,re,sys; name=json.load(sys.stdin)["clips"]["clip/voice_on"]["file"]; assert re.fullmatch(r"[A-Za-z0-9_-]+\.mp3",name); print(name)')
curl --max-time 10 -fsS "$coach/voicepack/clips/$clip" | python -c 'import sys; audio=sys.stdin.buffer.read(); assert len(audio)>128 and (audio.startswith(b"ID3") or (audio[0]==255 and audio[1]&224==224)); print("Coach settings, state and offline MP3 verified")'
