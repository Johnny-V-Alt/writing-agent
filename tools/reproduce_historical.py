"""Real-provider focused reproduction; not an end-to-end chapter pass."""
import argparse,json,sqlite3,sys
from pathlib import Path
from datetime import datetime,timezone
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.config import AppContext
from app.acceptance import AcceptanceService
from app.providers import get_generation
from app.providers.base import GenerateRequest
from app.providers.request_resolver import resolve_stage_request
from app.story.context_trace import title_findings

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--private-config-db',required=True);args=parser.parse_args()
    root=Path(__file__).resolve().parents[1];stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    ctx=AppContext(str(root/'_devtest'/('historical-'+stamp)))
    source=sqlite3.connect(Path(args.private_config_db).resolve().as_uri()+'?mode=ro',uri=True)
    for key in ('generation','privacy'):
        row=source.execute('SELECT value FROM config WHERE key=?',(key,)).fetchone()
        if row:ctx.db.set_config(key,json.loads(row[0]))
    source.close();body='陈默收起收据。老周是陈默的哥哥，两人一起走向码头。'
    result={'scope':'focused historical counterexamples, not full chapter','heading':title_findings('第一章：码头的等待',2),'relationship':'NOT_RUN'}
    try:
        provider=get_generation(ctx.db,stage='quality_review')
        if provider.provider_id=='mock':raise RuntimeError('Real reproduction refuses MockProvider')
        AcceptanceService(ctx)._grant('public-historical',False,['public-historical'],[],['quality_review'],2,100000)
        payload={'book_id':'public-historical','request_id':'relationship-reproduction',
            'body':body,'brief':{'direction':'核对收据，不改变既定关系。'},
            'memory':{'facts':[{'fact_id':'public-mentor','subject_id':'老周','predicate':'relationship','value':{'other':'陈默','relation':'师父，非亲属'}}]},
            'style_rules':[],'program_findings':[]}
        resolved=resolve_stage_request('quality_review',payload,provider.config,response_mode='json',temperature=.1)
        response=provider.generate(GenerateRequest(stage='quality_review',messages=resolved.messages,payload=payload,
            response_mode='json',temperature=resolved.temperature,max_output_tokens=resolved.max_output_tokens,
            book_id='public-historical',request_id='relationship-reproduction',data_categories=['novel_memory','novel_body']))
        if not response.schema_valid or not isinstance(response.parsed,dict):raise RuntimeError('Real quality report was not valid JSON')
        report=response.parsed;result.update(relationship=(report.get('dimensions') or {}).get('continuity','unknown'),
            response=report,model=response.model_id,usage=response.usage)
    except Exception as exc:result.update(relationship='ERROR',error={'code':getattr(exc,'code',type(exc).__name__),'message':str(exc)})
    path=root/'reports'/('historical-'+stamp+'.json');path.parent.mkdir(exist_ok=True);path.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({'path':str(path),'relationship':result['relationship'],'heading_conflict_detected':bool(result['heading'])},ensure_ascii=False));ctx.db.close()
if __name__=='__main__':main()
