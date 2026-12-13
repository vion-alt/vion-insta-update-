import os

# ---- Credentials (hardcoded as requested; env vars override if set) ----
OWNER_ID = int(os.getenv("OWNER_ID", "8978984075"))
BOT_TOKEN = os.getenv("BOT_TOKEN", "9119853060:AAHFHvznghCj7EykEPt8_8kjOhoSkokgRX8")

# Log bot: a second bot that posts events/errors to the owner and to users with /access
LOG_BOT_TOKEN = os.getenv("LOG_BOT_TOKEN", "9038957271:AAGSZtqBKD0-Kn6MoRgyqqMr2gBbUMCw4Sw")

# Session bot: a third bot that sends each user their own saved Instagram session IDs (create it in BotFather)
SESSION_BOT_TOKEN = os.getenv("SESSION_BOT_TOKEN", "9002223937:AAHj29dyQx6rvLN-qOSo8Yf65yyFbelC4Q4")

# ---- Behaviour ----
AUTODELETE_SECS = 5      # command answers are deleted after this many seconds (not !menu / !ping / !status)
DEFAULT_DELAY = 0.1      # seconds between replies
POLL_INTERVAL = 0.2      # seconds between Instagram inbox checks
MIN_DELAY = 0.0
WORKER_GAP = 0.015       # seconds between one worker's start and the next
ACCOUNT_GAP = 0.015      # seconds between hosted accounts when several run the same task / reply to the same message
SEND_WORKERS = 3         # parallel senders for !swipe / !attack (higher = faster, riskier)

# Where state/session live. On Railway/Docker point this at a persistent volume.
DATA_DIR = os.getenv("DATA_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
os.makedirs(DATA_DIR, exist_ok=True)
STATE_FILE = os.path.join(DATA_DIR, "state.json")
ACCOUNTS_DIR = os.path.join(DATA_DIR, "accounts")
os.makedirs(ACCOUNTS_DIR, exist_ok=True)

# Shown to users whose timed access expired, so they know who to ask. Without it the bot looks the owner up itself.
OWNER_USERNAME = os.getenv("OWNER_USERNAME", "iclvion")
