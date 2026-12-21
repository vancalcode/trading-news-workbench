#!/bin/bash
# ============================================================
# 交易消息工作台 · 一键启动（临时运行，不装开机自启）
#
# 用法：双击本文件，或在终端运行 bash start.command
#
# 它会在同一个窗口里同时启动：
#   1) 网页服务（端口 30111）
#   2) Cloudflare Quick Tunnel 内网穿透（统一入口 tunnel.py）
# 然后打印手机访问链接。
#
# ⚠️ 这个窗口不能关。关掉窗口 = 服务停止。
#    想让它开机自启、关窗口也不停，请用 install-autostart.command
# ============================================================

set -u
PROJ_DIR="$(cd "$(dirname "$0")" && pwd)"
PORT=30111
cd "$PROJ_DIR" || exit 1
mkdir -p logs

echo ""
echo "=============================================="
echo " 交易消息工作台 · 启动中"
echo "=============================================="
echo ""

# ---------- 1. 清理旧进程 ----------
OLD="$(lsof -tiTCP:$PORT -sTCP:LISTEN 2>/dev/null | head -1)"
if [ -n "$OLD" ]; then
  echo "▶ 停止旧的网页服务（进程 ${OLD}）"
  kill "$OLD" 2>/dev/null
  sleep 2
fi
if pgrep -f "ngrok http $PORT" >/dev/null 2>&1; then
  echo "▶ 停止旧的 ngrok 隧道"
  pkill -f "ngrok http $PORT" 2>/dev/null
  sleep 2
fi
if pgrep -f "cloudflared tunnel.*--url" >/dev/null 2>&1; then
  echo "▶ 停止旧的 Cloudflare 隧道"
  pkill -f "cloudflared tunnel.*--url" 2>/dev/null
  pkill -f "tunnel.py serve" 2>/dev/null
  sleep 2
fi

# ---------- 2. 读取访问令牌 ----------
if [ -f ".wbn_token.tmp" ]; then
  TK="$(cat .wbn_token.tmp)"
else
  TK="$(python3 -c 'import secrets,string;print("".join(secrets.choice(string.ascii_lowercase+string.digits) for _ in range(10)))')"
  echo "$TK" > .wbn_token.tmp
  echo "▶ 已生成新的访问令牌并写入 .wbn_token.tmp"
fi

# ---------- 3. 启动网页服务 ----------
echo "▶ 启动网页服务（端口 ${PORT}）..."
PORT=$PORT WBN_TOKEN="$TK" nohup python3 server.py >> logs/server.log 2>&1 &
SVC_PID=$!

# 等待端口就绪（最多 40 秒）
for _ in $(seq 1 40); do
  if curl -s --max-time 2 -o /dev/null "http://127.0.0.1:$PORT/"; then
    break
  fi
  sleep 1
done

if curl -s --max-time 5 -o /dev/null "http://127.0.0.1:$PORT/"; then
  echo "   ✅ 服务已就绪（进程 ${SVC_PID}）"
else
  echo "   ❌ 服务启动失败，查看日志："
  echo "      tail -20 logs/server.err.log"
fi

# ---------- 4. 启动隧道（统一走 tunnel.py） ----------
echo "▶ 启动内网穿透（Cloudflare Quick Tunnel）..."
nohup python3 tunnel.py serve >> logs/tunnel_manager.log 2>&1 &

# 等待拿到地址（最多 40 秒），从 tunnel_url.json 读
TUN_URL=""
for _ in $(seq 1 40); do
  TUN_URL="$(python3 -c 'import json,sys;print((json.load(open("tunnel_url.json")) or {}).get("url",""))' 2>/dev/null)"
  [ -n "$TUN_URL" ] && break
  sleep 1
done

echo ""
echo "=============================================="
if [ -n "$TUN_URL" ]; then
  echo " 📱 手机访问链接"
  echo "=============================================="
  echo ""
  echo " $TUN_URL/?token=$TK"
  echo ""
  echo " 地址每次重启会变，新地址会自动发到你的邮箱。"
else
  echo " ⚠️ 还没拿到外网地址"
  echo "=============================================="
  echo ""
  echo " 稍等 10 秒后运行 status.command 查看，"
  echo " 或检查 logs/tunnel.log"
fi
echo ""
echo " 电脑本地访问：http://127.0.0.1:$PORT"
echo ""
echo " ⚠️ 本窗口不要关闭，关闭后服务会停止。"
echo "    要开机自启请用 install-autostart.command"
echo ""
read -r -p "按回车键关闭本窗口..." _
