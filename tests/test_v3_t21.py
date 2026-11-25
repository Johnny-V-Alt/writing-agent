"""T21：写作流程 + 交付界面。

两类证据分开：
- 开发数据根只允许 development_test 模拟确认，模拟确认不得绑定正式快照（沿用 T07 契约）；
- 交付链路（写章→落章→导出正文）在正式数据根里用现有确认接口验证，仅证明流程与正文出口，
  不代表作者整体确认已经发生。
"""
from __future__ import annotations

import json
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from typing import Any

from app.config import AppContext
from app.server import create_server

SAMPLE = (
    "第1章 雨夜\n\n雨从傍晚下到深夜，楼道的灯忽明忽暗。陈默站在门口，先敲门，又退开半步。\n\n"
    "门里没有声音。他把耳朵贴近门板，听见有人在数数，数到七就停了。\n\n"
    "第2章 码头\n\n码头的风比城里硬。陈默沿着水线走到第三排仓库，看见门缝里有光。\n\n"
    "他没有直接推门，而是绕到侧面，先听了半分钟。里面有人在搬箱子，脚步杂乱。\n"
)

META_WORDS = ("风格摘要", "字数统计", "本段说明", "写作理由", "评审", "连续性旁注")


def request(url: str, method: str = "GET", body: dict | None = None,
            raw: bytes | None = None, headers: dict | None = None) -> tuple[int, Any]:
    data = raw if raw is not None else (json.dumps(body, ensure_ascii=False).encode("utf-8") if body else None)
    hdrs = {"Content-Type": "application/json; charset=utf-8"} if body else {}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            payload = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            return resp.status, (json.loads(payload) if "json" in ctype else payload)
    except urllib.error.HTTPError as exc:
        payload = exc.read()
        try:
            return exc.code, json.loads(payload)
        except ValueError:
            return exc.code, payload


def upload_sample(base: str, book_id: str) -> None:
    boundary = "----t21" + uuid.uuid4().hex
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"note\"\r\n\r\n样文\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"files\"; filename=\"sample.txt\"\r\n"
        f"Content-Type: text/plain\r\n\r\n{SAMPLE}\r\n--{boundary}--\r\n"
    ).encode("utf-8")
    status, data = request(base + f"/api/books/{book_id}/samples", "POST", raw=body,
                           headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    assert status == 200, data


class _Server:
    def __init__(self, prefix: str) -> None:
        self.root = tempfile.mkdtemp(prefix=prefix)
        self.ctx = AppContext(self.root)
        self.ctx.db.set_config("chapter", {**self.ctx.config_chapter, "target_chars": 1000,
                                          "soft_min_chars": 500, "soft_max_chars": 1400})
        self.server = create_server(self.ctx, "127.0.0.1", 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.root, ignore_errors=True)

    def new_book(self, text: str, title: str) -> str:
        status, data = request(self.base + "/api/books", "POST", {"user_text": text, "title": title})
        assert status == 201, data
        return data["book"]["book_id"]


class UiFlowTest(unittest.TestCase):
    """开发数据根：流程到模拟确认为止，写作必须仍然被挡住。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.s = _Server("novel-agent-_devtest-t21-")
        cls.book_id = cls.s.new_book("修表匠在傍晚接待拿旧收音机的年轻人。", "修理铺")
        upload_sample(cls.s.base, cls.book_id)
        status, data = request(cls.s.base + f"/api/books/{cls.book_id}/style/rebuild", "POST", {})
        assert status == 200, data
        cls.profile_version = data["profile"]["version"]
        cls.candidate_hash = data["profile"]["content_hash"]

    @classmethod
    def tearDownClass(cls) -> None:
        cls.s.close()

    def test_01_ui_has_single_confirmation_and_no_per_sentence_gate(self) -> None:
        status, html = request(self.s.base + "/")
        self.assertEqual(status, 200)
        text = html.decode("utf-8")
        for element in ('id="envNotice"', 'id="confirmStyleBtn"', 'id="trialBtn"',
                        'id="exportBookTxt"', 'id="exportBookMd"', 'id="feedbackBtn"'):
            self.assertIn(element, text)
        for forbidden in ("approve-sentence", "approve-outline", "per-sentence", "逐句批准", "提纲批准"):
            self.assertNotIn(forbidden, text, forbidden)

        status, js = request(self.s.base + "/app.js")
        self.assertEqual(status, 200)
        code = js.decode("utf-8")
        for marker in ("/style/confirm-candidate", "candidate_hash", "btn.dataset.hash",
                       "development_test", "不视为作者认可"):
            self.assertIn(marker, code, marker)
        for forbidden in ("approve-sentence", "approve-outline", "per-sentence"):
            self.assertNotIn(forbidden, code, forbidden)

    def test_02_simulated_confirm_does_not_unlock_writing(self) -> None:
        status, overview = request(self.s.base + f"/api/books/{self.book_id}")
        self.assertEqual(status, 200, overview)
        style = overview["style"]
        self.assertIsNone(style["confirmed_snapshot"])
        self.assertEqual(style["learning_run"]["allowed_confirmation_kinds"], ["development_test"])

        status, trial = request(self.s.base + f"/api/books/{self.book_id}/style/trial", "POST", {})
        self.assertEqual(status, 200, trial)
        self.assertGreater(len(trial["text"]), 0)

        status, bad = request(self.s.base + f"/api/books/{self.book_id}/style/confirm-candidate", "POST", {
            "profile_version": self.profile_version, "candidate_hash": "0" * 64,
            "confirmation_kind": "development_test"})
        self.assertIn(status, (400, 409), bad)

        status, bad = request(self.s.base + f"/api/books/{self.book_id}/style/confirm-candidate", "POST", {
            "profile_version": self.profile_version, "candidate_hash": self.candidate_hash,
            "confirmation_kind": "author"})
        self.assertEqual(status, 400, bad)
        self.assertIn("只允许模拟确认", bad["error"]["user_message"])

        status, snap = request(self.s.base + f"/api/books/{self.book_id}/style/confirm-candidate", "POST", {
            "profile_version": self.profile_version, "candidate_hash": self.candidate_hash,
            "confirmation_kind": "development_test", "operation_id": "t21-confirm-1"})
        self.assertEqual(status, 200, snap)
        self.assertEqual(snap["snapshot"]["status"], "development_test")
        self.assertFalse(snap["learning_run"]["author_confirmed"])

        status, overview = request(self.s.base + f"/api/books/{self.book_id}")
        self.assertEqual(status, 200)
        self.assertIsNone(overview["book"]["style_snapshot_id"])

        status, data = request(self.s.base + f"/api/books/{self.book_id}/jobs", "POST", {
            "user_text": "写下一章的开头。", "request_id": "t21-dev-1"})
        self.assertIn(status, (400, 409), data)
        self.assertEqual(data["error"]["code"], "STYLE_NOT_CONFIRMED")


class DeliveryFlowTest(unittest.TestCase):
    """正式数据根：只验证写章→落章→导出正文这条交付链路，不声明作者已确认。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.s = _Server("novel-agent-t21-formal-")
        cls.book_id = cls.s.new_book("修表匠在傍晚接待拿旧收音机的年轻人。", "修理铺")
        upload_sample(cls.s.base, cls.book_id)
        status, data = request(cls.s.base + f"/api/books/{cls.book_id}/style/rebuild", "POST", {})
        assert status == 200, data
        cls.profile_version = data["profile"]["version"]
        cls.candidate_hash = data["profile"]["content_hash"]
        status, trial = request(cls.s.base + f"/api/books/{cls.book_id}/style/trial", "POST", {})
        assert status == 200, trial
        status, cls.snapshot = request(cls.s.base + f"/api/books/{cls.book_id}/style/confirm", "POST", {
            "profile_version": cls.profile_version, "trial_id": trial["trial_id"],
            "candidate_hash": cls.candidate_hash, "operation_id": "t21-formal-1"})
        assert status == 200, cls.snapshot

    @classmethod
    def tearDownClass(cls) -> None:
        cls.s.close()

    def test_03_chapter_reaches_delivery_and_exports_body(self) -> None:
        status, data = request(self.s.base + f"/api/books/{self.book_id}/jobs", "POST", {
            "user_text": "写下一章的开头。", "request_id": "t21-req-1"})
        self.assertEqual(status, 201, data)
        job_id = data["job"]["job_id"]
        deadline = time.time() + 120
        job: dict = {}
        while time.time() < deadline:
            status, data = request(self.s.base + f"/api/jobs/{job_id}")
            job = data["job"]
            if job["state"] in ("DELIVERED", "BLOCKED", "FAILED", "NEEDS_RECOVERY"):
                break
            time.sleep(0.2)
        self.assertEqual(job["state"], "DELIVERED", job)
        self.assertTrue(job["delivery"]["body"].strip())

        status, data = request(self.s.base + f"/api/books/{self.book_id}/chapters")
        self.assertEqual(status, 200, data)
        self.assertTrue(data["chapters"], "流程应已落章")
        chapter_no = data["chapters"][0]["chapter_no"]

        status, data = request(self.s.base + f"/api/books/{self.book_id}/chapters/{chapter_no}/export",
                               "POST", {"format": "md"})
        self.assertEqual(status, 200, data)
        with open(data["path"], "r", encoding="utf-8") as fh:
            chapter_text = fh.read()
        self.assertIn("#", chapter_text)
        for word in META_WORDS:
            self.assertNotIn(word, chapter_text, word)

        status, data = request(self.s.base + f"/api/books/{self.book_id}/export", "POST", {"format": "txt"})
        self.assertEqual(status, 200, data)
        with open(data["path"], "r", encoding="utf-8") as fh:
            book_text = fh.read()
        self.assertTrue(book_text.strip())
        for word in META_WORDS:
            self.assertNotIn(word, book_text, word)


if __name__ == "__main__":
    unittest.main()
