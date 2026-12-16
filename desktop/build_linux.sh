#!/usr/bin/env bash
# 会议记忆 Linux/Ubuntu 录音端：打包为单文件可执行程序并安装到当前用户目录。
set -euo pipefail
cd "$(dirname "$0")"

VERSION="1.2.3"
TARGET="MeetingMemoryRecorder-v${VERSION}"

if ! python3 -c "import tkinter" >/dev/null 2>&1; then
  echo "缺少 Tkinter，请执行：sudo apt install python3-tk python3-venv"
  exit 1
fi

if [ ! -d .venv-build ]; then
  python3 -m venv .venv-build
fi
# shellcheck disable=SC1091
source .venv-build/bin/activate
python -m pip install --upgrade pip >/dev/null
python -m pip install -r requirements.txt pyinstaller

pyinstaller --noconfirm --clean --onefile --windowed \
  --name MeetingMemoryRecorder \
  --add-data "assets:assets" \
  main.py

mkdir -p dist
cp "dist/MeetingMemoryRecorder" "dist/${TARGET}"
chmod +x "dist/${TARGET}"

BIN_DIR="${HOME}/.local/bin"
APP_DIR="${HOME}/.local/share/applications"
mkdir -p "${BIN_DIR}" "${APP_DIR}"
cp "dist/${TARGET}" "${BIN_DIR}/${TARGET}"
ln -sf "${BIN_DIR}/${TARGET}" "${BIN_DIR}/MeetingMemoryRecorder"
sed "s|^Exec=.*|Exec=${BIN_DIR}/${TARGET}|" \
  meeting-memory-recorder.desktop > "${APP_DIR}/meeting-memory-recorder.desktop"
chmod +x "${APP_DIR}/meeting-memory-recorder.desktop"

echo
echo "构建完成：dist/${TARGET}"
echo "已安装到：${BIN_DIR}/${TARGET}"
echo "应用菜单入口：${APP_DIR}/meeting-memory-recorder.desktop"
echo "命令行运行：MeetingMemoryRecorder"
