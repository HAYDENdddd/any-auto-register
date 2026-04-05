from __future__ import annotations

from core.provider_drivers import CAPTCHA_POLICY
from core.config_store import config_store
from infrastructure.provider_definitions_repository import ProviderDefinitionsRepository
from infrastructure.provider_settings_repository import ProviderSettingsRepository


class ProviderSettingsService:
    def __init__(self, repository: ProviderSettingsRepository | None = None):
        self.repository = repository or ProviderSettingsRepository()
        self.definitions = ProviderDefinitionsRepository()

    def list_settings(self, provider_type: str) -> list[dict]:
        items = self.repository.list_by_type(provider_type)
        return [self._serialize(item) for item in items]

    def save_setting(self, payload: dict) -> dict:
        item = self.repository.save(
            setting_id=payload.get("id"),
            provider_type=str(payload.get("provider_type") or ""),
            provider_key=str(payload.get("provider_key") or ""),
            display_name=str(payload.get("display_name") or ""),
            auth_mode=str(payload.get("auth_mode") or ""),
            enabled=bool(payload.get("enabled", True)),
            is_default=bool(payload.get("is_default", False)),
            config=dict(payload.get("config") or {}),
            auth=dict(payload.get("auth") or {}),
            metadata=dict(payload.get("metadata") or {}),
        )
        return {
            "ok": True,
            "item": self._serialize(item),
        }

    def delete_setting(self, setting_id: int) -> dict:
        return {"ok": self.repository.delete(setting_id)}

    def get_catalog_options(self) -> dict:
        return {
            "mailbox_settings": self.list_settings("mailbox"),
            "captcha_settings": self.list_settings("captcha"),
            "captcha_policy": self.get_captcha_policy(),
        }

    def get_captcha_policy(self) -> dict:
        policy = dict(CAPTCHA_POLICY)
        policy["protocol_order"] = self.repository.get_enabled_captcha_order(policy.get("protocol_order") or [])
        return policy

    def _serialize(self, item) -> dict:
        definition = self.definitions.get_by_key(item.provider_type, item.provider_key)
        config = dict(item.get_config() or {})
        auth = dict(item.get_auth() or {})
        auth_modes = definition.get_auth_modes() if definition else []
        fields = definition.get_fields() if definition else []
        if definition:
            legacy_all = config_store.get_all()
            for field in fields:
                key = str(field.get("key") or "")
                if not key:
                    continue
                value = str(legacy_all.get(key, "") or "")
                if not value:
                    continue
                target = auth if str(field.get("category") or "") == "auth" else config
                target.setdefault(key, value)
        return {
            "id": int(item.id or 0),
            "provider_type": item.provider_type,
            "provider_key": item.provider_key,
            "display_name": item.display_name,
            "catalog_label": definition.label if definition else item.provider_key,
            "description": definition.description if definition else "",
            "driver_type": definition.driver_type if definition else "",
            "auth_mode": item.auth_mode,
            "auth_modes": auth_modes,
            "enabled": bool(item.enabled),
            "is_default": bool(item.is_default),
            "fields": fields,
            "config": config,
            "auth": auth,
            "auth_preview": {key: self._preview_secret(value) for key, value in auth.items()},
            "metadata": item.get_metadata(),
        }

    @staticmethod
    def _preview_secret(value: str) -> str:
        text = str(value or "")
        if not text:
            return ""
        if len(text) <= 10:
            return text
        return f"{text[:6]}...{text[-4:]}"
