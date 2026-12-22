from __future__ import annotations

import asyncio
import csv
import io
import logging
import os
import re
import time
import tempfile
import shutil
import secrets
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    ApplicationHandlerStop,
    filters,
)

load_dotenv()

import route_db
import wx_core
import abuse_guard
import ofp_text
import portal_ofp
import portal_sessions

try:
    import route_map
except Exception:
    route_map = None
