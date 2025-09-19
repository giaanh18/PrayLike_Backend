from typing import Optional, List, Tuple
from sqlalchemy.orm import Session
from sqlalchemy import func, desc
from sqlalchemy.exc import IntegrityError
from ycoin.ycoin_models import YCoinTransaction


def safe_award_ycoin(
        db: Session,
        *,
        user_id: str,
        event_type: str,  # 'post' | 'comment' | 'witness'
        source_docid: Optional[str] = None,
        context_docid: Optional[str] = None,
        amount: int = 1,
        meta: Optional[str] = None
) -> bool:
    """
    嘗試發放 Y 幣。若觸發唯一鍵（代表已領過），回傳 False；否則 True。
    不會影響主要功能流程（吞掉唯一鍵衝突）。
    """
    tx = YCoinTransaction(
        user_id=user_id,
        event_type=event_type,
        source_docid=source_docid,
        context_docid=context_docid,
        amount=amount,
        meta=meta
    )
    db.add(tx)
    try:
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False


def safe_award_for_postlike(
        db: Session,
        *,
        post_obj
) -> bool:
    """
    直接吃你現有 models.Post 物件，依 event 做對應入帳。
    - post：user+event+source_docid(docid)
    - comment：user+event+context_docid(parent_docid)（單篇最多 1Y）
    - witness：user+event+source_docid(docid)
    """
    # 你的 Post 欄位（依目前模型猜測）：userid, docid, parent_docid, event
    event = (getattr(post_obj, "event", None) or "post").lower().strip()

    if event == "post":
        return safe_award_ycoin(
            db,
            user_id=post_obj.userid,
            event_type="post",
            source_docid=post_obj.docid
        )
    elif event == "comment":
        return safe_award_ycoin(
            db,
            user_id=post_obj.userid,
            event_type="comment",
            source_docid=getattr(post_obj, "docid", None),  # 留言自己的 docid（可選）
            context_docid=getattr(post_obj, "parent_docid", None),  # 被留言的貼文 docid（用來限制單篇 1Y）
        )
    elif event == "witness":
        return safe_award_ycoin(
            db,
            user_id=post_obj.userid,
            event_type="witness",
            source_docid=post_obj.docid
        )
    else:
        # 未知事件不給獎
        return False


def get_balance(db: Session, user_id: str) -> int:
    total = db.query(func.coalesce(func.sum(YCoinTransaction.amount), 0)) \
        .filter(YCoinTransaction.user_id == user_id).scalar()
    return int(total or 0)


def list_transactions(
        db: Session,
        *,
        user_id: Optional[str] = None,
        event_type: Optional[str] = None,
        page: int = 1,
        limit: int = 20
) -> Tuple[List[YCoinTransaction], int, int]:
    q = db.query(YCoinTransaction)
    if user_id:
        q = q.filter(YCoinTransaction.user_id == user_id)
    if event_type:
        q = q.filter(YCoinTransaction.event_type == event_type)

    total_items = q.count()
    total_pages = (total_items + limit - 1) // limit if total_items > 0 else 1
    rows = q.order_by(desc(YCoinTransaction.created_at)) \
        .offset((page - 1) * limit) \
        .limit(limit).all()
    return rows, total_items, total_pages


def leaderboard(
        db: Session,
        *,
        period: str = "all",  # 'weekly' | 'monthly' | 'all'
        limit: int = 20
):
    from datetime import datetime, timedelta
    now = datetime.now()
    start = None
    if period == "weekly":
        start = now - timedelta(days=7)
    elif period == "monthly":
        start = now - timedelta(days=30)

    q = db.query(
        YCoinTransaction.user_id.label('user_id'),
        func.sum(YCoinTransaction.amount).label('ycoin')
    )
    if start:
        q = q.filter(YCoinTransaction.created_at >= start)

    rows = q.group_by(YCoinTransaction.user_id) \
        .order_by(desc('ycoin')) \
        .limit(limit).all()
    return [{"user_id": r.user_id, "ycoin": int(r.ycoin)} for r in rows]
