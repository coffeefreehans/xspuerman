"""
Twitter Bot 服务控制中心
------------------------
支持多线程启动、停止、实时日志推流，为前端 GUI 提供控制接口。
"""

import os
import sys
import time
import json
import random
import threading
from datetime import datetime, timezone
from collections import deque
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

import config
import llm_client

class BotService:
    def __init__(self):
        self.is_running = False
        self.current_action = "空闲待命"
        self.stop_requested = False
        self.thread = None
        self.logs = deque(maxlen=300)
        self.log_subscribers = []
        self.lock = threading.Lock()
        self._in_rest_logged = False

    def log(self, message: str, level: str = "info"):
        now_str = datetime.now().strftime("%H:%M:%S")
        entry = {
            "time": now_str,
            "message": message,
            "level": level # info, success, warning, error, ai
        }
        self.logs.append(entry)
        # 打印至标准输出
        print(f"[{now_str}] [{level.upper()}] {message}")
        # 通知所有 SSE 监听者
        for q in list(self.log_subscribers):
            try:
                q.put(entry)
            except Exception:
                pass

    def get_history(self) -> dict:
        if os.path.exists(config.HISTORY_FILE):
            try:
                with open(config.HISTORY_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {"daily_stats": {}, "replied_ids": {}}

    def save_history(self, history: dict):
        try:
            with open(config.HISTORY_FILE, "w", encoding="utf-8") as f:
                json.dump(history, f, ensure_ascii=False, indent=2)
        except Exception as e:
            self.log(f"保存历史记录失败: {e}", "error")

    def get_today_count(self) -> int:
        history = self.get_history()
        today = datetime.now().strftime("%Y-%m-%d")
        return history["daily_stats"].get(today, 0)

    def mark_replied(self, tweet_id: str, author: str, tweet_text: str, reply_text: str):
        history = self.get_history()
        today = datetime.now().strftime("%Y-%m-%d")
        history["daily_stats"][today] = history["daily_stats"].get(today, 0) + 1
        history["replied_ids"][tweet_id] = {
            "author": author,
            "tweet_text": tweet_text,
            "reply_text": reply_text,
            "timestamp": datetime.now().isoformat()
        }
        self.save_history(history)

    def is_replied(self, tweet_id: str) -> bool:
        history = self.get_history()
        return tweet_id in history.get("replied_ids", {})

    def get_blocked_keywords(self) -> list:
        if os.path.exists(config.BLOCKED_KEYWORDS_FILE):
            try:
                with open(config.BLOCKED_KEYWORDS_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return getattr(config, "DEFAULT_BLOCKED_KEYWORDS", [])

    def find_blocked_keyword(self, *texts) -> str | None:
        """检查文本是否包含任何屏蔽关键词，不区分大小写"""
        keywords = self.get_blocked_keywords()
        combined = " ".join([t for t in texts if t]).lower()
        for kw in keywords:
            kw_clean = str(kw).strip().lower()
            if kw_clean and kw_clean in combined:
                return str(kw).strip()
        return None

    def get_tweet_age_minutes(self, tweet) -> float | None:
        """
        从推文卡片中提取发布时间并计算距离当前时间的分钟数 (支持 ISO 时间与相对描述 fallback)
        """
        try:
            time_el = tweet.locator("time").first
            if not time_el.count():
                return None
            dt_str = time_el.get_attribute("datetime")
            if dt_str:
                # 兼容形如 2026-10-30T02:15:30.000Z 的 UTC 时间
                clean_dt = dt_str.replace("Z", "+00:00")
                tweet_dt = datetime.fromisoformat(clean_dt)
                now_utc = datetime.now(timezone.utc)
                diff_min = (now_utc - tweet_dt).total_seconds() / 60.0
                return max(0.0, diff_min)

            # 若无 datetime 属性，尝试解析展示文本（如 15m, 2h, 45s）
            txt = time_el.inner_text().strip()
            if txt:
                if txt.endswith("s") or "秒" in txt:
                    return 0.5
                if txt.endswith("m") or "分" in txt:
                    num = "".join(c for c in txt if c.isdigit())
                    return float(num) if num else None
                if txt.endswith("h") or "小时" in txt:
                    num = "".join(c for c in txt if c.isdigit())
                    return float(num) * 60.0 if num else None
                if txt.endswith("d") or "天" in txt:
                    num = "".join(c for c in txt if c.isdigit())
                    return float(num) * 1440.0 if num else None
                return 9999.0
        except Exception:
            pass
        return None

    def get_rest_periods(self) -> list:
        if os.path.exists(config.REST_PERIODS_FILE):
            try:
                with open(config.REST_PERIODS_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return getattr(config, "DEFAULT_REST_PERIODS", [])

    def get_active_rest_period(self) -> dict | None:
        """
        检查当前本地时间是否处于任何一个已启用的休息时间段内。
        支持跨午夜时段（例如 23:30 ~ 08:00）以及跨度内的普通时段（例如 12:00 ~ 13:30）。
        """
        periods = self.get_rest_periods()
        if not periods:
            return None

        now = datetime.now().time()
        for p in periods:
            if not p.get("enabled", True):
                continue
            start_str = str(p.get("start", "")).strip()
            end_str = str(p.get("end", "")).strip()
            if not start_str or not end_str:
                continue
            try:
                sh, sm = map(int, start_str.split(":"))
                eh, em = map(int, end_str.split(":"))
                start_time = datetime.strptime(f"{sh:02d}:{sm:02d}", "%H:%M").time()
                end_time = datetime.strptime(f"{eh:02d}:{em:02d}", "%H:%M").time()

                if start_time > end_time:
                    # 跨午夜 (例如 23:30 ~ 08:00)
                    if now >= start_time or now < end_time:
                        return p
                else:
                    # 同一天内 (例如 12:30 ~ 13:30)
                    if start_time <= now < end_time:
                        return p
            except Exception:
                continue

        return None

    def reply_to_tweet(self, page, tweet_url: str, reply_text: str) -> bool:
        # 双重保险：发评瞬间再次校验是否刚进入休息时段
        active_rest = self.get_active_rest_period()
        if active_rest:
            self.log(f"当前已进入休息时段【{active_rest.get('name', '休息')}】，放弃本次发评", "info")
            return False

        try:
            self.current_action = f"打开推文并输入回复"
            self.log(f"访问推文: {tweet_url}", "info")
            page.goto(tweet_url, timeout=30000)
            page.wait_for_load_state("domcontentloaded")
            time.sleep(3)

            if self.stop_requested:
                return False

            textarea = page.locator("div[data-testid='tweetTextarea_0'], div[role='textbox']").first
            textarea.wait_for(state="visible", timeout=10000)
            textarea.click()
            time.sleep(1)

            self.log(f"AI 生成评论 [{len(reply_text)}字]: \"{reply_text}\"", "ai")
            for char in reply_text:
                if self.stop_requested:
                    return False
                textarea.type(char, delay=random.randint(40, 90))

            time.sleep(1.5)

            submit_btn = page.locator(
                "button[data-testid='tweetButtonInline'], button[data-testid='tweetButton']"
            ).first
            submit_btn.wait_for(state="visible", timeout=5000)

            if submit_btn.is_enabled():
                submit_btn.click()
                time.sleep(3)
                self.log(f"评论已成功发送至推文！", "success")
                return True
            else:
                self.log("发送按钮未激活，跳过此条", "warning")
                return False

        except PlaywrightTimeoutError:
            self.log(f"页面超时或未找到回复框: {tweet_url}", "warning")
            return False
        except Exception as e:
            self.log(f"发送异常: {e}", "error")
            return False

    def scan_target(self, page, target: dict) -> int:
        username = target.get("username")
        url = f"https://x.com/{username}"
        self.current_action = f"正在扫描 @{username}"
        self.log(f"正在检查目标: @{username} ({target.get('name', '')})", "info")

        try:
            page.goto(url, timeout=30000)
            page.wait_for_load_state("domcontentloaded")

            # 等待 Twitter 单页应用异步渲染推文组件 (最多等 10 秒)
            try:
                page.wait_for_selector("article", timeout=10000)
            except Exception:
                time.sleep(2)

            # 检查是否被 Twitter 拦截到登录界面
            if "login" in page.url or "onboarding" in page.url or "i/flow" in page.url:
                self.log("⚠️ 检测到尚未登录 Twitter！请在控制台点击【🔑 登录 Twitter】粘贴 auth_token 或 Cookie 免弹窗登录", "warning")
                self.current_action = "等待 Twitter 授权"
                time.sleep(5)
                return 0

            if self.stop_requested:
                return 0

            # 获取所有推文卡片（article 标签）
            tweet_elements = page.locator("article").all()
            if not tweet_elements:
                self.log(f"@{username} 页面暂未发现推文内容", "info")
                return 0

            for tweet in tweet_elements[:3]:
                if self.stop_requested:
                    return 0

                if self.get_today_count() >= config.DAILY_LIMIT:
                    self.log(f"今日已达成 {config.DAILY_LIMIT} 条上限！", "success")
                    return -1

                status_link = tweet.locator("a[href*='/status/']").first
                if not status_link.count():
                    continue

                href = status_link.get_attribute("href")
                if not href or "/status/" not in href:
                    continue

                parts = href.split("/status/")
                tweet_id = parts[1].split("?")[0].split("/")[0]

                if self.is_replied(tweet_id):
                    continue

                text_el = tweet.locator("div[data-testid='tweetText']").first
                tweet_text = text_el.inner_text().strip() if text_el.count() else ""

                if not tweet_text or len(tweet_text) < 5:
                    continue

                author = href.strip("/").split("/status/")[0] if "/status/" in href else username

                # 敏感词与屏蔽关键词前置拦截
                inner_text = tweet.inner_text()
                blocked_kw = self.find_blocked_keyword(tweet_text, inner_text, author)
                if blocked_kw:
                    self.log(f"推文命中屏蔽词【{blocked_kw}】，已自动跳过: @{author}", "warning")
                    continue

                # 抢新鲜推文机制（时效过滤）
                age_min = self.get_tweet_age_minutes(tweet)
                if getattr(config, "ENABLE_FRESH_FILTER", False):
                    max_age = getattr(config, "MAX_TWEET_AGE_MINUTES", 20)
                    if age_min is not None and age_min > max_age:
                        self.log(f"推文发布已超 {round(age_min, 1)} 分钟（超过抢沙发时限 {max_age} 分钟），已自动跳过: @{author}", "info")
                        continue

                age_desc = f" ({round(age_min, 1)}分钟前)" if age_min is not None else ""
                self.log(f"发现新推文{age_desc} [@{author}]: {tweet_text[:35]}...", "info")

                # 调用 LLM
                self.current_action = "AI 正在分析并生成短评..."
                reply = llm_client.generate_reply(tweet_text)
                if not reply or not reply.strip():
                    err_msg = llm_client.get_last_error()
                    if err_msg:
                        self.log(f"AI 未能生成短评（{err_msg}），严格遵循不兜底原则，已跳过该推文", "warning")
                    else:
                        self.log("AI 未能生成有效短评（模型返回空），严格遵循不兜底原则，已跳过该推文", "warning")
                    time.sleep(3)
                    continue

                full_tweet_url = f"https://x.com{href}" if href.startswith("/") else href
                success = self.reply_to_tweet(page, full_tweet_url, reply)

                if success:
                    self.mark_replied(tweet_id, author, tweet_text, reply)
                    done = self.get_today_count()
                    self.log(f"今日进度更新: {done}/{config.DAILY_LIMIT} 条", "success")

                    # 冷却休眠
                    sleep_time = random.randint(config.MIN_DELAY_SECONDS, config.MAX_DELAY_SECONDS)
                    self.current_action = f"冷却休眠 ({sleep_time}s)"
                    self.log(f"安全防风控休眠 {sleep_time} 秒 (~{round(sleep_time/60, 1)}分钟)...", "info")

                    # 可被中途打断的休眠
                    for _ in range(sleep_time):
                        if self.stop_requested:
                            break
                        time.sleep(1)

                    return 1

        except Exception as e:
            self.log(f"扫描 @{username} 异常: {e}", "error")

        return 0

    def scan_home_feed(self, page) -> int:
        """扫描 Twitter 个人主页时间线 (Home Timeline)，抓取日常最新推文发评"""
        url = "https://x.com/home"
        self.current_action = "正在扫描个人时间线推文"
        self.log("正在检查【自己的主页时间线 (Home Timeline)】推文...", "info")

        try:
            page.goto(url, timeout=30000)
            page.wait_for_load_state("domcontentloaded")

            try:
                page.wait_for_selector("article", timeout=10000)
            except Exception:
                time.sleep(2)

            if "login" in page.url or "onboarding" in page.url or "i/flow" in page.url:
                self.log("⚠️ 检测到尚未登录 Twitter！请在控制台点击【🔑 登录 Twitter】粘贴 auth_token 或 Cookie 免弹窗登录", "warning")
                self.current_action = "等待 Twitter 授权"
                time.sleep(5)
                return 0

            if self.stop_requested:
                return 0

            # 滚动检查最多 3 屏，寻找一条未回复过的日常推文
            for scroll_round in range(3):
                if self.stop_requested:
                    return 0

                tweet_elements = page.locator("article").all()
                if not tweet_elements:
                    time.sleep(2)
                    continue

                for tweet in tweet_elements:
                    if self.stop_requested:
                        return 0

                    if self.get_today_count() >= config.DAILY_LIMIT:
                        self.log(f"今日已达成 {config.DAILY_LIMIT} 条上限！", "success")
                        return -1

                    status_link = tweet.locator("a[href*='/status/']").first
                    if not status_link.count():
                        continue

                    href = status_link.get_attribute("href")
                    if not href or "/status/" not in href:
                        continue

                    parts = href.split("/status/")
                    tweet_id = parts[1].split("?")[0].split("/")[0]

                    if self.is_replied(tweet_id):
                        continue

                    # 排除推广广告
                    inner_text = tweet.inner_text()
                    if "Promoted" in inner_text or "推广" in inner_text or "Ad" in inner_text:
                        continue

                    text_el = tweet.locator("div[data-testid='tweetText']").first
                    tweet_text = text_el.inner_text().strip() if text_el.count() else ""

                    if not tweet_text or len(tweet_text) < 5:
                        continue

                    author = href.strip("/").split("/status/")[0]

                    # 敏感词与屏蔽关键词前置拦截
                    blocked_kw = self.find_blocked_keyword(tweet_text, inner_text, author)
                    if blocked_kw:
                        self.log(f"主页推文命中屏蔽词【{blocked_kw}】，已自动跳过: @{author}", "warning")
                        continue

                    # 抢新鲜推文机制（时效过滤）
                    age_min = self.get_tweet_age_minutes(tweet)
                    if getattr(config, "ENABLE_FRESH_FILTER", False):
                        max_age = getattr(config, "MAX_TWEET_AGE_MINUTES", 20)
                        if age_min is not None and age_min > max_age:
                            self.log(f"时间线推文发布已超 {round(age_min, 1)} 分钟（超过抢沙发时限 {max_age} 分钟），已自动跳过: @{author}", "info")
                            continue

                    age_desc = f" ({round(age_min, 1)}分钟前)" if age_min is not None else ""
                    self.log(f"发现时间线新推文{age_desc} [@{author}]: {tweet_text[:35]}...", "info")

                    self.current_action = "AI 正在分析并生成短评..."
                    reply = llm_client.generate_reply(tweet_text)
                    if not reply or not reply.strip():
                        err_msg = llm_client.get_last_error()
                        if err_msg:
                            self.log(f"AI 未能生成短评（{err_msg}），严格遵循不兜底原则，已跳过该推文", "warning")
                        else:
                            self.log("AI 未能生成有效短评（模型返回空），严格遵循不兜底原则，已跳过该推文", "warning")
                        time.sleep(3)
                        continue

                    full_tweet_url = f"https://x.com{href}" if href.startswith("/") else href
                    success = self.reply_to_tweet(page, full_tweet_url, reply)

                    if success:
                        self.mark_replied(tweet_id, author, tweet_text, reply)
                        done = self.get_today_count()
                        self.log(f"今日进度更新: {done}/{config.DAILY_LIMIT} 条", "success")

                        sleep_time = random.randint(config.MIN_DELAY_SECONDS, config.MAX_DELAY_SECONDS)
                        self.current_action = f"冷却休眠 ({sleep_time}s)"
                        self.log(f"安全防风控休眠 {sleep_time} 秒 (~{round(sleep_time/60, 1)}分钟)...", "info")

                        for _ in range(sleep_time):
                            if self.stop_requested:
                                break
                            time.sleep(1)

                        return 1

                # 模拟轻度滚屏加载更多新鲜时间线
                try:
                    page.mouse.wheel(0, 800)
                    time.sleep(2)
                except Exception:
                    pass

        except Exception as e:
            self.log(f"扫描主页时间线异常: {e}", "error")

        return 0

    def _clean_lingering_locks(self):
        """清理残留的 Chrome 锁文件与僵尸进程，防止 ProcessSingleton 冲突"""
        try:
            # 清理可能占用 browser_profile 的孤儿 chrome 进程
            cmd = 'Get-CimInstance Win32_Process -Filter "Name = \'chrome.exe\'" | Where-Object { $_.CommandLine -like "*browser_profile*" } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }'
            import subprocess
            creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            subprocess.run(["powershell", "-Command", cmd], capture_output=True, timeout=5, creationflags=creationflags)
        except Exception:
            pass

        # 尝试删除根目录下的残留锁文件
        for lock_name in ["SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile"]:
            fpath = os.path.join(config.PROFILE_DIR, lock_name)
            if os.path.exists(fpath):
                try:
                    os.remove(fpath)
                except Exception:
                    pass

    def _worker_loop(self):
        self.log("Twitter AI 自动运营工作线程已启动", "success")
        os.makedirs(config.PROFILE_DIR, exist_ok=True)
        self._clean_lingering_locks()
        time.sleep(1)

        real_ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"

        try:
            with sync_playwright() as p:
                browser_context = None

                # 选项 1：直接接管已打开的真实 Chrome (通过 9222 调试端口，无需新建浏览器)
                if getattr(config, "USE_CDP", False):
                    try:
                        cdp_url = getattr(config, "CDP_URL", "http://127.0.0.1:9222")
                        self.log(f"正在接管本地已运行 Chrome ({cdp_url})...", "info")
                        cdp_browser = p.chromium.connect_over_cdp(cdp_url)
                        browser_context = cdp_browser.contexts[0] if cdp_browser.contexts else cdp_browser.new_context()
                        self.log("成功接管当前运行中的 Chrome，无需新建浏览器！", "success")
                    except Exception as cdp_err:
                        self.log(f"接管本地 Chrome 失败: {cdp_err}，正在使用独立环境", "warning")

                # 选项 2：独立启动环境
                if browser_context is None:
                    # 重试最多 3 次启动浏览器上下文，避免锁文件未完全释放
                    for attempt in range(3):
                        try:
                            browser_context = p.chromium.launch_persistent_context(
                                user_data_dir=config.PROFILE_DIR,
                                channel=config.BROWSER_CHANNEL,
                                headless=config.HEADLESS,
                                user_agent=real_ua,
                                viewport={"width": 1280, "height": 800},
                                args=[
                                    "--disable-blink-features=AutomationControlled",
                                    "--no-sandbox"
                                ]
                            )
                            break
                        except Exception as err:
                            if "ProcessSingleton" in str(err) and attempt < 2:
                                self.log(f"检测到浏览器文件被占用，等待释放并重试 ({attempt+1}/3)...", "warning")
                                self._clean_lingering_locks()
                                time.sleep(2.5)
                            else:
                                raise err

                # 自动注入已保存的 Twitter Cookie 授权令牌 (auth_token)，彻底告别新建浏览器登录
                auth_token = getattr(config, "TWITTER_AUTH_TOKEN", "").strip()
                if auth_token:
                    cookies_to_add = [
                        {
                            "name": "auth_token",
                            "value": auth_token,
                            "domain": ".x.com",
                            "path": "/",
                            "httpOnly": True,
                            "secure": True,
                            "sameSite": "None"
                        },
                        {
                            "name": "auth_token",
                            "value": auth_token,
                            "domain": ".twitter.com",
                            "path": "/",
                            "httpOnly": True,
                            "secure": True,
                            "sameSite": "None"
                        }
                    ]
                    ct0_val = getattr(config, "TWITTER_CT0", "").strip()
                    if ct0_val:
                        cookies_to_add.extend([
                            {"name": "ct0", "value": ct0_val, "domain": ".x.com", "path": "/", "secure": True},
                            {"name": "ct0", "value": ct0_val, "domain": ".twitter.com", "path": "/", "secure": True}
                        ])
                    try:
                        browser_context.add_cookies(cookies_to_add)
                        self.log("已自动应用 Twitter Cookie 授权凭据 (auth_token)，实现免登录自动化", "info")
                    except Exception as ck_err:
                        self.log(f"注入 Cookie 失败: {ck_err}", "warning")

                page = browser_context.pages[0] if browser_context.pages else browser_context.new_page()

                while not self.stop_requested:
                    # 检查是否处于设定的休息时间段 (支持多时段暂停不发评)
                    active_rest = self.get_active_rest_period()
                    if active_rest:
                        period_name = active_rest.get('name') or '休息时段'
                        time_range = f"{active_rest.get('start')} ~ {active_rest.get('end')}"
                        self.current_action = f"休眠休息中 ({period_name} {time_range})"
                        if not getattr(self, "_in_rest_logged", False):
                            self.log(f"⏰ 进入休息时段【{period_name} ({time_range})】，期间暂停发评，模拟真实作息防封...", "info")
                            self._in_rest_logged = True

                        for _ in range(6):
                            if self.stop_requested:
                                break
                            time.sleep(5)
                        continue
                    else:
                        if getattr(self, "_in_rest_logged", False):
                            self.log("⏰ 休息时段已结束，自动恢复自动化扫描与发评！", "success")
                            self._in_rest_logged = False

                    today_count = self.get_today_count()
                    if today_count >= config.DAILY_LIMIT:
                        self.current_action = "今日配额已满，等待次日"
                        self.log(f"今日评论已满 {config.DAILY_LIMIT} 条，暂停扫描", "info")
                        for _ in range(3600):
                            if self.stop_requested:
                                break
                            time.sleep(1)
                        continue

                    mode = getattr(config, "COMMENT_MODE", "mixed")
                    replied_in_round = 0

                    if mode == "foryou":
                        # 模式 1: 仅主页推荐流
                        res = self.scan_home_feed(page)
                        if res == 1:
                            replied_in_round += 1
                    elif mode == "targets":
                        # 模式 2: 仅监控列表博主
                        targets = []
                        if os.path.exists(config.TARGETS_FILE):
                            with open(config.TARGETS_FILE, "r", encoding="utf-8") as f:
                                targets = json.load(f)

                        if not targets:
                            self.log("监控清单为空，请在设置中添加目标账号", "warning")
                            time.sleep(10)
                            continue

                        shuffled_targets = list(targets)
                        random.shuffle(shuffled_targets)

                        for t in shuffled_targets:
                            if self.stop_requested:
                                break
                            res = self.scan_target(page, t)
                            if res == -1:
                                break
                            if res == 1:
                                replied_in_round += 1
                    else:
                        # 模式 3 (默认): 监控博主优先 + 日常主页时间线回复 (mixed)
                        targets = []
                        if os.path.exists(config.TARGETS_FILE):
                            with open(config.TARGETS_FILE, "r", encoding="utf-8") as f:
                                targets = json.load(f)

                        # 1. 优先扫描监控目标账号 (targets.json)，若有新推文优先抢沙发神评
                        for t in targets:
                            if self.stop_requested:
                                break
                            res = self.scan_target(page, t)
                            if res == -1:
                                break
                            if res == 1:
                                replied_in_round += 1

                        # 2. 日常回复核心：从自己的主页时间线 (Home Timeline) 抓取推文发评
                        if not self.stop_requested and self.get_today_count() < config.DAILY_LIMIT:
                            res = self.scan_home_feed(page)
                            if res == 1:
                                replied_in_round += 1

                    if not self.stop_requested and replied_in_round == 0:
                        idle_wait = random.randint(120, 200)
                        self.current_action = f"本轮扫描完毕，等待 {idle_wait}s 刷新"
                        self.log(f"本轮未发现可评论的新推文，等待 {idle_wait} 秒后重新轮询...", "info")
                        for _ in range(idle_wait):
                            if self.stop_requested:
                                break
                            time.sleep(1)

                browser_context.close()

        except Exception as e:
            self.log(f"工作线程异常退出: {e}", "error")
        finally:
            self.is_running = False
            self.current_action = "已停止"
            self.log("Twitter AI 自动运营工作线程已停止", "warning")

    def start(self) -> bool:
        with self.lock:
            if self.is_running:
                return False
            self.is_running = True
            self.stop_requested = False
            self.current_action = "正在初始化浏览器..."
            self.thread = threading.Thread(target=self._worker_loop, daemon=True)
            self.thread.start()
            return True

    def stop(self) -> bool:
        with self.lock:
            if not self.is_running:
                return False
            self.stop_requested = True
            self.current_action = "正在停止..."
            self.log("收到停止指令，正在安全关闭当前任务...", "warning")
            return True

# 全局单例
bot_service = BotService()
