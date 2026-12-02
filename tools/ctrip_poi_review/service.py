"""景区 POI 数据工作台 —— 常驻服务（网页 + 接口）。

    python service.py --channel chrome            # 默认 http://127.0.0.1:8800 ，浏览器打开即是工作台
    python service.py --cities 北京市,上海市 --port 8800   # 只看部分城市（默认全国）

- 网页：总览 / 核对 / 图片采集 / 数据预览 / 图片预览 / 任务中心（web/ 目录，React + Semi Design 本地副本，无需构建、不依赖 CDN）
- 核对：网页里的核对面板（与 panel.js 同一份代码），搜索由服务端浏览器在携程搜索框里输入、读下拉结果
- 任务队列：自动审核（auto_review）、点评图片采集（images）逐个执行；进度、日志、取消；遇到登录/验证停在「需要人工」
- 服务端浏览器两个标签页：一个给核对搜索，一个给后台任务，互不打断；浏览器目录和 `review.py run` 分开，可以同时开
"""
import argparse
import asyncio
import collections
import contextlib
import itertools
import json
import re
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

import uvicorn
from fastapi import Body, FastAPI, HTTPException
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

import ai_judge
import ai_label
import crawler
import cs_expand
import cs_synth
import guide_synth
import db
import review
import td_view

HERE = Path(__file__).resolve().parent
WEB = HERE / "web"
JOB_TYPES = {"auto_review": "自动审核", "images": "采集点评图片", "cs_synth": "客服对话生成", "cs_load": "训练数据写入 MySQL", "ai_label": "AI 标注"}
CS_MODE_NAMES = {"rewrite": "客服对话改写", "expand": "客服对话扩展", "guide_eval": "讲解内容评价生成", "guide_narr": "个性化讲解生成"}


class Job:
    _ids = itertools.count(1)

    def __init__(self, type_, params):
        self.id = next(self._ids)
        self.type, self.params = type_, params
        self.status = "queued"  # queued / running / done / failed / cancelled / need_human
        self.done = self.total = 0
        self.created = time.strftime("%Y-%m-%d %H:%M:%S")
        self.started = self.finished = None
        self.result = self.error = None
        self.cancel = False
        self.log = collections.deque(maxlen=2000)

    def write(self, msg):
        self.log.append(f"{time.strftime('%H:%M:%S')} {msg}")

    def brief(self):
        name = CS_MODE_NAMES.get((self.params or {}).get("mode")) if self.type == "cs_synth" else None
        return dict(id=self.id, type=self.type, type_name=name or JOB_TYPES.get(self.type, self.type), params=self.params,
                    status=self.status, done=self.done, total=self.total, created=self.created, started=self.started,
                    finished=self.finished, result=self.result, error=self.error, last=self.log[-1] if self.log else "")


class Service:
    def __init__(self, args):
        self.args = args
        self.jobs: dict[int, Job] = {}
        self.queue: asyncio.Queue = asyncio.Queue()
        profile = Path(args.profile)
        profile.mkdir(parents=True, exist_ok=True)
        self.prefs = review.DbPrefs(profile / "hq_prefs.json")  # 设置存在 MySQL（hq_app_settings），浏览器目录里留一份备份
        self.browser = review.LazyBrowser(args, prefs=self.prefs)
        self.gate = review.BrowserGate()  # 浏览器使用中 / 重建中的协调
        self.current: Job | None = None
        self.review_searcher = None
        self._rs_lock = asyncio.Lock()
        self._rpc = review.make_rpc(self.get_review_searcher, self.prefs, export_url="/api/export.csv")
        # 边核对边采集：审核通过的景区排进采图队列，用单独的标签页在后台采
        self.follow_q: asyncio.Queue = asyncio.Queue()
        self.follow_pending: list[str] = []
        self.follow = dict(paused=False, current=None, done=0, images=0, failed=0, limited=0, message="", cool_until=0, cool_reason="")
        self.follow_throttle = None
        self.follow_log = collections.deque(maxlen=300)
        self.follow_page = None
        # 正在采集的 POI（follow = 边核对边采集，job = 任务中心的采集任务），用于展示进度和「下一个 POI」
        self.active: dict[str, dict] = {}

    def track(self, source, c, target, job_id=None):
        if c is None:
            self.active.pop(source, None)
            return
        info = dict(source=source, job_id=job_id, scenic_id=target["scenic"]["id"], scenic_name=target["scenic"].get("name"),
                    poi_id=target["poi"].get("poiId"), poi_name=target["poi"].get("poiName"), poi_uri=target["poi"].get("poiUri"),
                    pages=0, images=0, empty_run=0, max_pages=c.max_pages, empty_limit=c.empty_limit,
                    started=time.strftime("%H:%M:%S"), crawler=c)

        def on_progress(stat):
            info.update(pages=stat["pages"], images=stat["images"], empty_run=stat["empty_run"])
        c.on_progress = on_progress
        self.active[source] = info

    def active_brief(self):
        return [{k: v for k, v in a.items() if k != "crawler"} for a in self.active.values()]

    def empty_limit(self):
        v = self.prefs.get("collect_empty_pages")
        return 10 if v in (None, "") else int(v)

    async def rpc(self, method, payload):
        if method == "browser_state":  # 核对面板：搜索等太久时看看是不是在等浏览器重建
            return dict(restarting=self.gate.restarting, in_use=self.gate.active)
        if method in ("search", "fetch_address", "locate_input"):  # 要用浏览器的：重建时等一等
            async with self.gate.use():
                res = await self._rpc(method, payload)
        else:
            res = await self._rpc(method, payload)
        if method == "status" and (payload or {}).get("status") == "done":
            self.enqueue_follow(payload.get("scenic_id"))
        return res

    def follow_enabled(self):
        return self.prefs.get("auto_collect", True) is not False

    def enqueue_follow(self, scenic_id):
        if scenic_id and self.follow_enabled() and scenic_id not in self.follow_pending:
            self.follow_pending.append(scenic_id)
            self.follow_q.put_nowait(scenic_id)

    def flog(self, msg):
        self.follow_log.append(f"{time.strftime('%H:%M:%S')} {msg}")

    async def follow_worker(self):
        while True:
            sid = await self.follow_q.get()
            while self.follow["paused"]:
                await asyncio.sleep(2)
            try:
                if sid in self.follow_pending:
                    self.follow_pending.remove(sid)
                st0 = {}
                targets = db.crawl_targets(dict(scenic_id=sid), stats=st0)
                if not targets:
                    if st0.get("skipped"):
                        self.flog(f"{sid}：保留的 {st0['skipped']} 个 POI 之前都采过，跳过")
                    continue
                th = self.follow_throttle = self.follow_throttle or crawler.Throttle.from_prefs(self.prefs)
                th.streak_limit = max(1, int(self.prefs.get("collect_limit_streak") or 3))  # 设置页改了立即生效
                th.cooldown_min = max(1, float(self.prefs.get("collect_cooldown_min") or 30))
                th.daily_cap = int(self.prefs.get("collect_daily_poi_cap") or 0)
                mp = int(self.prefs.get("collect_max_pages") or 20)
                mi = int(self.prefs.get("collect_max_images") if self.prefs.get("collect_max_images") is not None else 300)
                for t in targets:
                    if th.daily_full():
                        await self.follow_cool(th)
                    name = f"{t['scenic']['name']} / {t['poi'].get('poiName')}"
                    self.follow["current"] = name
                    for _attempt in range(3):  # 被浏览器重建打断的，重建后接着采这个 POI
                        async with self.gate.use():  # 采一个 POI 期间不重建浏览器；重建后用新的标签页
                            if self.follow_page is None or self.follow_page.is_closed():
                                self.follow_page = await self.browser.new_page()
                            c = crawler.CommentImageCrawler(self.follow_page, max_pages=mp, max_images=mi, log=self.flog,
                                                            empty_limit=self.empty_limit())
                            self.track("follow", c, t)
                            try:
                                st = await c.crawl(t)
                            finally:
                                self.track("follow", None, None)
                        if not st.get("interrupted"):
                            break
                        self.flog(f"{name}：浏览器重建打断，已采 {st['pages']} 页，重建后接着采")
                    self.follow["images"] += st["images"]
                    self.follow["limited"] += bool(st.get("limited"))
                    self.flog(f"{name}：{st['pages']} 页，新增图片 {st['images']}；{st['stop']}")
                    if th.record(st):
                        self.follow["current"] = None
                        await self.follow_cool(th)
                self.follow["done"] += 1
            except crawler.NeedHuman as e:
                self.follow.update(paused=True, message=str(e))
                self.flog(f"暂停：{e}")
                self.follow_pending.insert(0, sid)
                self.follow_q.put_nowait(sid)
            except Exception as e:  # noqa: BLE001
                self.follow["failed"] += 1
                self.flog(f"{sid} 采集失败：{type(e).__name__}: {e}")
            finally:
                self.follow["current"] = None

    async def follow_cool(self, th):
        """疑似限流 / 到每日上限：冷却等待（页面上显示原因和剩余时间，可点「立即继续」提前结束）。"""
        self.follow.update(cool_until=th.until, cool_reason=th.reason)
        self.flog(f"冷却：{th.reason}")
        await th.wait(lambda: not self.follow.get("cool_until"), self.flog, tick=300)
        self.follow.update(cool_until=0, cool_reason="")
        self.flog("冷却结束，继续采集")

    async def restart_browser(self, reason="手动重启"):
        """重建浏览器：等正在用浏览器的操作做完（最多 5 分钟），关掉整个浏览器，下次用的时候重新启动（用户目录不变，登录状态保留）。"""
        async def do():
            await self.browser.restart(reason)
            self.review_searcher = None
            self.follow_page = None
        self.flog(f"浏览器重建：{reason}")
        # 正在采的 POI 在当前这一页处理完就停下（记为「中断」，重建后接着采），不让核对搜索一直等
        n = 0
        for a in list(self.active.values()):
            a["crawler"].skip(interrupt=True)
            n += 1
        if n:
            self.flog(f"让正在采的 {n} 个 POI 先停下")
        await self.gate.exclusive(do, wait_s=90)
        self.flog("浏览器已关闭，下次用到时重新启动")

    async def browser_scheduler(self):
        """每 browser_restart_min 分钟（默认 20，0 = 不自动）重建一次浏览器。只在浏览器开着时计时。"""
        while True:
            await asyncio.sleep(20)
            try:
                mins = float(self.prefs.get("browser_restart_min") or 0)
                st = self.browser.started_at
                if mins > 0 and st and time.time() - st >= mins * 60 and not self.gate.restarting:
                    await self.restart_browser(f"定时重建（每 {mins:g} 分钟）")
            except Exception as e:  # noqa: BLE001
                self.flog(f"浏览器重建失败：{type(e).__name__}: {e}")

    async def get_review_searcher(self):
        """核对用的搜索：服务端浏览器里单独一个标签页，不和后台任务抢。"""
        async with self._rs_lock:
            if self.review_searcher is not None and self.review_searcher.page.is_closed():
                self.review_searcher = None
            if self.review_searcher is None:
                page = await self.browser.new_page()
                self.review_searcher = review.CtripSearcher(page, self.prefs, self.args.start_url, self.args.pattern)
                await page.goto(self.args.start_url, wait_until="domcontentloaded")
                await page.wait_for_timeout(1500)
            return self.review_searcher

    async def worker(self):
        while True:
            job = await self.queue.get()
            if job.cancel:
                job.status = "cancelled"
                continue
            self.current = job
            job.status, job.started = "running", time.strftime("%Y-%m-%d %H:%M:%S")
            try:
                job.result = await self.run(job)
                job.status = "cancelled" if job.cancel else "done"
            except crawler.NeedHuman as e:
                job.status, job.error = "need_human", str(e)
                job.write(f"需要人工：{e}")
            except Exception as e:  # noqa: BLE001
                job.status, job.error = "failed", f"{type(e).__name__}: {e}"
                job.write(traceback.format_exc(limit=3))
            finally:
                job.finished = time.strftime("%Y-%m-%d %H:%M:%S")
                self.current = None

    async def run(self, job):
        p = job.params
        stop = lambda: job.cancel  # noqa: E731

        def progress(done, total):
            job.done, job.total = done, total

        if job.type == "auto_review":
            on_ok = self.enqueue_follow if not p.get("dry_run") else (lambda sid: None)
            ns = SimpleNamespace(city=p.get("city") or "", grade=p.get("grade") or "", q=p.get("q") or "",
                                 limit=int(p.get("limit") or 0), no_alias=bool(p.get("no_alias")), spots=bool(p.get("spots")),
                                 max_extra=int(p.get("max_extra") or 8), cache_only=bool(p.get("cache_only")),
                                 dry_run=bool(p.get("dry_run")), verbose=bool(p.get("verbose", True)),
                                 reviewer=p.get("reviewer") or "auto", max_fail=5)
            ai_cfg = ai_judge.config(self.prefs) if p.get("use_ai", True) else None
            guarded = review.GuardedSearcher(self.browser.get_searcher, self.gate)

            async def get_guarded():
                return guarded
            return await review.auto_review(ns, get_guarded, log=job.write, should_stop=stop, progress=progress,
                                            on_approved=on_ok, ai_cfg=ai_cfg)
        if job.type == "images":
            f = dict(city=p.get("city") or "", grade=p.get("grade") or "", q=p.get("q") or "")
            return await crawler.crawl_all(self.browser.get_page, f, max_pages=int(p.get("max_pages") or 20),
                                           max_images=int(p.get("max_images") if p.get("max_images") not in (None, "") else 300),
                                           limit=int(p.get("limit") or 0), refresh=bool(p.get("refresh")),
                                           log=job.write, should_stop=stop, progress=progress,
                                           empty_limit=int(p["empty_pages"]) if p.get("empty_pages") not in (None, "") else self.empty_limit(),
                                           on_crawler=lambda c, t: self.track("job", c, t, job.id),
                                           throttle=crawler.Throttle.from_prefs(self.prefs), guard=self.gate.use)
        raise ValueError(f"未知任务类型 {job.type}")


def create_app(args):
    svc = Service(args)
    @contextlib.asynccontextmanager
    async def lifespan(_app):
        loop = asyncio.get_running_loop()
        loop.create_task(svc.worker())
        loop.create_task(svc.follow_worker())
        loop.create_task(svc.browser_scheduler())
        url = f"http://{args.host}:{args.port}"
        loop.call_later(0.5, lambda: print(f"服务已就绪：{url}  （浏览器打开即是工作台；Ctrl+C 停止）", flush=True))
        yield
        await svc.browser.close()

    app = FastAPI(title="携程 POI 核对 / 景点图像采集服务", lifespan=lifespan)
    app.add_middleware(GZipMiddleware, minimum_size=2048)  # web/vendor 里的前端库较大，压缩后传输

    @app.get("/", response_class=HTMLResponse)
    def index():
        # 给页面里引用的 css/js 加上版本号（文件修改时间），升级后浏览器不会用旧缓存
        def ver(m):
            f = WEB / m.group(2) if m.group(1) == "/web/" else HERE / m.group(2)
            try:
                return f"{m.group(1)}{m.group(2)}?v={int(f.stat().st_mtime)}"
            except OSError:
                return m.group(0)
        page = re.sub(r"(/web/|/)((?:vendor/)?[\w.-]+\.(?:css|js))(?=\")", ver, (WEB / "index.html").read_text(encoding="utf-8"))
        return HTMLResponse(page, headers={"Cache-Control": "no-cache"})

    @app.get("/panel.js")
    def panel_js():
        return FileResponse(HERE / "panel.js", media_type="application/javascript", headers={"Cache-Control": "no-cache"})

    @app.middleware("http")
    async def no_stale_assets(request, call_next):
        """网页文件每次都向服务确认是否有更新（没变会返回 304，不重复下载），避免升级后浏览器用旧的 app.js。"""
        resp = await call_next(request)
        if request.url.path.startswith("/web/"):
            resp.headers["Cache-Control"] = "no-cache"
        return resp

    app.mount("/web", StaticFiles(directory=WEB), name="web")

    @app.get("/api/health")
    def health():
        return dict(db.health(), current_job=svc.current.id if svc.current else None, queued=svc.queue.qsize(),
                    need_human=sum(1 for j in svc.jobs.values() if j.status == "need_human"), reviewer=svc.prefs.get("reviewer") or "")

    @app.post("/api/rpc/{method}")
    async def rpc(method: str, payload: dict = Body(default={})):
        """核对面板的后端方法（hello / list / detail / search / poi / status / prefs / fetch_address / locate_input / export）。"""
        try:
            return await svc.rpc(method, payload)
        except Exception as e:  # noqa: BLE001  错误以 {error} 返回给面板显示
            return dict(error=f"{type(e).__name__}: {e}")

    @app.get("/api/follow")
    def follow_state():
        return dict(svc.follow, enabled=svc.follow_enabled(), pending=len(svc.follow_pending), log=list(svc.follow_log)[-50:],
                    active=svc.active_brief())

    @app.post("/api/follow")
    def follow_set(payload: dict = Body(default={})):
        if "enabled" in payload:
            svc.prefs["auto_collect"] = bool(payload["enabled"])
            svc.prefs.save()
        if payload.get("resume"):
            svc.follow.update(paused=False, message="")
            if svc.follow.get("cool_until"):  # 冷却中点「继续」= 提前结束冷却
                svc.follow["cool_until"] = 0
                if svc.follow_throttle:
                    svc.follow_throttle.until = 0
        if payload.get("pause"):
            svc.follow["paused"] = True
        return follow_state()

    # ---------------- 智能客服对话数据（大模型改写，单独运行，不占核对 / 采集的任务队列）
    # mode：rewrite = 改写真实对话（cs_synth）；expand = 按景区真实数据扩展（cs_expand：事实取自景区表，问法参考真实对话）
    CS_DEFAULTS = dict(mode="rewrite", data_dir="", data_type="真实", split="train", city="", intent="", scenic="", scenic_city="", limit=20, variants=1,
                       workers=3, allow_unmapped=False, no_db=False, mysql=True, out="", seed=7, topics="", grade="", only_approved=False, kb="",
                       ai_model="", ai_web_search=None,  # 这两个只对本次生成生效，空 = 用设置页的
                       files=False)  # 工作台只写 MySQL（不写 dialogs / mapping / *_extract 文件），进度另存小文件

    def cs_args(p):
        a = dict(CS_DEFAULTS)
        a.update({k: v for k, v in (p or {}).items() if k in CS_DEFAULTS and v is not None})
        a["data_dir"] = a["data_dir"] or svc.prefs.get("cs_data_dir") or (str(cs_synth.DATA_DIR) if cs_synth.DATA_DIR.exists() else "")
        if not a["data_dir"]:
            raise HTTPException(400, "先填原始数据目录（解压后包含 dwd.dwd_cus_service_dialogue_df.csv 的目录）")
        for k in ("limit", "variants", "workers", "seed"):
            a[k] = int(a[k] or 0)
        a["workers"] = max(1, min(a["workers"], 128))
        a["mysql"] = True if not a.get("files") else a.get("mysql", True)  # 工作台默认只写 MySQL
        return SimpleNamespace(**a)

    def cs_mod(a):  # rewrite 改写客服对话 / expand 扩展客服对话 / guide_eval 讲解内容评价 / guide_narr 个性化讲解
        return guide_synth if a.mode in ("guide_eval", "guide_narr") else cs_expand if a.mode == "expand" else cs_synth

    CS_MODES = ("rewrite", "expand", "guide_eval", "guide_narr")

    def job_mode(j):
        return (j.params or {}).get("mode") or ("load" if j.type == "cs_load" else "rewrite")

    def cs_current(mode=None):
        """在跑的生成任务；给了 mode 只看这种（不同生成方式各是各的任务，可以同时跑）。"""
        return next((j for j in sorted(svc.jobs.values(), key=lambda j: -j.id) if j.type in ("cs_synth", "cs_load")
                     and j.status in ("queued", "running") and (mode is None or job_mode(j) == mode)), None)

    def save_mode_params(a):
        """每种生成方式的参数单独存（数据库里的设置），下次打开页面按方式恢复。"""
        keep = {k: getattr(a, k) for k in CS_DEFAULTS if k not in ("data_dir", "out", "mode", "files", "mysql")}
        allp = dict(svc.prefs.get("cs_params") or {})
        allp[a.mode] = keep
        svc.prefs["cs_params"] = allp
        svc.prefs.save()

    @app.get("/api/cs/params")
    def cs_params():
        return dict(params=svc.prefs.get("cs_params") or {}, data_dir=svc.prefs.get("cs_data_dir") or "",
                    running={m: (lambda j: j and j.brief())(cs_current(m)) for m in CS_MODES})

    async def cs_launch(job, fn):
        svc.jobs[job.id] = job
        job.status, job.started = "running", time.strftime("%Y-%m-%d %H:%M:%S")

        def progress(done, total):
            job.done, job.total = done, total
        try:
            job.result = await asyncio.to_thread(fn, progress)
            job.status = "cancelled" if job.cancel else "done"
        except Exception as e:  # noqa: BLE001
            job.status, job.error = "failed", f"{type(e).__name__}: {e}"
            job.write(f"失败：{job.error}")
        finally:
            job.finished = time.strftime("%Y-%m-%d %H:%M:%S")

    @app.post("/api/cs/preview")
    async def cs_preview(payload: dict = Body(default={})):
        """不调用模型：按条件能用多少原始对话、分别对到我们哪些景区。"""
        a = cs_args(payload)
        logs = []
        try:
            res = await asyncio.to_thread(cs_mod(a).preview, a, logs.append)
        except (FileNotFoundError, RuntimeError) as e:
            raise HTTPException(400, str(e)) from e
        except Exception as e:  # noqa: BLE001  其他错误也给页面一个看得懂的原因，不要 500
            raise HTTPException(400, f"{type(e).__name__}: {e}") from e
        if payload.get("data_dir"):
            svc.prefs["cs_data_dir"] = payload["data_dir"]
            svc.prefs.save()
        save_mode_params(a)
        return dict(res, log=logs)

    @app.post("/api/cs/capacity")
    async def cs_capacity(payload: dict = Body(default={})):
        """可生成总量（不调模型）：改写真实对话 + 按景区真实数据扩展，各自的单元数 × 版数，以及 MySQL 里已生成的。"""
        rv = max(1, min(int(payload.get("rewrite_variants") or 10), 10))
        ev = max(1, min(int(payload.get("expand_variants") or 7), 20))
        gv = max(1, min(int(payload.get("guide_variants") or 5), 50))
        tv = {"eval": max(1, min(int(payload.get("eval_variants") or gv), 50)), "narr": max(1, min(int(payload.get("narr_variants") or gv), 50))}
        logs = []

        def calc():
            ra = cs_args(dict(payload, mode="rewrite", data_type="真实", split="train", city="", intent="", scenic="", scenic_city="", variants=rv))
            rw = cs_synth.preview(ra, logs.append)
            ea = cs_args(dict(payload, mode="expand", topics="", scenic="", scenic_city="", grade="", only_approved=False, variants=ev, limit=0))
            ex = cs_expand.preview(ea, logs.append)
            ga = cs_args(dict(payload, mode="guide_eval", scenic="", scenic_city="", grade="", only_approved=False, kb="", variants=gv, limit=0))
            gd = guide_synth.preview(ga, logs.append)
            done = {}
            for t in ("eval", "narr"):
                try:
                    done["guide_" + t] = guide_synth.export_count(t, {})["rows"]
                    done["guide_" + t + "_ok"] = guide_synth.export_count(t, dict(review="ok"))["rows"]
                except Exception:  # noqa: BLE001
                    pass
            try:
                for m in ("llm_rewrite", "llm_expand"):
                    done[m] = cs_synth.export_count(dict(method=m))["sessions"]
                    done[m + "_ok"] = cs_synth.export_count(dict(method=m, review="ok"))["sessions"]
            except Exception as e:  # noqa: BLE001  没建表也能看总量
                done["error"] = str(e)
            return rw, ex, gd, done
        try:
            rw, ex, gd, done = await asyncio.to_thread(calc)
        except (FileNotFoundError, RuntimeError) as e:
            raise HTTPException(400, str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"{type(e).__name__}: {e}") from e
        rewrite = dict(units=rw["usable"], scenics=rw["scenics"], variants=rv, total=rw["usable"] * rv, source_total=rw["source_total"],
                       generated=done.get("llm_rewrite"), generated_ok=done.get("llm_rewrite_ok"))
        expand = dict(units=ex["pairs"], scenics=ex["scenics"], variants=ev, total=ex["total"], by_topic=ex["by_topic"], sources=ex.get("sources"),
                      generated=done.get("llm_expand"), generated_ok=done.get("llm_expand_ok"))
        guide = {t: dict(units=gd["units"], scenics=gd["scenics"], variants=tv[t], total=gd["units"] * tv[t], by_kb=gd["by_kb"],
                         generated=done.get("guide_" + t), generated_ok=done.get("guide_" + t + "_ok")) for t in ("eval", "narr")}
        return dict(rewrite=rewrite, expand=expand, guide_eval=guide["eval"], guide_narr=guide["narr"],
                    total=rewrite["total"] + expand["total"], guide_total=guide["eval"]["total"] + guide["narr"]["total"],
                    mysql_error=done.get("error"), log=logs[-20:])

    @app.post("/api/cs/start")
    async def cs_start(payload: dict = Body(default={})):
        mode = (payload or {}).get("mode") or "rewrite"
        if cs_current(mode):
            raise HTTPException(409, "这种生成方式已经有任务在跑，先停止它（其他生成方式可以同时跑）")
        if cs_current("load"):
            raise HTTPException(409, "正在把批次写入 MySQL，等它完成")
        a = cs_args(payload)
        cfg = ai_judge.config(svc.prefs)
        if (a.ai_model or "").strip():  # 页面上单独指定的模型 / 联网搜索，只对这次任务生效，不改设置页
            cfg["ai_model"] = a.ai_model.strip()
        if a.ai_web_search is not None:
            cfg["ai_web_search"] = bool(a.ai_web_search)
        if not cfg.get("ai_api_key"):
            raise HTTPException(400, "没有 AI 的 API Key：先在「设置 → AI 判断」里填")
        svc.prefs["cs_data_dir"] = a.data_dir
        save_mode_params(a)
        svc.prefs.save()
        job = Job("cs_synth", {k: v for k, v in vars(a).items()})
        job.items = collections.deque(maxlen=1000)
        job.stats = {}
        job.write({"expand": "按景区真实数据扩展", "guide_eval": "讲解内容评价", "guide_narr": "个性化讲解"}.get(a.mode, "改写真实对话") + f" · 开始：联网搜索{'开' if cfg.get('ai_web_search') else '关'} · 模型 {cfg['ai_model']}（非流式，深度思考{'开' if cfg.get('ai_thinking') else '关'}）{'，写入 MySQL' if a.mysql else ''}")

        def on_item(it):
            it["n"] = len(job.items) + 1 if not job.items else job.items[-1]["n"] + 1
            it["time"] = time.strftime("%H:%M:%S")
            job.items.append(it)
            k = it["kind"]
            job.stats[k] = job.stats.get(k, 0) + 1
            if k == "ok" and it["record"]["source"].get("needs_review"):
                job.stats["review"] = job.stats.get("review", 0) + 1

        def fn(progress):
            st = cs_mod(a).run(a, cfg, log=job.write, should_stop=lambda: job.cancel, progress=progress, on_item=on_item)
            job.stats.update(out=st.get("out"), cancelled=st.get("cancelled") or 0)
            return st
        asyncio.get_running_loop().create_task(cs_launch(job, fn))
        return job.brief()

    @app.post("/api/cs/stop")
    def cs_stop(payload: dict = Body(default={})):
        j = svc.jobs.get(int((payload or {}).get("job_id") or 0)) or cs_current((payload or {}).get("mode"))
        if j and j.status not in ("queued", "running"):
            j = None
        if not j:
            return dict(ok=False, message="当前没有在跑的任务")
        j.cancel = True
        j.write("已请求停止：正在请求的几条返回后停止，没开始的不再请求")
        return dict(ok=True, job=j.brief())

    def cs_light(it):
        rec, src = it.get("record") or {}, it["source"]
        return dict(n=it["n"], time=it["time"], kind=it["kind"], variant=it["variant"], error=it.get("error"),
                    session_id=rec.get("session_id") or rec.get("eval_task_id") or rec.get("request_id"),
                    scenic_id=rec.get("scenic_id") or src.get("scenic_id"), scenic_name=rec.get("scenic_name") or src.get("scenic_name") or src.get("attraction_name"),
                    source_id=src["dialogue_id"], summary=(f"{rec['eval_result']['verdict']}" + (f" · {rec['eval_result']['scores']['总分']} 分" if rec['eval_result'].get('scores') else "") if rec.get("eval_result")
                                                          else f"{rec['visitor_profile']['出游客群名称']} · {rec['reference_narration']['char_count']} 字" if rec.get("reference_narration") else None),
                    attraction_name=src.get("attraction_name"), intent=src.get("intent"), turns=len(rec.get("turns") or []),
                    needs_review=bool((rec.get("source") or {}).get("needs_review")), flags=(rec.get("source") or {}).get("check_flags") or [],
                    elapsed=(it.get("exchange") or {}).get("elapsed"))

    @app.get("/api/cs/state")
    def cs_state(job_id: int = 0, mode: str = "", offset: int = 0, limit: int = 100):
        """某种生成方式（mode）的当前（或指定）任务：状态、进度、统计、最近处理的条目（新的在前）、日志；history 只列这种方式的任务。"""
        jobs = sorted([j for j in svc.jobs.values() if j.type in ("cs_synth", "cs_load") and (not mode or job_mode(j) in (mode, "load"))],
                      key=lambda j: -j.id)
        j = svc.jobs.get(job_id) if job_id else (jobs[0] if jobs else None)
        if not j:
            return dict(job=None, history=[], items=[], total_items=0)
        items = list(getattr(j, "items", []) or [])[::-1]
        return dict(job=dict(j.brief(), stats=getattr(j, "stats", {}), log=list(j.log)[-200:]), history=[x.brief() for x in jobs[:20]],
                    items=[cs_light(x) for x in items[offset:offset + limit]], total_items=len(items))

    @app.get("/api/cs/item/{job_id}/{n}")
    def cs_item(job_id: int, n: int):
        """一条的完整过程：原始对话 → 发给模型的提示词 → 模型原始返回 → 生成结果（或失败原因）。"""
        j = svc.jobs.get(job_id)
        it = next((x for x in getattr(j, "items", []) or [] if x["n"] == n), None) if j else None
        if not it:
            raise HTTPException(404, "没有这条（只保留最近 1000 条）")
        return it

    @app.get("/api/images/delivery")
    def images_delivery(fmt: str = "csv", city: str = "", province: str = "", scenic: str = "", per_poi_min: int = 1, per_poi_max: int = 0, max_pois: int = 0):
        """图片交付文件（手册字段，不含分区字段 travel_date）：只要已审核景区当前保留的 POI 的图片（景区 ↔ POI 强对应）；
        每个 POI 至少 per_poi_min 张，per_poi_max=0 不限（真实数据不截断）。"""
        import csv as _csv
        import io
        f = dict(city=city, province=province, scenic=scenic, max_pois=max_pois)
        lo, hi = max(1, per_poi_min), (max(per_poi_min, per_poi_max) if per_poi_max else 0)

        def gen():
            if fmt == "jsonl":
                for group in db.images_delivery(f, lo, hi):
                    yield "".join(json.dumps({k: (str(v) if hasattr(v, "isoformat") else v) for k, v in r.items()}, ensure_ascii=False, default=str) + "\n"
                                  for r in group)
                return
            buf = io.StringIO()
            w = _csv.writer(buf)
            w.writerow(db.DELIVERY_IMAGE_COLS)
            yield "\ufeff" + buf.getvalue()
            for group in db.images_delivery(f, lo, hi):
                buf = io.StringIO()
                w = _csv.writer(buf)
                for r in group:
                    w.writerow([r[c] for c in db.DELIVERY_IMAGE_COLS])
                yield buf.getvalue()
        ext = "jsonl" if fmt == "jsonl" else "csv"
        return StreamingResponse(gen(), media_type="text/csv; charset=utf-8" if ext == "csv" else "application/json; charset=utf-8",
                                 headers={"Content-Disposition": f"attachment; filename=poi_image_delivery_{time.strftime('%Y%m%d_%H%M%S')}.{ext}"})

    @app.get("/api/images/delivery/stats")
    def images_delivery_stats(city: str = "", province: str = "", scenic: str = "", per_poi_min: int = 1):
        """交付导出前看量级：多少景区、多少 POI、多少张；因 POI 未确认（景区未审核 / POI 已取消）被排除的张数。"""
        st = {}
        for _ in db.images_delivery(dict(city=city, province=province, scenic=scenic), max(1, per_poi_min), 0, stats=st):
            pass
        return st

    @app.get("/api/cs/fact_conflicts.csv")
    def cs_fact_conflicts(scenic_city: str = "", scenic: str = ""):
        """景区表自相矛盾字段清单（票价倒挂、地址与简介不一致），生成时这些字段不用；给数据负责人修正源表。"""
        import csv as _csv
        import io
        rows = cs_expand.conflict_report(SimpleNamespace(scenic=scenic, scenic_city=scenic_city, grade="", only_approved=False), log=lambda *_: None)
        buf = io.StringIO()
        w = _csv.DictWriter(buf, fieldnames=["scenic_id", "scenic_name", "city", "field", "field_name", "issue", "detail"])
        w.writeheader()
        w.writerows(rows)
        return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f"attachment; filename=scenic_fact_conflicts_{time.strftime('%Y%m%d')}.csv"})

    @app.get("/api/data/clear/count")
    def data_clear_count(datasets: str = "", scope: str = "all"):
        """一键清理前先数：每个数据集会删多少条（scope=all 全部 / review 只清需复核）。"""
        import data_clean
        ds = [x for x in datasets.split(",") if x in data_clean.DATASETS] or list(data_clean.DATASETS)
        return dict(counts=data_clean.count(ds, "review" if scope == "review" else "all"),
                    names={k: v["name"] for k, v in data_clean.DATASETS.items()})

    @app.post("/api/data/clear")
    async def data_clear(payload: dict = Body(...)):
        """一键清理：删 MySQL 里生成的样本并清进度（全部：批次目录也删；只清需复核：从进度里去掉，下次重新生成）。"""
        import data_clean
        ds = [x for x in payload.get("datasets") or [] if x in data_clean.DATASETS]
        if not ds:
            raise HTTPException(400, "没选要清理的数据集")
        busy = {"cs_rewrite": "rewrite", "cs_expand": "expand", "eval": "guide_eval", "narr": "guide_narr"}
        running = [data_clean.DATASETS[d]["name"] for d in ds if cs_current(busy[d])]
        if running or cs_current("load"):
            raise HTTPException(409, "有任务在跑，先停止：" + "、".join(running or ["批次写入 MySQL"]))
        logs = []
        res = await asyncio.to_thread(data_clean.clear, ds, "review" if payload.get("scope") == "review" else "all", logs.append)
        # 页面上的处理记录、日志、任务历史也一起删（这些在内存里，不删的话清理后列表还在）
        modes = {busy[d] for d in ds}
        gone = [jid for jid, j in list(svc.jobs.items()) if j.type == "cs_synth" and job_mode(j) in modes and j.status not in ("queued", "running")]
        for jid in gone:
            svc.jobs.pop(jid, None)
        logs.append(f"已删除这些数据集的 {len(gone)} 个任务记录（处理记录 / 日志 / 任务历史）")
        return dict(deleted=res, jobs_removed=len(gone), log=logs[-20:])

    @app.get("/api/cs/batches")
    def cs_batches():
        return dict(items=cs_synth.batches(), session_table=cs_synth.SESSION_TABLE, turn_table=cs_synth.TURN_TABLE, formats=cs_synth.EXPORT_FORMATS,
                    data_dir_default=str(cs_synth.DATA_DIR) if cs_synth.DATA_DIR.exists() else "")

    def export_filters(q):
        return {k: q.get(k) or "" for k in ("method", "scenic", "city", "review", "date_from", "date_to", "gen_date", "sid", "limit")}

    @app.get("/api/gd/export/count")
    def gd_export_count(task: str = "eval", scenic: str = "", city: str = "", review: str = "", verdict: str = "", gen_date: str = "", sid: str = ""):
        try:
            return guide_synth.export_count("narr" if task == "narr" else "eval", dict(scenic=scenic, city=city, review=review, verdict=verdict,
                                                                                    gen_date=gen_date, sid=sid))
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"{type(e).__name__}: {e}") from e

    @app.get("/api/gd/export")
    def gd_export(task: str = "eval", fmt: str = "jsonl", scenic: str = "", city: str = "", review: str = "", verdict: str = "", limit: int = 0,
                  gen_date: str = "", sid: str = ""):
        """讲解评价 / 个性化讲解样本：从 MySQL 流式导出（JSONL / JSON 数组 / CSV）。"""
        t = "narr" if task == "narr" else "eval"
        fmt = fmt if fmt in ("l1_jsonl", "prov_jsonl", "jsonl", "json", "csv") else "l1_jsonl"
        f = dict(scenic=scenic, city=city, review=review, verdict=verdict, limit=limit, gen_date=gen_date, sid=sid)
        name = f"guide_{t}_{fmt.replace('_jsonl', '')}_{time.strftime('%Y%m%d_%H%M%S')}.{'jsonl' if fmt.endswith('jsonl') else fmt}"
        mt = "text/csv; charset=utf-8" if fmt == "csv" else "application/json; charset=utf-8"
        return StreamingResponse(guide_synth.export_iter(t, f, fmt), media_type=mt, headers={"Content-Disposition": f"attachment; filename={name}"})

    @app.get("/api/cs/export/count")
    def cs_export_count(method: str = "", scenic: str = "", city: str = "", review: str = "", date_from: str = "", date_to: str = "",
                        gen_date: str = "", sid: str = ""):
        """从 MySQL 两张表按条件数一下：多少会话、多少轮。"""
        try:
            return cs_synth.export_count(export_filters(locals()))
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"{type(e).__name__}: {e}") from e

    @app.get("/api/cs/export")
    def cs_export(fmt: str = "l1_jsonl", method: str = "", scenic: str = "", city: str = "", review: str = "", date_from: str = "", date_to: str = "",
                  limit: int = 0, gen_date: str = "", sid: str = ""):
        """从 MySQL 两张表流式导出（会话 JSONL / JSON 数组 / 会话 CSV / 轮次 CSV），百万条也不占内存。"""
        if fmt not in cs_synth.EXPORT_FORMATS:
            raise HTTPException(400, f"不支持的格式 {fmt}")
        try:
            cs_synth.mysql_check()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, str(e)) from e
        f = export_filters(locals())
        ext = {"jsonl": "jsonl", "json": "json", "l1_jsonl": "jsonl", "prov_jsonl": "jsonl"}.get(fmt, "csv")
        tag = {"llm_rewrite": "rewrite_", "llm_expand": "expand_"}.get(method, "") + {"ok": "ok_", "review": "review_"}.get(review, "")
        name = f"cs_mysql_{tag}{fmt}_{time.strftime('%Y%m%d_%H%M%S')}.{ext}"
        mt = "text/csv; charset=utf-8" if ext == "csv" else "application/json; charset=utf-8"
        return StreamingResponse(cs_synth.export_iter(f, fmt), media_type=mt, headers={"Content-Disposition": f"attachment; filename={name}"})

    # ---------------- 数据查看：直接从 MySQL 分页看已生成的样本（「处理记录」只在内存里，刷新 / 重启后看不到）
    @app.get("/api/td/summary")
    def td_summary():
        """每个数据集 MySQL 里有多少条、其中需复核多少（页签上的数字）。"""
        return td_view.summary()

    @app.get("/api/td/list")
    def td_list(ds: str = "cs", method: str = "", city: str = "", scenic: str = "", review: str = "", verdict: str = "", date_from: str = "",
                date_to: str = "", gen_date: str = "", sid: str = "", offset: int = 0, limit: int = 50):
        """按条件分页列出（新的在前），筛选条件和导出接口完全一样。"""
        f = dict(method=method, city=city, scenic=scenic, review=review, verdict=verdict, date_from=date_from, date_to=date_to, gen_date=gen_date, sid=sid)
        try:
            return td_view.list_page(ds if ds in td_view.DATASETS else "cs", f, offset, limit)
        except RuntimeError as e:  # 表没建好
            raise HTTPException(400, str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"{type(e).__name__}: {e}") from e

    @app.get("/api/td/item")
    def td_item(ds: str = "cs", id: str = "", travel_date: str = ""):  # noqa: A002
        """一条样本的完整 JSON（和「完整 JSONL」导出的那一行一样）。"""
        try:
            rec = td_view.get_record(ds if ds in td_view.DATASETS else "cs", id, travel_date)
        except RuntimeError as e:
            raise HTTPException(400, str(e)) from e
        if not rec:
            raise HTTPException(404, f"MySQL 里没有 {id}（可能已被清理）")
        return rec

    # ---------------- AI 标注（ai_label.py）：大模型按标注规则打标签，输出带推理链的训练数据；结果分四张表存 MySQL
    LABEL_DEFAULTS = dict(task="img", file="", city="", scenic="", per_poi=5, variants=1, limit=20, workers=3, retry=1, seed=7, ai_model="")
    Q_DATA = HERE.parent / "q_data"

    def label_args(p):
        a = dict(LABEL_DEFAULTS)
        a.update({k: v for k, v in (p or {}).items() if k in LABEL_DEFAULTS and v is not None})
        for k in ("per_poi", "variants", "limit", "workers", "retry", "seed"):
            a[k] = int(a[k] or 0)
        a["workers"], a["variants"], a["retry"] = max(1, min(a["workers"], 64)), max(1, min(a["variants"], 10)), max(0, min(a["retry"], 3))
        if a["file"]:
            f = Path(a["file"])
            f = f if f.is_absolute() else (Q_DATA / f if (Q_DATA / f).exists() else HERE / f)
            if not f.exists():
                raise HTTPException(400, f"找不到图片文件 {a['file']}")
            a["file"] = str(f)
        return SimpleNamespace(**a, dry_run=False)

    def label_current():
        return next((j for j in sorted(svc.jobs.values(), key=lambda j: -j.id) if j.type == "ai_label" and j.status in ("queued", "running")), None)

    def label_light(it):
        rec, img = it.get("record") or {}, it["img"]
        lb, q = rec.get("label") or {}, rec.get("quality") or {}
        return dict(n=it["n"], time=it["time"], kind=it["kind"], id=rec.get("label_task_id"), scenic_name=img.get("scenic_name"), poi_name=img.get("poi_name"),
                    image_url=img.get("image_url"), result=lb.get("result"), result_type=lb.get("result_type"), consistent=lb.get("is_consistent"),
                    needs_review=bool(q.get("needs_review")), flags=q.get("check_flags") or [], error=it.get("error"),
                    elapsed=(rec.get("source") or {}).get("elapsed_s"), calls=len((it.get("exchange") or {}).get("calls") or []))

    @app.get("/api/label/params")
    def label_params():
        files = sorted(p.name for p in Q_DATA.glob("*") if p.suffix.lower() in (".zip", ".csv") and "图片" in p.name) if Q_DATA.exists() else []
        cfg = ai_judge.config(svc.prefs)
        return dict(params=svc.prefs.get("label_params") or {}, files=files, default_model=cfg.get("ai_model"), has_key=bool(cfg.get("ai_api_key")),
                    running=(lambda j: j and j.brief())(label_current()), formats=ai_label.EXPORT_FMTS,
                    tables=dict(task=ai_label.TASK_TABLE, candidate=ai_label.CAND_TABLE, feature=ai_label.FEATURE_TABLE, step=ai_label.STEP_TABLE))

    @app.post("/api/label/preview")
    async def label_preview(payload: dict = Body(default={})):
        """不调模型：按条件有多少张图、计划标多少条、已标多少条。"""
        a = label_args(payload)
        logs = []
        try:
            res = await asyncio.to_thread(ai_label.preview, a, logs.append)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"{type(e).__name__}: {e}") from e
        svc.prefs["label_params"] = {k: getattr(a, k) for k in LABEL_DEFAULTS if k != "file"} | {"file": payload.get("file") or ""}
        svc.prefs.save()
        return dict(res, log=logs)

    @app.post("/api/label/start")
    async def label_start(payload: dict = Body(default={})):
        if label_current():
            raise HTTPException(409, "已经有 AI 标注任务在跑，先停止它")
        a = label_args(payload)
        cfg = ai_judge.config(svc.prefs)
        if (a.ai_model or "").strip():  # 页面上指定的模型只对这次任务生效（看图要用支持图片输入的模型）
            cfg["ai_model"] = a.ai_model.strip()
        if not cfg.get("ai_api_key"):
            raise HTTPException(400, "没有 AI 的 API Key：先在「设置 → AI 判断」里填")
        svc.prefs["label_params"] = {k: getattr(a, k) for k in LABEL_DEFAULTS if k != "file"} | {"file": payload.get("file") or ""}
        svc.prefs.save()
        job = Job("ai_label", {k: v for k, v in vars(a).items()})
        job.items = collections.deque(maxlen=1000)
        job.stats = {}
        job.write(f"AI 标注 · 景点图像识别 · 开始：模型 {cfg['ai_model']}（需支持图片输入；非流式，不联网）")

        def on_item(it):
            it["n"] = job.items[-1]["n"] + 1 if job.items else 1
            it["time"] = time.strftime("%H:%M:%S")
            job.items.append(it)
            k = it["kind"]
            job.stats[k] = job.stats.get(k, 0) + 1
            rec = it.get("record") or {}
            if (rec.get("quality") or {}).get("needs_review"):
                job.stats["review"] = job.stats.get("review", 0) + 1
            rt = (rec.get("label") or {}).get("result_type")
            if rt:
                job.stats[rt] = job.stats.get(rt, 0) + 1
            c = (rec.get("label") or {}).get("is_consistent")
            if c is not None:
                job.stats["consistent" if c else "inconsistent"] = job.stats.get("consistent" if c else "inconsistent", 0) + 1

        def fn(progress):
            return ai_label.run(a, cfg, log=job.write, should_stop=lambda: job.cancel, progress=progress, on_item=on_item)
        asyncio.get_running_loop().create_task(cs_launch(job, fn))
        return job.brief()

    @app.post("/api/label/stop")
    def label_stop(payload: dict = Body(default={})):
        j = svc.jobs.get(int((payload or {}).get("job_id") or 0)) or label_current()
        if not j or j.status not in ("queued", "running"):
            return dict(ok=False, message="当前没有在跑的 AI 标注任务")
        j.cancel = True
        j.write("已请求停止：正在标注的几条返回后停止")
        return dict(ok=True, job=j.brief())

    @app.get("/api/label/state")
    def label_state(job_id: int = 0, offset: int = 0, limit: int = 100):
        jobs = sorted([j for j in svc.jobs.values() if j.type == "ai_label"], key=lambda j: -j.id)
        j = svc.jobs.get(job_id) if job_id else (jobs[0] if jobs else None)
        if not j:
            return dict(job=None, history=[], items=[], total_items=0)
        items = list(getattr(j, "items", []) or [])[::-1]
        return dict(job=dict(j.brief(), stats=getattr(j, "stats", {}), log=list(j.log)[-200:]), history=[x.brief() for x in jobs[:20]],
                    items=[label_light(x) for x in items[offset:offset + limit]], total_items=len(items))

    @app.get("/api/label/run_item/{job_id}/{n}")
    def label_run_item(job_id: int, n: int):
        """处理记录里一条的完整过程：候选 → 每次发给模型的提示词和原始返回 → 结果（或失败原因）。"""
        j = svc.jobs.get(job_id)
        it = next((x for x in getattr(j, "items", []) or [] if x["n"] == n), None) if j else None
        if not it:
            raise HTTPException(404, "没有这条（只保留最近 1000 条）")
        return dict(kind=it["kind"], error=it.get("error"), img=it["img"], record=it.get("record"), exchange=it.get("exchange"))

    def label_f(**kw):
        return {k: v for k, v in kw.items() if v not in (None, "")}

    @app.get("/api/label/summary")
    def label_summary():
        try:
            return ai_label.summary()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"{type(e).__name__}: {e}") from e

    @app.get("/api/label/list")
    def label_list(city: str = "", scenic: str = "", result: str = "", consistent: str = "", review: str = "", gen_date: str = "", sid: str = "",
                   offset: int = 0, limit: int = 50):
        try:
            return ai_label.list_page(label_f(city=city, scenic=scenic, result=result, consistent=consistent, review=review, gen_date=gen_date, sid=sid),
                                      offset, min(limit, 200))
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"{type(e).__name__}: {e}") from e

    @app.get("/api/label/item")
    def label_item(id: str):  # noqa: A002
        """一条的完整结构（四张表拼好）+ 四张表各自的原始行 + 微调样本 + 模型原始输出。"""
        it = ai_label.get_item(id)
        if not it:
            raise HTTPException(404, f"MySQL 里没有 {id}（可能已被清理）")
        return it

    @app.get("/api/label/export/count")
    def label_export_count(city: str = "", scenic: str = "", result: str = "", consistent: str = "", review: str = "", gen_date: str = "", sid: str = ""):
        return ai_label.export_count(label_f(city=city, scenic=scenic, result=result, consistent=consistent, review=review, gen_date=gen_date, sid=sid))

    @app.get("/api/label/export")
    def label_export(fmt: str = "full_jsonl", city: str = "", scenic: str = "", result: str = "", consistent: str = "", review: str = "", gen_date: str = "",
                     sid: str = "", limit: int = 0):
        if fmt not in ai_label.EXPORT_FMTS:
            raise HTTPException(400, f"不支持的格式 {fmt}")
        f = label_f(city=city, scenic=scenic, result=result, consistent=consistent, review=review, gen_date=gen_date, sid=sid, limit=limit)
        ext = "csv" if fmt.startswith("csv_") else "json" if fmt == "full_json" else "jsonl"
        tag = {"csv_task": "task", "csv_candidate": "candidate", "csv_feature": "feature", "csv_step": "step"}.get(fmt, fmt.replace("_jsonl", "").replace("_json", ""))
        name = f"img_label_{tag}_{time.strftime('%Y%m%d_%H%M%S')}.{ext}"
        mt = "text/csv; charset=utf-8" if ext == "csv" else "application/json; charset=utf-8"
        return StreamingResponse(ai_label.export_iter(f, fmt), media_type=mt, headers={"Content-Disposition": f"attachment; filename={name}"})

    @app.post("/api/label/clear")
    def label_clear(payload: dict = Body(...)):
        if label_current():
            raise HTTPException(409, "有 AI 标注任务在跑，先停止")
        scope = "review" if (payload or {}).get("scope") == "review" else "all"
        return dict(deleted=ai_label.clear(scope), scope=scope)

    @app.get("/api/cs/download")
    def cs_download(batch: str, file: str = "dialogs.jsonl", only: str = ""):
        """导出：dialogs.jsonl / dialogs.json（数组）/ mapping.csv / source_extract.jsonl / rejected.jsonl；only=review 只要需复核的，ok 只要不需复核的。"""
        try:
            d = cs_synth.batch_dir(batch)
        except FileNotFoundError as e:
            raise HTTPException(404, str(e)) from e
        name = "dialogs.jsonl" if file in ("dialogs.json", "dialogs_l1.jsonl", "provenance.jsonl") else file
        if name not in cs_synth.BATCH_FILES or not (d / name).exists():
            raise HTTPException(404, f"这个批次没有 {file}")
        mt = "text/csv; charset=utf-8" if name.endswith(".csv") else "application/json; charset=utf-8"
        if file in ("dialogs_l1.jsonl", "provenance.jsonl"):  # 交付拆分：标注文件 L1 / 溯源 sidecar，从 dialogs.jsonl 现拆
            part = 0 if file == "dialogs_l1.jsonl" else 1

            def gen_split():
                with (d / name).open(encoding="utf-8") as fh:
                    for line in fh:
                        if line.strip():
                            yield json.dumps(cs_synth.split_delivery(json.loads(line))[part], ensure_ascii=False) + "\n"
            return StreamingResponse(gen_split(), media_type=mt, headers={"Content-Disposition": f"attachment; filename={batch}_{file}"})
        if name == "dialogs.jsonl" and (only or file == "dialogs.json"):
            want = None if not only else f'"needs_review": {"true" if only == "review" else "false"}'

            def gen():  # 一行一行读、一边筛一边发，大文件也不占内存
                first = True
                if file == "dialogs.json":
                    yield "[\n"
                with (d / name).open(encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line or (want and want not in line):
                            continue
                        if file == "dialogs.json":
                            yield ("" if first else ",\n") + line
                            first = False
                        else:
                            yield line + "\n"
                if file == "dialogs.json":
                    yield "\n]\n"
            fname = f"{batch}_{'review_' if only == 'review' else 'ok_' if only == 'ok' else ''}{file}"
            return StreamingResponse(gen(), media_type=mt, headers={"Content-Disposition": f"attachment; filename={fname}"})
        return FileResponse(d / name, media_type=mt, filename=f"{batch}_{name}")

    @app.post("/api/cs/load_mysql")
    async def cs_load_mysql(payload: dict = Body(...)):
        """把某个批次的 dialogs.jsonl 写进 MySQL 两张表（重复写会覆盖）。"""
        if cs_current():
            raise HTTPException(409, "已经有一个客服对话任务在跑")
        try:
            d = cs_synth.batch_dir(payload.get("batch") or "")
        except FileNotFoundError as e:
            raise HTTPException(404, str(e)) from e
        job = Job("cs_load", dict(batch=d.name))
        job.items, job.stats = collections.deque(maxlen=1), {}
        if d.name.startswith(("guide_eval_", "guide_narr_")):
            t = "eval" if d.name.startswith("guide_eval_") else "narr"
            job.write(f"写入 MySQL：{d.name}/dialogs.jsonl → {guide_synth.EVAL_TABLE if t == 'eval' else guide_synth.NARR_TABLE}")
            asyncio.get_running_loop().create_task(cs_launch(job, lambda progress: guide_synth.load_jsonl(
                t, d / "dialogs.jsonl", log=job.write, should_stop=lambda: job.cancel, progress=progress)))
            return job.brief()
        job.write(f"写入 MySQL：{d.name}/dialogs.jsonl → {cs_synth.SESSION_TABLE} / {cs_synth.TURN_TABLE}")
        asyncio.get_running_loop().create_task(cs_launch(job, lambda progress: cs_synth.load_jsonl(
            d / "dialogs.jsonl", log=job.write, should_stop=lambda: job.cancel, progress=progress)))
        return job.brief()

    # ---------------- 设置（AI 配置 + 核对 / 采集开关）
    SETTING_KEYS = ["browser_restart_min", "collect_limit_streak", "collect_cooldown_min", "collect_daily_poi_cap", "reviewer", "throttle_ms", "auto_search", "auto_keep_similar", "auto_approve", "auto_approve_delay_ms", "idle_skip",
                    "idle_skip_sec", "search_more", "search_core_spots", "max_extra", "auto_address", "auto_collect", "collect_max_pages",
                    "collect_max_images", "collect_empty_pages"] + [k for k in ai_judge.DEFAULTS if k != "ai_api_key"]

    @app.get("/api/settings")
    def get_settings():
        cfg = ai_judge.config(svc.prefs)
        return dict(review.public_prefs(svc.prefs), ai_key_source=cfg["key_source"], ai_defaults=ai_judge.DEFAULTS,
                    settings_storage=getattr(svc.prefs, "storage", "文件"))

    @app.post("/api/settings")
    def set_settings(payload: dict = Body(default={})):
        for k in SETTING_KEYS:
            if k in payload:
                svc.prefs[k] = payload[k]
        key = payload.get("ai_api_key")
        if key == "__clear__":
            svc.prefs["ai_api_key"] = ""
        elif isinstance(key, str) and key.strip() and "****" not in key:  # 打码的原样回传时不改
            svc.prefs["ai_api_key"] = key.strip()
        svc.prefs.save()
        return get_settings()

    @app.post("/api/ai/test")
    async def ai_test(payload: dict = Body(default={})):
        """用当前设置（或页面上还没保存的设置）发一个很短的请求，看能不能连通。"""
        prefs = dict(svc.prefs)
        prefs.update({k: v for k, v in payload.items() if k in ai_judge.DEFAULTS and k != "ai_api_key"})
        if isinstance(payload.get("ai_api_key"), str) and payload["ai_api_key"].strip() and "****" not in payload["ai_api_key"]:
            prefs["ai_api_key"] = payload["ai_api_key"].strip()
        cfg = ai_judge.config(prefs)
        try:
            return await asyncio.wait_for(asyncio.to_thread(ai_judge.ping, cfg), timeout=float(cfg.get("ai_timeout_s") or 60) + 10)
        except asyncio.TimeoutError:
            return dict(ok=False, error=f"超过 {float(cfg.get('ai_timeout_s') or 60) + 10:.0f} 秒没返回")
        except ai_judge.AIError as e:
            return dict(ok=False, error=str(e), http_status=e.http_status, request_id=e.request_id, raw=(e.raw or "")[:500])
        except Exception as e:  # noqa: BLE001
            return dict(ok=False, error=f"{type(e).__name__}: {e}")

    @app.get("/api/ai/log")
    def ai_log(limit: int = 100):
        """最近的 AI 调用记录（成功 / 失败、原因、用时、request id），完整日志在 logs/ai_calls.jsonl。"""
        return dict(items=ai_judge.recent_calls(min(max(limit, 1), 300)), file=str(ai_judge.LOG_PATH))

    @app.get("/api/browser")
    def browser_info():
        """服务用的浏览器：类型、版本（UA）、用户目录、是否在运行、运行了多久、下次定时重建、已重建次数。"""
        info = svc.browser.info()
        mins = float(svc.prefs.get("browser_restart_min") or 0)
        info.update(restart_min=mins, restarting=svc.gate.restarting, in_use=svc.gate.active,
                    next_restart=(info["started_at"] + mins * 60) if (mins > 0 and info["started_at"]) else None, now=time.time())
        return info

    @app.post("/api/browser/restart")
    async def browser_restart():
        if svc.gate.restarting:
            return dict(ok=False, message="正在重建")
        asyncio.get_running_loop().create_task(svc.restart_browser("手动重启"))
        return dict(ok=True, message="已开始：等正在用浏览器的操作做完就重启")

    @app.get("/api/crawl")
    def crawl_state():
        """正在采集的 POI：来源、景区、POI、已翻页数、新增图片、连续无新图页数。"""
        return dict(active=svc.active_brief())

    @app.post("/api/crawl/skip")
    def crawl_skip(payload: dict = Body(default={})):
        """手动跳到下一个 POI。source = follow / job，不传则全部正在采集的都跳。"""
        src = payload.get("source")
        hit = [a for k, a in svc.active.items() if not src or k == src]
        for a in hit:
            a["crawler"].skip()
            line = f"手动跳过：{a['scenic_name']} / {a['poi_name']}（已翻 {a['pages']} 页）"
            if a["source"] == "follow":
                svc.flog(line)
            elif a.get("job_id") in svc.jobs:
                svc.jobs[a["job_id"]].write(line)
        return dict(skipped=len(hit), active=svc.active_brief())

    @app.get("/api/overview")
    def overview():
        return db.overview()

    @app.get("/api/stats")
    def stats():
        return dict(cities=db.cities(), images=db.image_stats())

    @app.get("/api/scenic_table")
    def scenic_table(city: str = "", grade: str = "", status: str = "all", q: str = "", limit: int = 50, offset: int = 0):
        return db.scenic_table(dict(city=city, grade=grade, status=status, q=q), max(offset, 0), min(max(limit, 1), 200))

    @app.get("/api/export.csv")
    def export_csv():
        import csv
        import io
        rows = db.export_rows()
        buf = io.StringIO()
        buf.write("\ufeff")
        cols = ["scenic_id", "scenic_name", "city_name", "approval", "kept_qty", "ctrip_poi_id_list", "ctrip_poi_name_list", "ctrip_poi_info", "note"]
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
        return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f"attachment; filename=scenic_ctrip_poi_mapping_{time.strftime('%Y%m%d')}.csv"})

    @app.post("/api/jobs")
    async def submit(payload: dict = Body(...)):
        t = payload.get("type")
        if t not in JOB_TYPES:
            raise HTTPException(400, f"type 只能是 {list(JOB_TYPES)}")
        job = Job(t, payload.get("params") or {})
        svc.jobs[job.id] = job
        job.write(f"已加入队列：{JOB_TYPES[t]} {job.params}")
        await svc.queue.put(job)
        return job.brief()

    @app.get("/api/jobs")
    def jobs():
        return [j.brief() for j in sorted(svc.jobs.values(), key=lambda j: -j.id)]

    @app.get("/api/jobs/{job_id}")
    def job(job_id: int, tail: int = 300):
        j = svc.jobs.get(job_id)
        if not j:
            raise HTTPException(404, "任务不存在")
        return dict(j.brief(), log=list(j.log)[-tail:])

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel(job_id: int):
        j = svc.jobs.get(job_id)
        if not j:
            raise HTTPException(404, "任务不存在")
        j.cancel = True
        if j.status == "queued":
            j.status = "cancelled"
        j.write("已请求取消（当前景区/POI 处理完后停止）")
        return j.brief()

    @app.get("/api/images")
    def images(scenic_id: str = "", poi_id: str = "", city: str = "", q: str = "", score_min: str = "", sort: str = "collect",
               limit: int = 60, offset: int = 0):
        return db.images_query(scenic_id or None, poi_id or None, min(max(limit, 1), 500), max(offset, 0), city or None, q or None,
                               score_min or None, sort)

    @app.post("/api/images/delete")
    def images_delete(payload: dict = Body(...)):
        """删除图片：{"record_ids": [...]}。从图片表和交付表删除，并记下来（重采也不会写回）。"""
        ids = payload.get("record_ids") or []
        if not isinstance(ids, list) or len(ids) > 5000:
            raise HTTPException(400, "record_ids 需要是列表，一次最多 5000 条")
        return db.images_delete(ids, by=svc.prefs.get("reviewer") or "web")

    @app.get("/api/image_facets")
    def image_facets(city: str = "", scenic_id: str = "", q: str = ""):
        """图片预览的下拉选项：有图片的城市、景区（带图片数），选了景区再给它的 POI。"""
        return db.image_facets(city or None, scenic_id or None, q or None)

    @app.get("/api/crawl_records")
    def crawl_records(status: str = "", q: str = "", limit: int = 50, offset: int = 0):
        return db.crawl_query(status or None, q or None, max(offset, 0), min(max(limit, 1), 200))

    @app.get("/api/scenic/{scenic_id}")
    def scenic(scenic_id: str):
        try:
            d = db.scenic_detail(scenic_id)
        except KeyError as e:
            raise HTTPException(404, str(e)) from e
        return dict(scenic=d["scenic"], status=d["status"], kept=d["kept"])

    return app


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1", help="监听地址，默认只本机可访问")
    ap.add_argument("--port", type=int, default=8800)
    ap.add_argument("--profile", default=str(HERE / ".pw-profile-service"), help="服务用的浏览器目录（和 review.py run 分开）")
    ap.add_argument("--channel", default="", help="chrome / msedge：用本机浏览器")
    ap.add_argument("--executable-path", default="")
    ap.add_argument("--headless", action="store_true", help="无界面（遇到验证码没法人工处理，不建议）")
    ap.add_argument("--start-url", default=review.DEFAULT_START_URL)
    ap.add_argument("--throttle-ms", type=int, default=0, help="两次搜索最小间隔（毫秒），默认 2500")
    ap.add_argument("--cities", default="", help="只看这些城市（逗号分隔，按顺序依次跑），如 北京市,上海市；默认全国")
    ap.add_argument("--all-cities", action="store_true", help="全国（现在默认就是全国，保留兼容）")
    args = ap.parse_args()
    args.pattern = review.DEFAULT_PATTERNS
    if args.cities:
        db.DEFAULT_CITIES = [c.strip() for c in args.cities.split(",") if c.strip()]
    if args.all_cities:
        db.DEFAULT_CITIES = []
    print("检查 MySQL（第一次升级到新版本时会顺带升级数据，表大时要等一会，进度会打印在下面）…", flush=True)
    review.check_db()
    uvicorn.run(create_app(args), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
