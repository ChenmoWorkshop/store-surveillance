"""Poll Sites for Xianyu work and return public product counts from this computer."""

import json
import os
import re
import sqlite3
import sys
import time
from contextlib import closing
from threading import Event, Thread
from urllib.error import HTTPError
from urllib.parse import urlsplit

from . import platforms, storage, xianyu_product


def sites_call(endpoint, headers, body):
    payload = json.dumps(body).encode("utf-8")
    with platforms.open_once(endpoint, headers, data=payload) as response:
        value = json.loads(response.read(32769))
    if not isinstance(value, dict):
        raise ValueError("Sites 未返回有效响应")
    return value


def collect_task(task):
    result = {"action": "complete", "id": task["id"], "lease": task["lease"]}
    try:
        reading = xianyu_product.read_product({"external_id": task["item_id"]})
    except (RuntimeError, ValueError) as error:
        reason = str(error)
        if "闲鱼需要有效登录" in reason:
            result["error"] = "login"
        elif "专用浏览器" in reason:
            result["error"] = "browser"
        else:
            result["error"] = "failed"
    else:
        if "want_count" in reading:
            result["want_count"] = reading["want_count"]
            result["observed_at_ms"] = reading["observed_at_ms"]
        else:
            result["error"] = "unavailable"
    return result


def collect_with_lease(db, endpoint, headers, task):
    finished = Event()

    def keep_lease():
        while not finished.wait(20):
            try:
                sites_call(endpoint, headers, {"action": "renew", "id": task["id"], "lease": task["lease"]})
            except HTTPError as error:
                with error:
                    if error.code in (401, 403, 404, 410):
                        return
            except (OSError, ValueError):
                continue

    heartbeat = Thread(target=keep_lease, daemon=True)
    heartbeat.start()
    try:
        save_result(db, endpoint, collect_task(task))
    finally:
        finished.set()
        heartbeat.join()


def save_result(db, endpoint, result):
    with db:
        db.execute("INSERT INTO pending_readings(endpoint,payload) VALUES (?,?)",
                   (endpoint,json.dumps(result)))


def send_saved_result(db, endpoint, headers):
    row = db.execute("SELECT id,payload FROM pending_readings WHERE endpoint=? ORDER BY id LIMIT 1",
                     (endpoint,)).fetchone()
    if not row:
        return False
    row_id, payload = row
    result = json.loads(payload)
    try:
        done = sites_call(endpoint, headers, result)
        print(f"采样任务 {result['id']}：{done['state']}", file=sys.stderr, flush=True)
    except HTTPError as error:
        if error.code not in (410, 422):
            raise
        with error, db:
            db.execute("UPDATE pending_readings SET endpoint=NULL WHERE id=?", (row_id,))
        print(f"采样任务 {result['id']} 未被接受，本机保留原读数（HTTP {error.code}）",
              file=sys.stderr, flush=True)
        return True
    with db:
        db.execute("DELETE FROM pending_readings WHERE id=?", (row_id,))
    return True


def poll(db, endpoint, headers):
    last_slot = None
    print("正在等待 Sites 的闲鱼采样任务。请保持本机专用浏览器开启。", file=sys.stderr, flush=True)
    while True:
        try:
            if send_saved_result(db, endpoint, headers):
                continue
            slot = int(time.time()) // 3600
            response = sites_call(endpoint, headers, {"action": "claim", "schedule": slot != last_slot})
            last_slot = slot
            task = response["task"]
            if task:
                collect_with_lease(db, endpoint, headers, task)
            else:
                time.sleep(5)
        except HTTPError as error:
            with error:
                if error.code in (401, 403, 404):
                    raise RuntimeError(f"Sites 采集器入口不可用或未授权（HTTP {error.code}）") from error
                print(f"Sites 采样请求未完成（HTTP {error.code}）", file=sys.stderr, flush=True)
            time.sleep(5)
        except (OSError, ValueError):
            print("Sites 暂时无法访问，稍后重试。", file=sys.stderr, flush=True)
            time.sleep(10)


def run(endpoint, headers):
    storage.DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(storage.DB_FILE.parent / "xianyu-outbox.sqlite3")) as db:
        db.execute("CREATE TABLE IF NOT EXISTS pending_readings (id INTEGER PRIMARY KEY, endpoint TEXT, payload TEXT NOT NULL)")
        poll(db, endpoint, headers)


def main():
    site = urlsplit(os.getenv("LINKWATCH_SITE_URL", ""))
    token = os.getenv("LINKWATCH_XIANYU_COLLECTOR_TOKEN", "")
    if (site.scheme != "https" or not site.hostname or site.username or site.password
            or site.path not in ("", "/") or site.query or site.fragment):
        raise SystemExit("请配置 LINKWATCH_SITE_URL 为 Sites 的 HTTPS 站点地址")
    if not re.fullmatch(r"[a-f0-9]{64}", token):
        raise SystemExit("请配置 LINKWATCH_XIANYU_COLLECTOR_TOKEN 为 64 位十六进制令牌")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    if service_token := os.getenv("LINKWATCH_SITE_SERVICE_TOKEN"):
        headers["OAI-Sites-Authorization"] = f"Bearer {service_token}"
    endpoint = site._replace(path="/api/v1/collector/xianyu").geturl()
    try:
        run(endpoint, headers)
    except RuntimeError as error:
        raise SystemExit(str(error)) from error
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
