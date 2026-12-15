# -*- coding: utf-8 -*-
"""VORA 提炼支付（提炼 / 协议支付 / 接码）外部服务配置。"""
from config.env_loader import apply_env_overrides

# 提炼与协议支付接口基址，例如 https://ss.sn.cn/api/v1
VORA_API_BASE: str = "https://ss.sn.cn/api/v1"

# 直卡支付台与 codex 接码挂在站点根路径下，不是 /api/v1。
VORA_SITE_BASE: str = "https://ss.sn.cn"

# CDK：所有对外请求的鉴权凭证。
VORA_CDK: str = ""

# 提炼默认参数。
VORA_PLAN: str = "plus"
VORA_LINK_TYPE: str = "paypal"
VORA_COUNTRY: str = "GB"
VORA_CURRENCY: str = "GBP"

# 提炼自备入口代理，逗号/换行分隔，格式 host:port:user:pass。
VORA_ENTRY_PROXIES: str = ""

# 协议支付代理，逗号/换行分隔，格式 socks5h://user:pass@host:port。
VORA_PROTOCOL_PROXIES: str = ""
VORA_BUYER_MODE: str = "identity_elevation"

# 协议支付手机号：留空时每行先到接码台买号再手动填 OTP。
VORA_PHONE: str = ""

# codex 接码默认 provider 与每次购买数量。
VORA_SMS_PROVIDER: str = "herosms"
VORA_SMS_COUNT: int = 1

# 协议支付取号：独立接 HeroSMS 的 SMS-Activate 兼容接口，不影响注册流程接码配置。
VORA_SMS_API_BASE: str = "https://hero-sms.com/stubs/handler_api.php"
VORA_SMS_API_KEY: str = ""
VORA_SMS_SERVICE: str = "pa"
VORA_SMS_COUNTRY: str = "GB"
VORA_SMS_MAX_PRICE: str = ""

VORA_PAYPAL_BILLING_ROTATE: bool = False
VORA_USE_PROMO: bool = True
VORA_RETRY_COUNT: int = 5
VORA_REQUEST_TIMEOUT: int = 30

# 后台提炼轮询线程数。
VORA_WORKERS: int = 3
VORA_POLL_INTERVAL: float = 2.0
VORA_POLL_TIMEOUT: int = 180

apply_env_overrides(globals(), {
    'VORA_API_BASE': 'str',
    'VORA_SITE_BASE': 'str',
    'VORA_CDK': 'str',
    'VORA_PLAN': 'str',
    'VORA_LINK_TYPE': 'str',
    'VORA_COUNTRY': 'str',
    'VORA_CURRENCY': 'str',
    'VORA_ENTRY_PROXIES': 'list_str_multiline',
    'VORA_PROTOCOL_PROXIES': 'list_str_multiline',
    'VORA_BUYER_MODE': 'str',
    'VORA_PHONE': 'str',
    'VORA_SMS_PROVIDER': 'str',
    'VORA_SMS_COUNT': 'int',
    'VORA_SMS_API_BASE': 'str',
    'VORA_SMS_API_KEY': 'str',
    'VORA_SMS_SERVICE': 'str',
    'VORA_SMS_COUNTRY': 'str',
    'VORA_SMS_MAX_PRICE': 'str',
    'VORA_PAYPAL_BILLING_ROTATE': 'bool',
    'VORA_USE_PROMO': 'bool',
    'VORA_RETRY_COUNT': 'int',
    'VORA_REQUEST_TIMEOUT': 'int',
    'VORA_WORKERS': 'int',
    'VORA_POLL_INTERVAL': 'float',
    'VORA_POLL_TIMEOUT': 'int',
})
