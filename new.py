"""
GitHub Daily Commit Bot — улучшенная версия
- Автовосстановление при ошибках
- Retry логика для GitHub API
- Валидация токена
- Защита от дублей коммитов
- Пауза/возобновление
- Подробный статус
- /reset для перезапуска

Установка: pip install python-telegram-bot requests apscheduler
Запуск:    BOT_TOKEN=токен python bot.py
"""

import os
import sqlite3
import asyncio
import base64
import logging
import time
from datetime import datetime, timezone
from functools import wraps

import requests
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from telegram import Update, ReplyKeyboardRemove, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    CallbackQueryHandler, filters, ContextTypes, ConversationHandler,
)
from telegram.error import TelegramError

# ─────────────────────────────────────────────
# НАСТРОЙКИ
# ─────────────────────────────────────────────
BOT_TOKEN   = os.getenv("BOT_TOKEN", "8552815437:AAFQoYpXIQxQq_PRHtVApWjFfql1mY7-S2Y")
DB_PATH     = "users.db"
COMMIT_HOUR = int(os.getenv("COMMIT_HOUR", "10"))   # час UTC для коммита
COMMIT_MIN  = int(os.getenv("COMMIT_MIN",  "0"))

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
log = logging.getLogger(__name__)

# ─────────────────────────────────────────────
# СОСТОЯНИЯ ДИАЛОГА
# ─────────────────────────────────────────────
GITHUB_LOGIN, GITHUB_PASSWORD, REPO_NAME, FILE_UPLOAD = range(4)

# ─────────────────────────────────────────────
# БАЗА ДАННЫХ
# ─────────────────────────────────────────────
COLS = [
    "chat_id", "github_login", "github_token", "repo_name",
    "file_content", "file_name", "current_line", "total_lines",
    "setup_done", "paused", "last_commit_date", "fail_count",
]

def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                chat_id          INTEGER PRIMARY KEY,
                github_login     TEXT,
                github_token     TEXT,
                repo_name        TEXT,
                file_content     TEXT,
                file_name        TEXT,
                current_line     INTEGER DEFAULT 0,
                total_lines      INTEGER DEFAULT 0,
                setup_done       INTEGER DEFAULT 0,
                paused           INTEGER DEFAULT 0,
                last_commit_date TEXT    DEFAULT '',
                fail_count       INTEGER DEFAULT 0
            )
        """)
        # Добавляем колонки если их нет (миграция)
        for col, typedef in [
            ("paused",           "INTEGER DEFAULT 0"),
            ("last_commit_date", "TEXT DEFAULT ''"),
            ("fail_count",       "INTEGER DEFAULT 0"),
        ]:
            try:
                conn.execute(f"ALTER TABLE users ADD COLUMN {col} {typedef}")
            except Exception:
                pass

def db_save(chat_id: int, **kwargs):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT OR IGNORE INTO users (chat_id) VALUES (?)", (chat_id,))
        for key, val in kwargs.items():
            conn.execute(f"UPDATE users SET {key}=? WHERE chat_id=?", (val, chat_id))

def db_get(chat_id: int) -> dict | None:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE chat_id=?", (chat_id,)
        ).fetchone()
    return dict(zip(COLS, row)) if row else None

def db_all_active() -> list[int]:
    """Все пользователи у которых есть незакоммиченные строки и не на паузе."""
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT chat_id FROM users "
            "WHERE setup_done=1 AND paused=0 AND current_line < total_lines"
        ).fetchall()
    return [r[0] for r in rows]

# ─────────────────────────────────────────────
# GITHUB API с retry
# ─────────────────────────────────────────────
def _gh_request(method: str, url: str, token: str, **kwargs) -> requests.Response | None:
    """Выполняет HTTP запрос с 3 попытками и экспоненциальной задержкой."""
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    for attempt in range(3):
        try:
            resp = requests.request(
                method, url, headers=headers, timeout=15, **kwargs
            )
            # 429 — rate limit, ждём
            if resp.status_code == 429:
                wait = int(resp.headers.get("Retry-After", 60))
                log.warning(f"Rate limit hit, waiting {wait}s")
                time.sleep(wait)
                continue
            return resp
        except requests.RequestException as e:
            log.error(f"Request attempt {attempt+1}/3 failed: {e}")
            if attempt < 2:
                time.sleep(2 ** attempt)
    return None

def validate_token(token: str) -> tuple[bool, str]:
    """Проверяет токен и возвращает (ok, username_or_error)."""
    resp = _gh_request("GET", "https://api.github.com/user", token)
    if resp is None:
        return False, "Нет соединения с GitHub"
    if resp.status_code == 401:
        return False, "Неверный токен"
    if resp.status_code == 403:
        return False, "Токен не имеет нужных прав"
    if resp.status_code == 200:
        return True, resp.json().get("login", "")
    return False, f"Ошибка GitHub: {resp.status_code}"

def repo_exists(token: str, login: str, repo: str) -> bool:
    resp = _gh_request("GET", f"https://api.github.com/repos/{login}/{repo}", token)
    return resp is not None and resp.status_code == 200

def create_repo(token: str, repo: str) -> bool:
    resp = _gh_request(
        "POST", "https://api.github.com/user/repos", token,
        json={"name": repo, "private": False, "auto_init": True},
    )
    return resp is not None and resp.status_code == 201

def get_file_sha(token: str, login: str, repo: str, filename: str) -> str | None:
    resp = _gh_request(
        "GET", f"https://api.github.com/repos/{login}/{repo}/contents/{filename}", token
    )
    if resp and resp.status_code == 200:
        return resp.json().get("sha")
    return None

def push_file(token: str, login: str, repo: str, filename: str,
              content: str, message: str) -> tuple[bool, str]:
    """
    Пушит файл в репозиторий.
    Возвращает (success, error_message).
    """
    sha = get_file_sha(token, login, repo, filename)
    encoded = base64.b64encode(content.encode("utf-8")).decode("utf-8")
    payload: dict = {"message": message, "content": encoded}
    if sha:
        payload["sha"] = sha

    resp = _gh_request(
        "PUT",
        f"https://api.github.com/repos/{login}/{repo}/contents/{filename}",
        token,
        json=payload,
    )
    if resp is None:
        return False, "Нет соединения с GitHub"
    if resp.status_code in (200, 201):
        return True, ""
    try:
        msg = resp.json().get("message", resp.text)
    except Exception:
        msg = resp.text
    return False, f"GitHub вернул {resp.status_code}: {msg}"

# ─────────────────────────────────────────────
# ПРОГРЕСС-БАР
# ─────────────────────────────────────────────
def progress_bar(current: int, total: int, width: int = 20) -> str:
    if total == 0:
        return "░" * width + " 0%"
    pct    = current / total
    filled = int(pct * width)
    bar    = "█" * filled + "░" * (width - filled)
    return f"{bar} {int(pct*100)}%"

# ─────────────────────────────────────────────
# КЛАВИАТУРЫ
# ─────────────────────────────────────────────
def status_keyboard(paused: bool) -> InlineKeyboardMarkup:
    pause_btn = (
        InlineKeyboardButton("▶️ Возобновить", callback_data="resume")
        if paused else
        InlineKeyboardButton("⏸ Пауза",        callback_data="pause")
    )
    return InlineKeyboardMarkup([[
        pause_btn,
        InlineKeyboardButton("🔁 Сбросить", callback_data="reset_confirm"),
    ]])

# ─────────────────────────────────────────────
# ХЭНДЛЕРЫ ДИАЛОГА
# ─────────────────────────────────────────────
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 *GitHub Daily Commit Bot*\n\n"
        "Я буду добавлять твой код на GitHub по одной строке каждый день — "
        "так GitHub граф активности будет зелёным 🌿\n\n"
        "Введи свой *GitHub username*:",
        parse_mode="Markdown",
    )
    return GITHUB_LOGIN

async def handle_login(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["login"] = update.message.text.strip()
    await update.message.reply_text(
        "🔑 Введи *Personal Access Token* от GitHub\n\n"
        "_(Получить: GitHub → Settings → Developer settings → "
        "Personal access tokens → Generate new token → выбери `repo`)_",
        parse_mode="Markdown",
    )
    return GITHUB_PASSWORD

async def handle_password(update: Update, context: ContextTypes.DEFAULT_TYPE):
    token = update.message.text.strip()
    msg   = await update.message.reply_text("⏳ Проверяю токен...")

    ok, result = validate_token(token)
    if not ok:
        await msg.edit_text(
            f"❌ {result}\n\nВведи логин заново:"
        )
        return GITHUB_LOGIN

    # result = реальный username из GitHub
    context.user_data["login"] = result
    context.user_data["token"] = token
    db_save(update.effective_chat.id, github_login=result, github_token=token)

    await msg.edit_text(
        f"✅ Токен принят! Аккаунт: *{result}*\n\n"
        f"📁 Введи название репозитория (создам если не существует):",
        parse_mode="Markdown",
    )
    return REPO_NAME

async def handle_repo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id   = update.effective_chat.id
    repo_name = update.message.text.strip()
    login     = context.user_data["login"]
    token     = context.user_data["token"]

    # Валидация имени репо
    if not repo_name.replace("-", "").replace("_", "").replace(".", "").isalnum():
        await update.message.reply_text(
            "❌ Недопустимое имя репозитория. Используй буквы, цифры, `-`, `_`\n"
            "Попробуй снова:",
            parse_mode="Markdown",
        )
        return REPO_NAME

    msg = await update.message.reply_text("⏳ Проверяю репозиторий...")

    if not repo_exists(token, login, repo_name):
        await msg.edit_text(f"📦 Создаю репозиторий `{repo_name}`...", parse_mode="Markdown")
        if create_repo(token, repo_name):
            await asyncio.sleep(2)  # ждём инициализации GitHub
            await msg.edit_text(f"✅ Репозиторий `{repo_name}` создан!", parse_mode="Markdown")
