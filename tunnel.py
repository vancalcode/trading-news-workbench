#!/usr/bin/env python3
"""
Cloudflare Quick Tunnel 统一管理器。

这是本项目的唯一隧道入口。start.command / install-autostart.command /
LaunchAgent(com.yans67.trading-workbench-tunnel) 都通过本脚本管理隧道，
不要再直接调用 ngrok 或 cloudflared 命令。

为什么用 Quick Tunnel：
  - 免费、不需要账号、不需要域名
  - 没有 ngrok 免费版的每月流量上限（ERR_NGROK_725）
  - 没有 ngrok 的 "Visit Site" 拦截页

代价：地址每次启动随机分配。因此本脚本会：
  1. 把当前地址写进 tunnel_url.json（含手机直链）
  2. 地址变化时发一封邮件到固定邮箱，手机随时能拿到最新链接

命令：
  python3 tunnel.py serve    长驻：拉起 cloudflared + 盯地址 + 变更通知（给 LaunchAgent / start.command 用）
  python3 tunnel.py status   输出当前地址与进程状态（JSON）
  python3 tunnel.py stop     停掉隧道

要固定域名（不随机变）时可升级 Cloudflare Named Tunnel，需要账号 + 域名，
见 README「二、让手机也能打开」末尾。
"""
import json
import os
import re
import signal
import smtplib
import subprocess
import sys
import time
from datetime import datetime
from email.header import Header
from email.mime.text import MIMEText

BASE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(BASE, "logs", "tunnel.log")
STATE = os.path.join(BASE, "tunnel_url.json")
CF_BIN = "/opt/homebrew/bin/cloudflared"
PORT = 30111
# 排除 api.trycloudflare.com（cloudflared 预检/申请接口地址，不是隧道地址）
RE_URL = re.compile(r"https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com")

_PROC = None


def clean_env():
    """cloudflared 走 QUIC/443，带系统代理会被拦，统一剥掉。"""
    env = os.environ.copy()
    for k in list(env):
        if k.lower() in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
            env.pop(k, None)
    return env


def read_token():
    try:
        with open(os.path.join(BASE, ".wbn_token.tmp"), encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def get_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def write_state(url):
    token = read_token()
    st = {
        "url": url,
        "token": token,
        "mobile_link": f"{url}/?token={token}" if token else url,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE)
    return st


def parse_url():
    try:
        with open(LOG, encoding="utf-8", errors="ignore") as f:
            text = f.read()
    except Exception:
        return None
    found = RE_URL.findall(text)
    return found[-1] if found else None


def _mail_cfg():
    """复用盯盘项目的 163 邮箱配置，凭据只在本地，不进版本库。"""
    cfg = {}
    p = os.path.join(BASE, "mail_config.local.json")
    if os.path.exists(p):
        try:
            with open(p, encoding="utf-8") as f:
                cfg = json.load(f) or {}
        except Exception:
            pass
    sender = cfg.get("sender") or ""
    if not sender or not cfg.get("password"):
        return None
    return {
        "sender": sender,
        "password": cfg["password"],
        "host": cfg.get("smtp_host", "smtp.163.com"),
        "port": int(cfg.get("smtp_port", 465)),
        "to": cfg.get("recipients") or [sender],
    }


def notify(url, mobile_link):
    """地址变化时发邮件。发信失败只记日志，绝不影响隧道。"""
    cfg = _mail_cfg()
    if not cfg:
        return False
    body = (
        f"盯盘中心的外网地址已更新（{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}）。\n\n"
        f"手机直接打开：\n{mobile_link}\n\n"
        f"新地址：{url}\n"
        f"Quick Tunnel 每次重启会换地址，收到本邮件后以这里为准。\n"
    )
    try:
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = Header("盯盘中心 · 外网地址更新", "utf-8")
        msg["From"] = cfg["sender"]
        msg["To"] = ", ".join(cfg["to"])
        s = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=20)
        s.login(cfg["sender"], cfg["password"])
        s.sendmail(cfg["sender"], cfg["to"], msg.as_string())
        s.quit()
        return True
    except Exception as e:
        with open(os.path.join(BASE, "logs", "tunnel_notify.err.log"), "a", encoding="utf-8") as f:
            f.write(f"{datetime.now()} 邮件通知失败: {type(e).__name__}: {e}\n")
        return False


def _spawn_cloudflared():
    """启动 cloudflared 子进程；每次都清空日志，避免抓到上一次的地址。"""
    global _PROC
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "wb"):
        pass
    logf = open(LOG, "ab", buffering=0)
    # 走 TCP/HTTP2：TUN/代理环境下 QUIC(UDP) 常拨号超时，HTTP2 更稳定
    cmd = [CF_BIN, "tunnel", "--no-autoupdate", "--protocol", "http2",
           "--url", f"http://127.0.0.1:{PORT}"]
    _PROC = subprocess.Popen(
        cmd, stdout=logf, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, env=clean_env(), cwd=BASE,
        start_new_session=True,
    )
    return _PROC


def _cleanup(signum=None, frame=None):
    global _PROC
    if _PROC and _PROC.poll() is None:
        try:
            os.killpg(os.getpgid(_PROC.pid), signal.SIGTERM)
        except Exception:
            _PROC.terminate()
    sys.exit(0)


def serve():
    """长驻入口：cloudflared 挂了自动重建，地址变了落盘 + 发信。"""
    if not os.path.exists(CF_BIN):
        print(f"cloudflared 未安装：{CF_BIN}", file=sys.stderr)
        return 1
    signal.signal(signal.SIGTERM, _cleanup)
    signal.signal(signal.SIGINT, _cleanup)
    last_url = get_state().get("url")
    tries = 0
    while True:
        if _PROC is None or _PROC.poll() is not None:
            _spawn_cloudflared()
            tries += 1
            # 连续快速失败时退避，避免 launchd 反复重启刷屏
            time.sleep(min(2 * tries, 15))
        url = parse_url()
        if url and url != last_url:
            st = write_state(url)
            ok = notify(url, st["mobile_link"])
            print(f"[{st['updated_at']}] 隧道地址: {url} (邮件通知: {'ok' if ok else 'skip/fail'})", flush=True)
            last_url = url
            tries = 0
        time.sleep(5)


def status():
    alive = False
    try:
        out = subprocess.check_output(
            ["pgrep", "-f", "cloudflared tunnel.*--url"], text=True
        )
        alive = bool(out.strip())
    except Exception:
        pass
    st = get_state()
    st["cloudflared_alive"] = alive
    print(json.dumps(st, ensure_ascii=False, indent=2))


def stop():
    subprocess.run(["pkill", "-f", "cloudflared tunnel.*--url"], check=False)
    subprocess.run(["pkill", "-f", "tunnel.py serve"], check=False)
    print("隧道已停止")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    {"serve": serve, "status": status, "stop": stop}.get(cmd, status)()
