"""
Twitter 快速登录授权辅助工具
--------------------------
首次运行时启动，打开真实浏览器窗口让你登录 Twitter。
登录成功后会持久化保存在 ./browser_profile 目录，后续 bot.py 即可自动复用登录态。
"""

import os
import sys
from playwright.sync_api import sync_playwright
import config

def run_login():
    os.makedirs(config.PROFILE_DIR, exist_ok=True)
    print(f"[*] 启动浏览器，数据目录: {config.PROFILE_DIR}")
    print("[*] 请在弹出的浏览器中登录你的 Twitter (X) 账号...")

    with sync_playwright() as p:
        browser_context = p.chromium.launch_persistent_context(
            user_data_dir=config.PROFILE_DIR,
            channel=config.BROWSER_CHANNEL,
            headless=False,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox"
            ]
        )

        page = browser_context.pages[0] if browser_context.pages else browser_context.new_page()
        page.goto("https://x.com/home")

        print("\n=======================================================")
        print("提示：请在弹出的 Chrome 窗口中完成登录。")
        print("登录成功进入推特主页后，直接【关闭该 Chrome 浏览器窗口】即可自动保存！")
        print("=======================================================\n")

        # 等待直到用户手动关闭该网页窗口
        try:
            page.wait_for_event("close", timeout=0)
        except Exception:
            pass

        print("[+] 登录会话已成功持久化保存！后续可直接运行 bot.py。")

if __name__ == "__main__":
    run_login()
