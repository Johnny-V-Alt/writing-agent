"""Absence is a model review of an exact body, never fabricated quotation evidence."""
import copy
import unittest
from app.story.verification import verify_plot
from app.story.provenance import valid_absence_review
from app.story.checks import merge_model_report, program_checks, validate_model_report, sanitize_model_report


class PlotAbsenceTests(unittest.TestCase):
    body = '陈默收起账本，老周在柜台旁等他。'

    def test_operational_errors_are_not_relabelled_as_semantic_unknown(self):
        from app.errors import AppError
        from app.story.verification import verify_claims,verify_impact
        from tools.continuity_eval import claim
        error=AppError('QA_BUDGET_EXHAUSTED',stage='budget',message='injected budget exhaustion')
        def failed(*args):raise error
        person={'id':'a','name':'小甲','aliases':[]}
        calls=[lambda:verify_claims(failed,'小甲在码头。',[claim(person,'location','码头','location',1,'b')],entities=[person]),
               lambda:verify_plot(failed,self.body,[{'constraint_id':'c','kind':'must_not_happen'}],{},[]),
               lambda:verify_impact(failed,self.body,[],{},[{'event_id':'e'}])]
        for call in calls:
            with self.subTest(call=call):
                with self.assertRaises(AppError) as caught:call()
                self.assertIs(caught.exception,error)

    def review(self, kind='must_not_happen', body=None, evidence=None, reason='通读全文，未出现死亡事件。'):
        body = self.body if body is None else body
        return verify_plot(lambda *args: {'constraints':[{'constraint_id':'c', 'status':'met',
            'evidence':evidence or [], 'explanation':reason}]}, body,
            [{'constraint_id':'c','kind':kind,'description':'本章无人死亡'}], {}, [])['constraints']['c']

    def program(self):
        return program_checks(body=self.body,title='账本',
            brief={'must_happen':[], 'must_not_happen':[{'constraint_id':'c','description':'本章无人死亡'}]},
            user_text='',authorized_types=[],chapter_policy={'soft_min_chars':1,'soft_max_chars':3000},reuse={})

    def test_absence_survives_validation_sanitizing_and_merge(self):
        item=self.review()
        self.assertTrue(valid_absence_review(item,self.body))
        model={'dimensions':{'direction':'pass','continuity':'pass','authorization':'pass'},'findings':[],'constraints':[item]}
        self.assertTrue(validate_model_report(model,self.body)['valid'])
        self.assertEqual(sanitize_model_report(model,self.body)['constraints'][0]['status'],'met')
        self.assertEqual(merge_model_report(self.program(),model,self.body)['dimensions']['direction'],'pass')
        self.assertEqual(item['evidence'],[])

    def test_changed_body_and_constraint_cannot_reuse_scope(self):
        item=self.review()
        self.assertFalse(valid_absence_review(item,self.body+'后来老周死了。'))
        copied=copy.deepcopy(item);copied['constraint_id']='other'
        self.assertFalse(valid_absence_review(copied,self.body))

    def test_positive_claim_cannot_use_absence(self):
        self.assertEqual(self.review(kind='must_happen')['status'],'unknown')
        item=self.review();item['kind']='must_happen'
        self.assertFalse(valid_absence_review(item,self.body))
        self.assertFalse(validate_model_report({'dimensions':{'direction':'pass','continuity':'pass','authorization':'pass'},'findings':[],'constraints':[item]},self.body)['valid'])

    def test_empty_body_or_explanation_cannot_pass(self):
        self.assertEqual(self.review(body='')['status'],'unknown')
        self.assertEqual(self.review(reason='')['status'],'unknown')

    def test_invalid_quote_is_not_converted_into_absence(self):
        self.assertEqual(self.review(evidence=[{'text':'正文没有的引文'}])['status'],'unknown')

    def test_independent_unknown_cannot_inherit_program_absence_candidate(self):
        program=self.program()
        for item in program['constraints']['must_not_happen']:item['status']='met'
        merged=merge_model_report(program,{'dimensions':{},'findings':[],
            'constraints':[{'constraint_id':'c','status':'unknown','evidence':[]}]},self.body)
        self.assertEqual(merged['dimensions']['direction'],'unknown')
