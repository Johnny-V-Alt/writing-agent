"""Evidence grounding, author-specific mechanisms, and blinded paired trials."""
from __future__ import annotations
import json
import random
import re
import hashlib
from pathlib import Path
from typing import Any
from ..errors import AppError
from ..providers import get_generation
from ..providers.base import GenerateRequest, count_message_tokens, _is_loopback_endpoint
from ..providers.request_resolver import resolve_stage_request
from ..providers.request_resolver import profile_fingerprint
from ..util import json_dumps, sha256_text, new_id, count_unicode_nonspace, atomic_write_text, json_loads, now_iso

DIMENSIONS = ("observation_order","rhythm","emotion_turn","dialogue_inner_action","rhetoric_stance")
EFFECT_THRESHOLDS = {"grounded_rules":3, "rule_dimensions":2, "sources":2,
    "author_patterns":2, "applicable_dimensions":3, "mean":3, "dimension_min":2,
    "paired_gain":0.4, "gain_pairs":2, "reuse_major_blocks":True,
    "reuse_minor_requires_context_review":True}


def _check_stopped(ctx):
    owner=getattr(ctx.db,"consent_owner",ctx.db)
    if (owner.get_config("acceptance_v31_state",{}) or {}).get("stop_requested"):
        raise AppError("CANCELLED",stage="style_acceptance")


def evaluation_fingerprint(ctx, book_id):
    """Bind effects to actual role configurations, prompt text and active sources."""
    from ..providers.runtime import config_for_stage
    from ..providers.request_resolver import profile_fingerprint
    from ..prompts import build_messages
    stages=("trial","style_profile","corpus_analyze","rule_review","style_review")
    app=Path(__file__).resolve().parents[1]
    dependencies=("style/evaluation.py","style/service.py","style/style_evidence.py",
                  "style/source_blocks.py","style/parsers.py","providers/runtime.py",
                  "providers/openai_compat.py","providers/request_resolver.py","prompts.py",
                  "eval_data/style-plan.json")
    value={"version":"style-effect.v31.2","book_id":book_id,
           "thresholds":dict(EFFECT_THRESHOLDS),
           "profiles":{s:profile_fingerprint(config_for_stage(ctx.db,s)) for s in stages},
           "prompts":{s:sha256_text(json_dumps(build_messages(s,{}))) for s in stages},
           "code":{p:hashlib.sha256((app/p).read_bytes()).hexdigest() for p in dependencies},
           "sources":[dict(r) for r in ctx.db.q(
               "SELECT source_revision_id,raw_sha256,status FROM source_revisions WHERE book_id=?"
               " ORDER BY source_revision_id",(book_id,))],
           "chunks":[dict(r) for r in ctx.db.q(
               "SELECT chunk_id,text_sha256,retrieval_eligible FROM chunks WHERE book_id=? ORDER BY chunk_id",(book_id,))],
           "book_preferences":[dict(r) for r in ctx.db.q(
               "SELECT preference_id,dimension,instruction,status,updated_at,revoked_at FROM style_preferences"
               " WHERE book_id=? AND scope='book' ORDER BY preference_id",(book_id,))]}
    return sha256_text(json_dumps(value))


def call_json(ctx, stage, payload, records=None, *, on_response=None):
    _check_stopped(ctx)
    provider=get_generation(ctx.db,stage=stage)
    if provider.provider_id == "mock":
        raise AppError("STYLE_EFFECT_UNPROVEN",stage=stage,message="模拟输出不能作为文风真实效果。")
    resolved=resolve_stage_request(stage,payload,provider.config,response_mode="json")
    req=GenerateRequest(stage=stage,messages=resolved.messages,payload=payload,response_mode="json",
                        max_output_tokens=resolved.max_output_tokens,temperature=resolved.temperature,
                        data_categories=["style_rules","user_directive"],book_id=payload.get("book_id",""),
                        request_id=payload.get("request_id",new_id("style-eval")))
    for attempt in range(2):
        _check_stopped(ctx)
        result=provider.generate(req)
        if records is not None:
            records.append({"stage":stage,"profile_id":provider.config.get("profile_id"),
                "provider_id":provider.provider_id,
                "execution_location":provider.config.get("execution_location","unknown"),
                "endpoint_boundary":("local" if _is_loopback_endpoint(str(provider.config.get("endpoint") or ""))
                                      else "remote" if provider.config.get("endpoint") else "unknown"),
                "model":result.model_id,"messages_hash":sha256_text(json_dumps(req.messages)),
                "budget":resolved.budget_record(),"usage":result.usage,"finish_reason":result.finish_reason,
                "schema_valid":result.schema_valid,"attempt":attempt+1,"protocol":result.protocol_status,
                "profile_fingerprint":profile_fingerprint(provider.config)})
        if on_response is not None:
            on_response({"parsed":result.parsed,"schema_valid":result.schema_valid,
                         "text":result.text,"attempt":attempt+1})
        _check_stopped(ctx)
        if result.schema_valid and isinstance(result.parsed,dict):
            return result.parsed
        if attempt == 0:
            req.messages=req.messages+[{
                "role":"user","content":"上次输出不是合法 JSON。只输出符合约定结构的 JSON 对象，不要解释，不要代码块围栏。"}]
            resolved.messages=req.messages
            resolved.input_tokens=count_message_tokens(req.messages)
            if resolved.total_tokens>resolved.tested_context_tokens:
                break
    raise AppError("MODEL_SCHEMA_INVALID",stage=stage)


def review_rules(ctx, rules, source_map, book_id):
    from ..prompts import build_messages
    from ..providers.runtime import config_for_stage
    from ..providers.request_resolver import BudgetExceeded
    payload_rules=[];sources=[]
    for rule in rules:
        payload_rules.append({k:rule.get(k) for k in ("rule_id","instruction","pattern","kind","dimension",
                              "applies_when","allowed_variation","technique_steps","avoid_overgeneralization",
                              "counterevidence_search")})
        contexts={}
        for ev in list(rule.get("evidence") or [])+list(rule.get("counterevidence") or []):
            if not isinstance(ev,dict):continue
            src=source_map.get(str(ev.get("artifact_id") or ""))
            if not src or src.get("status") not in ("active","ready","ok"):continue
            try:a,b=int(ev.get("start",-1)),int(ev.get("end",0))
            except (ValueError,TypeError):continue
            source_hash=str(src.get("text_sha256") or sha256_text(src["text"]))
            if ev.get("artifact_hash")!=source_hash:continue
            if 0<=a<b<=len(src["text"]):
                cid=str(ev["artifact_id"])
                entry=contexts.setdefault(cid,{"rule_id":rule["rule_id"],"chunk_id":cid,
                    "source_revision_id":src["source_revision_id"],"artifact_hash":source_hash,
                    "text":src["text"],"context_start":0,"context_end":len(src["text"]),
                    "context_kind":"完整自然语义分块；evidence_markers标识原支持，周围正文用于检验组织全过程",
                    "evidence_markers":[]})
                entry["evidence_markers"].append({"start":a,"end":b,"text":src["text"][a:b]})
        sources.extend(contexts.values())
    def fit(payload):
        if len(json_dumps(build_messages("rule_review",payload)))>28000:return False
        try:
            resolve_stage_request("rule_review",payload,config_for_stage(ctx.db,"rule_review"),response_mode="json")
            return True
        except BudgetExceeded:return False
    # Keep a rule and all its support together. Context may be shortened only at
    # sentence boundaries; we never silently turn a mechanism into a lone quote.
    def compact(source,limit):
        text=source["text"]
        if len(text)<=limit:return source
        marks=source["evidence_markers"]
        first=min(m["start"] for m in marks);last=max(m["end"] for m in marks)
        boundaries=[0]+[m.end() for m in re.finditer(r"[。！？!?；;]|\n\s*\n",text)]+[len(text)]
        left=max(i for i,p in enumerate(boundaries) if p<=first)
        right=min(i for i,p in enumerate(boundaries) if p>=last)
        if left:left-=1
        if right<len(boundaries)-1:right+=1
        while boundaries[right]-boundaries[left]>limit and (boundaries[left]<first or boundaries[right]>last):
            if left+1<=right and boundaries[left+1]<=first:left+=1
            elif right-1>=left and boundaries[right-1]>=last:right-=1
            else:break
        start,end=boundaries[left],boundaries[right]
        return {**source,"text":text[start:end],"context_start":start,"context_end":end,
            "context_kind":"预算约束下的完整相邻句群；非全文覆盖，原支持标记使用原chunk偏移",
            "evidence_markers":[{**m,"context_start":m["start"]-start,"context_end":m["end"]-start} for m in marks]}
    batches=[];pending=[];pending_sources=[]
    for row in payload_rules:
        contexts=[s for s in sources if s["rule_id"]==row["rule_id"]]
        combined={"book_id":book_id,"rules":pending+[row],"sources":pending_sources+contexts}
        if pending and not fit(combined):
            batches.append({"book_id":book_id,"rules":pending,"sources":pending_sources})
            pending=[];pending_sources=[]
        single={"book_id":book_id,"rules":[row],"sources":contexts}
        if not fit(single):
            original_contexts=contexts
            limit=max(400,12000//max(1,len(contexts)))
            while True:
                contexts=[compact(s,limit) for s in original_contexts]
                single["sources"]=contexts
                if fit(single) or limit<=400:break
                limit=max(400,limit//2)
            if not fit(single):
                raise AppError("CONTEXT_OVERFLOW",stage="rule_review",message="单条规则及完整证据超出预算；未截断半句或伪造支持。")
        pending.append(row);pending_sources.extend(contexts)
    if pending:batches.append({"book_id":book_id,"rules":pending,"sources":pending_sources})
    rows=[];reviewed_contexts=[]
    for payload in batches:
        parsed=call_json(ctx,"rule_review",payload)
        batch_rows=parsed.get("rules")
        if not isinstance(batch_rows,list):
            raise AppError("REVIEW_EVIDENCE_INVALID",stage="rule_review")
        rows.extend(batch_rows);reviewed_contexts.extend(payload["sources"])
    seen={};duplicates=set()
    for row in rows:
        if not isinstance(row,dict):continue
        rid=str(row.get("rule_id") or "")
        if rid in seen:duplicates.add(rid)
        seen[rid]=row
    for rule in rules:
        rid=rule["rule_id"];row=seen.get(rid,{})
        evidence=row.get("evidence") or []
        checked=[]
        if not isinstance(evidence,list):evidence=[]
        for item in evidence:
            if not isinstance(item,dict):continue
            quote=str(item.get("text") or "").strip()
            chunk_id=str(item.get("artifact_id") or item.get("chunk_id") or "")
            matches=[s for s in reviewed_contexts if s["rule_id"]==rid and s["chunk_id"]==chunk_id
                     and quote and s["text"].count(quote)==1 and
                     str(source_map.get(chunk_id,{}).get("text") or "").count(quote)==1]
            if matches:checked.append(item)
        verdict=str(row.get("supports_pattern") or "not_run")
        if rid in duplicates or not checked or not str(row.get("reason") or "").strip():
            verdict="not_run"
        if verdict not in ("supported","limited","unsupported"):
            verdict="not_run"
        kind=str(row.get("kind") or rule.get("kind") or "general_support")
        if kind not in ("general_support","author_pattern","substyle"):
            kind="general_support"
        if kind=="author_pattern" and (not rule.get("technique_steps") or not rule.get("avoid_overgeneralization")):
            kind="general_support"
        rule.update(semantic_support=verdict,kind=kind,support_review={
            "reason":str(row.get("reason") or "未得到可核对的支持性审校"),"evidence":checked,
            "context_refs":[{k:s[k] for k in ("chunk_id","source_revision_id","artifact_hash","context_start","context_end","evidence_markers")}
                            for s in reviewed_contexts if s["rule_id"]==rid],
            "identity":"same_model_isolated"})
    return rules


def specificity_gate(rules):
    grounded=[r for r in rules if r.get("evidence") and r.get("semantic_support")=="supported"]
    patterns=[r for r in grounded if r.get("kind")=="author_pattern" and r.get("technique_steps") and r.get("avoid_overgeneralization")]
    sources={e.get("source_revision_id") for r in grounded for e in r.get("evidence",[]) if e.get("source_revision_id")}
    reasons=[]
    if len(grounded)<EFFECT_THRESHOLDS["grounded_rules"]:reasons.append("带语义支持证据的规则不足3条")
    if len({r.get("dimension") for r in grounded})<EFFECT_THRESHOLDS["rule_dimensions"]:reasons.append("支持维度不足2个")
    if len(sources)<EFFECT_THRESHOLDS["sources"]:reasons.append("独立来源不足2篇")
    if len(patterns)<EFFECT_THRESHOLDS["author_patterns"] or len({r.get("dimension") for r in patterns})<EFFECT_THRESHOLDS["rule_dimensions"]:
        reasons.append("作者特征机制不足2条/2维，通用技巧不充当辨识度")
    return {"passed":not reasons,"reasons":reasons,"grounded_rules":len(grounded),"author_patterns":len(patterns),
            "source_count":len(sources)}


def locate_unique(text, quote):
    return bool(quote) and text.count(quote)==1


def validate_rating(row, draft, sources):
    if not isinstance(row,dict) or row.get("dimension") not in DIMENSIONS:
        return "未知评分维度"
    if row.get("applicable") is not True:
        return None if row.get("applicable") is False and row.get("score") is None and row.get("reason") else "适用性未说明"
    score=row.get("score")
    if isinstance(score,bool) or not isinstance(score,(int,float)) or not 0<=score<=4:
        return "缺少0–4真实评分"
    if not str(row.get("reason") or "").strip():return "缺少逐维解释"
    if not row.get("source_evidence") or not row.get("draft_evidence"):return "缺少源文/成稿双向证据"
    if not isinstance(row["source_evidence"],list) or not isinstance(row["draft_evidence"],list):
        return "证据必须为列表"
    for ev in row["source_evidence"]:
        if not isinstance(ev,dict):return "源文证据不是对象"
        source=sources.get(str(ev.get("artifact_id") or ""))
        quote=str(ev.get("text") or "").strip()
        if not source or source.get("status","active") not in ("active","ready","ok") or not locate_unique(source["text"],quote):return "源文证据不能唯一定位"
    for ev in row["draft_evidence"]:
        if not isinstance(ev,dict):return "稿件证据不是对象"
        if not locate_unique(draft,str(ev.get("text") or "").strip()):return "稿件证据不能唯一定位"
    return None


def validate_review(review, draft, sources, length_range=(500,800)):
    if not isinstance(review,dict):review={}
    errors=[];rows=review.get("dimensions") or []
    if not isinstance(rows,list):
        rows=[]
    if len(rows)!=5 or {r.get("dimension") for r in rows if isinstance(r,dict)}!=set(DIMENSIONS):
        errors.append("五维覆盖不完整/重复")
    for row in rows:
        problem=validate_rating(row,draft,sources)
        if problem:errors.append(problem)
    rows=[r for r in rows if isinstance(r,dict)]
    applicable=[r for r in rows if r.get("applicable") is True and isinstance(r.get("score"),(int,float)) and not isinstance(r.get("score"),bool)]
    if len(applicable)<EFFECT_THRESHOLDS["applicable_dimensions"]:errors.append("适用维不足3个")
    mean=sum(r["score"] for r in applicable)/len(applicable) if applicable else None
    structurally_valid=not errors
    if mean is None or mean<EFFECT_THRESHOLDS["mean"] or any(r["score"]<EFFECT_THRESHOLDS["dimension_min"] for r in applicable):errors.append("未达到逐维基本门")
    signatures=[(json_dumps(r.get("draft_evidence")),str(r.get("reason") or "")) for r in applicable]
    if len(signatures)>1 and len(set(signatures))==1:
        errors.append("所有维度重复同一句证据和解释")
        structurally_valid=False
    if not isinstance(review.get("quality_pass"),bool) or not isinstance(review.get("quality_findings"),list):
        errors.append("可读性/因果审校未完成")
        structurally_valid=False
    elif not review["quality_pass"]:
        errors.append("可读性检查未通过")
    findings=review.get("quality_findings") or []
    if not isinstance(findings,list):findings=[]
    for finding in findings:
        if not isinstance(finding,dict):
            errors.append("finding不是对象");structurally_valid=False;continue
        evidence=finding.get("evidence") or []
        if isinstance(evidence,dict):evidence=[evidence]
        if not isinstance(evidence,list):evidence=[]
        if not evidence or any(not isinstance(ev,dict) or not locate_unique(draft,str(ev.get("text") or "").strip()) for ev in evidence):
            errors.append("质量finding缺少有效正文定位")
            structurally_valid=False
        if finding.get("severity") not in ("hard","major","minor"):
            errors.append("未知finding严重度")
            structurally_valid=False
        if finding.get("severity") in ("hard","major"):
            errors.append("存在重大可读性/连续性问题")
    chars=count_unicode_nonspace(draft)
    if not length_range[0]<=chars<=length_range[1]:errors.append(f"正文不在{length_range[0]}–{length_range[1]}字")
    if re.search(r"(?m)^\s*[（(](?:补充细节|增加细节|调整段落结构|提升悬念).*[)）]",draft):
        errors.append("含编辑meta")
    if not draft.strip().endswith(tuple("。！？…”』」")):errors.append("句尾未完成")
    return {"passed":not errors,"evaluation_valid":structurally_valid,"errors":errors,"mean":mean,"chars":chars,"dimensions":rows,
            "quality_findings":findings}


def _quota_snapshot(ctx, book_id):
    """Booked egress units, not a claim that every request reached the server."""
    owner=getattr(ctx.db,"consent_owner",ctx.db)
    rows=owner.q("SELECT c.consent_id,c.scope,COALESCE(u.call_count,0) AS calls,"
        "COALESCE(u.chars_total,0) AS chars FROM consents c LEFT JOIN egress_usage_v31 u"
        " ON u.consent_id=c.consent_id")
    grants=[]
    for row in rows:
        scope=json_loads(row["scope"],{})
        if isinstance(scope,dict) and book_id in (scope.get("book_ids") or []):
            grants.append({"consent_id":row["consent_id"],"plan_id":scope.get("plan_id"),
                           "reservations":int(row["calls"]),"reserved_chars":int(row["chars"])})
    return {"reservations":sum(r["reservations"] for r in grants),
            "reserved_chars":sum(r["reserved_chars"] for r in grants),"grants":grants}


def _derive_run_kind(ctx, records):
    from ..providers.runtime import config_for_stage
    stages=("trial","style_profile","corpus_analyze","rule_review","style_review")
    if not records or any(config_for_stage(ctx.db,s).get("adapter") in (None,"mock") for s in stages):
        return "unknown"
    locations=[]
    for record in records:
        location=record.get("execution_location")
        boundary=record.get("endpoint_boundary")
        if (not record.get("provider_id") or record["provider_id"]=="mock" or not record.get("model")
                or location not in ("local","remote") or boundary!=location):
            return "unknown"
        locations.append(location)
    return "cloud_real" if "remote" in locations else "local_real"


def rebuild_and_compare(ctx,book_id,progress=None):
    """A fresh run never imports results from another binding or checkpoint.

    Checkpoints contain private source quotes and drafts and stay under the
    local data directory. They are evidence/recovery material, not acceptance.
    """
    run_id=new_id("style-effect")
    initial_binding=evaluation_fingerprint(ctx,book_id)
    before=_quota_snapshot(ctx,book_id)
    result={"version":"3.1","run_id":run_id,"book_id":book_id,"passed":False,
            "status":"running","complete":False,"pairs":[],"calls":[],
            "author_confirmed":False,"evaluation_fingerprint":initial_binding,
            "private_checkpoint":True,"checkpoint_paths":[],"in_progress_pair":None,
            "reviewer_identity":"same_model_isolated",
            "limitations":["三题小样本和同权重隔离评分仅为候选效果证据，不代表作者认可或长篇稳定性"]}
    preparation=[None]
    def checkpoint(stage):
        after=_quota_snapshot(ctx,book_id)
        by_stage={}
        for record in result["calls"]:
            key=record.get("stage","unknown")
            by_stage[key]=by_stage.get(key,0)+1
        comparison_base=preparation[0] or after
        result["call_accounting"]={"source":"book_scoped_egress_quota_transactions",
            "before":before,"after_preparation":preparation[0],"after":after,
            "total_reservations":max(0,after["reservations"]-before["reservations"]),
            "total_reserved_chars":max(0,after["reserved_chars"]-before["reserved_chars"]),
            "preparation_reservations":(max(0,preparation[0]["reservations"]-before["reservations"])
                                         if preparation[0] is not None else None),
            "comparison_reservations":(max(0,after["reservations"]-comparison_base["reservations"])
                                        if preparation[0] is not None else None),
            "comparison_completed_response_records":len(result["calls"]),
            "comparison_completed_responses_by_stage":by_stage,
            "preparation_stages":["corpus_analyze","style_profile","rule_review"],
            "reservation_caveat":"额度在发包前预留，可能包含传输失败；同书并发调用也会贡献差值，不能将预留数或len(calls)声称为精确外部成功次数。"}
        candidate=str(result.get("candidate_hash") or "pending")
        token=candidate[:16] if re.fullmatch(r"[0-9a-f]{64}",candidate) else sha256_text(candidate)[:16]
        path=Path(ctx.data_root)/"checkpoints"/f"style-effect-{token}-{run_id}.json"
        path.parent.mkdir(parents=True,exist_ok=True)
        if str(path) not in result["checkpoint_paths"]:result["checkpoint_paths"].append(str(path))
        result.update(checkpoint_path=str(path),checkpoint_stage=stage,updated_at=now_iso(),
                      completed_pairs=len(result["pairs"]),
                      run_kind=_derive_run_kind(ctx,result["calls"]),
                      dependencies_unchanged=evaluation_fingerprint(ctx,book_id)==initial_binding)
        if not result["dependencies_unchanged"]:result["passed"]=False
        atomic_write_text(str(path),json.dumps(result,ensure_ascii=False,indent=2))
    checkpoint("started")
    try:
        return _rebuild_and_compare_run(ctx,book_id,progress,result,checkpoint,preparation)
    except BaseException as exc:
        result.update(status="interrupted" if isinstance(exc,(KeyboardInterrupt,SystemExit)) else "failed",
                      complete=False,passed=False,
                      error={"code":getattr(exc,"code",type(exc).__name__),
                             "stage":getattr(exc,"stage","calibration"),"message":str(exc)[:500]})
        checkpoint("exception")
        try:setattr(exc,"style_checkpoint_path",result["checkpoint_path"])
        except (AttributeError,TypeError):pass
        raise


def _rebuild_and_compare_run(ctx,book_id,progress,result,checkpoint,preparation):
    from .service import StyleService, build_scene_style_map
    class ControlledStyleService(StyleService):
        def _analyze_corpus(self,*args,**kwargs):
            _check_stopped(self.ctx)
            value=super()._analyze_corpus(*args,**kwargs)
            _check_stopped(self.ctx)
            return value
        def _infer_profile(self,*args,**kwargs):
            _check_stopped(self.ctx)
            value=super()._infer_profile(*args,**kwargs)
            _check_stopped(self.ctx)
            return value
    _check_stopped(ctx)
    style=ControlledStyleService(ctx);records=result["calls"]
    initial_binding=result["evaluation_fingerprint"]
    candidate=style.rebuild_candidate(book_id)
    profile=candidate["profile"]
    gate=specificity_gate(profile.get("core_rules") or [])
    result.update(profile_version=profile["version"],candidate_hash=profile["content_hash"],
                  specificity=gate,candidate=profile)
    preparation[0]=_quota_snapshot(ctx,book_id)
    checkpoint("candidate_completed")
    _check_stopped(ctx)
    if not gate["passed"]:
        result.update(status="failed",complete=False,blocked_stage="specificity")
        checkpoint("specificity_failed")
        return result
    sources={k:v for k,v in style._source_map(book_id).items() if v.get("status") in ("active","ready","ok")}
    plan=json.loads((Path(__file__).resolve().parents[1]/"eval_data/style-plan.json").read_text(encoding="utf-8"))
    result["expected_pairs"]=len(plan["tasks"])
    sample_rows=ctx.db.q("SELECT * FROM chunks WHERE book_id=? AND retrieval_eligible=1 AND source_revision_id IN"
        " (SELECT source_revision_id FROM source_revisions WHERE book_id=? AND status IN ('parsed','active'))"
        " ORDER BY source_revision_id,chunk_id",(book_id,book_id))
    samples=style._balanced_sample(sample_rows,per_source=1,limit=3)
    for task in plan["tasks"]:
        if progress:progress({"phase":"calibration","task":task["id"]})
        target={"scene_id":task["id"],"functions":["dialogue","inner","action"],"pov":task["pov"],"tone":[]}
        style_map=build_scene_style_map(task["pov"],target,profile,samples)
        drafts={}
        trial_identity={}
        result["in_progress_pair"]={"task_id":task["id"],"pov":task["pov"],"drafts":drafts,
                                    "trial_identity":trial_identity,"scene_style_map":style_map,
                                    "reuse_checks":{}}
        checkpoint("pair_started")
        for condition in ("neutral","author"):
            _check_stopped(ctx)
            if evaluation_fingerprint(ctx,book_id)!=initial_binding:
                raise AppError("VERSION_STALE",stage="calibration",message="文风对照中的模型、提示或样文已变化，未将混合条件算作效果。")
            payload={"book_id":book_id,"profile":profile if condition=="author" else {},
                     "direction":task["directive"],"pov_policy":task["pov"],
                     "scene_style_map":[style_map] if condition=="author" else [],
                     "style_references":samples if condition=="author" else []}
            def trial_received(value):
                result["in_progress_pair"]["last_response"]={"condition":condition,**value}
                checkpoint("trial_response_received")
            response=call_json(ctx,"trial",payload,records,on_response=trial_received)
            latest=records[-1]
            trial_identity[condition]={"model":latest["model"],"profile_fingerprint":latest["profile_fingerprint"],
                "system_fingerprint":(latest.get("protocol") or {}).get("system_fingerprint")}
            text=str(response.get("trial_text") or "").strip()
            if not text:raise AppError("MODEL_SCHEMA_INVALID",stage="trial")
            drafts[condition]=text
            reuse=style.check_style_reuse(book_id,text)
            reuse["major_found"]=any(f.get("severity") in ("major","hard") for f in reuse.get("findings",[]))
            reuse["context_review_required"]=any(f.get("severity")=="minor" for f in reuse.get("findings",[]))
            result["in_progress_pair"]["reuse_checks"][condition]=reuse
            if reuse["context_review_required"]:
                result.setdefault("review_attention",[]).append({"task_id":task["id"],"condition":condition,
                    "reason":"存在短段文字复用候选，保留定位证据，需作者结合语境确认；不等同于已确认无复制。"})
            checkpoint("trial_"+condition+"_completed")
            if reuse["major_found"] and EFFECT_THRESHOLDS["reuse_major_blocks"]:
                result.update(status="failed",complete=False,blocked_stage="style_reuse")
                checkpoint("style_reuse_blocked")
                return result
        labels=["A","B"];random.SystemRandom().shuffle(labels)
        mapping=dict(zip(labels,("neutral","author")))
        blinded=[{"draft_id":label,"body":drafts[condition]} for label,condition in mapping.items()]
        def review_received(value):
            result["in_progress_pair"]["last_response"]={"condition":"review",**value}
            checkpoint("review_response_received")
        review=call_json(ctx,"style_review",{"book_id":book_id,"task":task,"rules":profile["core_rules"],
            "sources":[{"chunk_id":cid,"source_revision_id":v["source_revision_id"],"text":v["text"]}
                       for cid,v in sources.items()],"drafts":blinded},records,on_response=review_received)
        result["in_progress_pair"].update(mapping=mapping,raw_review=review)
        checkpoint("review_returned")
        review_rows=review.get("drafts")
        if (not isinstance(review_rows,list) or len(review_rows)!=len(blinded) or
            any(not isinstance(row,dict) for row in review_rows) or
            {str(row.get("draft_id")) for row in review_rows}!=set(mapping)):
            raise AppError("REVIEW_EVIDENCE_INVALID",stage="style_review",message="匿名稿件审校ID覆盖不完整或重复，未计为效果通过。")
        by_id={str(row["draft_id"]):row for row in review_rows}
        checked={condition:validate_review(by_id.get(label,{}),drafts[condition],sources) for label,condition in mapping.items()}
        gain=(checked["author"]["mean"]-checked["neutral"]["mean"]
              if checked["author"]["mean"] is not None and checked["neutral"]["mean"] is not None else None)
        result["pairs"].append({"task_id":task["id"],"pov":task["pov"],"drafts":drafts,
             "mapping":mapping,"review":checked,"mean_gain":gain,"scene_style_map":style_map,
             "reuse_checks":result["in_progress_pair"]["reuse_checks"],
              "conditions_matched":trial_identity["neutral"]==trial_identity["author"],"trial_identity":trial_identity,
             "body_hashes":{k:sha256_text(v) for k,v in drafts.items()}})
        result["in_progress_pair"]=None
        checkpoint("pair_completed")
    unchanged=evaluation_fingerprint(ctx,book_id)==initial_binding
    author_basic=all(p["review"]["author"]["passed"] and p["review"]["neutral"]["evaluation_valid"]
                     and p["conditions_matched"] for p in result["pairs"])
    gains=sum(p["mean_gain"] is not None and p["mean_gain"]>=EFFECT_THRESHOLDS["paired_gain"] for p in result["pairs"])
    result.update(passed=author_basic and gains>=EFFECT_THRESHOLDS["gain_pairs"] and unchanged,author_basic_pass=author_basic,gain_pairs=gains,
                  dependencies_unchanged=unchanged,
                  style_gain_observed=gains>=EFFECT_THRESHOLDS["gain_pairs"])
    # The visible trial is the same body that was evaluated, not an unrelated
    # generic 600-character generation or a silently truncated excerpt.
    if result["pairs"]:
        text=result["pairs"][0]["drafts"]["author"]
        trial_id=new_id("trial")
        ctx.db.execute("INSERT INTO trial_writes(trial_id,book_id,profile_version,text,summary_json,provider_fingerprint,created_at)"
                       " VALUES(?,?,?,?,?,?,?)",(trial_id,book_id,profile["version"],text,
                       json_dumps([r.get("instruction") for r in profile["core_rules"]]),
                       records[0].get("model","") if records else "",__import__("datetime").datetime.now().astimezone().isoformat()))
        result["trial_id"]=trial_id
    result.update(status="completed" if result["passed"] else "failed",complete=True)
    checkpoint("finished")
    return result
