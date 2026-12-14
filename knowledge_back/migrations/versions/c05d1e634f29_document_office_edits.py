"""Persist explicit Office save operations across workers and callback retries."""

import sqlalchemy as sa
from alembic import op

revision = "c05d1e634f29"
down_revision = "b94c0d523e18"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "document_office_edits",
        sa.Column("id", sa.Uuid(), primary_key=True, comment="编辑器唯一会话编号。"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, comment="创建时间，使用 UTC。"
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="最近更新时间，使用 UTC。",
        ),
        sa.Column(
            "base_version_id",
            sa.Uuid(),
            sa.ForeignKey("document_versions.id"),
            comment="打开编辑器时读取的原始文档版本，新建文档时为空。",
        ),
        sa.Column("draft", sa.JSON(), comment="新建文档的格式、暂存位置和保存目标。"),
        sa.Column(
            "session_id",
            sa.Uuid(),
            sa.ForeignKey("user_sessions.id"),
            nullable=False,
            comment="发起编辑的登录会话。",
        ),
        sa.Column(
            "request_id", sa.Uuid(), unique=True, comment="保存请求编号，成功后也是新版本主键。"
        ),
        sa.Column(
            "status",
            sa.String(16),
            nullable=False,
            comment="编辑状态 OPEN、SAVING、SAVED、FAILED 或 CANCELLED。",
        ),
        sa.Column("error_message", sa.Text(), comment="可显示给用户的失败原因。"),
        comment="Office 在线编辑会话及保存结果。",
    )


def downgrade():
    op.drop_table("document_office_edits")
