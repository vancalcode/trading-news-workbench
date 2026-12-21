#!/bin/bash
# ============================================================
# 交易消息工作台 · 卸载开机自启
# 双击本文件，或在终端运行：bash uninstall-autostart.command
# 卸载后服务不会随开机启动，但不会删除任何数据
# ============================================================

set -u
SVC_LABEL="com.yans67.trading-workbench"
TUN_LABEL="com.yans67.trading-workbench-tunnel"

echo ""
echo "=============================================="
echo " 交易消息工作台 · 卸载开机自启"
echo "=============================================="
echo ""

echo "▶ 停止网页服务..."
launchctl bootout "gui/$(id -u)/$SVC_LABEL" 2>/dev/null && echo "   已停止" || echo "   未在运行"

echo "▶ 停止内网穿透..."
launchctl bootout "gui/$(id -u)/$TUN_LABEL" 2>/dev/null && echo "   已停止" || echo "   未在运行"
pkill -f "cloudflared tunnel.*--url" 2>/dev/null
pkill -f "tunnel.py serve" 2>/dev/null

echo ""
echo "✅ 已卸载。数据文件、日志都保留，没有删除。"
echo "   重新安装：双击 install-autostart.command"
echo ""
read -r -p "按回车键关闭本窗口..." _
