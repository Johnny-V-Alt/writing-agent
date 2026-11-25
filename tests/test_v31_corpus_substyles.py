from __future__ import annotations
import copy
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from app.config import AppContext
from app.providers.base import GenerateResult
from app.prompts import build_messages
from app.story.memory import StoryMemory
from app.style.service import StyleService, build_scene_style_map
from app.style.evaluation import evaluation_fingerprint, EFFECT_THRESHOLDS
from app.util import json_dumps, json_loads, sha256_text


class CorpusSubstyleTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(tempfile.mkdtemp(prefix='novel-v31-corpus-'))
        self.ctx=AppContext(str(self.root))
        self.book_id=StoryMemory(self.ctx).create_book('现代悬疑，第三人称限知。')['book']['book_id']
        self.style=StyleService(self.ctx)
        self.chunks=[self.chunk('c1','s1','我记得那只旧木箱。多年后再看，它已经掉漆。','inner'),
                     self.chunk('c2','s2','先比较两次称量的结果，再判断解释是否可靠。','exposition')]

    def tearDown(self):
        self.ctx.db.close();shutil.rmtree(self.root,ignore_errors=True)

    @staticmethod
    def chunk(cid,sid,text,function):
        return {'chunk_id':cid,'source_revision_id':sid,'text':text,'text_sha256':sha256_text(text),
            'retrieval_eligible':1,'functions_json':json_dumps([function]),'pov':'first'}

    def rule(self,idx=0):
        chunk=self.chunks[idx]
        return {'rule_id':'r'+str(idx),'dimension':'inner' if idx==0 else 'rhetoric',
            'instruction':'先具体经历再回望' if idx==0 else '先比较可核对的事实再评论',
            'evidence_status':'single_source','semantic_support':'supported','evidence':[{
                'artifact_id':chunk['chunk_id'],'artifact_hash':chunk['text_sha256'],
                'source_revision_id':chunk['source_revision_id'],'start':0,'end':len(chunk['text'])}]}

    def raw_subs(self):
        return [{'substyle_id':'memoir','label':'回忆叙事','rule_ids':['r0'],
                 'source_revision_ids':['s1'],'applicability':{'functions':['inner'],'pov':['first']}},
                {'substyle_id':'essay','label':'议论随笔','rule_ids':['r1'],
                 'source_revision_ids':['s2'],'applicability':{'functions':['exposition'],'pov':[]}}]

    def normalize(self,subs=None,rules=None,chunks=None):
        return self.style._normalize_model_substyles(subs if subs is not None else self.raw_subs(),
            rules if rules is not None else [self.rule(0),self.rule(1)],chunks or self.chunks,
            {'source_forms':{'s1':{'genre':'回忆叙事'},'s2':{'genre':'议论随笔'}}})

    def test_corpus_forms_and_notes_require_unique_real_source_evidence(self):
        rows=[{'source_revision_id':'s1','pov':'first','genre':'回忆叙事','notes':'回望与现场交替',
               'evidence':[{'text':'我记得那只旧木箱。'}]},
              {'source_revision_id':'s2','pov':'unknown','genre':'议论随笔','notes':'比较后作判断',
               'evidence':[{'text':'先比较两次称量的结果'}]},
              {'source_revision_id':'invented','pov':'first','genre':'传记','evidence':[{'text':'虚构引文'}]}]
        class Provider:
            provider_id='test_real_seam';config={}
            def generate(self,req):return GenerateResult(text=json_dumps({'sources':rows}),parsed={'sources':rows},schema_valid=True)
        with patch('app.style.service.get_generation',return_value=Provider()):
            out=self.style._analyze_corpus(self.book_id,self.chunks)
        self.assertEqual(out['source_forms']['s2']['genre'],'议论随笔')
        self.assertEqual(out['source_forms']['s1']['notes'],'回望与现场交替')
        self.assertEqual(set(out['source_pov']),{'s1'})
        self.assertNotIn('invented',out['source_forms'])
        rows[0]['evidence']=[{'text':'不存在的回忆'}]
        with patch('app.style.service.get_generation',return_value=Provider()):
            self.assertNotIn('s1',self.style._analyze_corpus(self.book_id,self.chunks)['source_forms'])

    def test_supported_group_reaches_retrieval_and_scene_generation(self):
        subs,rejected=self.normalize()
        self.assertFalse(rejected)
        self.assertEqual(subs[1]['applicability']['document_forms'],['议论随笔'])
        selected,_=self.style._select_substyles(subs,[{'scene_id':'arg','functions':['exposition'],
            'pov':'third_limited','document_form_hint':'议论随笔'}],self.chunks)
        self.assertEqual([s['substyle_id'] for s in selected],['essay'])
        profile={'core_rules':[],'substyles':subs,'pov_analysis':{'pov':'first'}}
        target={'scene_id':'arg','functions':['exposition'],'pov':'third_limited','document_form_hint':'议论随笔'}
        mapped=build_scene_style_map('third_limited',target,profile)
        rendered=json_dumps(build_messages('draft',{'scene_style_map':[mapped]}))
        self.assertEqual(mapped['substyle_ids'],['essay'])
        self.assertIn('先比较可核对的事实再评论',rendered)
        self.assertNotIn('先具体经历再回望',rendered)

    def test_unknown_rule_or_unreviewed_rule_cannot_inject_executable_text(self):
        for alteration in ('unknown','unsupported'):
            raw=self.raw_subs();rules=[self.rule(0),self.rule(1)]
            if alteration=='unknown':raw[0]['rule_ids']=['invented']
            else:rules[0]['semantic_support']='unsupported'
            out,rejected=self.normalize(raw,rules)
            self.assertEqual([s['substyle_id'] for s in out],['essay'])
            self.assertTrue(rejected)
        raw=self.raw_subs();raw[0]['rules']=[{'rule_id':'r0','instruction':'照搬样文人物'}]
        out,_=self.normalize(raw)
        self.assertNotIn('照搬样文人物',json_dumps(out))

    def test_revoked_or_forged_evidence_and_misattributed_sources_fail(self):
        for mode in ('revoked','hash','bounds','unrelated_source','unknown_source'):
            chunks=copy.deepcopy(self.chunks);rules=[self.rule(0),self.rule(1)];raw=self.raw_subs()
            if mode=='revoked':chunks[0]['retrieval_eligible']=0
            elif mode=='hash':rules[0]['evidence'][0]['artifact_hash']='stale'
            elif mode=='bounds':rules[0]['evidence'][0]['end']=999
            elif mode=='unrelated_source':raw[0]['source_revision_ids']=['s1','s2']
            else:raw[0]['source_revision_ids']=['invented']
            out,rejected=self.normalize(raw,rules,chunks)
            self.assertNotIn('memoir',[s['substyle_id'] for s in out],mode)
            self.assertTrue(rejected,mode)

    def test_duplicate_groups_and_illegal_pov_are_rejected(self):
        raw=self.raw_subs();raw.append(copy.deepcopy(raw[0]))
        out,_=self.normalize(raw)
        self.assertEqual([s['substyle_id'] for s in out],['essay'])
        raw=self.raw_subs();raw[0]['applicability']['pov']=['first_person']
        out,_=self.normalize(raw)
        self.assertEqual([s['substyle_id'] for s in out],['essay'])

    def test_pov_alone_cannot_select_an_unrelated_essay_for_action(self):
        subs,_=self.normalize()
        out=build_scene_style_map('first',{'scene_id':'fight','functions':['action'],'pov':'first'},
                                  {'core_rules':[],'substyles':subs})
        self.assertEqual(out['substyle_ids'],[])
        self.assertFalse(out['rules'])
        out=build_scene_style_map('third_limited',{'scene_id':'memory','functions':['inner'],'pov':'first'},
                                  {'core_rules':[],'substyles':subs})
        self.assertEqual(out['effective_pov'],'third_limited')
        self.assertNotIn('memoir',out['substyle_ids'])

    def test_all_three_real_plan_povs_survive_to_final_trial_messages(self):
        plan=json.loads((Path(__file__).resolve().parents[1]/'app/eval_data/style-plan.json').read_text(encoding='utf-8'))
        self.assertEqual([t['pov'] for t in plan['tasks']],['third_limited','first','third_limited'])
        for task in plan['tasks']:
            mapped=build_scene_style_map(task['pov'],{'scene_id':task['id'],'pov':task['pov'],'functions':['inner']},{})
            self.assertEqual(mapped['effective_pov'],task['pov'])
            text=json_dumps(build_messages('trial',{'direction':task['directive'],'pov_policy':task['pov'],'scene_style_map':[mapped]}))
            self.assertIn(task['pov'],text)
            self.assertIn(task['id'],text)

    def test_effect_binding_invalidates_on_actual_plan_or_threshold_change(self):
        before=evaluation_fingerprint(self.ctx,self.book_id)
        read_bytes=Path.read_bytes
        def modified(path):
            value=read_bytes(path)
            return value+b' ' if path.name=='style-plan.json' else value
        with patch.object(Path,'read_bytes',modified):
            self.assertNotEqual(before,evaluation_fingerprint(self.ctx,self.book_id))
        with patch.dict(EFFECT_THRESHOLDS,{'paired_gain':0.8}):
            self.assertNotEqual(before,evaluation_fingerprint(self.ctx,self.book_id))

    def test_real_induction_path_persists_model_grouping_and_corpus_form(self):
        for number,body in enumerate(('我记得那只旧木箱。多年后再看，它已经掉漆。',
                                    '先比较两次称量的结果，再判断解释是否可靠。')):
            self.style.import_source(self.book_id,f'piece-{number}.txt',(body*10).encode('utf-8'))
        chunks=self.ctx.db.q('SELECT * FROM chunks WHERE book_id=? ORDER BY source_revision_id,ordinal',(self.book_id,))
        by_source={}
        for chunk in chunks:by_source.setdefault(chunk['source_revision_id'],chunk)
        source_chunks=list(by_source.values())
        captures=[]
        class Provider:
            provider_id='test_real_seam';config={}
            def generate(self,req):
                captures.append(req)
                if req.stage=='corpus_analyze':
                    parsed={'sources':[{'source_revision_id':c['source_revision_id'],'pov':'first' if n==0 else 'unknown',
                        'genre':'回忆叙事' if n==0 else '议论随笔','notes':'已核对的文体说明',
                        'evidence':[{'text':c['text']}]} for n,c in enumerate(source_chunks)]}
                else:
                    parsed={'core_rules':[{'rule_id':f'r{n}','dimension':'inner' if n==0 else 'rhetoric',
                        'instruction':f'保留技法{n}','supports':[{'source_revision_id':c['source_revision_id'],
                        'chunk_id':c['chunk_id'],'quote':c['text']}]} for n,c in enumerate(source_chunks)],
                        'substyles':[{'substyle_id':f'model-{n}','label':f'模型文体{n}','rule_ids':[f'r{n}'],
                        'source_revision_ids':[c['source_revision_id']], 'applicability':{'functions':['inner']}}
                            for n,c in enumerate(source_chunks)]}
                return GenerateResult(text=json_dumps(parsed),parsed=parsed,schema_valid=True)
        def reviewed(ctx,rules,*args):
            return [{**r,'semantic_support':'supported'} for r in rules]
        with patch('app.style.service.get_generation',return_value=Provider()), \
             patch('app.style.evaluation.review_rules',side_effect=reviewed):
            out=self.style.rebuild_candidate(self.book_id)
        saved=json_loads(self.ctx.db.q1('SELECT payload_json FROM profile_revisions WHERE book_id=?',(self.book_id,))['payload_json'],{})
        self.assertEqual([s['substyle_id'] for s in saved['substyles']],['model-0','model-1'])
        self.assertEqual(len(saved['pov_analysis']['source_forms']),2)
        induction=next(req for req in captures if req.stage=='style_profile')
        self.assertIn('corpus_analysis',induction.payload['stats'])
        self.assertEqual(out['profile']['content_hash'],saved['content_hash'])


if __name__=='__main__':unittest.main()
