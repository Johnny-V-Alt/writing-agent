"""Bounded grants for each actual Provider route; only isolated public experiment books."""
import json
from datetime import datetime,timedelta,timezone
from app.providers.runtime import config_for_stage,provider_for_stage
from app.providers.base import normalize_endpoint
from app.util import json_dumps,new_id,now_iso


def public_grants(ctx,book_id,stages,max_calls=200,total_chars=6000000):
    if '_devtest' not in ctx.data_root or not book_id.startswith('public-'):raise ValueError('Public development books only')
    groups={}
    for stage in stages:
        cfg=config_for_stage(ctx.db,stage);provider=provider_for_stage(ctx.db,stage)
        if provider.provider_id=='mock' or cfg.get('execution_location')=='local':continue
        key=(provider.provider_id,cfg['model'],normalize_endpoint(cfg['endpoint']))
        groups.setdefault(key,[]).append(stage)
    ids=[]
    for (provider,model,endpoint),wanted in groups.items():
        reusable=None
        for row in ctx.db.q('SELECT * FROM consents WHERE provider_id=? AND model_id=? AND revoked_at IS NULL',(provider,model)):
            scope=json.loads(row['scope']);allowed=json.loads(row['stages_json'])
            if normalize_endpoint(row['endpoint'])==endpoint and scope.get('book_ids')==[book_id] and set(wanted)<=set(allowed) and not row['allow_raw_excerpt']:
                try:live=datetime.fromisoformat(row['expiry'])>datetime.now(timezone.utc)
                except (TypeError,ValueError):live=False
                if live:reusable=row['consent_id'];break
        if reusable:ids.append(reusable);continue  # retain existing usage, never reset a failed run's allowance
        cid=new_id('cs');scope={'book_ids':[book_id],'source_revision_ids':[],'plan_id':'public-experiment',
            'roles':['writer','verifier','style_analyzer'],'max_calls':max_calls,'total_chars_cap':total_chars,'per_request_chars_cap':100000}
        ctx.db.execute('INSERT INTO consents(consent_id,provider_id,model_id,endpoint,stages_json,data_categories_json,scope,expiry,allow_raw_excerpt,text_volume_preview,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
            (cid,provider,model,endpoint,json_dumps(wanted),json_dumps(['novel_memory','novel_body','user_directive','novel_settings','style_rules','derived_style_notes']),json_dumps(scope),
             (datetime.now(timezone.utc)+timedelta(hours=24)).isoformat(),0,'公开合成实验；无样文原文；有累计上限',now_iso()))
        ids.append(cid)
    return ids


def outbound_count(db,grant_ids):
    return sum(int((db.q1('SELECT call_count FROM egress_usage_v31 WHERE consent_id=?',(cid,)) or [0])[0]) for cid in grant_ids)
