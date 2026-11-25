from __future__ import annotations
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from app.acceptance import AcceptanceService
from app.config import AppContext
from app.errors import AppError
from app.story.memory import StoryMemory
from app.style.evaluation import DIMENSIONS, rebuild_and_compare, _derive_run_kind
from app.style.service import StyleService


class StyleCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(tempfile.mkdtemp(prefix='novel-style-checkpoints-'))
        self.ctx=AppContext(str(self.root))
        self.book_id=StoryMemory(self.ctx).create_book('现代悬疑，第三人称限知。')['book']['book_id']
        self.grant=AcceptanceService(self.ctx)._grant('author_samples',True,[self.book_id],[],['trial'],60,500000)
        self.call_count=0
        self.fail_at=None
        self.stale_at=None
        self.malformed_at=None
        self.reuse_severity=None

    def tearDown(self):
        self.ctx.db.close();shutil.rmtree(self.root,ignore_errors=True)

    def charge(self,n):
        self.ctx.db.execute('INSERT INTO egress_usage_v31 VALUES(?,?,?,?) ON CONFLICT(consent_id) DO UPDATE SET '
            'call_count=call_count+excluded.call_count,chars_total=chars_total+excluded.chars_total',
            (self.grant,n,n*100,'2026-01-01'))

    def style_class(self):
        test=self
        class Style(StyleService):
            def __init__(self,ctx):super().__init__(ctx)
            def rebuild_candidate(self,book_id):
                test.charge(3)
                rules=[{'rule_id':str(i),'dimension':d,'kind':'author_pattern','semantic_support':'supported',
                    'technique_steps':['具体观察后评论'],'avoid_overgeneralization':['并非所有动作场景'],
                    'instruction':'先观察再评论','evidence':[{'source_revision_id':'s1' if i<2 else 's2'}]}
                    for i,d in enumerate(('rhythm','inner','rhetoric'))]
                return {'profile':{'version':7,'content_hash':'a'*64,'core_rules':rules,'substyles':[]}}
            def _source_map(self,book_id):
                return {'source':{'source_revision_id':'s1','text':'先观察具体物件，再回望事情。','status':'active'}}
            def _balanced_sample(self,*a,**kw):return []
            def check_style_reuse(self,book_id,text,*a,**kw):
                if test.reuse_severity:
                    return {'findings':[{'severity':test.reuse_severity,'candidate_span':[0,4],
                                         'source_revision_id':'s1','chunk_id':'source'}]}
                return super().check_style_reuse(book_id,text,*a,**kw)
        return Style

    def fake_call(self,ctx,stage,payload,records=None,*,on_response=None):
        self.call_count+=1
        self.charge(1)
        if self.fail_at==self.call_count:raise AppError('MODEL_UNAVAILABLE',stage=stage,message='injected transport failure')
        if records is not None:records.append({'stage':stage,'model':'same-real-seam','profile_fingerprint':'same',
                                               'protocol':{'system_fingerprint':'stable'}})
        if self.stale_at==self.call_count:
            self.ctx.db.set_config('generation',{**self.ctx.config_generation,'model':'changed-config'})
        if stage=='trial':
            prefix='作者' if payload['profile'] else '中性'
            body=prefix+'起笔。'+''.join(f'他把第{i}只齿轮放到灯下，记录一道新的细小划痕。' for i in range(25))
            result={'trial_text':body}
        else:
            rows=[]
            for draft in payload['drafts']:
                prefix=draft['body'][:2]
                score=4 if prefix=='作者' else 3
                rows.append({'draft_id':draft['draft_id'],'quality_pass':True,'quality_findings':[],
                    'dimensions':[{'dimension':d,'applicable':True,'score':score,'reason':'specific '+d,
                    'source_evidence':[{'artifact_id':'source','text':'先观察具体物件'}],
                    'draft_evidence':[{'text':prefix+'起笔。'}]} for d in DIMENSIONS]})
            result={'drafts':rows}
            if self.malformed_at==self.call_count:result={'drafts':[]}
        if on_response:on_response({'parsed':result,'text':json.dumps(result,ensure_ascii=False),
                                    'schema_valid':True,'attempt':1})
        return result

    def run_style(self):
        # Test the real orchestration and private files, replacing only model
        # I/O and candidate preparation; this never establishes a real EFFECT.
        with patch('app.style.service.StyleService',self.style_class()), \
             patch('app.style.evaluation.call_json',side_effect=self.fake_call):
            return rebuild_and_compare(self.ctx,self.book_id)

    def latest(self):
        files=list((self.root/'checkpoints').glob('style-effect-'+'a'*16+'-*.json'))
        self.assertEqual(len(files),1)
        return json.loads(files[0].read_text(encoding='utf-8'))

    def test_second_pair_failure_retains_completed_pair_and_current_trial(self):
        self.fail_at=5
        with self.assertRaises(AppError) as caught:self.run_style()
        saved=self.latest()
        self.assertFalse(saved['passed']);self.assertFalse(saved['complete'])
        self.assertEqual(saved['status'],'failed')
        self.assertEqual(saved['completed_pairs'],1)
        self.assertEqual(set(saved['in_progress_pair']['drafts']),{'neutral'})
        self.assertEqual(saved['candidate_hash'],'a'*64)
        self.assertTrue(Path(caught.exception.style_checkpoint_path).is_file())
        counts=saved['call_accounting']
        self.assertEqual(counts['preparation_reservations'],3)
        self.assertEqual(counts['comparison_reservations'],5)
        self.assertEqual(counts['comparison_completed_response_records'],4)
        self.assertEqual(counts['total_reservations'],8)

    def test_malformed_review_is_preserved_without_counting_completed_pair(self):
        self.malformed_at=3
        with self.assertRaises(AppError):self.run_style()
        saved=self.latest()
        self.assertEqual(saved['completed_pairs'],0)
        self.assertEqual(saved['in_progress_pair']['raw_review'],{'drafts':[]})
        self.assertEqual(set(saved['in_progress_pair']['drafts']),{'neutral','author'})
        self.assertFalse(saved['passed'])

    def test_changed_configuration_is_marked_stale_before_next_send(self):
        self.stale_at=1
        with self.assertRaises(AppError) as caught:self.run_style()
        self.assertEqual(caught.exception.code,'VERSION_STALE')
        saved=self.latest()
        self.assertFalse(saved['dependencies_unchanged'])
        self.assertEqual(self.call_count,1)
        self.assertFalse(saved['passed'])

    def test_complete_run_has_separate_preparation_and_comparison_counts(self):
        result=self.run_style();saved=self.latest()
        self.assertTrue(result['passed']);self.assertTrue(saved['complete'])
        self.assertEqual(saved['completed_pairs'],3)
        self.assertIsNone(saved['in_progress_pair'])
        self.assertEqual(saved['call_accounting']['total_reservations'],12)
        self.assertEqual(saved['call_accounting']['preparation_reservations'],3)
        self.assertEqual(saved['call_accounting']['comparison_completed_responses_by_stage'],{'trial':6,'style_review':3})
        self.assertFalse(saved['author_confirmed'])
        for path in saved['checkpoint_paths']:
            self.assertTrue(Path(path).resolve().is_relative_to((self.root/'checkpoints').resolve()))

    def test_new_run_does_not_reuse_partial_previous_run(self):
        self.fail_at=2
        with self.assertRaises(AppError):self.run_style()
        self.fail_at=None;self.call_count=0
        result=self.run_style()
        self.assertTrue(result['passed'])
        files=list((self.root/'checkpoints').glob('style-effect-'+'a'*16+'-*.json'))
        self.assertEqual(len(files),2)
        histories=[json.loads(p.read_text(encoding='utf-8')) for p in files]
        self.assertEqual(len({h['run_id'] for h in histories}),2)
        self.assertEqual(sorted(h['complete'] for h in histories),[False,True])
        self.assertEqual(self.call_count,9)

    def test_major_reuse_stops_before_paying_for_more_comparison_or_review(self):
        self.reuse_severity='major'
        result=self.run_style();saved=self.latest()
        self.assertFalse(result['passed'])
        self.assertFalse(saved['complete'])
        self.assertEqual(saved['blocked_stage'],'style_reuse')
        self.assertEqual(self.call_count,1)
        self.assertTrue(saved['in_progress_pair']['reuse_checks']['neutral']['major_found'])

    def test_minor_reuse_keeps_evidence_and_context_review_note(self):
        self.reuse_severity='minor'
        result=self.run_style();saved=self.latest()
        self.assertTrue(result['passed'])
        self.assertTrue(saved['review_attention'])
        self.assertTrue(saved['pairs'][0]['reuse_checks']['author']['context_review_required'])
        self.assertFalse(saved['author_confirmed'])

    def test_existing_reuse_scanner_blocks_actual_copied_sample_text(self):
        copied='中性起笔。'+''.join(f'他把第{i}只齿轮放到灯下，记录一道新的细小划痕。' for i in range(25))
        StyleService(self.ctx).import_source(self.book_id,'original-style.txt',copied.encode('utf-8'))
        result=self.run_style()
        self.assertFalse(result['passed'])
        self.assertEqual(result['blocked_stage'],'style_reuse')
        finding=result['in_progress_pair']['reuse_checks']['neutral']['findings'][0]
        self.assertEqual(finding['severity'],'major')
        start,end=finding['candidate_span']
        self.assertGreaterEqual(end-start,30)
        self.assertEqual(self.call_count,1)

    def test_run_kind_needs_real_route_and_actual_response_identity(self):
        records=[{'provider_id':'openai_compatible','model':'test-real-model',
                  'execution_location':'remote','endpoint_boundary':'remote'}]
        self.assertEqual(_derive_run_kind(self.ctx,records),'unknown')  # mock configuration
        self.ctx.db.set_config('generation',{'adapter':'openai_compatible','model':'test-real-model',
            'execution_location':'remote','endpoint':'https://provider.invalid'})
        self.assertEqual(_derive_run_kind(self.ctx,records),'cloud_real')
        self.assertEqual(_derive_run_kind(self.ctx,[]),'unknown')
        self.assertEqual(_derive_run_kind(self.ctx,[{**records[0],'model':''}]),'unknown')
        self.assertEqual(_derive_run_kind(self.ctx,[{**records[0],'execution_location':'local'}]),'unknown')
        self.ctx.db.set_config('generation',{'adapter':'ollama','model':'local-real',
            'execution_location':'local','endpoint':'http://127.0.0.1:11434'})
        self.assertEqual(_derive_run_kind(self.ctx,[{'provider_id':'ollama','model':'local-real',
            'execution_location':'local','endpoint_boundary':'local'}]),'local_real')


if __name__=='__main__':unittest.main()
