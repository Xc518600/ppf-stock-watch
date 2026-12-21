#!/usr/bin/env python3
"""PPFlight 补货监控守护进程（运行在 PPF 洛杉矶 VPS 上）。

数据源：StockPing 公开库存 API（https://stockping.meowvps.com）
  - 平台每 2 秒轮询 PPFlight 官网，/v1/events 提供 seq 递增的补货/售罄事件
  - 长轮询 wait=20 实时获取 merchant=ppf 事件，断线按 seq 续传，不漏不重
行为：
  - 首次运行建立基线，不补发历史事件
  - 补货：60 秒防抖（补货后等 60s 复查仍 in_stock 才推送，过滤秒没抖动）
  - 售罄：编辑对应的补货消息为「已售罄」，显示本次在售时长与售罄时间
  - 消息 id 随状态持久化，重启后仍能编辑
  - 游标与待复查队列持久化到 state.json，重启不丢
"""
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

API = os.environ.get("STOCKPING_API", "https://stockping.meowvps.com").rstrip("/")
MERCHANT = os.environ.get("PPF_MERCHANT", "ppf")
BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()
STATE_FILE = os.environ.get("STATE_FILE", "/var/lib/ppf-stock-watch/state.json")
PROXY = os.environ.get("HTTPS_PROXY", "").strip()
DEBOUNCE_S = int(os.environ.get("DEBOUNCE_SECONDS", "60"))
UA = "ppf-stock-watch/2.0"
TZ = timezone(timedelta(hours=8))
# 推广链接：https://www.ppflight.com/?aff=1315
AFF_CODE = os.environ.get("PPF_AFF_CODE", "1315").strip()
DEFAULT_URL = "https://www.ppflight.com/?aff=%s" % AFF_CODE

# 按套餐名映射官网商品 PID（官方推广格式：https://www.ppflight.com/?aff=1315&pid=套餐PID）
# StockPing 数据不带 PID，需要按当前官网/推广面板逐档核对填写；未填的套餐回退到 DEFAULT_URL
PRODUCT_PID = {
    "US.LAX02 LITE S2": 56,
    "US.LAX02 LITE M2": 57,
    "US.LAX02 LITE L2": 58,
    "US.LAX02 PLUS S2": 59,
    "US.LAX02 PLUS M2": 60,
    "US.LAX02 PLUS L2": 61,
    "US.LAX02 GLIDE S3": 70,
    "US.LAX02 GLIDE M3": 71,
    "US.LAX02 GLIDE L3": 72,
    "US.LAX02 LIFT S3": 73,
    "US.LAX02 LIFT S3+": 74,
    "US.LAX02 LIFT M3": 75,
    "US.LAX02 LIFT L3": 76,
    "US.LAX02 LIFT XL3": 77,
    "US.LAX01 边角料 S": 83,
    "US.LAX01 边角料 M": 84,
    "US.LAX01 边角料 L": 85,
    "SG.SG01 Global MAX": 86,
    "SG.SG01 Core S": 88,
    "SG.SG01 Core S （先行者套餐）": 89,
}


def product_url(name, fallback=None):
    """生成带推广 aff 与商品 pid 的套餐详情链接，无 pid 时回退。"""
    pid = PRODUCT_PID.get(name)
    if pid:
        return "https://www.ppflight.com/?aff=%s&pid=%s" % (AFF_CODE, pid)
    return with_aff(fallback or DEFAULT_URL)


def with_aff(url):
    """给 ppflight 链接补上推广参数 aff（已带则不重复）。"""
    if not url or "ppflight.com" not in url:
        return url
    parts = urllib.parse.urlsplit(url)
    q = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    if any(k == "aff" for k, _ in q):
        return url
    q.append(("aff", AFF_CODE))
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path,
                                    urllib.parse.urlencode(q), parts.fragment))

REGIONS = {
    "US.LAX": "🇺🇸 美国洛杉矶",
    "US.": "🇺🇸 美国",
    "SG.": "🇸🇬 新加坡",
    "HK.": "🇭🇰 香港",
    "JP.": "🇯🇵 日本",
    "KR.": "🇰🇷 韩国",
}


def log(msg):
    print(datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def _open(req, timeout):
    if PROXY:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": PROXY, "https": PROXY}))
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def http_json(url, timeout=45, tries=2):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with _open(req, timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            last = e
            if i + 1 < tries:
                time.sleep(2)
    raise last


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return {
            "since": int(d["since"]),
            "pending": d.get("pending") or {},
            "messages": d.get("messages") or {},
        }
    except (OSError, ValueError, KeyError, TypeError):
        return {"since": None, "pending": {}, "messages": {}}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def fmt_dt(ts, sep="/"):
    try:
        s = ts.replace("T", " ")[:19]
        if sep == "/":
            s = s.replace("-", "/", 2)
        return s
    except Exception:  # noqa: BLE001
        return ts or ""


def fmt_dur(sec):
    try:
        sec = int(sec)
    except (TypeError, ValueError):
        return "-"
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if h:
        parts.append("%d 小时" % h)
    if m:
        parts.append("%d 分" % m)
    if s or not parts:
        parts.append("%d 秒" % s)
    return " ".join(parts)


def fmt_mem(mb):
    try:
        mb = float(mb)
    except (TypeError, ValueError):
        return None
    if mb >= 1024:
        return "%g GB" % (mb / 1024)
    return "%g MB" % mb


def fmt_traffic(gb):
    try:
        gb = float(gb)
    except (TypeError, ValueError):
        return None
    if gb >= 1024:
        return "%g TB/月" % round(gb / 1024, 1)
    return "%g GB/月" % gb


def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def region_of(p):
    name = p.get("name") or ""
    for k in sorted(REGIONS, key=len, reverse=True):
        if name.startswith(k):
            return REGIONS[k]
    return None


# 静态线路说明（来源：VPS侦探 vpszhentan.com 对 PPFlight 套餐页的公开汇总 + 官方实测文章，
# 官网受 Cloudflare 人机验证保护无法程序化抓取，2026-12 整理；仅作展示参考，以官网为准）
LINE_INFO = {
    "CN2-GIA": {
        "datacenter": "US.LAX02（洛杉矶）",
        "inbound": "电信 CN2 GIA / 联通 CUGVIP / 移动 CMIN2",
        "outbound": "CN2 GIA 三网（强制 CN2 GIA 回程）",
        "billing": "双向计费（1 个 IPv4）",
        "throttle": "LITE 达量限速 128 kbps；PLUS 达量限速 2–3 Mbps",
    },
    "CN2": {
        "datacenter": "US.LAX02（洛杉矶）",
        "inbound": "电信 CN2 GIA / 联通 CUGVIP / 移动 CMIN2",
        "outbound": "电信 CN2 GIA / 联通 CUGVIP / 移动 CMIN2",
        "billing": "双向计费",
        "throttle": "达量限速 128 kbps（多数档）",
    },
    "9929CMIN2": {
        "datacenter": "US.LAX02（洛杉矶）",
        "inbound": "电信 CN2 GIA / 联通 CUGVIP / 移动 CMIN2",
        "outbound": "电信 CMIN2 或 9929 动态调整 / 联通 CUGVIP / 移动 CMIN2（不建议电信用户购买）",
        "billing": "双向计费，仅 1 个 IPv4",
        "throttle": "达量限速 128 kbps",
    },
    "SCRAP": {
        "datacenter": "US.LAX01（洛杉矶）",
        "inbound": "联通 4837→HE；其他 国际出口",
        "outbound": "联通 HE→4837；其他 国际出口",
        "billing": "—",
        "throttle": "—",
    },
    "GLOBAL": {
        "datacenter": "US.LAX02（洛杉矶）",
        "inbound": "入向优化中国大陆",
        "outbound": "出向国际线路",
        "billing": "单向计费",
        "throttle": "共享 1–2 Gbps；MAX 档不限流量（公平使用）",
    },
    "OVH": {
        "datacenter": "SG.SG01（新加坡）",
        "inbound": "经 OVH-SG 连接 BGP 原生 IP",
        "outbound": "经 OVH-SG 连接 BGP 原生 IP",
        "billing": "—",
        "throttle": "—",
    },
    "BGP": {
        "datacenter": "SG.SG01（新加坡）",
        "inbound": "国际骨干路由（Lumen / GSL / RETN / PCCW / NTT / Telia-Arelion），未针对中国大陆优化",
        "outbound": "国际骨干路由（Lumen / GSL / RETN / PCCW / NTT / Telia-Arelion），未针对中国大陆优化",
        "billing": "—",
        "throttle": "—",
    },
}

# 按套餐单独覆盖的限速（不同档位限速不同；优先于 LINE_INFO 的线路级默认值）
PRODUCT_THROTTLE = {
    "US.LAX02 LIFT XL3": "达量后限速 2 Mbps",
    "US.LAX02 PLUS S2": "达量后限速 2 Mbps",
    "US.LAX02 PLUS M2": "达量后限速 2 Mbps",
    "US.LAX02 PLUS L2": "达量后限速 3 Mbps",
}

# StockPing 对新加坡套餐缺 spec/price 字段时的静态兜底（来源：官网 SG 套餐卡片截图，2026-12-21）
STATIC_PRODUCT = {
    "SG.SG01 Global MAX": {
        "spec": {"cpu": 4, "ram_mb": 8192, "disk_gb": 128, "disk_type": "NVMe",
                 "port_mbps": 1000, "traffic_gb": 25000, "traffic_unlimited": False},
        "price": "US$30.00/月",
        "billing": "单向计费（5 个 IPv4 · IPv6 /64）",
        "throttle": "达量后限速 50 Mbps",
    },
    "SG.SG01 Core S （先行者套餐）": {
        "spec": {"cpu": 1, "ram_mb": 1024, "disk_gb": 10, "disk_type": "NVMe",
                 "port_mbps": 1000, "traffic_gb": 1000, "traffic_unlimited": False},
        "price": "US$46.60/年",
        "billing": "单向计费（1 个 IPv4 · IPv6 /64）",
        "throttle": "达量后限速 128 kbps",
    },
}


def line_info(p):
    line = (p.get("line") or "").strip()
    name = (p.get("name") or "").upper()
    if line in LINE_INFO:
        return LINE_INFO[line]
    # line 字段带斜杠组合：如 "CN2/CUGVIP/CMIN2"、"9929CMIN2/CUGVIP/CMIN2"
    first = line.split("/")[0].strip()
    for k in ("9929CMIN2", "CUGVIP", "CMIN2", "CN2-GIA", "CN2", "SCRAP", "GLOBAL", "OVH", "BGP"):
        if k in line and k in LINE_INFO:
            return LINE_INFO[k]
    if first in LINE_INFO:
        return LINE_INFO[first]
    for k in ("GLIDE", "LIFT", "LITE", "PLUS", "GLOBAL", "边角料"):
        if k in name and k in LINE_INFO:
            return LINE_INFO[k]
    return None


def build_card(p, e, stock_qty=None, soldout_ts=None, in_stock_sec=None, soldout=False):
    spec = dict(p.get("spec") or {})
    name = p.get("name") or p.get("id") or "未知套餐"
    static = STATIC_PRODUCT.get(name) or {}
    for k, v in (static.get("spec") or {}).items():
        if spec.get(k) in (None, "", False) and v:
            spec[k] = v
    price = (p.get("price") or {}).get("text") or static.get("price") or "未知"
    line = p.get("line") or "-"
    region = region_of(p)
    qty = stock_qty if stock_qty is not None else p.get("stock_qty")

    if soldout:
        head = "🔴 <b>PPFlight %s</b> 已售罄" % esc(name)
    else:
        head = "🟢 <b>PPFlight %s</b>" % esc(name)
        if e.get("new"):
            head += "（新上架）"

    lines = [head, ""]
    if region:
        lines.append("🌐 <b>地区：</b>%s" % esc(region))
        lines.append("")

    hw = []
    if spec.get("cpu"):
        hw.append("🖥 <b>CPU：</b>%s vCPU" % spec["cpu"])
    mem = fmt_mem(spec.get("ram_mb"))
    if mem:
        hw.append("🧠 <b>内存：</b>%s" % mem)
    if spec.get("disk_gb"):
        hw.append("💾 <b>硬盘：</b>%g GiB %s" % (
            float(spec["disk_gb"]), spec.get("disk_type") or ""))
    net = []
    if spec.get("port_mbps"):
        net.append("%g Mbps" % float(spec["port_mbps"]))
    traffic = "不限流量" if spec.get("traffic_unlimited") else fmt_traffic(spec.get("traffic_gb"))
    if traffic:
        net.append("@ %s" % traffic)
    if net:
        hw.append("📶 <b>网络：</b>%s" % " ".join(net))
    lines.extend(hw)

    lines.append("🏷 <b>线路：</b>%s" % esc(line))
    info = line_info(p)
    if info:
        lines.append("🔁 <b>去程：</b>%s" % esc(info["inbound"]))
        lines.append("🔙 <b>回程：</b>%s" % esc(info["outbound"]))
        billing = static.get("billing") or info.get("billing")
        throttle = PRODUCT_THROTTLE.get(name) or static.get("throttle") or info.get("throttle")
        if billing and billing != "—":
            lines.append("💳 <b>计费：</b>%s" % esc(billing))
        if throttle and throttle != "—":
            lines.append("🐢 <b>限速：</b>%s" % esc(throttle))

    lines.append("")
    price_label = "年付价格" if str(price).rstrip().endswith("/年") else "月付价格"
    lines.append("💵 <b>%s：</b>%s" % (price_label, esc(price)))
    if soldout:
        stock = "🔴 售罄"
        lines.append("📦 <b>库存状态：</b>%s" % stock)
        if in_stock_sec is not None:
            lines.append("⏱ <b>本次在售：</b>%s" % fmt_dur(in_stock_sec))
        lines.append("🕐 <b>售罄时间：</b>%s" % fmt_dt(soldout_ts or e.get("ts")))
    else:
        stock = "🟢 有货"
        if isinstance(qty, int):
            stock += "（剩余 %d 台）" % qty
        lines.append("📦 <b>库存状态：</b>%s" % stock)
        lines.append("🕐 <b>补货时间：</b>%s" % fmt_dt(e.get("ts")))
    # 同组行单换行，组与组之间空一行
    blocks, cur = [], []
    for ln in lines:
        if ln:
            cur.append(ln)
        elif cur:
            blocks.append(cur)
            cur = []
    if cur:
        blocks.append(cur)
    return "\n\n".join("\n".join(b) for b in blocks)


def tg_call(method, params, timeout=20):
    if not BOT_TOKEN:
        log("ERROR: TG_BOT_TOKEN not configured; skip %s" % method)
        return None
    url = "https://api.telegram.org/bot%s/%s" % (BOT_TOKEN, method)
    payload = urllib.parse.urlencode(params).encode()
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=payload, headers={"User-Agent": UA})
            with _open(req, timeout) as r:
                body = json.loads(r.read().decode("utf-8"))
            if body.get("ok"):
                return body.get("result")
            log("TG %s failed: %s" % (method, json.dumps(body, ensure_ascii=False)[:200]))
            if body.get("error_code") == 429:
                time.sleep(int((body.get("parameters") or {}).get("retry_after", 3)) + 1)
                continue
        except Exception as e:  # noqa: BLE001
            log("TG %s error (attempt %d): %r" % (method, attempt + 1, e))
        time.sleep(2)
    return None


def _keyboard(url):
    if not url:
        return None
    return json.dumps({"inline_keyboard": [[{"text": "查看套餐", "url": url}]]}, ensure_ascii=False)


def send_card(text, url):
    """发送补货卡片，返回 message_id 或 None。"""
    params = {"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML"}
    kb = _keyboard(url)
    if kb:
        params["reply_markup"] = kb
    res = tg_call("sendMessage", params)
    if isinstance(res, dict):
        return res.get("message_id")
    return None


def edit_card(mid, text, url):
    params = {"chat_id": CHAT_ID, "message_id": str(mid), "text": text, "parse_mode": "HTML"}
    kb = _keyboard(url)
    if kb:
        params["reply_markup"] = kb
    res = tg_call("editMessageText", params)
    return res is not None


def product_stock(pid):
    """复查当前库存，返回 (in_stock, stock_qty, product)。查询失败返回 (None, None, None)。"""
    try:
        url = "%s/v1/products/%s" % (API, urllib.parse.quote(pid, safe=""))
        d = http_json(url, timeout=20, tries=1)
        p = d.get("product") or d
        return bool(p.get("in_stock")), p.get("stock_qty"), p
    except Exception as e:  # noqa: BLE001
        log("recheck failed for %s: %r" % (pid, e))
        return None, None, None


def push_restock(state, pid, item, in_stock, qty, product):
    e = item["event"]
    p = product or e.get("product") or {}
    text = build_card(p, e, stock_qty=qty)
    name = p.get("name") or pid
    url = product_url(name, p.get("url"))
    mid = send_card(text, url)
    if mid:
        state["messages"][pid] = {
            "mid": mid,
            "chat": CHAT_ID,
            "name": name,
            "url": url,
            "restock_ts": e.get("ts"),
            "status": "in_stock",
        }
        log("restock %s -> TG ok (mid %s)" % (name, mid))
    else:
        log("restock %s -> TG FAILED" % name)
    return bool(mid)


def edit_soldout(state, pid, e):
    msg = (state.get("messages") or {}).get(pid)
    if not msg:
        log("soldout %s (no message to edit)" % pid)
        return
    if msg.get("status") == "sold_out":
        log("soldout %s (already edited)" % pid)
        return
    p = e.get("product") or {}
    text = build_card(
        p, e, soldout=True,
        soldout_ts=e.get("ts"),
        in_stock_sec=e.get("in_stock_seconds"),
        stock_qty=0,
    )
    ok = edit_card(msg["mid"], text, product_url(msg.get("name"), msg.get("url")))
    if ok:
        msg["status"] = "sold_out"
        msg["soldout_ts"] = e.get("ts")
        log("soldout %s -> TG edited (mid %s)" % (msg.get("name") or pid, msg["mid"]))
    else:
        # 无货只编辑原消息，不补发新通知；编辑失败保持原状态，下次事件再试
        log("soldout %s -> edit FAILED (no new message)" % (msg.get("name") or pid))
    save_state(state)


def process_pending(state):
    now = time.time()
    pending = state.get("pending") or {}
    for pid in list(pending.keys()):
        item = pending[pid]
        if item.get("due", 0) > now:
            continue
        in_stock, qty, product = product_stock(pid)
        if in_stock is None:
            item["retry"] = item.get("retry", 0) + 1
            if item["retry"] >= 3:
                log("drop %s (recheck failed 3x)" % pid)
                pending.pop(pid, None)
            else:
                item["due"] = now + 20
            continue
        if in_stock:
            if not push_restock(state, pid, item, in_stock, qty, product):
                item["retry"] = item.get("retry", 0) + 1
                if item["retry"] < 3:
                    item["due"] = now + 20
                    continue
        else:
            log("debounce drop %s (sold out again within %ss)" % (pid, DEBOUNCE_S))
        pending.pop(pid, None)
    state["pending"] = pending
    save_state(state)


def main():
    state = load_state()
    if state["since"] is None:
        base = http_json("%s/v1/events?merchant=%s&limit=1" % (API, MERCHANT), timeout=20)
        state["since"] = int(base.get("next") or 0)
        save_state(state)
        log("baseline since=%s (no historical push)" % state["since"])
    fails = 0
    while True:
        try:
            process_pending(state)
            wait = 10 if state.get("pending") else 20
            url = "%s/v1/events?merchant=%s&since=%s&wait=%d&limit=200" % (
                API, MERCHANT, state["since"], wait)
            data = http_json(url, timeout=wait + 25)
            events = data.get("events") or []
            nxt = data.get("next", state["since"])
            now = time.time()
            for e in events:
                pid = e.get("id") or (e.get("product") or {}).get("id") or ""
                if not pid:
                    continue
                etype = e.get("type")
                if etype == "restock":
                    state["pending"][pid] = {"due": now + DEBOUNCE_S, "event": e, "retry": 0}
                    log("restock event %s (seq %s) -> schedule push in %ss" % (
                        (e.get("product") or {}).get("name") or pid, e.get("seq"), DEBOUNCE_S))
                elif etype == "soldout":
                    if pid in (state.get("pending") or {}):
                        state["pending"].pop(pid, None)
                        log("debounce drop %s (soldout event before push)" % pid)
                    edit_soldout(state, pid, e)
                if isinstance(e.get("seq"), int):
                    state["since"] = max(int(state["since"]), int(e["seq"]))
            if nxt != state["since"]:
                state["since"] = int(nxt)
            save_state(state)
            fails = 0
        except Exception as e:  # noqa: BLE001
            fails += 1
            w = min(60, 5 * fails)
            log("loop error (fail %d, retry %ds): %r" % (fails, w, e))
            time.sleep(w)


if __name__ == "__main__":
    main()
