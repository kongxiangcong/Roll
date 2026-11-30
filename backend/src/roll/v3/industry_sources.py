"""Normalize the publisher's industrial-metals index and membership captures."""

from contextlib import nullcontext
from datetime import datetime, time
import json
import os
import socket
import ssl
from urllib.parse import urlencode

import httpx

from roll.config import load_runtime_environment
from roll.v3.market import SHANGHAI


STOCK = '600362.SH'
INDUSTRIAL_METALS = '801055.SI'
SHENWAN = 'https://www.swsresearch.com/institute-sw/api/index_publish'
CLASSIFICATION = '申万行业分类（2021版）'
CLASSIFICATION_REF = 'https://wxweb.swsresearch.com/swsreport/2021_08/328340.pdf'
METALS_ETF = {
    'symbol': '512400.SH',
    'name': '南方中证申万有色金属ETF',
    'tracked_index': '中证申万有色金属指数',
    'source_ref': 'https://www.sse.com.cn/assortment/fund/list/etfinfo/basic/index.shtml?FUNDID=512400',
}
MEMBERSHIP_FIELDS = (
    'index_symbol', 'index_name', 'classification', 'classification_ref',
    'effective_start', 'effective_end', 'member_name', 'membership_basis',
)


class ShenwanCAError(ValueError):
    """The configured publisher CA file could not be loaded."""


def shenwan_verification(ca_file=None):
    path = ca_file or os.environ.get("ROLL_SHENWAN_CA_FILE")
    if not path:
        return True
    try:
        return ssl.create_default_context(cafile=path)
    except OSError as error:
        raise ShenwanCAError("ROLL_SHENWAN_CA_FILE 文件不可读或不是有效的 CA PEM") from error


class _ShenwanTransport(httpx.BaseTransport):
    """Load the CA only when a request actually needs the official publisher."""
    def __init__(self):
        self.transport = None

    def handle_request(self, request):
        if self.transport is None:
            self.transport = httpx.HTTPTransport(verify=shenwan_verification())
        return self.transport.handle_request(request)

    def close(self):
        if self.transport:
            self.transport.close()


def shenwan_mounts(transport=None):
    load_runtime_environment()
    if transport is None and os.environ.get("ROLL_SHENWAN_CA_FILE"):
        return {"https://www.swsresearch.com": _ShenwanTransport()}
    return {}


def shenwan_failure(error):
    if isinstance(error, ShenwanCAError):
        return str(error)
    if isinstance(error, httpx.TimeoutException):
        return f"请求超时（{type(error).__name__}）"
    cause = error
    while cause:
        if isinstance(cause, socket.gaierror):
            return "DNS 域名解析失败"
        if isinstance(cause, ssl.SSLCertVerificationError):
            code = getattr(cause, "verify_code", None)
            if code in (2, 20, 21):
                guidance = "签发链不完整，请从可信渠道取得含所需中间 CA 的 PEM 文件，配置 ROLL_SHENWAN_CA_FILE 后重试"
                if not os.environ.get("TUSHARE_TOKEN"):
                    guidance += "；也可配置 TUSHARE_TOKEN 获取历史行业归属"
                return guidance
            if code == 10:
                return "证书已过期"
            if code == 62:
                return "证书主机名不匹配"
            return f"证书校验失败（OpenSSL 错误码 {code}）" if code else "证书校验失败"
        cause = cause.__cause__ or cause.__context__
    return None


def fetch_shenwan(ca_file=None, *, client=None, index_code="801055"):
    """Fetch the publisher's separate quote and membership datasets."""
    verification = shenwan_verification(ca_file)
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                             "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/114.0.0.0 Safari/537.36"}
    with (nullcontext(client) if client is not None else httpx.Client(headers=headers, verify=verification, timeout=20)) as client:
        def capture(route, **params):
            response = client.get(f"{SHENWAN}/{route}/", params={"swindexcode": index_code, **params})
            response.raise_for_status()
            return {"received_at": datetime.now(SHANGHAI).isoformat(),
                    "data": json.loads(response.content, parse_float=str)}

        return capture("trend", period="DAY"), capture("details/component_stocks", page=1, page_size=10000)


def _public_data(capture):
    response = capture['data']
    if str(response['code']) != '200':
        raise ValueError(f"申万指数接口业务码 {response['code']}")
    return response['data']


def shenwan_observations(trend_capture, members_capture, *, start, end):
    """Produce observations for published 801055 trends and the 600362 membership evidence."""
    index_code = INDUSTRIAL_METALS.split('.')[0]
    trend_ref = f"{SHENWAN}/trend/?" + urlencode({'swindexcode': index_code, 'period': 'DAY'})
    bar_fields = {'open': 'openindex', 'high': 'maxindex', 'low': 'minindex', 'close': 'closeindex',
                  'volume': 'bargainamount', 'amount': 'bargainsum'}
    for item in _public_data(trend_capture):
        day = item['bargaindate']
        if item['swindexcode'] != index_code:
            raise ValueError('申万历史行情中的指数代码应为 801055')
        if start <= day <= end:
            yield {
                'series': 'daily_bar', 'symbol': INDUSTRIAL_METALS, 'trade_date': day,
                'source': 'shenwan', 'source_ref': trend_ref, 'received_at': trend_capture['received_at'],
                'assumed_available_at': datetime.combine(datetime.fromisoformat(day).date(), time(15, 5), SHANGHAI),
                'availability_assumption': '申万历史日线按所属交易日 15:05 完成重建',
                'unit': {'price': 'index_point', 'volume': 'Shenwan bargainamount',
                         'amount': 'Shenwan bargainsum'},
                'payload': {key: item[field] for key, field in bar_fields.items()},
            }

    members_ref = f"{SHENWAN}/details/component_stocks/?" + urlencode(
        {'swindexcode': index_code, 'page': 1, 'page_size': 10000})
    received_at = members_capture['received_at']
    observed_through = datetime.fromisoformat(received_at).astimezone(SHANGHAI).date().isoformat()
    for member in _public_data(members_capture)['results']:
        if member['stockcode'] != STOCK.split('.')[0]:
            continue
        effective_start = datetime.fromisoformat(member['beginningdate']).date().isoformat()
        yield {
            'series': 'industry_membership', 'symbol': STOCK, 'trade_date': effective_start,
            'source': 'shenwan', 'source_ref': members_ref, 'received_at': received_at,
            'payload': {
                'index_symbol': INDUSTRIAL_METALS, 'index_name': '工业金属',
                'classification': CLASSIFICATION, 'classification_ref': CLASSIFICATION_REF,
                'effective_start': effective_start, 'effective_end': observed_through,
                'member_name': member['stockname'],
                'membership_basis': '申万工业金属现行成分表所列纳入日期，连续归属重建截至成分表采集日',
            },
        }
