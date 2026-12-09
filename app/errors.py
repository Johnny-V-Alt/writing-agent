"""标准错误：{code, stage, retryable, user_message, diagnostic_ref, resume_token}。"""
from __future__ import annotations

from typing import Any

ERRORS: dict[str, tuple[bool, str]] = {
    "SECRET_MISSING": (False, "请在本机设置 DeepSeek API Key；不要发送到聊天。"),
    "MODEL_AUTH_FAILED": (False, "API 鉴权失败，请检查本机凭据和账号权限。"),
    "MODEL_BALANCE_REQUIRED": (False, "API 账号余额不足，请在服务商控制台处理。"),
    "MODEL_RATE_LIMITED": (True, "API 暂时限流，请稍后继续；不会无限重试。"),
    "MODEL_PROTOCOL_INVALID": (False, "模型接口返回不符合当前协议，未作为成功结果。"),
    "QUALIFICATION_STALE": (False, "核查资格因配置、版本或后端变化失效，请重新验证。"),
    "STYLE_EFFECT_UNPROVEN": (False, "当前文风效果尚未通过证据化评价，未自动确认。"),
    "REVIEW_EVIDENCE_INVALID": (False, "审校结论缺少有效证据，未用于交付。"),
    "SOURCE_PARSE_FAILED": (False, "样文无法解析；原件已保留，但未进入检索索引。"),
    "SOURCE_ENCODING_UNCERTAIN": (False, "样文编码存在不确定性；原件已保留，未进入检索索引。"),
    "STYLE_NOT_CONFIRMED": (False, "文风档案尚未确认，正式写作暂不可用。"),
    "STYLE_NO_MATCH": (False, "没有匹配的文风参考，已降级为使用已确认底色。"),
    "SOURCE_REVOKED": (False, "样文已被撤回，相关文风参考已失效。"),
    "SNAPSHOT_INVALID": (False, "文风快照已失效，请重新确认或重新检索。"),
    "STYLE_MAP_INVALID": (False, "场景文风映射的规则文本与哈希不一致。"),
    "STYLE_RULES_NOT_CONSUMED": (False, "文风规则未真正进入模型请求，已暂停。"),
    "MODEL_UNAVAILABLE": (True, "模型服务不可用；请检查连接或本机运行器。"),
    "MODEL_EMPTY_CONTENT": (True, "模型返回空白内容；不把空白当成功。"),
    "MODEL_OUTPUT_TRUNCATED": (True, "模型输出被截断，未完成的结果不当作成功。"),
    "MODEL_RESOURCE_INTERRUPTED": (True, "模型侧资源中断，返回内容不完整。"),
    "MODEL_CANCELLED": (True, "模型调用被中止，结果不完整。"),
    "MODEL_CONTENT_FILTERED": (False, "模型内容被过滤拦截，未产生可用结果。"),
    "MODEL_TOOL_CALLS_UNEXPECTED": (False, "模型返回了未预期的工具调用；已拒绝，且未执行任何工具。"),
    "MODEL_OOM": (True, "本地模型资源不足；请关闭其他占用显存的程序或换更小的模型。"),
    "MODEL_SCHEMA_INVALID": (False, "模型返回结构不合法，阶段已暂停。"),
    "EVIDENCE_INVALID": (False, "证据不足或无法定位，阶段已暂停。"),
    "VERIFICATION_RECEIPT_INVALID": (False, "核查回执与当前正文或命题不匹配，已返回记忆核查断点。"),
    "INDEX_BINDING_MISMATCH": (False, "文风索引与档案绑定不匹配，未使用该索引。"),
    "CONTEXT_OVERFLOW": (False, "上下文超出模型可用窗口。"),
    "MODEL_CAPABILITY_INSUFFICIENT": (False, "当前模型无法容纳本章所需的核心材料。"),
    "MODEL_ROLE_UNAVAILABLE": (False, "该角色没有可用模型配置；不会回退到其他模型。"),
    "MODEL_QUALIFICATION_REQUIRED": (False, "该模型未通过此角色资格评测，不能正式提交。"),
    "VERSION_STALE": (True, "记忆版本已变化，需复检后重试。"),
    "IDEMPOTENCY_CONFLICT": (False, "同一请求键对应了不同输入；请使用新的请求键。"),
    "CONSENT_REQUIRED": (False, "该调用会向外发送数据，但缺少对应授权。"),
    "EGRESS_DENIED": (False, "本地优先模式禁止该出口。"),
    "QA_BUDGET_EXHAUSTED": (False, "修订预算已用尽且仍有必须修复的问题；已保存待处理稿。"),
    "MEMORY_EVIDENCE_INVALID": (False, "记忆证据无法对应当前正文。"),
    "CRITICAL_UNKNOWN": (False, "抽取后仍有关键未知项，需定向核查后才可提交。"),
    "COMMIT_FAILED": (False, "提交失败；未产生半章正史。"),
    "NOT_FOUND": (False, "请求的对象不存在。"),
    "VALIDATION_ERROR": (False, "请求参数不合法。"),
    "JOB_BUSY": (False, "本书已有写作任务在运行。"),
    "CANCELLED": (False, "任务已取消。"),
}


class AppError(Exception):
    def __init__(
        self,
        code: str,
        stage: str = "",
        message: str | None = None,
        *,
        retryable: bool | None = None,
        diagnostic_ref: str = "",
        resume_token: str = "",
        detail: Any = None,
    ) -> None:
        self.code = code if code in ERRORS else "VALIDATION_ERROR"
        self.stage = stage
        default_retry, default_msg = ERRORS[self.code]
        self.retryable = default_retry if retryable is None else retryable
        self.user_message = message or default_msg
        self.diagnostic_ref = diagnostic_ref
        self.resume_token = resume_token
        self.detail = detail
        super().__init__(self.user_message)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "code": self.code,
            "stage": self.stage,
            "retryable": self.retryable,
            "user_message": self.user_message,
            "diagnostic_ref": self.diagnostic_ref,
            "resume_token": self.resume_token,
        }
        if self.detail is not None:
            out["detail"] = self.detail
        return out
