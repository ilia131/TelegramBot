from datetime import datetime, timezone

from app.database.db import Database
from app.integrations.hiddify import HiddifyAdapter, HiddifyError


class Subscriptions:
    def __init__(self, db: Database, adapter: HiddifyAdapter):
        self.db = db
        self.adapter = adapter

    async def owned(self, user_id: int, subscription_id: int):
        async with self.db.connect() as conn:
            rows = await conn.execute_fetchall(
                """SELECT s.*, o.config_name, o.user_id, o.volume_gb, o.duration_days
                   FROM subscriptions s JOIN orders o ON s.order_id=o.id
                   WHERE s.id=? AND o.user_id=?""",
                (subscription_id, user_id),
            )
        return rows[0] if rows else None

    async def provision_order(self, user_id: int, order_id: int):
        async with self.db.connect() as conn:
            rows = await conn.execute_fetchall(
                """SELECT * FROM orders WHERE id=? AND user_id=?
                   AND status='awaiting_provisioning'""", (order_id, user_id),
            )
        if not rows:
            return None
        order = rows[0]
        if not self.adapter:
            raise HiddifyError("Hiddify is not configured")
        user = await self.adapter.create_user(
            order_id=order_id, name=order["config_name"],
            quota_gb=order["volume_gb"], duration_days=order["duration_days"],
        )
        link = await self.adapter.subscription_url(user.external_id)
        async with self.db.transaction() as conn:
            await conn.execute(
                """INSERT INTO subscriptions(order_id,external_id,subscription_url,expires_at,
                   quota_gb,used_gb,enabled) VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(order_id) DO UPDATE SET external_id=excluded.external_id,
                   subscription_url=excluded.subscription_url,expires_at=excluded.expires_at,
                   quota_gb=excluded.quota_gb,used_gb=excluded.used_gb,enabled=excluded.enabled,
                   updated_at=CURRENT_TIMESTAMP""",
                (order_id, user.external_id, link, user.expires_at.isoformat(),
                 user.quota_gb, user.used_gb, int(user.enabled)),
            )
            await conn.execute(
                "UPDATE orders SET status='provisioned',updated_at=CURRENT_TIMESTAMP WHERE id=? AND user_id=?",
                (order_id, user_id),
            )
        return {"external_id": user.external_id, "url": link, "expires_at": user.expires_at}

    async def refresh(self, record):
        user = await self.adapter.user_info(record["external_id"])
        link = await self.adapter.subscription_url(record["external_id"])
        async with self.db.transaction() as conn:
            await conn.execute(
                """UPDATE subscriptions SET subscription_url=?,expires_at=?,quota_gb=?,used_gb=?,
                   enabled=?,updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                (link, user.expires_at.isoformat(), user.quota_gb, user.used_gb,
                 int(user.enabled), record["id"]),
            )
        return user, link

    async def disable(self, record):
        user = await self.adapter.disable(record["external_id"])
        async with self.db.transaction() as conn:
            await conn.execute(
                "UPDATE subscriptions SET enabled=0,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (record["id"],),
            )
        return user

    async def renew(self, record):
        user = await self.adapter.renew(
            record["external_id"], quota_gb=int(record["quota_gb"]),
            duration_days=int(record["duration_days"]),
        )
        async with self.db.transaction() as conn:
            await conn.execute(
                """UPDATE subscriptions SET expires_at=?,quota_gb=?,used_gb=?,enabled=?,
                   updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                (user.expires_at.isoformat(), user.quota_gb, user.used_gb,
                 int(user.enabled), record["id"]),
            )
        return user
