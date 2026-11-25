"""Run only the built-in synthetic suite; no author material is loaded."""
from __future__ import annotations
import json
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.config import AppContext
from app.acceptance import AcceptanceService
from app.providers.registry import evaluate_current


def main():
    ctx=AppContext(str(Path(__file__).resolve().parents[1]/"data"))
    service=AcceptanceService(ctx)
    service._state(phase="qualification",status="running",stop_requested=False,error=None)
    reports=Path(__file__).resolve().parents[1]/"reports/v31"
    reports.mkdir(parents=True,exist_ok=True)
    last=[None]
    def progress(data):
        service._progress(data)
        signature=(data.get("round"),data.get("calls"))
        if signature != last[0] and (int(data.get("calls") or 0)%4==0):
            print(json.dumps(data,ensure_ascii=False),flush=True)
        last[0]=signature
    try:
        result=evaluate_current(ctx.db,progress)
        (reports/"model-qualification.json").write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
        service._state(phase="setup" if result["status"]=="qualified" else "blocked",status=result["status"],
                       calls=result["api_live_calls"],next_action="核查完成；文风与两章需具体数据授权。")
        summary={"status":result["status"],"api_live_calls":result["api_live_calls"],
                 "fingerprint":result["fingerprint"],"runs":[
                     {"passed":r["passed"],"groups":{k:g["metrics"] for k,g in r["groups"].items()}}
                     for r in result["runs"]]}
        print(json.dumps(summary,ensure_ascii=False,indent=2),flush=True)
        return 0 if result["status"]=="qualified" else 1
    except Exception as exc:
        service._state(phase="blocked",status="fail",error={"code":getattr(exc,"code",type(exc).__name__),
                        "user_message":str(exc)})
        print(json.dumps({"error":getattr(exc,"code",type(exc).__name__),"message":str(exc)},ensure_ascii=False),flush=True)
        return 1


if __name__=="__main__":raise SystemExit(main())
