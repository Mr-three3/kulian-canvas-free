# -*- coding: utf-8 -*-
"""服务端任务队列：把「点一次」变成「排一队」。

这一层只做调度，完全不碰各家协议——协议的事在 vendors.py，接口怎么选、图怎么传
在 server.py。这里负责的是：

  · 排队：一次提交 N 个镜头，按顺序开跑
  · 并发：同时最多跑 concurrency 个，别把中转站打到 429
  · 重试：可恢复的错误退避重试，4xx 这类硬错误直接判死
  · 续跑：服务重启后，拿回 task_id 接着查，不重复提交
  · 幂等：同样的请求算个 hash，命中过就直接复用，改一个字才重跑

submit(job) -> {"task_id", "provider", "mode", "note", "url"?}
poll(job)   -> {"status", "progress", "url", "error"}
save(job, url) -> 落盘后的本地文件名
三个回调由 server.py 提供，所以这个文件可以单独跑测试。
"""

import hashlib
import json
import os
import threading
import time

PENDING = "PENDING"
RUN = "RUN"
OK = "OK"
FAIL = "FAIL"
CANCEL = "CANCEL"

DONE = (OK, FAIL, CANCEL)


def prio_of(job):
    """取任务的分级数字（0=P0 关键戏 / 1=P1 常规 / 2=P2 过场空镜）。

    这里不能用 `job.get("prio") or 1` —— P0 的值就是 0，
    `or` 会把 0 当成「空值」扔掉，于是所有 P0 全都退化成 P1：
    关键镜头不再优先派发，统计里的 P0 数永远是 0，质检分级也跟着偏一级。
    整个分级调度就是被这一个 `or` 废掉的。
    """
    v = (job or {}).get("prio")
    if v is None:
        return 1
    try:
        return int(v)
    except (TypeError, ValueError):
        return 1


class JobError(Exception):
    """带「值不值得重试」标记的错误。4xx 重试也是白重试。"""

    def __init__(self, msg, retryable=True, code=0):
        Exception.__init__(self, msg)
        self.msg = str(msg)[:400]
        self.retryable = retryable
        self.code = code


class Scheduler(object):
    def __init__(self, path, submit, poll, save, concurrency=2,
                 cache_path="", media_dir="", poll_interval=3.0, log=None,
                 on_done=None, prepare=None):
        self.path = path
        self.media_dir = media_dir or os.path.dirname(path)
        self.cache_path = cache_path or os.path.join(os.path.dirname(path), "gencache.json")
        self.submit = submit
        self.poll = poll
        self.save = save
        self.on_done = on_done          # 出片成功后调（画布用它自动质检）
        self.prepare = prepare          # 提交前调，可以改写 spec（尾帧衔接靠它）
        self.concurrency = max(1, min(6, int(concurrency or 2)))
        self.poll_interval = max(1.0, float(poll_interval or 3.0))
        self.log = log or (lambda *a: None)

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._seq = 0
        self._jobs = []
        self._cache = {}
        self.max_tries = 3
        self.timeout = {"video": 1500, "image": 420}   # 秒

        # 托管模式：night = 出事也硬跑到底（默认）；day = 出事就停下来等人
        self.mode = "night"
        self.hold = False
        self.hold_reason = ""

        self._load()
        self._resume()

    # ---------------------------------------------------------------- 持久化
    def _load(self):
        d = None
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            d = None
        if isinstance(d, dict):
            self._jobs = [j for j in (d.get("jobs") or []) if isinstance(j, dict)]
            self._seq = int(d.get("seq") or 0)
            # 上次是白天托管模式停住的，重启后照样停住，别把「暂停派发」悄悄丢掉
            if str(d.get("mode") or "") in ("day", "night"):
                self.mode = str(d.get("mode"))
            if d.get("hold"):
                self.hold = True
                self.hold_reason = str(d.get("holdReason") or "上次暂停派发，等人工确认")
        else:
            self._jobs = []
            self._seq = 0
        try:
            with open(self.cache_path, "r", encoding="utf-8") as f:
                c = json.load(f)
            if isinstance(c, dict):
                self._cache = {k: v for k, v in c.items() if isinstance(v, str)}
        except Exception:
            self._cache = {}

    def _save_locked(self):
        # 只留最近 200 条，队列不是账本，别让它无限长
        if len(self._jobs) > 200:
            keep = [j for j in self._jobs if j.get("status") not in DONE]
            rest = [j for j in self._jobs if j.get("status") in DONE][-120:]
            self._jobs = sorted(keep + rest, key=lambda j: j.get("seq") or 0)
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                # mode/hold 也落盘：白天托管模式一旦失败就暂停派发，重启后若悄悄复位，
                # 用户看到的是「排了一队却不动」，现场没有任何痕迹可查。
                json.dump({"seq": self._seq, "jobs": self._jobs,
                           "mode": self.mode, "hold": bool(self.hold),
                           "holdReason": str(self.hold_reason or "")}, f,
                          ensure_ascii=False)
            os.replace(tmp, self.path)
        except Exception as e:
            self.log("jobs 保存失败：%s" % e)

    def _save(self):
        with self._lock:
            self._save_locked()

    def _cache_save(self):
        try:
            with self._lock:
                cut = dict(list(self._cache.items())[-800:])
                self._cache = cut
                tmp = self.cache_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(cut, f, ensure_ascii=False)
                os.replace(tmp, self.cache_path)
        except Exception:
            pass

    def _resume(self):
        """上次没跑完的，状态退回排队；task_id 留着，起来先接着查，不重复提交。"""
        n = 0
        for j in self._jobs:
            if j.get("status") == RUN:
                j["status"] = PENDING
                j["not_before"] = 0
                n += 1
        if n:
            self._save()
            self.log("队列：%d 个任务上次没跑完，已放回队列接着跑" % n)

    # ---------------------------------------------------------------- 生命周期
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._tick, name="canvas-jobs",
                                        daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _tick(self):
        while not self._stop.wait(0.5):
            try:
                self._dispatch()
            except Exception as e:      # 别让一次意外把队列线程弄死
                self.log("队列循环异常：%s" % e)

    def _dispatch(self):
        with self._lock:
            if self.hold:
                return
            running = sum(1 for j in self._jobs if j.get("status") == RUN)
            if running >= self.concurrency:
                return
            now = time.time()
            # 挑任务：先看依赖（上一镜没出片就不能动），
            # 再按分级排（P0 优先，同级按排队先后）。
            ready = []
            for j in self._jobs:
                if j.get("status") != PENDING:
                    continue
                if float(j.get("not_before") or 0) > now:
                    continue
                if not self._dep_ready(j):
                    continue
                ready.append(j)
            if not ready:
                return
            ready.sort(key=lambda j: (prio_of(j), int(j.get("seq") or 0)))
            cand = ready[0]
            cand["status"] = RUN
            cand["started"] = int(now)
            cand["tries"] = int(cand.get("tries") or 0) + 1
            jid = cand["id"]
            self._save_locked()
        threading.Thread(target=self._run, args=(jid,), daemon=True).start()

    def _dep_ready(self, j):
        """依赖的上一镜出片了吗？

        成或败都算出片了 —— 失败也得让后面接着跑，不能整条链卡死。
        上一镜有多版候选时，要等它的候选全跑完再放行：
        尾帧是从上一镜的结果里抽的，还有候选在跑的话，
        接上去的那一帧就不确定是哪一版了。
        """
        dep = str(j.get("after") or "").strip()
        if not dep:
            return True
        seen = False
        for x in self._jobs:
            if x.get("node") != dep:
                continue
            seen = True
            if x.get("status") in (PENDING, RUN):
                return False          # 上一镜还有活没干完 → 先等着
        # 上一镜全跑完了（或者压根不在队列里）→ 放行
        return True

    # ---------------------------------------------------------------- 对外操作
    def enqueue(self, bid, node, kind, spec, name="", title="",
                prio=1, after="", cand=0, max_tries=0, run_id=""):
        """排一个任务。

        run_id —— 一键全自动的来源 run（手工入队默认空）。job 态仍以队列为准，
                  这个字段只用来把 run 级取消和 HUD 单项取消对称起来。

        prio  —— 镜头分级（P0=0 关键戏 / P1=1 常规 / P2=2 过场空镜）。
                 派发时同级按排队顺序，跨级 P0 先跑：关键镜头早点出片，
                 出问题能早发现，早重做。
        after —— 依赖的「上一个镜头节点 id」。上一镜出片（成或败）之前，
                 这一镜不派发。尾帧衔接线就靠它把镜头串成有序的链。
        cand  —— 候选序号。同一镜头出多个候选时用它区分，
                 去重时也带上它，否则第二条候选会被当成重复单挡掉。
        """
        with self._lock:
            for j in self._jobs:
                if (j.get("bid") == bid and j.get("node") == node
                        and int(j.get("cand") or 0) == int(cand or 0)
                        and j.get("status") in (PENDING, RUN)):
                    return j              # 同一条候选已经在队里了，别排第二遍
            self._seq += 1
            j = {
                "id": "j%05d" % self._seq,
                "seq": self._seq,
                "bid": bid or "",
                "node": node or "",
                "kind": kind,
                "name": name or title or "",
                "title": title or name or "",
                "spec": spec or {},
                "hash": self._hash(spec, cand),
                "status": PENDING,
                "tries": 0,
                "task_id": "",
                "provider": "",
                "progress": "",
                "local": "",
                "err": "",
                "at": int(time.time()),
                "started": 0,
                "ended": 0,
                "not_before": 0,
                "prio": int(prio if prio is not None else 1),
                "after": after or "",
                "cand": int(cand or 0),
                "maxTries": int(max_tries or 0),
                "run_id": str(run_id or ""),
            }
            self._jobs.append(j)
            self._save_locked()
            return j

    def list(self, bid=None, limit=200):
        with self._lock:
            out = [dict(j) for j in self._jobs if (bid is None or j.get("bid") == bid)]
        out.sort(key=lambda j: j.get("seq") or 0)
        return out[-limit:]

    def get(self, jid):
        with self._lock:
            for j in self._jobs:
                if j["id"] == jid:
                    return j
        return None

    def stats(self, bid=None):
        with self._lock:
            pool = [j for j in self._jobs if (bid is None or j.get("bid") == bid)]
            out = {
                "total": len(pool),
                "pending": sum(1 for j in pool if j["status"] == PENDING),
                "running": sum(1 for j in pool if j["status"] == RUN),
                "ok": sum(1 for j in pool if j["status"] == OK),
                "fail": sum(1 for j in pool if j["status"] == FAIL),
                "concurrency": self.concurrency,
                "byPrio": {str(p): sum(1 for j in pool
                                       if j["status"] in (PENDING, RUN)
                                       and prio_of(j) == p)
                           for p in (0, 1, 2)},
            }
            return out

    def cancel(self, jid):
        j = self.get(jid)
        if not j:
            return False
        with self._lock:
            if j["status"] in DONE:
                return False
            j["cancel"] = True
            if j["status"] == PENDING:
                j["status"] = CANCEL
                j["ended"] = int(time.time())
            self._save_locked()
        return True

    def retry(self, jid):
        j = self.get(jid)
        if not j:
            return False
        with self._lock:
            if j["status"] not in (FAIL, CANCEL):
                return False
            j["status"] = PENDING
            j["err"] = ""
            j["progress"] = ""
            j["tries"] = 0
            j["not_before"] = 0
            j["cancel"] = False
            j["task_id"] = ""
            j["ended"] = 0
            self._save_locked()
        return True

    def retry_failed(self, bid=""):
        """把一块画板上所有失败的镜头一起重排 —— 白天托管补镜头用。"""
        n = 0
        with self._lock:
            for j in self._jobs:
                if bid and j.get("bid") != bid:
                    continue
                if j.get("status") != FAIL:
                    continue
                j["status"] = PENDING
                j["err"] = ""
                j["progress"] = ""
                j["tries"] = 0
                j["not_before"] = 0
                j["cancel"] = False
                j["task_id"] = ""
                j["ended"] = 0
                n += 1
            if n:
                self.hold = False
                self.hold_reason = ""
                self._save_locked()
        return n

    def clear(self, bid, only_done=True):
        with self._lock:
            before = len(self._jobs)
            self._jobs = [j for j in self._jobs
                          if not (j.get("bid") == bid
                                  and (not only_done or j["status"] in DONE))]
            self._save_locked()
            return before - len(self._jobs)

    # ---------------------------------------------------------------- 执行
    def _hash(self, spec, cand=0):
        """请求指纹：判断「这个请求跟之前跑过的那个是不是同一个」。

        候选序号也算进指纹里 —— 同一镜头的第 1 版和第 2 版参数完全一样，
        指纹若也一样，第 2 版会直接复用第 1 版的成片，
        「多出几版挑最顺滑的」就变成把同一张图给了两遍。
        """
        try:
            blob = json.dumps({"spec": spec or {}, "cand": int(cand or 0)},
                               ensure_ascii=False, sort_keys=True)
        except Exception:
            blob = "%s#%s" % (spec, cand)
        return hashlib.md5(blob.encode("utf-8")).hexdigest()[:16]

    def _patch(self, jid, **kv):
        with self._lock:
            j = self.get(jid)
            if not j:
                return None
            j.update(kv)
            self._save_locked()
            return dict(j)

    def _run(self, jid):
        job = self.get(jid)
        if not job:
            return
        try:
            # 提交前允许改写 spec：上一镜的尾帧这时才刚抽出来，
            # 得先把首帧接上再交给接口，不然这一镜就是「凭空起一镜」。
            if self.prepare:
                try:
                    new_spec = self.prepare(job)
                    if isinstance(new_spec, dict) and new_spec:
                        # spec 变了（接了上一镜的尾帧），哈希也得跟着变，
                        # 否则会拿别的镜头的成片来「复用」，那就串味了
                        self._patch(jid, spec=new_spec,
                                    hash=self._hash(new_spec, job.get("cand")))
                        job = self.get(jid) or job
                except Exception as e:
                    self.log("准备请求失败：%s" % str(e)[:120])

            # 同样的请求跑过就复用，别为了同一张画面再花一次钱
            hit = self._cache.get(job.get("hash") or "")
            if hit and os.path.isfile(os.path.join(self._work_dir(), hit)):
                self._finish_ok(jid, hit, cached=True)
                return

            if not job.get("task_id"):
                out = self.submit(job) or {}
                tid = out.get("task_id") or ""
                if not tid:
                    raise JobError("接口没返回任务 id", retryable=False)
                self._patch(jid, task_id=tid,
                            provider=out.get("provider") or "",
                            mode=out.get("mode") or "",
                            progress="已提交")
                if out.get("local"):      # 只给 base64 的站，提交时就落好了盘
                    self._finish_ok(jid, out["local"])
                    return
                if out.get("url"):        # 同步型接口，提交就给了地址
                    local = self.save(job, out["url"])
                    self._finish_ok(jid, local)
                    return

            deadline = time.time() + self.timeout.get(job.get("kind"), 900)
            soft = 0
            while not self._stop.is_set():
                if (self.get(jid) or {}).get("cancel"):
                    self._patch(jid, status=CANCEL, ended=int(time.time()))
                    return
                if time.time() > deadline:
                    raise JobError("等了太久还没出结果（超过 %d 分钟）"
                                   % (self.timeout.get(job.get("kind"), 900) // 60))
                time.sleep(self.poll_interval)
                r = self.poll(self.get(jid)) or {}
                st = r.get("status") or RUN
                if r.get("progress"):
                    self._patch(jid, progress=r["progress"])
                if st == OK and r.get("url"):
                    local = self.save(job, r["url"])
                    self._finish_ok(jid, local)
                    return
                if st == FAIL:
                    msg = r.get("error") or "上游返回失败"
                    if soft < 2 and r.get("soft"):
                        soft += 1
                        continue
                    raise JobError(msg, retryable=bool(r.get("soft")))
            self._patch(jid, status=PENDING, not_before=0)
        except JobError as e:
            self._fail(jid, e.msg, e.retryable)
        except Exception as e:
            self._fail(jid, "%s: %s" % (type(e).__name__, e), True)

    def _work_dir(self):
        return self.media_dir

    def _finish_ok(self, jid, local, cached=False):
        job = self._patch(jid, status=OK, local=local or "", progress="",
                          error="", err="", ended=int(time.time()))
        if job and job.get("hash") and local:
            with self._lock:
                self._cache[job["hash"]] = local
            self._cache_save()
        if cached and job:
            self.log("队列：命中缓存，直接复用 %s" % local)
        # 出片成功了：交给外面的钩子（画布用它自动跑质检）。
        # 单独开线程，别让一次质检把队列卡住；钩子自己出错也只记日志，不影响任务结果。
        if job and local and self.on_done:
            def _hook(j, f):
                try:
                    self.on_done(j, f)
                except Exception as e:
                    self.log("队列：完成回调出错 —— %s" % str(e)[:120])
            threading.Thread(target=_hook, args=(dict(job), local), daemon=True).start()

    def _fail(self, jid, msg, retryable):
        job = self.get(jid)
        if not job:
            return
        tries = int(job.get("tries") or 1)
        # 分级调度：关键镜（P0）允许多试几次 —— 它的画面值更高，
        # 一次网络抖动不该就把它判死。普通镜照旧。
        limit = int(job.get("maxTries") or self.max_tries)
        if retryable and tries < limit:
            wait = 5 * (2 ** (tries - 1))
            self._patch(jid, status=PENDING, err=str(msg)[:300],
                        not_before=time.time() + wait,
                        task_id="",          # 重新提交，别拿旧任务号去查
                        progress="%d 秒后重试（第 %d 次）" % (wait, tries))
            self.log("队列：%s 失败，%d 秒后重试 —— %s" % (jid, wait, str(msg)[:80]))
        else:
            self._patch(jid, status=FAIL, err=str(msg)[:300], ended=int(time.time()))
            self.log("队列：%s 判死 —— %s" % (jid, str(msg)[:120]))
            if self.mode == "day":
                self.hold = True
                self.hold_reason = "「%s」失败：%s" % (
                    job.get("title") or job.get("name") or jid, str(msg)[:120])
                self.log("队列：白天托管模式，已暂停派发，等人工确认")

    def set_mode(self, mode):
        m = "day" if str(mode) == "day" else "night"
        with self._lock:
            self.mode = m
            if m == "night":
                self.hold = False
                self.hold_reason = ""
            self._save_locked()
        return self.mode

    def set_concurrency(self, n):
        """第三方限流时临时降并发；只改内存，重启后恢复配置值。"""
        with self._lock:
            self.concurrency = max(1, min(6, int(n or self.concurrency)))
        return self.concurrency

    def resume(self):
        with self._lock:
            self.hold = False
            self.hold_reason = ""
            self._save_locked()
        return True
