"""Playwright 版 Sentinel SDK token 获取辅助。"""

from __future__ import annotations

import json
import os
import time
from typing import Callable, Optional

from core.proxy_utils import build_playwright_proxy_config


def _flow_page_url(flow: str) -> str:
    flow_name = str(flow or "").strip().lower()
    mapping = {
        "authorize_continue": "https://auth.openai.com/create-account",
        "username_password_create": "https://auth.openai.com/create-account/password",
        "password_verify": "https://auth.openai.com/log-in/password",
        "email_otp_validate": "https://auth.openai.com/email-verification",
        "oauth_create_account": "https://auth.openai.com/about-you",
    }
    return mapping.get(flow_name, "https://auth.openai.com/about-you")


def _single_attempt(
    sync_playwright_cls,
    launch_args: dict,
    target_url: str,
    flow: str,
    device_id: Optional[str],
    timeout_ms: int,
    logger,
) -> Optional[str]:
    """单次浏览器尝试获取 sentinel token"""
    with sync_playwright_cls() as p:
        browser = p.chromium.launch(**launch_args)
        try:
            context = browser.new_context(
                viewport={"width": 1440, "height": 900},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/136.0.7103.92 Safari/537.36"
                ),
                ignore_https_errors=True,
            )
            if device_id:
                try:
                    context.add_cookies([{
                        "name": "oai-did",
                        "value": str(device_id),
                        "url": "https://auth.openai.com/",
                        "path": "/",
                        "secure": True,
                        "sameSite": "Lax",
                    }])
                except Exception:
                    pass

            page = context.new_page()
            page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)

            # 轮询等待 SentinelSDK 加载（用 evaluate 代替 wait_for_function，避免 CSP 限制）
            deadline = time.time() + timeout_ms / 1000
            sdk_ready = False
            while time.time() < deadline:
                sdk_ready = page.evaluate(
                    "typeof window.SentinelSDK !== 'undefined' && typeof window.SentinelSDK.token === 'function'"
                )
                if sdk_ready:
                    break
                time.sleep(0.5)
            if not sdk_ready:
                return None

            result = page.evaluate(
                """
                async ({ flow }) => {
                    try {
                        const token = await window.SentinelSDK.token(flow);
                        return { success: true, token };
                    } catch (e) {
                        return {
                            success: false,
                            error: (e && (e.message || String(e))) || "unknown",
                        };
                    }
                }
                """,
                {"flow": flow},
            )

            if not result or not result.get("success") or not result.get("token"):
                return None

            token = str(result["token"] or "").strip()
            if not token:
                return None

            try:
                parsed = json.loads(token)
                logger(
                    "Sentinel Browser 成功: "
                    f"p={'✓' if parsed.get('p') else '✗'} "
                    f"t={'✓' if parsed.get('t') else '✗'} "
                    f"c={'✓' if parsed.get('c') else '✗'}"
                )
            except Exception:
                logger(f"Sentinel Browser 成功: len={len(token)}")

            return token
        finally:
            browser.close()


def get_sentinel_token_via_browser(
    *,
    flow: str,
    proxy: Optional[str] = None,
    timeout_ms: int = 45000,
    page_url: Optional[str] = None,
    headless: bool = True,
    device_id: Optional[str] = None,
    log_fn: Optional[Callable[[str], None]] = None,
    max_retries: int = 3,
) -> Optional[str]:
    """通过浏览器获取 sentinel token，自动重试。"""
    logger = log_fn or (lambda _msg: None)

    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        logger(f"Sentinel Browser 不可用: {e}")
        return None

    target_url = str(page_url or _flow_page_url(flow)).strip() or _flow_page_url(flow)
    launch_args = {
        "headless": bool(headless),
        "args": [
            "--no-sandbox",
            "--disable-blink-features=AutomationControlled",
            "--ignore-certificate-errors",
        ],
    }
    proxy_config = build_playwright_proxy_config(proxy)
    if proxy_config:
        launch_args["proxy"] = proxy_config

    # 临时恢复系统代理，让浏览器走 Shadowrocket/VPN 访问 OpenAI
    saved_no_proxy = os.environ.pop("NO_PROXY", None)
    saved_no_proxy_lower = os.environ.pop("no_proxy", None)

    try:
        for attempt in range(max_retries):
            logger(f"Sentinel Browser 启动: flow={flow} (尝试 {attempt + 1}/{max_retries})")
            try:
                token = _single_attempt(
                    sync_playwright, launch_args, target_url,
                    flow, device_id, timeout_ms, logger,
                )
                if token:
                    return token
                logger(f"Sentinel Browser 第 {attempt + 1} 次未获取到 token")
            except Exception as e:
                logger(f"Sentinel Browser 第 {attempt + 1} 次异常: {e}")
            if attempt < max_retries - 1:
                time.sleep(2)
        return None
    finally:
        if saved_no_proxy is not None:
            os.environ["NO_PROXY"] = saved_no_proxy
        if saved_no_proxy_lower is not None:
            os.environ["no_proxy"] = saved_no_proxy_lower
