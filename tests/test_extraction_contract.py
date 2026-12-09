import unittest
from app.story.extraction_contract import proposal_errors,continuity_from_verified,uncertainty_satisfied


class ExtractionContractTests(unittest.TestCase):
    body='小甲发现账上日期对不上。他不知是谁改的。钥匙仍在小乙手中。'

    def test_source_chapter_is_program_owned_without_erasing_story_time(self):
        wrong={'operations':[{'target_id':'event','effective_at':{'chapter_no':99,'story_time_label':'十年前'}}]}
        self.assertTrue(proposal_errors(wrong,self.body,chapter_no=4))
        wrong['operations'][0]['effective_at']['chapter_no']=4
        self.assertEqual(proposal_errors(wrong,self.body,chapter_no=4),[])
        self.assertEqual(wrong['operations'][0]['effective_at']['story_time_label'],'十年前')

    def test_only_independently_supported_referenced_operations_close_uncertainty(self):
        import copy
        unknown={'kind':'memory_evidence_ambiguity','operation_target_ids':['owner'],'reason':'归属证据需核查'}
        op={'target_id':'owner','entity_type':'canon_fact','validation':'verified',
            'claims':[{'claim_id':'c','status':'supported','receipt_id':'engineering-stub'}],
            'verified_claims':[{'claim_id':'c'}]}
        self.assertTrue(uncertainty_satisfied(unknown,[op]))
        for field in ('claims','verified_claims'):
            invalid=copy.deepcopy(op);invalid[field]=[]
            self.assertFalse(uncertainty_satisfied(unknown,[invalid]))
        invalid=copy.deepcopy(op);invalid['claims'][0]['status']='unknown'
        self.assertFalse(uncertainty_satisfied(unknown,[invalid]))
        self.assertFalse(uncertainty_satisfied({**unknown,'operation_target_ids':['missing']},[op]))
        self.assertFalse(uncertainty_satisfied('谜底未揭晓',[op]))

    def test_open_mystery_is_grounded_and_does_not_block_canon(self):
        proposal={'operations':[],'critical_unknowns':[],'narrative_open_questions':[
            {'question':'谁改了账？','evidence':[{'text':'他不知是谁改的。'}]}]}
        self.assertEqual(proposal_errors(proposal,self.body),[])
        self.assertEqual(continuity_from_verified(proposal,[],self.body)['open_threads'],['谁改了账？'])

    def test_blocking_unknown_requires_type_and_actual_operation_reference(self):
        for unknown in ('谜底未揭晓',{'kind':'narrative_open_question','reason':'谜底未揭晓'},
                        {'kind':'memory_evidence_ambiguity','reason':'归属不清','operation_target_ids':['missing']}):
            self.assertTrue(proposal_errors({'operations':[{'target_id':'key-owner'}],'critical_unknowns':[unknown]},self.body))
        self.assertEqual(proposal_errors({'operations':[{'target_id':'key-owner','entity_type':'canon_fact'}],'critical_unknowns':[
            {'kind':'memory_evidence_ambiguity','reason':'当前归属证据有歧义','operation_target_ids':['key-owner']}]},self.body),[])
        self.assertTrue(proposal_errors({'operations':[{'target_id':'key-owner','entity_type':'canon_fact'}]*2},self.body))

    def test_invented_question_without_source_is_rejected(self):
        self.assertTrue(proposal_errors({'operations':[],'narrative_open_questions':[
            {'question':'谁在火星？','evidence':[{'text':'他到了火星。'}]}]},self.body))

    def test_unverified_continuity_note_cannot_reintroduce_rejected_fact(self):
        proposal={'continuity_note':{'new_facts':['小乙死亡'],'state_changes':['钥匙已转手']}}
        result=continuity_from_verified(proposal,[],self.body)
        self.assertNotIn('小乙死亡',str(result));self.assertNotIn('钥匙已转手',str(result))

    def test_continuity_uses_only_verified_operation_evidence(self):
        quote='钥匙仍在小乙手中。';start=self.body.index(quote)
        ops=[{'entity_type':'canon_fact','validation':'verified','evidence':[{'start':start,'end':start+len(quote)}]},
             {'entity_type':'character_state','validation':'proposed','evidence':[{'start':0,'end':5}]}]
        result=continuity_from_verified({},ops,self.body)
        self.assertEqual(result['new_facts'],[quote]);self.assertEqual(result['state_changes'],[])

    def test_subjective_record_keeps_epistemic_label_in_delivery_note(self):
        body='小甲梦见小乙死了。'
        note=continuity_from_verified({},[{'entity_type':'canon_fact','validation':'verified','epistemic':'dream',
            'evidence':[{'start':0,'end':len(body)}]}],body)
        self.assertTrue(note['new_facts'][0].startswith('梦境：'))

    def test_continuity_note_has_bounded_total_length(self):
        body='小甲逐项记下窗边不同的划痕。'*20
        ops=[{'entity_type':kind,'validation':'verified','epistemic':'objective','evidence':[{'start':0,'end':len(body)-i}]}
             for i,kind in enumerate(('canon_fact','character_state','foreshadow')*4)]
        note=continuity_from_verified({},ops,body)
        self.assertLessEqual(sum(len(t) for v in note.values() for t in v),250)
        questions={'narrative_open_questions':[{'question':str(i)+'问'*79,'evidence':[{'text':body}]} for i in range(3)]}
        note=continuity_from_verified(questions,[],body)
        self.assertLessEqual(sum(len(t) for v in note.values() for t in v),250)
