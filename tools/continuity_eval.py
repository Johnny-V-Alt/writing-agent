"""Post-hoc model-assisted evaluation of public committed prose, separate from writing/check budgets."""
from __future__ import annotations
import argparse,collections,json,pathlib,sys,hashlib
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
from app.config import AppContext
from app.acceptance import AcceptanceService
from app.providers.runtime import provider_for_stage
from app.providers.registry import require_qualification,assert_response_identity
from app.providers.request_resolver import resolve_stage_request
from app.providers.base import GenerateRequest
from app.story.verification import verify_claims
from app.util import sha256_text,json_dumps


def claim(subject,predicate,value,category,no,book_id,*,holder=None,patient=None,scope='chapter_end'):
    return {'contract_version':'3.0','claim_id':f'{category}-{no}','operation_id':f'eval-{category}-{no}',
        'book_id':book_id,'subject':{'id':subject['id'],'name':subject['name'],'aliases':[]},
        'relation':{'predicate':predicate,'agent_id':subject['id'],'patient_id':patient,'object_ids':[], 'property_path':[predicate]},
        'typed_value':{'kind':'string','value':value},'epistemic':'objective','holder_id':holder,
        'effective_time':{'scope':scope,'chapter_no':no,'scene_id':None,'event_id':None,'label':f'第{no}章'+('末' if scope=='chapter_end' else '主事件发生时')},
        'critical':True,'source_operation':{'entity_type':'canon_fact','op':'add','target_id':f'eval-{category}-{no}','before_version':None}}


def evaluate(path):
    root=pathlib.Path(__file__).resolve().parents[1];path=pathlib.Path(path).resolve()
    run=json.loads(path.read_text(encoding='utf-8'));directory=pathlib.Path(run['data_root']).resolve()
    if directory.parent!=root/'_devtest' or not directory.name.startswith('portfolio-'):raise ValueError('Only isolated public-story runs are accepted')
    gold=run.get('frozen_evaluation_snapshot') or json.loads((root/'experiments/harbor-eval.json').read_text(encoding='utf-8'))
    ctx=AppContext(str(directory));out=path.with_suffix('.continuity.json')
    report={'generation_run':path.name,'evaluation_dataset_hash':sha256_text(json_dumps(gold)),
            'evaluator_sha256':hashlib.sha256(pathlib.Path(__file__).read_bytes()).hexdigest(),
            'judge':'same configured verifier, separate post-hoc calls; same-model bias remains',
            'human':'NOT_RUN','rows':[],'calls':0,'status':'RUNNING',
            'call_count_policy':'provider invocations attempted, including failures; not a claim that every invocation reached the server'}
    def save():out.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    try:
        require_qualification(ctx.db,'memory_verify');provider=provider_for_stage(ctx.db,'memory_verify')
        if provider.provider_id=='mock':raise RuntimeError('Mock cannot evaluate real continuity')
        for book in ctx.db.q('SELECT book_id FROM books ORDER BY book_id'):
            bid=book['book_id'];is_holdout=bid.endswith('-holdout');spec=gold['holdout'] if is_holdout else gold
            entities=spec['entities'];by_name={v['name']:v for v in entities};subject=entities[0];item=entities[-1]
            chapters=ctx.db.q('SELECT * FROM chapters WHERE book_id=? ORDER BY chapter_no',(bid,))
            if not chapters:report['rows'].append({'book_id':bid,'status':'NOT_RUN','reason':'no committed prose'});save();continue
            AcceptanceService(ctx)._grant('public-posthoc',False,[bid],[],['memory_verify'],20,2000000)
            cumulative=''
            for chapter in chapters:
                no=chapter['chapter_no'];expected=next(r for r in spec['chapters'] if r['no']==no)
                cumulative+=f'\n第{no}章\n'+chapter['body'];claims=[];categories={}
                def add(s,p,v,category,**kw):
                    c=claim(s,p,v,category,no,bid,**kw);claims.append(c);categories[c['claim_id']]=category
                if not is_holdout:
                    add(by_name['老周'],'relationship','陈默的师父，无血缘关系','relationship',patient='chen')
                    add(subject,'location',expected['location'],'location',scope='scene_event')
                else:
                    relation=spec['relation_claim']
                    add(by_name[relation['subject']],'relationship',relation['text'],'relationship',patient=by_name[relation['patient']]['id'])
                    add(subject,'location',expected['location'],'location',scope='scene_event')
                add(item,'owner',expected['owner'],'ownership')
                add(subject,'event_time',expected['time'],'timeline',scope='scene_event')
                if not is_holdout and no in (3,4):
                    add(by_name['许澄'],'known_facts','尚不知道账本日期异常','knowledge',holder='xu')
                def call(stage,payload):
                    require_qualification(ctx.db,stage)
                    resolved=resolve_stage_request(stage,payload,provider.config,response_mode='json',temperature=.1)
                    report['calls']+=1
                    result=provider.generate(GenerateRequest(stage=stage,messages=resolved.messages,payload=payload,response_mode='json',
                        max_output_tokens=resolved.max_output_tokens,temperature=resolved.temperature,book_id=bid,
                        request_id=f'posthoc-{no}',data_categories=['novel_body','novel_memory']))
                    assert_response_identity(ctx.db,result)
                    if not result.schema_valid or not isinstance(result.parsed,dict):raise RuntimeError('Post-hoc response is not a JSON object')
                    return result.parsed
                checked=verify_claims(call,cumulative,claims,entities=entities)
                rows=[{'category':categories[cid],**result} for cid,result in checked['claims'].items()]
                report['rows'].append({'book_id':bid,'chapter_no':no,'status':'EVALUATED','body_hash':sha256_text(cumulative),'claims':rows})
                save()
        aggregate={}
        for row in report['rows']:
            arm=row['book_id'].split('-')[-1];target=aggregate.setdefault(arm,{})
            for item in row.get('claims',[]):
                counts=target.setdefault(item['category'],{'supported':0,'contradicted':0,'unknown':0})
                status=item.get('status','unknown');counts[status]=counts.get(status,0)+1
        report.update(status='EVALUATED_WITH_LIMITS' if any(r.get('status')=='EVALUATED' for r in report['rows']) else 'NOT_RUN_NO_FORMAL_CHAPTERS',model_assisted_counts=aggregate)
    except Exception as exc:report.update(status='BLOCKED_OR_FAILED',error={'code':getattr(exc,'code',type(exc).__name__),'message':str(exc)})
    finally:save();ctx.db.close();print(json.dumps({'report':str(out),'status':report['status'],'calls':report['calls']}))


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('report');evaluate(parser.parse_args().report)
