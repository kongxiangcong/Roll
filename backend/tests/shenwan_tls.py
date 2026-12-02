"""Route the publisher to a loopback server. TLS and HTTP use their normal stacks."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import ssl
from threading import Thread

CERTS = Path(__file__).parent / "fixtures" / "shenwan"
HOST = "www.swsresearch.com"


@contextmanager
def offline_publisher(monkeypatch, tmp_path, certificate="valid", fault=None, hosts=(HOST,)):
    config = tmp_path / ".env"
    config.touch()
    monkeypatch.setenv("ROLL_ENV_FILE", str(config))
    monkeypatch.setenv("ROLL_SHENWAN_CA_FILE", "")
    monkeypatch.delenv("ROLL_SHENWAN_CA_FILE")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(CERTS / f"{certificate}.pem", CERTS / "server-key.pem")
    paths = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            if "/current/" in self.path:
                rows = [dict(swindexcode="801055", swindexname="工业金属")]
            elif "/component_stocks/" in self.path:
                rows = [dict(stockcode="600362", stockname="江西铜业", beginningdate="2024-01-02")]
            else:
                rows = None
            data = dict(count=len(rows), results=rows) if rows is not None else [
                dict(swindexcode="801055", bargaindate="2026-11-27", closeindex="123")]
            body = json.dumps(dict(code=200, data=data)).encode()
            self.send_response(503 if fault == "http" else 200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    dial = socket.create_connection
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()

        def connect(address, *args, **kwargs):
            if address[0] not in hosts or fault == "dns":
                raise socket.gaierror(socket.EAI_NONAME, "offline DNS")
            if fault == "timeout":
                raise TimeoutError("offline timeout")
            return dial(server.server_address, *args, **kwargs)

        monkeypatch.setattr(socket, "create_connection", connect)
        monkeypatch.setenv("NO_PROXY", "*")
        monkeypatch.setenv("ROLL_ENV", "production")
        monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
        try:
            yield paths
        finally:
            server.shutdown()
            worker.join()
