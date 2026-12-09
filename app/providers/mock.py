"""离线模拟 Provider：仅用于工程测试与流程演示，绝不冒充真实模型效果。

所有输出由固定模板与输入素材拼装，运行结果可复现；UI 与能力接口均标记 execution_location=local、
provider_id=mock，并在界面提示“模拟模式”。
"""
from __future__ import annotations

import json
import time
from typing import Any

from ..errors import AppError
from ..util import count_han, json_dumps, now_iso, sha256_text
from .base import GenerateRequest, GenerateResult, capabilities

PROVIDER_ID = "mock"
ADAPTER_VERSION = "mock.v1"
REVISE_ONCE_MARKER = "修订标记"

SCENE_TEMPLATES = [
    "风从走廊尽头灌进来，带着一点潮气。{name}停在门口，先听了一会儿里面的动静。",
    "楼下的声音断断续续。{name}没有急着开口，把手里的东西换到另一只手上。",
    "灯光落在桌沿，影子被拉得很长。{name}坐下来，视线越过对面的人，落在墙上的钟。",
    "外面开始下雨，雨点敲在窗框上。{name}起身，绕过桌角，往门口走了两步又停住。",
    "{name}把话咽回去，只点了一下头。对面的人似乎松了口气，却也没有再多说。",
    "走廊里有人经过，脚步声由远及近，又慢慢消失。{name}等那声音彻底没了才动。",
    "桌上的杯子还温着。{name}看了它一眼，没有碰，转而去看窗外。",
    "门关上的那一刻，{name}才把肩膀放松下来。房间里只剩下钟摆的声音。",
]

DIALOGUE_TEMPLATES = [
    "“你确定要走这一步？”对方压低声音。",
    "“现在还不是说这个的时候。”{name}回答得很短。",
    "“我只问一次。”对方看着他，“你信不信我？”",
    "“先做事。”{name}把东西推过去，“别的以后再说。”",
]


def _modes(config: dict[str, Any]) -> str:
    return str(config.get("mock_mode") or "normal")


class MockProvider:
    provider_id = PROVIDER_ID

    def __init__(self, config: dict[str, Any], gate: Any) -> None:
        self.config = config
        self.gate = gate

    def capabilities(self) -> dict[str, Any]:
        return capabilities(
            provider_id=PROVIDER_ID,
            adapter_version=ADAPTER_VERSION,
            endpoint_identity="in-process://mock",
            execution_location="local",
            model_id="mock-deterministic",
            model_digest="sha256:mock",
            tokenizer_id="mock-estimated",
            declared_context_tokens=8192,
            tested_context_tokens=8192,
            max_output_tokens=4096,
            supports_schema=True,
            schema_subset=["type", "object", "array", "required"],
            supports_json=True,
            supports_streaming=False,
            supports_cancel=True,
            supports_seed=True,
            thinking_output_behavior="none",
            health="ready",
            observed_runtime=f"mock {now_iso()}",
        )

    def generate(self, req: GenerateRequest) -> GenerateResult:
        started = time.time()
        mode = _modes(self.config)
        self.gate.check(
            provider_id=PROVIDER_ID,
            model_id="mock-deterministic",
            endpoint="in-process://mock",
            execution_location="local",
            stage=req.stage,
            data_categories=req.data_categories,
            allow_raw_excerpt=bool(req.allow_raw_excerpt or req.payload.get("style_references")),
            payload_text=json_dumps(req.payload),
            scope={"book_id": req.book_id, "request_id": req.request_id},
        )
        result = self._dispatch(req, mode)
        result.elapsed_ms = int((time.time() - started) * 1000)
        result.provider_id = PROVIDER_ID
        result.model_id = "mock-deterministic"
        result.model_digest = "sha256:mock"
        result.fingerprint = f"mock.v1:{req.stage}"
        return result

    def _dispatch(self, req: GenerateRequest, mode: str) -> GenerateResult:
        if mode == "timeout":
            raise AppError("MODEL_UNAVAILABLE", stage=req.stage, message="模拟服务超时（测试注入）")
        handler = getattr(self, f"_stage_{req.stage}", None)
        if handler is None:
            return GenerateResult(text="", parsed={}, finish_reason="error", error=f"unsupported stage {req.stage}")
        parsed, text = handler(req)
        if mode == "invalid_json" and req.response_mode == "json":
            return GenerateResult(
                text="{broken json",
                parsed=None,
                finish_reason="stop",
                schema_valid=False,
                error="MODEL_SCHEMA_INVALID",
            )
        if mode == "truncate" and req.stage == "draft":
            cut = parsed["body"][: max(20, len(parsed["body"]) // 2)]
            return GenerateResult(text=json_dumps({**parsed, "body": cut}), parsed={**parsed, "body": cut},
                                  finish_reason="length", schema_valid=True)
        if req.response_mode == "json":
            return GenerateResult(
                text=json_dumps(parsed), parsed=parsed, finish_reason="stop", schema_valid=True,
                usage={"input_tokens": 0, "output_tokens": 0},
            )
        return GenerateResult(text=text, parsed=None, finish_reason="stop", schema_valid=True)

    # --- 阶段实现 ---
    def _stage_brief(self, req: GenerateRequest) -> tuple[dict, str]:
        payload = req.payload
        user_text = payload.get("user_text", "")
        clauses = [c.strip(" 。！？；;\n") for c in _split_clauses(user_text)]
        must: list[dict[str, Any]] = []
        must_not: list[dict[str, Any]] = []
        pending: list[dict[str, Any]] = []
        for idx, clause in enumerate(clauses):
            if not clause:
                continue
            if any(k in clause for k in ("别", "不要", "禁止", "不能", "不许", "先不")):
                must_not.append(
                    {"constraint_id": f"c-{idx + 1}", "description": clause,
                     "user_evidence": {"text": clause, "start": 0, "end": len(clause)}}
                )
            elif any(k in clause for k in ("随后", "下次", "以后", "下一章", "之后再说")):
                pending.append(
                    {"constraint_id": f"c-{idx + 1}", "description": clause,
                     "user_evidence": {"text": clause, "start": 0, "end": len(clause)}}
                )
            else:
                must.append(
                    {"constraint_id": f"c-{idx + 1}", "description": clause,
                     "user_evidence": {"text": clause, "start": 0, "end": len(clause)}}
                )
        out = {
            "must_happen": must,
            "must_not_happen": must_not,
            "pending_user_beats": pending,
            "autonomous_scope": ["日常动作", "对白", "章内小冲突"],
            "authorizations": payload.get("authorizations", []),
            "minor_assumptions": [],
            "must_ask": [],
        }
        return out, ""

    def _stage_plan(self, req: GenerateRequest) -> tuple[dict, str]:
        brief = req.payload.get("brief", {})
        must = brief.get("must_happen", []) or [{"description": "推进本章主线"}]
        pov = req.payload.get("settings", {}).get("pov_policy", "third_limited")
        scene_count = min(4, max(2, len(must)))
        scenes = []
        for i in range(scene_count):
            item = must[i % len(must)]
            scenes.append(
                {
                    "scene_id": f"sc-{i + 1:02d}",
                    "functions": ["dialogue", "action"] if i == 0 else ["action", "inner"],
                    "pov": pov,
                    "tone": ["克制", "紧张"] if i % 2 == 0 else ["沉静"],
                    "target": item.get("description", ""),
                    "obstacle": "对方不肯直接交底",
                    "change": "获得部分信息，但代价是暴露了意图" if i == 0 else "行动受阻后换了做法",
                    "info_boundary": "主角只知道本章亲眼所见与被告知的内容",
                    "scene_summary": f"场景{i + 1}：围绕“{item.get('description', '')}”的推进",
                }
            )
        plan = {
            "scenes": scenes,
            "must_preserve_unknowns": brief.get("must_not_happen", []),
            "chapter_ending": "停在一个尚未完成的动作上，承接本章因果",
            "style_queries": [
                {
                    "scene_id": s["scene_id"],
                    "functions": s["functions"],
                    "pov": s["pov"],
                    "tone": s["tone"],
                    "register": "日常口语",
                    "genre_hint": req.payload.get("settings", {}).get("genre", ["unknown"])[0]
                    if req.payload.get("settings", {}).get("genre") else "unknown",
                    "expression_need": "用可见动作承接短对白，不越界解释他人内心",
                }
                for s in scenes
            ],
        }
        return plan, ""

    def _stage_draft(self, req: GenerateRequest) -> tuple[dict, str]:
        brief = req.payload.get("brief", {})
        if req.payload.get("scene_only") and req.payload.get("scene_target"):
            body, title = self._draft_body(req, [req.payload["scene_target"]])
        else:
            body, title = self._draft_body(req, [m.get("description", "") for m in brief.get("must_happen", [])])
        forbidden = [c.get("description", "") for c in brief.get("must_not_happen", [])]
        for phrase in forbidden:
            body = body.replace(phrase, "")
        target = int(req.payload.get("target_chars", 2500))
        min_chars = int(req.payload.get("soft_min_chars", 2000))
        body = _pad_to(body, max(min_chars, int(target * 0.85)), req.payload.get("character_name", "他"))
        counts = {"char_count": len([c for c in body if not c.isspace()]), "han": count_han(body)}
        return {"title": title, "body": body, "counts": counts}, f"{title}\n\n{body}"

    def _draft_body(self, req: GenerateRequest, must_items: list[str]) -> tuple[str, str]:
        name = req.payload.get("character_name") or "他"
        genre = (req.payload.get("settings", {}).get("genre") or ["现代"])[0]
        idx = int(sha256_text(req.payload.get("request_id", "r"))[:4], 16)
        paragraphs: list[str] = []
        title = f"第{req.payload.get('chapter_no', 1)}章 "
        if must_items:
            title += must_items[0][:10]
        else:
            title += "夜里的门"
        for i, item in enumerate(must_items[:4]):
            scene = SCENE_TEMPLATES[(idx + i) % len(SCENE_TEMPLATES)].format(name=name)
            paragraphs.append(scene)
            if i == 0:
                paragraphs.append(DIALOGUE_TEMPLATES[(idx + i) % len(DIALOGUE_TEMPLATES)].format(name=name))
            detail = item.strip().rstrip("。")
            paragraphs.append(f"{detail}。{name}没有把这件事说给别人听，只在心里记了一笔。")
        paragraphs.append(SCENE_TEMPLATES[(idx + 3) % len(SCENE_TEMPLATES)].format(name=name))
        paragraphs.append("这一章到这里停住。下一步要做什么，他还没想清楚。")
        return "\n\n".join(paragraphs), title

    def _stage_check(self, req: GenerateRequest) -> tuple[dict, str]:
        body = req.payload.get("body", "")
        brief = req.payload.get("brief", {})
        findings = []
        idx = 0
        for item in brief.get("must_happen", []):
            desc = item.get("description", "")
            key = _key_phrase(desc)
            if key and key not in body:
                idx += 1
                findings.append(
                    {
                        "finding_id": f"f-{idx:02d}",
                        "checker": "model",
                        "category": "direction",
                        "severity": "hard",
                        "status": "open",
                        "evidence": [],
                        "constraint_or_memory_ids": [item.get("constraint_id", "")],
                        "explanation": f"未见硬剧情“{desc}”的落地证据",
                        "suggested_minimal_fix": f"补写一段自然承接，落实“{desc}”",
                        "resolution_evidence": [],
                    }
                )
        for item in brief.get("must_not_happen", []):
            phrase = _key_phrase(item.get("description", ""))
            if phrase and phrase in body:
                idx += 1
                start = body.find(phrase)
                findings.append(
                    {
                        "finding_id": f"f-{idx:02d}",
                        "checker": "model",
                        "category": "authorization",
                        "severity": "hard",
                        "status": "open",
                        "evidence": [{"text": phrase, "start": start, "end": start + len(phrase)}],
                        "constraint_or_memory_ids": [item.get("constraint_id", "")],
                        "explanation": "触及用户明确禁止的内容",
                        "suggested_minimal_fix": "改写该段，去除被禁止的行为",
                        "resolution_evidence": [],
                    }
                )
        dimensions = {
            "direction": "fail" if any(f["category"] == "direction" for f in findings) else "pass",
            "continuity": "pass",
            "authorization": "fail" if any(f["category"] == "authorization" for f in findings) else "pass",
            "character": "pass",
            "style_pov": "pass",
            "style_rhythm": "pass",
            "style_dialogue": "pass",
            "style_inner": "pass",
            "style_rhetoric": "pass",
            "progress": "pass",
            "ending": "pass",
            "format": "pass",
            "length": "pass",
            "reuse": "pass",
        }
        out = {"findings": findings, "dimensions": dimensions}
        return out, ""

    def _stage_revise(self, req: GenerateRequest) -> tuple[dict, str]:
        body = req.payload.get("body", "")
        issues = req.payload.get("issues", [])
        name = req.payload.get("character_name") or "他"
        changes: list[str] = []
        for issue in issues:
            if issue.get("category") == "direction":
                fix = issue.get("suggested_minimal_fix", "")
                target = (issue.get("constraint_or_memory_ids") or [""])[0]
                desc = req.payload.get("constraint_texts", {}).get(target, "")
                if desc:
                    body = body.rstrip() + "\n\n" + f"{desc}。他做完这件事，站在原地缓了一会儿。" + "\n"
                    changes.append(f"落实硬剧情 {target}")
            if issue.get("category") == "authorization":
                evidence = issue.get("evidence") or []
                if evidence:
                    phrase = evidence[0].get("text", "")
                    body = body.replace(phrase, "他没有继续这个话题")
                    changes.append(f"去除禁止内容 {issue.get('finding_id')}")
        if not changes and body:
            closers = [
                f"{name}停下来，重新确认了一遍刚才的决定。",
                f"{name}站在原地，把呼吸放慢，等心跳恢复。",
                f"{name}没有再看门口，转身把桌上的灯调暗。",
            ]
            sentence = closers[len(body) % len(closers)]
            if sentence in body:
                sentence = closers[(len(body) + 1) % len(closers)]
            body = body.rstrip() + "\n\n" + sentence + "\n"
            changes.append("补充收束")
        if _modes(self.config) == "revise_once" and REVISE_ONCE_MARKER not in body:
            body = body.rstrip() + "\n\n" + REVISE_ONCE_MARKER + "。\n"
            changes.append("补齐章末收束")
        return {"body": body, "changed_issue_ids": [i.get("finding_id") for i in issues], "changes": changes}, body

    def _stage_extract(self, req: GenerateRequest) -> tuple[dict, str]:
        body = req.payload.get("body", "")
        chapter_no = int(req.payload.get("chapter_no", 1))
        brief = req.payload.get("brief", {})
        ops: list[dict[str, Any]] = []
        n = 0
        for item in brief.get("must_happen", []):
            desc = item.get("description", "")
            key = _key_phrase(desc)
            pos = body.find(key) if key else -1
            if pos < 0:
                continue
            n += 1
            # 事件描述必须能在正文中找到，便于语义核查（不是凭空概括）
            sent_start = body.rfind("。", 0, pos) + 1
            sent_end = body.find("。", pos)
            sent_end = len(body) if sent_end < 0 else sent_end + 1
            grounded = body[sent_start:sent_end].strip()
            ops.append(
                {
                    "op": "add",
                    "entity_type": "story_event",
                    "target_id": f"ev-{chapter_no}-{n}",
                    "before_version": None,
                    "after": {
                        "description": grounded or desc,
                        "chapter_no": chapter_no,
                        "actors": req.payload.get("participants", []),
                        "narrative_order": n,
                    },
                    "epistemic": "objective",
                    "effective_at": {"chapter_no": chapter_no, "scene_order": n},
                    "evidence": [{"text": key, "start": pos, "end": pos + len(key)}],
                    "validation": "proposed",
                }
            )
        if not ops:
            first_sentence = body.strip().split("。")[0]
            summary = body.strip()[:60] if len(first_sentence) > 60 else (first_sentence + "。").strip()
            pos = body.find(summary)
            ops.append(
                {
                    "op": "add",
                    "entity_type": "recent_summary",
                    "target_id": f"sum-{chapter_no}",
                    "before_version": None,
                    "after": {"summary": summary},
                    "epistemic": "objective",
                    "effective_at": {"chapter_no": chapter_no, "scene_order": 0},
                    "evidence": [{"text": summary, "start": max(pos, 0),
                                  "end": max(pos, 0) + len(summary)}],
                    "validation": "proposed",
                }
            )
        out = {
            "operations": ops,
            "critical_unknowns": [],
            "continuity_note": {
                "new_facts": [m.get("description", "") for m in brief.get("must_happen", [])][:3],
                "state_changes": [],
                "open_threads": [],
            },
        }
        if req.payload.get("critical_unknowns_to_resolve"):
            # 模拟服务不伪造解决结果：没有新证据就一律 remaining
            out["critical_unknown_resolutions"] = [
                {"unknown_id": str(u.get("unknown_id") if isinstance(u, dict) else u), "status": "remaining",
                 "evidence": [], "reason": "模拟服务未获得新的正文证据"}
                for u in req.payload["critical_unknowns_to_resolve"] if isinstance(u, (dict, str))]
        return out, ""

    def _stage_plot_verify(self, req: GenerateRequest) -> tuple[dict, str]:
        from ..story.verification import locate_quote
        body = str(req.payload.get('body') or '')
        candidates = {str(c.get("constraint_id")): c
                      for c in req.payload.get("candidates", []) if isinstance(c, dict)}
        out: list[dict[str, Any]] = []
        for item in req.payload.get("constraints", []):
            if not isinstance(item, dict):
                continue
            cand = candidates.get(str(item.get("constraint_id")), {})
            status = cand.get("program_status") or "unknown"
            evidence = []
            for ev in cand.get('program_evidence') or []:
                if not isinstance(ev, dict):continue
                quote = str(ev.get('text') or '')
                if not locate_quote(body, quote):
                    start,end=ev.get('start'),ev.get('end')
                    if type(start) is int and type(end) is int and 0<=start<end<=len(body):
                        # A one-character program candidate is not a unique model quotation.
                        # Expand only inside this explicit engineering simulation.
                        quote=body[max(0,start-60):min(len(body),end+60)]
                        if not locate_quote(body,quote):quote=body
                if locate_quote(body,quote):evidence.append({'text':quote})
            absence_stub = item.get('kind') == 'must_not_happen' and status == 'met'
            if status in ("met", "unmet") and not evidence and not absence_stub:
                status = "unknown"
            out.append({"constraint_id": item.get("constraint_id"), "status": status,
                        "evidence": evidence, "explanation": cand.get("program_reason") or
                        ("工程模拟的全文缺席结果，不构成真实语义判断" if absence_stub else "")})
        return {"constraints": out}, ""

    def _stage_impact_verify(self, req: GenerateRequest) -> tuple[dict, str]:
        out = []
        for item in req.payload.get("candidates", []):
            if not isinstance(item, dict):
                continue
            status = item.get("program_status") or "unknown"
            evidence = [{"text": e.get("text")} for e in (item.get("evidence") or [])
                        if isinstance(e, dict) and e.get("text")]
            if status in ("denied", "authorized") and not evidence:
                status = "unknown"
            out.append({"event_id": item.get("event_id"), "status": status,
                        "evidence": evidence, "explanation": item.get("description") or ""})
        return {"events": out}, ""

    def _stage_quality_review(self, req: GenerateRequest) -> tuple[dict, str]:
        dims = {k: "pass" for k in ("continuity", "character", "style_pov", "style_rhythm",
                                    "style_dialogue", "style_inner", "style_rhetoric", "progress",
                                    "ending", "format", "length", "reuse")}
        findings = []
        if _modes(self.config) == "revise_once":
            body = str(req.payload.get("body") or "")
            if REVISE_ONCE_MARKER not in body:
                pos = body.find("这一章到这里停住")
                start = pos if pos >= 0 else 0
                findings.append({
                    "finding_id": "qf-1", "category": "ending", "severity": "major",
                    "status": "open", "evidence": [{"text": body[start:start + 8] if body else "全章"}],
                    "explanation": "章末收束不完整，需要补一个落点",
                    "suggested_minimal_fix": "补齐章末收束",
                })
        for f in req.payload.get("program_findings", []):
            if not isinstance(f, dict) or f.get("category") not in dims:
                continue
            findings.append({
                "finding_id": f.get("finding_id"),
                "category": f.get("category"),
                "severity": f.get("severity") if f.get("severity") in ("hard", "major", "minor") else "minor",
                "status": "open" if f.get("severity") in ("hard", "major") else "unknown",
                "evidence": [{"text": e.get("text")} for e in (f.get("evidence") or [])
                             if isinstance(e, dict) and e.get("text")],
                "explanation": f.get("explanation") or "",
                "suggested_minimal_fix": f.get("suggested_minimal_fix") or "",
            })
        for f in findings:
            if f["category"] in dims and f["severity"] == "hard":
                dims[f["category"]] = "fail"
        return {"dimensions": dims, "findings": findings}, ""

    def _stage_memory_verify(self, req: GenerateRequest) -> tuple[dict, str]:
        body = req.payload.get("body", "")
        candidates = {str(c.get("claim_id")): c for c in req.payload.get("candidates", [])
                      if isinstance(c, dict)}
        out = []
        for claim in req.payload.get("claims", []):
            if not isinstance(claim, dict):
                continue
            cand = candidates.get(str(claim.get("claim_id")), {})
            status = "supported" if cand.get("candidate_status") == "supported" else "unknown"
            reason = cand.get("candidate_reason") or ""
            evidence: list[dict[str, Any]] = []
            if status == "supported":
                for ev in cand.get("candidate_evidence") or []:
                    if isinstance(ev, dict) and ev.get("text"):
                        evidence.append({"text": ev["text"]})
                text = str(claim.get("value") or "")
                if not evidence and text:
                    pos = body.find(text)
                    if pos >= 0:
                        evidence.append({"text": text})
                if not evidence:
                    status, reason = "unknown", "模拟服务无法定位支持引文"
            out.append({"claim_id": claim.get("claim_id"), "status": status,
                        "evidence": evidence, "reason": reason})
        return {"claims": out}, ""

    def _stage_style_profile(self, req: GenerateRequest) -> tuple[dict, str]:
        stats = req.payload.get("stats", {})
        pov = stats.get("pov", "third_limited")
        median = float(stats.get("median_sentence_chars", 32) or 32)
        dialogue_ratio = float(stats.get("dialogue_char_ratio", 0.3) or 0.3)
        style_count = int(stats.get("source_count", 1) or 1)
        quality = "multi_source" if style_count >= 2 else "single_source"
        rules = [
            {
                "rule_id": "r-pov", "dimension": "pov",
                "instruction": "叙述保持第三人称限知，只呈现视角人物能看到、听到和推断出的内容",
                "applies_when": "全章", "allowed_variation": "视角人物在场时允许贴近的心理反应",
                "confidence": 0.75, "evidence": [], "counterevidence": [],
                "evidence_status": "supported" if style_count >= 2 else "single_source",
                "origin": "sample_inference",
            },
            {
                "rule_id": "r-rhythm", "dimension": "rhythm",
                "instruction": f"句段节奏以短句推进为主，中位句长约{int(median)}字；解释性长段只在场景转换处出现",
                "applies_when": "动作与对白", "allowed_variation": "情绪高点允许一到两个长句",
                "confidence": 0.6, "evidence": [], "counterevidence": [],
                "evidence_status": quality,
                "origin": "sample_inference",
            },
            {
                "rule_id": "r-dialogue", "dimension": "dialogue",
                "instruction": "对白短促，台词之间用可见动作或停顿承接，不逐句解释言外之意",
                "applies_when": "有人物交谈的场景", "allowed_variation": "信息交代场景可略长",
                "confidence": 0.7, "evidence": [], "counterevidence": [],
                "evidence_status": quality,
                "origin": "sample_inference",
            },
            {
                "rule_id": "r-inner", "dimension": "inner",
                "instruction": "心理以当下的动作和短促内心反应呈现，避免段末总结情绪原因",
                "applies_when": "视角人物独处或受压时", "allowed_variation": "关键决断处允许完整的一段心理",
                "confidence": 0.65, "evidence": [], "counterevidence": [],
                "evidence_status": quality,
                "origin": "sample_inference",
            },
            {
                "rule_id": "r-rhetoric", "dimension": "rhetoric",
                "instruction": f"修辞密度克制，对话占比约{int(dialogue_ratio * 100)}%；不用成串比喻替代动作",
                "applies_when": "全章", "allowed_variation": "环境描写可少量增加",
                "confidence": 0.55, "evidence": [], "counterevidence": [],
                "evidence_status": quality,
                "origin": "sample_inference",
            },
            {
                "rule_id": "r-avoid", "dimension": "avoid",
                "instruction": "避免“不由得”“仿佛整个世界”等模板套话，避免重复解释已经明白的信息",
                "applies_when": "全章", "allowed_variation": "角色口头禅除外",
                "confidence": 0.6, "evidence": [], "counterevidence": [],
                "evidence_status": quality,
                "origin": "sample_inference",
            },
        ]
        substyles = [
            {
                "substyle_id": "sub-dialogue", "label": "对白与动作承接",
                "applicability": {"functions": ["dialogue", "action"], "pov": [pov], "tones": ["克制"],
                                  "genres": [stats.get("genre", "unknown")], "author_period": None},
                "rules": rules[:3], "incompatible_substyle_ids": [], "source_revision_ids": stats.get("source_ids", []),
            }
        ]
        out = {"core_rules": rules, "substyles": substyles, "evidence_quality": quality}
        return out, ""

    def _stage_corpus_analyze(self, req: GenerateRequest) -> tuple[dict, str]:
        out = []
        for source in req.payload.get("sources", []) or []:
            samples = source.get("samples") or []
            text = "".join(str(s.get("text") or "") for s in samples)
            evidence = []
            pov = "unknown"
            if text:
                quote = text[:12]
                if any(s.get("text", "").find(quote) >= 0 for s in samples):
                    evidence = [{"text": quote}]
                    # mock 依据明确的叙述起点，不做代词统计；真实判定由模型给出
                    pov = "first" if text.startswith(("我", "我们")) else "third_limited"
            out.append({"source_revision_id": source.get("source_revision_id"),
                        "pov": pov, "evidence": evidence,
                        "genre": "unknown", "notes": "mock corpus analyze"})
        return {"sources": out, "limitations": []}, ""

    def _stage_trial(self, req: GenerateRequest) -> tuple[dict, str]:
        direction = req.payload.get("direction", "现代悬疑")
        name = req.payload.get("character_name") or "他"
        body, _ = self._draft_body(req, ["在雨夜里等一个迟到的人"])
        body = _pad_to(body, 520, name)
        summary = [
            "叙述距离贴近视角人物，只写其可见可闻",
            "对白短，靠动作承接",
            "心理不总结原因",
            "句段以短句为主",
            "修辞克制，不堆比喻",
            f"整体贴合{direction}的阅读节奏",
        ]
        return {"trial_text": body[:820], "summary": summary}, body[:820]


def _split_clauses(text: str) -> list[str]:
    import re

    parts = re.split(r"[，。！？；\n]+", text)
    return [p.strip() for p in parts if p.strip()]


def _key_phrase(text: str) -> str:
    cleaned = text.replace("这章", "").replace("本章", "").strip("，。； ")
    return cleaned[:24]


FILLER_TEMPLATES = [
    "{name}把桌上的东西一件件收进抽屉，动作不快，也没有发出多余的声音。",
    "窗外的车灯扫过墙面，停了一瞬，又滑走了。{name}没有起身去看。",
    "{name}想起白天听到的那句话，前后对了两遍，还是觉得少了一环。",
    "走廊尽头传来关门声。{name}数着脚步声，直到确认只有一个人。",
    "{name}把手套摘下来，叠好，放在膝盖上，像是在等一个确定的时刻。",
    "杯子里的水凉了。{name}端起来喝了一口，又放下。",
    "{name}没有立刻回答，先看了一眼对方的鞋，再把视线移回脸上。",
    "楼下的收音机在放一首旧歌，声音断断续续。{name}听了两句就不再听了。",
    "{name}沿着墙根走，路灯把影子压得很短。",
    "有人在楼梯口咳嗽了一声。{name}停住，等那声音过去才继续。",
    "{name}把纸摊开，用手指按住一角，风才没有把它掀起来。",
    "钟摆的声音比刚才清楚。{name}意识到房间里只剩他们两个人。",
    "{name}没有追问，只把对方刚才的话在心里重复了一遍。",
    "雨小了一些，檐下还在滴水。{name}站在门口，没有撑伞。",
    "{name}把手插进口袋，摸到那串钥匙，确认它还在。",
    "对面的人先移开了视线。{name}记下这个细节，没有点破。",
    "{name}走到窗边，往下看了一会儿，街上没有人。",
    "灯忽然闪了一下。{name}抬头，等它稳定下来。",
    "{name}回到座位，把刚才写的几行字划掉，只留下最短的一句。",
    "门外的脚步停了。{name}没有动，连呼吸都放轻了。",
    "{name}看了一眼时间，还早，但已经不打算再等。",
    "{name}把外套搭在椅背上，坐直，等对方先开口。",
]


def _pad_to(body: str, target: int, name: str) -> str:
    seen = {p.strip() for p in body.split("\n\n") if p.strip()}
    i = 0
    guard = 0
    while len([c for c in body if not c.isspace()]) < target and guard < 48:
        if i < len(FILLER_TEMPLATES):
            para = FILLER_TEMPLATES[i].format(name=name)
        else:
            para = f"{name}又把刚才的经过从头想了一遍，这是第{i - len(FILLER_TEMPLATES) + 1}次。"
        if para.strip() not in seen:
            body = body.rstrip() + "\n\n" + para
            seen.add(para.strip())
        i += 1
        guard += 1
    return body.strip() + "\n"
