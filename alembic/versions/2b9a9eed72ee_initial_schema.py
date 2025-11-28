"""initial schema

Revision ID: 2b9a9eed72ee
Revises:
Create Date: 2025-11-28 15:53:59.507229
"""

from alembic import op
import sqlalchemy as sa
from typing import Sequence, Union

# revision identifiers, used by Alembic.
revision: str = '2b9a9eed72ee'
down_revision: Union[str, Sequence[str], None] = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 初始版本：不變更任何資料庫結構
    pass


def downgrade() -> None:
    # 不支援回滾初始版本
    pass
