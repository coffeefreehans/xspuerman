import os
import sys
import shutil
import json
from dotenv import load_dotenv

# Project Paths
# 当通过 PyInstaller 打包成 exe 时，sys.frozen 为 True
if getattr(sys, 'frozen', False):
    # exe 所在目录作为运行数据根目录 (持久化 browser_profile, .env, targets.json 等)
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
    # PyInstaller 解压静态资源的临时根目录
    RESOURCE_DIR = getattr(sys, '_MEIPASS', BASE_DIR)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    RESOURCE_DIR = BASE_DIR

PROFILE_DIR = os.path.join(BASE_DIR, "browser_profile")
HISTORY_FILE = os.path.join(BASE_DIR, "replied_history.json")
TARGETS_FILE = os.path.join(BASE_DIR, "targets.json")
BLOCKED_KEYWORDS_FILE = os.path.join(BASE_DIR, "blocked_keywords.json")
REST_PERIODS_FILE = os.path.join(BASE_DIR, "rest_periods.json")
ENV_FILE = os.path.join(BASE_DIR, ".env")

DEFAULT_REST_PERIODS = [
    {
        "id": "period_night",
        "name": "夜间深度休息",
        "start": "23:30",
        "end": "08:00",
        "enabled": True
    },
    {
        "id": "period_noon",
        "name": "午间休息",
        "start": "12:30",
        "end": "13:30",
        "enabled": False
    }
]

# 首次打包运行：如果 exe 旁边没有 rest_periods.json，自动释放
if not os.path.exists(REST_PERIODS_FILE):
    src_rest = os.path.join(RESOURCE_DIR, "rest_periods.json")
    if os.path.exists(src_rest):
        try:
            shutil.copyfile(src_rest, REST_PERIODS_FILE)
        except Exception:
            pass
    if not os.path.exists(REST_PERIODS_FILE):
        try:
            with open(REST_PERIODS_FILE, "w", encoding="utf-8") as f:
                json.dump(DEFAULT_REST_PERIODS, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

DEFAULT_BLOCKED_KEYWORDS = [
    "共产党", "中共", "习近平", "六四", "台独", "港独", "法轮功",
    "色情", "抽奖", "空投", "私聊", "菠菜", "赌博", "兼职", "代孕"
]

# 首次打包运行：如果 exe 旁边没有 blocked_keywords.json，自动释放
if not os.path.exists(BLOCKED_KEYWORDS_FILE):
    src_kw = os.path.join(RESOURCE_DIR, "blocked_keywords.json")
    if os.path.exists(src_kw):
        try:
            shutil.copyfile(src_kw, BLOCKED_KEYWORDS_FILE)
        except Exception:
            pass
    if not os.path.exists(BLOCKED_KEYWORDS_FILE):
        try:
            with open(BLOCKED_KEYWORDS_FILE, "w", encoding="utf-8") as f:
                json.dump(DEFAULT_BLOCKED_KEYWORDS, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

# 首次打包运行：如果 exe 旁边没有 targets.json，自动从打包资源中释放一份默认清单
if not os.path.exists(TARGETS_FILE):
    src_targets = os.path.join(RESOURCE_DIR, "targets.json")
    if os.path.exists(src_targets):
        try:
            shutil.copyfile(src_targets, TARGETS_FILE)
        except Exception:
            pass

# 如果没有 .env，尝试从 .env.example 复制一份
if not os.path.exists(ENV_FILE):
    src_env = os.path.join(RESOURCE_DIR, ".env.example")
    if os.path.exists(src_env):
        try:
            shutil.copyfile(src_env, ENV_FILE)
        except Exception:
            pass

# 加载 .env
if os.path.exists(ENV_FILE):
    load_dotenv(ENV_FILE)
else:
    load_dotenv()

# LLM Configuration
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "openai_compatible").lower() # "openai_compatible" or "gemini"
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1")
LLM_MODEL = os.getenv("LLM_MODEL", "deepseek-chat")

# Automation & Safety Settings
DAILY_LIMIT = int(os.getenv("DAILY_LIMIT", "200"))
MAX_COMMENT_LENGTH = int(os.getenv("MAX_COMMENT_LENGTH", "25"))
MIN_DELAY_SECONDS = int(os.getenv("MIN_DELAY_SECONDS", "240"))
MAX_DELAY_SECONDS = int(os.getenv("MAX_DELAY_SECONDS", "420"))

# 抢新鲜推文机制 (抢占大 V 发布前排黄金沙发期)
ENABLE_FRESH_FILTER = os.getenv("ENABLE_FRESH_FILTER", "false").lower() == "true"
MAX_TWEET_AGE_MINUTES = int(os.getenv("MAX_TWEET_AGE_MINUTES", "20"))

# 算法加权与运营自检设置
AUTO_LIKE_ORIGINAL = os.getenv("AUTO_LIKE_ORIGINAL", "true").lower() == "true"
ENABLE_SECOND_REPLY = os.getenv("ENABLE_SECOND_REPLY", "true").lower() == "true"
ENABLE_HEALTH_CHECK = os.getenv("ENABLE_HEALTH_CHECK", "true").lower() == "true"

# 运行模式: mixed(智能混合-监控+主页推荐), foryou(仅主页为你推荐流), targets(仅监控账号)
COMMENT_MODE = os.getenv("COMMENT_MODE", "mixed").lower()

# Twitter Auth & Connection Settings
# 支持直接填入 auth_token 免新建浏览器登录
TWITTER_AUTH_TOKEN = os.getenv("TWITTER_AUTH_TOKEN", "")
TWITTER_CT0 = os.getenv("TWITTER_CT0", "")

# 是否直接接管已打开的真实 Chrome (通过 9222 远程调试端口)
USE_CDP = os.getenv("USE_CDP", "false").lower() == "true"
CDP_URL = os.getenv("CDP_URL", "http://127.0.0.1:9222")

# Browser Settings
BROWSER_CHANNEL = os.getenv("BROWSER_CHANNEL", "chrome") # "chrome" or "msedge"
HEADLESS = os.getenv("HEADLESS", "false").lower() == "true"

# 客户端窗口行为: 是否在关闭界面时最小化到系统托盘 (右下角图标)
CLOSE_TO_TRAY = os.getenv("CLOSE_TO_TRAY", "true").lower() == "true"

