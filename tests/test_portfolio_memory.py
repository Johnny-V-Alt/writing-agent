import tempfile,unittest
from app.config import AppContext
from app.story.memory import StoryMemory
from app.story.provenance import index_operation,invalidate,evidence_view,require_current
from app.story.context_trace import title_findings,repair_heading,candidate
from app.story.workflow import ChapterWorkflow
from app.providers.base import classify_envelope,GenerateResult
from app.prompts import build_messages
from app.errors import AppError
from app.util import now_iso,sha256_text,json_dumps

class PortfolioMemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.ctx=AppContext(self.tmp.name);self.addCleanup(self.tmp.cleanup);self.addCleanup(self.ctx.db.close)
        self.db=self.ctx.db;n=now_iso()
        self.db.execute("INSERT INTO books(book_id,title_working,created_at,updated_at) VALUES('b','公开合成',?,?)",(n,n))
        self.body="陈默把铜钥匙交给老周。"
        self.db.execute("INSERT INTO chapters(chapter_id,book_id,chapter_no,revision,title,body,body_hash,style_snapshot_id,memory_version,continuity_json,check_report_id,counts_json,created_at) VALUES('c','b',1,1,'交接',?,?,'dev',1,'{}','r','{}',?)",(self.body,sha256_text(self.body),n))
    def test_heading_reproduces_historical_error(self):
        self.assertTrue(title_findings("第一章：码头的等待",2))
        self.assertFalse(title_findings("第二章：码头的等待",2))
        self.assertFalse(title_findings("码头的等待",2))

    def test_extraction_context_trace_records_actual_entity_versions(self):
        from types import SimpleNamespace
        from app.story.context_trace import record
        from app.util import json_loads
        entities=[{'character_id':'chen','name':'陈默','version':2,'state':{'location':'码头'}}]
        resolved=SimpleNamespace(budget_record=lambda:{'output_reserve':1000},messages=[])
        record(self.db,{'job_id':'j','book_id':'b','base_memory_version':1},'extract',{'entities':entities},resolved)
        payload=json_loads(self.db.q1("SELECT payload_json FROM audit_events WHERE event_type='context_manifest'")[0],{})
        self.assertEqual(payload['entities'],entities);self.assertEqual(payload['memory'],{})
    def test_verified_evidence_has_exact_revision_and_span(self):
        with self.db.transaction() as c:index_operation(c,'b','c',1,self.body,{'validation':'verified','target_id':'chen','after':{'predicate':'owner','epistemic':'objective'},'evidence':[{'start':0,'end':len(self.body)}]},1)
        e=evidence_view(self.db,'b')[0];self.assertEqual(e['kind'],'ownership');self.assertEqual(e['chapter_revision'],1);self.assertEqual(e['evidence'][0]['text'],self.body)
    def test_missing_evidence_is_unknown_not_active(self):
        with self.db.transaction() as c:index_operation(c,'b','c',1,self.body,{'validation':'verified'},1)
        self.assertEqual(evidence_view(self.db,'b'),[])
        self.assertEqual(self.db.q1("SELECT status FROM memory_evidence")[0],'unknown')
    def test_failed_transaction_does_not_publish_memory(self):
        with self.assertRaises(RuntimeError):
            with self.db.transaction() as c:
                index_operation(c,'b','c',1,self.body,{'validation':'verified','evidence':[{'start':0,'end':2}]},1)
                raise RuntimeError('injected commit failure')
        self.assertEqual(evidence_view(self.db,'b'),[])
    def test_revision_blocks_stale_recall_and_preserves_old_text(self):
        old=self.db.q1("SELECT body FROM chapters WHERE chapter_id='c'")[0]
        m=StoryMemory(self.ctx);m.revise_chapter('c','更正归属',new_body='铜钥匙仍在陈默手中。')
        with self.assertRaises(AppError):m.retrieve_bundle(m.get_book('b'),{},'铜钥匙归属')
        self.assertEqual(old,self.body)
        self.assertEqual(self.db.q1("SELECT revision FROM chapters WHERE chapter_id='c'")[0],2)

    def test_scene_payload_is_classified_without_widening_authorization(self):
        workflow=ChapterWorkflow(self.ctx)
        payload=workflow._scene_payload({'book_id':'b'},{'user_text':'核对铜钥匙','brief':{},'bundle':{},'style_pack':{}},
            {'job_id':'j','book_id':'b','request_id':'r','chapter_no':2},
            {'scene_id':'s','goal':'核对','target_chars':800}, {'location':'码头','characters':[{'name':'陈默'}]}, {},set())
        envelope=classify_envelope({'stage':'draft','payload':payload,'messages':build_messages('draft',payload)})
        self.assertEqual(envelope.unknown_fields,[])
        self.assertIn('novel_memory',envelope.categories)
        payload['unclassified_private_material']='仍需明确分类'
        self.assertIn('unknown_data',classify_envelope({'stage':'draft','payload':payload}).categories)

    def test_title_repair_changes_only_explicit_ordinal(self):
        self.assertEqual(repair_heading('第一章：码头的等待',2),'第2章：码头的等待')
        self.assertEqual(repair_heading('码头的等待',2),'码头的等待')

    def test_title_edit_preserves_prose_evidence_and_updates_delivery(self):
        with self.db.transaction() as c:index_operation(c,'b','c',1,self.body,{'validation':'verified','evidence':[{'start':0,'end':len(self.body)}]},1)
        self.db.execute("INSERT INTO delivery_outbox(delivery_id,job_id,book_id,chapter_id,payload_json,status,created_at) VALUES('d','j','b','c',?,'pending',?)",(json_dumps({'title':'交接','body':self.body}),now_iso()))
        StoryMemory(self.ctx).revise_chapter('c','改标题',new_title='钥匙')
        self.assertEqual(evidence_view(self.db,'b')[0]['chapter_revision'],2)
        self.assertIsNone(self.db.q1("SELECT * FROM memory_rebuilds WHERE book_id='b'"))
        self.assertEqual(StoryMemory(self.ctx).get_delivery('d')['title'],'钥匙')

    def test_commit_replay_precedes_stale_version_check_but_rejects_changed_payload(self):
        payload={'book_id':'b','request_id':'r','title':'交接','body_hash':sha256_text(self.body)}
        self.db.execute("UPDATE books SET memory_version=2 WHERE book_id='b'")
        self.db.execute("INSERT INTO delivery_outbox(delivery_id,job_id,book_id,chapter_id,payload_json,status,created_at) VALUES('d','j','b','c',?,'pending',?)",(json_dumps(payload),now_iso()))
        m=StoryMemory(self.ctx)
        args=('b',0,'交接',self.body,{}, {'operations':[]},'dev','report',{},'r','j')
        self.assertEqual(m.commit_chapter(*args),payload)
        with self.assertRaises(AppError) as failure:m.commit_chapter('b',0,'不同标题',self.body,{}, {},'dev','report',{},'r','j')
        self.assertEqual(failure.exception.code,'IDEMPOTENCY_CONFLICT')

    def test_raw_draft_candidate_is_kept_separate_from_canon(self):
        candidate(self.db,{'job_id':'j','revision_rounds_used':0},'draft',GenerateResult(text='第一章\n候选文本'))
        self.assertEqual(self.db.q1('SELECT COUNT(*) FROM candidate_revisions')[0],1)
        self.assertEqual(self.db.q1('SELECT body FROM chapters')[0],self.body)

    def test_nonobjective_character_state_never_overwrites_reality(self):
        m=StoryMemory(self.ctx)
        for epistemic in ('dream','plan','negation','counterfactual','hypothetical'):
            op={'op':'add','entity_type':'character_state','target_id':'new-'+epistemic,'after':{'name':'陈默','state':{'alive':False}},'epistemic':epistemic,'evidence':[{'text':self.body}]}
            delta=m.validate_delta(self.body,{'book_id':'b','operations':[op]})
            self.assertEqual(delta['operations'],[],epistemic)
            self.assertTrue(delta['rejected'],epistemic)

    def test_quality_context_retains_all_core_constraints(self):
        facts=[{'fact_id':str(i)} for i in range(25)]
        self.assertEqual(ChapterWorkflow._quality_memory({'core_facts':facts})['core_facts'],facts)

    def test_scene_prompt_has_one_title_and_actual_scene_target(self):
        first=build_messages('draft',{'scene_only':True,'scene_index':1,'chapter_no':2,'target_chars':700})
        second=build_messages('draft',{'scene_only':True,'scene_index':2,'chapter_no':2,'target_chars':800,'previous_body':'老周停在柜台旁。'})
        self.assertIn('第2章 标题',first[0]['content'])
        self.assertIn('目标约 700 字',first[0]['content'])
        self.assertNotIn('2000-3000',first[0]['content'])
        self.assertIn('禁止章标题',second[0]['content'])
        self.assertIn('老周停在柜台旁。',str(second))

    def test_claim_projection_retains_holder_time_and_exact_checked_roles(self):
        claim={'claim_id':'claim-owner','subject':{'id':'key','name':'铜钥匙'},
               'relation':{'predicate':'owner','agent_id':'chen','patient_id':'zhou','object_ids':['key']},
               'typed_value':{'kind':'string','value':'老周'},'epistemic':'belief','holder_id':'chen',
               'effective_time':{'scope':'chapter_end','chapter_no':1,'label':'周一上午'}}
        operation={'validation':'verified','verified_claims':[claim],'claims':[{'claim_id':'claim-owner','status':'supported',
            'receipt_id':'receipt-test','evidence':[{'start':0,'end':len(self.body),'artifact_hash':sha256_text(self.body)}]}]}
        with self.db.transaction() as c:index_operation(c,'b','c',1,self.body,operation,1)
        row=evidence_view(self.db,'b')[0]
        self.assertEqual((row['kind'],row['subject'],row['holder'],row['epistemic']),('ownership','key','chen','belief'))
        import json
        self.assertEqual(json.loads(row['value_json'])['claim'],claim)
        self.assertEqual(json.loads(row['time_json'])['label'],'周一上午')

    def test_mismatched_body_hash_cannot_become_active_evidence(self):
        with self.db.transaction() as c:index_operation(c,'b','c',1,self.body,{'validation':'verified','evidence':[{'start':0,'end':2,'artifact_hash':'0'*64}]},1)
        self.assertEqual(evidence_view(self.db,'b'),[])

    def test_participation_does_not_grant_character_knowledge(self):
        self.db.execute("INSERT INTO character_states VALUES('chen','b','陈默','[]','{}',1,'active',?)",(now_iso(),))
        self.db.execute("INSERT INTO story_events(event_id,book_id,chapter_no,chapter_id,description,actors_json,narrative_order,epistemic,evidence_json,created_at) VALUES('event','b',1,'c','陈默在场但没听见谈话','[\"陈默\"]',1,'objective','[]',?)",(now_iso(),))
        bundle=StoryMemory(self.ctx).retrieve_bundle(StoryMemory(self.ctx).get_book('b'),{},'陈默')
        self.assertEqual(bundle['character_knowledge']['陈默']['known_event_ids'],[])

    def test_context_compaction_preserves_unique_facts_and_source_positions(self):
        from app.story.context_budget import compact_memory
        unique={'fact_id':'unique','value':False};duplicate={'fact_id':'key','value':'老周'}
        memory={'core_facts':[duplicate],'facts':[duplicate,unique],
                'provenance':[{'chapter_revision':2,'body_hash':'hash','evidence':[{'start':20,'end':220,'text':'字'*200}]}]}
        compact,changes=compact_memory(memory)
        self.assertEqual(compact['facts'],[unique]);self.assertEqual(compact['core_facts'],[duplicate])
        self.assertEqual(len(memory['provenance'][0]['evidence'][0]['text']),200)
        span=compact['provenance'][0]['evidence'][0];self.assertEqual((span['start'],span['end']),(20,220));self.assertTrue(span['preview_only']);self.assertTrue(changes)

    def test_new_item_metadata_and_chapter_reach_independent_verifier(self):
        self.db.execute("INSERT INTO character_states VALUES('zhou','b','老周','[]','{}',1,'active',?)",(now_iso(),))
        captured=[]
        def verifier(requests):
            captured.extend(requests)
            return {'claims':{r['claim_id']:{'status':'supported','evidence':[],'receipt_id':'test-contract-only'} for r in requests}}
        delta={'book_id':'b','chapter_no':3,'operations':[{'op':'add','entity_type':'canon_fact','target_id':'key-owner','before_version':None,
            'after':{'subject_id':'key','subject_name':'铜钥匙','subject_kind':'item','predicate':'owner','value':'老周','knowledge_holder':'老周'},
            'epistemic':'objective','evidence':[{'text':self.body}]}]}
        result=StoryMemory(self.ctx).validate_delta(self.body,delta,verifier=verifier)
        self.assertTrue(captured,result)
        self.assertEqual(captured[0]['subject']['name'],'铜钥匙')
        self.assertEqual(captured[0]['relation']['predicate'],'owner')
        self.assertEqual(captured[0]['holder_id'],'zhou')
        self.assertEqual(captured[0]['effective_time']['chapter_no'],3)

    def test_extract_uses_actual_job_chapter_even_if_model_omits_it(self):
        workflow=ChapterWorkflow(self.ctx);workflow._call_json=lambda *args,**kwargs:{'operations':[]}
        result=workflow._extract({'book_id':'b'},{'bundle':{}},self.body,{'chapter_no':4,'job_id':'j','request_id':'r','base_memory_version':3})
        self.assertEqual(result['chapter_no'],4)

    def test_model_cannot_choose_routing_identity_or_final_body_hash(self):
        workflow=ChapterWorkflow(self.ctx)
        workflow._call_json=lambda *a,**k:{'operations':[],'book_id':'other-book','chapter_no':99,
            'request_id':'other-request','base_memory_version':999,'final_body_hash':'fake'}
        result=workflow._extract({'book_id':'b'},{'bundle':{}},self.body,
            {'chapter_no':4,'job_id':'j','request_id':'r','base_memory_version':3})
        self.assertEqual((result['book_id'],result['chapter_no'],result['request_id'],result['base_memory_version']),('b',4,'r',3))
        self.assertEqual(result['final_body_hash'],sha256_text(self.body))

    def test_stage_thinking_does_not_change_verifier_or_endpoint(self):
        from app.providers.runtime import config_for_stage
        self.db.set_config('generation',{'adapter':'openai_compatible','model':'test','endpoint':'https://example.invalid',
            'thinking_protocol':'deepseek','thinking':'enabled','stage_thinking':{'extract':{'thinking':'disabled'}}})
        self.assertEqual(config_for_stage(self.db,'extract')['thinking'],'disabled')
        self.assertEqual(config_for_stage(self.db,'memory_verify')['thinking'],'enabled')
        self.assertEqual(config_for_stage(self.db,'extract')['endpoint'],'https://example.invalid')

    def test_failed_review_cache_cannot_revive_an_older_pass(self):
        workflow=ChapterWorkflow(self.ctx)
        for status in ('pass','fail'):
            self.db.audit('check_model_cache',{'body_hash':'hash','deps_hash':'deps','model_report':{'dimensions':{'continuity':status,'direction':'pass','authorization':'pass'}}},'b')
        self.assertIsNone(workflow._check_model_cache('b','hash','deps'))

    def test_minor_label_keeps_local_evidence_when_critical_dimension_fails(self):
        from app.story.checks import merge_model_report,program_checks
        program=program_checks(body=self.body,title='交接',brief={'must_happen':[],'must_not_happen':[]},user_text='',authorized_types=[],chapter_policy={'soft_min_chars':1,'soft_max_chars':3000},reuse={'findings':[]})
        model={'dimensions':{'continuity':'fail','authorization':'pass'},'findings':[{'finding_id':'q-minor','checker':'model','category':'continuity','severity':'minor','status':'open','evidence':[{'text':self.body,'start':0,'end':len(self.body)}],'explanation':'携带位置改变缺少交代','suggested_minimal_fix':'统一持有位置','constraint_or_memory_ids':[],'resolution_evidence':[]}]}
        merged=merge_model_report(program,model)
        blockers=[r for r in merged['findings'] if r['category']=='continuity' and r['severity']=='hard']
        self.assertTrue(blockers)
        self.assertTrue(blockers[0]['evidence'])
        self.assertEqual(merged['dimensions']['continuity'],'fail')

    def test_recent_summary_tail_is_always_latest_after_compaction(self):
        from app.story.context_budget import compact_memory
        memory,_=compact_memory({'recent_summaries':[{'chapter_no':4,'summary':'最新'},{'chapter_no':3,'summary':'次新'},{'chapter_no':2,'summary':'旧'}]})
        self.assertEqual(memory['recent_summaries'][-1]['chapter_no'],4)

    def test_local_revision_does_not_revert_a_fixed_fact_for_optional_warning(self):
        from app.story.workflow import revise_affected_scenes
        scene={'scene_id':'s','body':'老周在十点前离开。','title_hint':'第1章','observed_end_state':{},'base_state_hash':'','body_hash':'old'}
        issue={'finding_id':'time','category':'continuity','severity':'hard','status':'open','explanation':'时间不一致',
               'evidence':[{'scene_id':'s','text':'十点前'}],'suggested_minimal_fix':'改为十点后'}
        before={'dimensions':{'continuity':'fail','style_rhetoric':'pass'},'findings':[issue]}
        after={'dimensions':{'continuity':'pass','style_rhetoric':'warn'},'findings':[],'hard':0,'major':0}
        result=revise_affected_scenes([issue],{'scene_drafts':[scene],'body':scene['body'],'title':'第1章','report':before,'rounds_used':0},
            revise_scene=lambda *args:'老周在十点后离开。',recheck=lambda *args:after)
        self.assertFalse(result['reverted']);self.assertIn('十点后',result['body'])
        self.assertEqual(result['report']['dimensions']['style_rhetoric'],'warn')

    def test_deterministic_length_is_not_overwritten_by_model_unknown(self):
        from app.story.checks import merge_model_report,program_checks
        program=program_checks(body=self.body,title='交接',brief={},user_text='',authorized_types=[],chapter_policy={'soft_min_chars':1,'soft_max_chars':3000},reuse={'findings':[]})
        actual=program['dimensions']['length']
        self.assertEqual(merge_model_report(program,{'dimensions':{'length':'unknown'}})['dimensions']['length'],actual)

    def test_current_qualification_is_checked_at_commit_not_only_at_submit(self):
        self.db.set_config('generation',{'adapter':'openai_compatible','model':'real-not-qualified','endpoint':'https://example.invalid','execution_location':'remote'})
        with self.assertRaises(AppError) as failure:
            StoryMemory(self.ctx).commit_chapter('b',0,'新章',self.body,{}, {'operations':[]},'dev','report',{},'r','j')
        self.assertEqual(failure.exception.code,'MODEL_QUALIFICATION_REQUIRED')
        self.assertEqual(self.db.q1('SELECT COUNT(*) FROM chapters')[0],1)
