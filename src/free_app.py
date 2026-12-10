#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""酷联画布免费版 · 启动入口（PyInstaller 打包用）

和正式版的区别：
  1. 没有登录、没有授权码，双击就进画布。
  2. 没有自动成片 / 视频复刻 / Agent / WorkBuddy —— 服务端已按 KL_EDITION=free 封口。
  3. 服务与窗口在同一个进程里；窗口关掉，服务一起退出。

数据位置：exe 旁边的 data 与 media 文件夹。
"""
import io
import json
import os
import socket
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request

FROZEN = getattr(sys, "frozen", False)
BUNDLE = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))) if FROZEN \
    else os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(os.path.abspath(sys.executable)) if FROZEN \
    else os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(APP, "data")
MEDIA = os.path.join(APP, "media")
INST = os.path.join(DATA, "instance.json")
PROF = os.path.join(os.environ.get("LOCALAPPDATA") or APP, "KulianCanvasFree", "窗口缓存")
LOG = os.path.join(os.environ.get("LOCALAPPDATA") or APP, "KulianCanvasFree", "免费版.log")

PREFERRED_PORT = 8790
PORT_SPAN = 8                     # 8790..8798 挨个试，都被占就交给系统分配
_port = 0


def log(msg):
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write("%s  %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def fail(msg, offer_log=True):
    """出错时用系统对话框说人话：用户看不懂 traceback，但看得懂「日志在哪」。"""
    log(msg)
    try:
        import ctypes
        flags = 0x10 | (0x04 if offer_log else 0)     # ICONERROR | YESNO
        r = ctypes.windll.user32.MessageBoxW(
            0, msg + ("\n\n要打开日志看看原因吗？" if offer_log else ""),
            "酷联画布免费版", flags)
        if offer_log and r == 6:                       # 6 = 是
            try:
                os.startfile(LOG)                      # noqa: S606  (Windows 专用)
            except Exception:
                pass
    except Exception:
        try:
            print(msg, file=sys.stderr)
        except Exception:
            pass


def identity(port, timeout=1.0):
    """这个端口上跑的是不是本程序（按数据目录认，不按源码目录 —— 冻结后源码在临时目录）。"""
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/identity" % port,
                                    timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8"))
        data = os.path.normcase(os.path.abspath(d.get("data") or ""))
        return d if data == os.path.normcase(os.path.abspath(DATA)) else None
    except Exception:
        return None


def read_instance():
    try:
        with open(INST, "r", encoding="utf-8") as f:
            d = json.load(f)
        p = int(d.get("port") or 0)
        return p if p > 0 else None
    except Exception:
        return None


def write_instance(port):
    try:
        os.makedirs(DATA, exist_ok=True)
        with open(INST, "w", encoding="utf-8") as f:
            json.dump({"port": port, "at": int(time.time())}, f)
    except Exception:
        pass


def free_port():
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def port_free(port):
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def pick_port():
    """先试 8790，被占就顺着往上挪，一圈都不行才让系统随机给一个。

    不写死端口的原因：用户机器上可能已经跑着正式版（8765）、别的开发服务，
    或者上一次的进程还没退干净 —— 端口被占时如果直接报错，用户只会看到
    「双击没反应」，根本不知道怎么救。
    """
    for i in range(PORT_SPAN):
        p = PREFERRED_PORT + i
        if port_free(p):
            return p, []
    return free_port(), ["%d-%d 全被占用" % (PREFERRED_PORT, PREFERRED_PORT + PORT_SPAN - 1)]


def find_browser():
    for p in (
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
    ):
        if p and os.path.isfile(p):
            return p
    return None


def open_window(url, w=1480, h=940):
    exe = find_browser()
    if not exe:
        import webbrowser
        webbrowser.open(url)
        return None
    os.makedirs(PROF, exist_ok=True)
    import subprocess
    flags = 0x08000000 if os.name == "nt" else 0      # CREATE_NO_WINDOW
    return subprocess.Popen([
        exe, "--app=" + url, "--user-data-dir=" + PROF,
        "--window-size=%d,%d" % (w, h), "--window-position=120,60",
        "--no-first-run", "--no-default-browser-check",
        "--disable-features=Translate,msEdgeSplitScreen", "--disable-sync",
    ], close_fds=True, creationflags=flags)


def start_server():
    """在同一进程里把画布服务跑起来，返回端口。失败返回 0（原因写进日志）。"""
    global _port
    os.makedirs(DATA, exist_ok=True)
    os.makedirs(MEDIA, exist_ok=True)
    _port, notes = pick_port()
    if notes:
        log("端口说明：%s，改用系统分配的 %d" % ("；".join(notes), _port))

    os.environ["KL_EDITION"] = "free"
    os.environ["KL_BUNDLE_DIR"] = BUNDLE
    sys.argv = ["server.py", "--port", str(_port),
                "--data", DATA, "--media", MEDIA,
                "--no-auth", "--no-queue", "--no-qa"]
    import server as srv
    srv.HERE = BUNDLE                     # 静态资源钉在 bundle 上

    def run():
        # 线程里的异常不会冒到主线程，不接住的话表现就是「窗口没开，日志也是空的」
        try:
            srv.main()
        except Exception:
            log("服务线程异常：\n" + traceback.format_exc())

    t = threading.Thread(target=run, name="canvas-server", daemon=True)
    t.start()
    for _ in range(120):
        if identity(_port, 0.5):
            return _port
        if not t.is_alive():
            log("服务线程已退出，端口 %d 没能起来" % _port)
            return 0
        time.sleep(0.25)
    log("等待服务就绪超时（端口 %d）" % _port)
    return 0


def main():
    if sys.stdout is None:
        sys.stdout = io.StringIO()
    if sys.stderr is None:
        sys.stderr = io.StringIO()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    log("免费版启动 frozen=%s app=%s" % (FROZEN, APP))

    # 已经开着（上一次窗口没关干净）：直接开窗接上去，不再起第二个服务
    port = read_instance()
    if port and identity(port):
        log("复用已在运行的服务 :%d" % port)
        win = open_window("http://127.0.0.1:%d/" % port)
        if win is None:
            while True:
                time.sleep(1)
        try:
            win.wait()
        except KeyboardInterrupt:
            pass
        return

    port = start_server()
    if not port:
        fail("画布服务没能启动。\n\n"
             "常见原因：\n"
             "  1. 8790-8798 端口都被占用（别的程序占着）\n"
             "  2. 杀毒软件拦住了本程序的本地网络\n"
             "  3. 安装目录没有写入权限（比如放在 C:\\Program Files 下）\n\n"
             "建议先把程序整个文件夹挪到桌面或 D 盘再双击。\n\n"
             "日志：" + LOG, offer_log=True)
        return
    write_instance(port)
    log("服务就绪 :%d，数据目录 %s" % (port, DATA))

    url = "http://127.0.0.1:%d/" % port
    if os.environ.get("KL_NO_WINDOW"):
        log("自检模式：canvas=%d" % port)
        while True:
            time.sleep(1)

    win = open_window(url)
    if win is None:
        import webbrowser
        webbrowser.open(url)
    try:
        if win:
            time.sleep(1.2)
            if win.poll() is not None:      # 浏览器进程瞬间退出（--app 被复用到已有实例）
                while True:
                    time.sleep(1)
            win.wait()
        else:
            while True:
                time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        log("免费版退出")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        fail("启动失败：\n\n%s" % traceback.format_exc(limit=3))
