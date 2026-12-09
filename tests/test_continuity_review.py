import unittest,tempfile,json
from types import SimpleNamespace
from tools.continuity_review import aggregate,review_body,review_grant


class ContinuityReviewTests(unittest.TestCase):
    def test_no_formal_prose_produces_no_numeric_conflict_result(self):
        result=aggregate([{'status':'NOT_RUN_NO_FORMAL_CHAPTERS'}])
        self.assertTrue(all(v['status']=='NOT_RUN' and v['conflicted_chapters'] is None for v in result.values()))

    def test_review_consent_uses_actual_route_and_reuses_bounded_grant(self):
        from app.config import AppContext
        from app.providers.base import classify_envelope
        from app.prompts import build_messages
        with tempfile.TemporaryDirectory(prefix='novel-_devtest-review-') as directory:
            ctx=AppContext(directory)
            try:
                provider=SimpleNamespace(provider_id='openai_compatible',config={'execution_location':'remote',
                    'endpoint':'https://example.invalid/v1','model':'review-route'})
                cid=review_grant(ctx,provider,'public-review')
                self.assertEqual(review_grant(ctx,provider,'public-review'),cid)
                row=ctx.db.q1('SELECT * FROM consents WHERE consent_id=?',(cid,))
                self.assertEqual(row['model_id'],'review-route');self.assertFalse(row['allow_raw_excerpt'])
                self.assertEqual(json.loads(row['scope'])['max_calls'],20)
                def check(stage,payload):
                    envelope=classify_envelope({'stage':stage,'payload':payload,'messages':build_messages(stage,payload)})
                    self.assertFalse(envelope.unknown_fields)
                    self.assertTrue(set(envelope.categories)<=set(json.loads(row['data_categories_json'])))
                    return {'constraints':[]}
                review_body(check,'小甲收好钥匙。',fixed_setup='小甲修表。',directive='保管钥匙。',previous=[])
                with self.assertRaises(ValueError):review_grant(ctx,provider,'private-book')
            finally:ctx.db.close()

    def test_missing_and_unknown_are_not_zero_conflicts_pass(self):
        rows=[{'status':'NOT_RUN_NO_FORMAL_CHAPTERS'}, {'status':'REVIEWED','categories':{
            'relationship':{'status':'unmet'},'timeline':{'status':'met'}}}]
        counts=aggregate(rows)
        self.assertEqual(counts['relationship']['conflicted_chapters'],1)
        self.assertEqual(counts['timeline']['clear_chapters'],1)
        self.assertEqual(counts['ownership']['unknown_chapters'],1)
        self.assertEqual(counts['ownership']['clear_chapters'],0)

    def test_review_binds_current_body_and_only_supplied_history(self):
        seen=[];body='小甲把钥匙收好。';previous=[{'chapter_no':1,'body':'小甲接过钥匙。'}]
        def call(stage,payload):
            seen.append(payload)
            return {'constraints':[{'constraint_id':c['constraint_id'],'status':'met','evidence':[],
                'explanation':'通读当前正文并对照给定设定及历史，未发现该类矛盾。'} for c in payload['constraints']]}
        result=review_body(call,body,fixed_setup='小甲是修表匠。',directive='保管钥匙。',previous=previous)
        self.assertEqual(seen[0]['body'],body)
        self.assertEqual(seen[0]['memory']['previous_committed_chapters'],previous)
        self.assertEqual(set(result['constraints']),{'relationship','timeline','ownership'})
        self.assertTrue(all(v['review_basis']['end']==len(body) for v in result['constraints'].values()))
