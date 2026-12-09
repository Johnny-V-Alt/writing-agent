"""Real two-chapter acceptance using registry-backed routes and a dev database."""
from __future__ import annotations
import json
import hashlib
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from .config import AppContext
from .errors import AppError
from .providers.registry import current_qualification, require_qualification
from .providers.runtime import config_for_stage
from .story.workflow import ChapterWorkflow
from .style.service import StyleService
from .style.evaluation import call_json, validate_review
from .util import atomic_write_text, json_dumps, json_loads, new_id, sha256_text, count_unicode_nonspace

DIRECTIONS = (
    "年轻人将旧收音机送到修理铺。修表匠在机内找到具体可复核的旧记录，与年轻人所说的来历不符。"
    "本章只决定下一步核对，不直接指控年轻人，不揭开核心秘密。不要重复初次到店。",
    "承接上一章的记录和核对决定，双方实际核对并获得一条新的可靠信息。承接人物位置、物件、所知和关系。"
    "不要再次安排初次到店，不提前公布最终真相；在新的具体问题处自然结束。",
)
PROJECT_ROOT = Path(__file__).resolve().parents[1]


STATE_TABLES = ("books", "jobs", "chapters", "chapter_revisions", "canon_facts",
                "character_states", "story_events", "foreshadows", "recent_summaries",
                "memory_events", "corrections", "plan_intents", "delivery_outbox",
                "memory_evidence","story_entities","memory_rebuilds","candidate_revisions")


def snapshot_state(db, book_id):
    """Hash every column, including versions: equal row counts are insufficient.

    The returned evidence contains hashes/counts, never raw chapter or memory text.
    Audit/backup timestamps are outside the story state and intentionally excluded.
    """
    tables = {}
    for table in STATE_TABLES:
        query=("SELECT * FROM candidate_revisions WHERE job_id IN (SELECT job_id FROM jobs WHERE book_id=?)"
               if table=="candidate_revisions" else f"SELECT * FROM {table} WHERE book_id=?")
        rows = [dict(row) for row in db.q(query, (book_id,))]
        canonical_rows = sorted(json_dumps(row) for row in rows)
        tables[table] = {"row_count": len(rows), "sha256": sha256_text(json_dumps(canonical_rows))}
    reports = [dict(row) for row in db.q(
        "SELECT * FROM check_reports WHERE job_id IN (SELECT job_id FROM jobs WHERE book_id=?)", (book_id,))]
    tables["check_reports"] = {"row_count": len(reports),
                               "sha256": sha256_text(json_dumps(sorted(json_dumps(row) for row in reports)))}
    book = db.q1("SELECT memory_version FROM books WHERE book_id=?", (book_id,))
    calls = int(db.q1("SELECT COALESCE(SUM(generation_calls_used),0) AS n FROM jobs WHERE book_id=?", (book_id,))["n"])
    return {"book_id": book_id, "memory_version": int(book["memory_version"]) if book else None,
            "generation_calls": calls, "tables": tables,
            "sha256": sha256_text(json_dumps(tables))}


def _counts(db, book_id):
    state = snapshot_state(db, book_id)
    return {"chapters": state["tables"]["chapters"]["row_count"],
            "jobs": state["tables"]["jobs"]["row_count"], "calls": state["generation_calls"],
            "outbox": state["tables"]["delivery_outbox"]["row_count"],
            "memory_version": state["memory_version"], "state_sha256": state["sha256"],
            "state_tables": state["tables"]}


def _checkpoint(root, result):
    path = Path(root)/"two-chapter-progress.json"
    result["checkpoint_path"] = str(path)
    atomic_write_text(str(path), json.dumps(result, ensure_ascii=False, indent=2))


def _continuity_context(memory, db, book_id, directive, previous_chapter):
    book = memory.get_book(book_id)
    bundle = memory.retrieve_bundle(book, {}, directive)
    characters = [{"character_id": row["character_id"], "name": row["name"],
                   "aliases": json_loads(row["aliases_json"], []),
                   "state": json_loads(row["state_json"], {}), "version": row["version"]}
                  for row in db.q("SELECT * FROM character_states WHERE book_id=? AND status='active'", (book_id,))]
    return {"before_memory_version": book["memory_version"], "memory": bundle,
            "character_states_before": characters,
            "character_knowledge_before": bundle.get("character_knowledge", {}),
            "previous_chapter": ({"chapter_no": previous_chapter["chapter_no"],
                "body": previous_chapter["body"], "body_hash": sha256_text(previous_chapter["body"]),
                "continuity_note": previous_chapter.get("continuity_note") or {}}
                if previous_chapter else None)}


def replay_in_subprocess(ctx, book_id, requests, *, timeout=45):
    """Replay delivered requests in another OS process, explicitly offline.

    The child's provider/worker guards turn any accidental model path into a
    failing artifact. They never simulate successful generation.
    """
    from .style.service import is_development_root
    root = Path(ctx.data_root).resolve()
    if not is_development_root(str(root)):
        raise PermissionError("Process replay is restricted to an isolated _devtest root")
    before = snapshot_state(ctx.db, book_id)
    manifest = root/"replay-request.json"
    atomic_write_text(str(manifest), json.dumps({"version": "3.1", "book_id": book_id,
        "parent_pid": os.getpid(), "expected_state": before, "requests": requests},
        ensure_ascii=False, indent=2))
    script = PROJECT_ROOT/"tools/v31_replay_child.py"
    command = [sys.executable, "-B", "-X", "utf8", str(script), "--data-root", str(root), "--manifest", str(manifest)]
    environment = {k: v for k, v in os.environ.items() if k not in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY")}
    result = {"process_restart": True, "parent_pid": os.getpid(), "passed": False,
              "before": before, "manifest_path": str(manifest),
              "child_script_sha256": hashlib.sha256(script.read_bytes()).hexdigest()}
    try:
        completed = subprocess.run(command, cwd=str(script.parents[1]), capture_output=True,
            text=True, encoding="utf-8", timeout=timeout, check=False, env=environment,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0)
        result["returncode"] = completed.returncode
        try:
            child = json.loads(completed.stdout)
        except (ValueError, TypeError):
            result["error"] = "Replay child did not return one valid JSON result"
            child = {}
        result["child"] = child
        result["after"] = snapshot_state(ctx.db, book_id)
        result["zero_added"] = result["before"] == result["after"]
        result["passed"] = bool(completed.returncode == 0 and child.get("passed") and
            child.get("process_pid") != os.getpid() and child.get("model_call_attempts") == 0 and
            child.get("worker_start_attempts") == 0 and result["zero_added"] and
            child.get("baseline_matches_parent") and child.get("before") == before and
            child.get("after") == result["after"])
        if completed.returncode and not result.get("error"):
            result["error"] = str(child.get("error") or "Replay child failed")
    except subprocess.TimeoutExpired:
        result.update(error="Replay child exceeded bounded timeout", timed_out=True,
                      after=snapshot_state(ctx.db, book_id))
    except (OSError, UnicodeError) as exc:
        result.update(error=f"Replay child could not be executed: {type(exc).__name__}",
                      after=snapshot_state(ctx.db, book_id))
    return result


def _wait(workflow, job_id, progress, timeout=1800):
    until=time.monotonic()+timeout
    last=None
    while time.monotonic()<until:
        job=workflow.get_job(job_id)
        signature=(job["state"],job["generation_calls"]["used"])
        if signature != last:
            last=signature
            if progress:progress({"phase":"chapters","job_id":job_id,"job_state":job["state"],
                                  "calls":job["generation_calls"]["used"]})
        if job["state"] in ("DELIVERED","NEEDS_RECOVERY","PAUSED_RESOURCE","NEEDS_CLARIFICATION","CANCELLED"):
            return job
        time.sleep(.25)
    workflow.cancel(job_id)
    raise AppError("MODEL_UNAVAILABLE",stage="acceptance_wait",message="本章验证超时，已请求停止并保留恢复点。")


def run_real_two_chapters(ctx, book_id, style_evaluation, progress=None):
    from .story.memory import StoryMemory
    require_qualification(ctx.db,"memory_verify")
    if not current_qualification(ctx.db)["qualified"]:
        raise AppError("MODEL_QUALIFICATION_REQUIRED",stage="two_chapters")
    if any(config_for_stage(ctx.db,s).get("adapter")=="mock" for s in ("draft","memory_verify","style_profile")):
        raise AppError("MODEL_QUALIFICATION_REQUIRED",stage="two_chapters",message="真实两章不能使用模拟角色。")
    if not style_evaluation.get("passed"):
        raise AppError("STYLE_EFFECT_UNPROVEN",stage="two_chapters")
    if int(ctx.db.q1("SELECT COUNT(*) AS n FROM chapters WHERE book_id=?",(book_id,))["n"]):
        raise AppError("VALIDATION_ERROR",stage="two_chapters",message="校准作品已有章节，请使用全新开发书，不能拿旧正文充当新验证。")
    root=PROJECT_ROOT/"_devtest"/new_id("v31-chapters")
    root.mkdir(parents=True,exist_ok=False)
    source=sqlite3.connect(Path(ctx.db.path).resolve().as_uri()+"?mode=ro",uri=True)
    target=sqlite3.connect(root/"novel-agent.db")
    source.backup(target);source.close();target.close()
    dev=AppContext(str(root))
    # All calls use the same live grant/quota owner: revoking a grant in the
    # visible app also blocks a running dev clone, and quotas cannot be doubled.
    dev.db.consent_owner=ctx.db
    dev.db.set_config("chapter",{**dev.config_chapter,"target_chars":2500,"soft_min_chars":2000,
                                 "soft_max_chars":3000,"max_calls":60,"max_revision_rounds":2})
    style=StyleService(dev)
    confirmed=style.confirm_candidate(style_evaluation["candidate_hash"],new_id("dev-confirm"),
        "development_test",book_id=book_id,profile_version=style_evaluation["profile_version"])
    snapshot_id=confirmed["snapshot"]["snapshot_id"]
    workflow=ChapterWorkflow(dev);memory=StoryMemory(dev)
    result={"version":"3.1","run_kind":"cloud_real","real_effect":True,"passed":False,
            "development_root":str(root),"book_id":book_id,"chapters":[],"replay":{},
            "qualification_fingerprint":current_qualification(dev.db)["fingerprint"],
            "author_confirmed":False,"style_snapshot_kind":"development_test"}
    sources=style._source_map(book_id)
    source_payload=[{"chunk_id":k,"source_revision_id":v["source_revision_id"],"text":v["text"]} for k,v in sources.items()]
    requests=[]
    previous_chapter=None
    _checkpoint(root,result)
    for number,directive in enumerate(DIRECTIONS,1):
        request_id=new_id("v31-chapter")
        prior = _continuity_context(memory,dev.db,book_id,directive,previous_chapter)
        entry={"chapter_no":number,"request_id":request_id,"state":"SUBMITTING",
               "prior_context_hash":sha256_text(json_dumps(prior))}
        result["chapters"].append(entry)
        _checkpoint(root,result)
        job_id=None
        try:
            out=workflow.submit(book_id,request_id,directive,style_snapshot_id=snapshot_id)
            job_id=out["job"]["job_id"]
            entry["job_id"]=job_id
            job=_wait(workflow,job_id,progress)
        except AppError as exc:
            if job_id:workflow.cancel(job_id)
            entry.update(state="CANCELLED" if exc.code=="CANCELLED" else "FAILED",error=exc.to_dict())
            result["blocked_stage"]=exc.stage
            _checkpoint(root,result)
            return result
        except BaseException:
            if job_id:workflow.cancel(job_id)
            entry["state"]="INTERRUPTED"
            _checkpoint(root,result)
            raise
        entry.update(state=job["state"],calls=job["generation_calls"],
                     revision_rounds=job["revision_rounds_used"],error=job.get("error"))
        if job["state"]!="DELIVERED":
            result["blocked_stage"]=(job.get("error") or {}).get("stage")
            _checkpoint(root,result)
            return result  # never submit the second directive after first failure
        chapter=memory.get_chapter(book_id,number)
        body=str(chapter.get("body") or "")
        entry.update(title=chapter.get("title"),body=body,body_hash=sha256_text(body),
                     chars=count_unicode_nonspace(body),continuity=chapter.get("continuity_note"))
        task={"directive":directive,"chapter_no":number,"continuity_context":prior,
              "required_checks":["承接上一章物件与位置","不得无因重开到店","人物仅据当时所知行动",
                                 "新信息必须在本章有因果取得过程","不提前揭示核心秘密"]}
        try:
            review=call_json(dev,"style_review",{"book_id":book_id,"task":task,
                # Explicit categories remain available to the egress classifier;
                # the task container is rendered by the current review template.
                "memory":prior["memory"],"previous_body":(prior["previous_chapter"] or {}).get("body",""),
                "rules":confirmed["profile"]["core_rules"],"sources":source_payload,
                "drafts":[{"draft_id":"chapter","body":body}]})
            matching=[r for r in review.get("drafts",[]) if isinstance(r,dict) and r.get("draft_id")=="chapter"]
            quality=validate_review(matching[0] if len(matching)==1 else {},body,sources,length_range=(2000,3000))
        except AppError as exc:
            entry["independent_review"]={"passed":False,"error":exc.to_dict()}
            result["blocked_stage"]=exc.stage
            _checkpoint(root,result)
            return result
        entry["independent_review"]=quality
        _checkpoint(root,result)
        if not quality["passed"]:return result
        before=_counts(dev.db,book_id);time.sleep(.5);after=_counts(dev.db,book_id)
        entry["stopped_without_external_directive"]=before==after
        _checkpoint(root,result)
        if before!=after:return result
        requests.append({"request_id":request_id,"directive":directive,"chapter_no":number,
                         "job_id":job_id,"body_hash":entry["body_hash"],"style_snapshot_id":snapshot_id})
        previous_chapter=chapter
    result["replay"]=replay_in_subprocess(dev,book_id,requests)
    result["passed"]=bool(result["replay"]["passed"])
    _checkpoint(root,result)
    return result
