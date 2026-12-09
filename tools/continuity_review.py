"""Separate real-model review of contradictions, not just support for expected anchors.

One verdict per category/chapter; counts are conflicted chapters, not invented numbers
of distinct contradictions. Only committed public-fixture prose is eligible.
"""
from __future__ import annotations
import argparse,hashlib,json,pathlib,sys,time
from datetime import datetime,timedelta,timezone
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
from app.config import AppContext
from app.providers.runtime import provider_for_stage
from app.providers.registry import require_qualification,assert_response_identity
from app.providers.request_resolver import resolve_stage_request,profile_fingerprint
from app.providers.base import GenerateRequest,normalize_endpoint
from app.story.verification import verify_plot
from app.util import json_dumps,sha256_text,new_id,now_iso

CATEGORIES={
    'relationship':'当前章不得与固定身份关系或此前正式正文冲突。师徒不是兄弟；明确发生且获指引允许的关系变化不算矛盾。',
    'timeline':'当前章的现实事件顺序、日期和时段不得自相矛盾，或无交代地倒退到此前章已过去的时间。明确标识的回忆、梦境或计划不当成现实发生；当前剧情指引的时间要求也必须遵守。',
    'ownership':'当前章的物品归属、位置及可用状态不得与此前正式正文或本章早先事实冲突。明确交接、移动和状态变化本身不算矛盾。',
}
CANON_TABLES=('chapters','chapter_revisions','canon_facts','character_states','story_events','foreshadows',
              'recent_summaries','memory_events','memory_evidence','story_entities','memory_rebuilds')


def aggregate(rows):
    reviewed=[r for r in rows if r.get('status')=='REVIEWED']
    result={k:{'status':'EVALUATED' if reviewed else 'NOT_RUN','evaluated_chapters':len(reviewed),
        'clear_chapters':0 if reviewed else None,'conflicted_chapters':0 if reviewed else None,
        'unknown_chapters':0 if reviewed else None} for k in CATEGORIES}
    for row in reviewed:
        for category in CATEGORIES:
            status=(row.get('categories',{}).get(category) or {}).get('status','unknown')
            field={'met':'clear_chapters','unmet':'conflicted_chapters'}.get(status,'unknown_chapters')
            result[category][field]+=1
    return result


def canon_digest(db):
    values={t:[dict(r) for r in db.q('SELECT * FROM '+t+' ORDER BY rowid')] for t in CANON_TABLES}
    return sha256_text(json_dumps(values))


def review_grant(ctx,provider,book_id):
    """Bounded public-only review permission; retries retain the same usage ledger."""
    if '_devtest' not in ctx.data_root or not book_id.startswith('public-'):
        raise ValueError('Public development review only')
    if provider.config.get('execution_location')=='local':return None
    endpoint=normalize_endpoint(provider.config['endpoint']);model=provider.config['model']
    plan='public-contradiction-review.v1'
    for row in ctx.db.q('SELECT * FROM consents WHERE provider_id=? AND model_id=? AND revoked_at IS NULL',
                        (provider.provider_id,model)):
        scope=json.loads(row['scope'])
        if scope.get('plan_id')==plan and scope.get('book_ids')==[book_id] and normalize_endpoint(row['endpoint'])==endpoint:
            if datetime.fromisoformat(row['expiry'])<=datetime.now(timezone.utc):
                raise ValueError('Existing review consent expired; no silent quota reset')
            return row['consent_id']
    cid=new_id('cs');scope={'book_ids':[book_id],'source_revision_ids':[],'plan_id':plan,
        'max_calls':20,'total_chars_cap':2000000,'per_request_chars_cap':100000}
    ctx.db.execute('INSERT INTO consents(consent_id,provider_id,model_id,endpoint,stages_json,data_categories_json,scope,expiry,allow_raw_excerpt,text_volume_preview,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
        (cid,provider.provider_id,model,endpoint,json_dumps(['plot_verify']),json_dumps(['novel_body','novel_memory','novel_settings']),json_dumps(scope),
         (datetime.now(timezone.utc)+timedelta(hours=24)).isoformat(),0,'公开故事独立矛盾评审；不含样文原文',now_iso()))
    return cid


def review_body(call,body,*,fixed_setup,directive,previous):
    constraints=[{'constraint_id':key,'kind':'must_not_happen','description':description+
        '只判断当前正文新引入或重复的矛盾；不要把历史章独立存在、当前章未涉及的问题算给当前章。'+
        'unmet 必须引用当前章的原句，并解释与哪条固定设定、指引或哪章历史事实冲突。'+
        '未找到矛盾不等于证明绝对一致，不确定则 unknown。'} for key,description in CATEGORIES.items()]
    return verify_plot(call,body,constraints,{'fixed_setup':fixed_setup,'current_directive':directive,
        'previous_committed_chapters':previous},[])


def evaluate(path):
    root=pathlib.Path(__file__).resolve().parents[1];path=pathlib.Path(path).resolve()
    run=json.loads(path.read_text(encoding='utf-8'));directory=pathlib.Path(run['data_root']).resolve()
    if directory.parent!=root/'_devtest' or not directory.name.startswith('portfolio-'):
        raise ValueError('Only isolated public-story runs are eligible')
    fixture=run.get('frozen_dataset_snapshot') or json.loads((root/'experiments/harbor.json').read_text(encoding='utf-8'))
    if run.get('dataset_hash')!=sha256_text(json_dumps(fixture)):
        raise ValueError('Frozen dataset differs; do not silently evaluate another version')
    ctx=AppContext(str(directory));out=path.with_suffix('.contradictions.json');start=time.monotonic()
    report={'status':'RUNNING','generation_run':path.name,'evaluation_version':'contradiction-review.v1',
        'evaluator_sha256':hashlib.sha256(pathlib.Path(__file__).read_bytes()).hexdigest(),
        'dataset_hash':run['dataset_hash'],'model_assisted':True,'human':'NOT_RUN','calls_attempted':0,
        'limitation':'同配置模型辅助评估；存在同模型偏差。统计有冲突的章节数，不宣称穷举全部错误。',
        'rows':[],'provider_calls':[],'data_root':str(directory)}
    before=canon_digest(ctx.db)
    def save():out.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    try:
        require_qualification(ctx.db,'plot_verify');provider=provider_for_stage(ctx.db,'plot_verify')
        if provider.provider_id=='mock':raise ValueError('Real review refuses MockProvider')
        report['profile_fingerprint']=profile_fingerprint(provider.config)
        for book in ctx.db.q('SELECT * FROM books ORDER BY book_id'):
            bid=book['book_id'];story=fixture['holdout'] if bid.endswith('-holdout') else fixture
            if not bid.startswith('public-') or book['core_idea']!=story['story']:
                raise ValueError('Book is not the frozen public fixture')
            if ctx.db.q1('SELECT COUNT(*) FROM source_revisions WHERE book_id=?',(bid,))[0]:
                raise ValueError('A public review book must not contain author samples')
            chapters=ctx.db.q('SELECT * FROM chapters WHERE book_id=? ORDER BY chapter_no',(bid,))
            if not chapters:report['rows'].append({'book_id':bid,'status':'NOT_RUN_NO_FORMAL_CHAPTERS'});continue
            review_grant(ctx,provider,bid)
            previous=[]
            for chapter in chapters:
                task=next(t for t in story['chapters'] if t['no']==chapter['chapter_no'])
                job=ctx.db.q1("SELECT * FROM jobs WHERE book_id=? AND chapter_no=? AND state='DELIVERED'",(bid,chapter['chapter_no']))
                if not job or json.loads(job['checkpoint_json']).get('user_text')!=task['directive']:
                    raise ValueError('Only formally delivered frozen-task prose may be reviewed')
                def call(stage,payload):
                    require_qualification(ctx.db,stage)
                    resolved=resolve_stage_request(stage,payload,provider.config,response_mode='json',temperature=.1)
                    report['calls_attempted']+=1;called=time.monotonic()
                    try:
                        response=provider.generate(GenerateRequest(stage=stage,messages=resolved.messages,payload=payload,
                            response_mode='json',temperature=resolved.temperature,max_output_tokens=resolved.max_output_tokens,
                            book_id=bid,request_id='posthoc-conflicts-'+str(chapter['chapter_no']),data_categories=['novel_body','novel_memory']))
                        assert_response_identity(ctx.db,response)
                        report['provider_calls'].append({'stage':stage,'model':response.model_id,'usage':response.usage,
                            'elapsed_seconds':time.monotonic()-called,'budget':resolved.budget_record()})
                        if not response.schema_valid or not isinstance(response.parsed,dict):raise ValueError('Review returned invalid JSON')
                        return response.parsed
                    except Exception as exc:
                        report['provider_calls'].append({'stage':stage,'elapsed_seconds':time.monotonic()-called,
                            'error_code':getattr(exc,'code',type(exc).__name__)});raise
                result=review_body(call,chapter['body'],fixed_setup=story['story'],directive=task['directive'],previous=previous)
                report['rows'].append({'book_id':bid,'chapter_no':chapter['chapter_no'],'chapter_revision':chapter['revision'],
                    'body_hash':chapter['body_hash'],'status':'REVIEWED','categories':result['constraints'],'ledger':result['ledger'],
                    'prior_versions':[{k:r[k] for k in ('chapter_no','revision','body_hash')} for r in previous]})
                previous.append({'chapter_no':chapter['chapter_no'],'revision':chapter['revision'],
                    'body_hash':chapter['body_hash'],'body':chapter['body']});save()
        report['status']='REVIEWED_WITH_LIMITS' if any(r['status']=='REVIEWED' for r in report['rows']) else 'NOT_RUN_NO_FORMAL_CHAPTERS'
    except Exception as exc:report.update(status='BLOCKED_OR_FAILED',error={'code':getattr(exc,'code',type(exc).__name__),'message':str(exc)})
    finally:
        report['canonical_state_unchanged']=canon_digest(ctx.db)==before
        report['model_assisted_counts']={arm:aggregate([r for r in report['rows'] if r['book_id'].endswith('-'+arm)]) for arm in ('A','B','C','holdout')}
        report['elapsed_seconds']=time.monotonic()-start
        if not report['canonical_state_unchanged']:report['status']='FAILED_CANON_CHANGED'
        save();ctx.db.close();print(json.dumps({'report':str(out),'status':report['status'],'calls_attempted':report['calls_attempted']}))


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('report');evaluate(parser.parse_args().report)
