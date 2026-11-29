"""Serve the application's own pages and HTTP requests to Chromium via TestClient."""
from contextlib import contextmanager
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright


@contextmanager
def workbench_browser(app):
    with TestClient(app) as client, sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page()
            def serve(route):
                req = route.request
                url = urlsplit(req.url)
                response = client.request(req.method, url.path + ("?" + url.query if url.query else ""),
                                          content=req.post_data, headers={"content-type": "application/json"})
                route.fulfill(status=response.status_code, body=response.content,
                              content_type=response.headers["content-type"])
            page.route("http://roll.test/**", serve)
            yield page, client
        finally:
            browser.close()
