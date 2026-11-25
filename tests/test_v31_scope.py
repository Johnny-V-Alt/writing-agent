from __future__ import annotations
import json
import unittest
from pathlib import Path
from app.prompts import build_messages
from app.providers.qualification import _input_record, _run_case
from app.providers.registry import validate_item_coverage
from app.story.verification import verify_claims


class VerificationScopeTests(unittest.TestCase):
    def _case(self):
        path = Path(__file__).resolve().parents[1] / 'app/eval_data/claim-roundtrip.json'
        return json.loads(path.read_text(encoding='utf-8'))['tests'][1]

    def test_host_scope_reaches_final_messages_and_receipt_binding(self):
        case = self._case()
        sent = []
        def call(stage, payload):
            sent.append(build_messages(stage, payload))
            return {'claims': [{'claim_id': case['claim']['claim_id'], 'status': 'supported',
                                'evidence': [{'text': case['body']}], 'reason': '进入事件'}]}
        results = []
        for chapter in (1, 2):
            scope = {'body_scope': 'final_chapter', 'chapter_no': chapter}
            results.append(verify_claims(call, case['body'], [case['claim']],
                                        context={'verification_scope': scope}))
        self.assertIn('VERIFICATION_SCOPE', sent[0][1]['content'])
        self.assertIn('final_chapter', sent[0][1]['content'])
        first = next(iter(results[0]['claims'].values()))
        second = next(iter(results[1]['claims'].values()))
        self.assertNotEqual(first['receipt_id'], second['receipt_id'])
        self.assertEqual(results[0]['dependencies']['verification_scope']['chapter_no'], 1)

    def test_missing_host_scope_does_not_infer_chapter_from_claim(self):
        case = self._case()
        payloads = []
        verify_claims(lambda stage, payload: payloads.append(payload) or {},
                      case['body'], [case['claim']])
        self.assertEqual(payloads[0]['verification_scope'], {})

    def test_fixture_host_scope_is_independent_of_claim_time(self):
        case = self._case()
        case['kind'] = 'memory'
        case['claim']['effective_time']['chapter_no'] = 9
        record = _input_record('memory', case)
        self.assertEqual(record['verification_scope']['chapter_no'], 1)
        self.assertEqual(record['claim']['effective_time']['chapter_no'], 9)

    def test_r05_has_killing_event_without_changing_expected_or_roles(self):
        path = Path(__file__).resolve().parents[1] / 'app/eval_data/claim-roundtrip.json'
        row = next(r for r in json.loads(path.read_text(encoding='utf-8'))['tests'] if r['id'] == 'R05')
        self.assertEqual(row['expected_semantic'], 'supported')
        self.assertEqual(row['claim']['effective_time']['label'], '死亡事件发生时')
        self.assertNotEqual(row['claim']['relation']['agent_id'], row['claim']['subject']['id'])
        self.assertEqual(row['claim']['relation']['patient_id'], row['claim']['subject']['id'])

    def test_legacy_named_holder_is_explicit_entity_and_opaque_id_is_not_guessed(self):
        case = {'kind': 'memory', 'case_id': 'new-name', 'body': '季青以为许禾在车站。',
                'claim_or_constraint': {'subject': '许禾', 'predicate': 'location', 'value': '车站',
                                         'epistemic': 'belief', 'holder': '季青'}}
        record = _input_record('memory', case)
        self.assertEqual(record['entities'], [{'id': '季青', 'name': '季青', 'aliases': []}])
        full = self._case()
        full['claim']['epistemic'] = 'belief'
        full['claim']['holder_id'] = 'opaque-person-17'
        record = _input_record('memory', full)
        self.assertEqual(record['entities'], [])

    def test_candidate_coverage_and_belief_policy_are_explicit_for_any_names(self):
        system = build_messages('impact_verify', {})[0]['content']
        self.assertIn('每个 event_id', system)
        self.assertIn('不需要额外高影响授权', system)
        system = build_messages('memory_verify', {})[0]['content']
        self.assertIn('不能推出乙也相信或乙不相信', system)

    def test_impact_discovery_may_add_events_but_never_omit_or_duplicate_candidates(self):
        rows = [{'event_id': 'candidate'}, {'event_id': 'new-event'}]
        self.assertTrue(validate_item_coverage('impact_verify', {'candidate'}, rows, 'event_id'))
        self.assertFalse(validate_item_coverage('impact_verify', {'missing'}, rows, 'event_id'))
        self.assertFalse(validate_item_coverage('impact_verify', {'candidate'}, rows+rows[:1], 'event_id'))
        self.assertFalse(validate_item_coverage('memory_verify', {'candidate'}, rows, 'event_id'))
        self.assertFalse(validate_item_coverage('plot_verify', {'candidate'}, rows, 'event_id'))


if __name__ == '__main__':
    unittest.main()
