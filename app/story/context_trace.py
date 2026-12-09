"""Observable stage consumption and deterministic chapter-heading checks."""
from ..util import json_dumps,sha256_text

CANDIDATE_DDL="""CREATE TABLE IF NOT EXISTS candidate_revisions(
 candidate_id INTEGER PRIMARY KEY,job_id TEXT NOT NULL,stage TEXT NOT NULL,
 revision_round INTEGER NOT NULL,payload_json TEXT NOT NULL,content_hash TEXT NOT NULL);"""

def candidate(db,job,stage,result,payload=None):
    if stage not in ("draft","draft_scene","revise","revise_scene"):return
    parsed=result if isinstance(result,dict) else getattr(result,"parsed",None)
    if not isinstance(parsed,dict) and getattr(result,"text",None):
        parsed={"text":result.text,"finish_reason":getattr(result,"finish_reason",None)}
    if not isinstance(parsed,dict):return
    if payload:
        parsed=dict(parsed)
        parsed['_context']={'scene_id':payload.get('scene_id') or (payload.get('scene_ledger') or {}).get('current_scene_id'),
                            'base_body_hash':sha256_text(str(payload.get('body') or '')),
                            'request_payload_hash':sha256_text(json_dumps(payload))}
    db.execute("INSERT INTO candidate_revisions(job_id,stage,revision_round,payload_json,content_hash) VALUES(?,?,?,?,?)",
        (job["job_id"],stage,int(job["revision_rounds_used"]),json_dumps(parsed),sha256_text(json_dumps(parsed))))

def record(db,job,stage,payload,resolved):
    db.audit("context_manifest",{"job_id":job["job_id"],"stage":stage,
        "memory_version":job["base_memory_version"],"memory":payload.get("memory") or {},
        "entities":payload.get('entities') or [],
        "constraints":payload.get("brief") or payload.get("constraints") or {},
        "style_rule_ids":[r.get("rule_id") for r in payload.get("style_rules") or [] if isinstance(r,dict)],
        "references":[{k:r.get(k) for k in ("chunk_id","source_revision_id")} for r in payload.get("style_references") or []],
        "budget":resolved.budget_record(),"payload_hash":sha256_text(json_dumps(payload)),
        "messages_hash":sha256_text(json_dumps(resolved.messages))},job["book_id"])


def provider_result(db,job,request,*,result=None,error=None,wall_ms=0):
    """No prose, headers, credentials or hidden reasoning in request telemetry."""
    meta=getattr(error,'detail',None);meta=meta if isinstance(meta,dict) else {}
    db.audit("provider_call_result",{"job_id":job["job_id"],"stage":request.stage,
        "status":"error" if error else "returned","error_code":getattr(error,"code",None),
        "wall_ms_including_queue":wall_ms,"provider_elapsed_ms":getattr(result,"elapsed_ms",None) if result else meta.get('provider_elapsed_ms'),
        "model":getattr(result,"model_id",None) if result else meta.get('model'),"finish_reason":getattr(result,"finish_reason",None) if result else meta.get('finish_reason'),
        "usage":getattr(result,"usage",None) if result else meta.get('usage'),"schema_valid":getattr(result,"schema_valid",None),
        "requested_output_tokens":request.max_output_tokens,
        "sent_output_tokens":(getattr(result,"protocol_status",None) or {}).get("max_output_tokens") if result else meta.get('sent_output_tokens')},job["book_id"])

def title_findings(title,chapter_no):
    import re
    match=re.search(r"第([0-9一二三四五六七八九十百零〇两]+)章",title)
    if not match:return []
    digits={c:i for i,c in enumerate("零一二三四五六七八九")};digits.update({"〇":0,"两":2})
    raw=match.group(1)
    if raw.isdigit():number=int(raw)
    else:
        number=0;current=0
        for c in raw:
            if c in digits:current=digits[c]
            elif c in ("十","百"):number+=(current or 1)*(10 if c=="十" else 100);current=0
        number+=current
    if number==chapter_no:return []
    return [{"finding_id":"chapter-heading","checker":"program","category":"format","severity":"hard",
             "status":"open","evidence":[],"constraint_or_memory_ids":[],
             "explanation":f"标题章号{number}与本次章节{chapter_no}冲突",
             "suggested_minimal_fix":f"仅将标题章号改为第{chapter_no}章，保留正文","resolution_evidence":[]}]


def repair_heading(title,chapter_no):
    """Only normalize an explicit incorrect ordinal, never infer or rewrite prose."""
    import re
    if not title_findings(title,chapter_no):return title
    return re.sub(r"第[0-9一二三四五六七八九十百零〇两]+章",f"第{chapter_no}章",title,count=1)
