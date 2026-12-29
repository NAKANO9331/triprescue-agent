"""所有設定都來自環境變數，程式碼裡不放密鑰。"""
import os


def _i(name: str, default: int) -> int:
    return int(os.getenv(name, default))


DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://postgres@127.0.0.1:5432/triprescue")
REDIS_URL = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
APP_SECRET = os.getenv("APP_SECRET", "dev-only-secret")
DEMO_MODE = os.getenv("DEMO_MODE", "1") == "1"
if not DEMO_MODE and APP_SECRET == "dev-only-secret":
    raise RuntimeError("非展示模式必須設定 APP_SECRET")

# LLM
LLM_MODEL = os.getenv("LLM_MODEL", "mock")        # mock，或「供應商:模型」，例如 openai:<模型名稱>。金鑰用該供應商慣用的環境變數
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "")      # 相容 OpenAI 介面的自架或第三方服務才需要
LLM_REASONING = os.getenv("LLM_REASONING", "low")  # 推理強度，只用於 OpenAI 的推理機型；預設的 medium 對即時對話太慢
LLM_RPM = _i("LLM_RPM", 3000)            # 全域（跨 worker）每分鐘請求上限
LLM_TIMEOUT_S = _i("LLM_TIMEOUT_S", 30)
AGENT_MAX_TURNS = _i("AGENT_MAX_TURNS", 8)
AGENT_DEADLINE_S = _i("AGENT_DEADLINE_S", 60)
MOCK_LATENCY_MS = _i("MOCK_LATENCY_MS", 300)
MOCK_FAIL_RATE = float(os.getenv("MOCK_FAIL_RATE", "0"))

CHAT_DEADLINE_S = _i("CHAT_DEADLINE_S", 40)          # 行程助理回答一個問題的時限
CHAT_CONTEXT_TOKENS = _i("CHAT_CONTEXT_TOKENS", 8000)  # 每次呼叫模型的輸入上限（估算值），超過就從最舊的內容開始壓縮

# 任務
WORKER_CONCURRENCY = _i("WORKER_CONCURRENCY", 32)
WORKER_ROLE = os.getenv("WORKER_ROLE", "all")     # all | core（不碰 AI 任務）| agent（只做 AI 任務）
LEASE_S = _i("LEASE_S", 15)
MAX_ATTEMPTS = _i("MAX_ATTEMPTS", 5)
CHOICE_TTL_S = _i("CHOICE_TTL_S", 1800)

# 資料新鮮度與來源
QUOTE_MAX_AGE_S = _i("QUOTE_MAX_AGE_S", 60)      # 改搭前，票價與座位最多能多舊
SOURCES = [s for s in os.getenv("SOURCES", "").split(",") if s]   # tdx、taoyuan，可多選
POLL_AIRPORTS = os.getenv("POLL_AIRPORTS", "TPE,TSA,KHH").split(",")
TDX_CLIENT_ID = os.getenv("TDX_CLIENT_ID", "")
TDX_CLIENT_SECRET = os.getenv("TDX_CLIENT_SECRET", "")
TAOYUAN_CSV_URL = os.getenv("TAOYUAN_CSV_URL") or "https://odp.taoyuan-airport.com/dataset/2023081816?format=csv"
DUFFEL_TOKEN = os.getenv("DUFFEL_TOKEN", "")

# 模擬航空公司的故障率（展示與測試用）
FAULT_LOST_REQUEST = float(os.getenv("FAULT_LOST_REQUEST", "0"))     # 逾時，對方沒收到
FAULT_LOST_RESPONSE = float(os.getenv("FAULT_LOST_RESPONSE", "0"))   # 逾時，但其實已訂成功

# 帳號與存取
TOKEN_TTL_S = _i("TOKEN_TTL_S", 7 * 86400)
LINK_TTL_S = _i("LINK_TTL_S", 86400)              # 通知信內連結的有效時間
METRICS_TOKEN = os.getenv("METRICS_TOKEN", "")    # 正式模式沒設定就關閉 /metrics
TRUST_PROXY = os.getenv("TRUST_PROXY", "0") == "1"   # 只有在自己的反向代理後面才能開
PUBLIC_URL = os.getenv("PUBLIC_URL", "http://localhost:8000").rstrip("/")
DEMO_RPM = _i("DEMO_RPM", 20)                     # 每個 IP 每分鐘可建立幾個展示行程

# 通知（沒設定就只記錄、不寄出）
SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORT = _i("SMTP_PORT", 587)
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
MAIL_FROM = os.getenv("MAIL_FROM", "TripRescue <noreply@localhost>")
LINE_CHANNEL_TOKEN = os.getenv("LINE_CHANNEL_TOKEN", "")
LINE_CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET", "")
LINE_BOT_ID = os.getenv("LINE_BOT_ID", "")        # 例如 @abc1234，給使用者加好友用

# 生命週期
RECHECK_S = _i("RECHECK_S", 120)                  # 沒有方案時多久再查一次（之後逐漸拉長）
KEEP_DEMO_H = _i("KEEP_DEMO_H", 24)
KEEP_JOBS_D = _i("KEEP_JOBS_D", 7)
KEEP_EVENTS_D = _i("KEEP_EVENTS_D", 90)

# 訂位來源：sim（模擬）或 duffel（只接受測試模式金鑰）
AIRLINE = os.getenv("AIRLINE", "sim")
FX_TWD = {k: float(v) for k, v in (x.split("=") for x in os.getenv("FX_TWD", "TWD=1").split(",") if x)}   # 例如 TWD=1,GBP=42.1

# 高併發：AI 只在背景調整排序，不讓使用者等
LLM_CALLS_PER_CASE = _i("LLM_CALLS_PER_CASE", 3)      # 用來把每分鐘請求額度換算成每分鐘案件數
REFINE_MAX_WAIT_S = _i("REFINE_MAX_WAIT_S", 600)      # 排隊超過這麼久就放棄：那時使用者多半已經選好了
REFINE_WHEN = os.getenv("REFINE_WHEN", "always")      # always | note（只有寫了備註的行程才用 AI，最省額度）
