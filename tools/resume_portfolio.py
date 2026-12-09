"""One bounded recovery of public experimental candidates; preserves original failed report."""
import argparse,copy,hashlib,json,pathlib,sqlite3,sys,time
from datetime import datetime,timezone
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
from app.config import AppContext
from app.story.workflow import ChapterWorkflow,assemble_chapter
from app.story.memory import StoryMemory
from app.providers.registry import require_qualification,evaluate_current
from app.acceptance import AcceptanceService
from app.prompts import PROMPT_VERSIONS
from app.util import sha256_text,json_dumps
from tools.run_lock import RunLock
from tools.public_grants import public_grants


def select_verifier(ctx,model):
    from app.providers.runtime import config_for_stage
    from app.providers.openai_compat import OpenAICompatProvider
    from app.providers.base import EgressGate
    generation=copy.deepcopy(ctx.db.get_config('generation',{}));original=config_for_stage(ctx.db,'memory_verify')
    config=dict(original);config['model']=model
    probe=OpenAICompatProvider(config,EgressGate(ctx.db)).probe()
    if probe.get('health')!='ready' or model not in probe.get('installed_models',[]):raise ValueError('Requested verifier is not available on the existing service')
    metadata=next((m for m in probe.get('model_metadata',[]) if m.get('id')==model),{})
    declared=int(metadata.get('context_window') or original.get('declared_context_tokens') or 32768)
    config['declared_context_tokens']=declared;config['tested_context_tokens']=min(32768,declared)
    for field in ('qualified','qualified_roles','model_digest','backend_revision','tokenizer_id'):config.pop(field,None)
    if not generation.get('profiles') or not generation.get('roles'):
        profiles={};routes={}
        for role,stage in (('writer','draft'),('verifier','memory_verify'),('style_analyzer','style_profile')):
            profile=dict(config_for_stage(ctx.db,stage));pid='existing-'+role;profiles[pid]=profile;routes[role]=[pid]
        generation.update(profiles=profiles,roles=routes)
    generation['profiles']['evaluation-verifier']=config;generation['roles']['verifier']=['evaluation-verifier']
    ctx.db.set_config('generation',generation)
    return {'previous_model':original.get('model'),'selected_model':model,'available_models':probe.get('installed_models'),
            'metadata':metadata,'configured_context_guard':config['tested_context_tokens'],'boundary_stress_test':'NOT_RUN'}


def recover_candidate(db,job):
    """Recover only a previously generated version with an exact recorded recheck hash."""
    cp=json.loads(job['checkpoint_json']);revision=cp.get('last_revision') or {}
    expected=(revision.get('report') or {}).get('body_hash')
    retained=revision.get('rejected_candidate')
    if retained:
        scenes=copy.deepcopy(retained['scene_drafts'])
    else:
        ids=revision.get('affected_scene_ids') or []
        if not ids:raise ValueError('No recorded affected scenes; refusing to guess a candidate')
        rows=[json.loads(r[0]) for r in db.q("SELECT payload_json FROM candidate_revisions WHERE job_id=? AND stage='revise' ORDER BY candidate_id",(job['job_id'],))]
        bodies=[r['body'] for r in rows if isinstance(r.get('body'),str) and r['body'].strip()][-len(ids):]
        if len(bodies)!=len(ids):raise ValueError('Incomplete retained candidate scene bodies')
        replacements=dict(zip(ids,bodies));scenes=copy.deepcopy(cp['scene_drafts'])
        for scene in scenes:
            if scene['scene_id'] in replacements:
                scene['body']=replacements[scene['scene_id']];scene['body_hash']=sha256_text(scene['body'])
    merged=assemble_chapter(scenes)
    if not expected or merged['body_hash']!=expected:raise ValueError('Recovered candidate does not match the recorded full-body recheck hash')
    before=(cp.get('draft') or {}).get('body','')
    cp['draft']={**(cp.get('draft') or {}),**merged,'scene_drafts':scenes};cp['scene_drafts']=scenes
    cp['resume_state']='DRAFTED';cp['reverted_revision']=False
    for key in ('final_body','final_title','final_counts','final_report_id','validated_delta','delta'):cp.pop(key,None)
    return cp,{'before_body_hash':sha256_text(before),'candidate_body_hash':merged['body_hash'],'recorded_recheck_hash':expected,'additional_drafting_rounds':0}


def main():
    parser=argparse.ArgumentParser();parser.add_argument('report');parser.add_argument('--max-calls',type=int,default=40)
    parser.add_argument('--qualify',action='store_true');parser.add_argument('--promote-recorded-candidate',action='store_true')
    parser.add_argument('--verifier-model');parser.add_argument('--recover-orphan',action='store_true');args=parser.parse_args()
    root=pathlib.Path(__file__).resolve().parents[1];path=pathlib.Path(args.report).resolve();previous=json.loads(path.read_text(encoding='utf-8'))
    directory=pathlib.Path(previous['data_root']).resolve()
    if directory.parent!=root/'_devtest' or not directory.name.startswith('portfolio-'):raise ValueError('Isolated public experiment roots only')
    changed=[]
    for relative,digest in previous.get('source_manifest',{}).items():
        if relative.startswith('app/') and hashlib.sha256((root/relative).read_bytes()).hexdigest()!=digest:
            changed.append(relative)
    stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ');out=root/'reports'/('recovery-'+stamp+'.json')
    result={'parent_report':path.name,'data_root':str(directory),'status':'RUNNING','jobs':[],'reason':'recover recorded candidates with current qualification; retain drafting rounds and consent usage'}
    result['source_changes']=changed;result['source_manifest']={str(p.relative_to(root)).replace('\\','/'):hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted((root/'app').rglob('*.py'))}
    lock=RunLock(directory).acquire();ctx=AppContext(str(directory));workflow=ChapterWorkflow(ctx)
    def save():out.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    try:
        if args.verifier_model:result['verifier_selection']=select_verifier(ctx,args.verifier_model)
        from app.providers.runtime import config_for_stage
        result['configuration']={s:{k:config_for_stage(ctx.db,s).get(k) for k in ('model','thinking','reasoning_effort','tested_context_tokens','max_output_tokens')} for s in ('draft','revise','extract','quality_review','memory_verify','plot_verify','impact_verify')}
        if args.qualify:
            backup=directory/'checkpoints'/('before-upgrade-'+stamp+'.db');backup.parent.mkdir(exist_ok=True)
            with sqlite3.connect(backup) as target:ctx.db.connect().backup(target)
            result['backup']=str(backup)
            AcceptanceService(ctx)._grant('synthetic',False,['v31-synthetic-qualification'],[],['memory_verify','plot_verify','impact_verify'],160,6000000)
            last=[None]
            def progress(value):
                key=(value.get('round'),value.get('calls',0)//8)
                if key!=last[0]:print(json.dumps({'qualification_progress':value}),flush=True);last[0]=key
            result['qualification']=evaluate_current(ctx.db,progress);save()
        require_qualification(ctx.db,'memory_verify')
        chapter=dict(ctx.config_chapter);chapter['max_calls']=args.max_calls;ctx.db.set_config('chapter',chapter)
        selected=ctx.db.q("SELECT * FROM jobs WHERE state='NEEDS_RECOVERY' AND book_id LIKE 'public-%'")
        if args.recover_orphan:selected += ctx.db.q("SELECT * FROM jobs WHERE state IN ('REVISING','DRAFTED','FINAL_VALIDATED','PLANNED') AND book_id LIKE 'public-%'")
        for job in selected:
            before={'calls':job['generation_calls_used'],'limit':job['generation_calls_limit'],'revisions':job['revision_rounds_used']}
            if args.max_calls<=before['calls']:raise ValueError('New limit must exceed actual spent calls')
            if args.promote_recorded_candidate:
                cp,promotion=recover_candidate(ctx.db,job)
                ctx.db.execute('UPDATE jobs SET checkpoint_json=? WHERE job_id=?',(json_dumps(cp),job['job_id']))
                ctx.db.audit('recorded_candidate_restored',{'job_id':job['job_id'],**promotion},job['book_id'])
                before['candidate_recovery']=promotion
            if args.qualify:
                before['prompt_versions']=json.loads(job['prompt_versions_json'])
                ctx.db.execute('UPDATE jobs SET prompt_versions_json=? WHERE job_id=?',(json_dumps(PROMPT_VERSIONS),job['job_id']))
            ctx.db.execute('UPDATE jobs SET generation_calls_limit=? WHERE job_id=?',(args.max_calls,job['job_id']))
            ctx.db.audit('experiment_budget_corrected',{'job_id':job['job_id'],'before':before,'new_limit':args.max_calls,'reason':result['reason']},job['book_id'])
            from app.providers.request_resolver import ROLE_FOR_STAGE
            public_grants(ctx,job['book_id'],list(ROLE_FOR_STAGE))
            start=time.monotonic();workflow.resume(job['job_id'])
            while True:
                current=workflow.get_job(job['job_id'])
                if current['state'] in ('DELIVERED','NEEDS_RECOVERY','PAUSED_RESOURCE','NEEDS_CLARIFICATION','CANCELLED'):break
                if time.monotonic()-start>600:workflow.cancel(job['job_id']);raise TimeoutError('Recovery reached its time limit')
                time.sleep(.3)
            row={'job_id':job['job_id'],'book_id':job['book_id'],'chapter_no':job['chapter_no'],'before':before,
                 'after':current,'elapsed_seconds':time.monotonic()-start}
            if current['state']=='DELIVERED':
                chapter=StoryMemory(ctx).get_chapter(job['book_id'],job['chapter_no'])
                row['export']=StoryMemory(ctx).export_chapter(chapter['chapter_id'],'md')['path']
                row['body_char_count']=chapter['counts']['body_char_count']
            result['jobs'].append(row);save()
        result['status']='RECOVERED_DELIVERED' if result['jobs'] and all(r['after']['state']=='DELIVERED' for r in result['jobs']) else 'INCOMPLETE'
    except Exception as exc:result.update(status='BLOCKED_OR_FAILED',error={'code':getattr(exc,'code',type(exc).__name__),'message':str(exc)})
    finally:save();ctx.db.close();lock.release();print(json.dumps({'report':str(out),'status':result['status']}))


if __name__=='__main__':main()
