"""
Twitter AI 自动评论机器人 (Playwright + LLM)
---------------------------------------------
1. 循环监控 targets.json 中的高流量账号
2. 抓取最新推文，调用 LLM 实时生成不超过 20 字的犀利/网感短评
3. 自动定位回复框发送评论
4. 严格执行速率限制（250~450秒/条），防风控并达成每日 200 条目标
"""

import os
import sys
import time
import json
import random
from datetime import datetime
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

import config
import llm_client

# 保证控制台 UTF-8 输出
if sys.platform.startswith("win"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


class ReplyBot:
    def __init__(self):
        self.history = self.load_history()
        self.targets = self.load_targets()

    def load_history(self) -> dict:
        if os.path.exists(config.HISTORY_FILE):
            try:
                with open(config.HISTORY_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {"daily_stats": {}, "replied_ids": {}}

    def save_history(self):
        try:
            with open(config.HISTORY_FILE, "w", encoding="utf-8") as f:
                json.dump(self.history, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"[警告] 保存历史记录失败: {e}")

    def load_targets(self) -> list:
        if not os.path.exists(config.TARGETS_FILE):
            print(f"[错误] 未找到监控列表: {config.TARGETS_FILE}")
            return []
        with open(config.TARGETS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)

    def get_today_count(self) -> int:
        today = datetime.now().strftime("%Y-%m-%d")
        return self.history["daily_stats"].get(today, 0)

    def increment_today_count(self):
        today = datetime.now().strftime("%Y-%m-%d")
        self.history["daily_stats"][today] = self.get_today_count() + 1
        self.save_history()

    def mark_replied(self, tweet_id: str, author: str, tweet_text: str, reply_text: str):
        self.history["replied_ids"][tweet_id] = {
            "author": author,
            "tweet_text": tweet_text[:80],
            "reply_text": reply_text,
            "timestamp": datetime.now().isoformat()
        }
        self.increment_today_count()

    def is_replied(self, tweet_id: str) -> bool:
        return tweet_id in self.history["replied_ids"]

    def reply_to_tweet(self, page, tweet_url: str, reply_text: str) -> bool:
        """进入推文详情页并提交回复"""
        try:
            print(f"[*] 访问推文: {tweet_url}")
            page.goto(tweet_url, timeout=30000)
            page.wait_for_load_state("domcontentloaded")
            time.sleep(3)

            # 寻找回复文本框 (推文详情页一般包含 tweetTextarea_0 或 role=textbox)
            textarea = page.locator("div[data-testid='tweetTextarea_0'], div[role='textbox']").first
            textarea.wait_for(state="visible", timeout=10000)
            textarea.click()
            time.sleep(1)

            # 模拟人工慢速输入
            print(f"[*] 正在输入评论: [{reply_text}] (共 {len(reply_text)} 字)")
            for char in reply_text:
                textarea.type(char, delay=random.randint(40, 90))

            time.sleep(1.5)

            # 寻找并点击发送回复按钮
            submit_btn = page.locator(
                "button[data-testid='tweetButtonInline'], button[data-testid='tweetButton']"
            ).first
            submit_btn.wait_for(state="visible", timeout=5000)

            # 检查按钮是否已激活（非 disabled）
            if submit_btn.is_enabled():
                submit_btn.click()
                time.sleep(3)
                print(f"[√] 评论发送成功！")
                return True
            else:
                print("[!] 发送按钮处于禁用状态，跳过")
                return False

        except PlaywrightTimeoutError:
            print(f"[!] 页面超时或未找到回复元素: {tweet_url}")
            return False
        except Exception as e:
            print(f"[!] 发送回复发生异常: {e}")
            return False

    def scan_target(self, page, target: dict) -> int:
        """扫描单个目标的最新推文"""
        username = target.get("username")
        url = f"https://x.com/{username}"
        print(f"\n--- 正在检查监控账号: @{username} ({target.get('name')}) ---")

        try:
            page.goto(url, timeout=30000)
            page.wait_for_load_state("domcontentloaded")
            time.sleep(3)

            # 等待推文卡片出现
            tweet_elements = page.locator("article[data-testid='tweet']").all()
            if not tweet_elements:
                print(f"[i] @{username} 页面未加载出推文，稍后再试")
                return 0

            # 只检查前 3 条，避免抓到陈年推文
            for tweet in tweet_elements[:3]:
                # 检查是否达每日限额
                if self.get_today_count() >= config.DAILY_LIMIT:
                    print(f"[★] 今日 200 条评论目标已达成！")
                    return -1

                # 提取推文链接与 ID
                status_link = tweet.locator("a[href*='/status/']").first
                if not status_link.count():
                    continue

                href = status_link.get_attribute("href")
                if not href or "/status/" not in href:
                    continue

                # 过滤引用或非原生链接，提取 tweet_id
                parts = href.split("/status/")
                tweet_id = parts[1].split("?")[0].split("/")[0]

                if self.is_replied(tweet_id):
                    continue

                # 提取推文文字
                text_el = tweet.locator("div[data-testid='tweetText']").first
                tweet_text = text_el.inner_text().strip() if text_el.count() else ""

                if not tweet_text or len(tweet_text) < 5:
                    continue

                print(f"[+] 发现新推文 [{tweet_id}]: {tweet_text[:40]}...")

                # 调用 LLM 生成短评 (严格 <= 20 字)
                reply = llm_client.generate_reply(tweet_text)
                if not reply or len(reply) == 0:
                    print("[!] LLM 生成失败，跳过该推文")
                    continue

                # 执行评论
                full_tweet_url = f"https://x.com/{username}/status/{tweet_id}"
                success = self.reply_to_tweet(page, full_tweet_url, reply)

                if success:
                    self.mark_replied(tweet_id, username, tweet_text, reply)
                    today_done = self.get_today_count()
                    print(f"[进度] 今日已完成: {today_done}/{config.DAILY_LIMIT} 条")

                    # 随机冷却休眠 (模拟真人阅读节奏，安全防风控)
                    sleep_time = random.randint(config.MIN_DELAY_SECONDS, config.MAX_DELAY_SECONDS)
                    print(f"[休眠] 随机冷却等待 {sleep_time} 秒 (~{round(sleep_time/60, 1)}分钟) 进入下一条...")
                    time.sleep(sleep_time)
                    return 1

        except Exception as e:
            print(f"[!] 扫描 @{username} 出错: {e}")

        return 0

    def run(self):
        os.makedirs(config.PROFILE_DIR, exist_ok=True)
        print("=" * 60)
        print(f"Twitter AI 自动评论系统已启动")
        print(f"目标配额: 每天 {config.DAILY_LIMIT} 条")
        print(f"评论限制: 严格 ≤ 20 个字")
        print(f"休眠间隔: {config.MIN_DELAY_SECONDS} ~ {config.MAX_DELAY_SECONDS} 秒")
        print(f"今日已完成: {self.get_today_count()} 条")
        print("=" * 60)

        with sync_playwright() as p:
            browser_context = p.chromium.launch_persistent_context(
                user_data_dir=config.PROFILE_DIR,
                channel=config.BROWSER_CHANNEL,
                headless=config.HEADLESS,
                viewport={"width": 1280, "height": 800},
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox"
                ]
            )

            page = browser_context.pages[0] if browser_context.pages else browser_context.new_page()

            while True:
                today_count = self.get_today_count()
                if today_count >= config.DAILY_LIMIT:
                    print(f"\n[√] 今日评论数已达上限 {config.DAILY_LIMIT} 条。挂起等待次日...")
                    time.sleep(3600)
                    continue

                # 打乱监控列表顺序，模拟真实用户浏览
                targets_pool = list(self.targets)
                random.shuffle(targets_pool)

                replied_in_round = 0
                for target in targets_pool:
                    res = self.scan_target(page, target)
                    if res == -1:
                        break
                    if res == 1:
                        replied_in_round += 1

                # 一轮扫描完后，若这轮无新推文，稍作等待再开启下一轮
                if replied_in_round == 0:
                    idle_sleep = random.randint(120, 240)
                    print(f"[*] 当前列表暂无未回复的新推文，休息 {idle_sleep} 秒后刷新...")
                    time.sleep(idle_sleep)

if __name__ == "__main__":
    bot = ReplyBot()
    bot.run()
