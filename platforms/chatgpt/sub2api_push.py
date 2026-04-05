"""
Sub2API 账号推送
注册成功后自动将账号推送到 Sub2API 平台
"""

import json
import time
import base64
import logging
from typing import Tuple

from curl_cffi import requests as cffi_requests

logger = logging.getLogger(__name__)

# JWT 缓存: key -> (token, expires_epoch)
_jwt_cache: dict[str, tuple[str, float]] = {}


def _decode_jwt_payload(token: str) -> dict:
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return {}
        payload = parts[1]
        padding = 4 - len(payload) % 4
        if padding != 4:
            payload += "=" * padding
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


def _get_config_value(key: str) -> str:
    try:
        from core.config_store import config_store
        return config_store.get(key, "")
    except Exception:
        return ""


def _login(api_url: str, email: str, password: str) -> Tuple[bool, str]:
    """登录 sub2api 获取 JWT token"""
    url = f"{api_url.rstrip('/')}/api/v1/auth/login"
    try:
        resp = cffi_requests.post(
            url,
            json={"email": email, "password": password},
            proxies=None,
            verify=False,
            timeout=15,
            impersonate="chrome110",
        )
        try:
            data = resp.json()
        except Exception:
            return False, f"HTTP {resp.status_code}: 响应非 JSON"
        if data.get("code") == 0 and data.get("data", {}).get("access_token"):
            return True, data["data"]["access_token"]
        return False, data.get("message", f"HTTP {resp.status_code}")
    except Exception as e:
        return False, f"登录异常: {e}"


def _get_jwt(api_url: str, email: str, password: str) -> Tuple[bool, str]:
    """获取 JWT，优先使用缓存"""
    cache_key = f"{api_url}|{email}"
    cached = _jwt_cache.get(cache_key)
    if cached and cached[1] > time.time() + 60:
        return True, cached[0]
    ok, token_or_err = _login(api_url, email, password)
    if ok:
        # JWT 默认 24h 有效，缓存 1h
        _jwt_cache[cache_key] = (token_or_err, time.time() + 3600)
    return ok, token_or_err


def push_account(
    account,
    api_url: str = None,
    admin_email: str = None,
    admin_password: str = None,
) -> Tuple[bool, str]:
    """推送单个账号到 Sub2API。
    api_url / admin_email / admin_password 为空时自动从 ConfigStore 读取。"""
    if not api_url:
        api_url = _get_config_value("sub2api_url")
    if not admin_email:
        admin_email = _get_config_value("sub2api_email")
    if not admin_password:
        admin_password = _get_config_value("sub2api_password")

    if not api_url:
        return False, "Sub2API URL 未配置"
    if not admin_email or not admin_password:
        return False, "Sub2API 管理员凭证未配置"

    # 获取账号信息
    email = getattr(account, "email", "")
    extra = getattr(account, "extra", {}) or {}
    access_token = getattr(account, "access_token", "") or extra.get("access_token", "")
    refresh_token = getattr(account, "refresh_token", "") or extra.get("refresh_token", "")
    id_token = getattr(account, "id_token", "") or extra.get("id_token", "")
    client_id = getattr(account, "client_id", "") or extra.get("client_id", "")

    if not access_token:
        return False, "账号缺少 access_token"

    # 从 JWT 解析元数据
    jwt_payload = _decode_jwt_payload(access_token)
    auth_info = jwt_payload.get("https://api.openai.com/auth", {})
    expires_at = jwt_payload.get("exp", 0)

    credentials = {
        "email": email,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "id_token": id_token,
        "client_id": client_id,
        "chatgpt_account_id": auth_info.get("chatgpt_account_id", ""),
        "chatgpt_user_id": auth_info.get("chatgpt_user_id", "") or auth_info.get("user_id", ""),
        "expires_at": expires_at,
    }

    # 获取管理员 JWT（带缓存）
    ok, jwt_or_err = _get_jwt(api_url, admin_email, admin_password)
    if not ok:
        return False, f"Sub2API 登录失败: {jwt_or_err}"

    # 创建账号
    url = f"{api_url.rstrip('/')}/api/v1/admin/accounts"
    try:
        resp = cffi_requests.post(
            url,
            json={
                "name": email,
                "platform": "openai",
                "type": "oauth",
                "credentials": credentials,
            },
            headers={"Authorization": f"Bearer {jwt_or_err}"},
            proxies=None,
            verify=False,
            timeout=15,
            impersonate="chrome110",
        )
        try:
            data = resp.json()
        except Exception:
            return False, f"HTTP {resp.status_code}: 响应非 JSON"
        if data.get("code") == 0:
            account_id = data.get("data", {}).get("id", "")
            return True, f"推送成功 (id={account_id})"
        return False, data.get("message", f"HTTP {resp.status_code}")
    except Exception as e:
        logger.error(f"Sub2API 推送异常: {e}")
        return False, f"推送异常: {e}"
