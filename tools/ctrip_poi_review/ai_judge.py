"""AI 辅助核对：规则判不了的景区，把客户景区信息和携程候选交给大模型，判断每个 POI 是否属于这个景区。

接口：火山方舟 Responses API（POST {ai_base_url}/responses），兼容 OpenAI Responses 格式的返回。
配置在工作台「设置」页（存在浏览器目录的 hq_prefs.json），API Key 也可以用环境变量 ARK_API_KEY：

    ai_enabled          是否启用（默认关）
    ai_base_url         默认 https://ark.cn-beijing.volces.com/api/v3
    ai_model            默认 glm-5-3-flash-260828
    ai_api_key          API Key（页面上只显示打码后的）；留空则用环境变量 ARK_API_KEY
    ai_web_search       是否让模型联网搜索（tools: web_search），默认关；ai_max_keyword 搜索关键词数上限
    ai_min_confidence   自动通过 / 自动保留需要的最低置信度，默认 0.8
    ai_auto_approve     AI 有把握时是否自动审核通过（备注以「AI审核：」开头，方便人最后复核）
    ai_timeout_s        单次请求超时（秒）
    ai_mode             all = 每个景区都过 AI，AI 判完直接审核完成（保留它判为属于的 POI，没有也完成）；
                        fallback = 只在规则判不了时用，AI 有把握才通过
    ai_thinking         深度思考（默认关：请求里带 thinking: {"type": "disabled"}；始终非流式 stream: false，一次拿完整结果）

发送给模型的只有：景区名称 / 别名 / 省市区 / 地址 / 坐标 / 等级 / 核心景点，和携程候选的名称 / 类型 / 城市区县 / 地址 / 距离。
同一景区、同一组候选的结果会缓存在 MySQL（scenic_ai_judge），重复打开不重复调用。
"""
import collections
import hashlib
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import match

DEFAULTS = dict(ai_enabled=False, ai_base_url="https://ark.cn-beijing.volces.com/api/v3", ai_model="glm-5-3-flash-260828",
                ai_api_key="", ai_web_search=False, ai_max_keyword=3, ai_min_confidence=0.8, ai_auto_approve=True, ai_timeout_s=60,
                ai_thinking=False, ai_mode="all")
MAX_ITEMS = 30  # 一次最多给模型看的候选数

# 调用日志：每次调用（成功 / 失败）一行 JSON，写 logs/ai_calls.jsonl，内存里留最近 300 条给设置页看
LOG_PATH = Path(__file__).resolve().parent / "logs" / "ai_calls.jsonl"
RECENT = collections.deque(maxlen=300)
_log_lock = threading.Lock()


def log_call(entry):
    entry = dict(time=time.strftime("%Y-%m-%d %H:%M:%S"), **entry)
    RECENT.append(entry)
    with _log_lock:
        try:
            LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            with LOG_PATH.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass
    if not entry.get("ok"):
        print(f"[AI] {entry.get('scenic_id') or ''} {entry.get('scenic_name') or ''} 调用失败：{entry.get('error')}"
              + (f"（request_id {entry['request_id']}）" if entry.get("request_id") else ""), flush=True)
    return entry


def recent_calls(limit=100):
    if not RECENT and LOG_PATH.exists():  # 服务刚启动：从日志文件尾部读
        try:
            for line in LOG_PATH.read_text(encoding="utf-8").splitlines()[-300:]:
                RECENT.append(json.loads(line))
        except (OSError, ValueError):
            pass
    return list(RECENT)[-limit:][::-1]


def config(prefs):
    cfg = {k: (prefs.get(k) if prefs.get(k) not in (None, "") else v) for k, v in DEFAULTS.items()}
    cfg["ai_api_key"] = (prefs.get("ai_api_key") or os.environ.get("ARK_API_KEY") or "").strip()
    cfg["key_source"] = "设置页" if prefs.get("ai_api_key") else ("环境变量 ARK_API_KEY" if os.environ.get("ARK_API_KEY") else "")
    cfg["ai_base_url"] = str(cfg["ai_base_url"]).rstrip("/")
    return cfg


def mask(key):
    key = str(key or "")
    if not key:
        return ""
    return key[:4] + "****" + key[-4:] if len(key) > 10 else "****"


def ready(cfg):
    return bool(cfg.get("ai_enabled") and cfg.get("ai_api_key") and cfg.get("ai_model"))


# ---------------------------------------------------------------- 提示词
def _fmt_dist(m):
    if m is None:
        return "未知"
    return f"{m:.0f}m" if m < 1000 else f"{m / 1000:.1f}km"


def build_prompt(scenic, items, rule=None):
    rule = rule or {}
    flags = {}
    for name, keys in (("名称一致", rule.get("name_match")), ("子景点名", rule.get("sub_match")), ("地址相近", rule.get("similar")),
                       ("门牌一致", rule.get("door_match")), ("核心景点", rule.get("spot_match")), ("同名多个", rule.get("ambiguous"))):
        for k in keys or []:
            flags.setdefault(k, []).append(name)
    lines = []
    for n, it in enumerate(items, 1):
        d = match.distance_m(it.get("lat"), it.get("lng"), scenic.get("lat"), scenic.get("lng"))
        area = " / ".join(x for x in (it.get("city"), it.get("district")) if x) or "未知"
        hint = "、".join(flags.get(it.get("key"), [])) or "无"
        lines.append(f"{n}. {it.get('name') or ''} | 类型 {it.get('type') or '未知'} | {area} | 地址 {it.get('address') or '未知'}"
                     f" | 距客户坐标 {_fmt_dist(d)} | 规则提示 {hint}")
    spots = "、".join(match.core_spots(scenic)) or "无"
    return f"""你是旅游景区数据核对员。客户有一个景区，下面是在携程上搜到的 POI，请逐个判断它是否属于这个景区。

属于：就是这个景区本身（名称可能带省市区前缀、或「景区/旅游区/风景区/公园」等后缀差异），或者是这个景区里面的子景点、场馆、分区、游客中心。
不属于：同名但在别的城市/区县的、只是附近的酒店/餐馆/商店/停车场、名字相似但其实是另一个景点的。
请综合名称、别名、地址（路名、门牌、乡镇）、省/市/区县是否一致、坐标距离、核心景点来判断；地址和区县冲突时以地址和距离为准。

客户景区：
- 名称：{scenic.get('name') or ''}
- 别名：{scenic.get('alias') or '无'}
- 省市区：{' / '.join(x for x in (scenic.get('province'), scenic.get('city'), scenic.get('district')) if x) or '未知'}
- 地址：{scenic.get('address') or '未知'}
- 坐标（GCJ02 经度,纬度）：{scenic.get('lng') or '?'}, {scenic.get('lat') or '?'}
- 等级：{scenic.get('grade') or '未知'}
- 核心景点：{spots}

携程候选（编号. 名称 | 类型 | 城市/区县 | 地址 | 距客户坐标 | 规则提示）：
{chr(10).join(lines)}

只输出一个 JSON 对象，不要输出其他文字：
{{"decisions":[{{"n":编号,"keep":true或false,"relation":"本体|子景点|无关|同名别处","confidence":0到1的小数,"reason":"不超过30字"}}],
 "approve":true或false,"confidence":0到1的小数,"summary":"不超过40字的结论"}}
approve=true 表示：至少有一个 keep=true 且 relation=本体 的 POI，并且你有把握这个景区可以审核通过。"""


# ---------------------------------------------------------------- 调用
class AIError(RuntimeError):
    def __init__(self, msg, http_status=None, request_id=None, raw=None):
        super().__init__(msg)
        self.http_status, self.request_id, self.raw = http_status, request_id, raw


class JSONParseError(AIError):
    """模型返回了内容，但修复后仍不是合法 JSON（重问过也不行）。raw = 最后一次的原文。"""


def _extract_text(js):
    if isinstance(js, dict):
        if isinstance(js.get("output_text"), str) and js["output_text"].strip():
            return js["output_text"]
        out = []
        for item in js.get("output") or []:
            if isinstance(item, dict) and item.get("type") in ("message", None):
                for c in item.get("content") or []:
                    if isinstance(c, dict) and c.get("type") in ("output_text", "text") and c.get("text"):
                        out.append(c["text"])
        if out:
            return "\n".join(out)
        for ch in js.get("choices") or []:  # 兼容 chat/completions 风格
            msg = (ch or {}).get("message") or {}
            if msg.get("content"):
                return msg["content"]
    raise AIError("模型没有返回文字结果：" + json.dumps(js, ensure_ascii=False)[:300])


def _rid(headers):
    for k in ("x-request-id", "X-Request-Id", "x-tt-logid", "X-Tt-Logid"):
        v = headers.get(k) if headers else None
        if v:
            return v
    return None


def _post(url, key, body, timeout):
    """发一次请求，返回 (原始文字, request id)；HTTP 错误原样抛出给上层处理。"""
    req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace"), _rid(r.headers)


def call(cfg, text, images=None):
    """返回 (文字结果, 用时秒, 附加信息 {request_id, usage, note})；失败抛 AIError（带 HTTP 状态码、request id、原始返回片段）。
    非流式（stream: false），默认关闭深度思考（thinking: disabled）；模型不认 thinking 参数时自动去掉重试一次。
    images：图片链接或 data:image/...;base64,... 列表，放在文字前面（需要支持图片输入的模型）。"""
    if not cfg.get("ai_api_key"):
        raise AIError("没有配置 API Key（设置页填写，或设置环境变量 ARK_API_KEY）")
    content = [dict(type="input_image", image_url=u) for u in (images or [])] + [dict(type="input_text", text=text)]
    body = dict(model=cfg["ai_model"], stream=False,
                thinking=dict(type="enabled" if cfg.get("ai_thinking") else "disabled"),
                input=[dict(role="user", content=content)])
    if cfg.get("ai_web_search"):
        body["tools"] = [dict(type="web_search", max_keyword=int(cfg.get("ai_max_keyword") or 3))]
    url = cfg["ai_base_url"] + "/responses"
    t0 = time.time()
    timeout = float(cfg.get("ai_timeout_s") or 60)
    note = None
    try:
        try:
            raw, rid = _post(url, cfg["ai_api_key"], body, timeout)
        except urllib.error.HTTPError as e:
            raw0 = e.read().decode("utf-8", "replace")
            if e.code == 400 and "thinking" in raw0.lower():  # 这个模型 / 接口不认 thinking 参数：去掉重试一次
                body.pop("thinking", None)
                note = "模型不支持 thinking 参数，已去掉后重试"
                raw, rid = _post(url, cfg["ai_api_key"], body, timeout)
            else:
                e.raw_text = raw0
                raise
    except urllib.error.HTTPError as e:
        raw = getattr(e, "raw_text", None)
        if raw is None:
            raw = e.read().decode("utf-8", "replace")
        rid = _rid(e.headers)
        msg = raw[:300]
        try:  # 方舟的错误格式：{"error": {"code": "...", "message": "...", "type": "..."}}
            ej = json.loads(raw).get("error") or {}
            msg = f"{ej.get('code') or ''} {ej.get('message') or ''}".strip() or msg
        except (ValueError, AttributeError):
            pass
        hint = {401: "（API Key 不对或已失效）", 403: "（没有这个模型的权限，或账号未开通）", 404: "（接口地址或模型名不对）",
                429: "（请求太频繁或额度用完）"}.get(e.code, "")
        raise AIError(f"接口返回 HTTP {e.code}{hint}：{msg}", e.code, rid, raw[:1000]) from e
    except (socket.timeout, TimeoutError) as e:
        raise AIError(f"AI 接口 {timeout:.0f} 秒没返回（超时；开了联网搜索会更慢，可在设置里调大超时）") from e
    except urllib.error.URLError as e:
        if isinstance(e.reason, (socket.timeout, TimeoutError)):
            raise AIError(f"AI 接口 {timeout:.0f} 秒没返回（超时）") from e
        raise AIError(f"连不上 AI 接口 {url}：{e.reason}") from e
    try:
        js = json.loads(raw)
    except ValueError as e:
        raise AIError("AI 接口返回的不是 JSON：" + raw[:200], None, rid, raw[:1000]) from e
    if isinstance(js, dict) and js.get("error"):
        ej = js["error"] if isinstance(js["error"], dict) else {"message": str(js["error"])}
        raise AIError(f"AI 接口返回错误：{ej.get('code') or ''} {ej.get('message') or ''}".strip(), None, rid, raw[:1000])
    try:
        out = _extract_text(js)
    except AIError as e:
        e.request_id, e.raw = rid, raw[:1000]
        raise
    return out, round(time.time() - t0, 1), dict(request_id=rid, usage=js.get("usage") if isinstance(js, dict) else None, note=note)


def parse(text):
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    a, b = t.find("{"), t.rfind("}")
    if a < 0 or b <= a:
        raise AIError("模型返回的不是 JSON：" + text[:200])
    try:
        js = json.loads(t[a:b + 1])
    except json.JSONDecodeError as e:
        try:  # 常见情况：字符串里夹了没转义的英文双引号（如 "七绝"）或换行，修一下再解析
            js = json.loads(repair_json(t[a:b + 1]))
        except json.JSONDecodeError:
            raise AIError(f"模型返回的 JSON 解析失败：{e}；{text[:200]}") from e
    return js


QUOTE_NOTE = "（字符串里需要引号时用「」，不要用英文双引号）"


def repair_json(s):
    """修模型输出的不规范 JSON：字符串里没转义的英文双引号改成「」，裸换行改成 \n。
    跟踪结构判断一个 " 是不是字符串结束：键名后面要跟 :；值后面要跟 } ] 或「, 再接下一个键 / 值」。其余的 " 当正文里的引号。"""
    out, stack, expect_key = [], [], False
    in_str, is_key, esc, open_q = False, False, False, True
    i, n = 0, len(s)

    def nxt(j):
        while j < n and s[j] in " \t\r\n":
            j += 1
        return j

    def ends(j, key):
        """位置 j 之后（跳过空白）的内容说明前面那个引号是不是字符串结束。"""
        j = nxt(j)
        ch = s[j] if j < n else ""
        if key:
            return ch == ":"
        if ch in ("", "}", "]"):
            return True
        if ch == ",":
            k = nxt(j + 1)
            return k >= n or s[k] in '"{[-0123456789tfn}]' or s[k:k + 2] == '\\"'
        return False

    while i < n:
        c = s[i]
        if not in_str and c == "\\" and i + 1 < n and s[i + 1] == '"':  # 字符串外面的 \"（模型把键名的引号也转义了）：去掉反斜杠
            i += 1
            continue
        if in_str and not esc and c == "\\" and i + 1 < n and s[i + 1] == '"' and ends(i + 2, is_key):  # 用 \" 结束了字符串
            out.append('"')
            in_str = False
            i += 2
            continue
        if in_str:
            if esc:
                esc = False
                out.append(c)
            elif c == "\\":
                esc = True
                out.append(c)
            elif c == '"':
                if ends(i + 1, is_key):
                    in_str = False
                    out.append(c)
                else:
                    out.append("「" if open_q else "」")
                    open_q = not open_q
            elif c == "\n":
                out.append("\\n")
            elif c == "\r":
                pass
            else:
                out.append(c)
        else:
            if c == '"':
                in_str, open_q = True, True
                is_key = bool(stack) and stack[-1] == "{" and expect_key
            elif c in "{[":
                stack.append(c)
                expect_key = c == "{"
            elif c in "}]":
                if stack:
                    stack.pop()
                expect_key = False
            elif c == ",":
                expect_key = bool(stack) and stack[-1] == "{"
            elif c == ":":
                expect_key = False
            out.append(c)
        i += 1
    return "".join(out)


def call_json(cfg, text, retries=1):
    """调模型并解析 JSON；解析失败（修复后仍不行）就重新问一次。返回 (原文, 用时, meta, js)。"""
    last = None
    total = 0.0
    for attempt in range(retries + 1):
        raw, elapsed, meta = call(cfg, text)
        total += elapsed or 0
        try:
            return raw, round(total, 1), dict(meta, attempts=attempt + 1), parse(raw)
        except AIError as e:
            last = JSONParseError(f"{e}（已重问 {retries} 次）" if retries else str(e), request_id=meta.get("request_id"), raw=raw)
    raise last


def _num(v, default=0.0):
    try:
        return max(0.0, min(1.0, float(v)))
    except (TypeError, ValueError):
        return default


def judge(cfg, scenic, items, rule=None, cache_get=None, cache_put=None):
    """items: [{key, name, type, city, district, address, lat, lng}]（带 poiId 的）。
    返回 {decisions: {key: {keep, relation, confidence, reason}}, approve, confidence, summary, model, elapsed, cached}"""
    items = [it for it in items if it.get("key")][:MAX_ITEMS]
    if not items:
        return dict(decisions={}, approve=False, confidence=0.0, summary="没有可判断的携程候选", model=cfg.get("ai_model"), elapsed=0, cached=False)
    sig = hashlib.sha1(json.dumps([cfg.get("ai_model"), bool(cfg.get("ai_web_search")), sorted(str(it["key"]) for it in items)],
                                  ensure_ascii=False).encode("utf-8")).hexdigest()
    if cache_get:
        hit = cache_get(scenic["id"], sig)
        if hit:
            return dict(hit, cached=True)
    base = dict(scenic_id=scenic.get("id"), scenic_name=scenic.get("name"), model=cfg.get("ai_model"),
                web_search=bool(cfg.get("ai_web_search")), thinking=bool(cfg.get("ai_thinking")), stream=False, items=len(items))
    t0 = time.time()
    try:
        text, elapsed, meta = call(cfg, build_prompt(scenic, items, rule))
        js = parse(text)
    except AIError as e:
        log_call(dict(base, ok=False, elapsed=round(time.time() - t0, 1), error=str(e), http_status=e.http_status,
                      request_id=e.request_id, raw=(e.raw or "")[:500]))
        raise
    except Exception as e:  # noqa: BLE001
        log_call(dict(base, ok=False, elapsed=round(time.time() - t0, 1), error=f"{type(e).__name__}: {e}"))
        raise
    dec = {}
    for d in js.get("decisions") or []:
        try:
            n = int(d.get("n"))
        except (TypeError, ValueError):
            continue
        if 1 <= n <= len(items):
            dec[items[n - 1]["key"]] = dict(keep=bool(d.get("keep")), relation=str(d.get("relation") or ""),
                                            confidence=_num(d.get("confidence")), reason=str(d.get("reason") or "")[:80])
    res = dict(decisions=dec, approve=bool(js.get("approve")) and any(v["keep"] for v in dec.values()),
               confidence=_num(js.get("confidence")), summary=str(js.get("summary") or "")[:120], model=cfg.get("ai_model"),
               elapsed=elapsed, cached=False)
    log_call(dict(base, ok=True, elapsed=elapsed, request_id=meta.get("request_id"), usage=meta.get("usage"), note=meta.get("note"),
                  approve=res["approve"], confidence=res["confidence"], summary=res["summary"],
                  kept=sum(1 for v in dec.values() if v["keep"]), raw=text[:500]))
    if cache_put:
        cache_put(scenic["id"], sig, res)
    return res


def ping(cfg):
    base = dict(scenic_id="(测试连接)", model=cfg.get("ai_model"), web_search=bool(cfg.get("ai_web_search")),
                thinking=bool(cfg.get("ai_thinking")), stream=False)
    t0 = time.time()
    try:
        text, elapsed, meta = call(cfg, '只回复 JSON：{"ok":true}')
    except AIError as e:
        log_call(dict(base, ok=False, elapsed=round(time.time() - t0, 1), error=str(e), http_status=e.http_status,
                      request_id=e.request_id, raw=(e.raw or "")[:500]))
        raise
    log_call(dict(base, ok=True, elapsed=elapsed, request_id=meta.get("request_id"), usage=meta.get("usage"), note=meta.get("note"),
                  raw=text[:200]))
    return dict(ok=True, text=text[:200], elapsed=elapsed, model=cfg.get("ai_model"), web_search=bool(cfg.get("ai_web_search")),
                thinking=bool(cfg.get("ai_thinking")), request_id=meta.get("request_id"), note=meta.get("note"))
