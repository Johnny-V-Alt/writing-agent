"""Real-provider, qualification-respecting A/B/C experiment. Never enables Mock.

Private configuration and generated prose remain under ignored _devtest/reports.
The public dataset contains literal diagnostic probes, not a semantic gold oracle.
"""
from __future__ import annotations
import argparse,copy,json,sqlite3,sys,time,subprocess,hashlib
from pathlib import Path
from datetime import datetime,timezone
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.config import AppContext
from app.story.memory import StoryMemory
from app.story.workflow import ChapterWorkflow
from app.providers.registry import current_qualification,require_qualification,evaluate_current
from app.providers.runtime import config_for_stage
from app.errors import AppError
from app.util import json_dumps,now_iso,sha256_text
from tools.public_grants import public_grants,outbound_count
from tools.run_lock import RunLock

def setup(ctx,story,book_id,characters=()):
    now=now_iso()
    ctx.db.execute("INSERT INTO books(book_id,title_working,core_idea,story_direction,pov_policy,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                   (book_id,"公开合成实验",story,story,"third_limited",now,now))
    for character in characters:
        ctx.db.execute("INSERT INTO character_states VALUES(?,?,?,?,?,?,?,?)",
            (character["id"],book_id,character["name"],"[]",json_dumps({"identity":character["role"]}),1,"active",now))
        ctx.db.execute("INSERT INTO canon_facts(fact_id,book_id,subject_id,predicate,value_json,epistemic,status,source_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("lock-"+character["id"],book_id,character["id"],"identity",json_dumps(character["role"]),"objective","active",json_dumps({"source":"public_frozen_setup"}),now))
    profile={"core_rules":[],"substyles":[],"pov_analysis":{"pov":"third_limited"},"source_revision_ids":[]}
    pid="profile-"+book_id;sid="dev-"+book_id
    ctx.db.execute("INSERT INTO profile_revisions VALUES(?,?,?,?,?,?,?,?,?)",(pid,1,book_id,"development_test",json_dumps(profile),sha256_text(json_dumps(profile)),now,None,None))
    ctx.db.execute("INSERT INTO style_snapshots VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",(sid,book_id,pid,1,"no-index","[]","development_test","substyle.v1",0,None,now,None))
    return sid

def measure(body,title,task):
    from app.story.context_trace import title_findings
    conflicts=[]
    for phrase in task["forbidden_literals"]:
        if phrase in body:
            start=body.index(phrase);conflicts.append({"text":phrase,"start":start,"end":start+len(phrase),"status":"literal_violation"})
    return {"title_findings":title_findings(title,task["no"]),"literal_conflicts":conflicts,
            "literal_constraints":[{"text":p,"status":"met" if p in body else "unknown"} for p in task["must"]],
            "semantic_continuity":"NOT_INFERRED_FROM_LITERAL_CHECKS","human":"NOT_RUN"}


def configure_experiment(ctx,args):
    chapter=dict(ctx.config_chapter);chapter['max_calls']=args.max_calls
    ctx.db.set_config('chapter',chapter)
    generation=dict(ctx.db.get_config('generation',{}))
    verifier_output=getattr(args,'verifier_output_tokens',None)
    if verifier_output:
        if not generation.get('profiles') or not generation.get('roles'):
            profiles={};roles={}
            for role,stage in (('writer','draft'),('verifier','memory_verify'),('style_analyzer','style_profile')):
                profiles[role]=dict(config_for_stage(ctx.db,stage));roles[role]=[role]
            generation.update(profiles=profiles,roles=roles)
        generation=copy.deepcopy(generation)
        from app.providers.request_resolver import ROLE_FOR_STAGE
        verifier_stages=[stage for stage,role in ROLE_FOR_STAGE.items() if role=='verifier']
        choices=generation['roles']['verifier']
        if isinstance(choices,str):choices=[choices]
        routes=[]
        for pid in choices:
            # A profile can serve both writer and verifier: isolate this override.
            selected=copy.deepcopy(generation['profiles'][pid])
            selected['max_output_tokens']=int(verifier_output)
            selected['stage_output_tokens']={**(selected.get('stage_output_tokens') or {}),
                                             **{stage:int(verifier_output) for stage in verifier_stages}}
            isolated='portfolio-verifier-'+str(pid)
            generation['profiles'][isolated]=selected;routes.append(isolated)
        generation['roles']['verifier']=routes
    if args.structured_thinking=='disabled':
        stages=dict(generation.get('stage_thinking') or {})
        for stage in ('extract','revise'):stages[stage]={'thinking':'disabled'}
        generation['stage_thinking']=stages
    ctx.db.set_config('generation',generation)
    if verifier_output:
        actual={stage:config_for_stage(ctx.db,stage)['max_output_tokens'] for stage in verifier_stages}
        if any(value!=int(verifier_output) for value in actual.values()):
            raise ValueError('Explicit verifier output ceiling did not reach effective stage configuration: '+str(actual))

def run(args):
    root=Path(__file__).resolve().parents[1];fixture=json.loads((root/"experiments/harbor.json").read_text(encoding="utf-8"))
    stamp=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    directory=root/"_devtest"/("portfolio-"+stamp);ctx=AppContext(str(directory))
    lock=RunLock(directory).acquire()
    source=sqlite3.connect(Path(args.private_config_db).resolve().as_uri()+"?mode=ro",uri=True)
    for key in ("generation","privacy","qualification_registry_v31"):
        row=source.execute("SELECT value FROM config WHERE key=?",(key,)).fetchone()
        if row:ctx.db.set_config(key,json.loads(row[0]))
    source.close()
    configure_experiment(ctx,args)
    roles={stage:config_for_stage(ctx.db,stage) for stage in ("brief","plan","draft","revise","extract","quality_review","memory_verify","plot_verify","impact_verify")}
    if any(c.get("adapter")=="mock" for c in roles.values()):raise RuntimeError("Real experiment refuses MockProvider in every role")
    out=root/"reports"/("portfolio-"+stamp+".json");out.parent.mkdir(exist_ok=True)
    report={"created_at":datetime.now(timezone.utc).isoformat(),"git_head":subprocess.check_output(["git","rev-parse","HEAD"],cwd=root,text=True).strip(),
        "source_dirty":bool(subprocess.check_output(["git","status","--porcelain"],cwd=root,text=True).strip()),
        "dataset_hash":sha256_text(json_dumps(fixture)),"models":{k:v.get("model") for k,v in roles.items()},
        "repeats":args.repeats,"seed":"Provider default; not assumed deterministic","chapters":[],"status":"RUNNING",
        "style":"public neutral rules; development_test snapshot, never author confirmation","human_evaluation":"NOT_RUN","data_root":str(directory)}
    report['frozen_dataset_snapshot']=fixture
    report['frozen_evaluation_snapshot']=json.loads((root/'experiments/harbor-eval.json').read_text(encoding='utf-8'))
    report['experiment_scope']={'arms':args.arms,'chapter_limit':args.limit_chapters,'max_calls_per_chapter':args.max_calls,'structured_thinking':args.structured_thinking,'verifier_output_tokens':getattr(args,'verifier_output_tokens',None)}
    report["source_manifest"]={str(p.relative_to(root)).replace('\\','/'):hashlib.sha256(p.read_bytes()).hexdigest()
        for folder in ('app','experiments','tools') for p in sorted((root/folder).rglob('*')) if p.is_file() and '__pycache__' not in str(p)}
    report["configuration"]={stage:{k:cfg.get(k) for k in ('adapter','model','temperature','seed','max_output_tokens','tested_context_tokens','thinking','reasoning_effort','supports_thinking','timeout_seconds')}
        for stage,cfg in roles.items()}
    report["chapter_policy"]=ctx.config_chapter
    def save():out.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
    save()
    try:
        if args.qualify:
            from app.acceptance import AcceptanceService
            AcceptanceService(ctx)._grant("synthetic",False,["v31-synthetic-qualification"],[],["memory_verify","plot_verify","impact_verify"],160,6000000)
            last=[None]
            def progress(d):
                signature=(d.get("round"),d.get("calls",0)//8)
                if signature!=last[0]:
                    print(json.dumps({"qualification_progress":d},ensure_ascii=False),flush=True);last[0]=signature
            report["qualification"]=evaluate_current(ctx.db,progress);save()
        report["qualification_status"]=current_qualification(ctx.db)["status"]
        for repeat in range(args.repeats):
            for arm in args.arms:
                if arm=='holdout' and any(a in args.arms for a in ('A','B','C')):
                    done=[c for c in report['chapters'] if c.get('repeat')==repeat and c.get('arm') in ('A','B','C')]
                    if len(done)!=15 or any(c.get('state')!='DELIVERED' for c in done):
                        report['holdout_status']='NOT_RUN_DEVELOPMENT_INCOMPLETE';save();continue
                story=fixture if arm!="holdout" else fixture["holdout"]
                bid=f"public-{repeat}-{arm}";sid=setup(ctx,story["story"],bid,story.get("characters",[]))
                workflow=ChapterWorkflow(ctx);memory=workflow.memory
                original=memory.retrieve_bundle
                def retrieve(book,brief,user_text="",mode=arm):
                    bundle=original(book,brief,user_text)
                    if mode in ("A","B"):
                        for field in ("facts","relevant_facts","fallback_facts","characters","story_events","foreshadows","character_knowledge","previous_chapter_tail","recent_intents","corrections","provenance"):
                            bundle[field]="" if field=="previous_chapter_tail" else []
                        bundle['character_knowledge']={}
                        initial_ids={c['id'] for c in story.get('characters',[])}
                        bundle['core_facts']=[r for r in bundle.get('core_facts',[]) if r.get('fact_id') in {'lock-'+i for i in initial_ids}]
                        # IDs/versions are mechanical contract metadata, not narrative state.
                        bundle['characters']=[{'character_id':r['character_id'],'name':r['name'],'aliases':json.loads(r['aliases_json']),
                            'version':r['version'],'state':{}} for r in ctx.db.q('SELECT * FROM character_states WHERE book_id=?',(bid,)) if r['character_id'] in initial_ids]
                        if mode=="A":bundle["recent_summaries"]=[]
                    return bundle
                memory.retrieve_bundle=retrieve
                # The production verifier gate runs even for a controlled development style.
                from app.acceptance import AcceptanceService
                stages=list(__import__('app.providers.request_resolver',fromlist=['ROLE_FOR_STAGE']).ROLE_FOR_STAGE)
                grants=public_grants(ctx,bid,stages)
                start=time.monotonic()
                try:result=workflow.submit(bid,"chapter-1",story["chapters"][0]["directive"],style_snapshot_id=sid)
                except AppError as exc:
                    report["chapters"].append({"arm":arm,"repeat":repeat,"chapter_no":1,"status":"BLOCKED","error":exc.to_dict(),"elapsed_seconds":time.monotonic()-start})
                    raise
                for task in story["chapters"][:args.limit_chapters or None]:
                    if task['no']!=1:start=time.monotonic()
                    before=outbound_count(ctx.db,grants) if task['no']!=1 else 0
                    if task["no"]!=1:result=workflow.submit(bid,"chapter-"+str(task["no"]),task["directive"],style_snapshot_id=sid)
                    jid=result["job"]["job_id"]
                    while True:
                        job=workflow.get_job(jid)
                        if job["state"] in ("DELIVERED","NEEDS_RECOVERY","NEEDS_CLARIFICATION","PAUSED_RESOURCE","CANCELLED"):break
                        if time.monotonic()-start>args.timeout:
                            workflow.cancel(jid)
                            raise AppError('MODEL_UNAVAILABLE',stage='experiment_timeout',message='实验章节达到时间上限，已请求取消；正在等待的Provider结果未用于提交。')
                        time.sleep(.5)
                    row={"arm":arm,"repeat":repeat,"chapter_no":task["no"],"state":job["state"],"calls":job.get("generation_calls"),"revisions":job.get("revision_rounds_used"),"elapsed_seconds":time.monotonic()-start,"error":job.get("error")}
                    row['authorized_outbound_attempts']=outbound_count(ctx.db,grants)-before
                    row['provider_results']=job.get('provider_calls') or []
                    if job["state"]=="DELIVERED":
                        chapter=memory.get_chapter(bid,task["no"]);row["deterministic"]=measure(chapter["body"],chapter["title"],task)
                        row["model_reports"]=[json.loads(r["payload_json"]) for r in ctx.db.q("SELECT payload_json FROM check_reports WHERE job_id=?",(jid,))]
                        row["export"]=memory.export_chapter(chapter["chapter_id"],"md")["path"]
                    report["chapters"].append(row);save()
                    if job["state"]!="DELIVERED":break
        expected=args.repeats*sum(min(2 if arm=='holdout' else 5,args.limit_chapters or 5) for arm in args.arms)
        complete=len(report['chapters'])==expected and all(c.get('state')=='DELIVERED' for c in report['chapters'])
        full=set(args.arms)=={'A','B','C','holdout'} and not args.limit_chapters
        report["status"]=("COMPLETED_GENERATION_ONLY" if full else 'PRECHECK_DELIVERED') if complete else 'INCOMPLETE'
    except KeyboardInterrupt:report.update(status='OPERATOR_STOPPED',reason='Interrupted; persistent candidate and current stage retained, no completeness claim')
    except AppError as exc:report.update(status="BLOCKED",blocking_error=exc.to_dict(),experiments="NOT_RUN_WHERE_GATE_BLOCKED")
    except Exception as exc:report.update(status="FAILED",blocking_error={"type":type(exc).__name__,"message":str(exc)})
    finally:save();print(json.dumps({"report":str(out),"status":report["status"],"chapters_recorded":len(report["chapters"])}),flush=True);ctx.db.close();lock.release()
    return 0 if report["status"] in ("COMPLETED_GENERATION_ONLY",'PRECHECK_DELIVERED') else 2

if __name__=="__main__":
    parser=argparse.ArgumentParser();parser.add_argument("--private-config-db",required=True);parser.add_argument("--qualify",action="store_true");parser.add_argument("--repeats",type=int,default=1);parser.add_argument("--timeout",type=int,default=600)
    parser.add_argument('--arms',nargs='+',choices=['A','B','C','holdout'],default=['A','B','C','holdout']);parser.add_argument('--limit-chapters',type=int,choices=range(1,6));parser.add_argument('--max-calls',type=int,default=40);parser.add_argument('--structured-thinking',choices=['preserve','disabled'],default='preserve')
    parser.add_argument('--verifier-output-tokens',type=int,choices=[8192,12288,16384],help='Explicit verifier profile ceiling in the isolated experiment only; writer and source database unchanged')
    raise SystemExit(run(parser.parse_args()))
