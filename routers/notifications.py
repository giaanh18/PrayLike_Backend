from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from database import get_db
from dependencies import get_current_userid
from models import Notification, utc_now

router = APIRouter(prefix="/api", tags=["Notifications"])


class NotificationItem(BaseModel):
    id: int
    recipient_user_id: str
    actor_user_id: str
    post_docid: str
    notification_type: str
    reason: Optional[str]
    is_read: bool
    created_at: Optional[str]
    read_at: Optional[str]


class NotificationListData(BaseModel):
    notifications: List[NotificationItem]
    total: int
    unread_count: int


class NotificationListResponse(BaseModel):
    status: Literal["success"]
    data: NotificationListData
    message: str


class NotificationResponse(BaseModel):
    status: Literal["success"]
    data: NotificationItem
    message: str


@router.get(
    "/notifications",
    response_model=NotificationListResponse,
    summary="取得通知列表",
    response_description="回傳通知清單與未讀數"
)
def list_notifications(
    limit: int = Query(20, ge=1, le=100, description="每頁筆數"),
    offset: int = Query(0, ge=0, description="偏移量"),
    unread_only: bool = Query(False, description="僅列出未讀通知"),
    db: Session = Depends(get_db),
    current_user_id: str = Depends(get_current_userid)
):
    base_query = db.query(Notification).filter(
        Notification.recipient_user_id == current_user_id
    )
    unread_count = base_query.filter(Notification.is_read.is_(False)).count()

    query = base_query
    if unread_only:
        query = query.filter(Notification.is_read.is_(False))

    total_items = query.count()
    notifications = query.order_by(Notification.created_at.desc()).offset(offset).limit(limit).all()

    return {
        "status": "success",
        "data": {
            "notifications": [item.to_dict() for item in notifications],
            "total": total_items,
            "unread_count": unread_count
        },
        "message": "取得通知列表"
    }


@router.post(
    "/notifications/{notification_id}/read",
    response_model=NotificationResponse,
    summary="標記通知為已讀",
    response_description="回傳更新後的通知"
)
def mark_notification_read(
    notification_id: int,
    db: Session = Depends(get_db),
    current_user_id: str = Depends(get_current_userid)
):
    notification = db.query(Notification).filter(Notification.id == notification_id).first()
    if not notification:
        raise HTTPException(status_code=404, detail="通知不存在")
    if notification.recipient_user_id != current_user_id:
        raise HTTPException(status_code=403, detail="無權限操作此通知")

    if not notification.is_read:
        notification.is_read = True
        notification.read_at = utc_now()
        db.add(notification)
        db.commit()
        db.refresh(notification)

    return {
        "status": "success",
        "data": notification.to_dict(),
        "message": "已標記為已讀"
    }
