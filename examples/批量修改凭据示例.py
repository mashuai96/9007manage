#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
批量修改 OpenAI 账号密码和 TOTP 的使用示例。

使用前确保：
1. WebUI 服务已启动
2. 已登录 WebUI（或配置了授权码）
3. RoxyBrowser 服务正常运行
"""
import requests
import time

BASE_URL = "http://127.0.0.1:5000"

# 如果配置了授权码，在这里填写
AUTH_CODE = ""

def get_headers():
    """构造请求头"""
    headers = {"Content-Type": "application/json"}
    if AUTH_CODE:
        headers["X-Auth-Code"] = AUTH_CODE
    return headers


def change_passwords(account_ids: list[int], new_password: str = "", workers: int = 3):
    """批量修改密码
    
    Args:
        account_ids: 账号ID列表
        new_password: 新密码，留空则自动生成
        workers: 并发数
    """
    print(f"\n=== 批量修改密码 ===")
    print(f"账号数量: {len(account_ids)}")
    print(f"新密码: {new_password or '自动生成'}")
    print(f"并发数: {workers}")
    
    resp = requests.post(
        f"{BASE_URL}/api/accounts/change-password-bulk",
        json={
            "account_ids": account_ids,
            "new_password": new_password,
            "workers": workers,
        },
        headers=get_headers(),
    )
    
    if resp.status_code == 401:
        print("❌ 未授权，请先登录 WebUI 或配置授权码")
        return None
    
    result = resp.json()
    if not result.get("ok"):
        print(f"❌ 请求失败: {result.get('error')}")
        return None
    
    print(f"✅ {result.get('message')}")
    print(f"   已入队: {result.get('started_count')}")
    print(f"   已跳过: {len(result.get('skipped', []))}")
    print(f"   失败: {result.get('failed_count')}")
    
    if result.get('skipped'):
        print("\n跳过的账号:")
        for item in result['skipped'][:5]:
            print(f"  - ID {item['id']}: {item.get('reason')}")
    
    return result


def reset_totps(account_ids: list[int], workers: int = 3):
    """批量重置 TOTP
    
    Args:
        account_ids: 账号ID列表
        workers: 并发数
    """
    print(f"\n=== 批量重置 TOTP ===")
    print(f"账号数量: {len(account_ids)}")
    print(f"并发数: {workers}")
    
    resp = requests.post(
        f"{BASE_URL}/api/accounts/reset-totp-bulk",
        json={
            "account_ids": account_ids,
            "workers": workers,
        },
        headers=get_headers(),
    )
    
    if resp.status_code == 401:
        print("❌ 未授权，请先登录 WebUI 或配置授权码")
        return None
    
    result = resp.json()
    if not result.get("ok"):
        print(f"❌ 请求失败: {result.get('error')}")
        return None
    
    print(f"✅ {result.get('message')}")
    print(f"   已入队: {result.get('started_count')}")
    print(f"   已跳过: {len(result.get('skipped', []))}")
    print(f"   失败: {result.get('failed_count')}")
    
    if result.get('skipped'):
        print("\n跳过的账号:")
        for item in result['skipped'][:5]:
            print(f"  - ID {item['id']}: {item.get('reason')}")
    
    return result


if __name__ == "__main__":
    # ============================================================
    # 示例1：批量修改密码（自动生成）
    # ============================================================
    # account_ids = [1, 2, 3]  # 替换为实际的账号ID
    # change_passwords(account_ids, new_password="", workers=3)
    
    # ============================================================
    # 示例2：批量修改密码（指定密码）
    # ============================================================
    # account_ids = [1, 2, 3]
    # change_passwords(account_ids, new_password="NewPassword123!", workers=3)
    
    # ============================================================
    # 示例3：批量重置 TOTP
    # ============================================================
    # account_ids = [1, 2, 3]
    # reset_totps(account_ids, workers=3)
    
    # ============================================================
    # 示例4：先改密码，等待完成后再重置 TOTP
    # ============================================================
    # account_ids = [1, 2, 3]
    # 
    # print("第1步：修改密码")
    # result1 = change_passwords(account_ids, workers=3)
    # if result1:
    #     print("\n等待密码修改完成...")
    #     time.sleep(60)  # 等待足够时间
    #     
    #     print("\n第2步：重置 TOTP")
    #     result2 = reset_totps(account_ids, workers=3)
    
    print("\n使用提示：")
    print("1. 取消上面示例代码的注释")
    print("2. 替换 account_ids 为实际账号ID")
    print("3. 运行脚本")
    print("\n详细文档：docs/凭据修改功能说明.md")
