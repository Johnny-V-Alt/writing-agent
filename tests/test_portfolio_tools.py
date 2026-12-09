"""Public experiment reports never turn missing evidence into a successful result."""
import json,pathlib,tempfile,unittest
from tools.portfolio_summary import summarize,local_revision_pairs
from tools.continuity_eval import claim
from app.story.claims_v3 import validate_claim


class PortfolioToolsTests(unittest.TestCase):
    def test_portfolio_replay_does_not_weaken_default_two_chapter_gate(self):
        from tools.v31_replay_child import replay
        with tempfile.TemporaryDirectory(prefix='novel-_devtest-replay-') as directory:
            manifest=pathlib.Path(directory)/'request.json'
            manifest.write_text(json.dumps({'book_id':'public-test','requests':[{'chapter_no':1,'request_id':'r','job_id':'j'}]}),encoding='utf-8')
            with self.assertRaisesRegex(ValueError,'exactly two'):replay(directory,str(manifest))

    def test_portfolio_replay_rejects_duplicates_and_nonpublic_books(self):
        from tools.v31_replay_child import replay
        with tempfile.TemporaryDirectory(prefix='novel-_devtest-replay-') as directory:
            manifest=pathlib.Path(directory)/'request.json'
            item={'chapter_no':1,'request_id':'r','job_id':'j'}
            manifest.write_text(json.dumps({'book_id':'public-test','requests':[item,item]}),encoding='utf-8')
            with self.assertRaisesRegex(ValueError,'distinct requests/jobs'):replay(directory,str(manifest),portfolio=True)
            manifest.write_text(json.dumps({'book_id':'private-book','requests':[item]}),encoding='utf-8')
            with self.assertRaisesRegex(ValueError,'public chapter'):replay(directory,str(manifest),portfolio=True)

    def test_larger_verifier_ceiling_does_not_change_writer_profile(self):
        from app.config import AppContext
        from app.providers.runtime import config_for_stage
        from tools.portfolio_experiment import configure_experiment
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory(prefix='novel-_devtest-ceiling-') as directory:
            ctx=AppContext(directory)
            try:
                ctx.db.set_config('generation',{'adapter':'mock','model':'test','max_output_tokens':8192,'tested_context_tokens':32768})
                configure_experiment(ctx,SimpleNamespace(max_calls=40,structured_thinking='disabled',verifier_output_tokens=16384))
                self.assertEqual(config_for_stage(ctx.db,'draft')['max_output_tokens'],8192)
                self.assertEqual(config_for_stage(ctx.db,'quality_review')['max_output_tokens'],16384)
                self.assertEqual(config_for_stage(ctx.db,'memory_verify')['max_output_tokens'],16384)
            finally:ctx.db.close()

    def test_deepseek_stage_caps_and_shared_profile_cannot_silently_override_experiment_ceiling(self):
        from app.config import AppContext
        from app.providers.runtime import config_for_stage
        from tools.portfolio_experiment import configure_experiment
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory(prefix='novel-_devtest-stage-cap-') as directory:
            ctx=AppContext(directory)
            try:
                source={'adapter':'openai_compatible','model':'public-test','thinking_protocol':'deepseek',
                        'max_output_tokens':12288,'tested_context_tokens':32768,
                        'stage_output_tokens':{'quality_review':8192,'memory_verify':8192}}
                ctx.db.set_config('generation',{'profiles':{'shared':source},
                    'roles':{'writer':['shared'],'verifier':'shared','style_analyzer':['shared']}})
                configure_experiment(ctx,SimpleNamespace(max_calls=40,structured_thinking='disabled',verifier_output_tokens=16384))
                self.assertEqual(config_for_stage(ctx.db,'draft')['max_output_tokens'],12288)
                for stage in ('quality_review','memory_verify','plot_verify','impact_verify'):
                    self.assertEqual(config_for_stage(ctx.db,stage)['max_output_tokens'],16384)
                self.assertEqual(ctx.db.get_config('generation')['profiles']['shared'],source)
            finally:ctx.db.close()

    def test_all_literal_app_error_codes_are_registered(self):
        import ast
        from app.errors import ERRORS
        root=pathlib.Path(__file__).resolve().parents[1]/'app';unknown=[]
        for path in root.rglob('*.py'):
            for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
                if (isinstance(node,ast.Call) and isinstance(node.func,ast.Name) and node.func.id=='AppError'
                        and node.args and isinstance(node.args[0],ast.Constant) and isinstance(node.args[0].value,str)
                        and node.args[0].value not in ERRORS):unknown.append((str(path.relative_to(root)),node.lineno,node.args[0].value))
        self.assertEqual(unknown,[],'A real operational error must not silently become VALIDATION_ERROR')

    def test_revision_demo_never_pairs_different_or_unidentified_scenes(self):
        rows=[{'candidate_id':1,'stage':'draft','payload':{'body':'甲场','_context':{'scene_id':'a'}}},
              {'candidate_id':2,'stage':'revise','payload':{'body':'乙场','_context':{'scene_id':'b'}}},
              {'candidate_id':3,'stage':'revise','payload':{'body':'没有来源'}}]
        self.assertEqual(local_revision_pairs(rows),[])

    def test_revision_demo_pairs_exact_scene_and_retains_candidate_identity(self):
        rows=[{'candidate_id':1,'stage':'draft','payload':{'body':'先前场景','_context':{'scene_id':'a'}}},
              {'candidate_id':2,'stage':'draft','payload':{'body':'其他场景','_context':{'scene_id':'b'}}},
              {'candidate_id':3,'stage':'revise','payload':{'body':'修订场景','_context':{'scene_id':'a'}}}]
        pairs=local_revision_pairs(rows)
        self.assertEqual(len(pairs),1);self.assertEqual(pairs[0]['before_id'],1)
        self.assertEqual(pairs[0]['after_id'],3);self.assertEqual(pairs[0]['before'],'先前场景')

    def test_exclusive_run_lock_releases_without_deleting_state(self):
        from tools.run_lock import RunLock
        with tempfile.TemporaryDirectory() as directory:
            first=RunLock(directory).acquire()
            try:
                with self.assertRaises(RuntimeError):RunLock(directory).acquire()
            finally:first.release()
            with RunLock(directory):self.assertTrue((pathlib.Path(directory)/'.experiment.lock').exists())

    def test_public_grants_cover_distinct_writer_and_verifier_models(self):
        from app.config import AppContext
        from tools.public_grants import public_grants
        with tempfile.TemporaryDirectory(prefix='novel-_devtest-grants-') as folder:
            ctx=AppContext(folder)
            try:
                base={'adapter':'openai_compatible','execution_location':'remote','endpoint':'https://example.invalid','model':'writer'}
                ctx.db.set_config('generation',{'profiles':{'w':base,'v':{**base,'model':'verifier'}},'roles':{'writer':['w'],'verifier':['v']}})
                ids=public_grants(ctx,'public-test',['draft','memory_verify'])
                self.assertEqual({r['model_id'] for r in ctx.db.q('SELECT model_id FROM consents')},{'writer','verifier'})
                self.assertEqual(ids,public_grants(ctx,'public-test',['draft','memory_verify']))
                self.assertEqual(len(ids),2)
            finally:ctx.db.close()

    def test_declared_experiment_budget_reaches_actual_job(self):
        from types import SimpleNamespace
        from app.config import AppContext
        from app.story.workflow import ChapterWorkflow
        from tools.portfolio_experiment import configure_experiment,setup
        with tempfile.TemporaryDirectory(prefix='novel-_devtest-budget-') as folder:
            ctx=AppContext(folder)
            try:
                configure_experiment(ctx,SimpleNamespace(max_calls=40,structured_thinking='disabled'))
                snapshot=setup(ctx,'公开合成故事：陈默核对账本。','public-budget')
                workflow=ChapterWorkflow(ctx);workflow._start=lambda job_id:None
                result=workflow.submit('public-budget','request-budget','核对账本，不揭开秘密。',style_snapshot_id=snapshot)
                self.assertEqual(result['job']['generation_calls']['limit'],40)
                self.assertEqual(ctx.db.q1('SELECT generation_calls_limit FROM jobs')[0],40)
            finally:ctx.db.close()

    def test_empty_run_keeps_zero_evaluated_and_human_not_run(self):
        with tempfile.TemporaryDirectory() as folder:
            path=pathlib.Path(folder)/'run.json'
            path.write_text(json.dumps({'status':'BLOCKED','git_head':'test','source_dirty':True,'dataset_hash':'test',
                'repeats':1,'seed':'not guaranteed','chapters':[]}),encoding='utf-8')
            _,report=summarize(path)
        self.assertEqual(report['arms']['C']['deterministic']['evaluated_chapters'],0)
        self.assertIsNone(report['arms']['C']['deterministic']['heading_conflicts'])
        self.assertEqual(report['arms']['C']['deterministic']['status'],'NOT_RUN')
        self.assertEqual(report['arms']['C']['model_assisted']['continuity_dimensions'],{})
        self.assertEqual(report['human_evaluation'],'NOT_RUN')

    def test_frozen_gold_claim_preserves_roles_and_time(self):
        value=validate_claim(claim({'id':'zhou','name':'老周'},'relationship','师徒非亲属','relationship',2,'public',patient='chen'))
        self.assertEqual(value.relation.patient_id,'chen')
        self.assertEqual(value.effective_time.chapter_no,2)
        self.assertEqual(value.effective_time.scope,'chapter_end')

    def test_holdout_is_a_distinct_public_story(self):
        root=pathlib.Path(__file__).resolve().parents[1]
        dataset=json.loads((root/'experiments/harbor.json').read_text(encoding='utf-8'))
        self.assertEqual(len(dataset['chapters']),5)
        self.assertGreaterEqual(len(dataset['holdout']['chapters']),2)
        self.assertNotIn('陈默',dataset['holdout']['story'])
        self.assertEqual(dataset['license'],'CC0-1.0')
