"""Process replay and continuity-context contracts; fixtures are explicitly stub-only."""
from __future__ import annotations
import copy
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import AppContext
from app.story.memory import StoryMemory
from app.two_chapter_acceptance import (_continuity_context, replay_in_subprocess,
    run_real_two_chapters, snapshot_state, STATE_TABLES)
from app.util import json_dumps, now_iso
from tools.v3_run_two_chapters import run_two_chapters


class ReplayProcessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root=tempfile.mkdtemp(prefix="novel-_devtest-v31-process-")
        result=run_two_chapters([{"profile_id":"replay-fixture","adapter":"mock","model":"mock-deterministic",
            "execution_location":"local","run_kind":"stub","qualified":False}],cls.root)
        if result.status!="stub_flow_only" or len(result.chapters)!=2:
            raise AssertionError("Synthetic fixture did not produce two delivered stub chapters")
        cls.ctx=AppContext(cls.root)
        cls.book_id=result.book_id
        cls.requests=[]
        for row in cls.ctx.db.q("SELECT * FROM jobs WHERE book_id=? ORDER BY chapter_no",(cls.book_id,)):
            chapter=StoryMemory(cls.ctx).get_chapter(cls.book_id,row["chapter_no"])
            cls.requests.append({"request_id":row["request_id"],"directive":json.loads(row["checkpoint_json"])["user_text"],
                "chapter_no":row["chapter_no"],"job_id":row["job_id"],"body_hash":chapter["body_hash"],
                "style_snapshot_id":row["style_snapshot_id"]})
        # Replays must work without current model credentials or qualification.
        # This deliberately unreachable fake provider must never be instantiated.
        cls.ctx.db.set_config("generation",{"adapter":"openai_compatible","model":"offline-replay-only",
            "endpoint":"http://127.0.0.1:1","secret_ref":"env:V31_REPLAY_MUST_NOT_READ_SECRET"})

    @classmethod
    def tearDownClass(cls):
        cls.ctx.db.close()
        shutil.rmtree(cls.root,ignore_errors=True)

    def test_real_child_is_another_process_and_preserves_all_story_rows(self):
        result=replay_in_subprocess(self.ctx,self.book_id,self.requests)
        self.assertTrue(result["passed"],result)
        self.assertTrue(result["process_restart"])
        self.assertNotEqual(result["child"]["process_pid"],os.getpid())
        self.assertEqual(result["child"]["model_call_attempts"],0)
        self.assertEqual(result["child"]["worker_start_attempts"],0)
        self.assertEqual(result["before"],result["after"])
        self.assertEqual(result["child"]["before"],result["child"]["after"])
        self.assertEqual(set(result["before"]["tables"]),set(STATE_TABLES)|{"check_reports"})
        self.assertTrue(all(row["same_job"] and row["same_body"] and row["idempotent"] for row in result["child"]["chapters"]))
        self.assertFalse(result["child"]["real_effect"],"An offline replay is program evidence, not literary EFFECT")

    def test_wrong_original_body_hash_fails_without_model_call_or_mutation(self):
        requests=copy.deepcopy(self.requests);requests[0]["body_hash"]="0"*64
        result=replay_in_subprocess(self.ctx,self.book_id,requests)
        self.assertFalse(result["passed"])
        self.assertEqual(result["returncode"],1)
        self.assertTrue(result["zero_added"])
        self.assertEqual(result["child"]["model_call_attempts"],0)
        self.assertFalse(result["child"]["chapters"][0]["same_body"])

    def test_missing_request_is_rejected_before_new_job_or_worker(self):
        requests=copy.deepcopy(self.requests);requests[0]["request_id"]="not-an-existing-request"
        result=replay_in_subprocess(self.ctx,self.book_id,requests)
        self.assertFalse(result["passed"])
        self.assertTrue(result["zero_added"])
        self.assertEqual(result["child"]["model_call_attempts"],0)
        self.assertEqual(result["child"]["worker_start_attempts"],0)
        self.assertIn("existing delivered job",result["child"]["error"])

    def test_replaying_first_request_twice_cannot_stand_in_for_two_chapters(self):
        requests=[copy.deepcopy(self.requests[0]),copy.deepcopy(self.requests[0])]
        result=replay_in_subprocess(self.ctx,self.book_id,requests)
        self.assertFalse(result["passed"])
        self.assertTrue(result["zero_added"])
        self.assertIn("distinct requests/jobs",result["child"]["error"])

    def test_subprocess_is_hidden_bounded_and_does_not_receive_api_key_environment(self):
        before=snapshot_state(self.ctx.db,self.book_id)
        child={"passed":True,"process_pid":os.getpid()+10000,"model_call_attempts":0,"worker_start_attempts":0,
               "baseline_matches_parent":True,"before":before,"after":before}
        completed=subprocess.CompletedProcess(args=[],returncode=0,stdout=json.dumps(child),stderr="")
        with patch.dict(os.environ,{"DEEPSEEK_API_KEY":"synthetic-not-a-real-key","OPENAI_API_KEY":"synthetic-not-a-real-key"}), \
             patch("app.two_chapter_acceptance.subprocess.run",return_value=completed) as invoke:
            result=replay_in_subprocess(self.ctx,self.book_id,self.requests,timeout=23)
        args,options=invoke.call_args
        self.assertEqual(options["timeout"],23)
        self.assertTrue(options["capture_output"])
        self.assertEqual(options["creationflags"],getattr(subprocess,"CREATE_NO_WINDOW",0) if os.name=="nt" else 0)
        self.assertNotIn("DEEPSEEK_API_KEY",options["env"])
        self.assertNotIn("OPENAI_API_KEY",options["env"])
        self.assertIn("v31_replay_child.py",args[0][4])
        self.assertTrue(result["passed"])

    def test_timeout_is_a_failed_result_with_before_and_after_artifacts(self):
        with patch("app.two_chapter_acceptance.subprocess.run",side_effect=subprocess.TimeoutExpired(cmd="synthetic",timeout=2)):
            result=replay_in_subprocess(self.ctx,self.book_id,self.requests,timeout=2)
        self.assertFalse(result["passed"])
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["before"],result["after"])

    def test_child_start_failure_is_recorded_without_losing_state_evidence(self):
        with patch("app.two_chapter_acceptance.subprocess.run",side_effect=OSError("synthetic startup failure")):
            result=replay_in_subprocess(self.ctx,self.book_id,self.requests)
        self.assertFalse(result["passed"])
        self.assertIn("could not be executed",result["error"])
        self.assertEqual(result["before"],result["after"])


class ContinuityAndCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.root=tempfile.mkdtemp(prefix="novel-v31-context-")
        self.ctx=AppContext(self.root)
        self.ctx.db.set_config("generation",{**self.ctx.config_generation,"adapter":"mock"})
        self.memory=StoryMemory(self.ctx)
        self.book_id=self.memory.create_book("现代悬疑，主角陈默。第三人称限知。","合成连续性测试")["book"]["book_id"]

    def tearDown(self):
        self.ctx.db.close();shutil.rmtree(self.root,ignore_errors=True)

    def test_context_keeps_previous_full_body_continuity_and_pre_chapter_knowledge(self):
        previous={"chapter_no":1,"body":"修表匠把纸片放入抽屉，尚未核对登记。",
                  "continuity_note":{"new_facts":["纸片在抽屉"],"open_threads":["来历待核对"]}}
        context=_continuity_context(self.memory,self.ctx.db,self.book_id,"陈默去核对登记。",previous)
        self.assertEqual(context["previous_chapter"]["body"],previous["body"])
        self.assertEqual(context["previous_chapter"]["continuity_note"],previous["continuity_note"])
        self.assertIn("character_states_before",context)
        self.assertTrue(context["character_states_before"])
        self.assertIn("character_knowledge_before",context)
        self.assertEqual(context["before_memory_version"],self.memory.get_book(self.book_id)["memory_version"])

    def test_content_and_version_changes_are_detected_even_when_counts_stay_equal(self):
        now=now_iso();db=self.ctx.db;b=self.book_id
        db.execute("INSERT INTO canon_facts(fact_id,book_id,subject_id,predicate,value_json,source_json,created_at) VALUES(?,?,?,?,?,?,?)",
                   ("fact-one",b,"陈默","location",'"码头"',"{}",now))
        db.execute("INSERT INTO story_events(event_id,book_id,description,created_at) VALUES(?,?,?,?)",("event-one",b,"递过纸片",now))
        db.execute("INSERT INTO foreshadows(foreshadow_id,book_id,label,created_at,updated_at) VALUES(?,?,?,?,?)",("shadow-one",b,"登记矛盾",now,now))
        db.execute("INSERT INTO recent_summaries(book_id,chapter_no,summary,created_at) VALUES(?,?,?,?)",(b,1,"尚未核对",now))
        changes=[("books","memory_version=memory_version+1"),
                 ("canon_facts","version=version+1"),("character_states","version=version+1"),
                 ("story_events","description='已经核对'"),("foreshadows","status='advanced'"),
                 ("recent_summaries","summary='已经核对'")]
        for table,assignment in changes:
            with self.subTest(table=table):
                before=snapshot_state(db,b)
                db.execute(f"UPDATE {table} SET {assignment} WHERE book_id=?",(b,))
                after=snapshot_state(db,b)
                self.assertEqual(before["tables"][table]["row_count"],after["tables"][table]["row_count"])
                self.assertNotEqual(before["tables"][table]["sha256"],after["tables"][table]["sha256"])
                self.assertNotEqual(before["sha256"],after["sha256"])

    def test_first_failure_is_checkpointed_and_never_submits_second_directive(self):
        calls=[]
        class FakeStyle:
            def __init__(self,ctx):pass
            def confirm_candidate(self,*args,**kwargs):
                return {"snapshot":{"snapshot_id":"synthetic-dev-snapshot"},"profile":{"core_rules":[]}}
            def _source_map(self,book_id):return {}
        class FakeWorkflow:
            def __init__(self,ctx):pass
            def submit(self,*args,**kwargs):
                calls.append((args,kwargs));return {"job":{"job_id":"first-failed-job"}}
            def cancel(self,*args):pass
        failed={"state":"NEEDS_RECOVERY","generation_calls":{"used":3,"limit":60},"revision_rounds_used":0,
                "error":{"code":"MODEL_SCHEMA_INVALID","stage":"check","user_message":"synthetic failure"}}
        with patch("app.two_chapter_acceptance.PROJECT_ROOT",Path(self.root)), \
             patch("app.two_chapter_acceptance.require_qualification"), \
             patch("app.two_chapter_acceptance.current_qualification",return_value={"qualified":True,"fingerprint":"synthetic"}), \
             patch("app.two_chapter_acceptance.config_for_stage",return_value={"adapter":"openai_compatible"}), \
             patch("app.two_chapter_acceptance.StyleService",FakeStyle), \
             patch("app.two_chapter_acceptance.ChapterWorkflow",FakeWorkflow), \
             patch("app.two_chapter_acceptance._wait",return_value=failed):
            result=run_real_two_chapters(self.ctx,self.book_id,{"passed":True,"candidate_hash":"synthetic","profile_version":1})
        self.assertFalse(result["passed"])
        self.assertEqual(len(calls),1)
        self.assertEqual(result["blocked_stage"],"check")
        checkpoint=Path(result["checkpoint_path"])
        self.assertTrue(checkpoint.is_relative_to(Path(self.root)))
        stored=json.loads(checkpoint.read_text(encoding="utf-8"))
        self.assertEqual(len(stored["chapters"]),1)
        self.assertEqual(stored["chapters"][0]["error"]["code"],"MODEL_SCHEMA_INVALID")


if __name__=="__main__":unittest.main()
