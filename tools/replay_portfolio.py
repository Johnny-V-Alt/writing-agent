"""Replay actual committed public-story requests in a fresh OS process, without any model calls."""
import argparse,json,pathlib,sys,os,subprocess,hashlib
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
from app.config import AppContext
from app.two_chapter_acceptance import snapshot_state


def replay_recorded(ctx,book_id,requests):
    """Same offline guards, with 1–5 real recorded requests; not the two-chapter EFFECT gate."""
    directory=pathlib.Path(ctx.data_root).resolve()
    if directory.parent!=pathlib.Path(__file__).resolve().parents[1]/'_devtest' or not directory.name.startswith('portfolio-'):
        raise ValueError('Public experiment roots only')
    before=snapshot_state(ctx.db,book_id)
    manifest=directory/('portfolio-replay-'+book_id+'.json')
    manifest.write_text(json.dumps({'book_id':book_id,'parent_pid':os.getpid(),'expected_state':before,'requests':requests},ensure_ascii=False),encoding='utf-8')
    script=pathlib.Path(__file__).resolve();child_script=script.with_name('v31_replay_child.py')
    env={k:v for k,v in os.environ.items() if k not in ('DEEPSEEK_API_KEY','OPENAI_API_KEY')}
    result={'process_restart':True,'parent_pid':os.getpid(),'before':before,'passed':False,
        'child_script_sha256':hashlib.sha256(child_script.read_bytes()).hexdigest(),
        'runner_sha256':hashlib.sha256(script.read_bytes()).hexdigest()}
    try:
        process=subprocess.run([sys.executable,'-B','-X','utf8',str(script),'--child',str(directory),str(manifest)],
            cwd=script.parents[1],capture_output=True,text=True,encoding='utf-8',env=env,timeout=45,
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0) if os.name=='nt' else 0)
        child=json.loads(process.stdout);result.update(returncode=process.returncode,child=child)
        after=snapshot_state(ctx.db,book_id);result.update(after=after,zero_added=before==after)
        result['passed']=bool(process.returncode==0 and child.get('passed') and child.get('process_pid')!=os.getpid()
            and child.get('model_call_attempts')==0 and child.get('worker_start_attempts')==0
            and child.get('baseline_matches_parent') and child.get('before')==before and child.get('after')==after and before==after)
        if not result['passed']:result['error']=child.get('error') or 'Replay invariants failed'
    except (OSError,ValueError,subprocess.TimeoutExpired) as exc:
        result.update(error=str(exc),after=snapshot_state(ctx.db,book_id))
    return result


def main():
    parser=argparse.ArgumentParser();parser.add_argument('report');args=parser.parse_args()
    path=pathlib.Path(args.report).resolve();run=json.loads(path.read_text(encoding='utf-8'))
    root=pathlib.Path(__file__).resolve().parents[1];directory=pathlib.Path(run['data_root']).resolve()
    if directory.parent!=root/'_devtest' or not directory.name.startswith('portfolio-'):raise ValueError('Public experiment roots only')
    ctx=AppContext(str(directory));rows=[]
    try:
        for book in ctx.db.q('SELECT book_id FROM books ORDER BY book_id'):
            bid=book['book_id'];requests=[]
            for job in ctx.db.q("SELECT * FROM jobs WHERE book_id=? AND state='DELIVERED' ORDER BY chapter_no",(bid,)):
                chapter=ctx.db.q1('SELECT * FROM chapters WHERE book_id=? AND chapter_no=?',(bid,job['chapter_no']))
                requests.append({'request_id':job['request_id'],'directive':json.loads(job['checkpoint_json'])['user_text'],
                    'chapter_no':job['chapter_no'],'job_id':job['job_id'],'body_hash':chapter['body_hash'],'style_snapshot_id':job['style_snapshot_id']})
            rows.append({'book_id':bid,**(replay_recorded(ctx,bid,requests) if requests else {'status':'NOT_RUN','reason':'no delivered requests'})})
        out=path.with_suffix('.replay.json');out.write_text(json.dumps({'scope':'committed request replay; in-flight crash recovery is a separate engineering test','rows':rows},ensure_ascii=False,indent=2),encoding='utf-8')
        print(json.dumps({'report':str(out),'passed':sum(r.get('passed',False) for r in rows),'not_run':sum(r.get('status')=='NOT_RUN' for r in rows)}))
    finally:ctx.db.close()


if __name__=='__main__':
    if len(sys.argv)==4 and sys.argv[1]=='--child':
        from tools.v31_replay_child import replay
        try:result=replay(sys.argv[2],sys.argv[3],portfolio=True)
        except Exception as exc:result={'passed':False,'process_pid':os.getpid(),'error':str(exc)}
        print(json.dumps(result,ensure_ascii=False));raise SystemExit(0 if result.get('passed') else 1)
    main()
