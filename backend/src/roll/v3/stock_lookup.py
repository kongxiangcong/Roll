"""Read-only workbench search. Only an explicit name search can refresh CNINFO."""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from unicodedata import normalize

import httpx

from roll.v3.public_disclosure import SECURITIES
from roll.v3.public_fetch import PublicFetch
from roll.v3.research_changes import digest
from roll.v3.storage import instant
from roll.v3.watchlist import KNOWN_NAMES


def _market(code):
    if code.startswith(("60", "688")):
        return "SH"
    if code.startswith(("00", "30")):
        return "SZ"
    if code.startswith(("43", "83", "87", "88", "92")):
        return "BJ"


def _rows(path, sql, params=()):
    # The normal watchlist API initializes an empty database. A lookup must not.
    if not path.is_file():
        return []
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.15)) as db:
            return db.execute(sql, params).fetchall()
    except sqlite3.Error:
        return []


def _directory(body):
    try:
        rows = json.loads(body)["stockList"]
    except (TypeError, ValueError, KeyError):
        return
    if not isinstance(rows, list):
        return
    for row in rows:
        if not isinstance(row, dict) or row.get("category") != "A股":
            continue
        code = row.get("code")
        if isinstance(code, str) and re.fullmatch("[0-9]{6}", code) and (market := _market(code)):
            yield f"{code}.{market}", row.get("zwjc")


def _refresh(directory, transport):
    # The request has no user input, symbol, position, or API key.
    if transport is None and os.environ.get("ROLL_ENV") == "test":
        return b""
    try:
        with httpx.Client(transport=transport, timeout=2, follow_redirects=False) as http:
            reader = PublicFetch(directory, http, instant, deadline=time.monotonic() + 2)
            return reader.get(SECURITIES).content
    except (httpx.HTTPError, OSError, ValueError, sqlite3.Error):
        return b""


def _fold(text):
    return "".join(normalize("NFKC", text).upper().split())


def lookup_stocks(data_dir, query, *, transport=None):
    """Return up to eight choices. Unknown codes always require confirmation."""
    term = _fold(query) if len(query) <= 40 else ""
    code_match = re.fullmatch(r"([0-9]{6})(?:\.(SH|SZ|BJ))?", term)
    target = None
    if code_match:
        code, suffix = code_match.groups()
        market = _market(code)
        if not suffix and not market:
            return {"items": []}
        target = f"{code}.{suffix or market}"
    elif not (re.search("[一-鿿]", term) and re.fullmatch(r"[一-鿿A-Z0-9*·-]{1,20}", term)):
        return {"items": []}

    directory = Path(data_dir).expanduser()
    main = directory / "roll-v3.sqlite3"
    choices = {}

    def include(rows):
        for symbol, name in rows:
            if not isinstance(name, str) or not isinstance(symbol, str) or not name.strip() or name == symbol:
                continue
            if target:
                if symbol != target:
                    continue
            else:
                market = _market(symbol[:6])
                if (not market or not re.fullmatch("[0-9]{6}", symbol[:6])
                        or symbol != f"{symbol[:6]}.{market}" or term not in _fold(name)):
                    continue
            choices.setdefault(symbol, name.strip())

    include(_rows(main, "SELECT symbol,name FROM watchlist_item ORDER BY sort_order, symbol"))
    include(KNOWN_NAMES.items())
    if target and not choices and market and suffix and suffix != market:
        return {"items": []}
    if not target or not choices:
        # PublicFetch caches the same stockList for announcement retrieval.
        cached = _rows(directory / "public-research-cache.sqlite3",
                       "SELECT body FROM fetch WHERE key=? AND status=200",
                       (digest(["GET", SECURITIES, {}, ""]),))
        if cached:
            include(_directory(cached[0][0]))
    if not target or not choices:
        include(_rows(main, """
            SELECT symbol,json_extract(payload,'$.member_name') FROM observation
            WHERE seq IN (SELECT max(seq) FROM observation
                          WHERE series='industry_membership' AND withdrawn=0 AND json_valid(payload)
                            AND json_extract(payload,'$.member_name') IS NOT NULL
                          GROUP BY symbol)
            ORDER BY symbol
        """))
    if target and not choices:
        return {"items": [dict(symbol=target, name=target, unverified=True)]}
    if not choices:
        include(_directory(_refresh(directory, transport)))
    # A complete name beats a substring. Ties preserve the local source priority.
    order = sorted(choices, key=lambda symbol: _fold(choices[symbol]) != term)
    return {"items": [dict(symbol=s, name=choices[s]) for s in order[:8]]}
