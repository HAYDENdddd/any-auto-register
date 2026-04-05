"""
注册流程引擎
从 main.py 中提取并重构的注册流程
"""

import re
import json
import time
import random
import base64
import uuid
import logging
import secrets
import string
from typing import Optional, Dict, Any, Tuple, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import unquote, urlencode, urlparse, parse_qs, quote

from curl_cffi import requests as cffi_requests

from .oauth import OAuthManager, OAuthStart
from .http_client import OpenAIHTTPClient, HTTPClientError
from core.registration.helpers import resolve_timeout
# from ..services import EmailServiceFactory, BaseEmailService, EmailServiceType  # removed: external dep
# from ..database import crud  # removed: external dep
# from ..database.session import get_db  # removed: external dep
from .constants import (
    OPENAI_API_ENDPOINTS,
    OPENAI_PAGE_TYPES,
    generate_random_user_info,
    OTP_CODE_PATTERN,
    DEFAULT_PASSWORD_LENGTH,
    PASSWORD_CHARSET,
    AccountStatus,
    TaskStatus,
)
# from ..config.settings import get_settings  # removed: external dep


logger = logging.getLogger(__name__)


@dataclass
class RegistrationResult:
    """注册结果"""
    success: bool
    email: str = ""
    password: str = ""  # 注册密码
    account_id: str = ""
    workspace_id: str = ""
    access_token: str = ""
    refresh_token: str = ""
    id_token: str = ""
    session_token: str = ""  # 会话令牌
    error_message: str = ""
    logs: list = None
    metadata: dict = None
    source: str = "register"  # 'register' 或 'login'，区分账号来源

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            "success": self.success,
            "email": self.email,
            "password": self.password,
            "account_id": self.account_id,
            "workspace_id": self.workspace_id,
            "access_token": self.access_token[:20] + "..." if self.access_token else "",
            "refresh_token": self.refresh_token[:20] + "..." if self.refresh_token else "",
            "id_token": self.id_token[:20] + "..." if self.id_token else "",
            "session_token": self.session_token[:20] + "..." if self.session_token else "",
            "error_message": self.error_message,
            "logs": self.logs or [],
            "metadata": self.metadata or {},
            "source": self.source,
        }


@dataclass
class SignupFormResult:
    """提交注册表单的结果"""
    success: bool
    page_type: str = ""  # 响应中的 page.type 字段
    is_existing_account: bool = False  # 是否为已注册账号
    response_data: Dict[str, Any] = None  # 完整的响应数据
    error_message: str = ""


class RegistrationEngine:
    """
    注册引擎
    负责协调邮箱服务、OAuth 流程和 OpenAI API 调用
    """

    def __init__(
        self,
        email_service: Any,
        proxy_url: Optional[str] = None,
        callback_logger: Optional[Callable[[str], None]] = None,
        task_uuid: Optional[str] = None,
        extra: Optional[Dict[str, Any]] = None,
    ):
        """
        初始化注册引擎

        Args:
            email_service: 邮箱服务实例
            proxy_url: 代理 URL
            callback_logger: 日志回调函数
            task_uuid: 任务 UUID（用于数据库记录）
        """
        self.email_service = email_service
        self.proxy_url = proxy_url
        self.callback_logger = callback_logger or (lambda msg: logger.info(msg))
        self.task_uuid = task_uuid
        self.extra = dict(extra or {})
        self.otp_timeout = resolve_timeout(self.extra, ("chatgpt_otp_timeout", "otp_timeout"), 120)

        # 创建 HTTP 客户端
        self.http_client = OpenAIHTTPClient(proxy_url=proxy_url)

        # 创建 OAuth 管理器
        from .constants import OAUTH_CLIENT_ID, OAUTH_AUTH_URL, OAUTH_TOKEN_URL, OAUTH_REDIRECT_URI, OAUTH_SCOPE
        self.oauth_manager = OAuthManager(
            client_id=OAUTH_CLIENT_ID,
            auth_url=OAUTH_AUTH_URL,
            token_url=OAUTH_TOKEN_URL,
            redirect_uri=OAUTH_REDIRECT_URI,
            scope=OAUTH_SCOPE,
            proxy_url=proxy_url  # 传递代理配置
        )

        # 状态变量
        self.email: Optional[str] = None
        self.password: Optional[str] = None  # 注册密码
        self.email_info: Optional[Dict[str, Any]] = None
        self.oauth_start: Optional[OAuthStart] = None
        self.session: Optional[cffi_requests.Session] = None
        self.session_token: Optional[str] = None  # 会话令牌
        self.logs: list = []
        self._otp_sent_at: Optional[float] = None  # OTP 发送时间戳
        self._is_existing_account: bool = False  # 是否为已注册账号（用于自动登录）
        self._did: Optional[str] = None  # Device ID
        self._sen_token: Optional[str] = None  # Sentinel token
        self._create_account_data: Dict[str, Any] = {}
        self._workspace_id_hint: Optional[str] = None
        self._continue_url_hint: Optional[str] = None
        self._flow_blocker_reason: str = ""
        self._hit_add_phone: bool = False  # 是否触发手机号验证
        self._did_login_verify: bool = False  # 是否通过登录验证获取 token（注册+add-phone 场景）
        self._used_otp_codes: set = set()  # 所有已见过的 OTP 验证码，登录验证时跳过

    def _log(self, message: str, level: str = "info"):
        """记录日志"""
        timestamp = datetime.now(timezone.utc).astimezone().strftime("%H:%M:%S")
        log_message = f"[{timestamp}] {message}"

        # 添加到日志列表
        self.logs.append(log_message)

        # 调用回调函数
        if self.callback_logger:
            self.callback_logger(message)

        # 根据级别记录到日志系统
        if level == "error":
            logger.error(message)
        elif level == "warning":
            logger.warning(message)
        else:
            logger.info(message)

    def _generate_password(self, length: int = DEFAULT_PASSWORD_LENGTH) -> str:
        """生成随机密码，确保包含大小写字母、数字和特殊字符"""
        lower = secrets.choice("abcdefghijklmnopqrstuvwxyz")
        upper = secrets.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
        digit = secrets.choice("0123456789")
        special = secrets.choice("!@#$%")
        rest = [secrets.choice(PASSWORD_CHARSET) for _ in range(length - 4)]
        chars = [lower, upper, digit, special] + rest
        secure_rng = secrets.SystemRandom()
        secure_rng.shuffle(chars)
        return ''.join(chars)

    def _check_ip_location(self) -> Tuple[bool, Optional[str]]:
        """检查 IP 地理位置"""
        try:
            return self.http_client.check_ip_location()
        except Exception as e:
            self._log(f"检查 IP 地理位置失败: {e}", "error")
            return False, None

    def _create_email(self) -> bool:
        """创建邮箱"""
        try:
            self._log(f"正在创建 {self.email_service.service_type.value} 邮箱...")
            self.email_info = self.email_service.create_email()

            if not self.email_info or "email" not in self.email_info:
                self._log("创建邮箱失败: 返回信息不完整", "error")
                return False

            self.email = self.email_info["email"]
            self._log(f"成功创建邮箱: {self.email}")
            return True

        except Exception as e:
            self._log(f"创建邮箱失败: {e}", "error")
            return False

    def _start_oauth(self) -> bool:
        """开始 OAuth 流程"""
        try:
            self._log("开始 OAuth 授权流程...")
            self.oauth_start = self.oauth_manager.start_oauth()
            self._log(f"OAuth URL 已生成: {self.oauth_start.auth_url[:80]}...")
            return True
        except Exception as e:
            self._log(f"生成 OAuth URL 失败: {e}", "error")
            return False

    def _init_session(self) -> bool:
        """初始化会话"""
        try:
            self.session = self.http_client.session
            return True
        except Exception as e:
            self._log(f"初始化会话失败: {e}", "error")
            return False

    def _get_device_id(self) -> Optional[str]:
        """获取 Device ID"""
        try:
            if not self.oauth_start:
                return None

            response = self.session.get(
                self.oauth_start.auth_url,
                timeout=15
            )
            did = self.session.cookies.get("oai-did")
            self._log(f"Device ID: {did}")
            return did

        except Exception as e:
            self._log(f"获取 Device ID 失败: {e}", "error")
            return None

    def _check_sentinel(self, did: str, *, flow: str = "authorize_continue") -> Optional[str]:
        """生成 Sentinel token，密码/账户创建 flow 优先用浏览器方式"""
        try:
            # 密码创建和账户创建需要浏览器方式获取完整 token
            if flow in ("username_password_create", "oauth_create_account"):
                try:
                    from .sentinel_browser import get_sentinel_token_via_browser
                    browser_token = get_sentinel_token_via_browser(
                        flow=flow,
                        proxy=self.proxy_url,
                        headless=True,
                        device_id=did,
                        log_fn=lambda msg: self._log(msg),
                    )
                    if browser_token:
                        return browser_token
                except Exception as e:
                    self._log(f"Sentinel Browser 失败 ({flow}): {e}", "warning")

            # 其他 flow 或浏览器失败时用 API PoW 方式
            from .sentinel_token import build_sentinel_token
            session = self.session or self.http_client.session
            sen_token = build_sentinel_token(session, did, flow=flow)
            if sen_token:
                self._log(f"Sentinel token 获取成功 ({flow})")
                return sen_token
            self._log(f"Sentinel 检查失败: 未获取到 token ({flow})", "warning")
            return None
        except Exception as e:
            self._log(f"Sentinel 检查异常 ({flow}): {e}", "warning")
            return None

    def _submit_signup_form(self, did: str, sen_token: Optional[str], *, screen_hint: str = "signup") -> SignupFormResult:
        """
        提交注册/登录表单

        Args:
            screen_hint: "signup" 用于注册，"login" 用于登录验证

        Returns:
            SignupFormResult: 提交结果，包含账号状态判断
        """
        try:
            signup_body = json.dumps({
                "username": {"value": self.email, "kind": "email"},
                "screen_hint": screen_hint,
            })

            referer = "https://auth.openai.com/log-in" if screen_hint == "login" else "https://auth.openai.com/create-account"
            headers = {
                "referer": referer,
                "accept": "application/json",
                "content-type": "application/json",
            }

            if sen_token:
                headers["openai-sentinel-token"] = sen_token

            response = self.session.post(
                OPENAI_API_ENDPOINTS["signup"],
                headers=headers,
                data=signup_body,
            )

            self._log(f"提交注册表单状态: {response.status_code}")

            if response.status_code != 200:
                return SignupFormResult(
                    success=False,
                    error_message=f"HTTP {response.status_code}: {response.text[:200]}"
                )

            # 解析响应判断账号状态
            try:
                response_data = response.json()
                page_type = response_data.get("page", {}).get("type", "")
                self._log(f"响应页面类型: {page_type}")

                # 判断是否为已注册账号
                is_existing = page_type == OPENAI_PAGE_TYPES["EMAIL_OTP_VERIFICATION"]

                if is_existing:
                    self._log(f"检测到已注册账号，将自动切换到登录流程")
                    self._is_existing_account = True

                return SignupFormResult(
                    success=True,
                    page_type=page_type,
                    is_existing_account=is_existing,
                    response_data=response_data
                )

            except Exception as parse_error:
                self._log(f"解析响应失败: {parse_error}", "warning")
                # 无法解析，默认成功
                return SignupFormResult(success=True)

        except Exception as e:
            self._log(f"提交注册表单失败: {e}", "error")
            return SignupFormResult(success=False, error_message=str(e))

    def _register_password(self) -> Tuple[bool, Optional[str]]:
        """注册密码"""
        try:
            provided_password = str(self.password or "").strip()
            password = provided_password or self._generate_password()
            self.password = password  # 保存密码到实例变量
            if provided_password:
                self._log(f"使用预设密码: {password[:3]}***")
            else:
                self._log(f"自动生成密码: {password[:3]}***")

            # 提交密码注册
            register_body = json.dumps({
                "password": password,
                "username": self.email
            })

            # 为密码提交生成专用 Sentinel token
            import random
            headers = {
                "accept": "application/json",
                "accept-language": "en-US,en;q=0.9",
                "content-type": "application/json",
                "origin": "https://auth.openai.com",
                "referer": "https://auth.openai.com/create-account/password",
                "sec-fetch-dest": "empty",
                "sec-fetch-mode": "cors",
                "sec-fetch-site": "same-origin",
            }
            if self._did:
                headers["oai-device-id"] = self._did
                # datadog trace headers
                trace_id = str(random.getrandbits(64))
                parent_id = str(random.getrandbits(64))
                headers["x-datadog-trace-id"] = trace_id
                headers["x-datadog-parent-id"] = parent_id
                headers["x-datadog-origin"] = "rum"
                headers["x-datadog-sampling-priority"] = "1"

            pwd_sen_token = self._check_sentinel(
                self._did or "", flow="username_password_create"
            )
            if pwd_sen_token:
                headers["openai-sentinel-token"] = pwd_sen_token

            response = self.session.post(
                OPENAI_API_ENDPOINTS["register"],
                headers=headers,
                data=register_body,
            )

            self._log(f"提交密码状态: {response.status_code}")

            if response.status_code != 200:
                error_text = response.text[:500]
                self._log(f"密码注册失败: {error_text}", "warning")

                # 解析错误信息，判断是否是邮箱已注册
                try:
                    error_json = response.json()
                    error_msg = error_json.get("error", {}).get("message", "")
                    error_code = error_json.get("error", {}).get("code", "")

                    # 检测邮箱已注册的情况
                    if "already" in error_msg.lower() or "exists" in error_msg.lower() or error_code == "user_exists":
                        self._log(f"邮箱 {self.email} 可能已在 OpenAI 注册过", "error")
                        # 标记此邮箱为已注册状态
                        self._mark_email_as_registered()
                except Exception:
                    pass

                return False, None

            return True, password

        except Exception as e:
            self._log(f"密码注册失败: {e}", "error")
            return False, None

    def _mark_email_as_registered(self):
        """标记邮箱为已注册状态"""
        self._log(f"邮箱 {self.email} 已在 OpenAI 注册过")

    def _send_verification_code(self) -> bool:
        """发送验证码"""
        try:
            # 记录发送时间戳
            self._otp_sent_at = time.time()

            response = self.session.get(
                OPENAI_API_ENDPOINTS["send_otp"],
                headers={
                    "referer": "https://auth.openai.com/create-account/password",
                    "accept": "application/json",
                },
            )

            self._log(f"验证码发送状态: {response.status_code}")
            return response.status_code == 200

        except Exception as e:
            self._log(f"发送验证码失败: {e}", "error")
            return False

    def _get_verification_code(self, timeout: Optional[int] = None) -> Optional[str]:
        """获取验证码"""
        try:
            self._log(f"正在等待邮箱 {self.email} 的验证码...")

            effective_timeout = timeout if timeout is not None else self.otp_timeout
            email_id = self.email_info.get("service_id") if self.email_info else None
            code = self.email_service.get_verification_code(
                email=self.email,
                email_id=email_id,
                timeout=effective_timeout,
                pattern=OTP_CODE_PATTERN,
                otp_sent_at=self._otp_sent_at,
            )

            if code:
                self._log(f"成功获取验证码: {code}")
                return code
            else:
                self._log("等待验证码超时", "error")
                return None

        except Exception as e:
            self._log(f"获取验证码失败: {e}", "error")
            return None

    def _validate_verification_code(self, code: str) -> bool:
        """验证验证码"""
        try:
            code_body = f'{{"code":"{code}"}}'

            response = self.session.post(
                OPENAI_API_ENDPOINTS["validate_otp"],
                headers={
                    "referer": "https://auth.openai.com/email-verification",
                    "accept": "application/json",
                    "content-type": "application/json",
                },
                data=code_body,
            )

            self._log(f"验证码校验状态: {response.status_code}")
            if response.status_code != 200:
                self._log(f"验证码校验响应: {response.text[:300]}", "warning")
            else:
                # 解析响应，提取 workspace/continue 信息
                try:
                    data = response.json()
                    self._log(f"验证码校验响应 keys: {sorted(data.keys())[:10]}")
                    ws = self._extract_workspace_id_from_payload(data)
                    if ws and not self._workspace_id_hint:
                        self._workspace_id_hint = ws
                        self._log(f"验证码响应提供 Workspace ID: {ws}")
                    cu = self._extract_continue_url_from_payload(data)
                    if cu and not self._continue_url_hint:
                        self._continue_url_hint = cu
                        self._log("验证码响应提供 Continue URL")
                except Exception:
                    pass
            return response.status_code == 200

        except Exception as e:
            self._log(f"验证验证码失败: {e}", "error")
            return False

    def _create_user_account(self) -> bool:
        """创建用户账户"""
        try:
            user_info = generate_random_user_info()
            self._log(f"生成用户信息: {user_info['name']}, 生日: {user_info['birthdate']}")
            create_account_body = json.dumps(user_info)

            response = self.session.post(
                OPENAI_API_ENDPOINTS["create_account"],
                headers={
                    "referer": "https://auth.openai.com/about-you",
                    "accept": "application/json",
                    "content-type": "application/json",
                },
                data=create_account_body,
            )

            self._log(f"账户创建状态: {response.status_code}")

            if response.status_code != 200:
                self._log(f"账户创建失败: {response.text[:200]}", "warning")
                return False

            try:
                payload = response.json()
            except Exception:
                payload = {}

            if isinstance(payload, dict):
                self._create_account_data = payload
                workspace_id = self._extract_workspace_id_from_payload(payload)
                continue_url = self._extract_continue_url_from_payload(payload)
                if workspace_id and not self._workspace_id_hint:
                    self._workspace_id_hint = workspace_id
                    self._log(f"账户创建响应提供 Workspace ID: {workspace_id}")
                if continue_url:
                    self._continue_url_hint = continue_url
                    self._log("账户创建响应提供 Continue URL")
                if not workspace_id and not continue_url:
                    self._log(
                        f"账户创建响应未直接提供 workspace/continue 信息，keys={sorted(payload.keys())[:12]}",
                        "warning",
                    )

            return True

        except Exception as e:
            self._log(f"创建账户失败: {e}", "error")
            return False

    @staticmethod
    def _extract_workspace_id_from_payload(payload: Any) -> Optional[str]:
        """从常见 JSON 结构中提取 Workspace ID。"""
        if isinstance(payload, dict):
            for key in ("workspace_id", "workspaceId"):
                value = str(payload.get(key) or "").strip()
                if value:
                    return value

            for key in ("workspace", "default_workspace", "active_workspace", "selected_workspace"):
                nested = payload.get(key)
                if isinstance(nested, dict):
                    value = str(nested.get("id") or nested.get("workspace_id") or nested.get("workspaceId") or "").strip()
                    if value:
                        return value

            workspaces = payload.get("workspaces")
            if isinstance(workspaces, list):
                for item in workspaces:
                    if isinstance(item, dict):
                        value = str(item.get("id") or item.get("workspace_id") or item.get("workspaceId") or "").strip()
                        if value:
                            return value
            elif isinstance(workspaces, dict):
                value = RegistrationEngine._extract_workspace_id_from_payload(workspaces)
                if value:
                    return value

            orgs = payload.get("orgs")
            if isinstance(orgs, dict):
                data = orgs.get("data")
                if isinstance(data, list):
                    for item in data:
                        if isinstance(item, dict):
                            value = str(item.get("id") or item.get("workspace_id") or "").strip()
                            if value:
                                return value

            for nested in payload.values():
                value = RegistrationEngine._extract_workspace_id_from_payload(nested)
                if value:
                    return value

        elif isinstance(payload, list):
            for item in payload:
                value = RegistrationEngine._extract_workspace_id_from_payload(item)
                if value:
                    return value

        return None

    @staticmethod
    def _extract_continue_url_from_payload(payload: Any) -> Optional[str]:
        """从常见 JSON 结构中提取 Continue URL。"""
        if isinstance(payload, dict):
            for key in ("continue_url", "continueUrl", "redirect_url", "redirectUrl"):
                value = str(payload.get(key) or "").strip()
                if value.startswith("http"):
                    return value
            for nested in payload.values():
                value = RegistrationEngine._extract_continue_url_from_payload(nested)
                if value:
                    return value
        elif isinstance(payload, list):
            for item in payload:
                value = RegistrationEngine._extract_continue_url_from_payload(item)
                if value:
                    return value
        return None

    @staticmethod
    def _decode_cookie_json_candidates(cookie_value: str) -> list[dict]:
        """尽量从 Cookie 各段中解出 JSON，兼容 JSON / JWT / JWE 风格。"""
        import base64
        import json as json_module

        raw = str(cookie_value or "").strip()
        if not raw:
            return []

        decoded_values = [raw]
        unquoted = unquote(raw)
        if unquoted and unquoted != raw:
            decoded_values.append(unquoted)

        candidates: list[dict] = []
        seen: set[str] = set()

        for value in decoded_values:
            parts = [value]
            if "." in value:
                parts.extend(part for part in value.split(".") if part)

            for part in parts:
                text = part.strip()
                if not text:
                    continue

                parsed = None
                if text.startswith("{") and text.endswith("}"):
                    try:
                        parsed = json_module.loads(text)
                    except Exception:
                        parsed = None
                else:
                    try:
                        pad = "=" * ((4 - (len(text) % 4)) % 4)
                        decoded = base64.urlsafe_b64decode((text + pad).encode("ascii"))
                        parsed = json_module.loads(decoded.decode("utf-8"))
                    except Exception:
                        parsed = None

                if isinstance(parsed, dict):
                    fingerprint = json.dumps(parsed, sort_keys=True, ensure_ascii=True)
                    if fingerprint not in seen:
                        seen.add(fingerprint)
                        candidates.append(parsed)

        return candidates

    def _iter_session_cookies(self) -> list[tuple[str, str]]:
        """安全遍历当前会话 Cookie。"""
        if not self.session:
            return []
        try:
            return [(str(name), str(value)) for name, value in self.session.cookies.items()]
        except Exception:
            pass
        try:
            return [(str(cookie.name), str(cookie.value)) for cookie in self.session.cookies]
        except Exception:
            return []

    def _get_workspace_id(self) -> Optional[str]:
        """获取 Workspace ID"""
        try:
            if self._workspace_id_hint:
                self._log(f"Workspace ID: {self._workspace_id_hint} (cached)")
                return self._workspace_id_hint

            if self._create_account_data:
                workspace_id = self._extract_workspace_id_from_payload(self._create_account_data)
                if workspace_id:
                    self._workspace_id_hint = workspace_id
                    self._log(f"Workspace ID: {workspace_id} (from create_account)")
                    return workspace_id

            cookies = self._iter_session_cookies()
            if not cookies:
                self._log("当前会话里没有可用 Cookie", "error")
                return None

            cookie_errors: list[str] = []
            for cookie_name, cookie_value in cookies:
                if not any(token in cookie_name.lower() for token in ("auth", "session", "oai", "next-auth")):
                    continue

                payloads = self._decode_cookie_json_candidates(cookie_value)
                if not payloads:
                    cookie_errors.append(f"{cookie_name}: no-decodable-json")
                    continue

                for payload in payloads:
                    workspace_id = self._extract_workspace_id_from_payload(payload)
                    if workspace_id:
                        self._workspace_id_hint = workspace_id
                        self._log(f"Workspace ID: {workspace_id} (from cookie {cookie_name})")
                        continue_url = self._extract_continue_url_from_payload(payload)
                        if continue_url and not self._continue_url_hint:
                            self._continue_url_hint = continue_url
                        return workspace_id

                    continue_url = self._extract_continue_url_from_payload(payload)
                    if continue_url and not self._continue_url_hint:
                        self._continue_url_hint = continue_url
                        self._log(f"Cookie {cookie_name} 提供 Continue URL")

                cookie_errors.append(f"{cookie_name}: missing-workspace")

            if self._continue_url_hint:
                self._log("未解析到 Workspace ID，但已拿到 Continue URL，可继续后续流程", "warning")
                return None

            if cookie_errors:
                self._log(f"Workspace 信息缺失，cookie 检查结果: {'; '.join(cookie_errors[:5])}", "error")
                return None

            self._log("未在授权 Cookie 中找到可用的 workspace 信息", "error")
            return None

        except Exception as e:
            self._log(f"获取 Workspace ID 失败: {e}", "error")
            return None

    def _fetch_workspace_id_from_profile(self, access_token: str) -> Optional[str]:
        """在 OAuth 完成后从 profile 接口补取 Workspace ID。"""
        token = str(access_token or "").strip()
        if not token:
            return None
        try:
            response = cffi_requests.get(
                "https://chatgpt.com/backend-api/me",
                headers={
                    "authorization": f"Bearer {token}",
                    "accept": "application/json",
                    "user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36",
                },
                proxies=self.http_client.proxies,
                timeout=20,
                impersonate="chrome124",
            )
            if response.status_code != 200:
                self._log(f"profile 补取 Workspace ID 失败: HTTP {response.status_code}", "warning")
                return None

            payload = response.json()
            workspace_id = self._extract_workspace_id_from_payload(payload)
            if workspace_id:
                self._workspace_id_hint = workspace_id
                self._log(f"Workspace ID: {workspace_id} (from profile)")
                return workspace_id

            self._log("profile 接口未返回可解析的 Workspace ID", "warning")
            return None
        except Exception as e:
            self._log(f"profile 补取 Workspace ID 异常: {e}", "warning")
            return None

    def _select_workspace(self, workspace_id: str) -> Optional[str]:
        """选择 Workspace"""
        try:
            select_body = f'{{"workspace_id":"{workspace_id}"}}'

            response = self.session.post(
                OPENAI_API_ENDPOINTS["select_workspace"],
                headers={
                    "referer": "https://auth.openai.com/sign-in-with-chatgpt/codex/consent",
                    "content-type": "application/json",
                },
                data=select_body,
            )

            if response.status_code != 200:
                self._log(f"选择 workspace 失败: {response.status_code}", "error")
                self._log(f"响应: {response.text[:200]}", "warning")
                return None

            continue_url = str((response.json() or {}).get("continue_url") or "").strip()
            if not continue_url:
                self._log("workspace/select 响应里缺少 continue_url", "error")
                return None

            self._log(f"Continue URL: {continue_url[:100]}...")
            return continue_url

        except Exception as e:
            self._log(f"选择 Workspace 失败: {e}", "error")
            return None

    def _handle_add_phone_http(self, session, device_id, common_h, nav_h, _dd_trace_fn) -> Optional[str]:
        """纯 HTTP 处理 add-phone：HeroSMS 买号码 -> 提交 -> 等验证码 -> 验证。

        Returns: 验证通过后的 continue_url，失败返回 None。
        """
        import base64
        from .phone_service import HeroSMSClient, NoNumbersError

        OAUTH_ISSUER = "https://auth.openai.com"
        api_key = str(self.extra.get("hero_sms_api_key", "") or "").strip()
        if not api_key:
            mail_provider = str(self.extra.get("mail_provider", "") or "").strip()
            if mail_provider == "hotmail_graph":
                self._log("[add-phone] Hotmail 模式不做手机验证，跳过", "warning")
            else:
                self._log("[HeroSMS] hero_sms_api_key 未配置", "error")
            return None

        client = HeroSMSClient(api_key=api_key)
        country = int(self.extra.get("hero_sms_country", 52))
        service = str(self.extra.get("hero_sms_service", "dr") or "dr").strip()
        otp_timeout = int(self.extra.get("hero_sms_otp_timeout", 120))

        activation_id = None
        try:
            # 1. 买号码
            self._log(f"[HeroSMS] 购买号码 (服务={service}, 国家={country})...")
            activation_id, phone = client.get_number(service=service, country=country)
            phone_with_plus = f"+{phone}" if not phone.startswith("+") else phone
            self._log(f"[HeroSMS] 号码: {phone_with_plus} ($0.05)")
            client.mark_ready(activation_id)

            # 2. 提交号码到 OpenAI
            h = dict(common_h)
            h["referer"] = f"{OAUTH_ISSUER}/add-phone"
            h["oai-device-id"] = device_id
            _dd_trace_fn(h)
            resp = session.post(
                f"{OAUTH_ISSUER}/api/accounts/add-phone/send",
                json={"phone_number": phone_with_plus},
                headers=h, timeout=30, verify=False,
            )
            self._log(f"[HeroSMS] add-phone/send: {resp.status_code}")
            if resp.status_code != 200:
                self._log(f"[HeroSMS] 提交号码失败: {resp.text[:150]}", "error")
                client.cancel(activation_id)
                return None

            # 3. 检查是否走 WhatsApp（如果是则无法接收）
            channel = "sms"
            cookie_val = session.cookies.get("oai-client-auth-session")
            if cookie_val:
                try:
                    part = cookie_val.split(".")[0]
                    part += "=" * (4 - len(part) % 4)
                    sd = json.loads(base64.urlsafe_b64decode(part))
                    channel = str(sd.get("phone_verification_channel", "sms")).strip().lower() or "sms"
                except Exception:
                    pass
            if channel != "sms":
                self._log(f"[HeroSMS] 验证通道是 {channel}（非 SMS），无法接收", "error")
                client.cancel(activation_id)
                return None

            # 4. 轮询等待 SMS 验证码
            self._log(f"[HeroSMS] 等待 SMS 验证码（最多 {otp_timeout}s）...")
            sms_code = None
            poll_deadline = time.time() + otp_timeout
            while time.time() < poll_deadline:
                status, code = client.get_status(activation_id)
                if code:
                    sms_code = code
                    break
                if status == "STATUS_CANCEL":
                    break
                self._log(f"[HeroSMS] 轮询: {status}")
                time.sleep(5)

            if not sms_code:
                self._log("[HeroSMS] 超时未收到验证码", "error")
                client.cancel(activation_id)
                return None

            # 5. 提交验证码到 OpenAI
            self._log(f"[HeroSMS] 验证码: {sms_code}")
            h2 = dict(common_h)
            h2["referer"] = f"{OAUTH_ISSUER}/phone-verification"
            h2["oai-device-id"] = device_id
            _dd_trace_fn(h2)
            resp2 = session.post(
                f"{OAUTH_ISSUER}/api/accounts/phone-otp/validate",
                json={"code": sms_code},
                headers=h2, timeout=30, verify=False,
            )
            self._log(f"[HeroSMS] phone-otp/validate: {resp2.status_code}")
            if resp2.status_code != 200:
                self._log(f"[HeroSMS] 验证码验证失败: {resp2.text[:150]}", "error")
                client.cancel(activation_id)
                return None

            # 6. 成功
            client.complete(activation_id)
            try:
                result_data = resp2.json()
                new_url = result_data.get("continue_url", "")
                self._log("[HeroSMS] 手机验证通过!")
                return new_url or f"{OAUTH_ISSUER}/sign-in-with-chatgpt/codex/consent"
            except Exception:
                return f"{OAUTH_ISSUER}/sign-in-with-chatgpt/codex/consent"

        except NoNumbersError:
            self._log(f"[HeroSMS] 暂无号码", "error")
            return None
        except Exception as e:
            self._log(f"[HeroSMS] 异常: {e}", "error")
            if activation_id:
                try:
                    client.cancel(activation_id)
                except Exception:
                    pass
            return None

    def _http_login_for_token(self) -> Optional[Dict[str, Any]]:
        """纯 HTTP 方式执行 Codex CLI OAuth 登录获取 token。

        使用注册时的代理 + curl_cffi，遇到 add-phone 通过 HeroSMS 自动完成手机验证。
        """
        from .oauth import generate_oauth_url, submit_callback_url
        from .constants import OAUTH_CLIENT_ID, OAUTH_REDIRECT_URI, OAUTH_SCOPE, OAUTH_TOKEN_URL, OPENAI_API_ENDPOINTS
        from .sentinel_token import build_sentinel_token
        OAUTH_ISSUER = "https://auth.openai.com"

        # 随机 Chrome 指纹
        _profiles = [
            ("chrome131", '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"'),
            ("chrome133a", '"Not(A:Brand";v="99", "Google Chrome";v="133", "Chromium";v="133"'),
        ]
        imp, sec_ch_ua = random.choice(_profiles)
        ua = f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{imp.replace('chrome','').replace('a','')}.0.0.0 Safari/537.36"

        common_h = {
            "accept": "application/json",
            "accept-language": "en-US,en;q=0.9",
            "content-type": "application/json",
            "origin": OAUTH_ISSUER,
            "user-agent": ua,
            "sec-ch-ua": sec_ch_ua,
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-origin",
        }
        nav_h = {
            "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "accept-language": "en-US,en;q=0.9",
            "user-agent": ua,
            "sec-ch-ua": sec_ch_ua,
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
            "sec-fetch-dest": "document",
            "sec-fetch-mode": "navigate",
            "sec-fetch-site": "same-origin",
            "sec-fetch-user": "?1",
            "upgrade-insecure-requests": "1",
        }

        def _dd_trace(h):
            h["x-datadog-trace-id"] = str(random.getrandbits(64))
            h["x-datadog-parent-id"] = str(random.getrandbits(64))
            h["x-datadog-origin"] = "rum"
            h["x-datadog-sampling-priority"] = "1"

        # ---- 1. 创建 session（curl_cffi + 代理，遇到 add-phone 用 HeroSMS） ----
        self._log(f"L1. 初始化 session (curl_cffi, 指纹: {imp})...")
        session = cffi_requests.Session(impersonate=imp)
        if self.proxy_url:
            session.proxies = {"http": self.proxy_url, "https": self.proxy_url}
        did = str(uuid.uuid4())
        session.cookies.set("oai-did", did, domain=".auth.openai.com")
        session.cookies.set("oai-did", did, domain="auth.openai.com")

        oauth = generate_oauth_url(
            redirect_uri=OAUTH_REDIRECT_URI, scope=OAUTH_SCOPE, client_id=OAUTH_CLIENT_ID,
            login_hint=self.email, screen_hint="login",
        )

        # ---- 2. GET /oauth/authorize（403 重试） ----
        self._log("L2. GET /oauth/authorize...")
        for attempt in range(4):
            try:
                if attempt > 0:
                    backoff = 3 * (2 ** (attempt - 1)) + random.uniform(1, 3)
                    self._log(f"重试 {attempt}/3, 等待 {backoff:.1f}s...")
                    time.sleep(backoff)
                    # 换指纹重建 session
                    imp2, sec2 = random.choice(_profiles)
                    session = cffi_requests.Session(impersonate=imp2)
                    if self.proxy_url:
                        session.proxies = {"http": self.proxy_url, "https": self.proxy_url}
                    session.cookies.set("oai-did", did, domain=".auth.openai.com")
                    session.cookies.set("oai-did", did, domain="auth.openai.com")
                resp = session.get(oauth.auth_url, headers=nav_h, allow_redirects=True, timeout=30)
                self._log(f"状态: {resp.status_code}")
                if resp.status_code != 403:
                    break
            except Exception as e:
                self._log(f"authorize 失败: {e}", "error")
                if attempt == 3:
                    return None

        # ---- 3. POST authorize/continue ----
        self._log(f"L3. 提交邮箱...")
        h = dict(common_h)
        h["referer"] = f"{OAUTH_ISSUER}/log-in"
        h["oai-device-id"] = did
        _dd_trace(h)
        sen = build_sentinel_token(session, did, flow="authorize_continue")
        if sen:
            h["openai-sentinel-token"] = sen
        resp = session.post(f"{OAUTH_ISSUER}/api/accounts/authorize/continue",
            json={"username": {"kind": "email", "value": self.email}},
            headers=h, verify=False, timeout=30)
        self._log(f"邮箱提交: {resp.status_code}")
        if resp.status_code != 200:
            self._log(f"失败: {resp.text[:200]}", "error")
            return None

        # ---- 4. POST password/verify ----
        self._log("L4. 提交密码...")
        h["referer"] = f"{OAUTH_ISSUER}/log-in/password"
        _dd_trace(h)
        sen = build_sentinel_token(session, did, flow="password_verify")
        if sen:
            h["openai-sentinel-token"] = sen
        resp = session.post(f"{OAUTH_ISSUER}/api/accounts/password/verify",
            json={"password": self.password},
            headers=h, verify=False, timeout=30, allow_redirects=False)
        self._log(f"密码验证: {resp.status_code}")
        if resp.status_code != 200:
            self._log(f"失败: {resp.text[:300]}", "error")
            return None
        continue_url = ""
        page_type = ""
        try:
            data = resp.json()
            continue_url = data.get("continue_url", "")
            page_type = data.get("page", {}).get("type", "")
            self._log(f"page_type={page_type}, has_url={bool(continue_url)}")
        except Exception:
            pass

        # ---- 5. (可选) 邮箱 OTP ----
        if page_type == "email_otp_verification" or "email-verification" in continue_url:
            self._log("L5. 邮箱 OTP 验证...")
            self._otp_sent_at = time.time()
            otp_ok = False
            deadline = time.time() + 120
            while time.time() < deadline:
                code = self._get_verification_code(timeout=10)
                if not code:
                    time.sleep(2)
                    continue
                if code in self._used_otp_codes:
                    continue
                self._log(f"尝试: {code}")
                self._used_otp_codes.add(code)
                sen = build_sentinel_token(session, did, flow="email_otp_validate")
                oh = dict(common_h)
                oh["referer"] = f"{OAUTH_ISSUER}/email-verification"
                oh["oai-device-id"] = did
                _dd_trace(oh)
                if sen:
                    oh["openai-sentinel-token"] = sen
                r = session.post(f"{OAUTH_ISSUER}/api/accounts/email-otp/validate",
                    json={"code": code}, headers=oh, verify=False, timeout=30)
                if r.status_code == 200:
                    self._log(f"验证码 {code} 通过!")
                    try:
                        d = r.json()
                        continue_url = d.get("continue_url", continue_url)
                        page_type = d.get("page", {}).get("type", "")
                    except Exception:
                        pass
                    otp_ok = True
                    break
                else:
                    self._log(f"验证码 {code} 失败: {r.status_code}")
                time.sleep(2)
            if not otp_ok:
                self._log("OTP 超时", "error")
                return None

        if not continue_url:
            self._log("无 continue_url", "error")
            return None

        # ---- 5.5 add-phone 手机验证 ----
        if "add-phone" in continue_url:
            self._log("15-L5.5. 检测到 add-phone，启动手机验证...")
            phone_result = self._handle_add_phone_http(session, did, common_h, nav_h, _dd_trace)
            if phone_result:
                continue_url = phone_result
            else:
                return None

        # ---- 5.6 about-you ----
        if "about-you" in continue_url:
            self._log("处理 about-you...")
            ah = dict(nav_h)
            ah["referer"] = f"{OAUTH_ISSUER}/email-verification"
            ra = session.get(f"{OAUTH_ISSUER}/about-you", headers=ah, verify=False, timeout=30, allow_redirects=True)
            if "consent" in ra.url or "organization" in ra.url:
                continue_url = ra.url
            else:
                from .constants import generate_random_user_info
                ui = generate_random_user_info()
                ch = dict(common_h)
                ch["referer"] = f"{OAUTH_ISSUER}/about-you"
                ch["oai-device-id"] = did
                _dd_trace(ch)
                sen = build_sentinel_token(session, did, flow="oauth_create_account")
                if sen:
                    ch["openai-sentinel-token"] = sen
                cr = session.post(f"{OAUTH_ISSUER}/api/accounts/create_account",
                    json=ui, headers=ch, verify=False, timeout=30)
                if cr.status_code == 200:
                    try:
                        continue_url = cr.json().get("continue_url", continue_url)
                    except Exception:
                        pass
                elif "already" in cr.text.lower():
                    continue_url = f"{OAUTH_ISSUER}/sign-in-with-chatgpt/codex/consent"

        if "consent" in page_type:
            continue_url = f"{OAUTH_ISSUER}/sign-in-with-chatgpt/codex/consent"

        # ---- 6. consent 多步流程（完全参考 codex-oauth-loop） ----
        self._log("L6. consent 流程...")
        if continue_url.startswith("/"):
            continue_url = f"{OAUTH_ISSUER}{continue_url}"

        def _code_from_url(url):
            if not url or "code=" not in url:
                return None
            try:
                return parse_qs(urlparse(url).query).get("code", [None])[0]
            except Exception:
                return None

        def _follow_code(s, url, depth=10):
            if depth <= 0:
                return None
            try:
                r = s.get(url, headers=nav_h, verify=False, timeout=15, allow_redirects=False)
                if r.status_code in (301, 302, 303, 307, 308):
                    loc = r.headers.get("Location", "")
                    c = _code_from_url(loc)
                    if c:
                        return c
                    if loc.startswith("/"):
                        loc = f"{OAUTH_ISSUER}{loc}"
                    return _follow_code(s, loc, depth - 1)
                elif r.status_code == 200:
                    return _code_from_url(r.url)
            except Exception as e:
                m = re.search(r'(https?://localhost[^\s\'"]+)', str(e))
                if m:
                    return _code_from_url(m.group(1))
            return None

        auth_code = None

        # 6a. GET consent
        self._log("  6a. GET consent...")
        try:
            r = session.get(continue_url, headers=nav_h, verify=False, timeout=30, allow_redirects=False)
            if r.status_code in (301, 302, 303, 307, 308):
                loc = r.headers.get("Location", "")
                auth_code = _code_from_url(loc) or _follow_code(session, loc)
            elif r.status_code == 200:
                auth_code = _code_from_url(r.url)
        except Exception as e:
            m = re.search(r'(https?://localhost[^\s\'"]+)', str(e))
            if m:
                auth_code = _code_from_url(m.group(1))
        if auth_code:
            self._log(f"  6a 获取到 code")

        # 6b. 解码 cookie → workspace/select → organization/select
        if not auth_code:
            self._log("  6b. workspace/select...")
            ws_id = None
            val = session.cookies.get("oai-client-auth-session")
            if val:
                try:
                    part = val.split(".")[0]
                    part += "=" * (4 - len(part) % 4)
                    sd = json.loads(base64.urlsafe_b64decode(part))
                    wss = sd.get("workspaces", [])
                    if wss:
                        ws_id = wss[0].get("id")
                        self._log(f"  workspace_id: {ws_id}")
                except Exception:
                    pass

            if ws_id:
                wh = dict(common_h)
                wh["referer"] = continue_url
                wh["oai-device-id"] = did
                _dd_trace(wh)
                wr = session.post(f"{OAUTH_ISSUER}/api/accounts/workspace/select",
                    json={"workspace_id": ws_id}, headers=wh, verify=False, timeout=30, allow_redirects=False)
                self._log(f"  workspace/select: {wr.status_code}")
                if wr.status_code in (301, 302, 303, 307, 308):
                    auth_code = _code_from_url(wr.headers.get("Location", "")) or _follow_code(session, wr.headers.get("Location", ""))
                elif wr.status_code == 200:
                    try:
                        wd = wr.json()
                        wn = wd.get("continue_url", "")
                        # organization/select
                        orgs = wd.get("data", {}).get("orgs", [])
                        if orgs:
                            oid = orgs[0].get("id")
                            pid = (orgs[0].get("projects") or [{}])[0].get("id") if orgs[0].get("projects") else None
                            if oid:
                                self._log(f"  6c. organization/select (org={oid})...")
                                ob = {"org_id": oid}
                                if pid:
                                    ob["project_id"] = pid
                                oh2 = dict(common_h)
                                oh2["referer"] = wn or continue_url
                                oh2["oai-device-id"] = did
                                _dd_trace(oh2)
                                orr = session.post(f"{OAUTH_ISSUER}/api/accounts/organization/select",
                                    json=ob, headers=oh2, verify=False, timeout=30, allow_redirects=False)
                                self._log(f"  org/select: {orr.status_code}")
                                if orr.status_code in (301, 302, 303, 307, 308):
                                    auth_code = _code_from_url(orr.headers.get("Location", "")) or _follow_code(session, orr.headers.get("Location", ""))
                                elif orr.status_code == 200:
                                    on = orr.json().get("continue_url", "")
                                    if on:
                                        fn = on if on.startswith("http") else f"{OAUTH_ISSUER}{on}"
                                        auth_code = _follow_code(session, fn)
                        elif wn:
                            fn = wn if wn.startswith("http") else f"{OAUTH_ISSUER}{wn}"
                            auth_code = _follow_code(session, fn)
                    except Exception as e:
                        self._log(f"  解析失败: {e}", "warning")
                if auth_code:
                    self._log(f"  6b/c 获取到 code")

        # 6d. 备用: allow_redirects=True
        if not auth_code:
            self._log("  6d. 备用策略...")
            try:
                r = session.get(continue_url, headers=nav_h, verify=False, timeout=30, allow_redirects=True)
                auth_code = _code_from_url(r.url)
                if not auth_code and r.history:
                    for rr in r.history:
                        auth_code = _code_from_url(rr.headers.get("Location", ""))
                        if auth_code:
                            break
            except Exception as e:
                m = re.search(r'(https?://localhost[^\s\'"]+)', str(e))
                if m:
                    auth_code = _code_from_url(m.group(1))

        if not auth_code:
            self._log("未获取到 code", "error")
            return None
        self._log(f"获取到 code: {auth_code[:20]}...")

        # ---- 7. PKCE token 交换 ----
        self._log("L7. PKCE token 交换...")
        callback_url = f"{OAUTH_REDIRECT_URI}?code={quote(auth_code)}&state={oauth.state}"
        try:
            result_json = submit_callback_url(
                callback_url=callback_url, expected_state=oauth.state,
                code_verifier=oauth.code_verifier, redirect_uri=OAUTH_REDIRECT_URI,
                client_id=OAUTH_CLIENT_ID, token_url=OAUTH_TOKEN_URL, proxy_url=self.proxy_url,
            )
            token_info = json.loads(result_json)
            self._log("PKCE token 交换成功!")
            return token_info
        except Exception as e:
            self._log(f"PKCE 交换失败: {e}", "error")
            return None

    def run(self) -> RegistrationResult:
        """
        执行完整的注册流程

        支持已注册账号自动登录：
        - 如果检测到邮箱已注册，自动切换到登录流程
        - 已注册账号跳过：设置密码、发送验证码、创建用户账户
        - 共用步骤：获取验证码、验证验证码、Workspace 和 OAuth 回调

        Returns:
            RegistrationResult: 注册结果
        """
        result = RegistrationResult(success=False, logs=self.logs)

        try:
            self._log("=" * 60)
            self._log("开始注册流程")
            self._log("=" * 60)

            # 1. 检查 IP 地理位置
            self._log("1. [代理] 检查 IP 地理位置...")
            ip_ok, location = self._check_ip_location()
            if not ip_ok:
                ip_error = getattr(self.http_client, "last_ip_check_error", "") or ""
                detail = location or ip_error or "unknown"
                result.error_message = f"IP 检查失败: {detail}"
                self._log(f"IP 检查失败: {detail}", "error")
                return result

            self._log(f"IP 位置: {location}")

            # 2. 创建邮箱
            self._log("2. [直连] 创建邮箱...")
            if not self._create_email():
                result.error_message = "创建邮箱失败"
                return result

            result.email = self.email

            # 3. 初始化会话
            self._log("3. [代理] 初始化会话...")
            if not self._init_session():
                result.error_message = "初始化会话失败"
                return result

            # 4. 开始 OAuth 流程
            self._log("4. [代理] 开始 OAuth 授权流程...")
            if not self._start_oauth():
                result.error_message = "开始 OAuth 流程失败"
                return result

            # 5. 获取 Device ID
            self._log("5. [代理] 获取 Device ID...")
            did = self._get_device_id()
            if not did:
                result.error_message = "获取 Device ID 失败"
                return result
            self._did = did

            # 6. 检查 Sentinel 拦截
            self._log("6. [代理→直连回退] 检查 Sentinel...")
            sen_token = self._check_sentinel(did, flow="authorize_continue")
            if sen_token:
                self._log("Sentinel 检查通过")
                self._sen_token = sen_token
            else:
                self._log("Sentinel 检查失败或未启用", "warning")

            # 7. 提交注册表单 + 解析响应判断账号状态
            self._log("7. [代理] 提交注册表单...")
            signup_result = self._submit_signup_form(did, sen_token)
            if not signup_result.success:
                result.error_message = f"提交注册表单失败: {signup_result.error_message}"
                return result

            # 8. [已注册账号跳过] 注册密码
            if self._is_existing_account:
                self._log("8. [已注册账号] 跳过密码设置，OTP 已自动发送")
            else:
                self._log("8. [代理] 注册密码...")
                password_ok, password = self._register_password()
                if not password_ok:
                    result.error_message = "注册密码失败"
                    return result

            # 9. [已注册账号跳过] 发送验证码
            if self._is_existing_account:
                self._log("9. [已注册账号] 跳过发送验证码，使用自动发送的 OTP")
                # 已注册账号的 OTP 在提交表单时已自动发送，记录时间戳
                self._otp_sent_at = time.time()
            else:
                self._log("9. [代理] 发送验证码...")
                if not self._send_verification_code():
                    result.error_message = "发送验证码失败"
                    return result

            # 10. 获取验证码
            self._log("10. [直连] 等待验证码...")
            code = self._get_verification_code()
            if not code:
                result.error_message = "获取验证码失败"
                return result
            self._used_otp_codes.add(code)  # 记录已见验证码，登录验证时跳过

            # 11. 验证验证码
            self._log("11. [代理] 验证验证码...")
            if not self._validate_verification_code(code):
                result.error_message = "验证验证码失败"
                return result

            # 12. [已注册账号跳过] 创建用户账户
            if self._is_existing_account:
                self._log("12. [已注册账号] 跳过创建用户账户")
            else:
                self._log("12. [代理] 创建用户账户...")
                if not self._create_user_account():
                    result.error_message = "创建用户账户失败"
                    return result

            # 15. 获取 token（纯 HTTP 登录，无代理）
            token_info = None
            self._log("15. [直连] 纯 HTTP 登录获取 token...")
            token_info = self._http_login_for_token()
            if token_info:
                self._did_login_verify = True
                self._log("token 获取成功!")

            if not token_info:
                self._log("未获得 token，保存账号", "warning")
                result.success = True
                result.password = self.password or ""
                result.source = "register"
                result.metadata = {
                    "email_service": self.email_service.service_type.value,
                    "proxy_used": self.proxy_url,
                    "registered_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                    "needs_token": True,
                }
                self._log("=" * 60)
                self._log("注册成功! (token 待获取)")
                self._log(f"邮箱: {result.email}")
                self._log(f"密码: {result.password[:3]}***")
                self._log("=" * 60)
                return result

            # 提取账户信息
            result.account_id = token_info.get("account_id", "")
            result.access_token = token_info.get("access_token", "")
            result.refresh_token = token_info.get("refresh_token", "")
            result.id_token = token_info.get("id_token", "")
            result.password = self.password or ""  # 保存密码（已注册账号为空）

            if not result.workspace_id:
                result.workspace_id = self._fetch_workspace_id_from_profile(result.access_token) or ""

            # 设置来源标记（add-phone 登录验证的账号本质上是本次注册的）
            if self._did_login_verify:
                result.source = "register"
            elif self._is_existing_account:
                result.source = "login"
            else:
                result.source = "register"

            # 尝试获取 session_token 从 cookie
            session_cookie = self.session.cookies.get("__Secure-next-auth.session-token")
            if session_cookie:
                self.session_token = session_cookie
                result.session_token = session_cookie
                self._log(f"获取到 Session Token")

            # 17. 完成
            self._log("=" * 60)
            if self._is_existing_account:
                self._log("登录成功! (已注册账号)")
            else:
                self._log("注册成功!")
            self._log(f"邮箱: {result.email}")
            self._log(f"Account ID: {result.account_id}")
            self._log(f"Workspace ID: {result.workspace_id}")
            self._log("=" * 60)

            result.success = True
            result.metadata = {
                "email_service": self.email_service.service_type.value,
                "proxy_used": self.proxy_url,
                "registered_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "is_existing_account": self._is_existing_account,
            }

            return result

        except Exception as e:
            self._log(f"注册过程中发生未预期错误: {e}", "error")
            result.error_message = str(e)
            return result

    def save_to_database(self, result: RegistrationResult) -> bool:
        """
        保存注册结果到数据库

        Args:
            result: 注册结果

        Returns:
            是否保存成功
        """
        if not result.success:
            return False

        return True  # 由 account_manager 统一处理存库
