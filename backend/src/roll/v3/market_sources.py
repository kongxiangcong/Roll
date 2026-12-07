"""Fuyao raw daily observations and sync into the versioned market store."""

from contextlib import nullcontext
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import os

import httpx

from roll.config import load_runtime_environment
from roll.market.calendar import SSE_HISTORICAL_HOLIDAYS, extended_sessions, is_session, latest_session
from roll.v3.storage import database
from roll.v3.market import (
    RECONSTRUCTED_RESEARCH, SHANGHAI, append_observations, available_dates,
    freeze_snapshot, read_snapshot, stock_turnover_applies,
)


FUYAO = 'https://fuyao.aicubes.cn'
TENCENT_KLINE = 'https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get'
INDUSTRY_PROXY = '512400.SH'
ACTION_PATH = '/api/a-share/corporate-actions/adjustment-factors'
OHLC = ('open', 'high', 'low', 'close')
DEFAULT_SYMBOLS = ('600362.SH', '000300.SH')
PRICE_SERIES = ('daily_bar', 'daily_open')


def _get(client, token, path, symbol, params):
    response = client.get(FUYAO + path, params={'thscode': symbol, **params},
                          headers={'X-api-key': token}, follow_redirects=False, timeout=20)
    response.raise_for_status()
    return fuyao_data(response.content, path, symbol)


def fuyao_data(content, path, symbol):
    body = json.loads(content, parse_float=Decimal)
    # For this event endpoint, 3002 reports that the requested window has no events.
    if path == ACTION_PATH and body['code'] == 3002:
        return {'item': []}
    if body['code'] != 0:
        raise ValueError(f"扶摇业务码 {body['code']}")
    data = body['data']
    if not isinstance(data, dict) or not isinstance(data.get('item'), list):
        raise ValueError('扶摇响应缺少记录列表')
    if data.get('thscode', symbol) != symbol:
        raise ValueError('扶摇返回的证券代码不符')
    return data


def _local_time(day, at):
    return datetime.combine(day, at, SHANGHAI)


def _millis(day, at):
    return int(_local_time(day, at).timestamp() * 1000)


def _day(millis):
    return datetime.fromtimestamp(int(millis) / 1000, SHANGHAI).date()


def _number(value):
    return format(Decimal(str(value)), 'f') if value is not None else None


def _previous_session(day, extension):
    day -= timedelta(days=1)
    while day.year >= min(SSE_HISTORICAL_HOLIDAYS):
        if is_session(day, extension):
            return day
        day -= timedelta(days=1)
    return None


def _ranges(start, end, available, extension):
    cursor = start
    while cursor <= end:
        right = min(end, date(cursor.year, 12, 31))
        days = [cursor + timedelta(days=offset) for offset in range((right - cursor).days + 1)]
        missing = [day for day in days if is_session(day, extension) and str(day) not in available]
        if missing:
            yield missing[0], missing[-1]
        cursor = right + timedelta(days=1)


def _observed_row(symbol, day, path, received_at, *, series, at, unit, payload,
                  reconstruction_only=False, quality='usable', source='fuyao'):
    return {
        'series': series, 'symbol': symbol, 'trade_date': str(day), 'source': source,
        'source_ref': FUYAO + path if source == 'fuyao' else path, 'received_at': received_at,
        'assumed_available_at': _local_time(day, at), 'availability_assumption':
            f'Shanghai {at:%H:%M} reconstruction from {source} historical observations',
        'unit': unit, 'payload': payload, 'reconstruction_only': reconstruction_only, 'quality': quality,
    }


def _received():
    return datetime.now(timezone.utc)


def _factors(client, token, symbol, start, end, clock=_received):
    data = _get(client, token, ACTION_PATH, symbol, {'from': str(start), 'to': str(end)})
    received = clock()
    result = {}
    for item in data['item']:
        day = _day(item['ex_date_ms'])
        if not start <= day <= end:
            continue
        if item['ticker'] != symbol.split('.')[0] or day in result:
            raise ValueError('扶摇除权事件日期或证券代码冲突')
        cash = Decimal(item['dividend_per_share'])
        bonus = Decimal(item['per_share_bonus'])
        rights = Decimal(item.get('allotment_ratio') or 0)
        price = Decimal(item['allotment_price']) if rights else Decimal(0)
        multiplier = Decimal(1) / (1 + bonus + rights)
        offset = (rights * price - cash) * multiplier
        result[day] = _observed_row(
            symbol, day, ACTION_PATH, received, series='adjustment_factor', at=time(9, 30),
            unit={'offset': 'CNY/share', 'dividend_per_share': 'CNY/share'},
            payload={
                'multiplier': str(multiplier), 'offset': str(offset),
                'dividend_per_share': str(cash), 'bonus_per_share': str(bonus),
                'rights_per_share': str(rights), 'rights_price': str(price),
            },
        )
    return result


def _basis(prior_close, factor, factors_known):
    if prior_close is None or not factors_known:
        return None, None
    if factor is None:
        return prior_close, 'prior_close_no_adjustment_factor'
    payload = factor['payload']
    adjusted = Decimal(prior_close) * Decimal(payload['multiplier']) + Decimal(payload['offset'])
    price = adjusted.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return str(price), 'fuyao_adjustment_factor'


def _bars(client, token, symbol, start, end, *, index, factors, extension, clock=_received):
    lookback = _previous_session(start, extension) or start
    path = '/api/a-share-index/prices/historical' if index else '/api/a-share/prices/historical'
    params = {'start': _millis(lookback, time.min), 'end': _millis(end, time.max), 'interval': '1d'}
    if not index:
        params['adjust'] = 'none'
    data = _get(client, token, path, symbol, params)
    received = clock()
    if data.get('adjust', params.get('adjust')) != params.get('adjust') or data.get('interval', '1d') != '1d':
        raise ValueError('扶摇日线口径不符')
    rows = {}
    for item in data['item']:
        day = _day(item['date_ms'])
        if not lookback <= day <= end or not is_session(day, extension):
            continue
        if day in rows:
            raise ValueError(f'扶摇返回重复行情日期 {day}')
        rows[day] = item

    unit = {'price': 'index_point' if index else 'CNY/share', 'volume': 'share', 'amount': 'CNY'}
    for day, item in sorted(rows.items()):
        if day < start:
            continue
        prices = {key: _number(item.get(key + '_price')) for key in OHLC}
        previous = rows.get(_previous_session(day, extension), {})
        prior = _number(previous.get('close_price'))
        pre_close, pre_close_basis = _basis(prior, (factors or {}).get(day), index or factors is not None)
        status = item.get('trading_status')
        if status not in ('suspended', 'unknown'):
            status = 'trading' if prices['open'] is not None and Decimal(prices['open']) > 0 else 'unknown'
        open_payload = {'open': prices['open'], 'prior_close': prior, 'pre_close': pre_close,
                        'pre_close_basis': pre_close_basis, 'trading_status': status}
        quality = 'usable' if all(value is not None and Decimal(value) > 0 for value in prices.values()) else 'anomalous'
        yield _observed_row(
            symbol, day, path, received, series='daily_bar', at=time(15, 5), unit=unit, quality=quality,
            payload={**open_payload, **prices, 'volume': _number(item.get('volume')),
                     'amount': _number(item.get('turnover'))},
        )
        # Daily history provides a reconstructed opening print, with only information
        # independent of the rest of that day's bar.
        yield _observed_row(
            symbol, day, path, received, series='daily_open', at=time(9, 30),
            unit={'price': unit['price']}, payload=open_payload, reconstruction_only=True,
            quality='usable' if status == 'trading' else 'anomalous',
        )


def _tencent_bars(client, symbol, start, end, extension, clock=_received):
    is_proxy = symbol == INDUSTRY_PROXY
    price_unit = 'CNY/share' if is_proxy else 'index_point'
    lookback = _previous_session(start, extension) or start
    ticker = symbol.split('.')[1].lower() + symbol.split('.')[0]
    adjustment = '' if is_proxy else 'qfq'
    response = client.get(
        TENCENT_KLINE,
        params={'param': f'{ticker},day,{lookback},{end},640,{adjustment}'},
        timeout=20,
    )
    response.raise_for_status()
    received = clock()
    data = response.json()['data'][ticker]['day']
    previous = None
    for item in data:
        day, opening, close, high, low, hands = item[:6]
        day = date.fromisoformat(day)
        if not lookback <= day <= end or not is_session(day, extension):
            continue
        if start <= day:
            open_payload = {'open': opening, 'prior_close': previous, 'pre_close': previous,
                            'pre_close_basis': 'prior_raw_close', 'trading_status': 'trading'}
            # The index endpoint reports board lots and ten-thousands of yuan.
            bar = {**open_payload, 'close': close, 'high': high, 'low': low,
                   'volume': _number(int(Decimal(hands) * 100)),
                   'amount': _number(int(Decimal(item[8]) * 10_000))}
            yield _observed_row(
                symbol, day, TENCENT_KLINE, received, source='tencent', series='daily_bar',
                at=time(15, 5), unit={'price': price_unit, 'volume': 'share', 'amount': 'CNY'},
                payload=bar,
            )
            if not is_proxy:
                yield _observed_row(
                    symbol, day, TENCENT_KLINE, received, source='tencent', series='daily_open',
                    at=time(9, 30), unit={'price': price_unit}, payload=open_payload,
                    reconstruction_only=True,
                )
        previous = close


TURNOVER_URL = 'https://push2his.eastmoney.com/api/qt/stock/kline/get'


def turnover_observations(body, symbol, days, received):
    data = body.get('data')
    if body.get('rc') != 0 or not data or data.get('market') != int(symbol.endswith('.SH')) or data.get('code') != symbol.split('.')[0]:
        raise ValueError('东方财富换手率响应与标的不符')
    seen = set()
    for line in data['klines']:
        day, *values = line.split(',')
        if day not in days:
            continue
        if day in seen or len(values) != 10:
            raise ValueError('东方财富日线字段或日期重复')
        seen.add(day)
        if values[-1] in ('', '-'):
            continue
        rate = Decimal(values[-1])
        if not rate.is_finite() or rate < 0:
            raise ValueError('换手率无效')
        yield dict(series='stock:turnover_rate', symbol=symbol, trade_date=day, source='eastmoney',
                   source_ref=f'{TURNOVER_URL}#secid={data["market"]}.{data["code"]}&date={day}&field=f61',
                   unit={'turnover_rate': '%'}, payload={'turnover_rate': str(rate)}, received_at=received)


def fetch_turnover(client, symbol, dates, clock=_received):
    market = 1 if symbol.endswith('.SH') else 0
    response = client.get(TURNOVER_URL, params={'secid': f'{market}.{symbol.split(".")[0]}',
        'klt': 101, 'fqt': 0, 'beg': min(dates).replace('-', ''), 'end': max(dates).replace('-', ''),
        'fields1': 'f1,f2,f3,f4,f5,f6', 'fields2': 'f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61'}, timeout=20)
    response.raise_for_status()
    return list(turnover_observations(response.json(), symbol, dates, clock()))


def sync_turnover(data_dir, symbol, start, end, client, refresh=False):
    with database(data_dir) as db:
        dates = {r[0] for r in db.execute(
            "SELECT DISTINCT trade_date FROM observation WHERE series='daily_bar' AND symbol=? AND trade_date BETWEEN ? AND ?",
            (symbol, str(start), str(end)))}
        if not refresh:
            dates.difference_update(r[0] for r in db.execute(
                "SELECT trade_date FROM observation WHERE series='stock:turnover_rate' AND symbol=? AND source='eastmoney'",
                (symbol,)))
    if not dates:
        return 0, []
    rows = fetch_turnover(client, symbol, dates)
    return append_observations(data_dir, rows)['appended'], sorted(dates - {r['trade_date'] for r in rows})


def _failure_code(error):
    return f'HTTP {error.response.status_code}' if isinstance(error, httpx.HTTPStatusError) else type(error).__name__


def sync_daily_market(data_dir, *, symbols=DEFAULT_SYMBOLS, start='2020-01-02', end=None,
                      indices=(), refresh=False, warmup=0, client=None, transport=None):
    now = datetime.now(SHANGHAI)
    last = now.date() if now.time() >= time(15, 5) else now.date() - timedelta(days=1)
    with database(data_dir) as db:
        last, _ = latest_session(db, last)
        extension = extended_sessions(db)
    start, end = date.fromisoformat(start), date.fromisoformat(end) if end else last
    if start > end or end > last:
        raise ValueError('请选择已收盘的行情区间')

    symbols = tuple(dict.fromkeys(symbol.upper() for symbol in symbols))
    index_symbols = {'000300.SH', '000852.SH', *(symbol.upper() for symbol in indices)}
    scope = []
    for symbol in symbols:
        series = ('daily_bar',) if symbol == INDUSTRY_PROXY else PRICE_SERIES
        if symbol != INDUSTRY_PROXY and symbol not in index_symbols and not symbol.endswith('.TI'):
            series = (*series, 'adjustment_factor')
        scope.extend(dict(series=item, symbol=symbol, start=str(start), end=str(end)) for item in series)
    failures = []
    fallbacks = []
    operations = []
    for symbol in symbols:
        available = set() if refresh else available_dates(
            data_dir, series='daily_bar', symbol=symbol, start=str(start), end=str(end), as_of=now,
        )
        operations.extend((symbol, left, right) for left, right in _ranges(start, end, available, extension))

    appended = 0
    if operations or any(stock_turnover_applies(symbol) for symbol in symbols):
        stopped = {}
        token = None
        if any(symbol != INDUSTRY_PROXY for symbol, _, _ in operations):
            load_runtime_environment()
            token = os.environ.get('FUYAO_API_KEY')
            if not token:
                raise ValueError('FUYAO_API_KEY 未配置')
        options = {'transport': transport} if transport is not None else {}
        with (nullcontext(client) if client is not None else httpx.Client(**options)) as client:
            for symbol, left, right in operations:
                index = symbol in index_symbols or symbol.endswith('.TI')
                window = {'symbol': symbol, 'start': str(left), 'end': str(right)}
                source = 'tencent' if symbol == INDUSTRY_PROXY else 'fuyao'
                if source in stopped:
                    failures.append({**window, 'series': 'daily_bar', 'source': source, 'error': stopped[source]})
                    continue
                if symbol == INDUSTRY_PROXY:
                    try:
                        rows = list(_tencent_bars(client, symbol, left, right, extension))
                        appended += append_observations(data_dir, rows)['appended']
                    except (ValueError, KeyError, IndexError, httpx.HTTPError) as error:
                        stopped[source] = _failure_code(error)
                        failures.append({**window, 'series': 'daily_bar', 'source': source, 'error': stopped[source]})
                    continue
                factors = None
                if not index:
                    try:
                        factors = _factors(client, token, symbol, left, right)
                        appended += append_observations(data_dir, factors.values())['appended']
                    except (ValueError, KeyError, TypeError, InvalidOperation, httpx.HTTPError) as error:
                        stopped[source] = _failure_code(error)
                        failures.append({**window, 'series': 'adjustment_factor', 'source': source, 'error': stopped[source]})
                        continue
                try:
                    rows = list(_bars(client, token, symbol, left, right, index=index, factors=factors, extension=extension))
                    appended += append_observations(data_dir, rows)['appended']
                except (ValueError, KeyError, TypeError, InvalidOperation, httpx.HTTPError) as error:
                    stopped[source] = _failure_code(error)
                    if symbol != '000300.SH' or isinstance(error, httpx.HTTPError):
                        failures.append({**window, 'series': 'daily_bar', 'source': source, 'error': stopped[source]})
                        continue
                    rows = []
                    fallbacks.append({**window, 'source': 'tencent', 'fuyao_error': stopped[source]})
                if symbol == '000300.SH' and 'tencent' not in stopped:
                    seen = {row['trade_date'] for row in rows if row['series'] == 'daily_bar'}
                    for gap_start, gap_end in _ranges(left, right, seen, extension):
                        try:
                            rows = list(_tencent_bars(client, symbol, gap_start, gap_end, extension))
                            appended += append_observations(data_dir, rows)['appended']
                        except (ValueError, KeyError, IndexError, httpx.HTTPError) as error:
                            failures.append({**window, 'series': 'daily_bar', 'source': 'tencent',
                                             'error': str(error)})

            for symbol in symbols:
                if symbol in index_symbols or not stock_turnover_applies(symbol):
                    continue
                try:
                    added, missing = sync_turnover(data_dir, symbol, start, end, client, refresh)
                    appended += added
                    if missing:
                        failures.append(dict(symbol=symbol, series='stock:turnover_rate', source='eastmoney', missing_dates=missing))
                except (ValueError, KeyError, TypeError, InvalidOperation, httpx.HTTPError) as error:
                    failures.append(dict(symbol=symbol, series='stock:turnover_rate', source='eastmoney', error=_failure_code(error)))


    snapshot = freeze_snapshot(data_dir, as_of=datetime.now(timezone.utc),
                               use_mode=RECONSTRUCTED_RESEARCH, scope=scope)
    report = read_snapshot(data_dir, snapshot['snapshot_id'], warmup=warmup)
    return {'snapshot': snapshot, 'appended': appended, 'failures': failures,
            'fallbacks': fallbacks, 'coverage': report['coverage']}
