from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional
from database import get_db
from ycoin.ycoin_service import get_balance, list_transactions, leaderboard
from ycoin.ycoin_models import YCoinTransaction

router = APIRouter(prefix="/api/ycoin", tags=["ycoin"])


class BalanceResponse(BaseModel):
    user_id: str
    balance: int


@router.get("/balance", response_model=BalanceResponse)
def get_user_balance(user_id: str = Query(...), db: Session = Depends(get_db)):
    try:
        bal = get_balance(db, user_id)
        return {"user_id": user_id, "balance": bal}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"查詢餘額失敗: {e}")


class TxItem(BaseModel):
    id: int
    user_id: str
    amount: int
    event_type: str
    source_docid: Optional[str] = None
    context_docid: Optional[str] = None
    created_at: Optional[str] = None
    meta: Optional[str] = None


class TxListResponse(BaseModel):
    items: list[TxItem]
    pageinfo: dict


@router.get("/transactions", response_model=TxListResponse)
def get_transactions(
        user_id: Optional[str] = None,
        event_type: Optional[str] = Query(None, regex="^(post|comment|witness)$"),
        page: int = Query(1, ge=1),
        limit: int = Query(20, ge=1, le=100),
        db: Session = Depends(get_db)
):
    items, total_items, total_pages = list_transactions(
        db, user_id=user_id, event_type=event_type, page=page, limit=limit
    )
    return {
        "items": [i.to_dict() for i in items],
        "pageinfo": {
            "current_page": page,
            "total_pages": total_pages,
            "total_items": total_items,
            "per_page": limit,
            "has_next": page < total_pages,
            "has_prev": page > 1
        }
    }
