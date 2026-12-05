"""
Twitter 快速登录授权辅助工具
--------------------------
首次运行时启动，打开真实浏览器窗口让你登录 Twitter。
登录成功后会持久化保存在 ./browser_profile 目录，后续 bot.py 即可自动复用登录态。
"""

import os
import sys
import time
import threading
from playwright.sync_api import sync_playwright
import config

def run_login():
    os.makedirs(config.PROFILE_DIR, exist_ok=True)
    print(f"[*] 启动浏览器，数据目录: {config.PROFILE_DIR}")
    print("[*] 请在弹出的浏览器中登录你的 Twitter (X) 账号...")

    captured_token = ""
    captured_ct0 = ""
    closed_evt = threading.Event()

    with sync_playwright() as p:
        browser_context = config.launch_persistent_context_with_fallback(
            p,
            config.PROFILE_DIR,
            log_fn=print,
            headless=False,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox"
            ]
        )

        browser_context.on("close", lambda *_: closed_evt.set())
        page = browser_context.pages[0] if browser_context.pages else browser_context.new_page()
        page.on("close", lambda *_: closed_evt.set())
        page.goto("https://x.com/i/flow/login")

        print("\n=======================================================")
        print("提示：请在弹出的窗口中完成 Twitter (X) 登录。")
        print("登录成功后将自动提取凭据并关闭窗口，无需手动操作。")
        print("=======================================================\n")

        token_found_at = 0.0
        while not closed_evt.is_set():
            try:
                open_pages = [pg for pg in browser_context.pages if not pg.is_closed()]
                if not open_pages:
                    break
                for ck in browser_context.cookies(["https://x.com", "https://twitter.com"]):
                    cname = ck.get("name", "")
                    cval = (ck.get("value") or "").strip()
                    if cname == "auth_token" and len(cval) >= 20 and not captured_token:
                        captured_token = cval
                    elif cname == "ct0" and cval and not captured_ct0:
                        captured_ct0 = cval
                if captured_token:
                    if captured_ct0:
                        break
                    if token_found_at == 0.0:
                        token_found_at = time.time()
                    elif time.time() - token_found_at >= 2.0:
                        break
            except Exception:
                pass
            time.sleep(1.0)

        try:
            browser_context.close()
        except Exception:
            pass

        if captured_token:
            config.TWITTER_AUTH_TOKEN = captured_token
            config.TWITTER_CT0 = captured_ct0
            config.persist_env_vars({
                "TWITTER_AUTH_TOKEN": captured_token,
                "TWITTER_CT0": captured_ct0,
            })
            print("[+] 已捕获并保存 Twitter 登录凭据 (auth_token)！")
        else:
            print("[!] 窗口已关闭，未检测到有效登录凭据。")

if __name__ == "__main__":
    run_login()
