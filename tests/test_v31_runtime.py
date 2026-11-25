from __future__ import annotations
import json
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from app.config import AppContext
from app.errors import AppError
from app.providers.base import EgressGate, GenerateRequest, classify_envelope, authorize
from app.providers.openai_compat import OpenAICompatProvider, build_chat_body
from app.providers.registry import current_qualification, dependency_fingerprint, require_qualification
from app.providers.runtime import config_for_stage, provider_for_stage
from app.providers.request_resolver import profile_fingerprint
from app.providers.secrets import redact
from app.prompts import build_messages


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="novel-v31-runtime-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_deepseek_schema_is_json_object_and_business_schema_stays_local(self):
        body = build_chat_body(model="deepseek-flash", messages=[{"role":"user","content":"json"}],
            temperature=.1, max_tokens=8192, seed=None,
            thinking={"enabled":True,"protocol":True,"type":"enabled","effort":"high"},
            response_mode="json",json_schema={"type":"object"},stage="memory_verify")
        self.assertEqual(body["response_format"], {"type":"json_object"})
        self.assertNotIn("temperature",body)
        self.assertEqual(body["max_tokens"],8192)

    def test_roles_select_separate_real_profiles_and_extract_uses_writer(self):
        gen = self.ctx.config_generation
        gen.update(profiles={
            "w":{"adapter":"mock","model":"writer-only","max_output_tokens":1400},
            "v":{"adapter":"mock","model":"verifier-only","max_output_tokens":800},
            "s":{"adapter":"mock","model":"style-only","max_output_tokens":1600}},
            roles={"writer":["w"],"verifier":["v"],"style_analyzer":["s"]}, api_key="never-inherit")
        self.db.set_config("generation",gen)
        for stage, model in [("draft","writer-only"),("memory_verify","verifier-only"),
                             ("style_profile","style-only"),("extract","writer-only")]:
            cfg=config_for_stage(self.db,stage)
            self.assertEqual(cfg["model"],model)
            self.assertNotIn("api_key",cfg)
            self.assertEqual(provider_for_stage(self.db,stage).config["model"],model)

    def test_fingerprint_changes_for_effective_thinking_and_temperature(self):
        cfg={"model":"m","thinking":"enabled","reasoning_effort":"high"}
        for key,value in [("thinking","disabled"),("reasoning_effort","low"),
                          ("max_output_tokens",512),("temperature",{"check":.9})]:
            self.assertNotEqual(profile_fingerprint(cfg),profile_fingerprint({**cfg,key:value}))

    def test_boolean_qualification_cannot_authorize_production_verifier(self):
        self.db.set_config("generation",{**self.ctx.config_generation,"adapter":"ollama", "qualified":True})
        with self.assertRaises(AppError) as caught:
            require_qualification(self.db,"memory_verify")
        self.assertEqual(caught.exception.code,"MODEL_QUALIFICATION_REQUIRED")
        self.assertFalse(current_qualification(self.db)["qualified"])

    def test_qualification_fingerprint_changes_when_prompt_text_changes_without_label(self):
        before=dependency_fingerprint(self.db)
        import app.prompts
        with patch.object(app.prompts,"COMMON_SYSTEM",app.prompts.COMMON_SYSTEM+"\nchanged text"):
            self.assertNotEqual(before,dependency_fingerprint(self.db))

    def test_messages_only_private_text_is_not_covered_by_memory_grant(self):
        envelope=classify_envelope({"stage":"check","payload":{},
            "messages":[{"role":"system","content":"private author corpus not in payload"}]},
            provider_id="p",model_id="m",endpoint="https://example.invalid",execution_location="remote")
        self.assertIn("unknown_data",envelope.categories)
        grant={"provider_id":"p","model_id":"m","endpoint":"https://example.invalid",
               "stages_json":["check"],"data_categories_json":["novel_memory","unknown_data"],
               "allow_raw_excerpt":False,"scope":"book"}
        self.assertEqual(authorize(envelope,grant),"deny")

    def test_nested_rule_evidence_requires_raw_authorization(self):
        payload={"style_rules":[{"instruction":"use details", "evidence":{"quote":"private author words"}}]}
        envelope=classify_envelope({"stage":"check","payload":payload,"messages":build_messages("check",payload)},
            provider_id="p",model_id="m",endpoint="https://example.invalid",execution_location="remote")
        self.assertTrue(envelope.raw_excerpt)
        self.assertIn("style_text",envelope.categories)

    def test_provider_sends_frozen_messages_after_gate(self):
        request=GenerateRequest(stage="check",messages=[{"role":"user","content":"original"}])
        captured=[]
        class Gate:
            def check(self,**kwargs):
                request.messages[0]["content"]="changed after approval"
        def transport(url,body,**kwargs):
            captured.append(body)
            return {"model":"m","choices":[{"message":{"content":"{}","reasoning_content":"private thoughts"},
                    "finish_reason":"stop"}],"usage":{}}
        with patch("app.providers.openai_compat.http_json",transport):
            result=OpenAICompatProvider({"model":"m","endpoint":"http://127.0.0.1:9"},Gate()).generate(request)
        self.assertEqual(captured[0]["messages"][0]["content"],"original")
        self.assertEqual(result.thinking_text,"")
        self.assertNotIn("private thoughts",json.dumps(result.as_dict()))

    def test_redaction_covers_nested_profiles(self):
        data={"generation":{"profiles":{"a":{"api_key":"not-for-export"}},"api_key":"other"}}
        self.assertNotIn("not-for-export",json.dumps(redact(data)))
        self.assertNotIn("other",json.dumps(redact(data)))


if __name__ == "__main__":
    unittest.main()
