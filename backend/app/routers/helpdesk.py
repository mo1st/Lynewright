"""The help topics for the dashboard: the same files assistants read with help.get."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from app.security import require_user
from app.services.helpdesk import MISSING_MESSAGE, card, load_topics


router = APIRouter(prefix="/api/help", tags=["help"], dependencies=[Depends(require_user)])


@router.get("")
def list_topics() -> dict:
    topics = load_topics()
    return {"topics": [card(item) for item in topics], "message": "" if topics else MISSING_MESSAGE}


@router.get("/{topic_id}")
def read_topic(topic_id: str) -> dict:
    topics = load_topics()
    for item in topics:
        if item["id"] == topic_id:
            return {**card(item), "body": item["body"]}
    raise HTTPException(status_code=404, detail="This help page does not exist." if topics else MISSING_MESSAGE)
