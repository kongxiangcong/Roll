"""Turn a search lead into a reproducible excerpt only upon independent retrieval."""
from hashlib import sha256
from html.parser import HTMLParser
import re
import time
from urllib.parse import urlsplit

import httpx

from roll.v3.storage import timestamp

# The Codex search tool can discover other sites. Roll's own HTTP client only
# retrieves public documents from known publisher domains, never arbitrary URLs.
PUBLISHERS = ("gov.cn", "sse.com.cn", "szse.cn", "cninfo.com.cn", "bse.cn", "hkexnews.hk",
              "hkex.com.hk", "stats.gov.cn", "pbc.gov.cn", "cansi.org.cn", "cssc.net.cn",
              "csrc.gov.cn", "sse.net.cn", "imf.org", "worldbank.org", "unctad.org",
              "oecd.org", "imo.org", "iea.org", "shfe.com.cn", "lme.com",
              "news.cn", "xinhuanet.com", "people.com.cn", "ce.cn", "cctv.com")


class Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ignore = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "template"):
            self.ignore += 1

    def handle_endtag(self, tag):
        if self.ignore and tag in ("script", "style", "noscript", "template"):
            self.ignore -= 1

    def handle_data(self, data):
        if not self.ignore:
            self.parts.append(data)


def safe_url(value):
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.port not in (None, 443) or "\\" in value or any(c.isspace() for c in value)
                or not re.fullmatch("[A-Za-z0-9.-]+", parsed.hostname)
                or httpx.URL(value).host != parsed.hostname):
            return None
        return parsed.hostname
    except (ValueError, httpx.InvalidURL):
        return None


def _read(client, url, phrase, deadline):
    if len(re.sub(r"\s", "", phrase)) < 8:
        return None
    with client.stream("GET", url, headers={"Accept": "text/html,text/plain", "Accept-Encoding": "identity"}) as page:
        if page.status_code != 200 or page.headers.get("content-type", "").split(";")[0] not in (
                "text/html", "text/plain", "application/xhtml+xml"):
            return None
        raw = bytearray()
        for part in page.iter_bytes():
            if len(raw) + len(part) > 2_000_000 or time.monotonic() > deadline:
                return None
            raw.extend(part)
        encoding = page.charset_encoding or ("gb18030" if b"gb" in bytes(raw[:1024]).lower() and
                                              re.search(b"charset=[\"']?gb", bytes(raw[:1024]).lower()) else "utf-8")
        parser = Text()
        parser.feed(raw.decode(encoding))
        parser.close()
        text = re.sub(r"\s+", " ", " ".join(parser.parts))
        match = re.search(r"\s*".join(map(re.escape, re.sub(r"\s", "", phrase))), text)
        if not match:
            return None
        return text[max(0, match.start()-450):match.end()+450], sha256(raw).hexdigest()


def corroborate(leads, clock, transport=None):
    checked, materials, seen = [], [], set()
    deadline = time.monotonic() + 15
    with httpx.Client(timeout=5, follow_redirects=False, transport=transport) as client:
        for lead in leads[:3]:
            url = lead["url"]
            host = safe_url(url)
            if not host or url in seen:
                continue
            seen.add(url)
            item = dict(url=url, title=lead["title"], status="unverified")
            checked.append(item)
            if not any(host == h or host.endswith("." + h) for h in PUBLISHERS) or time.monotonic() >= deadline:
                continue
            try:
                excerpt = _read(client, url, lead["excerpt"], deadline)
            except (httpx.HTTPError, ValueError, OSError, LookupError, AssertionError):
                continue
            if not excerpt:
                continue
            text, original = excerpt
            now = timestamp(clock())
            fingerprint = sha256(text.encode()).hexdigest()
            key = "web-" + sha256((url + fingerprint).encode()).hexdigest()[:20]
            item.update(status="verified", evidence_id=key)
            materials.append(dict(id=key, source=host, title=host + " · 网页原文", locator=url, url=url,
                classification="external", content=text, sha256=fingerprint, original_sha256=original,
                received_at=now, available_at=now, sections=[dict(kind="excerpt", title=host,
                    locator=url, markdown=text, start=0, end=len(text))]))
    return checked, materials

