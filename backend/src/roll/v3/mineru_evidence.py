"""Use FOCUS's actual PDF parser in an isolated interpreter, never its workspace."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def _write(path, value):
    temporary = path.with_suffix(".part")
    temporary.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def _worker(core, mode, seconds):
    # The validated candidate and all parser checkpoints live under Roll.
    sys.path.insert(0, core)
    from core.mineru_selector import AutoMinerUParser
    from core.pdf_layout import _archive_geometry, _text
    from pypdf import PdfReader

    source = Path("source.pdf").resolve()
    count = len(PdfReader(source).pages)
    if not 0 < count <= 1500:
        raise ValueError("page limit")
    parser = AutoMinerUParser(mode=mode, language="ch", ocr=True, timeout=seconds, interval=1)
    checkpoint = Path("task.json")

    def save(value):
        _write(checkpoint, value)

    # Focus adds an extraction directory and archive paths. Keep the 64-byte
    # publication hash out of those paths for Windows' legacy MAX_PATH.
    with tempfile.TemporaryDirectory(dir=source.parents[1]) as temporary:
        candidate = Path(temporary) / "candidate"
        if checkpoint.exists():
            pinned = json.loads(checkpoint.read_text(encoding="utf-8"))
            if mode != "auto" and mode != pinned["backend"]:
                raise ValueError("pinned backend")
            parser.resume(source, candidate, checkpoint=pinned, on_checkpoint=save)
        else:
            parser.parse(source, candidate, checkpoint=save)
        if not json.loads((candidate / "validation.json").read_text(encoding="utf-8"))["ok"]:
            raise ValueError("candidate validation")
        metadata = json.loads((candidate / "metadata.json").read_text(encoding="utf-8"))
        pages = {}
        for name in ("content_list.json", "structured_content.json", "middle_json.json", "content_list_v2.json"):
            artifact = candidate / "mineru" / name
            if not artifact.exists():
                continue
            payload = json.loads(artifact.read_text(encoding="utf-8"))
            for item in _archive_geometry(name, payload, [{} for _ in range(count)]):
                text = "\n".join(_text(b.get("content")) for b in item["blocks"]).strip()
                number = str(item["page_idx"] + 1)
                if text and (number not in pages or ("<table" in text and "<table" not in pages[number])):
                    pages[number] = text
        _write(Path("parsed.json"), dict(original=sha256(source.read_bytes()).hexdigest(),
              provider=metadata["provider"], pages=pages, page_count=count,
              received_at=datetime.now(timezone.utc).isoformat()))


def parse_public_pdf(fetch, response, deadline):
    """Resume only the exact publication. Neither IDs nor credentials go to the analyst."""
    mode = os.getenv("ROLL_MINERU_MODE", "auto").strip()
    if mode == "off" or os.getenv("ROLL_ENV") == "test" or not getattr(fetch, "allow_mineru", False):
        return None
    if mode not in ("auto", "local-mineru", "cloud"):
        raise ValueError("不支持的 MinerU 后端")
    if (response.request.url.host != "static.cninfo.com.cn" or response.request.url.scheme != "https"
            or not response.content.startswith(b"%PDF-")):
        return None
    digest = sha256(response.content).hexdigest()
    directory = fetch.path.parent / "public-mineru" / digest
    directory.mkdir(parents=True, exist_ok=True)
    parsed = directory / "parsed.json"
    receipt = dict(series="document_parser", source="MinerU", status="unavailable",
                   original_sha256=digest, requested=False)
    fetch.receipts.append(receipt)
    if not parsed.exists():
        root = Path(os.getenv("ROLL_FOCUS_ROOT") or Path(__file__).resolve().parents[5] / "focus").resolve()
        agents = root / ".agents"
        if not (agents / "core/mineru_selector.py").is_file():
            receipt.update(status="adapter_missing")
            return None
        remaining = min(90, deadline - time.monotonic())
        if remaining < 2:
            receipt.update(status="timeout")
            return None
        lock = directory / "running"
        try:
            if lock.exists() and time.time() - lock.stat().st_mtime > 180:
                lock.unlink(missing_ok=True)
            lock.touch(exist_ok=False)
        except FileExistsError:
            receipt.update(status="in_progress")
            return None
        try:
            if not parsed.exists():
                (directory / "source.pdf").write_bytes(response.content)
                # No account, Investoday keys, general CLI settings or proxy credentials.
                env = {key: os.environ[key] for key in ("SystemRoot", "PATH", "TEMP", "TMP", "FOCUS_MINERU_URL",
                       "MINERU_API_TOKEN", "SSL_CERT_FILE") if key in os.environ}
                receipt.update(requested=True, resumed=(directory / "task.json").exists())
                result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()),
                    str(agents), mode, str(max(1, remaining - 1))], env=env, cwd=directory, timeout=remaining,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if result.returncode or not parsed.exists():
                    receipt.update(status="pending" if (directory / "task.json").exists() else "unavailable")
                    return None
        except subprocess.TimeoutExpired:
            receipt.update(status="timeout")
            return None
        finally:
            lock.unlink(missing_ok=True)
    value = json.loads(parsed.read_text(encoding="utf-8"))
    if value["original"] != digest or not value["pages"]:
        receipt.update(status="unpositioned")
        return None
    receipt.update(status="obtained" if receipt["requested"] else "cached", backend=value["provider"])
    return value


if __name__ == "__main__":
    _worker(sys.argv[1], sys.argv[2], float(sys.argv[3]))
