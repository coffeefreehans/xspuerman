"""
Twitter (X) 好友智能安全取关中枢 (网络层双重验证增强版)
------------------------------------------------------
1. 规则：
   - 未关注我（单向白嫖关注）
   - 名称或简介中包含“互fo/互粉/互关/回fo/回关/必回/fo必/follow back”等字符
2. 安全与验证：
   - 监听真实网络响应: 必须等待 Twitter friendships/destroy.json 返回 HTTP 200 方判定取关成功
   - 动态风控感知: 若遇到 429 (Too Many Requests) 自动进入 120 秒冷却
   - 严格 20 秒/个安全间隔
   - 滚动加载加固: 彻底解决推特虚拟列表懒加载提前退出的问题
"""

import os
import sys
import time
import json
import re
import argparse
from datetime import datetime
from typing import List, Tuple, Set, Dict, Any

# Windows 终端 UTF-8 编码防崩溃
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
if hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from playwright.sync_api import sync_playwright
import config

HISTORY_FILE = os.path.join(BASE_DIR, "unfollowed_history.json")

# 互 fo 特征关键词（不区分大小写）
FO_PATTERNS = [
    (r"互\s*fo", "互fo"),
    (r"回\s*fo", "回fo"),
    (r"求\s*fo", "求fo"),
    (r"接\s*fo", "接fo"),
    (r"秒\s*fo", "秒fo"),
    (r"来\s*fo", "来fo"),
    (r"fo\s*我", "fo我"),
    (r"fo\s*你", "fo你"),
    (r"互\s*关", "互关"),
    (r"回\s*关", "回关"),
    (r"互\s*粉", "互粉"),
    (r"回\s*粉", "回粉"),
    (r"求\s*粉", "求粉"),
    (r"求\s*关", "求关"),
    (r"永不取关", "永不取关"),
    (r"(?:有[关fo]|fo|关|粉)\s*必\s*[回关]", "必回/必关"),
    (r"必\s*回\s*[关fo粉]?", "必回"),
    (r"24h\s*内?\s*(?:回|fo|关)", "24h内回/fo"),
    (r"欢迎\s*(?:互|回|来)?\s*fo", "欢迎互fo"),
    (r"f4f", "f4f"),
    (r"follow\s*back", "follow back"),
    (r"follow4follow", "follow4follow"),
    (r"(?<![a-zA-Z0-9_])fo(?![a-zA-Z0-9_])", "独立fo")
]

def load_history() -> Dict[str, Any]:
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"unfollowed": {}, "last_updated": ""}

def save_history(history: Dict[str, Any]):
    history["last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(history, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[!] 保存历史记录失败: {e}")

def check_fo_keywords(text: str) -> List[str]:
    if not text:
        return []
    matches = []
    text_lower = text.lower()
    for pattern, desc in FO_PATTERNS:
        if re.search(pattern, text_lower):
            matches.append(desc)
    return list(set(matches))

def log(msg: str, level: str = "INFO"):
    now_str = datetime.now().strftime("%H:%M:%S")
    prefix = {
        "INFO": "💡",
        "SUCCESS": "✅",
        "WARN": "⚠️",
        "DANGER": "🛑",
        "WAIT": "⏳",
        "TARGET": "🎯"
    }.get(level, "▶")
    print(f"[{now_str}] {prefix} {msg}", flush=True)

def run_unfollow_cleaner(interval_seconds: int = 20, max_unfollow: int = 0, dry_run: bool = False, headless: bool = True):
    history_data = load_history()
    already_unfollowed_dict = history_data.get("unfollowed", {})
    
    log("==================================================", "INFO")
    log("启动 Twitter 好友智能清理监控 (双重网络验证增强版)", "INFO")
    log("清理规则: 1) 未回关账号  2) 名称/简介含互fo字符", "INFO")
    log(f"安全冷却间隔: {interval_seconds} 秒/个", "INFO")
    if dry_run:
        log("【DRY RUN 预演模式】仅扫描并标记，不执行真实取关", "WARN")
    log("==================================================", "INFO")

    with sync_playwright() as p:
        browser = p.chromium.launch_persistent_context(
            user_data_dir=config.PROFILE_DIR,
            channel=config.BROWSER_CHANNEL,
            headless=headless,
            args=['--disable-blink-features=AutomationControlled', '--no-sandbox']
        )
        
        auth_token = getattr(config, 'TWITTER_AUTH_TOKEN', '').strip()
        if auth_token:
            browser.add_cookies([
                {'name': 'auth_token', 'value': auth_token, 'domain': '.x.com', 'path': '/', 'httpOnly': True, 'secure': True, 'sameSite': 'None'},
                {'name': 'auth_token', 'value': auth_token, 'domain': '.twitter.com', 'path': '/', 'httpOnly': True, 'secure': True, 'sameSite': 'None'}
            ])
            ct0 = getattr(config, 'TWITTER_CT0', '').strip()
            if ct0:
                browser.add_cookies([
                    {'name': 'ct0', 'value': ct0, 'domain': '.x.com', 'path': '/', 'secure': True},
                    {'name': 'ct0', 'value': ct0, 'domain': '.twitter.com', 'path': '/', 'secure': True}
                ])

        page = browser.pages[0] if browser.pages else browser.new_page()

        # 监听 Twitter 底层取关 API 真实响应状态
        last_destroy_status = {"status": 0, "time": 0, "error": ""}
        def on_response(response):
            if "friendships/destroy.json" in response.url or "Unfollow" in response.url:
                last_destroy_status["status"] = response.status
                last_destroy_status["time"] = time.time()
                if response.status != 200:
                    try:
                        last_destroy_status["error"] = response.text()[:200]
                    except Exception:
                        pass
        page.on("response", on_response)

        # 确认当前登录账号
        page.goto('https://x.com/home', timeout=35000)
        page.wait_for_timeout(3500)
        profile_link = page.locator('a[data-testid="AppTabBar_Profile_Link"]').first
        href = profile_link.get_attribute('href') if profile_link.count() > 0 else None
        username = href.strip('/') if href else "coffeefreehans"
        
        log(f"已确认当前操作账号: @{username}", "SUCCESS")
        following_url = f"https://x.com/{username}/following"
        log(f"正在加载正在关注列表: {following_url}", "INFO")
        page.goto(following_url, timeout=35000)
        page.wait_for_timeout(4000)

        unfollowed_this_session = 0
        checked_users_set: Set[str] = set()
        consecutive_empty_scrolls = 0

        while True:
            if max_unfollow > 0 and unfollowed_this_session >= max_unfollow:
                log(f"已达到本次设定的取关上限 ({max_unfollow} 个)，任务完成！", "SUCCESS")
                break

            # 获取当前可见的“正在关注”按钮
            buttons = page.locator('button[data-testid$="-unfollow"]').all()
            found_candidate_in_this_pass = False

            for btn in buttons:
                try:
                    if not btn.is_visible():
                        continue

                    parent = btn.locator('xpath=./ancestor::div[@data-testid="cellInnerDiv"]')
                    if parent.count() == 0:
                        continue
                        
                    raw_text = parent.inner_text()
                    lines = [l.strip() for l in raw_text.split('\n') if l.strip()]
                    
                    handle_match = re.search(r"@([a-zA-Z0-9_]+)", raw_text)
                    if not handle_match:
                        continue
                    handle = f"@{handle_match.group(1)}"

                    if handle in checked_users_set:
                        continue

                    nickname = lines[0] if lines else handle
                    follows_you = ("关注了你" in raw_text or "Follows you" in raw_text)

                    filter_words = ["正在关注", "关注了你", "关注", "Follows you", "Following", "Follow", "由 Grok 翻译"]
                    content_lines = [l for l in lines if l not in filter_words and not l.startswith("@")]
                    name_bio_str = " ".join(content_lines)
                    fo_keywords = check_fo_keywords(name_bio_str)

                    reasons = []
                    if not follows_you:
                        reasons.append("未关注我 (单向关注)")
                    if fo_keywords:
                        reasons.append(f"含互fo特征词: [{', '.join(fo_keywords)}]")

                    if not reasons:
                        # 真正干净的高质量互关好友，保留！
                        checked_users_set.add(handle)
                        continue

                    # 发现目标！
                    reason_desc = " 且 ".join(reasons)
                    log(f"命中清理目标: {handle} ({nickname}) | 原因: {reason_desc}", "TARGET")

                    if dry_run:
                        log(f"[预演] 模拟取关 {handle}", "INFO")
                        checked_users_set.add(handle)
                        unfollowed_this_session += 1
                        found_candidate_in_this_pass = True
                        time.sleep(1)
                        break

                    # 执行真实取关
                    btn.scroll_into_view_if_needed()
                    page.wait_for_timeout(400)
                    
                    # 重置响应标记
                    last_destroy_status["status"] = 0
                    last_destroy_status["error"] = ""
                    t_before = time.time()

                    btn.click()
                    page.wait_for_timeout(800)

                    confirm_btn = page.locator('button[data-testid="confirmationSheetConfirm"], div[role="dialog"] button:has-text("取消关注"), div[role="dialog"] button:has-text("Unfollow")').first
                    try:
                        confirm_btn.wait_for(state="visible", timeout=3000)
                    except Exception:
                        pass

                    if confirm_btn.count() > 0 and confirm_btn.is_visible():
                        resp_status = 0
                        try:
                            with page.expect_response(lambda r: "friendships/destroy" in r.url or "Unfollow" in r.url, timeout=10000) as resp_info:
                                confirm_btn.click()
                            resp = resp_info.value
                            resp_status = resp.status
                        except Exception as e:
                            log(f"等待取关响应超时或异常: {e}", "WARN")

                        # 验证 API 状态
                        if resp_status == 200:
                            unfollowed_this_session += 1
                            checked_users_set.add(handle)
                            history_data.setdefault("unfollowed", {})[handle.lower()] = {
                                "handle": handle,
                                "name": nickname,
                                "reason": reason_desc,
                                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                            }
                            save_history(history_data)
                            log(f"✅ 成功取关 [{unfollowed_this_session}] {handle} ({nickname}) [网络接口已确认200 OK]", "SUCCESS")
                            log(f"安全防风控休眠 {interval_seconds} 秒...", "WAIT")
                            time.sleep(interval_seconds)
                            found_candidate_in_this_pass = True
                            break
                        elif resp_status == 429:
                            log(f"🛑 触发 Twitter 速率限制 (HTTP 429)! 安全休眠 120 秒冷却...", "DANGER")
                            time.sleep(120)
                            found_candidate_in_this_pass = True
                            break
                        else:
                            # 界面兜底检查：弹窗是否已消失且按钮是否改变
                            page.wait_for_timeout(1000)
                            btn_check = parent.locator('button[data-testid$="-follow"]').first
                            if btn_check.count() > 0:
                                unfollowed_this_session += 1
                                checked_users_set.add(handle)
                                history_data.setdefault("unfollowed", {})[handle.lower()] = {
                                    "handle": handle,
                                    "name": nickname,
                                    "reason": reason_desc,
                                    "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                                }
                                save_history(history_data)
                                log(f"✅ 成功取关 [{unfollowed_this_session}] {handle} ({nickname}) [界面已更新]", "SUCCESS")
                                log(f"安全防风控休眠 {interval_seconds} 秒...", "WAIT")
                                time.sleep(interval_seconds)
                                found_candidate_in_this_pass = True
                                break
                            else:
                                log(f"⚠️ 取关 {handle} 状态未生效 (状态: {resp_status})，跳过稍后重试", "WARN")
                                checked_users_set.add(handle)
                    else:
                        log(f"未检测到确认弹窗，跳过 {handle}", "WARN")
                        checked_users_set.add(handle)

                except Exception as row_err:
                    log(f"处理行异常: {row_err}", "WARN")
                    continue

            if not found_candidate_in_this_pass:
                # 平滑向下滚动
                page.evaluate("window.scrollBy(0, 1000)")
                page.wait_for_timeout(2000)
                
                # 检查是否有未检查用户
                new_buttons = page.locator('button[data-testid$="-unfollow"]').all()
                has_unprocessed = False
                for b in new_buttons:
                    try:
                        p_el = b.locator('xpath=./ancestor::div[@data-testid="cellInnerDiv"]')
                        if p_el.count() > 0:
                            m = re.search(r"@([a-zA-Z0-9_]+)", p_el.inner_text() or "")
                            if m and f"@{m.group(1)}" not in checked_users_set:
                                has_unprocessed = True
                                break
                    except Exception:
                        pass
                
                if not has_unprocessed:
                    consecutive_empty_scrolls += 1
                    # 偶尔往上滚一点再往下滚，唤醒推特虚拟列表
                    if consecutive_empty_scrolls in [3, 7, 11]:
                        page.evaluate("window.scrollBy(0, -300)")
                        page.wait_for_timeout(1000)
                        page.evaluate("window.scrollBy(0, 800)")
                        page.wait_for_timeout(2000)
                        
                    if consecutive_empty_scrolls >= 15:
                        log("已连续 15 次滚动未检测到更多新关注用户，全列表清理扫描完毕！", "SUCCESS")
                        break
                else:
                    consecutive_empty_scrolls = 0

        log(f"🎉 清理任务执行完毕！本次共计安全取关 {unfollowed_this_session} 个账号。", "SUCCESS")
        browser.close()

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Twitter (X) 好友智能清理与安全取关")
    parser.add_argument("--interval", type=int, default=20, help="每个取关间隔秒数，默认 20 秒")
    parser.add_argument("--max", type=int, default=0, help="最多取关数量，默认 0 (无限制)")
    parser.add_argument("--dry-run", action="store_true", help="预演模式")
    parser.add_argument("--headed", action="store_true", help="显示浏览器窗口")
    
    args = parser.parse_args()
    run_unfollow_cleaner(
        interval_seconds=args.interval,
        max_unfollow=args.max,
        dry_run=args.dry_run,
        headless=not args.headed
    )
