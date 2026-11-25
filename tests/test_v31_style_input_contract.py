from __future__ import annotations
import copy
import json
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch
from app.config import AppContext
from app.providers.base import GenerateResult
from app.story.memory import StoryMemory
from app.style.evaluation import review_rules
from app.style.service import StyleService, _normalize_rule
from app.util import json_dumps, sha256_text


class StyleInputContractTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(tempfile.mkdtemp(prefix='novel-style-contract-'))
        self.ctx=AppContext(str(self.root));self.style=StyleService(self.ctx)
        self.book=StoryMemory(self.ctx).create_book('现代悬疑，第三人称限知。')['book']['book_id']

    def tearDown(self):
        self.ctx.db.close();shutil.rmtree(self.root,ignore_errors=True)

    @staticmethod
    def chunk(i,text,sid='source'):
        return {'chunk_id':f'c{i}','source_revision_id':sid,'text':text,'text_sha256':sha256_text(text),
                'pov':'first','functions_json':'["inner"]','retrieval_eligible':1,
                'tones_json':'[]','start':0,'end':len(text)}

    def test_samples_cover_source_ends_and_report_real_nonspace_coverage(self):
        chunks=[self.chunk(i,f'这是第{i}段经历，前后事件不可替换。',f's{i//4}') for i in range(8)]
        samples,coverage=self.style._profile_samples(chunks,char_budget=8000)
        self.assertEqual({s['chunk_id'] for s in samples},{c['chunk_id'] for c in chunks})
        self.assertTrue(all(c['coverage_ratio']==1 for c in coverage.values()))
        limited,stats=self.style._profile_samples(chunks,char_budget=len(chunks[0]['text'])*6)
        # First/middle/last of BOTH sources precede their extra internal chunk.
        self.assertEqual([s['chunk_id'] for s in limited],['c0','c4','c2','c6','c3','c7'])
        self.assertTrue(all(c['coverage_ratio']<1 and c['uncovered_reason'] for c in stats.values()))
        self.assertTrue(all(s['text'].endswith('。') for s in limited))

    def test_long_unbroken_sentence_is_omitted_instead_of_cut_in_half(self):
        samples,coverage=self.style._profile_samples([self.chunk(1,'甲'*500+'。')],char_budget=100)
        self.assertEqual(samples,[])
        self.assertEqual(coverage['source']['selected_nonspace_chars'],0)

    def test_complete_general_rule_does_not_trigger_forced_author_mechanism(self):
        rule={'kind':'general_support','pattern':'具体物件描写','technique_steps':[],
              'avoid_overgeneralization':[],'counterevidence_search':'该段不支持更复杂机制'}
        self.assertEqual(self.style._profile_missing_fields({'core_rules':[rule],'substyles':[]}),[])
        contract=self.style._profile_output_contract()
        self.assertIn('general_support可以',contract['classification_policy'])
        required=contract['required_output']['properties']['core_rules']['items']['required']
        self.assertTrue({'kind','pattern','technique_steps','avoid_overgeneralization','counterevidence_search'}.issubset(required))

    def test_legacy_rule_normalization_keeps_executable_mechanism_and_limits(self):
        text='先把不同结果逐项摆出，随后才作判断。'
        chunk=self.chunk(1,text)
        raw={'rule_id':'r','instruction':'先比较再判断','kind':'author_pattern','pattern':'比较结果后作限定判断',
             'technique_steps':['比较两次结果','只对该条件下结论'],'avoid_overgeneralization':['不适用纯追逐场面'],
             'counterevidence_search':'检查了相邻句，未外推到所有叙述','evidence':[{'artifact_id':'c1',
             'artifact_hash':chunk['text_sha256'],'start':0,'end':len(text),'artifact_type':'sample'}]}
        normalized=_normalize_rule(raw,0,{}, {'c1':chunk})
        self.assertEqual(normalized['technique_steps'],raw['technique_steps'])
        self.assertEqual(normalized['avoid_overgeneralization'],raw['avoid_overgeneralization'])
        self.assertEqual(normalized['kind'],'author_pattern')
        self.assertEqual(normalized['semantic_support'],'not_run')

    def test_structure_repair_is_bounded_and_keeps_original_samples(self):
        chunks=[self.chunk(0,'先交代事件经过，然后才回头评论。')]
        seen=[];test=self
        class Provider:
            provider_id='test_real_seam';config={'tested_context_tokens':32768,'max_output_tokens':2048}
            def generate(self,req):
                seen.append(req)
                row={'rule_id':'r','dimension':'inner','instruction':'先经过后评论','supports':[{
                    'source_revision_id':'source','chunk_id':'c0','quote':chunks[0]['text']}]}
                if len(seen)==2:row.update(kind='general_support',pattern='先经过后评论',technique_steps=[],
                    avoid_overgeneralization=[],counterevidence_search='暂不主张作者特有')
                parsed={'core_rules':[row],'substyles':[]}
                return GenerateResult(text=json_dumps(parsed),parsed=parsed)
        with patch('app.style.service.get_generation',return_value=Provider()), \
             patch.object(StyleService,'_analyze_corpus',return_value={'pov':'first'}), \
             patch('app.style.evaluation.review_rules',side_effect=lambda ctx,rules,*a:rules):
            out=self.style._infer_profile(self.book,chunks,{'median_sentence_chars':20,'dialogue_char_ratio':0})
        self.assertEqual(len(seen),2)
        self.assertEqual(out['induction']['structure_repair_calls'],1)
        self.assertEqual(seen[0].payload['sample_chunks'],seen[1].payload['sample_chunks'])
        repair=seen[1].payload['candidates']['structure_repair']
        self.assertTrue(repair['missing_or_invalid_fields'])
        self.assertIn('general_support可以合法保留',repair['instruction'])
        self.assertEqual(out['core_rules'][0]['kind'],'general_support')

    def test_actual_profile_request_schema_is_not_mistaken_for_author_provenance(self):
        from app.providers.base import classify_envelope, authorize
        from app.prompts import build_messages
        chunks=[self.chunk(0,'先交代事件经过，然后才回头评论。')]
        seen=[]
        class Provider:
            provider_id='test_real_seam';config={'tested_context_tokens':32768,'max_output_tokens':2048}
            def generate(self,req):
                seen.append(req)
                row={'rule_id':'r','dimension':'inner','instruction':'先经过后评论','kind':'general_support',
                    'pattern':'先经过后评论','technique_steps':[],'avoid_overgeneralization':[],
                    'counterevidence_search':'不主张作者独有','supports':[{'source_revision_id':'source',
                    'chunk_id':'c0','quote':chunks[0]['text']}]}
                parsed={'core_rules':[row],'substyles':[]}
                return GenerateResult(text=json_dumps(parsed),parsed=parsed)
        with patch('app.style.service.get_generation',return_value=Provider()), \
             patch.object(StyleService,'_analyze_corpus',return_value={'pov':'first'}), \
             patch('app.style.evaluation.review_rules',side_effect=lambda ctx,rules,*a:rules):
            self.style._infer_profile(self.book,chunks,{'median_sentence_chars':20,'dialogue_char_ratio':0})
        self.assertEqual(len(seen),1)
        req=seen[0]
        schema_text=req.payload['candidates']['return_contract']['required_output']
        self.assertIsInstance(schema_text,str)
        self.assertEqual(json.loads(schema_text),self.style._profile_output_contract()['required_output'])
        def envelope(payload):
            return classify_envelope({'stage':'style_profile','book_id':self.book,'payload':payload,
                'messages':build_messages('style_profile',payload)},provider_id='openai_compatible',
                model_id='test-model',endpoint='https://api.deepseek.com',execution_location='remote')
        actual=envelope(req.payload)
        self.assertEqual(actual.source_revision_ids,['source'])
        self.assertNotIn('unknown_data',actual.categories)
        grant={'provider_id':'openai_compatible','model_id':'test-model','endpoint':'https://api.deepseek.com',
            'stages_json':['style_profile'],'data_categories_json':actual.categories,'allow_raw_excerpt':True,
            'scope':json_dumps({'book_ids':[self.book],'source_revision_ids':['source']})}
        self.assertEqual(authorize(actual,grant),'allow')
        # A real new source remains structured and must still be rejected.
        extra=copy.deepcopy(req.payload)
        extra['sample_chunks'].append({'chunk_id':'outside','source_revision_id':'not-authorized','text':'另一篇实际样文。'})
        self.assertIn('not-authorized',envelope(extra).source_revision_ids)
        self.assertEqual(authorize(envelope(extra),grant),'deny')
        # Reproduce the old failure: the schema property object was falsely
        # interpreted as another source. No gate or grant was weakened.
        old=copy.deepcopy(req.payload)
        old['candidates']['return_contract']['required_output']=json.loads(schema_text)
        self.assertEqual(authorize(envelope(old),grant),'deny')

    def test_rule_review_sees_real_preceding_context_and_location_markers(self):
        text='他连续说明了三种失败的原因，每种都给了具体经历。\n\n于是他只说：不行。'
        start=text.index('不行')
        source={'c':{'text':text,'text_sha256':sha256_text(text),'source_revision_id':'s','status':'active'}}
        rule={'rule_id':'r','instruction':'铺陈原因后用短句反击','kind':'author_pattern','pattern':'长铺陈后短判断',
              'technique_steps':['铺陈','短判断'],'avoid_overgeneralization':['非每段'],'evidence':[{
              'artifact_id':'c','artifact_hash':sha256_text(text),'start':start,'end':start+2}]}
        captured=[]
        def respond(ctx,stage,payload,*a,**kw):
            captured.append(payload)
            return {'rules':[{'rule_id':'r','supports_pattern':'supported','kind':'author_pattern','reason':'上下文包含完整组织过程',
                    'evidence':[{'artifact_id':'c','text':text}]}]}
        with patch('app.style.evaluation.call_json',side_effect=respond):out=review_rules(self.ctx,[rule],source,self.book)
        actual=captured[0]['sources'][0]
        self.assertEqual(actual['text'],text)
        self.assertEqual(actual['evidence_markers'][0]['text'],'不行')
        self.assertEqual(out[0]['semantic_support'],'supported')
        self.assertEqual(out[0]['support_review']['context_refs'][0]['artifact_hash'],sha256_text(text))

    def test_rule_review_splits_large_input_by_whole_rules_with_boundaries(self):
        self.ctx.db.set_config('generation',{**self.ctx.config_generation,'tested_context_tokens':32768,'max_output_tokens':2048})
        sources={};rules=[];captured=[]
        for i in range(8):
            text=f'源{i}。'+('这是完整的过程句，具有前因和后果。'*160)+f'结论{i}。'
            sources[f'c{i}']={'text':text,'source_revision_id':f's{i}','text_sha256':sha256_text(text),'status':'active'}
            pos=text.index(f'结论{i}')
            rules.append({'rule_id':f'r{i}','kind':'general_support','instruction':'判断仅适用于已说明过程',
                'evidence':[{'artifact_id':f'c{i}','artifact_hash':sha256_text(text),'start':pos,'end':len(text)}]})
        def respond(ctx,stage,payload,*a,**kw):
            captured.append(payload)
            return {'rules':[{'rule_id':r['rule_id'],'supports_pattern':'limited','kind':'general_support','reason':'不外推',
                'evidence':[{'artifact_id':s['chunk_id'],'text':s['evidence_markers'][0]['text']} for s in payload['sources'] if s['rule_id']==r['rule_id']]}
                for r in payload['rules']]}
        with patch('app.style.evaluation.call_json',side_effect=respond):out=review_rules(self.ctx,rules,sources,self.book)
        self.assertGreater(len(captured),1)
        self.assertEqual({r['rule_id'] for p in captured for r in p['rules']},{r['rule_id'] for r in rules})
        from app.prompts import build_messages
        self.assertTrue(all(len(json_dumps(build_messages('rule_review',p)))<=28000 for p in captured))
        self.assertTrue(all(s['text'].endswith('。') for p in captured for s in p['sources']))
        self.assertTrue(all(r['semantic_support']=='limited' for r in out))

    def candidate(self,style=None,ctx=None,book=None):
        style=style or self.style;ctx=ctx or self.ctx;book=book or self.book
        if not ctx.db.q1('SELECT source_revision_id FROM source_revisions WHERE book_id=?',(book,)):
            style.import_source(book,'style.txt',('黄昏时灯光照在工作台上。他拿起旧表，先核对划痕，再把结果写在纸上。\n\n'*10).encode('utf-8'))
        return style.rebuild_candidate(book)['profile']

    def add_trial(self,profile,trial_id='trial-current',text='这是本轮明确展示给作者的试写。'):
        self.ctx.db.execute('INSERT INTO trial_writes(trial_id,book_id,profile_version,text,summary_json,provider_fingerprint,created_at) VALUES(?,?,?,?,?,?,?)',
            (trial_id,self.book,profile['version'],text,'["规则摘要"]','mock-fixture','2026-01-01'))
        return trial_id

    def test_status_only_exposes_latest_trial_for_current_candidate_version(self):
        old=self.candidate();self.add_trial(old,'trial-old','旧版试写')
        current=self.candidate()
        self.assertIsNone(self.style.status(self.book)['latest_trial'])
        self.add_trial(current,'trial-new','当前版本试写')
        exposed=self.style.status(self.book)['latest_trial']
        self.assertEqual(exposed['trial_id'],'trial-new')
        self.assertEqual(exposed['profile_version'],current['version'])
        self.assertEqual(exposed['summary'],['规则摘要'])

    def test_author_ui_confirmation_binds_trial_version_and_records_provenance(self):
        from app.errors import AppError
        profile=self.candidate();trial_id=self.add_trial(profile)
        newer=self.candidate()
        with self.assertRaises(AppError):
            self.style.confirm_candidate(newer['content_hash'],'bad-op','author',book_id=self.book,
                profile_version=newer['version'],trial_id=trial_id,confirmation_source='local_user_action')
        run=SimpleNamespace(gate={'passed':True},learning_state='evidence_candidate',evidenced_rule_count=3,to_dict=lambda:{})
        with patch.object(self.style,'evaluate_learning_run',return_value=run):
            result=self.style.confirm_candidate(profile['content_hash'],'local-user-test','author',book_id=self.book,
                profile_version=profile['version'],trial_id=trial_id,confirmation_source='local_user_action')
        confirmed=result['profile']
        self.assertEqual(confirmed['confirmation_source'],'local_user_action')
        self.assertEqual(confirmed['confirmed_trial_id'],trial_id)
        self.assertEqual(confirmed['confirmed_trial_hash'],sha256_text('这是本轮明确展示给作者的试写。'))
        audit=json.loads(self.ctx.db.q1("SELECT payload_json FROM audit_events WHERE event_type='style_candidate_confirmed'")['payload_json'])
        self.assertEqual(audit['confirmed_trial_hash'],confirmed['confirmed_trial_hash'])

    def test_development_confirmation_cannot_claim_local_user_action(self):
        dev=AppContext(str(self.root/'_devtest'/'data'))
        book=StoryMemory(dev).create_book('第三人称限知。')['book']['book_id']
        style=StyleService(dev);profile=self.candidate(style,dev,book)
        result=style.confirm_candidate(profile['content_hash'],'dev-test','development_test',book_id=book,
            profile_version=profile['version'],confirmation_source='local_user_action')
        self.assertEqual(result['profile']['confirmation_source'],'internal')
        self.assertNotIn('confirmed_trial_hash',result['profile'])
        dev.db.close()


if __name__=='__main__':unittest.main()
