# -*- coding: utf-8 -*-
"""视频复刻后端：参考视频 → 镜头表 → 复用成片流水线。

设计边界（重要）：
- 不重造生成链路。解析只产出「镜头表」；排产直接复用 server 的
  shots_to_nodes / auto_link_assets / run_auto_jobs / 进度台账。
- 本模块只用标准库。凡是要用到 server 里的函数（模型、进度、节点、排产），
  一律通过 bind(**deps) 注入，避免循环 import，也方便单测替身。
- ffmpeg 可能不可用（沙箱 / 没装）：所有 ffmpeg 路径都做能力探测 + 优雅降级，
  绝不假装成功。无 vision 模型时 analyze 返回 degraded，让前端提示手工填。
"""
import os
import re
import json
import time
import shutil
import random
import threading
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")
MEDIA_DIR = os.path.join(HERE, "media")


def set_dirs(data_dir, media_dir):
    """跟着 server 的 --data/--media 走，测试实例不污染真画布。"""
    global DATA_DIR, MEDIA_DIR
    DATA_DIR = os.path.abspath(data_dir)
    MEDIA_DIR = os.path.abspath(media_dir)


def _rc_dir():
    return os.path.join(DATA_DIR, "rc")        # 每份参考视频一个子目录：帧 / 镜头表 / 分析缓存


def _hash_file():
    return os.path.join(DATA_DIR, "rc_hashes.json")

# server 注入的能力，未 bind 的保持 None
D = {
    "agent_provider": None,     # (want_id) -> prov dict | None
    "chat": None,               # (prov, messages, timeout, max_tokens) -> str
    "pick_json": None,          # (text) -> dict | None
    "img_part_abs": None,       # (path, limit) -> vision part | None
    "load_board": None,         # (bid) -> board dict
    "save_board": None,         # (board, bid)
    "shots_to_nodes": None,     # (bid, shots, ratio, video_model, style) -> {ids, ...}
    "auto_link_assets": None,   # (bid) -> int
    "run_auto_jobs": None,      # (bid, asset_ids, shot_ids, **kw) -> dict
    "prio_norm": None,          # (v, shot, idx, total) -> "P0/P1/P2"
    "clamp_dur": None,          # (dur) -> int
    "new_run": None,            # (bid) -> run_id   进度台账
    "emit": None,               # (rid, step, status, detail)
    "finish": None,             # (rid, res)
    "jobs_hook": None,          # (rid, made)
    "cancelled": None,          # (rid) -> bool
    "find_ffmpeg": None,        # () -> abs path | ""
}

RC_STEPS = [
    ("probe",   "读取视频信息"),
    ("frames",  "抽帧与拼图"),
    ("vision",  "视觉模型拆镜"),
    ("plan",    "生成镜头表"),
]

# 分析任务台账（内存，进程重启即丢；镜头表落盘不受影响）
JOBS = {}
JOBS_LOCK = threading.Lock()


def bind(**deps):
    """由 server.py 启动时注入依赖能力。"""
    for k, v in deps.items():
        if k in D:
            D[k] = v


# ---------------------------------------------------------------- 工具

def _ffmpeg():
    if callable(D.get("find_ffmpeg")):
        try:
            p = D["find_ffmpeg"]()
            if p:
                return p
        except Exception:
            pass
    return shutil.which("ffmpeg") or ""


def _ffprobe():
    ff = _ffmpeg()
    if not ff:
        return ""
    cand = os.path.join(os.path.dirname(ff), "ffprobe.exe" if os.name == "nt" else "ffprobe")
    if os.path.isfile(cand):
        return cand
    return shutil.which("ffprobe") or ""


def _run(args, timeout=120):
    """跑外部命令，返回 (rc, stdout bytes, stderr bytes)。沙箱里 ffmpeg 可能直接失败。"""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        p = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=timeout, creationflags=flags)
        return p.returncode, p.stdout or b"", p.stderr or b""
    except FileNotFoundError:
        return 127, b"", b"ffmpeg not found"
    except subprocess.TimeoutExpired:
        return 124, b"", b"timeout"
    except Exception as e:
        return 1, b"", str(e).encode("utf-8", "ignore")


def _rx(pattern, text, group=1, default=""):
    m = re.search(pattern, text or "", re.I)
    return (m.group(group) if m and m.lastindex >= group else default) or default


def media_path(name):
    """把前端给的 /media/xxx 或 xxx 统一成磁盘绝对路径，并挡住路径穿越。"""
    name = str(name or "").strip().lstrip("/")
    if name.startswith("media/"):
        name = name[6:]
    name = os.path.basename(name.replace("\\", "/"))
    if not name:
        return ""
    return os.path.join(MEDIA_DIR, name)


def ref_dir(ref_id):
    """ref_id 用文件名 stem，保证同名参考视频复用同一份帧与缓存。"""
    stem = os.path.splitext(os.path.basename(str(ref_id or "")))[0]
    stem = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff_-]+", "_", stem)[:64] or "ref"
    d = os.path.join(_rc_dir(), stem)
    os.makedirs(d, exist_ok=True)
    return d


def _cache_path(ref_id):
    return os.path.join(ref_dir(ref_id), "analysis.json")


# ---------------------------------------------------------------- P1：probe

def probe(name):
    """ffprobe 取时长/分辨率/帧率/大小。ffmpeg 不可用时用 ffmpeg -i 的 stderr 兜底。"""
    path = media_path(name)
    if not path or not os.path.isfile(path):
        return {"ok": False, "error": "参考视频文件不存在：%s" % str(name)[:80]}
    size = os.path.getsize(path)
    fp = _ffprobe()
    if fp:
        rc, out, err = _run([fp, "-v", "error", "-print_format", "json",
                             "-show_format", "-show_streams", path], timeout=40)
        if rc == 0 and out:
            try:
                d = json.loads(out.decode("utf-8", "ignore"))
                fmt = d.get("format") or {}
                vs = next((s for s in (d.get("streams") or [])
                           if s.get("codec_type") == "video"), {})
                dur = float(fmt.get("duration") or vs.get("duration") or 0)
                rate = str(vs.get("r_frame_rate") or "0/1")
                fps = round(float(rate.split("/")[0]) / max(1, float(rate.split("/")[-1])), 2)
                return {"ok": True, "name": os.path.basename(path),
                        "duration": round(dur, 2), "width": int(vs.get("width") or 0),
                        "height": int(vs.get("height") or 0), "fps": fps, "size": size,
                        "limit_ok": size <= 512 * 1024 * 1024 and dur <= 600}
            except Exception:
                pass
    # 兜底：ffmpeg -i 把元信息打在 stderr
    ff = _ffmpeg()
    if ff:
        rc, out, err = _run([ff, "-hide_banner", "-i", path], timeout=40)
        txt = err.decode("utf-8", "ignore")
        if "Duration:" in txt or "Video:" in txt:
            dm = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", txt, re.I)
            dur = 0.0
            if dm:
                try:
                    dur = int(dm.group(1)) * 3600 + int(dm.group(2)) * 60 + float(dm.group(3))
                except Exception:
                    dur = 0.0
            wh = _rx(r"Video:.*?(\d{2,5})x(\d{2,5})", txt, group=1, default="")
            hh = _rx(r"Video:.*?(\d{2,5})x(\d{2,5})", txt, group=2, default="")
            return {"ok": True, "name": os.path.basename(path),
                    "duration": round(dur, 2), "width": int(wh or 0), "height": int(hh or 0),
                    "fps": 0, "size": size, "fallback": True,
                    "limit_ok": size <= 512 * 1024 * 1024 and dur <= 600}
    return {"ok": False, "error": "读不出视频信息：本机没有可用的 ffmpeg/ffprobe，或文件不是有效视频"}


# ---------------------------------------------------------------- P1：抽帧 + 拼图

def _extract_frames(path, outdir, info, want=24):
    """均匀抽帧到 outdir/f_0001.jpg …，返回 [(序号, 时间点秒, 绝对路径)]。"""
    ff = _ffmpeg()
    if not ff:
        return [], "本机没有可用的 ffmpeg"
    dur = float((info or {}).get("duration") or 0)
    if dur <= 0:
        # 没读到时长也让 ffmpeg 自己按固定间隔抽，最多 want 张
        vf = "fps=1/%d,scale=320:-1" % max(2, int(12))
    else:
        step = max(0.5, dur / max(1, min(want, 24)))
        vf = "fps=1/%.3f,scale=320:-1" % step
    pat = os.path.join(outdir, "f_%04d.jpg")
    for old in os.listdir(outdir):
        if old.startswith("f_") and old.endswith(".jpg"):
            try:
                os.remove(os.path.join(outdir, old))
            except Exception:
                pass
    rc, out, err = _run([ff, "-y", "-hide_banner", "-loglevel", "error", "-i", path,
                         "-vf", vf, "-q:v", "5", "-frames:v", str(want), pat], timeout=180)
    files = sorted(f for f in os.listdir(outdir) if f.startswith("f_") and f.endswith(".jpg"))
    if not files or rc != 0:
        return [], ("抽帧失败：" + err.decode("utf-8", "ignore")[:120] if err else "抽帧失败")
    step = (dur / len(files)) if dur > 0 else 0
    return [(i + 1, round(i * step, 2), os.path.join(outdir, f))
            for i, f in enumerate(files)], ""


def _contact_sheet(frames, outdir):
    """把抽出的帧拼成一张 contact sheet（4 列），返回路径。"""
    ff = _ffmpeg()
    if not ff or not frames:
        return ""
    lst = os.path.join(outdir, "frames.txt")
    try:
        with open(lst, "w", encoding="utf-8") as fo:
            for _, _, fp in frames:
                fo.write("file '%s'\n" % fp.replace("\\", "/").replace("'", "'\\''"))
    except Exception:
        return ""
    sheet = os.path.join(outdir, "sheet.jpg")
    rc, out, err = _run([ff, "-y", "-hide_banner", "-loglevel", "error",
                         "-f", "concat", "-safe", "0", "-i", lst,
                         "-vf", "scale=320:-1,tile=4x6", "-frames:v", "1", sheet], timeout=120)
    return sheet if rc == 0 and os.path.isfile(sheet) else ""


# ---------------------------------------------------------------- P1：视觉拆镜

SYS = """你是短视频分镜拆解助手。用户会给你一张按时间顺序排列的「视频帧拼图」（从左到右、从上到下，编号从 1 开始），以及每个编号对应的时间点秒数。
请按画面变化把它切成若干镜头，输出严格的 JSON，不要任何多余文字。

输出格式：
{
  "shots": [
    {
      "t0": 0.0,
      "t1": 3.2,
      "shot_type": "中景",
      "desc": "画面里具体拍了什么，主语+动作+环境，中文，20-40字",
      "motion": "推/拉/摇/移/固定/手持 等运镜，中文短语",
      "style": "色调、光线、氛围，中文短语",
      "narration": "如果画面里有字幕或能推断旁白就写，没有就留空字符串"
    }
  ]
}

要求：
- shots 数量 3-12 个，按时间顺序，t0 < t1，相邻镜头 t0 衔接上一镜 t1。
- desc 必须是可用于重新生成的画面描述，不要写「参考视频里」这类指代词。
- 只输出 JSON 对象本身。"""


def _vision_shots(sheet, frames, want_id=""):
    """调视觉模型拆镜。返回 (shots, err, degraded)。无模型/失败 → degraded。"""
    prov = D["agent_provider"](want_id) if callable(D.get("agent_provider")) else None
    if not prov:
        return [], "未配置可用的视觉/文本模型", True
    part = D["img_part_abs"](sheet) if callable(D.get("img_part_abs")) else None
    if not part:
        return [], "拼图太大或读不出来，无法送模型", True
    tl = "；".join("图%d=%.1f秒" % (n, t) for n, t, _ in frames)
    messages = [
        {"role": "system", "content": SYS},
        {"role": "user", "content": [
            {"type": "text", "text": "帧与时间对应：" + tl + "\n请拆镜并只输出 JSON。"},
            part,
        ]},
    ]
    try:
        raw = D["chat"](prov, messages, timeout=240, max_tokens=4000)
    except Exception as e:
        return [], "视觉模型调用失败：%s" % str(e)[:140], True
    data = D["pick_json"](raw) if callable(D.get("pick_json")) else None
    if not isinstance(data, dict):
        try:
            data = json.loads(str(raw or "").strip())
        except Exception:
            return [], "模型没有返回可解析的 JSON", True
    shots = [s for s in (data.get("shots") or []) if isinstance(s, dict)]
    if not shots:
        return [], "模型没有拆出镜头", True
    return _sanitize(shots), "", False


def _sanitize(shots):
    """统一字段、时间码、时长兜底，避免脏数据进排产。"""
    out, prev = [], 0.0
    dur = lambda d: D["clamp_dur"](d) if callable(D.get("clamp_dur")) else 6
    for i, s in enumerate(shots[:24]):
        try:
            t0 = float(s.get("t0", prev))
        except (TypeError, ValueError):
            t0 = prev
        try:
            t1 = float(s.get("t1", t0 + 3))
        except (TypeError, ValueError):
            t1 = t0 + 3
        if t1 <= t0:
            t1 = t0 + 3
        t0, t1 = max(prev, t0), max(prev + 0.5, t1)
        desc = str(s.get("desc") or s.get("prompt") or "").strip()[:600]
        cl = D["clamp_dur"]
        sec = dur(max(1, min(15, round(t1 - t0))))
        out.append({
            "t0": round(t0, 2), "t1": round(t1, 2),
            "shot_type": str(s.get("shot_type") or "中景")[:16],
            "desc": desc or "（未识别到画面描述，请手动补充）",
            "motion": str(s.get("motion") or "")[:40],
            "style": str(s.get("style") or "")[:60],
            "narration": str(s.get("narration") or "")[:200],
            "dur": sec,
        })
        prev = t1
    return out


# ---------------------------------------------------------------- P1：分析任务

def _job_set(rid, **kw):
    with JOBS_LOCK:
        p = JOBS.setdefault(rid, {"run_id": rid, "state": "running", "pct": 0,
                                  "cur": "准备中", "detail": "", "steps": [], "result": None})
        p.update(kw)
        p["ts"] = time.time()


def job_status(rid):
    with JOBS_LOCK:
        p = JOBS.get(str(rid or ""))
        return dict(p) if p else None


def _emit_wrap(rid):
    def emit(step, status, detail=""):
        with JOBS_LOCK:
            p = JOBS.get(rid)
            if not p:
                return
            steps = p.setdefault("steps", [])
            hit = next((s for s in steps if s.get("k") == step), None)
            if hit:
                hit.update(s=status, d=str(detail)[:160])
            else:
                steps.append({"k": step, "t": step, "s": status, "d": str(detail)[:160]})
            done = sum(1 for s in steps if s.get("s") == "done")
            total = len(RC_STEPS)
            p["pct"] = int(round(done * 100.0 / total))
            p["cur"] = status == "run" and step or p.get("cur", "")
            p["detail"] = str(detail)[:200]
            p["ts"] = time.time()
    return emit


def analyze(name, bid="", want_id="", force=False):
    """启动分析任务，立即返回 run_id。结果（镜头表）落盘，可反复读取。"""
    path = media_path(name)
    if not path or not os.path.isfile(path):
        return {"ok": False, "error": "参考视频不存在"}
    ref_id = os.path.basename(path)
    cache = _cache_path(ref_id)
    if not force and os.path.isfile(cache):
        try:
            cached = json.load(open(cache, encoding="utf-8"))
            if cached.get("shots"):
                return {"ok": True, "cached": True, "run_id": "cached", "ref_id": ref_id,
                        "shots": cached["shots"], "meta": cached.get("meta") or {}}
        except Exception:
            pass
    rid = "rc%d%04x" % (int(time.time() * 1000), random.randint(0, 0xffff))
    _job_set(rid, state="running", pct=0, cur="排队中", steps=[
        {"k": k, "t": t, "s": "wait", "d": ""} for k, t in RC_STEPS])
    t = threading.Thread(target=_analyze_worker,
                         args=(rid, path, ref_id, cache, want_id), daemon=True,
                         name="rc-analyze-%s" % rid)
    t.start()
    return {"ok": True, "run_id": rid, "ref_id": ref_id}


def _analyze_worker(rid, path, ref_id, cache, want_id):
    emit = _emit_wrap(rid)
    try:
        # 1) probe
        emit("probe", "run", "读取参考视频元信息")
        info = probe(ref_id)
        if not info.get("ok"):
            return _finish_error(rid, info.get("error") or "读不出视频信息", "probe")
        if not info.get("limit_ok"):
            return _finish_error(rid, "参考视频超过 512MB 或 10 分钟，请换一条短片", "probe")
        emit("probe", "done", "%.1f 秒 / %dx%d" % (info["duration"], info["width"], info["height"]))

        # 2) 抽帧拼图
        emit("frames", "run", "均匀抽帧并拼图")
        d = ref_dir(ref_id)
        frames, err = _extract_frames(path, d, info, want=24)
        if not frames:
            return _finish_error(rid, err or "抽帧失败", "frames")
        sheet = _contact_sheet(frames, d)
        emit("frames", "done", "抽出 %d 帧" % len(frames))

        # 3) 视觉拆镜
        emit("vision", "run", "视觉模型拆镜（这步最慢）")
        shots, verr, degraded = _vision_shots(sheet, frames, want_id)
        if degraded:
            emit("vision", "done", "视觉解析不可用：" + verr[:80])
            emit("plan", "done", "已降级为空镜头表，请手工补充")
            payload = {"ref_id": ref_id, "meta": info, "shots": [],
                       "degraded": True, "reason": verr, "frames": [
                           {"n": n, "t": t, "path": os.path.relpath(fp, HERE).replace("\\", "/")}
                           for n, t, fp in frames], "at": int(time.time() * 1000)}
            _save_cache(cache, payload)
            _job_set(rid, state="done", pct=100, cur="需要手工补镜头表", result=payload)
            return
        emit("vision", "done", "拆出 %d 镜" % len(shots))

        # 4) 落盘镜头表
        emit("plan", "run", "写镜头表")
        payload = {"ref_id": ref_id, "meta": info, "shots": shots,
                   "degraded": False, "frames": [
                       {"n": n, "t": t, "path": os.path.relpath(fp, HERE).replace("\\", "/")}
                       for n, t, fp in frames], "at": int(time.time() * 1000)}
        _save_cache(cache, payload)
        emit("plan", "done", "镜头表已保存")
        _job_set(rid, state="done", pct=100, cur="解析完成", result=payload)
    except Exception as e:
        _finish_error(rid, "解析异常：%s" % str(e)[:160], "")


def _save_cache(cache, payload):
    try:
        with open(cache, "w", encoding="utf-8") as fo:
            json.dump(payload, fo, ensure_ascii=False, indent=1)
    except Exception:
        pass


def _finish_error(rid, msg, step):
    with JOBS_LOCK:
        p = JOBS.get(rid)
        if p:
            p["state"] = "failed"
            p["error"] = msg
            p["detail"] = msg
            p["failed_stage"] = step
    emit = _emit_wrap(rid)
    if step:
        emit(step, "run", msg[:80])


def get_analysis(ref_id):
    """读已保存的镜头表（前端刷新后恢复用）。"""
    cp = _cache_path(ref_id)
    if not os.path.isfile(cp):
        return None
    try:
        return json.load(open(cp, encoding="utf-8"))
    except Exception:
        return None


def save_plan(ref_id, shots):
    """人工编辑后的镜头表覆盖写回。"""
    cp = _cache_path(ref_id)
    cur = get_analysis(ref_id) or {"ref_id": ref_id, "meta": {}, "frames": []}
    if not isinstance(shots, list):
        return {"ok": False, "error": "镜头表格式不对"}
    clean, prev = [], 0.0
    for s in shots[:24]:
        if not isinstance(s, dict):
            continue
        s = dict(s)
        cl = D.get("clamp_dur")
        s["dur"] = cl(s.get("dur")) if callable(cl) else 6
        s["t0"] = s.get("t0", prev)
        s["t1"] = s.get("t1", float(s["t0"]) + s["dur"])
        clean.append(s)
        try:
            prev = float(s["t1"])
        except Exception:
            pass
    cur["shots"] = clean
    cur["degraded"] = False
    cur["at"] = int(time.time() * 1000)
    _save_cache(cp, cur)
    return {"ok": True, "count": len(clean)}


# ---------------------------------------------------------------- P2：排产

def _to_script_shots(shots, frames=None):
    """镜头表 → shots_to_nodes 能吃的 shot 契约（desc/prompt/dur/prio/scene/shot）。"""
    prio = D.get("prio_norm")
    out = []
    for i, s in enumerate(shots):
        if not isinstance(s, dict):
            continue
        prompt = str(s.get("desc") or s.get("prompt") or "").strip()
        extra = [x for x in (str(s.get("motion") or "").strip(),
                             str(s.get("style") or "").strip()) if x]
        if extra:
            prompt = prompt + "；" + "；".join(extra)
        shot = dict(s)
        shot["prompt"] = prompt
        shot["desc"] = prompt
        shot["scene"] = str(s.get("scene") or "S01")[:20]
        shot["prio"] = prio(s.get("prio"), s, i, len(shots)) if callable(prio) else "P1"
        cl = D.get("clamp_dur")
        shot["dur"] = cl(s.get("dur") or round(float(s.get("t1", 0)) - float(s.get("t0", 0))) or 6) \
            if callable(cl) else 6
        # 参考帧挂到镜头上，作为视觉锚点（队列提交时读 refs 里的 src）
        fr = (frames or {}).get(i)
        shot["rcRefFrame"] = fr or ""
        out.append(shot)
    return out


def start(bid, shots, ratio="16:9", video_model="", style="", force=False,
          plan_hash="", asset_engine=""):
    """用现成镜头表排产，复用自动成片后半段。不在这里等成片。"""
    if not callable(D.get("shots_to_nodes")) or not callable(D.get("run_auto_jobs")):
        return {"ok": False, "error": "排产能力未就绪"}
    shots = shots if isinstance(shots, list) else []
    if not shots:
        return {"ok": False, "error": "镜头表是空的"}
    rid = D["new_run"](bid) if callable(D.get("new_run")) else ""
    emit = (lambda k, s, d="": D["emit"](rid, k, s, d)) if rid and callable(D.get("emit")) \
        else (lambda k, s, d="": None)

    # 防重复提交：同一 plan_hash 在 5 分钟内不重复排产
    hflag = _hash_guard(bid, plan_hash)
    if hflag.get("dup"):
        return {"ok": True, "duplicate": True, "run_id": hflag.get("run_id") or rid,
                "note": "同一份镜头表刚提交过，跳过重复排产"}

    emit("assets", "run", "复刻模式：跳过资产清点，沿用镜头表")
    emit("assets", "done", "跳过（参考帧随镜头挂上）")

    emit("split", "run", "使用已确认的镜头表（%d 镜），不再拆镜" % len(shots))
    conv = _to_script_shots(shots)
    emit("split", "done", "复用 %d 个镜头" % len(conv))

    emit("nodes", "run")
    try:
        laid = D["shots_to_nodes"](bid, conv, ratio=ratio, video_model=video_model, style=style)
    except Exception as e:
        return {"ok": False, "error": "建镜头节点失败：%s" % str(e)[:140]}
    ids = laid.get("ids") or []
    emit("nodes", "done", "建好 %d 个镜头节点" % len(ids))

    # 参考帧挂到对应镜头 refs：不生成新图，只是把已有帧指过去
    emit("link", "run")
    linked = _attach_refs(bid, ids, conv)
    emit("link", "done", "挂参考帧 %d 处" % linked)

    emit("queue", "run")
    kw = {"force": bool(force), "mode": "night", "run_id": rid}
    if rid and callable(D.get("jobs_hook")):
        kw["job_hook"] = lambda made: D["jobs_hook"](rid, made)
    try:
        res = D["run_auto_jobs"](bid, [], ids, **kw)
    except Exception as e:
        return {"ok": False, "error": "排产失败：%s" % str(e)[:140]}
    if res.get("error"):
        return {"ok": False, "error": res["error"]}
    emit("queue", "done", "入队 %d 个，跳过 %d 个" % (res.get("queued", 0), res.get("skipped", 0)))

    emit("start", "run", "夜班队列接手")
    emit("start", "done", "已开跑")
    _hash_guard(bid, plan_hash, rid)
    result = {"ok": True, "run_id": rid, "shots": len(ids),
              "queued": res.get("queued", 0), "skipped": res.get("skipped", 0),
              "note": "复刻镜头已入队，HUD 接手盯梢"}
    if rid and callable(D.get("finish")):
        D["finish"](rid, result)
    return result


def _attach_refs(bid, ids, conv):
    """把参考帧路径写进镜头节点 refs（不生成、不花钱），返回挂上的数量。"""
    if not callable(D.get("load_board")) or not callable(D.get("save_board")):
        return 0
    try:
        d = D["load_board"](bid)
    except Exception:
        return 0
    by = {n.get("id"): n for n in (d.get("nodes") or []) if isinstance(n, dict)}
    n = 0
    for nid, s in zip(ids, conv):
        node = by.get(nid)
        fr = s.get("rcRefFrame")
        if not node or not fr:
            continue
        refs = node.get("refs") or []
        if fr not in refs:
            refs.append(fr)
            node["refs"] = refs
            n += 1
    if n:
        try:
            D["save_board"](d, bid)
        except Exception:
            pass
    return n


def _hash_guard(bid, plan_hash, rid=""):
    """同 hash 5 分钟内只排一次。plan_hash 为空时不启用。"""
    h = str(plan_hash or "").strip()
    if not h:
        return {}
    try:
        hf = _hash_file()
        data = json.load(open(hf, encoding="utf-8")) if os.path.isfile(hf) else {}
    except Exception:
        data = {}
    key = "%s:%s" % (bid, h)
    now = time.time()
    old = data.get(key)
    if not rid:
        if isinstance(old, dict) and now - float(old.get("at", 0)) < 300:
            return {"dup": True, "run_id": old.get("run_id") or ""}
        return {}
    data[key] = {"run_id": rid, "at": now}
    # 只留最近 200 条
    if len(data) > 200:
        for k in sorted(data, key=lambda x: data[x].get("at", 0))[:100]:
            data.pop(k, None)
    try:
        with open(_hash_file(), "w", encoding="utf-8") as fo:
            json.dump(data, fo, ensure_ascii=False, indent=1)
    except Exception:
        pass
    return {}
