# -*- coding: utf-8 -*-
"""Agent 对话历史存储（纯标准库，独立可测）

一块画板一个文件：data/chats/<bid>.json
{
  "active": "c...",                       # 最近在用的会话
  "sessions": [
    {"id": "c...", "title": "...", "created_at": 1700000000, "updated_at": 1700000100,
     "messages": [{"role": "user|assistant", "content": "...", "at": 1700000000,
                   "steps": [{"name": "...", "ok": true, "brief": "..."}]}]}
  ]
}
顺序约定：sessions[0] 是最新的（updated_at 倒序），省得前端再排。

为什么存服务端而不是 localStorage：
  localStorage 是「这台浏览器 + 这个域名」，换浏览器、清缓存、用 --app 窗口
  开新 profile 都会丢；而且 Document PiP 搬窗口时是同一个文档，不影响存储，
  但用户多设备/多浏览器就没戏了。放 data/ 下跟画板一起，跟着画板走。
"""

import json
import os
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")
CHAT_DIR = os.path.join(DATA_DIR, "chats")

MAX_SESSIONS = 60          # 一块画板最多留这么多轮对话
MAX_MSGS = 300             # 单会话最多留这么多条消息
MAX_CONTENT = 20000        # 单条消息最长字符数
TITLE_LEN = 26


def _now():
    return int(time.time())


def _safe_bid(bid):
    """画板 id 只允许字母数字下划线横线，防止 ../ 穿越"""
    s = "".join(c for c in str(bid or "") if c.isalnum() or c in "_-")
    return s or "b_default"


def _safe_sid(sid):
    s = "".join(c for c in str(sid or "") if c.isalnum() or c in "_-")
    return s


def _path(bid):
    return os.path.join(CHAT_DIR, _safe_bid(bid) + ".json")


def _empty():
    return {"active": "", "sessions": []}


def load(bid):
    p = _path(bid)
    if not os.path.isfile(p):
        return _empty()
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return _empty()
    if not isinstance(d, dict):
        return _empty()
    ss = d.get("sessions")
    if not isinstance(ss, list):
        ss = []
    clean = []
    for s in ss:
        if not isinstance(s, dict):
            continue
        sid = _safe_sid(s.get("id"))
        if not sid:
            continue
        msgs = s.get("messages")
        clean.append({
            "id": sid,
            "title": str(s.get("title") or "")[:80],
            "created_at": int(s.get("created_at") or 0),
            "updated_at": int(s.get("updated_at") or 0),
            "messages": msgs if isinstance(msgs, list) else [],
        })
    return {"active": _safe_sid(d.get("active")), "sessions": clean}


def _write(bid, d):
    os.makedirs(CHAT_DIR, exist_ok=True)
    p = _path(bid)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)          # 原子替换，写一半断电不会留下半截 JSON


def _title_of(messages):
    """标题取第一条用户消息，压平空白、去掉技能前缀，够看就行"""
    for m in messages or []:
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        t = str(m.get("content") or "")
        t = t.replace("【技能 · ", "").replace("】", " ")
        t = " ".join(t.split())
        if t:
            return t[:TITLE_LEN]
    return "新对话"


def _trim_msg(m):
    """只留白名单字段，正文截断，避免被前端塞奇怪东西进来"""
    if not isinstance(m, dict):
        return None
    role = str(m.get("role") or "")
    if role not in ("user", "assistant"):
        return None
    out = {
        "role": role,
        "content": str(m.get("content") or "")[:MAX_CONTENT],
        "at": int(m.get("at") or 0),
    }
    steps = m.get("steps")
    if isinstance(steps, list) and steps:
        rows = []
        for s in steps[:40]:
            if not isinstance(s, dict):
                continue
            rows.append({
                "name": str(s.get("name") or "")[:60],
                "ok": bool(s.get("ok")),
                "brief": str(s.get("brief") or "")[:200],
            })
        if rows:
            out["steps"] = rows
    if m.get("err"):
        out["err"] = True
    return out


def save_session(bid, sid, messages, title=""):
    """新建或更新一个会话。sid 为空时自动生成。"""
    d = load(bid)
    sid = _safe_sid(sid)
    msgs = [x for x in (_trim_msg(m) for m in (messages or [])) if x]
    msgs = msgs[-MAX_MSGS:]
    now = _now()

    cur = None
    for s in d["sessions"]:
        if s["id"] == sid:
            cur = s
            break
    if cur is None:
        if not sid:
            sid = "c" + uuid.uuid4().hex[:12]
        cur = {"id": sid, "title": "", "created_at": now, "updated_at": now, "messages": []}
        d["sessions"].insert(0, cur)
    cur["messages"] = msgs
    cur["updated_at"] = now
    cur["title"] = (str(title or "").strip()[:80]) or _title_of(msgs) or cur.get("title") or "新对话"

    # 新的排前面，只留 MAX_SESSIONS 个
    d["sessions"].sort(key=lambda s: s.get("updated_at") or 0, reverse=True)
    d["sessions"] = d["sessions"][:MAX_SESSIONS]
    d["active"] = cur["id"]
    _write(bid, d)
    return {"ok": True, "id": cur["id"], "title": cur["title"], "updated_at": cur["updated_at"]}


def list_sessions(bid):
    """列表只回摘要，不带正文——会话多了正文全带上会很慢"""
    d = load(bid)
    rows = [{
        "id": s["id"],
        "title": s["title"] or "新对话",
        "created_at": s["created_at"],
        "updated_at": s["updated_at"],
        "count": len(s["messages"]),
    } for s in d["sessions"]]
    return {"ok": True, "active": d["active"], "sessions": rows}


def get_session(bid, sid):
    d = load(bid)
    sid = _safe_sid(sid)
    for s in d["sessions"]:
        if s["id"] == sid:
            d["active"] = sid
            _write(bid, d)
            return {"ok": True, "session": s}
    return {"ok": False, "error": "会话不存在，可能已被删除"}


def delete_session(bid, sid):
    d = load(bid)
    sid = _safe_sid(sid)
    before = len(d["sessions"])
    d["sessions"] = [s for s in d["sessions"] if s["id"] != sid]
    if len(d["sessions"]) == before:
        return {"ok": False, "error": "会话不存在"}
    if d.get("active") == sid:
        d["active"] = d["sessions"][0]["id"] if d["sessions"] else ""
    _write(bid, d)
    return {"ok": True, "active": d["active"], "left": len(d["sessions"])}


def rename_session(bid, sid, title):
    d = load(bid)
    sid = _safe_sid(sid)
    for s in d["sessions"]:
        if s["id"] == sid:
            s["title"] = str(title or "").strip()[:80] or s["title"]
            _write(bid, d)
            return {"ok": True, "id": sid, "title": s["title"]}
    return {"ok": False, "error": "会话不存在"}


def handle(bid, body):
    """统一入口：HTTP 层只调这一个函数，op 决定做什么"""
    body = body if isinstance(body, dict) else {}
    op = str(body.get("op") or "list")
    if op == "list":
        return list_sessions(bid)
    if op == "get":
        return get_session(bid, body.get("id"))
    if op == "save":
        return save_session(bid, body.get("id"), body.get("messages"), body.get("title"))
    if op == "delete":
        return delete_session(bid, body.get("id"))
    if op == "rename":
        return rename_session(bid, body.get("id"), body.get("title"))
    return {"ok": False, "error": "未知操作：%s" % op}
