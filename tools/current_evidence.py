"""Snapshot current public recovery evidence without rewriting an earlier run report."""
import argparse,hashlib,json,pathlib,subprocess,sys
from datetime import datetime,timezone
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
from app.config import AppContext
from app.story.workflow import ChapterWorkflow
from app.story.memory import StoryMemory
from app.providers.registry import current_qualification
from app.providers.runtime import config_for_stage
from tools.portfolio_experiment import measure
from tools.portfolio_summary import render


def main():
    parser=argparse.ArgumentParser();parser.add_argument('parent_report');args=parser.parse_args()
    root=pathlib.Path(__file__).resolve().parents[1];parent=pathlib.Path(args.parent_report).resolve();base=json.loads(parent.read_text(encoding='utf-8'))
    directory=pathlib.Path(base['data_root']).resolve()
    if directory.parent!=root/'_devtest' or not directory.name.startswith('portfolio-'):raise ValueError('Public isolated roots only')
    ctx=AppContext(str(directory));workflow=ChapterWorkflow(ctx);memory=StoryMemory(ctx)
    stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ');out=root/'reports'/('portfolio-current-'+stamp+'.json')
    fixture=base.get('frozen_dataset_snapshot') or json.loads((root/'experiments/harbor.json').read_text(encoding='utf-8'))
    report={'created_at':datetime.now(timezone.utc).isoformat(),'parent_report':parent.name,
        'git_head':subprocess.check_output(['git','rev-parse','HEAD'],cwd=root,text=True).strip(),'source_dirty':True,
        'source_manifest':{str(p.relative_to(root)).replace('\\','/'):hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted((root/'app').rglob('*.py'))},
        'dataset_hash':base['dataset_hash'],'repeats':1,'seed':'recovery of recorded candidate, no additional drafting rounds',
        'style':'public neutral development snapshot, no author confirmation','data_root':str(directory),'human_evaluation':'NOT_RUN',
        'experiment_scope':'single public recovery snapshot; not a five-chapter comparison','chapters':[],
        'qualification':current_qualification(ctx.db),'models':{s:config_for_stage(ctx.db,s)['model'] for s in ('draft','extract','quality_review','memory_verify')},
        'chapter_policy':ctx.config_chapter}
    report['frozen_dataset_snapshot']=fixture
    if base.get('frozen_evaluation_snapshot'):report['frozen_evaluation_snapshot']=base['frozen_evaluation_snapshot']
    try:
        for row in ctx.db.q('SELECT * FROM jobs ORDER BY rowid'):
            job=workflow.get_job(row['job_id']);arm=row['book_id'].split('-')[-1]
            record={'arm':arm,'repeat':0,'chapter_no':row['chapter_no'],'state':job['state'],
                    'calls':job['generation_calls'],'revisions':job['revision_rounds_used'],'error':job['error'],
                    'elapsed_seconds':None,'elapsed_note':'snapshot; generation elapsed time is not measured here, see original run and provider records',
                    'provider_results':job.get('provider_calls',[]),'candidate_versions':job.get('candidate_versions'),
                    'model_reports':[json.loads(r[0]) for r in ctx.db.q('SELECT payload_json FROM check_reports WHERE job_id=? ORDER BY rowid',(row['job_id'],))]}
            if job['state']=='DELIVERED':
                chapter=memory.get_chapter(row['book_id'],row['chapter_no'])
                record['deterministic']=measure(chapter['body'],chapter['title'],fixture['chapters'][row['chapter_no']-1])
                record['export']=memory.export_chapter(chapter['chapter_id'],'md')['path']
                record['body_char_count']=chapter['counts']['body_char_count']
            report['chapters'].append(record)
        delivered=sum(r['state']=='DELIVERED' for r in report['chapters'])
        report['status']='SINGLE_CHAPTER_DELIVERED_NOT_FIVE_CHAPTER_ACCEPTANCE' if delivered else 'NO_FORMAL_DELIVERY'
        report['memory_evidence_rows']=ctx.db.q1('SELECT COUNT(*) FROM memory_evidence')[0]
        report['entity_rows']=ctx.db.q1('SELECT COUNT(*) FROM story_entities')[0]
        out.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8');render(out)
        print(json.dumps({'report':str(out),'delivered':delivered,'qualification':report['qualification']['status']}))
    finally:ctx.db.close()


if __name__=='__main__':main()
