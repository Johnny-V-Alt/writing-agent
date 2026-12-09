"""Version-bound memory evidence; populated inside the chapter commit transaction."""
from ..util import json_dumps, json_loads, sha256_text

DDL = """
CREATE TABLE IF NOT EXISTS memory_evidence(
 memory_id TEXT PRIMARY KEY,book_id TEXT NOT NULL,chapter_id TEXT NOT NULL,
 chapter_revision INTEGER NOT NULL,body_hash TEXT NOT NULL,kind TEXT NOT NULL,
 subject TEXT NOT NULL,predicate TEXT NOT NULL,value_json TEXT NOT NULL,
 epistemic TEXT NOT NULL,holder TEXT,time_json TEXT NOT NULL,
 evidence_json TEXT NOT NULL,operation_json TEXT NOT NULL,status TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS evidence_book ON memory_evidence(book_id,status);
CREATE TABLE IF NOT EXISTS memory_rebuilds(
 book_id TEXT PRIMARY KEY,from_chapter INTEGER NOT NULL,reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS story_entities(
 entity_id TEXT NOT NULL,book_id TEXT NOT NULL,kind TEXT NOT NULL,name TEXT NOT NULL,
 aliases_json TEXT NOT NULL,source_chapter TEXT,source_revision INTEGER,body_hash TEXT,
 status TEXT NOT NULL,PRIMARY KEY(entity_id,book_id));
"""
KINDS=("identity","relationship","location","ownership","event_time","knowledge","foreshadow","event","other")
EPISTEMICS=("objective","belief","hearsay","dream","plan","negation","counterfactual","hypothetical","lie","unknown")


def absence_review(body,constraint_id):
    """Scope of an independent model's negative-event review, never a fabricated quotation."""
    return {"type":"full_text_absence","reviewer":"plot_verify","constraint_id":constraint_id,
            "body_hash":sha256_text(body),"start":0,"end":len(body)}


def valid_absence_review(item,body,expected_kind=None):
    basis=item.get('review_basis') or {}
    return bool(isinstance(body,str) and body.strip() and isinstance(basis,dict)
        and (expected_kind or item.get('kind'))=='must_not_happen' and item.get('status')=='met'
        and basis.get('type')=='full_text_absence' and basis.get('reviewer')=='plot_verify'
        and basis.get('constraint_id')==item.get('constraint_id') and basis.get('body_hash')==sha256_text(body)
        and type(basis.get('start')) is int and basis['start']==0
        and type(basis.get('end')) is int and basis['end']==len(body))

def valid_impact_absence(item,body):
    basis=item.get('review_basis') or {}
    return bool(isinstance(body,str) and body.strip() and isinstance(basis,dict)
        and item.get('status')=='not_applicable' and str(item.get('reason') or '').strip()
        and basis.get('type')=='impact_nonoccurrence' and basis.get('reviewer')=='impact_verify'
        and basis.get('event_id')==item.get('event_id') and basis.get('body_hash')==sha256_text(body)
        and type(basis.get('start')) is int and basis['start']==0
        and type(basis.get('end')) is int and basis['end']==len(body))


def index_operation(conn,book_id,chapter_id,revision,body,op,ordinal):
    # Production commits retain the exact independently checked ClaimV3 payload,
    # including typed relation roles, value, epistemic holder and effective time.
    claims=op.get("verified_claims") or []
    if claims:
        receipts={r["claim_id"]:r for r in op.get("claims",[]) if isinstance(r,dict)}
        for index,claim in enumerate(claims):
            relation=claim.get("relation") or {}
            predicate=str(relation.get("predicate") or relation.get("name") or "unknown")
            span_receipt=receipts.get(claim.get("claim_id"),{})
            subject=claim.get("subject") or {}
            if (op.get("validation")=="verified" and span_receipt.get("status")=="supported"
                    and subject.get("id")!="book" and subject.get("name") and subject["name"] in body):
                kind=(op.get("after") or {}).get("subject_kind","unknown")
                if kind not in ("person","item","location","organization","unknown"):kind="unknown"
                conn.execute("INSERT OR IGNORE INTO story_entities VALUES(?,?,?,?,?,?,?,?,?)",
                    (subject["id"],book_id,kind,subject["name"],json_dumps(subject.get("aliases") or []),chapter_id,revision,sha256_text(body),"active"))
            child={"after":{"subject_id":(claim.get("subject") or {}).get("id"),
                            "predicate":predicate,"value":claim.get("typed_value"),
                            "epistemic":claim.get("epistemic"),"knowledge_holder":claim.get("holder_id"),
                            "effective_time":claim.get("effective_time"),"claim":claim},
                   "validation":"verified" if op.get("validation")=="verified" and span_receipt.get("status")=="supported" else "unknown",
                   "evidence":span_receipt.get("evidence") or []}
            index_operation(conn,book_id,chapter_id,revision,body,child,f"{ordinal}:{index}")
        return
    after=op.get("after") or {}
    if not isinstance(after,dict):after={"value":after}
    predicate=str(after.get("predicate") or op.get("predicate") or op.get("entity_type") or "unknown")
    kinds={"relation":"relationship","relationship":"relationship","location":"location","owner":"ownership",
           "ownership":"ownership","known_facts":"knowledge","alive":"identity","identity":"identity",
           "time":"event_time","effective_time":"event_time","foreshadow":"foreshadow","story_event":"event",
           "relationships":"relationship","item_owner":"ownership","knows":"knowledge","event":"event"}
    spans=[]
    for ev in op.get("evidence") or []:
        if not isinstance(ev,dict):continue
        start,end=ev.get("start"),ev.get("end")
        if isinstance(start,int) and isinstance(end,int) and 0<=start<end<=len(body):
            if ev.get("artifact_hash") and ev["artifact_hash"]!=sha256_text(body):continue
            spans.append({"start":start,"end":end,"text":body[start:end]})
    conn.execute("INSERT INTO memory_evidence VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (sha256_text(f"{chapter_id}:{revision}:{ordinal}"),book_id,chapter_id,revision,sha256_text(body),
         kinds.get(predicate,"other"),str(after.get("subject_id") or op.get("target_id") or ""),predicate,
         json_dumps(after),str(after.get("epistemic") or op.get("epistemic") or "unknown"),
         after.get("knowledge_holder"),json_dumps(after.get("effective_time") or {}),json_dumps(spans),json_dumps(op),
         "active" if spans and op.get("validation")=="verified" else "unknown"))

def invalidate(conn,book_id,chapter_no):
    conn.execute("UPDATE memory_evidence SET status='invalidated' WHERE book_id=? AND chapter_id IN "
                 "(SELECT chapter_id FROM chapters WHERE book_id=? AND chapter_no>=?)",(book_id,book_id,chapter_no))
    conn.execute("UPDATE story_entities SET status='invalidated' WHERE book_id=? AND source_chapter IN "
                 "(SELECT chapter_id FROM chapters WHERE book_id=? AND chapter_no>=?)",(book_id,book_id,chapter_no))
    conn.execute("INSERT INTO memory_rebuilds VALUES(?,?,?) ON CONFLICT(book_id) DO UPDATE SET "
                 "from_chapter=MIN(from_chapter,excluded.from_chapter),reason=excluded.reason",
                 (book_id,chapter_no,"正文版本改变：本章及后续投影需要重新核查"))

def require_current(db,book_id):
    from ..errors import AppError
    row=db.q1("SELECT * FROM memory_rebuilds WHERE book_id=?",(book_id,))
    if row:raise AppError("MEMORY_EVIDENCE_INVALID",stage="memory",message=f"第{row['from_chapter']}章起的正文已改写，派生记忆待重建，已阻止沿用旧正史。")

def evidence_view(db,book_id):
    rows=db.q("SELECT e.* FROM memory_evidence e JOIN chapters c ON c.chapter_id=e.chapter_id "
              "WHERE e.book_id=? AND e.status='active' AND e.chapter_revision=c.revision AND e.body_hash=c.body_hash ORDER BY c.chapter_no,e.memory_id",(book_id,))
    return [{**dict(r),"evidence":json_loads(r["evidence_json"],[])} for r in rows]
