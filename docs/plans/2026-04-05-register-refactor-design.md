# ChatGPT 注册流程重构：纯 HTTP 获取 RT

## 目标

注册 → 获取 refresh_token → 推送 sub2api，全程纯 HTTP，不依赖 Playwright 浏览器。

## 架构

```
步骤 1-12:  注册（代理 + curl_cffi）           ← 不变
步骤 15:    _http_login_for_token（无代理 + requests）← 重构
  L1:       创建 session + PKCE
  L2:       GET /oauth/authorize（403 重试）
  L3:       POST /api/accounts/authorize/continue（邮箱 + sentinel）
  L4:       POST /api/accounts/password/verify（密码 + sentinel）
  L5:       POST /api/accounts/email-otp/validate（邮箱 OTP）
  L5.5:     如果 add-phone:
            → HeroSMS 买泰国号码（$0.05）
            → POST /api/accounts/add-phone/send  {"phone_number": "+66xxx"}
            → 检查 cookie 中 phone_verification_channel == "sms"
            → 轮询 HeroSMS 等 SMS 验证码
            → POST /api/accounts/phone-otp/validate  {"code": "204601"}
  L6:       consent 多步流程（workspace/select + organization/select）
  L7:       PKCE token 交换 → access_token + refresh_token
步骤 16:    推送 sub2api（可选，sub2api_url 有配置时）
```

## 关键决策

| 决策 | 选择 | 理由 |
|------|------|------|
| token 获取方式 | 纯 HTTP（requests） | 不需要浏览器，可服务器部署 |
| 代理 | 注册走代理，登录不走代理 | 代理 IP 无影响，直连更稳定 |
| add-phone 处理 | HeroSMS API + OpenAI HTTP API | 比 Playwright UI 操作可靠 |
| 接码国家 | 泰国优先（$0.05，SMS） | 已验证走 SMS 不走 WhatsApp |
| Playwright | 不使用（删除相关代码） | 从 git 历史可恢复 |
| sentinel token | requests 直连 sentinel.openai.com | curl_cffi 有 TLS 问题，已有回退机制 |

## add-phone 详细流程

```
1. 检测到 continue_url 包含 "add-phone"
2. HeroSMS: getNumber(service="dr", country=52) → activation_id + phone
3. HeroSMS: markReady(activation_id)
4. OpenAI:  POST /api/accounts/add-phone/send {"phone_number": "+66xxx"}
   headers: oai-device-id, referer, origin, datadog trace
5. 检查 oai-client-auth-session cookie:
   phone_verification_channel == "sms" → 继续
   phone_verification_channel == "whatsapp" → 取消号码，换国家重试
6. HeroSMS: 轮询 getStatus(activation_id)，最多 120 秒
7. OpenAI:  POST /api/accounts/phone-otp/validate {"code": "204601"}
8. HeroSMS: complete(activation_id)
```

失败回退：
- 号码被拒 → 换号码（最多 3 次 × N 个国家）
- SMS 超时 → 重发一次 → 再超时换号码
- 全部失败 → 保存 email+password，标记 needs_token=True

## 删除的代码

| 方法 | 约行数 | 原因 |
|------|--------|------|
| `_follow_redirects` | 95 | 死代码 |
| `_playwright_auto_login` | 334 | 被纯 HTTP 替代 |
| `_playwright_visible_continue` | 104 | 死代码 |
| `_playwright_visible_login` | 109 | 死代码 |
| `_handle_oauth_callback` | 20 | 死代码 |
| 步骤 13-14 | 15 | 结果未使用 |
| **总计** | **~680** | 文件从 2091 → ~1400 行 |

## 保留并改造

- `_http_login_for_token`: 加入 L5.5 add-phone API + HeroSMS + WhatsApp 检测
- `phone_service.py`: HeroSMS 客户端（已写好）
- `sentinel_token.py`: sentinel PoW + requests 回退（已写好）
- `sub2api_push.py`: sub2api 推送（已写好）

## 配置项

| 配置 | 必填 | 默认值 | 说明 |
|------|------|--------|------|
| hero_sms_api_key | 是 | - | HeroSMS API 密钥 |
| hero_sms_countries | 否 | 52,187 | 国家代码（泰国,美国） |
| hero_sms_max_attempts | 否 | 3 | 最大尝试次数 |
| hero_sms_otp_timeout | 否 | 120 | 验证码等待超时(秒) |
| sub2api_url | 否 | - | sub2api 地址 |
| sub2api_email | 否 | - | sub2api 管理员邮箱 |
| sub2api_password | 否 | - | sub2api 管理员密码 |

## 日志规范

```
[步骤编号] 描述...                    # 主流程步骤
[HeroSMS] 描述...                    # 接码相关
[Sub2API] 描述...                    # 推送相关
```

## 风险

1. add-phone API 端点来自 zc 代码分析，尚未实际用 requests 测试
2. OpenAI 可能对泰国号码动态切换到 WhatsApp → cookie 检测 + 换国家
3. requests 库 TLS 指纹可能被 Cloudflare 拦截 → 403 重试机制兜底
4. 步骤 8（密码 sentinel）仍依赖 Playwright headless，本次不改
