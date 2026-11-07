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
IMITATION_TARGETS_FILE = os.path.join(BASE_DIR, "imitation_targets.json")
IMITATION_TWEETS_FILE = os.path.join(BASE_DIR, "imitation_tweets.json")
IMITATION_DRAFTS_FILE = os.path.join(BASE_DIR, "imitation_drafts.json")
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
    # 政治体制与机关
    "共产党", "中共", "党中央", "政治局", "常委", "中央委员", "军委", "副主席", "中纪委", "监察委", "国务院", "网信办", "宣传部", "统战部", "中南海", "体制内", "赵家人", "新华社", "人民日报", "环球时报", "学习强国", "党代会", "二十大", "全会", "五中全会", "三中全会", "四中全会", "公报", "两会", "政协", "人大",
    # 领导人与政治人物
    "习近平", "习总", "习大大", "习主席", "习包子", "包子", "一尊", "刁大犬", "梁家河", "总加速师", "彭丽媛", "毛泽东", "邓小平", "江泽民", "胡锦涛", "温家宝", "李克强", "李强", "蔡奇", "王沪宁", "丁薛祥", "李希", "韩正", "张又侠", "张升民", "何卫东", "王小洪", "薄熙来", "周永康",
    # 历史事件与社会敏感事件
    "六四", "8964", "天安门事件", "白纸运动", "白纸革命", "乌鲁木齐中路", "彭载舟", "四通桥", "动态清零", "方舱",
    # 涉台/涉港/涉疆/涉藏
    "台独", "港独", "藏独", "疆独", "台湾独立", "光复香港", "时代革命", "新疆人权", "集中营", "再教育营", "达赖", "赖清德", "蔡英文", "民进党", "台海战争", "武统", "攻台",
    # 海外反共/宗教政治
    "法轮功", "真善忍", "李洪志", "大纪元", "新唐人", "看中国", "退党", "三退", "天灭中共", "新中国联邦", "郭文贵", "李老师不是你老师", "多伦多方脸", "王志安", "变态辣椒",
    # 网络键政与时政黑话
    "建政", "键政", "支那", "支黑", "图纸", "屠支", "献忠", "张献忠", "润学", "润美", "走线", "反共", "反华", "辱华", "中国崩溃", "反贼", "粉红", "小粉红", "自干五", "战狼", "五毛", "境外势力", "查水表", "喝茶", "国保", "国安", "便衣", "晶哥", "维稳", "删帖", "封杀", "禁言", "炸号", "敏感词", "上访", "截访", "黑监狱", "暴政", "独裁", "专制", "极权", "政治犯", "思想罪", "翻墙", "梯子", "VPN",
    # 国际敏感冲突
    "特朗普", "拜登", "贺锦丽", "佩洛西", "普京", "泽连斯基", "俄乌战争", "哈马斯", "以色列",
    # 垃圾广告与黑灰产
    "色情", "抽奖", "空投", "私聊", "菠菜", "赌博", "兼职", "代孕", "约炮", "资金盘", "杀猪盘", "裸聊"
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
MAX_COMMENT_LENGTH = int(os.getenv("MAX_COMMENT_LENGTH", "35"))
MIN_DELAY_SECONDS = int(os.getenv("MIN_DELAY_SECONDS", "240"))
MAX_DELAY_SECONDS = int(os.getenv("MAX_DELAY_SECONDS", "420"))

# 潜力热帖追踪与早鸟抢评机制 (Viral Momentum Tracker)
# 整合热帖监听与抢沙发，在推文发酵前抢先锁定黄金沙发前排位，自动淘汰冷门死水
ENABLE_HOT_POST_FILTER = os.getenv("ENABLE_HOT_POST_FILTER", "true").lower() == "true"
VIRAL_PRESET = os.getenv("VIRAL_PRESET", "early") # early (敏锐早鸟), balanced (稳健潜力), mature (成型爆款), custom (自定义)
VIRAL_EARLY_WINDOW_MINS = int(os.getenv("VIRAL_EARLY_WINDOW_MINS", "30")) # 早鸟黄金抢评窗口期（分钟）
VIRAL_EARLY_MIN_LIKES = int(os.getenv("VIRAL_EARLY_MIN_LIKES", "2")) # 早鸟期极低起跑门槛（只要有微弱互动即抢评）
MIN_HOT_LIKES = int(os.getenv("MIN_HOT_LIKES", "15")) # 成型爆款点赞门槛（下调至 15 更切合推特发酵期）
MIN_HOT_REPLIES = int(os.getenv("MIN_HOT_REPLIES", "3")) # 成型爆款评论门槛
MIN_HOT_VIEWS = int(os.getenv("MIN_HOT_VIEWS", "2000")) # 成型爆款浏览量门槛
MAX_TWEET_AGE_MINUTES = int(os.getenv("MAX_TWEET_AGE_MINUTES", "240")) # 推文生命周期上限（分钟，默认 4 小时）
ENABLE_FRESH_FILTER = os.getenv("ENABLE_FRESH_FILTER", "false").lower() == "true" # 兼容保留
ONLY_VERIFIED_USERS = os.getenv("ONLY_VERIFIED_USERS", "false").lower() == "true"

# 人群画像与活人评论人设风格
TARGET_LANGUAGE = os.getenv("TARGET_LANGUAGE", "all")  # 目标推文语种，可多选: en, zh, ja, ko, ru, es 或 all (不限)
REPLY_LANGUAGE = os.getenv("REPLY_LANGUAGE", "zh")  # zh (中文), en (英文)
FILTER_COSMETICS = os.getenv("FILTER_COSMETICS", "true").lower() == "true"
COMMENT_STYLE = os.getenv("COMMENT_STYLE", "human_spicy")  # human_spicy(毒舌吐槽), human_worker(打工人共鸣), human_meme(冲浪乐子人), human_insight(清醒洞察), human_daily(随性老友), custom(自定义)
COMMENT_STYLE_PROMPT = os.getenv("COMMENT_STYLE_PROMPT", "")
ACCOUNT_PERSONA = os.getenv(
    "ACCOUNT_PERSONA",
    "中文互联网资深冲浪活人博主，接地气、有网梗、幽默辛辣、反内卷，聚焦科技、数码、商业、职场现实与生活趣闻。严禁参与女性美妆护肤、化妆品推销及异国外语广告。"
)


# 运营自检设置
ENABLE_SECOND_REPLY = os.getenv("ENABLE_SECOND_REPLY", "true").lower() == "true"
MAX_SECOND_REPLIES_PER_TWEET = int(os.getenv("MAX_SECOND_REPLIES_PER_TWEET", "1"))
DAILY_SECOND_REPLY_LIMIT = int(os.getenv("DAILY_SECOND_REPLY_LIMIT", "20"))
ENABLE_HEALTH_CHECK = os.getenv("ENABLE_HEALTH_CHECK", "true").lower() == "true"
AUTO_LIKE_ON_REPLY = os.getenv("AUTO_LIKE_ON_REPLY", "false").lower() == "true"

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

