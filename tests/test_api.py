"""接口与界面层测试：真实启动本地 HTTP 服务，走完整链路。"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.request
import uuid
from typing import Any

from app.config import AppContext
from app.server import create_server

SAMPLE = (
    "第1章 雨夜\n\n雨从傍晚下到深夜，楼道的灯忽明忽暗。陈默站在门口，先敲门，又退开半步。\n\n"
    "“你找谁？”门里有人问，声音压得很低。\n\n“老周让我来。”陈默把手里的信封抬了抬，没有递过去。\n\n"
    "门开了一条缝。对方只看了一眼信封，就把门重新关上。陈默没有走，靠在墙边数着雨声。\n\n"
    "第2章 码头\n\n码头的风比城里硬。陈默沿着水线走到第三排仓库，看见门缝里有光。\n\n"
    "他没有直接推门，而是绕到侧面，先听了半分钟。里面有人在搬箱子，脚步杂乱。\n"
)


def request(url: str, method: str = "GET", body: dict | None = None,
            raw: bytes | None = None, headers: dict | None = None) -> tuple[int, Any]:
    data = raw if raw is not None else (json.dumps(body, ensure_ascii=False).encode("utf-8") if body else None)
    hdrs = {"Content-Type": "application/json; charset=utf-8"} if body else {}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            return resp.status, (json.loads(payload) if "json" in ctype else payload)
    except urllib.error.HTTPError as exc:
        payload = exc.read()
        try:
            return exc.code, json.loads(payload)
        except ValueError:
            return exc.code, payload


class ApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.root = tempfile.mkdtemp(prefix="novel-agent-api-")
        cls.ctx = AppContext(cls.root)
        cls.ctx.db.set_config("chapter", {**cls.ctx.config_chapter, "target_chars": 1000,
                                         "soft_min_chars": 500, "soft_max_chars": 1400})
        cls.server = create_server(cls.ctx, "127.0.0.1", 0)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        shutil.rmtree(cls.root, ignore_errors=True)

    def test_01_static(self) -> None:
        status, body = request(self.base + "/")
        self.assertEqual(status, 200)
        self.assertIn(b"<html", body)
        status, body = request(self.base + "/app.js")
        self.assertEqual(status, 200)
        self.assertIn(b"function", body)

    def test_02_full_api_flow(self) -> None:
        status, data = request(self.base + "/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(data["mock"])

        status, data = request(self.base + "/api/books", "POST", {
            "user_text": "现代悬疑长篇，主角刑警陈默，沿海小城，不要写超自然。", "title": "雨夜码头"})
        self.assertEqual(status, 201)
        book_id = data["book"]["book_id"]

        boundary = "----test" + uuid.uuid4().hex
        body = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"note\"\r\n\r\n测试样文\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"files\"; filename=\"sample.txt\"\r\n"
            f"Content-Type: text/plain\r\n\r\n{SAMPLE}\r\n--{boundary}--\r\n"
        ).encode("utf-8")
        status, data = request(self.base + f"/api/books/{book_id}/samples", "POST", raw=body,
                               headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        self.assertEqual(status, 200, data)
        self.assertEqual(len(data["imported"]), 1)
        self.assertGreater(data["imported"][0]["chunks"], 1)

        status, data = request(self.base + f"/api/books/{book_id}/style/rebuild", "POST", {})
        self.assertEqual(status, 200, data)
        version = data["profile"]["version"]
        profile_hash = data["profile"]["content_hash"]

        status, data = request(self.base + f"/api/books/{book_id}/style/trial", "POST", {})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["text"])

        status, data = request(self.base + f"/api/books/{book_id}/style/confirm", "POST", {
            "profile_version": version, "candidate_hash": profile_hash})
        self.assertEqual(status, 200, data)
        self.assertIn("snapshot", data)

        status, data = request(self.base + "/api/books", "GET")
        self.assertTrue(any(b["book_id"] == book_id and b["style_snapshot_id"] for b in data["books"]))

        status, data = request(self.base + f"/api/books/{book_id}/jobs", "POST", {
            "user_text": "去码头找人，先别揭穿。", "request_id": "api-req-1"})
        self.assertEqual(status, 201, data)
        job_id = data["job"]["job_id"]

        deadline = time.time() + 90
        job: dict = {}
        while time.time() < deadline:
            status, data = request(self.base + f"/api/jobs/{job_id}")
            job = data["job"]
            if job["state"] not in ("RECEIVED", "BRIEFED", "CONTEXT_READY", "PLANNED", "DRAFTED",
                                    "CHECKED", "REVISING", "FINAL_VALIDATED", "MEMORY_PREPARED", "COMMITTED"):
                break
            time.sleep(0.2)
        self.assertEqual(job["state"], "DELIVERED", job)
        delivery = job["delivery"]
        self.assertIn("body", delivery)
        self.assertEqual(delivery["next_action"], "wait_for_user_guidance")

        status, data = request(self.base + f"/api/books/{book_id}/jobs", "GET")
        self.assertEqual(len(data["jobs"]), 1)

        status, data = request(self.base + f"/api/books/{book_id}/chapters")
        self.assertEqual(len(data["chapters"]), 1)

        status, data = request(self.base + f"/api/books/{book_id}/chapters/1/export", "POST", {"format": "md"})
        self.assertEqual(status, 200, data)
        name = os.path.basename(data["path"])
        status, raw = request(self.base + "/api/exports/" + urllib.parse.quote(name))
        self.assertEqual(status, 200)
        self.assertIn(b"#", raw)

        status, data = request(self.base + f"/api/books/{book_id}/export", "POST", {"format": "txt"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["chapter_count"], 1)

    def test_03_settings_and_privacy(self) -> None:
        status, data = request(self.base + "/api/settings")
        self.assertEqual(status, 200)
        self.assertEqual(data["config"]["generation"]["adapter"], "mock")
        status, data = request(self.base + "/api/settings", "PUT", {
            "generation": {"adapter": "ollama", "endpoint": "http://127.0.0.1:11434",
                           "execution_location": "unknown", "tested_context_tokens": 8192,
                           "max_output_tokens": 2048, "model": "qwen2.5:7b"}})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["config"]["config"]["generation"]["adapter"], "ollama")
        status, data = request(self.base + "/api/settings", "PUT",
                               {"generation": {"adapter": "bogus"}})
        self.assertEqual(status, 400)
        request(self.base + "/api/settings", "PUT", {"generation": {
            "adapter": "mock", "execution_location": "local", "mock_mode": "normal"}})

        status, data = request(self.base + "/api/privacy/egress")
        self.assertEqual(status, 200)
        self.assertTrue(any(e["provider_id"] == "mock" for e in data["events"]))

        status, data = request(self.base + "/api/consents", "POST", {
            "provider_id": "openai_compatible", "model_id": "x", "endpoint": "https://api.example.com",
            "stages": ["draft"], "data_categories": ["novel_memory"]})
        self.assertEqual(status, 201, data)
        consent_id = data["consent"]["consent_id"]
        status, data = request(self.base + f"/api/consents/{consent_id}/revoke", "POST", {})
        self.assertEqual(status, 200)

    def test_04_backup_and_restore_queue(self) -> None:
        status, data = request(self.base + "/api/backups", "POST", {})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["backup_file"].endswith(".db"))
        status, data = request(self.base + "/api/backups")
        self.assertTrue(any(b["file"] == data["backups"][0]["file"] for b in data["backups"]))
        name = data["backups"][0]["file"]
        status, data = request(self.base + "/api/backups/verify", "POST", {"file": name})
        self.assertTrue(data["valid"])
        status, data = request(self.base + "/api/backups/restore", "POST", {"file": name})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["restart_required"])
        self.assertTrue(os.path.isfile(os.path.join(self.root, "restore-pending.json")))


if __name__ == "__main__":
    unittest.main()
