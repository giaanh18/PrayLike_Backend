from sqlalchemy import Column, Integer, Text, DateTime, String, ForeignKey, UniqueConstraint, Index
from database import Base
from datetime import datetime
from pytz import timezone, UTC

# 建立台北時區
TZ = timezone('Asia/Taipei')


def get_taipei_time():
    return datetime.now(TZ).replace(tzinfo=None)


class Post(Base):
    __tablename__ = "create_post"
    __table_args__ = (
        Index("ix_create_post_userid", "userid"),
        Index("ix_create_post_event", "event"),
        Index("ix_create_post_datetime", "datetime"),
        Index("ix_create_post_parent_docid", "parent_docid"),
    )
    sn = Column(Integer, primary_key=True, autoincrement=True)  # 新的主鍵
    docid = Column(String(255), nullable=True, unique=True)
    userid = Column(String(100), nullable=False)
    content = Column(Text, nullable=False)
    datetime = Column(DateTime, default=get_taipei_time)
    title = Column(String(255), nullable=True)
    uuid = Column(String(255), nullable=True)
    parent_docid = Column(String, nullable=True)  # 如果是留言，指向原貼文的 docid
    event = Column(String, nullable=False)  # "post" 或 "comment"
    category = Column(String(50), nullable=True)  # 新增 category 欄位
    privacy = Column(String(20), nullable=False, default="public")  # 貼文隱私權
    cached_amen_count = Column(Integer, nullable=False, default=0)

    def _resolved_event(self) -> str:
        """Gracefully handle legacy rows missing the event value."""
        if self.event:
            return self.event
        if self.parent_docid:
            if self.docid:
                return "witness"
            return "comment"
        return "post"

    def to_dict(self):
        return {
            "sn": self.sn,  # 新增 sn
            "docid": self.docid,  # 現在是 UUID 字串
            "userid": self.userid,
            "content": self.content,
            "title": self.title,
            "datetime": self.datetime.strftime('%Y-%m-%d %H:%M:%S') if self.datetime else None,
            "uuid": self.uuid,
            "parent_docid": self.parent_docid,
            "event": self._resolved_event(),
            "timezone": "Asia/Taipei",
            "category": self.category,
            "privacy": self.privacy,
            "amen_count": getattr(self, "cached_amen_count", getattr(self, "amen_count", 0)),
            "amened": getattr(self, "amened", False),
            "witnessed": getattr(self, "witnessed", False)
        }


class PostAmen(Base):
    __tablename__ = "post_amen"
    __table_args__ = (
        UniqueConstraint("post_docid", "userid", name="uq_post_amen_post_user"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    post_docid = Column(String(255), ForeignKey("create_post.docid"), nullable=False, index=True)
    userid = Column(String(100), nullable=False, index=True)
    created_at = Column(DateTime, default=get_taipei_time, nullable=False)

    def to_dict(self):
        return {
            "id": self.id,
            "post_docid": self.post_docid,
            "userid": self.userid,
            "created_at": self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None
        }


class UserProfile(Base):
    __tablename__ = "user_profile"

    id = Column(Integer, primary_key=True, autoincrement=True)
    email = Column(String(320), nullable=False, unique=True, index=True)
    name = Column(String(120), nullable=False)
    user_id = Column(String(120), nullable=False, unique=True, index=True)
    tribe = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=get_taipei_time, nullable=False)
    updated_at = Column(DateTime, default=get_taipei_time, onupdate=get_taipei_time, nullable=False)

    def to_dict(self):
        return {
            "id": self.id,
            "email": self.email,
            "name": self.name.strip() if self.name else None,
            "user_id": self.user_id.strip() if self.user_id else None,
            "tribe": int(self.tribe) if self.tribe is not None else None,
            "created_at": self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
            "updated_at": self.updated_at.strftime('%Y-%m-%d %H:%M:%S') if self.updated_at else None,
        }


class UserFriend(Base):
    __tablename__ = "user_friend"
    __table_args__ = (
        UniqueConstraint("user_id", "friend_user_id", name="uq_user_friend_pair"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(String(120), nullable=False, index=True)
    friend_user_id = Column(String(120), nullable=False, index=True)
    created_at = Column(DateTime, default=get_taipei_time, nullable=False)

    def to_dict(self):
        return {
            "id": self.id,
            "user_id": self.user_id,
            "friend_user_id": self.friend_user_id,
            "created_at": self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
        }


class FriendInvitation(Base):
    __tablename__ = "friend_invitation"

    id = Column(Integer, primary_key=True, autoincrement=True)
    requester_user_id = Column(String(120), nullable=False, index=True)
    target_user_id = Column(String(120), nullable=False, index=True)
    status = Column(String(20), nullable=False, default="pending")  # pending/accepted/declined
    message = Column(Text, nullable=True)
    created_at = Column(DateTime, default=get_taipei_time, nullable=False)
    responded_at = Column(DateTime, nullable=True)

    def to_dict(self):
        return {
            "id": self.id,
            "requester_user_id": self.requester_user_id,
            "target_user_id": self.target_user_id,
            "status": self.status,
            "message": self.message,
            "created_at": self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
            "responded_at": self.responded_at.strftime('%Y-%m-%d %H:%M:%S') if self.responded_at else None,
        }
