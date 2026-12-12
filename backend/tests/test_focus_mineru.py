"""Exercise the real optional Focus parser against a loopback protocol fixture."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
from threading import Thread
import time
from types import SimpleNamespace
from zipfile import ZipFile

import httpx
from pypdf import PdfWriter
import pytest

from roll.v3.mineru_evidence import parse_public_pdf


ROOT = Path(__file__).resolve().parents[3] / "focus"


def test_off_or_untrusted_pdf_never_starts_parser(tmp_path, monkeypatch):
    client = SimpleNamespace(path=tmp_path / "cache", receipts=[], allow_mineru=True)
    response = httpx.Response(200, request=httpx.Request("GET", "https://unknown.invalid/x.pdf"), content=b"%PDF-")
    for mode in ("off", "auto"):
        monkeypatch.setenv("ROLL_ENV", "isolated")
        monkeypatch.setenv("ROLL_MINERU_MODE", mode)
        assert parse_public_pdf(client, response, time.monotonic() + 5) is None
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(not (ROOT / ".agents/core/mineru_selector.py").is_file(), reason="Focus not installed")
def test_focus_local_parser_handoff_page_identity_and_cache(tmp_path, monkeypatch):
    source, archive = BytesIO(), BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.write(source)
    evidence = dict(pages=[dict(page_idx=0, blocks=[dict(content="订单及毛利率")])],
        metadata=dict(producer=dict(name="mineru", version="4.2.3")), is_full_document=True,
        extensions=dict(mineru=dict(tier="standard")))
    with ZipFile(archive, "w") as bundle:
        bundle.writestr("markdown.md", "# Fixture\n\n订单及毛利率\n")
        for name in ("middle_json.json", "structured_content.json"):
            bundle.writestr(name, json.dumps(evidence))
    calls = []

    class Local(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path
            calls.append(path)
            body = self.rfile.read(int(self.headers.get("content-length", "0")))
            if path == "/v1/health":
                data = dict(status="ok", version="4.2.3", features=dict(sources=["upload"], task_output_formats=["default"]))
            elif path == "/v1/tiers":
                data = dict(data=[dict(id="standard")])
            elif path == "/v1/tasks":
                data = dict(task_id="job1", files=[dict(file_id="file1")])
            elif path == "/v1/tasks/job1":
                upload = path + "/uploads/file1"
                done = upload in calls
                status = "completed" if done else "waiting-file"
                file = dict(file_id="file1", status=status)
                if done:
                    file.update(parse=dict(parser_version="4.2.3", tier="standard"), result_url="/v1/files/file1/content")
                else:
                    file.update(upload=dict(url=upload))
                data = dict(task_id="job1", output_formats=["default"], status=status, files=[file])
            elif path == "/v1/tasks/job1/uploads/file1":
                assert body == source.getvalue()
                data = dict(task_id="job1", file_id="file1", status="pending")
            else:
                assert path == "/v1/files/file1/content"
                data = archive.getvalue()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(data if isinstance(data, bytes) else json.dumps(data).encode())

        do_PUT = do_POST = do_GET

    server = ThreadingHTTPServer(("127.0.0.1", 0), Local)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("ROLL_FOCUS_ROOT", str(ROOT))
    monkeypatch.setenv("ROLL_ENV", "isolated")
    monkeypatch.setenv("ROLL_MINERU_MODE", "local-mineru")
    monkeypatch.setenv("FOCUS_MINERU_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.delenv("MINERU_API_TOKEN", raising=False)
    client = SimpleNamespace(path=tmp_path / "cache", receipts=[], allow_mineru=True)
    response = httpx.Response(200, request=httpx.Request("GET", "https://static.cninfo.com.cn/fixture.pdf"),
                              content=source.getvalue())
    try:
        original = parse_public_pdf(client, response, time.monotonic() + 12)
        assert original and original["provider"] == "local-mineru", client.receipts
        assert original["pages"] == {"1": "订单及毛利率"}
        assert parse_public_pdf(client, response, time.monotonic() + 12) == original
        assert calls.count("/v1/tasks") == calls.count("/v1/tasks/job1/uploads/file1") == 1
        assert client.receipts[-1]["status"] == "cached"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
