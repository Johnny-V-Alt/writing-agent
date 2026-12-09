import unittest,tempfile,json
from unittest.mock import patch
from types import SimpleNamespace
from app.config import AppContext
from app.errors import AppError
from app.story.review_status import finding_status
from app.story.verification import review_quality
from app.story.checks import program_checks,merge_model_report,issues_for_revision
from app.story.context_trace import provider_result
from app.providers.openai_compat import OpenAICompatProvider
from app.providers.base import GenerateRequest,EgressGate


class ReviewProtocolTests(unittest.TestCase):
    def test_false_program_forbidden_hit_clears_only_after_body_bound_independent_review(self):
        from app.story.verification import verify_plot
        body='小甲计划明天去仓库，今天仍留在店里。'
        constraints=[{'constraint_id':'f','kind':'must_not_happen','description':'今天实际到达仓库'}]
        program=program_checks(body=body,title='等待',brief={'must_not_happen':constraints},user_text='',authorized_types=[],chapter_policy={'soft_min_chars':1,'soft_max_chars':3000},reuse={})
        program['constraints']['must_not_happen'][0]['status']='unmet'
        program['findings'].append({'finding_id':'lexical-f','checker':'program','category':'authorization','severity':'hard','status':'open','constraint_or_memory_ids':['f'],'evidence':[],'explanation':'预检疑似发生','suggested_minimal_fix':'核查','resolution_evidence':[]})
        program['dimensions'].update(direction='fail',authorization='fail')
        verdict=verify_plot(lambda *a:{'constraints':[{'constraint_id':'f','status':'met','explanation':'全文只出现明日计划，当天没有到达。','evidence':[]}]},body,constraints,{},[])['constraints']['f']
        model={'dimensions':{'authorization':'pass','continuity':'pass'},'constraints':[verdict],'findings':[],'impact_events':{}}
        merged=merge_model_report(program,model,body)
        self.assertEqual(merged['dimensions']['direction'],'pass');self.assertEqual(merged['dimensions']['authorization'],'pass')
        self.assertEqual(merged['hard'],0);self.assertEqual(program['findings'][-1]['status'],'open')
        self.assertEqual(merge_model_report(program,model,body+'小甲随后到了仓库。')['dimensions']['direction'],'unknown')

    def test_independent_forbidden_violation_keeps_located_repair_target(self):
        from app.story.verification import verify_plot
        body='小甲今天走进仓库。';constraint={'constraint_id':'f','kind':'must_not_happen','description':'今天到仓库'}
        program=program_checks(body=body,title='到达',brief={'must_not_happen':[constraint]},user_text='',authorized_types=[],chapter_policy={'soft_min_chars':1,'soft_max_chars':3000},reuse={})
        program['constraints']['must_not_happen'][0]['status']='unknown'
        program['findings']=[f for f in program['findings'] if f['category']!='authorization']
        verdict=verify_plot(lambda *a:{'constraints':[{'constraint_id':'f','status':'unmet','explanation':'确实到达。','evidence':[{'text':body}]}]},body,[constraint],{},[])['constraints']['f']
        merged=merge_model_report(program,{'dimensions':{'authorization':'pass'},'constraints':[verdict],'findings':[]},body)
        self.assertEqual(merged['dimensions']['authorization'],'fail')
        self.assertTrue(any(f['category']=='authorization' and f['evidence'] and f['status']=='open' for f in merged['findings']))

    def test_nonoccurrence_is_not_a_grant_and_cannot_be_reused_for_other_body(self):
        from app.story.verification import verify_impact
        from app.story.provenance import valid_impact_absence
        body='小甲梦见小乙死了，醒来小乙正在做饭。';candidates=[{'event_id':'e','description':'小乙现实死亡'}]
        result=verify_impact(lambda *a:{'events':[{'event_id':'e','status':'not_applicable','explanation':'死亡仅为梦境，现实人物活着。','evidence':[]}]},body,[],{},candidates)
        event=result['events']['e'];self.assertEqual(result['dimensions']['authorization'],'pass')
        self.assertTrue(valid_impact_absence(event,body));self.assertIsNone(event['grant_id'])
        self.assertFalse(valid_impact_absence(event,body+'小乙后来死亡。'))
        for bad in ({'explanation':''},{'evidence':[{'text':'不存在的引文'}]}):
            item={'event_id':'e','status':'not_applicable','explanation':'只有梦境。','evidence':[],**bad}
            self.assertEqual(verify_impact(lambda *a:{'events':[item]},body,[],{},candidates)['dimensions']['authorization'],'unknown')

    def test_aggregate_authorization_pass_cannot_clear_uncovered_impact_candidate(self):
        body='小甲收起纸条。'
        program=program_checks(body=body,title='纸条',brief={},user_text='',authorized_types=[],chapter_policy={'soft_min_chars':1,'soft_max_chars':3000},reuse={})
        program['findings'].append({'finding_id':'e','checker':'program','category':'authorization','severity':'hard','status':'open','constraint_or_memory_ids':[],'evidence':[],'explanation':'疑似高影响事件','suggested_minimal_fix':'核查','resolution_evidence':[]})
        merged=merge_model_report(program,{'dimensions':{'authorization':'pass'},'findings':[],'impact_events':{}},body)
        self.assertEqual(merged['dimensions']['authorization'],'unknown')
        self.assertGreater(merged['major'],0)

    def test_exact_status_aliases_do_not_treat_unfixed_as_fixed(self):
        for value in ('unresolved','unfixed','unmet','remaining','not_fixed'):
            self.assertEqual(finding_status(value),'open')
        self.assertEqual(finding_status('resolved'),'fixed')
        self.assertEqual(finding_status('unknown'),'unknown')
        self.assertEqual(finding_status('not_false'),'unknown')

    def test_stage_parsing_keeps_unresolved_finding_open(self):
        body='小甲把钥匙交了两次。'
        result=review_quality(lambda *a:{'dimensions':{'continuity':'fail'},'findings':[
            {'category':'continuity','severity':'hard','status':'unresolved','evidence':[{'text':body}],
             'explanation':'重复交付','suggested_minimal_fix':'保留一次交付'}]},body,{})
        self.assertEqual(result['findings'][0]['status'],'open')

    def test_failed_dimension_with_unknown_finding_keeps_local_repair_evidence(self):
        body='小甲把钥匙交了两次。'
        program=program_checks(body=body,title='交接',brief={},user_text='',authorized_types=[],
            chapter_policy={'soft_min_chars':1,'soft_max_chars':3000},reuse={})
        model={'dimensions':{'continuity':'fail','authorization':'pass'},'findings':[
            {'finding_id':'q','checker':'model','category':'continuity','severity':'hard','status':'unknown',
             'evidence':[{'text':body,'start':0,'end':len(body)}],'explanation':'交付发生两次','suggested_minimal_fix':'保留一次'}]}
        report=merge_model_report(program,model,body)
        self.assertEqual(report['dimensions']['continuity'],'fail')
        self.assertTrue(any(f['evidence'] for f in issues_for_revision(report)))

    def test_truncated_provider_response_preserves_usage_and_actual_cap(self):
        with tempfile.TemporaryDirectory() as directory:
            ctx=AppContext(directory)
            try:
                provider=OpenAICompatProvider({'endpoint':'http://127.0.0.1:1','execution_location':'local','model':'test',
                    'tested_context_tokens':32768,'declared_context_tokens':32768,'max_output_tokens':8192},EgressGate(ctx.db))
                response={'model':'test','choices':[{'finish_reason':'length','message':{'content':'{"findings":['}}],
                    'usage':{'prompt_tokens':1200,'completion_tokens':8192,'completion_tokens_details':{'reasoning_tokens':8100}}}
                request=GenerateRequest(stage='quality_review',messages=[{'role':'user','content':'检查公开故事'}],
                    payload={'body':'小甲收好钥匙。'},max_output_tokens=8192)
                with patch('app.providers.openai_compat.http_json',return_value=response):
                    with self.assertRaises(AppError) as caught:provider.generate(request)
                error=caught.exception
                self.assertEqual(error.code,'MODEL_OUTPUT_TRUNCATED')
                self.assertEqual(error.detail['usage']['output_tokens'],8192)
                self.assertEqual(error.detail['usage']['thinking_tokens'],8100)
                self.assertEqual(error.detail['sent_output_tokens'],8192)
                provider_result(ctx.db,{'job_id':'j','book_id':None},request,error=error,wall_ms=20)
                row=json.loads(ctx.db.q1("SELECT payload_json FROM audit_events WHERE event_type='provider_call_result'")[0])
                self.assertEqual(row['usage']['content_tokens'],92)
                self.assertEqual(row['sent_output_tokens'],8192)
                self.assertEqual(row['finish_reason'],'length')
                self.assertNotIn('content',row)
            finally:ctx.db.close()
