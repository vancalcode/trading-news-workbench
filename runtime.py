#!/usr/bin/env python3
"""单实例运行锁：防止 server.py 重复启动，也防止 CLI --loop 与 server 抢调度。"""
from __future__ import annotations

import fcntl
import os

BASE = os.path.dirname(os.path.abspath(__file__))
LOCK_PATH = os.path.join(BASE, ".server.lock")
_holder = None


def acquire_server_lock():
    """server 启动时获取独占锁；已有实例在跑返回 False。"""
    global _holder
    fp = open(LOCK_PATH, "w", encoding="utf-8")
    try:
        fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fp.close()
        return False
    fp.write(str(os.getpid()))
    fp.flush()
    _holder = fp
    return True


def server_running():
    """当前是否有 server 实例持有运行锁。"""
    if _holder is not None:
        return True
    if not os.path.exists(LOCK_PATH):
        return False
    try:
        fp = open(LOCK_PATH, "r+", encoding="utf-8")
    except OSError:
        return False
    try:
        fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    else:
        fcntl.flock(fp, fcntl.LOCK_UN)
        return False
    finally:
        fp.close()
