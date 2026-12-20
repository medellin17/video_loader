import os
from dotenv import load_dotenv
from pathlib import Path

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
COOKIES_YT_PATH = os.getenv("COOKIES_YT_PATH")
COOKIES_INST_PATH = os.getenv("COOKIES_INST_PATH")

# Local Bot API server (2 GB uploads). Empty means cloud api.telegram.org (50 MB).
LOCAL_BOT_API_URL = os.getenv("LOCAL_BOT_API_URL", "").strip()

# Chat that receives health alerts. Empty disables the alert channel, but
# /status still works for anyone. Set it with the /id command in the bot.
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID", "").strip()

# How often the background health check runs.
HEALTH_CHECK_INTERVAL_HOURS = int(os.getenv("HEALTH_CHECK_INTERVAL_HOURS", "6"))

BASE_DIR = Path(__file__).parent
DOWNLOAD_DIR = BASE_DIR / "downloads"

# Optional proxy pool for Instagram anonymous requests (one per line:
# host:port:user:pass or a full proxy URL). Empty/missing file = direct only.
INSTAGRAM_PROXIES_FILE = os.getenv(
    "INSTAGRAM_PROXIES_FILE", str(BASE_DIR / "proxies_instagram.txt")
)

# Ensure download directory exists
DOWNLOAD_DIR.mkdir(exist_ok=True)
