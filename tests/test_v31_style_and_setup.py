from __future__ import annotations
import copy
import json
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from app.config import AppContext
from app.api import Api
from app.providers.base import EgressGate, authorize, classify_envelope
from app.prompts import build_messages
from app.style.evaluation import DIMENSIONS, specificity_gate, validate_review
from app.util import json_dumps


class StyleAndSetupTests(unittest.TestCase):
    def setUp(self):
        self.root=tempfile.mkdtemp(prefix="novel-v31-setup-")
        self.ctx=AppContext(self.root);self.api=Api(self.ctx)

    def tearDown(self):shutil.rmtree(self.root,ignore_errors=True)

    def test_setup_stores_reference_not_key_and_never_authorizes_raw(self):
        with patch("app.acceptance.save_secret",return_value="env:TEST_NOVEL_KEY"), \
             patch("app.acceptance.resolve_secret",return_value="private-test-key"):
            status,result=self.api.handle("POST","/api/v31/setup",{},
                {"enable_deepseek":True,"api_key":"private-test-key"},[])
        self.assertEqual(status,200)
        self.assertTrue(result["key_ready"])
        exported=self.api._settings_view()
        self.assertNotIn("private-test-key",json_dumps(exported))
        self.assertNotIn("private-test-key",json_dumps(self.ctx.db.all_config()))
        grants=self.ctx.db.q("SELECT * FROM consents")
        self.assertEqual(len(grants),1)
        self.assertEqual(grants[0]["allow_raw_excerpt"],0)
        self.assertEqual(json.loads(grants[0]["scope"])["book_ids"],["v31-synthetic-qualification"])
        self.assertFalse(result["code_ready"])

    def test_start_cannot_bypass_code_readiness_or_key(self):
        code,out=self.api.handle("POST","/api/v31/start",{},{"author_samples":True,"two_chapters":True},[])
        self.assertEqual(code,400)
        self.assertFalse(self.ctx.db.get_config("v31_code_ready",False))
        self.assertFalse(self.ctx.db.q("SELECT * FROM consents"))

    def test_specificity_does_not_count_generic_or_merely_locatable_rules(self):
        base={"evidence":[{"source_revision_id":"s1"},{"source_revision_id":"s2"}],
              "semantic_support":"supported","kind":"general_support","dimension":"rhythm"}
        self.assertFalse(specificity_gate([base,base,base])["passed"])
        rows=[]
        for i,dimension in enumerate(["rhythm","inner","rhetoric"]):
            rows.append({**base,"dimension":dimension,"kind":"author_pattern",
                         "technique_steps":["event then retrospective commentary"],
                         "avoid_overgeneralization":["not every action scene"]})
        self.assertTrue(specificity_gate(rows)["passed"])
        rows[0]["semantic_support"]="unsupported"
        self.assertFalse(specificity_gate(rows)["passed"])

    def _review(self):
        draft="甲看见窗边的灯。"+"\n\n".join(f"他记录第{i}枚齿轮的磨损位置，翻过旧表，又在纸上写下不同的记号。" for i in range(20))
        sources={"s":{"text":"长因果句交代经过，再以短句收束。"}}
        rows=[{"dimension":dim,"applicable":True,"score":3,"reason":"distinct evidence reason "+dim,
               "source_evidence":[{"artifact_id":"s","text":"长因果句交代经过"}],
               "draft_evidence":[{"text":"甲看见窗边的灯。"}]} for dim in DIMENSIONS]
        return draft,sources,{"dimensions":rows,"quality_pass":True,"quality_findings":[]}

    def test_null_style_scores_cannot_pass_effect(self):
        draft,sources,review=self._review()
        self.assertTrue(validate_review(review,draft,sources)["passed"])
        review["dimensions"][0]["score"]=None
        self.assertFalse(validate_review(review,draft,sources)["passed"])

    def test_wrong_quote_or_missing_dimension_cannot_pass(self):
        draft,sources,review=self._review()
        review["dimensions"][1]["draft_evidence"][0]["text"]="不存在的引文"
        self.assertFalse(validate_review(review,draft,sources)["evaluation_valid"])
        review["dimensions"].pop()
        self.assertFalse(validate_review(review,draft,sources)["passed"])

    def test_causal_major_issue_is_not_overridden_by_length_or_scores(self):
        draft,sources,review=self._review()
        review["quality_findings"]=[{"severity":"major","reason":"unsupported identity inference",
                                    "evidence":[{"text":"甲看见窗边的灯。"}]}]
        self.assertFalse(validate_review(review,draft,sources)["passed"])

    def test_trial_receives_pov_map_and_references_in_final_messages(self):
        payload={"pov_policy":"first","scene_style_map":[{"rules":[{"instruction":"event before comment"}]}],
                 "style_references":[{"text":"synthetic style sample"}],"direction":"new scene"}
        text=json_dumps(build_messages("trial",payload))
        self.assertIn("event before comment",text)
        self.assertIn("synthetic style sample",text)
        self.assertIn("first",text)

    def test_utc_expiry_is_compared_as_time_not_lexicographic_text(self):
        envelope=classify_envelope({"stage":"check","payload":{"body":"synthetic"},"messages":[]},
                                   provider_id="p",model_id="m",endpoint="https://example.invalid")
        grant={"provider_id":"p","model_id":"m","endpoint":"https://example.invalid", "scope":"book",
               "stages_json":["check"],"data_categories_json":["novel_body"],"allow_raw_excerpt":False,
               "expiry":(datetime.now(timezone.utc)+timedelta(minutes=20)).isoformat()}
        self.assertEqual(authorize(envelope,grant),"allow")
        grant["expiry"]=(datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()
        self.assertEqual(authorize(envelope,grant),"deny")


if __name__ == "__main__":unittest.main()
