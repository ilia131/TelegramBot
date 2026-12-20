from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import aiohttp


@dataclass(frozen=True)
class HiddifyUser:
    external_id: str
    quota_gb: float
    used_gb: float
    expires_at: datetime
    enabled: bool


class HiddifyError(RuntimeError):
    pass


class HiddifyAdapter:
    """Hiddify v14.2 admin API adapter."""

    def __init__(self, base_url: str, api_token: str, admin_path: str = "", client_path: str = "",
                 timeout: int = 20):
        self.base_url = base_url.rstrip("/")
        self.api_token = api_token.strip()
        self.admin_path = "/" + admin_path.strip("/") if admin_path.strip("/") else ""
        self.client_path = "/" + client_path.strip("/") if client_path.strip("/") else ""
        self.timeout = aiohttp.ClientTimeout(total=timeout)
        if not self.base_url.startswith("https://"):
            raise ValueError("HIDDIFY_BASE_URL must use HTTPS")
        if not self.api_token:
            raise ValueError("HIDDIFY_API_TOKEN is required")

    @property
    def users_url(self) -> str:
        return f"{self.base_url}{self.admin_path}/api/v2/admin/user/"

    async def _request(self, method: str, url: str, *, json: dict | None = None) -> Any:
        headers = {"Hiddify-API-Key": self.api_token, "Accept": "application/json"}
        try:
            async with aiohttp.ClientSession(timeout=self.timeout, headers=headers) as session:
                async with session.request(method, url, json=json) as response:
                    body = await response.text()
                    if response.status >= 400:
                        # Do not include response bodies or URLs; they may contain sensitive data.
                        raise HiddifyError(f"Hiddify API returned HTTP {response.status}")
                    if not body:
                        return {}
                    try:
                        import json as json_module
                        return json_module.loads(body)
                    except ValueError:
                        return body
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise HiddifyError(f"Hiddify connection failed ({type(exc).__name__})") from None

    @staticmethod
    def _unwrap(data: Any) -> dict:
        if isinstance(data, dict):
            for key in ("user", "data", "result"):
                value = data.get(key)
                if isinstance(value, dict):
                    return value
            return data
        raise HiddifyError("Unexpected Hiddify response")

    @staticmethod
    def _items(data: Any) -> list[dict]:
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
        if isinstance(data, dict):
            for key in ("results", "users", "data", "items"):
                if isinstance(data.get(key), list):
                    return [x for x in data[key] if isinstance(x, dict)]
        return []

    @staticmethod
    def _id(data: dict) -> str:
        for key in ("uuid", "id", "user_uuid"):
            if data.get(key):
                return str(data[key])
        raise HiddifyError("Hiddify response did not contain a user identifier")

    @staticmethod
    def _date(value: Any) -> datetime:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, tz=timezone.utc)
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
            except ValueError:
                pass
        raise HiddifyError("Hiddify response did not contain a valid expiration date")

    def _to_user(self, data: dict, fallback_id: str | None = None) -> HiddifyUser:
        quota = data.get("usage_limit_GB", data.get("usage_limit_gb", data.get("quota_gb", 0)))
        used = data.get("current_usage_GB", data.get("used_traffic_GB", data.get("used_gb", 0)))
        expires = data.get("last_online", None)
        expires = data.get("expire_date", data.get("expires_at", data.get("expiry_date")))
        if expires is None:
            expires = data.get("package_expiry")
        enabled = data.get("enable", data.get("enabled", True))
        return HiddifyUser(
            external_id=self._id(data) if any(data.get(k) for k in ("uuid", "id", "user_uuid")) else str(fallback_id or ""),
            quota_gb=float(quota or 0),
            used_gb=float(used or 0),
            expires_at=self._date(expires),
            enabled=bool(enabled),
        )

    async def _get_user_data(self, external_id: str) -> dict:
        data = await self._request("GET", f"{self.users_url}{quote(external_id, safe='')}/")
        return self._unwrap(data)

    async def create_user(self, *, order_id: int, name: str, quota_gb: int,
                          duration_days: int) -> HiddifyUser:
        existing = self._items(await self._request("GET", self.users_url))
        marker = f"telegram-order:{order_id}"
        for user in existing:
            if marker in str(user.get("comment", "")):
                return await self.user_info(self._id(user))
        payload = {
            "name": name,
            "usage_limit_GB": int(quota_gb),
            "package_days": int(duration_days),
            "mode": "monthly" if duration_days == 30 else "no_reset",
            "comment": marker,
            "enable": True,
        }
        created = self._unwrap(await self._request("POST", self.users_url, json=payload))
        return await self.user_info(self._id(created))

    async def set_quota(self, external_id: str, quota_gb: int) -> HiddifyUser:
        await self._request("PATCH", f"{self.users_url}{quote(external_id, safe='')}/",
                            json={"usage_limit_GB": int(quota_gb)})
        return await self.user_info(external_id)

    async def set_expiration(self, external_id: str, expires_at: datetime) -> HiddifyUser:
        days = max(1, (expires_at - datetime.now(timezone.utc)).days)
        await self._request("PATCH", f"{self.users_url}{quote(external_id, safe='')}/",
                            json={"package_days": days})
        return await self.user_info(external_id)

    async def subscription_url(self, external_id: str) -> str:
        url = (f"{self.base_url}{self.client_path}/{quote(external_id, safe='')}"
               "/api/v2/user/all-configs/")
        data = await self._request("GET", url)
        items = data if isinstance(data, list) else data.get("configs", data.get("data", [])) if isinstance(data, dict) else []
        if isinstance(items, dict):
            items = list(items.values())
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and item.get("link") and item.get("name") == "Auto":
                return str(item["link"])
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and item.get("link"):
                return str(item["link"])
        raise HiddifyError("Hiddify did not return a subscription URL")

    async def usage(self, external_id: str) -> float:
        return (await self.user_info(external_id)).used_gb

    async def user_info(self, external_id: str) -> HiddifyUser:
        return self._to_user(await self._get_user_data(external_id), external_id)

    async def disable(self, external_id: str) -> HiddifyUser:
        await self._request("PATCH", f"{self.users_url}{quote(external_id, safe='')}/",
                            json={"enable": False})
        return await self.user_info(external_id)

    async def renew(self, external_id: str, *, quota_gb: int, duration_days: int) -> HiddifyUser:
        await self._request("PATCH", f"{self.users_url}{quote(external_id, safe='')}/",
                            json={"usage_limit_GB": int(quota_gb), "package_days": int(duration_days),
                                  "mode": "monthly" if duration_days == 30 else "no_reset", "enable": True})
        return await self.user_info(external_id)
