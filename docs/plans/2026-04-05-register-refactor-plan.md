# 注册流程重构：纯 HTTP 获取 RT 实现计划

> **For Claude:** REQUIRED: Use superpowers:subagent-driven-development (if subagents available) or superpowers:executing-plans to implement this plan. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 重构 `_http_login_for_token` 加入 add-phone API 处理，删除死代码，实现注册 → 获取 RT → 推送 sub2api 全自动化。

**Architecture:** 注册（步骤 1-12）用代理 + curl_cffi 不变。步骤 15 用 `_http_login_for_token`（requests 库，无代理）完成 OAuth 登录 + add-phone 手机验证 + PKCE token 交换。步骤 16 推送 sub2api。

**Tech Stack:** Python, requests, HeroSMS API (SMS-Activate 兼容协议)

**Spec:** `docs/plans/2026-04-05-register-refactor-design.md`

---

## Chunk 1: 删除死代码 + 清理 run()

### Task 1: 删除死代码方法

**Files:**
- Modify: `platforms/chatgpt/register.py:827-923` (_follow_redirects)
- Modify: `platforms/chatgpt/register.py:1290-1624` (_playwright_auto_login)
- Modify: `platforms/chatgpt/register.py:1625-1728` (_playwright_visible_continue)
- Modify: `platforms/chatgpt/register.py:1730-1838` (_playwright_visible_login)
- Modify: `platforms/chatgpt/register.py:1840-1859` (_handle_oauth_callback)

- [ ] **Step 1: 删除 `_follow_redirects` 方法**
删除 L827-923（约 95 行）

- [ ] **Step 2: 删除 `_playwright_auto_login` 方法**
删除 L1290-1624（约 334 行）

- [ ] **Step 3: 删除 `_playwright_visible_continue` 方法**
删除对应行（约 104 行）

- [ ] **Step 4: 删除 `_playwright_visible_login` 方法**
删除对应行（约 109 行）

- [ ] **Step 5: 删除 `_handle_oauth_callback` 方法**
删除对应行（约 20 行）

- [ ] **Step 6: 验证删除后文件无语法错误**
Run: `python3 -c "from platforms.chatgpt.register import RegistrationEngine; print('OK')"`
Expected: OK

- [ ] **Step 7: Commit**
```bash
git add platforms/chatgpt/register.py
git commit -m "refactor: 删除 register.py 中 5 个未使用的方法（约 660 行）"
```

### Task 2: 清理 run() 方法

**Files:**
- Modify: `platforms/chatgpt/register.py` (run 方法)

- [ ] **Step 1: 删除步骤 13-14（workspace/select）**
删除 `run()` 中步骤 13（获取 Workspace ID）和步骤 14（选择 Workspace）的代码块，以及 `continue_url` 相关检查。

- [ ] **Step 2: 修改步骤 15 为调用 `_http_login_for_token`**
```python
# 15. 获取 token（纯 HTTP 登录，无代理）
token_info = None
self._log("15. 纯 HTTP 登录获取 token...")
token_info = self._http_login_for_token()
if token_info:
    self._did_login_verify = True
    self._log("token 获取成功!")
```

- [ ] **Step 3: 添加步骤 16 sub2api 推送**
在 token 获取成功后、return result 之前：
```python
# 16. 推送到 Sub2API（可选）
if result.access_token:
    self._auto_push_sub2api(result)
```

- [ ] **Step 4: 验证 run() 流程无语法错误**
Run: `python3 -c "from platforms.chatgpt.register import RegistrationEngine; print('OK')"`
Expected: OK

- [ ] **Step 5: Commit**
```bash
git add platforms/chatgpt/register.py
git commit -m "refactor: 清理 run() 方法，删除步骤 13-14，步骤 15 改用纯 HTTP"
```

---

## Chunk 2: 改造 _http_login_for_token 加入 add-phone

### Task 3: 在 L5.5 加入 add-phone API + HeroSMS

**Files:**
- Modify: `platforms/chatgpt/register.py` (_http_login_for_token 方法，约 L1100 处)

- [ ] **Step 1: 替换 L5.5 的 add-phone 绕过逻辑**
将当前的：
```python
if "add-phone" in continue_url:
    self._log("检测到 add-phone，尝试强制跳转 consent...")
    continue_url = f"{OAUTH_ISSUER}/sign-in-with-chatgpt/codex/consent"
```
替换为完整的 add-phone 处理：
```python
if "add-phone" in continue_url:
    self._log("15-L5.5. 检测到 add-phone，启动手机验证...")
    phone_result = self._handle_add_phone_http(session, did, common_h, nav_h, _dd_trace)
    if phone_result:
        continue_url = phone_result  # phone 验证后的 continue_url
    else:
        return None
```

- [ ] **Step 2: 实现 `_handle_add_phone_http` 方法**
在 `_http_login_for_token` 之前添加新方法：
```python
def _handle_add_phone_http(self, session, device_id, common_h, nav_h, _dd_trace_fn) -> Optional[str]:
    """纯 HTTP 处理 add-phone：HeroSMS 买号码 → 提交 → 等验证码 → 验证。
    
    Returns: 验证通过后的 continue_url，失败返回 None。
    """
    import json
    import base64
    from .phone_service import HeroSMSClient, NoNumbersError

    OAUTH_ISSUER = "https://auth.openai.com"
    api_key = str(self.extra.get("hero_sms_api_key", "") or "").strip()
    if not api_key:
        self._log("[HeroSMS] hero_sms_api_key 未配置", "error")
        return None

    client = HeroSMSClient(api_key=api_key)
    countries_str = str(self.extra.get("hero_sms_countries", "52,187") or "52,187").strip()
    countries = [int(c.strip()) for c in countries_str.split(",") if c.strip().isdigit()]
    max_attempts = int(self.extra.get("hero_sms_max_attempts", 3))
    otp_timeout = int(self.extra.get("hero_sms_otp_timeout", 120))

    for attempt in range(1, max_attempts + 1):
        for country in countries:
            activation_id = None
            try:
                self._log(f"[HeroSMS] 尝试 {attempt}/{max_attempts} 国家={country}...")
                activation_id, phone = client.get_number(service="dr", country=country)
                phone_with_plus = f"+{phone}" if not phone.startswith("+") else phone
                self._log(f"[HeroSMS] 号码: {phone_with_plus} (id={activation_id})")
                client.mark_ready(activation_id)

                # POST /api/accounts/add-phone/send
                h = dict(common_h)
                h["referer"] = f"{OAUTH_ISSUER}/add-phone"
                h["oai-device-id"] = device_id
                _dd_trace_fn(h)
                resp = session.post(
                    f"{OAUTH_ISSUER}/api/accounts/add-phone/send",
                    json={"phone_number": phone_with_plus},
                    headers=h, timeout=30,
                )
                self._log(f"[HeroSMS] add-phone/send: {resp.status_code}")
                if resp.status_code != 200:
                    self._log(f"[HeroSMS] 提交号码失败: {resp.text[:150]}")
                    client.cancel(activation_id)
                    continue

                # 检查 phone_verification_channel
                data = resp.json()
                channel = "sms"
                for cookie in session.cookies:
                    if cookie.name == "oai-client-auth-session":
                        try:
                            part = cookie.value.split(".")[0]
                            part += "=" * (4 - len(part) % 4)
                            sd = json.loads(base64.urlsafe_b64decode(part))
                            channel = str(sd.get("phone_verification_channel", "sms")).strip().lower() or "sms"
                        except Exception:
                            pass
                        break

                if channel != "sms":
                    self._log(f"[HeroSMS] 验证通道是 {channel}（非 SMS），换号码")
                    client.cancel(activation_id)
                    continue

                # 轮询等待 SMS 验证码
                self._log(f"[HeroSMS] 等待 SMS 验证码（最多 {otp_timeout}s）...")
                sms_code = None
                import time as _time
                poll_deadline = _time.time() + otp_timeout
                while _time.time() < poll_deadline:
                    status, code = client.get_status(activation_id)
                    if code:
                        sms_code = code
                        break
                    if status == "STATUS_CANCEL":
                        break
                    self._log(f"[HeroSMS] 轮询: {status}")
                    _time.sleep(5)

                if not sms_code:
                    self._log("[HeroSMS] 超时未收到验证码")
                    client.cancel(activation_id)
                    continue

                self._log(f"[HeroSMS] 验证码: {sms_code}")
                client.complete(activation_id)

                # POST /api/accounts/phone-otp/validate
                h2 = dict(common_h)
                h2["referer"] = f"{OAUTH_ISSUER}/phone-verification"
                h2["oai-device-id"] = device_id
                _dd_trace_fn(h2)
                resp2 = session.post(
                    f"{OAUTH_ISSUER}/api/accounts/phone-otp/validate",
                    json={"code": sms_code},
                    headers=h2, timeout=30,
                )
                self._log(f"[HeroSMS] phone-otp/validate: {resp2.status_code}")
                if resp2.status_code != 200:
                    self._log(f"[HeroSMS] 验证码验证失败: {resp2.text[:150]}")
                    continue

                # 提取验证后的 continue_url
                try:
                    result_data = resp2.json()
                    new_url = result_data.get("continue_url", "")
                    self._log(f"[HeroSMS] 手机验证通过!")
                    return new_url or f"{OAUTH_ISSUER}/sign-in-with-chatgpt/codex/consent"
                except Exception:
                    return f"{OAUTH_ISSUER}/sign-in-with-chatgpt/codex/consent"

            except NoNumbersError:
                self._log(f"[HeroSMS] 国家 {country} 暂无号码")
                continue
            except Exception as e:
                self._log(f"[HeroSMS] 异常: {e}")
                if activation_id:
                    try: client.cancel(activation_id)
                    except Exception: pass
                continue

    self._log("[HeroSMS] 所有尝试失败", "error")
    return None
```

- [ ] **Step 3: 验证语法**
Run: `python3 -c "from platforms.chatgpt.register import RegistrationEngine; print('OK')"`
Expected: OK

- [ ] **Step 4: Commit**
```bash
git add platforms/chatgpt/register.py
git commit -m "feat: _http_login_for_token 加入 add-phone API + HeroSMS 手机验证"
```

---

## Chunk 3: 清理 imports + 修复遗留问题

### Task 4: 清理文件顶部 imports 和遗留问题

**Files:**
- Modify: `platforms/chatgpt/register.py`

- [ ] **Step 1: 移除 `_http_login_for_token` 内的重复 imports**
`re`, `json`, `time` 已在文件顶部导入，方法内部不需要重复导入。保留 `requests as _requests`（只在此方法用）、`from .oauth import ...`、`from .sentinel_token import ...` 的方法级导入。

- [ ] **Step 2: 修复 `warnings.filterwarnings` 全局副作用**
将 `_http_login_for_token` 中的：
```python
warnings.filterwarnings("ignore", message="Unverified HTTPS")
```
改为在 `session.verify = False` 后不做全局修改（session 级别已够）。

- [ ] **Step 3: 密码日志脱敏**
将 `_register_password` 中的：
```python
self._log(f"使用预设密码: {password}")
self._log(f"自动生成密码: {password}")
```
改为：
```python
self._log(f"使用预设密码: {password[:3]}***")
self._log(f"自动生成密码: {password[:3]}***")
```

- [ ] **Step 4: 验证**
Run: `python3 -c "from platforms.chatgpt.register import RegistrationEngine; print('OK')"`
Expected: OK

- [ ] **Step 5: Commit**
```bash
git add platforms/chatgpt/register.py
git commit -m "fix: 清理 imports、密码脱敏、移除 warnings 全局副作用"
```

### Task 5: 确保 sub2api 推送集成

**Files:**
- Modify: `platforms/chatgpt/register.py` (run 方法)
- Check: `platforms/chatgpt/sub2api_push.py`
- Check: `application/tasks.py`

- [ ] **Step 1: 确认 `_auto_push_sub2api` 方法存在或添加**
检查 `run()` 中步骤 16 调用的方法是否存在。如果不存在，添加：
```python
def _auto_push_sub2api(self, result):
    """自动推送到 sub2api（配置了 sub2api_url 时）"""
    sub2api_url = str(self.extra.get("sub2api_url", "") or "").strip()
    if not sub2api_url:
        return
    try:
        from .sub2api_push import push_account
        self._log("16. 推送到 Sub2API...")
        push_account(
            api_url=sub2api_url,
            email=str(self.extra.get("sub2api_email", "") or "").strip(),
            password=str(self.extra.get("sub2api_password", "") or "").strip(),
            account_email=result.email,
            access_token=result.access_token,
            refresh_token=result.refresh_token,
            id_token=result.id_token,
            log_fn=self._log,
        )
    except Exception as e:
        self._log(f"[Sub2API] 推送失败: {e}", "warning")
```

- [ ] **Step 2: 验证**
Run: `python3 -c "from platforms.chatgpt.register import RegistrationEngine; print('OK')"`
Expected: OK

- [ ] **Step 3: Commit**
```bash
git add platforms/chatgpt/register.py
git commit -m "feat: run() 添加步骤 16 自动推送 sub2api"
```

---

## Chunk 4: 端到端验证

### Task 6: 端到端测试

- [ ] **Step 1: 重启服务器**
```bash
kill $(lsof -ti:8000) 2>/dev/null
sleep 1
cd /Users/hayden0x/Desktop/1\ Projects/program/other-projects/any-auto-register
python3 main.py --host 127.0.0.1 --port 8000 &
```

- [ ] **Step 2: 验证导入和启动**
```bash
curl -s http://127.0.0.1:8000/api/platforms | head -5
```
Expected: JSON 响应

- [ ] **Step 3: 前端触发一次注册**
从前端触发 ChatGPT 注册任务，观察日志是否按设计输出：
```
1-12: 注册步骤
15-L1 ~ L5: OAuth 登录
15-L5.5: [HeroSMS] add-phone 手机验证
15-L6: consent
15-L7: PKCE → RT
16: [Sub2API] 推送
```

- [ ] **Step 4: 确认 token 获取**
检查数据库中账号是否有 access_token 和 refresh_token。

- [ ] **Step 5: 最终 commit**
```bash
git add -A
git commit -m "test: 端到端验证通过"
```
