from __future__ import annotations
import copy
import json
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
from app.acceptance import AcceptanceService
from app.config import AppContext
from app.errors import AppError
from app.providers.base import GenerateResult
from app.style.evaluation import DIMENSIONS, call_json, evaluation_fingerprint, validate_review
from app.style.service import StyleService


class AcceptanceSemanticsTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(tempfile.mkdtemp(prefix="novel-v31-semantics-"))
        self.ctx=AppContext(str(self.root/"data"))
        self.service=AcceptanceService(self.ctx)

    def tearDown(self):shutil.rmtree(self.root,ignore_errors=True)

    def test_status_shows_existing_qualification_independently_of_engineering_ready(self):
        self.ctx.db.set_config('v31_code_ready',False)
        with patch('app.providers.registry.current_qualification',return_value={'status':'qualified','qualified':True,'fingerprint':'synthetic'}):
            result=self.service.status()
        self.assertEqual(result['qualification']['status'],'qualified')
        self.assertFalse(result['code_ready'])
        self.assertEqual(result['acceptance']['status'],'engineering_incomplete')
        self.assertIn('engineering_verification',result['acceptance']['unresolved'])

    def _review(self,score=3,same_reason=False):
        draft="甲看见窗边的灯。"+"\n\n".join(f"他逐一记录第{i}枚齿轮的磨损，再把不同的记号留在纸上。" for i in range(20))
        sources={"source":{"text":"先交代一段经过，再用短句收束。","status":"active"}}
        rows=[{"dimension":d,"applicable":True,"score":score,
               "reason":"same" if same_reason else "specific "+d,
               "source_evidence":[{"artifact_id":"source","text":"先交代一段经过"}],
               "draft_evidence":[{"text":"甲看见窗边的灯。"}]} for d in DIMENSIONS]
        return draft,sources,{"dimensions":rows,"quality_pass":True,"quality_findings":[]}

    def test_invalid_neutral_evidence_cannot_supply_paired_gain(self):
        draft,sources,review=self._review(score=1,same_reason=True)
        result=validate_review(review,draft,sources)
        self.assertFalse(result["evaluation_valid"])
        self.assertFalse(result["passed"])

    def test_malformed_review_rows_and_unknown_severity_fail_closed(self):
        draft,sources,review=self._review()
        for bad in (None, [], {"dimensions":5}, {"dimensions":["bad"]},
                    {**review,"quality_findings":5},
                    {**review,"quality_findings":[{"severity":"mystery","evidence":[{"text":"甲看见窗边的灯。"}]}]}):
            with self.subTest(bad=bad):
                self.assertFalse(validate_review(bad,draft,sources)["passed"])
        review["dimensions"][0]["source_evidence"]=["bad"]
        self.assertFalse(validate_review(review,draft,sources)["evaluation_valid"])

    def test_stop_prevents_even_first_style_send_and_respects_consent_owner(self):
        owner=AppContext(str(self.root/"owner"))
        owner.db.set_config("acceptance_v31_state",{"stop_requested":True})
        self.ctx.db.consent_owner=owner.db
        with patch("app.style.evaluation.get_generation") as factory:
            with self.assertRaises(AppError) as caught:call_json(self.ctx,"trial",{})
        self.assertEqual(caught.exception.code,"CANCELLED")
        factory.assert_not_called()

    def test_stop_after_first_response_prevents_schema_repair_send(self):
        ctx=self.ctx
        class Provider:
            provider_id="test_real_seam"
            config={"adapter":"openai_compatible","tested_context_tokens":8192,"max_output_tokens":2048}
            calls=0
            def generate(self,req):
                self.calls+=1
                ctx.db.set_config("acceptance_v31_state",{"stop_requested":True})
                return GenerateResult(text="broken",schema_valid=False)
        provider=Provider()
        with patch("app.style.evaluation.get_generation",return_value=provider):
            with self.assertRaises(AppError) as caught:call_json(self.ctx,"trial",{})
        self.assertEqual(caught.exception.code,"CANCELLED")
        self.assertEqual(provider.calls,1)

    def test_preview_does_not_resurrect_withdrawn_original(self):
        articles=self.root/"我的文章";articles.mkdir()
        xml='<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>'+('这是供测试的独立样文，窗外下雨，主角拿起旧表。'*25)+'</w:t></w:r></w:p></w:body></w:document>'
        with zipfile.ZipFile(articles/"sample.docx","w") as archive:
            archive.writestr("word/document.xml",xml)
        with patch("app.acceptance.ROOT",self.root):
            first=self.service.preview();book_id=first["book_id"]
            revision=first["sources"][0]["source_revision_id"]
            StyleService(self.ctx).revoke_source(book_id,revision,"test-revoke")
            second=self.service.preview()
        self.assertEqual(second["sources"],[])
        rows=self.ctx.db.q("SELECT status FROM source_revisions WHERE book_id=?",(book_id,))
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["status"],"revoked")
        persisted=json.loads((Path(self.ctx.data_root)/"v31-corpus-import-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(persisted["books"][book_id]["sample.docx"]["decision"],"withdrawn")

    def test_new_explicit_plan_replaces_only_exact_old_scope_and_preserves_usage(self):
        first=self.service._grant("synthetic",False,["book-a"],[],["memory_verify"],1,1000)
        other=self.service._grant("synthetic",False,["book-b"],[],["memory_verify"],1,1000)
        self.ctx.db.execute("INSERT INTO egress_usage_v31 VALUES(?,?,?,?)",(first,1,999,"2026-01-01"))
        replacement=self.service._grant("synthetic",False,["book-a"],[],["memory_verify"],2,2000)
        rows={r["consent_id"]:r for r in self.ctx.db.q("SELECT consent_id,revoked_at FROM consents")}
        self.assertTrue(rows[first]["revoked_at"])
        self.assertFalse(rows[other]["revoked_at"])
        self.assertFalse(rows[replacement]["revoked_at"])
        self.assertEqual(self.ctx.db.q1("SELECT call_count FROM egress_usage_v31 WHERE consent_id=?",(first,))["call_count"],1)

    def test_style_only_and_stale_qualification_cannot_mean_ready_for_author(self):
        state={"style_result":{"passed":True,"candidate_hash":"candidate"},
               "phase":"ready","status":"ready_for_author_review"}
        qualification={"qualified":True,"fingerprint":"q"}
        with patch.object(self.service,"_style_current",return_value=True), \
             patch.object(self.service,"_author_current",return_value=False):
            result=self.service._acceptance_state(state,qualification,True,True)
            self.assertEqual(result["status"],"model_or_effect_blocked")
            state["two_chapter_result"]={"passed":True,"chapter_count":2,"candidate_hash":"candidate","qualification_fingerprint":"q"}
            self.assertEqual(self.service._acceptance_state(state,qualification,True,True)["status"],"ready_for_author_review")
            qualification["qualified"]=False
            self.assertEqual(self.service._acceptance_state(state,qualification,True,True)["status"],"model_or_effect_blocked")

    def test_author_confirmation_is_derived_not_copied_from_old_state(self):
        state={"style_result":{"passed":True,"candidate_hash":"candidate"},"author_confirmed":False,
               "two_chapter_result":{"passed":True,"chapter_count":2,"candidate_hash":"candidate","qualification_fingerprint":"q"}}
        with patch.object(self.service,"_style_current",return_value=True), \
             patch.object(self.service,"_author_current",return_value=True):
            result=self.service._acceptance_state(state,{"qualified":True,"fingerprint":"q"},True,True)
        self.assertEqual(result["status"],"accepted_for_trial_use")
        self.assertTrue(result["author_confirmed_current"])

    def test_effect_binding_changes_with_actual_writer_parameters(self):
        before=evaluation_fingerprint(self.ctx,"synthetic-book")
        cfg=dict(self.ctx.config_generation)
        cfg["temperature"]={"draft":.95,"plan":.3,"check":.1}
        self.ctx.db.set_config("generation",cfg)
        self.assertNotEqual(before,evaluation_fingerprint(self.ctx,"synthetic-book"))

    def test_untested_latest_candidate_cannot_reuse_old_unconfirmed_effect(self):
        state={"style_result":{"passed":True,"book_id":"b","profile_version":1,
                               "candidate_hash":"tested","evaluation_fingerprint":"binding"}}
        def query(sql,args=()):
            if "ORDER BY version DESC" in sql:return {"content_hash":"new-untested"}
            if "JOIN style_snapshots" in sql:return None
            return {"content_hash":"tested","payload_json":"{}"}
        with patch.object(self.ctx.db,"q1",side_effect=query):
            self.assertFalse(self.service._style_current(state))


if __name__=="__main__":unittest.main()
