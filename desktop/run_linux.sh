#!/usr/bin/env bash
# 会议记忆 Linux/Ubuntu 录音端：直接从源码运行（无需打包）。
set -euo pipefail
cd "$(dirname "$0")"

if ! command -v python3 >/dev/null 2>&1; then
  echo "未找到 python3，请先安装：sudo apt install python3 python3-venv python3-tk"
  exit 1
fi
if ! python3 -c "import tkinter" >/dev/null 2>&1; then
  echo "缺少 Tkinter，请执行：sudo apt install python3-tk"
  exit 1
fi
if ! ldconfig -p 2>/dev/null | grep -q libportaudio; then
  echo "提示：未检测到 PortAudio，如无法识别麦克风请执行："
  echo "  sudo apt install libportaudio2"
fi

if [ ! -d .venv ]; then
  python3 -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate
python -m pip install --upgrade pip >/dev/null
python -m pip install -r requirements.txt

exec python main.py "$@"
