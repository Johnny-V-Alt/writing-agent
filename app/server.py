"""标准库 HTTP 服务器：JSON API + 本地界面 + 文件下载。"""
from __future__ import annotations

import json
import os
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from .api import Api
from .config import AppContext

UI_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/v31.js": ("v31.js", "application/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
}
MAX_BODY = 64 * 1024 * 1024


def parse_multipart(content_type: str, raw: bytes) -> list[dict[str, Any]]:
    marker = "boundary="
    if marker not in content_type:
        return []
    boundary = content_type.split(marker, 1)[1].strip().strip('"')
    sep = b"--" + boundary.encode("utf-8")
    parts: list[dict[str, Any]] = []
    for chunk in raw.split(sep)[1:]:
        if chunk.startswith(b"--"):
            break
        chunk = chunk.lstrip(b"\r\n")
        head, _, payload = chunk.partition(b"\r\n\r\n")
        if not _:
            continue
        payload = payload.rstrip(b"\r\n")
        if payload.endswith(b"\r\n"):
            payload = payload[:-2]
        headers: dict[str, str] = {}
        for line in head.decode("utf-8", errors="replace").split("\r\n"):
            if ":" in line:
                name, value = line.split(":", 1)
                headers[name.strip().lower()] = value.strip()
        disposition = headers.get("content-disposition", "")
        field = _disposition_value(disposition, "name") or ""
        filename = _disposition_value(disposition, "filename*") or _disposition_value(disposition, "filename")
        if filename:
            filename = unquote(filename)
        parts.append({"field": field, "filename": filename, "data": payload,
                      "content_type": headers.get("content-type", "")})
    return parts


def _disposition_value(header: str, key: str) -> str:
    for piece in header.split(";")[1:]:
        if "=" not in piece:
            continue
        name, value = piece.split("=", 1)
        if name.strip().lower() == key:
            return value.strip().strip('"')
    return ""


class Handler(BaseHTTPRequestHandler):
    server_version = f"NovelAgent/{__version__}"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # 减少噪声，只保留错误
        if str(args[0]).startswith("4") or str(args[0]).startswith("5"):
            super().log_message(fmt, *args)

    def do_GET(self) -> None:
        self._serve("GET")

    def do_POST(self) -> None:
        self._serve("POST")

    def do_PUT(self) -> None:
        self._serve("PUT")

    def do_DELETE(self) -> None:
        self._serve("DELETE")

    def _serve(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        if method == "GET" and path in STATIC:
            return self._send_static(*STATIC[path])
        query = {k: (v[0] if len(v) == 1 else v) for k, v in parse_qs(parsed.query).items()}
        body: dict[str, Any] = {}
        files: list[dict[str, Any]] = []
        raw = b""
        if method in ("POST", "PUT", "DELETE"):
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                return self._send_json(413, {"error": {"code": "VALIDATION_ERROR",
                                                        "user_message": "上传内容过大"}})
            raw = self.rfile.read(length) if length else b""
            content_type = self.headers.get("Content-Type", "")
            if content_type.startswith("multipart/form-data"):
                for item in parse_multipart(content_type, raw):
                    if item["filename"]:
                        files.append(item)
                    else:
                        body[item["field"]] = item["data"].decode("utf-8", errors="replace")
            elif raw:
                try:
                    body = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    return self._send_json(400, {"error": {"code": "VALIDATION_ERROR",
                                                            "user_message": "请求体不是合法 JSON"}})
        status, payload = self.server.api.handle(method, path, query, body, files)
        if "_file" in payload:
            return self._send_file(payload["_file"], payload.get("_filename") or "export.txt")
        self._send_json(status, payload)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_file(self, path: str, filename: str) -> None:
        if not os.path.isfile(path):
            return self._send_json(404, {"error": {"code": "NOT_FOUND"}})
        with open(path, "rb") as fh:
            data = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Disposition",
                         f'attachment; filename="{filename.encode("ascii", "ignore").decode() or "export.txt"}";'
                         f" filename*=UTF-8''{_quote(filename)}")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_static(self, filename: str, content_type: str) -> None:
        path = os.path.join(UI_DIR, filename)
        if not os.path.isfile(path):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        with open(path, "rb") as fh:
            data = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)


def _quote(text: str) -> str:
    from urllib.parse import quote

    return quote(text)


def create_server(ctx: AppContext, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    api = Api(ctx)
    server = ThreadingHTTPServer((host, port), Handler)
    server.api = api  # type: ignore[attr-defined]
    server.daemon_threads = True
    return server


def run(host: str | None = None, port: int | None = None, data_root: str | None = None,
        open_browser: bool = False) -> None:
    ctx = AppContext(data_root)
    cfg = ctx.db.get_config("server", {}) or {}
    host = host or str(cfg.get("host") or "127.0.0.1")
    port = int(port or cfg.get("port") or 8765)
    server = create_server(ctx, host, port)
    url = f"http://{host}:{port}/"
    print(f"Novel Agent 已启动：{url}")
    print(f"数据目录：{ctx.data_root}")
    if str(ctx.config_generation.get("adapter") or "mock") == "mock":
        print("注意：当前为模拟 Provider（仅工程测试用，文本不是真实模型输出）。")
    if open_browser:
        threading.Timer(1.2, lambda: _open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("正在停止……")
    finally:
        server.server_close()


def _open(url: str) -> None:
    import webbrowser

    try:
        webbrowser.open(url)
    except Exception:
        pass


if __name__ == "__main__":
    try:
        run()
    except Exception:
        traceback.print_exc()
        raise
