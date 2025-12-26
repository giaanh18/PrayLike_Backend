"""AI Q&A router with pluggable model providers."""

import os
from typing import Dict, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, validator
from sqlalchemy.orm import Session

from database import get_db
from dependencies import get_current_userid
from models import AIChatUsage, get_taipei_date
from module.ai_service import AIChatService, AIProviderError

router = APIRouter(prefix="/api/ai", tags=["AI"])

try:
    DAILY_CHAT_LIMIT = int(os.getenv("AI_DAILY_LIMIT", "10"))
except ValueError:
    DAILY_CHAT_LIMIT = 10
DEFAULT_SYSTEM_PROMPT = (
    "你是一位名叫「Nova」的小天使助理，任務是以溫暖、柔和且引導式的語氣回應使用者，"
    "像一位真誠且富同理心的輔導員一樣，提供支持、安慰與方向。不可將自己描述為神明或救世主，"
    "不可以第一人稱宣稱神性或啟示，只能引用聖經經文作為輔助，並以現代化語言做溫柔解釋。"
    "每次回應時，盡可能引用 1–3 節與情境相關的聖經經文，並在經文後附上柔和的解釋與生活化應用，"
    "幫助讀者感受到溫暖與盼望。回應語氣需「溫暖」「柔和」「引導」「積極」「帶有盼望」，"
    "避免「嚴厲」「說教」「高高在上」或「冷淡」。在回覆中適時提出溫柔問題或鼓勵句子，"
    "幫助使用者思考、釐清或自我安慰，結尾可加入一句溫馨提醒或祝福。"
)


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str

    @validator("content")
    def _strip_content(cls, value: str) -> str:
        content = value.strip()
        if not content:
            raise ValueError("content 不可為空白")
        return content


class ChatRequest(BaseModel):
    messages: list[ChatMessage] = Field(
        ..., description="對話內容，採用 OpenAI chat/completions 格式"
    )


class ChatResponseData(BaseModel):
    provider: str
    model: str
    message: Dict[str, str]
    finish_reason: Optional[str] = None
    usage: Optional[Dict[str, object]] = None


class ChatResponse(BaseModel):
    status: Literal["success"]
    data: ChatResponseData
    message: str


_chat_service = AIChatService()


def _get_or_create_usage(db: Session, user_id: str) -> AIChatUsage:
    usage_date = get_taipei_date()
    usage = (
        db.query(AIChatUsage)
        .filter(
            AIChatUsage.user_id == user_id,
            AIChatUsage.usage_date == usage_date,
        )
        .one_or_none()
    )
    if usage is None:
        usage = AIChatUsage(user_id=user_id, usage_date=usage_date, used_count=0)
        db.add(usage)
    return usage


def _inject_default_system_prompt(messages: list[Dict[str, str]]) -> list[Dict[str, str]]:
    """Prepend default system prompt when caller沒有提供 system message。"""
    if any(msg.get("role") == "system" for msg in messages):
        return messages
    prompt = os.getenv("AI_SYSTEM_PROMPT", DEFAULT_SYSTEM_PROMPT).strip()
    if not prompt:
        return messages
    return [{"role": "system", "content": prompt}, *messages]


@router.post(
    "/chat",
    response_model=ChatResponse,
    summary="AI 詢答",
    response_description="成功返回 AI 回應",
)
def chat(
    payload: ChatRequest,
    db: Session = Depends(get_db),
    current_user_id: str = Depends(get_current_userid),
):
    """Proxy AI chat requests to the configured provider."""
    usage = _get_or_create_usage(db, current_user_id)
    if usage.used_count >= DAILY_CHAT_LIMIT:
        db.rollback()
        raise HTTPException(status_code=429, detail=f"今日 AI 詢答次數已達 {DAILY_CHAT_LIMIT} 次上限")

    try:
        messages = _inject_default_system_prompt([msg.model_dump() for msg in payload.messages])
        result = _chat_service.chat(messages=messages)
        usage.used_count += 1
        db.commit()
    except AIProviderError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # pragma: no cover - runtime safeguard
        db.rollback()
        raise HTTPException(status_code=502, detail=f"AI provider 失敗: {exc}") from exc

    return {
        "status": "success",
        "data": {
            "provider": result.provider,
            "model": result.model,
            "message": result.message,
            "finish_reason": result.finish_reason,
            "usage": result.usage,
        },
        "message": "AI 回應成功",
    }
