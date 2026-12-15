# Plus 试用资格查询说明

本文说明本项目如何查询 ChatGPT 账号套餐、判断 Plus 试用资格、批量处理账号，并从本地账号库提取可试用账号列表。

> 安全说明：查询需要账号的 `access_token`，但不要把 Token、邮箱密码、TOTP 密钥或代理凭据写入日志、文档或接口响应。

## 1. 结论

项目不是仅根据 JWT 中的套餐字段推测 Plus 试用资格，而是携带账号的 `access_token` 请求 ChatGPT 的账号检查接口：

```text
GET https://chatgpt.com/backend-api/accounts/check/v4-2023-04-27?timezone_offset_min=-
Authorization: Bearer <access_token>
```

从返回账号条目中读取：

```text
accounts
  -> 当前账号
  -> eligible_promo_campaigns
  -> plus
```

只有同时满足以下两个条件，项目才认为账号可以使用 Plus 试用：

1. 当前账号是 Free 套餐。
2. `eligible_promo_campaigns.plus` 存在且不是空值。

对应代码：

```python
is_free = (
    str(plan_type).lower() == "free"
    or str(subscription_plan).lower() == "chatgptfreeplan"
)
plus_campaign = eligible_promo_campaigns.get("plus")
plus_trial_eligible = bool(is_free and plus_campaign)
```

核心实现位于 `core/chatgpt_plan.py` 的 `parse_accounts_check()`。

## 2. 完整调用流程

```text
账号列表选择账号
    -> 读取本地 access_token
    -> 加入套餐查询队列
    -> 请求 ChatGPT accounts/check
    -> 匹配当前 account_id
    -> 解析套餐和 eligible_promo_campaigns.plus
    -> 写回 plus_trial_eligible 等字段
    -> WebUI 显示 free(可Plus试用)
```

相关模块：

| 模块 | 作用 |
| --- | --- |
| `core/chatgpt_plan.py` | 请求 `accounts/check` 并解析资格 |
| `core/plan_check_service.py` | 后台队列、限流、注册后复查 |
| `core/db.py` | 保存套餐、试用资格和活动信息 |
| `webui/app.py` | 单账号和批量查询 API |
| `webui/templates/index.html` | 展示 `free(可Plus试用)` 和筛选操作 |

## 3. 请求接口

接口路径常量：

```python
ACCOUNTS_CHECK_PATH = "/backend-api/accounts/check/v4-2023-04-27"
```

完整请求地址：

```text
https://chatgpt.com/backend-api/accounts/check/v4-2023-04-27?timezone_offset_min=-
```

主要请求头包括：

```http
Accept: */*
Authorization: Bearer <access_token>
OAI-Device-ID: <device_id>
OAI-Language: <language>
Referer: https://chatgpt.com/
X-OpenAI-Target-Path: /backend-api/accounts/check/v4-2023-04-27
X-OpenAI-Target-Route: /backend-api/accounts/check/v4-2023-04-27
```

请求由 `core.chatgpt_plan.check_account_plan()` 发出，使用 `BrowserSession` 构造浏览器请求头和代理环境。

## 4. 账号条目匹配顺序

`accounts/check` 可能返回多个账号条目。项目按以下顺序选择当前账号：

1. 从 JWT payload 中读取 `chatgpt_account_id`，优先匹配同名键。
2. 如果不存在，读取 `accounts.default`。
3. 如果仍不存在，选择第一个非 `default` 的账号条目。
4. 完全没有可解析条目时，查询失败。

JWT 在这里主要用于：

- 查找当前 `account_id`。
- 在接口未返回 `plan_type` 时提供套餐字段回退。
- 提前判断 Token 是否过期。

JWT 本身不作为 Plus 试用资格的最终依据。

## 5. 响应结构和判定字段

经过脱敏和简化后的响应结构示例：

```json
{
  "accounts": {
    "<account_id>": {
      "account": {
        "account_id": "<account_id>",
        "plan_type": "free"
      },
      "entitlement": {
        "subscription_plan": "ChatGPTFreePlan",
        "has_active_subscription": false
      },
      "eligible_promo_campaigns": {
        "plus": {
          "id": "<campaign_id>",
          "metadata": {
            "title": "<campaign_title>",
            "summary": "<campaign_summary>",
            "discount": {
              "percentage": 100
            },
            "duration": {
              "num_periods": 1,
              "period": "month"
            }
          }
        }
      }
    }
  }
}
```

项目读取的关键字段：

| 响应字段 | 本地字段 | 说明 |
| --- | --- | --- |
| `account.plan_type` | `current_plan_type` | 当前套餐，如 `free`、`plus` |
| `entitlement.subscription_plan` | `subscription_plan` | 套餐内部名称 |
| `entitlement.has_active_subscription` | `has_active_subscription` | 是否有活跃订阅 |
| `eligible_promo_campaigns.plus` | `plus_trial_eligible` | 是否存在 Plus 活动 |
| `plus.id` | `plus_trial_campaign_id` | 活动 ID |
| `plus.metadata.title` | `plus_trial_title` | 活动标题 |
| `plus.metadata.discount.percentage` | `plus_trial_discount_percentage` | 优惠百分比 |
| `plus.metadata.duration.num_periods` | `plus_trial_duration_num_periods` | 优惠周期数 |
| `plus.metadata.duration.period` | `plus_trial_duration_period` | 周期单位 |

## 6. 资格判定规则

最终规则：

```python
plus_trial_eligible = bool(is_free and plus_campaign)
```

因此：

| 套餐 | `eligible_promo_campaigns.plus` | 判定结果 |
| --- | --- | --- |
| `free` | 存在 | 可 Plus 试用 |
| `free` | 不存在 | 当前不可试用 |
| `ChatGPTFreePlan` | 存在 | 可 Plus 试用 |
| 已开通 Plus/Pro | 任意 | 不标记为“Free 可试用” |
| 查询失败 | 未知 | 保留上一次成功结果 |

需要注意：`plus_trial_eligible=true` 表示 OpenAI 当前返回了可用活动，不代表账号已经开通 Plus。

## 7. 单账号和批量查询

### 7.1 单账号查询

WebUI 接口：

```http
POST /api/accounts/check-plan
Content-Type: application/json

{
  "account_id": 1
}
```

也可以按邮箱查找账号：

```json
{
  "email": "user@example.com"
}
```

可选参数：

```json
{
  "proxy": "<proxy_url>",
  "timezone_offset_min": "-"
}
```

### 7.2 批量查询

WebUI 接口：

```http
POST /api/accounts/check-plan-bulk
Content-Type: application/json

{
  "account_ids": [1, 2, 3]
}
```

限制和行为：

- 单次最多提交 500 个账号。
- 没有 `access_token` 的账号会跳过。
- 正在查询的账号会归入 `busy`。
- 查询任务在后台线程池执行。
- API 返回 `202 Accepted` 只表示已入队，不代表查询已完成。

### 7.3 查询状态

前端通过以下接口轮询轻量状态：

```http
GET /api/accounts/plan-check-status
```

返回字段包括：

```text
plan_check_status
plan_check_ok
plan_check_error
current_plan_type
plus_trial_eligible
plan_checked_at
plan_check_network_route
```

## 8. 注册后的自动查询

注册成功保存账号时，项目会自动把套餐检查加入后台队列，触发来源为：

```text
registration_auto
```

对于第一次查询结果为 Free 且暂未发现 Plus 试用活动的新账号，`core/plan_check_service.py` 会延迟一段时间后再查询一次。

默认复查延迟由以下配置控制：

```text
PLAN_CHECK_REGISTRATION_RECHECK_DELAY
```

这样可以处理新账号创建后，促销资格稍晚才出现在 OpenAI 返回结果中的情况。

## 9. 本地保存字段

查询成功后，`core.db.update_account_plan_check()` 会保存：

```text
plan_check_status
plan_check_ok
plan_checked_at
current_plan_type
subscription_plan
has_active_subscription
plus_trial_eligible
plus_trial_campaign_id
plus_trial_title
plus_trial_discount_percentage
plus_trial_duration_num_periods
plus_trial_duration_period
eligible_offer_ids
plan_last_success_at
plan_last_success_result_json
```

完整查询结果还会写入：

```text
plan_check_result_json
```

如果本次请求失败，只更新错误和网络信息，不清空上一次成功获取的套餐、活动资格、优惠和有效期数据。

## 10. 提取可 Plus 试用账号列表

### 10.1 Python 代码

```python
from core import db


accounts = db.list_accounts(limit=5000, archived="all")
eligible_accounts = [
    account
    for account in accounts
    if str(
        account.get("current_plan_type")
        or account.get("plan_type")
        or ""
    ).lower() == "free"
    and bool(account.get("plus_trial_eligible"))
]

for account in eligible_accounts:
    print({
        "id": account.get("id"),
        "email": account.get("email"),
        "plan": account.get("current_plan_type") or account.get("plan_type"),
        "campaign_id": account.get("plus_trial_campaign_id"),
        "discount_percentage": account.get("plus_trial_discount_percentage"),
        "duration_num_periods": account.get("plus_trial_duration_num_periods"),
        "duration_period": account.get("plus_trial_duration_period"),
        "checked_at": account.get("plan_checked_at"),
    })
```

### 10.2 只获取账号 ID 和邮箱

```python
eligible_list = [
    {
        "id": account.get("id"),
        "email": account.get("email"),
    }
    for account in db.list_accounts(limit=5000, archived="all")
    if str(account.get("current_plan_type") or account.get("plan_type") or "").lower() == "free"
    and bool(account.get("plus_trial_eligible"))
]
```

### 10.3 WebUI 前端判定

前端使用相同条件：

```javascript
const eligible = plan === 'free' && Boolean(account.plus_trial_eligible);
```

符合条件时显示：

```text
free(可Plus试用)
```

并允许进入后续提链流程。

## 11. 网络和代理策略

套餐查询网络模式由 `PLAN_CHECK_PROXY_MODE` 控制：

```text
auto
proxy
direct
```

行为：

- `direct`：强制直连。
- `proxy`：必须使用 `PLAN_CHECK_PROXY` 或代理池。
- `auto`：优先使用配置代理；如果本地回环代理端口没有监听，则回退直连。

查询结果会记录脱敏后的网络信息：

```text
plan_check_proxy_mode
plan_check_network_route
plan_check_proxy_used
plan_check_proxy_fallback_reason
```

代理用户名和密码不会写入展示字段。

## 12. 重试和错误处理

默认配置由以下字段控制：

```text
PLAN_CHECK_TIMEOUT
PLAN_CHECK_MAX_ATTEMPTS
PLAN_CHECK_RETRY_DELAY
PLAN_CHECK_REGISTRATION_RECHECK_DELAY
```

可重试状态包括：

```text
408
409
425
429
5xx
网络异常
```

特殊情况：

- `401`：认为 `access_token` 已失效，需要先执行账号查活刷新 Token。
- Token JWT 已过期：请求前直接返回需要查活。
- `403`：通常是代理出口或 Cloudflare 风控，不应直接判定账号没有资格。
- 查询失败：保留上一次成功资格，避免网络抖动把 `plus_trial_eligible` 清空。

## 13. 当前本地数据快照

快照时间：2026-08-11（Asia/Shanghai）。

```text
账号总数：1
套餐查询成功：1
Free 且可 Plus 试用：1
未查询或待确认：0
```

该统计会随账号库和 OpenAI 活动资格变化，不应视为永久结果。

## 14. 关键代码位置

| 文件 | 关键位置 | 说明 |
| --- | --- | --- |
| `core/chatgpt_plan.py` | `ACCOUNTS_CHECK_PATH` | OpenAI 查询接口路径 |
| `core/chatgpt_plan.py` | `parse_accounts_check()` | 解析套餐和 Plus 试用资格 |
| `core/chatgpt_plan.py` | `check_account_plan()` | 发起查询、代理选择和重试 |
| `core/plan_check_service.py` | `_run_plan_check()` | 后台执行和新账号复查 |
| `core/plan_check_service.py` | `enqueue_account_plan_check()` | 查询任务入队 |
| `core/db.py` | `update_account_plan_check()` | 保存查询结果 |
| `core/db.py` | `list_account_plan_check_statuses()` | 返回轻量状态列表 |
| `webui/app.py` | `/api/accounts/check-plan` | 单账号查询 API |
| `webui/app.py` | `/api/accounts/check-plan-bulk` | 批量查询 API |
| `webui/templates/index.html` | `_planCell()` | 套餐和资格展示 |

## 15. 使用注意事项

1. `plus_trial_eligible=true` 只表示查询时存在活动，资格可能随时间、地区和账号状态变化。
2. 不要把 `plan_type=free` 直接当成可试用，必须同时检查 `eligible_promo_campaigns.plus`。
3. 不要把已开通 Plus 与“可 Plus 试用”混为一类。
4. 批量查询前确保账号有未过期的 `access_token`。
5. 大批量查询应使用项目后台队列，避免直接并发请求触发 429 或风控。
6. 403、代理失败和超时不能证明账号没有资格。
7. 下游提链逻辑只接受：`plan == free` 且 `plus_trial_eligible == true`。
