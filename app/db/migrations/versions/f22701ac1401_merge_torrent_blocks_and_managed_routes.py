"""слияние блокировок торрента и маршрутов подписки

Revision ID: f22701ac1401
Revises: 9a2653f4d190, a91c3e7b4d20
Create Date: 2026-12-02 11:50:00.000000

Две ветки влиты в master параллельно: a91c3e7b4d20 (блокировки торрента,
таблица torrent_user_blocks) и 9a2653f4d190 (маршруты инбаундов и привязка
хостов). Ветки независимы, порядок применения не важен. Без этого слияния
`alembic upgrade head` на старте контейнера падает с Multiple head revisions.
"""

revision = "f22701ac1401"
down_revision = ("9a2653f4d190", "a91c3e7b4d20")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
