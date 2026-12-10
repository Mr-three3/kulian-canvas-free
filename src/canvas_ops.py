#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""画布级原子操作（ops）协议层。

设计边界
  1. 纯函数：apply_ops(board, ops) 接收一份画板 dict，返回新画板；不改入参、
     不读磁盘、不联网。失败抛 OpError，调用方拿到的还是原画板。
  2. 白名单：每个 op 的字段、类型、取值都校验，Agent 只能改允许改的字段，
     不能塞任意代码、不能改 taskId/srcAt 这类业务内部字段。
  3. 原子性：一批 ops 里任何一步失败，整批不生效（在深拷贝上跑）。
  4. 撤销：由调用方 save_board 负责——它自带 board_hist 快照，这里不重复造。

op 格式（tool name 与 op type 完全一致，方便 function calling 直接映射）：
    {"type": "canvas_update_node", "id": "n1", "patch": {"prompt": "一只猫"}}

本模块不 import server，测试和外部 Agent 都能直接用。
"""

import copy
import random
import re
import time

__all__ = ["CANVAS_TOOLS", "OpError", "apply_ops", "describe", "validate_op"]

# ---------- 允许的节点类型（和 app.js addNode 对齐） ----------
NODE_TYPES = {"genimg", "gen", "image", "video", "audio", "note", "frame"}

# Agent 可以改的节点字段白名单。刻意不含 id/type/src/taskId/status/srcAt/
# startedAt/elapsed/wbJob 等——那些是业务状态和派单结果，改了会破坏流水线。
NODE_PATCH_FIELDS = {
    "name", "prompt", "text", "x", "y", "w", "h",
    "ratio", "duration", "resolution", "model", "imgModel", "quality",
    "genMode", "refs", "frameRef", "splitIds", "ph",
}

NUM_FIELDS = {"x", "y", "w", "h", "duration"}
STR_FIELDS = {"name", "prompt", "text", "ratio", "resolution", "model",
              "imgModel", "quality", "genMode", "ph"}
LIST_FIELDS = {"refs", "splitIds"}

# src 只允许本地媒体或普通 http(s) 图片，堵住 javascript:/file: 之类。
_SRC_OK = re.compile(r"^(?:https?://|/media/|media/|data:image/)", re.I)

# 工具清单。read_only 供 MCP 标 readOnlyHint；needs_confirm 供上层弹确认。
CANVAS_TOOLS = {
    "canvas_get_state":     {"read_only": True, "args": []},
    "canvas_list_nodes":    {"read_only": True, "args": ["node_type", "limit"]},
    "canvas_get_nodes":     {"read_only": True, "args": ["ids"]},
    "canvas_view_image":    {"read_only": True, "args": ["id"]},
    "canvas_create_generation_flow": {"read_only": False, "args": ["items", "connections"]},
    "canvas_add_node":      {"read_only": False, "args": ["node_type", "name", "prompt", "x", "y", "patch"]},
    "canvas_update_node":   {"read_only": False, "args": ["id", "patch"]},
    "canvas_insert_media":  {"read_only": False, "args": ["src", "name", "x", "y", "node_type"]},
    "canvas_connect_nodes": {"read_only": False, "args": ["from_id", "to_id", "kind"]},
    "canvas_delete_node":   {"read_only": False, "args": ["id"]},
    "canvas_set_view":      {"read_only": False, "args": ["x", "y", "k"]},
    "canvas_queue":         {"read_only": False, "args": ["force"], "needs_confirm": True},
}

_OPS = {k for k in CANVAS_TOOLS if k != "canvas_queue"}


class OpError(ValueError):
    """操作校验失败或执行失败。上层据此拒绝整批 ops。"""


def _new_id(prefix="n"):
    base = "0123456789abcdefghijklmnopqrstuvwxyz"
    n = int(time.time() * 1000)
    t = ""
    while n:
        t = base[n % 36] + t
        n //= 36
    return prefix + t + "".join(random.choice(base) for _ in range(5))


def _num(v, field):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise OpError("%s 必须是数字" % field)
    if v != v or v in (float("inf"), float("-inf")):
        raise OpError("%s 不是有效数字" % field)
    return v


def _find(board, nid):
    for n in board.get("nodes") or []:
        if isinstance(n, dict) and n.get("id") == nid:
            return n
    raise OpError("画布上没有这个节点：%s" % str(nid)[:40])


def _check_id(v, field):
    s = str(v or "").strip()
    if not s or len(s) > 80:
        raise OpError("%s 不能为空或超过 80 字" % field)
    return s


def validate_op(op):
    """校验单个 op，返回规整后的新 dict。只读 op 也走这里。"""
    if not isinstance(op, dict):
        raise OpError("op 必须是对象")
    typ = str(op.get("type") or "").strip()
    if typ not in CANVAS_TOOLS:
        raise OpError("不认识的画布操作：%s" % (typ[:40] or "空"))
    out = {"type": typ}

    if typ == "canvas_get_state":
        return out

    if typ == "canvas_list_nodes":
        nt = str(op.get("node_type") or "").strip()
        if nt and nt not in NODE_TYPES:
            raise OpError("节点类型不合法：%s" % nt[:30])
        if nt:
            out["node_type"] = nt
        lim = op.get("limit", 30)
        if isinstance(lim, bool) or not isinstance(lim, int) or not 1 <= lim <= 200:
            raise OpError("limit 必须是 1~200 的整数")
        out["limit"] = lim
        return out

    if typ == "canvas_get_nodes":
        ids = op.get("ids")
        if not isinstance(ids, list) or not ids or len(ids) > 50:
            raise OpError("ids 必须是 1~50 个节点 id 的数组")
        out["ids"] = [_check_id(x, "ids 元素") for x in ids]
        return out

    if typ == "canvas_view_image":
        out["id"] = _check_id(op.get("id"), "id")
        return out

    if typ == "canvas_create_generation_flow":
        items = op.get("items")
        if not isinstance(items, list) or not items or len(items) > 12:
            raise OpError("items 必须是 1~12 个节点的数组")
        clean_items = []
        for it in items:
            if not isinstance(it, dict):
                raise OpError("items 元素必须是对象")
            nt = str(it.get("node_type") or "gen").strip()
            if nt not in NODE_TYPES:
                raise OpError("节点类型不合法：%s" % nt[:30])
            item = {"node_type": nt,
                    "name": str(it.get("name") or "")[:120],
                    "prompt": str(it.get("prompt") or "")[:4000],
                    "x": _num(it.get("x", 0), "x"),
                    "y": _num(it.get("y", 0), "y")}
            patch = it.get("patch") or {}
            if not isinstance(patch, dict):
                raise OpError("patch 必须是对象")
            cp = {}
            for k, v in patch.items():
                if k not in NODE_PATCH_FIELDS:
                    raise OpError("字段不允许设置：%s" % k)
                if k in NUM_FIELDS:
                    cp[k] = _num(v, k)
                elif k in STR_FIELDS:
                    cp[k] = str(v or "")[:4000]
                elif k in LIST_FIELDS:
                    if not isinstance(v, list):
                        raise OpError("%s 必须是数组" % k)
                    cp[k] = v[:200]
            if cp:
                item["patch"] = cp
            clean_items.append(item)
        out["items"] = clean_items
        # 连线用 items 的序号引用（0-based），避免模型猜新生成的 id
        conns = op.get("connections") or []
        if not isinstance(conns, list) or len(conns) > 30:
            raise OpError("connections 必须是 0~30 条的数组")
        clean_conns = []
        for c in conns:
            if not isinstance(c, dict):
                raise OpError("connections 元素必须是对象")
            a, b = c.get("from_index"), c.get("to_index")
            if isinstance(a, bool) or not isinstance(a, int) or not 0 <= a < len(clean_items):
                raise OpError("from_index 必须是 0~%d 的整数" % (len(clean_items) - 1))
            if isinstance(b, bool) or not isinstance(b, int) or not 0 <= b < len(clean_items):
                raise OpError("to_index 必须是 0~%d 的整数" % (len(clean_items) - 1))
            if a == b:
                raise OpError("不能把节点连到自己")
            clean_conns.append({"from_index": a, "to_index": b})
        out["connections"] = clean_conns
        return out

    if typ == "canvas_add_node":
        nt = str(op.get("node_type") or "gen").strip()
        if nt not in NODE_TYPES:
            raise OpError("节点类型不合法：%s（可选 %s）" % (
                nt[:30], "/".join(sorted(NODE_TYPES))))
        out["node_type"] = nt
        out["name"] = str(op.get("name") or "")[:120]
        prompt = op.get("prompt")
        out["prompt"] = str(prompt)[:4000] if prompt is not None else ""
        for k in ("x", "y"):
            out[k] = _num(op.get(k, 0), k)
        # patch 里可带 w/h/ratio/duration 等，走和 update 一样的白名单
        patch = op.get("patch") or {}
        if not isinstance(patch, dict):
            raise OpError("patch 必须是对象")
        clean = {}
        for k, v in patch.items():
            if k not in NODE_PATCH_FIELDS:
                raise OpError("字段不允许设置：%s" % k)
            if k in NUM_FIELDS:
                clean[k] = _num(v, k)
            elif k in STR_FIELDS:
                clean[k] = str(v or "")[:4000]
            elif k in LIST_FIELDS:
                if not isinstance(v, list):
                    raise OpError("%s 必须是数组" % k)
                clean[k] = v[:200]
        if "w" in clean and clean["w"] < 40:
            raise OpError("节点宽度不能小于 40")
        if "h" in clean and clean["h"] < 40:
            raise OpError("节点高度不能小于 40")
        if clean:
            out["patch"] = clean
        return out

    if typ == "canvas_update_node":
        out["id"] = _check_id(op.get("id"), "id")
        patch = op.get("patch")
        if not isinstance(patch, dict) or not patch:
            raise OpError("patch 必须是非空对象")
        clean = {}
        for k, v in patch.items():
            if k not in NODE_PATCH_FIELDS:
                raise OpError("字段不允许修改：%s" % k)
            if k in NUM_FIELDS:
                clean[k] = _num(v, k)
            elif k in STR_FIELDS:
                clean[k] = str(v or "")[:4000]
            elif k in LIST_FIELDS:
                if not isinstance(v, list):
                    raise OpError("%s 必须是数组" % k)
                clean[k] = v[:200]
            elif k in ("w", "h"):
                clean[k] = _num(v, k)
        if not clean:
            raise OpError("patch 里没有可用字段")
        if "w" in clean and clean["w"] < 40:
            raise OpError("节点宽度不能小于 40")
        if "h" in clean and clean["h"] < 40:
            raise OpError("节点高度不能小于 40")
        out["patch"] = clean
        return out

    if typ == "canvas_insert_media":
        src = str(op.get("src") or "").strip()
        if not src or len(src) > 2000:
            raise OpError("src 不能为空或超过 2000 字")
        if not _SRC_OK.match(src):
            raise OpError("src 只允许本地媒体路径或 http(s)/data:image 地址")
        out["src"] = src
        out["name"] = str(op.get("name") or "图片")[:120]
        nt = str(op.get("node_type") or "image").strip()
        if nt not in ("image", "genimg", "video"):
            raise OpError("node_type 只能是 image / genimg / video")
        out["node_type"] = nt
        for k in ("x", "y"):
            out[k] = _num(op.get(k, 0), k)
        return out

    if typ == "canvas_connect_nodes":
        out["from_id"] = _check_id(op.get("from_id"), "from_id")
        out["to_id"] = _check_id(op.get("to_id"), "to_id")
        out["kind"] = str(op.get("kind") or "link")[:20]
        return out

    if typ == "canvas_delete_node":
        out["id"] = _check_id(op.get("id"), "id")
        return out

    if typ == "canvas_set_view":
        for k in ("x", "y", "k"):
            if k in op:
                out[k] = _num(op[k], k)
        if "k" in out and not 0.1 <= out["k"] <= 5:
            raise OpError("缩放 k 必须在 0.1~5 之间")
        return out

    raise OpError("不认识的画布操作：%s" % typ[:40])


def _make_node(nt, name, prompt, x, y, patch=None):
    """构造一个新节点，默认字段与 app.js addNode 对齐。"""
    n = {
        "id": _new_id(), "type": nt, "name": name, "src": "",
        "x": x, "y": y,
        "w": 560 if nt in ("gen", "genimg") else 300,
        "h": 430 if nt == "gen" else (400 if nt == "genimg" else 160),
        "text": "", "prompt": prompt, "ph": "",
        "duration": 8, "resolution": "768P", "ratio": "16:9",
        "model": "", "prov": "", "imgModel": "", "quality": "1K",
        "taskId": "", "status": "", "error": "", "refs": [],
        "frameRef": "", "genMode": "", "startedAt": 0, "elapsed": 0,
        "shot": None, "splitIds": [],
    }
    n.update(patch or {})
    return n


def _apply_one(board, op):
    typ = op["type"]
    nodes = board.setdefault("nodes", [])
    edges = board.setdefault("edges", [])

    if typ == "canvas_get_state":
        return {"ok": True}

    if typ == "canvas_list_nodes":
        return {"ok": True, "count": len(nodes)}

    if typ == "canvas_add_node":
        n = _make_node(op["node_type"], op["name"], op["prompt"],
                       op["x"], op["y"], op.get("patch"))
        nodes.append(n)
        return {"ok": True, "id": n["id"], "type": n["type"], "name": n["name"]}

    if typ == "canvas_create_generation_flow":
        # 一次建多个节点 + 连线，在副本上原子执行；连线按 items 序号引用新 id。
        made = []
        for it in op["items"]:
            n = _make_node(it["node_type"], it["name"], it["prompt"],
                           it["x"], it["y"], it.get("patch"))
            nodes.append(n)
            made.append(n)
        new_edges = []
        for c in op["connections"]:
            a, b = made[c["from_index"]]["id"], made[c["to_index"]]["id"]
            e = {"id": _new_id("e"), "from": a, "to": b, "kind": "link"}
            edges.append(e)
            new_edges.append(e["id"])
        return {"ok": True,
                "created": [{"id": n["id"], "type": n["type"], "name": n["name"]}
                            for n in made],
                "connection_ids": new_edges}

    if typ == "canvas_update_node":
        n = _find(board, op["id"])
        n.update(op["patch"])
        return {"ok": True, "id": n["id"], "updated": sorted(op["patch"])}

    if typ == "canvas_insert_media":
        nt = op["node_type"]
        n = {
            "id": _new_id(), "type": nt, "name": op["name"], "src": op["src"],
            "x": op["x"], "y": op["y"], "w": 560 if nt == "genimg" else 360,
            "h": 400 if nt == "genimg" else 240,
            "status": "ok", "prompt": "", "text": "", "error": "",
            "refs": [], "ratio": "", "duration": 0,
        }
        nodes.append(n)
        return {"ok": True, "id": n["id"], "type": nt}

    if typ == "canvas_connect_nodes":
        a, b = op["from_id"], op["to_id"]
        if a == b:
            raise OpError("不能把节点连到自己")
        _find(board, a)
        _find(board, b)
        if any(e.get("from") == a and e.get("to") == b for e in edges if isinstance(e, dict)):
            raise OpError("这条连线已经存在")
        e = {"id": _new_id("e"), "from": a, "to": b, "kind": op["kind"]}
        edges.append(e)
        return {"ok": True, "id": e["id"]}

    if typ == "canvas_delete_node":
        nid = op["id"]
        _find(board, nid)
        board["nodes"] = [n for n in nodes
                          if not (isinstance(n, dict) and n.get("id") == nid)]
        board["edges"] = [e for e in edges
                          if not (isinstance(e, dict)
                                  and (e.get("from") == nid or e.get("to") == nid))]
        return {"ok": True, "id": nid}

    if typ == "canvas_set_view":
        view = board.setdefault("view", {"x": 0, "y": 0, "k": 1})
        for k in ("x", "y", "k"):
            if k in op:
                view[k] = op[k]
        return {"ok": True, "view": dict(view)}

    raise OpError("不认识的画布操作：%s" % typ[:40])


def apply_ops(board, ops):
    """在画板副本上按顺序执行 ops。成功返回 (新画板, 执行记录)；失败抛 OpError。

    入参 board 不会被改动——调用方只有拿到返回值才去 save_board，
    这样任何一步失败都等于什么都没发生。
    """
    if not isinstance(board, dict):
        raise OpError("画板数据必须是对象")
    if not isinstance(ops, list) or not ops:
        raise OpError("ops 必须是非空数组")
    if len(ops) > 30:
        raise OpError("一次最多 30 个操作")
    work = copy.deepcopy(board)
    checked = [validate_op(o) for o in ops]
    effects = []
    for i, op in enumerate(checked):
        try:
            eff = _apply_one(work, op)
        except OpError as e:
            raise OpError("第 %d 步 %s 失败：%s" % (i + 1, op["type"], e))
        eff["op"] = op["type"]
        effects.append(eff)
    return work, effects


def describe(board, tool, args=None):
    """只读工具：给模型看的画板摘要，避免把整份 JSON 塞进上下文。"""
    args = args if isinstance(args, dict) else {}
    nodes = [n for n in (board.get("nodes") or []) if isinstance(n, dict)]
    if tool == "canvas_list_nodes":
        nt = str(args.get("node_type") or "").strip()
        if nt:
            nodes = [n for n in nodes if n.get("type") == nt]
        nodes = nodes[:int(args.get("limit") or 30)]
        return {"ok": True, "count": len(nodes), "nodes": [
            {"id": n.get("id"), "type": n.get("type"), "name": n.get("name") or "",
             "x": n.get("x"), "y": n.get("y"),
             "prompt": str(n.get("prompt") or "")[:200],
             "has_src": bool(n.get("src")), "status": n.get("status") or ""}
            for n in nodes]}

    if tool == "canvas_get_nodes":
        # 按 ids 读完整字段：只做浅层白名单，避免把内部对象/超长字段塞进上下文。
        wanted = {str(x) for x in (args.get("ids") or [])}
        detail_keys = ("id", "type", "name", "src", "x", "y", "w", "h",
                       "text", "prompt", "ph", "duration", "resolution",
                       "ratio", "model", "prov", "imgModel", "quality",
                       "status", "error", "refs", "frameRef", "genMode",
                       "elapsed", "shot", "splitIds", "prio")
        found = [n for n in nodes if n.get("id") in wanted]
        out = []
        for n in found:
            d = {k: n[k] for k in detail_keys if k in n}
            if isinstance(d.get("prompt"), str):
                d["prompt"] = d["prompt"][:12000]
            if isinstance(d.get("text"), str):
                d["text"] = d["text"][:12000]
            out.append(d)
        got = {n.get("id") for n in found}
        return {"ok": True, "count": len(out), "nodes": out,
                "missing_ids": [x for x in wanted if x not in got]}

    if tool == "canvas_view_image":
        nid = str(args.get("id") or "").strip()
        n = next((x for x in nodes if x.get("id") == nid), None)
        if not n:
            return {"ok": False, "error": "画布上没有这个节点：%s" % nid[:40]}
        src = str(n.get("src") or "").strip()
        if not src:
            return {"ok": False, "error": "这个节点还没有图片/视频，无法查看"}
        return {"ok": True, "id": nid, "src": src,
                "name": str(n.get("name") or ""), "type": n.get("type") or ""}

    gens = [n for n in nodes if n.get("type") in ("gen", "genimg")]
    imgs = [n for n in nodes if n.get("src") and n.get("type") not in ("gen", "genimg")]
    view = board.get("view") or {}
    lines = ["画板共 %d 个节点：生成卡 %d，图片/资产 %d，连线 %d" % (
        len(nodes), len(gens), len(imgs), len(board.get("edges") or []))]
    lines.append("视口 x=%s y=%s 缩放=%s" % (
        round(view.get("x") or 0, 1), round(view.get("y") or 0, 1),
        round(view.get("k") or 1, 3)))
    for i, n in enumerate(gens[:40], 1):
        lines.append("#%d %s｜%s｜%s｜%s" % (
            i, n.get("id"), n.get("type"), n.get("name") or "未命名",
            "有片" if n.get("src") else "无片"))
        if n.get("prompt"):
            lines.append("   提示词：" + str(n["prompt"])[:160])
    if imgs:
        lines.append("资产图：" + "、".join(str(n.get("name") or n.get("id"))
                                        for n in imgs[:20]))
    return {"ok": True, "result": "\n".join(lines)}
