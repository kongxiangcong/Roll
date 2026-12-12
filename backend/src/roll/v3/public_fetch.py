"""Bounded, credential-free cache for the public evidence readers."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlsplit

import httpx

from roll.v3.research_changes import digest
from roll.v3.storage import instant, timestamp


class PublicFetch:
    """Cache by original publication, not by question or account.

    Reserve metered requests before transport, including errors and pagination.
    A crash can cost a reservation, never create an extra one. No network I/O
    takes place under a SQLite write lock.
    """

    def __init__(self, data_dir, client, clock, *, deadline=None, symbol=None, cache_catalog=False):
        self.client, self.clock, self.deadline, self.symbol = client, clock, deadline, symbol
        directory = Path(data_dir)
        directory.mkdir(exist_ok=True, parents=True)
        self.path = directory / "public-research-cache.sqlite3"
        self.receipts = []
        self.cache_catalog = cache_catalog
        self.revision = ""
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS fetch(
                    key TEXT PRIMARY KEY, received TEXT NOT NULL, valid_until REAL NOT NULL,
                    status INTEGER NOT NULL, media TEXT, body BLOB);
                CREATE TABLE IF NOT EXISTS meter(day TEXT PRIMARY KEY, reserved INTEGER NOT NULL);
            """)

    def limit(self, scope):
        scopes = os.getenv("ROLL_INVESTODAY_SCOPES", "report").split(",")
        if scope not in {s.strip() for s in scopes}:
            return 0
        if scope != "industry":
            symbols = os.getenv("ROLL_INVESTODAY_SYMBOLS")
            if not self.symbol or (symbols is not None and self.symbol not in {
                    s.strip().upper() for s in symbols.split(",")}):
                return 0
        limit = os.getenv("ROLL_INVESTODAY_DAILY_REQUESTS", "4")
        return int(limit) if limit.isascii() and limit.isdigit() and len(limit) <= 6 else 0

    def get(self, url, **options):
        return self.request("GET", url, **options)

    def post(self, url, **options):
        return self.request("POST", url, **options)

    def request(self, method, url, **options):
        parsed = urlsplit(url)
        path, host = parsed.path, parsed.hostname
        paid = host == "data-api.investoday.net"
        scope = {"/data/chain/com-main-pro": "products", "/data/announcements": "report",
                 "/data/announcements/content": "report", "/data/industries": "industry",
                 "/data/industry/quote": "industry"}.get(path)
        if paid and not scope:
            raise ValueError("未登记的增量计费接口")
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise httpx.TimeoutException("本轮公开资料核查到时")
        if not self.cache_catalog and path.endswith("/hisAnnouncement/query"):
            return self.client.request(method, url, **options)
        params = {k: options[k] for k in ("json", "params", "data") if k in options}
        original = host == "static.cninfo.com.cn" or path.endswith("vCB_AllBulletinDetail.php")
        version = self.revision if original or paid else ""
        key = digest([method, url, params, version])
        request = httpx.Request(method, url, **params)
        entry = dict(source="Investoday" if paid else host, endpoint=path, status="pending",
                     series="source_request", charged_amount=None if paid else 0, requested=False)
        self.receipts.append(entry)
        now = instant(self.clock())
        wall = time.time()
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT received,status,media,body FROM fetch WHERE key=? AND valid_until>?",
                                  (key, wall)).fetchone()
            if previous and instant(previous[0]) <= now and (
                    not path.endswith("/hisAnnouncement/query") or (now - instant(previous[0])).total_seconds() < 600):
                received, status, media, body = previous
                entry.update(status="cached" if status == 200 else "backoff", received_at=received)
                if not status:
                    raise httpx.RequestError("请求进行中或来源短暂退避", request=request)
                return httpx.Response(status, content=body, request=request,
                                      headers={"content-type": media}, extensions={"received_at": received})
            if paid:
                limit = self.limit(scope)
                day = now.date().isoformat()
                row = db.execute("SELECT reserved FROM meter WHERE day=?", (day,)).fetchone()
                reserved = row[0] if row else 0
                if reserved >= limit:
                    entry.update(status="budget_blocked", scope=scope, daily_limit=limit)
                    raise ValueError("未授权增量请求或额度已用尽")
                db.execute("INSERT OR REPLACE INTO meter VALUES (?,?)", (day, reserved + 1))
                entry.update(scope=scope, reserved_today=reserved + 1, daily_limit=limit)
            db.execute("INSERT OR REPLACE INTO fetch VALUES (?,?,?,0,NULL,NULL)",
                       (key, timestamp(now), wall + 300))
        entry.update(requested=True, status="fetch_failed")
        if self.deadline is not None:
            options["timeout"] = max(0.05, self.deadline - time.monotonic())
        with self.client.stream(method, url, **options) as response:
            entry["http_status"] = response.status_code
            response.raise_for_status()
            chunks, size = [], 0
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > 32 * 1024 * 1024:
                    raise ValueError("公开原件超过单份读取上限")
                if self.deadline is not None and time.monotonic() >= self.deadline:
                    raise httpx.TimeoutException("本轮公开资料核查到时", request=request)
                chunks.append(chunk)
            body = b"".join(chunks)
            media = response.headers.get("content-type", "")
        received = timestamp(self.clock())
        ttl = 86400 if paid or path.endswith("szse_stock.json") else 600
        if original or paid and version:
            ttl = 365 * 86400
        if paid:
            data = json.loads(body)
            key_value = (options.get("headers") or {}).get("apiKey")
            if key_value and len(key_value) >= 8 and key_value.encode() in body:
                raise ValueError("供应商回执包含认证内容，已丢弃")
            if data.get("code") != 0 or not isinstance(data.get("data"), list):
                ttl = 300
        elif path.lower().endswith(".pdf") and not body.startswith(b"%PDF-"):
            ttl = 300
        elif b"<title" in body[:1024].lower() and original:
            ttl = 600
        entry.update(status="obtained", received_at=received)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR REPLACE INTO fetch VALUES (?,?,?,?,?,?)",
                       (key, received, time.time() + ttl, response.status_code, media, body))
        return httpx.Response(response.status_code, content=body, request=request,
                              headers={"content-type": media}, extensions={"received_at": received})
