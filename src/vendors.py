# -*- coding: utf-8 -*-
"""生成接口适配层。

一个适配器只做三件事：

    submit(ctx, spec) -> {"task_id", "mode", "note", "warn", "url"?}
    poll(ctx, task_id, hint)  -> {"status", "progress", "url", "error", "raw"}
    probe(ctx) -> (ok, msg)

上层（server.py）只跟归一化后的字段打交道，不认识任何厂商的路径和字段名。
因此「接一家新厂商」= 加一个类，或者干脆写一段 JSON 映射（TemplateAdapter），
业务代码一行都不用动。

状态一律归一到四个值，前端只认这四个：
    QUEUED / RUNNING / SUCCESS / FAIL
"""

import base64
import hashlib
import hmac
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

QUEUED, RUNNING, SUCCESS, FAIL = "QUEUED", "RUNNING", "SUCCESS", "FAIL"


class AdapterError(Exception):
    """能直接给用户看的失败原因（不要塞堆栈）。"""

    def __init__(self, msg, code=0, raw=None, hint="", caps=None):
        Exception.__init__(self, msg)
        self.msg = msg
        self.code = code
        self.raw = raw
        self.hint = hint
        # 这条线路真实的能力（("text",) = 只支持文生视频）。上层据此落盘到
        # providers.json，下次前端直接把参考图/首帧锁掉，不用再失败一次。
        self.caps = tuple(caps or ())


class ModeUnsupported(Exception):
    """这条路走不通（比如渠道不认参考图），上层可以换个模式重试。"""


# ---------------------------------------------------------------- 基础工具
def _b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def make_jwt(ak, sk, ttl=1800):
    """可灵（以及同类国内厂商）用 JWT 鉴权，HS256 手搓即可，不引第三方库。"""
    now = int(time.time())
    head = _b64(json.dumps({"alg": "HS256", "typ": "JWT"},
                           separators=(",", ":")).encode())
    body = _b64(json.dumps({"iss": ak, "exp": now + ttl, "nbf": now - 5},
                           separators=(",", ":")).encode())
    sig = _b64(hmac.new(sk.encode(), (head + "." + body).encode(),
                        hashlib.sha256).digest())
    return head + "." + body + "." + sig


def dig(obj, path, default=""):
    """按 a.b.0.c 取值；取不到给 default，不抛异常。"""
    if not path:
        return default
    cur = obj
    for part in str(path).split("."):
        if part == "":
            continue
        if isinstance(cur, list):
            try:
                cur = cur[int(part)]
                continue
            except (ValueError, IndexError):
                return default
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return default if cur is None else cur


_SUCCESS = ("success", "succeed", "succeeded", "complete", "completed",
            "done", "finished", "ok")
_FAIL = ("fail", "failed", "error", "cancel", "canceled", "cancelled",
         "expired", "timeout", "rejected", "blocked")
_QUEUE = ("queue", "queued", "pending", "submitted", "waiting", "prepar",
          "created", "init")
_RUN = ("run", "running", "process", "processing", "generat", "dreaming",
        "in_progress", "inprogress", "started")


def classify(raw, success=None, failure=None, queued=None):
    """把各家五花八门的状态词归一到四个值。

    只做子串匹配，因为厂商的写法实在太随便：
    SUCCESS / Success / succeeded / SUCCEEDED / "task succeeded" 都得认。
    """
    s = str(raw or "").strip().lower()
    if not s:
        return RUNNING
    for word in (success or _SUCCESS):
        if str(word).lower() in s:
            return SUCCESS
    for word in (failure or _FAIL):
        if str(word).lower() in s:
            return FAIL
    for word in (queued or _QUEUE):
        if str(word).lower() in s:
            return QUEUED
    for word in _RUN:
        if word in s:
            return RUNNING
    return RUNNING


def _fill(node, vals):
    """把 {model} {prompt} {images} 之类填进请求模板。

    整串就是一个占位符时保留原类型（列表还是列表、数字还是数字）；
    混在句子里就按字符串替换。
    """
    if isinstance(node, dict):
        if "$each" in node and isinstance(node.get("$each"), str):
            seq = vals.get(node["$each"]) or []
            tpl = node.get("item", {})
            out = []
            for el in (seq if isinstance(seq, list) else [seq]):
                sub = dict(vals)
                sub["image"] = el
                sub["index"] = len(out) + 1
                out.append(_fill(tpl, sub))
            return out
        return {k: _fill(v, vals) for k, v in node.items()}
    if isinstance(node, list):
        return [_fill(v, vals) for v in node]
    if isinstance(node, str):
        m = re.fullmatch(r"\{(\w+)\}", node.strip())
        if m:
            return vals.get(m.group(1), "")
        return re.sub(r"\{(\w+)\}",
                      lambda mm: str(vals.get(mm.group(1), "")), node)
    return node


def _pick_size(cfg, spec, ratio):
    """决定 {size} 填什么：显式指定 > size_map 按画幅查 > size_default。

    有的厂商尺寸没得选（魔搭 Qwen-Image 给什么画幅都吐 1328x1328），
    那就别配 size_map，让它空着。
    """
    size = str(spec.get("size") or "").strip()
    if size:
        return size
    m = cfg.get("size_map") or {}
    if isinstance(m, dict):
        got = m.get(ratio)
        if got:
            return str(got)
    return str(cfg.get("size_default") or "")


def _prune(node):
    """把填空后仍为空的字段删掉——留着 "size": "" 有些接口会直接 400。"""
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            v = _prune(v)
            if v is None or (isinstance(v, str) and not v.strip()):
                continue
            out[k] = v
        return out
    if isinstance(node, list):
        return [_prune(v) for v in node]
    return node


# ---------------------------------------------------------------- 上下文
class Ctx(object):
    """一家接口的全部调用信息。"""

    def __init__(self, base="", key="", model="", cfg=None):
        self.base = (base or "").strip().rstrip("/")
        self.key = (key or "").strip()
        self.model = (model or "").strip()
        self.cfg = cfg if isinstance(cfg, dict) else {}
        self._healed = False

    def url(self, path):
        if not path:
            return self.base
        if str(path).startswith("http://") or str(path).startswith("https://"):
            return str(path)
        if not str(path).startswith("/"):
            path = "/" + str(path)
        return self.base + str(path)

    def heal_v1(self):
        """回来的是一张网页时，补一次 /v1 再试。

        中转站最常见的坑：地址只填了域名（https://xxx.net），接口其实在 /v1 下面，
        请求被前台页面整个吃掉，回 200 + HTML —— 用户只看到「没返回 task_id」。
        只补一次，且地址末尾已经是 /v1、/v2 这种版本段时不动，免得叠成 /v1/v1。
        """
        if self._healed:
            return False
        self._healed = True
        u = urllib.parse.urlsplit(self.base)
        last = (u.path or "").rstrip("/").split("/")[-1].lower()
        if re.match(r"^v\d", last):
            return False
        self.base = self.base.rstrip("/") + "/v1"
        return True

    def headers(self, extra=None):
        h = {"Accept": "application/json"}
        if self.key:
            h["Authorization"] = "Bearer " + self.key
        for k, v in (self.cfg.get("headers") or {}).items():
            h[str(k)] = str(v)
        for k, v in (extra or {}).items():
            if v is not None:
                h[str(k)] = str(v)
        return h


def _is_html(resp):
    """返回的是网页而不是 JSON —— 典型就是地址少了 /v1，被前台页面接住了。"""
    return isinstance(resp, dict) and "_text" in resp


def _send(ctx, method, path, payload=None, headers=None, timeout=60):
    url = ctx.url(path)
    data = None
    hdr = ctx.headers(headers)
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdr["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdr, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            try:
                return r.status, json.loads(raw)
            except ValueError:
                return r.status, {"_text": raw[:400]}
    except urllib.error.HTTPError as e:
        raw = ""
        try:
            raw = e.read().decode("utf-8", "replace")
        except Exception:
            pass
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"error": raw[:300] or ("http_%s" % e.code)}
    except Exception as e:
        return 0, {"error": "network", "detail": str(e)[:200]}


def http(ctx, method, path, payload=None, headers=None, timeout=60):
    """发一次请求，返回 (状态码, 解析后的 body)。网络错误不抛，交给上层说人话。"""
    code, resp = _send(ctx, method, path, payload, headers, timeout)
    # 地址是裸域名、回来的却是一张网页：补 /v1 再发一次（只补一次）
    if _is_html(resp) and ctx.heal_v1():
        code, resp = _send(ctx, method, path, payload, headers, timeout)
    return code, resp


def err_text(resp, *paths):
    """从各家不同的错误结构里捞一句人话。"""
    for p in paths:
        v = dig(resp, p, "")
        if isinstance(v, dict):
            v = v.get("message") or v.get("msg") or ""
        if isinstance(v, list) and v:
            first = v[0]
            v = (first.get("message") or first.get("msg") or "") if isinstance(first, dict) else first
        if v:
            return str(v)[:200]
    if isinstance(resp, dict):
        for k in ("error", "errors", "message", "msg", "detail", "fail_reason", "reason"):
            v = resp.get(k)
            if isinstance(v, dict):
                v = v.get("message") or v.get("msg") or v.get("code")
            elif isinstance(v, list) and v:
                first = v[0]
                v = (first.get("message") or first.get("msg")) if isinstance(first, dict) else first
            if v:
                return str(v)[:200]
        if resp.get("_text"):
            return str(resp["_text"])[:200]
    return "接口没有返回原因"


# 自定义映射没配 error 路径时按这套挨个试（魔搭是 errors.message，别处多是 error.message）
_ERR_PATHS = ("errors.message", "error.message", "message", "msg", "detail")

# 中转站上游（火山方舟）报「某个字段不认识」的几种说法，捞出来做自动换写法重试。
_FIELD_ERR = (
    re.compile(r"不支持的字段[：:]\s*([A-Za-z0-9_\-]+)"),
    re.compile(r"不支持\s*(metadata)\b", re.I),
    re.compile(r"[Uu]nsupported[^:：]{0,32}?(?:field|parameter)[:： ]+([A-Za-z0-9_\-]+)"),
    re.compile(r"unknown[^:：]{0,20}?(?:field|parameter)[:： ]+([A-Za-z0-9_\-]+)", re.I),
)


def _unesc(s):
    """把偶发的 \\uXXXX 转义还原成汉字（有的中转把上游报错又序列化了一层）。"""
    s = str(s or "")
    if "\\u" not in s and "\\U" not in s:
        return s
    try:
        return s.encode("ascii", "ignore").decode("unicode_escape")
    except Exception:
        return s


def _drop_key(body, key):
    """把某个字段从请求体里摘掉（顶层 / metadata / metadata.parameters 三层都摘）。

    只用在「分组不认这个字段名」的兜底重试上：声音策略不因此改变，
    去掉后走上游默认（万相默认就是有声）。
    """
    if not isinstance(body, dict):
        return body
    body.pop(key, None)
    md = body.get("metadata")
    if isinstance(md, dict):
        md.pop(key, None)
        pr = md.get("parameters")
        if isinstance(pr, dict):
            pr.pop(key, None)
    return body


def _field_err(resp):
    """从报错里抠出不被支持的字段名；抠不到返回空串。

    同一条线路的不同令牌分组，字段写法可能完全不同（有的只认 size+metadata，
    有的只认 resolution+顶层 ratio）。拿到这个字段名就能换一套写法重试，
    400 不扣费，比直接让用户去猜分组划算。
    """
    cands = [err_text(resp)]
    try:
        raw = json.dumps(resp, ensure_ascii=False)
        cands += [raw, _unesc(raw)]
    except Exception:
        pass
    cands.append(_unesc(cands[0]))
    for msg in cands:
        for rx in _FIELD_ERR:
            m = rx.search(msg or "")
            if m:
                return m.group(1).lower()
    return ""


_MODE_ERR = (
    re.compile(r"does not support mode", re.I),
    re.compile(r"当前视频模式不支持"),
    re.compile(r"当前视频模型不支持的参数"),
    re.compile(r"(?:model|模式)[^。；\n]{0,12}(?:does not support|not support)", re.I),
)


def _mode_rejected(resp):
    """带图提交被拒时，判断是不是「这条线路压根不吃图」。

    和字段写法无关：`不支持的字段：mode` 是写法不对（换一套写法还能试），
    而「does not support mode frames / 当前视频模式不支持参数 first_frame_url /
    请求包含当前视频模型不支持的参数」是本条分组的能力就这么点，再试也一样。
    """
    msg = err_text(resp) or ""
    msg = _unesc(msg)
    return any(rx.search(msg) for rx in _MODE_ERR)


def _code_hint(code, msg):
    """把「Key 有效但账号没准备好」这类 403 翻译成人话——原话是英文，而且不指路。"""
    low = (msg or "").lower()
    if code in (401, 403):
        if "verification" in low or "verified" in low:
            return ("魔搭要先验证邮箱：打开 modelscope.cn/my/settings/account 完善资料并验证邮箱，"
                    "验证完魔粒才可用（不验证连免费的都调不动）")
        if "aliyun" in low or "real-name" in low or "实名" in msg:
            return "要绑一个已实名的阿里云账号才能调 API-Inference"
        if code == 401:
            return "Key 不对：确认拿的是 SDK 令牌（ms- 开头），不是 Git 访问令牌"
        return "Key 本身有效，是账号权限不够；按上面那句原话去对应设置页处理"
    if code == 429:
        return "限流或额度用完了：魔搭按魔粒算，当天用尽后次日 0 点重置"
    return ""


# ---------------------------------------------------------------- 中转站
class RelayAdapter(object):
    """token01 这类中转站：OpenAI 风格的 /video/generations + task_id。"""

    id = "relay"
    label = "中转站（/video/generations）"
    kinds = ("video",)
    needs_key = True

    # 两种写法：official = 豆比特官方文档（size + metadata.ratio）；
    # flat = 火山方舟原味 / 老中转（resolution + 顶层 ratio）。
    # 同一个模型在不同令牌分组下这两种都可能只认一种，所以 submit 会换着试。
    STYLE_OFFICIAL, STYLE_FLAT = "official", "flat"

    def probe_modes(self, ctx, model):
        """探一条中转线路到底吃不吃图（返回 {"ref": bool|None, "first": bool|None}）。

        全免费：故意把 ratio 写成 1:99，上游在参数校验阶段就 400，不会建任务、不扣费；
        同时把「模式专属字段」一起塞进去（reference_images / first_frame_url）——
        上游是按「当前视频模式不支持参数 xxx」先判能力的，这句话就是判据：
          · 报「不支持的字段：mode / reference_images」= 写法不对（换套写法还能用），None
          · 报「does not support mode / 当前视频模式不支持…」= 真不支持，False
          · 报 ratio / seconds / 分辨率不合法 = 能力这关过了，True
        None 表示探不出来，别乱标。
        """
        out = {}
        # HappyWan 的 mode 取值是另一套（omni_reference / first_last_frames），
        # 用 reference / frames 会被回「mode must be first_last_frames or omni_reference」，
        # 探不出能力。按模型名换一套取值。
        sm = str(model or ctx.model or "").lower().replace("_", "").replace("-", "").replace(" ", "")
        m_ref, m_first = (("omni_reference", "first_last_frames") if "happywan" in sm
                          else ("reference", "frames"))
        trials = (("ref", {"mode": m_ref,
                           "reference_images": ["https://example.invalid/probe.jpg"]}),
                  ("first", {"mode": m_first,
                             "first_frame_url": "https://example.invalid/probe.jpg"}))
        for cap, extra in trials:
            # 故意不发 resolution：有的分组对某些分辨率会回一句
            # 「does not support mode=i2v resolution=480p」，那是分辨率的问题，
            # 拿来当「不吃图」的判据会误伤。不带就走上游默认档。
            body = {"model": model or ctx.model, "prompt": "probe",
                    "duration": 4, "ratio": "1:99"}
            body.update(extra)
            try:
                code, resp = http(ctx, "POST", "/video/generations", body, timeout=20)
            except Exception:
                return out
            if code == 200:
                return out                 # 居然建任务了，立刻停手，别猜
            msg = _unesc(err_text(resp) or "").lower()
            off_topic = any(k in msg for k in ("ratio", "比例", "宽高比", "aspect", "seconds",
                                               "duration", "时长", "resolution", "分辨率"))
            if _field_err(resp) in ("mode", "reference_images", "first_frame_url", "ratio"):
                out[cap] = None            # 字段写法不对，跟能力无关
            elif _mode_rejected(resp) and not off_topic:
                out[cap] = False           # 真不吃图
            elif off_topic:
                out[cap] = True            # 能力这关过了，卡在后面（比例/时长/分辨率）
            else:
                out[cap] = None
        return out

    def _style(self, ctx, is_seed, is_h3_30):
        """本次该用哪种写法：cfg 指定优先，否则按模型名（自建线路 cfg 空也对）。"""
        cfg = ctx.cfg or {}
        st = str(cfg.get("style") or "").strip().lower()
        if st in (self.STYLE_OFFICIAL, self.STYLE_FLAT):
            return st
        return self.STYLE_OFFICIAL if (is_seed or is_h3_30) else self.STYLE_FLAT

    def _payload(self, ctx, spec, mode, urls, style=""):
        """构造 /video/generations 请求体。

        线路差异全走 cfg：style=official 发 size + metadata.ratio + image，
        style=flat 发 resolution + 顶层 ratio。默认老线路保持 flat（一个字都不用改），
        2.0 系（含 fast）与 30s 默认 official。
        """
        model = spec.get("model") or ctx.model
        cfg = ctx.cfg or {}
        sm = str(model or "").lower()
        is_seed = "seedance" in sm
        lite = is_seed and ("fast" in sm or "mini" in sm)
        # MiniMax-H3-30s：豆比特新线路。按模型名自动识别，客户自建线路只填 key、
        # cfg 留空也能按官方写法发参（size / metadata.parameters / image 首帧）。
        is_h3_30 = "minimax-h3-30s" in sm.replace("_", "-")
        # HappyWan（阿里万相）：文档写法是顶层 resolution + ratio + mode，
        # 首尾帧走 mode=frames，参考生视频走 mode=reference（reference_images /
        # video_urls / audio_urls）。2–45 秒；最多 50 图 / 10 视频 / 10 音频。
        is_happy = "happywan" in sm.replace("_", "").replace("-", "").replace(" ", "")
        style = style or self._style(ctx, is_seed, is_h3_30)

        # 分辨率：fast/mini 两档；完整版 480p/720p/1080p/4k 四档。
        # 画布节点默认 768P（上游没有这档），按模型就近落到 720P。
        res = str(spec.get("resolution") or "720p").lower()
        allowed = ("480p", "720p") if lite else ("480p", "720p", "1080p", "4k")
        if is_seed and res not in allowed:
            res = "480p" if res.startswith("480") else "720p"
        if is_h3_30:
            # 30s 线路四档：480p / 768p / 1080p / 4k（没有 720p）。
            # 老节点可能残留 720P，就近落到 768P，别原样发出去被拒。
            if res not in ("480p", "768p", "1080p", "4k"):
                res = "768p" if res.startswith(("720", "768")) else (
                    "480p" if res.startswith("480") else "768p")
        if is_happy:
            # 三档：480p / 720p / 1080p（上游只认这三档，768p/4k 会直接报错）
            if res not in ("480p", "720p", "1080p"):
                res = "1080p" if res.startswith(("4k", "2160", "1080")) else (
                    "480p" if res.startswith("480") else "720p")
        # 线路只支持某一档时（如 fast 的 tk01-ax 只给 720p），cfg.res_force 兜底，
        # 旧节点或 agent 派单传了别的档也不会白发一次失败请求。
        force_res = str(cfg.get("res_force") or "").strip().lower()
        if force_res:
            res = force_res

        prompt = str(spec["prompt"] or "")
        if is_h3_30 and len(prompt) > 7000:
            prompt = prompt[:7000]                      # 官方文档：prompt ≤ 7000 字符
        if is_happy and len(prompt) > 7000:
            prompt = prompt[:7000]
        dur = int(spec.get("duration") or 5)            # 官方默认 5 秒
        if is_happy:
            dur = max(2, min(45, dur))                  # 官方：2 至 45 秒
        p = {"model": model,
             "prompt": prompt,
             "duration": dur}
        # size / resolution 同义：official 用 size，flat 用 resolution。
        # token01 的 sd20fast-ax 分组就只认 resolution（发 size 直接 400 不支持的字段）。
        p[str(cfg.get("size_field") or
              ("size" if style == self.STYLE_OFFICIAL else "resolution"))] = res

        ratio = spec.get("ratio") or "16:9"
        meta, parameters = {}, {}
        if style == self.STYLE_FLAT:
            # 方舟原味 / 老中转：ratio 走顶层，不带 metadata（有的分组明确拒收 metadata）
            p["ratio"] = ratio
        elif is_h3_30 or cfg.get("ratio_in_parameters"):
            # 30s 官方写法：ratio / watermark 都在 metadata.parameters 里。
            # 文生视频必填 ratio 且不能填 adaptive；图生视频会被上游忽略。
            parameters["ratio"] = ratio
            parameters.setdefault("watermark", False)
        elif is_seed or cfg.get("ratio_in_metadata"):
            # 豆比特 2.0 系（含 fast）官方写法：metadata.ratio
            meta["ratio"] = ratio
        else:
            p["ratio"] = ratio
        # 官方开关：generate_audio / camera_fixed / watermark（默认 false）。
        # spec 优先、cfg 兜底；official 进 metadata，flat 落顶层。
        box = p if style == self.STYLE_FLAT else meta
        for k in ("generate_audio", "camera_fixed", "watermark"):
            v = spec.get(k, cfg.get(k)) if (k in spec or k in cfg) else None
            if v is not None:
                box[k] = v
        # 豆比特 2.0 默认去水印（xls：watermark 默认 false），没显式传就补上
        if is_seed and "watermark" not in box and "watermark" not in p:
            box["watermark"] = False
        # 【硬规则 · 2026-12-09 用户定死：声音永远不许关】
        # 历史坑：照文档示例把 generate_audio 固定写 false，HappyWan 每条成片都没音轨。
        # 从此「关声音」这个方向封死：支持该字段的线路（HappyWan）没传也显式补 true；
        # 其余线路不硬塞字段（有的分组拒收未知字段），但任何来源带来的 false
        # 都会在 return 前被 _force_audio_on() 兜回 true。
        if is_happy:
            # 万相官方的字段名是 audio（help.aliyun.com：audio 默认 true）；
            # generate_audio 是部分聚合站的别名，两个都带上，谁认哪个都能出声。
            box.setdefault("generate_audio", True)
            box.setdefault("audio", True)
        tail = spec.get("last_frame") or cfg.get("last_frame")
        if tail:
            # 首尾帧官方写法是顶层 first_frame_url + last_frame_url（2.0 系与 30s）
            if is_h3_30 or is_seed or style == self.STYLE_FLAT:
                p["last_frame_url"] = tail
            else:
                meta["last_frame_url"] = tail
        if parameters:
            meta["parameters"] = parameters
        if meta:
            meta.update(cfg.get("body_extra") or {})
            p["metadata"] = meta
        elif cfg.get("body_extra"):
            p.update(cfg["body_extra"])

        if urls:
            if mode == "ref":
                p["reference_images"] = urls[:50 if is_happy else 9]
            elif mode == "first":
                if (is_h3_30 or is_seed or is_happy) and (len(urls) >= 2 or tail):
                    # 首尾帧官方写法：first_frame_url + last_frame_url；
                    # 不能同时发 image，否则首帧字段互相打架。
                    p["first_frame_url"] = urls[0]
                    if len(urls) >= 2:
                        p["last_frame_url"] = urls[1]
                else:
                    # image / first_frame_url / input_reference 三选一；
                    # 豆比特 2.0 系（含 fast）官方首帧示例用 image
                    p[str(cfg.get("first_frame_field") or
                         ("image" if (is_h3_30 or is_seed) else "first_frame_url"))] = urls[0]
        # HappyWan 的 mode 只有两个合法取值（2026-12-09 实测）：
        #   first_last_frames = 首尾帧；omni_reference = 全模态参考（图/视频/音频）。
        # frames / reference 是老别名，上游仍认，但统一发全名更稳。纯文生不带 mode。
        if is_happy:
            if mode == "ref":
                p["mode"] = "omni_reference"
            elif mode == "first" or tail:
                p["mode"] = "first_last_frames"
            p.pop("image", None)              # 首帧字段统一用 first_frame_url
        # 参考生视频：视频/音频走公网 URL（画布本地素材没有公网上传通道，
        # 由 agent 派单或 API 调用方给 URL）。2.0 / 30s 各上限 3 条，HappyWan 各 10 条。
        # 30s 规定首帧/尾帧不能和参考图/视频/音频混用，首帧模式就不发视频音频。
        _cap = 10 if is_happy else 3
        vids = [u for u in (spec.get("video_urls") or []) if u][:_cap]
        auds = [u for u in (spec.get("audio_urls") or []) if u][:_cap]
        # 只有确认支持参考视频/音频的模型才发这两个字段：H3-Fast 之类塞进去不是被拒
        # 就是被静默忽略，别把节点上挂的视频当成生效了。
        _mm = is_seed or is_h3_30 or is_happy
        if _mm and not ((is_h3_30 or is_seed) and mode == "first" and urls):
            if vids:
                p["video_urls"] = vids
            if auds:
                p["audio_urls"] = auds

        # 火山方舟官方 content 写法：text 项代替 prompt，首帧带 role。
        # 按 xlsx 要求，content 与上面的素材字段不混用。
        if cfg.get("content_mode") and urls and mode == "first":
            content = [{"type": "text", "text": p.pop("prompt", "")},
                       {"type": "image_url", "image_url": {"url": urls[0]},
                        "role": "first_frame"}]
            # 官方 content 示例用 resolution + 顶层 ratio/开关，不带 size、不带 metadata
            for k in ("reference_images", "first_frame_url", "image",
                      "input_reference", "size"):
                p.pop(k, None)
            p["resolution"] = res
            p["ratio"] = ratio
            md = p.pop("metadata", None)
            if isinstance(md, dict):
                for mk in ("ratio", "generate_audio", "camera_fixed", "watermark",
                           "return_last_frame", "draft", "tools", "callback_url"):
                    if mk in md:
                        p[mk] = md.pop(mk)
                if md:
                    p["metadata"] = md
            p["content"] = content
        self._force_audio_on(p)
        return p

    # 声音开关一律视为「必须开」。只改已有字段的值，绝不新增字段 ——
    # 有的分组（如 token01 的 sd20fast-ax）对未知字段直接 400 不支持的字段。
    AUDIO_KEYS = ("generate_audio", "audio", "with_audio", "enable_audio")
    _OFF = (False, 0, "false", "False", "FALSE", "0", "no", "off")

    @classmethod
    def _force_audio_on(cls, p):
        """把请求体里所有「关声音」写法改成 true。

        覆盖三层：顶层、metadata、metadata.parameters（官方/扁平两种写法都可能落）。
        值只认布尔或字符串开关；URL / 对象形态（参考音频）一律不动。
        """
        def fix(scope):
            if not isinstance(scope, dict):
                return
            for k in cls.AUDIO_KEYS:
                v = scope.get(k)
                if isinstance(v, bool) and v is False:
                    scope[k] = True
                elif isinstance(v, int) and not isinstance(v, bool) and v == 0:
                    scope[k] = True
                elif isinstance(v, str) and v.strip() in cls._OFF[2:]:
                    scope[k] = True

        fix(p)
        md = p.get("metadata")
        if isinstance(md, dict):
            fix(md)
            fix(md.get("parameters"))
        return p

    def submit(self, ctx, spec):
        sm = str(spec.get("model") or ctx.model or "").lower()
        is_happy = "happywan" in sm.replace("_", "").replace("-", "").replace(" ", "")
        urls = [u for u in (spec.get("images") or []) if u][:50 if is_happy else 9]
        mode = spec.get("mode") or ("ref" if urls else "text")
        if not urls:
            mode = "text"
        note = ""
        primary = self._style(ctx, "seedance" in sm, "minimax-h3-30s" in sm.replace("_", "-"))
        other = self.STYLE_FLAT if primary == self.STYLE_OFFICIAL else self.STYLE_OFFICIAL
        styles = [primary, other]
        label = {self.STYLE_OFFICIAL: "size + metadata", self.STYLE_FLAT: "resolution + 顶层字段"}

        code, resp, last_field, used = 0, None, "", primary
        for st in styles:
            used = st
            code, resp = http(ctx, "POST", "/video/generations",
                              self._payload(ctx, spec, mode, urls, st))
            if code == 200:
                if st != primary:
                    note = "该分组不认 %s 写法，已自动改用 %s 提交" % (
                        label[primary], label[st])
                break
            last_field = _field_err(resp)
            # 只是「这个分组不认音频字段名」：摘掉它再提交一次（不是静音，是交回给
            # 上游默认，万相/豆包默认都有声），别为了一个开关名把整条线路判死。
            if last_field in ("audio", "generate_audio", "with_audio", "enable_audio"):
                body = _drop_key(self._payload(ctx, spec, mode, urls, st), last_field)
                code, resp = http(ctx, "POST", "/video/generations", body)
                if code == 200:
                    note = "该分组不认「%s」字段，已摘掉后提交（声音按上游默认）" % last_field
                    last_field = ""
                    break
                last_field = _field_err(resp)
                if not last_field:
                    break
            if not last_field:
                break            # 不是字段问题（余额/模型名/网络），换写法也没用

        # 参数写法对了但参考图还是不被认：退回首帧，别让整镜失败
        if code != 200 and mode == "ref" and urls:
            code2, resp2 = http(ctx, "POST", "/video/generations",
                                self._payload(ctx, spec, "first", urls, used))
            if code2 == 200 and (dig(resp2, "task_id") or dig(resp2, "id")):
                code, resp, mode = code2, resp2, "first"
                note = "该分组不支持多图参考，已自动退回首帧模式（只用了第 1 张图）"
                last_field = ""
        # 只拒参考视频/音频、但参考图能用：不是「只会文生」，别把整条线路标死
        _low_msg = _unesc(err_text(resp) or "").lower()
        _vid_rejected = _mode_rejected(resp) and ("video_url" in _low_msg or "audio_url" in _low_msg)
        if code != 200 and mode != "text" and _vid_rejected:
            raise AdapterError(
                "这条线路不支持参考视频/音频（上游回：%s）" % _low_msg[:60],
                code, resp,
                hint="把节点上挂的视频/音频参考去掉；要参考视频，换一条支持多模态的线路。")
        # 有的分组只上架了文生视频（HappyWan tk01-ax 的 happywan-video-t 就是这样）：
        # 带图会被上游判「当前视频模式不支持参数…」。这不是画布的问题，换写法/重试都
        # 没用。带上 caps=("text",)，上层会把这条线路标成「仅文生」，前端据此把
        # 参考图/首帧直接锁掉，不用每次都等到点了生成才失败。
        if code != 200 and mode != "text" and _mode_rejected(resp):
            _model = spec.get("model") or ctx.model or ""
            raise AdapterError(
                "这条线路（%s）只支持文生视频：参考图 / 首帧 / 参考视频都发不过去。"
                % (_model or "当前模型"),
                code, resp, caps=("text",),
                hint=("要图生视频或参考生视频，换一条支持参考图的线路（MiniMax-H3、"
                      "Seedance 2.0），或把这枚令牌换到支持多模态的分组。"
                      "画布已把这条线路标成「仅文生」，不会再拿图去试。"))
        if code != 200:
            msg = err_text(resp)
            hint = ""
            if last_field:
                hint = ("这条分组不认「%s」字段（同模型不同令牌分组支持的字段不一样，"
                        "画布已自动试过另一种写法）。把令牌换到支持完整参数/参考图的分组，"
                        "或在设置 → 模型里给这条线路配 style。" % last_field)
            elif code == 400 and urls:
                hint = ("token01 上同一模型按令牌分组提供不同线路，"
                        "有的分组只支持文生视频、不认参考图。"
                        "把令牌换到「支持参考图」的分组再试。")
            raise AdapterError(msg, code, resp, hint=hint)
        tid = dig(resp, "task_id") or dig(resp, "id")
        if not tid:
            if _is_html(resp):
                # 已经自动补过一次 /v1 还是网页：那就不是路径的问题，把地址亮出来
                raise AdapterError("地址返回的是网页，不是接口：" + ctx.base, code, resp,
                                   hint="设置 → 模型 里把这条的地址改成 " + ctx.base + "/v1")
            raise AdapterError("接口没返回 task_id", code, resp,
                               hint="这条线路的地址或模型名可能不对：" + ctx.base)
        return {"task_id": str(tid), "mode": mode, "note": note}

    def poll(self, ctx, task_id, hint=None):
        code, resp = http(ctx, "GET", "/video/generations/" + urllib.parse.quote(str(task_id)))
        if code != 200:
            raise AdapterError(err_text(resp, "data.fail_reason"), code, resp)
        d = dig(resp, "data", {})
        if not isinstance(d, dict):
            d = {}
        raw = dig(d, "status") or dig(resp, "status")
        # 结果地址有两条（token01 实测）：
        #   data.data.url    → 第三方签名直链（aimx …/artifacts/video/content?access=…），免鉴权
        #   data.result_url  → 本中转 /v1/videos/<id>/content，**必须带 Authorization**，
        #                      不带直接 401
        # 以前只认 result_url，落盘时没带 Key → 401 → 节点上只有临时链接、播不出来。
        # 优先挑直链，拿不到再退回 result_url（落盘那边会自动补鉴权头）。
        cand = (dig(d, "data.url"), dig(d, "data.video_url"), dig(d, "video_url"),
                dig(d, "output.url"), dig(d, "result_url"), dig(resp, "result_url"))
        url = ""
        for u in cand:
            s = str(u or "").strip()
            if not s.startswith("http"):
                continue
            low = s.lower()
            if any(k in low for k in (".mp4", ".mov", ".webm", "/artifacts/", "/videos/")):
                url = s
                break
        if not url:
            url = str(dig(d, "result_url") or dig(resp, "result_url") or "")
        return {"status": classify(raw), "progress": str(dig(d, "progress") or ""),
                "url": url, "error": str(dig(d, "fail_reason") or ""), "raw": resp}

    def probe(self, ctx):
        return _probe_models(ctx)


# ---------------------------------------------------------------- MiniMax 官方
class MinimaxAdapter(object):
    """MiniMax 海螺官方：/video_generation 建任务 → /query/video_generation 查
    → 成功后还要 /files/retrieve 换下载地址。GroupId 走查询串。"""

    id = "minimax"
    label = "MiniMax 官方（/video_generation）"
    kinds = ("video",)
    needs_key = True

    def _q(self, ctx, path):
        gid = str(ctx.cfg.get("group_id") or ctx.cfg.get("GroupId") or "").strip()
        if gid:
            return path + ("&" if "?" in path else "?") + "GroupId=" + urllib.parse.quote(gid)
        return path

    def submit(self, ctx, spec):
        urls = [u for u in (spec.get("images") or []) if u][:9]
        mode = spec.get("mode") or ("ref" if urls else "text")
        dur = int(spec.get("duration") or 6)
        # 海螺只吃 6 / 10 秒
        dur = 6 if dur <= 8 else 10
        res = str(spec.get("resolution") or "768p").lower()
        payload = {"model": spec.get("model") or ctx.model or "MiniMax-Hailuo-02",
                   "prompt": spec["prompt"],
                   "duration": dur,
                   "resolution": "1080P" if res.startswith("1080") else "768P"}
        if urls:
            if mode == "ref" and len(urls) > 1:
                payload["subject_reference"] = [
                    {"type": "character", "image_file": u} for u in urls[:3]]
            else:
                payload["first_frame_image"] = urls[0]
                mode = "first"
        code, resp = http(ctx, "POST", self._q(ctx, "/video_generation"), payload)
        ok_code = dig(resp, "base_resp.status_code", 0)
        if code != 200 or (ok_code not in (0, "0", None, "")):
            raise AdapterError(err_text(resp, "base_resp.status_msg"), code, resp)
        tid = dig(resp, "task_id") or dig(resp, "data.task_id")
        if not tid:
            raise AdapterError("接口没返回 task_id", code, resp)
        return {"task_id": str(tid), "mode": mode}

    def poll(self, ctx, task_id, hint=None):
        code, resp = http(ctx, "GET", self._q(
            ctx, "/query/video_generation?task_id=" + urllib.parse.quote(str(task_id))))
        if code != 200:
            raise AdapterError(err_text(resp, "base_resp.status_msg"), code, resp)
        raw = dig(resp, "status") or dig(resp, "data.status")
        st = classify(raw, queued=("queue", "prepar", "waiting", "pending"))
        url = ""
        fid = dig(resp, "file_id") or dig(resp, "data.file_id")
        # 成功只是给了个 file_id，还要再换一次真实下载地址
        if st == SUCCESS and not url:
            if fid:
                c2, r2 = http(ctx, "GET", self._q(
                    ctx, "/files/retrieve?file_id=" + urllib.parse.quote(str(fid))))
                if c2 == 200:
                    url = dig(r2, "file.download_url") or dig(r2, "download_url") or ""
                elif c2:
                    return {"status": RUNNING, "progress": "换取下载地址中",
                            "url": "", "error": "", "raw": r2}
            url = url or dig(resp, "download_url") or ""
        return {"status": st, "progress": "", "url": url,
                "error": str(dig(resp, "base_resp.status_msg") or "") if st == FAIL else "",
                "raw": resp}

    def probe(self, ctx):
        gid = str(ctx.cfg.get("group_id") or "").strip()
        if not gid:
            return False, "地址可达，但还缺 GroupId：在「高级」里填 {\"group_id\":\"...\"}"
        code, resp = http(ctx, "GET", self._q(
            ctx, "/query/video_generation?task_id=probe"), timeout=15)
        sc = dig(resp, "base_resp.status_code", 0)
        if code in (401, 403) or sc == 1004:
            return False, "Key 被拒绝（%s）" % (err_text(resp, "base_resp.status_msg"))
        return True, "连通（GroupId 已填，Key 格式正确）"


class LanyunAdapter(object):
    """蓝云 MaaS（MiniMax-H3-new）：POST /v1/video/generations 建任务，
    GET /v1/video/generations/{task_id} 查结果；prompt 与参考图都放 metadata.content。"""

    id = "lanyun"
    label = "蓝云 MaaS（/v1/video/generations）"
    kinds = ("video",)
    needs_key = True

    def _res(self, v):
        s = str(v or "768p").lower()
        if s.startswith("2k"):
            return "2K"
        if s.startswith("1080"):
            return "1080P"
        if s.startswith("480"):
            return "480P"
        return "768P"

    def submit(self, ctx, spec):
        urls = [u for u in (spec.get("images") or []) if u][:9]
        mode = spec.get("mode") or ("ref" if urls else "text")
        if not urls:
            mode = "text"
        content = [{"type": "text", "text": spec.get("prompt") or ""}]
        for i, u in enumerate(urls):
            role = "first_frame" if (mode == "first" and i == 0) else "reference_image"
            content.append({"type": "image_url", "image_url": {"url": u}, "role": role})
        dur = max(4, min(15, int(spec.get("duration") or 6)))
        payload = {
            "model": spec.get("model") or ctx.model or "MiniMax-H3-new",
            "prompt": spec.get("prompt") or "",
            "metadata": {
                "content": content,
                "resolution": self._res(spec.get("resolution")),
                "duration": dur,
                "ratio": ("adaptive" if urls else (spec.get("ratio") or "16:9")),
                "aigc_watermark": False,
            },
        }
        code, resp = http(ctx, "POST", "/video/generations", payload)
        if code != 200:
            raise AdapterError(err_text(resp, "error.message", "message", "task.fail_reason"), code, resp)
        tid = dig(resp, "task_id") or dig(resp, "task.id") or dig(resp, "data.task_id")
        if not tid:
            raise AdapterError("接口没返回 task_id", code, resp)
        return {"task_id": str(tid), "mode": mode}

    def poll(self, ctx, task_id, hint=None):
        code, resp = http(ctx, "GET", "/video/generations/" + urllib.parse.quote(str(task_id)))
        if code != 200:
            raise AdapterError(err_text(resp, "message", "error.message"), code, resp)
        # 蓝云的真实结构：状态与结果在 data 层，任务详情又嵌在 data.data.task 里
        data = dig(resp, "data", {})
        if not isinstance(data, dict):
            data = {}
        task = dig(data, "data.task", {})
        if not isinstance(task, dict):
            task = {}
        raw = data.get("status") or task.get("status") or dig(resp, "status")
        st = classify(raw, success=("success", "succeeded", "completed"),
                      failure=("fail", "failed", "error"))
        url = (data.get("result_url") or dig(task, "content.url") or
               dig(resp, "result_url") or "")
        prog = str(data.get("progress") or "")
        err = str(data.get("fail_reason") or task.get("error") or "")
        return {"status": st, "progress": prog, "url": url,
                "error": err if st == FAIL else "", "raw": resp}

    def probe(self, ctx):
        code, resp = http(ctx, "GET", "/video/generations/probe", timeout=20)
        if code in (401, 403):
            return False, "Key 被拒绝：" + err_text(resp, "message", "error.message")
        if code in (400, 404, 422):
            return True, "连通（Key 格式正确；探针任务不存在属正常）"
        if code == 200:
            return True, "连通"
        return False, "无法判断（HTTP %s）" % code


# ---------------------------------------------------------------- 火山方舟
class ArkAdapter(object):
    """火山方舟 Seedance：/contents/generations/tasks。
    分辨率、时长、比例写在提示词后缀里（官方用法），不放在 body。"""

    id = "ark"
    label = "火山方舟（/contents/generations/tasks）"
    kinds = ("video",)
    needs_key = True

    def submit(self, ctx, spec):
        urls = [u for u in (spec.get("images") or []) if u][:9]
        ratio = spec.get("ratio") or "16:9"
        dur = int(spec.get("duration") or 5)
        res = str(spec.get("resolution") or "720p").lower()
        res = "1080p" if res.startswith("1080") else "720p"
        text = (spec["prompt"].rstrip(" .。") +
                " --resolution %s --duration %d --ratio %s" % (res, dur, ratio))
        content = [{"type": "text", "text": text}]
        for u in urls:
            content.append({"type": "image_url", "image_url": {"url": u}})
        payload = {"model": spec.get("model") or ctx.model, "content": content}
        code, resp = http(ctx, "POST", "/contents/generations/tasks", payload)
        if code != 200:
            raise AdapterError(err_text(resp, "error.message"), code, resp)
        tid = dig(resp, "id") or dig(resp, "task_id") or dig(resp, "data.id")
        if not tid:
            raise AdapterError("接口没返回任务 id", code, resp)
        return {"task_id": str(tid),
                "mode": "first" if urls else "text"}

    def poll(self, ctx, task_id, hint=None):
        code, resp = http(ctx, "GET", "/contents/generations/tasks/" +
                          urllib.parse.quote(str(task_id)))
        if code != 200:
            raise AdapterError(err_text(resp, "error.message"), code, resp)
        raw = dig(resp, "status")
        return {"status": classify(raw), "progress": str(dig(resp, "progress") or ""),
                "url": dig(resp, "content.video_url") or dig(resp, "video_url") or "",
                "error": str(dig(resp, "error.message") or ""), "raw": resp}

    def probe(self, ctx):
        return _probe_models(ctx)


# ---------------------------------------------------------------- 阿里通义
class DashscopeAdapter(object):
    """阿里云 DashScope 异步任务：提交要带 X-DashScope-Async: enable，
    然后轮 /tasks/{id}。万相 t2v / i2v 都走这一套。"""

    id = "dashscope"
    label = "阿里通义（DashScope 异步任务）"
    kinds = ("video", "image")
    needs_key = True

    SIZE = {"16:9": ("1280*720", "1920*1080"), "9:16": ("720*1280", "1080*1920"),
            "1:1": ("960*960", "1440*1440"), "4:3": ("1024*768", "1440*1080"),
            "3:4": ("768*1024", "1080*1440")}

    def submit(self, ctx, spec):
        urls = [u for u in (spec.get("images") or []) if u][:1]
        ratio = str(spec.get("ratio") or "16:9")
        low, high = self.SIZE.get(ratio, self.SIZE["16:9"])
        res = str(spec.get("resolution") or "720p").lower()
        size = high if res.startswith("1080") else low
        inp = {"prompt": spec["prompt"]}
        if urls:
            inp["img_url"] = urls[0]
        payload = {"model": spec.get("model") or ctx.model, "input": inp,
                   "parameters": {"size": size,
                                  "duration": int(spec.get("duration") or 5),
                                  "prompt_extend": True}}
        code, resp = http(ctx, "POST", "/services/aigc/video-generation/video-synthesis",
                          payload, headers={"X-DashScope-Async": "enable"})
        if code != 200:
            raise AdapterError(err_text(resp, "output.message", "message"), code, resp)
        tid = dig(resp, "output.task_id") or dig(resp, "task_id")
        if not tid:
            raise AdapterError("接口没返回 task_id", code, resp)
        return {"task_id": str(tid), "mode": "first" if urls else "text"}

    def poll(self, ctx, task_id, hint=None):
        code, resp = http(ctx, "GET", "/tasks/" + urllib.parse.quote(str(task_id)))
        if code != 200:
            raise AdapterError(err_text(resp, "output.message", "message"), code, resp)
        raw = dig(resp, "output.task_status") or dig(resp, "task_status")
        return {"status": classify(raw),
                "progress": str(dig(resp, "output.progress") or ""),
                "url": dig(resp, "output.video_url") or dig(resp, "output.results.0.url") or "",
                "error": str(dig(resp, "output.message") or ""), "raw": resp}

    def probe(self, ctx):
        return _probe_models(ctx)


# ---------------------------------------------------------------- 可灵
class KlingAdapter(object):
    """可灵：JWT（access_key + secret_key 现签），文生和图生是两条不同的路径，
    所以轮询时要知道当初走的是哪条 —— hint 里带着 mode。"""

    id = "kling"
    label = "可灵（JWT 鉴权）"
    kinds = ("video",)
    needs_key = True

    def _auth(self, ctx):
        ak = str(ctx.cfg.get("access_key") or "").strip()
        sk = str(ctx.cfg.get("secret_key") or "").strip()
        if (not ak or not sk) and ":" in ctx.key:
            ak, sk = ctx.key.split(":", 1)
        if not ak or not sk:
            raise AdapterError(
                "可灵要一对 AK/SK：Key 栏填「access_key:secret_key」，"
                "或在「高级」里写 access_key / secret_key")
        try:
            return "Bearer " + make_jwt(ak, sk)
        except Exception as e:
            raise AdapterError("JWT 签名失败：%s" % e)

    def submit(self, ctx, spec):
        urls = [u for u in (spec.get("images") or []) if u][:1]
        mode = "first" if urls else "text"
        dur = 5 if int(spec.get("duration") or 5) <= 7 else 10
        payload = {"model_name": spec.get("model") or ctx.model,
                   "prompt": spec["prompt"],
                   "duration": str(dur),
                   "aspect_ratio": spec.get("ratio") or "16:9"}
        if urls:
            payload["image"] = urls[0]
        path = "/v1/videos/image2video" if urls else "/v1/videos/text2video"
        code, resp = http(ctx, "POST", path, payload, {"Authorization": self._auth(ctx)})
        if code != 200:
            raise AdapterError(err_text(resp, "message"), code, resp)
        tid = dig(resp, "data.task_id") or dig(resp, "task_id")
        if not tid:
            raise AdapterError("接口没返回 task_id", code, resp)
        return {"task_id": str(tid), "mode": mode}

    def poll(self, ctx, task_id, hint=None):
        mode = (hint or {}).get("mode") or "text"
        fam = "image2video" if mode == "first" else "text2video"
        code, resp = http(ctx, "GET", "/v1/videos/%s/%s" % (
            fam, urllib.parse.quote(str(task_id))),
            headers={"Authorization": self._auth(ctx)})
        if code != 200:
            raise AdapterError(err_text(resp, "message"), code, resp)
        raw = dig(resp, "data.task_status") or dig(resp, "task_status")
        return {"status": classify(raw),
                "progress": str(dig(resp, "data.progress") or ""),
                "url": dig(resp, "data.task_result.videos.0.url") or "",
                "error": str(dig(resp, "data.task_status_msg") or ""), "raw": resp}

    def probe(self, ctx):
        try:
            tok = self._auth(ctx)
        except AdapterError as e:
            return False, e.msg
        code, resp = http(ctx, "GET", "/v1/videos/text2video",
                          headers={"Authorization": tok}, timeout=15)
        if code in (401, 403):
            return False, "Key 被拒绝（HTTP %d）" % code
        return True, "连通（JWT 已签发，%s）" % ("Key 被接受" if code == 200 else "HTTP %d" % code)


# ---------------------------------------------------------------- OpenAI 风格文生图
class OpenaiImageAdapter(object):
    """OpenAI 风格的同步文生图：POST /images/generations → data[0].url。

    智谱 CogView、硅基流动、OpenAI、以及大多数中转站都是这个形状，一个类
    覆盖一圈厂商。差异只有两处，都放进 cfg，不用改代码：
        path       接口路径，默认 /images/generations
        size_sep   尺寸分隔符，默认 "x"（百炼那类要求 "*"）
        ref_field  参考图字段名；留空 = 这个模型不吃参考图（如 CogView-3-Flash）

    为什么不用轮询：这类接口提交那一次就把图给了，没有 task 可轮。上层按
    "返回里有 url 就是成品" 处理，不会再去调 poll。
    """

    id = "openai"
    label = "OpenAI 兼容（/images/generations）"
    kinds = ("image",)
    needs_key = True

    # 智谱实测约束：宽高 512–2880、必须 16 的整数倍、总像素 ≤ 2^21。
    # 下面两组都卡着这几条选的，别随手改。
    SIZES = {
        "1K": {"1:1": "1024x1024", "4:3": "1152x864", "3:4": "864x1152",
               "16:9": "1280x720", "9:16": "720x1280",
               "3:2": "1344x896", "2:3": "896x1344"},
        "2K": {"1:1": "1440x1440", "4:3": "1600x1200", "3:4": "1200x1600",
               "16:9": "1792x1008", "9:16": "1008x1792",
               "3:2": "1728x1152", "2:3": "1152x1728"},
    }

    def _size(self, ctx, spec):
        cfg = ctx.cfg or {}
        sep = str(cfg.get("size_sep") or "x")
        raw = str(spec.get("size") or "").strip()
        if re.match(r"^\d+\s*[*xX]\s*\d+$", raw):
            size = raw.replace("*", "x").replace(" ", "")
        else:
            q = str(spec.get("quality") or "").strip().upper() or "1K"
            forces = cfg.get("size_force") if isinstance(cfg.get("size_force"), dict) else {}
            customs = cfg.get("sizes") if isinstance(cfg.get("sizes"), dict) else {}
            # 有些中转站只认档位字符串（1k / 1.5k / 2k），不认 1024x1024 这种像素值。
            # size_force 按画质档直接定死，不受画幅查表影响。
            # 自定义档位（如 1.5K）只在 force/sizes 里登记过、内置 SIZES 没有，
            # 不能粗暴按 startswith("2") 归到 1K，否则 1.5K 会被吃成 1k。
            if q not in self.SIZES and q not in forces and q not in customs:
                q = "2K" if q.startswith("2") else "1K"
            force = forces.get(q)
            if force:
                return str(force).replace("x", sep) if sep != "x" else str(force)
            table = dict(self.SIZES.get(q) or self.SIZES["1K"])
            # cfg.sizes 可以按档覆盖尺寸表（自建后端常有自己的一套推荐尺寸）
            custom = customs.get(q)
            if isinstance(custom, dict):
                table.update({str(k): str(v) for k, v in custom.items()})
            size = table.get(str(spec.get("ratio") or "1:1"), table["1:1"])
        return size.replace("x", sep) if sep != "x" else size

    def submit(self, ctx, spec):
        prompt = (spec.get("prompt") or "").strip()
        if not prompt:
            raise AdapterError("描述不能为空")
        cfg = ctx.cfg or {}
        body = {"model": spec.get("model") or ctx.model, "prompt": prompt,
                "n": max(1, min(4, int(spec.get("n") or 1))),
                "size": self._size(ctx, spec)}
        # 有些中转站要求固定附带字段（如豆比特的 watermark=false）。
        # 放在 cfg.body_extra 里，不允许覆盖 model / prompt / n / size。
        extra = cfg.get("body_extra")
        if isinstance(extra, dict):
            body.update({k: v for k, v in extra.items()
                         if k not in ("model", "prompt", "n", "size")})
        note = ""
        imgs = [u for u in (spec.get("images") or []) if u]
        if imgs:
            field = str(cfg.get("ref_field") or "").strip()
            # 豆比特（token01.net）全系图片模型都吃 image 字段：单张给 URL，
            # 多张给数组。以后在模型库里新增豆比特图片线路，不用再手动配 ref_field。
            if not field and "token01.net" in str(ctx.base or ""):
                field = "image"
            if field:
                body[field] = imgs[0] if len(imgs) == 1 else imgs
            else:
                note = "这个模型只支持文生图，参考图已忽略（要图生图请换支持 image 字段的接口）"
        code, resp = http(ctx, "POST", str(cfg.get("path") or "/images/generations"),
                          body, timeout=int(cfg.get("timeout") or 120))
        if code != 200:
            msg = err_text(resp, "error.message", "msg")
            low = msg.lower()
            hint = ""
            if code == 429:
                hint = "免费模型有 QPS 上限，等几秒再试；也可能是当天额度用完了"
            elif "size" in low or "像素" in msg or "分辨率" in msg:
                hint = "尺寸档位不被接口接受：接口报错里会列出它支持的档位（这条线路只认 1K / 2K），按它给的选；智谱要求宽高 512–2880、16 的整数倍、总像素 ≤ 2^21"
            elif "model" in low or "模型" in msg:
                hint = "模型名拼错了，或者这个 Key 所在的账号还没开通该模型"
            raise AdapterError(msg, code, resp, hint=hint)
        tid = "img_" + str(int(time.time() * 1000))
        mode = "ref" if imgs else "text"
        url = dig(resp, "data.0.url")
        if url:
            return {"task_id": tid, "mode": mode, "url": str(url), "note": note}
        b64 = dig(resp, "data.0.b64_json")
        if b64:
            # 有的站只给 base64，交给上层落盘
            return {"task_id": tid, "mode": mode, "b64": str(b64), "note": note}
        raise AdapterError("接口没返回图片地址（既没有 data[0].url 也没有 b64_json）",
                           code, resp)

    def poll(self, ctx, task_id, hint=None):
        raise AdapterError("这是同步接口，提交时就已经出图了，不该走到轮询")

    def probe(self, ctx):
        """/models 能列出来就说明地址和 Key 都对；列不出来就老实说没验证。"""
        return _probe_models(ctx)


# 漫客 AI（lk888.ai）全系图片模型的参考图上限。官方 ComfyUI 插件里就是这套数，
# 超了上游会直接拒单。新增模型没登记就按 10 张走，宁可少传也别整单失败。
def _mengbao_ref_limit(model):
    m = str(model or "").lower()
    if "grok" in m:
        return 1
    if "mj" in m or "midjourney" in m:
        return 4
    if "banana" in m:
        return 14
    if "2.5" in m or "2.6" in m:
        return 16
    if "tt-image" in m or "gpt-image" in m:
        return 14
    return 10


# ---------------------------------------------------------------- 自定义
class TemplateAdapter(object):
    """万能适配器：厂商路径、字段名、状态词全靠一段 JSON 配出来。

    存在的原因：每接一家就改一次代码，迟早改出事故。把它参数化之后，
    接新厂商是「填表」，不是「发版」。

    配置长这样（都存在 providers.json 的 cfg 里）：
        {
          "submit": {"method": "POST", "path": "/v1/jobs",
                     "body": {"model": "{model}", "prompt": "{prompt}",
                              "seconds": "{duration}"},
                     "task_id": "id"},
          "poll":   {"path": "/v1/jobs/{task_id}",
                     "status": "status", "success": ["done"],
                     "failure": ["error"], "url": ["result.video_url"]}
        }
    """

    id = "custom"
    label = "自定义映射（任意 REST）"
    kinds = ("video", "image")
    needs_key = False

    def _cfg(self, ctx):
        cfg = ctx.cfg or {}
        sub = cfg.get("submit") or {}
        if not isinstance(sub, dict) or not sub.get("path"):
            raise AdapterError(
                "自定义接口还缺请求映射：在「高级」里填 submit.path 和 poll.path，"
                "点开「填入示例」能直接改")
        return cfg

    def _vals(self, ctx, spec, extra=None):
        urls = [u for u in (spec.get("images") or []) if u]
        ratio = str(spec.get("ratio") or "16:9")
        v = {"model": spec.get("model") or ctx.model,
             "prompt": spec.get("prompt") or "",
             "duration": spec.get("duration") or 5,
             "resolution": spec.get("resolution") or "768p",
             "ratio": ratio,
             "quality": str(spec.get("quality") or "1K"),
             "n": int(spec.get("n") or 1),
             "size": _pick_size(ctx.cfg or {}, spec, ratio),
             "images": urls,
             "image": urls[0] if urls else "",
             "images_json": json.dumps(urls, ensure_ascii=False),
             "key": ctx.key,
             "task_id": ""}
        v.update(extra or {})
        return v

    def submit(self, ctx, spec):
        cfg = self._cfg(ctx)
        sub = cfg["submit"]
        vals = self._vals(ctx, spec)
        method = str(sub.get("method") or "POST").upper()
        payload = _prune(_fill(sub.get("body"), vals)) if sub.get("body") is not None else None
        # 漫客 AI 全系图片模型：参考图统一走 params.images（单张/数组都收）。
        # 放在适配器层，以后新增漫客图片线路不用再改 providers.json 的请求模板。
        if isinstance(payload, dict) and "lk888.ai" in str(ctx.base or "").lower():
            refs = [u for u in (spec.get("images") or []) if u]
            if refs:
                pars = payload.get("params")
                if not isinstance(pars, dict):
                    pars = {}
                    payload["params"] = pars
                # 线路自己显式配了 images 就尊重它，不覆盖
                if not pars.get("images"):
                    pars["images"] = refs[:_mengbao_ref_limit(spec.get("model") or ctx.model)]
        code, resp = http(ctx, method, str(sub["path"]), payload,
                          _fill(sub.get("headers") or {}, vals),
                          timeout=int(sub.get("timeout") or 60))
        ok_codes = sub.get("ok_codes") or [200, 201, 202]
        if code not in ok_codes:
            msg = err_text(resp, *(sub.get("error") or _ERR_PATHS))
            raise AdapterError(msg, code, resp, hint=_code_hint(code, msg))
        # 同步接口：一次就给了地址，没有任务可轮
        if sub.get("url"):
            url = dig(resp, sub["url"])
            if url:
                tid = dig(resp, sub.get("task_id") or "") or ("done_" + str(int(time.time())))
                return {"task_id": str(tid), "mode": "text", "url": str(url)}
        tid = dig(resp, sub.get("task_id") or "")
        if not tid:
            raise AdapterError(
                "接口返回里找不到任务 id：在「高级」里把 submit.task_id 指到正确字段",
                code, resp)
        return {"task_id": str(tid),
                "mode": "first" if (spec.get("images") or []) else "text"}

    def poll(self, ctx, task_id, hint=None):
        cfg = self._cfg(ctx)
        pol = cfg.get("poll") or {}
        if not pol.get("path"):
            raise AdapterError("还缺轮询配置：请填 poll.path")
        vals = self._vals(ctx, {}, {"task_id": urllib.parse.quote(str(task_id)),
                                    "task_id_raw": str(task_id)})
        path = _fill(str(pol["path"]), vals)
        code, resp = http(ctx, str(pol.get("method") or "GET").upper(), path,
                          None, _fill(pol.get("headers") or {}, vals),
                          timeout=int(pol.get("timeout") or 60))
        ok_codes = pol.get("ok_codes") or [200]
        if code not in ok_codes:
            raise AdapterError(err_text(resp, *(pol.get("error") or _ERR_PATHS)), code, resp)
        raw = dig(resp, pol.get("status") or "status")
        st = classify(raw, pol.get("success"), pol.get("failure"), pol.get("queued"))
        mapped = (pol.get("status_map") or {}).get(str(raw))
        if mapped in (QUEUED, RUNNING, SUCCESS, FAIL):
            st = mapped
        url = ""
        for p in (pol.get("url") or []):
            url = dig(resp, p)
            if url:
                break
        # 两步换址：有的接口成功只给 file_id，要再请求一次才有下载地址
        if st == SUCCESS and not url and pol.get("retrieve"):
            ret = pol["retrieve"] or {}
            fid_path = ret.get("id") or pol.get("file_id") or "file_id"
            fid = dig(resp, fid_path)
            if fid:
                vals["file_id"] = urllib.parse.quote(str(fid))
                c2, r2 = http(ctx, "GET", _fill(str(ret.get("path") or ""), vals), None,
                              _fill(ret.get("headers") or {}, vals),
                              timeout=int(ret.get("timeout") or 60))
                if c2 in (ret.get("ok_codes") or [200]):
                    url = dig(r2, ret.get("url") or "file.download_url")
                    if not url:
                        return {"status": RUNNING, "progress": "换取下载地址中",
                                "url": "", "error": "", "raw": r2}
                elif c2:
                    return {"status": RUNNING, "progress": "换取下载地址中",
                            "url": "", "error": "", "raw": r2}
        return {"status": st,
                "progress": str(dig(resp, pol.get("progress") or "") or ""),
                "url": url or "",
                "error": str(dig(resp, pol.get("error_text") or pol.get("error_path") or "") or ""),
                "raw": resp}

    def probe(self, ctx):
        cfg = self._cfg(ctx) if isinstance(ctx.cfg, dict) else {}
        probe = (cfg or {}).get("probe") or {}
        path = probe.get("path") or "/models"
        code, resp = http(ctx, "GET", path, timeout=15)
        if code in (401, 403):
            msg = err_text(resp, *_ERR_PATHS)
            hint = _code_hint(code, msg)
            return False, ("Key 被拒绝：%s" % msg[:160]) + (("（%s）" % hint) if hint else "")
        if code == 404:
            return True, "地址可达（该站没有 %s，Key 未验证）" % path
        if code == 0:
            return False, "连不上：%s" % err_text(resp)
        n = len(dig(resp, "data", []) or [])
        if n:
            return True, "连通，模型 %d 个" % n
        return True, "连通（HTTP %d）" % code


def _probe_models(ctx):
    """OpenAI 风格的探活：/models 能列出来就说明地址和 Key 都没问题。"""
    code, resp = http(ctx, "GET", "/models", timeout=15)
    if code in (401, 403):
        return False, "Key 被拒绝（HTTP %d）" % code
    if code == 404:
        return True, "地址可达（该站没提供 /models，Key 未验证）"
    if code == 0:
        return False, "连不上：%s" % err_text(resp)
    n = len(dig(resp, "data", []) or [])
    return True, ("连通，模型 %d 个" % n) if n else ("连通（HTTP %d）" % code)


# ---------------------------------------------------------------- 注册表
ADAPTERS = {}
for _cls in (RelayAdapter, MinimaxAdapter, LanyunAdapter, ArkAdapter, DashscopeAdapter,
             KlingAdapter, OpenaiImageAdapter, TemplateAdapter):
    ADAPTERS[_cls.id] = _cls()

# 顺序即前端下拉里的顺序
ORDER = ["relay", "minimax", "lanyun", "ark", "dashscope", "kling", "openai", "custom"]


def get_adapter(proto):
    return ADAPTERS.get((proto or "").strip() or "relay")


def supports(proto, kind):
    ad = get_adapter(proto)
    return bool(ad and kind in ad.kinds)


def describe():
    out = []
    for k in ORDER:
        ad = ADAPTERS.get(k)
        if not ad:
            continue
        out.append({"k": k, "label": ad.label, "kinds": list(ad.kinds),
                    "needs_key": bool(ad.needs_key)})
    return out
