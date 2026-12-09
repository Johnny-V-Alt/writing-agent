"""One visible setup/consent flow and resumable, evidence-producing acceptance."""
from __future__ import annotations
import hashlib
import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from .errors import AppError
from .providers.runtime import config_for_stage
from .providers.secrets import resolve_secret, save_secret
from .util import atomic_write_text, json_dumps, json_loads, new_id, now_iso, sha256_text

_LOCK = threading.RLock()
_RUNNING: dict[str, threading.Thread] = {}
ROOT = Path(__file__).resolve().parents[1]
PHASES = {"setup":"等待本机设置", "qualification":"验证核查能力", "style":"学习并核对作者文风",
          "calibration":"对照试写", "chapters":"真实两章验证", "ready":"等待作者整体确认", "blocked":"需要处理"}


class AcceptanceService:
    def __init__(self, ctx):
        self.ctx, self.db = ctx, ctx.db

    def route(self, method, path, body):
        if path == "/api/v31/status" and method == "GET":
            return 200, self.status()
        if path == "/api/v31/setup" and method == "POST":
            return 200, self.setup(body)
        if path == "/api/v31/preview" and method == "POST":
            return 200, self.preview()
        if path == "/api/v31/start" and method == "POST":
            return 202, self.start(body)
        if path == "/api/v31/stop" and method == "POST":
            state=self.db.get_config("acceptance_v31_state",{}) or {}
            self.db.set_config("acceptance_v31_state",{**state,"stop_requested":True})
            return 200, self.status()
        raise AppError("NOT_FOUND",stage="route")

    def status(self):
        from .providers.registry import current_qualification
        cfg=config_for_stage(self.db,"memory_verify")
        state=self.db.get_config("acceptance_v31_state",{}) or {}
        ready=bool(self.db.get_config("v31_code_ready",False))
        # Engineering acceptance and model qualification are separate evidence axes.
        # Reading an existing qualification does not mark engineering ready or start calls.
        qualification=current_qualification(self.db)
        key_ready=bool(resolve_secret(cfg))
        label=PHASES.get(state.get("phase","setup"),state.get("phase"))
        if key_ready and state.get("phase","setup")=="setup":
            label="连接已保存，可在准备完成后验证"
        acceptance=self._acceptance_state(state,qualification,ready,key_ready)
        if not state.get("status")=="running":
            if acceptance["status"]=="accepted_for_trial_use":label="已完成整体确认，可开始试用"
            elif acceptance["status"]=="ready_for_author_review":label="技术效果验证完成，等待作者整体确认"
            elif state.get("phase")=="ready":label="验证证据已失效或尚不完整，请查看未完成项"
        return {"key_ready":key_ready, "code_ready":ready,
                "provider_adapter":cfg.get("adapter"),"privacy_mode":self.ctx.privacy_mode,
                "model":cfg.get("model"),"endpoint":cfg.get("endpoint"),
                "phase_label":label,
                "qualification":{"status":qualification["status"],"qualified":qualification["qualified"]},
                "acceptance":acceptance,
                "state":state,"running":self.ctx.data_root in _RUNNING and _RUNNING[self.ctx.data_root].is_alive()}

    def _style_current(self,state):
        proof=state.get("style_result") or {}
        if not proof.get("passed") or not proof.get("book_id") or not proof.get("evaluation_fingerprint"):
            return False
        row=self.db.q1("SELECT payload_json,content_hash FROM profile_revisions WHERE book_id=? AND version=?",
                        (proof["book_id"],proof.get("profile_version")))
        if not row or row["content_hash"]!=proof.get("candidate_hash"):
            return False
        latest=self.db.q1("SELECT content_hash FROM profile_revisions WHERE book_id=? ORDER BY version DESC LIMIT 1",
                           (proof["book_id"],))
        if latest and latest["content_hash"]!=proof["candidate_hash"]:
            active=self.db.q1("SELECT p.content_hash FROM books b JOIN style_snapshots s ON s.snapshot_id=b.style_snapshot_id"
                " JOIN profile_revisions p ON p.profile_id=s.profile_id AND p.version=s.profile_version"
                " WHERE b.book_id=? AND s.status='confirmed'",(proof["book_id"],))
            if not active or active["content_hash"]!=proof["candidate_hash"]:
                return False  # do not ask the author to approve an untested latest candidate
        from .style.evaluation import evaluation_fingerprint
        if evaluation_fingerprint(self.ctx,proof["book_id"])!=proof["evaluation_fingerprint"]:
            return False
        from .style.service import StyleService
        try:
            StyleService(self.ctx)._verify_candidate_bindings(json_loads(row["payload_json"],{}),proof["book_id"])
        except AppError:
            return False
        return True

    def _author_current(self,state):
        proof=state.get("style_result") or {}
        row=self.db.q1("SELECT p.content_hash,p.payload_json,s.status AS snapshot_status"
            " FROM books b JOIN style_snapshots s ON s.snapshot_id=b.style_snapshot_id"
            " JOIN profile_revisions p ON p.profile_id=s.profile_id AND p.version=s.profile_version"
            " WHERE b.book_id=?",(proof.get("book_id"),))
        if not row or row["snapshot_status"]!="confirmed" or row["content_hash"]!=proof.get("candidate_hash"):
            return False
        profile=json_loads(row["payload_json"],{})
        return (profile.get("confirmation_kind") or profile.get("confirmation_provenance"))=="author"

    def _acceptance_state(self,state,qualification,code_ready,key_ready):
        style_current=self._style_current(state)
        chapter=state.get("two_chapter_result") or {}
        style=state.get("style_result") or {}
        chapters_current=bool(style_current and chapter.get("passed") and chapter.get("chapter_count")==2
            and chapter.get("candidate_hash")==style.get("candidate_hash")
            and chapter.get("qualification_fingerprint")==qualification.get("fingerprint"))
        author_current=style_current and self._author_current(state)
        unresolved=[]
        if not code_ready:unresolved.append("engineering_verification")
        if not key_ready:unresolved.append("api_setup")
        if not qualification.get("qualified"):unresolved.append("current_model_qualification")
        if not style_current:unresolved.append("current_style_effect")
        if not chapters_current:unresolved.append("real_two_chapters")
        if not author_current:unresolved.append("author_confirmation")
        if not code_ready:status="engineering_incomplete"
        elif not key_ready:status="awaiting_api_setup"
        elif not qualification.get("qualified") or not style_current or not chapters_current:status="model_or_effect_blocked"
        elif not author_current:status="ready_for_author_review"
        else:status="accepted_for_trial_use"
        return {"status":status,"engineering_verified":bool(code_ready),
            "model_qualified_current":bool(qualification.get("qualified")),
            "style_effect_provisional":style_current,"two_chapter_verified":chapters_current,
            "author_confirmed_current":bool(author_current),"unresolved":unresolved}

    def setup(self, body):
        if self.ctx.data_root in _RUNNING and _RUNNING[self.ctx.data_root].is_alive():
            raise AppError("JOB_BUSY",stage="settings",message="验证运行中，请先停止后再切换模型。")
        if body.get("enable_deepseek") is not True:
            raise AppError("VALIDATION_ERROR",stage="settings",message="需要明确选择启用 DeepSeek。")
        reference="env:DEEPSEEK_API_KEY"
        if body.get("api_key"):
            reference=save_secret(str(body["api_key"]),"NovelAgent/deepseek-"+sha256_text(self.ctx.data_root)[:12])
        else:
            old=config_for_stage(self.db,"memory_verify")
            if old.get("secret_ref"):
                reference=old["secret_ref"]
        model=str(body.get("model") or "deepseek-flash").strip()
        if model not in ("deepseek-flash","deepseek-v4-pro"):
            raise AppError("VALIDATION_ERROR",stage="settings",message="请使用服务商实际提供的模型ID。")
        profile={"adapter":"openai_compatible","endpoint":"https://api.deepseek.com","model":model,
                 "execution_location":"remote","secret_ref":reference,"thinking_protocol":"deepseek",
                 "supports_thinking":True,"thinking":"enabled","reasoning_effort":"high",
                 "supports_seed":False,"tested_context_tokens":32768,"declared_context_tokens":32768,
                 "context_source":"configured_initial","max_output_tokens":12288,"timeout_seconds":300}
        current=self.ctx.config_generation
        roles={role:["deepseek-"+role] for role in ("writer","verifier","style_analyzer")}
        profiles={"deepseek-"+role:dict(profile) for role in roles}
        # Preserve the previous local profile as an explicit later choice.
        if current.get("adapter") in ("mock","ollama"):
            profiles["previous-local"]={k:v for k,v in current.items() if k not in ("profiles","roles","api_key")}
        cfg={**profile,"profiles":profiles,"roles":roles,"temperature":{"draft":.7,"plan":.3,"check":.1}}
        self.db.set_config("generation",cfg)
        self.db.set_config("privacy",{"mode":"consented_cloud"})
        self._grant("synthetic",False,["v31-synthetic-qualification"],[],
                    ["memory_verify","plot_verify","impact_verify"],128,1500000)
        self.db.audit("deepseek_setup_v31",{"model":model,"key_reference_saved":True,"author_text_authorized":False})
        return self.status()

    def _book(self):
        from .story.memory import StoryMemory
        from .style.service import StyleService
        key=self.db.get_config("v31_calibration_book_id","")
        book=self.db.q1("SELECT book_id FROM books WHERE book_id=?",(key,)) if key else None
        if not book:
            # This instruction is synthetic, contains no author material, and
            # falls back to the existing local parser if remote consent is absent.
            out=StoryMemory(self.ctx).create_book("现代悬疑，主角修表匠。第三人称限知。旧收音机来历出现可核对矛盾，不揭最终秘密。","文风与连续性校准")
            key=out["book"]["book_id"]
            self.db.set_config("v31_calibration_book_id",key)
        style=StyleService(self.ctx)
        manifests=self.db.get_config("v31_corpus_import_manifest",{}) or {}
        manifest_path=Path(self.ctx.data_root)/"v31-corpus-import-manifest.json"
        if manifest_path.exists():
            try:
                persisted=json.loads(manifest_path.read_text(encoding="utf-8"))
                if not isinstance(persisted,dict):raise ValueError("manifest must be object")
                for saved_book,files in persisted.get("books",{}).items():
                    manifests.setdefault(saved_book,{})
                    for name,record in files.items():
                        if name not in manifests[saved_book] or record.get("decision")=="withdrawn":
                            manifests[saved_book][name]=record
            except (OSError,ValueError,TypeError,AttributeError):
                raise AppError("VALIDATION_ERROR",stage="corpus_import",message="本机样文导入记录损坏，请先恢复记录；不会自动重新导入已撤回样文。")
        imported=dict(manifests.get(key) or {})
        for path in sorted((ROOT/"我的文章").glob("*.docx")):
            # A preview is not a fresh request to add a previously withdrawn
            # sample. Respect any existing filename/revision, including a user
            # replacement or a revocation/deletion tombstone.
            existing=self.db.q("SELECT source_revision_id,status,raw_sha256 FROM source_revisions"
                               " WHERE book_id=? AND file_name=? ORDER BY imported_at DESC",(key,path.name))
            if existing:
                active=[r for r in existing if r["status"] in ("parsed","active")]
                imported[path.name]={"decision":"existing_active" if active else "withdrawn",
                    "source_revision_ids":[r["source_revision_id"] for r in existing]}
                continue
            if path.name in imported:
                continue  # an old backup cannot erase this import tombstone
            if any(path.name in files for previous_book,files in manifests.items() if previous_book!=key):
                imported[path.name]={"decision":"previous_import_tombstone","source_revision_ids":[]}
                continue
            data=path.read_bytes()
            out=style.import_source(key,path.name,data,"用户已提供原件；本机校准导入")
            imported[path.name]={"decision":"imported","raw_sha256":hashlib.sha256(data).hexdigest(),
                "source_revision_ids":[out["revision"]["source_revision_id"]]}
        if imported!=manifests.get(key):
            manifests[key]=imported
            self.db.set_config("v31_corpus_import_manifest",manifests)
        atomic_write_text(str(manifest_path),json_dumps({"version":"3.1","books":manifests}))
        return key

    def preview(self):
        key=self._book()
        rows=self.db.q("SELECT file_name,raw_sha256,source_revision_id,LENGTH(parsed_text) AS chars FROM source_revisions"
                       " WHERE book_id=? AND status IN ('parsed','active') ORDER BY file_name",(key,))
        sources=[dict(row) for row in rows]
        cfg=config_for_stage(self.db,"memory_verify")
        value={"endpoint":cfg.get("endpoint"),"model":cfg.get("model"),"book_id":key,"sources":sources,
               "scopes":{"synthetic":"合成语义案例，不含作者文章", "author_samples":"三篇样文必要选段、规则及引用、校准试写",
                         "two_chapters":"开发书设定、两条指引、正文、相关记忆及文风参考"},
               "limits":{"synthetic":{"calls":128,"chars":1500000},
                         "author_samples":{"calls":60,"chars":500000},"two_chapters":{"calls":100,"chars":1500000}},
               "expires_hours":24,"note":"不上传原DOCX或无关目录；撤回会停止后续调用，不能收回已发送数据。"}
        value["preview_hash"]=sha256_text(json_dumps(value))
        return value

    def _grant(self, plan, raw, books, revisions, stages, calls, chars):
        cfg=config_for_stage(self.db,"memory_verify")
        scope={"book_ids":books,"source_revision_ids":revisions,"plan_id":plan,
               "roles":["writer","verifier","style_analyzer"],"max_calls":calls,
               "total_chars_cap":chars,"per_request_chars_cap":30000}
        categories=["novel_memory","novel_body","user_directive","novel_settings","style_rules","derived_style_notes"]
        if raw:categories.append("style_text")
        grant_id=new_id("cs")
        from .providers.base import normalize_endpoint
        replaced=[]
        with self.db.transaction() as conn:
            rows=conn.execute("SELECT consent_id,endpoint,scope FROM consents WHERE provider_id=? AND model_id=?"
                              " AND revoked_at IS NULL",("openai_compatible",cfg["model"])).fetchall()
            for row in rows:
                previous=json_loads(row["scope"],{})
                if (isinstance(previous,dict) and previous.get("plan_id")==plan and
                    sorted(previous.get("book_ids") or [])==sorted(books) and
                    normalize_endpoint(row["endpoint"])==normalize_endpoint(cfg["endpoint"])):
                    conn.execute("UPDATE consents SET revoked_at=? WHERE consent_id=? AND revoked_at IS NULL",
                                 (now_iso(),row["consent_id"]))
                    replaced.append(row["consent_id"])
            conn.execute("INSERT INTO consents(consent_id,provider_id,model_id,endpoint,stages_json,data_categories_json,"
                         "scope,expiry,allow_raw_excerpt,text_volume_preview,revoked_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                         (grant_id,"openai_compatible",cfg["model"],cfg["endpoint"],json_dumps(stages),json_dumps(categories),
                          json_dumps(scope),(datetime.now(timezone.utc)+timedelta(hours=24)).isoformat(),int(raw),
                          "本次具体plan，次数与累计字符有上限",None,now_iso()))
        self.db.audit("consent_plan_replaced_v31",{"plan_id":plan,"grant_id":grant_id,"replaced":replaced})
        return grant_id

    def _reuse_scopes(self, specifications, key, revisions):
        """Resume the same bounded consent; never mint a grant or reset usage."""
        from .providers.base import normalize_endpoint
        state=self.db.get_config("acceptance_v31_state",{}) or {}
        previous=state.get("scopes") or []
        cfg=config_for_stage(self.db,"memory_verify")
        now=datetime.now(timezone.utc)
        reused=[]
        categories={"novel_memory","novel_body","user_directive","novel_settings",
                    "style_rules","derived_style_notes","style_text"}
        for plan, stages, calls, chars in specifications:
            match=None
            for consent_id in previous:
                row=self.db.q1("SELECT * FROM consents WHERE consent_id=?",(consent_id,))
                if not row or row["revoked_at"]:
                    continue
                try:
                    expiry=datetime.fromisoformat(str(row["expiry"]).replace("Z","+00:00"))
                    if expiry.tzinfo is None or expiry.astimezone(timezone.utc)<=now:
                        continue
                    scope=json_loads(row["scope"],{})
                    if not isinstance(scope,dict):continue
                    expected={"plan_id":plan,"book_ids":[key],"source_revision_ids":revisions,
                              "roles":["writer","verifier","style_analyzer"],"max_calls":calls,
                              "total_chars_cap":chars,"per_request_chars_cap":30000}
                    def same(left,right):
                        return sorted(left)==sorted(right) if isinstance(right,list) and isinstance(left,list) else left==right
                    if not all(same(scope.get(k),v) for k,v in expected.items()):continue
                    if (row["provider_id"]!="openai_compatible" or row["model_id"]!=cfg.get("model")
                        or normalize_endpoint(row["endpoint"])!=normalize_endpoint(cfg.get("endpoint",""))
                        or not row["allow_raw_excerpt"]
                        or set(json_loads(row["stages_json"],[]))!=set(stages)
                        or set(json_loads(row["data_categories_json"],[]))!=categories):
                        continue
                    # Stage routing is part of scope: a model change on writer
                    # or style_analyzer cannot borrow the verifier's grant.
                    if any(config_for_stage(self.db,stage).get("adapter")!="openai_compatible"
                           or config_for_stage(self.db,stage).get("model")!=row["model_id"]
                           or normalize_endpoint(config_for_stage(self.db,stage).get("endpoint",""))
                              !=normalize_endpoint(row["endpoint"]) for stage in stages):
                        continue
                    match=consent_id
                    break
                except (TypeError,ValueError,AttributeError):
                    continue
            if match is None:
                raise AppError("CONSENT_REQUIRED",stage="consent",
                    message="原授权已失效或外发范围发生变化，无法在原额度内恢复；请重新明确授权。")
            reused.append(match)
        return reused

    def start(self, body):
        if not self.db.get_config("v31_code_ready",False):
            raise AppError("VALIDATION_ERROR",stage="acceptance",message="工程修复验证仍在进行；可先保存本机Key，当前不会发起模型调用。")
        if not resolve_secret(config_for_stage(self.db,"memory_verify")):
            raise AppError("SECRET_MISSING",stage="acceptance")
        with _LOCK:
            thread=_RUNNING.get(self.ctx.data_root)
            if thread and thread.is_alive():return self.status()
            scopes=[]
            reuse=body.get("reuse_existing_scopes") is True
            if reuse and not body.get("author_samples"):
                raise AppError("CONSENT_REQUIRED",stage="consent",message="恢复必须指明原文风校准范围。")
            if body.get("author_samples") or body.get("two_chapters"):
                preview=self.preview()
                if body.get("preview_hash")!=preview["preview_hash"]:
                    raise AppError("CONSENT_REQUIRED" if reuse else "VERSION_STALE",stage="consent",message="外发范围已变化，请重新查看。")
                if body.get("two_chapters") and not body.get("author_samples"):
                    raise AppError("CONSENT_REQUIRED",stage="consent",message="本次两章验证需要候选文风与样文参考，请明确选择文风校准范围。")
                key=preview["book_id"];revisions=[s["source_revision_id"] for s in preview["sources"]]
                specifications=[]
                if body.get("author_samples"):
                    specifications.append(("author_samples",
                        ["corpus_analyze","style_profile","rule_review","trial","style_review","quality_review"],60,500000))
                if body.get("two_chapters"):
                    specifications.append(("two_chapters",
                        ["brief","plan","draft","revise","check","extract","memory_verify","plot_verify",
                         "impact_verify","quality_review","readability_review","style_review"],100,1500000))
                if reuse:
                    scopes=self._reuse_scopes(specifications,key,revisions)
                else:
                    scopes=[self._grant(plan,True,[key],revisions,stages,calls,chars)
                            for plan,stages,calls,chars in specifications]
            self._state(phase="qualification",status="running",stop_requested=False,scopes=scopes,error=None,calls=0)
            thread=threading.Thread(target=self._run,args=(bool(body.get("author_samples")),bool(body.get("two_chapters"))),daemon=True)
            _RUNNING[self.ctx.data_root]=thread;thread.start()
        return self.status()

    def _state(self, **values):
        state=self.db.get_config("acceptance_v31_state",{}) or {}
        self.db.set_config("acceptance_v31_state",{**state,**values,"updated_at":now_iso()})

    def _progress(self, value):
        if (self.db.get_config("acceptance_v31_state",{}) or {}).get("stop_requested"):
            raise AppError("CANCELLED",stage="acceptance")
        self._state(**value)

    def _run(self, author, chapters):
        reports=ROOT/"reports/v31";reports.mkdir(parents=True,exist_ok=True)
        try:
            from .providers.registry import current_qualification, evaluate_current
            if not current_qualification(self.db)["qualified"]:
                result=evaluate_current(self.db,self._progress)
                (reports/"model-qualification.json").write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
                if result["status"]!="qualified":
                    raise AppError("MODEL_QUALIFICATION_REQUIRED",stage="qualification",message="当前实际配置未达到核查资格门，已保留逐题证据；没有继续盲跑。")
            if not author:
                self._state(phase="setup",status="qualification_passed",next_action="可在具体预览页授权文风校准与两章测试。")
                return
            from .style.evaluation import rebuild_and_compare
            self._progress({"phase":"style"})
            result=rebuild_and_compare(self.ctx,self._book(),progress=self._progress)
            (reports/"style-evaluation.json").write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
            if not result["passed"]:
                raise AppError("STYLE_EFFECT_UNPROVEN",stage="calibration",message="文风或可读性效果未过门，已保留规则和对照证据。")
            self._state(style_result={k:result.get(k) for k in
                ("passed","book_id","profile_version","candidate_hash","evaluation_fingerprint")})
            if chapters:
                self._progress({"phase":"chapters"})
                from .two_chapter_acceptance import run_real_two_chapters
                result=run_real_two_chapters(self.ctx,self._book(),result,progress=self._progress)
                (reports/"two-chapters.json").write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
                self._state(two_chapter_result={"passed":bool(result.get("passed")),
                    "chapter_count":len(result.get("chapters") or []),
                    "candidate_hash":(self.db.get_config("acceptance_v31_state",{}) or {}).get("style_result",{}).get("candidate_hash"),
                    "qualification_fingerprint":result.get("qualification_fingerprint")})
                if not result["passed"]:
                    raise AppError("QA_BUDGET_EXHAUSTED",stage="chapters",message="真实两章验证未完成，已保存实际失败与恢复信息。")
            if chapters:
                self._state(phase="ready",status="ready_for_author_review",author_confirmed=False,
                            next_action="请在样文与文风页查看试写，做一次整体确认。")
            else:
                self._state(phase="calibration",status="style_verified",author_confirmed=False,
                            next_action="文风对照已完成；真实两章尚未执行，不能宣称产品交付。")
        except AppError as exc:
            self._state(phase="blocked",status="blocked",error=exc.to_dict(),
                        style_checkpoint_path=getattr(exc,"style_checkpoint_path",None))
        except Exception as exc:
            self._state(phase="blocked",status="fail",
                        style_checkpoint_path=getattr(exc,"style_checkpoint_path",None),
                        error={"code":"INTERNAL_ERROR","stage":"acceptance", "user_message":str(exc)[:300]})
