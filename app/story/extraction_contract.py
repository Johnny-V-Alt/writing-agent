"""Typed extraction uncertainties; open mysteries are not missing canon evidence."""
from .verification import locate_quote


def uncertainty_satisfied(item,operations):
    """Resolve only the referenced canon writes already supported by the independent verifier."""
    if not isinstance(item,dict) or item.get('kind')!='memory_evidence_ambiguity':return False
    refs=item.get('operation_target_ids')
    if not isinstance(refs,list) or not refs or not all(isinstance(r,str) for r in refs):return False
    accepted=set()
    for op in operations:
        claims=op.get('claims') or [];verified={c.get('claim_id') for c in op.get('verified_claims') or []}
        if (op.get('validation')=='verified' and op.get('entity_type') in ('character_state','canon_fact')
                and claims and all(c.get('status')=='supported' and c.get('receipt_id')
                                   and c.get('claim_id') in verified for c in claims)):
            accepted.add(op.get('target_id'))
    return set(refs)<=accepted


def proposal_errors(proposal,body,chapter_no=None):
    errors=[];ops=proposal.get('operations')
    if not isinstance(ops,list):return ['operations 必须是数组']
    if len(ops)>8:errors.append('operations 最多8条；合并持续状态，不静默截断')
    if chapter_no is not None:
        for index,op in enumerate(ops):
            time=op.get('effective_at') if isinstance(op,dict) else None
            if isinstance(time,dict):
                declared=time.get('chapter_no',time.get('chapter_order'))
                if declared is not None and (type(declared) is not int or declared!=chapter_no):
                    errors.append(f'operations[{index}].effective_at 章号必须等于当前章节{chapter_no}，历史/计划时间写story_time_label而非冒充另一章')
    targets={str(op.get('target_id')) for op in ops if isinstance(op,dict) and op.get('target_id')
             and op.get('entity_type') in ('character_state','canon_fact')}
    writes=[str(op['target_id']) for op in ops if isinstance(op,dict) and op.get('target_id')
            and op.get('entity_type') in ('character_state','canon_fact')]
    if len(writes)!=len(set(writes)):
        errors.append('同一正史target_id只能有一条最终状态/事实写入；合并字段，过程变化记录为事件')
    unknowns=proposal.get('critical_unknowns',[])
    if not isinstance(unknowns,list):errors.append('critical_unknowns 必须是数组');unknowns=[]
    for i,item in enumerate(unknowns):
        if not isinstance(item,dict):errors.append(f'critical_unknowns[{i}] 必须是有类型及操作引用的对象');continue
        if item.get('kind')!='memory_evidence_ambiguity':
            errors.append(f'critical_unknowns[{i}].kind 只能为 memory_evidence_ambiguity；悬念放 narrative_open_questions')
        refs=item.get('operation_target_ids')
        if not isinstance(refs,list) or not refs or not all(isinstance(r,str) and r in targets for r in refs):
            errors.append(f'critical_unknowns[{i}] 必须引用本次现实状态/事实操作的实际 target_id，伏笔或未揭晓谜底不是正史写入障碍')
        if not isinstance(item.get('reason'),str) or not item['reason'].strip():errors.append(f'critical_unknowns[{i}] 缺少证据歧义说明')
    questions=proposal.get('narrative_open_questions',[])
    if not isinstance(questions,list):errors.append('narrative_open_questions 必须是数组');questions=[]
    for i,item in enumerate(questions):
        if not isinstance(item,dict) or not isinstance(item.get('question'),str) or not item['question'].strip():
            errors.append(f'narrative_open_questions[{i}] 必须包含问题文本');continue
        quotes=item.get('evidence')
        if not isinstance(quotes,list) or not any(isinstance(ev,dict) and locate_quote(body,ev.get('text')) for ev in quotes):
            errors.append(f'narrative_open_questions[{i}] 必须引用引发该悬念的可定位正文，不得凭空加谜题')
    return errors


def continuity_from_verified(proposal,operations,body):
    """Never repeat an unverified model's continuity_note.new_facts/state_changes."""
    facts=[];changes=[];threads=[]
    for op in operations:
        if op.get('validation')!='verified':continue
        excerpts=[]
        for ev in op.get('evidence') or []:
            start,end=ev.get('start'),ev.get('end')
            if type(start) is int and type(end) is int and 0<=start<end<=len(body):excerpts.append(body[start:end])
        if not excerpts:continue
        text='；'.join(dict.fromkeys(excerpts))
        if len(text)>100:text=text[:70]+'……（引文节选）'
        label={'belief':'人物信念：','hearsay':'传闻：','dream':'梦境：','plan':'计划：',
               'negation':'否定记录：','counterfactual':'反事实：','hypothetical':'假设：','lie':'角色谎言：','unknown':'未确定：'}.get(op.get('epistemic'),'')
        text=label+text
        kind=op.get('entity_type')
        if kind=='foreshadow':threads.append(text)
        elif kind=='character_state':changes.append(text)
        elif kind in ('canon_fact','story_event'):facts.append(text)
    for item in proposal.get('narrative_open_questions') or []:
        if isinstance(item,dict) and item.get('question') and any(
            isinstance(ev,dict) and locate_quote(body,ev.get('text')) for ev in item.get('evidence') or []):
            threads.append(item['question'][:100])
    groups={'new_facts':list(dict.fromkeys(facts))[:4],
            'state_changes':list(dict.fromkeys(changes))[:3],'open_threads':list(dict.fromkeys(threads))[:3]}
    if not groups['new_facts'] and not groups['state_changes']:
        groups['new_facts']=['本章无新增已验证的持久事实。']
    output={key:[] for key in groups};remaining=240
    for index in range(4):
        for key,items in groups.items():
            if index<len(items) and len(items[index])<=remaining:
                output[key].append(items[index]);remaining-=len(items[index])
    return output
