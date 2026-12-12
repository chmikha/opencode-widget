#!/usr/bin/env bash
set -e

cd "$(dirname "$0")"

echo "Checking dependencies..."
command -v python3 >/dev/null || { echo "python3 required"; exit 1; }
command -v opencode >/dev/null || { echo "opencode CLI required"; exit 1; }

python3 -m pip install --break-system-packages SpeechRecognition 2>/dev/null || \
  python3 -m pip install SpeechRecognition

if ! command -v edge-tts >/dev/null; then
  echo "edge-tts not found; install with: pip install edge-tts"
fi
if ! command -v arecord >/dev/null; then
  echo "arecord not found; install alsa-utils"
fi

chmod +x opencode_widget.py
echo "Done. Run: python3 opencode_widget.py"