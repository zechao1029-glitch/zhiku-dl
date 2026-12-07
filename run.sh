#!/bin/bash
# 智库快下 (zhiku-dl) — 跨平台一键启动脚本 (macOS / Linux)
set -e
cd "$(dirname "$0")"

# 补全常见工具路径（macOS 双击 .command 时不会加载 ~/.zshrc）
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

TUNA_INDEX="https://pypi.tuna.tsinghua.edu.cn/simple"

find_uv() {
  if command -v uv >/dev/null 2>&1; then
    command -v uv
    return 0
  fi
  for p in "$HOME/.local/bin/uv" "$HOME/.cargo/bin/uv" "/opt/homebrew/bin/uv" "/usr/local/bin/uv"; do
    if [ -x "$p" ]; then
      echo "$p"
      return 0
    fi
  done
  return 1
}

find_python310() {
  for py in python3 python3.13 python3.12 python3.11 python3.10 python; do
    if command -v "$py" >/dev/null 2>&1; then
      if "$py" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >/dev/null 2>&1; then
        command -v "$py"
        return 0
      fi
    fi
  done
  return 1
}

sync_with_uv() {
  local uv_bin="$1"
  local stamp=".venv/.zhiku_synced"
  # 若 .venv 损坏（例如从 Windows 拷贝过来），自动重建
  if [ -d ".venv" ] && [ ! -x ".venv/bin/python" ]; then
    echo "🔧 检测到虚拟环境不匹配当前系统，正在自动重建..."
    rm -rf .venv
  fi
  if [ ! -d ".venv" ] || [ "pyproject.toml" -nt "$stamp" ] || [ "uv.lock" -nt "$stamp" ]; then
    echo "📦 正在检查并安装运行环境与依赖（首次运行需几秒到数十秒）..."
    if ! "$uv_bin" sync; then
      echo "⚠️ 默认源下载较慢或受限，正在尝试国内镜像源..."
      "$uv_bin" sync --index-url "$TUNA_INDEX"
    fi
    touch "$stamp"
  fi
}

sync_with_pip() {
  local py_bin="$1"
  local stamp=".venv/.zhiku_synced"
  if [ -d ".venv" ] && [ ! -x ".venv/bin/python" ]; then
    echo "🔧 检测到虚拟环境不匹配当前系统，正在自动重建..."
    rm -rf .venv
  fi
  if [ ! -d ".venv" ]; then
    echo "📦 正在使用 $py_bin 创建本地虚拟环境..."
    "$py_bin" -m venv .venv
  fi
  if [ ! -f "$stamp" ] || [ "pyproject.toml" -nt "$stamp" ]; then
    echo "📦 正在安装依赖包..."
    .venv/bin/python -m pip install --upgrade pip >/dev/null 2>&1 || true
    if ! .venv/bin/pip install -e .; then
      echo "⚠️ 默认 PyPI 下载失败，正在切换国内清华镜像源重试..."
      .venv/bin/pip install -e . -i "$TUNA_INDEX"
    fi
    touch "$stamp"
  fi
}

echo "============================================================"
echo "  智库快下 · 环境检查与启动"
echo "============================================================"

UV_BIN=""
if UV_BIN="$(find_uv)"; then
  sync_with_uv "$UV_BIN"
  echo "🚀 正在启动 智库快下（启动后会自动打开浏览器）..."
  echo ""
  exec "$UV_BIN" run zhiku-dl --reload "$@"
fi

PY_BIN=""
if PY_BIN="$(find_python310)"; then
  echo "ℹ️ 未检测到 uv，将使用系统 Python ($PY_BIN) 自动配置环境..."
  sync_with_pip "$PY_BIN"
  echo "🚀 正在启动 智库快下（启动后会自动打开浏览器）..."
  echo ""
  exec .venv/bin/zhiku-dl --reload "$@"
fi

echo "⚠️ 当前电脑尚未安装 Python 3.10+ 或 uv 环境管理器。"
if command -v curl >/dev/null 2>&1; then
  echo "📦 正在尝试为您自动安装 uv（可自动下载独立 Python 与全部依赖）..."
  if curl -LsSf https://astral.sh/uv/install.sh | sh; then
    export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
    if UV_BIN="$(find_uv)"; then
      sync_with_uv "$UV_BIN"
      echo "🚀 正在启动 智库快下（启动后会自动打开浏览器）..."
      echo ""
      exec "$UV_BIN" run zhiku-dl --reload "$@"
    fi
  fi
fi

echo ""
echo "❌ 自动安装运行环境失败，请手动安装 Python 3.10+ 后再双击运行："
echo "   官方下载地址: https://www.python.org/downloads/"
if [ "$(uname -s)" = "Darwin" ]; then
  echo "   或安装 Homebrew 后执行: brew install uv"
fi
exit 1
