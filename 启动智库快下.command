#!/bin/bash
# macOS Finder 双击一键启动脚本
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

bash "$DIR/run.sh" "$@"
RC=$?

if [ $RC -ne 0 ]; then
  echo ""
  echo "⚠️ 启动未能完成（退出码: $RC），请查看上方提示。"
  read -r -p "按回车键关闭窗口..."
fi
exit $RC
