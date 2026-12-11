"""Task handlers: one callable per ``task_type``.

Every handler is pure apart from the LLM port and the progress callback, which
keeps them easy to test and makes the dispatch table explicit.  Handlers report
progress in 0-100 steps so the workbench can render a meaningful bar instead of
jumping from 0 to 100.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

from app.errors import HandlerError
from app.llm import LLMClient

Progress = Callable[[int], None]
Handler = Callable[[Mapping[str, object], LLMClient, Progress], dict[str, object]]


def _require(payload: Mapping[str, object], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise HandlerError("INVALID_INPUT", f"input.{key} must be a non-empty string")
    return value


def invite_draft(payload: Mapping[str, object], llm: LLMClient, progress: Progress) -> dict[str, object]:
    """招商邀请函草稿: draft an invitation for one member company."""
    company = _require(payload, "company")
    instruction = _require(payload, "instruction")
    progress(15)
    answer = llm.complete("invite_draft", {"company": company, "instruction": instruction})
    progress(65)
    body = f"尊敬的{company}：{answer.get('summary', '')}"
    progress(90)
    return {"draft": body, "company": company, "model": answer}


def company_brief(payload: Mapping[str, object], llm: LLMClient, progress: Progress) -> dict[str, object]:
    """企业简报: summarise a member company for the sales workbench."""
    company = _require(payload, "company")
    progress(20)
    answer = llm.complete("company_brief", {"company": company})
    progress(75)
    return {"company": company, "brief": answer.get("summary", ""), "model": answer}


def match_suggest(payload: Mapping[str, object], llm: LLMClient, progress: Progress) -> dict[str, object]:
    """资源匹配建议: propose resource matches between two member companies."""
    source = _require(payload, "company")
    target = _require(payload, "target")
    progress(30)
    answer = llm.complete("match_suggest", {"company": source, "target": target})
    progress(80)
    return {"pair": [source, target], "suggestion": answer.get("summary", ""), "model": answer}


HANDLERS: dict[str, Handler] = {
    "invite_draft": invite_draft,
    "company_brief": company_brief,
    "match_suggest": match_suggest,
}
