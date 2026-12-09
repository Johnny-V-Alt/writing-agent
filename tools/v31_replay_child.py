"""Offline, process-isolated replay of exactly two already-delivered requests."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))


def replay(data_root: str, manifest_path: str, *, portfolio=False) -> dict:
    from app.config import AppContext
    from app.style.service import is_development_root
    from app.story.memory import StoryMemory
    import app.story.workflow as workflow_module
    from app.two_chapter_acceptance import snapshot_state
    from app.util import sha256_text

    root=Path(data_root).resolve();manifest=Path(manifest_path).resolve()
    if not is_development_root(str(root)) or not manifest.is_relative_to(root):
        raise PermissionError("Replay requires a manifest inside the isolated development root")
    if manifest.stat().st_size>1000000:
        raise ValueError("Replay manifest too large")
    request=json.loads(manifest.read_text(encoding="utf-8"))
    items=request.get("requests")
    if portfolio:
        if (not str(request.get('book_id') or '').startswith('public-') or
            not isinstance(items,list) or not 1<=len(items)<=5 or not all(isinstance(item,dict) for item in items)):
            raise ValueError('Portfolio replay requires 1–5 recorded public chapter requests')
        expected=set(range(1,len(items)+1))
    else:
        expected={1,2}
    if not portfolio and (not isinstance(items,list) or len(items)!=2 or not all(isinstance(item,dict) for item in items)):
        raise ValueError("Replay requires exactly two recorded chapter requests")
    if ({item.get("chapter_no") for item in items}!=expected or
        len({str(item.get("request_id") or "") for item in items})!=len(items) or
        len({str(item.get("job_id") or "") for item in items})!=len(items) or
        any(not item.get("request_id") or not item.get("job_id") for item in items)):
        raise ValueError("Replay requires distinct requests/jobs for every consecutive recorded chapter")
    book_id=str(request.get("book_id") or "")
    ctx=AppContext(str(root));attempts={"model":0,"worker":0}
    result={"version":"3.1","run_kind":"offline_process_replay","real_effect":False,
            "process_pid":os.getpid(),"parent_pid":request.get("parent_pid"),"passed":False,
            "chapters":[],"model_call_attempts":0,"worker_start_attempts":0}
    before=snapshot_state(ctx.db,book_id)
    result["before"]=before
    result["baseline_matches_parent"]=before==request.get("expected_state")

    def reject_provider(*args,**kwargs):
        attempts["model"]+=1
        raise RuntimeError("Replay attempted a model/provider path; offline guard blocked it")

    class ReplayOnlyWorkflow(workflow_module.ChapterWorkflow):
        def _start(self,*args,**kwargs):
            attempts["worker"]+=1
            raise RuntimeError("Replay attempted to start a new worker")
        def _call(self,*args,**kwargs):
            return reject_provider(*args,**kwargs)

    # Patch only this child process. Unexpected provider access cannot load a
    # credential or transmit a request, and is counted as a failure, not success.
    workflow_module.get_generation=reject_provider
    try:
        if not result["baseline_matches_parent"]:
            raise ValueError("Story state changed before the replay child started")
        workflow=ReplayOnlyWorkflow(ctx);memory=StoryMemory(ctx)
        for item in items:
            existing=ctx.db.q1("SELECT * FROM jobs WHERE book_id=? AND request_id=?",(book_id,item.get("request_id")))
            if (existing is None or existing["state"]!="DELIVERED" or existing["job_id"]!=item.get("job_id")
                or int(existing["chapter_no"])!=item.get("chapter_no")):
                raise ValueError("Only an existing delivered job can be replayed")
            same=workflow.submit(book_id,str(item["request_id"]),str(item["directive"]),
                                 style_snapshot_id=item.get("style_snapshot_id"))
            chapter=memory.get_chapter(book_id,int(item["chapter_no"]))
            result["chapters"].append({"chapter_no":item["chapter_no"],
                "same_job":same["job"]["job_id"]==item["job_id"],
                "same_body":sha256_text(chapter["body"])==item.get("body_hash"),
                "idempotent":same.get("idempotent") is True})
    except Exception as exc:
        result["error"]=f"{type(exc).__name__}: {exc}"
    finally:
        result["after"]=snapshot_state(ctx.db,book_id)
        result["zero_added"]=before==result["after"]
        result["model_call_attempts"]=attempts["model"]
        result["worker_start_attempts"]=attempts["worker"]
        result["passed"]=bool(not result.get("error") and result["baseline_matches_parent"] and
            result["zero_added"] and len(result["chapters"])==len(items) and not any(attempts.values()) and
            all(row["same_job"] and row["same_body"] and row["idempotent"] for row in result["chapters"]))
        ctx.db.close()
    return result


def main():
    parser=argparse.ArgumentParser();parser.add_argument("--data-root",required=True);parser.add_argument("--manifest",required=True)
    args=parser.parse_args()
    try:
        result=replay(args.data_root,args.manifest)
    except Exception as exc:
        result={"passed":False,"process_pid":os.getpid(),"error":f"{type(exc).__name__}: {exc}"}
    print(json.dumps(result,ensure_ascii=False))
    return 0 if result.get("passed") else 1


if __name__=="__main__":raise SystemExit(main())
