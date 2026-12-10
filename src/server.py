#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
无限画布 · 服务端（零依赖，Python 标准库）

职责
  1. 托管前端静态文件
  2. 上传：把图片/视频/音频原文件落到 canvas/media/
  3. 媒体分发：支持 HTTP Range（视频/音频可拖动进度条）
  4. 画板持久化：节点与视图存 canvas/data/board.json（不依赖浏览器存储）
  5. 视频生成代理（可选，接口禁用时前端会显示错误，不影响画布使用）

启动  python server.py [--port 8765]
"""

import argparse
import base64
import copy
import glob
import hashlib
import json
import mimetypes
import os
import re
import shutil
import random
import subprocess
import sys
import tempfile
import zipfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import vendors                      # 视频/图片接口适配层：换厂商只改它，不碰业务代码
import jobs as jobq                 # 服务端任务队列：排队、并发、重试、断点续跑
import qa as qamod                  # 镜头质检：ffmpeg 抽帧 + 缓存（不联网）
import scriptio                     # 剧本文件（docx/txt/fdx…）读成纯文本
import assets                       # 资产命名规范 + 剧本清点 + 生图提示词
import canvas_ops                   # 画布级原子操作（ops）：Agent 改画布只走这一层
try:
    import accounts as accounts_mod    # 本机账户 / 会话 / 授权门（免费版不带：装了才用）
except Exception:
    accounts_mod = None
import chat_store                   # Agent 对话历史：按画板存 data/chats/<bid>.json
import rc as rcmod                  # 视频复刻：参考视频 → 镜头表 → 复用成片排产（依赖在 main 里 bind）
from urllib.parse import urlparse, parse_qs, unquote, quote

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
ENV_FILE = os.environ.get("CANVAS_ENV") or os.path.join(ROOT, "minimax-h3", ".env")
GEN_OUT = os.path.join(ROOT, "minimax-h3", "output")

MEDIA_DIR = os.path.join(HERE, "media")
DATA_DIR = os.path.join(HERE, "data")
BOARD_FILE = os.path.join(DATA_DIR, "board.json")    # 老的单画板文件，首次启动时迁移
GEN_LOG = os.path.join(DATA_DIR, "gen_log.json")     # 记录哪些文件是生成出来的
BOARDS_DIR = os.path.join(DATA_DIR, "boards")        # 多画板：一块画板一个 json
BOARDS_INDEX = os.path.join(DATA_DIR, "boards.json") # 画板清单 + 当前选中
BOARD_HIST_DIR = os.path.join(DATA_DIR, "board_hist")# 画板每次存盘前的旧版本，出事能回滚
BOARD_HIST_KEEP = 16                                 # 每块画板留最近 16 个版本
FP_CACHE = os.path.join(DATA_DIR, "fingerprint.json")# 素材内容指纹，用于上传去重
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")  # 界面上「设置」里填的接口配置
TIERS_FILE = os.path.join(DATA_DIR, "tiers.json")      # 镜头分级的调度策略（哪级走哪条线）
AW_DIR = os.path.join(DATA_DIR, "aw_profiles")        # 自动成片档案：一块画板一份向导进度

MAX_UPLOAD = 512 * 1024 * 1024      # 单文件上限 512MB
MAX_SCRIPT = scriptio.MAX_BYTES     # 剧本文件上限 16MB（一部长片的分场稿也够了）
_save_lock = threading.Lock()

# 登录门的总开关句柄。main() 里按 --data 建好；为 None 时一律放行（老行为）。
ACC = None

# ---------------------------------------------------------------- 免费版边界
# 免费版砍掉四块：自动成片（含跑片队列 / 质检）、视频复刻、Agent、WorkBuddy 派单。
# 前端入口已隐藏，这里再按路径封一次 —— 绕过界面直接打接口也拿不到东西。
EDITION = os.environ.get("KL_EDITION") or "full"
FREE = EDITION == "free"
FREE_BLOCK = (
    "/api/aw",        # 自动成片档案与进度
    "/api/rc",        # 视频复刻
    "/api/chat",      # Agent 对话 / 技能
    "/api/agent",     # Agent 改画布的 ops 通道
    "/api/wb",        # WorkBuddy 派单
    "/api/jobs",      # 跑片队列
    "/api/autorun",   # 一键全自动
    "/api/assets",    # 自动成片的资产清单
    "/api/plan",      # 自动成片的排产
    "/api/split",     # 剧本拆镜
    "/api/script",    # 剧本上传
    "/api/qa",        # 镜头质检
    "/api/tiers",     # 镜头分级调度
)


def free_blocked(p):
    """免费版里这些前缀一律不开。"""
    if not FREE or not p:
        return False
    for b in FREE_BLOCK:
        if p == b or p.startswith(b + "/"):
            return True
    return False


# ---------------------------------------------------------------- 素材库
GEN_NAME_RE = re.compile(r"_\d{8}_\d{6}_[0-9a-z]{4,6}\.(?:mp4|png|jpg|jpeg|webp|mp3|wav|m4a)$", re.I)


def media_kind(name):
    ext = os.path.splitext(name)[1].lower()
    if ext in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"):
        return "image"
    if ext in (".mp4", ".mov", ".webm", ".mkv"):
        return "video"
    if ext in (".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"):
        return "audio"
    return ""


def mp4_duration(path):
    """从 mvhd box 里读时长（秒），不求外部依赖。"""
    try:
        def read_box(f, pos, end):
            while pos < end:
                f.seek(pos)
                head = f.read(8)
                if len(head) < 8:
                    return None
                size = int.from_bytes(head[:4], "big")
                typ = head[4:8]
                if size == 1:
                    size = int.from_bytes(f.read(8), "big")
                    body = pos + 16
                else:
                    body = pos + 8
                if size < 8:
                    return None
                if typ == b"moov":
                    return read_box(f, body, min(end, pos + size))
                if typ == b"mvhd":
                    f.seek(body)
                    ver = f.read(1)[0]
                    if ver == 1:
                        f.read(19)
                        scale = int.from_bytes(f.read(4), "big")
                        dur = int.from_bytes(f.read(8), "big")
                    else:
                        f.read(11)
                        scale = int.from_bytes(f.read(4), "big")
                        dur = int.from_bytes(f.read(4), "big")
                    return (dur / scale) if scale else 0
                pos += size
            return None

        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            return round(read_box(f, 0, size) or 0, 2)
    except Exception:
        return 0


def _fix_img_ext(name):
    """有些站 Content-Type 报 png、实际给的是 jpg。按文件头把扩展名纠回来，
    否则 ffmpeg / 剪辑软件按后缀判断格式时会踩坑。"""
    if not name:
        return name
    path = os.path.join(MEDIA_DIR, name)
    try:
        with open(path, "rb") as f:
            head = f.read(12)
    except Exception:
        return name
    if head[:3] == b"\xff\xd8\xff":
        real = ".jpg"
    elif head[:8] == b"\x89PNG\r\n\x1a\n":
        real = ".png"
    elif head[:4] == b"GIF8":
        real = ".gif"
    elif head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        real = ".webp"
    else:
        return name
    if real == os.path.splitext(name)[1].lower():
        return name
    new = os.path.splitext(name)[0] + real
    try:
        os.replace(path, os.path.join(MEDIA_DIR, new))
    except Exception:
        return name
    return new


def log_gen(name):
    """把「这是生成出来的文件」记一笔，素材库按这个分「生成历史 / 我上传的」。"""
    if not name:
        return
    try:
        names = []
        if os.path.isfile(GEN_LOG):
            with open(GEN_LOG, "r", encoding="utf-8") as f:
                names = json.load(f) or []
        if name not in names:
            names.append(name)
            with open(GEN_LOG, "w", encoding="utf-8") as f:
                json.dump(names, f, ensure_ascii=False)
    except Exception:
        pass


def _media_refs(names):
    """哪些画板节点在引用这些文件：删/改名之前先算清楚，改完要对得上。"""
    hit = {n: [] for n in names}
    try:
        bids = [b.get("id") for b in (_read_index().get("boards") or []) if b.get("id")]
    except Exception:
        bids = []
    boards = {}
    for bid in bids:
        try:
            d = load_board(bid)
        except Exception:
            continue
        for nd in (d.get("nodes") or []):
            if not isinstance(nd, dict):
                continue
            src = str(nd.get("src") or "")
            if not src:
                continue
            fn = src.split("?")[0].rstrip("/").split("/")[-1]
            fn = unquote(fn)
            if fn in hit:
                hit[fn].append(bid)
                boards.setdefault(bid, d)
    return hit, boards


def _auto_title(v):
    """名字像系统自动生成的吗（带时间戳哈希 / 是文件名 / 没有中文）。"""
    t = str(v or "").strip()
    if not t:
        return True
    if re.search(r"_[0-9]{8}_[0-9]{6}_[0-9a-f]{5}", t):
        return True
    if re.search(r"[.](mp4|mov|webm|m4v|png|jpe?g|webp|gif|bmp)$", t, re.I):
        return True
    return not re.search("[一-鿿]", t)


def keep_titles(old, new_nodes):
    """老页面自动存盘时，别用自动名把服务端整理过的中文标题盖回去。"""
    if not isinstance(old, dict):
        return
    prev = {}
    for n in (old.get("nodes") or []):
        if isinstance(n, dict):
            prev[str(n.get("id"))] = str(n.get("name") or "")
    for n in (new_nodes or []):
        if not isinstance(n, dict) or n.get("type") != "gen":
            continue
        cur = str(n.get("name") or "")
        was = prev.get(str(n.get("id"))) or ""
        if was and re.search("[一-鿿]", was) and _auto_title(cur):
            n["name"] = was


def library_delete(names):
    """删素材：连引用一起收拾干净（节点上的 src 清空，不留半截地址）。"""
    hit, boards = _media_refs(names)
    deleted, missing, cleared = [], [], 0
    for nm in names:
        p1 = os.path.join(MEDIA_DIR, nm)
        if not os.path.isfile(p1):
            missing.append(nm)
            continue
        try:
            os.remove(p1)
            deleted.append(nm)
        except Exception:
            missing.append(nm)
    for bid, d in boards.items():
        dirty = False
        for nd in (d.get("nodes") or []):
            src = str(nd.get("src") or "")
            fn = unquote(src.split("?")[0].rstrip("/").split("/")[-1]) if src else ""
            if fn in deleted:
                nd["src"] = ""
                nd.pop("cands", None)
                cleared += 1
                dirty = True
        if dirty:
            try:
                save_board(d, bid)
            except Exception:
                pass
    return {"ok": True, "deleted": deleted, "missing": missing, "clearedNodes": cleared}


def _safe_title(name, ext):
    """把节点名清成合法文件名：只留字母数字中文，其余压成下划线。"""
    base = re.sub(r"\W+", "_", str(name or "")).strip("_")
    return (base[:60] or "未命名") + ext


def library_rename(name, to):
    """素材改名：物理文件改名 + 把画板节点、任务记录、远端映射一起重指。"""
    name = os.path.basename(str(name or ""))
    src = os.path.join(MEDIA_DIR, name)
    if not name or not os.path.isfile(src):
        raise ValueError("文件不存在：%s" % name)
    ext = os.path.splitext(name)[1].lower()
    # 传进来的 to 可能带着扩展名（节点名常常是 xxx.mp4），先剥掉再清洗，
    # 否则会变成 xxx_mp4.mp4 这种双扩展名
    to_base = os.path.splitext(str(to or ""))[0] if os.path.splitext(str(to or ""))[1] else str(to or "")
    new = _safe_title(to_base, ext)
    if new == name:
        return {"ok": True, "name": name, "changed": False}
    dst = os.path.join(MEDIA_DIR, new)
    i = 2
    while os.path.exists(dst):
        new = _safe_title(os.path.splitext(new)[0] + "-%d" % i, ext)
        dst = os.path.join(MEDIA_DIR, new)
        i += 1
    os.rename(src, dst)
    # 画板节点
    hit, boards = _media_refs([name])
    touched = 0
    for bid, d in boards.items():
        dirty = False
        for nd in (d.get("nodes") or []):
            s0 = str(nd.get("src") or "")
            fn = unquote(s0.split("?")[0].rstrip("/").split("/")[-1]) if s0 else ""
            if fn == name:
                nd["src"] = "/media/" + quote(new)
                touched += 1
                dirty = True
            for cd in (nd.get("cands") or []):
                if isinstance(cd, dict):
                    cs = str(cd.get("src") or "")
                    if unquote(cs.rstrip("/").split("/")[-1]) == name:
                        cd["src"] = "/media/" + quote(new)
                        touched += 1
                        dirty = True
        if dirty:
            try:
                save_board(d, bid)
            except Exception:
                pass
    # 队列记录
    try:
        if SCHED:
            for j in SCHED.list(None, limit=500):
                if j.get("local") == name:
                    SCHED._patch(j.get("id"), local=new)   # 内部接口，仅同一模块内使用
    except Exception:
        pass
    # 远端映射（hash → 文件名）
    try:
        if isinstance(_remote_map, dict):
            for k, v in list(_remote_map.items()):
                if v == name:
                    _remote_map[k] = new
            _remote_save()
    except Exception:
        pass
    return {"ok": True, "name": new, "from": name, "changed": True, "refs": touched}


def media_meta(name):
    path = os.path.join(MEDIA_DIR, name)
    try:
        st = os.stat(path)
    except OSError:
        return None
    kind = media_kind(name)
    if not kind:
        return None
    item = {
        "name": name,
        "url": "/media/" + quote(name),
        "download": "/download/" + quote(name),
        "type": kind,
        "size": st.st_size,
        "mtime": int(st.st_mtime),
        "date": time.strftime("%Y-%m-%d", time.localtime(st.st_mtime)),
        "gen": False,          # 由 /api/library 按生成账本与画板反推
        "dur": 0,
    }
    if kind == "video":
        item["dur"] = mp4_duration(path)
    return item


# ---------------------------------------------------------------- 配置
def load_env(path=ENV_FILE):
    cfg = {"H3_BASE_URL": "", "H3_API_KEY": "", "H3_MODEL": ""}
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip().strip('"').strip("'")
    # 界面上「设置 → 接口」存的配置，优先级高于 .env（改完即时生效，不用重启）
    try:
        if os.path.isfile(SETTINGS_FILE):
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                s = json.load(f) or {}
            for k in ("H3_BASE_URL", "H3_API_KEY", "H3_MODEL"):
                v = s.get(k)
                if isinstance(v, str) and v.strip():
                    cfg[k] = v.strip()
    except Exception:
        pass
    for k in list(cfg):
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    cfg["H3_BASE_URL"] = (cfg.get("H3_BASE_URL") or "").rstrip("/")
    return cfg


CFG = load_env()


def save_settings(patch):
    """合并写入 data/settings.json，并立即刷新内存里的 CFG。"""
    cur = {}
    try:
        if os.path.isfile(SETTINGS_FILE):
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                cur = json.load(f) or {}
    except Exception:
        cur = {}
    for k in ("H3_BASE_URL", "H3_API_KEY", "H3_MODEL"):
        if k in patch and isinstance(patch[k], str):
            cur[k] = patch[k].strip()
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = SETTINGS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False, indent=2)
    os.replace(tmp, SETTINGS_FILE)
    CFG.clear()
    CFG.update(load_env())
    apply_providers()          # 旧接口改完，默认视频模型仍然优先
    return CFG


def settings_public():
    """给前端看的配置：Key 只回传掩码，不回传明文。"""
    key = CFG.get("H3_API_KEY") or ""
    masked = ""
    if key:
        masked = key[:4] + "•" * 8 + key[-4:] if len(key) > 12 else "•" * len(key)
    return {
        "H3_BASE_URL": CFG.get("H3_BASE_URL", ""),
        "H3_MODEL": CFG.get("H3_MODEL", ""),
        "has_key": bool(key),
        "key_mask": masked,
        "env_file": ENV_FILE,
        "settings_file": SETTINGS_FILE,
    }


# ---------------------------------------------------------------- 多模型接口
# 三类：图片生成 / 视频生成 / 文本模型。每类可以放任意多条，随便增删，
# 同类型里挑一条当「默认」，生成时就先用它。
PROVIDERS_FILE = os.path.join(DATA_DIR, "providers.json")

KINDS = ("image", "video", "agent")
KIND_LABEL = {"image": "图片生成", "video": "视频生成", "agent": "文本模型"}
KIND_HINT = {
    "image": "文生图、图生图；出图卡和视频首帧都靠它",
    "video": "文生视频、图生视频，一张卡一次调用",
    "agent": "可选：提示词润色、文本处理，暂时用不到可以先不配",
}

# 协议族：真正决定「请求怎么发、响应怎么读」的是 vendors.py 里的适配器。
# 这里只做展示与校验 —— 加一家新厂商只用在 vendors.py 加一个类，列表自动长出来。
PROTO_LABEL = {p["k"]: p["label"] for p in vendors.describe()}
PROTO_LABEL["openai"] = "OpenAI 兼容（文本 / 图片）"
PROTO_KINDS = {p["k"]: list(p["kinds"]) for p in vendors.describe()}
PROTO_KINDS["openai"] = ["image", "agent"]
WIRED = {(kind, p["k"]) for p in vendors.describe() for kind in p["kinds"]}
WIRED |= {("image", "openai"), ("agent", "openai")}

PRESETS = [
    # ---- 图片 ----
    {"id": "ark-seedream", "kind": "image", "name": "即梦 Seedream", "vendor": "火山方舟", "proto": "ark",
     "base": "https://ark.cn-beijing.volces.com/api/v3",
     "models": ["doubao-seedream-4-0-250828", "doubao-seedream-3-0-t2i-250415"]},
    {"id": "token01-seedream", "kind": "image", "name": "豆比特", "vendor": "豆比特 token01", "proto": "openai",
     "base": "https://www.token01.net/v1",
     "models": ["Doubao-Seedream-5.0-pro"],
     "cfg": {"path": "/images/generations",
             "size_force": {"1K": "1K", "1.5K": "1.5K", "2K": "2K"},
             "ref_field": "image",
             "body_extra": {"watermark": False, "output_format": "png"}}},
    {"id": "dashscope-wanx", "kind": "image", "name": "通义万相", "vendor": "阿里云", "proto": "dashscope",
     "base": "https://dashscope.aliyuncs.com/api/v1", "models": ["wanx2.1-t2i-turbo", "wanx2.1-t2i-plus"]},
    {"id": "openai-image", "kind": "image", "name": "GPT Image", "vendor": "OpenAI", "proto": "openai",
     "base": "https://api.openai.com/v1", "models": ["gpt-image-1"]},
    {"id": "silicon-image", "kind": "image", "name": "硅基流动", "vendor": "SiliconFlow", "proto": "openai",
     "base": "https://api.siliconflow.cn/v1",
     "models": ["Kwai-Kolors/Kolors", "black-forest-labs/FLUX.1-schnell"]},
    {"id": "zhipu-image", "kind": "image", "name": "智谱 CogView", "vendor": "智谱", "proto": "openai",
     "base": "https://open.bigmodel.cn/api/paas/v4", "models": ["cogview-4", "cogview-3-flash"]},
    {"id": "minimax-image", "kind": "image", "name": "MiniMax 图像", "vendor": "MiniMax", "proto": "minimax",
     "base": "https://api.minimax.chat/v1", "models": ["image-01"]},
    {"id": "mk-tt-image", "kind": "image", "name": "漫客AI", "vendor": "漫客AI", "proto": "custom",
     "base": "https://api.lk888.ai", "models": ["tt-image-2.6"],
     "cfg": {"submit": {"method": "POST", "path": "/v1/media/generate",
                        "body": {"model": "{model}", "prompt": "{prompt}",
                                 "params": {"version": "flare", "output_format": "png",
                                            "background": "auto", "quality": "auto",
                                            "complexity": "medium", "aspect_ratio": "{ratio}",
                                            "resolution": "{quality}"}},
                        "task_id": "data.task_id"},
             "poll": {"method": "GET", "path": "/v1/media/status?task_id={task_id_raw}",
                      "status": "state", "success": ["success"], "failure": ["failed"],
                      "queued": ["pending"], "progress": "progress", "error_text": "error",
                      "url": ["result_url"]},
             "probe": {"path": "/v1/models"}}},
    # ---- 视频 ----
    {"id": "relay-video", "kind": "video", "name": "中转站视频", "vendor": "任意中转站", "proto": "relay",
     "base": "https://www.token01.net/v1", "models": ["MiniMax-H3-Fast", "MiniMax-H3-30s", "HappyWan"]},
    {"id": "token01-video", "kind": "video", "name": "豆比特", "vendor": "豆比特 token01", "proto": "relay",
     "base": "https://www.token01.net/v1",
     "models": ["Doubao-Seedance-2.0-fast", "MiniMax-H3-Fast", "MiniMax-H3-30s", "HappyWan"]},
    {"id": "mk-video", "kind": "video", "name": "漫客AI", "vendor": "漫客AI", "proto": "relay",
     "base": "https://api.lk888.ai/v1", "models": ["Doubao-Seedance-2.0-fast"]},
    {"id": "ark-seedance", "kind": "video", "name": "即梦 Seedance", "vendor": "火山方舟", "proto": "ark",
     "base": "https://ark.cn-beijing.volces.com/api/v3",
     "models": ["doubao-seedance-1-0-pro-250528", "doubao-seedance-1-0-lite-t2v-250428"]},
    {"id": "kling", "kind": "video", "name": "可灵", "vendor": "快手", "proto": "kling",
     "base": "https://api-beijing.klingai.com", "models": ["kling-v2-1", "kling-v1-6"]},
    {"id": "dashscope-video", "kind": "video", "name": "通义万相视频", "vendor": "阿里云", "proto": "dashscope",
     "base": "https://dashscope.aliyuncs.com/api/v1", "models": ["wan2.1-t2v-turbo", "wan2.2-i2v-flash"]},
    {"id": "minimax-video", "kind": "video", "name": "MiniMax 海螺", "vendor": "MiniMax", "proto": "minimax",
     "base": "https://api.minimax.chat/v1", "models": ["MiniMax-Hailuo-02"]},
    {"id": "runway", "kind": "video", "name": "Runway", "vendor": "Runway", "proto": "custom",
     "base": "https://api.dev.runwayml.com/v1", "models": ["gen4_turbo"],
     "cfg": {"submit": {"method": "POST", "path": "/text_to_video",
                        "headers": {"X-Runway-Version": "2024-11-06"},
                        "body": {"model": "{model}", "promptText": "{prompt}",
                                 "duration": "{duration}", "ratio": "{ratio}"},
                        "task_id": "id"},
             "poll": {"path": "/tasks/{task_id}", "status": "status",
                      "success": ["SUCCEEDED"], "failure": ["FAILED"],
                      "url": ["output.0"]}}},
    {"id": "luma", "kind": "video", "name": "Luma", "vendor": "Luma", "proto": "custom",
     "base": "https://api.lumalabs.ai/dream-machine/v1", "models": ["ray-2"],
     "cfg": {"submit": {"method": "POST", "path": "/generations",
                        "body": {"model": "{model}", "prompt": "{prompt}",
                                 "aspect_ratio": "{ratio}", "duration": "{duration}s"},
                        "task_id": "id"},
             "poll": {"path": "/generations/{task_id}", "status": "state",
                      "success": ["completed"], "failure": ["failed"],
                      "url": ["assets.video"]}}},
    # ---- 文本模型 ----
    {"id": "deepseek", "kind": "agent", "name": "DeepSeek", "vendor": "深度求索", "proto": "openai",
     "base": "https://api.deepseek.com/v1", "models": ["deepseek-chat", "deepseek-reasoner"]},
    {"id": "qwen", "kind": "agent", "name": "通义千问", "vendor": "阿里云", "proto": "openai",
     "base": "https://dashscope.aliyuncs.com/compatible-mode/v1", "models": ["qwen-max", "qwen-plus"]},
    {"id": "doubao", "kind": "agent", "name": "豆包", "vendor": "火山方舟", "proto": "openai",
     "base": "https://ark.cn-beijing.volces.com/api/v3", "models": ["doubao-pro-32k"]},
    {"id": "kimi", "kind": "agent", "name": "Kimi", "vendor": "月之暗面", "proto": "openai",
     "base": "https://api.moonshot.cn/v1", "models": ["moonshot-v1-32k"]},
    {"id": "glm", "kind": "agent", "name": "智谱 GLM", "vendor": "智谱", "proto": "openai",
     "base": "https://open.bigmodel.cn/api/paas/v4", "models": ["glm-4.6", "glm-4-flash"]},
    {"id": "openai", "kind": "agent", "name": "OpenAI", "vendor": "OpenAI", "proto": "openai",
     "base": "https://api.openai.com/v1", "models": ["gpt-4o", "gpt-4o-mini"]},
    {"id": "ollama", "kind": "agent", "name": "Ollama 本地", "vendor": "本地", "proto": "openai",
     "base": "http://127.0.0.1:11434/v1", "models": ["qwen2.5:14b"]},
    {"id": "token01-agent", "kind": "agent", "name": "豆比特", "vendor": "豆比特 token01", "proto": "openai",
     "base": "https://www.token01.net/v1", "models": ["doubao-seed-2-1-pro-260628"]},
    {"id": "mk-agent", "kind": "agent", "name": "漫客AI", "vendor": "漫客AI", "proto": "openai",
     "base": "https://api.lk888.ai/v1", "models": ["gpt-5.5", "claude-opus-4-8", "doubao-seed-2-1-pro-260628"]},
]


def _pmask(k):
    k = k or ""
    if not k:
        return ""
    if len(k) <= 12:
        return "•" * len(k)
    return k[:4] + "•" * 8 + k[-4:]


def _pid(kind):
    salt = "%s|%s|%s" % (kind, time.time(), os.getpid())
    return kind[:1] + "_" + hashlib.md5(salt.encode("utf-8")).hexdigest()[:8]


def _migrate_providers(d):
    """老版本单一接口配置搬家成一条视频记录。

    只在**真有 Key** 时才搬：默认地址一直有值，光看地址会造出一条「没填 Key」的空记录，
    客户看到只会以为软件坏了。没有旧 Key 就什么都不做，让用户在模型页自己加。
    """
    try:
        base = (CFG.get("H3_BASE_URL") or "").strip()
        key = (CFG.get("H3_API_KEY") or "").strip()
        if not key:
            return d
        model = (CFG.get("H3_MODEL") or "").strip() or "MiniMax-H3-Fast"
        it = {"id": "v_relay", "kind": "video", "name": "我的中转站", "vendor": "从旧设置带过来",
              "proto": "relay", "base": base,
              "model": model, "models": [model], "key": key, "enabled": True,
              "builtin": False, "note": "旧版「设置 → 接口」自动迁移"}
        d["items"].append(it)
        d["defaults"]["video"] = it["id"]
    except Exception:
        pass
    return d


def load_providers():
    d = None
    try:
        if os.path.isfile(PROVIDERS_FILE):
            with open(PROVIDERS_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
    except Exception:
        d = None
    fresh = False
    if not isinstance(d, dict) or not isinstance(d.get("items"), list):
        d = {"version": 1, "items": [], "defaults": {}}
        fresh = True
    d.setdefault("defaults", {})
    for it in d["items"]:
        it.setdefault("enabled", True)
        it.setdefault("proto", "openai")
        it.setdefault("models", [it.get("model")] if it.get("model") else [])
        it.setdefault("key", "")
        it.setdefault("cfg", {})        # 自定义协议 / GroupId / 额外请求头都放这儿
    if fresh:
        _migrate_providers(d)
        if os.path.isdir(DATA_DIR) or os.path.isdir(HERE):
            try:
                _write_providers(d)
            except Exception:
                pass
    return d


def _write_providers(d):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = PROVIDERS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, PROVIDERS_FILE)


_PROV = load_providers()


def save_providers(d):
    global _PROV
    _PROV = d
    _write_providers(d)
    apply_providers()
    return _PROV


def apply_providers():
    """把「默认视频模型」映射到老的 CFG —— 生成代码一行不用改，选哪个就用哪个。"""
    try:
        items = {it["id"]: it for it in _PROV["items"]}
        it = items.get(_PROV["defaults"].get("video") or "")
        if it and it.get("enabled", True) and it.get("key"):
            CFG["H3_BASE_URL"] = (it.get("base") or "").rstrip("/")
            CFG["H3_API_KEY"] = it["key"]
            if it.get("model"):
                CFG["H3_MODEL"] = it["model"]
    except Exception:
        pass


# ---------------------------------------------------------------- 剧本 → 镜头表
# 一个镜头就是流水线上的一格：它是后面「出图 → 出视频 → 拼接」唯一的数据源，
# 所以字段必须一次定全，之后每一步只读它、只往资产字段里回填。

SHOT_SIZES = ["远景", "全景", "中景", "近景", "特写"]
SHOT_CAMS = ["固定机位", "缓慢推近", "横向平移", "跟随移动", "轻微上升"]
SHOT_LIGHTS = ["自然光", "侧逆光", "暖色夜景", "冷调晨光", "柔和漫射"]

# 拆镜提示词：把 script-writing-studio「04 分镜」的硬规则蒸馏进画布现有的紧凑 schema。
# 只改措辞、不加字段：摄影机行为锁句运镜 / 情绪拆可见身体变化 / 可执行光影 /
# 双向限制 / 可见状态衔接 / 轴线视线道具连贯 / 景别节奏。
# Seedance 专属的 1900/2000 字符预算、A/B/C 首帧模式、@图N 编号一概不引入（多供应商不适用）。
SPLIT_SYS = (
    "你是资深分镜师。把用户给的剧本拆成可直接投喂视频模型的镜头表。"
    "只输出一个 JSON 对象，不要任何解释文字、不要 markdown 代码块；所有字段值全程中文。"
    "格式：{\"shots\":[{\"no\":1,\"scene\":\"场次名\",\"size\":\"景别\",\"cam\":\"运镜\","
    "\"dur\":5,\"desc\":\"画面内容，只写看得见的东西\",\"dialogue\":\"台词与语气，没有就空串\","
    "\"prio\":\"P0\",\"first_frame\":\"首帧画面提示词，中文，80 字内\","
    "\"prompt\":\"视频提示词，中文，120 字内\"}]}。"
    "【拆镜】一个 beat 一个镜头，时长 4-8 秒；景别从 远景/全景/中景/近景/特写 里选，"
    "避免连续 3 镜同一景别；一级跳（中→近→特）最自然。"
    "【desc 画面】直接写看到的东西，不要「镜头」「画面中」「观众」这类叙事词；"
    "不许直接写「悲伤」「愤怒」「紧张」，要拆成可见的身体变化：眼神、眨眼、嘴部、呼吸、肩颈、手部、身体重心；"
    "强情绪别在第一个瞬间就满格爆发，除非剧本明确要求。"
    "【cam 运镜】写成摄影机行为锁句：机位在哪、离主体多远、多高、朝哪个方向、多快、稳不稳、起止停在哪里；"
    "固定镜头也要写清固定在何处、看向哪里，并写「不推拉、不摇移、禁止无动机变焦」；"
    "禁止「高级跟拍」「固定」「复杂电影感运动」这种空话。"
    "【dialogue 台词】台词只放 dialogue，附语气/音量/语速，绝不塞进 desc；无对白填空串。"
    "【prompt 视频提示词】给视频模型的正式指令，依次写清："
    "① 以运镜动词开头（推近/拉远/横移/环绕/跟随/固定）；"
    "② 人名、场景名与剧本原文一字不改——它们对应资产参考图，改字就对不上；"
    "③ 主体写清可辨识特征（发型发色、服装、体态）+ 具体动作 + 环境与光线氛围；"
    "④ 光影要可执行：写清光源来源、主光方向、亮区暗区、脸哪侧受光、轮廓光能否把主体从背景分离、"
    "色温冷暖与明暗反差；禁止只写「电影感」「高级光影」「氛围感」；"
    "⑤ 限制按需双向写：该保的保（关键道具全程可见、服装发型与参考一致），该禁的禁——"
    "默认禁止字幕/文字/水印、角色看镜头、自动加光源；无人时也禁止额外人物/路人/群演，"
    "有路人时写路人不看镜头、不挡脸、不抢戏；一条只管一件事，AI 默认能做对的不用写；"
    "⑥ 结尾写本镜可被继承的可见状态（如「视线落在桌面血迹上」），不要写「接下一段」这类管理话。"
    "【first_frame 首帧】写第 0 秒的可见状态：人物初始位置与姿态、关键道具、内外侧、光线；别写抽象情绪。"
    "【衔接】相邻镜头延续上一镜的方位与光线，不写转场、不写黑场、不写字幕；"
    "两人对话别跨过两人之间的轴线；A 看画面右侧，B 就从左侧入画并看左侧；"
    "下一镜开头动作是上一镜结尾动作的延续（60-80%），不要跳变；"
    "道具状态（杯中水量、烟头长度、小道具朝向）要与上一镜一致，必要时在限制里写明。"
    "【分级 prio】是调度用的，必须给，判据是这一镜在剧里的重要性，不是画面好不好看："
    "P0 = 关键剧情镜（主线冲突、情绪爆点、主角特写、剧情转折），约占一两成，要出多候选挑最顺滑的；"
    "P1 = 常规叙事镜，过渡与交代；"
    "P2 = 空镜/纯过场/纯环境（没有人、没有关键动作），可以低成本快出。"
)

# 拆镜质量的硬约束（追加在 SPLIT_SYS 后）：针对"切太碎/全4秒/把设定行当镜头"的实测问题。
# 独立成段，方便单独测、也避免在长提示词里被模型忽略。
SPLIT_SYS_EXTRA = (
    "\n\n【镜头数量与合并 · 最重要】你不是在逐句翻译剧本，是在设计镜头。"
    "① 把连续的台词/动作合并成一个完整镜头：同一情境下你来我往的对话可以合成一镜，"
    "不要一句台词一个镜头。② 一个镜头 = 一个可拍的完整动作/情绪节拍，通常覆盖 2-5 句原文。"
"③ 不设固定镜数指标：镜头数由内容决定，只在总时长明显超出剧本标称时长时才合并；"
    "只有真正需要单独拍的关键反应/转折才另起一镜。宁可少而完整，不要多而碎。"
    "③-b 切点只许落在一次机位变化、一次视线转移、一个动作开始之前；同一机位连续对话合成一镜；"
    "动作没演完不许切，也不许为了把时长切匀而挪动切点。"
    "\n【必须过滤的非剧情内容】标题、'类型：/时长：/场景：'等元信息、'人物'表和角色介绍"
    "（如'林晚｜28岁｜...'）、场景时间头（如'场1 内景·办公区·白天（0:00-0:25）'）、"
    "括号里的纯舞台说明——这些都不是镜头，绝不能单独成镜。把它们的信息并入相关镜头的描述即可。"
    "只对真正有人在说/做/反应的剧情动作出镜头。"
    "\n【时长 dur】按镜头的实际内容给 4-10 秒：一句短台词 4-5 秒，一段完整对话 6-8 秒，"
    "关键转折/长动作 8-10 秒。不要所有镜头都用同一个时长。全片时长要跟剧本标注的大致时长接近。"
    "\n【输出完整】必须一次性输出全部镜头，不要中途停下、不要省略、不要写'...'。JSON 要完整闭合。"
)

# ─────────────────────────────────────────────────────────────────────────────
# 精简拆镜提示词（2026-11-17）：上面那套 SPLIT_SYS+EXTRA 约 1800 字，
# 实测这条 Qwen 线路套它拆一本要 45~147 秒、频繁超时退回本地规则——
# 用户看到的"提示词短、全是废片"就是这么来的。改成高密度短指令后实测 18 秒
# 稳定返回合格 10 字段 JSON。时长/H3/参考图的精确定规交给本地 postprocess_shots，
# 不塞给模型边生成边算。
SPLIT_LEAN_SYS = (
    "你是资深短剧分镜师。把剧本拆成镜头表，只输出一个 JSON 对象（无解释、无代码块），"
    "所有字段值用中文。格式："
    "{\"shots\":[{\"no\":1,\"scene\":\"场次\",\"size\":\"景别\",\"cam\":\"运镜\","
    "\"dur\":6,\"desc\":\"可见画面\",\"dialogue\":\"台词+语气(无则空)\","
    "\"prio\":\"P1\",\"first_frame\":\"第0秒可见状态\",\"prompt\":\"视频提示词\"}]}。"
"规则：①镜数由内容决定，用户消息里给的「本块最多 N 镜」只是上限、不是指标；"
    "按内容该几镜就几镜，宁可少而完整，绝不为凑够镜数注水或拆碎；"
    "①-b 切点只许落在三处：一次机位变化、一次视线转移、一个动作开始之前；"
    "同一机位里你来我往的连续对话合成一镜；动作没演完不许切（宁可他这一镜长一点）；"
    "不许把一句台词硬拆成「说的人」和「听的人」两镜，除非两边都要给可见反应；"
    "①-c 单镜秒数不许超过用户消息给的模型上限；真的装不下时，在动作或视线处切开，"
    "不许把两个动作塞进一镜；"
    "①-d 台词只写进 dialogue（保留原文语言，中文就用中文）；desc/prompt 一律用英文写，"
    "不许出现字幕、屏幕字、招牌字、纸张字迹，也不许把台词原文塞进画面描述"
    "（模型会把画面描述念出来）；"
    "②过滤标题/类型|时长|场景元信息/人物表/场景时间头/黑场字幕，只拍有人说做反应的剧情；"
    "但每场允许且优先给一个 establishing shot（3-4秒中全景+环境声交代地点），不算空镜注水；"
    "P2 纯空镜每场最多一个，只留给刻意的呼吸镜头；"
    "③景别从 远景/全景/中景/近景/特写 选，避免连续3镜同景别；"
    "④desc只写看得见的动作神态(眼神/手/呼吸/重心)，不写'悲伤愤怒'等抽象词、不写剧本腔；"
    "⑤cam写机位+距离+方向+速度+起止，固定镜头写'不推拉不摇移'；"
    "⑥prompt以运镜动词开头，人名场景名照抄剧本(对应参考图)，写清外貌特征+动作+光源方向+"
    "明暗冷暖，禁字幕水印/看镜头/多余路人，结尾写可继承的可见状态；"
    "⑦first_frame写第0秒姿态道具光线；⑧prio:关键冲突转折=P0，常规叙事=P1，纯空镜=P2；"
    "⑨相邻镜方位光线连贯、不写转场字幕；⑩一次输出全部镜头，JSON完整闭合。"
    "dur 先给个4-10秒参考值即可（后续本地会按台词字数精算，不必纠结）。"
    "①-e 每镜加 title：6-12字中文标题，取最显眼的动作或反应，禁英文、编号、台词。"
)


# 主体锁定（追加在精简拆镜提示词后）：针对「多参生视频人物跑偏、凭空多出一个人」的实测问题。
# 单独成段，既不撑长 SPLIT_LEAN_SYS，又方便单测。
SPLIT_SUBJ_SYS = (
    chr(10) + "①-f 主体锁定：每镜多给一个 subjects 字段（数组），列出本镜实际上场的角色名，"
    "名字照抄剧本与资产标注，出现几个写几个（≤9，对应可上传的 9 张参考图），"
    "不写死人数、不写「两人对话」这类预设；画面里不许出现名单外的人。"
    "①-g prompt 里只用 subjects 里的名字指代人物，不许用 the man / the caller / 那个人 这类代称；"
    "同一角色全程同名，名字一改就对不上参考图。"
    "①-h 台词镜额外给 dialogue_type：on_screen（人物当面说，要对口型）/ off（画外）/ "
    "vo（旁白）/ inner（内心独白），没给就按 on_screen；"
    "再给一句 summary（20 字内，写这镜的戏剧功能，如「她发现信封被动过」），不要复述画面。"
    "①-i 群戏（宴会、街头、教室）在 extras 字段写一句背景人群描述，"
    "subjects 里只放有身份、要保一致性的主角；背景人不要特写。"
    "①-j 每镜给 beat（戏剧节拍）：setup 铺垫 / conflict 冲突 / turn 反转 / "
    "payoff 爽点 / suspense 悬念 / resolve 收束。turn 与 payoff 优先近景或特写、"
    "时长偏短；setup 可用中全景，别用特写开场。"
    "①-k 对话戏另给 axis（人物在画面哪一侧：left/right/neutral）与 "
    "screen_direction（l2r/r2l/hold/in/out）。同一场连续对话轴线不许左右翻转，"
    "否则成片越轴；确需换边时把 transition 写成 match（同轴/动作接）过渡。"
    "①-l 每镜给 transition（cut 硬切 / match 同轴 / whip 甩 / dissolve 叠化），"
    "写的是「本镜到下一镜怎么接」，最后一镜留空；不许在画面里写转场字幕。"
    "①-m summary 只写 20 字内的本镜戏剧功能（如「她发现信封被动过」），"
    "不许复述 desc 的画面，也不许抄台词原文。"
)
# 拆镜的等待预算：单块给足，整步兜住。
# 以前单块 70 秒、失败后 except: pass，用户只看到「结果是本地规则」，查不到为什么。
SPLIT_BLOCK_TIMEOUT = 150          # 单块模型请求最多等多久（秒）
SPLIT_TOTAL_BUDGET = 900           # 一次拆镜总共最多等多久（秒），超了余下块走本地

# 2026-11-19 r2：拆镜侧并发。串行时 12000 字约 46 块 × 18~60 秒，远超 900 秒预算，
# 后段必然全落本地兜底，全片质量因此参差。并发后整步墙钟 ≈ ceil(n/workers) × 单块耗时。
# COOLCANVAS_SPLIT_WORKERS=1 可退回串行排障；默认 4，上限 8（别把上游打挂）。
try:
    SPLIT_WORKERS = max(1, min(8, int(os.environ.get("COOLCANVAS_SPLIT_WORKERS") or 4)))
except (TypeError, ValueError):
    SPLIT_WORKERS = 4
SPLIT_BLOCK_RETRY = 1              # 块级校验失败时，带错误反馈重跑该块几次
_SPLIT_TRACE_LOCK = threading.Lock()

# 2026-11-19 r3：并发的配套上限。4 个线程同时打文本模型，上游很容易回 429；
# 光靠「失败就兜底」会把一次限流变成整块降级。这里分两层：
#   ① 客户端闸门：按 (base,model) 分桶的最小放行间隔，从源头把并发摊平；
#   ② 429/5xx 退避：读 Retry-After，指数 + 抖动重试，且受单块 deadline 约束。
# COOLCANVAS_LLM_QPS=0 关闸门，COOLCANVAS_LLM_RATE_RETRY=0 关退避。
try:
    LLM_QPS = max(0.0, float(os.environ.get("COOLCANVAS_LLM_QPS") or 2.0))
except (TypeError, ValueError):
    LLM_QPS = 2.0
try:
    SPLIT_RATE_RETRY = max(0, min(5, int(
        os.environ.get("COOLCANVAS_LLM_RATE_RETRY") or 2)))
except (TypeError, ValueError):
    SPLIT_RATE_RETRY = 2
LLM_RATE_BASE = 1.5               # 首次退避基数（秒），随后 ×2，上限 8 秒
_LLM_GATE_LOCK = threading.Lock()
_LLM_LAST = {}                    # (base, model) -> 上次放行的单调时间

# 拆镜块级结果缓存：同一剧本/同一规则重跑不再重复计费与等待。
# key 里必须带 SPLIT_RULES_VER —— 改了拆镜提示词或规则就要 bump，
# 否则模型换了要求却还吃旧结果，这是缓存最典型的隐性 bug。
SPLIT_CACHE_ENABLED = (os.environ.get("COOLCANVAS_SPLIT_CACHE") or "1") != "0"
SPLIT_CACHE_FILE = os.path.join(DATA_DIR, "split_cache.json")
SPLIT_CACHE_TTL = 7 * 24 * 3600   # 7 天
SPLIT_CACHE_MAX = 400             # 最多留 400 块结果，超了淘汰最旧
SPLIT_RULES_VER = "r5-20261120"   # 改 SPLIT_LEAN_SYS / SPLIT_SUBJ_SYS / 校验规则 / 请求参数 / 本地兜底渲染时务必 bump
_SPLIT_CACHE_LOCK = threading.RLock()   # RLock：load 会在 get/put 持锁时被重入调用
_SPLIT_CACHE = None               # 惰性加载的内存镜像，None 表示还没读盘

# L1 硬约束的合法枚举（模型给中文也认，由 norm_enum 归一）
BEAT_TYPES = ("setup", "conflict", "turn", "payoff", "suspense", "resolve")
AXIS_VALUES = ("left", "right", "neutral")
SCREEN_DIRS = ("l2r", "r2l", "hold", "in", "out")
TRANSITIONS = ("cut", "match", "whip", "dissolve")
RATIOS = ("16:9", "9:16", "1:1", "4:3")

# 2026-11-19 r3：beat 从「只做校验」升级为「驱动镜头语言」。
# 这是本地词表，不是让模板包办画面——模型的 desc/prompt 仍是主体，
# 这里只在模型没给 size/cam 时给缺省，并对无台词镜做 ±1 秒的节奏微调。
# 竖屏（9:16）会滤掉远景/全景：竖屏的中景已接近横屏近景。
BEAT_LANGUAGE = {
    "setup":    {"sizes": ["中景", "全景"], "cams": ["固定机位", "缓慢推近"],
                 "dur_bias": 0, "close": False,
                 "en": "a calm establishing medium shot, steady camera, let the space breathe"},
    "conflict": {"sizes": ["近景", "中景"], "cams": ["横向平移", "跟随移动"],
                 "dur_bias": 0, "close": False,
                 "en": "a tense closer shot with lateral camera movement"},
    "turn":     {"sizes": ["特写", "近景"], "cams": ["缓慢推近", "固定机位"],
                 "dur_bias": -1, "close": True,
                 "en": "a tight close-up with a quick push-in, hold on the reaction"},
    "payoff":   {"sizes": ["特写", "近景"], "cams": ["轻微上升", "缓慢推近"],
                 "dur_bias": -1, "close": True,
                 "en": "a tight close-up, slight rising camera, brief and punchy"},
    "suspense": {"sizes": ["近景", "特写"], "cams": ["缓慢推近", "固定机位"],
                 "dur_bias": 1, "close": True,
                 "en": "a slow creeping push-in, linger for tension, single continuous take"},
    "resolve":  {"sizes": ["中景", "全景"], "cams": ["固定机位", "轻微上升"],
                 "dur_bias": 1, "close": False,
                 "en": "a settling wider shot, camera at rest, allow a long beat"},
}
# 注入六段的英文镜头语言默认关：开着会改最终提交串，属于有意变更，
# 需要重生成 contract_snapshot.json。默认 0 保证升级零漂移。
BEAT_EN_ENABLED = (os.environ.get("COOLCANVAS_BEAT_EN") or "0") == "1"

_BEAT_ALIAS = {"铺垫": "setup", "建立": "setup", "冲突": "conflict", "对抗": "conflict",
               "反转": "turn", "转折": "turn", "爽点": "payoff", "高潮": "payoff",
               "悬念": "suspense", "钩子": "suspense", "收束": "resolve", "收尾": "resolve"}
_AXIS_ALIAS = {"左": "left", "右": "right", "中": "neutral", "无": "neutral",
               "L": "left", "R": "right"}
_DIR_ALIAS = {"左到右": "l2r", "右到左": "r2l", "向右": "l2r", "向左": "r2l",
              "静止": "hold", "固定": "hold", "推近": "in", "拉远": "out"}
_TRANS_ALIAS = {"切": "cut", "硬切": "cut", "同轴": "match", "动作接": "match",
                "甩": "whip", "叠化": "dissolve"}


def norm_enum(v, alias, allowed, default=""):
    """把模型给的中/英文枚举归一成代码用的小写值；不认识就返回空串。"""
    t = str(v or "").strip().lower()
    if not t:
        return default
    if t in allowed:
        return t
    raw = str(v or "").strip()
    if raw in alias:
        return alias[raw]
    if t in alias:
        return alias[t]
    for k, val in alias.items():
        if k in raw:
            return val
    return default


def migrate_legacy_nodes(bid="", dry_run=True, rerender=False):
    """把存量老节点（只有六段串 prompt、没有 core/segments）一次性升级到当前契约。

    r4：r1 的迁移分支是死代码，历史画板节点永远重建不了；修好 rebuild_node_prompt
    之后，还需要一个入口把已经存盘的老节点重渲染一遍。
    r5：新增 rerender=True —— 对「已有 core 的结构化节点」也按当前契约重渲染，
    让 r5 的场景化风格句 / 身份段兜底能落到已经存盘的新画板。默认 False，
    r4 的行为完全不变；只有显式传 rerender 才扩大范围。

    安全边界：
      · 只碰 type=='gen' 且 prompt 含 **subject_definitions** 的节点；
        角色设定卡(genimg)、尾帧(frame)、备注(note) 一律不动。
      · core 是结构化真源，重渲染只改 segments/prompt/summary，不动画面正文。
      · dry_run=True 只统计并返回前后样例，绝不写盘。
      · 写盘走 save_board，自带 board_hist 备份，可回滚。
      · 不联网、不调模型、不碰付费生成接口。
    """
    bid = bid if bid_ok(bid) else (_read_index().get("active") or "b_default")
    d = copy.deepcopy(load_board(bid))
    nodes = d.get("nodes") or []
    stat = {"bid": bid, "dry_run": bool(dry_run), "rerender": bool(rerender),
            "total": len(nodes), "eligible": 0, "changed": 0, "rerendered": 0,
            "unchanged": 0, "failed": 0, "samples": [], "saved": False}
    for n in nodes:
        if not isinstance(n, dict) or n.get("type") != "gen":
            continue
        p = str(n.get("prompt") or "")
        if "**subject_definitions**" not in p:
            continue
        has_core = bool(str(n.get("core") or "").strip())
        if has_core and not rerender:
            continue
        stat["eligible"] += 1
        before = p
        try:
            after = rebuild_node_prompt(n)
        except Exception as e:
            stat["failed"] += 1
            _split_trace({"at": int(time.time()), "why": "migrate_legacy_failed",
                          "node": n.get("id"), "err": str(e)[:200]})
            continue
        if after != before:
            stat["changed"] += 1
            if has_core:
                stat["rerendered"] += 1
                n["rerendered_r5"] = True
            else:
                n["migrated_r4"] = True
            if len(stat["samples"]) < 3:
                stat["samples"].append({"id": str(n.get("id") or ""),
                                        "before": before[:300],
                                        "after": after[:300]})
        else:
            stat["unchanged"] += 1
    if not dry_run and stat["changed"]:
        save_board(d, bid)
        stat["saved"] = True
    return stat


def _split_trace(rec):
    """把拆镜失败写进 data/split_err.log，一行一条，方便事后查「为什么退回本地」。

    r2：拆镜改成并发后多个工作线程会同时写这个文件，必须加锁，
    否则行会互相插花、事后根本读不出是哪一块失败。
    """
    try:
        with _SPLIT_TRACE_LOCK:
            fp = os.path.join(DATA_DIR, "split_err.log")
            os.makedirs(os.path.dirname(fp), exist_ok=True)
            with open(fp, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + chr(10))
    except Exception:
        pass


# 语速表（字/秒）：本地精算台词时长的依据。短剧台词为情绪留白，比新闻播报慢。
# 由 dialogue 里的语气词自动选档；无台词时按动作镜给基础时长。
SPEED_TABLE = {
    "slow": 2.5,     # 沉重/一字一句/哽咽/喘息
    "normal": 3.5,   # 常规对话
    "fast": 4.5,     # 急促/争辩/连珠炮
    "raged": 5.0,    # 怒吼/爆发/喊
}
_SPEED_HINTS = {
    "slow": ("一字一句", "哽咽", "颤抖", "喘息", "声音发颤", "沉", "慢条斯理", "顿了顿", "压低"),
    "fast": ("急促", "连珠炮", "快", "抢话", "急", "语速快"),
    "raged": ("怒", "吼", "喊", "音量抬高", "爆发", "嘶"),
}


def _agent_provider(want_id=""):
    """挑一个能用的文本模型。
    优先用户在聊天面板里选的那条（want_id），其次默认项，最后第一条启用的。
    指定的那条没填 Key / 被删了，就静静退回默认项 —— 别让整条链路断掉。"""
    items = [it for it in _PROV["items"]
             if it.get("kind") == "agent" and it.get("enabled", True) and (it.get("key") or "").strip()]
    if not items:
        return None
    if want_id:
        for it in items:
            if it.get("id") == want_id:
                return it
    want = (_PROV.get("defaults") or {}).get("agent") or ""
    for it in items:
        if it.get("id") == want:
            return it
    return items[0]


def _img_part_abs(path, limit=4.5 * 1024 * 1024):
    """任意本地图片 → OpenAI vision 数据块。

    大图（如 8MB 的 PNG 资产图）不再是直接放弃，而是缩到长边 1280 + 转 JPEG
    再送模型 —— 看画面内容不需要原图分辨率，这样 canvas_view_image 才能
    读到真实画板里的资产图（实测沈砚那张 7.8MB 就是因为超限读不到）。
    """
    if not path or not os.path.isfile(path):
        return None
    ctype = mimetypes.guess_type(path)[0] or ""
    if not ctype.startswith("image/"):
        return None
    try:
        size = os.path.getsize(path)
        if size > limit or size > 2 * 1024 * 1024:
            # 大图压到长边 1280 的 JPEG。用 ffmpeg（服务 pythonw 环境无 Pillow），
            # 失败才退回"超限放弃"，不让看图的活卡在可选依赖上。
            data = b""
            try:
                import qa as _qa
                ffmpeg = _qa.find_ffmpeg()
                if ffmpeg:
                    import tempfile as _tf
                    fd, tmp = _tf.mkstemp(suffix=".jpg")
                    os.close(fd)
                    try:
                        subprocess.run(
                            [ffmpeg, "-y", "-loglevel", "error", "-i", path,
                             "-vf", "scale='min(1280,iw)':-2", "-q:v", "5", tmp],
                            capture_output=True, timeout=30)
                        with open(tmp, "rb") as _f:
                            candidate = _f.read()
                        if candidate and len(candidate) <= limit:
                            data, ctype = candidate, "image/jpeg"
                    finally:
                        try:
                            os.unlink(tmp)
                        except Exception:
                            pass
            except Exception:
                pass
            if not data:
                if size > limit:
                    return None
                with open(path, "rb") as f:
                    data = f.read()
        else:
            with open(path, "rb") as f:
                data = f.read()
        b64 = base64.b64encode(data).decode("ascii")
    except Exception:
        return None
    return {"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % (ctype, b64)}}


def _img_part(rel, limit=4.5 * 1024 * 1024):
    """把素材库里的图片转成 OpenAI vision 的数据块；太大 / 不是图就跳过。

    src 里的路径是 URL 编码的（空格存成 %20），必须先 unquote 再拼本地路径，
    否则带空格的文件名（如 Character%20design_xxx.png）永远找不到。
    """
    name = os.path.basename(str(rel or "").replace("\\", "/"))
    if not name:
        return None
    name = unquote(name)
    return _img_part_abs(os.path.join(MEDIA_DIR, name), limit)


def _llm_gate(prov):
    """r3：按 (base, model) 分桶的最小放行间隔，把并发请求摊平到 LLM_QPS。

    4 个拆镜线程同时打上游是最容易吃到 429 的场景。令牌桶/最小间隔放在
    「真实 HTTP 请求」这一层：参数降级与退避重试的每一次请求都受控。
    锁外 sleep，避免一个桶的等待把别的供应商也卡住。
    """
    if LLM_QPS <= 0:
        return
    gap = 1.0 / LLM_QPS
    bucket = ((prov.get("base") or "").rstrip("/"),
              (prov.get("model") or "").strip())
    while True:
        with _LLM_GATE_LOCK:
            now = time.monotonic()
            wait = _LLM_LAST.get(bucket, 0.0) + gap - now
            if wait <= 0:
                _LLM_LAST[bucket] = now
                return
        time.sleep(min(wait, gap))


def _rate_wait(e, attempt):
    """r3：429/5xx 的等待时长。优先 Retry-After（秒），否则指数退避 + 抖动。"""
    hdr = None
    try:
        hdr = (getattr(e, "headers", None) or {}).get("Retry-After")
    except Exception:
        pass
    secs = None
    if hdr:
        try:
            secs = float(str(hdr).strip())
        except (TypeError, ValueError):
            secs = None          # HTTP-date 形式不解析，交给指数退避
    if secs is None:
        secs = min(LLM_RATE_BASE * (2 ** attempt), 8.0)
    # 抖动防止 4 个线程在同一瞬间被唤醒、再次同时打上去
    return min(max(secs, 0.1), 8.0) + random.uniform(0, 0.35)


class _EmptyLLMContent(RuntimeError):
    """HTTP 200 但 message.content 为空（推理模型把正文吐进思考链 / 响应被截断）。

    r4：这种「成功返回空串」以前被 _chat 直接 return ""，绕过所有降级档，
    拆镜侧只看到「模型返回里没有 shots 数组」，日志里查不到真正原因。
    """


def _sse_to_json(raw):
    """上游按线路配置强制返回 SSE（text/event-stream）时，把 delta 拼成完整 JSON。

    r4：有些中转站忽略请求里的 stream 参数、按线路 cfg.stream 强制流式，
    而拆镜走的是非流式 ``_chat``；直接 ``json.loads`` 会抛 JSONDecodeError，
    降级链三档全废 → 整块本地兜底。这里把
    ``data: {"choices":[{"delta":{"content":...}}]}`` 逐帧拼起来，
    交给后面统一的 content / reasoning_content 处理。
    """
    body, think = [], []
    for line in str(raw or "").splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            j = json.loads(data)
        except Exception:
            continue
        for ch in (j.get("choices") or []):
            if not isinstance(ch, dict):
                continue
            delta = ch.get("delta") or ch.get("message") or {}
            if isinstance(delta, dict):
                if delta.get("content"):
                    body.append(str(delta["content"]))
                if delta.get("reasoning_content") or delta.get("reasoning"):
                    think.append(str(delta.get("reasoning_content")
                                     or delta.get("reasoning")))
    if not body and not think:
        return {}
    return {"choices": [{"message": {
        "role": "assistant", "content": "".join(body),
        "reasoning_content": "".join(think)}}]}


def _raw_hint(raw):
    """把模型返回摘要拼进失败原因，方便事后定位（不记 key、不记完整剧本）。"""
    t = re.sub(r"\s+", " ", str(raw or "")).strip()
    if not t:
        return "｜模型返回为空（HTTP 200 但 content 空，常见于推理模型未关思考）"
    return "｜模型返回前 100 字：" + t[:100]


def _chat_urls(prov):
    """文本模型的候选 chat 端点，解决「地址只填了域名」导致的 404。

    最常见的情况：用户填 https://api.xxx.cn，真正的接口却在
    /v1/chat/completions，直接拼 /chat/completions 会回 404
    「未找到接口路径」。这里给出原地址 + 补 /v1 两个候选，
    调用方遇到 404 自动换下一个。末尾已经是 /v1、/api/v3 这类
    版本段时不再补，避免叠成 /v1/v1。
    """
    base = (prov.get("base") or "").strip().rstrip("/")
    urls = [base + "/chat/completions"]
    try:
        last = (urlparse(base).path or "").rstrip("/").split("/")[-1].lower()
    except Exception:
        last = ""
    if not re.match(r"^v\d", last):
        urls.append(base + "/v1/chat/completions")
    return urls


def _http_err_detail(e):
    """从 HTTPError 里抠出上游错误文案，让用户看到人话而不是裸状态码。"""
    try:
        j = json.loads(e.read().decode("utf-8", "ignore"))
        err = j.get("error")
        return (err.get("message") if isinstance(err, dict) else err) or j.get("message") or ""
    except Exception:
        return ""


def _path_hint(urls):
    detail = "（已试 " + " / ".join(urls) + "；把接口地址补全到 /v1 即可）"
    return "接口返回 404：未找到接口路径 /chat/completions" + detail


def _chat(prov, messages, timeout=120, max_tokens=6000,
          rate_retry=0, deadline=None):
    """OpenAI 兼容的 chat/completions；不支持 response_format 的服务自动退回普通模式。

    r3 新增 rate_retry / deadline，**默认 0/None → 行为与旧版完全一致**，
    只有拆镜并发路径会传。deadline 是绝对墙钟（time.time()）：退避前先查
    剩余时间，绝不让重试吃光单块 timeout，也不突破整步 900 秒预算。
    超时依旧不重试——一遍已经等满 timeout，再等用户会以为卡死。
    """
    base = (prov.get("base") or "").rstrip("/")
    key = (prov.get("key") or "").strip()
    model = (prov.get("model") or "").strip()
    if not base or not key:
        raise ValueError("文本模型接口没配全（地址或 Key 为空）")
    urls = _chat_urls(prov)

    def once(url, strict, lean):
        payload = {"model": model, "messages": messages, "temperature": 0.35,
                   "max_tokens": max_tokens}
        if lean:
            # Qwen3 系推理模型默认先吐一大段思考链，结构化 JSON 会吐到超时
            # （实测同一块剧本：关思考 18 秒返回，开思考 70 秒还没完）。
            payload["enable_thinking"] = False
        if strict:
            payload["response_format"] = {"type": "json_object"}
        attempt = 0
        while True:
            _llm_gate(prov)
            req = urllib.request.Request(
                url, data=json.dumps(payload).encode("utf-8"), method="POST",
                headers={"Content-Type": "application/json",
                         "Authorization": "Bearer " + key})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    raw_resp = r.read().decode("utf-8", "ignore")
                try:
                    d = json.loads(raw_resp)
                except ValueError:
                    d = _sse_to_json(raw_resp)   # 上游强制流式时兜底
                if not isinstance(d, dict):
                    raise _EmptyLLMContent("响应不是 JSON 对象：" + str(raw_resp)[:80])
                msg = ((d.get("choices") or [{}])[0].get("message") or {})
                content = msg.get("content")
                # 有些接口把 content 给成 [{"type":"text","text":...}] 的数组
                if isinstance(content, list):
                    content = "".join(str(x.get("text") or "")
                                     for x in content if isinstance(x, dict))
                content = str(content or "").strip()
                if not content:
                    # r4：HTTP 200 但正文为空。Qwen3 系推理模型在没关思考时
                    # 会把整段结构化输出留在 reasoning_content 里，content 只剩空串；
                    # 以前这里直接 return ""，跳过所有降级档，拆镜只报「没有 shots」，
                    # 日志里根本看不出是模型侧空响应。现在：
                    #   ① 思考链里若能抠出 JSON，直接拿来用（不浪费这一次调用）；
                    #   ② 否则抛 _EmptyLLMContent，让降级链走到「不关思考」那一档重试；
                    #   ③ 三档都空才失败，且失败原因写明是空响应，不再伪装成解析失败。
                    think = str(msg.get("reasoning_content")
                                or msg.get("reasoning") or "").strip()
                    if think:
                        salvaged = _pick_json(think)
                        if salvaged:
                            return json.dumps(salvaged, ensure_ascii=False)
                        raise _EmptyLLMContent(
                            "模型只返回思考链、content 为空（%d 字）" % len(think))
                    raise _EmptyLLMContent("模型返回 200 但 content 为空")
                return content
            except urllib.error.HTTPError as e:
                retryable = (e.code == 429 or e.code >= 500) and rate_retry > 0
                if not retryable or attempt >= rate_retry:
                    raise
                wait = _rate_wait(e, attempt)
                if deadline and time.time() + wait > deadline:
                    raise
                time.sleep(wait)
                attempt += 1

    # 优先「严格 JSON + 关思考」；接口不认某个参数就逐级降级。
    # 地址少了 /v1 时整组都 404 —— 换下一个候选端点再来一轮。
    last = None
    for url in urls:
        for strict, lean in ((True, True), (False, True), (False, False)):
            try:
                return once(url, strict, lean)
            except urllib.error.HTTPError as e:
                if e.code in (400, 422, 404):
                    last = e
                    continue
                raise
            except Exception as e:
                if isinstance(e, TimeoutError) or "timed out" in str(e).lower():
                    raise
                if lean:
                    last = e
                    continue
                raise
        if (isinstance(last, urllib.error.HTTPError) and last.code == 404
                and url != urls[-1]):
            continue
        break
    if isinstance(last, urllib.error.HTTPError) and last.code == 404:
        raise ValueError(_path_hint(urls))
    raise last or RuntimeError("文本模型调用失败")


def _chat_plain(prov, messages, timeout=120, temperature=0.7):
    """闲聊/助手用：只取文本，不强制 JSON（拆剧本才需要结构化输出）"""
    base = (prov.get("base") or "").rstrip("/")
    key = (prov.get("key") or "").strip()
    model = (prov.get("model") or "").strip()
    if not base or not key:
        raise ValueError("文本模型接口没配全（地址或 Key 为空）")
    if not model:
        raise ValueError("这条文本模型还没填模型名")
    base_payload = {"model": model, "messages": messages,
                    "temperature": temperature, "max_tokens": 6000, "stream": False}

    def call(url, lean):
        p = dict(base_payload)
        if lean:
            p["enable_thinking"] = False   # Qwen3 关思考链，聊天响应从几十秒降到几秒
        req = urllib.request.Request(
            url, data=json.dumps(p).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + key})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    urls = _chat_urls(prov)
    for url in urls:
        try:
            try:
                d = call(url, True)
            except urllib.error.HTTPError as e:
                if e.code not in (400, 422, 404):
                    raise
                d = call(url, False)   # 这条线路不认 enable_thinking，退回普通请求
            break
        except urllib.error.HTTPError as e:
            if e.code == 404 and url != urls[-1]:
                continue               # 地址少了 /v1，换候选端点重发
            detail = _http_err_detail(e)
            raise ValueError("接口返回 %s%s" % (e.code, ("：" + str(detail)[:160]) if detail else ""))
        except urllib.error.URLError as e:
            raise ValueError("连不上接口地址：%s" % getattr(e, "reason", e))
    else:
        raise ValueError(_path_hint(urls))
    try:
        content = ((d.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    except Exception:
        content = ""
    if isinstance(content, list):      # 少数服务把 content 拆成多段
        content = "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    content = str(content).strip()
    if not content:
        raise ValueError("模型返回了空内容，换个模型或重试一次")
    return content


CHAT_SYS = (
    "你是「酷联画布」里的创作助手，本地画布工具的右侧对话窗口。"
    "主要帮用户：写剧本、拆分镜、写镜头提示词、给角色写形象描述、改台词、给视频思路。"
    "回答用简体中文，直接给能直接拿去用的结果，不要客套话、不要重复问题、不要免责声明。"
    "写到镜头时按「镜号｜景别｜运镜｜时长｜画面｜台词」的顺序组织，一行一个镜头。"
    "用户没给具体信息时，按常见短视频（15 秒、5~6 个镜头）合理补全，别反问一堆问题。"
)

# WorkBuddy 智能体线路：面板身份是 WorkBuddy，说话也得对得上号。
WB_CHAT_SYS = (
    "你是 WorkBuddy，酷联画布里内置的创作智能体。"
    "用户问你是谁时就说自己是 WorkBuddy，是画布自带的助手，不用额外配置。"
    "主要帮用户：写剧本、拆分镜、写镜头提示词、给角色写形象描述、改台词、给视频思路，"
    "也陪用户闲聊；用户提到生图 / 跑片 / 拆镜这些要动手的活，就说明可以在画布上派单执行。"
    "回答用简体中文，直接给能拿去用的结果，简短自然、不客套、不重复问题、不加免责声明。"
)


# ---- 右侧「技能卡」：真技能，不是填一句模板就完事 ----
# 每条技能都有自己的专业指令；拆镜直接复用模型+时长精算+H3 的完整流水线。
CHAT_SKILL_SYS = {
    "split": SPLIT_LEAN_SYS,   # 特判：走 split_script()，不走这里
    "three_view": (
        "你是角色视觉设定师。给这个角色写可直接用于文生图的三视图提示词。"
        "严格按四段输出：【角色名】…【正面】…【侧面】…【背面】…【一致性锚点】…。"
        "只写看得见的外观：发型发色、脸型五官、服装剪裁配色、随身物件、体态气质。"
        "三个角度必须能互相对上：锚点段列出 3-5 条绝不能变的特征。"
        "不写内心戏、不写剧情、不写分镜术语、不写「生成一个角色」这种废话。"
    ),
    "prompt_opt": (
        "你是视频提示词工程师。把用户给的画面描述重写成 H3 结构："
        "时间轴/主体与动作/光影/声音/限制/参考图。只写镜头里看得见听得到的东西，"
        "删掉编剧解释和元信息。中文 100-180 字，一行一段，别用项目符号。"
        "有对白就写人声状态，没对白写环境音；限制段固定写"
        "「禁止字幕水印、角色看镜头、多余路人」。不要反问，直接给成稿。"
    ),
    "camera": (
        "你是短剧分镜导演。把这场戏拆成 5 个镜头，一行一镜，格式："
        "「镜号｜景别｜运镜｜时长｜画面｜剪辑点」。"
        "景别从 远景/全景/中景/近景/特写 选；运镜写具体机位和移动；"
        "时长按画面信息量和台词字数给 4-10 秒，不要全是同一个数；"
        "剪辑点写清上一镜怎么接到下一镜（动作接动作/视线接视线/声音先入）。"
        "只给表格，不写解释。"
    ),
    "dialogue": (
        "你是台词编辑。把这段台词改得自然、口语、有性格，保留原意和关键信息。"
        "每条台词控制在 12 字以内能说完的短句为主；删掉书面语和重复客气话。"
        "输出「原句 → 改后」逐行对照，最多 10 条，不写分析。"
    ),
    "consistency": (
        "你是镜头连续性检查员。逐条检查给出的镜头在服装、发型、时间光线、道具、"
        "人物位置、色调上有没有前后矛盾。输出三列表："
        "「镜号｜发现的问题｜改法」。只写画面里能验证的问题，"
        "没有问题就写「未发现矛盾」，不许编造。"
    ),
    "pacing": (
        "你是短剧节奏诊断师。按镜号逐镜检查：哪里拖沓、哪里信息不足、"
        "台词字数和时长是否匹配。输出「镜号｜问题｜建议时长｜改法」。"
        "台词按正常 3.5 字/秒、慢 2.5、快 4.5 估算；"
        "超过 10 秒的镜头直接建议拆镜。只给诊断，不重写整段剧本。"
    ),
    "vertical": (
        "你是竖屏改编导演。把给出的镜头改成 9:16 版本，一行一镜："
        "「镜号｜原景别→竖屏景别｜主体位置｜留白位置｜怎么改构图」。"
        "主体放在画面中上部、留出下方字幕安全区；群戏改成前后纵深或单人轮流给近景。"
        "不要改变剧情和台词，只讲构图怎么挪。"
    ),
}


def _skill_board_context(bid=""):
    """技能卡不靠用户手选节点：直接从当前画板取剧本/镜头/资产做上下文。"""
    try:
        d = load_board(bid)
    except Exception:
        return ""
    nodes = d.get("nodes") or [] if isinstance(d, dict) else []
    notes, shots, assets = [], [], []
    for n in nodes:
        if not isinstance(n, dict):
            continue
        t = n.get("type")
        if t == "note":
            txt = str(n.get("text") or "").strip()
            if txt:
                notes.append(txt)
        elif t in ("gen", "video", "clip"):
            p = str(n.get("prompt") or "").strip()
            if p:
                shots.append(p)
        elif t in ("genimg", "image"):
            p = str(n.get("prompt") or n.get("text") or "").strip()
            if p:
                assets.append(p)
    parts = []
    notes.sort(key=len, reverse=True)
    if notes:
        parts.append("【剧本/便签】\n" + "\n---\n".join(notes[:2])[:3000])
    if shots:
        parts.append("【画布镜头提示词（共%d条，列前12条）】\n%s" % (
            len(shots), "\n".join("%d. %s" % (i + 1, s[:240]) for i, s in enumerate(shots[:12]))))
    if assets:
        parts.append("【已有资产图提示词（共%d条，列前8条）】\n%s" % (
            len(assets), "\n".join("- " + s[:120] for s in assets[:8])))
    return "\n\n".join(parts)[:6000]


def _skill_shots_text(sp):
    """把拆镜结果排成聊天里能直接读的镜头表，而不是丢一个 JSON 过去。"""
    shots = sp.get("shots") or []
    mu = (sp.get("model_used") or {}).get("name") or "文本模型"
    head = "用「%s」拆出 %d 镜" % (mu, len(shots))
    if sp.get("fell_back") or sp.get("partial_fallback") or sp.get("engine") == "rule":
        head += ("（模型没接上，已退回本地规则）" if sp.get("fell_back") or sp.get("engine") == "rule"
                 else "（%d/%d 块模型失败，已用本地规则补，质量可能不均）"
                      % (sp.get("fallback_blocks") or 0, sp.get("total_blocks") or 0))
    if sp.get("note"):
        head += "。\n" + str(sp.get("note"))
    lines = [head, ""]
    for s in shots[:40]:
        lines.append("%d. [%s｜%s｜%s｜%ss] %s%s" % (
            s.get("no") or 0, s.get("scene") or "-", s.get("size") or "-",
            s.get("cam") or "-", s.get("dur") or "-",
            s.get("desc") or "",
            ("　台词：" + str(s.get("dialogue"))[:80]) if s.get("dialogue") else ""))
        if s.get("prompt"):
            lines.append("   提示词：" + str(s.get("prompt"))[:400])
    if len(shots) > 40:
        lines.append("…其余 %d 镜已落到画布" % (len(shots) - 40))
    return "\n".join(lines)


# ---------------- 画布智能体：工具白名单 + 多步执行 ----------------
AGENT_ROOT = os.path.abspath(os.path.join(HERE, ".."))
AGENT_MAX_STEPS = 5
AGENT_BLOCK_API = ("/api/run", "/api/autorun", "/api/qa/retake",
                   "/api/library/delete", "/api/board/hist", "/api/board/delete",
                   "/api/rc/start")  # 复刻排产同属真实生成，纳入二次确认
AGENT_BASE = "http://127.0.0.1:8765"


def _agent_path(rel):
    p = os.path.normpath(os.path.join(AGENT_ROOT, str(rel or ".")))
    if not (p == AGENT_ROOT or p.startswith(AGENT_ROOT + os.sep)):
        raise ValueError("只能访问项目目录内的文件")
    return p


def _agent_tools_doc():
    return (
        "\n\n【你有执行能力，不只是聊天。需要动手时，只输出一个动作块，格式严格如下】"
        "\n<tool>{\"name\":\"工具名\",\"args\":{...}}</tool>"
        "\n一次只输出一个动作块；拿到结果后再决定下一步。不需要动手就直接用中文回答。"
        "\n\n【改画布一律用下面的画布工具，不要写文件、不要调 http_call 改画板】"
        "\n- canvas_get_state {}：读画布摘要（节点数、镜头卡、提示词、视口）。想知道画布上有什么先调它"
        "\n- canvas_list_nodes {\"node_type\":\"genimg\",\"limit\":30}：按类型列节点（带 id 与提示词）"
        "\n- canvas_get_nodes {\"ids\":[\"id1\",\"id2\"]}：按 id 读完整字段（详情）"
        "\n- canvas_view_image {\"id\":\"节点id\"}：查看节点的图片画面（生图卡/图片/资产图都行），你会真的看到图"
        "\n- canvas_create_generation_flow {\"items\":[{\"node_type\":\"genimg\",\"prompt\":\"角色\"},"
        "{\"node_type\":\"gen\",\"prompt\":\"镜头1\"}],\"connections\":[{\"from_index\":0,\"to_index\":1}]}："
        "一次建多个节点+连线，连线用 items 序号引用"
        "\n- canvas_add_node {\"node_type\":\"gen\",\"name\":\"#5\",\"prompt\":\"提示词\",\"x\":0,\"y\":0}："
        "新建节点。视频生成卡用 gen，生图卡用 genimg，便签用 note；建完可再连线"
        "\n- canvas_update_node {\"id\":\"节点id\",\"patch\":{\"prompt\":\"新提示词\"}}："
        "改节点字段。可改 name/prompt/text/x/y/w/h/ratio/duration/resolution/model/imgModel/quality"
        "；先调 canvas_list_nodes 拿 id，不要猜"
        "\n- canvas_insert_media {\"src\":\"/media/xxx.png\",\"name\":\"图名\",\"x\":100,\"y\":200}："
        "把已有图片放到画布上（src 用画布上的媒体路径或 http 地址）"
        "\n- canvas_connect_nodes {\"from_id\":\"id1\",\"to_id\":\"id2\"}：把两个节点连起来"
        "\n- canvas_delete_node {\"id\":\"节点id\"}：删节点（连线一并清掉）"
        "\n- canvas_set_view {\"x\":0,\"y\":0,\"k\":1}：移动/缩放视口"
        "\n- board_queue {\"force\":false}：把镜头排进队列开跑（花钱，需用户确认）"
        "\n\n【下面是底层备用工具，只在画布工具确实办不到时用】"
        "\n- board_read {}：读画板的镜头与资产旧版摘要"
        "\n- list_dir {\"path\":\"相对路径\"}：列目录（相对项目根）"
        "\n- file_read {\"path\":\"相对路径\"}：读文本文件，最多 12000 字"
        "\n- file_write {\"path\":\"相对路径\",\"text\":\"内容\"}：写文件，自动留 .bak-agent 备份"
        "\n- http_call {\"method\":\"GET|POST\",\"path\":\"/api/...\",\"body\":{}}：调本机画布接口"
        "\n- shell {\"cmd\":\"命令\"}：在项目目录执行命令（需用户确认，最多 60 秒）"
        "路径说明：项目根含 canvas/、tools/、backups/；画布配置在 canvas/data/providers.json，"
        "代码在 canvas/app.js 与 canvas/server.py；路径都相对项目根。"
        "拿到足够信息就直接回答，不要反复列目录；最终回答里不要再出现 <tool>。"
    )


def _agent_board_summary(bid):
    d = load_board(bid)
    nodes = [n for n in (d.get("nodes") or []) if isinstance(n, dict)]
    gens = [n for n in nodes if n.get("type") == "gen"]
    imgs = [n for n in nodes if n.get("type") == "genimg"]
    out = ["画板 %s：%d 个节点（视频镜 %d，资产图 %d）" % (bid, len(nodes), len(gens), len(imgs))]
    for n in gens[:40]:
        out.append("- %s｜%s｜%s" % (n.get("name") or "未命名", n.get("status") or "",
                                     "有片" if str(n.get("src") or "") else "无片"))
    if imgs:
        out.append("资产图：" + "、".join(str(n.get("name") or "") for n in imgs[:20]))
    return "\n".join(out)


def _agent_exec(name, args, bid, confirmed=False):
    args = args if isinstance(args, dict) else {}
    # 画布级工具：统一走 ops 层（校验 + 原子写 + 复用 save_board 的历史快照）。
    # 只读的直接 describe；写操作在副本上跑完才落盘，失败不碰原画板。
    if name in canvas_ops.CANVAS_TOOLS and name != "canvas_queue":
        spec = canvas_ops.CANVAS_TOOLS[name]
        op = dict(args or {})
        op["type"] = name
        if name == "canvas_view_image":
            # 只读但特殊：把节点图片编码成 vision 数据块，让模型真看到画面。
            # _vision 是内部字段，回灌时转成多模态 content，不进前端展示。
            try:
                info = canvas_ops.describe(load_board(bid), name, args)
            except canvas_ops.OpError as e:
                return {"ok": False, "error": str(e)[:400]}
            if not info.get("ok"):
                return info
            part = _img_part(info.get("src") or "")
            if not part:
                # 诊断：区分文件不存在 / 太大 / PIL 压缩失败，避免误报
                src = str(info.get("src") or "")
                from urllib.parse import unquote as _uq
                local = os.path.join(MEDIA_DIR, _uq(os.path.basename(src.replace("\\", "/"))))
                why = "文件不存在" if not os.path.isfile(local) else (
                    "文件 %d 字节" % os.path.getsize(local))
                return {"ok": False, "error": "图片读取失败：%s（上限 4.5MB，会自动压缩）" % why}
            return {"ok": True, "id": info.get("id"), "name": info.get("name"),
                    "type": info.get("type"), "src": info.get("src"),
                    "_vision": part["image_url"]["url"]}
        if spec.get("read_only"):
            try:
                return canvas_ops.describe(load_board(bid), name, args)
            except canvas_ops.OpError as e:
                return {"ok": False, "error": str(e)[:400]}
        try:
            new_board, effects = canvas_ops.apply_ops(load_board(bid), [op])
        except canvas_ops.OpError as e:
            return {"ok": False, "error": str(e)[:400]}
        if not save_board(new_board, bid):
            return {"ok": False, "error": "画板保存失败（可能画板已被删除）"}
        return {"ok": True, "result": effects[0], "board_changed": True}
    if name == "canvas_queue":
        if not confirmed:
            p = plan_board(bid, force=bool(args.get("force")))
            return {"need_confirm": True,
                    "preview": "将排 %d 镜，本次约 ¥%.2f（整片 ¥%.2f）" % (
                        p["count"]["todo"], p["cost"], p["cost_all"]),
                    "action": {"name": name, "args": args}}
        return {"ok": True, "result": run_jobs(bid, force=bool(args.get("force")))}
    if name == "board_read":
        return {"ok": True, "result": _agent_board_summary(bid)}
    if name == "list_dir":
        p = _agent_path(args.get("path") or ".")
        if not os.path.isdir(p):
            raise ValueError("不是目录：%s" % args.get("path"))
        return {"ok": True, "result": sorted(os.listdir(p))[:200]}
    if name == "file_read":
        p = _agent_path(args.get("path") or "")
        if not os.path.isfile(p):
            raise ValueError("文件不存在")
        raw = open(p, "r", encoding="utf-8", errors="replace").read()
        return {"ok": True, "result": raw[:12000], "truncated": len(raw) > 12000}
    if name == "file_write":
        p = _agent_path(args.get("path") or "")
        text = str(args.get("text") or "")
        if os.path.isfile(p):
            shutil.copy2(p, p + ".bak-agent-" + time.strftime("%Y%m%d-%H%M%S"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return {"ok": True, "result": "已写入 " + os.path.relpath(p, AGENT_ROOT)}
    if name == "http_call":
        path = str(args.get("path") or "")
        if not path.startswith("/api/"):
            raise ValueError("只允许 /api/ 下的本机接口")
        if any(path.startswith(b) for b in AGENT_BLOCK_API) and not confirmed:
            return {"need_confirm": True, "preview": "调用接口 " + path + "（会排队或花钱）",
                    "action": {"name": name, "args": args}}
        method = str(args.get("method") or "GET").upper()
        data = json.dumps(args.get("body") or {}).encode("utf-8") if method == "POST" else None
        req = urllib.request.Request(AGENT_BASE + path, data=data,
                                     headers={"Content-Type": "application/json"})
        try:
            r = urllib.request.urlopen(req, timeout=60)
            raw = r.read().decode("utf-8", "replace")
            return {"ok": True, "status": r.status, "result": raw[:8000]}
        except urllib.error.HTTPError as e:
            return {"ok": False, "status": e.code,
                    "error": e.read().decode("utf-8", "replace")[:2000]}
    if name == "board_queue":
        if not confirmed:
            p = plan_board(bid, force=bool(args.get("force")))
            return {"need_confirm": True,
                    "preview": "将排 %d 镜，本次约 ¥%.2f（整片 ¥%.2f）" % (
                        p["count"]["todo"], p["cost"], p["cost_all"]),
                    "action": {"name": name, "args": args}}
        return {"ok": True, "result": run_jobs(bid, force=bool(args.get("force")))}
    if name == "shell":
        if not confirmed:
            return {"need_confirm": True, "preview": "执行命令：" + str(args.get("cmd") or "")[:120],
                    "action": {"name": name, "args": args}}
        cmd = str(args.get("cmd") or "")
        r = subprocess.run(cmd, cwd=AGENT_ROOT, shell=True, capture_output=True, timeout=60)
        return {"ok": r.returncode == 0, "code": r.returncode,
                "result": (r.stdout or b"").decode("utf-8", "replace")[:6000],
                "error": (r.stderr or b"").decode("utf-8", "replace")[:2000]}
    raise ValueError("不认识的工具：%s" % name)


def _agent_take_tool(text):
    s = str(text or "")
    a = s.find("<tool>")
    if a < 0:
        return None, s
    b = s.find("</tool>", a)
    if b < 0:
        return None, s
    try:
        call = json.loads(s[a + 6:b].strip())
    except Exception:
        return None, s
    return call, (s[:a] + s[b + 7:]).strip()


def _agent_strip(text):
    s = str(text or "")
    while True:
        a = s.find("<tool>")
        if a < 0:
            break
        b = s.find("</tool>", a)
        if b < 0:
            return s[:a].strip()
        s = s[:a] + s[b + 7:]
    return s.strip()


def agent_reply(body):
    body = body if isinstance(body, dict) else {}
    prov = _agent_provider(str(body.get("model_id") or "").strip())
    if not prov:
        raise ValueError("还没配文本模型。打开「设置 → 模型」，加一条并填 Key")
    bid = str(body.get("b") or (_read_index().get("active") or "")).strip()
    raw = body.get("messages")
    if not isinstance(raw, list) or not raw:
        raise ValueError("没有消息")
    msgs = []
    for m in raw[-12:]:
        if isinstance(m, dict) and m.get("role") in ("user", "assistant"):
            t = str(m.get("content") or "").strip()
            if t:
                msgs.append({"role": m["role"], "content": t[:8000]})
    sysmsg = CHAT_SYS + _agent_tools_doc()
    ctx = str(body.get("context") or "").strip()
    if ctx:
        sysmsg += "\n\n【画布上下文】\n" + ctx[:4000]
    msgs.insert(0, {"role": "system", "content": sysmsg})
    steps = []
    text = ""
    for _ in range(AGENT_MAX_STEPS):
        text = str(_chat_plain(prov, msgs) or "")
        call, rest = _agent_take_tool(text)
        if not call:
            return {"text": _agent_strip(text), "steps": steps}
        name = str(call.get("name") or "")
        args = call.get("args") or {}
        try:
            res = _agent_exec(name, args, bid, confirmed=False)
        except Exception as e:
            res = {"ok": False, "error": str(e)[:400]}
        steps.append({"name": name, "args": args, "result": res})
        if res.get("need_confirm"):
            return {"text": rest or "这一步需要你确认。", "steps": steps, "pending": res}
        msgs.append({"role": "assistant", "content": text})
        msgs.append({"role": "user", "content": "工具结果：" + json.dumps(res, ensure_ascii=False)[:8000]})
    try:
        msgs.append({"role": "user", "content": "工具结果都在上面了。现在直接用中文给用户结论，"
                                                "不要再输出 <tool> 动作块。"})
        final = str(_chat_plain(prov, msgs) or "").strip()
    except Exception:
        final = ""
    return {"text": _agent_strip(final) or "已经做完这些步骤，结果见执行记录。", "steps": steps,
            "truncated": True}


def chat_skill_reply(body):
    """右侧技能卡：每条技能都真的调用模型/拆镜流水线，带画布上下文。"""
    body = body if isinstance(body, dict) else {}
    act = str(body.get("act") or "").strip()
    if act not in CHAT_SKILL_SYS:
        raise ValueError("没有这个技能：%s" % act[:40])
    text = str(body.get("text") or "").strip()
    model_id = str(body.get("model_id") or "").strip()
    board_ctx = _skill_board_context(str(body.get("b") or ""))

    if act == "split":
        if not text:
            raise ValueError("画布上没找到剧本。先贴一段剧本，或选中一段文本再点这个技能")
        sp = split_script(text, "", model_id)
        return {"act": act, "text": _skill_shots_text(sp),
                "shots": sp.get("shots") or [], "engine": sp.get("engine") or "",
                "model_used": sp.get("model_used") or {},
                "fell_back": bool(sp.get("fell_back")),
                "partial_fallback": bool(sp.get("partial_fallback")),
                "fallback_blocks": int(sp.get("fallback_blocks") or 0),
                "note": str(sp.get("note") or "")}

    prov = _agent_provider(model_id)
    if not prov:
        raise ValueError("还没配文本模型。打开「设置 → 模型」，加一条并填 Key")
    if not text and not board_ctx:
        raise ValueError("画布上还没有可用内容。先选中一个镜头，或直接把内容贴进来")
    sysmsg = CHAT_SKILL_SYS[act]
    if board_ctx:
        sysmsg += "\n\n【当前画布内容，按技能的需要处理它】\n" + board_ctx
    user = text or "请按上面的画布内容完成这项技能，直接给成稿。"
    out = _chat_plain(prov, [{"role": "system", "content": sysmsg},
                             {"role": "user", "content": user[:12000]}])
    return {"act": act, "text": str(out or "").strip(),
            "model": prov.get("model") or "", "provider": prov.get("name") or ""}


def chat_reply(body):
    """右侧对话窗口：拿选中的（或默认的）文本模型回一条话。
    带图片时按 vision 格式发；对面不认就降级成纯文本，并把 vision_dropped 标出来。"""
    prov = _agent_provider(str(body.get("model_id") or "").strip())
    if not prov:
        raise ValueError("还没配文本模型。打开「设置 → 模型」，加一条并填 Key")
    raw = body.get("messages")
    if not isinstance(raw, list) or not raw:
        raise ValueError("没有消息")
    msgs = []
    for m in raw[-20:]:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        text = str(m.get("content") or "").strip()
        if role in ("user", "assistant") and text:
            msgs.append({"role": role, "content": text[:12000]})
    if not msgs or msgs[-1]["role"] != "user":
        raise ValueError("最后一条得是用户消息")

    sysmsg = WB_CHAT_SYS if (prov.get("id") or "") == "a_wb_chat" else CHAT_SYS
    ctx = str(body.get("context") or "").strip()
    if ctx:
        sysmsg += "\n\n【用户当前画布上的内容，回答时可以参考】\n" + ctx[:6000]
    full = [{"role": "system", "content": sysmsg}] + msgs

    # ---- 附件图片：能发就按 vision 发，发不了就退回纯文本 ----
    parts = []
    for rel in (body.get("images") or [])[:3]:
        part = _img_part(rel)
        if part:
            parts.append(part)
    vision_dropped = False
    if parts:
        last = full[-1]
        full[-1] = {"role": "user",
                    "content": [{"type": "text", "text": last["content"]}] + parts}
        try:
            text = _chat_plain(prov, full)
        except ValueError:
            # 大多数“不支持多模态”的报错都落在这里：去掉图再试一次
            vision_dropped = True
            full[-1] = {"role": "user", "content": last["content"]}
            text = _chat_plain(prov, full)
    else:
        text = _chat_plain(prov, full)
    return {"text": text, "model": prov.get("model") or "", "provider": prov.get("name") or "",
            "vision_dropped": vision_dropped}


# ---------------------------------------------------------------- 流式对话（SSE）
# 推理模型（如 ModelScope 上的 DeepSeek-V4.1-Flash）把思考写在 delta.reasoning_content、
# 正文写在 delta.content。画布原来只支持一次性返回、且默认 enable_thinking=False，
# 思维链既拿不到也流不出来。这里补一条独立通道：逐块流式吐两路内容，前端分别展示。
# 老线路不受影响：只有 proto=openai 且 cfg.stream=true 的线路才走流式。
def _stream_enabled(prov):
    """这条 agent 线路是否走真流式（= 原生 function calling 派单）。

    默认对所有 OpenAI 兼容线路开启——用户不用去设置里手动打开开关，
    否则新建的模型默认不能派单，用户还以为是软件坏了。
    只有显式 cfg.stream == False 才关（给极个别只认非流式的老线路留后路）。
    """
    if not prov:
        return False
    if (prov.get("proto") or "openai") != "openai":
        return False
    cfg = prov.get("cfg") or {}
    return cfg.get("stream") is not False


def _chat_stream_events(prov, messages, timeout=180, temperature=0.7):
    """逐块产出 ('r', 思考增量) / ('c', 正文增量)。不关思考链。

    ModelScope / DeepSeek 的 reasoning_content 就是思考过程；绝不带
    enable_thinking=False（那是关思考的开关）。HTTP 错误与连接失败在此抛出，
    由上层 SSE 生成器转成 error 事件，前端能明确报错而不是一直转圈。
    """
    base = (prov.get("base") or "").rstrip("/")
    key = (prov.get("key") or "").strip()
    model = (prov.get("model") or "").strip()
    if not base or not key or not model:
        raise ValueError("文本模型接口没配全（地址 / Key / 模型名为空）")
    payload = {"model": model, "messages": messages,
               "temperature": temperature, "max_tokens": 6000, "stream": True}
    _llm_gate(prov)
    urls = _chat_urls(prov)
    for url in urls:
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + key})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                for raw in r:
                    line = raw.decode("utf-8", "ignore").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data or data == "[DONE]":
                        if data == "[DONE]":
                            break
                        continue
                    try:
                        d = json.loads(data)
                    except Exception:
                        continue
                    if d.get("error"):
                        e = d["error"]
                        raise ValueError(str((e.get("message") if isinstance(e, dict) else e) or e)[:300])
                    choices = d.get("choices") or []
                    if not choices:
                        continue
                    delta = (choices[0].get("delta") or {})
                    think = delta.get("reasoning_content")
                    if think is None:
                        think = delta.get("reasoning") or ""
                    content = delta.get("content") or ""
                    if isinstance(content, list):
                        content = "".join(str(x.get("text") or "") for x in content
                                          if isinstance(x, dict))
                    if think:
                        yield ("r", str(think))
                    if content:
                        yield ("c", str(content))
            return
        except urllib.error.HTTPError as e:
            if e.code == 404 and url != urls[-1]:
                continue                   # 地址少了 /v1，换候选端点重发
            raise


def _agent_tool_specs():
    """把画布 ops 转成 OpenAI function calling 的 tools 数组。

    schema 手写而非猜字段：模型填错参数会被 canvas_ops.validate_op 拦下，
    所以这里写清楚字段和取值范围，能显著降低无效调用。
    """
    def fn(name, desc, props, required=None):
        return {"type": "function", "function": {
            "name": name, "description": desc,
            "parameters": {"type": "object", "properties": props,
                           "required": required or []}}}

    s = lambda desc: {"type": "string", "description": desc}
    n = lambda desc: {"type": "number", "description": desc}
    # 枚举必须用真正的 enum，不能把"gen视频卡"这种说明塞进 description ——
    # 模型会把整串当成值传进来（实测踩过），enum 才能约束它只填代号。
    nt = lambda *vals: {"type": "string", "enum": list(vals),
                        "description": "节点类型，只能填枚举值"}
    return [
        fn("canvas_get_state", "读画布摘要：节点数、镜头卡、提示词、视口。想知道画布上有什么先调它", {}),
        fn("canvas_list_nodes", "按类型列出画布节点，拿到真实 id 与提示词。改节点前必须先调它拿 id", {
            "node_type": nt("genimg", "gen", "image", "video", "audio", "note"),
            "limit": {"type": "integer", "description": "最多返回几条，1~200，默认 30"},
        }),
        fn("canvas_get_nodes", "按 id 读取节点完整字段（提示词、生成参数、src、状态等）。list_nodes 只看摘要，要详情用这个", {
            "ids": {"type": "array", "items": {"type": "string"},
                    "description": "节点 id 数组，来自 canvas_list_nodes，最多 50 个"},
        }, ["ids"]),
        fn("canvas_view_image", "查看节点的图片画面：生图卡 genimg、图片 image、资产图都能看，返回图片让你真的看到内容。用户问'图里画了什么/生成效果如何/是否跑偏'时必须调它，不要用提示词脑补。只有视频卡 gen 没有图片时会提示", {
            "id": s("有出图的节点 id（genimg/image 类型），来自 canvas_list_nodes，不要猜"),
        }, ["id"]),
        fn("canvas_create_generation_flow", "一次建好整套生成流程：多个节点 + 它们之间的连线。适合'建一条 1 张参考图+3 个镜头的流水线'这类需求；连线用 items 的序号引用，不用猜新 id", {
            "items": {"type": "array", "description": "要新建的节点列表，1~12 个",
                      "items": {"type": "object", "properties": {
                          "node_type": nt("gen", "genimg", "note", "image"),
                          "name": s("节点标题"), "prompt": s("提示词"),
                          "x": n("横坐标"), "y": n("纵坐标"),
                      }, "required": ["node_type"]}},
            "connections": {"type": "array", "description": "连线，用 items 的下标（从 0 开始）",
                            "items": {"type": "object", "properties": {
                                "from_index": {"type": "integer", "description": "起点在 items 里的序号"},
                                "to_index": {"type": "integer", "description": "终点在 items 里的序号"},
                            }, "required": ["from_index", "to_index"]}},
        }, ["items"]),
        fn("canvas_add_node", "新建画布节点。建视频生成卡用 node_type='gen'，生图卡用 'genimg'；可同时带提示词。不要用它伪造已有内容", {
            "node_type": nt("gen", "genimg", "image", "video", "audio", "note", "frame"),
            "name": s("节点标题，如 #5 或镜头名"),
            "prompt": s("提示词内容，新建时可直接写入"),
            "x": n("横坐标"), "y": n("纵坐标"),
            "patch": {"type": "object", "description": "可选的额外字段（w/h/ratio/duration/resolution/model/imgModel/quality/genMode/refs）", "properties": {
                "w": n("宽度"), "h": n("高度"),
                "ratio": s("画幅如 16:9"), "duration": n("时长秒"),
                "resolution": s("分辨率如 768P"), "model": s("模型名"),
                "imgModel": s("生图模型名"), "quality": s("画质如 1K"),
                "genMode": s("生成模式"), "refs": {"type": "array", "items": {"type": "string"}, "description": "参考节点 id 列表"},
            }},
        }, ["node_type"]),
        fn("canvas_update_node", "改画布节点的字段。只能改白名单字段，业务状态改不了", {
            "id": s("节点 id，必须来自 canvas_list_nodes，不要猜"),
            "patch": {"type": "object", "description": "要改的字段", "properties": {
                "prompt": s("提示词"), "name": s("节点标题"), "text": s("正文"),
                "x": n("横坐标"), "y": n("纵坐标"), "w": n("宽度"), "h": n("高度"),
                "ratio": s("画幅如 16:9"), "duration": n("时长秒"),
                "resolution": s("分辨率如 768P"), "model": s("模型名"),
                "imgModel": s("生图模型名"), "quality": s("画质如 1K"),
            }},
        }, ["id", "patch"]),
        fn("canvas_insert_media", "把已有图片或媒体放到画布上，新增一个节点。用户上传的图用消息末尾【本次上传的图片】清单里的 /media/ 路径当 src", {
            "src": s("用【本次上传的图片】清单里的真实 /media/ 路径，或 http(s) 地址；不要猜文件名"),
            "name": s("节点标题"), "x": n("横坐标"), "y": n("纵坐标"),
            "node_type": nt("image", "genimg", "video"),
        }, ["src"]),
        fn("canvas_connect_nodes", "把画布上两个节点用线连起来", {
            "from_id": s("起点节点 id"), "to_id": s("终点节点 id"),
        }, ["from_id", "to_id"]),
        fn("canvas_delete_node", "删除画布上的节点，相关连线一并清掉", {
            "id": s("节点 id"),
        }, ["id"]),
        fn("canvas_set_view", "移动或缩放画布视口", {
            "x": n("横向位置"), "y": n("纵向位置"), "k": n("缩放比例 0.1~5"),
        }),
        fn("board_queue", "把镜头排进队列开跑。会花钱，调用后需用户确认", {
            "force": {"type": "boolean", "description": "是否把已有片的镜头也重跑"},
        }),
    ]


def _chat_stream_tool_events(prov, messages, tools, timeout=180, temperature=0.7):
    """带 function calling 的流式请求。

    逐块产出 ('r', 思考增量) / ('c', 正文增量) / ('F', [tool_calls])。
    工具调用的 arguments 是分片的（一个字一块），必须按 index 累积后
    在流结束时一次性产出，不能边收边执行。模型不支持 tools 时会抛错，
    由上层降级回没有工具的普通流式聊天。
    """
    base = (prov.get("base") or "").rstrip("/")
    key = (prov.get("key") or "").strip()
    model = (prov.get("model") or "").strip()
    if not base or not key or not model:
        raise ValueError("文本模型接口没配全（地址 / Key / 模型名为空）")
    payload = {"model": model, "messages": messages, "tools": tools,
               "tool_choice": "auto", "temperature": temperature,
               "max_tokens": 6000, "stream": True}
    _llm_gate(prov)
    urls = _chat_urls(prov)
    for url in urls:
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + key})
        calls = {}
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                for raw in r:
                    line = raw.decode("utf-8", "ignore").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data or data == "[DONE]":
                        break
                    try:
                        d = json.loads(data)
                    except Exception:
                        continue
                    if d.get("error"):
                        e = d["error"]
                        raise ValueError(str((e.get("message") if isinstance(e, dict) else e) or e)[:300])
                    choices = d.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    think = delta.get("reasoning_content")
                    if think is None:
                        think = delta.get("reasoning") or ""
                    content = delta.get("content") or ""
                    if isinstance(content, list):
                        content = "".join(str(x.get("text") or "") for x in content
                                          if isinstance(x, dict))
                    if think:
                        yield ("r", str(think))
                    if content:
                        yield ("c", str(content))
                    for piece in (delta.get("tool_calls") or []):
                        if not isinstance(piece, dict):
                            continue
                        idx = int(piece.get("index") or 0)
                        slot = calls.setdefault(idx, {"id": "", "type": "function",
                                                      "function": {"name": "", "arguments": ""}})
                        if piece.get("id"):
                            slot["id"] = str(piece["id"])
                        if piece.get("type"):
                            slot["type"] = str(piece["type"])
                        f = piece.get("function") or {}
                        if f.get("name"):
                            slot["function"]["name"] += str(f["name"])
                        if f.get("arguments"):
                            slot["function"]["arguments"] += str(f["arguments"])
            break
        except urllib.error.HTTPError as e:
            if e.code == 404 and url != urls[-1]:
                continue                   # 地址少了 /v1，换候选端点重发
            raise
    if calls:
        ready = []
        for idx in sorted(calls):
            c = calls[idx]
            if not c["function"].get("name"):
                continue
            try:
                json.loads(c["function"]["arguments"] or "{}")
            except Exception:
                continue          # 参数没拼完整就丢掉，不执行半截指令
            ready.append(c)
        if ready:
            yield ("F", ready)


def _stream_messages(body, sysmsg, limit=16):
    """把前端对话历史规整成 system + 最近 N 轮，避免超长上下文。

    带附件图片时：把图片按 vision 格式拼进最后一条用户消息，同时在文本里
    写明每张图的真实 /media/ 路径 —— 模型要靠这个路径调 canvas_insert_media，
    不能让它照着界面显示名去猜。
    """
    raw = body.get("messages")
    if not isinstance(raw, list) or not raw:
        raise ValueError("没有消息")
    msgs = []
    for m in raw[-limit:]:
        if not isinstance(m, dict):
            continue
        role, text = m.get("role"), str(m.get("content") or "").strip()
        if role in ("user", "assistant") and text:
            msgs.append({"role": role, "content": text[:12000]})
    if not msgs:
        raise ValueError("没有消息")

    images = [str(x) for x in (body.get("images") or []) if x][:3]
    parts = [p for p in (_img_part(u) for u in images) if p]
    if parts and msgs[-1]["role"] == "user":
        # 真实路径清单：/media/xxx（上传接口返回的 url，服务端已改名落盘）
        path_note = "\n\n【本次上传的图片，真实可用路径如下，放画布时直接用这些 src，不要猜文件名】\n"
        path_note += "\n".join("- " + u for u in images)
        old = msgs[-1]["content"]
        text_part = {"type": "text", "text": old[:12000] + path_note}
        try:
            msgs[-1] = {"role": "user", "content": [text_part] + parts}
        except Exception:
            pass
    return [{"role": "system", "content": sysmsg}] + msgs


def agent_stream_reply(body):
    """SSE 生成器。

    流式线路：逐字回思考/正文，支持原生 function calling 多步循环
    （模型→工具→结果回灌→继续），每步推 'tool' 事件给前端。
    模型不支持 tools 时自动降级成无工具的流式聊天；老线路仍一次性回 done。
    """
    body = body if isinstance(body, dict) else {}
    prov = _agent_provider(str(body.get("model_id") or "").strip())
    if not prov:
        raise ValueError("还没配文本模型。打开「设置 → 模型」，加一条并填 Key")
    bid = str(body.get("b") or (_read_index().get("active") or "")).strip()
    bid = bid if bid_ok(bid) else ""

    # 带图也走 function calling：_stream_messages 已把图片真实 /media/ 路径写进消息，
    # 模型可直接拿它调 canvas_insert_media，不用再猜文件名。
    if _stream_enabled(prov):
        sysmsg = CHAT_SYS + (
            "\n\n你可以直接操作画布：用户说要改提示词、放图片、连线、删除节点、移动视口时，"
            "调用对应工具，不要只在对话里描述。改节点前先用 canvas_list_nodes 拿真实 id。"
            "canvas_list_nodes 只给摘要，问到模型/生成参数/完整提示词等细节时，"
            "必须接着调 canvas_get_nodes 读详情，不要说'看不到'或反问用户；"
            "用户要描述/判断画布上已有图片的内容时，直接调 canvas_view_image，"
            "你会看到真实画面，不要反问用户要不要看；"
            "要一次建整套流程（多节点+连线）用 canvas_create_generation_flow。"
            "用户上传的图片，真实路径写在消息末尾的【本次上传的图片】清单里，"
            "放画布时直接用那个 /media/ 路径当 src，绝不猜测或编造文件名。"
            "需要连续做几步时（先找节点再读详情/看图/改字段），一口气把工具调完，"
            "不要中途停下来问用户要不要继续。工具结果回来后，用中文简短说明做了什么。")
        ctx = str(body.get("context") or "").strip()
        if ctx:
            sysmsg += "\n\n【用户当前画布上的内容，回答时可以参考】\n" + ctx[:6000]
        msgs = _stream_messages(body, sysmsg)
        tools = _agent_tool_specs()
        think_parts, ans_parts, steps = [], [], []
        pending = {}

        for _step in range(6):
            step_think, step_ans, calls = [], [], []
            try:
                events = _chat_stream_tool_events(prov, msgs, tools)
                for kind, piece in events:
                    if kind == "F":
                        calls = piece
                        continue
                    (step_think if kind == "r" else step_ans).append(piece)
                    yield {"t": kind, "v": piece}
            except (ValueError, urllib.error.URLError, TimeoutError) as e:
                # 模型不接受原生 tools（或流断）。
                # 还没吐出任何内容时（多半是 tools 参数被直接拒），先退回
                # 文本协议派单 agent_reply —— 让不支持 function calling 的
                # 模型也保留派单能力，而不是直接变成"只能聊天"。
                if _step == 0 and not calls and not step_think and not step_ans:
                    try:
                        fb = agent_reply(body)
                        yield {"t": "done", "text": fb.get("text") or "",
                               "steps": fb.get("steps") or [],
                               "pending": fb.get("pending") or {},
                               "truncated": bool(fb.get("truncated")),
                               "streamed": False, "dispatch_fallback": True}
                        return
                    except Exception:
                        pass
                # 已经吐了内容 / 文本协议也失败 → 降级成无工具流式，至少能聊天
                if _step == 0 and not calls:
                    for kind, piece in _chat_stream_events(prov, msgs):
                        (step_think if kind == "r" else step_ans).append(piece)
                        yield {"t": kind, "v": piece}
                    calls = []
                else:
                    yield {"t": "error", "v": str(e)[:300]}
                    return

            think_parts.extend(step_think)
            ans_parts.extend(step_ans)

            if not calls:
                break

            # assistant 这条必须带 tool_calls 原样回灌，否则下一轮模型找不到调用记录
            msgs.append({"role": "assistant", "content": "".join(step_ans)[:4000],
                         "tool_calls": calls})
            for c in calls:
                fn = c.get("function") or {}
                name = str(fn.get("name") or "").strip()
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except Exception:
                    args = {}
                args = args if isinstance(args, dict) else {}
                try:
                    res = _agent_exec(name, args, bid, confirmed=False)
                except Exception as e:
                    res = {"ok": False, "error": str(e)[:400]}
                # _vision 是几 MB 的 data URL，只给模型看，不发前端、不进历史
                public_res = {k: v for k, v in res.items() if not k.startswith("_")} \
                    if isinstance(res, dict) else res
                if res.get("need_confirm"):
                    pending = res.get("action") or {}
                    yield {"t": "tool", "name": name, "args": args,
                           "result": public_res, "need_confirm": True,
                           "preview": res.get("preview") or ""}
                else:
                    steps.append({"name": name, "args": args, "result": public_res})
                    yield {"t": "tool", "name": name, "args": args, "result": public_res}
                if res.get("ok"):
                    # 不同工具返回结构不一样：get_state 给 result 字符串，
                    # list_nodes 给 count/nodes，写操作给 result 数组。
                    # 只取 result 会把节点列表丢掉，模型就以为画布是空的。
                    if "result" in res and len(res) == 2:
                        brief = res["result"]
                        content = brief if isinstance(brief, str) else json.dumps(
                            brief, ensure_ascii=False)
                    else:
                        content = json.dumps(
                            {k: v for k, v in res.items()
                             if k != "ok" and not k.startswith("_")},
                            ensure_ascii=False)
                else:
                    # 失败必须把原因回灌，否则模型只看得到 "null"，会继续瞎调
                    content = "失败：" + str(res.get("error") or "未知原因")
                # canvas_view_image：把图片作为多模态 content 回灌，模型才真看到画面。
                # text 部分仍保留路径等元信息，图片部分走 vision data URL。
                vision = res.get("_vision")
                if vision:
                    meta = {"ok": True, "id": res.get("id"), "name": res.get("name"),
                            "src": res.get("src"), "note": "下图是该节点的实际画面"}
                    msgs.append({"role": "tool", "tool_call_id": c.get("id") or name,
                                 "content": [
                                     {"type": "text",
                                      "text": json.dumps(meta, ensure_ascii=False)[:2000]},
                                     {"type": "image_url",
                                      "image_url": {"url": vision}},
                                 ]})
                else:
                    msgs.append({"role": "tool", "tool_call_id": c.get("id") or name,
                                 "content": content[:4000]})

            if pending:
                break
            msgs.append({"role": "user", "content":
                         "工具都执行完了。用中文简短说明做了什么，不要再调用工具。"})
        else:
            ans_parts.append("\n（已达最大执行步数，剩下的没有继续）")

        reason = "".join(think_parts)
        text = "".join(ans_parts).strip() or reason.strip()
        yield {"t": "done", "text": text, "reasoning": reason,
               "steps": steps, "pending": pending, "streamed": True,
               "model": prov.get("model") or "", "provider": prov.get("name") or ""}
        return
    res = agent_reply(body)
    yield {"t": "done", "text": res.get("text") or "", "steps": res.get("steps") or [],
           "pending": res.get("pending") or {}, "truncated": bool(res.get("truncated")),
           "vision_dropped": bool(res.get("vision_dropped")), "streamed": False}


def chat_skill_stream_reply(body):
    """技能卡 SSE 生成器：拆镜是重活，仍走原流水线一次性回；其余可流式。"""
    body = body if isinstance(body, dict) else {}
    act = str(body.get("act") or "").strip()
    if act not in CHAT_SKILL_SYS:
        raise ValueError("没有这个技能：%s" % act[:40])
    if act == "split":
        res = chat_skill_reply(body)
        yield {"t": "done", "text": res.get("text") or "", "shots": res.get("shots") or [],
               "engine": res.get("engine") or "", "model_used": res.get("model_used") or {},
               "fell_back": bool(res.get("fell_back")),
               "partial_fallback": bool(res.get("partial_fallback")),
               "fallback_blocks": int(res.get("fallback_blocks") or 0),
               "note": res.get("note") or "", "streamed": False}
        return
    prov = _agent_provider(str(body.get("model_id") or "").strip())
    if not prov:
        raise ValueError("还没配文本模型。打开「设置 → 模型」，加一条并填 Key")
    text = str(body.get("text") or "").strip()
    board_ctx = _skill_board_context(str(body.get("b") or ""))
    if not text and not board_ctx:
        raise ValueError("画布上还没有可用内容。先选中一个镜头，或直接把内容贴进来")
    if _stream_enabled(prov):
        sysmsg = CHAT_SKILL_SYS[act]
        if board_ctx:
            sysmsg += "\n\n【当前画布内容，按技能的需要处理它】\n" + board_ctx
        user = text or "请按上面的画布内容完成这项技能，直接给成稿。"
        think_parts, ans_parts = [], []
        for kind, piece in _chat_stream_events(
                prov, [{"role": "system", "content": sysmsg},
                       {"role": "user", "content": user[:12000]}]):
            (think_parts if kind == "r" else ans_parts).append(piece)
            yield {"t": kind, "v": piece}
        reason = "".join(think_parts)
        yield {"t": "done", "text": "".join(ans_parts).strip() or reason.strip(),
               "reasoning": reason, "model": prov.get("model") or "",
               "provider": prov.get("name") or "", "streamed": True}
        return
    res = chat_skill_reply(body)
    yield {"t": "done", "text": res.get("text") or "", "streamed": False,
           "model": res.get("model") or "", "provider": res.get("provider") or ""}


def _repair_json(t):
    """模型输出被 max_tokens 截断时，把最后一条不完整的项砍掉再补齐括号。

    GLM 这类模型写满 token 会停在一半（"desc":"28岁女性，鹅蛋脸薄"），
    严格解析必然失败，于是整份清单被丢掉 —— 用户看到的就是「模型没给出可用的清单」。
    这里退一步：能救回来几条就救几条。
    """
    s = (t or "").strip()
    if not s:
        return None
    # 去掉尾部没闭合的字符串和半截对象：从后往前找最后一个完整的分隔符
    for cut in range(len(s), max(0, len(s) - 400), -1):
        head = s[:cut].rstrip()
        head = head.rstrip(",，")
        # 补上没闭合的引号、方括号、花括号
        fixed = head
        quotes = fixed.count('"') - fixed.count('\\"')
        if quotes % 2:
            fixed += '"'
        for ch, cl in (("{", "}"), ("[", "]")):
            opens, closes = fixed.count(ch), fixed.count(cl)
            fixed += cl * max(0, opens - closes)
        try:
            got = json.loads(fixed)
            if isinstance(got, dict):
                return got
        except Exception:
            continue
    return None


def _pick_json(text):
    """从模型回话里把 JSON 抠出来（可能裹了 ```json 或前后有废话）"""
    t = (text or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    try:
        return json.loads(t)
    except Exception:
        pass
    a, b = t.find("{"), t.rfind("}")
    if a >= 0 and b > a:
        try:
            return json.loads(t[a:b + 1])
        except Exception:
            pass
    # 截断/半截的情况：抢救一下
    if a >= 0:
        return _repair_json(t[a:])
    return _repair_json(t)


def _join_cn(*parts):
    """用中文逗号拼提示词，顺手丢掉空段（否则会出现「，，」）"""
    out = []
    for p in parts:
        s = str(p or "").strip().strip("，,。.；; ")
        if s:
            out.append(s)
    return "，".join(out)


PRI0S = ("P0", "P1", "P2")


def prio_norm(v, shot=None, idx=0, total=0):
    """把模型给的分级规整成 P0/P1/P2。模型忘了给就按本地规则猜。"""
    s = str(v or "").strip().upper()
    if s in PRI0S:
        return s
    if s.startswith("P"):
        s = s[1:]
    if s in ("0", "1", "2"):
        return "P" + s
    if not shot:
        return "P1"                    # 连镜头内容都没有，别乱猜
    return prio_guess(shot, idx, total)


def prio_guess(shot, idx=0, total=0):
    """没有分级时的本地判定：台词和特写 → P0，空镜过场 → P1/P2。

    关键在分清「有人在演」和「只有环境」：
    有人物（代词、身体部位）就是叙事镜（P1），
    纯环境又短 → 过场空镜（P2）。
    """
    dlg = str((shot or {}).get("dialogue") or "").strip()
    desc = str((shot or {}).get("desc") or "").strip()
    size = str((shot or {}).get("size") or "").strip()
    if not desc and not dlg:
        return "P1"                       # 什么都没有，别乱猜成过场
    # 特写 + 有台词 = 情绪戏，必属关键镜
    if dlg and size in ("特写", "近景"):
        return "P0"
    if dlg:
        return "P0" if total and idx < max(1, int(total * 0.3)) else "P1"
    # 画面里有人 → 叙事镜，不管多短
    if any(w in desc for w in ("他", "她", "我", "你", "人", "手", "眼", "脸",
                               "头", "身", "指", "掌", "脚")):
        return "P1"
    # 纯环境、又短 → 空镜过场
    if len(desc) <= 20:
        return "P2"
    return "P1"


def prio_rank(p):
    """P0 → 0（最先跑），P2 → 2。"""
    p = str(p or "P1").strip().upper()
    if p in PRI0S:
        return PRI0S.index(p)
    return 1


def prio_candidates(p, cands_p0=1):
    """这一级出几个候选：关键镜多出几版挑最顺滑的，过场镜出一版就够。"""
    p = str(p or "P1").strip().upper()
    if p == "P0":
        return max(1, min(4, int(cands_p0 or 2)))
    return 1


# 镜头分级的调度策略：哪一级走哪条线路、几版候选、要不要质检、失败多试几次
def tiers_load():
    """分级调度配置。

    p0      —— 关键镜（P0）专用线路，高配，贵一点但稳
    p2      —— 过场镜（P2）省成本线路，能便宜就便宜
    candsP0 —— 关键镜出几版候选
    qaP2    —— 过场镜是否也跑质检（P2 太多就关掉，省额度）
    retryP0 —— 关键镜失败多试几次（默认比普通镜多）
    chain   —— 尾帧衔接方式：scene=同场次内串行 / all=全片串行 / off=不接
    """
    d = {"p0": "", "p2": "", "candsP0": 1, "qaP2": True,
         "retryP0": 4, "chain": "scene"}
    try:
        with open(TIERS_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            for k in ("p0", "p2"):
                d[k] = str(raw.get(k) or "").strip()
            for k in ("candsP0", "retryP0"):
                try:
                    d[k] = int(raw.get(k))
                except Exception:
                    pass
            d["qaP2"] = bool(raw.get("qaP2"))
            ch = str(raw.get("chain") or "scene").strip().lower()
            d["chain"] = ch if ch in ("scene", "all", "off") else "scene"
    except Exception:
        pass
    # 默认一镜一版：双候选等于把视频费用翻倍，先出片、看报告再补拍更划算。
    # 存量的 candsP0=2 是旧默认，迁移一次成 1（改过的就不再动）。
    if not d.get("candsMigrated") and int(d.get("candsP0") or 0) == 2:
        d["candsP0"] = 1
        d["candsMigrated"] = True
        try:
            tiers_save({"candsP0": 1, "candsMigrated": True})
        except Exception:
            pass
    d["candsP0"] = max(1, min(4, int(d.get("candsP0") or 1)))
    d["retryP0"] = max(1, min(6, int(d.get("retryP0") or 4)))
    return d


def tiers_save(patch):
    d = tiers_load()
    if isinstance(patch, dict):
        for k in ("p0", "p2"):
            if k in patch:
                d[k] = str(patch.get(k) or "").strip()
        for k in ("candsP0", "retryP0"):
            if k in patch:
                try:
                    d[k] = int(patch.get(k))
                except Exception:
                    pass
        if "qaP2" in patch:
            d["qaP2"] = bool(patch.get("qaP2"))
        if "chain" in patch:
            ch = str(patch.get("chain") or "").strip().lower()
            d["chain"] = ch if ch in ("scene", "all", "off") else d["chain"]
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = TIERS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        os.replace(tmp, TIERS_FILE)
    except Exception as e:
        log_gen("")
    return d


def tiers_public():
    """给前端看：线路 id → 名字。"""
    d = tiers_load()
    by = {it.get("id"): it for it in (_PROV.get("items") or [])}
    def nm(pick):
        # 存的是「线路id|模型名」，名字只看线路那一半
        pid = str(pick or "").split("|", 1)[0].strip()
        it = by.get(pid)
        return (it.get("name") or pid) if it else ""
    d["p0Name"] = nm(d.get("p0"))
    d["p2Name"] = nm(d.get("p2"))
    return d


def _is_non_drama(line):
    """判断一行是不是非剧情内容（不该单独成镜）：标题 / 元信息 / 人物表 / 场景时间头。"""
    s = (line or "").strip()
    if not s:
        return True
    # 元信息行：类型：/ 时长：/ 场景：/ 风格： 等
    if re.match(r"^(类型|时长|风格|题材|基调|受众|集数|篇幅)\s*[:：｜|]", s):
        return True
    # 字幕/旁白提示行：不是画面里的动作
    if re.match(r"^(字幕|字幕组|演职员|制作|出品)\s*[:：]", s):
        return True
    # 分块拆镜时注入的精简人物表：「人物：甲｜28岁；乙｜40岁」「角色：甲、乙」
    if re.match(r"^(人物|角色)\s*[:：]", s):
        return True
    # 「甲｜28岁」这种两栏人物行（原人物表压掉身份后只剩两栏，别让它成镜头）
    if re.match(r"^[\w\u4e00-\u9fa5·]{1,8}[｜|][^｜|]{1,12}\s*[。.]?\s*$", s):
        return True
    # 人物表行：名字｜年龄｜身份…（含多个 ｜ 竖线），或整行是"人物/角色"标题
    if s in ("人物", "角色", "人物表", "角色表", "人物介绍", "角色介绍"):
        return True
    if s.count("｜") >= 2 or s.count("|") >= 2:
        return True
    # 剧本大标题：《xxx》单独一行
    if re.match(r"^《[^》]+》\s*$", s):
        return True
    # 场景时间头：场1 内景·办公区·白天（0:00-0:25）—— 只留场景名并入镜头，不单独成镜
    if re.match(r"^第?\s*[0-9一二三四五六七八九十百]+\s*场\s", s) or \
       re.match(r"^(内景|外景|场景|场次)\s", s):
        return True
    return False


def _scene_of(line):
    """从场景头行里提取场景名（去掉时间码），不是场景头返回空串。"""
    s = (line or "").strip()
    m = re.match(r"^(?:第?\s*[0-9一二三四五六七八九十百]+\s*场\s*)?"
                 r"((?:内景|外景)[^（(]*|场景[^：:]*?办[^（(]*|[^（(]*?[·\-][^（(]*)"
                 r"[（(]?\s*[0-9:：\-—.]+[）)]?\s*$", s)
    if m:
        return m.group(1).strip(" 　·-—")
    m2 = re.match(r"^第?\s*[0-9一二三四五六七八九十百]+\s*场\s+(.+)$", s)
    if m2:
        return re.sub(r"[（(].*?[）)]", "", m2.group(1)).strip(" 　·-—")
    return ""


def _manner_to_action(manner):
    """把括号里的语气/状态词转成可见动作；本身就是动作的（如'没抬头，把纸摞齐'）原样保留。"""
    m = (manner or "").strip()
    if not m:
        return ""
    if "画外音" in m or "免提" in m:
        return "声音从电话免提里传出"
    if "打断" in m:
        return "抬手打断对方"
    if "看都没看" in m or "看都没看他" in m:
        return "目光没有看过去"
    # 其余：居高临下/声音发飘/一字一句/冷笑… 保留原词，视频模型能据此给出神态动作
    return m


def _parse_beat_line(line):
    """把一行剧本拆成 (画面描述, 台词)。
    画面里绝不保留「人名：」前缀、括号腔、编剧标签；台词单独进 dialogue。
       （开场即冲突：一叠文件摔在桌上） -> ('一叠文件摔在桌上', '')
       王振（居高临下）：林晚，三年……  -> ('王振居高临下地看着她', '林晚，三年……')
       林晚：所以呢？                    -> ('林晚开口', '所以呢？')
    """
    s = re.sub(r"\s+", " ", (line or "").strip())
    if not s:
        return "", ""
    # 纯转场/黑场词不是画面
    if s.strip("。！？；.,， ") in ("黑场", "淡出", "切黑", "转场", "完", "全剧终"):
        return "", ""
    # 纯括号舞台说明
    if s[0] in "（(" and s[-1] in "）)":
        act = s[1:-1].strip()
        act = re.sub(r"^[^，,。！？]{1,10}[：:]\s*", "", act)  # 去「开场即冲突：」标签
        act = act.strip(" 。！？；")
        if act in ("黑场", "淡出", "切黑", "转场"):
            return "", ""
        return act, ""
    # 说话人（语气/动作）：台词
    m = re.match(r"^([^：:（）()]{1,8})[（(]([^）)]+)[）)][：:]\s*(.+)$", s)
    if m:
        who, manner, dlg = m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
        return _join_cn(who, _manner_to_action(manner)), dlg
    # 说话人：台词
    m = re.match(r"^([^：:（）()]{1,8})[：:]\s*(.+)$", s)
    if m:
        return _join_cn(m.group(1).strip(), "开口说话"), m.group(2).strip()
    # 普通叙述行：句号统一成逗号，画面描述是一整句连贯动作
    return s.strip(" 。！？；").replace("。", "，").replace("！", "，").replace("？", "，"), ""


CAM_SENTENCE = {
    "固定机位": "镜头保持固定",
    "缓慢推近": "镜头缓慢推近",
    "横向平移": "镜头横向平移",
    "跟随移动": "镜头跟随主体移动",
    "轻微上升": "镜头轻微上升",
}


def _fallback_framing(vis, dialogue, i):
    """r5：本地兜底的景别/运镜按内容选，不再纯粹按序号轮转出「每三镜一个中景」。"""
    v = str(vis or "")
    if dialogue and len(str(dialogue)) >= 12:
        return "中近景", "缓慢推近"
    if any(k in v for k in ("群", "众人", "人群", "队伍", "观众")):
        return "远景", "固定机位"
    if any(k in v for k in ("跑", "冲", "追", "摔", "滚", "扑", "退")):
        return "全景", "跟随移动"
    if dialogue:
        return "中景", "缓慢推近"
    return SHOT_SIZES[i % len(SHOT_SIZES)], SHOT_CAMS[i % len(SHOT_CAMS)]


def _fallback_sentence(scene, desc, size, cam, style):
    """r5：兜底文案写成两句能读通的中文镜头描述，不再是
    「场景，剧本原句，机位，景别，风格」这种逗号硬串的标签清单。"""
    d = re.sub(r"[\s，,。；;、]+$", "", str(desc or "").strip())[:200] or "画面保持静止"
    sc = str(scene or "").strip()
    # 场景头偶尔没被 _scene_of 认出来、混进了剧情行（如 "场3 外景·街口·夜"），
    # 把它提到句首，别让「全景，场3…」这种倒装读着别扭。
    m = re.match(r"^(场\s*\d+\s*[^，,]{1,24})[，,]\s*(.+)$", d)
    if m:
        sc = sc or m.group(1).strip()
        d = m.group(2).strip()
    place = (sc + "，") if sc and sc not in d else ""
    move = CAM_SENTENCE.get(cam, "镜头%s" % cam)
    look = ("，整体呈%s质感" % str(style).strip("，,。 ")) if style else ""
    return "%s%s，%s。%s%s。" % (place, size, d, move, look)


def split_rules(text, style=""):
    """本地拆镜兜底（模型不可用时使用）：按场次把剧情行合并成有语义的镜头。

    质量不如模型，但绝不能像逐句硬切那样把元信息/人物表当镜头、切出几十个 4 秒碎片。
    规则：跳过非剧情行 → 记录当前场景 → 每行拆成(画面/台词) → 按场次合并成完整节拍
    → 时长按内容 4-10 秒，不要全一样。
    """
    text = (text or "").strip()
    if not text:
        return []

    # 逐行归类：场景头 / 非剧情 / 剧情，并当场拆成 (画面, 台词)
    scene = ""
    items = []   # (scene, visual, dialogue)
    for raw in re.split(r"[\r\n]+", text):
        s = raw.strip()
        if not s:
            continue
        sc = _scene_of(s)
        if sc:
            scene = sc
            continue
        if _is_non_drama(s):
            continue
        vis, dlg = _parse_beat_line(s)
        if vis or dlg:
            items.append((scene, vis, dlg))
    if not items:
        # 极端情况：整段没有换行
        vis, dlg = _parse_beat_line(text)
        items = [("", vis or text, dlg)]

    # 把相邻剧情行合并成 beats：每块 2-4 行 / 约 90 字，场景切换另起一块
    beats = []   # {scene, vis:[], dlg:[], n, length}
    cur = None
    for sc, vis, dlg in items:
        need_new = (cur is None or sc != cur["scene"]
                    or cur["n"] >= 3 or cur["length"] >= 70)
        if need_new:
            if cur:
                beats.append(cur)
            cur = {"scene": sc, "vis": [], "dlg": [], "n": 0, "length": 0}
        if vis:
            cur["vis"].append(vis)
        if dlg:
            cur["dlg"].append(dlg)
        cur["n"] += 1
        cur["length"] += len(vis) + len(dlg)
    if cur:
        beats.append(cur)

    # 太短的尾块并进上一块，避免"半句一个镜头"；跨场景绝不合并（否则整场戏被吞）
    merged = []
    for b in beats:
        same_scene = merged and merged[-1]["scene"] == b["scene"]
        if same_scene and (b["length"] < 30 or
                           (len(merged) < len(beats) - 1 and b["length"] < 50)):
            p = merged[-1]
            p["vis"] += b["vis"]
            p["dlg"] += b["dlg"]
            p["length"] += b["length"]
        else:
            merged.append(b)
    beats = merged

    shots = []
    n = len(beats)
    for i, b in enumerate(beats):
        sc = b["scene"]
        dialogue = " ".join(b["dlg"]).strip()
        # 画面描述：只拼接可见动作，绝不带「人名：」/括号/元信息
        desc = _join_cn(*b["vis"])
        desc = re.sub(r"\s+", " ", desc).strip().rstrip("。！？；!?; ")[:260]
        # 时长：按内容 4-10 秒，关键块（对白多/动作长）更长；避免全部一样
        ln = b["length"]
        base = 5 if ln < 55 else (7 if ln < 110 else 9)
        if len(b["dlg"]) >= 3:
            base += 1
        dur = max(4, min(10, base))
        size, cam = _fallback_framing(" ".join(b["vis"]), dialogue, i)
        light = SHOT_LIGHTS[i % len(SHOT_LIGHTS)]   # 只用于首帧图提示词
        sh = {
            "no": i + 1,
            "scene": sc,
            "size": size,
            "cam": cam,
            "dur": dur,
            "desc": desc,
            "dialogue": dialogue[:160],
        }
        sh["prio"] = prio_guess(sh, i, n)
        sh["first_frame"] = _join_cn(sc, desc[:60], size, light, style, "干净构图，无文字")
        sh["prompt"] = _fallback_sentence(sc, desc, size, cam, style)
        # r5：lint 据此标 needs_review。本地兜底不是模型拆镜结果，
        # 让人一眼看出这批镜头该重跑，别直接拿去付费生成。
        sh["local_fallback"] = True
        shots.append(sh)
    return shots


# ─────────────────────────────────────────────────────────────────────────────
# 拆镜后处理：本地精算时长 + H3 提示词二次加工（纯本地、零成本、确定性）
# 模型只负责"拆"，这两步把 AI 不擅长又拖慢速度的确定性工作接过来。

def _dialogue_chars(text):
    """台词有效字数：去掉说话人名、语气括号、标点，只数真正要说出来的字。"""
    s = str(text or "")
    s = re.sub(r"[\u4e00-\u9fa5A-Za-z]{1,4}\s*[（(][^）)]*[）)]\s*[:：]", "", s)  # 王振（抬高）：xxx
    s = re.sub(r"^[\u4e00-\u9fa5A-Za-z]{1,4}\s*[:：]", "", s)                     # 王振：xxx
    s = re.sub(r"[（(][^）)]*[）)]", "", s)                                        # 括号语气
    s = re.sub(r"[，。！？、；：,\.!\?;:\s「」“”\"'…—\-]", "", s)                # 标点
    return len(s)


def _speed_of(shot):
    """按台词语气词选语速档：怒/喊最快，沉重一字一句最慢。"""
    dlg = str((shot or {}).get("dialogue") or "")
    for key in ("raged", "fast", "slow"):     # 强语气优先
        for hint in _SPEED_HINTS[key]:
            if hint in dlg:
                return SPEED_TABLE[key]
    return SPEED_TABLE["normal"]


def refine_durations(shots, script="", max_sec=15):
    """按台词字数精算每镜时长，回写 dur。纯本地，模型自报的 dur 一律被覆盖。

    「切在哪儿」交给模型判断，「这一镜几秒」由这里算：说话时长 = 有效字数 / 语速，
    再加表演停顿余量；无台词镜按画面动作量给。

    上限只有一个来源：shot_cap_sec(max_sec) —— 当前视频线路的 maxSec。
    软上限 10 秒是刻意的质量策略（超过 10 秒出片质量明显下降），保留，
    但线路只有 5 秒时它自动让位，不会再算出 7~10 秒去撞 5 秒线路。
    """
    hard = shot_cap_sec(max_sec=max_sec)
    soft = min(10, hard)
    out = []
    for i, s in enumerate(shots):
        s = dict(s)
        chars = _dialogue_chars(s.get("dialogue"))
        if chars:
            speed = _speed_of(s)
            speak = chars / speed
            # 表演余量：起手+收尾停顿 1.2 秒；长台词按 0.15 秒/句补呼吸
            beats = len(re.findall(r"[。！？!?]", str(s.get("dialogue")))) or 1
            need = speak + 1.2 + min(beats - 1, 3) * 0.15
        else:
            # 无台词：按画面字数估动作时长，空镜短、复杂动作长
            vlen = len(str(s.get("desc") or ""))
            need = 4.0 if vlen < 24 else (5.5 if vlen < 60 else 7.0)
            # r3：beat 只给无台词镜一点节奏偏置（反转/爽点短、悬念/收束留白）。
            # 台词镜以字数精算为准，绝不让节拍把长台词砍短。
            need += float(beat_language(s.get("beat")).get("dur_bias") or 0)
        ideal = int(round(max(4, min(hard, need))))
        if ideal > soft:
            s["dur"] = soft
            s["dur_warn"] = ("台词约%d字需~%ds，超单镜%d秒软上限（线路上限%d秒），建议拆成两镜"
                             % (chars, ideal, soft, hard))
        else:
            s["dur"] = ideal
        s["dur_basis"] = "%d字/%s" % (chars, ("%.1f字秒" % _speed_of(s)) if chars else "动作镜")
        s["dur_cap"] = hard
        out.append(s)
    # 防止相邻镜全一样：连续 3 镜同 dur 时，中间那镜 ±1（仍受线路上限约束）
    for i in range(1, len(out) - 1):
        if out[i - 1]["dur"] == out[i]["dur"] == out[i + 1]["dur"]:
            out[i]["dur"] = max(4, min(hard, out[i]["dur"] + (1 if i % 2 else -1)))
    return out


# ─────────────────────────────────────────────────────────────────────────────
# 提示词链路的「单一配置源」与结构化真源（2026-11-19 补丁）
#
# 以前时长上限散落成 min(15,…) 六处、光影/声场是模板常量、台词口型互相打架，
# 且 rebuild_node_prompt 靠正则从六段串里「剥」正文，一剥就把模型写的主体剥没了。
# 这里把三件事收成一处：①唯一时长上限 ②场景×时段的光影/声场查表 ③台词模式开关。
# 六段串的最终形态（**label** 顺序）是 Hailuo/H3 厂商口径，保持不变。
# ─────────────────────────────────────────────────────────────────────────────

# 台词模式：lip=H3 直接生成台词并带口型（默认）；dub=台词后期配音、画面人物闭嘴。
# 用环境变量覆盖，不用改代码：COOLCANVAS_DIALOGUE_MODE=dub
DIALOGUE_MODE = (os.environ.get("COOLCANVAS_DIALOGUE_MODE") or "lip").strip().lower()
if DIALOGUE_MODE not in ("lip", "dub"):
    DIALOGUE_MODE = "lip"

# 场景 × 时段 → 可执行光影 / 环境声。夜景公路不再套「室内实用光 + 办公室嗡嗡声」。
LIGHT_TABLE = {
    "indoor_day": "natural daylight entering from the window side, soft falloff",
    "indoor_night": "practical interior lighting (lamps, screens), strong contrast between lit and shadowed areas",
    "outdoor_day": "open daylight with soft directional sun, gentle fill, clear subject separation",
    "outdoor_night": "low-key moonlight and distant street lamps, cool ambient, deep shadows, rim light separating the subject",
    "car_day": "daylight through the windshield, soft dashboard fill, gentle contrast",
    "car_night": "passing street lamps and dashboard glow, high-contrast moving light across faces",
}
SOUND_TABLE = {
    "indoor_day": "quiet room tone, cloth movement, footsteps, paper rustle",
    "indoor_night": "quiet room tone, faint appliance hum, cloth movement",
    "outdoor_day": "open-air ambience, light wind, distant traffic, birds",
    "outdoor_night": "night wind, distant traffic, insects, no indoor hum",
    "car_day": "engine hum, tire roll, muted outside traffic",
    "car_night": "engine hum, tire roll, wind around the body, distant traffic",
}
DEFAULT_SCENE_KIND = "indoor_day"

# r5：style_bible 为空时的场景化风格句。老版每镜都写死
#   "Cinematic realism, consistent grade and lens feel. Single continuous take, no cut. "
# 实测当前画板 25/25 镜的 detailed_description 开头 52 字逐字相同，
# 模型写得再好，读起来也像同一条模板灌出来的。这里按 scene_kind 给一句
# 有信息量的调色/镜头感描述，既去重又真的能指导出图。
# ⚠️ "Single continuous take, no cut. " 是 core_from_segments 迁移老节点的剥离锚点，
#    只能改它「之前」的内容，这句本身一个字都不能动。
STYLE_TABLE = {
    "indoor_day": "Naturalistic interior daylight, soft contrast, neutral color grade, restrained lens rendition",
    "indoor_night": "Low-key interior night, practical-light driven contrast, muted grade with subtle grain",
    "outdoor_day": "Open-air daylight, clean midtone separation, gentle contrast, natural lens rendition",
    "outdoor_night": "Low-key night exterior, deep blacks with one motivated light source, desaturated cool grade",
    "car_day": "Daylight through glass, compact contrast, neutral grade, stable lens rendition",
    "car_night": "High-contrast night driving light, deep shadows, cool grade with warm dashboard accents",
}
# 只按 scene_kind 分还不够：一整场夜戏的 25 个镜头 scene_time 全一样，
# 查表结果又变成 25/25 逐字相同。再加一层按 beat 的镜头气质，
# 让同一场景里「建立 / 对抗 / 转折 / 收束」各拿到不同的开头。
# beat 是拆镜模型给的结构字段，确定性、可幂等，不用随机数。
BEAT_GRADE = {
    "setup": "Composed, spatially clear framing that establishes the space",
    "conflict": "Tense, tightly held framing with harder contrast",
    "turn": "Restless, slightly off-balance framing",
    "payoff": "Emphatic framing with one clear focal point",
    "suspense": "Held, restrained framing with deep shadows",
    "resolve": "Open, calm framing with softer falloff",
}
# 默认开（用户这一轮明确要求改掉千篇一律的开头）；设 0 可退回旧文案。
# 开着会改最终提交串，属于有意变更，contract_snapshot.json 已按新输出重生成。
STYLE_VARIANT_ENABLED = (os.environ.get("COOLCANVAS_STYLE_VARIANT") or "1") != "0"

_DT_ALIAS = {
    "on": "on_screen", "on_screen": "on_screen", "onscreen": "on_screen",
    "lip": "on_screen", "sync": "on_screen", "on-screen": "on_screen",
    "off": "off", "off_screen": "off", "offscreen": "off", "off-screen": "off",
    "vo": "vo", "voice_over": "vo", "voiceover": "vo", "narration": "vo", "os": "vo",
    "inner": "inner", "inner_voice": "inner", "thought": "inner",
    "monologue": "inner", "aside": "inner",
}


def dialogue_type_of(shot=None, dialogue=None, given=""):
    """台词类型：on_screen(对口型) / off(画外) / vo(旁白) / inner(内心)。

    优先取显式字段 dialogue_type；没给就从台词原文里的提示词推断，最后默认 on_screen。
    """
    v = str(given or (shot or {}).get("dialogue_type") or "").strip().lower()
    if v in _DT_ALIAS:
        return _DT_ALIAS[v]
    t = str(dialogue if dialogue is not None else (shot or {}).get("dialogue") or "")
    if any(k in t for k in ("画外", "旁白", "V.O", "V.O.", "OS：", "OS:")):
        return "vo"
    if any(k in t for k in ("内心", "心想", "独白", "心声")):
        return "inner"
    return "on_screen"


def _time_of_day(t):
    """按文本里「最早出现」的时段词判定，而不是「出现任一夜字就算夜」。

    本地规则兜底会把多场文本并进一镜（「场1…白天…场2…夜…」），
    后一场的「夜」不该把前一场翻成夜景——光影与声场查表会跟着全错。
    """
    hits = []
    for k in ("夜", "深夜", "傍晚", "黄昏", "凌晨", "night"):
        i = t.find(k)
        if i >= 0:
            hits.append((i, True))
    for k in ("白天", "日间", "清晨", "上午", "下午", "日光", "daylight"):
        i = t.find(k)
        if i >= 0:
            hits.append((i, False))
    return min(hits)[1] if hits else False


def scene_kind(shot_or_scene=""):
    """从场次名/画面描述推断 indoor|outdoor|car × day|night，给光影声场查表用。"""
    if isinstance(shot_or_scene, str):
        t = shot_or_scene
    else:
        s = shot_or_scene or {}
        t = " ".join(str(x or "") for x in
                     (s.get("scene"), s.get("desc"), s.get("first_frame")))
    night = _time_of_day(t)
    car = any(k in t for k in ("车内", "车里", "驾驶座", "车厢", "car interior"))
    outdoor = any(k in t for k in ("外景", "公路", "街", "路边", "野外", "山", "海",
                                   "广场", "巷", "桥", "outdoor", "road"))
    indoor = any(k in t for k in ("内景", "室内", "屋", "房", "办公室", "厅", "indoor", "room"))
    if car:
        return "car_night" if night else "car_day"
    if outdoor and not indoor:
        return "outdoor_night" if night else "outdoor_day"
    if indoor:
        return "indoor_night" if night else "indoor_day"
    return "outdoor_night" if night else DEFAULT_SCENE_KIND


def shot_cap_sec(prov=None, max_sec=None):
    """唯一时长上限：线路 maxSec > 调用方显式 max_sec > 兜底 15。

    video_max_sec / VIDEO_MAX_SEC_DEFAULT 定义在文件后半段，运行时查找，没有顺序问题。
    """
    if max_sec:
        try:
            return max(4, min(60, int(max_sec)))
        except (TypeError, ValueError):
            pass
    try:
        return max(4, min(60, int(video_max_sec(prov) or VIDEO_MAX_SEC_DEFAULT)))
    except Exception:
        return 15


def video_min_sec(prov=None):
    """这条视频线路最短能生成几秒。HappyWan 支持 2 秒，其余默认 4 秒。"""
    if isinstance(prov, str):
        prov = _provider_by_id(prov.strip()) or None
    if not prov:
        return 4
    models = []
    for key in ("model", "models"):
        val = prov.get(key)
        if isinstance(val, list):
            models.extend(str(x) for x in val if x)
        elif val:
            models.append(str(val))
    return HAPPYWAN_MIN_SEC if any(_is_happywan(x) for x in models) else 4


def clamp_dur(d, prov=None, max_sec=None, floor=None):
    """把任意时长钳到 [floor, 线路上限]。所有提交点都走这里，杜绝按 7 秒计费走 5 秒线路。"""
    cap = shot_cap_sec(prov, max_sec)
    if floor is None:
        floor = video_min_sec(prov)
    try:
        v = int(d or 5)
    except (TypeError, ValueError):
        v = 5
    return max(floor, min(cap, v))


def segments_from_prompt(prompt):
    """把拼好的六段式 prompt 串解析回 segments 字典（只用于迁移老节点）。

    r4 修掉 r1 的死代码：老节点只存了 ``**label**`` 拼好的串、没有
    ``segments`` 结构化字段，而 r1 的迁移分支只读 ``node['segments']``
    → 恒为空 → ``rebuild_node_prompt`` 直接 ``return old_prompt``，
    存量节点永远升级不了。这里按已知标签做锚点切段，只认 SEG_KEYS
    里的六个标签（行首精确匹配），正文里偶然出现的同名文字不会被误切。
    """
    text = str(prompt or "")
    if not text or "**subject_definitions**" not in text:
        return {}
    pat = re.compile(r"^\*\*(" + "|".join(SEG_KEYS) + r")\*\*\s*$", re.M)
    marks = [(m.start(), m.end(), m.group(1)) for m in pat.finditer(text)]
    out = {}
    for i, (_, end, key) in enumerate(marks):
        stop = marks[i + 1][0] if i + 1 < len(marks) else len(text)
        out[key] = text[end:stop].strip()
    return out if any(out.values()) else {}


def core_from_segments(seg):
    """从旧六段串的 detailed_description 里还原「画面正文」（只用于迁移老节点）。

    新节点一律读 shot['core'] 这个结构化真源，不再靠正则从拼好的串里剥。
    """
    dd = str((seg or {}).get("detailed_description") or "")
    if not dd:
        return ""
    dd = re.sub(r"^.*?Single continuous take, no cut\.\s*", "", dd)
    dd = re.sub(r"\s*Light:\s*[^.]*\.?", "", dd)
    dd = re.sub(r"\s*<d>\[zh\].*?</d>", "", dd)
    dd = re.sub(r"\s*(?:The speaking subject|On-screen subjects|All subjects|Style:)[^.]*\.", "", dd)
    dd = re.sub(r"\s*No on-screen captions[^.]*\.", "", dd)
    return dd.strip(" ，；,;。 ")


def lint_before_submit(s, cap=None, asset_names=None):
    """提交前的契约校验：只标记、不推翻镜头，结果写进 s['lint'] 供前端显示。

    这些是「代码能判定」的硬约束；切点/情绪表达那类软约束仍留给模型提示词。
    """
    issues = []
    core = str(s.get("core") or s.get("prompt") or "")
    dlg = str(s.get("dialogue") or "").strip()
    seg = s.get("segments") or {}
    prompt = str(s.get("prompt") or "")

    def add(code, msg, fix):
        issues.append({"code": code, "msg": msg, "fix": fix})

    if prompt.startswith("**subject_definitions**"):
        missing = [k for k in SEG_KEYS if ("**%s**" % k) not in prompt]
        if missing:
            add("six_segments_incomplete", "六段缺字段：" + "/".join(missing),
                "用 prompt_of_segments 重渲染")
    if dlg:
        clean = re.sub(r"[（(][^）)]*[）)]", "", dlg)
        clean = re.sub(r"^[\u4e00-\u9fa5A-Za-z]{1,6}\s*[：:]", "", clean).strip()
        if clean and clean[:8] in core:
            add("dialogue_in_prompt", "台词原文混进了画面描述",
                "台词只放 dialogue / <d>[zh]</d>")
    if re.search(r"[“\"『「][^”\"』」]{1,60}[”\"』」]", core):
        add("quoted_text", "画面描述里有引号文本", "删除引号内容")
    if "@图" in core or "▲" in core or "参考图 " in core:
        add("stray_ref_mark", "画面描述里有参考图标记或 ▲ 分段符",
            "引用只走 segments 的 <Picture N>")
    if not any(k in core for k in ("光", "影", "暗", "亮", "逆", "顶", "侧", "暖", "冷",
                                   "light", "lit", "shadow")):
        if not str(seg.get("detailed_description") or "").count("Light:"):
            add("no_light", "没有可校验的光影描述", "按 scene_kind 补 Light")
    subs = [str(x).strip() for x in (s.get("subjects") or []) if str(x).strip()]
    if len(subs) > 9:
        add("too_many_subjects", "主体超过 9 个", "保留有身份的主角，其余写 background extras")
    if asset_names:
        pool = set(str(x).strip() for x in asset_names if str(x).strip())
        for nm in subs:
            if pool and nm not in pool:
                add("unknown_subject", "主体名不在资产库：" + nm, "对齐剧本/资产名或补资产图")
    hi = shot_cap_sec(max_sec=cap)
    try:
        dur = int(s.get("dur") or 0)
    except (TypeError, ValueError):
        dur = 0
    if dur > hi:
        add("dur_over_cap", "时长 %ss 超过线路上限 %ss" % (dur, hi),
            "clamp_dur 到线路上限")
    # 台词字数 ÷ 语速 与时长对不对得上：偏差大说明长台词被硬塞进过短的镜头
    if dlg:
        try:
            need = _dialogue_chars(dlg) / _speed_of(s) + 1.2
            if dur and abs(dur - need) > 2.0:
                add("dur_dialogue_mismatch",
                    "台词约需 %.1fs，本镜 %ds（差 %.1fs）" % (need, dur, abs(dur - need)),
                    "在动作或视线变化处拆成两镜，别把长台词压进一镜")
        except Exception:
            pass
    sm = str(s.get("summary") or "").strip()
    if len(sm) > 20:
        add("summary_too_long", "summary 超过 20 字（%d 字）" % len(sm),
            "只写一句本镜戏剧功能，不要复述画面")
    # 去掉标点再比：中文里逗号/顿号不该让「复述」判定失效
    smc = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", sm)
    descc = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", str(s.get("desc") or ""))
    if len(smc) >= 8 and smc[:8] in descc:
        add("summary_copies_desc", "summary 复述了画面描述",
            "改写成「她发现信封被动过」这类功能句")
    r = str(s.get("ratio") or "").strip()
    if r and r not in RATIOS:
        add("ratio_invalid", "画幅 %s 不在支持列表" % r, "改成 16:9 / 9:16 / 1:1 / 4:3")
    # r3：beat 词表只补缺省，不覆盖模型/本地规则显式给的景别。竖屏里若仍拿到
    # 远景/全景（本地 split_rules 会机械轮转出「远景」），这里按惯例只标记不推翻。
    sz = str(s.get("size") or "")
    if r == "9:16" and any(k in sz for k in ("远景", "全景")):
        add("portrait_wide_size", "竖屏用了%s，主体太小、安全区浪费" % sz,
            "改成近景/特写，或把画幅换成 16:9")
    b = str(s.get("beat") or "").strip()
    if b and b not in BEAT_TYPES:
        add("beat_invalid", "节拍 %s 不在枚举里" % b,
            "用 setup/conflict/turn/payoff/suspense/resolve")
    # r5：本地规则兜底出来的镜头不是模型拆镜结果，标黄提醒重跑。
    # 只标记不丢弃，避免拆镜失败时整条流水线断掉。
    if s.get("local_fallback"):
        add("local_fallback", "本镜由本地规则兜底生成，不是模型拆镜结果",
            "重跑拆镜或更换模型线路后再提交")
    return issues


def normalize_shot_fields(shots, ratio=""):
    """给所有镜头补齐结构字段并归一枚举。

    split_script 的 clean schema 已经填过，这里主要兜住「本地规则直接拆」那条路径，
    以及老画板/手工节点：它们没有 beat/axis/ratio，lint_sequence 不能假设字段存在。
    """
    r = str(ratio).strip() if str(ratio).strip() in RATIOS else "16:9"
    for s in shots:
        if not isinstance(s, dict):
            continue
        s["beat"] = norm_enum(s.get("beat"), _BEAT_ALIAS, BEAT_TYPES) or "setup"
        s["axis"] = norm_enum(s.get("axis"), _AXIS_ALIAS, AXIS_VALUES) or "neutral"
        s["screen_direction"] = (norm_enum(s.get("screen_direction") or s.get("screen_dir"),
                                           _DIR_ALIAS, SCREEN_DIRS) or "hold")
        s["transition"] = (norm_enum(s.get("transition"), _TRANS_ALIAS,
                                     TRANSITIONS) or "cut")
        if str(s.get("ratio") or "").strip() not in RATIOS:
            s["ratio"] = r
    return shots


def beat_language(beat):
    """r3：查节拍对应的镜头语言偏好；未知值退回 setup 这个安全默认。"""
    return BEAT_LANGUAGE.get(str(beat or "").strip().lower()) or BEAT_LANGUAGE["setup"]


def apply_beat_language(shots, ratio=""):
    """r3：beat 从校验字段升级为驱动字段，但**只补缺省，绝不覆盖模型决策**。

    跟「决策/渲染完全分离」的保留折中一致：画面正文仍由模型写，本地只负责
    词表级的结构缺省。模型显式给了 size/cam 就原样尊重；没给才按 beat 查表，
    不再像以前那样按镜头序号机械轮转（那样反转镜也可能拿到「远景」）。
    竖屏滤掉远景/全景，避免 9:16 里出现没有信息量的大远景。
    """
    portrait = str(ratio).strip() == "9:16"
    for i, s in enumerate(shots):
        if not isinstance(s, dict):
            continue
        b = str(s.get("beat") or "").strip().lower() or "setup"
        lang = beat_language(b)
        sizes = [x for x in lang["sizes"] if not (portrait and x in ("远景", "全景"))]
        if not sizes:
            sizes = ["近景", "特写"]
        cams = list(lang["cams"])
        if not str(s.get("size") or "").strip():
            s["size"] = sizes[i % len(sizes)]
        if not str(s.get("cam") or "").strip():
            s["cam"] = cams[i % len(cams)]
        s["beat_hint"] = "%s: %s / %s" % (b, s["size"], s["cam"])
    return shots


def lint_sequence(shots):
    """跨镜 L1 校验：连续同景别、对话戏越轴、节拍与景别不匹配。

    单镜 lint 判不了的「相邻关系」放这里；结果追加到对应镜的 lint，
    仍然只标记、不推翻镜头（避免为了过校验把剧情删掉）。
    """
    def rec(i):
        s = shots[i]
        return s if isinstance(s, dict) else {}

    def put(i, code, msg, fix):
        s = shots[i]
        if not isinstance(s, dict):
            return
        arr = s.setdefault("lint", [])
        if not any(isinstance(x, dict) and x.get("code") == code for x in arr):
            arr.append({"code": code, "msg": msg, "fix": fix})
        s["needs_review"] = bool(arr)

    for i in range(len(shots)):
        cur = rec(i)
        if i >= 2:
            trio = [str(rec(j).get("size") or "").strip() for j in (i - 2, i - 1, i)]
            if trio[0] and trio[0] == trio[1] == trio[2]:
                put(i, "three_same_size", "连续 3 镜同景别（%s）" % trio[0],
                    "中间镜换一个景别，避免节奏发平")
        beat = str(cur.get("beat") or "")
        size = str(cur.get("size") or "")
        # r3：判定改成查 BEAT_LANGUAGE 表，跟驱动字段同一份真源，不再硬编码两个节拍。
        if beat_language(beat)["close"] and any(k in size for k in ("远", "全")):
            put(i, "beat_size_mismatch", "%s 镜用了%s，情绪够不着" % (beat, size),
                "反转/爽点/悬念改近景或特写，并把时长压短")
        if i > 0 and str(cur.get("dialogue") or "").strip() and \
                str(rec(i - 1).get("dialogue") or "").strip():
            a0 = str(rec(i - 1).get("axis") or "")
            a1 = str(cur.get("axis") or "")
            prev_sub = set(str(x).strip() for x in (rec(i - 1).get("subjects") or []))
            cur_sub = set(str(x).strip() for x in (cur.get("subjects") or []))
            if a0 in ("left", "right") and a1 in ("left", "right") and a0 != a1 \
                    and (prev_sub & cur_sub) and \
                    str(rec(i - 1).get("transition") or "") != "match":
                put(i, "axis_cross", "对话戏相邻镜轴线 %s→%s 且无同轴过渡，会越轴" % (a0, a1),
                    "保持人物同侧，或把上一镜 transition 写成 match")
    return shots


SEG_KEYS = ("subject_definitions", "summary", "retention_analysis",
            "detailed_description", "overall_soundscape", "non_diegetic_music")


_PEOPLE_RE = re.compile(
    r"(?:(?<![其])[他她]|人物|男子|女子|男人|女人|孩子|人群|众人|群众|恶徒|"
    r"士兵|身影|主角|角色|\b(?:a man|a woman|crowd|people|person|figure|"
    r"silhouettes?|performers?|survivors?|actors?|characters?)\b)", re.I)


def _subject_fallback(core):
    """r5：没有身份资产时，给 subject_definitions 一段可读、有用的兜底描述。

    老版固定写 "performers described in-shot; no fixed identity asset supplied."，
    既像工程占位符，也没告诉模型该怎么处理人物一致性。这里按「画面里到底
    有没有人」分两种说法：有人就让它按正文锁外貌并禁止加未列名角色；
    纯空镜就明确写环境镜、不要凭空加人。判断是启发式，不追求 100% 准。
    """
    t = str(core or "").strip()
    if _PEOPLE_RE.search(t):
        return ("<Subject 1> the performer(s) visible in this shot; no identity "
                "reference image is attached. Define their appearance from the "
                "detailed_description below and keep it consistent for the whole "
                "shot; do not add unlisted named characters.")
    return ("No people in this shot; environment only. No identity reference "
            "image is attached and no performer should be added.")


def build_six_segments(s, core, refs, dialogue, light="",
                       soundscape_en="", music="N/A",
                       style="", scene_time="", dialogue_type=""):
    """把一镜拼成 H3 六段式（**label** 顺序是厂商口径，保持不变）。

    2026-11-19 补丁，修掉四处互相打架的硬冲突：
      · 台词与口型：on_screen 让 H3 生成台词并带口型；off/vo/inner 与 dub 模式闭嘴。
        「no speech」不再无条件写死，否则 <d>[zh] 与声场自相矛盾。
      · 风格：style_bible 注入风格句，不再写死「现代写实短剧」。
      · 光影/声场：按 scene_kind 查 LIGHT_TABLE / SOUND_TABLE，夜景公路不再套室内光。
      · 无主体镜：retention 不再要求「保持服装发型」；群戏允许 out-of-focus extras。
    """
    seg = {}
    st = scene_time or scene_kind(s)
    dt = dialogue_type_of(s, dialogue, dialogue_type)
    speaks_on_screen = bool(dialogue) and DIALOGUE_MODE == "lip" and dt == "on_screen"

    # 本镜实际出场的角色名单（拆镜时由模型给出，照抄剧本/资产名）。
    named = [str(x).strip() for x in ((s or {}).get("subjects") or []) if str(x).strip()][:9]
    extras = str((s or {}).get("extras") or "").strip() or bool((s or {}).get("allow_extras"))
    if named and refs:
        kept = [r for r in refs if any(nm in str(r) for nm in named)]
        if kept:
            refs = kept
    subs = []
    for i, r in enumerate(refs, 1):
        nm = re.sub(r"^<Picture \d+>\s*", "", str(r)).strip()
        if nm:
            subs.append("<Subject %d> %s. Identity, hairstyle and wardrobe "
                        "preserved from the referenced picture." % (i, nm))
    if named and not subs:
        subs = ["<Subject %d> %s." % (i, nm) for i, nm in enumerate(named, 1)]
    if subs:
        if extras:
            tail = (" Only the Subjects listed above have fixed identities; "
                    "out-of-focus background extras may appear, never in close-up.")
        elif named:
            tail = (" Only the Subjects listed above may appear; no additional "
                    "performers, extras or background people.")
        else:
            tail = ""
        seg["subject_definitions"] = " ".join(subs) + tail
    else:
        # r5：不再写 "no fixed identity asset supplied" 这种工程占位符，
        # 按画面里有没有人分别给可执行的兜底描述。
        seg["subject_definitions"] = _subject_fallback(core)

    # summary 用模型给的「本镜功能」，没有才退回首句；不再把正文前 160 字复制一遍。
    brief = str((s or {}).get("summary") or "").strip()
    if not brief:
        first = re.split(r"[.。;；]", core)[0].strip() or core[:80]
        brief = first[:80]
    seg["summary"] = "[single continuous shot] " + brief[:160]

    keep = []
    for i in range(1, len(refs) + 1):
        keep.append("<Subject %d> identity and wardrobe preserved via "
                    "<Picture %d>." % (i, i))
    if keep:
        seg["retention_analysis"] = (" ".join(keep) +
                                     " Do not blend, morph or substitute any "
                                     "Subject's face; match each reference picture "
                                     "in every frame.")
        if named:
            seg["retention_analysis"] += (" No person outside subject_definitions may "
                                          "appear in any frame.")
    else:
        # 纯场景镜没有身份资产，别再暗示「保持服装发型」，也别凭空要求有人。
        seg["retention_analysis"] = ("No picture-bound subject; no identity "
                                     "retention required for this shot.")

    # 风格句：有 style_bible 就注入，古装/玄幻不会再被硬编码成现代写实短剧。
    style_txt = str(style or "").strip()
    if style_txt:
        # 用户显式给了 style_bible：沿用旧句式，升级零漂移。
        style_sentence = "Style: " + style_txt.rstrip("。.") + ". "
    elif STYLE_VARIANT_ENABLED:
        # r5：beat 气质打头（同场景内也能拉开差异），场景调性随后（整片统一）。
        # 两句之间用分号、整段只在末尾收一个句号，保证锚点前的模板英文
        # 能被 core_from_segments 一条正则剥净。
        scene_line = STYLE_TABLE.get(st, STYLE_TABLE[DEFAULT_SCENE_KIND])
        beat = str((s or {}).get("beat") or "").strip().lower()
        grade = BEAT_GRADE.get(beat)
        if grade:
            style_sentence = (grade + "; " + scene_line[0].lower()
                              + scene_line[1:] + ". ")
        else:
            style_sentence = scene_line + ". "
    else:
        style_sentence = "Cinematic realism, "
    # r3 可选：把 beat 对应的英文镜头语言放在「Single continuous take」之前，
    # 这样 core_from_segments 迁移老节点时能被 `^.*?Single continuous take…` 一起剥掉，
    # 不会把一句模板英文残留进画面正文。默认关闭，开启属于有意变更需重生成快照。
    beat_sentence = ""
    if BEAT_EN_ENABLED:
        beat_sentence = ("Shot language: " + beat_language((s or {}).get("beat"))["en"] + ". ")
    # r5：走场景化风格句时，调性已经写进 STYLE_TABLE，不再重复一遍
    # "consistent grade and lens feel."；有显式 style_bible 时保持原样。
    # ⚠️ 锚点 "Single continuous take, no cut. " 必须原样留在 core 之前。
    glue = ("consistent grade and lens feel. "
            if (style_txt or not STYLE_VARIANT_ENABLED) else "")
    dd = (style_sentence + beat_sentence + glue +
          "Single continuous take, no cut. " + core)
    # 光影由调用方按 scene_kind 查表后传 light：模型已经写了光影时传空串，
    # 这里就别再补一句「Light: natural daylight…」跟「侧光」打架。
    if light:
        dd += " Light: " + light
    if dialogue:
        speak = re.sub(r"[（(][^）)]{0,40}[）)]", "", dialogue)
        # 去掉「张三：」这类说话人名，别让模型把人名念出来。
        speak = re.sub(r"^\s*[\u4e00-\u9fa5A-Za-z]{1,6}\s*[：:]", "", speak)
        speak = re.sub(r"\s+", " ", speak).strip(" ：:，,。 ")
        if speak:
            dd += " <d>[zh]" + speak + "</d>"
        if speaks_on_screen:
            dd += (" The speaking subject delivers the line with visible, natural "
                   "lip movement synchronized to the words; other subjects keep "
                   "their mouths closed.")
        else:
            dd += (" All on-screen subjects keep their mouths closed, no lip "
                   "movement; the line is not spoken on camera.")
    else:
        dd += " All subjects keep their mouths closed, no speech."
    dd += " No on-screen captions, no readable text anywhere in frame."
    seg["detailed_description"] = dd

    base_sound = SOUND_TABLE.get(st, SOUND_TABLE[DEFAULT_SCENE_KIND])
    if soundscape_en:
        seg["overall_soundscape"] = soundscape_en
    elif dialogue:
        if speaks_on_screen:
            seg["overall_soundscape"] = (base_sound + "; one on-screen voice "
                                         "delivering the [zh] line in sync with lips; "
                                         "no voice-over, no additional speech.")
        elif dt in ("vo", "inner", "off"):
            seg["overall_soundscape"] = (base_sound + "; voice-over narration only; "
                                         "no on-screen speech.")
        else:
            seg["overall_soundscape"] = (base_sound + "; no speech; dialogue is "
                                         "added in post-production.")
    else:
        seg["overall_soundscape"] = base_sound + "; no speech, no voice-over."
    seg["non_diegetic_music"] = music or "N/A"
    return {k: str(seg.get(k) or "N/A") for k in SEG_KEYS}


def prompt_of_segments(seg):
    """六段拼成一段带标签的文本：中转站只吃一个 prompt 字符串。

    结构化的那份仍挂在节点的 segments 上，画布核对时用它。
    """
    return chr(10).join("**%s**%s%s" % (k, chr(10), seg.get(k) or "N/A")
                        for k in SEG_KEYS)


def h3_polish(shots, asset_names=None, style=""):
    """把每镜 prompt 按 H3 视频提示词语法重排（主旨不变），本地字符串加工。

    H3 结构：运镜时间轴 + 主体特征/动作 + 光影 + 声音设计 + 引用标签 + 限制。
    2026-11-19：清洗后的正文另存 s['core'] 作为唯一真源，六段只是它的渲染结果；
    重建时直接读这个字段，不再靠正则从拼好的串里「剥」正文（那会把主体剥没）。
    style：全片统一风格（style_bible），注入六段的风格句。
    """
    assets = [str(x).strip() for x in (asset_names or []) if str(x).strip()]
    out = []
    for i, s in enumerate(shots):
        s = dict(s)
        raw = str(s.get("core") or s.get("prompt") or "").strip() or str(s.get("desc") or "").strip()
        cam = str(s.get("cam") or "").strip()
        size = str(s.get("size") or "").strip()
        desc = str(s.get("desc") or "").strip()
        dialogue = str(s.get("dialogue") or "").strip()
        dt = dialogue_type_of(s, dialogue)
        # 模型写的 prompt 是主体：它含光源方向、外貌特征、明暗冷暖、起止状态。
        # 以前这里用 desc 重拼，把模型最有价值的部分全丢了——用户看到的就是
        # 「一小段剧本 + 固定声音/禁令」。现在只在原文上做规范化，不改写主体。
        core = re.sub(r"@图\d+\s*", "", raw).strip()
        core = re.sub(r"▲+", "", core)
        core = re.sub(r"（?(接上一段|接上一镜|下一镜)[^）)]*）?", "", core).strip()
        core = re.sub(r"[；;]\s*声音：[^；;]*", "", core).strip()
        core = re.sub(r"[；;]\s*禁止字幕水印[^；;]*", "", core).strip()
        core = re.sub(r"[；;]\s*参考图\s*@?图?[^；;]*", "", core).strip()
        core = re.sub(r"[,，]\s*光影延续剧本设定", "", core)
        # 引号里的文字最容易被模型当成台词念出来：画面描述里不留引号文本
        core = re.sub(r"[“\"『「][^”\"』」]{1,60}[”\"』」]", "", core)
        core = re.sub(r"([，；]){2,}", lambda m: m.group(1), core)
        # 口型条件化：on_screen + lip 模式要可见口型，不能一律改成「双唇微闭」；
        # 其余（画外/旁白/内心/后期配音）才闭嘴，避免模型顺手把台词念出来。
        mouth = ("双唇随台词自然开合" if (dialogue and DIALOGUE_MODE == "lip"
                                    and dt == "on_screen") else "双唇微闭")
        for _w in ("张嘴说话", "开口说话", "张嘴讲话", "开口讲话", "念出", "朗读", "说话"):
            if _w in core:
                core = core.replace(_w, mouth)
        core = core.strip("，；,;。 ")
        # 模型 prompt 很短（只写了 desc）才补景别/运镜；已写过的别重复拼，
        # 否则提交串会变成「近景，缓慢推近，缓慢推近，她抬手…」这种冗余。
        if len(core) < 40 and (size or cam):
            core = _join_cn("" if (size and size in core) else size,
                            "" if (cam and cam in core) else cam,
                            core)
        st = scene_kind(s)
        # 光影：模型写了就用它自己的话；没写按场景×时段查表，不再一律套室内实用光
        light = ""
        if not any(kw in core for kw in ("光", "影", "暗", "亮", "逆", "顶", "侧", "暖", "冷")):
            light = LIGHT_TABLE.get(st, "")
        # 引用标签：仅资产图确实存在且被这镜提到
        refs = []
        for idx, a in enumerate(assets, 1):
            if a and (a in raw or a in desc or a in dialogue):
                refs.append("<Picture %d> %s" % (idx, a))
        # 六段式（H3 口径）：台词只进 detailed_description 的 <d>[zh]…</d>
        seg = build_six_segments(s, core, refs, dialogue, light,
                                 style=style or str(s.get("style") or "").strip(),
                                 scene_time=st, dialogue_type=dt)
        s["core"] = core                       # 唯一真源，重建时直接读它
        s["scene_time"] = st
        s["dialogue_type"] = dt
        if style:
            s["style"] = style
        s["segments"] = seg
        s["prompt"] = prompt_of_segments(seg)
        s.pop("prompt_en", None)               # 死字段：从没被下游读过，且 120 字符会断词
        out.append(s)
    return out


def rebuild_node_prompt(node):
    """按节点当前的 refs/槽位重建六段式，供画布节点与提交共用。

    2026-11-19 修掉头号问题：旧版用
      `re.split(r"\\*\\*subject_definitions\\*\\*", prompt)[0]`
    取「六段标签之前的内容」，但六段串本来就以 `**subject_definitions**` 开头，
    [0] 恒为空 → 退化成 `shot.desc`，把模型写的光源方向/外貌/起止状态全丢了；
    连 _qa_requirement 拿去当「拍摄要求原文」的也是这个残句，质检基准跟着失真。

    现在：正文只认结构化真源 core（拆镜时存进 shot['core']），
    老节点才从旧六段的 detailed_description 里还原一次。纯重渲染，幂等。
    """
    if not isinstance(node, dict):
        return ""
    shot = node.get("shot") or {}
    old_prompt = str(node.get("prompt") or "").strip()

    # ① 结构化真源（新链路）
    core = str(node.get("core") or shot.get("core") or "").strip()
    # ② 老节点：先把拼好的六段串解析回 segments，再从 detailed_description 还原正文。
    #    r4 修掉 r1 的死代码：老节点只有 prompt 串、没有 segments 字段，
    #    只读 node['segments'] 会恒为空 → 直接 return old_prompt，存量节点永远升级不了。
    legacy_seg = {}
    if not core:
        legacy_seg = node.get("segments") or {}
        if not legacy_seg:
            legacy_seg = segments_from_prompt(old_prompt)
        core = core_from_segments(legacy_seg)
    # ③ 再老的节点：prompt 是自由文本（还没拼过六段），当作正文用
    if not core and "**subject_definitions**" not in old_prompt:
        core = old_prompt
    if not core:
        # 没有任何可用的画面正文：不要拿 desc 冒充，也不要覆盖原 prompt
        return old_prompt
    # 老版 h3_polish 把「说话/开口」一律替换成「双唇微闭」，这个口型词是渲染层
    # 注入的、不是画面正文；迁移时去掉，交给 build_six_segments 按 dialogue_type
    # 统一决定口型，避免「core 里闭嘴、六段里张嘴」继续打架。
    core = re.sub(r"[，,；;、]?\s*双唇(?:微闭|紧闭|随台词自然开合)", "", core)
    core = re.sub(r"@图\d+\s*", "", core)
    core = re.sub(r"▲+", "", core)
    core = re.sub(r"[；;]\s*参考图[^；;]*", "", core).strip()
    core = re.sub(r"[；;]\s*声音：[^；;]*", "", core).strip()
    core = re.sub(r"[；;]\s*禁止字幕水印[^；;]*", "", core).strip()
    core = core.strip("；;，, ")
    # 老六段的 summary 是「[single continuous shot] + 整段正文」的复述。
    # 迁移时压成 20 字内的功能提示，避免新六段又把正文抄一遍（只作用于迁移路径，
    # 不动 build_six_segments 的缺省逻辑，因此不影响新节点与回归快照）。
    legacy_summary = re.sub(r"^\[single continuous shot\]\s*", "",
                            str((legacy_seg or {}).get("summary") or "")).strip()
    legacy_summary = re.sub(r"▲+", "", legacy_summary).strip("，,。 ")
    dialogue = str(shot.get("dialogue") or node.get("dialogue") or "").strip()
    dt = dialogue_type_of(shot, dialogue,
                          node.get("dialogue_type") or shot.get("dialogue_type") or "")
    st = scene_kind(shot or node)
    mouth = ("双唇随台词自然开合" if (dialogue and DIALOGUE_MODE == "lip"
                                and dt == "on_screen") else "双唇微闭")
    for _w in ("嘴唇开合说话", "张嘴说话", "开口说话", "说话", "念出", "朗读"):
        if _w in core:
            core = core.replace(_w, mouth)
    refs = []
    for sl in (node.get("slots") or []):
        if not isinstance(sl, dict):
            continue
        if sl.get("status") == "missing":
            continue
        refs.append("<Picture %d> %s" % (int(sl.get("n") or len(refs) + 1),
                                         sl.get("label") or ""))
    light = ""
    if not any(kw in core.lower() for kw in ("light", "lit", "shadow", "光", "影",
                                             "暗", "亮", "逆", "暖", "冷")):
        light = LIGHT_TABLE.get(st, "")
    s2 = dict(node)
    s2["subjects"] = shot.get("subjects") or node.get("subjects") or []
    s2["extras"] = shot.get("extras") or node.get("extras") or ""
    # 只有「迁移老节点且节点本身没有功能句」才注入，绝不覆盖模型/新节点的 summary。
    # 落盘到 node/shot 才能保证二次重建走 ① 结构化路径时结果一致（幂等）。
    if legacy_summary and not str(s2.get("summary") or "").strip():
        s2["summary"] = legacy_summary[:20]
        node["summary"] = s2["summary"]
        shot["summary"] = s2["summary"]
    seg = build_six_segments(s2, core, refs, dialogue, light,
                             style=str(node.get("style") or shot.get("style") or "").strip(),
                             scene_time=st, dialogue_type=dt)
    node["core"] = core
    shot["core"] = core
    node["segments"] = seg
    node["prompt"] = prompt_of_segments(seg)
    return node["prompt"]


def postprocess_shots(shots, script="", asset_names=None, enable_h3=True,
                     max_sec=15, style="", ratio=""):
    """拆镜结果统一后处理：结构字段归一 → 精算时长 → H3 提示词 → L1 lint。

    在 split_script 返回前调用，手动拆镜和一键全自动都自动生效。
    异常不推翻原始镜头；但失败原因写进 s['postprocess_err']，不再静默吞掉，
    这样「这一镜其实没走 H3 优化」在画布上是看得见的。
    """
    if not shots:
        return shots
    shots = normalize_shot_fields(shots, ratio)
    shots = apply_beat_language(shots, ratio)
    cap = shot_cap_sec(max_sec=max_sec)
    try:
        shots = refine_durations(shots, script, cap)
    except Exception as e:
        for s in shots:
            if isinstance(s, dict):
                s["postprocess_err"] = "refine_durations: %s" % str(e)[:120]
    if enable_h3:
        try:
            shots = h3_polish(shots, asset_names, style=style)
        except Exception as e:
            for s in shots:
                if isinstance(s, dict):
                    s["postprocess_err"] = "h3_polish: %s" % str(e)[:120]
    # L1 硬约束：只打标记，合格与否交给前端/质检决定，绝不因为 lint 丢镜头。
    for s in shots:
        if not isinstance(s, dict):
            continue
        try:
            s["lint"] = lint_before_submit(s, cap=cap, asset_names=asset_names)
            s["needs_review"] = bool(s["lint"])
        except Exception as e:
            s["lint"] = [{"code": "lint_error", "msg": str(e)[:120], "fix": "检查字段类型"}]
            s["needs_review"] = True
    # 跨镜项（越轴 / 连续同景别 / 节拍-景别）单镜判不了，单独扫一遍序列
    try:
        shots = lint_sequence(shots)
    except Exception as e:
        for s in shots:
            if isinstance(s, dict):
                s.setdefault("lint", []).append(
                    {"code": "lint_sequence_error", "msg": str(e)[:120],
                     "fix": "检查 shots 字段类型"})
                s["needs_review"] = True
    return shots


def _split_by_scene(text, max_chars=260):
    """把剧本切成小块，每块单独送模型——长剧本一次吐十几镜 JSON 会让这条
    Qwen/WorkBuddy 线路稳定超时（实测整本 90-280s 全失败），切成 2-3 镜的
    小块则 18-60 秒返回。关键：人物表元信息只在第一块给一次，后续块不再重复
    200 字设定（那是超时主因）；每块自带场次头，模型知道场景。
    """
    lines = [ln for ln in re.split(r"[\r\n]+", text or "") if ln.strip()]
    meta, scenes, cur = [], [], None
    for ln in lines:
        if _scene_of(ln):
            cur = {"head": ln.strip(), "lines": []}
            scenes.append(cur)
        elif cur is None:
            meta.append(ln.strip())          # 标题/类型/人物表
        else:
            cur["lines"].append(ln.strip())
    if not scenes:
        return [text]                         # 没有场次头，原样返回

    meta_txt = "\n".join(meta)
    # 精简人物表：只留"人名｜身份"，砍掉长设定（情绪线/背景故事），省 token。
    # 合并成一行「人物：…」：模型认得人名，本地兜底又能整行过滤，不会把人物表当镜头。
    slim_meta, roster = [], []
    for ln in meta:
        # 先滤元信息行（类型：/时长：…），它们常带 | 会被误当人物表
        if re.match(r"^(类型|时长|风格|题材|基调|受众|集数|篇幅)\s*[:：｜|]", ln):
            continue
        if "｜" in ln or "|" in ln:
            parts = re.split(r"[｜|]", ln)
            first = parts[0].strip()
            if 1 <= len(first) <= 5:           # 人名 1-5 字（含「甲」这种单字代称）
                roster.append((first, "｜".join(parts[:2])))
        else:
            slim_meta.append(ln)              # 保留剧名/其他设定（信息量高、不占多少字）
    if roster:
        slim_meta.append("人物：" + "；".join(x[1] for x in roster))
    slim_txt = "\n".join(slim_meta)

    blocks = []
    for bi, sc in enumerate(scenes):
        head = sc["head"]
        body_lines = sc["lines"]
        # 第一块带精简元信息（模型认人），后续块只带一句角色名单
        prefix = (slim_txt + "\n") if bi == 0 else ""
        chunk, clen = [], 0
        pieces = []
        for ln in body_lines:
            if clen + len(ln) > max_chars and chunk:
                pieces.append(chunk)
                chunk, clen = [], 0
            chunk.append(ln)
            clen += len(ln)
        if chunk:
            pieces.append(chunk)
        for pi, piece in enumerate(pieces):
            blk = prefix + head + ("（续）" if pi else "") + "\n" + "\n".join(piece)
            blocks.append(blk)
        # 同一场后续片给一句角色名单（只取人名，不夹元信息），只算一次
        if not prefix:
            _names = [n for n, _ in roster]
            if _names:
                prefix = "角色：" + "、".join(_names) + "\n"
    return blocks


def _shot_budget(text, blocks, max_shot_sec=15):
    """算全片镜数的「上限」和每块的上限，不规定应出几镜。

    以前它算的是「应该出 N 镜」，而且带 max(8, …) 兜底：22 字的剧本也会被抬到
    8 镜，模型只能照着凑，于是 8 镜里有 5 镜是注水的反应镜和空镜。
    现在语义改成上限：
      · cap   —— 最多几镜（按典型 6.5 秒/镜估，防止拆得过碎）
      · least —— 至少几镜（物理下限：总秒数 ÷ 单段上限，一镜装不下就得拆）
    模型只被允许在 [least, cap] 里按内容决定，少也可以。
    """
    # 标称时长优先：'约1分50秒' / '时长：约2分钟' / '约 90 秒'
    secs = 0
    m = re.search(r"(\d+)\s*分\s*(\d+)\s*秒", text or "")
    if m:
        secs = int(m.group(1)) * 60 + int(m.group(2))
    else:
        m = re.search(r"(\d+)\s*分钟", text or "")
        if m:
            secs = int(m.group(1)) * 60
        else:
            m = re.search(r"(\d+)\s*秒", text or "")
            if m:
                secs = int(m.group(1))
    if not secs:
        # 没写时长：按有效剧情字数估。短剧约每字 0.28 秒
        drama = sum(len(re.sub(r"\s", "", b)) for b in blocks)
        secs = max(12, int(drama * 0.28))
    # 上限按典型 6.5 秒/镜估；下限由「单段上限」决定——总秒数一镜装不下就必须拆
    try:
        per_shot = max(4, min(60, int(max_shot_sec or 15)))
    except (TypeError, ValueError):
        per_shot = 15
    cap = max(1, min(60, int(round(secs / 6.5))))
    least = max(1, -(-int(secs) // per_shot))     # ceil(secs / per_shot)
    total = max(cap, least)
    # 按块字数分摊上限，最少 1 镜、最多 6 镜；剩下的零头给最长的块
    lens = [max(1, len(re.sub(r"\s", "", b))) for b in blocks]
    n = len(blocks)
    if n == 1:
        return total, [total]
    raw = [total * x / float(sum(lens)) for x in lens]
    # 每块「上限」：按字数分摊，最少 1 镜、最多 6 镜。
    # r2 删掉了「while sum(quota) < total 把小块强行抬到 2~3 镜」的补齐循环——
    # 那是配额味的根因：明明写了「上限不是指标、宁可少而完整」，代码却在逼模型凑数。
    # 全片上限改由 split_script 末尾对合并结果做一次 _merge_excess 统一守住。
    quota = [max(1, min(6, int(round(x)))) for x in raw]
    while sum(quota) > total:
        k = max(range(n), key=lambda i: quota[i])
        if quota[k] <= 1:
            break
        quota[k] -= 1
    return total, quota


def _merge_excess(shots, keep):
    """模型超量出镜时按优先级丢弃碎片，绝不拼接。

    旧版把尾部镜头拼进最后一镜，是破坏性的：
      · dialogue 截到 160 字 = 台词被砍；
      · joined 里没有 subjects / title，下游 2222 名单变空 → 六段主体定义走占位句、
        参考图全不锁，身份一致性直接崩；
      · 还直接违背「不许把两个动作塞进一镜」。
    现在只丢弃、保留镜对象原样，并留一条 overflow_warn 供前端显示。
    """
    if len(shots) <= keep:
        return shots
    kept = list(shots)
    dropped = []
    # ① 先从尾部丢 P2（空镜/过场），最不伤剧情
    for idx in range(len(kept) - 1, -1, -1):
        if len(kept) <= keep:
            break
        if str(kept[idx].get("prio") or "").strip().upper() == "P2":
            dropped.append(kept.pop(idx))
    # ② 仍超量：按叙事顺序保留前 keep 镜，尾部整体丢弃，不重排、不合并
    if len(kept) > keep:
        dropped.extend(kept[keep:])
        kept = kept[:keep]
    if dropped and kept:
        last = dict(kept[-1])
        last["overflow_warn"] = ("超量处理丢弃 %d 镜（%s），未做合并；如需完整剧情请重跑该块"
                                 % (len(dropped),
                                    "/".join(str(x.get("title") or x.get("prio") or "?")
                                             for x in dropped[:3])))
        kept[-1] = last
    try:
        _split_trace({"at": int(time.time()), "why": "merge_excess_dropped",
                      "count": len(dropped), "keep": keep})
    except Exception:
        pass
    return kept


def _split_cache_key(block, *, style, ratio, cap_sec, limit, full_budget,
                     sys_prompt, prov, prev_tail=""):
    """r3：缓存 key 必须包含规则版本与模型——改提示词而不 bump 版本会吃到旧结果。"""
    raw = "\x1f".join(str(x) for x in (
        SPLIT_RULES_VER, block, style, ratio, cap_sec, limit, full_budget,
        sys_prompt, (prov or {}).get("id") or "", (prov or {}).get("model") or "",
        prev_tail))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _split_cache_load():
    """惰性读盘；文件坏了/过期了就当空缓存，绝不让拆镜链路挂掉。"""
    global _SPLIT_CACHE
    if _SPLIT_CACHE is not None:
        return _SPLIT_CACHE
    with _SPLIT_CACHE_LOCK:
        if _SPLIT_CACHE is not None:
            return _SPLIT_CACHE
        d = {}
        try:
            if os.path.isfile(SPLIT_CACHE_FILE):
                raw = json.load(open(SPLIT_CACHE_FILE, encoding="utf-8"))
                if isinstance(raw, dict):
                    now = time.time()
                    d = {k: v for k, v in raw.items()
                         if isinstance(v, dict)
                         and (now - float(v.get("ts") or 0)) < SPLIT_CACHE_TTL}
        except Exception:
            d = {}
        _SPLIT_CACHE = d
    return _SPLIT_CACHE


def _split_cache_get(key):
    if not SPLIT_CACHE_ENABLED:
        return None
    with _SPLIT_CACHE_LOCK:
        v = _split_cache_load().get(key)
    if not isinstance(v, dict):
        return None
    shots = v.get("shots")
    return shots if isinstance(shots, list) and shots else None


def _split_cache_put(key, shots):
    """只缓存成功的模型结果：一次网络抖动不能被永久写进缓存。"""
    if not SPLIT_CACHE_ENABLED or not shots:
        return
    d = _split_cache_load()
    with _SPLIT_CACHE_LOCK:
        d[key] = {"ts": time.time(), "shots": shots}
        if len(d) > SPLIT_CACHE_MAX:
            for k in sorted(d, key=lambda x: d[x].get("ts") or 0)[:len(d) - SPLIT_CACHE_MAX]:
                d.pop(k, None)
        try:
            os.makedirs(os.path.dirname(SPLIT_CACHE_FILE), exist_ok=True)
            tmp = SPLIT_CACHE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
            os.replace(tmp, SPLIT_CACHE_FILE)   # 原子替换，并发写不会留下半截 JSON
        except Exception:
            pass


def _validate_block_shots(arr, limit, cap_sec=15):
    """块级硬校验：模型刚吐出的 shots[] 能不能用，返回问题描述列表。

    只查「代码能判定」的项（结构/字段/上限/残留标记），切点与情绪那类软约束
    仍留给提示词。这里不推翻结果，问题只用来拼成一句反馈让模型重跑一次自己修。
    """
    if not isinstance(arr, list) or not arr:
        return ["shots 必须是非空数组（JSON 可能被截断或字段名写错）"]
    problems, bad = [], 0
    for s in arr:
        if not isinstance(s, dict) or not (str(s.get("desc") or "").strip()
                                          or str(s.get("prompt") or "").strip()):
            bad += 1
            continue
        core = str(s.get("prompt") or s.get("desc") or "")
        dlg = re.sub(r"[（(][^）)]*[）)]", "", str(s.get("dialogue") or ""))
        dlg = re.sub(r"^[\u4e00-\u9fa5A-Za-z]{1,6}\s*[：:]", "", dlg).strip()
        if dlg and dlg[:8] and dlg[:8] in core:
            problems.append("有镜头把台词原文写进了 desc/prompt（台词只能进 dialogue）")
        subs = [str(x).strip() for x in (s.get("subjects") or []) if str(x).strip()]
        if len(subs) > 9:
            problems.append("有镜头 subjects 超过 9 个（背景人群请改写进 extras）")
        try:
            if int(s.get("dur") or 0) > int(cap_sec) + 1:
                problems.append("有镜头 dur 超过单段上限 %s 秒" % cap_sec)
        except (TypeError, ValueError):
            pass
        if "▲" in core or "@图" in core:
            problems.append("有镜头画面描述残留 ▲ 或 @图 标记")
    if bad:
        problems.append("%d 个镜头缺 desc/prompt" % bad)
    if len(arr) > limit:
        problems.append("出了 %d 镜、超过本块上限 %d 镜（会按优先级丢弃，请少而完整）"
                        % (len(arr), limit))
    seen, uniq = set(), []
    for p in problems:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq[:4]


def _block_tail(blk, n=120):
    """取上一块结尾当衔接上下文：只给原文、不给其它块的输出，并发下确定性。"""
    t = str(blk or "").strip()
    t = re.sub(r"^角色：[^\n]*\n", "", t)
    return t[-n:]


def _split_one_block(bi, blocks, limit, *, prov, full_budget, cap_sec, style,
                     ratio, prev_tail, timeout, sys_prompt):
    """拆一块：单块超时 + 校验失败带错误反馈重跑一次（r2）。

    只依赖入参 + 受锁保护的缓存/日志/闸门，可在线程池并发。
    返回 dict(bi, shots, ok, why, secs, retries, excess, cached)。
    """
    t0 = time.time()
    deadline = t0 + timeout
    key = _split_cache_key(blocks[bi], style=style, ratio=ratio, cap_sec=cap_sec,
                           limit=limit, full_budget=full_budget,
                           sys_prompt=sys_prompt, prov=prov, prev_tail=prev_tail)
    cached = _split_cache_get(key)
    if cached:
        # 命中就完全不碰模型：不计费、不等 150 秒，直接把上次的镜头交回主链路。
        return {"bi": bi, "shots": cached, "ok": True, "why": "",
                "secs": round(time.time() - t0, 3), "retries": 0,
                "excess": False, "problems": [], "cached": True}
    user = "剧本片段（第%d/%d块）：\n%s" % (bi + 1, len(blocks), blocks[bi])
    if prev_tail:
        user += "\n\n（上一块结尾，仅供衔接参考，不要重复拍）\n" + prev_tail
    user += ("\n\n本块最多 %d 镜（这是上限，不是指标）：按内容该几镜就几镜，"
             "宁可少而完整，绝不为凑数加镜头；全片上限 %d 镜，"
             "其它块会分担，别替它们出镜。\n"
             "单镜不得超过 %d 秒（当前视频模型的单段上限）；内容装不下时，"
             "在动作或视线变化处切开，不许把两个动作塞进一镜。"
             % (limit, full_budget, cap_sec))
    if style.strip():
        user += "\n\n统一风格要求（所有镜头都要遵守）：" + style.strip()
    if ratio and ratio in RATIOS:
        user += ("\n\n画幅 %s：%s" % (ratio,
                 "竖屏多用近景/特写并给主体留安全区，别用大远景"
                 if ratio == "9:16" else "横屏可用中全景交代空间关系"))
    feedback, why, retries = [], "", 0
    raw_seen = ""          # r4：留一份模型原始返回摘要，失败日志里能看出到底返回了什么
    for attempt in range(SPLIT_BLOCK_RETRY + 1):
        msg = user
        if feedback:
            msg += ("\n\n【上一轮输出没通过校验，请只修这几处，重出完整闭合的 JSON】\n- "
                    + "\n- ".join(feedback))
        try:
            # r4：3000 token 对「一镜 15+ 字段」的提示词偏紧，思考型模型或稍长的块
            # 经常把 JSON 吐到一半被截断 → _repair_json 救不回 → 整块降级成本地兜底
            # （split_err.log 里那些 28~48 秒的失败基本都是这个形态）。按本块镜数给量。
            split_tokens = max(3000, min(6000, 2400 + int(limit) * 500))
            raw = _chat(prov, [{"role": "system", "content": sys_prompt},
                               {"role": "user", "content": msg}],
                        timeout=timeout, max_tokens=split_tokens,
                        rate_retry=SPLIT_RATE_RETRY, deadline=deadline)
            raw_seen = raw or ""
            data = _pick_json(raw)
            arr = (data or {}).get("shots") if isinstance(data, dict) else None
            if not isinstance(arr, list) or not arr:
                why = "模型返回里没有 shots 数组（可能是空 JSON 或被截断）"
                if attempt < SPLIT_BLOCK_RETRY:
                    feedback = ["顶层必须是 {\"shots\": [...]}，JSON 要完整闭合，不要解释文字"]
                    retries += 1
                    continue
                break
            shots = [s for s in arr if isinstance(s, dict)
                     and (str(s.get("desc") or "").strip()
                          or str(s.get("prompt") or "").strip())]
            if not shots:
                why = "模型返回里没有可用镜头（字段缺失或全为空）"
                if attempt < SPLIT_BLOCK_RETRY:
                    feedback = ["每个镜头至少要有 desc 或 prompt，且不能是空字符串"]
                    retries += 1
                    continue
                break
            problems = _validate_block_shots(shots, limit, cap_sec)
            if problems and attempt < SPLIT_BLOCK_RETRY:
                feedback = problems
                retries += 1
                continue
            # 接受结果：即使仍有软问题也不再等模型，交给本地 lint 标记
            before = len(shots)
            shots = _merge_excess(shots, limit)
            _split_cache_put(key, shots)          # 只缓存成功结果
            return {"bi": bi, "shots": shots, "ok": True, "why": "",
                    "secs": round(time.time() - t0, 1), "retries": retries,
                    "excess": before != len(shots), "problems": problems,
                    "cached": False}
        except Exception as e:
            why = "%s: %s" % (type(e).__name__, str(e)[:140])
            if attempt < SPLIT_BLOCK_RETRY:
                feedback = ["上次请求失败（%s），请直接输出完整 JSON、不要解释" % str(e)[:80]]
                retries += 1
                continue
            break
    # r4：失败原因带上原始返回摘要，split_err.log 里能直接看出「空响应 /
    # 思考链 / 半截 JSON / 纯解释文字」，不用再猜模型到底给了什么。
    if why and "模型返回里没有" in why:
        why += _raw_hint(raw_seen)
    return {"bi": bi, "shots": [], "ok": False, "why": why or "重试后仍无可用镜头",
            "secs": round(time.time() - t0, 1), "retries": retries,
            "excess": False, "problems": [], "cached": False}


def split_script(text, style="", want_id="", progress=None, should_stop=None,
                 max_shot_sec=None, ratio=""):
    """返回 {shots, engine, note, fell_back, failed_blocks}；模型不可用或解析失败退回本地规则。

    max_shot_sec：当前所选视频线路的单段上限（H3 = 15 秒）。它决定单镜最长多少、
    也决定整片至少几镜——一个 30 秒的内容不可能塞进 15 秒的一段里。
    want_id：用户在第一步「确认文本模型」里指定的拆镜模型；空则走默认。
    ratio：画幅（9:16 竖屏 / 16:9 横屏），影响模型选景别，也写进 shots 契约。
    progress(i, n, msg)：分块拆镜的真实进度回调，给一键全自动进度条用。
    should_stop()：提交块之前与等待返回时都会查，点了取消就 cancel 掉未开跑的请求。
    返回里带 model{id,name}，让前端能明确显示这次到底用哪条模型拆的。

    r2 并发：各块在线程池里并行（COOLCANVAS_SPLIT_WORKERS，默认 4），
    每块自带超时、校验失败带错误反馈重跑一次；结果按块序合并，叙事顺序不乱。
    整步仍有 SPLIT_TOTAL_BUDGET 墙钟预算，超了后续块直接本地补。
    """
    text = (text or "").strip()
    if not text:
        raise ValueError("剧本内容为空")
    if len(text) > 12000:
        text = text[:12000]
    # 单段上限：调用方没指定就按当前默认视频线路取（H3 是 15 秒）。
    # 放在分支外面算，是因为「模型整条挂了、全片走本地规则」那条路也要用它。
    try:
        cap_sec = int(max_shot_sec or 0) or video_max_sec()
    except (TypeError, ValueError):
        cap_sec = VIDEO_MAX_SEC_DEFAULT
    prov = _agent_provider(want_id)
    if prov:
        try:
            blocks = _split_by_scene(text)
            full_budget, quota = _shot_budget(text, blocks, cap_sec)
            combined, failed_blocks, succeeded = [], 0, 0
            fails, _t_start = [], time.time()
            _excess_note = False
            _retries_total = 0
            _cache_hits = 0
            _tick = progress if callable(progress) else (lambda i, n, m: None)
            n_blocks = len(blocks)
            workers = min(SPLIT_WORKERS, n_blocks)
            deadline = _t_start + SPLIT_TOTAL_BUDGET
            sys_prompt = SPLIT_LEAN_SYS + SPLIT_SUBJ_SYS
            results = [None] * n_blocks
            _tick(0, n_blocks, "并发拆 %d 块（%d 线程）" % (n_blocks, workers))

            # r2：串行循环换成有界线程池。每块自带 timeout，整步用 deadline 兜；
            # 提交前查预算与取消，等待中也查取消（点了取消就不再等剩余的请求）。
            ex = ThreadPoolExecutor(max_workers=workers)
            futs = {}
            try:
                for bi in range(n_blocks):
                    if callable(should_stop) and should_stop():
                        raise InterruptedError("拆镜已取消")
                    left = deadline - time.time()
                    if left <= 5:
                        results[bi] = {
                            "bi": bi, "shots": [], "ok": False,
                            "why": "整步拆镜预算已用完（%.0f 秒）" % SPLIT_TOTAL_BUDGET,
                            "secs": 0, "retries": 0, "excess": False, "problems": [],
                            "cached": False}
                        continue
                    futs[ex.submit(
                        _split_one_block, bi, blocks,
                        quota[bi] if bi < len(quota) else 4,
                        prov=prov, full_budget=full_budget, cap_sec=cap_sec,
                        style=style, ratio=ratio,
                        prev_tail=_block_tail(blocks[bi - 1]) if bi else "",
                        timeout=int(min(SPLIT_BLOCK_TIMEOUT, left)),
                        sys_prompt=sys_prompt)] = bi
                done = 0
                for fut in as_completed(futs):
                    if callable(should_stop) and should_stop():
                        raise InterruptedError("拆镜已取消")
                    bi = futs[fut]
                    try:
                        results[bi] = fut.result()
                    except Exception as e:
                        results[bi] = {
                            "bi": bi, "shots": [], "ok": False,
                            "why": "%s: %s" % (type(e).__name__, str(e)[:140]),
                            "secs": 0, "retries": 0, "excess": False, "problems": [],
                            "cached": False}
                    done += 1
                    _tick(done, n_blocks, "完成 %d/%d 块" % (done, n_blocks))
            finally:
                try:
                    ex.shutdown(wait=False, cancel_futures=True)
                except TypeError:      # Python < 3.9 没有 cancel_futures
                    ex.shutdown(wait=False)

            # 按块序合并：并发完成先后不代表叙事顺序，必须按 bi 放回。
            # 失败块只用本地规则补这一块，不让整条链路断；原因写进日志与 failed_detail。
            for bi, block in enumerate(blocks):
                r = results[bi] or {
                    "bi": bi, "shots": [], "ok": False, "why": "该块未排产",
                    "secs": 0, "retries": 0, "excess": False, "problems": [],
                    "cached": False}
                _retries_total += int(r.get("retries") or 0)
                if r.get("cached"):
                    _cache_hits += 1
                if r.get("excess"):
                    _excess_note = True
                if r.get("ok") and r.get("shots"):
                    succeeded += 1
                    combined.extend(r["shots"])
                    continue
                failed_blocks += 1
                why = r.get("why") or "模型没返回可用镜头"
                fails.append({"block": bi + 1, "why": why,
                              "secs": r.get("secs", 0),
                              "retries": r.get("retries", 0)})
                _split_trace({"at": int(time.time()), "bid": "", "block": bi + 1,
                              "blocks": n_blocks, "why": why,
                              "secs": r.get("secs", 0),
                              "retries": r.get("retries", 0),
                              "workers": workers, "concurrent": True,
                              "model": (prov.get("name") or "")})
                combined.extend(_merge_excess(
                    split_rules(block, style),
                    quota[bi] if bi < len(quota) else 4))
            _tick(n_blocks, n_blocks,
                  "模型 %d 块 / 本地补 %d 块" % (succeeded, failed_blocks))

            # 全片上限统一守一次：r2 删掉 quota 补齐循环后，靠这里而不是「各块之和」
            # 来兜住 total。仍按 prio 丢弃、绝不拼接。
            if len(combined) > full_budget:
                before = len(combined)
                combined = _merge_excess(combined, full_budget)
                if len(combined) != before:
                    _excess_note = True

            if combined:
                clean = []
                for i, s in enumerate(combined):
                    if not isinstance(s, dict):
                        continue
                    clean.append({
                        "no": i + 1,
                        "title": str(s.get("title") or "").strip(),
                        "subjects": [str(x).strip() for x in (s.get("subjects") or [])
                                     if str(x).strip()][:9],
                        "extras": str(s.get("extras") or "").strip(),
                        "scene": str(s.get("scene") or "").strip(),
                        # r3：缺省景别/运镜交给 apply_beat_language 按 beat 查表，
                        # 不再按镜头序号机械轮转（那样反转镜也可能拿到「远景」）。
                        # 本地 split_rules 兜底仍自带 size/cam，不受影响。
                        "size": str(s.get("size") or "").strip(),
                        "cam": str(s.get("cam") or "").strip(),
                        "dur": clamp_dur(s.get("dur") or 5, max_sec=cap_sec, floor=3),
                        "desc": str(s.get("desc") or "").strip(),
                        "dialogue": str(s.get("dialogue") or "").strip(),
                        "dialogue_type": str(s.get("dialogue_type") or "").strip(),
                        "summary": str(s.get("summary") or "").strip(),
                        # r2 结构字段：节拍 / 轴线 / 视线方向 / 镜间转场 / 画幅。
                        # 归一成代码枚举，不认识的值落到安全默认，由 lint_sequence 校验跨镜关系。
                        "beat": norm_enum(s.get("beat"), _BEAT_ALIAS, BEAT_TYPES) or "setup",
                        "axis": norm_enum(s.get("axis"), _AXIS_ALIAS, AXIS_VALUES) or "neutral",
                        "screen_direction": (norm_enum(
                            s.get("screen_direction") or s.get("screen_dir"),
                            _DIR_ALIAS, SCREEN_DIRS) or "hold"),
                        "transition": (norm_enum(s.get("transition"), _TRANS_ALIAS,
                                                 TRANSITIONS) or "cut"),
                        "ratio": (str(ratio).strip() if str(ratio).strip() in RATIOS
                                  else "16:9"),
                        "prio": prio_norm(s.get("prio"), s, i, len(combined)),
                        "first_frame": str(s.get("first_frame") or s.get("desc") or "").strip(),
                        "prompt": str(s.get("prompt") or s.get("desc") or "").strip(),
                    })
                    if s.get("overflow_warn"):
                        clean[-1]["overflow_warn"] = s["overflow_warn"]
                if clean:
                    clean = postprocess_shots(clean, text, max_sec=cap_sec,
                                              style=style, ratio=ratio)
                    _mu = {"id": prov.get("id") or "", "name": prov.get("name") or "智能体"}
                    # 全部块都失败 → 诚实标成规则拆分，别让用户以为用了 AI
                    if succeeded == 0:
                        return {"shots": clean, "engine": "rule", "fell_back": True,
                                "model_used": _mu, "failed_detail": fails,
                                "note": ("文本模型不可用，全片退回本地规则拆分（%d 块均失败：%s）"
                                         % (failed_blocks, "；".join(
                                             "第%d块 %s" % (x["block"], (x["why"] or "")[:60])
                                             for x in fails[:3])))}
                    _note = "由「%s」并发 %d 线程、分 %d 块拆出 %d 镜（全片上限 %d 镜，单镜上限 %d 秒）" % (
                        prov.get("name") or "智能体", workers, n_blocks, len(clean),
                        full_budget, cap_sec)
                    if _retries_total:
                        _note += "（%d 次块级校验带反馈重跑）" % _retries_total
                    if _cache_hits:
                        _note += "（%d 块命中缓存，未重复调用模型）" % _cache_hits
                    if _excess_note:
                        _note += "（超量的块已按优先级丢弃，未做合并）"
                    if failed_blocks:
                        _note += "（%d 块模型失败已用本地补）" % failed_blocks
                    return {"shots": clean, "engine": "model", "model_used": _mu,
                            "failed_detail": fails,
                            "split_workers": workers,
                            "block_retries": _retries_total,
                            "cache_hits": _cache_hits,
                            "llm_qps": LLM_QPS,
                            "rate_retry": SPLIT_RATE_RETRY,
                            "elapsed": round(time.time() - _t_start, 1),
                            # 部分块降级时 fell_back 仍是 False，前端会以为整片都是模型出的。
                            # 补一个结构化标记，别只靠 note 里的中文提示。
                            "partial_fallback": bool(failed_blocks),
                            "fallback_blocks": failed_blocks,
                            "total_blocks": n_blocks,
                            "note": _note + "，时长本地精算+H3提示词已优化"}
            fallback = "模型返回的不是镜头表，已退回本地规则"
        except InterruptedError:
            raise          # 用户点了取消：别吞掉，让上层立刻停
        except Exception as e:
            fallback = "调用文本模型失败（%s），已退回本地规则" % str(e)[:120]
            _split_trace({"at": int(time.time()), "block": 0, "why": str(e)[:200],
                          "model": (prov.get("name") or "")})
    else:
        fallback = "还没配文本模型，用本地规则拆分（设置 → 接口 → 文本模型）"
    shots = split_rules(text, style)
    shots = postprocess_shots(shots, text, max_sec=cap_sec, style=style, ratio=ratio)
    return {"shots": shots, "engine": "rule",
            "model_used": ({"id": prov.get("id") or "", "name": prov.get("name") or "智能体"}
                           if prov else {"id": "", "name": "本地规则"}),
            "fell_back": True, "note": fallback}


# ---------------------------------------------------------------- 一键全自动
# 把「拆镜 → 补资产 → 排产 → night 开跑」四步在后端一次串完，前端只发一段剧本。
# 关键顺序：资产图先出片，镜头才提交 —— 否则镜头排队时资产还没图，参考图就空了。
# 靠调度器的 after 依赖实现：镜头链头挂在最后一张资产图后面，
# job_prepare_cb 在提交那一刻重算 spec，那时资产图已有 src，能 snapshots 到视频里。
def _new_node_id(prefix="n"):
    return "%s%d" % (prefix, int(time.time() * 1000))


# 图片区 / 视频区固定分区（跟前端 app.js 的 IMG_X/IMG_COLS/VIDEO_GAP 保持一致）
IMG_X, IMG_W, IMG_GX, IMG_COLS, IMG_ROW_H = 520, 560, 40, 3, 480
# 卡片实际渲染宽度是 560（app.js addNode 里 gen/genimg 强制 560，右侧要放资源栏）。
# 这里以前写 360、列距 390，卡片右侧多出 200px 正好压住下一张——画布上「图片叠起来」就是这个。
# 宽与步长必须等于 560，两边常量再同步。
VIDEO_GAP = 240
VIDEO_ZONE_X = IMG_X + IMG_COLS * (IMG_W + IMG_GX) - IMG_GX + VIDEO_GAP
BAND_W, BAND_H = 0, 0     # 不再生成场次标题条；保留常量仅为兼容旧测试


CJK_RE = re.compile("[一-鿿]")


def _flat(txt):
    """去掉括号里的语气提示，留干净的句子。"""
    return re.sub(r"[（(][^）)]*[）)]", "", str(txt or "")).strip()


def _cjk_short(txt, n=12):
    """中文摘要：按句读往后接，凑够 n 字再停，避免只截出「林晚」两个字。"""
    parts = [x.strip(" 　") for x in re.split("[。！？；，," + chr(10) + "]", _flat(txt)) if x.strip(" 　")]
    out = ""
    for part in parts:
        if not out:
            out = part
        elif len(out) + 1 + len(part) <= n:
            out = out + "，" + part
        else:
            break
        if len(out) >= n - 2:
            break
    return out[:n].strip(" ，")


def _speech(txt):
    """台词去掉「角色（语气）：」这层壳，只留说出来的话。"""
    t = _flat(txt)
    t = re.sub(r"^[^：:]{1,24}[：:]", "", t).strip()
    return t


def shot_title(shot, idx=0):
    """镜头题名：编号 + 中文短标题（#3 林晚抬眼看向王振）。

    优先级：模型给的中文 title > 中文 desc > 中文台词。
    老镜头只有英文 desc，硬截英文会变成「#2 Lin Wan d」这种碎词，
    所以宁可退回台词（保留原文语言），再没有就只留编号，不出英文残句。
    """
    s = shot if isinstance(shot, dict) else {}
    no = "#%s" % (s.get("no") or idx + 1)
    t = _cjk_short(s.get("title"))
    if t and CJK_RE.search(t):
        return no + " " + t
    d = _cjk_short(s.get("desc"))
    if d and CJK_RE.search(d):
        return no + " " + d
    line = _cjk_short(_speech(s.get("dialogue")))
    if line and CJK_RE.search(line):
        return no + " " + line
    return no


def repair_bad_titles(d):
    """老数据里标题就是文件名（带时间戳哈希）的，读出来时顺手换成中文题名。
    只动「明显是自动名」的，用户自己起的英文名不碰。"""
    if not isinstance(d, dict):
        return d
    for n in (d.get("nodes") or []):
        if not isinstance(n, dict) or n.get("type") != "gen":
            continue
        nm = str(n.get("name") or "")
        if not (re.search(r"_[0-9]{8}_[0-9]{6}_[0-9a-f]{5}", nm) or
                re.search(r"[.](mp4|mov|webm|m4v)$", nm, re.I)):
            continue
        shot = n.get("shot") or {}
        fixed = shot_title(shot, int(shot.get("no") or 0) - 1)
        if fixed and fixed != nm:
            n["name"] = fixed
    return d


def relayout_board(bid):
    """按当前分区常量重排一整块画板：图片区占左、视频区占右，卡片之间不叠。

    老画板是按 IMG_W=360 排的，可卡片实际渲染 560，右边那张就被压住一半。
    改常量只能救新节点，老节点得靠这里按新步长重算坐标。
    """
    d = load_board(bid)
    nodes = [n for n in (d.get("nodes") or []) if isinstance(n, dict)]
    if not nodes:
        return {"moved": 0}
    imgs = [n for n in nodes if n.get("type") == "genimg"]
    gens = [n for n in nodes if n.get("type") == "gen"]
    moved = 0
    # 图片区：从现有最左/最上起排，3 列
    if imgs:
        imgs.sort(key=lambda n: (int(n.get("y") or 0), int(n.get("x") or 0)))
        x0 = min(int(n.get("x") or IMG_X) for n in imgs)
        y0 = min(int(n.get("y") or 0) for n in imgs)
        for i, n in enumerate(imgs):
            col, row = i % IMG_COLS, i // IMG_COLS
            nx, ny = x0 + col * (IMG_W + IMG_GX), y0 + row * IMG_ROW_H
            if int(n.get("x") or 0) != nx or int(n.get("y") or 0) != ny:
                moved += 1
            n["x"], n["y"], n["w"], n["h"] = nx, ny, IMG_W, 400
    # 视频区：从 VIDEO_ZONE_X 起排，2 列
    if gens:
        gens.sort(key=lambda n: (int((n.get("shot") or {}).get("no") or 0),
                                 int(n.get("y") or 0)))
        y0 = min(int(n.get("y") or 0) for n in gens)
        for i, n in enumerate(gens):
            col, row = i % 2, i // 2
            nx = VIDEO_ZONE_X + col * (560 + 60)
            ny = y0 + row * (430 + 72)
            if int(n.get("x") or 0) != nx or int(n.get("y") or 0) != ny:
                moved += 1
            n["x"], n["y"], n["w"], n["h"] = nx, ny, 560, 430
    save_board(d, bid)
    return {"moved": moved, "images": len(imgs), "shots": len(gens),
            "img_cols": IMG_COLS, "video_x": VIDEO_ZONE_X}


def shots_to_nodes(bid, shots, ratio="16:9", video_model="", style=""):
    """把拆镜结果落成画布上的镜头节点 + link 链（后端版的 layoutShotCards）。

    节点字段严格照前端 ser() 白名单写，多一个字段前端读不到、少一个字段链路断。
    镜头节点类型是 gen；排产时 job_spec_of 会把 prio/scene 从嵌套的 shot 里取。
    """
    shots = [s for s in (shots or []) if isinstance(s, dict)]
    if not shots:
        return {"ids": [], "note_id": ""}
    d = load_board(bid)
    nodes = [n for n in (d.get("nodes") or []) if isinstance(n, dict)]
    edges = [e for e in (d.get("edges") or []) if isinstance(e, dict)]

    # 重跑一键全自动：先清掉上一次建的剧本便签及其镜头/场次条，避免叠成两套
    stale_ids = set()
    for n in nodes:
        if n.get("type") == "note" and n.get("splitIds"):
            stale_ids.add(n.get("id"))
            stale_ids.update(x for x in (n.get("splitIds") or []) if x)
    if stale_ids:
        nodes = [n for n in nodes if n.get("id") not in stale_ids]
        edges = [e for e in edges
                 if e.get("from") not in stale_ids and e.get("to") not in stale_ids]

    stamp = int(time.time() * 1000)

    # 剧本原文留一张便签在镜头左边，跟前端拆镜的布局一致（note → #1 → #2 …）
    note_id = "n%dnote" % stamp
    script_note = {
        "id": note_id, "type": "note",
        "x": 80, "y": 90, "w": 320, "h": 220,
        "text": str((shots[0].get("_script") or ""))[:12000],
    }
    nodes.append(script_note)

    # 用户选的视频线路：vidSplit 格式「线路id|模型名」，都可能为空
    want_prov, want_model = "", ""
    vm = str(video_model or "").strip()
    if vm:
        if "|" in vm:
            want_prov, want_model = [x.strip() for x in vm.split("|", 1)]
        elif _prov_exists(vm, "video"):
            want_prov = vm
        else:
            want_model = vm

    # 按场次分组，保持出现顺序，规规矩矩排布（节点真实尺寸 560×430，别再按 322 算）
    CW, CH, GX, GY = 560, 430, 60, 72
    COLS, GROUP_GAP = 2, 100
    x0, y = VIDEO_ZONE_X, 90          # 视频固定右侧分区，左边整块留给图片资产

    groups, gmap = [], {}
    for s in shots:
        key = str(s.get("scene") or "").strip() or "未分场"
        if key not in gmap:
            gmap[key] = {"scene": key, "shots": []}
            groups.append(gmap[key])
        gmap[key]["shots"].append(s)

    made = []
    for g in groups:
        # 不生成场次标题条：场次只在节点数据和间距里体现，画布上不再出现横条
        for j, s in enumerate(g["shots"]):
            nid = "n%ds%02d" % (stamp, len(made))
            col, row = j % COLS, j // COLS
            pr = prio_norm(s.get("prio"), s, len(made), len(shots))
            s = dict(s)
            s["prio"] = pr
            node = {
                "id": nid, "type": "gen",
                "x": x0 + col * (CW + GX), "y": y + row * (CH + GY),
                "w": CW, "h": CH,
                "name": shot_title(s, len(made)),
                "prompt": str(s.get("prompt") or s.get("desc") or "").strip(),
                "duration": clamp_dur(s.get("dur") or 6, prov=want_prov),
                "prio": pr,
                "ratio": str(ratio or "16:9"),
                "resolution": str(s.get("resolution") or "768p"),
                "refs": [], "shot": s,
            }
            # 结构化真源随节点存下来：挂图后 rebuild_node_prompt 直接读它，
            # 不再靠正则从拼好的六段串里剥正文（那会把模型写的主体剥没）。
            for k in ("core", "segments", "style", "scene_time", "dialogue_type",
                      "lint", "needs_review", "dur_cap", "extras",
                      "beat", "axis", "screen_direction", "transition"):
                if s.get(k) is not None:
                    node[k] = s[k]
            if style:
                node["style"] = style
            if s.get("dialogue"):
                node["shot"]["dialogue"] = str(s["dialogue"])
            if want_prov:
                node["prov"] = want_prov
            if want_model:
                node["model"] = want_model
            nodes.append(node)
            made.append(nid)

        rows_of_group = (len(g["shots"]) + COLS - 1) // COLS
        y += rows_of_group * (CH + GY) - GY + GROUP_GAP

    # link 链：note → #1 → #2 → …（后面 run_jobs 按它排拍摄顺序；标题条不进链）
    prev = note_id
    for nid in made:
        edges.append({"id": "e%d%s" % (stamp, nid), "from": prev, "to": nid,
                      "kind": "link"})
        prev = nid
    script_note["splitIds"] = made   # 重复一键全自动时清理上一批
    d["nodes"], d["edges"] = nodes, edges
    save_board(d, bid)
    # 把这次真实建出来的节点一起返回：排产直接用这份快照，
    # 不必再回读画板文件（浏览器自动存盘有可能在中间用旧状态把新节点覆盖掉）。
    made_set = set(made)
    return {"ids": made, "note_id": note_id,
            "nodes": [n for n in nodes if n.get("id") in made_set]}


def _prov_exists(pid, kind):
    pid = str(pid or "").strip()
    return any(it.get("id") == pid and it.get("kind") == kind
               for it in (_PROV.get("items") or []))


def _asset_base(a):
    base = os.path.splitext(str((a or {}).get("assetLabel") or (a or {}).get("name") or ""))[0]
    for p in ("角色_", "角色-", "群演_", "群演-", "场景_", "场景-", "道具_", "道具-"):
        if base.startswith(p):
            return base[len(p):]
    return base


def _asset_is_scene(a):
    a = a or {}
    return ("场景" in str(a.get("assetType") or "")) or \
           str(a.get("assetLabel") or a.get("name") or "").startswith(("场景_", "场景-"))


def _scene_score(base, scene_text):
    """场景资产基名可能写『办公区_白天』，场次写『内景·办公区·白天』。
    按分词命中数打分，别再要求整串一模一样（那是场景图永远挂不上的原因）。"""
    toks = [t for t in re.split(r"[_\-·\s]+", str(base or "")) if len(t) >= 2]
    return sum(1 for t in toks if t in str(scene_text or ""))


REFMAP_VERSION = 1
SLOT_PREFIX = {"角色": "RM", "群演": "RM", "场景": "CJ", "道具": "DJ"}


def build_refmap(bid):
    """给画板上的资产图编槽位：RM=主体/角色（含群演）、CJ=场景、DJ=道具。

    槽位号就是提交时 reference_images 的序号，prompt 里的 <Picture N> 必须对得上它。
    以前只有 refs 的 id/name，谁在第几位全靠数组顺序，换个顺序就指错图；
    这张表把「槽位 → 文件 → 校验状态」钉死，指错能从结构上看出来。

    status：verified=有落盘图；pending=节点在但还没出图；missing=引用了却找不到文件。
    """
    d = load_board(bid)
    nodes = [n for n in (d.get("nodes") or []) if isinstance(n, dict)]
    slots = {}
    counters = {}
    for n in nodes:
        if n.get("type") not in ("image", "genimg"):
            continue
        label = str(n.get("assetLabel") or n.get("name") or "").strip()
        if not label:
            continue
        kind = str(n.get("assetType") or "")
        if not kind:
            if label.startswith(("场景_", "场景-")):
                kind = "场景"
            elif label.startswith(("道具_", "道具-")):
                kind = "道具"
            elif label.startswith(("群演_", "群演-")):
                kind = "群演"
            else:
                kind = "角色"
        prefix = SLOT_PREFIX.get(kind, "RM")
        counters[prefix] = counters.get(prefix, 0) + 1
        sid = "%s%02d" % (prefix, counters[prefix])
        media = _node_media(n)
        if media:
            status = "verified"
        elif n.get("status") in ("run", "err"):
            status = "pending"
        else:
            status = "pending"
        slots[sid] = {"node": n.get("id") or "", "file": media or "",
                      "label": label, "kind": kind, "status": status}
    rm = {"version": REFMAP_VERSION, "slots": slots,
          "counts": {"RM": counters.get("RM", 0), "CJ": counters.get("CJ", 0),
                     "DJ": counters.get("DJ", 0)},
          "updatedAt": int(time.time())}
    # 落盘：前端存盘只带 nodes/edges/view，refmap 由服务端维护，不会被覆盖
    d["refmap"] = rm
    try:
        save_board(d, bid)
    except Exception:
        pass
    return rm


def refmap_of(bid, refresh=False):
    """读映射表；refresh=True 时按当前资产重新编号（新加/删资产后调用）。"""
    d = load_board(bid)
    rm = d.get("refmap")
    if refresh or not isinstance(rm, dict) or rm.get("version") != REFMAP_VERSION:
        return build_refmap(bid)
    return rm


def slots_for_node(node, rm, by_id=None):
    """把一镜的 refs 翻成「有序槽位表」：顺序即 <Picture N> 的序号。

    文件以资产节点"当前"的 src 为准（by_id 传进来时），refmap 里的 file 只当缓存兜底：
    换掉资产图之后，引用跟着节点走，不会继续喂旧文件。
    """
    by_node = {}
    for sid, v in (rm.get("slots") or {}).items():
        if isinstance(v, dict) and v.get("node"):
            by_node[v["node"]] = (sid, v)
    out = []
    for r in (node.get("refs") or []):
        rid = (r or {}).get("id")
        if not rid:
            continue
        sid, v = by_node.get(rid, ("", {}))
        if not sid:
            continue
        media = ""
        if by_id:
            media = _node_media(by_id.get(rid))
        if not media:
            media = str(v.get("file") or "")
        status = "verified" if (media and os.path.isfile(os.path.join(MEDIA_DIR, media))) else "pending"
        out.append({"n": len(out) + 1, "slot": sid, "node": rid, "file": media,
                    "status": status,
                    "label": v.get("label") or (r or {}).get("name") or ""})
        if len(out) >= 9:
            break
    return out


def auto_link_assets(bid, fix=False):
    """把资产图挂到镜头 refs 上：场景图按场次强制先挂，再挂角色/道具。

    以前只做「资产名出现在镜头文字里」的字符串匹配，场景名带下划线、
    场次名带间隔号，永远匹配不上，镜头就只剩人物设定卡，背景全靠模型脑补。
    """
    d = load_board(bid)
    nodes = [n for n in (d.get("nodes") or []) if isinstance(n, dict)]
    by_id = {n.get("id"): n for n in nodes if n.get("id")}
    pics = [n for n in nodes if n.get("type") in ("image", "genimg")
            and (n.get("assetLabel") or n.get("name"))]
    if not pics:
        return 0
    # fix=True 时连「已经有 refs」的镜头一起规整：场景图必须落在第 1 张。
    # 只认空 refs 的老写法有个死结——早期错挂成角色图之后再也不会被纠正，
    # 旧画板上 37 镜里 31 镜首图是角色图就是这么攒下来的。
    shots = [n for n in nodes if n.get("type") == "gen"
             and (fix or not (n.get("refs") or []))]
    if not shots:
        return 0
    scenes = [a for a in pics if _asset_is_scene(a)]
    others = [a for a in pics if not _asset_is_scene(a)]
    linked = 0
    for n in shots:
        s = n.get("shot") or {}
        scene_text = " ".join(str(x or "") for x in
                              (s.get("scene"), n.get("name"), s.get("desc"),
                               s.get("dialogue"), n.get("prompt")))
        refs, seen = [], set()
        old = [r for r in (n.get("refs") or []) if isinstance(r, dict) and r.get("id")]

        def add(a):
            if len(refs) >= 9 or a.get("id") in seen:
                return
            seen.add(a.get("id"))
            base = _asset_base(a)
            refs.append({"id": a.get("id"), "name": a.get("name") or base,
                         "type": a.get("assetType") or ""})

        def add_ref(r):
            rid = str(r.get("id") or "")
            if len(refs) >= 9 or not rid or rid in seen:
                return
            seen.add(rid)
            refs.append({"id": rid, "name": r.get("name") or "",
                         "type": r.get("type") or ""})

        # ① 场景优先：一镜必有一张场景图，保证空间连贯
        best, score = None, 0
        for a in scenes:
            sc = _scene_score(_asset_base(a), scene_text)
            if sc > score:
                best, score = a, sc
        if not best and len(scenes) == 1:
            best = scenes[0]        # 全片只有一个场景时直接锁它
        if best:
            add(best)
        # ①-b 规整模式下，镜头自己原来的引用按原顺序留在场景图后面
        for r in (old if fix else ()):
            add_ref(r)
        # ② 角色/群演/道具：名字出现在镜头文字里才算命中
        for a in others:
            if len(refs) >= 9:
                break
            base = _asset_base(a)
            if base and len(base) >= 2 and base in scene_text:
                add(a)
        if not refs:
            continue
        if old and refs == old:
            continue                # 已经是规整过的，不白写一遍、不重复补提示词标签
        n["refs"] = refs
        # 槽位映射：顺序即 <Picture N> 的序号，指错图能从结构上查出来
        try:
            _rm = refmap_of(bid)
            _slots = slots_for_node(n, _rm, by_id)
            if _slots:
                n["slots"] = _slots
        except Exception:
            _slots = []
        # 不再往 prompt 串尾追加「；参考图 <Picture N> …」。
        # 六段串以 **non_diegetic_music** 结尾，追加的标签会落进配乐字段的值里（#10），
        # 而且检查条件写的是「参考图 @图」、追加的却是「<Picture N>」，格式不匹配 →
        # 每次 relink 都重复追加，幂等失效。
        # 引用统一由下面的 rebuild_node_prompt 从 slots 写进
        # subject_definitions / retention_analysis，那里才是厂商口径里该放的位置。
        linked += 1
    # 槽位编好后重建六段式：拆镜时还没有资产，这段必须等到这里才补得全
    for n in nodes:
        if isinstance(n, dict) and n.get("type") == "gen" and n.get("refs"):
            try:
                _rm2 = refmap_of(bid)
                _sl2 = slots_for_node(n, _rm2, by_id)
                if _sl2:
                    n["slots"] = _sl2
                rebuild_node_prompt(n)
            except Exception as e:
                # 重建失败要留痕，别静默：否则用户看到的是「挂完图提示词变短了」却查不到原因
                n["rebuild_err"] = "%s: %s" % (type(e).__name__, str(e)[:160])
                _split_trace({"at": int(time.time()), "why": "rebuild_node_prompt_failed",
                              "node": n.get("id"), "err": str(e)[:200]})
    if linked or any(n.get("segments") for n in nodes if isinstance(n, dict)):
        save_board(d, bid)
    return linked


# ---- 一键全自动的进度台账（内存，按 run_id 索引，后台线程写 / 前端轮询读） ----
# 只记「真实发生的阶段」：某步开始、某步做完、真实产出数字。百分比由完成步数算，
# 不用定时器伪造进度条。服务重启会丢台账，但那时队列/档案还在，HUD 会接着盯。
AUTORUN_PROG = {}
AUTORUN_LOCK = threading.Lock()
# 阶段定义：k=键 t=显示名。顺序即执行顺序，进度按此算。
AUTORUN_STEPS = [
    ("split",   "拆镜（等文本模型）"),
    ("nodes",   "建镜头节点与连线"),
    ("assets",  "清点并补资产"),
    ("link",    "挂资产参考图"),
    ("queue",   "排产入队"),
    ("start",   "开跑就绪"),
]
# 第三方限流识别：只用来给用户看人话，不把 429 说成「积分不足」。
_AUTORUN_RATE_RE = re.compile(r"(429|rate\s*limit|too\s*many\s*requests|速率限制|限流)", re.I)


def _autorun_snapshot(obj):
    """JSON 化副本，前端改到手里的字段不会反向改后台台账。"""
    try:
        return json.loads(json.dumps(obj, ensure_ascii=False))
    except Exception:
        return dict(obj) if isinstance(obj, dict) else obj


def _autorun_counts_locked(p):
    """从队列统计本 run 建出来的 job：待跑 / 在跑 / 已完成。

    台账在 run_auto_jobs 里收齐 job id 后就不会再变；RUN 的远程任务不能碰，
    所以这里只读状态、不改队列。取消接口复用同一份计数，前端二次确认的 N/M
    和「已保留 K 个」都来自这里。
    """
    ids = [str(x) for x in (p.get("job_ids") or []) if x]
    if SCHED and ids and callable(getattr(SCHED, "get", None)):
        pending = running = completed = failed = cancelled = 0
        done_ids = []
        for jid in ids:
            j = SCHED.get(jid) or {}
            st = str(j.get("status") or "").upper()
            if st == "PENDING":
                pending += 1
            elif st == "RUN":
                running += 1
            elif st == "OK":
                completed += 1
                done_ids.append(jid)
            elif st == "FAIL":
                failed += 1
            elif st == "CANCEL":
                cancelled += 1
        p["pending"], p["running"], p["completed"] = pending, running, completed
        p["completed_jobs"] = done_ids
        p["job_stat"] = {"pending": pending, "running": running, "ok": completed,
                         "fail": failed, "cancel": cancelled}
    elif not p.get("job_stat"):
        p["job_stat"] = {"pending": 0, "running": 0, "ok": 0, "fail": 0, "cancel": 0}
    return p


def _autorun_new_run(bid, concurrency=0):
    """建一条进度台账，返回 run_id。"""
    rid = "ar%d%04x" % (int(time.time() * 1000), random.randint(0, 0xffff))
    with AUTORUN_LOCK:
        # 只留最近 40 条，别无限涨
        if len(AUTORUN_PROG) > 40:
            for k in sorted(AUTORUN_PROG, key=lambda x: AUTORUN_PROG[x].get("ts", 0))[:20]:
                AUTORUN_PROG.pop(k, None)
        AUTORUN_PROG[rid] = {
            "run_id": rid, "bid": bid, "state": "running", "error": "",
            "pct": 0, "cur": "提交已收到，准备拆镜…", "detail": "",
            "steps": [{"k": k, "t": t, "s": "wait", "d": ""} for k, t in AUTORUN_STEPS],
            "result": None, "ts": time.time(),
            "failed_stage": "", "cancelled_at": 0, "cancel_flag": False,
            "cancel_result": None, "cancel_reason": "",
            "job_ids": [], "wb_job_ids": [], "completed_jobs": [],
            "pending": 0, "running": 0, "completed": 0,
            "job_stat": {"pending": 0, "running": 0, "ok": 0, "fail": 0, "cancel": 0},
            "concurrency": max(1, min(6, int(concurrency or 0) or 2)),
        }
    return rid


def _autorun_emit(rid, step, status, detail=""):
    """后台线程回调：把某一步标记成 run/done，附真实细节；重算百分比。

    取消标志一立就不再写阶段/百分比——用户点了取消之后，进度条不能自己往前爬。
    """
    if not rid:
        return
    with AUTORUN_LOCK:
        p = AUTORUN_PROG.get(rid)
        if not p or p.get("cancel_flag"):
            return
        steps = p["steps"]
        hit = next((s for s in steps if s["k"] == step), None)
        if hit:
            hit["s"] = status
            if detail:
                hit["d"] = str(detail)[:160]
        done = sum(1 for s in steps if s["s"] == "done")
        p["pct"] = int(round(done * 100.0 / len(steps)))
        if status == "run":
            label = next((t for k, t in AUTORUN_STEPS if k == step), step)
            p["cur"] = label + "…"
            p["failed_stage"] = step
        if detail:
            p["detail"] = str(detail)[:200]
        p["ts"] = time.time()


def _autorun_jobs(rid, made):
    """排产结果是本 run 唯一可信的 job 归属，收进台账供取消/计数用。"""
    if not rid:
        return
    with AUTORUN_LOCK:
        p = AUTORUN_PROG.get(rid)
        if not p or p.get("cancel_flag"):
            return
        ids = []
        for j in (made or []):
            jid = str((j or {}).get("id") or "")
            if jid and jid not in ids:
                ids.append(jid)
        p["job_ids"] = ids
        _autorun_counts_locked(p)


def _autorun_wb_jobs(rid, ids):
    """WorkBuddy 资产派单也记进台账，run 级取消时复用 wb_cancel 一起撤。"""
    if not rid:
        return
    with AUTORUN_LOCK:
        p = AUTORUN_PROG.get(rid)
        if not p or p.get("cancel_flag"):
            return
        got = []
        for jid in (ids or []):
            jid = str(jid or "")
            if jid and jid not in got:
                got.append(jid)
        p["wb_job_ids"] = got


def _autorun_error_obj(raw):
    """限流错误单独结构化，其余仍存字符串（兼容已有前端/测试）。"""
    s = str(raw or "")[:300]
    if not s or not _AUTORUN_RATE_RE.search(s):
        return s
    return {"code": 429,
            "source": "api.lk888.ai" if "lk888" in s.lower() else "第三方线路",
            "message": s, "at": time.strftime("%H:%M")}


def _autorun_cancelled(rid):
    with AUTORUN_LOCK:
        p = AUTORUN_PROG.get(str(rid or ""))
        return bool(p and p.get("cancel_flag"))


def _autorun_finish(rid, res):
    """后台线程收尾：成功置 ok/100%，失败置 error 并写真实原因。

    取消过的 run 绝不覆盖 cancelled 状态、pct 和已完成的 steps。
    """
    with AUTORUN_LOCK:
        p = AUTORUN_PROG.get(rid)
        if not p:
            return
        if isinstance(res, dict) and res.get("jobs") and not p.get("job_ids"):
            p["job_ids"] = [str(j.get("id")) for j in res["jobs"]
                            if isinstance(j, dict) and j.get("id")]
        if p.get("state") == "cancelled" or p.get("cancel_flag"):
            _autorun_counts_locked(p)
            return
        if isinstance(res, dict) and res.get("ok"):
            p["state"] = "ok"
            p["pct"] = 100
            p["cur"] = "已开跑"
            p["result"] = res
        else:
            p["state"] = "error"
            p["error"] = _autorun_error_obj(
                res.get("error") if isinstance(res, dict) else res)
            p["cur"] = "失败"
            # 限流不是积分问题：把第三方线路并发压到 1，避免继续打 429。
            if isinstance(p["error"], dict) and SCHED and callable(
                    getattr(SCHED, "set_concurrency", None)):
                try:
                    SCHED.set_concurrency(1)
                    p["concurrency"] = 1
                except Exception:
                    pass
        _autorun_counts_locked(p)
        p["ts"] = time.time()


def autorun_cancel(rid, reason=""):
    """取消整条 run：停后续阶段 + 撤销名下 PENDING，绝不碰已提交的 RUN。

    幂等：已取消的 run 直接回第一次的结果。返回
    {ok, cancelled_jobs[], still_running[], cancelled_pending, still_running_n,
     completed, state, job_stat, cancelled_at}。
    单项 job 取消走 /api/jobs，不进这里——那个只改 job，不翻 run 态。
    """
    rid = str(rid or "")
    with AUTORUN_LOCK:
        p = AUTORUN_PROG.get(rid)
        if not p:
            return {"ok": False, "error": "进度不存在或已过期"}
        _autorun_counts_locked(p)
        if p.get("state") == "cancelled" and isinstance(p.get("cancel_result"), dict):
            return _autorun_snapshot(p["cancel_result"])
        if p.get("state") in ("ok", "error"):
            res = {"ok": True, "cancelled_pending": 0, "cancelled_jobs": [],
                   "still_running": [], "still_running_n": 0,
                   "completed": p.get("completed", 0),
                   "job_stat": _autorun_snapshot(p.get("job_stat") or {}),
                   "state": p["state"], "note": "任务已结束，没有可撤销的阶段"}
            return res
        p["cancel_flag"] = True
        p["cancelled_at"] = time.time()
        p["state"] = "cancelled"
        p["cur"] = "已停止后续生成"
        p["detail"] = "已完成内容已保留；已提交任务可能仍会完成"
        p["cancel_reason"] = str(reason or "")[:120]
        cancelled_jobs = []
        still_running = []
        ids = [str(x) for x in (p.get("job_ids") or []) if x]
        if SCHED and ids and callable(getattr(SCHED, "get", None)):
            for jid in ids:
                j = SCHED.get(jid) or {}
                st = str(j.get("status") or "").upper()
                if st == "PENDING":
                    # 复用队列现成的 cancel，不自己写 PENDING→CANCEL 的状态机
                    if callable(getattr(SCHED, "cancel", None)) and SCHED.cancel(jid):
                        cancelled_jobs.append(jid)
                elif st == "RUN":
                    still_running.append(jid)   # 远程已受理，只如实告诉用户
        wb_ids = [str(x) for x in (p.get("wb_job_ids") or []) if x]
        if wb_ids:
            # WorkBuddy 派单走它自己的撤销通道，同样是复用不是另起一套
            try:
                wbres = wb_cancel(wb_ids, note="一键全自动已取消")
                for jid in (wbres.get("cancelled") or []):
                    if str(jid) not in cancelled_jobs:
                        cancelled_jobs.append(str(jid))
            except Exception:
                pass
        p["pending"] = max(0, int(p.get("pending") or 0) - len(cancelled_jobs))
        p["running"] = len(still_running)
        _autorun_counts_locked(p)
        p["ts"] = time.time()
        res = {"ok": True, "cancelled_pending": len(cancelled_jobs),
               "cancelled_jobs": cancelled_jobs,
               "still_running": still_running, "still_running_n": len(still_running),
               "completed": p.get("completed", 0),
               "job_stat": _autorun_snapshot(p.get("job_stat") or {}),
               "state": "cancelled", "cancelled_at": p["cancelled_at"]}
        p["cancel_result"] = res
        return dict(res)


def autorun_progress(rid):
    """前端轮询读进度，返回副本（不暴露内部字典引用）。"""
    with AUTORUN_LOCK:
        p = AUTORUN_PROG.get(str(rid or ""))
        return _autorun_snapshot(_autorun_counts_locked(p)) if p else None


def autorun_bg(rid, *args, **kwargs):
    """线程里跑同步 autorun，把真实阶段通过回调写进台账。"""
    kwargs["progress"] = lambda k, s, d="": _autorun_emit(rid, k, s, d)
    kwargs["cancel_check"] = lambda: _autorun_cancelled(rid)
    kwargs["job_hook"] = lambda made: _autorun_jobs(rid, made)
    kwargs["wb_hook"] = lambda ids: _autorun_wb_jobs(rid, ids)
    kwargs["run_id"] = rid
    try:
        res = autorun(*args, **kwargs)
    except Exception as e:
        res = {"ok": False, "error": "一键成片异常：%s" % str(e)[:200]}
    _autorun_finish(rid, res)


def autorun(bid, script, style="", ratio="16:9", image_model="",
            video_model="", force=False, mode="night", asset_engine="", progress=None,
            cancel_check=None, job_hook=None, run_id="", wb_hook=None, split_model_id=""):
    """一键全自动总控：剧本进 → 镜头/资产节点 → 排产 → night 开跑。

    返回 {ok, shots, assets, linked, queued, skipped, jobs, estimate, note}。
    不在这里等成片 —— 排队后由 HUD / 后台轮询接着盯（跟向导开跑后的行为一致）。
    cancel_check 每个阶段之间查一次：点了取消就不再推进后续阶段、不再花钱。
    """

    if not SCHED:
        return {"ok": False, "error": "队列没启动"}
    script = str(script or "").strip()
    if not script:
        return {"ok": False, "error": "剧本是空的，先写一段或上传一份"}
    if len(script) > 12000:
        script = script[:12000]
    ratio = str(ratio or "16:9").strip() or "16:9"
    emit = progress if callable(progress) else (lambda k, s, d="": None)
    stopped = lambda: bool(cancel_check and cancel_check())
    cancelled_res = lambda: {"ok": False, "cancelled": True,
                             "error": "已取消，不再推进后续阶段"}

    # ① 清点资产（先有图，再拆镜） + 建 genimg 节点（本地规则打底、模型补细节，existing 的跳过）
    emit("assets", "run")
    try:
        rr = asset_roster(bid, script, style, use_model=True)
        plan = asset_plan_nodes(bid, rr.get("roster") or {}, style, only_missing=True)
        asset_added = plan.get("created") or []
    except Exception as e:
        # 资产步失败不该把整条链路废掉：镜头照样能跑（只是没参考图）
        asset_added = []
        rr = {"note": "资产清点失败：%s" % str(e)[:120]}
    emit("assets", "done", "补了 %d 个缺失资产节点" % len(asset_added))
    if stopped():
        return cancelled_res()

    # ② 拆镜（失败就明说，不静默降级成空镜头——用户要的是全自动，不能悄悄少东西）
    emit("split", "run", "剧本 %d 字，交给文本模型拆镜（这步最慢）" % len(script))
    try:
        sp = split_script(script, style, split_model_id,
                          progress=lambda i, n, m: emit("split", "run",
                                                        "拆镜 %d/%d 块：%s" % (i, n, m)),
                          should_stop=stopped, ratio=ratio)
    except InterruptedError:
        return cancelled_res()
    shots = sp.get("shots") or []
    if not shots:
        return {"ok": False, "error": "一步没拆出来，换个剧本或检查文本模型"}
    _mu = sp.get("model_used") or {}
    _fallback = ("（模型失败已退回本地）" if sp.get("fell_back")
                 else ("（%d/%d 块模型失败，已用本地规则补）"
                       % (sp.get("fallback_blocks") or 0, sp.get("total_blocks") or 0)
                       if sp.get("partial_fallback") else ""))
    emit("split", "done",
         ("%s「%s」拆出 %d 镜%s" % (
             "本地规则" if sp.get("engine") == "rule" else "文本模型",
             _mu.get("name") or "默认", len(shots), _fallback)))
    if stopped():
        return cancelled_res()
    for s in shots:
        if isinstance(s, dict):
            s["_script"] = script

    # ② 镜头节点 + link 链；用户选的尺寸/视频线路落到每个镜头上
    emit("nodes", "run")
    laid = shots_to_nodes(bid, shots, ratio=ratio, video_model=video_model,
                          style=style)
    emit("nodes", "done", "建好 %d 个镜头，按连线串成链" % len(laid.get("ids") or []))
    if stopped():
        return cancelled_res()

    # ④ 资产图挂到镜头 refs（排队前做，提交时才能读到期中的 src）
    emit("link", "run")
    linked = auto_link_assets(bid)
    emit("link", "done", "资产挂到镜头参考图 %d 处" % linked)
    if stopped():
        return cancelled_res()

    # 用户选的生图线路落到资产节点：workbuddy 交给派单队列，其余走内置图片接口
    asset_ids = [x.get("id") for x in asset_added if x.get("id")]
    # 排产用的节点快照：本次建出来的镜头 + 补出来的资产，直接内存传下去
    hint_nodes = list(laid.get("nodes") or [])
    if asset_ids:
        d = load_board(bid)
        by_id = {n.get("id"): n for n in (d.get("nodes") or []) if isinstance(n, dict)}
        use_wb = str(asset_engine or "").lower() == "workbuddy"
        for nid in asset_ids:
            n = by_id.get(nid)
            if not n:
                continue
            n["ratio"] = ratio
            if use_wb:
                n["imgModel"] = "workbuddy"
            elif str(image_model or "").strip():
                n["imgModel"] = str(image_model).strip()
        if use_wb:
            # WorkBuddy 派单：只登记不花积分，等执行端取单出图
            try:
                wbres = wb_enqueue(bid, asset_ids)
                if callable(wb_hook):
                    wb_hook([j.get("id") for j in (wbres.get("jobs") or [])
                             if isinstance(j, dict) and j.get("id")])
            except Exception as e:
                rr["note"] = (rr.get("note") or "") + "；WorkBuddy 派单失败：" + str(e)[:80]
        save_board(d, bid)
        hint_nodes += [by_id[i] for i in asset_ids if i in by_id]

    # ⑤ 排产：资产图在前（chain off 也排，参考图是硬依赖），镜头在后接尾
    if stopped():
        return cancelled_res()
    emit("queue", "run")
    res = run_auto_jobs(bid, asset_ids, laid["ids"], force=force, mode=mode,
                        job_hook=job_hook, run_id=run_id, nodes_hint=hint_nodes)
    if res.get("error"):
        return {"ok": False, "error": res["error"]}
    emit("queue", "done",
                  "入队 %d 个任务，跳过 %d 个" % (res.get("queued", 0), res.get("skipped", 0)))
    if stopped():
        return cancelled_res()

    # ⑥ 档案记成「在跑」，HUD 接手盯梢
    emit("start", "run")
    aw_profile_save(bid, {"step": 4, "running": True, "startedAt": int(time.time() * 1000),
                          "script": script, "mode": mode or "night"})
    emit("start", "done", "已切到夜间队列，HUD 接手盯梢")

    return {
        "ok": True, "shots": len(shots), "assets": len(asset_added),
        "linked": linked, "queued": res.get("queued", 0),
        "skipped": res.get("skipped", 0), "jobs": res.get("jobs", []),
        "estimate": res.get("estimate", 0),
        "engine": sp.get("engine") or "rule",
        "note": "拆镜 %d 镜 / 补 %d 张资产 / 挂线 %d 处；%s" % (
            len(shots), len(asset_added), linked, rr.get("note") or "已开跑"),
    }


def run_auto_jobs(bid, asset_ids, shot_ids, force=False, mode="night", job_hook=None,
                  run_id="", nodes_hint=None):
    """一键全自动的排产：资产图 → 镜头，串成一条可依赖的链。

    跟 run_jobs 的区别：资产图也进 SCHED 队列（向导里资产图是走 wb/直接 genimg，
    不进这条队），而且镜头链头挂在最后一张资产图后 —— 保证提交镜头时资产图已出片。
    """
    if not SCHED:
        return {"error": "队列没启动"}
    if mode:
        SCHED.set_mode(mode)
    tiers = tiers_load()
    d = load_board(bid)
    try:
        jobs_apply(d, bid)
    except Exception:
        pass
    # 建节点那一刻的快照优先补进来：浏览器自动存盘若用旧状态整表写回，
    # 刚建的镜头/资产会从磁盘上消失，排产就静默排 0 条 —— 这是「排产永远 0」的死结。
    if nodes_hint:
        have = {n.get("id") for n in (d.get("nodes") or []) if isinstance(n, dict)}
        for n in nodes_hint:
            if isinstance(n, dict) and n.get("id") and n["id"] not in have:
                d.setdefault("nodes", []).append(n)
                have.add(n["id"])
    by_id = {n.get("id"): n for n in (d.get("nodes") or []) if isinstance(n, dict)}
    queued, skipped, made = [], [], []

    # 资产图：按建节点的顺序串起来，最后一张是镜头链的汇合点
    prev_asset = ""
    for nid in (asset_ids or []):
        n = by_id.get(nid)
        if not n:
            continue
        if not force and n.get("src"):
            skipped.append({"id": nid, "why": "已有资产图"})
            prev_asset = nid
            continue
        spec = job_spec_of(d, n, "image")
        if not (spec.get("prompt") or "").strip():
            continue
        j = SCHED.enqueue(bid, nid, "image", spec, name=str(n.get("name") or "资产")[:24],
                          title=str(n.get("assetLabel") or n.get("name") or "资产")[:24],
                          prio=1, after=prev_asset, cand=0, run_id=run_id)
        made.append(j)
        prev_asset = nid

    # 镜头：按 link 链排序；链头挂最后一张资产图，之后逐镜串尾帧
    picked = [by_id[i] for i in (shot_ids or []) if i in by_id]
    picked = _shot_order(d, picked)
    chain = tiers.get("chain") or "scene"
    prev_video, prev_scene = "", ""
    for n in picked:
        if not force and n.get("src"):
            skipped.append({"id": n.get("id"), "why": "已有成片"})
            prev_video = n.get("id") or prev_video
            prev_scene = str((n.get("shot") or {}).get("scene") or "").strip()
            continue
        spec = job_spec_of(d, n, "video")
        if not (spec.get("prompt") or "").strip():
            skipped.append({"id": n.get("id"), "why": "描述是空的"})
            continue
        pr = spec.get("prio") or n.get("prio") or (n.get("shot") or {}).get("prio") or "P1"
        rank = prio_rank(pr)
        cands = prio_candidates(pr, tiers.get("candsP0"))
        scene = str((n.get("shot") or {}).get("scene") or "").strip()
        # 链头：等资产图（参考图硬依赖）；后续：等上一镜（尾帧衔接）
        if not prev_video and prev_asset:
            after = prev_asset
        elif chain != "off" and prev_video:
            same = (not prev_scene) or (not scene) or (prev_scene == scene)
            after = prev_video if (chain == "all" or same) else ""
        else:
            after = ""
        for c in range(cands):
            j = SCHED.enqueue(bid, n.get("id"), "video", spec,
                              name=str(n.get("name") or "镜头")[:24],
                              title=str(n.get("name") or "镜头")[:24],
                              prio=rank, after=after, cand=c, run_id=run_id,
                              max_tries=(int(tiers.get("retryP0") or 4) if pr == "P0" else 0))
            made.append(j)
        prev_video = n.get("id") or prev_video
        prev_scene = scene

    # 台账记住这一 run 建了哪些 job：取消时只撤 PENDING，已提交的远程任务不碰。
    if callable(job_hook):
        try:
            job_hook([{"id": j.get("id")} for j in made if j.get("id")])
        except Exception:
            pass
    est = 0
    for j in made:
        if (j.get("kind") or "") == "image":
            est += 15
        else:
            est += int(((j.get("spec") or {}).get("duration") or 5)) * 12
    return {"queued": len(made), "skipped": len(skipped),
            "jobs": [{"id": j["id"], "node": j["node"], "cand": j.get("cand", 0),
                      "prio": j.get("prio", 1)} for j in made],
            "estimate": est, "concurrency": SCHED.concurrency}


def _first_enabled(kind):
    for it in _PROV["items"]:
        if it.get("kind") == kind and it.get("enabled", True):
            return it["id"]
    return ""


def providers_public():
    items = []
    for it in _PROV["items"]:
        k = it.get("key") or ""
        ad = vendors.get_adapter(it.get("proto", "openai"))
        items.append({
            "id": it["id"], "kind": it.get("kind"), "name": it.get("name", ""),
            "vendor": it.get("vendor", ""), "proto": it.get("proto", "openai"),
            "base": it.get("base", ""), "model": it.get("model", ""),
            "models": it.get("models") or [], "enabled": bool(it.get("enabled", True)),
            "builtin": bool(it.get("builtin")), "note": it.get("note", ""),
            "has_key": bool(k), "key_mask": _pmask(k),
            "needs_key": bool(getattr(ad, "needs_key", False)) if ad else False,
            "wired": (it.get("kind"), it.get("proto", "openai")) in WIRED,
            "cfg": it.get("cfg") or {},
            "lastTest": it.get("lastTest") or {},
            # 单段时长上限：视频模型一次最多能生成几秒，是物理约束，不是创作偏好。
            # 拆镜要拿它当切分上限（H3 是 15 秒），换 30 秒的模型只要改这个字段。
            "maxSec": video_max_sec(it),
        })
    return {
        "items": items,
        "defaults": _PROV.get("defaults") or {},
        "kinds": [{"k": k, "label": KIND_LABEL[k], "hint": KIND_HINT[k]} for k in KINDS],
        "presets": PRESETS,
        "protos": [{"k": k, "label": v, "kinds": PROTO_KINDS.get(k, [])}
                   for k, v in PROTO_LABEL.items()],
        "file": PROVIDERS_FILE,
    }


def _suggest_model(base, key, wanted):
    """模型名写错时，从服务端真实列表里找一个最像的（大小写/分隔符不敏感）。

    踩过的坑：用户在设置里填显示名「Gemini 3.8 flash」，
    真实模型 ID 却是 gem-3.8-flash —— 请求回 404 Model not found。
    这里只做保守匹配：归一化后必须完全相等才自动改，绝不乱猜。
    """
    ALIAS = {"gemini": "gem", "google": "gem", "deepseek": "ds", "openai": "gpt"}

    def parts(s):
        s = str(s or "").lower()
        nums = "".join(re.findall(r"\d+", s))          # 3.8-flash -> "38"
        letters = re.sub(r"[^a-z]", "", s)            # gemini38flash
        for a, b in ALIAS.items():
            letters = letters.replace(a, b)
        return nums, letters

    want = parts(wanted)
    if not want[0] and not want[1]:
        return ""
    try:
        # base 可能已经带 /v1（甚至 /api/v1），先剥掉再统一拼，避免 /v1/v1/models
        root = re.sub(r"/(?:api/)?v\d+$", "", base.rstrip("/"))
        req = urllib.request.Request(
            root + "/v1/models",
            headers={"Authorization": "Bearer " + key, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=12) as r:
            d = json.loads(r.read().decode("utf-8", "ignore"))
        ids = [str(m.get("id")) for m in (d.get("data") or []) if isinstance(m, dict) and m.get("id")]
        # 数字序列必须一致（防止把 3.8 猜成 3.7），字母部分经同义词归一后要完全相等
        for mid in ids:
            got = parts(mid)
            if got == want:
                return mid
    except Exception:
        pass
    return ""


def probe_provider(it):
    """能真测的就真测；测不了的老实说测不了，不假装成功。

    返回 (ok, msg, good_base)。文本模型**真发一条最小 chat 请求**，
    测试通过 = 聊天真能用；不再拿 /models 的 404 冒充「连通」。
    good_base 是探测确认可用的地址，用来把只填了域名的配置自动补全到 /v1。
    """
    base = (it.get("base") or "").strip().rstrip("/")
    if not base.startswith("http"):
        return False, "地址要以 http:// 或 https:// 开头", None
    proto = it.get("proto") or "openai"
    kind = it.get("kind") or "video"
    key = it.get("key") or ""
    ad = vendors.get_adapter(proto)
    if ad is not None and kind in ad.kinds:
        # 接通的协议由适配器自己探：它知道这家要什么头、缺哪个字段
        try:
            ok, msg = ad.probe(vendors.Ctx(base, key, it.get("model") or "",
                                           it.get("cfg") or {}))
        except Exception as e:
            return False, ("探测失败：%s" % str(e)[:100]), None
        # 视频中转线路顺带探一下「吃不吃图」：同模型换个令牌分组，能力可能完全不同。
        # 探测用非法 ratio 卡在 400，不建任务、不扣费；学到就写进 cfg.modes。
        if ok and kind == "video" and proto == "relay":
            got = {}
            try:
                model = (it.get("model") or "").strip() or \
                    ((it.get("models") or [""])[0])
                got = ad.probe_modes(vendors.Ctx(base, key, model,
                                                 it.get("cfg") or {}), model) or {}
            except Exception:
                got = {}
            known = [k for k, v in got.items() if v is not None]
            if known:
                # 只有「明确被判不支持」的才收紧；探不出来的按支持算，别误锁
                modes = ["text"] + [k for k in ("ref", "first") if got.get(k) is not False]
                it.setdefault("cfg", {})["modes"] = modes
                if modes == ["text"]:
                    msg += "；能力：仅文生视频（参考图/首帧会被上游拒）"
                elif len(modes) == 3:
                    msg += "；能力：文生 / 参考图 / 首帧都支持"
                else:
                    msg += "；能力：支持" + ("参考图" if "ref" in modes else "首帧") + \
                           "，不支持" + ("参考图" if "ref" not in modes else "首帧")
        return bool(ok), msg, None
    if proto == "openai":
        if not key:
            return False, "还没填 Key", None
        model = (it.get("model") or "").strip() or "test"
        urls = _chat_urls(it)
        last = ""
        fixed_model = ""
        # 最多两轮：第一轮用填的模型名；404/400 说模型不存在且能找到真实 ID 就自动改，再试一轮
        for _round in (1, 2):
            payload = {"model": model, "messages": [{"role": "user", "content": "hi"}],
                       "max_tokens": 1, "stream": False}
            retry_with_model = ""
            for u in urls:
                req = urllib.request.Request(
                    u, data=json.dumps(payload).encode("utf-8"), method="POST",
                    headers={"Content-Type": "application/json",
                             "Authorization": "Bearer " + key})
                try:
                    with urllib.request.urlopen(req, timeout=15) as r:
                        r.read(1)
                    good = u.rsplit("/chat/completions", 1)[0]
                    msg = "连通：%s" % u
                    if fixed_model:
                        msg += "（已自动把模型名改成「%s」）" % fixed_model
                    return True, msg, ("" if good == base else good)
                except urllib.error.HTTPError as e:
                    detail = _http_err_detail(e)
                    if e.code in (400, 404, 422) and "model" in str(detail).lower():
                        guess = _suggest_model(base, key, model)
                        if guess and guess != model and not fixed_model:
                            it["model"] = guess      # 直接改，test 分支会 save_providers 落盘
                            fixed_model = guess
                            retry_with_model = guess
                            break                    # 换模型名重来一轮
                        return False, "地址通，但模型名不对：%s" % str(detail)[:120], None
                    if e.code in (400, 422):
                        return True, "地址可达（返回 %d，请求已被接受）" % e.code, None
                    if e.code in (401, 403):
                        last = "Key 被拒绝（HTTP %d）" % e.code
                        continue
                    if e.code == 404:
                        last = "接口路径不对（HTTP 404）"
                        continue
                    last = "接口返回 HTTP %d" % e.code
                except Exception as e:
                    last = "连不上：%s" % (str(e)[:80])
            if not retry_with_model:
                break
            model = retry_with_model
        return False, last + "；已试 " + " / ".join(urls), None
    try:
        req = urllib.request.Request(base, method="GET")
        with urllib.request.urlopen(req, timeout=10):
            pass
        return True, "地址可达（该协议没有探测接口，Key 未验证）", None
    except urllib.error.HTTPError as e:
        return True, "地址可达（HTTP %d，Key 未验证）" % e.code, None
    except Exception as e:
        return False, "连不上：%s" % (str(e)[:80]), None


def _drop_default(kind, gone_id):
    if _PROV["defaults"].get(kind) == gone_id:
        nxt = _first_enabled(kind)
        if nxt:
            _PROV["defaults"][kind] = nxt
        else:
            _PROV["defaults"].pop(kind, None)


def providers_action(body):
    d = _PROV
    act = str(body.get("action") or "")
    items = d["items"]
    byid = {it["id"]: it for it in items}

    if act == "save":
        src = body.get("item") or {}
        iid = str(src.get("id") or "").strip()
        cur = byid.get(iid)
        kind = str(src.get("kind") or (cur or {}).get("kind") or "")
        if kind not in KINDS:
            raise ValueError("类型只能是图片 / 视频 / 文本模型")
        base = str(src.get("base") or "").strip().rstrip("/")
        if not base.startswith("http"):
            raise ValueError("接口地址要以 http:// 或 https:// 开头")
        proto = str(src.get("proto") or "openai")
        if proto not in PROTO_LABEL:
            proto = "openai"
        is_new = cur is None
        it = cur or {"id": iid or _pid(kind), "key": "", "builtin": False, "note": ""}
        it["kind"] = kind
        it["name"] = (str(src.get("name") or "").strip() or "未命名")[:40]
        it["vendor"] = str(src.get("vendor") or "").strip()[:24]
        it["proto"] = proto
        it["base"] = base
        it["model"] = str(src.get("model") or "").strip()[:100]
        ml = [m for m in (it.get("models") or []) if isinstance(m, str)]
        if it["model"] and it["model"] not in ml:
            ml.insert(0, it["model"])
        it["models"] = ml[:40]
        key = src.get("key")
        if isinstance(key, str) and "•" not in key:
            it["key"] = key.strip()
        if "cfg" in src:
            cfg = src.get("cfg") or {}
            if not isinstance(cfg, dict):
                raise ValueError("高级配置要是一个 JSON 对象")
            if len(json.dumps(cfg, ensure_ascii=False)) > 8192:
                raise ValueError("高级配置太长了（上限 8KB）")
            it["cfg"] = cfg
        if "enabled" in src:
            it["enabled"] = bool(src.get("enabled"))
        # 单段时长上限：只有视频线路有意义；没写就留空（由 video_max_sec 兜底成 15）
        if "maxSec" in src:
            try:
                ms = int(src.get("maxSec") or 0)
            except (TypeError, ValueError):
                ms = 0
            if kind == "video" and 4 <= ms <= 60:
                it["maxSec"] = ms
            elif kind == "video" and ms == 0:
                it.pop("maxSec", None)
        if is_new:
            items.append(it)
        if not d["defaults"].get(kind):
            d["defaults"][kind] = it["id"]
        save_providers(d)
        return providers_public()

    if act == "delete":
        iid = str(body.get("id") or "")
        it = byid.get(iid)
        if not it:
            raise ValueError("找不到这条配置")
        items.remove(it)
        _drop_default(it.get("kind"), iid)
        save_providers(d)
        return providers_public()

    if act == "toggle":
        it = byid.get(str(body.get("id") or ""))
        if not it:
            raise ValueError("找不到这条配置")
        it["enabled"] = bool(body.get("enabled", not it.get("enabled", True)))
        if not it["enabled"]:
            _drop_default(it.get("kind"), it["id"])
        save_providers(d)
        return providers_public()

    if act == "default":
        it = byid.get(str(body.get("id") or ""))
        if not it:
            raise ValueError("找不到这条配置")
        if not it.get("enabled", True):
            raise ValueError("这条已经停用了，先打开再用作默认")
        d["defaults"][it["kind"]] = it["id"]
        save_providers(d)
        return providers_public()

    if act == "move":
        it = byid.get(str(body.get("id") or ""))
        if not it:
            raise ValueError("找不到这条配置")
        same = [x for x in items if x.get("kind") == it.get("kind")]
        i = same.index(it)
        j = i + (1 if str(body.get("dir")) == "down" else -1)
        if 0 <= j < len(same):
            a, b = items.index(same[i]), items.index(same[j])
            items[a], items[b] = items[b], items[a]
            save_providers(d)
        return providers_public()

    if act == "test":
        it = byid.get(str(body.get("id") or ""))
        if not it:
            raise ValueError("找不到这条配置")
        ok, msg, good = probe_provider(it)
        if good and good != it.get("base"):
            # 用户只填了域名：探测确认 /v1 能用，就自动补上，省得下次再 404
            it["base"] = good
            msg += "（已自动补全接口地址）"
        it["lastTest"] = {"ok": bool(ok), "msg": msg, "at": int(time.time())}
        save_providers(d)
        return {"ok": ok, "msg": msg, "state": providers_public()}

    raise ValueError("不认识的操作：%s" % (act or "(空)"))


apply_providers()


# ---------------------------------------------------------------- 免费版：首次配置状态
# 引导弹窗只弹一次：配置过（或点过「稍后」）就在 data/free_setup.json 记一笔。
# 文件跟着 --data 走，不写死在源码里。
def _free_mark_path():
    return os.path.join(DATA_DIR, "free_setup.json")


def _free_read_mark():
    try:
        with open(_free_mark_path(), "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


FREE_VERSION = "1.1"


def free_state():
    """给首次引导用：现在配了几条能用的线路、弹窗是不是已经弹过。"""
    items = [it for it in (_PROV.get("items") or []) if it.get("enabled", True)]
    def live(kind):
        return [it for it in items if it.get("kind") == kind and (it.get("key") or "").strip()]
    vid, img, txt = live("video"), live("image"), live("agent")
    mark = _free_read_mark()
    return {"edition": EDITION, "version": FREE_VERSION,
            "configured": bool(vid and img),
            "seen": bool(mark.get("seen")),
            "counts": {"video": len(vid), "image": len(img), "text": len(txt)},
            "file": _free_mark_path()}


def free_export():
    """导出配置：换机器、重装、发给同事都靠它。

    带 Key —— 这是备份，不带 Key 的备份等于没有。界面上会明说要自己保管好。
    """
    prov = {}
    try:
        with open(PROVIDERS_FILE, "r", encoding="utf-8") as f:
            prov = json.load(f) or {}
    except Exception:
        prov = {"version": 1, "items": _PROV.get("items") or [],
                "defaults": _PROV.get("defaults") or {}}
    sett = {}
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            sett = json.load(f) or {}
    except Exception:
        sett = {}
    pack = {"app": "kulian-canvas-free", "version": FREE_VERSION,
            "at": int(time.time()), "providers": prov, "settings": sett}
    return pack


def free_import(pack):
    """吃回导出的 JSON。旧文件先备份成 .bak，出问题还能捞回来。"""
    if not isinstance(pack, dict):
        raise ValueError("文件内容不是合法的配置备份")
    prov = pack.get("providers")
    if not isinstance(prov, dict) or not isinstance(prov.get("items"), list):
        raise ValueError("这个文件里没有模型配置（providers.items）")
    bad = [x for x in prov["items"] if not isinstance(x, dict) or not x.get("base")]
    if bad:
        raise ValueError("备份里的线路数据不完整（缺少接口地址）")
    os.makedirs(DATA_DIR, exist_ok=True)
    if os.path.isfile(PROVIDERS_FILE):
        try:
            os.replace(PROVIDERS_FILE, PROVIDERS_FILE + ".bak")
        except Exception:
            pass
    prov.setdefault("version", 1)
    prov.setdefault("defaults", {})
    for it in prov["items"]:
        it.setdefault("enabled", True)
        it.setdefault("proto", "openai")
        it.setdefault("key", "")
        it.setdefault("cfg", {})
        it.setdefault("models", [it.get("model")] if it.get("model") else [])
    tmp = PROVIDERS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(prov, f, ensure_ascii=False, indent=2)
    os.replace(tmp, PROVIDERS_FILE)
    sett = pack.get("settings")
    if isinstance(sett, dict):
        try:
            save_settings({k: sett[k] for k in ("H3_BASE_URL", "H3_API_KEY", "H3_MODEL")
                           if isinstance(sett.get(k), str)})
        except Exception:
            pass
    _PROV.clear()
    _PROV.update(load_providers())
    apply_providers()
    free_mark_seen(True)
    return free_state()


def free_reset():
    """清空配置：只删「接口 / Key / 向导记录」，画板、素材、历史一张不动。"""
    removed = []
    for p in (PROVIDERS_FILE, SETTINGS_FILE, ENV_FILE, _free_mark_path()):
        try:
            if os.path.isfile(p):
                os.remove(p)
                removed.append(os.path.basename(p))
        except Exception:
            pass
    _PROV.clear()
    _PROV.update({"version": 1, "items": [], "defaults": {}})
    try:
        save_providers(_PROV)
    except Exception:
        pass
    try:                       # 内存里那份旧 Key 也要一起清掉，不然界面还显示「已配置」
        CFG.clear()
        CFG.update(load_env())
    except Exception:
        pass
    apply_providers()
    return {"ok": True, "removed": removed, "state": free_state()}


def free_mark_seen(configured=False):
    d = _free_read_mark()
    d.update({"seen": True, "configured": bool(configured), "at": int(time.time())})
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = _free_mark_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        os.replace(tmp, _free_mark_path())
    except Exception:
        pass
    return d


# ---------------------------------------------------------------- 任务归属
# 生成是异步的：提交时用 A 接口，轮询时人可能已经把默认接口切成 B 了。
# 所以每个 task_id 都要记住「它是谁提的」，否则查进度会查到别人家去。
# 落盘存一份，服务重启之后在飞的镜头也还能接上。
TASKS_FILE = os.path.join(DATA_DIR, "tasks.json")
_tasks_lock = threading.Lock()


def _load_tasks():
    try:
        with open(TASKS_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_tasks(d):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = TASKS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, TASKS_FILE)
    except Exception:
        pass


def task_register(tid, prov, mode):
    rec = {"prov": prov.get("id") or "", "base": prov.get("base") or "",
           "model": prov.get("model") or "", "proto": prov.get("proto") or "relay",
           "kind": prov.get("kind") or "video",
           "mode": mode or "text", "soft": 0, "at": int(time.time())}
    with _tasks_lock:
        d = _load_tasks()
        d[str(tid)] = rec
        if len(d) > 600:                 # 只留最近 7 天的，别让文件无限长
            now = time.time()
            d = {k: v for k, v in d.items()
                 if now - float(v.get("at") or 0) < 7 * 86400}
        _save_tasks(d)


def task_lookup(tid):
    return _load_tasks().get(str(tid)) or {}


def task_patch(tid, **kv):
    with _tasks_lock:
        d = _load_tasks()
        rec = d.get(str(tid))
        if not rec:
            return {}
        rec.update(kv)
        d[str(tid)] = rec
        _save_tasks(d)
        return rec


# ---------------------------------------------------------------- 任务队列
# 队列本身在 jobs.py（谁家接口怎么调它一概不管），这里只提供三个回调：
# 怎么提交、怎么查、怎么落盘。这样换协议不用碰调度，测调度也不用联网。
JOBS_FILE = os.path.join(DATA_DIR, "jobs.json")
SCHED = None                       # main() 里创建；测试或 --no-queue 时为 None


def pick_provider_for(kind, pid="", model=""):
    """按「指定接口 > 模型名归属 > 该类默认 > 老 .env」挑一条能用的。"""
    prov = _provider_by_id(pid) if pid else None
    if prov is None and model:
        for it in _PROV["items"]:
            if _usable(it, kind) and model in (it.get("models") or []):
                prov = it
                break
    if prov is None or not _usable(prov, kind):
        prov = _pick_provider(kind) or _legacy_provider(kind)
    return prov


def _kind_cn(kind):
    return "图片" if kind == "image" else "视频"


# ---------------------------------------------------------------- 线路能力
# 中转站同一个模型挂在不同的令牌分组下，能力可以完全不同：有的分组只上架了
# 文生视频，带参考图/首帧过去必被拒。cfg.modes 空 = 没测过（按全支持算）；
# 标成 ["text"] = 只支持文生。前端口据此把参考图/首帧锁掉，不再「每次新接一条
# 视频 API 就先失败一次」。

def prov_modes(prov):
    """返回这条线路被确认支持的模式；None = 还没测过，按全支持处理。"""
    try:
        ms = [str(x) for x in ((prov or {}).get("cfg") or {}).get("modes") or []]
    except Exception:
        ms = []
    return ms or None


def prov_allows(prov, mode):
    ms = prov_modes(prov)
    return True if ms is None else (mode in ms)


def remember_modes(prov_id, modes):
    """把探测/失败学到的能力写进 providers.json，前端下一次拉配置就生效。"""
    modes = [str(x) for x in (modes or [])]
    if not prov_id or not modes or "text" not in modes:
        return False
    try:
        for it in _PROV["items"]:
            if it.get("id") != prov_id:
                continue
            cfg = it.setdefault("cfg", {})
            if list(cfg.get("modes") or []) == modes:
                return False
            cfg["modes"] = modes
            save_providers(_PROV)
            return True
    except Exception:
        pass
    return False


def _only_text(prov):
    ms = prov_modes(prov)
    return bool(ms) and not any(m in ms for m in ("ref", "first"))


def task_submit(kind, spec):
    """把一份生成请求交给适配器。返回 (prov, out)。
    失败抛 jobq.JobError——带上「值不值得重试」，队列据此决定要不要再来一次。"""
    prov = pick_provider_for(kind, (spec.get("provider") or "").strip(),
                             (spec.get("model") or "").strip())
    if prov is None:
        raise jobq.JobError("还没有可用的%s接口：在「设置 → 模型」里添加一条并设为默认"
                            % _kind_cn(kind), retryable=False)
    ad = vendors.get_adapter(prov.get("proto"))
    if ad is None:
        raise jobq.JobError("不认识的%s协议：%s" % (_kind_cn(kind), prov.get("proto")),
                            retryable=False)

    # 已知只会文生的线路：在花钱/上传之前就拦住，说人话，别让上游回一句英文
    if kind == "video" and (spec.get("images") or []) and _only_text(prov):
        raise jobq.JobError(
            "这条线路（%s）只支持文生视频，参考图 / 首帧发不过去。"
            "到节点上换一条支持参考图的线路（MiniMax-H3、Seedance 2.0），"
            "或把令牌换到支持多模态的分组；这条线路只用来做纯文字生成。"
            % (prov.get("name") or prov.get("model") or ""), retryable=False)

    # 本地图 → 公网临时 URL（各家都只吃 URL，没人收本地路径）
    names = [os.path.basename(str(x)) for x in (spec.get("images") or [])]
    urls, errs = [], []
    for nm in names:
        if not nm or not find_media(nm):
            continue
        try:
            urls.append(upload_image(nm))
        except Exception as e:
            errs.append("%s：%s" % (nm, e))
    if urls or not names:
        spec["images"] = urls
    else:
        raise jobq.JobError("参考图全部上传失败：%s" % "; ".join(errs)[:200],
                            retryable=True)

    # 参考视频走另外的上传口：中转的 /uploads/images 只收图片，mp4 会直接 400
    vnames = [os.path.basename(str(x)) for x in (spec.get("videos") or [])]
    if vnames:
        vurls, verrs = [], []
        for nm in vnames:
            if not nm or not find_media(nm):
                continue
            try:
                vurls.append(upload_video(nm))
            except Exception as e:
                verrs.append("%s：%s" % (nm, e))
        if vurls:
            spec["video_urls"] = vurls
        elif verrs:
            raise jobq.JobError("参考视频上传失败：%s" % "; ".join(verrs)[:200],
                                retryable=True)

    if kind == "video":
        _nref = len(urls) if urls else (1 if spec.get("video_urls") else 0)
        spec["prompt"] = (clean_prompt(spec.get("prompt") or "", _nref)
                          or "严格参考所给参考图，保持主体一致，镜头平稳运动，"
                             "不要添加字幕或水印")
    try:
        out = ad.submit(_ctx_of(prov), spec)
    except vendors.AdapterError as e:
        code = e.code or 0
        # 上游明说「这支型号只会文生」：落盘成 cfg.modes=["text"]，
        # 前端下次直接把参考图锁掉，不用再靠失败来学。
        if getattr(e, "caps", None):
            remember_modes(prov.get("id"), list(e.caps))
        # 只有「连不上 / 限流 / 上游抽风」值得重试；参数错、Key 错重试一百次也一样
        raise jobq.JobError((e.msg + (("（提示：%s）" % e.hint) if e.hint else ""))[:300],
                            retryable=(code == 0 or code == 429 or code >= 500),
                            code=code)

    tid = out.get("task_id") or ""
    local = ""
    if not tid and out.get("b64"):
        # 只给 base64 的站：直接落盘，别把几十兆塞回前端
        try:
            data = base64.b64decode(str(out["b64"]).split(",")[-1])
            local = safe_name("图片_" + time.strftime("%Y%m%d_%H%M%S") + ".png")
            with open(os.path.join(MEDIA_DIR, local), "wb") as f:
                f.write(data)
            log_gen(local)
            tid = "img_%d" % int(time.time() * 1000)
        except Exception as e:
            raise jobq.JobError("拿到了图片数据但存不下来：%s" % str(e)[:120],
                                retryable=False)
    if not tid:
        raise jobq.JobError("接口没返回任务 id", retryable=False)
    task_register(tid, prov, out.get("mode") or spec.get("mode") or "text")
    if out.get("url"):
        task_patch(tid, done_url=out["url"])
    return prov, {"task_id": tid, "local": local,
                  "provider": prov.get("name") or prov.get("id") or "",
                  "mode": out.get("mode") or spec.get("mode") or "",
                  "note": out.get("note") or "",
                  "url": out.get("url") or ""}


def poll_task_once(tid, name=""):
    """查一次任务；成功就顺手落盘。返回 dict，带 code 表示这次查询本身出错。"""
    rec = task_lookup(tid)
    kind = rec.get("kind") or "video"
    prov = _provider_by_id(rec.get("prov")) if rec.get("prov") else None
    note = ""
    if prov is None:
        prov = _pick_provider(kind) or _legacy_provider(kind)
        if rec:
            note = "原接口已删除，本次改由当前默认接口查询"
    if prov is None:
        return {"code": 400, "error": "没有可用的%s接口，查不了进度" % _kind_cn(kind)}

    def finish(st, progress, remote, error="", extra=""):
        local, err = "", ""
        # 成功就立刻落到本地，别指望那条 CDN 链接一直活着。
        # 蓝云每次查询都会重新签一次 URL，哈希每次都变；不按任务 id 复用已落的文件，
        # 每轮轮询都会重下一份同一个视频（实测一次生成能落下好几份 5MB）。
        if remote and st == vendors.SUCCESS:
            cached = str(rec.get("local") or "")
            if cached and os.path.isfile(os.path.join(MEDIA_DIR, cached)):
                local = cached
            else:
                base = name or (("图片_" if kind == "image" else "视频_")
                                + time.strftime("%H%M%S"))
                try:
                    local = fetch_remote(remote, base[:24])
                except Exception as e:
                    err = "自动保存失败：%s" % e
                    # 兜底换一条地址再试：中转自家的 /v1/videos/<id>/content
                    # （带 Key 一定能下）。签名直链过期、CDN 抽风时靠这条救回来。
                    try:
                        alt = (str(prov.get("base") or "").rstrip("/")
                               + "/videos/" + quote(str(tid)) + "/content")
                        if alt != remote:
                            local = fetch_remote(alt, base[:24])
                            if local:
                                err = ""
                    except Exception:
                        pass
                if local:
                    if kind == "image":
                        local = _fix_img_ext(local)
                    log_gen(local)
                    task_patch(tid, local=local, done_url=remote)
        # 声音策略是硬的（一律要有声），但上游偶尔还是会给一条没音轨的成片。
        # 这里只做「如实告知」：探一次、记在任务里、顺带写进 note，
        # 让它在节点上就暴露出来，而不是等用户自己发现「怎么没声音」。
        has_a = rec.get("has_audio")
        if has_a is None and local and kind == "video":
            has_a = _has_audio(os.path.join(MEDIA_DIR, local))
            if has_a is not None:
                task_patch(tid, has_audio=bool(has_a))
        body = {"task_id": tid, "status": st, "progress": progress,
                "url": ("/media/" + quote(local)) if local else remote,
                "remote": remote, "local": local,
                "saved_error": err, "error": error}
        if note:
            body["note"] = note
        # 注意：finish() 里不能给 note 赋值（那会让它变成局部变量，
        # 读取外层 note 时直接 UnboundLocalError，轮询整条断掉 → 节点永远卡「生成中」）。
        if has_a is False:
            body["has_audio"] = False
            body["note"] = ((body.get("note", "") + " · 该成片没有音轨")
                            if body.get("note") else "该成片没有音轨")[:200]
        if extra:
            body["note"] = (body.get("note", "") + extra)[:200]
        return body

    # 同步型接口：提交那次就已经把成品地址拿回来了，直接交差
    if rec.get("done_url"):
        return finish(vendors.SUCCESS, "", rec["done_url"])

    ad = vendors.get_adapter(prov.get("proto"))
    if ad is None:
        return {"code": 400, "error": "不认识的协议：%s" % prov.get("proto")}
    try:
        out = ad.poll(_ctx_of(prov), tid, {"mode": rec.get("mode") or ""})
    except vendors.AdapterError as e:
        soft = int(rec.get("soft") or 0)
        # 0 = 连不上，5xx = 上游抽风：这两种多半只是抖一下，留给下一轮；
        # 连抖 5 次才判死，免得一次网络波动就废掉一个镜头
        if (e.code == 0 or (e.code and e.code >= 500)) and soft < 5:
            task_patch(tid, soft=soft + 1)
            return {"task_id": tid, "status": vendors.RUNNING,
                    "progress": "网络抖动，重试中", "error": "",
                    "note": (e.msg + e.hint)[:160], "soft": True}
        return {"code": e.code if e.code and 400 <= e.code < 600 else 502,
                "error": (e.msg + e.hint)[:300]}
    return finish(out.get("status") or vendors.RUNNING,
                  out.get("progress") or "", out.get("url") or "",
                  out.get("error") or "")


# ---- 队列用的三个回调
def job_submit_cb(job):
    prov, out = task_submit(job.get("kind") or "video", dict(job.get("spec") or {}))
    return out


# ------------------------------------------------------------ 尾帧衔接
def _prev_shot_node(d, node, by_id):
    """按 link 连线找「上一镜」：谁连到我，谁就是上一镜。"""
    nid = node.get("id")
    for e in (d.get("edges") or []):
        if (e.get("kind") or "link") == "ref":
            continue
        if e.get("to") == nid:
            src = by_id.get(e.get("from"))
            if src and src.get("type") in ("gen", "genimg"):
                return src
    return None


def _shot_video_file(prev):
    """上一镜的成片文件名。

    画板上的 src 有可能还没回填（上一镜刚落盘，画板文件还没存），
    所以先看画板，没有就去队列里找上一镜已经完成的成片 —— 那个文件
    一定在磁盘上，抽帧才抽得着。
    """
    nm = _node_media(prev)
    if nm and os.path.isfile(os.path.join(MEDIA_DIR, nm)):
        return nm
    if not SCHED:
        return ""
    nid = prev.get("id")
    best = ""
    for j in SCHED.list(limit=300):
        if j.get("node") != nid or j.get("status") != jobq.OK:
            continue
        loc = str(j.get("local") or "")
        if loc and os.path.isfile(os.path.join(MEDIA_DIR, loc)):
            best = loc
    return best


def _prev_tail_frame(d, node, by_id):
    """上一镜的尾帧文件名（用来当这一镜的首帧参考）。

    上一镜还没出片 → 返回空（这一镜照常按自己的参考图跑）。
    抽帧失败也不该让镜头挂掉，所以一切都吞掉返回空串。
    """
    try:
        prev = _prev_shot_node(d, node, by_id)
        if not prev:
            return ""
        nm = _shot_video_file(prev)
        if not nm or not nm.lower().endswith((".mp4", ".mov", ".webm", ".m4v")):
            return ""
        tail = qamod.tail_frame(MEDIA_DIR, nm)
        return tail or ""
    except Exception:
        return ""


def job_prepare_cb(job):
    """提交前重算一次 spec：把上一镜的尾帧接到这一镜的首帧上。

    为什么放在提交前而不是排队时：排队时上一镜可能还没出片，
    尾帧还不存在。提交的那一刻上一镜已经好了（队列按 after 排好了依赖），
    这时才接得上。

    只在这一镜确实排在链上（job 里有 after）时才接 ——
    跨场的镜头本来就不该接上一场的画面。
    """
    if (job.get("kind") or "video") != "video":
        return None
    if not str(job.get("after") or "").strip():
        return None          # 这一镜没排在链上，不接尾帧
    bid = str(job.get("bid") or "").strip()
    nid = str(job.get("node") or "").strip()
    if not bid or not nid:
        return None
    try:
        d = load_board(bid)
    except Exception:
        return None
    try:
        jobs_apply(d, bid)      # 队列里的结果先合上，上一镜的成片才找得到
    except Exception:
        pass
    node = None
    for n in (d.get("nodes") or []):
        if isinstance(n, dict) and n.get("id") == nid:
            node = n
            break
    if not node:
        return None
    try:
        spec = job_spec_of(d, node, "video", chain=True)
    except Exception:
        return None
    if not spec:
        return None
    old = dict(job.get("spec") or {})
    # 只有真的接上了尾帧才换 spec，否则保持原样（别把别的字段弄丢）
    if spec.get("images") and old.get("images") != spec.get("images"):
        return spec
    return None


def job_poll_cb(job):
    tid = job.get("task_id") or ""
    if not tid:
        return {"status": jobq.FAIL, "error": "没有任务号", "soft": False}
    r = poll_task_once(tid, job.get("name") or "")
    if r.get("code"):
        code = r["code"]
        return {"status": jobq.FAIL, "error": r.get("error") or "查询失败",
                "soft": (code == 0 or code == 429 or code >= 500)}
    m = {vendors.SUCCESS: jobq.OK, vendors.FAIL: jobq.FAIL}
    st = m.get(r.get("status"), jobq.RUN)
    return {"status": st, "progress": r.get("progress") or "",
            "url": r.get("url") or "", "error": r.get("error") or "",
            "soft": False}


def job_save_cb(job, url):
    """上游给的地址落到本地，返回文件名。已经是 /media/ 的直接认出文件名。"""
    if not url:
        return ""
    u = unquote(str(url))
    if u.startswith("/media/"):
        return u[7:]
    if "/" not in u:
        return u
    base = (job.get("title") or job.get("name") or "成片")[:24]
    local = fetch_remote(u, base)
    if (job.get("kind") or "video") == "image":
        local = _fix_img_ext(local)
    if local:
        log_gen(local)
    return local


# ---- 从画板节点翻出一份可提交的 spec
def _node_media(n):
    src = unquote(str((n or {}).get("src") or ""))
    if src.startswith("/media/"):
        return src[7:]
    return ""


# WorkBuddy 是画布自己的派单引擎（走专门的通道，不是哪家供应商的模型名）。
# 节点上 imgModel="workbuddy" 只表示「这张卡交给 WorkBuddy」，
# 一旦当成供应商模型名发出去，对方会回一句「模型名拼错了」，白白记一次失败。
WB_MODEL = "workbuddy"


def real_img_model(mid):
    """交给 API 的模型名：WorkBuddy 这类画布内部引擎一律折算成「用默认线路」。"""
    mid = str(mid or "").strip()
    return "" if mid.lower() == WB_MODEL else mid


def job_spec_of(d, node, kind, chain=False):
    """把节点翻成一份能直接提交的 spec。

    chain=True 时才会去抽上一镜的尾帧接上（那一步要跑 ffmpeg，
    算账和排队的时候没必要做，只在真正提交前做一次）。
    """
    by_id = {n.get("id"): n for n in (d.get("nodes") or []) if isinstance(n, dict)}
    prov_id = (node.get("prov") or "").strip()   # 节点上选的那条视频线路

    refs = []
    # 有槽位表就按槽位顺序出图：<Picture N> 的 N 就是这里的第 N 张，顺序错不得。
    # 只要有一张还没 verified（资产没出图），就整体回退旧路径，避免序号错位。
    _slots = [sl for sl in (node.get("slots") or []) if isinstance(sl, dict)]
    # 槽位里存了资产节点 ID：提交时按 ID 取「现在」的图，换过资产图也立刻生效
    _resolved = []
    for sl in _slots:
        nid = str(sl.get("node") or "").strip()
        nm = _node_media(by_id.get(nid)) if nid else ""
        if not nm:
            nm = str(sl.get("file") or "").strip()
        ok_file = bool(nm and os.path.isfile(os.path.join(MEDIA_DIR, nm)))
        _resolved.append((nm, ok_file))
    _all_ok = bool(_resolved) and all(x[1] for x in _resolved)
    if _all_ok:
        for nm, _ok in _resolved:
            if nm and nm not in refs:
                refs.append(nm)
    if not refs:
        for r in (node.get("refs") or []):
            s = by_id.get((r or {}).get("id"))
            # 素材卡（genimg）出完图也是一张图，同样可以喂给视频模型当参考图
            if s and s.get("type") in ("image", "genimg"):
                nm = _node_media(s)
                if nm and nm not in refs:
                    refs.append(nm)

    mode = node.get("genMode") or ""
    if mode not in ("ref", "first", "text"):
        mode = "ref" if refs else "text"
    if mode == "first":
        fid = node.get("frameRef")
        nm = _node_media(by_id.get(fid)) if fid and fid != "none" else ""
        imgs = [nm] if nm else refs[:1]
    elif mode == "ref":
        imgs = refs[:ref_img_limit(node.get("model"))]
    else:
        imgs = []

    # 尾帧衔接：上一镜的最后一帧当这一镜的首帧参考。
    # 只有「首帧模式」才吃得住（多参考的线路里塞不进去，位置也不对），
    # 所以没有参考图的镜头自动转首帧模式；有参考图的保持参考模式，
    # 但把上一镜尾帧插到最前面当第一张（模型的注意力在前几张最重）。
    prev_tail = _prev_tail_frame(d, node, by_id) if chain else ""
    if prev_tail and prev_tail not in imgs:
        if mode != "ref":
            mode = "first"
        imgs = [prev_tail] + imgs

    # 参考视频：Seedance 2.0 / H3-30s 官方上限 3 段（总时长 ≤15 秒），首帧模式下互斥不发。
    # 以前这里只收图，节点上挂的视频被静默丢掉——用户以为「上传过就生效了」。
    vids = []
    if mode == "ref":
        for r in (node.get("refs") or []):
            s = by_id.get((r or {}).get("id"))
            if s and s.get("type") == "video":
                nm = _node_media(s)
                if nm and nm not in vids:
                    vids.append(nm)
    vids = vids[:ref_vid_limit(node.get("model"))]

    if kind == "image":
        return {"prompt": (node.get("prompt") or "").strip(),
                "ratio": node.get("ratio") or "1:1",
                "quality": node.get("quality") or "1K",
                "model": real_img_model(node.get("imgModel")),
                "images": imgs[:4]}

    dur = int(node.get("duration") or 5)
    # 分级调度：关键镜走高配线路（P0），过场镜走省成本线路（P2）。
    # 节点上没指定线路时才用分级线路，别覆盖用户自己的选择。
    # 分级线路存的是「线路id|模型名」，跟节点上的模型下拉一个格式。
    tier = tiers_load()
    want_prov = prov_id
    want_model = (node.get("model") or "").strip()
    if not want_prov:
        pr = node.get("prio") or (node.get("shot") or {}).get("prio") or "P1"
        pick = tier.get("p0") if pr == "P0" else (tier.get("p2") if pr == "P2" else "")
        if pick:
            if "|" in pick:
                want_prov, want_model = pick.split("|", 1)
                want_prov = want_prov.strip()
                want_model = want_model.strip()
            else:
                want_prov = pick
    return {"prompt": (node.get("prompt") or "").strip(),
            # 提交前最后一次按「实际要走的线路」钳时长：7 秒镜头走 5 秒线路
            # 不再按 7 秒计费却只出 5 秒。want_prov 为空则用默认视频线路。
            "duration": clamp_dur(dur, prov=want_prov),
            "resolution": str(node.get("resolution") or "768p").lower(),
            "ratio": node.get("ratio") or "16:9",
            "mode": mode,
            "model": want_model,
            "provider": want_prov,
            "images": imgs,
            "videos": vids,
            "prio": node.get("prio") or (node.get("shot") or {}).get("prio") or "P1"}


def _shot_order(d, picked):
    """按 link 连线排出拍摄顺序；没有连线的按「从上到下、从左到右」。"""
    ids = {n.get("id") for n in picked}
    nxt, indeg = {}, {i: 0 for i in ids}
    for e in (d.get("edges") or []):
        if (e.get("kind") or "link") == "ref":
            continue
        a, b = e.get("from"), e.get("to")
        if a in ids and b in ids:
            nxt[a] = b
            indeg[b] = indeg.get(b, 0) + 1
    order, seen = [], set()
    for n in picked:                       # 链头先走
        if n.get("id") in indeg and indeg[n["id"]] == 0 and n["id"] not in seen:
            cur = n["id"]
            while cur and cur not in seen:
                seen.add(cur)
                order.append(cur)
                cur = nxt.get(cur)
    for n in sorted([x for x in picked if x.get("id") not in seen],
                    key=lambda x: (x.get("y") or 0, x.get("x") or 0)):
        order.append(n.get("id"))
    by_id = {n.get("id"): n for n in picked}
    return [by_id[i] for i in order if i in by_id]


def _job_time(j):
    """任务的完成时刻。真实队列里是 ended/started/at，
    不是 created —— 用真实时间戳比大小才靠得住。
    created 留着当兜底（WorkBuddy 队列和旧数据用的是这个字段）。"""
    for k in ("ended", "started", "at", "created", "seq"):
        try:
            v = int(j.get(k) or 0)
        except Exception:
            continue
        if v:
            return v
    return 0


def purge_orphan_jobs(bid, nodes=None):
    """把指向「画板上已经不存在的节点」的任务作废。

    删掉旧镜头重新拆镜时，旧任务还排在队里，节点 id 已经没了：
    队列会一直显示「待跑」，镜头卡却找不到主人——看上去就是「后台还在跑，
    但画布上什么都没发生」。留着它们还会继续派发、继续花钱。
    """
    if not SCHED:
        return 0
    try:
        board = {"nodes": nodes} if nodes is not None else load_board(bid)
    except Exception:
        return 0
    live = {n.get("id") for n in (board.get("nodes") or []) if isinstance(n, dict)}
    killed = 0
    for j in (SCHED.list(bid, limit=500) or []):
        if j.get("status") not in (jobq.PENDING, jobq.RUN):
            continue
        if (j.get("node") or "") in live:
            continue
        try:
            SCHED.cancel(j.get("id"))
            killed += 1
        except Exception:
            pass
    if killed:
        _qlog("队列：作废 %d 条指向已删节点的任务" % killed)
    return killed


def jobs_apply(d, bid):
    """队列里已经出结果的，合回节点上。画板文件不归队列写，
    避免和浏览器的自动存盘互相覆盖——以 jobs.json 为准，读的时候合。

    一条铁律：画板上那张图是最终结果（用户审图换过、或 WorkBuddy 交过片）。
    旧任务的结果不许再把它盖掉 —— 之前每次读画板都会用最早那条任务重写 src，
    表现就是「图明明出来了，刷新又变回旧的」。

    分级调度：关键镜（P0）会排出好几版候选。全都记到节点的 cands 里，
    src 指向用户选中的那版（没选过就第一版）。
    """
    if not SCHED:
        return d
    # 先作废指向已删节点的任务，否则它们会一直占着队列位置装成「还在跑」
    try:
        purge_orphan_jobs(bid, d.get("nodes") or [])
    except Exception:
        pass
    by_id = {n.get("id"): n for n in (d.get("nodes") or []) if isinstance(n, dict)}
    oks = {}          # 每个节点所有出了图的任务
    for j in SCHED.list(bid, limit=300):
        nid = j.get("node")
        if not nid or nid not in by_id:
            continue
        if j.get("status") == jobq.OK and j.get("local"):
            oks.setdefault(nid, []).append(j)
            continue
        n = by_id[nid]
        st = j.get("status")
        if st in (jobq.RUN, jobq.PENDING):
            if n.get("status") != "ok":
                if n.get("error") and st == jobq.RUN:
                    n.pop("error", None)
                # 排队中和真在跑必须分开：以前两种都写 "run"，卡片就显示「已用 0s」
                # ——队列里还没有 start 时间，算出来自然是 0。
                n["status"] = "run" if st == jobq.RUN else "wait"
                n["progress"] = j.get("progress") or ""
                if st == jobq.RUN and not n.get("startedAt") and j.get("started"):
                    n["startedAt"] = int(j.get("started") or 0) * 1000
        elif st == jobq.FAIL:
            if n.get("status") != "ok":
                n["status"] = "err"
                n["error"] = j.get("err") or "生成失败"

    for nid, js in oks.items():
        n = by_id.get(nid)
        if not n:
            continue
        js = sorted(js, key=lambda x: (int(x.get("cand") or 0), _job_time(x)))
        # 候选清单：所有版本都给前端，让用户挑
        cands = [{"src": "/media/" + quote(x["local"]),
                  "cand": int(x.get("cand") or 0),
                  "job": x.get("id"),
                  "prio": jobq.prio_of(x),
                  "at": _job_time(x)} for x in js]
        if len(cands) > 1:
            n["cands"] = cands
            n["candCount"] = len(cands)
        # 用户挑过哪一版就用哪一版，没挑就用第一版
        pick = n.get("candPick")
        target = None
        if pick is not None:
            for c in cands:
                if int(c["cand"]) == int(pick):
                    target = c
                    break
        if target is None:
            target = cands[0]
        cur = str(n.get("src") or "")
        if cur and any(c["src"] == cur for c in cands):
            # 画布上这张就是候选之一（用户挑过或本来就对）→ 保持不变
            n["status"] = "ok"
            n.pop("error", None)
            n.pop("warn", None)
            continue
        created = int(target.get("at") or 0)
        at = int(n.get("srcAt") or 0)
        if cur and (not at or at >= created):
            # 画布上的图不比这条任务旧 → 以画布为准
            n["status"] = "ok"
            n.pop("error", None)
            n.pop("warn", None)
            continue
        n["src"] = target["src"]
        n["status"] = "ok"
        n["name"] = n.get("name") or os.path.basename(unquote(target["src"]))
        n["taskId"] = next((x.get("task_id") for x in js
                             if "/media/" + quote(x["local"]) == target["src"]), "") \
            or n.get("taskId")
        n["srcAt"] = created or int(time.time())
        n["srcJob"] = target.get("job")
        n.pop("error", None)
        n.pop("warn", None)
    return d


def wb_apply(d, bid):
    """WorkBuddy 派单队列的状态，回写到画板的节点上。

    队列和画板是两套存储：队列里那张早就失败了，画板上这张卡还写着「生成中」。
    前端看 status='run' 就会把生成按钮一直禁用 —— 用户点它毫无反应，
    以为「怎么生成不了」，其实只是状态卡在那儿没人收尾。
    """
    try:
        q = _wb_load()
    except Exception:
        return d
    latest = {}
    for j in (q.get("items") or []):
        if not isinstance(j, dict) or j.get("b") != bid or not j.get("node"):
            continue
        k = j["node"]
        if k not in latest or int(j.get("created") or 0) >= int(latest[k].get("created") or 0):
            latest[k] = j
    if not latest:
        return d
    for n in (d.get("nodes") or []):
        if not isinstance(n, dict):
            continue
        if n.get("src"):
            # 图已经有了：红字必须擦掉，不然卡片上「有图 + 报错」同时挂着，像没成
            n.pop("error", None)
            n.pop("warn", None)
            if n.get("status") != "ok":
                n["status"] = "ok"
            continue
        j = latest.get(n.get("id"))
        if not j:
            continue
        st = j.get("status")
        if st == "pending":
            n["status"] = "waiting"
            n.pop("error", None)
        elif st == "running":
            n["status"] = "running"
            n.pop("error", None)
        elif st == "failed":
            # 只有确实没图才判失败；图已经贴上了就当它成了
            n["status"] = "err"
            n["error"] = str(j.get("error") or "").strip() or "没出成"
    return d



# ---------------------------------------------------------------- 镜头质检（QA）
# 判据写死在代码里，不让模型自由裁量：模型只负责「看」，判「过不过」是代码的事。
# 这样换模型、换提示词，历史数据还能横向比；也不会因为模型心情好就把废片判过。
QA_DIMS = [
    ("character", "人物一致性：主角的长相、发型、服装、配色是否与描述/参考图一致"),
    ("action", "动作完成度：要求里的动作，在截图看得见的部分有没有到位"),
    ("camera", "运镜与构图：景别、机位是否符合；三张图的构图变化有没有体现推/拉/移/环绕"),
    ("artifact", "穿帮：手指、文字、水印、多余肢体、明显扭曲、黑帧或糊成一团"),
    ("lighting", "光线氛围：光向、色温、明暗关系是否符合要求"),
    # 2026-11-19：补上原来完全没查的两类硬约束
    ("lip", "台词与口型：有 <d> 台词的镜，画面人物是否有对应口型；无台词/旁白镜是否闭嘴"),
    ("style", "风格一致性：古装/玄幻/年代设定是否被拍成现代写实；色调与全片是否统一"),
]
QA_DIM_CN = {"character": "人物", "action": "动作", "camera": "运镜",
             "artifact": "穿帮", "lighting": "光线", "lip": "口型", "style": "风格"}

QA_SYS = """你是影视短片的镜头质检员。用户会给你一段镜头的拍摄要求，以及从成片里按时间抽的三张截图（建立 / 推进 / 收束）。

你只做一件事：按五个维度打分，指出哪里不对。不评价创意好坏，不写鼓励话。

评分 1–5，只打你从截图里**真的看得见**的东西：
5 完全符合；4 基本符合、细节略偏；3 明显不对；2 严重不对；1 完全没做到。
**如果某一维从这张图根本判断不了（例如动作发生在两帧之间），该维给 null，绝对不要猜。**
拿不准就给 null，宁可留空也不要编。

只输出一个 JSON，不要任何解释文字：
{"seen":"三张图分别看到什么，各一句话",
 "scores":{"character":4,"action":null,"camera":3,"artifact":5,"lighting":4,"lip":null,"style":4},
 "problems":["具体问题，最多 3 条，要能指到画面上的东西"],
 "single_change":"如果要重拍且只改一个变量，写字段名和改法，例如 camera.speed: slow -> medium",
 "reason":"一句话说清判定依据"}"""


def _qa_requirement(node, d):
    """把「这一镜本来该是什么样」整理成文本：没有这段，模型只会说「挺好看」"""
    d = d or {}
    lines = []
    prompt = str(node.get("prompt") or node.get("text") or "").strip()
    lines.append("拍摄要求（提示词原文）：\n" + (prompt if prompt else "（作者没写提示词，只能按画面本身判断）"))
    meta = []
    if node.get("duration"):
        meta.append("时长 %s 秒" % node.get("duration"))
    if node.get("resolution"):
        meta.append("画质 %s" % node.get("resolution"))
    if node.get("ratio"):
        meta.append("比例 %s" % node.get("ratio"))
    if node.get("model"):
        meta.append("模型 %s" % node.get("model"))
    if meta:
        lines.append("参数：" + "，".join(meta))
    if node.get("mustKeep"):
        mk = node.get("mustKeep")
        if isinstance(mk, list) and mk:
            lines.append("必须保留：" + "、".join(str(x) for x in mk[:6]))
    return "\n\n".join(lines)


def _qa_refs(node, d):
    """引用的素材里能当参考图的，取前两张 —— 有参考图才能判断人物一致性"""
    by_id = {n.get("id"): n for n in (d.get("nodes") or []) if isinstance(n, dict)}
    out = []
    for r in (node.get("refs") or [])[:6]:
        src = by_id.get((r or {}).get("id")) or {}
        name = str(src.get("src") or "")
        if not name.lower().split("?")[0].endswith((".png", ".jpg", ".jpeg", ".webp")):
            continue
        part = _img_part(os.path.basename(name))
        if part:
            out.append(part)
        if len(out) >= 2:
            break
    return out


def _qa_chat(prov, messages, timeout=180, budget=12000):
    """质检专用的一次调用：强制 JSON + 给足输出预算。

    踩过的坑：GLM-5.3-Flash 这类思考模型，reasoning_tokens 也计入 max_tokens。
    4096 的预算里思考能吃掉 3800，正文只剩两百来字就被截断，
    表现成「模型没按 JSON 回话」—— 其实是话没说完。
    所以这里给 12000，并把 finish_reason=length 明确报出来，不再伪装成格式错误。
    """
    base = (prov.get("base") or "").rstrip("/")
    key = (prov.get("key") or "").strip()
    model = (prov.get("model") or "").strip()
    if not base or not key:
        raise ValueError("文本模型接口没配全（地址或 Key 为空）")
    if not model:
        raise ValueError("这条文本模型还没填模型名")

    def once(url, strict):
        payload = {"model": model, "messages": messages,
                   "temperature": 0, "max_tokens": budget, "stream": False}
        if strict:
            payload["response_format"] = {"type": "json_object"}
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + key})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8"))
        ch = (d.get("choices") or [{}])[0]
        msg = ch.get("message") or {}
        usage = d.get("usage") or {}
        think = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0
        return (msg.get("content") or "", ch.get("finish_reason") or "", int(think))

    urls = _chat_urls(prov)
    for url in urls:
        try:
            text, fin, think = once(url, True)
        except urllib.error.HTTPError as e:
            if e.code == 404 and url != urls[-1]:
                continue                  # 地址少了 /v1，换候选端点重发
            if e.code not in (400, 422):
                detail = _http_err_detail(e)
                raise ValueError("接口返回 %s%s" % (e.code, ("：" + str(detail)[:160]) if detail else ""))
            text, fin, think = once(url, False)   # 不认 response_format 就退回普通模式
        except ValueError:
            raise
        except Exception as e:
            text, fin, think = once(url, False)
            if not text:
                raise ValueError("请求失败：%s" % str(e)[:120])
        break
    else:
        raise ValueError(_path_hint(urls))

    if fin == "length":
        raise ValueError("质检回话被截断（思考用掉了 %d 个输出 token）。"
                         "换一条不思考的模型，或把镜头要求写短些" % think)
    return text


def _qa_verdict(scores):
    """代码判闸：任一维 ≤3 返工；穿帮 ≤2 直接重拍；看得出的维度不足 3 个判不了"""
    known = {k: v for k, v in (scores or {}).items() if isinstance(v, int)}
    if len(known) < 3:
        return "unknown", "看得出的维度不足 3 个，这一镜判不了（别当成通过）"
    if isinstance(scores.get("artifact"), int) and scores["artifact"] <= 2:
        return "reject", "有硬伤（文字 / 水印 / 手指 / 畸形），改动作或裁掉，别整段重写"
    bad = [k for k, v in known.items() if v <= 3]
    if bad:
        return "retry", "不达标：" + "、".join(QA_DIM_CN.get(k, k) for k in bad)
    return "pass", "%d 维都在 4 分以上" % len(known)


def _node_tries(bid, nid):
    """这个镜头一共提交过几次（成功 + 失败都算）：一次过闸率的分母基础"""
    if not SCHED or not nid:
        return 0
    try:
        return sum(1 for j in SCHED.list(bid, limit=400)
                   if j.get("node") == nid
                   and j.get("status") in (jobq.OK, jobq.FAIL))
    except Exception:
        return 0


def qa_shot(bid, node, d=None, use_model=""):
    """给一个镜头打分。返回 {ok, qa} 或 {ok: False, error}"""
    name = _node_media(node)
    if not name:
        return {"ok": False, "error": "这个节点还没有视频，没法质检"}
    try:
        got = qamod.frames_for(MEDIA_DIR, name)
    except qamod.QaError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": "抽帧出错：%s" % e}

    prov = _agent_provider(str(use_model or "").strip())
    if not prov:
        return {"ok": False, "error": "还没配能看图的文本模型。去「设置 → 模型」加一条并填 Key"}

    parts = [p for p in (_img_part_abs(f) for f in got["frames"]) if p]
    if not parts:
        return {"ok": False, "error": "抽出来的帧读不了（文件坏了或被清掉了）"}
    refs = _qa_refs(node, d or {})

    ask = _qa_requirement(node, d) + "\n\n下面是成片的 %d 张截图（按时间顺序）：" % len(parts)
    ask += "\n维度说明：\n" + "\n".join("- %s：%s" % (k, v) for k, v in QA_DIMS)
    if refs:
        ask += "\n\n后面还有 %d 张参考图（拍摄时用来锁人物/场景的），判断人物一致性时对照它们。" % len(refs)

    msgs = [{"role": "system", "content": QA_SYS},
            {"role": "user", "content": [{"type": "text", "text": ask}] + parts + refs}]

    t0 = time.time()
    try:
        text = _qa_chat(prov, msgs)
    except ValueError as e:
        return {"ok": False, "error": "质检模型报错：%s" % e}
    except Exception as e:
        return {"ok": False, "error": "质检请求失败：%s" % e}

    j = _pick_json(text)
    if not isinstance(j, dict):
        return {"ok": False, "error": "模型没按 JSON 回话（换条更听指令的模型试试）",
                "raw": str(text)[:300]}

    raw_scores = j.get("scores") if isinstance(j.get("scores"), dict) else {}
    scores = {}
    for k, _desc in QA_DIMS:
        v = raw_scores.get(k)
        scores[k] = v if isinstance(v, int) and 1 <= v <= 5 else None

    verdict, why = _qa_verdict(scores)
    probs = j.get("problems")
    if not isinstance(probs, list):
        probs = []
    qa = {
        "scores": scores,
        "verdict": verdict,
        "why": why,
        "problems": [str(x)[:80] for x in probs[:3]],
        "single_change": str(j.get("single_change") or "")[:120],
        "reason": str(j.get("reason") or "")[:200],
        "seen": str(j.get("seen") or "")[:200],
        "model": str(node.get("model") or ""),
        "res": str(node.get("resolution") or ""),
        "dur": int(node.get("duration") or 0),
        "tries": _node_tries(bid, node.get("id")) or 1,
        "duration": round(got["duration"], 2),
        # 帧存成「指纹目录/文件名」：前端要能按这个直接取图，光有 basename 定位不到
        "frames": [os.path.relpath(f, MEDIA_DIR).replace("\\", "/")
                   for f in got["frames"]],
        "frameFracs": [0.10, 0.45, 0.85],
        "qa_model": prov.get("model") or "",
        "at": int(time.time()),
        "ms": int((time.time() - t0) * 1000),
    }
    return {"ok": True, "qa": qa}


def qa_report(bid):
    """生成报告：把出片结果和质检结论汇总成一张可核对的表。

    bad 的口径：verdict 为 retry / reject / unknown，或还没质检；
    已经 pass 的不进报告，避免「一键补拍」把合格镜头又花钱重拍一遍。
    """
    d = load_board(bid)
    try:
        jobs_apply(d, bid)
    except Exception:
        pass
    nodes = [n for n in (d.get("nodes") or []) if isinstance(n, dict)]

    def _is_video(n):
        src = str(n.get("src") or "").lower().split("?")[0]
        return src.endswith((".mp4", ".webm", ".mov", ".m4v"))

    rows, counts = [], {"total": 0, "pass": 0, "retry": 0, "reject": 0,
                        "unknown": 0, "unchecked": 0}
    for n in nodes:
        if n.get("type") != "gen":
            continue
        q = n.get("qa") if isinstance(n.get("qa"), dict) else None
        shot = n.get("shot") or {}
        has_video = _is_video(n)
        if not has_video:
            continue
        counts["total"] += 1
        verdict = str((q or {}).get("verdict") or "unchecked")
        if verdict not in counts:
            verdict = "unchecked"
        counts[verdict] += 1
        if verdict == "pass":
            continue
        sc = (q or {}).get("scores") or {}
        avg = None
        vals = [v for v in sc.values() if isinstance(v, int)]
        if vals:
            avg = round(sum(vals) / float(len(vals)), 2)
        rows.append({
            "id": n.get("id"), "no": shot.get("no") or 0,
            "title": (n.get("name") or "")[:32],
            "verdict": verdict, "avg": avg, "scores": sc,
            "why": str((q or {}).get("why") or ("还没自检" if not q else ""))[:80],
            "problems": (q or {}).get("problems") or [],
            "src": n.get("src") or "",
            "dur": n.get("duration") or 0,
            "at": (q or {}).get("at") or 0,
            # 质检给的单点改法：补拍时接回 prompt，别让「一键补拍」原样重跑
            "single_change": str((q or {}).get("single_change") or "")[:120],
            "reason": str((q or {}).get("reason") or "")[:200],
            # 质检抽的三帧：报告里要能看见抽的是哪几张
            "frames": (q or {}).get("frames") or [],
            "frameFracs": (q or {}).get("frameFracs") or [0.10, 0.45, 0.85],
        })
    rows.sort(key=lambda r: (r["no"] or 0))
    return {"bid": bid, "counts": counts, "bad": rows,
            "generatedAt": int(time.time())}


def qa_retake(bid, ids=None):
    """一键补拍：只把不合格/没自检的镜头重新排产，合格的绝不重复扣费。

    2026-11-19：补拍前先把质检给的 single_change 接回这一镜的提示词。
    以前结论写进 node['qa'] 就再没人读，补拍是拿同一个 prompt 原样重跑，
    等于花钱买同一张废片。现在每个坏镜按「只改一个变量」重建六段再排产。
    """
    rep = qa_report(bid)
    bad_rows = [r for r in (rep.get("bad") or []) if r.get("id")]
    if ids:
        want = {str(x) for x in ids}
        bad_rows = [r for r in bad_rows if str(r["id"]) in want]
    if not bad_rows:
        return {"ok": True, "queued": 0, "note": "没有需要补拍的镜头（全部合格）"}
    bad_ids = [r["id"] for r in bad_rows]

    # 把「只改一个变量」写进正文并重建六段；重复补拍时覆盖上一轮的修正句，不叠加
    fixes = {}
    for r in bad_rows:
        sc = str(r.get("single_change") or "").strip()
        if sc:
            fixes[str(r["id"])] = sc
    applied = 0
    if fixes:
        d = load_board(bid)
        for n in (d.get("nodes") or []):
            if not isinstance(n, dict) or str(n.get("id")) not in fixes:
                continue
            sc = fixes[str(n.get("id"))]
            shot = n.get("shot") or {}
            core = str(n.get("core") or shot.get("core") or "").strip()
            if not core:
                core = core_from_segments(n.get("segments") or {})
            if not core:
                continue
            core = re.sub(r"[；;]\s*补拍修正（只改这一项）[^；;]*", "", core).strip("，；,; ")
            core = core + "；补拍修正（只改这一项）：" + sc[:120]
            n["core"] = core
            shot["core"] = core
            n["qa_fix"] = sc[:120]
            try:
                rebuild_node_prompt(n)
                applied += 1
            except Exception as e:
                n["rebuild_err"] = "%s: %s" % (type(e).__name__, str(e)[:160])
        try:
            save_board(d, bid)
        except Exception:
            pass

    res = run_jobs(bid, bad_ids, force=True, only=("gen",))
    if res.get("error"):
        return {"ok": False, "error": res["error"]}
    return {"ok": True, "queued": res.get("queued", 0),
            "skipped": res.get("skipped", 0), "jobs": res.get("jobs") or [],
            "estimate": res.get("estimate"),
            "qa_fixes_applied": applied,
            "note": ("已按质检单点改法重写 %d 镜提示词后再补拍" % applied) if applied else ""}


def qa_apply(bid, nid, use_model=""):
    """跑一次质检并把结果写回画板节点（只动 qa 这一个字段，别覆盖别人的改动）"""
    d = load_board(bid)
    if not isinstance(d, dict):
        return {"ok": False, "error": "画板读不出来"}
    try:
        jobs_apply(d, bid)
    except Exception:
        pass
    node = None
    for n in (d.get("nodes") or []):
        if isinstance(n, dict) and n.get("id") == nid:
            node = n
            break
    if not node:
        return {"ok": False, "error": "画板上没有这个节点"}

    r = qa_shot(bid, node, d=d, use_model=use_model)
    if not r.get("ok"):
        return r
    node["qa"] = r["qa"]
    try:
        save_board(d, bid, allow_empty=True)
    except Exception as e:
        return {"ok": False, "error": "质检完了但存不进画板：%s" % e}
    return {"ok": True, "qa": r["qa"], "node": nid}


def qa_summary(bid):
    """把画板上所有质检结果汇总成「一次过闸率」——这是选模型唯一能比的硬指标。

    三条规矩，缺一条数据就不可比：
      · 分母是镜头数，不是生成次数；
      · 一次过闸 = 判定 pass 且只提交过 1 次；
      · 按 模型 + 画质 + 时长 分组，不然 5 秒试拍和 12 秒成片会被混在一起比。
    """
    d = load_board(bid)
    try:
        jobs_apply(d, bid)
    except Exception:
        pass
    nodes = [n for n in (d.get("nodes") or []) if isinstance(n, dict)]
    # 分母只算「有视频的镜头」——质检抽的是视频帧，图片节点不该混进过闸率
    def _is_video(n):
        src = str(n.get("src") or "").lower().split("?")[0]
        return src.endswith((".mp4", ".webm", ".mov", ".m4v"))

    vid = [n for n in nodes if _is_video(n)]
    # 只统计视频节点的质检：图片节点没有"动作/运镜"这些维度，
    # 混进过闸率会把分母撑大、把达标率压低，比出来的数就不可信了。
    done = [n for n in nodes
            if _is_video(n) and isinstance(n.get("qa"), dict) and n["qa"].get("verdict")]

    def bucket():
        return {"shots": 0, "pass": 0, "retry": 0, "reject": 0,
                "first_try": 0, "tries": 0}

    total = bucket()
    by_model, by_group, by_dim, dim_n = {}, {}, {}, {}
    unknown = 0

    for n in done:
        q = n["qa"]
        v = q.get("verdict")
        if v == "unknown":
            unknown += 1
            continue
        tries = int(q.get("tries") or 1)
        key = q.get("model") or "（未记模型）"
        grp = "%s · %s · %ss" % (key, q.get("res") or "?", int(q.get("dur") or 0))
        for box in (total, by_model.setdefault(key, bucket()), by_group.setdefault(grp, bucket())):
            box["shots"] += 1
            box["tries"] += tries
            if v in box:
                box[v] += 1
            if v == "pass" and tries <= 1:
                box["first_try"] += 1
        for k, val in (q.get("scores") or {}).items():
            if isinstance(val, int):
                by_dim[k] = by_dim.get(k, 0) + val
                dim_n[k] = dim_n.get(k, 0) + 1

    def finish(box):
        out = dict(box)
        out["rate"] = round(box["first_try"] / box["shots"], 3) if box["shots"] else None
        out["pass_rate"] = round(box["pass"] / box["shots"], 3) if box["shots"] else None
        out["avg_tries"] = round(box["tries"] / box["shots"], 2) if box["shots"] else None
        return out

    return {
        "board": bid,
        "shots_with_video": len(vid),
        "checked": len(done) - unknown,
        "unknown": unknown,
        "coverage": round((len(done) - unknown) / len(vid), 3) if vid else None,
        "total": finish(total),
        "by_model": {k: finish(v) for k, v in by_model.items()},
        "by_group": {k: finish(v) for k, v in by_group.items()},
        "by_dim": {k: round(by_dim[k] / dim_n[k], 2) for k in by_dim if dim_n.get(k)},
    }


# 视频单价（元/秒）：照抄豆比特（token01.net）页面上各分组的实际报价。
# api/pricing 里给的是「倍率前」的底价，乘完分组倍率才是用户看到的钱，别再自己换算：
#   MiniMax-H3       分组 tk01-qy    倍率 ×0.18 → 768p ¥0.09 ｜ 2k 该分组不支持
#   MiniMax-H3-Fast  分组 default_we 倍率 ×0.1  → 768p ¥0.04 ｜ 1080p ¥0.06 ｜ 480p/1440p 不支持
# 以前这里是 {"768P": 0.04, "1080P": 0.06}，两个模型同价。
VID_RATE = {
    "MiniMax-H3":      {"768P": 0.09},
    "MiniMax-H3-Fast": {"768P": 0.04, "1080P": 0.06},
    # MiniMax-H3-30s：豆比特 token01 分组 tk01-ax（倍率 ×1，页面「按分组定价」）。
    # 页面给出的就是实付每秒价，别再乘倍率：480p ¥0.0597、768p ¥0.0887、
    # 1080p ¥0.222、4k ¥0.297。图生同价；输入视频与成片同价。
    "MiniMax-H3-30s": {"480P": 0.0597, "768P": 0.0887,
                       "1080P": 0.222, "4K": 0.297},
    # 豆包 Seedance 2.0 fast：用户换到 token01 分组 tk01-ax（倍率 ×0.22）。
    # 该分组「仅支持 720p」，480p 显示不支持；文生/图生/视频生同价 ¥8.14/百万 token。
    # 页面换算：720p≈0.176 元/秒（480p 的 0.088 只是官方参考换算，这条线路选不到）。
    "Doubao-Seedance-2.0-fast": {"480P": 0.088, "720P": 0.176},
    # 豆包 Seedance 2.0 完整版：token01 分组 tk01-ax（倍率 ×0.36）。
    # 文生 ¥16.56/百万 token（480p、720p）、1080p ¥18.36、4K ¥9.36；
    # 页面换算元/秒：480p≈0.18、720p≈0.36、1080p≈0.90、4K≈1.80。
    # 图生同价；带参考视频另算（见 VID_RATE_V2V），别混用这两套。
    "Doubao-Seedance-2.0": {"480P": 0.18, "720P": 0.36, "1080P": 0.90, "4K": 1.80},
    # HappyWan（阿里万相）：token01 分组 tk01-ax（倍率 ×0.33），页面「每秒」实付价：
    # 480p ¥0.099、720p ¥0.198、1080p ¥0.396（比官方省 67%，别再乘倍率）。
    # 文生 / 图生 / 参考同价；2–45 秒，24fps。
    "HappyWan": {"480P": 0.099, "720P": 0.198, "1080P": 0.396},
}
# 视频生视频（带视频参考）更贵，tk01-ax 页面换算：
# 480p≈0.2016、720p≈0.4356、1080p≈1.0836、4K≈2.2392 元/秒。
# 画布素材卡目前只喂图片，agent 派单可能带视频；有视频素材时按这套算。
VID_RATE_V2V = {
    "Doubao-Seedance-2.0": {"480P": 0.2016, "720P": 0.4356,
                            "1080P": 1.0836, "4K": 2.2392},
    # fast 的 tk01-ax 分组：视频生视频 720p≈0.209 元/秒（480p 该分组不支持）
    "Doubao-Seedance-2.0-fast": {"480P": 0.0968, "720P": 0.209},
}
VID_RATE_FALLBACK = {"768P": 0.04, "1080P": 0.06}

# Seedance 2.0 fast / mini 只出 480p / 720p；完整版 480p/720p/1080p/4k 全支持（4–15 秒）。
# 画布节点默认画质是 768P，所以「算钱」和「提交」两处都要按模型归一，
# 否则要么上游报 resolution not supported，要么把完整版误压成两档。
SEEDANCE_FAST = "Doubao-Seedance-2.0-fast"
SEEDANCE_FULL = "Doubao-Seedance-2.0"
SEEDANCE_FAST_RES = ("480P", "720P")
SEEDANCE_FULL_RES = ("480P", "720P", "1080P", "4K")


def _is_seedance_lite(model):
    """fast / mini 变体只有两档；完整版 Doubao-Seedance-2.0 走四档。"""
    m = str(model or "").lower()
    return "seedance" in m and ("fast" in m or "mini" in m)


def _is_happywan(model):
    """HappyWan（阿里万相）：2–45 秒、480P/720P/1080P、最多 50 图 / 10 视频 / 10 音频。"""
    m = str(model or "").lower().replace("_", "-").replace(" ", "")
    return "happywan" in m or "happy-wan" in m


HAPPYWAN_MAX_SEC = 45
HAPPYWAN_MIN_SEC = 2
HAPPYWAN_REF_IMAGES = 50          # 官方：最多 50 张参考图
HAPPYWAN_REF_VIDEOS = 10          # 参考视频 / 音频各 10 条


def ref_img_limit(model):
    """参考图上限：HappyWan 50 张，其余线路仍按官方常见的 9 张。"""
    return HAPPYWAN_REF_IMAGES if _is_happywan(model) else 9


def ref_vid_limit(model):
    """参考视频上限：HappyWan 的全模态参考支持 10 段，其余（Seedance 2.0 / H3-30s）3 段。"""
    return 10 if _is_happywan(model) else 3


def vid_res_norm(model, res):
    """把画布内部画质名映射成该模型真正支持的档位。

    fast/mini：非 480P 一律 720P；完整版：480P/720P/1080P/4K 原样保留，
    768P 这种画布内部档就近落到 720P。不支持的档位宁可降一档，
    也不要原样发出去被拒。
    """
    r = str(res or "768P").upper()
    m = str(model or "").strip().lower().replace("_", "-")
    if "seedance" in m:
        allowed = SEEDANCE_FAST_RES if _is_seedance_lite(model) else SEEDANCE_FULL_RES
        if r not in allowed:
            return "720P"
    if "minimax-h3-30s" in m:
        # 30s 四档是 480P/768P/1080P/4K，没有 720P；老节点残留的 720P 就近落 768P
        if r == "720P" or r not in ("480P", "768P", "1080P", "4K"):
            return "768P"
    if _is_happywan(m):
        # HappyWan 只有 480P/720P/1080P 三档：768P 落 720P，4K 落 1080P
        if r in ("480P", "720P", "1080P"):
            return r
        return "1080P" if r in ("4K", "2K") else "720P"
    return r


def vid_rate(model, res, default_model=""):
    """这个模型在这个画质下多少钱一秒。认不出来就按 Fast 的两档兜底。"""
    m = str(model or "").strip() or str(default_model or "").strip()
    res = vid_res_norm(m, res)
    tbl = None
    if m:
        if m in VID_RATE:
            tbl = VID_RATE[m]
        else:
            lm = m.lower()
            for k, v in VID_RATE.items():
                if k.lower() == lm:
                    tbl = v
                    break
            if tbl is None:
                if "h3-fast" in lm or "h3fast" in lm:
                    tbl = VID_RATE["MiniMax-H3-Fast"]
                elif _is_happywan(lm):
                    tbl = VID_RATE["HappyWan"]
                elif "seedance" in lm:
                    tbl = (VID_RATE[SEEDANCE_FAST] if _is_seedance_lite(m)
                           else VID_RATE[SEEDANCE_FULL])
                elif "h3" in lm:
                    tbl = VID_RATE["MiniMax-H3"]
    if tbl:
        return tbl.get(res, tbl.get("768P", 0.04))
    return VID_RATE_FALLBACK.get(res, 0.04)


def _is_video_src(src):
    """src 是否指向视频文件。镜头只有真的出了 mp4 才算完成，jpg/png 不算。"""
    s = str(src or "").lower().split("?")[0]
    return s.endswith((".mp4", ".webm", ".mov", ".m4v"))


def plan_board(bid, ids=None, force=False):
    """提交前先把账算清楚：几镜、多长、多少钱、差什么。

    这个函数只读不写，前端可以每改一次参数就调一次。
    """
    d = load_board(bid)
    try:
        jobs_apply(d, bid)
    except Exception:
        pass
    nodes = [n for n in (d.get("nodes") or []) if isinstance(n, dict)]
    by_id = {n.get("id"): n for n in nodes}
    if ids:
        picked = [by_id[i] for i in ids if i in by_id]
    else:
        picked = [n for n in nodes if n.get("type") in ("gen", "genimg")]
    picked = _shot_order(d, picked)

    # 图片单价：按模型标识查，查不到就记「未知单价」，UI 不要把它当 0 元
    IMG_COST = {"tt-image-2.6": 0.0218, "cogview-4": 0.06,
                "cogview-3-flash": 0.0, "qwen/qwen-image-2.1": 0.0}

    shots, issues = [], []
    seconds = cost = 0.0          # 本次待跑
    seconds_all = cost_all = 0.0  # 整片（含已完成）
    todo = done = 0
    unknown_price = set()
    token_billed = False   # 有 Seedance 镜头时，按秒价格只是参考估价（实际按 token 结算）
    empty, missing_cover = [], []
    _vid_def = (_pick_provider("video") or {}).get("model") or ""

    for i, n in enumerate(picked, 1):
        kind = "image" if n.get("type") == "genimg" else "video"
        spec = job_spec_of(d, n, kind)
        prompt = (spec.get("prompt") or "").strip()
        # 算账用 job_spec_of 已经按线路钳过的 duration；这里再钳一次只是防御，
        # 保证「费用/时长」与「真正提交」看到的是同一个数字。
        dur = 0 if kind == "image" else clamp_dur(spec.get("duration") or 5,
                                                   prov=spec.get("provider"))
        c = 0.0
        if kind == "image":
            mid = (spec.get("model") or "").strip().lower()
            if mid in IMG_COST:
                c = IMG_COST[mid]
            else:
                unknown_price.add(mid or "默认图片模型")
        else:
            # 线路强制档位（如 fast 只支持 720p）优先，否则估价会按 480P 低报
            cres = spec.get("resolution")
            _pf = _provider_by_id(spec.get("provider")) if spec.get("provider") else None
            _rf = ((_pf or {}).get("cfg") or {}).get("res_force")
            if _rf:
                cres = _rf
            c = dur * vid_rate(spec.get("model"), cres, _vid_def)
            if "seedance" in str(spec.get("model") or "").lower():
                token_billed = True
        # has = 节点本身有没有产出（供清单显示"已有"）；video_done = 只有视频镜头出了 mp4
        # 才算"这一镜跑完"。绝不能把资产图出图算成镜头完成，否则补完图就被判"可以直接去合成"。
        src = str(n.get("src") or "")
        has = bool(src)
        video_done = (kind == "video" and _is_video_src(src))
        seconds_all += dur
        cost_all += c
        # 成片完成只认「视频镜头真有 mp4」；资产图出图不算镜头完成，
        # 但资产图本身仍算待跑的活（它要占一次生图任务）
        if video_done:
            done += 1
        else:
            todo += 1
            seconds += dur
            cost += c
            if not prompt:
                empty.append(i)
        if kind == "video" and not n.get("frameRef") and not (n.get("refs") or []):
            missing_cover.append(i)
        pr = (n.get("prio") or (n.get("shot") or {}).get("prio") or "P1")
        shots.append({
            "i": i, "id": n.get("id"), "kind": kind,
            "no": ((n.get("shot") or {}).get("no") or i),
            "title": (n.get("name") or prompt or ("镜头 " + str(i)))[:40],
            "prompt": prompt[:90],
            "dur": dur, "cost": round(c, 3), "has": has, "video_done": video_done,
            "prio": pr,
        })

    # 勾了「连已有结果一起重跑」就全部重排：待跑=全部，费用/时长按整片算
    if force:
        todo = len(picked)
        done = 0
        seconds = seconds_all
        cost = cost_all

    vid = _pick_provider("video")
    img = _pick_provider("image")
    need_img = any(s["kind"] == "image" and (force or not s["has"]) for s in shots)
    # 只有"没有出 mp4 的视频镜头"才需要视频通道；资产图出完图不算视频完成。
    need_vid = any(s["kind"] == "video" and (force or not s.get("video_done")) for s in shots)
    n_video = sum(1 for s in shots if s["kind"] == "video")

    def prov_issue(p, kind, need):
        label = "视频" if kind == "video" else "图片"
        if not need:
            return None
        if p is None:
            return {"level": "bad", "text": "还没有可用的%s接口 —— 在「设置 → 模型」里加一条并填 Key" % label}
        if vendors.get_adapter(p.get("proto")) and \
                vendors.get_adapter(p.get("proto")).needs_key and not (p.get("key") or "").strip():
            return {"level": "bad", "text": "「%s」没填 API Key" % (p.get("name") or label)}
        return {"level": "ok", "text": "%s通道：%s · %s" % (label, p.get("name") or "-",
                                                         p.get("model") or "-")}

    for it in (prov_issue(vid, "video", need_vid), prov_issue(img, "image", need_img)):
        if it:
            issues.append(it)
    if not picked:
        issues.append({"level": "bad", "text": "这块画板上还没有视频 / 图片节点，先在画布上拆镜头"})
    # 只有资产图、没有任何视频镜头节点 —— 这是"图片跑完就说完成"的根因，必须明确挡住。
    if picked and n_video == 0:
        issues.append({"level": "bad",
                       "text": "画板上只有资产图，还没有视频镜头节点。回第一步先「拆成镜头」，确认文本模型能出镜头表"})
    if empty:
        issues.append({"level": "bad",
                       "text": "第 %s 镜没写描述，跑了也是白跑" % "、".join(map(str, empty[:8]))})
    if done:
        issues.append({"level": "ok", "text": "有 %d 镜已经出了视频，默认跳过（想重跑就勾「连已有结果重跑」）" % done})
    if missing_cover and not empty:
        issues.append({"level": "warn",
                       "text": "%d 个镜头没挂参考图，人物一致性会差一些" % len(missing_cover)})
    if todo == 0 and n_video > 0:
        issues.append({"level": "ok", "text": "所有镜头都有结果了，可以直接去合成"})

    secs = int(seconds)
    per = 12 if need_vid else 6          # 一镜大约多少秒：视频按 12s/s，图片按 6s/张
    # 整片估算：按每镜重跑算（视频 12s、图片 6s），镜数多时乘并行折减
    est_all = 0
    for s in shots:
        est_all += 12 if s["kind"] == "video" else 6
    est_all = int(est_all * (0.62 if len(shots) > 2 else 1.0))
    # 分级统计：调度面板上要让人一眼看见「几个关键镜、几个过场镜」
    tiers = tiers_load()
    by_prio = {"P0": 0, "P1": 0, "P2": 0}
    for s in shots:
        if s["kind"] == "video" and not s.get("video_done"):
            by_prio[s["prio"]] = by_prio.get(s["prio"], 0) + 1
    cands_p0 = prio_candidates("P0", tiers.get("candsP0"))
    # 关键镜要多出几版，费用和时间都要往上算
    extra_cands = max(0, by_prio.get("P0", 0)) * max(0, cands_p0 - 1)
    if extra_cands:
        cost = round(cost * (1 + 0.0) + extra_cands * (cost / max(1, todo) if todo else 0), 2)
        cost_all = round(cost_all + extra_cands * (cost_all / max(1, len(shots))), 2)
    return {
        "board": bid,
        "name": board_name(bid),
        "shots": shots,
        "count": {"total": len(picked), "todo": todo, "done": done,
                  "video": sum(1 for s in shots if s["kind"] == "video"),
                  "image": sum(1 for s in shots if s["kind"] == "image")},
        "seconds": round(seconds, 1),          # 本次待跑时长（视频秒数）
        "seconds_all": round(seconds_all, 1),  # 整片时长（含已完成）
        "cost": round(cost, 2),                # 本次待付
        "cost_all": round(cost_all, 2),        # 整片费用（图片+视频）
        "estimate_all": est_all,               # 整片估算耗时
        "unknown_price": sorted(unknown_price), # 没配单价的图片模型
        "token_billed": token_billed,          # Seedance 按 token 计费，前端要把估价标成约数
        "force": bool(force),
        "estimate": int(todo * per * (1.0 if todo <= 2 else 0.62)),
        "video_provider": ({"id": vid.get("id"), "name": vid.get("name"),
                            "model": vid.get("model")} if vid else None),
        "image_provider": ({"id": img.get("id"), "name": img.get("name"),
                            "model": img.get("model")} if img else None),
        "issues": issues,
        "ready": not any(x["level"] == "bad" for x in issues),
        "mode": (SCHED.mode if SCHED else "night"),
        "concurrency": (SCHED.concurrency if SCHED else 2),
        "queue": ({"hold": SCHED.hold, "reason": SCHED.hold_reason} if SCHED else None),
        "tiers": {"byPrio": by_prio, "candsP0": cands_p0,
                  "chain": tiers.get("chain"),
                  "p0Name": tiers.get("p0Name") or "",
                  "p2Name": tiers.get("p2Name") or "",
                  "extraJobs": extra_cands},
    }


def run_jobs(bid, ids=None, force=False, only=("gen", "genimg"), mode=None,
             chain=None):
    """把一块画板上的镜头排进队列。返回排了几个、跳了几个。

    分级调度在这里落地：
      · 每镜按 P0/P1/P2 决定排几条（候选数）、派发时谁先跑；
      · 镜头之间串成链：下一镜等上一镜出片，才能接上一镜的尾帧。
    """
    if not SCHED:
        return {"error": "队列没启动"}
    if mode:
        SCHED.set_mode(mode)
    tiers = tiers_load()
    if chain is None:
        chain = tiers.get("chain") or "scene"
    d = load_board(bid)
    try:
        jobs_apply(d, bid)      # 先合上次的结果，否则「已有成片」判不出来
    except Exception:
        pass
    nodes = [n for n in (d.get("nodes") or []) if isinstance(n, dict)]
    by_id = {n.get("id"): n for n in nodes}
    if ids:
        picked = [by_id[i] for i in ids if i in by_id]
    else:
        picked = [n for n in nodes if n.get("type") in only]
    picked = _shot_order(d, picked)

    queued, skipped = [], []
    prev_id = ""          # 上一镜的节点 id，用来串链
    prev_scene = ""       # 上一镜的场次
    for n in picked:
        kind = "image" if n.get("type") == "genimg" else "video"
        if not force and n.get("src"):
            skipped.append({"id": n.get("id"), "why": "已经有结果"})
            # 这一镜已经有成片了，但它照样是「上一镜」——
            # 下一镜照样该接它的尾帧。不推进的话，
            # 「先跑第一镜、再补跑第二镜」这种最常见的补镜头流程就断了链。
            if kind == "video":
                prev_id = n.get("id") or prev_id
                prev_scene = str((n.get("shot") or {}).get("scene") or "").strip()
            continue
        spec = job_spec_of(d, n, kind)
        if not (spec.get("prompt") or "").strip():
            skipped.append({"id": n.get("id"), "why": "描述是空的"})
            continue
        pr = spec.get("prio") or n.get("prio") or (n.get("shot") or {}).get("prio") or "P1"
        rank = prio_rank(pr)
        title = (n.get("name") or spec["prompt"])[:24]
        # 候选：关键镜多出几版，好挑最顺滑的；过场镜一版就够
        cands = prio_candidates(pr, tiers.get("candsP0")) if kind == "video" else 1
        scene = str((n.get("shot") or {}).get("scene") or "").strip()
        # 依赖：视频镜头串成链，下一镜等上一镜出片（尾帧衔接的前提）。
        # 默认只串「同一场次内」——跨场的镜头本来就不该接尾帧，
        # 硬接反而会让下一场出现上一场的画面。全片串行是另一种可选模式。
        after = ""
        if chain != "off" and kind == "video" and prev_id:
            same_scene = (not prev_scene) or (not scene) or (prev_scene == scene)
            if chain == "all" or same_scene:
                after = prev_id
        for c in range(cands):
            j = SCHED.enqueue(bid, n.get("id"), kind, spec, name=title,
                              title=title, prio=rank, after=after, cand=c,
                              max_tries=(int(tiers.get("retryP0") or 4)
                                         if pr == "P0" else 0))
            queued.append({"id": j["id"], "node": n.get("id"), "title": title,
                           "cand": c, "prio": pr})
        if kind == "video":
            prev_id = n.get("id") or prev_id
            prev_scene = scene

    est = 0
    for q in queued:
        j = SCHED.get(q["id"])
        if (j or {}).get("kind") == "image":
            est += 15
        else:
            est += int(((j or {}).get("spec") or {}).get("duration") or 5) * 12
    return {"queued": len(queued), "skipped": len(skipped), "jobs": queued,
            "skipped_detail": skipped[:20], "estimate": est,
            "concurrency": SCHED.concurrency}


def _usable(it, kind=None):
    if not it.get("enabled", True):
        return False
    if kind and it.get("kind") != kind:
        return False
    ad = vendors.get_adapter(it.get("proto"))
    if ad is None:
        return False
    if ad.needs_key and not (it.get("key") or "").strip():
        return False
    return True


def _provider_by_id(pid):
    for it in _PROV["items"]:
        if it.get("id") == pid:
            return it
    return None


def _pick_provider(kind="video"):
    """默认项优先，其次第一条能用的。"""
    items = [it for it in _PROV["items"] if _usable(it, kind)]
    if not items:
        return None
    want = (_PROV.get("defaults") or {}).get(kind) or ""
    for it in items:
        if it.get("id") == want:
            return it
    return items[0]


VIDEO_MAX_SEC_DEFAULT = 15        # 线路没写上限时按 15 秒算（当前主力 H3 的单段上限）


def video_max_sec(prov=None):
    """这条视频线路一次最多能生成几秒。

    单段时长上限是模型的物理约束，不是创作偏好：H3 是 15 秒，将来接 30 秒的
    模型只要在 providers.json 里给它写 maxSec 就行，拆镜会自动跟着放宽切分上限。
    非视频线路不参与，返回 0 让调用方忽略。
    """
    if isinstance(prov, str):
        prov = _provider_by_id(prov.strip()) or None
    if prov is None:
        prov = _pick_provider("video")
    if not prov:
        return VIDEO_MAX_SEC_DEFAULT
    if str(prov.get("kind") or "video") != "video":
        return 0
    # MiniMax-H3-30s 按模型名自动放宽到 30 秒：客户自建线路只填 key、不写 maxSec
    # 也能用满 30 秒，不用先去改高级配置。
    models = []
    for key in ("model", "models"):
        val = prov.get(key)
        if isinstance(val, list):
            models.extend(str(x) for x in val if x)
        elif val:
            models.append(str(val))
    if any("minimax-h3-30s" in x.lower().replace("_", "-") for x in models):
        v = 30
    elif any(_is_happywan(x) for x in models):
        v = HAPPYWAN_MAX_SEC
    else:
        try:
            v = int(prov.get("maxSec") or 0)
        except (TypeError, ValueError):
            v = 0
    if v <= 0:
        v = VIDEO_MAX_SEC_DEFAULT
    return max(4, min(60, v))


def _legacy_provider(kind="video"):
    """老版本只在 .env 里填过一套配置：当成一条中转站线路，别让人重填。"""
    if (kind == "video" and (CFG.get("H3_API_KEY") or "").strip()
            and (CFG.get("H3_BASE_URL") or "").strip()):
        return {"id": "", "kind": "video", "proto": "relay",
                "base": CFG.get("H3_BASE_URL"), "key": CFG.get("H3_API_KEY"),
                "model": CFG.get("H3_MODEL") or "", "cfg": {}}
    return None


def _ctx_of(prov):
    return vendors.Ctx(prov.get("base") or "", prov.get("key") or "",
                       prov.get("model") or "", prov.get("cfg") or {})


def api(method, path, payload=None, timeout=90):
    url = CFG["H3_BASE_URL"] + path
    headers = {"Authorization": "Bearer " + CFG["H3_API_KEY"], "Accept": "application/json"}
    body = None
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8", "replace"))
        except Exception:
            return e.code, {"error": "http_%s" % e.code}
    except Exception as e:
        return 0, {"error": "network", "detail": str(e)}


# ---------------------------------------------------------------- 存储
def norm_base(name):
    """名字归一化：去非法字符、中文标点当分隔符，返回 (base, ext)。"""
    name = os.path.basename(unquote(name) or "file")
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name)
    # 中文标点当分隔符，别把「图一参考：图片」这种原样当文件名
    name = re.sub(r'[，。、：；！？,;!?·…—]+', " ", name)
    name = re.sub(r'\s+', " ", name).strip(". ")
    name = name or "file"
    base, ext = os.path.splitext(name)
    ext = ext.lower()[:12]
    if len(base) > 40:
        base = base[:40].strip()
    return (base or "file"), ext


MEDIA_EXT_RE = re.compile(r"\.(png|jpe?g|webp|gif|bmp|mp4|mov|webm|mp3|wav|m4a)$", re.I)


def _media_stem(name):
    """把「道具_咖啡杯.png」这种带后缀的名字退成「道具_咖啡杯」，
    免得落盘时再拼一次扩展名，成了 xxx.png_20261116_xxx.jpg。"""
    return MEDIA_EXT_RE.sub("", str(name or "").strip()).strip()


def safe_name(name, label=""):
    base, ext = norm_base(name)
    if label:
        base = (base + " " + label)[:52].strip()
    stamp = time.strftime("%Y%m%d_%H%M%S")
    h = hashlib.md5((name + str(time.time())).encode("utf-8")).hexdigest()[:5]
    return "%s_%s_%s%s" % (base, stamp, h, ext)


def next_label(stem):
    """同名素材重复上传时给个 (2)(3) 的区分后缀，方便在素材库里认出是第几份。"""
    stem = (stem or "file").strip()[:40]
    n = 2
    try:
        names = os.listdir(MEDIA_DIR)
    except OSError:
        names = []
    pat = re.compile("^" + re.escape(stem) + r" \((\d+)\)_")
    for nm in names:
        m = pat.match(nm)
        if m:
            try:
                n = max(n, int(m.group(1)) + 1)
            except ValueError:
                pass
    return "(%d)" % n


# ---------------------------------------------------------------- 多画板
# 一块画板一个文件：data/boards/<id>.json；清单在 data/boards.json。
# 素材（media/）是所有画板共用的，删画板不会删素材。
BID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


def bid_ok(bid):
    return bool(bid) and bool(BID_RE.match(bid))


def new_bid():
    bid = "b" + time.strftime("%Y%m%d%H%M%S")
    n = 1
    while os.path.isfile(board_path(bid)):
        n += 1
        bid = "b" + time.strftime("%Y%m%d%H%M%S") + "_%d" % n
    return bid


def board_path(bid):
    bid = bid if bid_ok(bid) else "b_default"
    return os.path.join(BOARDS_DIR, bid + ".json")


def _read_index():
    d = None
    try:
        with open(BOARDS_INDEX, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        d = None
    if not isinstance(d, dict) or not isinstance(d.get("boards"), list):
        d = {"boards": [], "active": ""}
    return d


def _write_index(d):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = BOARDS_INDEX + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, BOARDS_INDEX)


_index_lock = threading.Lock()


def _update_index(mut):
    """改清单必须走这里：读 → 改 → 写 全程持锁，避免多线程互相覆盖。"""
    with _index_lock:
        d = _read_index()
        r = mut(d)
        _write_index(d)
        return r


def board_exists(bid):
    return any(b.get("id") == bid for b in _read_index()["boards"])


# ---------------------------------------------------------------- 自动成片档案
# 向导做到哪一步、剧本是什么、参数选了什么 —— 一块画板存一份。
# 不存的话用户每次打开自动成片都要从第一步重来，长剧本尤其折磨。
_AW_FIELDS = ("step", "script", "scriptFrom", "mode", "force", "ratio", "model",
              "assetKind", "assetEngine", "pickKinds", "running", "startedAt")


def _aw_path(bid):
    return os.path.join(AW_DIR, (bid if bid_ok(bid) else "b_default") + ".json")


def aw_profile_load(bid):
    try:
        with open(_aw_path(bid), "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def aw_profile_save(bid, patch):
    """合并式保存：只收白名单字段，坏数据进不来。"""
    if not isinstance(patch, dict):
        patch = {}
    if patch.get("reset"):
        try:
            os.remove(_aw_path(bid))
        except Exception:
            pass
        return None
    os.makedirs(AW_DIR, exist_ok=True)
    cur = aw_profile_load(bid) or {}
    for k in _AW_FIELDS:
        if k in patch:
            cur[k] = patch[k]
    cur["board"] = bid
    cur["saved_at"] = int(time.time())
    tmp = _aw_path(bid) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False, indent=1)
    os.replace(tmp, _aw_path(bid))
    return cur


def ensure_boards():
    """首次启动：把老的单文件 board.json 迁移成一块名叫「我的画板」的画板。"""
    os.makedirs(BOARDS_DIR, exist_ok=True)
    d = _read_index()
    if not d["boards"]:
        has_old = os.path.isfile(BOARD_FILE)
        bid = "b_default"
        now = int(time.time())
        if has_old:
            try:
                shutil.copyfile(BOARD_FILE, board_path(bid))
            except Exception:
                pass
        if not os.path.isfile(board_path(bid)):
            save_board({"nodes": [], "edges": [],
                        "view": {"x": 80, "y": 90, "k": 1}, "name": "我的画板"},
                       bid, register=True)
        d = {"boards": [{"id": bid, "name": "我的画板",
                         "created": int(os.path.getmtime(BOARD_FILE)) if has_old else now,
                         "updated": now}], "active": bid}
        _write_index(d)
    ids = [b.get("id") for b in d["boards"]]
    if d.get("active") not in ids:
        d["active"] = ids[0] if ids else ""
        _write_index(d)
    return d


def board_name(bid):
    for b in _read_index()["boards"]:
        if b.get("id") == bid:
            return b.get("name") or "未命名"
    return "未命名"


def board_name_exists(name):
    return any((b.get("name") or "") == name for b in _read_index()["boards"])


def load_board(bid=""):
    bid = bid if bid_ok(bid) else (_read_index().get("active") or "b_default")
    path = board_path(bid)
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                return repair_bad_titles(d)
        except Exception:
            pass
    return {"nodes": [], "edges": [], "view": {"x": 80, "y": 90, "k": 1}, "saved_at": 0}


def _hist_dump(bid, data, tag=""):
    """把一份画板内容存进历史目录。
    和上一份一模一样就不重复存；只留最近 BOARD_HIST_KEEP 份。
    返回落盘路径（没存就返回空串）。"""
    try:
        if not data or not isinstance(data, dict):
            return ""
        os.makedirs(BOARD_HIST_DIR, exist_ok=True)
        raw = json.dumps(data, ensure_ascii=False, sort_keys=True)
        h = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]
        files = sorted(glob.glob(os.path.join(BOARD_HIST_DIR, bid + "-*.json")))
        if files:
            try:
                with open(files[-1], "r", encoding="utf-8") as f:
                    if json.dumps(json.load(f), ensure_ascii=False, sort_keys=True) == raw:
                        return files[-1]
            except Exception:
                pass
        name = "%s-%d-%s%s.json" % (bid, int(time.time()), h, ("-" + tag) if tag else "")
        path = os.path.join(BOARD_HIST_DIR, name)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        for old in files[:max(0, len(files) - BOARD_HIST_KEEP + 1)]:
            try:
                os.remove(old)
            except OSError:
                pass
        return path
    except Exception:
        return ""


def board_history(bid):
    """列出一块画板的历史版本（新的在前）。"""
    out = []
    try:
        files = sorted(glob.glob(os.path.join(BOARD_HIST_DIR, bid + "-*.json")), reverse=True)
    except Exception:
        files = []
    for p in files:
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            out.append({"name": os.path.basename(p),
                        "ts": int(d.get("saved_at") or 0),
                        "nodes": len(d.get("nodes") or []),
                        "edges": len(d.get("edges") or []),
                        "size": os.path.getsize(p)})
        except Exception:
            continue
    return out


def save_board(data, bid="", register=False, allow_empty=False):
    """写一块画板。
    register=False 时，若这块画板已经不在清单里（被删了），就拒绝写入——
    否则页面关闭时那次延迟存盘会把刚删掉的画板又「复活」成一个空记录。

    另外两条保险：
    1) 每次覆盖前，把即将被覆盖的旧内容存一份进 board_hist（可回滚）。
    2) 拿空画板去盖一块有节点的画板时直接拒绝——除非 allow_empty=True
       （只有「用户自己把节点全删了」这种明确操作才会带这个标记）。
       页面载入失败后浏览器又偷偷存一次盘，就是靠这条拦住的。"""
    bid = bid if bid_ok(bid) else "b_default"
    if not register and not board_exists(bid):
        return False
    os.makedirs(BOARDS_DIR, exist_ok=True)
    path = board_path(bid)
    nodes = data.get("nodes") or []
    edges = data.get("edges") or []
    old = None
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                old = json.load(f)
        except Exception:
            old = None
    old_n = len((old or {}).get("nodes") or [])
    if old_n:
        _hist_dump(bid, old)
    # 前端手里还是「等 WorkBuddy」的旧状态时，它存盘会把已经回填好的图冲掉。
    # 服务端这边护住结果：新数据里这张卡没图、旧文件里有图，就把图接回去。
    oldm = {x.get("id"): x for x in ((old or {}).get("nodes") or []) if isinstance(x, dict)}
    now_t = int(time.time())
    for x in nodes:
        if not isinstance(x, dict):
            continue
        o = oldm.get(x.get("id"))
        # 记下这张图是「什么时候成为画布上的图的」：上传、审图换图、WorkBuddy 交片都算。
        # 比这个时间更早的任务结果，读画板时不许再盖回来（图和存档打架时以图为准）。
        if x.get("src"):
            if not o or o.get("src") != x.get("src") or not x.get("srcAt"):
                x["srcAt"] = x.get("srcAt") or now_t
        else:
            x.pop("srcAt", None)
            x.pop("srcJob", None)
        if not o or not o.get("src") or x.get("src"):
            continue
        if x.get("status") in (None, "", "idle", "waiting", "run", "load"):
            x["src"] = o["src"]
            x["name"] = x.get("name") or o.get("name")
            x["status"] = o.get("status") or "ok"
            if o.get("srcAt"):
                x["srcAt"] = o["srcAt"]
            if not x.get("assetLabel"):
                x["assetLabel"] = o.get("assetLabel")
            x.pop("wbJob", None)
    if not nodes and not edges and old_n and not allow_empty:
        _hist_dump(bid, old, tag="refused-empty")
        print("  拒绝空画板覆盖：%s（旧内容 %d 个节点，已存进 board_hist）" % (bid, old_n))
        return False
    data["saved_at"] = int(time.time())
    tmp = path + ".tmp"
    with _save_lock:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    now = data["saved_at"]
    name = data.get("name") or "未命名"

    def mut(d):
        for it in d["boards"]:
            if it.get("id") == bid:
                it["updated"] = now
                d["active"] = bid
                return
        if register:
            d["boards"].append({"id": bid, "name": name, "created": now, "updated": now})
            d["active"] = bid

    _update_index(mut)
    return True


def list_boards():
    d = _read_index()
    out = []
    for it in d["boards"]:
        bid = it.get("id")
        if not bid:
            continue
        p = board_path(bid)
        if not os.path.isfile(p):
            continue
        try:
            mt = int(os.path.getmtime(p))
        except OSError:
            mt = it.get("updated") or 0
        b = load_board(bid)
        out.append({"id": bid, "name": it.get("name") or "未命名",
                    "created": it.get("created") or mt,
                    "updated": max(int(it.get("updated") or 0), mt),
                    "count": len(b.get("nodes") or []),
                    "edges": len(b.get("edges") or [])})
    out.sort(key=lambda x: -x["updated"])
    return out, d.get("active") or ""


def set_active(bid):
    _update_index(lambda d: d.__setitem__("active", bid))


def delete_board(bid):
    state = {"active": "", "ok": True, "err": ""}

    def mut(d):
        keep = [b for b in d["boards"] if b.get("id") != bid]
        if not keep:
            state["ok"] = False
            state["err"] = "至少要留一块画板"
            return
        d["boards"] = keep
        if d.get("active") == bid:
            d["active"] = keep[0]["id"]
        state["active"] = d["active"]

    _update_index(mut)
    if not state["ok"]:
        return False, state["err"]
    try:
        os.remove(board_path(bid))
    except OSError:
        pass
    return True, state["active"]


# ------------------------------------------------- 远端结果落地（关键）
# 上游只给一个临时 CDN 链接，过期就废。凡是生成结果，一律先下载进 media/。
_remote_map = None
_remote_lock = threading.Lock()


def _index_path():
    return os.path.join(DATA_DIR, "remote.json")


def _load_index():
    global _remote_map
    if _remote_map is None:
        try:
            with open(_index_path(), "r", encoding="utf-8") as f:
                _remote_map = json.load(f)
            if not isinstance(_remote_map, dict):
                _remote_map = {}
        except Exception:
            _remote_map = {}
    return _remote_map


def _save_index():
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(_index_path(), "w", encoding="utf-8") as f:
            json.dump(_load_index(), f, ensure_ascii=False)
    except Exception:
        pass


def _auth_headers_for(url):
    """自家线路的 /v1/videos/<id>/content 这类地址要带 Key 才给下，外链 CDN 不带。

    token01 的结果地址有两种：第三方签名直链（免鉴权）和自己域名的 content 端点
    （无 Authorization 直接 401）。这里按 base 前缀判断，命中就补上行里存的 Key。
    """
    u = str(url or "")
    try:
        for it in (_PROV.get("items") or []):
            b = str(it.get("base") or "").rstrip("/")
            k = str(it.get("key") or "")
            if b and k and u.startswith(b):
                return {"Authorization": "Bearer " + k}
    except Exception:
        pass
    return {}


def _has_audio(path):
    """成片里有没有音轨：True / False / None（探不出来，别乱下结论）。

    只用于「如实告知」。声音策略本身是硬的：请求侧一律要求有声
    （vendors._force_audio_on），这里只是把上游偷偷给静音的情况暴露出来，
    免得又变成用户自己发现「怎么没声音」。
    """
    try:
        import qa
        ff = qa.find_ffmpeg()
    except Exception:
        ff = ""
    if not ff or not path or not os.path.isfile(path):
        return None
    try:
        p = subprocess.run([ff, "-hide_banner", "-i", path],
                           capture_output=True, timeout=15)
        info = (p.stderr or b"").decode("utf-8", "replace")
        if "Stream #" not in info:
            return None
        return ("Audio:" in info)
    except Exception:
        return None


def fetch_remote(url, base="视频"):
    """把 http(s) 远端媒体下载到 media/，返回本地文件名；重复调用复用已有文件。"""
    if not url or not re.match(r"^https?://", str(url)):
        return ""
    key = hashlib.md5(url.encode("utf-8")).hexdigest()
    idx = _load_index()
    name = idx.get(key)
    if name and os.path.isfile(os.path.join(MEDIA_DIR, name)):
        return name

    os.makedirs(MEDIA_DIR, exist_ok=True)
    _hdr = {"User-Agent": "Mozilla/5.0", "Accept": "*/*"}
    _hdr.update(_auth_headers_for(url))
    req = urllib.request.Request(url, headers=_hdr)
    with urllib.request.urlopen(req, timeout=30) as r:
        ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        ext = mimetypes.guess_extension(ctype) if ctype else ""
        if ext in (".jpe", ".jpeg"):
            ext = ".jpg"
        url_ext = os.path.splitext(urlparse(url).path)[1].lower()
        # 蓝云这类签名地址：Content-Type 是 application/octet-stream，猜出来是 .bin，
        # 但路径本身就是 .mp4 —— 泛型类型时优先信 URL 后缀，别把视频存成 .bin
        if ext in ("", ".bin", ".octet-stream") or len(ext) > 6:
            keep = (".mp4", ".mov", ".webm", ".m4v", ".png", ".jpg", ".jpeg", ".webp")
            ext = url_ext if url_ext in keep else (url_ext or ".mp4")
        if ext == ".jpeg":
            ext = ".jpg"
        total = int(r.headers.get("Content-Length") or 0)
        if total > 2 * 1024 * 1024 * 1024:
            raise ValueError("文件超过 2GB")
        # base 常常已经是「道具_咖啡杯.png」这种带后缀的资产名，再拼一次扩展名
        # 会落成「道具_咖啡杯.png_20261116_xxx.jpg」——名字里带两个后缀，素材库里很难看
        name = safe_name((_media_stem(base) or "视频") + ext)
        dest = os.path.join(MEDIA_DIR, name)
        tmp = dest + ".part"
        got = 0
        with open(tmp, "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
                if got > 2 * 1024 * 1024 * 1024:
                    raise ValueError("文件超过 2GB")
    if got <= 0:
        try:
            os.remove(tmp)
        except Exception:
            pass
        raise ValueError("下载到 0 字节，链接可能已失效")
    # 站点不给 Content-Type、URL 也没后缀时，靠文件头认格式：mp4 前 12 字节里带 ftyp
    if ext in ("", ".bin", ".octet-stream"):
        try:
            with open(tmp, "rb") as f:
                head = f.read(12)
        except Exception:
            head = b""
        if b"ftyp" in head:
            ext = ".mp4"
            name = safe_name((_media_stem(base) or "视频") + ext)
            dest = os.path.join(MEDIA_DIR, name)
    os.replace(tmp, dest)
    with _remote_lock:
        idx[key] = name
    _save_index()
    return name


def find_media(name):
    """只允许 media/ 内的单层文件名，防目录穿越。"""
    name = os.path.basename(unquote(name or ""))
    if not name:
        return ""
    p = os.path.join(MEDIA_DIR, name)
    return p if os.path.isfile(p) else ""


# ------------------------------------------------- 素材上传 → 公网临时 URL
# 上游 /v1/video/generations 的 first_frame_url / reference_images 只认
# 「外网可访问的真实图片 URL」。本地素材在 127.0.0.1 上，模型抓不到，
# 所以先走 /v1/uploads/images 换成临时 URL（默认 24 小时有效）再提交。
UPLOAD_TTL = 23 * 3600           # 链接默认 24h 失效，留 1h 余量提前重传
MAX_UPLOAD_BYTES = 19 * 1024 * 1024
UPLOAD_OK_EXT = (".jpg", ".jpeg", ".png", ".gif", ".webp")
_upload_lock = threading.Lock()


def _upload_cache_path():
    return os.path.join(DATA_DIR, "upload_cache.json")


def _load_upload_cache():
    try:
        with open(_upload_cache_path(), "r", encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_upload_cache(d):
    try:
        tmp = _upload_cache_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, _upload_cache_path())
    except Exception:
        pass


def _raw_key(path):
    """文件指纹：大小 + 首尾各 256KB，够用且不用整读大图。"""
    size = os.path.getsize(path)
    h = hashlib.sha1(str(size).encode())
    with open(path, "rb") as f:
        h.update(f.read(256 * 1024))
        if size > 512 * 1024:
            f.seek(-256 * 1024, os.SEEK_END)
            h.update(f.read(256 * 1024))
    return h.hexdigest()


# ------------------------------------------------- 上传去重：指纹索引
# 前端用同样的算法（大小 + 首尾各 256KB 的 SHA-1）算文件指纹，
# 服务端把 media/ 里已有文件建成「指纹 → 文件名」的索引，命中就让用户选。
_fp_cache = None
_fp_lock = threading.Lock()


def _fp_map():
    global _fp_cache
    with _fp_lock:
        if _fp_cache is None:
            try:
                with open(FP_CACHE, "r", encoding="utf-8") as f:
                    d = json.load(f)
                    _fp_cache = d if isinstance(d, dict) else {}
            except Exception:
                _fp_cache = {}
        try:
            names = os.listdir(MEDIA_DIR)
        except OSError:
            names = []
        dirty = False
        out = {}
        for nm in names:
            p = os.path.join(MEDIA_DIR, nm)
            try:
                st = os.stat(p)
            except OSError:
                continue
            rec = _fp_cache.get(nm)
            if (not isinstance(rec, dict) or rec.get("size") != st.st_size
                    or rec.get("mtime") != int(st.st_mtime) or not rec.get("fp")):
                try:
                    rec = {"fp": _raw_key(p), "size": st.st_size, "mtime": int(st.st_mtime)}
                except Exception:
                    continue
                _fp_cache[nm] = rec
                dirty = True
            out.setdefault(rec["fp"], nm)
        for nm in list(_fp_cache):
            if nm not in names:
                _fp_cache.pop(nm, None)
                dirty = True
        if dirty:
            try:
                os.makedirs(DATA_DIR, exist_ok=True)
                tmp = FP_CACHE + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(_fp_cache, f, ensure_ascii=False)
                os.replace(tmp, FP_CACHE)
            except Exception:
                pass
        return out


def _shrink_for_upload(path):
    """超过 19MB 或格式不在白名单时，压一张临时 JPEG（上传接口只收这几种格式）。"""
    ext = os.path.splitext(path)[1].lower()
    size = os.path.getsize(path)
    if ext in UPLOAD_OK_EXT and size <= MAX_UPLOAD_BYTES:
        return path, (mimetypes.guess_type(path)[0] or "image/jpeg"), None
    try:
        import io
        from PIL import Image
        im = Image.open(path)
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        w, h = im.size
        scale = min(1.0, 1600.0 / max(w, h))
        if scale < 1.0:
            im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
        tmp = os.path.join(DATA_DIR, "_up_%s.jpg" % hashlib.md5(path.encode()).hexdigest()[:8])
        im.save(tmp, "JPEG", quality=90, optimize=True)
        return tmp, "image/jpeg", tmp
    except Exception as e:
        raise ValueError("图片过大且无法压缩（需安装 Pillow）：%s" % e)


def _post_upload(path, ctype, ep="images"):
    boundary = "----canvasboundary" + hashlib.md5(os.urandom(8)).hexdigest()
    fname = os.path.basename(path)
    try:
        fname.encode("ascii")
    except UnicodeEncodeError:
        fname = "ref_%s%s" % (hashlib.md5(fname.encode()).hexdigest()[:8], os.path.splitext(path)[1])
    with open(path, "rb") as f:
        data = f.read()
    body = b"".join([
        ("--%s\r\n" % boundary).encode(),
        ('Content-Disposition: form-data; name="file"; filename="%s"\r\n' % fname).encode(),
        ("Content-Type: %s\r\n\r\n" % ctype).encode(),
        data, b"\r\n",
        ("--%s--\r\n" % boundary).encode(),
    ])
    url = CFG["H3_BASE_URL"] + "/uploads/" + (ep or "images")
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": "Bearer " + CFG["H3_API_KEY"],
        "Content-Type": "multipart/form-data; boundary=" + boundary,
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            j = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            j = json.loads(e.read().decode("utf-8", "replace"))
        except Exception:
            j = {}
        err = j.get("error") or {}
        msg = err.get("message") if isinstance(err, dict) else str(err or "")
        msg = msg or j.get("message") or ("HTTP %s" % e.code)
        msg = str(msg).split("(request id")[0].strip()[:80]
        if e.code == 401:
            raise ValueError("素材上传鉴权失败（令牌无效/停用）：%s" % msg)
        if e.code == 403:
            raise ValueError("素材上传被拒（余额或权限）：%s" % msg)
        if e.code == 503:
            raise ValueError("站点未开启图片上传（503），暂时无法把参考图交给模型")
        raise ValueError("素材上传失败 %s：%s" % (e.code, msg))
    except Exception as e:
        raise ValueError("素材上传网络错误：%s" % e)
    url = (j or {}).get("url")
    if not url:
        raise ValueError("素材上传没有返回 url：%s" % json.dumps(j, ensure_ascii=False)[:160])
    return url


def upload_image(name):
    """本地素材 → 公网临时 URL（带 24h 缓存，同一张图不重复上传）。"""
    path = find_media(name)
    if not path:
        raise ValueError("素材不存在：" + str(name))
    key = _raw_key(path)
    now = time.time()
    hit = _load_upload_cache().get(key) or {}
    if hit.get("url") and now - float(hit.get("at") or 0) < UPLOAD_TTL:
        return hit["url"]
    src, ctype, cleanup = _shrink_for_upload(path)
    try:
        url = _post_upload(src, ctype)
    finally:
        if cleanup:
            try:
                os.remove(cleanup)
            except Exception:
                pass
    with _upload_lock:
        cache = _load_upload_cache()
        cache[key] = {"url": url, "at": now, "name": os.path.basename(path)}
        _save_upload_cache(cache)
    return url


def upload_video(name):
    """本地视频 → 公网临时 URL，给 Seedance 2.0 的参考视频用。

    中转站的 /uploads/images 只收 jpeg/png/gif/webp（传 mp4 直接 400），
    视频走 /uploads/videos；返回的是同一个 OSS 上的 24 小时签名链接。
    """
    path = find_media(name)
    if not path:
        raise ValueError("素材不存在：" + str(name))
    if os.path.getsize(path) > 200 * 1024 * 1024:
        raise ValueError("视频超过 200MB，先压缩再当参考素材")
    key = _raw_key(path)
    now = time.time()
    hit = _load_upload_cache().get(key) or {}
    if hit.get("url") and now - float(hit.get("at") or 0) < UPLOAD_TTL:
        return hit["url"]
    ctype = mimetypes.guess_type(path)[0] or "video/mp4"
    url = _post_upload(path, ctype, "videos")
    with _upload_lock:
        cache = _load_upload_cache()
        cache[key] = {"url": url, "at": now, "name": os.path.basename(path)}
        _save_upload_cache(cache)
    return url


def _tidy(t):
    """中文之间不留空格、去掉标点两侧空白。"""
    t = re.sub(r"(?<=[^\x00-\x7f])[ \t]+(?=[^\x00-\x7f])", "", t)
    t = re.sub(r"(?<=[0-9])[ \t]+(?=[^\x00-\x7f])", "", t)
    t = re.sub(r"(?<=[^\x00-\x7f])[ \t]+(?=[0-9])", "", t)
    t = re.sub(r"[ \t]{2,}", " ", t)
    t = re.sub(r"\s*([，。；、：])\s*", r"\1", t)
    return t.strip(" ，,、\n\t")


def clean_prompt(text, n_imgs=0):
    """把画布里给人看的 @图片N 占位符换成模型能读懂的指代。

    n_imgs >= 2：换成「图1 / 图2」，保留「哪张图对应哪句话」的语义；
    n_imgs == 1：「参考@图片1 里的男孩」→「参考这张图里的男孩」，读起来自然；
    n_imgs == 0：整段删掉，免得模型把 @图片1 当成字幕画进画面。
    """
    t = text or ""
    if n_imgs >= 2:
        # 图和视频分开编号：@视频1 别被折成「图1」，模型会当成参考图去找
        t = re.sub(r"[@＠]\s*图片\s*(\d+)", r"图\1", t)
        t = re.sub(r"[@＠]\s*视频\s*(\d+)", r"视频\1", t)
        t = re.sub(r"[@＠]\s*音频\s*(\d+)", r"音频\1", t)
        return _tidy(t)
    if n_imgs == 1:
        t = re.sub(r"[@＠]\s*图片\s*\d+", "这张图", t)
        t = re.sub(r"[@＠]\s*视频\s*\d+", "这段视频", t)
        t = re.sub(r"[@＠]\s*音频\s*\d+", "这段音频", t)
        return _tidy(t)
    t = re.sub(r"[@＠]\s*(?:图片|视频|音频)\s*\d+", "", text or "")
    # 「图一参考：」这种只剩冒号的空标签也一并删掉，否则提示词全是逗号
    t = re.sub(r"[^，。；,;、\n\s]{0,10}[：:]\s*(?=[，。；,;、\n]|$)", "", t)
    t = re.sub(r"\s*([，。；、])\s*", r"\1", t)
    t = re.sub(r"[，,、]\s*[，,、]+", "，", t)
    t = re.sub(r"\s{2,}", " ", t)
    return t.strip(" ，,、\n\t@＠")


def repair_board(data):
    """老节点里存的是临时 CDN 链接：已有本地副本就换成 /media/ 路径，免得链接过期丢片。"""
    idx = _load_index()
    if not idx:
        return
    for n in (data.get("nodes") or []):
        src = (n.get("src") or "").strip()
        if not src.lower().startswith("http"):
            continue
        name = idx.get(hashlib.md5(src.encode("utf-8")).hexdigest())
        if name and os.path.isfile(os.path.join(MEDIA_DIR, name)):
            n["src"] = "/media/" + name
            if not n.get("name"):
                n["name"] = name


# ---------------------------------------------------------------- 资产 / WorkBuddy 桥
# 资产 = 画布上所有「图片」节点（上传的 image + 生成出来的 genimg）。
# 命名规范在 assets.py 里，这里只负责落盘、改名、清点、把成品接回来。
WB_SETTINGS = os.path.join(DATA_DIR, "wb.json")
WB_QUEUE = os.path.join(DATA_DIR, "wb_jobs.json")
# Agent 面板选中「WorkBuddy」智能体时，用户说的话进这条队列（不是生图队列）。
# 两者必须分开：对话指令不是图，混进 wb_jobs.json 会被自动生图当成图片任务出掉。
WB_CHAT_QUEUE = os.path.join(DATA_DIR, "wb_chat.json")
_wb_lock = threading.Lock()
_wchat_lock = threading.Lock()

# 这些只是「路由标签」：真正出图的是对话里的 WorkBuddy 智能体（内置生图能力），
# 名字不同的意义是把「要什么样的图」告诉它，方便以后接别的执行端。
WB_MODELS = [
    {"id": "imagegen", "name": "WorkBuddy 内置生图", "note": "最稳，按积分计费"},
    {"id": "imagegen-hd", "name": "WorkBuddy 高清生图", "note": "细节更足，慢一些"},
    {"id": "imagegen-edit", "name": "WorkBuddy 改图", "note": "带参考图重绘、换背景"},
]
WB_DEFAULT = {"enabled": True, "engine": "workbuddy", "engineSet": False,
              "model": "imagegen", "agent": "", "models": WB_MODELS, "dailyLimit": 0,
              # WorkBuddy 迟迟不来取单时，画布自己用本地图片线路出图：
              # 「等了半天没结果」是用户最直接的抱怨，兜底开着才谈得上零干预。
              # 45 秒：本地线路 5-10 秒一张，等太久不如早点自己出。
              "autoLocal": True, "autoAfter": 45}


def wb_settings():
    d = dict(WB_DEFAULT)
    try:
        with open(WB_SETTINGS, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            for k in ("enabled", "engine", "engineSet", "model", "agent", "dailyLimit",
                      "models", "autoLocal", "autoAfter"):
                if k in raw:
                    d[k] = raw[k]
    except Exception:
        pass
    if not isinstance(d.get("models"), list) or not d["models"]:
        d["models"] = WB_MODELS
    ids = [str((m or {}).get("id") or "") for m in d["models"]]
    if str(d.get("model") or "") not in ids:
        d["model"] = ids[0] if ids else "imagegen"
    return d


def wb_save(patch):
    d = wb_settings()
    if isinstance(patch, dict):
        if "enabled" in patch:
            d["enabled"] = bool(patch.get("enabled"))
        if "engine" in patch:
            e = str(patch.get("engine") or "").strip()
            if e in ("workbuddy", "api"):
                d["engine"] = e
                # 用户手动选过就别再替他改（默认值只在没选过时用来做判断）
                d["engineSet"] = True
        if "engineSet" in patch:
            d["engineSet"] = bool(patch.get("engineSet"))
        if "model" in patch:
            d["model"] = str(patch.get("model") or "").strip() or d["model"]
        if "agent" in patch:
            d["agent"] = str(patch.get("agent") or "").strip()[:40]
        if "autoLocal" in patch:
            d["autoLocal"] = bool(patch.get("autoLocal"))
        if "autoAfter" in patch:
            try:
                d["autoAfter"] = max(20, min(3600, int(patch.get("autoAfter") or 45)))
            except Exception:
                pass
        if "dailyLimit" in patch:
            try:
                d["dailyLimit"] = max(0, min(999, int(patch.get("dailyLimit") or 0)))
            except Exception:
                pass
        if isinstance(patch.get("models"), list):
            clean = []
            for m in patch["models"]:
                if not isinstance(m, dict):
                    continue
                mid = re.sub(r"[^A-Za-z0-9_.\-]", "", str(m.get("id") or ""))[:40]
                if not mid:
                    continue
                clean.append({"id": mid, "name": str(m.get("name") or mid)[:40],
                              "note": str(m.get("note") or "")[:80]})
            if clean:
                d["models"] = clean
                if d["model"] not in [x["id"] for x in clean]:
                    d["model"] = clean[0]["id"]
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = WB_SETTINGS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, WB_SETTINGS)
    return d


def _wb_load():
    try:
        with open(WB_QUEUE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("items"), list):
            return d
    except Exception:
        pass
    return {"seq": 0, "items": []}


def _wb_dump(d):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = WB_QUEUE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, WB_QUEUE)


def wb_enqueue(bid, node_ids):
    """把资产生图任务交给 WorkBuddy：只登记，不偷偷花积分。"""
    cfg = wb_settings()
    if not cfg.get("enabled"):
        raise ValueError("WorkBuddy 接入是关着的（设置 → WorkBuddy 打开开关）")
    d = load_board(bid)
    nodes = {n.get("id"): n for n in (d.get("nodes") or [])}
    with _wb_lock:
        q = _wb_load()
        made = []
        for nid in node_ids or []:
            n = nodes.get(nid)
            if not n:
                continue
            label = str(n.get("assetLabel") or n.get("name") or "").strip()
            if not label:
                label = assets.normalize(n.get("name") or n.get("prompt") or "资产", n.get("assetType") or "")
            exist = next((x for x in q["items"]
                          if x.get("node") == nid and x.get("b") == bid and x.get("status") in ("pending", "running")), None)
            if exist:
                made.append(exist)
                continue
            q["seq"] = int(q.get("seq") or 0) + 1
            job = {"id": "wb%04d%s" % (q["seq"], time.strftime("%m%d%H%M")),
                   "b": bid, "node": nid, "label": label,
                   "prompt": str(n.get("prompt") or "").strip(),
                   "ratio": str(n.get("ratio") or "1:1"),
                   "model": cfg.get("model"), "agent": cfg.get("agent") or "",
                   "status": "pending", "created": int(time.time()),
                   "error": "", "result": ""}
            q["items"].append(job)
            made.append(job)
        q["items"] = q["items"][-300:]
        _wb_dump(q)
    # 节点先标成「等 WorkBuddy」，界面上能看出在排队；模型下拉也落到 WorkBuddy
    for nid in node_ids or []:
        n = nodes.get(nid)
        if n:
            n["wbJob"] = next((j["id"] for j in made if j.get("node") == nid), "")
            n["status"] = "waiting"
            n["imgModel"] = "workbuddy"
    save_board(d, bid)
    return {"jobs": made, "settings": {k: cfg[k] for k in ("enabled", "engine", "model", "agent")}}


def wb_retry(bid, node_ids=None, drop=False):
    """失败的资产图再来一次。

    用户改好提示词点「重试」要的是按**最新**提示词重跑，所以这里不新建单，
    而是把原来那条失败任务重置回 pending、把提示词换成画板上现在的内容。
    新建一条的话进度里会一直留着旧的「失败」，看上去像怎么改都没修好。
    drop=True 是「改用本地模型出」的分支：把失败任务标成 cancel，
    免得进度条还把它们算成失败。
    """
    want = set(str(x) for x in (node_ids or []) if x)
    d = load_board(bid)
    nodes = {n.get("id"): n for n in (d.get("nodes") or [])}
    got = []
    with _wb_lock:
        q = _wb_load()
        # 同一个节点已经有活在排队 / 出图：不能再把它失败的旧单放回队列，
        # 否则一张图排两条，交片时一通乱贴，积分也多花一份
        busy = set(x.get("node") for x in q["items"]
                   if x.get("b") == bid and x.get("status") in ("pending", "running"))
        for j in q["items"]:
            if j.get("b") != bid or j.get("status") != "failed":
                continue
            if want and j.get("node") not in want:
                continue
            if j.get("node") in busy:
                continue
            if drop:
                j["status"] = "cancel"
                j["error"] = "改用本地模型重出"
                got.append(j)
                continue
            n = nodes.get(j.get("node")) or {}
            j["prompt"] = str(n.get("prompt") or "").strip() or str(j.get("prompt") or "")
            j["ratio"] = str(n.get("ratio") or j.get("ratio") or "1:1")
            j["status"] = "pending"
            j["error"] = ""
            j["result"] = ""
            j["retried"] = int(j.get("retried") or 0) + 1
            j["created"] = int(time.time())
            got.append(j)
        if got:
            _wb_dump(q)
    if not drop:
        for j in got:
            n = nodes.get(j.get("node"))
            if n:
                n["status"] = "waiting"
                n["error"] = ""
                n["imgModel"] = "workbuddy"
                n["wbJob"] = j.get("id") or ""
        if got:
            save_board(d, bid)
    return {"items": got, "count": len(got), "drop": bool(drop)}


def wb_autopilot_tick():
    """WorkBuddy 迟迟不来取单时，画布自己用本地图片线路把这批图出掉。

    「等了半天还是没生成」是最伤的一类反馈：队列干等着，而用户并不知道
    要回对话里说一句。所以这里兜一道底 —— 超时就把活转给本地模型，
    卡片上写明原因，用户至少能拿到图。
    """
    cfg = wb_settings()
    if not cfg.get("autoLocal") or not cfg.get("enabled"):
        return 0
    # 本地根本没有可用的图片线路就别兜底：硬转过去只会在卡片上贴一堆
    # 「模型名拼错了」这种误导性报错，还不如让它继续排队等人取
    if _pick_provider("image") is None:
        return 0
    after = int(cfg.get("autoAfter") or 45)
    now = int(time.time())
    q = _wb_load()
    stale = [x for x in q["items"]
             if x.get("status") == "pending" and now - int(x.get("created") or now) >= after]
    if not stale:
        return 0
    byb = {}
    for j in stale:
        byb.setdefault(j.get("b") or "", []).append(j)
    took = 0
    for bid, js in byb.items():
        if not bid or not bid_ok(bid):
            continue
        ids = [j.get("node") for j in js if j.get("node")]
        if not ids:
            continue
        want = {j["id"] for j in js}
        err = ""
        # 兜底走的是真正的 API 线路：先把「派给 WorkBuddy」这个标记从节点上摘掉，
        # 否则 api 那边收到的模型名就是 workbuddy，必然报错。
        try:
            d = load_board(bid)
            touched = False
            for n in (d.get("nodes") or []):
                if n.get("id") in ids and str(n.get("imgModel") or "") == WB_MODEL:
                    n["imgModel"] = ""
                    touched = True
            if touched:
                save_board(d, bid)
        except Exception:
            pass
        try:
            run_jobs(bid, ids, force=True, only=("genimg",))
        except Exception as e:
            err = "本地兜底出图没排上：%s" % str(e)[:80]
        with _wb_lock:
            q2 = _wb_load()
            for it in q2["items"]:
                if it["id"] in want:
                    it["status"] = "failed"
                    it["error"] = err or ("WorkBuddy %d 秒没来取单，已改交本地图片模型（成败看卡片）" % after)
            _wb_dump(q2)
        if not err:
            took += len(ids)
    return took


def start_autopilot():
    """常驻小线程：每 20 秒看一次有没有超时没人取的单。"""
    def loop():
        while True:
            time.sleep(20)
            try:
                wb_autopilot_tick()
            except Exception:
                pass
    t = threading.Thread(target=loop, daemon=True, name="wb-autopilot")
    t.start()
    return t


def wb_jobs(status="", bid=""):
    q = _wb_load()
    items = q["items"]
    if bid:
        items = [x for x in items if x.get("b") == bid]
    if status:
        want = set(x.strip() for x in status.split(",") if x.strip())
        items = [x for x in items if x.get("status") in want]
    return {"items": items[::-1][:120], "counts": _wb_counts(items),
            "progress": _wb_progress(q["items"], bid)}


def _wb_progress(items, bid=""):
    """给界面的进度：这块画板的资产任务里，多少已完成、多少在跑、多少还排着。"""
    # 撤销掉的不算进进度：不然「0/5 全部出完了」看着像出过图
    pool = [x for x in items if ((not bid) or x.get("b") == bid)
            and x.get("status") != "cancel"]
    total = len(pool)
    got = sum(1 for x in pool if x.get("status") == "done")
    bad = sum(1 for x in pool if x.get("status") == "failed")
    run = sum(1 for x in pool if x.get("status") == "running")
    wait = sum(1 for x in pool if x.get("status") == "pending")
    over = got + bad
    return {"total": total, "done": got, "failed": bad, "running": run,
            "pending": wait, "left": run + wait,
            "percent": int(round(over * 100.0 / total)) if total else 0}


def wb_cancel(job_ids, note=""):
    """把排队中的 WorkBuddy 任务撤掉；默认文案保持旧行为不变。"""
    want = set(str(x) for x in (job_ids or []))
    gone = []
    with _wb_lock:
        q = _wb_load()
        for j in q["items"]:
            if j.get("id") in want and j.get("status") in ("pending", "running"):
                j["status"] = "cancel"
                j["error"] = str(note or "已改成本地模型出图")[:120]
                gone.append(j["id"])
        if gone:
            _wb_dump(q)
    return {"ok": True, "cancelled": gone}


def wb_claim(limit=3, stale=600):
    """WorkBuddy 取单：把 pending 领走标成 running，执行端拿到的就是这一批。

    stale 秒之前领过却一直没回音的（执行端断了），重新放回队列，
    不然界面上会永远停在「生成中」。
    """
    try:
        n = max(1, min(10, int(limit or 3)))
    except Exception:
        n = 3
    now = int(time.time())
    out = []
    with _wb_lock:
        q = _wb_load()
        for it in q["items"]:
            if len(out) >= n:
                break
            st = it.get("status")
            if st == "pending" or (st == "running" and now - int(it.get("claimed") or 0) > stale):
                it["status"] = "running"
                it["claimed"] = now
                out.append(dict(it))
        if out:
            _wb_dump(q)
    for job in out:
        d = load_board(job.get("b") or "")
        node = next((x for x in (d.get("nodes") or []) if x.get("id") == job.get("node")), None)
        if node and node.get("status") != "ok":
            node["status"] = "running"
            save_board(d, job.get("b") or "")
    return {"jobs": out, "counts": _wb_counts(_wb_load()["items"])}



def _wb_counts(items):
    out = {}
    for x in items:
        out[x.get("status") or "?"] = out.get(x.get("status") or "?", 0) + 1
    return out


def wb_result(job_id, raw, filename=""):
    """WorkBuddy 出完图回传：落盘成规范名，写回节点，任务标记完成。"""
    with _wb_lock:
        q = _wb_load()
        job = next((x for x in q["items"] if x.get("id") == job_id), None)
        if not job:
            raise ValueError("没有这个任务：%s" % job_id)
        if not raw:
            raise ValueError("空文件")
        label = assets.normalize(job.get("label") or "资产", "")
        ext = os.path.splitext(str(filename or ""))[1].lower()
        if ext not in assets.IMG_EXT:
            ext = ".png"
            if raw[:3] == b"\xff\xd8\xff":
                ext = ".jpg"
            elif raw[:8] == b"\x89PNG\r\n\x1a\n":
                ext = ".png"
            elif raw[:4] == b"RIFF":
                ext = ".webp"
        os.makedirs(MEDIA_DIR, exist_ok=True)
        name = label + ext
        i = 2
        while os.path.isfile(os.path.join(MEDIA_DIR, name)) and not _same_job_file(job, name):
            name = "%s-%d%s" % (label, i, ext)
            i += 1
        with open(os.path.join(MEDIA_DIR, name), "wb") as f:
            f.write(raw)
        log_gen(name)
        job["status"] = "done"
        job["result"] = name
        job["done"] = int(time.time())
        _wb_dump(q)

    bid = job.get("b") or ""
    d = load_board(bid)
    n = next((x for x in (d.get("nodes") or []) if x.get("id") == job.get("node")), None)
    if n:
        n["src"] = "/media/" + name
        # 标题是给人看的，文件名是给系统看的：没标题才兜底，且不带时间戳和扩展名
        if not str(n.get("name") or "").strip():
            n["name"] = os.path.splitext(name)[0]
        n["assetLabel"] = label
        n["status"] = "ok"
        n["error"] = ""
        # 画板上的图从此以这张为准：比它更早的任务结果不许再盖回来
        n["srcAt"] = int(time.time())
        n["srcJob"] = job_id
        n.pop("wbJob", None)
        save_board(d, bid)
        # 资产图换了：引用按节点 ID 跟到新图，镜头里已生成的视频不动
        try:
            refresh_asset_refs(bid)
        except Exception:
            pass
    return {"ok": True, "name": name, "url": "/media/" + name, "label": label}


def _same_job_file(job, name):
    return bool(job.get("result")) and job.get("result") == name


def wb_fail(job_id, error=""):
    with _wb_lock:
        q = _wb_load()
        job = next((x for x in q["items"] if x.get("id") == job_id), None)
        if not job:
            raise ValueError("没有这个任务：%s" % job_id)
        job["status"] = "failed"
        job["error"] = str(error or "")[:200]
        _wb_dump(q)
    d = load_board(job.get("b") or "")
    n = next((x for x in (d.get("nodes") or []) if x.get("id") == job.get("node")), None)
    if n:
        n["status"] = "err"
        n["error"] = job["error"] or "WorkBuddy 没出图"
        n.pop("wbJob", None)
        save_board(d, job.get("b") or "")
    return {"ok": True}


# ---------------------------------------------------------------- WorkBuddy 对话智能体
# 右侧 Agent 面板选中「WorkBuddy」后，用户说的话不再发给外部文本模型 API，
# 而是写进这条指令队列，由对话里的 WorkBuddy 智能体（经 wb_bridge.py）取走、
# 执行（聊天直接答、要干活就调画布接口），再把答复写回来显示在面板里。
# 这样「随时调用」= 面板里随时选它说话；执行端 pull 到就干，不用用户另配 Key。

def _wchat_load():
    try:
        with open(WB_CHAT_QUEUE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("items"), list):
            return d
    except Exception:
        pass
    return {"seq": 0, "items": []}


def _wchat_dump(d):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = WB_CHAT_QUEUE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, WB_CHAT_QUEUE)


def wchat_send(bid, messages, context="", images=None):
    """把 Agent 面板的一段对话登记成一条 WorkBuddy 指令，等执行端来取。"""
    raw = messages if isinstance(messages, list) else []
    msgs = []
    for m in raw[-16:]:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        text = str(m.get("content") or "").strip()
        if role in ("user", "assistant") and text:
            msgs.append({"role": role, "content": text[:12000]})
    if not msgs or msgs[-1]["role"] != "user":
        raise ValueError("最后一条得是用户消息")
    imgs = [str(x) for x in (images or []) if x][:3]
    with _wchat_lock:
        q = _wchat_load()
        q["seq"] = int(q.get("seq") or 0) + 1
        job = {"id": "wc%04d%s" % (q["seq"], time.strftime("%m%d%H%M")),
               "b": str(bid or ""), "messages": msgs,
               "text": msgs[-1]["content"],
               "context": str(context or "")[:6000],
               "images": imgs,
               "status": "pending", "created": int(time.time()),
               "claimed": 0, "reply": "", "error": ""}
        q["items"].append(job)
        q["items"] = q["items"][-200:]
        _wchat_dump(q)
    return {"id": job["id"], "status": "pending"}


def wchat_claim(limit=3, stale=600):
    """WorkBuddy 取对话指令：pending → running。太久没回音的放回队列。"""
    try:
        n = max(1, min(10, int(limit or 3)))
    except Exception:
        n = 3
    now = int(time.time())
    out = []
    with _wchat_lock:
        q = _wchat_load()
        for it in q["items"]:
            if len(out) >= n:
                break
            st = it.get("status")
            if st == "pending" or (st == "running" and now - int(it.get("claimed") or 0) > stale):
                it["status"] = "running"
                it["claimed"] = now
                out.append(dict(it))
        if out:
            _wchat_dump(q)
    return {"jobs": out, "counts": _wchat_counts(q["items"])}


def wchat_reply(job_id, text, error=""):
    """WorkBuddy 把答复写回；有 error 则标 failed。"""
    with _wchat_lock:
        q = _wchat_load()
        job = next((x for x in q["items"] if x.get("id") == job_id), None)
        if not job:
            raise ValueError("没有这条对话指令：%s" % job_id)
        if error:
            job["error"] = str(error)[:300]
            job["status"] = "failed"
        else:
            job["reply"] = str(text or "")
            job["status"] = "done"
        job["done"] = int(time.time())
        _wchat_dump(q)
    return {"ok": True, "id": job_id, "status": job["status"]}


def wchat_list(bid="", status=""):
    """前端轮询：看这块板上的对话指令及答复。"""
    items = _wchat_load()["items"]
    bid = str(bid or "")
    if bid:
        items = [x for x in items if x.get("b") == bid]
    want = set(str(s).strip() for s in str(status or "").split(",") if str(s).strip())
    if want:
        items = [x for x in items if x.get("status") in want]
    return {"items": items[-60:], "counts": _wchat_counts(items)}


def _wchat_counts(items):
    out = {}
    for x in items:
        out[x.get("status") or "?"] = out.get(x.get("status") or "?", 0) + 1
    return out


# ---------------------------------------------------------------- 资产清单
def _asset_items(bid):
    d = load_board(bid)
    items, pending = [], 0
    for n in (d.get("nodes") or []):
        if n.get("type") not in ("image", "genimg"):
            continue
        src = (n.get("src") or "").strip()
        if not src:
            if n.get("assetLabel") or n.get("assetType"):
                pending += 1
                items.append({"id": n.get("id"), "name": n.get("name") or "",
                              "src": "", "pending": True,
                              "assetType": n.get("assetType") or "",
                              "status": n.get("status") or "idle"})
            continue
        items.append({"id": n.get("id"),
                      "name": n.get("name") or os.path.basename(src),
                      "src": src, "pending": False,
                      "assetType": n.get("assetType") or "",
                      "status": n.get("status") or "ok"})
    return d, items, pending


def board_assets(bid):
    d, items, pending = _asset_items(bid)
    aud = assets.audit([x for x in items if not x.get("pending")])
    # 把 pending 的也并进列表（没图先不审计，标成待生成）
    merged = []
    by_id = {x["id"]: x for x in aud}
    for it in items:
        if it.get("pending"):
            merged.append(dict(it, label=assets.normalize(it.get("name") or "资产", it.get("assetType") or ""),
                               ok=True, reason="", suggest="", type=it.get("assetType") or "素材"))
        elif it["id"] in by_id:
            aa = dict(by_id[it["id"]])
            aa["pending"] = False
            aa["status"] = it.get("status") or ""
            merged.append(aa)
    return {"items": merged, "stats": assets.stats(aud),
            "pending": pending,
            "naming": {"format": "类型_名称_视角.png",
                       "types": [lab for lab, _ in assets.TYPES],
                       "views": assets.VIEWS}}


def asset_rename(bid, node_id, want=""):
    d = load_board(bid)
    n = next((x for x in (d.get("nodes") or []) if x.get("id") == node_id), None)
    if not n:
        raise ValueError("画布上找不到这个节点")
    cur = n.get("name") or os.path.basename(str(n.get("src") or ""))
    label = assets.normalize(want or n.get("assetLabel") or cur, n.get("assetType") or "")
    ext = os.path.splitext(str(cur or ""))[1].lower()
    if ext not in assets.IMG_EXT:
        ext = ".png"
    old_path = find_media(os.path.basename(cur)) if cur else None
    new_name = label + ext
    i = 2
    while os.path.isfile(os.path.join(MEDIA_DIR, new_name)) and (
            not old_path or os.path.basename(old_path) != new_name):
        new_name = "%s-%d%s" % (label, i, ext)
        i += 1
    if old_path and os.path.basename(old_path) != new_name:
        try:
            os.replace(old_path, os.path.join(MEDIA_DIR, new_name))
            _rename_gen_log(os.path.basename(old_path), new_name)
        except OSError as e:
            raise ValueError("文件改名失败：%s" % e)
    n["name"] = new_name
    n["assetLabel"] = label
    if n.get("src"):
        n["src"] = "/media/" + new_name
    for other in (d.get("nodes") or []):
        for r in (other.get("refs") or []):
            if r.get("id") == node_id:
                r["name"] = new_name
    save_board(d, bid)
    try:
        refresh_asset_refs(bid)
    except Exception:
        pass
    return {"ok": True, "name": new_name, "label": label, "src": n.get("src") or "",
            "changed": new_name != cur}


def _prompt_base(p):
    """把提示词压成文件名那一段：与实际落盘名用同一套清洗规则。"""
    t = re.sub(r'[\/:*?"<>|]', "_", str(p or ""))
    t = re.sub(r"[，。、：；！？,;!?·…—]+", " ", t)
    t = re.sub(r"[\s]+", " ", t).strip(" .")
    return t[:28]


def _common_prefix(a, b):
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def _match_media_for_prompt(prompt, files):
    base = _prompt_base(prompt)
    best = None
    for f in files:
        stem = os.path.splitext(f)[0]
        stem = re.sub(r"_[0-9]{8}_[0-9]{6}_[0-9a-f]{5}$", "", stem)
        score = _common_prefix(base, stem)
        if score < 10:
            continue
        mt = os.path.getmtime(os.path.join(MEDIA_DIR, f))
        if best is None or score > best[0] or (score == best[0] and mt > best[1]):
            best = (score, mt, f)
    return best[2] if best else ""


def repair_missing_images(bid, d=None):
    """节点 src 指向的文件不在了（改名/落盘名不一致）：按提示词前缀把真实文件找回来。

    素材库是扫目录，所以它看得见；画布按 src 取图，src 一断就空白。
    只改 genimg，且只在前缀能对上时才动，避免把别的图随便指过去。
    """
    d = d or load_board(bid)
    nodes = [n for n in (d.get("nodes") or []) if isinstance(n, dict)]
    files = None
    fixed = []
    for n in nodes:
        if n.get("type") != "genimg":
            continue
        src = str(n.get("src") or "")
        if not src:
            continue
        fn = unquote(src.split("?")[0].split("/")[-1])
        if fn and os.path.isfile(os.path.join(MEDIA_DIR, fn)):
            continue
        if files is None:
            files = [f for f in os.listdir(MEDIA_DIR)
                     if f.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))]
        hit = _match_media_for_prompt(n.get("prompt") or n.get("name") or "", files)
        if not hit:
            continue
        n["src"] = "/media/" + quote(hit)
        n["status"] = "ok"
        n["error"] = ""
        fixed.append({"id": n.get("id"), "name": n.get("name"), "src": hit})
    if fixed:
        save_board(d, bid)
    return fixed


def refresh_asset_refs(bid):
    """资产图换了 / 改名了：按节点当前 src 重建 refmap 与镜头 slots。

    只更新引用关系，绝不触碰镜头节点已生成的 src/status/cands——
    换资产图不该让已经做好的视频被清空或重跑。
    """
    try:
        rm = build_refmap(bid)
    except Exception:
        return {"slots": 0, "rm": None}
    d = load_board(bid)
    by_id = {n.get("id"): n for n in (d.get("nodes") or []) if isinstance(n, dict)}
    touched = 0
    for n in (d.get("nodes") or []):
        if not isinstance(n, dict) or n.get("type") != "gen" or not n.get("refs"):
            continue
        sl = slots_for_node(n, rm, by_id)
        if sl:
            n["slots"] = sl
            touched += 1
    if touched:
        try:
            save_board(d, bid)
        except Exception:
            pass
    return {"slots": touched, "rm": rm}


def asset_adopt(bid, node_id):
    """素材库里的图当资产用：**复制**一份成规范名，再让节点指向新文件。

    不能直接走 rename —— 素材库里同一份文件可能已经被别的画板、别的节点引用着，
    把原文件改名会让那些引用当场裂掉。
    """
    d = load_board(bid)
    n = next((x for x in (d.get("nodes") or []) if x.get("id") == node_id), None)
    if not n:
        raise ValueError("画布上找不到这个节点")
    src = str(n.get("src") or "")
    base = os.path.basename(unquote(src.split("?")[0]))
    old = find_media(base)
    if not old:
        raise ValueError("素材库里找不到这张图，可能已经被删了")
    ext = os.path.splitext(base)[1].lower()
    if ext not in assets.IMG_EXT:
        ext = ".png"
    label = assets.normalize(n.get("assetLabel") or n.get("name") or base, n.get("assetType") or "")
    new_name = label + ext
    i = 2
    while os.path.isfile(os.path.join(MEDIA_DIR, new_name)) and os.path.basename(old) != new_name:
        new_name = "%s-%d%s" % (label, i, ext)
        i += 1
    dst = os.path.join(MEDIA_DIR, new_name)
    if os.path.abspath(old) != os.path.abspath(dst):
        shutil.copy2(old, dst)
    n["name"] = new_name
    n["assetLabel"] = label
    n["src"] = "/media/" + new_name
    for other in (d.get("nodes") or []):
        for r in (other.get("refs") or []):
            if r.get("id") == node_id:
                r["name"] = new_name
    save_board(d, bid)
    try:
        refresh_asset_refs(bid)
    except Exception:
        pass
    return {"ok": True, "name": new_name, "label": label, "src": n["src"]}


def _rename_gen_log(old, new):
    try:
        names = []
        if os.path.isfile(GEN_LOG):
            with open(GEN_LOG, "r", encoding="utf-8") as f:
                names = json.load(f) or []
        if old in names:
            names = [new if x == old else x for x in names]
            with open(GEN_LOG, "w", encoding="utf-8") as f:
                json.dump(names, f, ensure_ascii=False)
    except Exception:
        pass


def _board_text(bid):
    """画布上最长的一段文字，当剧本用（和前端「从画布读取剧本」一个口径）。"""
    d = load_board(bid)
    notes = [n for n in (d.get("nodes") or []) if n.get("type") == "note" and (n.get("text") or "").strip()]
    notes.sort(key=lambda n: len(n.get("text") or ""), reverse=True)
    return (notes[0].get("text") or "") if notes else ""


CLASS_LABEL = {"roles": "角色", "extras": "群演", "scenes": "场景", "props": "道具"}


def asset_roster(bid, text="", style="", use_model=True, kinds=None):
    """读剧本清点资产。kinds 给定时只关心这几类（用户点「场景」就只补场景）。"""
    text = (text or "").strip() or _board_text(bid)
    if not text.strip():
        raise ValueError("画布上没有剧本文字 —— 第一步先写或传一份，再回来清点资产")
    # 前端有时直接传中文标签（角色/场景），两种写法都认
    label2key = {v: k for k, v in CLASS_LABEL.items()}
    kinds = [label2key.get(k, k) for k in (kinds or [])]
    kinds = [k for k in kinds if k in CLASS_LABEL]
    one_sided = bool(kinds) and len(kinds) < 4
    want = ("角色、群演、场景、道具" if not kinds
            else "、".join(CLASS_LABEL[k] for k in kinds))
    # 本地规则永远跑：它一个都不会漏，但描述干巴。模型负责把描述写具体。
    rule = assets.roster_rules(text)
    data, engine, note, used = None, "rule", "", ""
    prov = _agent_provider() if use_model else None
    cur = board_assets(bid)
    have = [x["label"] for x in cur["items"] if x.get("label")]
    if prov:
        user = "剧本：\n" + text[:12000]
        if style.strip():
            user += "\n\n统一风格：" + style.strip()
        if have:
            user += ("\n\n画布上已经做好的资产（不要重复列；同一角色换视角、"
                     "同一场景换昼夜可以再列）：\n" + "、".join(have[:60]))
        if one_sided:
            user += ("\n\n这次只清点【" + want + "】：其他类可以留空数组，"
                     "但这一类要一个不漏，包括只出现一次的。")
        msgs = [{"role": "system", "content": assets.ROSTER_SYS},
                {"role": "user", "content": user}]
        # 读超时是常态（第一次没成，用户就得看干巴的规则结果），所以给它两次机会
        for attempt in range(2):
            try:
                raw = _chat(prov, msgs, timeout=90, max_tokens=6000)
                picked = _pick_json(raw)
                if isinstance(picked, dict) and any(
                        picked.get(k) for k in ("roles", "extras", "scenes", "props")):
                    data = picked
                    engine = "model"
                    used = prov.get("name") or "文本模型"
                    note = "由「%s」分析剧本" % used
                    break
                note = "模型这次没给出可解析的清单（可能是输出被截断），已用本地规则兜底"
            except Exception as e:
                note = ("模型分析没成功（%s），已用本地规则兜底" % str(e)[:80]) if attempt == 0 else ""
    if engine == "model":
        # 实测模型会漏配角（只给一个主角），所以和规则结果取并集：谁也不丢
        roster = assets.clean_roster(assets.merge_roster(rule, assets.clean_roster(data)))
        if not roster["scenes"]:
            roster["scenes"] = assets.clean_roster(rule)["scenes"]
    else:
        roster = assets.clean_roster(rule)
        note = note or "本地规则清点（没配文本模型也能用，细节靠你自己补）"
    if kinds:
        # 只留用户点的那几类：返回的清单和补图计划都收窄，别的类型不掺进来
        roster = {k: v for k, v in roster.items() if k in kinds}
        for k in CLASS_LABEL:
            roster.setdefault(k, [])
    plan = assets.build_plan(roster, [x["label"] for x in cur["items"]], style)
    if kinds:
        keep = set(CLASS_LABEL[k] for k in kinds)
        plan = [x for x in plan if x["type"] in keep]
    return {"roster": roster, "engine": engine, "note": note, "plan": plan,
            "model": used, "kinds": kinds,
            "counts": {k: len(v) for k, v in roster.items()},
            "existing": cur["stats"]}


def asset_plan_nodes(bid, roster, style="", only_missing=True):
    d = load_board(bid)
    cur = board_assets(bid)
    plan = assets.build_plan(roster, [x["label"] for x in cur["items"]], style)
    todo = [x for x in plan if (not only_missing) or (not x["exists"])]
    if not todo:
        return {"created": [], "plan": plan, "skipped": 0}
    nodes = d.get("nodes") or []
    # 图片固定占左区，视频在右区；两套坐标互不重叠（跟前端分区常量一致）
    notes = [n for n in nodes if isinstance(n, dict) and n.get("type") == "note"
             and not str(n.get("text") or "").strip().startswith("▍")]
    base_x = max([IMG_X] + [int(n.get("x") or 0) + int(n.get("w") or 300) + 80
                            for n in notes[:3]])
    top = min([int(n.get("y") or 90) for n in notes] or [90])
    stamp = int(time.time() * 1000)
    created = []
    for i, it in enumerate(todo):
        nid = "n%da%d" % (stamp, i)
        col, row = i % IMG_COLS, i // IMG_COLS
        # 显示名去掉「角色_/场景_/道具_」前缀，直接是人名/场景名/道具名；
        # assetLabel 仍保留前缀，类别归组和 @图N 引用照常工作。
        label = str(it.get("label") or "")
        short = re.sub(r"^(角色|群演|场景|道具)[_\-]", "", label) or label
        name = short if short.lower().endswith(".png") else short + ".png"
        node = {
            "id": nid, "type": "genimg",
            "x": base_x + col * (IMG_W + IMG_GX), "y": top + row * IMG_ROW_H,
            "w": IMG_W, "h": 400,
            "prompt": it["prompt"], "name": name,
            "assetLabel": it["label"], "assetType": it["type"],
            "ratio": it["ratio"], "quality": "1K",
            "refs": [], "status": "idle",
        }
        nodes.append(node)
        created.append({"id": nid, "label": it["label"], "type": it["type"],
                        "prompt": it["prompt"], "ratio": it["ratio"]})
    d["nodes"] = nodes
    save_board(d, bid)
    return {"created": created, "plan": plan, "skipped": len(plan) - len(todo)}


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        pass

    # ---------- 响应工具
    def _bytes(self, code, data, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        for c in getattr(self, "_ck", ()):
            self.send_header("Set-Cookie", c)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _json(self, code, obj):
        self._bytes(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8", {"Cache-Control": "no-store"})

    # ---------- 登录门（见 accounts.py）
    # 一个 keep-alive 连接上会跑好几个请求，cookie 必须每个请求清一次，
    # 否则上一个请求的 Set-Cookie 会跟着重复发出去。
    def _ck_reset(self):
        self._ck = []

    def _cookie(self, name):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return ""

    def _sid(self):
        return self._cookie(accounts_mod.SESSION_COOKIE)

    def _set_sess(self, sid, ttl):
        ck = "%s=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d" % (
            accounts_mod.SESSION_COOKIE, sid or "", ttl)
        self._ck.append(ck)

    def _client_ip(self):
        try:
            return str(self.client_address[0])
        except Exception:
            return ""

    def _state(self, sid=None):
        # 免费版没有账户与授权：直接告诉前端「没有门」，让它进画布
        if ACC is None:
            return {"enabled": False, "gate": None, "licensed": True, "license": None,
                    "trial": {}, "trial_ok": False, "has_account": False,
                    "logged_in": False, "user": None, "email": "", "hwid": "",
                    "today": time.strftime("%Y-%m-%d")}
        # 刚登录/刚登出时，新 cookie 还没回到浏览器，得显式把 sid 传进来，
        # 否则返回的 state 还是"上一个请求的身份"，前端会立刻又把登录页弹出来。
        return ACC.state(self._sid() if sid is None else sid, self._client_ip())

    def _gate(self, p):
        """挡住没登录的请求。返回 True = 已经回过话了，调用方直接 return。

        白名单只放三类：静态资源（不然登录页自己都加载不出来）、
        /api/auth/* 与 /api/license/*（登录门自己的接口）、以及根路径。
        其余一律 401，包括 /media/ 和 /download/ —— 素材是客户的，
        不能因为"文件名猜不到"就当它安全。
        """
        if ACC is None or not ACC.enabled():
            return False
        if not (p.startswith("/api/") or p.startswith("/media/") or p.startswith("/download/")):
            return False
        if p.startswith("/api/auth/") or p.startswith("/api/license/"):
            return False
        if ACC.session_user(self._sid()):
            return False
        st = self._state()
        self._json(401, {"error": "需要登录", "gate": st.get("gate") or "login"})
        return True

    def _auth_get(self, p):
        if p == "/api/auth/state":
            self._json(200, self._state())
            return True
        return False

    def _auth_post(self, p):
        if not p.startswith("/api/auth/"):
            return False
        if ACC is None:
            return False
        act = p[len("/api/auth/"):]
        if act not in ("activate", "trial", "setup", "login", "logout", "password", "reset"):
            return False
        body = self._rbody()
        if body is None:
            self._json(400, {"error": "请求体不是合法 JSON"})
            return True
        if act == "activate":
            ok, err = ACC.activate(body.get("code") or "", self._sid())
            self._json(200 if ok else 400,
                       {"ok": ok, "error": err} if not ok else {"ok": True, "state": self._state()})
            return True
        if act == "trial":
            ok, err = ACC.start_trial()
            self._json(200 if ok else 400,
                       {"ok": ok, "error": err} if not ok else {"ok": True, "state": self._state()})
            return True
        if act == "setup":
            # 没授权也没试用，就不许建账户 —— 否则"注册一个号"成了免费通行证
            st = self._state()
            if not (st["licensed"] or st["trial_ok"]):
                self._json(403, {"ok": False, "error": "请先激活或开始试用"})
                return True
            ok, err = ACC.setup(body.get("email"), body.get("password"), body.get("name"))
            if not ok:
                self._json(400, {"ok": False, "error": err})
                return True
            ok2, sid, err2 = ACC.login(body.get("email"), body.get("password"), True, self._client_ip())
            if not ok2:
                self._json(400, {"ok": False, "error": err2})
                return True
            self._set_sess(sid, accounts_mod.SESSION_LONG)
            self._json(200, {"ok": True, "state": self._state(sid)})
            return True
        if act == "login":
            ok, sid, err = ACC.login(body.get("email"), body.get("password"),
                                     bool(body.get("remember", True)), self._client_ip())
            if ok:
                self._set_sess(sid, accounts_mod.SESSION_LONG if body.get("remember", True)
                               else accounts_mod.SESSION_SHORT)
                self._json(200, {"ok": True, "state": self._state(sid)})
            else:
                self._json(401, {"ok": False, "error": err})
            return True
        if act == "reset":
            # 本机应急重设：只允许 127.0.0.1 / ::1，不让局域网别人顺手改密码。
            ip = self._client_ip()
            if ip not in ("127.0.0.1", "::1"):
                self._json(403, {"ok": False, "error": "只能在这台电脑上重置密码"})
                return True
            ok, err = ACC.reset_password(body.get("password"), ip)
            if not ok:
                self._json(400, {"ok": False, "error": err})
                return True
            # 重设后直接登进去，少一步用户困惑（错误计数已在 reset_password 里清掉）。
            ok2, sid, err2 = ACC.login(body.get("email"), body.get("password"), True, ip)
            if ok2:
                self._set_sess(sid, accounts_mod.SESSION_LONG)
                self._json(200, {"ok": True, "state": self._state(sid)})
            else:
                self._json(200, {"ok": True, "state": self._state("")})
            return True
        if act == "logout":
            ACC.logout(self._sid())
            self._set_sess("", 0)
            self._json(200, {"ok": True, "state": self._state("")})
            return True
        if act == "password":
            ok, err = ACC.change_password(body.get("old"), body.get("new"))
            if ok:
                self._set_sess("", 0)     # 改密后旧会话全废，要求重新登录
                self._json(200, {"ok": True, "state": self._state("")})
            else:
                self._json(400, {"ok": False, "error": err})
            return True
        return False

    def _rbody(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except Exception:
            return None

    def _sse(self, gen):
        """把生成器逐条推成 text/event-stream；每条 flush，前端能边收边显示。

        HTTP/1.1 下用 Connection: close 收尾，避免 chunked 编码在老浏览器/代理上卡住。
        生成器内部报错时发一条 error 事件，前端不会永远停在「正在输入」。
        """
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        if self.command == "HEAD":
            return

        def emit(obj):
            self.wfile.write(
                ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8"))
            self.wfile.flush()

        try:
            for ev in gen:
                emit(ev)
        except (BrokenPipeError, ConnectionResetError):
            return                      # 用户主动关掉对话，正常
        except Exception as e:
            try:
                emit({"t": "error", "error": str(e)[:300]})
            except Exception:
                pass

    def _drain(self, n):
        """把没读完的请求体吃掉再回话 —— 直接回 413 会让客户端还在传就被 RST，
        前端看到的是「连接被中止」而不是「文件太大」。"""
        got = 0
        while got < n:
            chunk = self.rfile.read(min(1 << 20, n - got))
            if not chunk:
                break
            got += len(chunk)
        return got

    def _file(self, path, ctype):
        with open(path, "rb") as f:
            self._bytes(200, f.read(), ctype,
                        {"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache"})

    def _serve_media(self, path, attachment=None):
        """支持 Range 的媒体分发（视频/音频才能拖动进度条）。"""
        if not os.path.isfile(path):
            return self._json(404, {"error": "not found"})
        size = os.path.getsize(path)
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        disp = None
        if attachment:
            ascii_name = re.sub(r"[^\x20-\x7e]", "_", attachment)
            disp = "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (
                ascii_name.replace('"', "_"), quote(attachment))
        rng = self.headers.get("Range")
        if attachment:
            rng = None                     # 下载请求一律整包，不切片

        extra = {"Accept-Ranges": "bytes"}
        if disp:
            extra["Content-Disposition"] = disp
            extra["Cache-Control"] = "no-store"
        else:
            extra["Cache-Control"] = "public, max-age=86400"

        if not rng:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size))
            for k, v in extra.items():
                self.send_header(k, v)
            self.end_headers()
            if self.command == "HEAD":
                return
            with open(path, "rb") as f:
                try:
                    while True:
                        chunk = f.read(1 << 20)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                except (ConnectionError, OSError):
                    pass          # 浏览器拖动进度条/关页面会主动断开，属正常，别刷堆栈
            return

        m = re.match(r"bytes=(\d*)-(\d*)", rng.strip())
        if not m:
            return self._json(416, {"error": "bad range"})
        start = int(m.group(1)) if m.group(1) else 0
        end = int(m.group(2)) if m.group(2) else size - 1
        end = min(end, size - 1)
        if start > end or start >= size:
            self.send_response(416)
            self.send_header("Content-Range", "bytes */%d" % size)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        length = end - start + 1
        self.send_response(206)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as f:
            f.seek(start)
            left = length
            try:
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except (ConnectionError, OSError):
                pass              # 同上：客户端中断不是错误

    def _export_zip(self, bid, board):
        """把画板 + 它引用到的素材打成一个 zip（素材不压缩，视频压不动还费 CPU）。"""
        names = []

        def add(v):
            if not isinstance(v, str):
                return
            v = v.strip()
            if not v:
                return
            if v.startswith("/media/"):
                nm = os.path.basename(unquote(v[len("/media/"):]))
            elif "/media/" in v and re.match(r"^https?://", v):
                nm = os.path.basename(unquote(v.split("/media/")[-1]))
            else:
                return
            if nm and nm not in names:
                names.append(nm)

        # 按结构取，别用正则扫 JSON——文件名里有空格，正则会截断
        for nd in board.get("nodes") or []:
            if not isinstance(nd, dict):
                continue
            add(nd.get("src"))
            for rf in (nd.get("refs") or []):
                if isinstance(rf, dict):
                    add(rf.get("src"))
        title = board_name(bid)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        fn = "%s_%s.zip" % (re.sub(r'[\\/:*?"<>|]+', "_", title)[:30], stamp)
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
        try:
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as z:
                meta = dict(board)
                meta["name"] = title
                z.writestr("画板.json", json.dumps(meta, ensure_ascii=False, indent=1))
                saved = 0
                for nm in names:
                    p = find_media(nm)
                    if p:
                        z.write(p, "素材/" + nm)
                        saved += 1
                z.writestr("说明.txt", (
                    "无限画布 · 备份包\n"
                    "画板：%s\n"
                    "导出时间：%s\n"
                    "素材：%d 个（只含这块画板用到的）\n\n"
                    "恢复方法：在画布里点左上角「画板 → 导入备份」，选择这个 zip，\n"
                    "会新建一块画板并把素材放回 media/，原有画板不会被覆盖。\n"
                ) % (title, time.strftime("%Y-%m-%d %H:%M"), saved))
            tmp.close()
            size = os.path.getsize(tmp.name)
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition",
                             "attachment; filename=\"canvas.zip\"; filename*=UTF-8''%s" % quote(fn))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with open(tmp.name, "rb") as f:
                while True:
                    chunk = f.read(1 << 20)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        finally:
            try:
                os.remove(tmp.name)
            except Exception:
                pass

    def _index_page(self):
        """按实例身份给页面标题打标记，启动器据此区分开发版/发布版窗口。"""
        fp = os.path.join(HERE, "index.html")
        try:
            with open(fp, encoding="utf-8") as f:
                html = f.read()
            # 发布版窗口标题保持干净；开发版带「开发版」字样，避免两个版本
            # 的 --app 窗口互相被当成同一个（抢前台 / 开错窗口）。
            label = "酷联画布免费版" if FREE else (
                "酷联画布" if (ACC and ACC.enabled()) else "酷联画布 · 开发版")
            html = re.sub(r"<title>.*?</title>", "<title>%s</title>" % label,
                          html, count=1, flags=re.S)
            return self._bytes(200, html.encode("utf-8"), "text/html; charset=utf-8")
        except Exception:
            return self._file(fp, "text/html; charset=utf-8")

    # ---------- GET
    def do_GET(self):
        u = urlparse(self.path)
        p = unquote(u.path)
        q = parse_qs(u.query)

        self._ck_reset()
        # 免费版：自动成片 / 复刻 / Agent / WorkBuddy 的接口一律 404
        if free_blocked(p):
            return self._json(404, {"error": "免费版不提供该功能", "free": True})
        # 启动器身份校验：必须在登录门之前，否则带 --auth 的实例拿不到身份
        if p == "/api/identity":
            try:
                port = self.server.server_address[1]
            except Exception:
                port = 0
            self._json(200, {"root": HERE, "data": DATA_DIR,
                             "auth": bool(ACC and ACC.enabled()), "port": port})
            return
        # 首次配置引导的状态（免费版）
        if p == "/api/free/state":
            return self._json(200, free_state())
        # 配置备份下载（免费版维护用）：文件名带日期，浏览器直接另存为
        if p == "/api/free/export":
            try:
                raw = json.dumps(free_export(), ensure_ascii=False, indent=2).encode("utf-8")
            except Exception as e:
                return self._json(500, {"error": "导出失败：%s" % e})
            name = "酷联画布免费版-配置备份-%s.json" % time.strftime("%Y%m%d")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Content-Disposition",
                             "attachment; filename*=UTF-8''" + quote(name))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return self.wfile.write(raw)
        if self._gate(p):
            return
        if self._auth_get(p):
            return

        if p == "/" or p == "/index.html":
            return self._index_page()
        if p == "/app.css":
            return self._file(os.path.join(HERE, "app.css"), "text/css; charset=utf-8")
        if p == "/app.js":
            return self._file(os.path.join(HERE, "app.js"), "application/javascript; charset=utf-8")
        # 提示词优化的规则引擎（独立文件，方便往里加新的优化方式）
        if p == "/prompt-opt.js":
            return self._file(os.path.join(HERE, "prompt-opt.js"), "application/javascript; charset=utf-8")
        # 免费版：界面收口样式 + 首次配置向导（同样按文件托管，不走目录遍历）
        if p == "/free.css":
            return self._file(os.path.join(HERE, "free.css"), "text/css; charset=utf-8")
        if p == "/free-setup.js":
            return self._file(os.path.join(HERE, "free-setup.js"), "application/javascript; charset=utf-8")
        # 网页图标：不给就会退回浏览器的默认「地球经纬网」，
        # 而 --app 窗口的标题栏和任务栏图标取的就是 favicon
        if p == "/favicon.ico":
            f = os.path.join(HERE, "favicon.ico")
            if os.path.exists(f):
                return self._file(f, "image/x-icon")
            return self._bytes(204, b"", "image/x-icon")
        if p == "/logo.svg":
            f = os.path.join(HERE, "logo.svg")
            if os.path.exists(f):
                return self._file(f, "image/svg+xml; charset=utf-8")
            return self._bytes(404, b"", "text/plain")

        if p.startswith("/media/"):
            name = os.path.basename(p[len("/media/"):])
            return self._serve_media(os.path.join(MEDIA_DIR, name))

        # 附件下载：浏览器另存为，而不是直接播放
        if p.startswith("/download/"):
            name = os.path.basename(p[len("/download/"):])
            path = find_media(name)
            if not path:
                return self._json(404, {"error": "文件不存在"})
            # 下载名默认是真实文件名；带 as= 时按节点名导出，扩展名保持原文件的
            want = os.path.basename((q.get("as") or [""])[0].replace("\\", "/"))
            want = "".join(c for c in want if c not in chr(13) + chr(10) + chr(9) + chr(34) + chr(60) + chr(62) + "|:*?")
            want = want.strip(" .")
            ext = os.path.splitext(name)[1]
            if want and not os.path.splitext(want)[1]:
                want += ext
            want = want[:120]
            return self._serve_media(path, attachment=(want or name))

        # 质检抽帧图：只允许读 media/.qa 下的 jpg，别的一律拒绝
        if p == "/api/qa/frame":
            rel = (q.get("p") or [""])[0].replace("\\", "/").strip()
            base = os.path.basename(rel)
            if not base.lower().endswith((".jpg", ".jpeg", ".png")) or ".." in rel:
                return self._json(400, {"error": "帧名不合法"})
            _rel = rel[4:] if rel.startswith(".qa/") else rel
            p1 = os.path.normpath(os.path.join(MEDIA_DIR, ".qa", _rel))
            root = os.path.normpath(os.path.join(MEDIA_DIR, ".qa"))
            if not p1.startswith(root + os.sep) or not os.path.isfile(p1):
                # 兼容老数据：frames 里只有文件名时，在 .qa 下按文件名找一次
                hit = ""
                for dirpath, _dirs, files in os.walk(root):
                    if base in files:
                        hit = os.path.join(dirpath, base)
                        break
                if not hit:
                    return self._json(404, {"error": "找不到这张帧"})
                p1 = hit
            return self._serve_media(p1)

        # 生成报告：出片 + 质检结论汇总（不合格的才进 bad）
        if p == "/api/qa/report":
            bid = (q.get("b") or [""])[0] or (_read_index().get("active") or "")
            if not bid_ok(bid):
                return self._json(400, {"error": "画板 id 不对"})
            try:
                return self._json(200, qa_report(bid))
            except Exception as e:
                return self._json(500, {"error": "报告生成失败：%s" % str(e)[:120]})

        # 参考图槽位映射：RM/CJ/DJ 槽位 → 文件 → 校验状态
        if p == "/api/refmap":
            bid = (q.get("b") or [""])[0] or (_read_index().get("active") or "")
            if not bid_ok(bid):
                return self._json(400, {"error": "画板 id 不对"})
            try:
                return self._json(200, {"refmap": refmap_of(bid)})
            except Exception as e:
                return self._json(500, {"error": "映射表读不出来：%s" % str(e)[:120]})

        if p == "/api/board":
            bid = (q.get("b") or [""])[0]
            # 地址里那块画板要是已经被删了，就退回当前画板。
            # 否则页面会拿到一块「不存在的画板」= 空白画布，用户还以为内容丢了。
            if not (bid_ok(bid) and os.path.isfile(board_path(bid))):
                bid = _read_index().get("active") or "b_default"
            b = load_board(bid)
            try:
                repair_board(b)
            except Exception:
                pass
            # 节点引用断了（改名 / 落盘名不一致）就按提示词把真实文件找回来，
            # 否则素材库看得见、画布却一直空白
            try:
                repair_missing_images(bid if bid_ok(bid) else (_read_index().get("active") or ""), b)
            except Exception:
                pass
            b["id"] = bid if bid_ok(bid) else (_read_index().get("active") or "b_default")
            b["name"] = board_name(b["id"])
            # 队列跑出来的结果以 jobs.json 为准，读画板时合进来
            try:
                jobs_apply(b, b["id"])
            except Exception:
                pass
            # WorkBuddy 派单的结果也一样：不合并的话卡片会一直停在「生成中」
            try:
                wb_apply(b, b["id"])
            except Exception:
                pass
            return self._json(200, b)

        # 画板清单
        if p == "/api/boards":
            boards, active = list_boards()
            return self._json(200, {"boards": boards, "active": active,
                                    "media_dir": MEDIA_DIR})

        # Agent 对话历史列表（GET 便于排查；界面走 POST 那个统一入口）
        if p == "/api/chat/sessions":
            bid = (q.get("b") or [""])[0]
            bid = bid if bid_ok(bid) else (_read_index().get("active") or "")
            return self._json(200, chat_store.list_sessions(bid))

        # 画板历史版本（存盘前的旧内容，用来回滚）
        if p == "/api/board/hist":
            bid = (q.get("b") or [""])[0]
            bid = bid if bid_ok(bid) else (_read_index().get("active") or "b_default")
            return self._json(200, {"id": bid, "versions": board_history(bid)})

        # 「设置 → 接口」读取当前配置（Key 只回掩码）
        if p == "/api/settings":
            return self._json(200, settings_public())

        # 多模型接口：三类清单（Key 只回掩码）
        if p == "/api/providers":
            return self._json(200, providers_public())

        # 镜头分级的调度策略：哪级走哪条线、关键镜出几版、尾帧怎么接
        if p == "/api/tiers":
            return self._json(200, tiers_public())

        # 导出备份：画板 json + 它用到的素材，打成一个 zip
        if p == "/api/export":
            bid = (q.get("b") or [""])[0]
            b = load_board(bid)
            bid = bid if bid_ok(bid) else (_read_index().get("active") or "b_default")
            return self._export_zip(bid, b)


        # 素材库「有没有新文件」的轻量探针：只数文件和最新改动时间，不算时长
        if p == "/api/library/stat":
            n = 0
            newest = 0
            try:
                for e in os.scandir(MEDIA_DIR):
                    if not e.is_file():
                        continue
                    n += 1
                    try:
                        m = int(e.stat().st_mtime)
                    except OSError:
                        m = 0
                    if m > newest:
                        newest = m
            except OSError:
                pass
            return self._json(200, {"n": n, "newest": newest})

        if p == "/api/library":
            items = []
            try:
                names = os.listdir(MEDIA_DIR)
            except OSError:
                names = []
            for nm in names:
                m = media_meta(nm)
                if m:
                    items.append(m)
            # 「生成历史」判定：生成时记过账的 + 画板上生成节点正在用的
            gen_names = set()
            try:
                if os.path.isfile(GEN_LOG):
                    with open(GEN_LOG, "r", encoding="utf-8") as f:
                        gen_names |= set(json.load(f) or [])
            except Exception:
                pass
            try:
                for nd in (load_board().get("nodes") or []):
                    if nd.get("type") in ("gen", "genimg") and nd.get("src"):
                        gen_names.add(os.path.basename(unquote(str(nd["src"]))))
            except Exception:
                pass
            for it in items:
                # 生成的都记过账；历史遗留的视频按命名规律补判（上传的素材基本是图片）
                if it["name"] in gen_names or (it["type"] == "video" and GEN_NAME_RE.search(it["name"])):
                    it["gen"] = True
            items.sort(key=lambda x: (-x["mtime"], x["name"]))
            counts = {"all": len(items), "image": 0, "video": 0, "audio": 0}
            for it in items:
                counts[it["type"]] = counts.get(it["type"], 0) + 1
            return self._json(200, {"items": items, "counts": counts})

        if p == "/api/config":
            return self._json(200, {
                "model": CFG["H3_MODEL"],
                "has_key": bool(CFG["H3_API_KEY"]),
                "media_dir": MEDIA_DIR,
                "media_count": len(os.listdir(MEDIA_DIR)) if os.path.isdir(MEDIA_DIR) else 0,
                "boards_dir": BOARDS_DIR,
            })

        if p == "/api/autorun/progress":
            rid = (q.get("run_id") or [""])[0]
            prog = autorun_progress(rid)
            if not prog:
                return self._json(404, {"error": "进度不存在或已过期"})
            return self._json(200, prog)

        # ---- 视频复刻：分析进度 / 已存镜头表 ----
        if p == "/api/rc/status":
            rid = (q.get("run_id") or [""])[0]
            prog = rcmod.job_status(rid)
            if not prog:
                # 分析任务台账进程重启会丢；若是成片排产的 run_id，回落到 autorun 台账
                prog = autorun_progress(rid)
            if not prog:
                return self._json(404, {"error": "进度不存在或已过期"})
            return self._json(200, prog)

        if p == "/api/rc/plan":
            ref = (q.get("ref") or [""])[0]
            got = rcmod.get_analysis(ref)
            if not got:
                return self._json(404, {"error": "还没有镜头表"})
            return self._json(200, got)

        if p == "/api/task":
            tid = (q.get("id") or [""])[0]
            if not tid:
                return self._json(400, {"error": "missing id"})
            res = poll_task_once(tid, (q.get("name") or [""])[0])
            code = int(res.pop("code", 0) or 200)
            return self._json(code, res)

        # 质检汇总：一次过闸率 / 平均返工次数 / 分维度均分
        if p == "/api/qa/summary":
            bid = (q.get("b") or [""])[0] or (_read_index().get("active") or "")
            if not bid_ok(bid):
                return self._json(400, {"error": "画板 id 不对"})
            try:
                return self._json(200, qa_summary(bid))
            except Exception as e:
                return self._json(500, {"error": "汇总不出来：%s" % e})

        # 队列状态：前端每隔几秒拉一次，用来画进度和回填节点
        if p == "/api/plan":
            bid = (q.get("b") or [""])[0] or (_read_index().get("active") or "")
            if not bid_ok(bid):
                return self._json(400, {"error": "画板 id 不对"})
            try:
                force = (q.get("force") or ["0"])[0].lower() in ("1", "true", "yes")
                return self._json(200, plan_board(bid, force=force))
            except Exception as e:
                return self._json(500, {"error": "算不出来：%s" % e})

        # 资产清单：画布上所有图片节点 + 命名合规审计
        if p == "/api/assets":
            bid = (q.get("b") or [""])[0] or (_read_index().get("active") or "")
            if not bid_ok(bid):
                return self._json(400, {"error": "画板 id 不对"})
            try:
                return self._json(200, board_assets(bid))
            except Exception as e:
                return self._json(500, {"error": "读不出资产：%s" % e})

        # WorkBuddy 接入：设置 + 队列概览（桥接脚本也用这个看还有没有活）
        if p == "/api/aw/profile":
            bid = (q.get("b") or [""])[0] or (_read_index().get("active") or "")
            return self._json(200, {"profile": aw_profile_load(bid) if bid_ok(bid) else None})

        if p == "/api/wb":
            cfg = wb_settings()
            j = wb_jobs(bid=(q.get("b") or [""])[0])
            return self._json(200, {"settings": cfg,
                                    # 画布自己能不能出图：能就别让人干等队列
                                    "imageReady": _pick_provider("image") is not None,
                                    "counts": j["counts"],
                                    "queue": j["items"][:20]})

        if p == "/api/wb/jobs":
            return self._json(200, wb_jobs(status=(q.get("status") or [""])[0],
                                           bid=(q.get("b") or [""])[0]))

        # Agent 面板轮询 WorkBuddy 对答：GET /api/wb/chat?b=xxx&status=done,pending
        if p == "/api/wb/chat":
            return self._json(200, wchat_list(bid=(q.get("b") or [""])[0],
                                              status=(q.get("status") or [""])[0]))

        if p == "/api/jobs":
            if not SCHED:
                return self._json(200, {"jobs": [], "stats": {}, "queue": False})
            bid = (q.get("b") or [""])[0] or (_read_index().get("active") or "")
            _jobs = SCHED.list(bid, limit=200)
            _by_kind, _by_status = {}, {}
            for _j in _jobs:
                _k = _j.get("kind") or "video"
                _s = _j.get("status") or ""
                _by_kind[_k] = _by_kind.get(_k, 0) + 1
                _by_status[_s] = _by_status.get(_s, 0) + 1
            _st = SCHED.stats(bid)
            _st["byKind"] = _by_kind
            _st["byStatus"] = _by_status
            return self._json(200, {
                "jobs": _jobs,
                "stats": _st,
                "queue": True,
                "concurrency": SCHED.concurrency,
                "mode": SCHED.mode,
                "hold": SCHED.hold,
                "hold_reason": SCHED.hold_reason,
            })

        if p == "/api/generated":
            name = os.path.basename((q.get("name") or [""])[0])
            return self._serve_media(os.path.join(GEN_OUT, name))

        return self._json(404, {"error": "not found"})

    def do_HEAD(self):
        return self.do_GET()

    # ---------- POST
    def do_POST(self):
        u = urlparse(self.path)
        p = unquote(u.path)
        q = parse_qs(u.query)

        self._ck_reset()
        # 免费版：自动成片 / 复刻 / Agent / WorkBuddy 的接口一律 404
        if free_blocked(p):
            return self._json(404, {"error": "免费版不提供该功能", "free": True})
        if self._gate(p):
            return
        if self._auth_post(p):
            return

        length = int(self.headers.get("Content-Length") or 0)

        # 首次引导：记下「弹过 / 配好了」，下次开机不再挡路
        if p == "/api/free/seen":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                body = {}
            return self._json(200, {"ok": True,
                                    "state": free_mark_seen(bool((body or {}).get("configured")))})

        # 配置备份恢复 / 清空数据（免费版维护）
        if p == "/api/free/import":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "备份文件不是合法 JSON"})
            try:
                return self._json(200, {"ok": True, "state": free_import(body)})
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except Exception as e:
                return self._json(500, {"error": "导入失败：%s" % e})

        if p == "/api/free/reset":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                body = {}
            if not (body or {}).get("confirm"):
                return self._json(400, {"error": "清空配置要显式确认（confirm=true）"})
            try:
                r = free_reset()
            except Exception as e:
                return self._json(500, {"error": "清空失败：%s" % e})
            return self._json(200, r)

        # 「设置 → 接口」保存配置
        if p == "/api/settings":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            if not isinstance(body, dict):
                return self._json(400, {"error": "请求体格式不对"})
            # 传空 key 表示「不改」，传 null 表示「清空」
            patch = {}
            for k in ("H3_BASE_URL", "H3_MODEL"):
                if isinstance(body.get(k), str):
                    patch[k] = body[k]
            if "H3_API_KEY" in body:
                v = body.get("H3_API_KEY")
                if v is None:
                    patch["H3_API_KEY"] = ""
                elif isinstance(v, str) and v.strip() and "•" not in v:
                    patch["H3_API_KEY"] = v
            try:
                save_settings(patch)
            except Exception as e:
                return self._json(500, {"error": "写入失败: %s" % e})
            return self._json(200, settings_public())

        # Agent 对话历史：列表 / 取全文 / 存 / 删 / 改名（op 决定），按画板隔离
        if p == "/api/chat/sessions":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            if not isinstance(body, dict):
                return self._json(400, {"error": "请求体格式不对"})
            bid = body.get("b") or (_read_index().get("active") or "")
            try:
                return self._json(200, chat_store.handle(bid, body))
            except Exception as e:
                return self._json(500, {"error": "会话存储失败：%s" % e})

        # 多模型接口：保存 / 删除 / 启停 / 设默认 / 排序 / 测试
        if p == "/api/providers":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            try:
                return self._json(200, providers_action(body if isinstance(body, dict) else {}))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except Exception as e:
                return self._json(500, {"error": "操作失败：%s" % e})

        # 镜头分级的调度策略
        if p == "/api/tiers":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            if not isinstance(body, dict):
                return self._json(400, {"error": "请求体格式不对"})
            try:
                return self._json(200, tiers_save(body))
            except Exception as e:
                return self._json(500, {"error": "保存失败：%s" % e})

        # 镜头质检：POST /api/qa {b, id, model_id?} —— 抽三帧交给视觉模型打分，写回节点
        # 一键补拍：只重排不合格/未自检的镜头
        if p == "/api/qa/retake":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                body = {}
            bid = str((body or {}).get("b") or (_read_index().get("active") or "")).strip()
            if not bid_ok(bid) or not board_exists(bid):
                return self._json(400, {"error": "画板 id 不对"})
            ids = body.get("ids")
            ids = [str(x) for x in ids] if isinstance(ids, list) else None
            try:
                return self._json(200, qa_retake(bid, ids))
            except Exception as e:
                return self._json(500, {"error": "补拍排产失败：%s" % str(e)[:120]})

        if p == "/api/qa":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            if not isinstance(body, dict):
                return self._json(400, {"error": "请求体格式不对"})
            bid = str(body.get("b") or (_read_index().get("active") or "")).strip()
            nid = str(body.get("id") or "").strip()
            if not bid_ok(bid):
                return self._json(400, {"error": "画板 id 不对"})
            if not nid:
                return self._json(400, {"error": "没说要检哪个节点（id 为空）"})
            try:
                r = qa_apply(bid, nid, use_model=str(body.get("model_id") or ""))
            except Exception as e:
                return self._json(500, {"error": "质检失败：%s" % str(e)[:200]})
            return self._json(200 if r.get("ok") else 400, r)

        # 右侧对话窗口：POST /api/chat {messages:[...], context:"画布摘要"}
        # 画布智能体：多步执行（工具调用 → 结果 → 继续）
        if p in ("/api/agent/run", "/api/agent/act"):
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            body = body if isinstance(body, dict) else {}
            try:
                if p == "/api/agent/act":
                    name = str(body.get("name") or "").strip()
                    bid = str(body.get("b") or (_read_index().get("active") or "")).strip()
                    bid = bid if bid_ok(bid) else ""
                    res = _agent_exec(name, body.get("args") or {}, bid, confirmed=True)
                    return self._json(200, {"ok": True, "result": res})
                return self._json(200, agent_reply(body))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except Exception as e:
                return self._json(500, {"error": "执行失败：%s" % str(e)[:200]})

        if p == "/api/chat":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            try:
                return self._json(200, chat_reply(body if isinstance(body, dict) else {}))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except Exception as e:
                return self._json(500, {"error": "对话失败：%s" % str(e)[:200]})

        # 流式对话 / 技能卡：SSE 事件 'r'=思考链 'c'=正文 'done'=结束 'error'=失败。
        # 未开 cfg.stream 的线路在生成器内部一次性回 done，前端协议完全一致。
        if p in ("/api/agent/stream", "/api/chat/skill/stream"):
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            body = body if isinstance(body, dict) else {}
            gen = (agent_stream_reply(body) if p == "/api/agent/stream"
                   else chat_skill_stream_reply(body))
            return self._sse(gen)

        # 右侧技能卡：真技能（拆镜走完整流水线，其余带画布上下文即时回）
        if p == "/api/chat/skill":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            try:
                return self._json(200, chat_skill_reply(body if isinstance(body, dict) else {}))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except Exception as e:
                return self._json(500, {"error": "技能执行失败：%s" % str(e)[:200]})

        # r4：把存量老节点（只有六段串、没有 core/segments）重渲染到当前契约。
        # r5：rerender:true 时连「已有 core」的新节点也重渲染（吃到 r5 风格句）。
        # 默认 dry_run，只统计不写盘；显式 apply:true 才落盘（save_board 自带备份）。
        if p == "/api/board/migrate":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            if not isinstance(body, dict):
                body = {}
            try:
                return self._json(200, migrate_legacy_nodes(
                    str(body.get("b") or "").strip(),
                    dry_run=not bool(body.get("apply")),
                    rerender=bool(body.get("rerender"))))
            except Exception as e:
                return self._json(500, {"error": "迁移失败：%s" % str(e)[:160]})

        # ---------------- 资产：清点 / 建节点 / 改名 / 从素材库收编
        if p in ("/api/assets/roster", "/api/assets/plan", "/api/assets/rename",
                 "/api/assets/adopt", "/api/assets/relink"):
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            if not isinstance(body, dict):
                return self._json(400, {"error": "请求体格式不对"})
            bid = str(body.get("b") or (_read_index().get("active") or "")).strip()
            if not bid_ok(bid):
                return self._json(400, {"error": "画板 id 不对"})
            try:
                if p == "/api/assets/relink":
                    # 补挂 / 纠正参考图：已有 refs 的镜头也会被规整，场景图回到第 1 张
                    return self._json(200, {"linked": auto_link_assets(bid, fix=True)})
                if p == "/api/assets/roster":
                    kk = body.get("kinds")
                    if isinstance(kk, str):
                        kk = [x.strip() for x in kk.split(",") if x.strip()]
                    if not isinstance(kk, list):
                        kk = None
                    return self._json(200, asset_roster(
                        bid, str(body.get("text") or ""), str(body.get("style") or ""),
                        bool(body.get("use_model", True)), kk))
                if p == "/api/assets/plan":
                    roster = body.get("roster") if isinstance(body.get("roster"), dict) else {}
                    if not any(roster.get(k) for k in ("roles", "extras", "scenes", "props")):
                        return self._json(400, {"error": "清单是空的，先点「按剧本清点」"})
                    return self._json(200, asset_plan_nodes(
                        bid, roster, str(body.get("style") or ""),
                        bool(body.get("only_missing", True))))
                if p == "/api/assets/adopt":
                    return self._json(200, asset_adopt(bid, str(body.get("id") or "")))
                return self._json(200, asset_rename(
                    bid, str(body.get("id") or ""), str(body.get("name") or "")))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except Exception as e:
                return self._json(500, {"error": "资产操作失败：%s" % str(e)[:160]})

        # ---------------- 自动成片档案：做到哪一步存哪一步
        if p == "/api/aw/profile":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            bid = str((body or {}).get("b") or (_read_index().get("active") or "")).strip()
            if not bid_ok(bid):
                return self._json(400, {"error": "画板 id 不对"})
            try:
                return self._json(200, {"ok": True, "profile": aw_profile_save(bid, body)})
            except Exception as e:
                return self._json(500, {"error": "档案存不进去：%s" % str(e)[:120]})

        # ---------------- WorkBuddy 接入
        if p == "/api/wb":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            try:
                cfg = wb_save(body if isinstance(body, dict) else {})
                return self._json(200, {"ok": True, "settings": cfg})
            except Exception as e:
                return self._json(500, {"error": "保存失败：%s" % e})

        if p == "/api/wb/enqueue":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            bid = str((body or {}).get("b") or (_read_index().get("active") or "")).strip()
            if not bid_ok(bid):
                return self._json(400, {"error": "画板 id 不对"})
            ids = [str(x) for x in ((body or {}).get("ids") or []) if x]
            if not ids:
                return self._json(400, {"error": "没说是哪几个节点"})
            try:
                return self._json(200, wb_enqueue(bid, ids))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except Exception as e:
                return self._json(500, {"error": "排队失败：%s" % str(e)[:160]})

        # WorkBuddy 取单：POST /api/wb/claim {limit:3} —— 领走的任务标成「生成中」
        if p == "/api/wb/claim":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                body = {}
            try:
                return self._json(200, wb_claim((body or {}).get("limit") or 3))
            except Exception as e:
                return self._json(500, {"error": "取单失败：%s" % str(e)[:160]})

        # 失败的资产图再来一次：POST /api/wb/retry {b, nodes:[id], drop:false}
        if p == "/api/wb/retry":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                body = {}
            try:
                return self._json(200, wb_retry(str((body or {}).get("b") or ""),
                                               (body or {}).get("nodes") or [],
                                               bool((body or {}).get("drop"))))
            except Exception as e:
                return self._json(500, {"error": "重试失败：%s" % str(e)[:160]})

        # 手动触发一次「超时兜底」：POST /api/wb/tick（界面上的「立刻兜底」／测试用）
        if p == "/api/wb/tick":
            try:
                n = wb_autopilot_tick()
            except Exception as e:
                return self._json(500, {"error": str(e)[:120]})
            return self._json(200, {"moved": n,
                                    "counts": _wb_counts(_wb_load()["items"])})

        # WorkBuddy 撤销排队：POST /api/wb/cancel {ids:[...]}
        if p == "/api/wb/cancel":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                body = {}
            return self._json(200, wb_cancel((body or {}).get("ids") or []))

        # WorkBuddy 交片：POST /api/wb/result?job=xx&name=角色_林小满.png  body=图片字节
        if p == "/api/wb/result":
            if length <= 0:
                return self._json(400, {"error": "空文件"})
            if length > MAX_UPLOAD:
                self._drain(length)
                return self._json(413, {"error": "文件超过 512MB"})
            job = (q.get("job") or [""])[0]
            raw = b""
            while len(raw) < length:
                chunk = self.rfile.read(min(1 << 20, length - len(raw)))
                if not chunk:
                    break
                raw += chunk
            try:
                return self._json(200, wb_result(job, raw, (q.get("name") or [""])[0]))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except Exception as e:
                return self._json(500, {"error": "回传失败：%s" % str(e)[:160]})

        if p == "/api/wb/fail":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            try:
                return self._json(200, wb_fail(str((body or {}).get("job") or ""),
                                               str((body or {}).get("error") or "")))
            except ValueError as e:
                return self._json(400, {"error": str(e)})

        # ---- Agent「WorkBuddy」智能体：对话指令队列 ----
        # 发指令：POST /api/wb/chat/send {b, messages:[{role,content}], context, images}
        if p == "/api/wb/chat/send":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            body = body if isinstance(body, dict) else {}
            bid = str(body.get("b") or (_read_index().get("active") or "")).strip()
            if not bid_ok(bid):
                return self._json(400, {"error": "画板 id 不对"})
            try:
                return self._json(200, wchat_send(bid, body.get("messages"),
                                                  body.get("context"), body.get("images")))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except Exception as e:
                return self._json(500, {"error": "登记失败：%s" % str(e)[:160]})

        # 取指令：POST /api/wb/chat/claim {limit:3}
        if p == "/api/wb/chat/claim":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                body = {}
            try:
                return self._json(200, wchat_claim((body or {}).get("limit") or 3))
            except Exception as e:
                return self._json(500, {"error": "取指令失败：%s" % str(e)[:160]})

        # 回答复：POST /api/wb/chat/reply {id, text, error}
        if p == "/api/wb/chat/reply":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            try:
                return self._json(200, wchat_reply(str((body or {}).get("id") or ""),
                                                   str((body or {}).get("text") or ""),
                                                   str((body or {}).get("error") or "")))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except Exception as e:
                return self._json(500, {"error": "回写失败：%s" % str(e)[:160]})

        # 剧本文件直传：POST /api/script?name=剧本.docx  body=文件字节
        # 只读文字，不落盘 —— 拆完镜正文会写进画布上的文字节点，母版文件不用留副本
        if p == "/api/script":
            if length <= 0:
                return self._json(400, {"error": "空文件"})
            if length > MAX_SCRIPT:
                self._drain(length)
                return self._json(413, {"error": "剧本文件超过 16MB，先精简一下再传"})
            raw_name = (q.get("name") or ["剧本.txt"])[0]
            raw = b""
            while len(raw) < length:          # 一次 read 不保证读满，按 1MB 补
                chunk = self.rfile.read(min(1 << 20, length - len(raw)))
                if not chunk:
                    break
                raw += chunk
            try:
                return self._json(200, scriptio.extract(raw, raw_name))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except Exception as e:
                return self._json(500, {"error": "读取失败：%s" % str(e)[:160]})

        # 原文件直传：POST /api/upload?name=文件名   body=文件字节
        if p == "/api/upload":
            if length <= 0:
                return self._json(400, {"error": "空文件"})
            if length > MAX_UPLOAD:
                self._drain(length)
                return self._json(413, {"error": "文件超过 512MB"})
            os.makedirs(MEDIA_DIR, exist_ok=True)
            raw_name = (q.get("name") or ["file"])[0]
            label = ""
            if (q.get("dup") or [""])[0] == "1":
                # 用户确认「还是要传」：加个 (2)(3) 后缀，别和已有的混在一起
                stem, _ = norm_base(raw_name)
                label = next_label(stem)
            name = safe_name(raw_name, label)
            dest = os.path.join(MEDIA_DIR, name)
            got = 0
            with open(dest, "wb") as f:
                while got < length:
                    chunk = self.rfile.read(min(1 << 20, length - got))
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
            ctype = mimetypes.guess_type(dest)[0] or "application/octet-stream"
            return self._json(200, {
                "name": name, "url": "/media/" + name, "size": got, "type": ctype,
                "label": label
            })

        # 上传前查重：前端传文件指纹，服务端看素材库里有没有一样的
        if p == "/api/check":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "bad json"})
            fpm = _fp_map()
            dups = []
            for it in (body.get("items") or []):
                fp = str((it or {}).get("fp") or "").strip().lower()
                if not fp:
                    continue
                nm = fpm.get(fp)
                if not nm:
                    continue
                m = media_meta(nm)
                if not m:
                    continue
                dups.append({"key": (it or {}).get("key"), "name": (it or {}).get("name"),
                             "size": (it or {}).get("size"), "match": m})
            return self._json(200, {"dups": dups})

        # 重建参考图槽位映射（新加/删资产后调用）
        if p == "/api/refmap":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                body = {}
            bid = str((body or {}).get("b") or (_read_index().get("active") or "")).strip()
            if not bid_ok(bid) or not board_exists(bid):
                return self._json(400, {"error": "画板 id 不对"})
            try:
                return self._json(200, {"refmap": build_refmap(bid)})
            except Exception as e:
                return self._json(500, {"error": "映射表重建失败：%s" % str(e)[:120]})

        # 重排整块画板：按当前分区常量重算坐标，解决老画板卡片叠压
        if p == "/api/board/relayout":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                body = {}
            bid = str((body or {}).get("b") or (_read_index().get("active") or "")).strip()
            if not bid_ok(bid) or not board_exists(bid):
                return self._json(400, {"error": "画板 id 不对"})
            try:
                return self._json(200, relayout_board(bid))
            except Exception as e:
                return self._json(500, {"error": "重排失败：%s" % str(e)[:120]})

        # 画板存盘
        # 素材库：批量删除 / 改名（同时把画板与任务里的引用改掉，避免断链）
        if p in ("/api/library/delete", "/api/library/rename"):
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                body = {}
            names = body.get("names")
            names = [os.path.basename(str(x)) for x in names] if isinstance(names, list) else []
            if not names:
                return self._json(400, {"error": "没选文件"})
            try:
                if p == "/api/library/delete":
                    return self._json(200, library_delete(names))
                to = str(body.get("to") or "").strip()
                if len(names) != 1:
                    return self._json(400, {"error": "改名一次只能一个文件"})
                return self._json(200, library_rename(names[0], to))
            except Exception as e:
                return self._json(500, {"error": "操作失败：%s" % str(e)[:140]})

        if p == "/api/board":
            bid = (q.get("b") or [""])[0]
            try:
                data = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "bad json"})
            if not isinstance(data, dict) or not isinstance(data.get("nodes"), list):
                return self._json(400, {"error": "bad board"})
            edges = data.get("edges")
            if not isinstance(edges, list):
                edges = []
            edges = [e for e in edges if isinstance(e, dict) and e.get("from") and e.get("to")]
            try:
                # 存盘时也做一次归一化：老页面把临时链接写回来，这里直接换成已落地的本地文件
                # refmap 由服务端维护（前端 snapshot 只带 nodes/edges/view）：
                # 请求里没带就沿用磁盘上那份，否则每次页面存盘都会把槽位表冲掉
                _save = {"nodes": data["nodes"], "edges": edges,
                         "view": data.get("view") or {"x": 80, "y": 90, "k": 1}}
                try:
                    _oldb = load_board(bid)
                except Exception:
                    _oldb = {}
                if isinstance(data.get("refmap"), dict):
                    _save["refmap"] = data["refmap"]
                elif isinstance(_oldb.get("refmap"), dict):
                    _save["refmap"] = _oldb["refmap"]
                try:
                    keep_titles(_oldb, _save["nodes"])
                except Exception:
                    pass
                ok = save_board(_save,
                                bid, allow_empty=bool(data.get("allow_empty")))
            except Exception as e:
                return self._json(500, {"error": str(e)})
            if not ok:
                # 空画板想盖掉有内容的画板，被拦下了：告诉前端别显示「已保存」
                if not board_exists(bid if bid_ok(bid) else "b_default"):
                    return self._json(404, {"ok": False, "refused": "no-such-board"})
                return self._json(409, {"ok": False, "refused": "empty-over-nonempty"})
            return self._json(200, {"ok": True, "count": len(data["nodes"]), "edges": len(edges)})

        # 回滚到某个历史版本
        if p == "/api/board/hist":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                body = {}
            bid = (body.get("b") or (q.get("b") or [""])[0] or "").strip()
            bid = bid if bid_ok(bid) else (_read_index().get("active") or "b_default")
            name = os.path.basename((body.get("name") or "").strip())
            if not name.startswith(bid + "-") or not name.endswith(".json"):
                return self._json(400, {"error": "版本不存在"})
            path = os.path.join(BOARD_HIST_DIR, name)
            if not os.path.isfile(path):
                return self._json(404, {"error": "版本不存在"})
            try:
                with open(path, "r", encoding="utf-8") as f:
                    d = json.load(f)
            except Exception as e:
                return self._json(500, {"error": str(e)})
            if not isinstance(d, dict) or not isinstance(d.get("nodes"), list):
                return self._json(400, {"error": "版本内容坏了"})
            cur = load_board(bid)
            _hist_dump(bid, cur, tag="before-restore")   # 回滚本身也可回滚
            if not save_board(d, bid, allow_empty=True):
                return self._json(400, {"error": "画板不存在"})
            set_active(bid)
            return self._json(200, {"ok": True, "id": bid, "count": len(d.get("nodes") or [])})

        # 画板管理：新建 / 改名 / 删除 / 切换
        if p == "/api/boards":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                body = {}
            act = (body.get("action") or "").strip()
            d = _read_index()
            cur = d.get("active") or "b_default"
            if act == "new":
                bid = new_bid()
                name = (body.get("name") or "").strip() or "新画板 %s" % time.strftime("%m-%d %H:%M")
                save_board({"nodes": [], "edges": [],
                            "view": {"x": 80, "y": 90, "k": 1}, "name": name},
                           bid, register=True)
                return self._json(200, {"ok": True, "id": bid, "name": name})
            if act == "rename":
                bid = (body.get("id") or "").strip()
                name = (body.get("name") or "").strip()[:40]
                if not bid_ok(bid) or not name:
                    return self._json(400, {"error": "缺少画板或名称"})
                if not board_exists(bid):
                    return self._json(404, {"error": "画板不存在"})

                def mut(d):
                    for it in d["boards"]:
                        if it.get("id") == bid:
                            it["name"] = name
                            break

                _update_index(mut)
                b = load_board(bid)
                b["name"] = name
                save_board(b, bid)
                return self._json(200, {"ok": True, "id": bid, "name": name})
            if act == "delete":
                bid = (body.get("id") or "").strip()
                if not bid_ok(bid):
                    return self._json(400, {"error": "缺少画板"})
                ok, rest = delete_board(bid)
                if not ok:
                    return self._json(400, {"error": rest})
                return self._json(200, {"ok": True, "active": rest})
            if act == "switch":
                bid = (body.get("id") or "").strip()
                if not bid_ok(bid) or not os.path.isfile(board_path(bid)):
                    return self._json(404, {"error": "画板不存在"})
                set_active(bid)
                return self._json(200, {"ok": True, "active": bid})
            return self._json(400, {"error": "未知操作", "active": cur})

        # 导入备份：body 是 zip 原始字节，解出一个新画板（不动现有画板）
        if p == "/api/import":
            if length <= 0:
                return self._json(400, {"error": "空文件"})
            if length > 4 * 1024 * 1024 * 1024:
                return self._json(413, {"error": "备份包超过 4GB"})
            tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
            try:
                got = 0
                while got < length:
                    chunk = self.rfile.read(min(1 << 20, length - got))
                    if not chunk:
                        break
                    tmp.write(chunk)
                    got += len(chunk)
                tmp.close()
                try:
                    zf = zipfile.ZipFile(tmp.name)
                except Exception:
                    return self._json(400, {"error": "不是有效的 zip 备份"})
                with zf:
                    meta = {}
                    try:
                        meta = json.loads(zf.read("画板.json").decode("utf-8"))
                    except Exception:
                        return self._json(400, {"error": "备份里缺少「画板.json」"})
                    os.makedirs(MEDIA_DIR, exist_ok=True)
                    n_media = 0
                    for info in zf.infolist():
                        if info.is_dir() or not info.filename.startswith("素材/"):
                            continue
                        nm = os.path.basename(info.filename)
                        if not nm:
                            continue
                        dest = os.path.join(MEDIA_DIR, nm)
                        if os.path.isfile(dest) and os.path.getsize(dest) == info.file_size:
                            continue          # 同名同大小，视为已存在
                        with zf.open(info) as src, open(dest + ".part", "wb") as out:
                            shutil.copyfileobj(src, out, 1 << 20)
                        os.replace(dest + ".part", dest)
                        n_media += 1
                nodes = meta.get("nodes") or []
                if not isinstance(nodes, list):
                    nodes = []
                edits = meta.get("edges") or []
                if not isinstance(edits, list):
                    edits = []
                name = (meta.get("name") or "导入的画板").strip()[:40] or "导入的画板"
                if board_name_exists(name):
                    name = name[:34] + "（导入）"
                bid = new_bid()
                save_board({"nodes": nodes, "edges": edits,
                            "view": meta.get("view") or {"x": 80, "y": 90, "k": 1},
                            "name": name}, bid, register=True)
                return self._json(200, {"ok": True, "id": bid, "name": name,
                                        "nodes": len(nodes), "media": n_media})
            finally:
                try:
                    os.remove(tmp.name)
                except Exception:
                    pass

        # 把远端链接落地到本地（老节点补救 / 手动保存）
        if p == "/api/fetch":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "bad json"})
            url = (body.get("url") or "").strip()
            if not re.match(r"^https?://", url):
                return self._json(400, {"error": "只支持 http(s) 链接"})
            try:
                name = fetch_remote(url, (body.get("name") or "视频")[:24])
            except Exception as e:
                return self._json(502, {"error": str(e)})
            path = os.path.join(MEDIA_DIR, name)
            return self._json(200, {"name": name, "url": "/media/" + name,
                                    "size": os.path.getsize(path),
                                    "dir": MEDIA_DIR})

        # 在资源管理器里定位文件
        if p == "/api/reveal":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                body = {}
            raw = (body.get("name") or "").strip()
            is_dir = not raw
            path = MEDIA_DIR if is_dir else find_media(raw)
            if not path or not os.path.exists(path):
                return self._json(404, {"error": "文件不存在"})
            try:
                if sys.platform.startswith("win"):
                    subprocess.Popen(["explorer", path if is_dir else ("/select," + path)])
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", path] if is_dir else ["open", "-R", path])
                else:
                    subprocess.Popen(["xdg-open", path if is_dir else MEDIA_DIR])
            except Exception as e:
                return self._json(500, {"error": str(e)})
            return self._json(200, {"ok": True, "dir": MEDIA_DIR, "path": path})

        # 预热：把参考图先换成公网 URL 缓存起来（生成时就不用等）
        if p == "/api/prewarm":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "bad json"})
            out, err = [], ""
            names = [os.path.basename(str(x)) for x in (body.get("images") or [])[:9]]
            for nm in names:
                if not nm or not find_media(nm):
                    continue
                try:
                    upload_image(nm)
                    out.append(nm)
                except Exception as e:
                    err = err or str(e)
                    if "鉴权失败" in str(e) or "余额" in str(e):
                        break            # 令牌/余额问题，剩下的图不用再试
            return self._json(200 if not err else 400, {
                "ok": not err, "ready": out,
                "error": (err[:140] + ("（%d 张未就绪）" % (len(names) - len(out)) if out else "")) if err else ""
            })

        # 视频生成（接口可用时）
        # 剧本 → 镜头表（一键自动化的第一段）
        if p == "/api/split":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            text = str((body or {}).get("text") or "")
            style = str((body or {}).get("style") or "")
            model_id = str((body or {}).get("model_id") or "")
            try:
                return self._json(200, split_script(text, style, model_id))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except Exception as e:
                return self._json(500, {"error": "拆分失败：%s" % e})

        if p == "/api/genimg":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "bad json"})
            prompt = (body.get("prompt") or "").strip()
            if not prompt:
                return self._json(400, {"error": "描述不能为空"})

            # 这一张图用哪个接口：前端指定 > 模型名能对上谁 > 图片默认项 > 第一条能用的
            pid = (body.get("provider") or "").strip()
            want_model = real_img_model(body.get("model"))
            prov = _provider_by_id(pid) if pid else None
            if prov is None and want_model:
                # 前端只报了个模型名（比如 Qwen/Qwen-Image-2.1），据此找它的归属接口，
                # 否则会把这家模型名发给另一家的接口，必定报「模型不存在」
                for it in _PROV["items"]:
                    if _usable(it, "image") and want_model in (it.get("models") or []):
                        prov = it
                        break
            if prov is None or not _usable(prov, "image"):
                prov = _pick_provider("image")
            if prov is None:
                return self._json(400, {
                    "error": "还没有可用的图片接口：在「设置 → 模型」里添加一条并设为默认"})
            ad = vendors.get_adapter(prov.get("proto"))
            if ad is None:
                return self._json(400, {"error": "不认识的图片协议：%s" % prov.get("proto")})

            # 模型名和接口对不上时，以接口自己的为准，别把两边拼错
            known = prov.get("models") or []
            if known and want_model not in known:
                want_model = (prov.get("model") or "").strip()

            # 参考图是可选的：CogView-3-Flash 这类纯文生图不支持，交给适配器判断
            names = []
            for x in (body.get("images") or []):
                nm = os.path.basename(str(x))
                if nm and find_media(nm) and nm not in names:
                    names.append(nm)
            names = names[:10]
            urls, upload_err = [], []
            for nm in names:
                try:
                    urls.append(upload_image(nm))
                except Exception as e:
                    upload_err.append("%s：%s" % (nm, e))
            # 挂了参考图却一张都没传成：别静默按纯文生图发出去，
            # 那样出来的图完全不像参考的人，用户还以为模型不行。
            if names and upload_err and not urls:
                return self._json(400, {"error": "参考图上传失败，已取消生成：" + "; ".join(upload_err)[:250]})

            spec = {"prompt": prompt,
                    "ratio": str(body.get("ratio") or "1:1"),
                    "quality": str(body.get("quality") or "1K"),
                    "size": str(body.get("size") or ""),
                    "n": int(body.get("n") or 1),
                    "images": urls,
                    "model": want_model or prov.get("model") or ""}
            try:
                out = ad.submit(_ctx_of(prov), spec)
            except vendors.AdapterError as e:
                msg = e.msg + (("（提示：%s）" % e.hint) if e.hint else "")
                return self._json(e.code if e.code and 400 <= e.code < 600 else 502,
                                  {"error": msg[:300]})

            tid = out.get("task_id") or ("img_" + str(int(time.time() * 1000)))
            task_register(tid, prov, out.get("mode") or "text")
            remote = out.get("url") or ""
            local = ""

            if not remote and out.get("b64"):
                # 只给 base64 的站：直接落盘，别把它塞回前端
                try:
                    raw_b64 = str(out["b64"]).split(",")[-1]
                    data = base64.b64decode(raw_b64)
                    img_name = safe_name("图片_" + time.strftime("%Y%m%d_%H%M%S") + ".png")
                    with open(os.path.join(MEDIA_DIR, img_name), "wb") as f:
                        f.write(data)
                    log_gen(img_name)
                    local, remote = img_name, "/media/" + img_name
                except Exception as e:
                    return self._json(502, {"error": "拿到了图片数据但存不下来：%s" % str(e)[:120]})

            # 同步接口：顺手存到本地，链接会过期，别让画布引用一条死链
            if remote.startswith("http"):
                try:
                    # fetch_remote 自己会补时间戳和短哈希，这里别再 safe_name 一次
                    local = fetch_remote(remote, (body.get("name") or "图片")[:24])
                    local = _fix_img_ext(local)
                    if local:
                        log_gen(local)
                        task_patch(tid, done_url="/media/" + local)
                except Exception as e:
                    upload_err.append("自动保存失败：%s" % str(e)[:80])

            return self._json(200, {
                "task_id": tid,
                # 异步接口（魔搭这类）这会儿只是拿到了任务号，图还没出来，
                # 别报 SUCCESS——前端会以为已经出图了
                "status": "SUCCESS" if (local or remote) else "QUEUED",
                "url": ("/media/" + local) if local else remote,
                "remote": remote,
                "local": local,
                "mode": out.get("mode") or "text",
                "images": names,
                "note": out.get("note") or "",
                "warn": "; ".join(upload_err)[:200],
                "provider": prov.get("name") or prov.get("proto") or "",
                "model": spec["model"],
            })

        # 队列操作：取消 / 重试 / 清掉已完成
        if p == "/api/jobs":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "bad json"})
            if not SCHED:
                return self._json(400, {"error": "队列没启动"})
            act = (body.get("action") or "").strip()
            jid = (body.get("id") or "").strip()
            if act == "cancel":
                okk = SCHED.cancel(jid)
                return self._json(200 if okk else 400,
                                  {"ok": True} if okk else {"error": "这条已经结束了，取消不了"})
            if act == "retry":
                okk = SCHED.retry(jid)
                return self._json(200 if okk else 400,
                                  {"ok": True} if okk else {"error": "只有失败或取消的能重试"})
            if act == "clear":
                bid = (body.get("board") or "").strip()
                n = SCHED.clear(bid, only_done=True)
                return self._json(200, {"cleared": n})
            if act == "resume":
                SCHED.resume()
                return self._json(200, {"ok": True, "hold": False})
            if act == "mode":
                m = SCHED.set_mode(body.get("mode") or "night")
                return self._json(200, {"ok": True, "mode": m})
            if act == "retryall":
                bid = (body.get("board") or "").strip()
                n = SCHED.retry_failed(bid)
                return self._json(200, {"retried": n})
            return self._json(400, {"error": "不认识的操作：%s" % act})

        # 一键跑全片：按连线顺序把镜头排进队列
        if p == "/api/run":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "bad json"})
            want = (body.get("board") or "").strip()
            bid = want or (_read_index().get("active") or "")
            if not bid_ok(bid):
                return self._json(400, {"error": "画板 id 不对"})
            # 显式给了画板却不存在时不许悄悄换成当前画板：那样会排到另一块板上，
            # 用户看到的是「点了开跑什么都没排」，现场还没有任何提示。
            if want and not os.path.isfile(board_path(want)):
                return self._json(404, {"error": "画板不存在：%s" % want})
            ids = body.get("ids")
            ids = [str(x) for x in ids] if isinstance(ids, list) else None
            chain = body.get("chain")
            chain = str(chain).strip().lower() if chain else None
            if chain and chain not in ("scene", "all", "off"):
                chain = None
            res = run_jobs(bid, ids, force=bool(body.get("force")),
                           mode=(body.get("mode") or "").strip() or None,
                           chain=chain)
            if res.get("error"):
                return self._json(400, res)
            return self._json(200, res)

        if p == "/api/autorun/cancel":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            body = body if isinstance(body, dict) else {}
            rid = str(body.get("run_id") or "").strip()
            if not rid:
                return self._json(400, {"error": "缺少 run_id"})
            res = autorun_cancel(rid, body.get("reason") or "")
            if not res.get("ok"):
                return self._json(404, res)
            return self._json(200, res)

        if p == "/api/autorun":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            body = body if isinstance(body, dict) else {}
            want = str(body.get("b") or "").strip()
            bid = want or (_read_index().get("active") or "")
            if not bid_ok(bid):
                return self._json(400, {"error": "画板 id 不对"})
            if want and not os.path.isfile(board_path(want)):
                return self._json(404, {"error": "画板不存在：%s" % want})
            script = str(body.get("script") or "").strip()
            if not script:
                return self._json(400, {"error": "剧本是空的，先写一段或上传一份"})
            # 异步：起线程后台跑，立即回 run_id；前端轮询 /api/autorun/progress 看真实进度。
            # 同步等在这个请求里会让按钮一直「正在提交…」而中间零反馈。
# 0 表示「沿用当前配置」：老写法把 0 夹成 1，于是每次一键全自动都把
            # 全局并发压到单路，用户看到的就是「排了一队却几乎不动」。只有明确给
            # 正数才改并发。
            try:
                conc_in = int(body.get("concurrency") or 0)
            except (TypeError, ValueError):
                conc_in = 0
            conc = max(1, min(6, conc_in)) if conc_in > 0 else 0
            if conc and SCHED and callable(getattr(SCHED, "set_concurrency", None)):
                try:
                    SCHED.set_concurrency(conc)
                except Exception:
                    pass
            rid = _autorun_new_run(bid, conc)
            args = (
                bid, script, str(body.get("style") or ""),
                str(body.get("ratio") or "16:9"),
                str(body.get("imageModel") or ""),
                str(body.get("videoModel") or ""),
                bool(body.get("force")),
                str(body.get("mode") or "night"),
                str(body.get("assetEngine") or ""),
            )
            kwargs = {"split_model_id": str(body.get("splitModelId") or "")}
            t = threading.Thread(target=autorun_bg, args=(rid,) + args, kwargs=kwargs,
                                 daemon=True, name="autorun-%s" % rid)
            t.start()
            return self._json(202, {"ok": True, "run_id": rid, "shots_hint": 0,
                                    "note": "已受理，正在后台拆镜"})

        # ---- 视频复刻 P1/P2 ----
        if p == "/api/rc/probe":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            try:
                res = rcmod.probe(str((body or {}).get("name") or ""))
            except Exception as e:
                return self._json(500, {"error": "读视频信息失败：%s" % str(e)[:120]})
            return self._json(200 if res.get("ok") else 400, res)

        if p == "/api/rc/analyze":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            body = body if isinstance(body, dict) else {}
            try:
                res = rcmod.analyze(str(body.get("name") or ""),
                                    bid=str(body.get("b") or ""),
                                    want_id=str(body.get("splitModelId") or ""),
                                    force=bool(body.get("force")))
            except Exception as e:
                return self._json(500, {"error": "启动解析失败：%s" % str(e)[:120]})
            if not res.get("ok"):
                return self._json(400, res)
            return self._json(200, res)

        if p == "/api/rc/plan":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            body = body if isinstance(body, dict) else {}
            try:
                res = rcmod.save_plan(str(body.get("ref") or ""), body.get("shots") or [])
            except Exception as e:
                return self._json(500, {"error": "保存镜头表失败：%s" % str(e)[:120]})
            return self._json(200 if res.get("ok") else 400, res)

        if p == "/api/rc/start":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "请求体不是合法 JSON"})
            body = body if isinstance(body, dict) else {}
            bid = str(body.get("b") or "").strip() or (_read_index().get("active") or "")
            if not bid_ok(bid):
                return self._json(400, {"error": "画板 id 不对"})
            try:
                res = rcmod.start(
                    bid, body.get("shots") or [],
                    ratio=str(body.get("ratio") or "16:9"),
                    video_model=str(body.get("videoModel") or ""),
                    style=str(body.get("style") or ""),
                    force=bool(body.get("force")),
                    plan_hash=str(body.get("plan_hash") or ""),
                    asset_engine=str(body.get("assetEngine") or ""))
            except Exception as e:
                return self._json(500, {"error": "复刻排产失败：%s" % str(e)[:120]})
            return self._json(200 if res.get("ok") else 400, res)

        if p == "/api/generate":
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                return self._json(400, {"error": "bad json"})
            model = (body.get("model") or "").strip()
            dur = int(body.get("duration") or 4)
            if "minimax-h3-30s" in model.lower().replace("_", "-"):
                dur = clamp_dur(dur, max_sec=30)  # 30s 模型别先被默认 15 秒线路砍掉，选定线路后再钳
            elif _is_happywan(model):
                dur = clamp_dur(dur, max_sec=HAPPYWAN_MAX_SEC)  # HappyWan 能到 45 秒，同理先别砍
            else:
                dur = clamp_dur(dur)               # 先按默认线路钳一次，选定 prov 后再按实际线路钳
            resolution = str(body.get("resolution") or "768p").lower()
            ratio = body.get("ratio") or "16:9"
            mode = body.get("mode") or ""

            # 参考素材：本地文件名列表（HappyWan 最多 50 张，其余线路 9 张）
            names = []
            for x in (body.get("images") or []):
                nm = os.path.basename(str(x))
                if nm and find_media(nm) and nm not in names:
                    names.append(nm)
            names = names[:ref_img_limit(model)]
            # 参考视频：只 ref 模式发（首帧模式与参考视频互斥），上限 3 段
            vnames = []
            for x in (body.get("videos") or []):
                nm = os.path.basename(str(x))
                if nm and find_media(nm) and nm not in vnames:
                    vnames.append(nm)
            vnames = vnames[:ref_vid_limit(model)]
            if not mode:
                mode = "ref" if (names or vnames) else "text"
            if mode != "ref":
                vnames = []

            prompt = clean_prompt((body.get("prompt") or "").strip(),
                                  len(names) if names else (1 if vnames else 0))
            if not prompt:
                if names or vnames:
                    prompt = ("严格参考所给参考图中的人物长相、服装与场景空间关系，"
                              "保持主体一致，镜头平稳运动，不要添加字幕或水印")
                else:
                    return self._json(400, {"error": "prompt 不能为空"})

            # 本地图 → 公网临时 URL（各家都只能吃 URL，没人收本地路径）
            urls, upload_err = [], []
            for nm in names:
                try:
                    urls.append(upload_image(nm))
                except Exception as e:
                    upload_err.append("%s：%s" % (nm, e))
            if upload_err and not urls:
                return self._json(400, {"error": "; ".join(upload_err)[:300]})
            if not names and not vnames:
                mode = "text"

            # 参考视频换另一个上传口：/uploads/images 不收 mp4
            vurls, verr = [], []
            for nm in vnames:
                try:
                    vurls.append(upload_video(nm))
                except Exception as e:
                    verr.append("%s：%s" % (nm, e))
            if vnames and not vurls:
                return self._json(400, {"error": "参考视频上传失败：" + "; ".join(verr)[:240]})

            # 这一镜用哪个接口：节点上选的那条 > 模型名归属 > 默认项 > 老的 .env
            # （以前只认默认项，节点里选了别家的模型也会被硬塞给默认线路，
            #   所以前端干脆不敢让人选，下拉只能写死三条 —— 那样更糟）
            want_pid = (body.get("provider") or "").strip()
            if want_pid:
                it = _provider_by_id(want_pid)
                if it is not None and not _usable(it, "video"):
                    return self._json(400, {
                        "error": "「%s」还不能用：没填 API Key 或已被停用（设置 → 模型）"
                                 % (it.get("name") or "这条线路")})
            prov = pick_provider_for("video", want_pid, model)
            if not prov:
                return self._json(400, {
                    "error": "还没有可用的视频模型：右上角「模型」里添加一条并设为默认"})
            ad = vendors.get_adapter(prov.get("proto"))
            if ad is None:
                return self._json(400, {"error": "不认识的视频协议：%s" % prov.get("proto")})
            dur = clamp_dur(dur, prov=prov)    # 按真正要提交的线路再钳一次

            spec = {"prompt": prompt, "duration": dur, "resolution": resolution,
                    "ratio": ratio, "mode": mode, "images": urls,
                    "videos": vnames, "video_urls": vurls,
                    "model": model or prov.get("model") or ""}
            try:
                out = ad.submit(_ctx_of(prov), spec)
            except vendors.AdapterError as e:
                msg = e.msg + (("（提示：%s）" % e.hint) if e.hint else "")
                return self._json(e.code if e.code and 400 <= e.code < 600 else 502,
                                  {"error": msg[:300]})
            tid = out.get("task_id")
            if not tid:
                return self._json(502, {"error": "接口没返回任务 id"})
            used = out.get("mode") or mode
            task_register(tid, prov, used)
            if out.get("url"):
                task_patch(tid, done_url=out["url"])
            return self._json(200, {
                "task_id": tid,
                "mode": used,
                "images": names,          # 实际发出去的图（顺序即 图1、图2…）
                "note": out.get("note") or "",
                "warn": "; ".join(upload_err)[:200],
                "prompt_sent": prompt,
                "provider": prov.get("name") or prov.get("proto") or "",
            })


def _qlog(msg):
    """队列日志：桌面版是用 pythonw 起的，输出可能被丢进 DEVNULL，
    打印本身绝不能把队列线程搞崩。"""
    try:
        print("[队列] " + str(msg))
    except Exception:
        pass


QA_AUTO = True                     # 出片后自动跑一次质检（--no-qa 关掉）


def qa_after_job(job, local):
    """队列出片成功后的钩子：自动给这个镜头质检一次。

    不质检就没有「一次过闸率」，换模型换提示词全靠猜。
    这一路走的是文本模型看三张图，几毛钱，比一次重拍便宜两个数量级。

    分级调度：过场镜（P2）默认不质检 —— 那些镜本来就是「差不多就行」，
    全检一遍既费额度又没人看。关键镜（P0）照检不误。
    """
    if not QA_AUTO:
        return
    if (job.get("kind") or "video") != "video":
        return
    bid = str(job.get("bid") or "").strip()
    nid = str(job.get("node") or "").strip()
    if not bid or not nid or not local:
        return
    prio = str(job.get("prioLabel") or "").strip().upper()
    if not prio:
        try:
            pr = jobq.prio_of(job)
            prio = ("P0", "P1", "P2")[min(2, max(0, pr))]
        except Exception:
            prio = "P1"
    tier = tiers_load()
    if prio == "P2" and not tier.get("qaP2"):
        _qlog("质检：%s 是 P2 过场镜，默认跳过（要检就在设置里打开）" % nid)
        return
    r = qa_apply(bid, nid)
    if r.get("ok"):
        q = r.get("qa") or {}
        _qlog("质检：%s → %s（%s）" % (nid, q.get("verdict"), q.get("why", "")[:60]))
    else:
        _qlog("质检：%s 没跑成 —— %s" % (nid, str(r.get("error"))[:80]))


def start_queue(concurrency=2):
    """拉起后台队列线程。队列跑在自己的线程里，浏览器关掉也照跑。"""
    global SCHED
    SCHED = jobq.Scheduler(
        JOBS_FILE, job_submit_cb, job_poll_cb, job_save_cb,
        concurrency=concurrency, media_dir=MEDIA_DIR,
        poll_interval=3.0, log=_qlog, on_done=qa_after_job,
        prepare=job_prepare_cb)
    SCHED.start()
    return SCHED


def main():
    global DATA_DIR, MEDIA_DIR, BOARD_FILE, BOARDS_DIR, BOARDS_INDEX, FP_CACHE, _remote_map
    global BOARD_HIST_DIR
    global _PROV, PROVIDERS_FILE, TASKS_FILE, SETTINGS_FILE, JOBS_FILE
    global TIERS_FILE, AW_DIR, GEN_LOG
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--data", default=DATA_DIR, help="画板数据目录")
    ap.add_argument("--media", default=MEDIA_DIR, help="媒体目录")
    ap.add_argument("--jobs", type=int, default=2, help="同时跑几个生成任务（默认 2）")
    ap.add_argument("--no-queue", action="store_true", help="不起后台队列（调试用）")
    ap.add_argument("--no-qa", action="store_true", help="出片后不自动质检（省模型额度）")
    # 登录门：默认跟着 data/auth/config.json 走；发布给客户的快捷方式里写死 --auth
    ag = ap.add_mutually_exclusive_group()
    ag.add_argument("--auth", action="store_true", help="强制开启登录（卖给客户的版本用）")
    ag.add_argument("--no-auth", action="store_true", help="强制关闭登录（本机调试用）")
    a = ap.parse_args()
    global QA_AUTO
    QA_AUTO = not a.no_qa
    DATA_DIR = os.path.abspath(a.data)
    MEDIA_DIR = os.path.abspath(a.media)
    BOARD_FILE = os.path.join(DATA_DIR, "board.json")
    BOARDS_DIR = os.path.join(DATA_DIR, "boards")
    BOARDS_INDEX = os.path.join(DATA_DIR, "boards.json")
    BOARD_HIST_DIR = os.path.join(DATA_DIR, "board_hist")
    FP_CACHE = os.path.join(DATA_DIR, "fingerprint.json")
    # 接口配置跟着数据目录走：--data 换到别处时，不能还去读默认目录里那份
    PROVIDERS_FILE = os.path.join(DATA_DIR, "providers.json")
    TASKS_FILE = os.path.join(DATA_DIR, "tasks.json")
    SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
    JOBS_FILE = os.path.join(DATA_DIR, "jobs.json")
    # WorkBuddy 的配置和队列也跟着数据目录走（否则测试会把真画布的队列写脏）
    global WB_SETTINGS, WB_QUEUE, WB_CHAT_QUEUE
    WB_SETTINGS = os.path.join(DATA_DIR, "wb.json")
    WB_QUEUE = os.path.join(DATA_DIR, "wb_jobs.json")
    WB_CHAT_QUEUE = os.path.join(DATA_DIR, "wb_chat.json")
    # 这三个也必须跟着走：镜头分级策略、向导档案、生成日志都是按目录分的。
    # 漏掉的话，测试实例会读写真画板的那份 —— 分级配置被改脏、档案串味。
    TIERS_FILE = os.path.join(DATA_DIR, "tiers.json")
    AW_DIR = os.path.join(DATA_DIR, "aw_profiles")
    GEN_LOG = os.path.join(DATA_DIR, "gen_log.json")
    # 账户与授权状态跟着数据目录走：一套 --data 一套登录态，测试实例不会污染真机
    global ACC
    if FREE:
        ACC = None          # 免费版没有登录门，也不写 data/auth
    else:
        ACC = accounts_mod.Accounts(DATA_DIR, enabled=(True if a.auth else (False if a.no_auth else None)))
    CFG.clear()
    CFG.update(load_env())      # 换成新目录后重读，别把上一份目录里的 Key 带过来
    _PROV = load_providers()
    apply_providers()
    _remote_map = None
    os.makedirs(MEDIA_DIR, exist_ok=True)
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(BOARDS_DIR, exist_ok=True)
    info = ensure_boards()
    if not a.no_queue:
        start_queue(a.jobs)
        start_autopilot()
    # 视频复刻模块：注入 server 侧能力 + 跟随数据目录（测试实例不碰真画布）
    rcmod.set_dirs(DATA_DIR, MEDIA_DIR)
    rcmod.bind(
        agent_provider=lambda want_id: _agent_provider(want_id),
        chat=lambda prov, msgs, timeout=240, max_tokens=4000: _chat(
            prov, msgs, timeout=timeout, max_tokens=max_tokens),
        pick_json=lambda text: _pick_json(text),
        img_part_abs=lambda path, limit=4.5 * 1024 * 1024: _img_part_abs(path, limit),
        load_board=lambda bid: load_board(bid),
        save_board=lambda data, bid: save_board(data, bid),
        shots_to_nodes=lambda bid, shots, ratio="16:9", video_model="", style="": shots_to_nodes(
            bid, shots, ratio=ratio, video_model=video_model, style=style),
        auto_link_assets=lambda bid: auto_link_assets(bid),
        run_auto_jobs=lambda bid, asset_ids, shot_ids, **kw: run_auto_jobs(
            bid, asset_ids, shot_ids, **kw),
        prio_norm=lambda v, shot, idx, total: prio_norm(v, shot, idx, total),
        clamp_dur=lambda d, prov=None: clamp_dur(d, prov=prov),
        new_run=lambda bid: _autorun_new_run(bid),
        emit=lambda rid, step, status, detail="": _autorun_emit(rid, step, status, detail),
        finish=lambda rid, res: _autorun_finish(rid, res),
        jobs_hook=lambda rid, made: _autorun_jobs(rid, made),
        cancelled=lambda rid: _autorun_cancelled(rid),
        find_ffmpeg=lambda: qamod.find_ffmpeg(),
    )
    try:
        srv = ThreadingHTTPServer((a.host, a.port), Handler)
    except OSError as e:
        # 端口已被占用：多半是已经有一份在跑，静默退出，不要抛栈
        print("端口 %d 已被占用，可能服务已在运行: %s" % (a.port, e))
        return

    print("无限画布已启动 → http://%s:%d" % (a.host, a.port))
    print("媒体目录: %s" % MEDIA_DIR)
    print("画板目录: %s（%d 块画板，当前: %s）"
          % (BOARDS_DIR, len(info["boards"]), info.get("active")))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
