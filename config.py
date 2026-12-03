import os
from dotenv import load_dotenv

load_dotenv()
BOT_TOKEN = os.getenv('BOT_TOKEN', '').strip()
DATABASE_URL = os.getenv('DATABASE_URL', '').strip()
ADMIN_IDS = frozenset(int(x.strip()) for x in os.getenv('ADMIN_IDS', '').split(',') if x.strip())
BOT_LINK = 'https://t.me/Secrt_Santa_robot'

CHANNEL_LINK = 'https://t.me/weather_worldmap'
WEATHER_BOT_LINK = 'https://t.me/Weather_worldmap_bot'
