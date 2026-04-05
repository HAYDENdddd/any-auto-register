"""HeroSMS 接码服务（兼容 SMS-Activate API 协议）。

用于 OpenAI add-phone 验证：购买虚拟号码 → 提交到 OpenAI → 轮询验证码 → 完成
"""
from __future__ import annotations

import time
import logging
from typing import Optional, Callable

import requests

logger = logging.getLogger(__name__)

HERO_SMS_BASE = "https://hero-sms.com/stubs/handler_api.php"

# SMS-Activate 协议的 status 常量
STATUS_READY = 1       # 准备接收 SMS
STATUS_COMPLETE = 6    # 确认完成
STATUS_CANCEL = 8      # 取消并退款

# OpenAI 的 service code
OPENAI_SERVICE = "dr"


class HeroSMSError(Exception):
    pass


class NoNumbersError(HeroSMSError):
    pass


class HeroSMSClient:
    """HeroSMS REST API 客户端"""

    def __init__(self, api_key: str, base_url: str = HERO_SMS_BASE, timeout: int = 30):
        self.api_key = api_key
        self.base_url = base_url
        self.timeout = timeout

    def _request(self, **params) -> str:
        params["api_key"] = self.api_key
        last_err = None
        for attempt in range(3):
            try:
                r = requests.get(self.base_url, params=params, timeout=self.timeout)
                r.raise_for_status()
                return r.text.strip()
            except Exception as e:
                last_err = e
                if attempt < 2:
                    import time as _t
                    _t.sleep(2)
        raise HeroSMSError(f"API 请求失败（3 次重试）: {last_err}")

    def get_balance(self) -> float:
        resp = self._request(action="getBalance")
        if ":" in resp:
            return float(resp.split(":")[1])
        raise HeroSMSError(f"获取余额失败: {resp}")

    def get_number(self, service: str = OPENAI_SERVICE, country: int = 12,
                   max_price: Optional[float] = None) -> tuple[str, str]:
        """购买号码。返回 (activation_id, phone_number)。

        country 常用值: 12=UK, 15=Poland, 16=Sweden, 73=Finland
        """
        params = {"action": "getNumber", "service": service, "country": str(country)}
        if max_price is not None:
            params["maxPrice"] = str(max_price)
        resp = self._request(**params)
        if resp.startswith("ACCESS_NUMBER"):
            parts = resp.split(":")
            return parts[1], parts[2]
        if "NO_NUMBERS" in resp:
            raise NoNumbersError(f"该国家暂无号码: {resp}")
        raise HeroSMSError(f"购买号码失败: {resp}")

    def set_status(self, activation_id: str, status: int) -> str:
        return self._request(action="setStatus", id=activation_id, status=str(status))

    def mark_ready(self, activation_id: str) -> str:
        return self.set_status(activation_id, STATUS_READY)

    def complete(self, activation_id: str) -> str:
        return self.set_status(activation_id, STATUS_COMPLETE)

    def cancel(self, activation_id: str) -> str:
        return self.set_status(activation_id, STATUS_CANCEL)

    def get_status(self, activation_id: str) -> tuple[str, Optional[str]]:
        """返回 (status_text, code_or_none)。收到码时返回 ("STATUS_OK", "123456")。"""
        resp = self._request(action="getStatus", id=activation_id)
        if ":" in resp and resp.startswith("STATUS_OK"):
            parts = resp.split(":", 1)
            return parts[0], parts[1]
        return resp, None


