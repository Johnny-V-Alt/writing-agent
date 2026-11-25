from __future__ import annotations

import json
import re
from typing import Any, Iterator, Optional

from .config import Settings, get_settings

Messages = list[dict[str, str]]


class LLMError(RuntimeError):
    pass


_client = None
_client_sig: tuple[str, str] | None = None


def _get_client(s: Settings):
    """key 或 base_url 变了就重建，配合 .env 热加载。"""
    global _client, _client_sig
    if not s.api_key or s.api_key.startswith("sk-xxxx"):
        raise LLMError(f"还没配 API key，去 {s.home / '.env'} 填 WAGENT_API_KEY")
    sig = (s.api_key, s.base_url)
    if _client is None or _client_sig != sig:
        from openai import OpenAI

        _client = OpenAI(api_key=s.api_key, base_url=s.base_url, timeout=600.0, max_retries=2)
        _client_sig = sig
    return _client


def _msgs(system: Optional[str], user: str) -> Messages:
    out: Messages = []
    if system:
        out.append({"role": "system", "content": system})
    out.append({"role": "user", "content": user})
    return out


def chat(
    user: str,
    system: Optional[str] = None,
    *,
    model: Optional[str] = None,
    temperature: float = 0.3,
    max_tokens: Optional[int] = None,
    settings: Optional[Settings] = None,
) -> str:
    s = settings or get_settings()
    client = _get_client(s)
    kwargs: dict[str, Any] = {"model": model or s.model, "messages": _msgs(system, user), "temperature": temperature}
    if max_tokens:
        kwargs["max_tokens"] = max_tokens
    try:
        resp = client.chat.completions.create(**kwargs)
    except Exception as e:  # noqa: BLE001 - 网络/额度类错误统一抛给 CLI
        raise LLMError(f"调用大模型失败：{e}") from e
    return (resp.choices[0].message.content or "").strip()


def stream(
    user: str,
    system: Optional[str] = None,
    *,
    model: Optional[str] = None,
    temperature: float = 0.3,
    settings: Optional[Settings] = None,
) -> Iterator[str]:
    s = settings or get_settings()
    client = _get_client(s)
    try:
        resp = client.chat.completions.create(
            model=model or s.model,
            messages=_msgs(system, user),
            temperature=temperature,
            stream=True,
        )
        for event in resp:
            if not event.choices:
                continue
            piece = event.choices[0].delta.content
            if piece:
                yield piece
    except Exception as e:  # noqa: BLE001
        raise LLMError(f"调用大模型失败：{e}") from e


def chat_json(
    user: str,
    system: Optional[str] = None,
    *,
    model: Optional[str] = None,
    temperature: float = 0.2,
    settings: Optional[Settings] = None,
) -> Any:
    """要 JSON 的场景：容忍模型输出 ```json 包裹或前后多余文字。"""
    raw = chat(user, system, model=model, temperature=temperature, settings=settings)
    return parse_json(raw)


def parse_json(raw: str) -> Any:
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        i, j = text.find(opener), text.rfind(closer)
        if i != -1 and j > i:
            try:
                return json.loads(text[i : j + 1])
            except json.JSONDecodeError:
                continue
    raise LLMError(f"模型没有返回可解析的 JSON：{raw[:200]}")


def _use_thinking(s: Settings) -> bool:
    blob = f"{s.base_url} {s.model}".lower()
    return "deepseek" in blob


def _assistant_dict(msg: Any) -> dict[str, Any]:
    """把 SDK message 收成可回传的 dict（含 reasoning_content / tool_calls）。"""
    out: dict[str, Any] = {"role": "assistant", "content": msg.content or ""}
    reasoning = getattr(msg, "reasoning_content", None)
    if reasoning:
        out["reasoning_content"] = reasoning
    tool_calls = getattr(msg, "tool_calls", None)
    if tool_calls:
        out["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.function.name, "arguments": tc.function.arguments or "{}"},
            }
            for tc in tool_calls
        ]
    return out


def agent_chat(
    messages: list[dict[str, Any]],
    *,
    tools: Optional[list[dict[str, Any]]] = None,
    tool_runner: Optional[Any] = None,
    model: Optional[str] = None,
    settings: Optional[Settings] = None,
    max_rounds: int = 6,
    thinking: Optional[bool] = None,
) -> Iterator[dict[str, Any]]:
    """带工具的多轮对话。yield 事件：status / reasoning / delta / done / error。

    tool_runner(name, args_dict) -> str
    """
    s = settings or get_settings()
    client = _get_client(s)
    want_think = _use_thinking(s) if thinking is None else thinking
    msgs: list[dict[str, Any]] = list(messages)
    tools = tools or []

    for _ in range(max_rounds):
        kwargs: dict[str, Any] = {
            "model": model or s.model,
            "messages": msgs,
        }
        if tools:
            kwargs["tools"] = tools
        if want_think:
            kwargs["reasoning_effort"] = "high"
            kwargs["extra_body"] = {"thinking": {"type": "enabled"}}
        else:
            kwargs["temperature"] = 0.6

        try:
            resp = client.chat.completions.create(**kwargs)
        except Exception as e:  # noqa: BLE001
            # 部分本地模型不认 thinking / tools，降级重试一次
            if want_think or tools:
                want_think = False
                try:
                    kwargs.pop("reasoning_effort", None)
                    kwargs.pop("extra_body", None)
                    if "temperature" not in kwargs:
                        kwargs["temperature"] = 0.6
                    resp = client.chat.completions.create(**kwargs)
                except Exception as e2:  # noqa: BLE001
                    yield {"type": "error", "msg": f"调用大模型失败：{e2}"}
                    return
            else:
                yield {"type": "error", "msg": f"调用大模型失败：{e}"}
                return

        msg = resp.choices[0].message
        reasoning = getattr(msg, "reasoning_content", None) or ""
        if reasoning:
            yield {"type": "reasoning", "text": reasoning[:8000]}
        msgs.append(_assistant_dict(msg))

        tool_calls = getattr(msg, "tool_calls", None) or []
        if not tool_calls:
            text = (msg.content or "").strip()
            if text:
                # 分片推送，前端体验接近流式
                step = 48
                for i in range(0, len(text), step):
                    yield {"type": "delta", "text": text[i : i + step]}
            yield {"type": "done"}
            return

        if tool_runner is None:
            yield {"type": "error", "msg": "模型想调用工具，但未配置执行器"}
            return

        for tc in tool_calls:
            name = tc.function.name
            raw_args = tc.function.arguments or "{}"
            try:
                args = json.loads(raw_args) if raw_args.strip() else {}
            except json.JSONDecodeError:
                args = {}
            if not isinstance(args, dict):
                args = {}
            label, detail = _tool_label(name, args)
            yield {"type": "status", "msg": label + ("…" if not label.endswith("…") else "")}
            yield {"type": "tool", "name": name, "label": label, "detail": detail, "args": args}
            try:
                result = str(tool_runner(name, args))
            except Exception as e:  # noqa: BLE001
                result = f"工具执行失败：{e}"
            yield {
                "type": "tool",
                "name": name,
                "label": label,
                "detail": detail,
                "preview": result[:400],
                "done": True,
            }
            msgs.append({"role": "tool", "tool_call_id": tc.id, "content": result[:12000]})

    yield {"type": "error", "msg": "工具调用轮次过多，已停止"}


def _tool_label(name: str, args: dict) -> tuple[str, str]:
    """工具调用的中文展示名 + 关键参数摘要。"""
    q = str(args.get("query") or args.get("skill") or args.get("file") or "").strip()
    if name == "web_search":
        return ("全网搜索", q)
    if name == "check_history":
        return ("核对史实库", q)
    if name == "load_skill":
        return ("载入技能", q)
    if name == "read_skill_file":
        sk = str(args.get("skill") or "").strip()
        f = str(args.get("file") or "").strip()
        return ("读取技能文件", f"/{sk}/{f}".strip("/") if sk or f else "")
    return (f"调用 {name}", q)
