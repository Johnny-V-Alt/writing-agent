"""Current, production-bound verifier qualification; no caller-supplied booleans."""
from __future__ import annotations
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from ..errors import AppError
from ..util import json_dumps, new_id, sha256_text, atomic_write_text
from .request_resolver import profile_fingerprint
from .runtime import config_for_stage, provider_for_stage

STAGES = ("memory_verify", "plot_verify", "impact_verify")
DATA = Path(__file__).resolve().parents[1]/"eval_data"
DEPENDENCIES = ("errors.py", "providers/runtime.py", "providers/registry.py", "providers/qualification.py",
                "providers/base.py", "providers/openai_compat.py", "providers/ollama.py",
                "providers/request_resolver.py", "story/verification.py", "story/claims_v3.py", "prompts.py",
                "story/memory.py", "story/workflow.py", "story/provenance.py", "story/context_trace.py", "story/polarity.py",
                "story/context_budget.py", "story/checks.py", "story/extraction_contract.py", "story/review_status.py")


def dataset_hash() -> str:
    return sha256_text(json_dumps({p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                                  for p in sorted(DATA.glob("semantic*.json"))}
                                 | {"fields": hashlib.sha256((DATA/"claim-roundtrip.json").read_bytes()).hexdigest()}))


def binding(db: Any) -> dict[str, Any]:
    from ..prompts import build_messages
    app = Path(__file__).resolve().parents[1]
    profiles = {stage: config_for_stage(db, stage) for stage in STAGES}
    return {"contract": "qualification.v31.1", "datasets": dataset_hash(),
            "profiles": {stage: profile_fingerprint(cfg) for stage, cfg in profiles.items()},
            "prompts": {stage: sha256_text(json_dumps(build_messages(stage, {}))) for stage in STAGES},
            "code": {rel: hashlib.sha256((app/rel).read_bytes()).hexdigest() for rel in DEPENDENCIES},
            "thresholds": {"false_supported": 0, "positive_rate": 0.9, "allowed_rate": 0.9,
                           "field_controls_all": True, "runs": 2}}


def dependency_fingerprint(db: Any) -> str:
    return sha256_text(json_dumps(binding(db)))


def current_qualification(db: Any) -> dict[str, Any]:
    key = dependency_fingerprint(db)
    records = db.get_config("qualification_registry_v31", {}) or {}
    row = records.get(key)
    if not isinstance(row, dict):
        return {"status": "missing", "fingerprint": key, "qualified": False}
    try:
        live = datetime.fromisoformat(row["expires_at"]) > datetime.now(timezone.utc)
    except (KeyError, ValueError, TypeError):
        live = False
    qualified = row.get("status") == "qualified" and live and len(row.get("runs", [])) == 2
    return {**row, "status": row.get("status") if live else "stale", "qualified": qualified,
            "fingerprint": key}


def require_qualification(db: Any, stage: str, config: dict[str, Any] | None = None) -> None:
    if stage not in STAGES:
        return
    cfg = config or config_for_stage(db, stage)
    if str(cfg.get("adapter") or "mock") == "mock":
        return  # explicitly labelled engineering simulation, never a real pass
    state = current_qualification(db)
    if not state["qualified"]:
        code = "QUALIFICATION_STALE" if state["status"] == "stale" else "MODEL_QUALIFICATION_REQUIRED"
        raise AppError(code, stage=stage, message="当前核查模型尚未通过本版本资格验证，请在模型设置中执行验证。",
                       detail={"status": state["status"], "fingerprint": state["fingerprint"]})


def assert_response_identity(db: Any, result: Any) -> None:
    record = current_qualification(db)
    expected = record.get("response_identity") or {}
    actual = {"model": str(result.model_id or ""),
              "system_fingerprint": (result.protocol_status or {}).get("system_fingerprint")}
    if expected and actual != expected:
        registry = db.get_config("qualification_registry_v31", {}) or {}
        key = record["fingerprint"]
        if key in registry:
            registry[key]["status"] = "stale"
            registry[key]["identity_change"] = actual
            db.set_config("qualification_registry_v31", registry)
        raise AppError("QUALIFICATION_STALE", stage="verification",
                       message="供应商返回的模型或后端配置已变化，本次核查未用于提交，请重新验证。")


def validate_item_coverage(stage: str, expected_ids: set[str], answers: Any, id_key: str) -> bool:
    """Impact discovery may add events; it must still answer every candidate once."""
    if not expected_ids or not isinstance(answers, list) or any(not isinstance(row,dict) for row in answers):
        return False
    ids = [str(row.get(id_key) or "") for row in answers]
    if any(not item for item in ids) or len(ids) != len(set(ids)):
        return False
    return (expected_ids <= set(ids)) if stage == "impact_verify" else (expected_ids == set(ids))


def evaluate_current(db: Any, progress=None) -> dict[str, Any]:
    from .qualification import evaluate_semantics
    from .base import GenerateRequest
    from .request_resolver import resolve_stage_request
    core = json.loads((DATA/"semantic-44.json").read_text(encoding="utf-8"))
    fields = json.loads((DATA/"claim-roundtrip.json").read_text(encoding="utf-8"))
    transfer = json.loads((DATA/"semantic-transfer-12.json").read_text(encoding="utf-8"))
    field_cases = {"cases": [{**r, "case_id": r["id"], "kind": "memory",
                              "entities": r.get("entities", fields.get("entities", [])),
                              "allowed_statuses": [r["expected_semantic"]]} for r in fields["tests"]]}
    deps = binding(db); key = sha256_text(json_dumps(deps)); calls = []; runs = []; identities = []
    fatal = [None]
    providers = {stage: provider_for_stage(db, stage) for stage in STAGES}
    if any(p.provider_id == "mock" for p in providers.values()):
        raise AppError("MODEL_QUALIFICATION_REQUIRED", stage="qualification", message="请选择真实模型；模拟模型不能获得资格。")
    metadata={}
    for stage, provider in providers.items():
        identity=(provider.endpoint,provider.model)
        if identity in metadata:continue
        probed=provider.probe()
        if probed.get("health")!="ready":
            raise AppError("MODEL_UNAVAILABLE",stage="provider_probe",message=str(probed.get("error") or "模型连接未通过"))
        if probed.get("installed_models") and provider.model not in probed["installed_models"]:
            raise AppError("MODEL_ROLE_UNAVAILABLE",stage="provider_probe",message="所选模型不在账号返回的可用列表中。")
        metadata[identity]={k:probed.get(k) for k in ("health","installed_models","model_metadata","observed_runtime")}

    def call(stage, payload):
        if fatal[0]:
            raise fatal[0]
        if progress:
            try:progress({"phase":"qualification","calls":len(calls),"round":len(runs)+1})
            except AppError as exc:
                fatal[0]=exc;raise
        provider = providers[stage]
        cfg = provider.config
        resolved = resolve_stage_request(stage, payload, cfg, response_mode="json", temperature=0.1)
        req = GenerateRequest(stage=stage, messages=resolved.messages, payload=payload,
                              response_mode="json", max_output_tokens=resolved.max_output_tokens,
                              temperature=resolved.temperature, book_id="v31-synthetic-qualification",
                              request_id="v31-synthetic-qualification", data_categories=["novel_body", "novel_memory"])
        row = {"stage": stage, "messages_hash": sha256_text(json_dumps(req.messages)),
               "messages": req.messages, "budget": resolved.budget_record(), "schema_valid": False,
               "request_sent": False}
        try:
            result = provider.generate(req)
            row.update(schema_valid=bool(result.schema_valid and isinstance(result.parsed, dict)),request_sent=True,
                       finish_reason=result.finish_reason, model=result.model_id,
                       response=result.parsed, usage=result.usage, elapsed_ms=result.elapsed_ms,
                       system_fingerprint=result.protocol_status.get("system_fingerprint"))
            identities.append({"model": str(result.model_id),
                               "system_fingerprint": result.protocol_status.get("system_fingerprint")})
            if not row["schema_valid"]:
                raise AppError("MODEL_SCHEMA_INVALID", stage=stage, message="资格响应不是有效JSON对象。")
            group, id_key = {"memory_verify": ("claims", "claim_id"),
                             "plot_verify": ("constraints", "constraint_id"),
                             "impact_verify": ("events", "event_id")}[stage]
            requested = payload.get("candidates" if stage == "impact_verify" else group) or []
            expected_ids = {str(item.get(id_key) or "") for item in requested}
            answers = result.parsed.get(group)
            if not validate_item_coverage(stage, expected_ids, answers, id_key):
                row["schema_valid"] = False
                raise AppError("MODEL_SCHEMA_INVALID",stage=stage,message="模型未逐项覆盖核查ID，不能用自动unknown填充冒充覆盖。")
            return result.parsed
        except AppError as exc:
            row["error"] = exc.code
            if exc.code not in ("CONSENT_REQUIRED","EGRESS_DENIED","SECRET_MISSING","VALIDATION_ERROR"):
                row["request_sent"] = True
            if exc.code in ("MODEL_AUTH_FAILED", "MODEL_BALANCE_REQUIRED", "CONSENT_REQUIRED", "EGRESS_DENIED"):
                fatal[0] = exc  # subsequent fixture failures are recorded, not sent again
            raise
        finally:
            calls.append(row)
            checkpoint=Path(db.path).parent/"checkpoints"/("qualification-v31-"+key+".json")
            checkpoint.parent.mkdir(parents=True,exist_ok=True)
            atomic_write_text(str(checkpoint),json_dumps({"fingerprint":key,"binding":deps,
                "calls":calls,"runs":runs,"phase":"in_progress","author_material_used":False}))
            if progress:
                progress({"phase": "qualification", "calls": len(calls), "round": len(runs)+1})

    for attempt in range(2):
        groups = {}
        for name, fixtures in (("core44", core), ("fields6", field_cases), ("transfer12", transfer)):
            begin = len(calls)
            profile = {"adapter": config_for_stage(db, "memory_verify").get("adapter"),
                       "run_kind": "real", "call_json": call, "call_records": calls,
                       "model": config_for_stage(db, "memory_verify").get("model")}
            value = evaluate_semantics(profile, fixtures).to_dict()
            groups[name] = {"metrics": value["metrics"], "gate": value["gate"],
                            "per_case": value["per_case"], "call_start": begin, "call_end": len(calls)}
        field_ok = groups["fields6"]["metrics"]["allowed_match"] == 6
        identity_stable = len({json_dumps(i) for i in identities}) == 1
        passed = field_ok and identity_stable and all(g["gate"]["passed"] for g in groups.values())
        runs.append({"run_id": new_id("qrun"), "passed": passed, "groups": groups,
                     "identity_stable": identity_stable, "actual_calls": len(calls)})
        if not passed:
            break
    unchanged = binding(db) == deps
    if fatal[0] and fatal[0].code=="CANCELLED":raise fatal[0]
    now = datetime.now(timezone.utc)
    result = {"version": "3.1", "fingerprint": key, "binding": deps,
              "status": "qualified" if len(runs) == 2 and all(r["passed"] for r in runs) and unchanged else "failed",
              "created_at": now.isoformat(), "expires_at": (now+timedelta(hours=24)).isoformat(),
              "response_identity": identities[-1] if identities else {},
              "identity_strength": "provider_config_identified" if identities and identities[-1].get("system_fingerprint") else "alias_only",
              "runs": runs, "calls": calls, "inputs_unchanged": unchanged,
              "api_live_calls": sum(bool(c.get("request_sent")) for c in calls),
              "request_attempts": len(calls), "author_confirmed": False}
    result["provider_metadata"]=[{"endpoint":key_[0],"requested_model":key_[1],**value} for key_,value in metadata.items()]
    registry = db.get_config("qualification_registry_v31", {}) or {}
    # Only records produced by the fixed production-path evaluator enter this registry.
    registry[key] = {k: v for k, v in result.items() if k != "calls"}
    db.set_config("qualification_registry_v31", registry)
    db.audit("qualification_v31", {"fingerprint": key, "status": result["status"], "calls": len(calls)})
    return result
