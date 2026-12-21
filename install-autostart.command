#!/bin/bash
# ============================================================
# 交易消息工作台 · 开机自启一键安装
#
# 用法（任选其一）：
#   1) 在 Finder 里双击本文件
#   2) 打开「终端」，输入：bash "/Users/yans67/WorkBuddy AI/2026-12-06-00-44-25/trading-news-workbench/install-autostart.command"
#
# 作用：注册两个 macOS 后台服务（LaunchAgent）
#   - com.yans67.trading-workbench          网页服务，端口 30111
#   - com.yans67.trading-workbench-tunnel   Cloudflare Quick Tunnel（统一入口 tunnel.py）
# 注册后：登录电脑自动启动，进程崩溃自动重启。
# ============================================================

set -u

PROJ_DIR="$(cd "$(dirname "$0")" && pwd)"
AGENTS_DIR="$HOME/Library/LaunchAgents"
SVC_PLIST="$AGENTS_DIR/com.yans67.trading-workbench.plist"
TUN_PLIST="$AGENTS_DIR/com.yans67.trading-workbench-tunnel.plist"
SVC_TPL="$PROJ_DIR/launchd/com.yans67.trading-workbench.plist"
TUN_TPL="$PROJ_DIR/launchd/com.yans67.trading-workbench-tunnel.plist"
SVC_LABEL="com.yans67.trading-workbench"
TUN_LABEL="com.yans67.trading-workbench-tunnel"
PORT=30111

echo ""
echo "=============================================="
echo " 交易消息工作台 · 开机自启安装"
echo "=============================================="
echo "项目目录：$PROJ_DIR"
echo ""

# ---------- 1. 前置检查 ----------
if [ ! -f "$PROJ_DIR/server.py" ]; then
  echo "❌ 没找到 server.py，请确认本脚本放在项目根目录。"
  echo ""
  read -r -p "按回车键退出..." _
  exit 1
fi

if [ ! -f "$SVC_TPL" ] || [ ! -f "$TUN_TPL" ]; then
  echo "❌ 缺少 LaunchAgent 模板："
  echo "   $SVC_TPL"
  echo "   $TUN_TPL"
  echo ""
  echo "这两个模板在项目的 launchd/ 目录下，请勿删除。"
  echo ""
  read -r -p "按回车键退出..." _
  exit 1
fi

# plist 模板随项目走：每次安装都从模板覆盖，保证启动方式和代码里的一致
mkdir -p "$AGENTS_DIR"
cp "$SVC_TPL" "$SVC_PLIST"
cp "$TUN_TPL" "$TUN_PLIST"
echo "▶ 已从 launchd/ 模板刷新两个 plist"

if [ ! -f "$PROJ_DIR/.wbn_token.tmp" ]; then
  echo "⚠️  没有找到访问令牌文件 .wbn_token.tmp"
  echo "   手机访问链接需要它，服务本身仍可启动。"
  echo ""
fi

mkdir -p "$PROJ_DIR/logs"

# ---------- 2. 停掉手动启动的进程 ----------
echo "▶ 正在停止手动启动的旧进程..."
OLD_PID="$(lsof -tiTCP:$PORT -sTCP:LISTEN 2>/dev/null | head -1)"
if [ -n "$OLD_PID" ]; then
  kill "$OLD_PID" 2>/dev/null
  echo "   已停止旧服务进程 $OLD_PID"
fi
pkill -f "ngrok http $PORT" 2>/dev/null && echo "   已停止旧 ngrok 隧道"
pkill -f "cloudflared tunnel.*--url" 2>/dev/null && echo "   已停止旧 Cloudflare 隧道"
pkill -f "tunnel.py serve" 2>/dev/null
sleep 2

# ---------- 3. 注册服务 ----------
echo ""
echo "▶ 注册网页服务..."
launchctl bootout "gui/$(id -u)/$SVC_LABEL" 2>/dev/null
if launchctl bootstrap "gui/$(id -u)" "$SVC_PLIST" 2>/dev/null; then
  echo "   ✅ 服务已注册"
else
  echo "   ❌ 注册失败。可尝试改用："
  echo "      launchctl load -w \"$SVC_PLIST\""
fi

echo "▶ 注册内网穿透..."
launchctl bootout "gui/$(id -u)/$TUN_LABEL" 2>/dev/null
if launchctl bootstrap "gui/$(id -u)" "$TUN_PLIST" 2>/dev/null; then
  echo "   ✅ 隧道已注册"
else
  echo "   ❌ 注册失败。可尝试改用："
  echo "      launchctl load -w \"$TUN_PLIST\""
fi

# ---------- 4. 等待并验证 ----------
echo ""
echo "▶ 等待服务启动（约 15 秒）..."
sleep 15

echo ""
echo "=============================================="
echo " 验证结果"
echo "=============================================="

if curl -s --max-time 8 -o /dev/null "http://127.0.0.1:$PORT/"; then
  echo "✅ 网页服务正常：http://127.0.0.1:$PORT"
else
  echo "⚠️  网页服务暂时无响应，可能还在启动"
  echo "   稍后查看日志：$PROJ_DIR/logs/server.err.log"
fi

TUN_URL="$(python3 -c 'import json,sys;print((json.load(open(sys.argv[1])) or {}).get("url",""))' "$PROJ_DIR/tunnel_url.json" 2>/dev/null)"
if [ -n "$TUN_URL" ]; then
  TK="$(cat "$PROJ_DIR/.wbn_token.tmp" 2>/dev/null || echo '')"
  echo "✅ 外网地址：$TUN_URL"
  if [ -n "$TK" ]; then
    echo ""
    echo "   手机访问链接（含令牌）："
    echo "   $TUN_URL/?token=$TK"
  fi
  echo "   （地址每次重启会变，新地址自动发到邮箱）"
else
  echo "⚠️  还没拿到外网地址，稍等 10 秒后运行："
  echo "   bash \"$PROJ_DIR/status.command\""
fi

echo ""
echo "安装完成。以后开机/登录会自动启动，无需再手动运行。"
echo ""
read -r -p "按回车键关闭本窗口..." _
