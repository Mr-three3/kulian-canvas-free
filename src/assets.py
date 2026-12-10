# -*- coding: utf-8 -*-
"""资产：命名规范 + 从剧本清点 + 生图提示词。

这一层是纯函数，不碰文件、不联网，方便单测（tools/api/assets_test.py）。

为什么要规范命名：后面每一镜都要挂「角色_林小满_正面」这种引用，
名字乱了就检索不到、也说不清哪张是同一个人的哪一面。

命名格式：  类型_名称[_视角].png
    类型：角色 / 群演 / 场景 / 道具 / 风格 / 素材
    名称：1–12 个字，中文、英文、数字、连字符
    视角：正面 / 侧面 / 背身 / 四分之三 / 半身 / 全身 / 特写 / 日 / 夜 …
例：角色_林小满_正面.png   场景_木屋_夜.png   道具_铜钱.png
"""

import os
import re

# 顺序即界面上的分组顺序
TYPES = [
    ("角色", "role"),
    ("群演", "extra"),
    ("场景", "scene"),
    ("道具", "prop"),
    ("风格", "style"),
    ("素材", "misc"),
]
TYPE_BY_LABEL = {lab: key for lab, key in TYPES}
LABEL_BY_TYPE = {key: lab for lab, key in TYPES}

VIEWS = ["四分之三", "正面", "侧面", "背身", "半身", "全身", "特写", "近景",
         "白天", "夜晚", "雨夜", "夜景", "日景", "内景", "外景",
         "日", "夜", "雨", "雪", "黄昏", "清晨", "午后"]

IMG_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")

# 名称里允许：中文、英文、数字、连字符（下划线是分隔符，不能进名称）
_BAD = re.compile(r"[^\u4e00-\u9fa5A-Za-z0-9\-]")
# 上传时被系统塞进去的东西：时间戳、短哈希、微信/截图前缀
_STAMP = re.compile(r"(?:\d{8}[_\- ]?\d{4,6}(?:[_\-][0-9a-z]{4,8})?)"
                    r"|(?:\d{4}[-_.]\d{2}[-_.]\d{2}(?:[ T]\d{2}[-_.:]\d{2}(?:[-_.:]\d{2})?)?)"
                    r"|(?:[_\-][0-9a-f]{5,8})$", re.I)
_PREFIX = re.compile(r"^(?:微信图片|微信截图|屏幕截图|截图|图片|图像|未命名|"
                     r"img|image|screenshot|screen shot|photo|dsc|pxl)[_\- ]*", re.I)
_NAME_OK = re.compile(r"^[\u4e00-\u9fa5A-Za-z0-9\-]{1,12}$")


def split_ext(name):
    base, ext = os.path.splitext(os.path.basename(str(name or "")))
    return base, (ext or "").lower()


def parse(name):
    """把文件名拆成 (类型, 名称, 视角, 是否合规, 原因)。不合规也给可读的原因。"""
    stem, ext = split_ext(name)
    if ext and ext not in IMG_EXT:
        return {"type": "", "base": "", "view": "", "ok": False,
                "reason": "不是图片文件（%s）" % ext, "label": stem}

    parts = [p for p in re.split(r"[_]+", stem) if p.strip()]
    if not parts:
        return {"type": "", "base": "", "view": "", "ok": False,
                "reason": "文件没有名字", "label": stem}

    if parts[0] not in TYPE_BY_LABEL:
        return {"type": "", "base": parts[0], "view": "", "ok": False,
                "reason": "没带类型前缀（%s）" % "/".join(lab for lab, _ in TYPES[:4]),
                "label": stem}

    label_type = parts[0]
    rest = parts[1:]
    if not rest:
        return {"type": label_type, "base": "", "view": "", "ok": False,
                "reason": "只有类型，没有名字", "label": stem}

    base = rest[0]
    view = ""
    if len(rest) > 1:
        view = rest[1]
        if view not in VIEWS and len(rest) > 2:
            view = parts[2] if parts[2] in VIEWS else view

    if not _NAME_OK.match(base):
        why = "名称里有空格或标点" if _BAD.search(base) else "名称太长（超过 12 字）"
        return {"type": label_type, "base": base, "view": view, "ok": False,
                "reason": why, "label": stem}
    if view and view not in VIEWS:
        return {"type": label_type, "base": base, "view": view, "ok": False,
                "reason": "视角「%s」不在词表里" % view, "label": stem}

    label = "_".join([label_type, base] + ([view] if view else []))
    return {"type": label_type, "base": base, "view": view, "ok": True,
            "reason": "", "label": label}


def _guess_type(hint, raw):
    """猜类型：调用方给的提示 > 名字里的线索 > 素材。"""
    if hint in TYPE_BY_LABEL:
        return hint
    if hint in LABEL_BY_TYPE:
        return LABEL_BY_TYPE[hint]
    s = (raw or "").lower()
    for word, lab in ((("场景", "背景", "scene", "bg"), "场景"),
                      (("路人", "群演", "群众", "extra", "crowd"), "群演"),
                      (("道具", "prop", "item"), "道具"),
                      (("风格", "style", "look"), "风格"),
                      (("角色", "人物", "肖像", "face", "portrait", "char", "role"), "角色")):
        if any(w in s for w in word):
            return lab
    return "素材"


def _clean_base(raw):
    s = str(raw or "")
    s = _PREFIX.sub("", s)
    s = _STAMP.sub("", s)
    s = s.replace("_", "-").strip(" -·")
    s = _BAD.sub("-", s)
    s = re.sub(r"-{2,}", "-", s).strip("-")
    return s


def suggest(name, hint="", index=0):
    """把任意文件名改成合规的建议名。返回 {label, view, type, note}。

    名字被清空时用「未命名N」兜底 —— 至少能检索、能排序，
    界面上再让用户改一次就成了。
    """
    stem, _ = split_ext(name)
    t = _guess_type(hint, name)
    body = stem
    # 已经合规就直接用
    p = parse(name)
    if p["ok"]:
        return {"label": p["label"], "type": p["type"], "view": p["view"], "note": ""}

    # 去掉类型词本身，避免出现「角色_角色」
    for lab, key in TYPES:
        if body.startswith(lab + "_") or body.startswith(lab):
            body = body[len(lab):]
            break
    parts = [x for x in re.split(r"[_\-\s]+", body) if x]
    view = ""
    keep = []
    for x in parts:
        if x in VIEWS and not view:
            view = x
        elif x:
            keep.append(x)
    base = "-".join(keep)
    base = _clean_base(base) or _clean_base(stem)
    # 纯数字/纯时间片段（截图常见）没有检索价值
    if re.fullmatch(r"[\d\-.:]+", base or ""):
        base = ""
    note = ""
    if not base:
        base = "未命名"
        note = "名字里没有可用信息（只有时间戳或系统名），先给了个「未命名」，点一下就能改"
    if len(base) > 12:
        base = base[:12]
        note = note or "名字太长，截到 12 字"
    return {"label": "_".join([t, base] + ([view] if view else [])),
            "type": t, "view": view, "note": note}


def normalize(name, hint="", index=0):
    """只取合规的名字（不合规就走 suggest）。"""
    p = parse(name)
    return p["label"] if p["ok"] else suggest(name, hint, index)["label"]


def key_of(label):
    """检索键：去掉视角，只留 类型_名称 —— 同一个角色的正面/侧面算一个人。"""
    parts = [x for x in str(label or "").split("_") if x]
    if len(parts) >= 2:
        return parts[0] + "_" + parts[1]
    return str(label or "")


def audit(items):
    """审计画布上的图片节点：[{id,name,label,ok,reason,suggest,type}]"""
    out = []
    for it in items or []:
        name = it.get("name") or ""
        p = parse(name)
        s = suggest(name, it.get("assetType") or "")
        out.append({
            "id": it.get("id"),
            "name": name,
            "label": p["label"] if p["ok"] else s["label"],
            "ok": bool(p["ok"]),
            "reason": p["reason"],
            "suggest": s["label"],
            "type": p["type"] or s["type"],
            "src": it.get("src") or "",
        })
    return out


# ------------------------------------------------------------------ 剧本清点
_SPEAKER = re.compile(r"^\s*([\u4e00-\u9fa5A-Za-z·]{2,6})\s*[：:]")
_SAID = re.compile(r"[「“\"]([\u4e00-\u9fa5A-Za-z]{2,4})[」”\"]\s*(?:说|问|喊|道|叫|答)")
_CAST = re.compile(r"^\s*(?:人物|角色|出场人物|主演|演员|人物表|角色表)\s*[：:]\s*(.+)$")
_PLACE = re.compile(r"^\s*(?:场景|地点|环境|场地|发生地|取景地)\s*[：:]\s*(.+)$")
_GOODS = re.compile(r"^\s*(?:道具|物品|关键物|关键道具)\s*[：:]\s*(.+)$")
_SCENE_NO = re.compile(r"^\s*(?:第[〇零一二三四五六七八九十百0-9]{1,3}[场集幕]"
                       r"|[0-9]{1,3}\s*[.、．]\s*|SCENE\s*[0-9]+)"
                       r"\s*(.*)$", re.I)
_INTEXT = re.compile(r"^\s*(?:INT|EXT)\s*[.．:： ]\s*(.+)$", re.I)
_INEX = re.compile(r"^\s*(?:内景|外景)\s*[.．:： ]?\s*(.+)$")
# 字段表的一行：「年龄：22」「服装：白衬衫」
_KV = re.compile(r"^\s*([\u4e00-\u9fa5A-Za-z]{2,6})\s*[：:]\s*(.+)$")

# 表头 / 字段名不是人名。剧本前面常有一张字段表
# （「角色：林晚 / 类型：女主 / 字幕：无」），早先的规则把「类型」「字幕」
# 也当成了角色，画布上就冒出「角色_类型」「角色_字幕」这种资产。
METAK = set("""角色 人物 人名 姓名 名字 类型 年龄 性别 职业 身份 定位 属性 标签 关键词
服装 造型 发型 外貌 长相 外形 体型 身高 体重 性格 气质 简介 备注 说明 描述 剧情 梗概
故事 大纲 台词 字幕 旁白 画外音 声音 配音 字幕组 时间 地点 场景 道具 环境 场地 天气
光线 风格 主题 画面 镜头 景别 机位 动作 情绪 出场 演员 导演 编剧 片名 剧名 集数 场次
序号 编号 关系 时长 音乐 音效 色调 美术 分镜 景深 构图 画幅 转场
真实身份 隐藏身份 表面身份 公开身份 一句话 小传 人物小传 特征 特点 别名 昵称 称呼
头衔 职位 公司 部门 职务 年龄感 年龄段 代表物 口头禅 习惯 目的 动机 秘密""".split())

# 「××身份」「××特征」这种临时造出来的字段名也要认：不然「真实身份：隐名收购方」
# 会被当成一个叫「真实身份」的角色
_FIELD_TAIL = ("身份", "特征", "特点", "关系", "职位", "职务", "备注", "小传", "介绍",
               "别名", "称呼", "动机", "秘密", "目的", "信息")


def _is_field(k):
    """这个词是字段名（不是人名/地名）吗？"""
    k = (k or "").strip()
    return k in METAK or any(k.endswith(x) and len(k) <= 6 for x in _FIELD_TAIL)

# 只留这些字段进「人物描述」：类型/字幕这类对出图没用
_FIELD_KEEP = ("年龄", "性别", "职业", "身份", "定位", "服装", "造型", "发型",
               "外貌", "长相", "外形", "体型", "身高", "性格", "气质")

GROUPS = ["路人", "群演", "群众", "士兵", "警察", "护士", "医生", "病人", "顾客",
          "服务生", "服务员", "记者", "学生", "工人", "保安", "匪徒", "黑衣人",
          "宾客", "村民", "围观群众", "乘客", "司机", "舞者", "歌手", "保镖",
          "侍应", "船员", "水手", "士兵们", "人群", "众人"]

PROPS = ["铜钱", "硬币", "信封", "信", "刀", "剑", "枪", "手机", "照片", "钥匙",
         "戒指", "钱包", "药瓶", "雨伞", "油灯", "酒杯", "怀表", "令牌", "玉佩",
         "面具", "日记", "录音机", "相机", "书", "花", "烟", "钥匙串", "文件袋"]

# 没写场次头时，靠地点词兜底（写这类词的地方多半就是一场戏）
LOCATIONS = ["街道", "马路", "路口", "巷子", "胡同", "天台", "屋顶", "走廊", "楼道",
             "客厅", "卧室", "厨房", "浴室", "卫生间", "办公室", "会议室", "教室",
             "操场", "宿舍", "病房", "手术室", "医院", "餐厅", "饭店", "厨房", "咖啡馆",
             "酒吧", "超市", "便利店", "商场", "地铁", "车站", "火车站", "机场", "码头",
             "公园", "树林", "森林", "海边", "沙滩", "河边", "桥上", "仓库", "工厂",
             "地下室", "车库", "电梯", "旅馆", "酒店", "客栈", "木屋", "老宅", "院子",
             "教堂", "墓地", "法庭", "警局", "审讯室", "监狱", "实验室", "网吧",
             "书店", "邮局", "银行", "车库", "山顶", "草原", "沙漠", "雪地", "车内"]

_TIME_WORDS = ["黎明", "清晨", "早晨", "上午", "中午", "午后", "下午", "黄昏", "傍晚",
               "夜晚", "夜里", "深夜", "凌晨", "白天", "雨夜", "雪夜"]

_SPLIT = re.compile(r"[、,，/|；;]+")



def _split_list(s):
    out = []
    for x in _SPLIT.split(s or ""):
        x = x.strip(" 。.·-—　")
        x = re.sub(r"[（(].*?[)）]", "", x).strip()
        if 1 < len(x) <= 10:
            out.append(x)
    return out


def _clean_name(s):
    s = re.sub(r"[（(].*?[)）]", "", str(s or ""))
    s = re.sub(r'[\\/:*?"<>|_，。、：；！？,;!?·…—\[\]【】\s]+', "", s)
    return s.strip()[:8]


# 这些字段是「新一段」的开头，不是上一个人的属性：读到就停，别把
# 下一个角色的年龄/服装算到前一个人头上
_STOP_FIELDS = {"角色", "人物", "人名", "姓名", "名字", "场景", "地点", "道具",
                "物品", "场次", "字幕", "旁白", "台词", "片名", "剧名"}


def _kv_block(lines, start, limit=10):
    """从第 start 行往后读「字段：值」的块（人物小传常见）。"""
    out, i = [], start
    while i < len(lines) and len(out) < limit:
        ln = lines[i]
        if not ln.strip():
            break
        m = _KV.match(ln)
        if not m or not _is_field(m.group(1)):
            break
        if m.group(1) in _STOP_FIELDS:
            break
        out.append((m.group(1), m.group(2).strip()))
        i += 1
    return out


def _keep_field(k):
    """哪些字段值得写进「人物描述」：类型/字幕对出图没用，身份/外貌很有用。"""
    return k in _FIELD_KEEP or (len(k) <= 6 and k.endswith("身份"))


def _join_fields(fields):
    vals = []
    for k, v in fields:
        if not _keep_field(k) or not v:
            continue
        v = v.strip(" 。.；;")
        if k == "年龄" and re.fullmatch(r"[0-9]{1,2}", v):
            v += "岁"
        vals.append(v)
    return "，".join(vals)[:90]


def _desc_from_lines(name, lines):
    """给人物找一句「像描述」的话：优先他做主语、带外形/服装词的句子。

    同一句里出现好几个人时（「王振把名单推到林晚面前，前台小李站在门口」），
    只有做主语的那个才是这句在写的人；别人拿这句会跟主角长得一模一样。
    """
    best, score = "", -1
    for ln in lines:
        if name not in ln:
            continue
        s = ln.strip()
        if not s or s.startswith(name + "：") or s.startswith(name + ":"):
            continue
        # 「人物：林晚、王振、路人甲」这种名单行不是描述
        if _CAST.match(s) or _PLACE.match(s) or _GOODS.match(s) or "、" in s:
            continue
        s = re.split(r"[。；;]", s)[0].strip()
        if not (4 <= len(s) <= 40):
            continue
        sc = 1
        pos = s.find(name)
        if pos == 0:
            sc += 4                   # 他做主语，这句最可能是在写他
        elif pos > 0:
            sc -= 3                   # 只是被顺带提到，别拿别人那句给他
        for w in ("穿", "戴", "留", "头发", "眼", "脸", "岁", "高", "瘦", "胖",
                  "西装", "衬衫", "夹克", "裙", "制服", "大衣", "围巾", "眼镜",
                  "胡", "疤", "苍白", "沙哑", "年轻", "中年", "苍老", "笑"):
            if w in s:
                sc += 2
        if sc > score:
            best, score = s, sc
    return best if score >= 3 else ""


def _split_scene(rest):
    """「街道 夜 外」→ (街道, 夜)；顺手把内外景剔掉。"""
    rest = re.sub(r"^[—\-·:：\s]+", "", rest or "").strip()
    rest = re.split(r"[。；;|]", rest)[0].strip()
    toks = [x for x in re.split(r"[\s，,、/·]+", rest) if x]
    view, keep = "", []
    for t in toks:
        t = t.strip(" -—·")
        if not t:
            continue
        if t in ("内", "外", "内景", "外景", "INT", "EXT", "int", "ext"):
            continue
        if not view and (t in VIEWS or t in _TIME_WORDS):
            view = "夜" if t in ("夜晚", "夜里", "深夜", "凌晨", "雨夜") else \
                   ("黄昏" if t in ("傍晚", "黄昏") else
                    ("日" if t in ("白天", "早晨", "上午", "中午", "午后", "下午") else t))
            continue
        keep.append(t)
    name = _clean_name("".join(keep)) if len(keep) == 1 else _clean_name("-".join(keep[:2]))
    return name, (view if view in VIEWS else "")


_WEAK = ("剧本人物表里列出的角色", "剧本里点名的道具", "剧本里点明的场景",
         "剧本里出现的群体角色", "剧本里反复提到的物件")


def _weak_desc(s):
    s = (s or "").strip()
    return (not s) or s in _WEAK or s.startswith("有台词") or s.startswith("台词里") \
        or s.startswith("场次：") or s.startswith("剧本里出现")


def _better_desc(new, old):
    """谁更像「这个人的外形」就用谁：字段表 / 剧本原句 打不过泛泛的一句话。"""
    new = (new or "").strip()
    if not new:
        return False
    if _weak_desc(old) and not _weak_desc(new):
        return True
    if _weak_desc(new):
        return False
    return len(new) > len(old or "")


def roster_rules(text):
    """本地规则清点：不联网、不花钱，够把「谁、在哪、拿什么」捞出来。

    要点（都是踩过的坑）：
    - 字段表的键名（类型 / 字幕 / 年龄…）不是人名，见 METAK；
    - 场景必须真的捞出来，「第X场 街道 夜」这种头部要拆成名字 + 昼夜；
    - 每个人物尽量带一句像样的描述，不然出图提示词只剩人名，人物长得一模一样。
    """
    text = (text or "")[:20000]
    lines = [l.rstrip() for l in text.split("\n")]
    roles, extras, scenes, props = [], [], [], []
    seen = set()

    def add(bucket, name, desc, kind):
        name = _clean_name(name)
        if not name or _is_field(name) or len(name) < 2:
            return None
        k = (kind, name)
        if k in seen:
            # 同一个人可能先出现在「人物：」那一行（描述很空），
            # 后面才有「角色：林晚 / 年龄 / 服装」的字段块 —— 用更具体的那份
            it = next((x for x in bucket if x["name"] == name), None)
            if it and _better_desc(desc, it.get("desc")):
                it["desc"] = (desc or "").strip()[:90]
            return it
        seen.add(k)
        it = {"name": name, "desc": (desc or "").strip()[:90], "kind": kind}
        bucket.append(it)
        return it

    def add_scene(rest, hint=""):
        name, view = _split_scene(rest)
        if not name or _is_field(name):
            return
        # 场次头「街道 夜 外」除了名字和昼夜没别的信息，就别把整行塞进描述，
        # 否则提示词里会重复一遍（场景概念图（夜）：街道（街道 夜 外））
        extra = str(rest or "")
        for w in (name, view, "内", "外", "内景", "外景"):
            if w:
                extra = extra.replace(w, "")
        extra = extra.strip(" -—·:：|")
        desc = str(rest).strip() if len(extra) > 1 else (hint or "")
        it = add(scenes, name, desc, "scene")
        if it and view:
            it["view"] = view

    i, n = 0, len(lines)
    while i < n:
        ln = lines[i]
        m = _CAST.match(ln)
        if m:
            names = _split_list(m.group(1))
            # 「人物：林晚、王振」这种是名单，后面那段字段块只属于一个人，
            # 不能四个人各抄一份（否则所有人长得一模一样）
            desc = _join_fields(_kv_block(lines, i + 1)) if len(names) == 1 else ""
            for nm in names:
                extra = _is_group(nm)
                add(extras if extra else roles, nm,
                    desc or ("剧本里的%s，作为背景人群出现" % nm if extra
                             else "剧本人物表里列出的角色"), "role")
            i += 1
            continue
        m = _PLACE.match(ln)
        if m:
            raw = m.group(1)
            # 「木屋（漏雨的旧木屋，一盏油灯）」：括号里是陈设细节，别按逗号拆成两个场景
            hint = ""
            pm = re.search(r"[（(](.+?)[）)]", raw)
            if pm:
                hint = pm.group(1).strip()
            raw = re.sub(r"[（(].*?[)）]", "", raw)
            parts = [x for x in re.split(r"[、,，/|；;]+", raw) if x.strip()] or [raw]
            for idx, part in enumerate(parts):
                # 括号里的陈设只属于它前面那个地点
                add_scene(part, hint if idx == 0 else "")
            i += 1
            continue
        m = _GOODS.match(ln)
        if m:
            for nm in _split_list(m.group(1)):
                add(props, nm, "剧本里点名的道具", "prop")
            i += 1
            continue
        m = _INTEXT.match(ln) or _INEX.match(ln) or _SCENE_NO.match(ln)
        if m:
            add_scene(m.group(1))
            i += 1
            continue
        # 「林晚：台词」——但「类型：女主」这种字段名不是人
        m = _SPEAKER.match(ln)
        if m and not _is_field(m.group(1)):
            name = m.group(1)
            add(extras if _is_group(name) else roles, name,
                _desc_from_lines(name, lines) or "有台词，按说话人算出场角色", "role")
        for nm in _SAID.findall(ln):
            add(extras if _is_group(nm) else roles, nm,
                _desc_from_lines(nm, lines) or "台词里被叫到名字", "role")
        i += 1

    for g in GROUPS:
        if g in text:
            add(extras, g, "剧本里出现的群体角色", "extra")
    for p in PROPS:
        if p in text:
            add(props, p, "剧本里反复提到的物件", "prop")
    # 没写场次头、也没写「场景：」的，用地点词兜底
    if not scenes:
        for loc in LOCATIONS:
            if loc in text:
                add_scene(loc, "剧本里出现的地点")

    # 「小满」和「林小满」是同一个人：短名被长名包含时并掉
    roles = _merge_short(roles)
    extras = _merge_short([x for x in extras
                           if not any(x["name"] in r["name"] or r["name"] in x["name"]
                                      for r in roles)])
    # 人物描述还是「有台词/人物表里列出的」这种空话时，
    # 用剧本里他/她出现的那句动作描述顶上 —— 出图提示词不能只有名字
    for grp in (roles, extras):
        for it in grp:
            if _weak_desc(it.get("desc")):
                d2 = _desc_from_lines(it["name"], lines)
                if d2:
                    it["desc"] = d2
    # 场景同理：只写了「第X场 车库 夜」时，从正文里捞一句带这个地点的描写
    for it in scenes:
        if _weak_desc(it.get("desc")) or len(it.get("desc") or "") < 6:
            d2 = _scene_desc(it["name"], lines)
            if d2:
                it["desc"] = d2
    return {"roles": roles[:12], "extras": extras[:8],
            "scenes": _merge_short(scenes)[:10], "props": _merge_short(props)[:10]}


def merge_roster(rule, model):
    """模型 + 本地规则取并集：模型描述好，规则不漏人。

    实测模型（GLM-5.3-Flash）清点会漏角色（只给 1 个主角，配角丢了），
    而规则一个都不会漏、但描述干巴。两边合起来才既能对齐剧本、又能写出像样的提示词。
    """
    out = {}
    for key in ("roles", "extras", "scenes", "props"):
        a = list((model or {}).get(key) or [])
        b = list((rule or {}).get(key) or [])
        names = [x["name"] for x in a]
        for it in b:
            hit = next((x for x in a if x["name"] == it["name"]
                        or x["name"] in it["name"] or it["name"] in x["name"]), None)
            if hit:
                rd = (it.get("desc") or "").strip()
                md = (hit.get("desc") or "").strip()
                # 模型写的描述优先（它按提示词写的是外形/陈设）；
                # 只有模型没写、或写的还不如「有台词」这种废话时，才用规则那份。
                # 反过来「规则更长就覆盖」会把模型写得好的描述冲掉。
                if _weak_desc(md) and not _weak_desc(rd):
                    hit["desc"] = rd
                elif not _weak_desc(rd) and len(rd) > len(md) + 15:
                    hit["desc"] = rd
                if it.get("view") and not hit.get("view"):
                    hit["view"] = it["view"]
            elif it["name"] not in names:
                a.append(dict(it))
                names.append(it["name"])
        out[key] = a
    return out



def _is_group(name):
    return any(g in name for g in GROUPS)


def _merge_short(items):
    """去掉被别的名字包含的短名（保留更具体的那条），但别把它身上的信息一起丢掉。"""
    out = []
    for it in items:
        nm = it["name"]
        longer = [o for o in items if o["name"] != nm and nm in o["name"]]
        if longer:
            # 「办公室」被「写字楼办公室」吸收：描述和昼夜要带过去，
            # 否则合并完那条反而是空的
            best = max(longer, key=lambda o: len(o.get("desc") or ""))
            if _weak_desc(best.get("desc")) and not _weak_desc(it.get("desc")):
                best["desc"] = it["desc"]
            if not best.get("view") and it.get("view"):
                best["view"] = it["view"]
            continue
        if any(o["name"] == nm for o in out):
            continue
        out.append(it)
    return out


ROSTER_SYS = (
    "你是影视美术指导兼选角导演，正在给一部戏做「资产库」：每个出场的人、每个地点、"
    "每件关键道具都要有一张能复用的设定图。读用户给的剧本，把它们列全。\n"
    "【不漏人】有名字的角色、只有身份没名字的角色（部门总监/前台/司机）、"
    "被提到但没出场的角色，全部单列；同一个人的不同称呼合并成一条。\n"
    "【不漏群演】路人群、职员群、围观群众、保安、服务生这类群体各列一条到 extras。\n"
    "【不漏场景】每一场戏的地点都列，同一地点的白天和夜晚拆成两条；"
    "name 只写地点（不超过 6 字），昼夜/内外景写进 view，view 取值：白天/夜晚/黄昏/清晨/雨夜/内景/外景。\n"
    "【道具】推动剧情或反复出现的物件列到 props。\n"
    "【字段名不是人】类型/字幕/年龄/服装/外貌/备注/台词/人物/场景/道具 这些词绝对不能进 name。\n\n"
    "desc 是后面出图的唯一依据，必须写成「美术能照着画」的程度：\n"
    "· 人物：人种 + 年龄段 + 性别 + 脸型五官 + 发型发色长度 + 服装款式颜色材质 + 身形 + "
    "气质或习惯动作，40-70 字，例如「中国男性，45岁，方脸浓眉，寸头夹杂白发，深蓝夹克配灰衬衫，"
    "身形壮实，眼神疲惫」；\n"
    "· 【人种必须写死】没有特殊规定时一律按「中国/东亚面孔」写，剧本没写外国人就不要自己加欧美脸；"
    "剧本明确写了外国人或少数民族（欧美、日韩、非洲、中东、印度、混血等）才按剧本，"
    "并把这个词明确写进 desc。同一条 desc 只写一种人种，不要含糊带过。\n"
    "· 【年龄性别要分开写】同组人物不能都是「年轻人」，该老的老、该小的少、男女写清，"
    "让每张设定卡一眼能区分开。\n"
    "· 群演：人数规模 + 年龄段 + 性别构成 + 统一服装 + 所处的场景氛围，30-50 字，"
    "两人以上的群众写成一群人，不要写成一个具体的人；\n"
    "· 场景：空间结构 + 前中后景 + 光源方向与色温 + 主要陈设与材质，40-70 字；\n"
    "· 道具：材质 + 尺寸感 + 磨损痕迹 + 关键特征，20-40 字。\n"
    "禁止「有台词」「出场角色」「剧本里提到」这类废话；剧本没写的外形可以按人物身份合理推断，"
    "但不要凭空加人。\n"
    "只输出一个 JSON 对象，不要解释，不要 markdown，不要代码块。格式："
    "{\"roles\":[{\"name\":\"林小满\",\"desc\":\"...\"}],"
    "\"extras\":[{\"name\":\"夜市路人\",\"desc\":\"...\"}],"
    "\"scenes\":[{\"name\":\"木屋\",\"view\":\"夜晚\",\"desc\":\"...\"}],"
    "\"props\":[{\"name\":\"铜钱\",\"desc\":\"...\"}]}\n"
    "name 不超过 8 个字、不带标点。"
)


def clean_roster(data):
    """把模型/规则的结果收拾成统一结构，剔掉空项、字段名和重名。"""
    out = {"roles": [], "extras": [], "scenes": [], "props": []}
    if not isinstance(data, dict):
        return out
    for key in out:
        seen = set()
        for it in (data.get(key) or []):
            if isinstance(it, str):
                it = {"name": it}
            if not isinstance(it, dict):
                continue
            nm = _clean_name(it.get("name"))
            if not nm or _is_field(nm) or nm in seen:
                continue
            seen.add(nm)
            out[key].append({"name": nm,
                             "desc": str(it.get("desc") or it.get("note") or "").strip()[:90],
                             "view": str(it.get("view") or "").strip(),
                             "kind": {"roles": "role", "extras": "extra",
                                      "scenes": "scene", "props": "prop"}[key]})
    return out


def _scene_desc(name, lines):
    """场景描述：找剧本里提到这个地点的那句话（跳过场次头本身）。"""
    name = (name or "").strip()
    if len(name) < 2:
        return ""
    for ln in lines:
        s = ln.strip()
        if name not in s:
            continue
        # 元信息行不是场景画面描述：『类型：…|时长：…|场景：办公室』别混进场景图提示词
        if re.match(r"^(类型|时长|风格|题材|基调|受众|集数|篇幅|场景)\s*[:：｜|]", s):
            continue
        if _INTEXT.match(s) or _INEX.match(s) or _SCENE_NO.match(s) or _PLACE.match(s):
            continue
        s = re.split(r"[。；;]", s)[0].strip()
        if 6 <= len(s) <= 60 and s != name:
            return s
    return ""


def build_plan(roster, existing_labels=None, style=""):
    """清单 → 待办资产：[{label, type, name, desc, view, prompt, ratio, exists}]"""
    existing = set()
    for lab in (existing_labels or []):
        existing.add(key_of(lab))
    out = []
    for group, lab_type, ratio in (("roles", "角色", "16:9"), ("extras", "群演", "16:9"),
                                   ("scenes", "场景", "16:9"), ("props", "道具", "1:1")):
        for it in (roster or {}).get(group) or []:
            name = it.get("name") or ""
            view = (it.get("view") or "").strip()
            # 场景把昼夜并进名字：场景_木屋_夜，检索时一眼看出是哪一场。
            # 模型有时自己就在名字里写了「街道-夜」，别叠成「街道-夜_夜」。
            raw = name
            if lab_type == "场景" and view and not name.endswith(view):
                raw = name + "_" + view
            label = normalize(raw, lab_type)
            key = key_of(label)
            pv = parse(label)["view"] or view
            # 「剧本人物表里列出的角色」这种话写进提示词只会让模型更糊涂，宁可不写
            desc = (it.get("desc") or "").strip()
            if _weak_desc(desc):
                desc = ""
            out.append({
                "label": label,
                "type": lab_type,
                "name": name,
                "desc": desc,
                "view": pv,
                "ratio": ratio,
                "exists": key in existing,
                "prompt": prompt_for(lab_type, name, desc, style, pv,
                                     people_count(name, desc)),
            })
    return out


# 剧本里写明族裔就照剧本，没写就按这个钉死 —— 同一部戏里脸型来源漂移，
# 出十张卡像十个剧组挑的人
ETHNIC_WORDS = (
    "中国", "华人", "华裔", "亚洲", "东亚", "亚裔",
    "日本", "日裔", "韩国", "韩裔", "朝鲜族",
    "欧美", "白人", "高加索", "欧洲",
    "非裔", "黑人", "非洲",
    "混血", "拉美", "拉丁", "印度", "中东", "阿拉伯", "波斯", "土耳其",
    "维吾尔", "哈萨克", "蒙古", "藏族", "回族", "傣族",
)
ETHNIC_DEFAULT = "东亚中国面孔"

_CN_NUM = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def ethnic_of(desc):
    """desc 里已经写明的族裔（剧本要求），没写就返回空串。"""
    d = str(desc or "")
    for w in ETHNIC_WORDS:
        if w in d:
            return w
    return ""


def people_count(name, desc):
    """数人数：「4-6 人」「两名」「一群人」都认；数不出来返回 0。

    只认带量词的数字，避免把「45岁」「三场戏」当成人头。
    """
    t = str(name or "") + " " + str(desc or "")
    if re.search(r"各\s*[一两二三四五六]?\s*(?:人|名|位)", t):
        return 2
    m = re.search(r"(\d+)\s*(?:-|~|—|到)?\s*(\d+)?\s*(?:人|名|位|个)", t)
    if m:
        return int(m.group(2) or m.group(1))
    m = re.search(r"([一两二三四五六七八九十])\s*(?:人|名|位|个)", t)
    if m:
        return _CN_NUM.get(m.group(1), 0)
    if re.search(r"(群众|人群|路人|众人|一伙|一班|列队|队伍)", t):
        return 3
    return 0


def prompt_for(lab_type, name, desc, style="", view="", qty=0):
    """不同资产类型要的画面不一样；这里定死，省得每处各写一遍。

    只有单人（主角、配角）出「面部高清 + 三视图」—— 这类卡是之后每一镜对齐脸和服装的基准。
    两人以上的群众图出群像，明确不做三视图：一张图上挤四个人的三视图，等于谁都不清楚。
    人物一律先钉人种：剧本写明就照剧本，没写就东亚中国面孔。
    """
    style = (style or "").strip()
    d = (desc or "").strip().rstrip("。.,，")
    # 规则抽出来的 desc 常以名字开头（「林晚 28岁女性…」），再拼一次就成了
    # 「林晚（林晚 28岁女性…）」—— 名字只在外面出现一次
    if name and d.startswith(name):
        d = d[len(name):].lstrip(" ：:，,、-—")
    who = name + ("（" + d + "）" if d else "")
    lead = (ETHNIC_DEFAULT + "，") if not ethnic_of(d) else ""
    tail = ("，统一风格：" + style) if style else ""
    n = int(qty or 0)
    if lab_type == "角色" or (lab_type == "群演" and n == 1):
        return ("角色设定卡（单人）：%s%s。同一张图内左右排布：左边是面部高清特写"
                "（五官、皮肤质感、眼神清楚），右边是同一个人的正面、侧面、背面三视图"
                "（三个全身站姿并排，服装发型完全一致）。16:9 横构图，纯浅灰背景，"
                "柔和均匀布光，写实电影质感，服装面料与发型细节清晰，不要文字、不要水印%s"
                % (lead, who, tail))
    if lab_type == "群演":
        # 剧本写了人数就照着来；没写也得给个下限，不然模型很可能只画一个人
        if people_count("", d):
            cnt = ""
        elif n >= 2:
            cnt = "%d 人左右，" % n
        else:
            cnt = "3-8 人，"
        return ("群像设定图（多人同框，不是单人设定卡）：%s%s。%s同一场戏里的群众，"
                "年龄与性别要有明显差别（老少男女都能区分），服装风格统一但款式有差异，"
                "表情自然、姿态各异，全身或七分身像，16:9 横构图，纯浅灰背景，写实电影质感。"
                "不要三视图、不要多角度分解、不要把同一个人重复画几遍，不要文字、不要水印%s"
                % (lead, who, cnt, tail))
    if lab_type == "场景":
        t = ("（" + view + "）") if view else ""
        return ("场景概念图%s：%s。广角全景，无人物，光线与时间明确，空间层次清楚，"
                "陈设细节可辨，电影质感，便于后期在同一空间里放人，不要文字、不要水印%s"
                % (t, who, tail))
    if lab_type == "道具":
        return ("道具特写：%s。产品级静物摄影，纯色背景，质感与磨损细节清楚，"
                "无人物，不要文字、不要水印%s" % (who, tail))
    return ("参考图：%s。干净背景，主体清楚，不要文字、不要水印%s" % (who, tail))


def stats(items):
    """界面上的小计：每类有几张、几张合规。"""
    out = {lab: {"total": 0, "ok": 0} for lab, _ in TYPES}
    for it in items or []:
        t = it.get("type") or "素材"
        if t not in out:
            t = "素材"
        out[t]["total"] += 1
        if it.get("ok"):
            out[t]["ok"] += 1
    return {"byType": out, "total": len(items or []),
            "ok": sum(1 for it in (items or []) if it.get("ok"))}
