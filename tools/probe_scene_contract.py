"""Two real drafting calls only; not a qualified chapter or continuity pass."""
import argparse,json,pathlib,sqlite3,sys
from datetime import datetime,timezone
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
from app.config import AppContext
from app.acceptance import AcceptanceService
from app.providers.runtime import provider_for_stage
from app.providers.base import GenerateRequest
from app.providers.request_resolver import resolve_stage_request
from app.story.workflow import _split_heading


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--private-config-db',required=True);args=parser.parse_args()
    root=pathlib.Path(__file__).resolve().parents[1];stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    ctx=AppContext(str(root/'_devtest'/('scene-probe-'+stamp)));source=sqlite3.connect(pathlib.Path(args.private_config_db).resolve().as_uri()+'?mode=ro',uri=True)
    for key in ('generation','privacy'):
        row=source.execute('SELECT value FROM config WHERE key=?',(key,)).fetchone()
        if row:ctx.db.set_config(key,json.loads(row[0]))
    source.close();provider=provider_for_stage(ctx.db,'draft')
    if provider.provider_id=='mock':raise RuntimeError('Probe refuses Mock')
    AcceptanceService(ctx)._grant('public-scene-contract',False,['public-scene-contract'],[],['draft'],3,200000)
    report={'scope':'draft contract probe, no chapter delivery or memory commit','calls':[],'status':'RUNNING'};previous=''
    try:
        for index,goal in enumerate(('陈默在修表铺核对账本日期，发现日期错误；不交接钥匙。','接着上一场：老周已经在柜台旁，陈默询问日期为何有误，老周不揭开秘密，钥匙仍由老周保管。'),1):
            payload={'book_id':'public-scene-contract','request_id':f'probe-{index}','user_text':goal,'brief':{},
                'memory':{'core_facts':[{'subject':'老周','relationship':'陈默的师父，非亲属'}]},
                'plan':{'scenes':[{'scene_id':f's{index}','goal':goal}]},'scene_ledger':{'current_scene_id':f's{index}','scenes':[{'goal':goal}]},
                'scene_only':True,'scene_index':index,'chapter_no':2,'target_chars':700,'soft_min_chars':595,'soft_max_chars':840,
                'start_state':{'characters':['陈默','老周'],'location':'修表铺'},'previous_body':previous[-500:]}
            resolved=resolve_stage_request('draft',payload,provider.config,response_mode='text',temperature=.7)
            response=provider.generate(GenerateRequest(stage='draft',messages=resolved.messages,payload=payload,response_mode='text',
                max_output_tokens=resolved.max_output_tokens,temperature=resolved.temperature,book_id='public-scene-contract',
                request_id=f'probe-{index}',data_categories=['novel_memory','novel_body']))
            heading,body=_split_heading(response.text);previous=body
            report['calls'].append({'index':index,'text':response.text,'heading':heading,'chars':len(body),
                'finish_reason':response.finish_reason,'budget':resolved.budget_record(),'usage':response.usage,
                'title_contract':bool(heading) if index==1 else not bool(heading)})
        report['status']='CONTRACT_PASS_ONLY' if all(r['title_contract'] for r in report['calls']) else 'CONTRACT_FAIL'
    except Exception as exc:report.update(status='FAILED',error={'code':getattr(exc,'code',type(exc).__name__),'message':str(exc)})
    finally:
        p=root/'reports'/('scene-probe-'+stamp+'.json');p.parent.mkdir(exist_ok=True);p.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8');ctx.db.close()
        print(json.dumps({'path':str(p),'status':report['status'],'calls':len(report['calls'])}))


if __name__=='__main__':main()
