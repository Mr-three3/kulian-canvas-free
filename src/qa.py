# -*- coding: utf-8 -*-
"""镜头质检 · 工具层

只干两件纯本地的事，不联网、不花钱：

  1. 找到 ffmpeg，把生成的视频按 10% / 45% / 85% 抽三张图。
     这三个时间点不是随便取的 —— 跟提示词规则引擎里的时间轴
     （establish → develop → settle）对齐，质检看的就是提示词承诺过的那三件事。
  2. 抽帧结果缓存到 media/.qa/<指纹>/，同一个视频不重复解码。
     指纹带 mtime 和文件大小，重生成同名文件会自动换一批帧。

打分（调视觉模型）在 server.py 的 qa_shot() 里，这里刻意不碰网络。

抽帧失败一律抛 QaError 并带人话，绝不静默返回空列表 ——
上层拿到空列表会以为「没发现穿帮」，那比报错更危险。
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys

__all__ = ["QaError", "find_ffmpeg", "probe_duration", "grab", "frames_for",
           "tail_frame", "FRACS", "QA_WIDTH"]

FRACS = (0.10, 0.45, 0.85)      # 建立 / 推进 / 收束
QA_WIDTH = 640                  # 送模型的帧宽，够看人物和道具，不至于把 token 烧光
_JPEG_Q = 3                     # ffmpeg -q:v，2–5 之间画质/体积比较平衡

_NO_WINDOW = 0x08000000 if sys.platform.startswith("win") else 0


class QaError(Exception):
    """质检跑不下去（缺 ffmpeg、文件读不了、时长读不出来）"""


# ---------------------------------------------------------------- 找 ffmpeg
def _here():
    return os.path.dirname(os.path.abspath(__file__))


def _candidates():
    """按可信度排序：显式指定 > 项目自带 > PATH > 常见安装位置"""
    out = []
    env = (os.environ.get("KULIAN_FFMPEG") or "").strip().strip('"')
    if env:
        out.append(env)
    root = os.path.dirname(_here())                      # canvas 的上一级
    for rel in ("tools/bin/ffmpeg.exe", "tools/bin/ffmpeg",
                "tools/ffmpeg/bin/ffmpeg.exe", "bin/ffmpeg.exe"):
        out.append(os.path.join(root, *rel.split("/")))
    w = shutil.which("ffmpeg")
    if w:
        out.append(w)
    if sys.platform.startswith("win"):
        for p in (r"C:\ffmpeg\bin\ffmpeg.exe",
                  r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
                  os.path.expandvars(r"%LOCALAPPDATA%\ffmpeg\bin\ffmpeg.exe")):
            out.append(p)
    else:
        out.extend(["/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/opt/homebrew/bin/ffmpeg"])
    return out


def find_ffmpeg():
    """找到就返回绝对路径，找不到返回空串（不抛，调用方决定怎么说人话）"""
    for p in _candidates():
        try:
            if p and os.path.isfile(p) and os.access(p, os.X_OK):
                return os.path.abspath(p)
        except Exception:
            continue
    return ""


# ---------------------------------------------------------------- 基础调用
def _run(args, timeout=90):
    try:
        p = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=timeout, creationflags=_NO_WINDOW)
        return p.returncode, (p.stdout or b""), (p.stderr or b"")
    except FileNotFoundError:
        raise QaError("找不到 ffmpeg 可执行文件")
    except subprocess.TimeoutExpired:
        raise QaError("ffmpeg 超时（%d 秒还没跑完，视频可能损坏）" % timeout)


def probe_duration(ffmpeg, path):
    """读时长：ffmpeg -i 会把 Duration 打在 stderr 上，不用额外装 ffprobe"""
    code, _out, err = _run([ffmpeg, "-hide_banner", "-i", path], timeout=30)
    text = err.decode("utf-8", "ignore")
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if not m:
        raise QaError("读不出视频时长（可能不是视频文件，或文件已损坏）")
    h, mi, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
    dur = h * 3600 + mi * 60 + s
    if dur <= 0:
        raise QaError("视频时长为 0（文件可能只下载了一部分）")
    return dur


# ---------------------------------------------------------------- 抽帧
def _fingerprint(path):
    st = os.stat(path)
    raw = "%s|%d|%d" % (os.path.basename(path), int(st.st_size), int(st.st_mtime))
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:16]


def grab(ffmpeg, path, out_dir, fracs=FRACS, width=QA_WIDTH):
    """把 path 按比例抽帧写进 out_dir，返回 {ok, dir, frames, duration, error}"""
    if not ffmpeg:
        raise QaError("没装 ffmpeg，抽不了帧。把 ffmpeg.exe 放到 tools/bin 下，"
                      "或用环境变量 KULIAN_FFMPEG 指向它")
    if not os.path.isfile(path):
        raise QaError("视频文件不存在：%s" % os.path.basename(path))
    dur = probe_duration(ffmpeg, path)
    try:
        os.makedirs(out_dir, exist_ok=True)
    except Exception as e:
        raise QaError("建不了抽帧目录：%s" % e)

    frames = []
    for i, f in enumerate(fracs, 1):
        t = max(0.0, min(dur - 0.15, dur * float(f)))
        out = os.path.join(out_dir, "f%d.jpg" % i)
        if os.path.isfile(out) and os.path.getsize(out) > 1024:
            frames.append(out)          # 已经抽过，直接用
            continue
        args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                "-ss", "%.3f" % t, "-i", path,
                "-frames:v", "1", "-vf", "scale=%d:-2" % width,
                "-q:v", str(_JPEG_Q), out]
        code, _o, err = _run(args)
        if code != 0 or not os.path.isfile(out) or os.path.getsize(out) <= 1024:
            msg = err.decode("utf-8", "ignore").strip().splitlines()
            raise QaError("第 %d 帧（%.2fs）抽不出来%s" %
                          (i, t, ("：" + msg[-1][:120]) if msg else ""))
        frames.append(out)

    try:
        with open(os.path.join(out_dir, "meta.json"), "w", encoding="utf-8") as f:
            json.dump({"duration": round(dur, 3), "frames": [os.path.basename(x) for x in frames],
                       "fracs": list(fracs), "width": width}, f)
    except Exception:
        pass
    return {"ok": True, "dir": out_dir, "frames": frames, "duration": dur, "error": ""}


def frames_for(media_dir, name, fracs=FRACS):
    """素材名（video.mp4 / /media/video.mp4）→ 抽好的帧列表，带缓存"""
    rel = str(name or "").replace("\\", "/").strip()
    if rel.startswith("/media/"):
        rel = rel[7:]
    rel = os.path.basename(rel)
    if not rel:
        raise QaError("这个节点还没有视频")
    path = os.path.join(media_dir, rel)
    ffmpeg = find_ffmpeg()
    out_dir = os.path.join(media_dir, ".qa", _fingerprint(path)) if os.path.isfile(path) else ""
    if not out_dir:
        raise QaError("视频文件不存在：%s" % rel)
    return grab(ffmpeg, path, out_dir, fracs=fracs)


# ---------------------------------------------------------------- 尾帧
def tail_frame(media_dir, name, width=1024):
    """抽出视频的最后一帧，存成一张 jpg，返回文件名（不是完整路径）。

    用途：上一镜的尾帧喂给下一镜当首帧参考，镜头之间才接得上。
    存回 media/ 根目录，命名带源视频名，重新生成同名视频时会另起新名，
    不会把上一版尾帧留在那儿冒充新的。
    """
    rel = str(name or "").replace("\\", "/").strip()
    if rel.startswith("/media/"):
        rel = rel[7:]
    rel = os.path.basename(rel)
    if not rel:
        raise QaError("这个节点还没有视频")
    path = os.path.join(media_dir, rel)
    if not os.path.isfile(path):
        raise QaError("视频文件不存在：%s" % rel)
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise QaError("没装 ffmpeg，抽不了尾帧")
    try:
        dur = probe_duration(ffmpeg, path)
    except QaError:
        dur = 0.0
    base, ext = os.path.splitext(rel)
    # 视频每多一版就多一个后缀，尾帧名跟着带上，免得互相覆盖
    stem = base + "_尾帧"
    out = os.path.join(media_dir, stem + ".jpg")
    t = max(0.0, dur - 0.12) if dur > 0 else 0.0
    args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-ss", "%.3f" % t, "-i", path,
            "-frames:v", "1", "-vf", "scale=%d:-2" % width,
            "-q:v", str(_JPEG_Q), out]
    code, _o, err = _run(args)
    if code != 0 or not os.path.isfile(out) or os.path.getsize(out) <= 1024:
        msg = err.decode("utf-8", "ignore").strip().splitlines()
        raise QaError("尾帧抽不出来%s" % (("：" + msg[-1][:120]) if msg else ""))
    return os.path.basename(out)
