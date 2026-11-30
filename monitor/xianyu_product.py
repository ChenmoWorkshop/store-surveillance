"""Read Xianyu listing metrics from requests initiated by its public page."""

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
import urllib.parse
from contextlib import closing, contextmanager
from decimal import Decimal, InvalidOperation
from functools import partial
from pathlib import Path
from threading import Lock

from .models import listing_state_from_text

DETAIL_API = "mtop.taobao.idle.awesome.detail"
PUBLIC_DETAIL_PATHS = {
    f"/h5/{DETAIL_API}/1.0/",
    "/h5/mtop.taobao.idle.pc.detail/1.0/",
}
APP_KEY = "12574478"
# 电脑版网页用的 appKey，店铺接口在机房网络下可以正常调用，商品详情也先走它。
PC_APP_KEY = "34839810"
ITEM_ID = re.compile(r"[0-9]{5,24}")
LOCAL_PROFILE = Path(__file__).resolve().parents[1] / "data" / "xianyu-browser"
MIN_SAMPLE_INTERVAL = 60
_profile_lock = Lock()


class XianyuSamplingPaused(RuntimeError):
    """The account needs attention before additional automatic requests."""


def supported(platform, kind):
    return platform == "xianyu" and kind == "product"


def _ret(payload):
    ret = payload.get("ret")
    return str(ret[0]) if isinstance(ret, list) and ret else str(ret or "")


def _reported_unavailable(reply):
    state = listing_state_from_text(reply.partition("::")[2] or reply)
    return state if state != "active" else None


def detail_url(token, body, app_key=APP_KEY):
    """按 mtop 规则拼出一次详情请求的地址（sign = md5(token&t&appKey&data)）。"""
    instant = str(int(time.time() * 1000))
    sign = hashlib.md5(f"{token}&{instant}&{APP_KEY}&{body}".encode()).hexdigest()
    query = urllib.parse.urlencode({
        "jsv": "2.7.2", "appKey": app_key, "t": instant, "sign": sign,
        "v": "1.0", "type": "originaljson", "dataType": "json", "timeout": "20000",
        "api": DETAIL_API, "accountSite": "xianyu",
    })
    return f"https://h5api.m.goofish.com/h5/{DETAIL_API}/1.0/?{query}"


def parse_detail(payload, item_id):
    ret = _ret(payload)
    if ret.partition("::")[0] != "SUCCESS":
        state = _reported_unavailable(ret)
        if state:
            return {"listing_state": state}
        raise RuntimeError(f"闲鱼详情接口要求登录或风控校验：{ret[:100] or '无返回状态'}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ValueError("闲鱼详情接口未返回商品数据")
    item = data.get("itemDO")
    if not isinstance(item, dict):
        raise ValueError("闲鱼详情接口未返回商品详情")
    if str(item.get("itemId")) != str(item_id):
        raise ValueError("闲鱼详情接口返回的商品编号不匹配")

    metrics = {}
    want = item.get("wantCnt")
    if isinstance(want, str) and re.fullmatch(r"[0-9]{1,13}", want.strip()):
        want = int(want)
    if (type(want) is int and 0 <= want <= 10**12
            and item.get("wantCntUnit") in (None, "", "人", "人想要")):
        metrics["want_count"] = want

    price = _price_fen(item)
    if price is not None:
        metrics["price_fen"] = price
        promotion = item.get("promotionPriceDO")
        label = promotion.get("promotionName") if isinstance(promotion, dict) else None
        if isinstance(label, str) and label.strip() in ("活动价", "券后价", "到手价"):
            metrics["price_label"] = label.strip()

    title = item.get("title")
    if isinstance(title, str) and title.strip():
        metrics["official_title"] = title.strip()[:2048]

    state = listing_state_from_text(item.get("itemStatusStr"))
    if state:
        metrics["listing_state"] = state
    metrics["listed_at"] = item.get("onShelfTime") or item.get("publishTime")

    cover = _cover_url(item)
    if cover:
        metrics["cover_url"] = cover
    if price is None and "want_count" not in metrics and not state:
        raise ValueError("闲鱼详情未显示价格或想要数")
    return metrics


def _price_fen(item):
    candidates = []
    promotion = item.get("promotionPriceDO")
    if isinstance(promotion, dict):
        candidates.append(promotion.get("promotionPriceMin"))
    candidates.append(item.get("soldPrice"))
    for value in candidates:
        if isinstance(value, bool) or value is None:
            continue
        text = str(value).strip()
        if not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,2})?", text):
            continue
        try:
            amount = Decimal(text)
        except InvalidOperation:
            continue
        fen = int(amount * 100)
        if 0 <= fen <= 10**10:
            return fen
    return None


def _cover_url(item):
    images = item.get("imageInfos")
    if not isinstance(images, list):
        return ""
    for image in images:
        if not isinstance(image, dict):
            continue
        url = image.get("url")
        if not isinstance(url, str) or len(url) > 2048:
            continue
        # 闲鱼给的是 http 绝对地址，站内统一按 https 存。
        if url.startswith("http://"):
            url = "https://" + url[len("http://"):]
        if not url.startswith("https://"):
            continue
        parts = urllib.parse.urlsplit(url)
        if parts.hostname and parts.hostname.endswith(".alicdn.com"):
            return url
    return ""


@contextmanager
def public_product_reader(*, allow_login=False):
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError as error:
        raise RuntimeError("闲鱼公开商品读取组件尚未安装") from error

    local = os.getenv("MONITOR_CLOUD") != "1"
    if allow_login and not local:
        raise RuntimeError("请在本机使用浏览器登录")

    channel = os.getenv("MONITOR_BROWSER_CHANNEL") or ("msedge" if os.name == "nt" else "chromium")
    with sync_playwright() as engine:
        if local and (allow_login or LOCAL_PROFILE.is_dir()):
            with _profile_lock:
                context = _local_browser_context(engine.chromium, channel, allow_login)
                yield partial(_read_local_page, context, allow_login=allow_login)
            return

        try:
            browser = engine.chromium.launch(channel=channel, timeout=12000)
        except Error as error:
            raise RuntimeError("闲鱼采集浏览器无法启动，请检查 Playwright 浏览器安装") from error
        try:
            context = browser.new_context(locale="zh-CN")
            yield partial(_read_public_page, context)
        finally:
            browser.close()


def _local_browser_context(chromium, channel, allow_login):
    from playwright.sync_api import Error

    port_file = LOCAL_PROFILE / "DevToolsActivePort"

    def endpoint():
        try:
            port, path = port_file.read_text(encoding="ascii").splitlines()
        except (OSError, ValueError):
            return None
        if not port.isdecimal() or not 0 < int(port) < 65536:
            return None
        if not re.fullmatch(r"/devtools/browser/[0-9a-f-]{36}", path):
            return None
        return f"ws://127.0.0.1:{port}{path}"

    previous = endpoint()
    if previous:
        try:
            return chromium.connect_over_cdp(previous, timeout=2500).contexts[0]
        except Error:
            pass
    if not allow_login:
        raise RuntimeError("闲鱼专用浏览器尚未运行，请先用 --login 打开并完成登录")

    executable = Path(chromium.executable_path)
    if os.name == "nt" and channel == "msedge":
        executable = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / (
            "Microsoft/Edge/Application/msedge.exe"
        )
    if not executable.is_file():
        raise RuntimeError("找不到闲鱼专用浏览器，请安装 Edge 或 Playwright Chromium")

    LOCAL_PROFILE.mkdir(parents=True, exist_ok=True)
    options = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP} \
        if os.name == "nt" else {"start_new_session": True}
    try:
        subprocess.Popen(
            [str(executable), f"--user-data-dir={LOCAL_PROFILE}", "--remote-debugging-address=127.0.0.1",
             "--remote-debugging-port=0", "--no-first-run", "--disable-background-mode", "about:blank"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options,
        )
    except OSError as error:
        raise RuntimeError("无法启动闲鱼专用浏览器") from error

    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        address = endpoint()
        if address and address != previous:
            try:
                return chromium.connect_over_cdp(address, timeout=2500).contexts[0]
            except Error:
                pass
        time.sleep(0.25)
    raise RuntimeError("闲鱼专用浏览器未就绪，请关闭旧的专用窗口后重新使用 --login")


@contextmanager
def _local_sampling_state():
    with closing(sqlite3.connect(LOCAL_PROFILE.parent / "xianyu-sampling.sqlite3", timeout=5)) as db:
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS local_sampling (
                id INTEGER PRIMARY KEY CHECK (id=1), last_started REAL NOT NULL, pause_reason TEXT
            )""")
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO local_sampling VALUES (1,0,NULL)")
            yield db


def _wait_for_local_sample(allow_login):
    while True:
        with _local_sampling_state() as db:
            last_started, pause_reason = db.execute(
                "SELECT last_started,pause_reason FROM local_sampling WHERE id=1"
            ).fetchone()
            if pause_reason and not allow_login:
                raise XianyuSamplingPaused(pause_reason + "。请在本机检查后用 --login 恢复")
            now = time.time()
            delay = last_started + MIN_SAMPLE_INTERVAL - now
            if delay <= 0:
                db.execute("UPDATE local_sampling SET last_started=? WHERE id=1", (now,))
                return
        time.sleep(delay)


def _read_local_page(context, item_id, *, allow_login):
    _wait_for_local_sample(allow_login)
    try:
        reading = _read_public_page(context, item_id, allow_login=allow_login)
    except XianyuSamplingPaused as error:
        with _local_sampling_state() as db:
            db.execute("UPDATE local_sampling SET pause_reason=? WHERE id=1", (str(error),))
        raise
    if allow_login:
        with _local_sampling_state() as db:
            db.execute("UPDATE local_sampling SET pause_reason=NULL WHERE id=1")
    return reading


def _read_public_page(context, item_id, *, allow_login=False):
    from playwright.sync_api import Error, TimeoutError

    if not isinstance(item_id, str) or not ITEM_ID.fullmatch(item_id):
        raise RuntimeError("闲鱼商品编号无效")

    url = f"https://www.goofish.com/item?id={item_id}"
    reading = None
    failure = "闲鱼公开商品页未返回可核对的想要数"
    account_paused = False

    def capture(response):
        nonlocal reading, failure, account_paused
        parts = urllib.parse.urlsplit(response.url)
        if (parts.scheme != "https" or parts.hostname != "h5api.m.goofish.com"
                or parts.path not in PUBLIC_DETAIL_PATHS):
            return False
        try:
            payload = response.json()
            if not isinstance(payload, dict):
                return False
            reply = _ret(payload)
            code = reply.partition("::")[0]
            if "TOKEN_EMPTY" in reply:
                return False
            if code == "FAIL_SYS_SESSION_EXPIRED":
                failure = "闲鱼需要有效登录"
                account_paused = True
                return not allow_login
            if ("RGV587" in code or "USER_VALIDATE" in code
                    or "TRAFFIC_LIMIT" in code or "TOO_MANY_REQUEST" in code):
                failure = "闲鱼商品详情触发访问校验或限流"
                account_paused = True
                return True
            if code != "SUCCESS":
                failure = f"闲鱼公开商品详情请求失败：{reply[:100] or '无返回状态'}"
                return False
            result = parse_detail(payload, item_id)
        except (Error, RuntimeError, ValueError) as error:
            failure = str(error)[:160] or failure
            return False
        if "want_count" in result or result.get("listing_state") in {
            "sold", "delisted", "removed_violation", "unavailable"
        }:
            result["observed_at_ms"] = time.time_ns() // 1_000_000
            reading = result
            return True
        return False

    try:
        page = context.new_page()
        try:
            with page.expect_response(capture, timeout=180000 if allow_login else 16000):
                opened = page.goto(url, wait_until="domcontentloaded", timeout=12000)
                if opened and opened.status in (401, 403, 429):
                    raise XianyuSamplingPaused(f"闲鱼公开商品页访问受限（HTTP {opened.status}）")
            if reading is None:
                if account_paused:
                    raise XianyuSamplingPaused(failure)
                raise RuntimeError(failure)
            return reading
        except TimeoutError as error:
            if page.get_by_text("非法访问", exact=True).first.is_visible():
                failure = "闲鱼公开商品页访问受限（页面提示「非法访问」）"
                account_paused = True
            if account_paused:
                raise XianyuSamplingPaused(failure) from error
            raise RuntimeError(failure) from error
        finally:
            page.close()
    except Error as error:
        reason = str(error).splitlines()[0] if str(error) else "无浏览器错误详情"
        raise RuntimeError(f"闲鱼公开商品页加载失败：{reason[:160]}") from error


def _context_call(context, item_id, app_key):
    """在浏览器上下文里直接请求详情接口，复用页面算好的 isg/tfstk 指纹。

    成功返回接口 JSON，失败返回网关的状态文案，交给调用方汇总。
    """
    body = json.dumps({"itemId": item_id}, separators=(",", ":"))
    last = ""
    for _ in range(2):
        token = ""
        for cookie in context.cookies("https://h5.m.goofish.com"):
            if cookie["name"] == "_m_h5_tk":
                token = cookie["value"].split("_")[0]
                break
        response = context.request.post(
            detail_url(token, body, app_key), form={"data": body}, timeout=15000,
            headers={"Referer": f"https://h5.m.goofish.com/item?id={item_id}",
                     "Origin": "https://h5.m.goofish.com"},
        )
        try:
            payload = response.json()
        except Exception:
            return "接口未返回 JSON"
        status = _ret(payload)
        if "SUCCESS" in status or _reported_unavailable(status):
            return payload
        last = status
        if "TOKEN_EMPTY" not in status:
            break
    return last or "无返回状态"


def read_product(target):
    with public_product_reader() as read:
        return read(target["external_id"])
