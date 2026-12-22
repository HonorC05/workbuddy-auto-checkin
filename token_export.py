#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
一键导出当前客户端令牌（令牌失效时的恢复工具，v2）。

与 export_rt.py 的区别：本工具针对新版客户端（5.6.2+ 加密信封）做了实测验证的
密钥定位（修复进程名截断 + 只扫 WorkBuddy 进程内存，数秒完成），且刻意不调用
官方 refresh 接口——刷新会轮换令牌，导致刚导出的令牌立刻作废。

令牌被吊销（refresh token revoked）时的完整恢复流程：
  1) 彻底退出客户端（托盘退出，任务管理器确认无 WorkBuddy-app.exe）
  2) 删除登录态文件 workbuddy-desktop.info（可先改名 .bak 备份）
  3) 重新打开客户端，用微信重新登录（强制全新授权，不要用旧会话）
  4) 保持客户端开着，什么都别点；本文件与 export_rt.py 放同一目录，双击运行
  5) 确认屏幕打印的「令牌签发时间」是刚刚的新时间，把 rt_exported.txt 内容发给维护者

全程不联网、不上传任何数据；结果写入 rt_exported.txt。
"""
import os
import sys
import json
import base64
import ctypes
import re
import traceback
from ctypes import wintypes

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "rt_exported.txt")
B64_RE = re.compile(r"[A-Za-z0-9+/]{43}=")

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def w(t):
    print(t)


def enum_pids():
    k = ctypes.WinDLL("kernel32", use_last_error=True)

    class PE32(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_void_p),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

    k.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k.Process32FirstW.restype = wintypes.BOOL
    k.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PE32)]
    k.Process32NextW.restype = wintypes.BOOL
    k.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PE32)]
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    snap = k.CreateToolhelp32Snapshot(0x2, 0)
    out = []
    if snap in (0, ctypes.c_size_t(-1).value):
        return out
    try:
        e = PE32()
        e.dwSize = ctypes.sizeof(PE32)
        ok = k.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            if "buddy" in e.szExeFile.lower() or "codebuddy" in e.szExeFile.lower():
                out.append((e.th32ProcessID, e.szExeFile))
            ok = k.Process32NextW(snap, ctypes.byref(e))
    finally:
        k.CloseHandle(snap)
    return out


def chunks(k, handle, cap=600 * 1024 * 1024):
    class MBI(ctypes.Structure):
        _fields_ = [("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
                    ("AllocationProtect", wintypes.DWORD), ("PartitionId", wintypes.WORD),
                    ("RegionSize", ctypes.c_size_t), ("State", wintypes.DWORD),
                    ("Protect", wintypes.DWORD), ("Type", wintypes.DWORD)]

    k.VirtualQueryEx.restype = ctypes.c_size_t
    k.VirtualQueryEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(MBI), ctypes.c_size_t]
    k.ReadProcessMemory.restype = wintypes.BOOL
    k.ReadProcessMemory.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                    ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
    addr = 0
    mbi = MBI()
    total = 0
    CHUNK = 4 * 1024 * 1024
    while total < cap:
        if not k.VirtualQueryEx(handle, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)):
            break
        base = mbi.BaseAddress or addr
        size = mbi.RegionSize or 0
        if size <= 0:
            break
        if mbi.State == 0x1000 and mbi.Protect != 0x01 and not (mbi.Protect & 0x100):
            read = 0
            while read < size and total < cap:
                n = min(CHUNK, size - read)
                buf = ctypes.create_string_buffer(n)
                got = ctypes.c_size_t(0)
                if k.ReadProcessMemory(handle, ctypes.c_void_p(base + read), buf, n, ctypes.byref(got)) and got.value:
                    total += got.value
                    yield buf.raw[:got.value]
                    read += got.value
                else:
                    read = size
        nxt = base + size
        if nxt <= addr:
            break
        addr = nxt


def find_key(key_id, E):
    seen = set()
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    for pid, name in enum_pids():
        h = k.OpenProcess(0x0400 | 0x0010, False, pid)
        if not h:
            continue
        try:
            for data in chunks(k, h):
                for m in B64_RE.finditer(data.decode("latin-1", "ignore")):
                    cand = m.group(0)
                    if cand in seen:
                        continue
                    seen.add(cand)
                    try:
                        _, kid = E._derive_at_rest_key(cand)
                        if kid == key_id:
                            return cand
                    except Exception:
                        pass
        except Exception:
            pass
        finally:
            k.CloseHandle(ctypes.c_void_p(h))
    return None


def main():
    import export_rt as E

    # 1. 读登录态文件里的加密信封
    auth_path = None
    for p in E._auth_candidates():
        if os.path.isfile(p):
            auth_path = p
            break
    if not auth_path:
        raise RuntimeError("未找到登录态文件，请确认客户端已登录")
    w("[1/4] 登录态文件：%s" % auth_path)
    with open(auth_path, "r", encoding="utf-8") as f:
        raw = json.load(f).get("auth", {}).get("refreshToken")
    if raw is None:
        raise RuntimeError("登录态中无 refreshToken")
    if isinstance(raw, str):
        tok = raw
        w("[提示] 令牌是明文，直接导出")
    else:
        # 2. 解析 keyId
        env_bytes = base64.b64decode(raw.get("envelope"))
        key_id, nonce, ct, tag = E._parse_suite1_envelope(env_bytes)
        w("[2/4] 信封 keyId=%s，扫 WorkBuddy 进程内存找密钥（几秒）..." % key_id)
        key = os.environ.get("WORKBUDDY_ATREST_KEY")
        if not key:
            key = find_key(key_id, E)
        if not key:
            raise RuntimeError("内存中未找到密钥，请确认客户端已登录且保持打开")
        w("[3/4] 密钥已找到，解密令牌")
        k, _ = E._derive_at_rest_key(key)
        aad = E._build_field_aad(key_id)
        tok = E._aes_gcm_decrypt(k, nonce, ct, aad, tag).decode("utf-8")

    # 3. 显示签发时间（不调 refresh，避免令牌被轮换作废）
    try:
        p = tok.split(".")[1]
        p += "=" * (-len(p) % 4)
        d = json.loads(base64.urlsafe_b64decode(p))
        import datetime
        w("[4/4] 令牌签发时间：%s" % datetime.datetime.fromtimestamp(d.get("iat", 0)).strftime("%Y-%m-%d %H:%M:%S"))
    except Exception:
        pass

    with open(OUT, "w", encoding="utf-8") as f:
        f.write(tok)
    w("=" * 55)
    w("成功！令牌已写入 rt_exported.txt，请把整段内容发给沙箱。")
    w("重要：现在起不要再退出/重登/切换客户端账号，否则令牌会再次作废！")
    w("=" * 55)
    w(tok)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        with open(OUT, "w", encoding="utf-8") as f:
            f.write("ERROR: %s\n\n%s" % (repr(e), traceback.format_exc()))
        w("失败：%s（详情见 rt_exported.txt）" % repr(e))
    finally:
        try:
            input("\n按回车键关闭窗口...")
        except Exception:
            pass
