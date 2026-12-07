# -*- coding: utf-8 -*-
"""
启动守卫（`app.py` 底部的端口探测）—— **全离线**，不需要起服务。

为什么这层要单独测
----------------
这段代码只在「启动失败」时才有用，平时永远不执行 —— 正是最容易一直坏着
没人知道的那类代码。而它坏掉的方式特别隐蔽：

  · `netstat -ano` 在中文 Windows 上输出是 **GBK**。上一版用
    `subprocess.run(text=True)` 按 UTF-8 解，抛 `UnicodeDecodeError: 0xbb`；
    异常被吞掉后返回 None，调用处 `.splitlines()` 变成一句
    `AttributeError: 'NoneType' object has no attribute 'splitlines'` ——
    报错信息跟「端口被占」毫无关系，排查方向直接跑偏。

  · 判端口时如果只写 `":5173" in line`，端口 51730 也会命中，
    于是「换到 51730 跑」会被告知「5173 被占了」。

  · `_port_in_use` 是唯一能发现「Windows 允许两个进程绑同一端口」的地方。
    它要是返回 False，程序就照常启动、照常打印 Running on...，
    用户看到的是「跑起来了但页面没反应」—— 也就是最初那个 bug 的样子。

钉三类：
  【一】`_netstat_decode`：GBK / UTF-8 / 空 / 坏字节，都不能抛
  【二】`_parse_netstat`：只认 LISTENING、端口边界、多条并存
  【三】`_port_in_use`：真开一个 socket 验有/无

跑法（不联网、不需要服务）：
    ./.venv/Scripts/python.exe tools/test_startup.py
"""

from __future__ import annotations

import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app as A  # noqa: E402

PASS = 0
FAIL = 0


def check(ok: bool, label: str, extra: str = "") -> bool:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  ok   {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label}" + (f"  ← {extra}" if extra else ""))
    return ok


# 一行真实的 netstat 输出（中文 Windows 的表头是 GBK 编码的中文）
_HEADER_GBK = "活动连接\n\n  协议  本地地址          外部地址        状态           PID\n".encode("gbk")
_LINE_5173 = b"  TCP    127.0.0.1:5173         0.0.0.0:0              LISTENING       35672\n"
_LINE_51730 = b"  TCP    127.0.0.1:51730        0.0.0.0:0              LISTENING       40001\n"


print("\n【一】netstat 输出解码：中文 Windows 是 GBK，不能直接当 UTF-8")
raw = _HEADER_GBK + _LINE_5173
text = A._netstat_decode(raw)
check("活动连接" in text, "GBK 字节按 GBK 解出来（UTF-8 会在这里抛 UnicodeDecodeError）", text[:40])
check(A._netstat_decode(b"  TCP  127.0.0.1:80  LISTENING  1\n").strip().startswith("TCP"),
      "纯 ASCII 原样返回")
check(A._netstat_decode("已经解好的字符串".encode("utf-8")) == "已经解好的字符串",
      "UTF-8 字节也能解（GBK 解不动时回落）")
check(A._netstat_decode(b"") == "", "空 bytes 返回空串，不是 None")
check(A._netstat_decode("直接传进来的 str") == "直接传进来的 str", "传入 str 原样返回")
# 半坏字节：GBK 也解不动、UTF-8 也解不动 —— 必须仍然给出文本而不是抛异常
half_broken = b"\xff\xfe\x00abc LISTENING 123"
try:
    got = A._netstat_decode(half_broken)
    check(isinstance(got, str), "含坏字节时不抛异常，返回 str", repr(got))
except Exception as e:                                       # noqa: BLE001
    check(False, "含坏字节时不抛异常，返回 str", f"{type(e).__name__}: {e}")


print("\n【二】从 netstat 里挑 PID：只认 LISTENING，端口要按边界匹配")
pid = A._parse_netstat(_HEADER_GBK + _LINE_5173, 5173)
check(pid == "35672", "正常一行：PID 取行尾那个数字", pid)
check(A._parse_netstat(_HEADER_GBK + _LINE_5173, 51730) is None,
      "端口 5173 的行不会被当成 51730（避免越界误伤）")
check(A._parse_netstat(_HEADER_GBK + _LINE_51730, 5173) is None,
      "端口 51730 的行不会被当成 5173")
check(A._parse_netstat(_HEADER_GBK + _LINE_51730, 51730) == "40001", "51730 自己查得对")
# ESTABLISHED 行也带端口号，不能被当成占用者
_est = b"  TCP    127.0.0.1:5173         127.0.0.1:59347        ESTABLISHED     27816\n"
check(A._parse_netstat(_est, 5173) is None,
      "只有 ESTABLISHED 没有 LISTENING 时返回 None（连接不是占用）")
check(A._parse_netstat(_est + _LINE_5173, 5173) == "35672",
      "LISTENING + ESTABLISHED 混在一起时取 LISTENING 那条")
check(A._parse_netstat(b"", 5173) is None, "空输出返回 None")
check(A._parse_netstat(b"garbage without any table\n", 5173) is None, "乱码文本返回 None")
# 两个端口同时监听，各查各的
_both = _HEADER_GBK + _LINE_5173 + _LINE_51730
check(A._parse_netstat(_both, 5173) == "35672" and A._parse_netstat(_both, 51730) == "40001",
      "两个端口同时监听时各查各的，不串")


print("\n【三】_port_in_use：这是唯一能发现「双进程绑同一端口」的地方")
HOST = "127.0.0.1"

# 先拿一个系统分配的临时端口，关掉 —— 此刻它是空的
probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
probe.bind((HOST, 0))
free_port = probe.getsockname()[1]
probe.close()
check(A._port_in_use(HOST, free_port) is False, f"端口 {free_port} 刚释放 → 判定未占用")

# 自己 listen 一个，再查 —— 必须返回 True
srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind((HOST, 0))
srv.listen(1)
busy_port = srv.getsockname()[1]
try:
    check(A._port_in_use(HOST, busy_port) is True, f"自己 listen 的端口 {busy_port} → 判定已占用")
    check(A._port_in_use(HOST, busy_port + 1) is False, "相邻端口不受影响")
finally:
    srv.close()
check(A._port_in_use(HOST, busy_port) is False, "关掉之后立刻判定为未占用")

# 整条链路：监听中的端口，netstat 真的能查到自己的 PID
srv2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv2.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv2.bind((HOST, 0))
srv2.listen(1)
p2 = srv2.getsockname()[1]
try:
    import os

    got = A._pid_on_port(p2)
    check(got == str(os.getpid()),
          f"真跑一次 netstat：端口 {p2} 的 PID 就是本进程 {os.getpid()}",
          f"拿到 {got!r}（说明 GBK 解码或端口匹配又坏了）")
finally:
    srv2.close()
check(A._pid_on_port(free_port) is None, "没人监听的端口查 PID → None，不抛异常")


print()
if FAIL:
    print(f"  结论：{PASS} 通过 / {FAIL} 失败")
    sys.exit(1)
print(f"  结论：{PASS} 通过 / {FAIL} 失败")
