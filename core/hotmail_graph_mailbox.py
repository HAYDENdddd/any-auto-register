"""Microsoft Graph API 邮箱 -- 读取 Hotmail/Outlook 验证码。

凭据格式: email----password----client_id----refresh_token
password 不用于读邮件，仅作为 OpenAI 账号密码传给注册引擎。
"""
from __future__ import annotations

import re
import time
import logging
import requests

from core.base_mailbox import BaseMailbox, MailboxAccount

logger = logging.getLogger(__name__)

TOKEN_URL = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
GRAPH_BASE = "https://graph.microsoft.com/v1.0"


class HotmailGraphMailbox(BaseMailbox):
    """通过 Microsoft Graph API 读取 Hotmail/Outlook 邮箱验证码。"""

    def __init__(self, email: str, client_id: str, refresh_token: str,
                 proxy: str | None = None):
        self._email = email
        self._client_id = client_id
        self._refresh_token = refresh_token
        self._access_token: str | None = None
        self._token_expiry: float = 0
        self._proxy = {"http": proxy, "https": proxy} if proxy else None

    @property
    def current_refresh_token(self) -> str:
        """获取当前（可能已轮换的）refresh_token"""
        return self._refresh_token

    def _ensure_access_token(self) -> str:
        """刷新 access_token，同时更新 refresh_token（微软强制轮换）"""
        if self._access_token and time.time() < self._token_expiry - 60:
            return self._access_token

        resp = requests.post(TOKEN_URL, data={
            "client_id": self._client_id,
            "grant_type": "refresh_token",
            "refresh_token": self._refresh_token,
            "scope": "https://graph.microsoft.com/.default",
        }, proxies=self._proxy, timeout=30)

        if resp.status_code != 200:
            err = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
            error_desc = err.get("error_description", err.get("error", f"HTTP {resp.status_code}"))
            raise RuntimeError(f"[Graph] token 刷新失败: {error_desc}")

        data = resp.json()
        self._access_token = data.get("access_token")
        if not self._access_token:
            raise RuntimeError("[Graph] token 响应中无 access_token")
        self._token_expiry = time.time() + data.get("expires_in", 3600)
        # 微软每次刷新都发新 refresh_token，必须更新
        if "refresh_token" in data:
            self._refresh_token = data["refresh_token"]

        return self._access_token

    def _graph_get(self, path: str, params: dict = None) -> dict:
        token = self._ensure_access_token()
        r = requests.get(
            f"{GRAPH_BASE}{path}",
            headers={"Authorization": f"Bearer {token}"},
            params=params,
            proxies=self._proxy,
            timeout=15,
        )
        r.raise_for_status()
        return r.json()

    def get_email(self) -> MailboxAccount:
        return MailboxAccount(
            email=self._email,
            account_id=self._email,
            extra={
                "provider_resource": {
                    "provider_type": "mailbox",
                    "provider_name": "hotmail_graph",
                    "resource_type": "mailbox",
                    "resource_identifier": self._email,
                    "handle": self._email,
                    "display_name": self._email,
                    "metadata": {"email": self._email},
                },
            },
        )

    # 同时查收件箱和垃圾邮件，防止验证码被误分类
    _FOLDERS = ("inbox", "junkemail")

    def _fetch_messages(self, params: dict) -> list:
        """从 inbox + junkemail 拉取邮件"""
        msgs = []
        for folder in self._FOLDERS:
            try:
                data = self._graph_get(f"/me/mailFolders/{folder}/messages", params=params)
                msgs.extend(data.get("value", []))
            except Exception:
                pass
        return msgs

    def get_current_ids(self, account: MailboxAccount) -> set:
        try:
            msgs = self._fetch_messages({
                "$select": "id",
                "$top": 50,
                "$orderby": "receivedDateTime desc",
            })
            return {m["id"] for m in msgs}
        except Exception:
            return set()

    def wait_for_code(self, account: MailboxAccount, keyword: str = "",
                      timeout: int = 120, before_ids: set = None,
                      code_pattern: str = None) -> str:
        seen = set(before_ids or [])
        start = time.time()
        pattern = re.compile(code_pattern or r'(?<!#)(?<!\d)(\d{6})(?!\d)')

        while time.time() - start < timeout:
            try:
                msgs = self._fetch_messages({
                    "$filter": "from/emailAddress/address eq 'noreply@openai.com'",
                    "$select": "id,subject,body,receivedDateTime",
                    "$orderby": "receivedDateTime desc",
                    "$top": 10,
                })
                for msg in msgs:
                    mid = msg["id"]
                    if mid in seen:
                        continue
                    seen.add(mid)
                    body_html = msg.get("body", {}).get("content", "")
                    subject = msg.get("subject", "")
                    text = re.sub(r'<[^>]+>', ' ', body_html)
                    text = subject + " " + text
                    m = pattern.search(text)
                    if m:
                        code = m.group(1) if m.groups() else m.group(0)
                        logger.info(f"[Graph] 收到验证码: {code}")
                        return code
            except Exception as e:
                logger.debug(f"[Graph] 轮询异常: {e}")
            time.sleep(4)

        raise TimeoutError(f"[Graph] 等待验证码超时 ({timeout}s)")
