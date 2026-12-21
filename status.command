#!/bin/bash
# ============================================================
# 交易消息工作台 · 状态查询
# 双击本文件，或在终端运行：bash status.command
# 会告诉你：服务是否在跑、外网地址是什么、手机链接是什么
# ============================================================

set -u
PROJ_DIR="$(cd "$(dirname "$0")" && pwd)"
PORT=30111

echo ""
echo "=============================================="
echo " 交易消息工作台 · 运行状态"
echo "=============================================="
echo ""

# ---------- 1. 本地服务 ----------
echo "【1】本地服务（端口 ${PORT}）"
PID="$(lsof -tiTCP:$PORT -sTCP:LISTEN 2>/dev/null | head -1)"
if [ -n "$PID" ]; then
  echo "   ✅ 正在运行（进程号 ${PID}）"
  if curl -s --max-time 8 -o /dev/null "http://127.0.0.1:$PORT/"; then
    echo "   ✅ 网页可访问：http://127.0.0.1:$PORT"
  else
    echo "   ⚠️  进程在，但网页无响应，可能正在启动"
  fi
else
  echo "   ❌ 没有运行"
  echo "      启动方式见 README，或运行 install-autostart.command"
fi

# ---------- 2. 开机自启是否已装 ----------
echo ""
echo "【2】开机自启"
if launchctl print "gui/$(id -u)/com.yans67.trading-workbench" >/dev/null 2>&1; then
  echo "   ✅ 已注册（登录后自动启动）"
else
  echo "   ⚠️  未注册。双击 install-autostart.command 可安装"
fi

# ---------- 3. 内网穿透 ----------
echo ""
echo "【3】内网穿透（Cloudflare Quick Tunnel）"
TUN_URL="$(python3 -c 'import json,sys;print((json.load(open(sys.argv[1])) or {}).get("url",""))' "$PROJ_DIR/tunnel_url.json" 2>/dev/null)"
if pgrep -f "cloudflared tunnel.*--url" >/dev/null 2>&1; then
  echo "   ✅ 隧道进程在运行"
else
  echo "   ❌ 隧道进程没在跑（运行 start.command 或重装自启）"
fi
if [ -n "$TUN_URL" ]; then
  echo "   外网地址：$TUN_URL"
  TK="$(cat "$PROJ_DIR/.wbn_token.tmp" 2>/dev/null || echo '')"
  if [ -n "$TK" ]; then
    echo ""
    echo "   📱 手机访问链接："
    echo "   $TUN_URL/?token=$TK"
  else
    echo "   （未找到访问令牌文件 .wbn_token.tmp）"
  fi
  echo "   （地址每次重启会变，新地址自动发到邮箱）"
  # 连通性自检
  if curl -s --max-time 12 -o /dev/null "$TUN_URL/"; then
    echo ""
    echo "   ✅ 外网可达"
  else
    echo ""
    echo "   ⚠️  外网暂时不可达，检查 logs/tunnel.log"
  fi
else
  echo "   ⚠️  还没拿到外网地址"
  echo "      若刚启动，等 10 秒再运行本脚本"
fi

# ---------- 4. 数据新鲜度 ----------
echo ""
echo "【4】数据新鲜度"
if [ -f "$PROJ_DIR/watchlist_view.json" ]; then
  python3 - "$PROJ_DIR/watchlist_view.json" <<'PY' 2>/dev/null || echo "   （读取失败）"
import json,sys
from datetime import datetime
d=json.load(open(sys.argv[1]))
print("   个股快照：", d.get("updated_at") or "无")
PY
fi
if [ -f "$PROJ_DIR/technical_view.json" ]; then
  python3 - "$PROJ_DIR/technical_view.json" <<'PY' 2>/dev/null || true
import json,sys
d=json.load(open(sys.argv[1]))
print("   盯盘研判：", d.get("updated_at") or "无")
PY
fi

echo ""
echo "日志目录：$PROJ_DIR/logs/"
echo ""
read -r -p "按回车键关闭本窗口..." _
