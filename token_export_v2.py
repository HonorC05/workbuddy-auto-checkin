#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
令牌导出工具 v2（首选）——借助客户端自身的 Electron 官方接口解密，稳定可靠。

与 v1（token_export.py，扫进程内存找密钥）的区别：
  v2 让 WorkBuddy 自己的 Electron 运行时执行一段内联 JS，通过官方
  process._linkedBinding('electron_browser_workbuddy_storage').loggerGet() 取出
  atRestSecretKey，再由本脚本用 wb_engine 的解密逻辑解出 refreshToken。
  不扫内存、不碰运气、不联网、不调用 refresh（避免令牌被轮换作废）。

技术思路致谢：Electron 官方 linkedBinding 解密路径参考自社区项目
  FXmonkey/workbuddy_auto_checkin（该仓库未标注许可证）；本文件为独立重写实现，
  仅采用「客户端自身 Electron 运行时 + 官方 storage 接口」这一通用技术手段。

用法（在你自己的 Windows 电脑上，客户端已登录）：
  把本文件与 export_rt.py / wb_engine.py 放同一目录，双击运行；
  打印的「令牌签发时间」应为新时间，把 rt_exported.txt 内容写回 checkin-rt.json。
可用环境变量覆盖路径：WORKBUDDY_AUTH_FILE（登录态）、WORKBUDDY_EXE（Electron 二进制）。
"""
import os
import sys
import json
import re
import time
import base64
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "rt_exported.txt")
TOKEN_RE = re.compile(r"[A-Za-z0-9._~+/-]+=*")

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# 内联 JS：只负责从官方 storage 接口取 atRestSecretKey（base64/32字节）。
# 解密留在 Python 侧用 wb_engine 完成，避免重复实现加密逻辑。
AUTH_HELPER_JS = r"""
'use strict';
const crypto = require('crypto');
function fail(r) { throw {reason: r}; }
function reply(v) { process.stdout.write(JSON.stringify({version:1, ...v}), () => process.exit(v.ok?0:1)); }
process.stdin.on('data', () => {});
process.stdin.on('end', () => {
  try {
    let storage;
    try { storage = process._linkedBinding('electron_browser_workbuddy_storage'); }
    catch (_) { fail('RUNTIME_UNAVAILABLE'); }
    if (typeof storage.loggerGet !== 'function') fail('RUNTIME_UNAVAILABLE');
    let payload;
    try { payload = JSON.parse(storage.loggerGet()); }
    catch (_) { fail('RUNTIME_UNAVAILABLE'); }
    if (!payload || payload.version !== 1 || typeof payload.atRestSecretKey !== 'string')
      fail('RUNTIME_UNAVAILABLE');
    const secret = Buffer.from(payload.atRestSecretKey, 'base64');
    if (secret.length !== 32 || secret.every(b => b === 0)) fail('RUNTIME_UNAVAILABLE');
    reply({ok: true, atRestSecretKey: payload.atRestSecretKey, electron: process.versions.electron || 'unknown'});
  } catch (e) {
    const allowed = ['RUNTIME_UNAVAILABLE'];
    reply({ok: false, reason: allowed.indexOf(e.reason) >= 0 ? e.reason : 'RUNTIME_UNAVAILABLE'});
  }
});
"""

AUTH_TIMEOUT = 120.0
AUTH_TIMEOUT_SLICE = 45.0


def find_auth_file():
    override = os.environ.get("WORKBUDDY_AUTH_FILE")
    if override:
        return override if os.path.exists(override) else None
    home = os.path.expanduser("~")
    local = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
    xdg_data = os.environ.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share")
    new_auth_dir = os.path.join(home, ".workbuddy", "auth")
    ext = os.path.join("CodeBuddyExtension", "Data", "Public", "auth")
    candidates = [
        # WorkBuddy 5.13.1+ 桌面端新凭据位置（旧路径会保留但不再更新，必须优先新路径）
        os.path.join(new_auth_dir, "workbuddy-desktop.info"),
        # Windows 桌面端旧位置
        os.path.join(local, ext, "workbuddy-desktop.info"),
        os.path.join(local, "WorkBuddyExtension", "Data", "Public", "auth", "workbuddy-desktop.info"),
        os.path.join(local, "workbuddy-desktop.info"),
        # macOS 桌面端
        os.path.join(home, "Library", "Application Support", "workbuddy-desktop.info"),
        os.path.join(home, "Library", "Application Support", "CodeBuddyExtension", "Data", "Public", "auth",
                     "workbuddy-desktop.info"),
        # Linux 桌面端 / CodeBuddy CLI（XDG 数据目录）
        os.path.join(xdg_data, ext, "workbuddy-desktop.info"),
        os.path.join(home, ".config", "workbuddy-desktop.info"),
        # WorkBuddy AI 版 / CodeBuddy CLI
        os.path.join(new_auth_dir, "workbuddy-desktop-ai.info"),
        os.path.join(local, ext, "workbuddy-desktop-ai.info"),
        os.path.join(local, ext, "Tencent-Cloud.coding-copilot.info"),
        os.path.join(xdg_data, ext, "Tencent-Cloud.coding-copilot.info"),
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    return None


def _semver(text):
    return re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,8}){1,3}", text or "")


def app_from_versions(root):
    """新版客户端顶层 WorkBuddy.exe 只是启动壳；真 Electron 在 versions/<ver>/WorkBuddy-app.exe。

    [!] 5.12.1+ 优先读 activation.record（首行 WB-ACTIVATION-1，第 4 行为激活版本号），
    缺失/失效时再按版本号降序回退，避免多版本并存时选到非当前激活版本。
    """
    versions_dir = os.path.join(root, "versions")
    if not os.path.isdir(versions_dir):
        return None
    try:
        with open(os.path.join(root, "activation.record"), "r", encoding="utf-8") as f:
            lines = f.read(4096).splitlines()
        if (len(lines) >= 4 and lines[0] == "WB-ACTIVATION-1"
                and _semver(lines[3].strip())):
            active = os.path.join(versions_dir, lines[3].strip(), "WorkBuddy-app.exe")
            if os.path.isfile(active):
                return active
    except (OSError, UnicodeError):
        pass
    candidates = []
    for name in os.listdir(versions_dir):
        app = os.path.join(versions_dir, name, "WorkBuddy-app.exe")
        if os.path.isfile(app):
            candidates.append((name, app))
    if not candidates:
        return None

    def vkey(item):
        return tuple((1, int(p)) if p.isdigit() else (0, p)
                     for p in re.split(r"[.\-_]", item[0]))

    candidates.sort(key=vkey, reverse=True)
    return candidates[0][1]


def find_runtime():
    override = os.environ.get("WORKBUDDY_EXE")
    if override:
        path = os.path.abspath(override)
        if os.path.isdir(path):
            app = app_from_versions(path)
            if app:
                return app
            shell = os.path.join(path, "WorkBuddy.exe")
            if os.path.isfile(shell):
                return shell
            raise SystemExit("WORKBUDDY_EXE 目录里未找到客户端")
        if os.path.isfile(path):
            if os.path.basename(path).lower() != "workbuddy-app.exe":
                app = app_from_versions(os.path.dirname(path))
                if app:
                    return app
            return path
        raise SystemExit("WORKBUDDY_EXE 指向的文件不存在")

    home = os.path.expanduser("~")
    local = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
    roots = [os.path.join(local, "Programs", "WorkBuddy")]
    for name in ("ProgramFiles", "ProgramFiles(x86)"):
        if os.environ.get(name):
            roots.append(os.path.join(os.environ[name], "WorkBuddy"))
    for drive in ("C:/", "D:/", "E:/"):
        roots.append(os.path.join(drive, "WorkBuddy"))
    for root in roots:
        app = app_from_versions(root)
        if app:
            return os.path.abspath(app)
    for root in roots:
        shell = os.path.join(root, "WorkBuddy.exe")
        if os.path.isfile(shell):
            return os.path.abspath(shell)
    raise SystemExit("未找到 WorkBuddy 客户端，请设置 WORKBUDDY_EXE 指向安装目录")


def get_at_rest_key(exe):
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("NODE_", "ELECTRON_", "WORKBUDDY_"))}
    env["ELECTRON_RUN_AS_NODE"] = "1"
    proc = subprocess.Popen(
        [exe, "-e", AUTH_HELPER_JS],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=env, shell=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    deadline = time.monotonic() + AUTH_TIMEOUT
    wait = min(AUTH_TIMEOUT_SLICE, AUTH_TIMEOUT)
    sent = False
    while True:
        try:
            out, err = proc.communicate(None if sent else b"{}", timeout=wait)
            break
        except subprocess.TimeoutExpired:
            sent = True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                proc.communicate()
                raise SystemExit("解密助手启动超时（总时限 %.0f 秒）" % AUTH_TIMEOUT)
            wait = max(min(wait * 2, remaining), 0.5)
            print("解密助手仍在启动，继续等待（剩余 %.0f 秒）…" % remaining)
    text = out.decode("utf-8", "replace")
    reply = None
    # 启动壳可能先往 stdout 打 activation-log 前缀行；从末尾逐行找我们的 JSON 回执
    for line in reversed(text.splitlines()):
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("version") == 1:
            reply = obj
            break
    if reply is None:
        if "activation-log" in text:
            raise SystemExit("选到的是新版客户端启动壳，无法执行内联 JS；"
                             "请让 WORKBUDDY_EXE 指向 versions/<版本>/WorkBuddy-app.exe")
        raise SystemExit("解密助手返回无效结果")
    if reply.get("ok") is not True:
        raise SystemExit("取密钥失败：" + str(reply.get("reason", "UNKNOWN")))
    return reply["atRestSecretKey"]


def main():
    import wb_engine as E

    auth_file = find_auth_file()
    if not auth_file:
        raise SystemExit("未找到登录态文件，请确认客户端已登录（或设置 WORKBUDDY_AUTH_FILE）")
    print("[1/4] 登录态文件：%s" % auth_file)
    # 客户端刷新令牌时会短暂独占凭据文件（Windows PermissionError），等 2 秒重试
    session = None
    for _i in range(3):
        try:
            with open(auth_file, "r", encoding="utf-8") as f:
                session = json.load(f)
            break
        except PermissionError:
            if _i == 2:
                raise SystemExit("登录态文件被客户端占用，无法读取（请稍后重试）")
            time.sleep(2.0)
    raw = (session.get("auth") or {}).get("refreshToken")
    if raw is None:
        raise SystemExit("登录态中无 refreshToken")
    if isinstance(raw, str):
        token = raw
        print("[提示] 令牌是明文，直接导出")
    else:
        exe = find_runtime()
        print("[2/4] 用客户端 Electron 取密钥：%s" % exe)
        at_rest_key = get_at_rest_key(exe)
        env_bytes = base64.b64decode(raw.get("envelope"))
        key_id, nonce, ct, tag = E._parse_suite1_envelope(env_bytes)
        _, kid = E._derive_at_rest_key(at_rest_key)
        if kid != key_id:
            raise SystemExit("密钥与信封 keyId 不匹配（客户端可能已更新登录态）")
        print("[3/4] 密钥匹配，解密令牌")
        key, _ = E._derive_at_rest_key(at_rest_key)
        aad = E._build_field_aad(key_id)
        token = E._aes_gcm_decrypt(key, nonce, ct, aad, tag).decode("utf-8")

    if not (isinstance(token, str) and TOKEN_RE.fullmatch(token)):
        raise SystemExit("令牌格式异常")
    try:
        p = token.split(".")[1]
        p += "=" * (-len(p) % 4)
        d = json.loads(base64.urlsafe_b64decode(p))
        print("[4/4] 令牌签发时间：%s" % time.strftime(
            "%Y-%m-%d %H:%M:%S", time.localtime(d.get("iat", 0))))
    except Exception:
        pass

    with open(OUT, "w", encoding="utf-8") as f:
        f.write(token)
    print("=" * 55)
    print("成功！令牌已写入 rt_exported.txt，请把整段内容发给维护者。")
    print("重要：现在起不要再退出/重登/切换客户端账号，否则令牌会再次作废！")
    print("=" * 55)
    print(token)


if __name__ == "__main__":
    try:
        main()
    except SystemExit as e:
        print("失败：%s" % e)
    except Exception as e:
        print("失败：%s" % e)
    try:
        input("\n按回车键关闭窗口...")
    except Exception:
        pass
