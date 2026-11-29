"""Task Market — бот биржи заданий. Всё в одном файле.

ЗАПОЛНИТЕ ТОЛЬКО БЛОК НАСТРОЕК НИЖЕ.
Установка:  pip install "aiogram>=3.13,<4"
Запуск:     python bot.py
"""
from __future__ import annotations

# ============================ НАСТРОЙКИ ============================
BOT_TOKEN = "9241920241:AAG5KnRyyEQ7mx88F0CkI3AvIc8y-vJskOE"   # токен от @BotFather
ADMIN_IDS = {6358456805}            # Telegram ID админов
# ===================================================================

import asyncio
import functools
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup,
                           Message, MessageEntity)

# База и копии всегда лежат рядом с файлом бота, независимо от папки запуска.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "taskmarket.sqlite3")
BACKUP_DIR = os.path.join(BASE_DIR, "backups")
BACKUP_KEEP = 30

router = Router(name="main")
log = logging.getLogger("taskmarket")
BOT_INFO: dict = {}   # id и username бота, заполняются при запуске


@dataclass(frozen=True)
class Config:
    bot_token: str
    admin_ids: frozenset
    db_path: str
    backup_dir: str


cfg = Config(BOT_TOKEN, frozenset(ADMIN_IDS), DB_PATH, BACKUP_DIR)


# ============================ ДЕНЬГИ ============================

MAX_KOP = 10**12


class MoneyError(ValueError):
    """Некорректная сумма. Текст безопасно показывать пользователю."""


def parse_rub(raw: str) -> int:
    """'150' -> 15000, '99.90' -> 9990. Возвращает копейки."""
    text = raw.strip().replace(" ", "").replace("\u00a0", "").replace(",", ".").replace("₽", "")
    try:
        value = Decimal(text)
    except (InvalidOperation, ValueError):
        raise MoneyError("Введите сумму числом, например 150 или 99.90.")
    if not value.is_finite() or value <= 0:
        raise MoneyError("Сумма должна быть больше нуля.")
    if value.as_tuple().exponent < -2:
        raise MoneyError("Допускаются не более двух знаков после запятой.")
    kop = int(value * 100)
    if kop > MAX_KOP:
        raise MoneyError("Слишком большая сумма.")
    return kop


def fmt(kop: int) -> str:
    sign = "-" if kop < 0 else ""
    kop = abs(kop)
    return f"{sign}{kop // 100:,}.{kop % 100:02d} ₽".replace(",", " ")


def fmt_minutes(m: int) -> str:
    if m and m % 60 == 0:
        return f"{m // 60} ч"
    return f"{m} мин"


def percent_of(amount_kop: int, percent: int) -> int:
    """Процент от суммы с округлением half-up, в копейках."""
    if amount_kop < 0 or percent < 0:
        raise ValueError("отрицательные значения не допускаются")
    return (amount_kop * percent + 50) // 100


def commission_kop(reward_kop: int, mode: str, percent: int, fixed_kop: int) -> int:
    if mode == "fixed":
        return fixed_kop
    if mode == "percent":
        return percent_of(reward_kop, percent)
    raise ValueError(f"неизвестный режим комиссии: {mode}")


# ============================ БАЗА ДАННЫХ ============================

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id         INTEGER NOT NULL UNIQUE,
    username      TEXT,
    first_name    TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    last_seen     TEXT NOT NULL DEFAULT (datetime('now')),
    is_blocked    INTEGER NOT NULL DEFAULT 0,
    bot_blocked   INTEGER NOT NULL DEFAULT 0,
    available_kop INTEGER NOT NULL DEFAULT 0,
    reserved_kop  INTEGER NOT NULL DEFAULT 0,
    earned_kop    INTEGER NOT NULL DEFAULT 0,
    CHECK (tg_id = 0 OR (available_kop >= 0 AND reserved_kop >= 0 AND earned_kop >= 0))
);

CREATE TABLE IF NOT EXISTS ledger (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL REFERENCES users(id),
    kind            TEXT NOT NULL,
    available_delta INTEGER NOT NULL DEFAULT 0,
    reserved_delta  INTEGER NOT NULL DEFAULT 0,
    earned_delta    INTEGER NOT NULL DEFAULT 0,
    ref             TEXT,
    note            TEXT,
    idem_key        TEXT NOT NULL UNIQUE,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TRIGGER IF NOT EXISTS ledger_no_update BEFORE UPDATE ON ledger
BEGIN SELECT RAISE(ABORT, 'ledger is immutable'); END;

CREATE TRIGGER IF NOT EXISTS ledger_no_delete BEFORE DELETE ON ledger
BEGIN SELECT RAISE(ABORT, 'ledger is immutable'); END;

CREATE TABLE IF NOT EXISTS categories (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    name      TEXT NOT NULL UNIQUE,
    is_active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS tasks (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id              INTEGER NOT NULL REFERENCES users(id),
    title                 TEXT NOT NULL,
    description           TEXT NOT NULL,
    category_id           INTEGER REFERENCES categories(id),
    proof_type            TEXT NOT NULL,
    reward_kop            INTEGER NOT NULL CHECK (reward_kop > 0),
    commission_kop        INTEGER NOT NULL CHECK (commission_kop >= 0),
    slots_total           INTEGER NOT NULL CHECK (slots_total > 0),
    slots_approved        INTEGER NOT NULL DEFAULT 0
                          CHECK (slots_approved >= 0 AND slots_approved <= slots_total),
    is_free               INTEGER NOT NULL DEFAULT 0,
    status                TEXT NOT NULL
                          CHECK (status IN ('active','completed','cancelled','rejected')),
    reserved_kop          INTEGER NOT NULL DEFAULT 0 CHECK (reserved_kop >= 0),
    commission_refundable INTEGER NOT NULL DEFAULT 0,
    created_at            TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Параметры задания по категории: канал, бот, ссылка, текст, автопроверка
CREATE TABLE IF NOT EXISTS task_specs (
    task_id        INTEGER PRIMARY KEY REFERENCES tasks(id),
    kind           TEXT NOT NULL,
    target         TEXT NOT NULL DEFAULT '',
    target_chat_id INTEGER,
    auto_check     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS submissions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id       INTEGER NOT NULL REFERENCES tasks(id),
    worker_id     INTEGER NOT NULL REFERENCES users(id),
    proof_type    TEXT NOT NULL,
    proof_text    TEXT,
    proof_file_id TEXT,
    status        TEXT NOT NULL CHECK (status IN ('pending','approved','rejected')),
    reject_reason TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    reviewed_at   TEXT,
    reviewed_by   INTEGER,
    UNIQUE (task_id, worker_id)
);
CREATE INDEX IF NOT EXISTS ix_sub_task_status ON submissions(task_id, status);

-- Удержание выплаты после одобрения (по умолчанию 2 часа)
CREATE TABLE IF NOT EXISTS payouts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    submission_id  INTEGER NOT NULL UNIQUE REFERENCES submissions(id),
    task_id        INTEGER NOT NULL REFERENCES tasks(id),
    worker_id      INTEGER NOT NULL REFERENCES users(id),
    amount_kop     INTEGER NOT NULL,
    commission_kop INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL CHECK (status IN ('held','paid','cancelled')),
    release_at     TEXT NOT NULL,
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    paid_at        TEXT
);
CREATE INDEX IF NOT EXISTS ix_payouts_status ON payouts(status, release_at);

-- Повторные проверки подписки после выплаты
CREATE TABLE IF NOT EXISTS sub_checks (
    submission_id INTEGER NOT NULL REFERENCES submissions(id),
    stage_hours   INTEGER NOT NULL,
    due_at        TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('pending','done','skipped')),
    checked_at    TEXT,
    PRIMARY KEY (submission_id, stage_hours)
);
CREATE INDEX IF NOT EXISTS ix_sub_checks_due ON sub_checks(status, due_at);

-- Долги исполнителей перед заказчиками (появляются при списании, если средств не хватает)
CREATE TABLE IF NOT EXISTS user_debts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    debtor_id     INTEGER NOT NULL REFERENCES users(id),
    creditor_id   INTEGER NOT NULL REFERENCES users(id),
    amount_kop    INTEGER NOT NULL CHECK (amount_kop > 0),
    remaining_kop INTEGER NOT NULL CHECK (remaining_kop >= 0),
    ref           TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS deposits (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER NOT NULL REFERENCES users(id),
    method        TEXT NOT NULL DEFAULT 'rub',
    currency      TEXT,
    network       TEXT,
    amount_kop    INTEGER NOT NULL CHECK (amount_kop > 0),
    status        TEXT NOT NULL CHECK (status IN ('pending','credited','rejected')),
    requisites    TEXT,
    proof_text    TEXT,
    proof_file_id TEXT,
    reject_reason TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    processed_at  TEXT,
    reviewed_by   INTEGER
);

CREATE TABLE IF NOT EXISTS withdrawals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER NOT NULL REFERENCES users(id),
    amount_kop    INTEGER NOT NULL CHECK (amount_kop > 0),
    fee_kop       INTEGER NOT NULL CHECK (fee_kop >= 0),
    method        TEXT NOT NULL,
    details       TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('pending','paid','rejected')),
    reject_reason TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    processed_at  TEXT,
    reviewed_by   INTEGER
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Тексты и кнопки бота: ключи "txt:..." и "btn:..." переопределяют значения по умолчанию.
-- Тексты экранов могут иметь медиа (media_kind / media_file_id).
-- Меню (главное) хранится в menu_buttons.
CREATE TABLE IF NOT EXISTS messages (
    key           TEXT PRIMARY KEY,
    text          TEXT NOT NULL DEFAULT '',
    entities      TEXT NOT NULL DEFAULT '[]',
    media_kind    TEXT,
    media_file_id TEXT,
    updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS menu_buttons (
    key      TEXT PRIMARY KEY,
    label    TEXT NOT NULL,
    action   TEXT NOT NULL,
    position INTEGER NOT NULL,
    visible  INTEGER NOT NULL DEFAULT 1,
    row_no   INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_menu_label ON menu_buttons(label);

CREATE TABLE IF NOT EXISTS audit (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_tg   INTEGER NOT NULL,
    action     TEXT NOT NULL,
    detail     TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

MIGRATIONS = [
    ("deposits", "proof_kind", "TEXT"),
    ("menu_buttons", "row_no", "INTEGER"),
]


def migrate(conn) -> None:
    for table, column, decl in MIGRATIONS:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    conn.execute("UPDATE menu_buttons SET row_no = (position - 1) / 2 + 1 WHERE row_no IS NULL")


class Store:
    def __init__(self, path: str) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        # sqlite3.connect создаёт файл базы, если его ещё нет
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self.on_change = None
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(SCHEMA)
            migrate(self._conn)

    def write(self, fn, *args, **kwargs):
        """Выполнить fn(conn, ...) атомарно. Любая ошибка откатывает всё."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn(self._conn, *args, **kwargs)
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")
            if self.on_change:
                try:
                    self.on_change(self._conn)
                except Exception:
                    log.exception("cache refresh failed")
            return result

    def read(self, fn, *args, **kwargs):
        with self._lock:
            return fn(self._conn, *args, **kwargs)

    async def awrite(self, fn, *args, **kwargs):
        return await asyncio.to_thread(self.write, fn, *args, **kwargs)

    async def aread(self, fn, *args, **kwargs):
        return await asyncio.to_thread(self.read, fn, *args, **kwargs)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def backup(self, dest: str) -> None:
        with self._lock:
            target = sqlite3.connect(dest)
            try:
                self._conn.backup(target)
            finally:
                target.close()


def auto_backup(db_path: str, backup_dir: str, keep: int = BACKUP_KEEP) -> str | None:
    """Копия базы в папку backups. Хранятся последние `keep` автокопий."""
    if not os.path.exists(db_path):
        return None
    os.makedirs(backup_dir, exist_ok=True)
    name = os.path.join(backup_dir, f"auto-{datetime.now():%Y%m%d-%H%M%S}.sqlite3")
    src = sqlite3.connect(db_path)
    dst = sqlite3.connect(name)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    copies = sorted(f for f in os.listdir(backup_dir) if f.startswith("auto-") and f.endswith(".sqlite3"))
    for old in copies[:-keep]:
        os.remove(os.path.join(backup_dir, old))
    return name


# ============================ КОНСТАНТЫ ============================

PLATFORM_TG = 0
TASK_ACTIVE, TASK_COMPLETED, TASK_CANCELLED, TASK_REJECTED = "active", "completed", "cancelled", "rejected"
TASK_STATUS_TITLES = {TASK_ACTIVE: "активно", TASK_COMPLETED: "завершено",
                      TASK_CANCELLED: "отменено", TASK_REJECTED: "отклонено"}

KINDS = {
    "subscribe": "Подписка на канал",
    "start_bot": "Старт в боте",
    "referral": "Переход по реферальной ссылке",
    "forward": "Пересылка сообщения",
    "publish": "Публикация в своём канале",
}
KIND_BY_NAME = {v: k for k, v in KINDS.items()}
KIND_ICON = {"subscribe": "📢", "start_bot": "🤖", "referral": "🔗", "forward": "↪️", "publish": "📝"}
TARGET_LABEL = {"subscribe": "Канал", "start_bot": "Бот", "referral": "Ссылка",
                "forward": "Пост", "publish": "Текст поста"}
INSTR_KEY = {"subscribe": "instr_subscribe", "start_bot": "instr_start_bot", "referral": "instr_referral",
             "forward": "instr_forward", "publish": "instr_publish"}
CREATE_TARGET_KEY = {"subscribe": "create_target_subscribe", "start_bot": "create_target_start_bot",
                     "referral": "create_target_referral", "forward": "create_target_forward",
                     "publish": "create_target_publish"}

DEFAULT_SETTINGS = {
    "bot_name": "Task Market",
    "commission_mode": "percent",
    "commission_percent": 10,
    "commission_fixed_kop": 0,
    "commission_refundable": False,
    "min_task_reward_kop": 1,
    "required_channel": "",
    "min_deposit_kop": 10000,
    "max_deposit_kop": 5000000,
    "deposit_fee_percent": 0,
    "min_withdraw_kop": 50000,
    "withdraw_fee_percent": 0,
    "withdraw_fee_fixed_kop": 0,
    "rub_requisites": "Реквизиты не заданы администратором.",
    "withdraw_methods": ["Карта", "Кошелёк TON"],
    "withdraw_hints": {                    # способ вывода -> подсказка, что указать пользователю
        "Карта": "Номер карты (16 цифр) и имя владельца карты.",
        "Кошелёк TON": "Адрес кошелька TON (начинается с UQ или EQ).",
    },
    "support_contact": "@support",
    "hold_minutes": 120,
    "recheck_hours": [1, 24, 72],
    "review_timeout_minutes": 120,
    "button_icons": {},
}

# Кнопки главного меню в начальном виде — без смайликов.
DEFAULT_BUTTONS = [
    ("catalog", "Найти задание", "catalog"),
    ("create", "Создать", "create"),
    ("balance", "Баланс", "balance"),
    ("profile", "Профиль", "profile"),
    ("withdraw", "Вывести", "withdraw"),
]
ALLOWED_ACTIONS = {"catalog", "balance", "create", "my_tasks", "profile", "withdraw", "deposit", "support", "done"}
SUB_KEY = "required_channel"
MEDIA_KINDS = {"photo", "video", "animation", "document", "audio"}

SETTING_TYPES = {
    "bot_name": "text", "commission_mode": "choice", "commission_percent": "int",
    "commission_fixed_kop": "rub", "commission_refundable": "bool", "min_task_reward_kop": "rub",
    "min_deposit_kop": "rub", "max_deposit_kop": "rub", "deposit_fee_percent": "int",
    "min_withdraw_kop": "rub", "withdraw_fee_percent": "int", "withdraw_fee_fixed_kop": "rub",
    "rub_requisites": "text", "withdraw_methods": "json", "withdraw_hints": "json", "support_contact": "text",
    "hold_minutes": "int", "recheck_hours": "json", "review_timeout_minutes": "int", SUB_KEY: "text",
}


KIND_TITLES = {
    "task_reserve": "Резерв под задание", "task_refund": "Возврат резерва", "task_fee_kept": "Комиссия",
    "task_payment": "Оплата выполнения", "task_reward": "Вознаграждение", "deposit": "Пополнение",
    "withdraw_hold": "Заявка на вывод", "withdraw_paid": "Выплата", "withdraw_refund": "Возврат после отказа",
    "admin_adjust": "Корректировка администратором", "hold_in": "Удержание награды",
    "hold_pay": "Выплата после удержания", "hold_cancel": "Отмена удержания", "clawback": "Списание за отписку",
    "clawback_in": "Возврат заказчику", "debt_repay": "Погашение долга", "debt_in": "Получено в погашение долга",
    "approval_cancel": "Отмена одобрения", "commission": "Комиссия", "commission_reverse": "Возврат комиссии",
}

# ============================ ТЕКСТЫ И КНОПКИ (РЕДАКТИРУЕМЫЕ) ============================

TEXT_GROUPS = [
    "Старт и меню", "Поиск заданий", "Выполнение", "Создание задания",
    "Баланс и пополнение", "Вывод", "Профиль", "Удержания и подписки",
    "Уведомления", "Админ-экраны",
]
# key: (индекс группы, название в админке, текст по умолчанию)
UI_TEXTS = {
    "welcome": (0, "Приветствие (/start, /menu, /cancel)", "Добро пожаловать!\n\nВыполняйте задания и зарабатывайте, создавайте свои задания и управляйте балансом через меню ниже."),
    "main_menu": (0, "Заголовок меню", "Главное меню"),
    "support": (0, "Поддержка", "Поддержка: напишите администратору, если возникли вопросы."),
    "not_subscribed": (0, "Нужна подписка на канал", "Чтобы пользоваться ботом, подпишитесь на канал {channel}, затем нажмите «Проверить»."),
    "blocked": (0, "Аккаунт заблокирован", "Ваш аккаунт заблокирован администратором."),
    "need_start": (0, "Нужен /start", "Сначала нажмите /start."),

    "catalog_pick": (1, "Выбор категории", "🔎 Выберите категорию — покажу случайное задание:"),
    "catalog_no_cats": (1, "Категорий нет", "Категорий пока нет. Администратор ещё не добавил категории."),
    "catalog_cat_empty": (1, "В категории пусто", "В этой категории сейчас нет доступных заданий."),
    "task_card": (1, "Карточка задания", "📌 {title}\n\n{description}\n\n💰 Оплата: {reward}\n🧑‍🤝‍🧑 Осталось исполнителей: {left}"),

    "instr_subscribe": (2, "Инструкция: подписка", "📢 Подпишитесь на канал {target}, затем сделайте скриншот подписки."),
    "instr_start_bot": (2, "Инструкция: старт в боте", "🤖 Откройте бота {target}, нажмите «Старт» и сделайте скриншот."),
    "instr_referral": (2, "Инструкция: реферальная ссылка", "🔗 Перейдите по ссылке {target} и сделайте скриншот."),
    "instr_forward": (2, "Инструкция: пересылка", "↪️ Перешлите сообщение по ссылке {target} в свой чат или канал и сделайте скриншот."),
    "instr_publish": (2, "Инструкция: публикация", "📝 Опубликуйте в своём канале этот текст:\n\n{target}\n\nЗатем сделайте скриншот публикации."),
    "instr_other": (2, "Инструкция: общая", "📋 Выполните задание по описанию."),
    "exec_auto": (2, "Экран автопроверки", "{instruction}\n\n🔍 После подписки нажмите «Проверить подписку» — проверка автоматическая."),
    "exec_manual": (2, "Экран ручной проверки", "{instruction}\n\n📷 Пришлите скриншот выполнения сюда в чат. Повторно выполнить это задание нельзя."),
    "submit_sent": (2, "Выполнение отправлено", "✅ Выполнение отправлено на проверку. Вознаграждение зачислится после одобрения."),
    "submit_auto_done": (2, "Подписка подтверждена", "✅ Подписка подтверждена. Задание одобрено, награда будет начислена через {hold}."),
    "submit_not_subscribed": (2, "Подписка не найдена", "Подписка не найдена. Подпишитесь на канал и попробуйте снова."),
    "submit_need_photo": (2, "Нужен скриншот", "Для этого задания нужен скриншот. Пришлите фото сюда в чат."),
    "auto_unavailable": (2, "Автопроверка недоступна", "⚠️ Автопроверка подписки сейчас недоступна: бот не администратор канала. Пришлите скриншот подписки сюда в чат."),

    "create_step_kind": (3, "Шаг 1: категория", "Шаг 1 из 7: выберите категорию задания."),
    "create_title_step": (3, "Шаг 2: название", "Шаг 2 из 7: название задания (до 200 символов)."),
    "create_target_subscribe": (3, "Шаг 3: канал", "Шаг 3 из 7: пришлите @username канала или ссылку t.me/username. Бот @{bot} должен быть администратором этого канала — тогда подписки проверяются автоматически."),
    "create_target_start_bot": (3, "Шаг 3: бот", "Шаг 3 из 7: пришлите @username бота, в котором исполнитель должен нажать «Старт»."),
    "create_target_referral": (3, "Шаг 3: ссылка", "Шаг 3 из 7: пришлите реферальную ссылку (начинается с https://)."),
    "create_target_forward": (3, "Шаг 3: пост для пересылки", "Шаг 3 из 7: пришлите ссылку на пост, который нужно переслать (например, https://t.me/channel/123)."),
    "create_target_publish": (3, "Шаг 3: текст поста", "Шаг 3 из 7: пришлите текст поста, который исполнитель опубликует в своём канале (до 1000 символов)."),
    "create_channel_ok": (3, "Канал подключён", "✅ Канал {channel} подключён. Автопроверка подписки включена."),
    "create_bot_not_admin": (3, "Бот не админ канала", "⚠️ Бот @{bot} пока не администратор канала {channel}.\n\n1. Откройте канал → Управление → Администраторы.\n2. Добавьте @{bot}.\n3. Нажмите «Проверить снова».\n\nМожно продолжить без автопроверки: тогда подписку проверит администратор по скриншоту."),
    "auto_off_note": (3, "Автопроверка отключена", "⚠️ Автопроверка отключена. Подписку будет проверять администратор по скриншоту."),
    "create_step_desc": (3, "Шаг 4: инструкция", "Шаг 4 из 7: инструкция для исполнителя (до 3000 символов). Отправьте «-», чтобы использовать стандартную."),
    "create_desc_default": (3, "Инструкция по умолчанию", "Выполните задание по описанию и отправьте подтверждение."),
    "create_step_slots": (3, "Шаг 5: исполнители", "Шаг 5 из 7: сколько нужно исполнителей? Напишите число."),
    "create_step_pay": (3, "Шаг 6: оплата", "Шаг 6 из 7: оплата одному исполнителю в рублях, например 1 или 2.5."),
    "create_preview": (3, "Шаг 7: проверка перед созданием", "Шаг 7 из 7: проверьте задание.\n\nКатегория: {kind}\nНазвание: {title}\n{target_line}\nИсполнителей: {slots}\nОплата каждому: {reward}\nКомиссия: {commission}\nИтого: {total}\nПроверка: {check_line}"),
    "create_preview_free": (3, "Шаг 7: бесплатное задание", "Шаг 7 из 7: проверьте бесплатное задание.\n\nКатегория: {kind}\nНазвание: {title}\n{target_line}\nИсполнителей: {slots}\nОплата каждому: {reward}\nПроверка: {check_line}\nСписание с баланса не производится."),
    "create_no_funds": (3, "Не хватает средств", "⚠️ Недостаточно средств. Не хватает {missing}."),
    "task_created": (3, "Задание создано", "✅ Задание создано и появилось в каталоге."),
    "task_created_warn": (3, "Задание создано без автопроверки", "✅ Задание создано и появилось в каталоге.\n\n⚠️ Бот не администратор канала — автопроверка отключена. Подписку будет проверять администратор по скриншоту."),

    "balance_text": (4, "Экран баланса", "💰 Баланс\n\nДоступно: {available}\nВ резерве: {reserved}\nЗаработано всего: {earned}\nДолг: {debt}"),
    "deposit_pick": (4, "Выбор способа пополнения", "💳 Пополнение. Выберите способ:"),
    "deposit_amount": (4, "Сумма пополнения", "Введите сумму в рублях (от {min} до {max})."),
    "deposit_requisites": (4, "Реквизиты для перевода", "Переведите {amount} по реквизитам:\n\n{requisites}\n\nПришлите скриншот чека (фото) или подтверждение текстом сюда в чат."),
    "deposit_sent": (4, "Заявка на пополнение создана", "✅ Заявка на пополнение создана. Ожидайте проверки администратором."),
    "deposit_credited": (4, "Пополнение зачислено", "💳 Пополнение зачислено: {amount}."),

    "withdraw_intro": (5, "Экран вывода", "💸 Вывод средств\n\nДоступно: {available}\nМинимальная сумма: {min}\n\nВведите сумму:"),
    "withdraw_pick_method": (5, "Выбор способа получения", "Куда вывести деньги? Выберите способ:"),
    "withdraw_details": (5, "Ввод реквизитов", "Куда вывести ({method})?\n\n{hint}\n\nОтправьте реквизиты одним сообщением."),
    "withdraw_sent": (5, "Заявка на вывод создана", "✅ Заявка на вывод создана. Ожидайте обработки администратором.\nКомиссия: {fee}. К выплате: {payout}."),
    "withdraw_debt_block": (5, "Вывод заблокирован долгом", "🚫 Вывод заблокирован: у вас есть долг {debt}. Он будет погашен из будущих заработков."),
    "withdraw_paid": (5, "Выплата отправлена", "✅ Выплата {payout} отправлена. Заявка #{id}."),
    "withdraw_rejected": (5, "Вывод отклонён", "❌ Вывод на {amount} отклонён, сумма возвращена на баланс.\nПричина: {reason}"),

    "profile_text": (6, "Профиль", "👤 Профиль\n\nID: {tg}\nБаланс: {available}\nВыполнено заданий: {done}\nСоздано заданий: {created}\nВсего заработано: {earned}\nДолг: {debt}"),
    "stats_text_user": (6, "Подробная статистика", "📊 Подробная статистика\n\nДоступно: {available}\nВ резерве: {reserved}\nЗаработано: {earned}\n\nКак исполнитель: отправлено {sent}, одобрено {done}\nКак заказчик: создано {created}, активных {active}, завершено {completed}\nПотрачено на задания: {spent}"),

    "hold_notice": (7, "Одобрено, выплата удержана", "✅ Выполнение одобрено. Награда {reward} будет начислена через {hold}. Администратор может отменить одобрение в это время."),
    "paid_notice": (7, "Награда начислена", "💰 Начислено {reward} за «{title}»."),
    "sub_warning": (7, "Предупреждение об отписке", "⚠️ Если вы отпишетесь от канала в течение {days} дн., награда будет списана с баланса."),
    "clawback_worker": (7, "Списание за отписку (исполнителю)", "⚠️ Вы отписались от канала по заданию «{title}». Награда {reward} списана с баланса.{debt_line}"),
    "clawback_debt_line": (7, "Строка о долге при списании", " Не хватило средств на балансе: {debt} станет долгом. Он будет удержан из будущих заработков, а вывод заблокирован до погашения."),
    "clawback_owner": (7, "Возврат заказчику после отписки", "↩️ Исполнитель отписался от канала по заданию «{title}». Возвращено на баланс: {paid}."),
    "clawback_owner_rest": (7, "Остаток возврата заказчику", "Остальное ({rest}) будет возвращено из будущих заработков исполнителя."),
    "hold_cancelled_worker": (7, "Одобрение отменено (исполнителю)", "❌ Одобрение задания «{title}» отменено администратором. Награда не начислена."),
    "hold_cancelled_owner": (7, "Одобрение отменено (заказчику)", "↩️ Одобрение по заданию «{title}» отменено администратором. Средства возвращены."),
    "debt_repaid": (7, "Погашение долга", "💳 Из начисления удержано в погашение долга: {amount}."),
    "bot_no_admin": (7, "Бот не админ канала", "⚠️ Бот не является администратором канала {channel} (задание «{title}»). Автоматические проверки подписки отключены, задание проверяется вручную."),

    "submission_new_owner": (8, "Новое выполнение (заказчику)", "🆕 Новое выполнение задания «{title}» (заявка #{id}). Проверьте в разделе «Мои задания»."),
    "submission_rejected": (8, "Выполнение отклонено", "❌ Выполнение задания «{title}» не принято: {reason}"),
    "deposit_rejected": (8, "Пополнение отклонено", "❌ Пополнение на {amount} отклонено.\nПричина: {reason}"),
    "balance_changed": (8, "Баланс изменён админом", "ℹ️ Баланс изменён: {delta}. Причина: {reason}"),
    "task_refund_owner": (8, "Возврат резерва заказчику", "↩️ По заданию «{title}» возвращено {refund}.{fee_line}"),
    "task_fee_line": (8, "Строка о комиссии при возврате", " Комиссия за неиспользованные места удержана: {fee}."),
    "task_closed_admin": (8, "Задание закрыто админом", "⛔ Задание «{title}» закрыто администратором: {reason}"),

    "admin_panel_title": (9, "Заголовок админ-панели (/admin)", "🛠 Админ-панель"),
    "admin_no_deps": (9, "Нет пополнений", "Заявок на пополнение нет."),
    "admin_no_wds": (9, "Нет выводов", "Заявок на вывод нет."),
    "admin_no_holds": (9, "Нет удержаний", "Удержанных выплат нет."),
    "admin_search_prompt": (9, "Поиск пользователя", "Введите Telegram ID или @username пользователя:"),
    "admin_broadcast_prompt": (9, "Рассылка: содержимое", "📣 Отправьте сообщение для рассылки: текст, фото, видео или GIF. Форматирование и Premium-эмодзи сохранятся."),
}

BUTTON_GROUPS = [
    "Навигация", "Поиск и выполнение", "Создание задания", "Баланс и пополнение",
    "Вывод и профиль", "Админ-панель", "Заявки и пользователи",
]
# key: (индекс группы, текст по умолчанию)
# Все кнопки бота берутся отсюда через B(key) — меняются в админке.
UI_BUTTONS = {
    # Навигация и общие
    "btn:back": (0, "⬅️ Назад"),
    "btn:home": (0, "⬅️ В меню"),
    "btn:cancel": (0, "❌ Отмена"),
    "btn:admin_back": (0, "⬅️ Админ-панель"),
    "btn:subscribe": (0, "📢 Подписаться"),
    "btn:check": (0, "🔄 Проверить"),
    "btn:check_again": (0, "🔄 Проверить снова"),
    "btn:skip_auto": (0, "⏭ Без автопроверки"),
    "btn:other_cat": (0, "🔄 Другая категория"),
    "btn:other_task": (0, "🔄 Другое задание"),
    "btn:categories": (0, "🗂 Категории"),
    "btn:menu_admin": (0, "🛠 Админ-панель"),
    "btn:send": (0, "✅ Отправить"),
    "btn:cancel_send": (0, "❌ Отмена"),

    # Поиск и выполнение
    "btn:exec": (1, "▶️ Выполнить"),
    "btn:check_sub": (1, "✅ Проверить подписку"),

    # Создание задания
    "btn:create_ok": (2, "✅ Создать"),
    "btn:create_pay_ok": (2, "💳 Создать и оплатить"),
    "btn:to_deposit": (2, "💳 Пополнить баланс"),

    # Баланс и пополнение
    "btn:deposit": (3, "➕ Пополнить"),
    "btn:deposit_rub": (3, "💵 Рублями"),

    # Вывод и профиль
    "btn:withdraw": (4, "💸 Вывести"),
    "btn:profile_stats": (4, "📊 Подробная статистика"),
    "btn:my_tasks": (4, "📁 Мои задания"),
    "btn:done": (4, "✅ Выполненные"),

    # Админ-панель
    "btn:adm_stats": (5, "📊 Статистика"),
    "btn:adm_addtask": (5, "➕ Добавить задание"),
    "btn:adm_deps": (5, "💳 Пополнения"),
    "btn:adm_wds": (5, "💸 Выводы"),
    "btn:adm_holds": (5, "⏳ Удержания"),
    "btn:adm_tasks": (5, "🧾 На проверке"),
    "btn:adm_active": (5, "📋 Активные задания"),
    "btn:adm_cats": (5, "🗂 Категории"),
    "btn:adm_users": (5, "👥 Пользователи"),
    "btn:adm_settings": (5, "⚙️ Настройки"),
    "btn:adm_sub": (5, "📢 Обязательная подписка"),
    "btn:adm_design": (5, "🎨 Дизайн"),
    "btn:adm_broadcast": (5, "📣 Рассылка"),
    "btn:adm_backup": (5, "💾 Бэкап"),
    "btn:adm_buttons": (5, "🔘 Кнопки"),
    "btn:adm_texts": (5, "✉️ Тексты"),
    "btn:adm_addbtn": (5, "➕ Новая кнопка меню"),
    "btn:add_cat": (5, "➕ Добавить категорию"),
    "btn:adm_menu": (5, "🏠 Главное меню"),
    "btn:adm_edit": (5, "✏️ Изменить"),
    "btn:adm_reset": (5, "↩️ Вернуть по умолчанию"),
    "btn:adm_show": (5, "👁 Показать или скрыть"),
    "btn:adm_up": (5, "⬆️"),
    "btn:adm_down": (5, "⬇️"),
    "btn:adm_delete": (5, "🗑 Удалить"),
    "btn:adm_label": (5, "✏️ Текст"),
    "btn:adm_action": (5, "🔗 Действие"),
    "btn:adm_review": (5, "📋 Задания"),
    "btn:adm_media_del": (5, "🗑 Убрать медиа"),
    "btn:menu_layout": (5, "📐 Изменить расположение"),
    "btn:premium_icon": (5, "🎨 Premium-иконка"),
    "btn:no_icon": (5, "🚫 Без иконки"),
    "btn:visible_mark": (5, "👁"),
    "btn:hidden_mark": (5, "🚫"),
    "btn:done_mark": (5, "✅"),
    "btn:off_mark": (5, "🚫"),

    # Заявки и пользователи
    "btn:subs": (6, "📥 Заявки"),
    "btn:stop": (6, "⛔ Остановить"),
    "btn:close": (6, "⛔ Закрыть"),
    "btn:approve": (6, "✅ Подтвердить"),
    "btn:reject": (6, "❌ Отказать"),
    "btn:dep_ok": (6, "✅ Подтвердить"),
    "btn:dep_no": (6, "❌ Отклонить пополнение"),
    "btn:wd_ok": (6, "✅ Выплачено"),
    "btn:wd_no": (6, "❌ Отклонить вывод"),
    "btn:hold_cancel": (6, "❌ Отменить одобрение"),
    "btn:usr_block": (6, "🚫 Заблокировать"),
    "btn:usr_unblock": (6, "✅ Разблокировать"),
    "btn:usr_adj": (6, "➕➖ Баланс"),
    "btn:usr_hist": (6, "📜 История"),
}

UI_DEFAULTS = {**{k: v[2] for k, v in UI_TEXTS.items()}, **{k: v[1] for k, v in UI_BUTTONS.items()}}
UI_CACHE: dict = {}     # key -> (text, entities)
MEDIA_CACHE: dict = {}  # key -> (media_kind, file_id) для текстов экранов
ICON_CACHE: dict = {}   # текст кнопки -> custom_emoji_id (Premium-иконка)


def load_ui(conn) -> None:
    UI_CACHE.clear()
    MEDIA_CACHE.clear()
    for r in conn.execute("SELECT key, text, entities, media_kind, media_file_id FROM messages"):
        if r["text"]:
            UI_CACHE[r["key"]] = (r["text"], json.loads(r["entities"] or "[]"))
        if r["media_kind"] and r["media_file_id"]:
            MEDIA_CACHE[r["key"]] = (r["media_kind"], r["media_file_id"])
    ICON_CACHE.clear()
    row = conn.execute("SELECT value FROM settings WHERE key = 'button_icons'").fetchone()
    if row:
        ICON_CACHE.update(json.loads(row["value"]))


def B(key: str) -> str:
    """Текст кнопки: из админки или по умолчанию."""
    text = UI_CACHE.get(key, ("", []))[0]
    return text or UI_DEFAULTS.get(key, key)


def T(key: str, **kw):
    """Текст сообщения с подстановкой переменных. Сохраняет Premium-эмодзи и медиа (см. fill)."""
    return fill(key, **kw)


class EText(str):
    """Строка с Premium-эмодзи (ents) и медиа (media = (kind, file_id) или None)."""
    ents: list = []
    media = None


def _fill_core(key: str, **kw) -> EText:
    text, ents = UI_CACHE.get(key, ("", []))
    if not text:
        text, ents = UI_DEFAULTS[key], []
    pieces = []
    for m in re.finditer(r"\{(\w+)\}", text):
        if m.group(1) in kw:
            pieces.append((m.start(), m.end(), str(kw[m.group(1)])))
    out, last = [], 0
    for s_, e_, r_ in pieces:
        out.append(text[last:s_])
        out.append(r_)
        last = e_
    out.append(text[last:])
    result = EText("".join(out))
    result.ents = []
    if not ents or not pieces:
        if ents and not pieces:
            result.ents = [MessageEntity(**e) for e in ents]
        return result

    def u16(x: str) -> int:
        return len(x.encode("utf-16-le")) // 2

    shifts = []
    for s_, e_, r_ in pieces:
        a, b = u16(text[:s_]), u16(text[:e_])
        shifts.append((a, b, u16(r_) - (b - a)))

    def map_off(x: int) -> int:
        add = 0
        for a, b, d in shifts:
            if b <= x:
                add += d
            elif a < x:
                return a + add
            else:
                break
        return x + add

    new = []
    for ent in ents:
        start = map_off(ent["offset"])
        end = map_off(ent["offset"] + ent["length"])
        if end > start:
            e2 = dict(ent)
            e2["offset"], e2["length"] = start, end - start
            new.append(MessageEntity(**e2))
    result.ents = new
    return result


def fill(key: str, **kw) -> EText:
    """Текст экрана с подстановкой переменных, эмодзи и прикреплённым медиа (если админ его задал)."""
    result = _fill_core(key, **kw)
    result.media = MEDIA_CACHE.get(key)
    return result


def save_ui(conn, key: str, text: str, entities: list, media_kind=None, media_file_id=None) -> None:
    if not text and not media_kind:
        raise ValueError("Текст не может быть пустым.")
    conn.execute(
        """INSERT INTO messages(key, text, entities, media_kind, media_file_id, updated_at)
           VALUES(?, ?, ?, ?, ?, datetime('now'))
           ON CONFLICT(key) DO UPDATE SET text=excluded.text, entities=excluded.entities,
               media_kind=excluded.media_kind, media_file_id=excluded.media_file_id,
               updated_at=excluded.updated_at""",
        (key, text, json.dumps(entities, ensure_ascii=False), media_kind, media_file_id))


def set_ui_media(conn, key: str, media_kind, media_file_id) -> None:
    """Только медиа экрана, текст не трогаем. None — убрать медиа."""
    cur = conn.execute("UPDATE messages SET media_kind = ?, media_file_id = ?, updated_at = datetime('now') "
                       "WHERE key = ?", (media_kind, media_file_id, key))
    if cur.rowcount == 0 and media_kind:
        conn.execute("INSERT INTO messages(key, text, entities, media_kind, media_file_id) "
                     "VALUES(?, '', '[]', ?, ?)", (key, media_kind, media_file_id))


def get_ui_media(conn, key: str):
    row = conn.execute("SELECT media_kind, media_file_id FROM messages WHERE key = ?", (key,)).fetchone()
    if row is None or not row["media_kind"]:
        return None, None
    return row["media_kind"], row["media_file_id"]


def reset_ui(conn, key: str) -> None:
    conn.execute("DELETE FROM messages WHERE key = ?", (key,))


# ============================ ДОМЕН: ОБЩЕЕ ============================

class DomainError(Exception):
    """Ошибка, которую безопасно показать пользователю."""


class InsufficientFunds(DomainError):
    pass


@dataclass
class Outcome:
    result: object = None
    notify: list = field(default_factory=list)  # [(tg_id, текст)]


def seed(conn) -> None:
    for key, value in DEFAULT_SETTINGS.items():
        conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)",
                     (key, json.dumps(value, ensure_ascii=False)))
    conn.execute("INSERT OR IGNORE INTO users(tg_id, username, first_name) VALUES(?, 'platform', 'Платформа')",
                 (PLATFORM_TG,))
    for position, (key, label, action) in enumerate(DEFAULT_BUTTONS, start=1):
        conn.execute("INSERT OR IGNORE INTO menu_buttons(key, label, action, position, visible, row_no) "
                     "VALUES(?,?,?,?,1,?)", (key, label, action, position, (position - 1) // 2 + 1))
    for name in KINDS.values():
        conn.execute("INSERT OR IGNORE INTO categories(name) VALUES(?)", (name,))


def get_setting(conn, key: str):
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return json.loads(row["value"]) if row else DEFAULT_SETTINGS[key]


def set_setting(conn, key: str, value) -> None:
    if key not in DEFAULT_SETTINGS:
        raise DomainError("Неизвестная настройка.")
    conn.execute("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (key, json.dumps(value, ensure_ascii=False)))


def audit(conn, actor_tg: int, action: str, detail: str = "") -> None:
    conn.execute("INSERT INTO audit(actor_tg, action, detail) VALUES(?, ?, ?)", (actor_tg, action, detail))


def ensure_user(conn, tg_id: int, username, first_name) -> int:
    row = conn.execute("SELECT id FROM users WHERE tg_id = ?", (tg_id,)).fetchone()
    if row is None:
        return conn.execute("INSERT INTO users(tg_id, username, first_name) VALUES(?, ?, ?)",
                            (tg_id, username, first_name)).lastrowid
    conn.execute("UPDATE users SET username = ?, first_name = ?, last_seen = datetime('now'), bot_blocked = 0 "
                 "WHERE id = ?", (username, first_name, row["id"]))
    return row["id"]


def require_user(conn, tg_id: int):
    row = conn.execute("SELECT * FROM users WHERE tg_id = ?", (tg_id,)).fetchone()
    if row is None:
        raise DomainError(T("need_start"))
    if row["is_blocked"]:
        raise DomainError(T("blocked"))
    return row


def platform_id(conn) -> int:
    return conn.execute("SELECT id FROM users WHERE tg_id = ?", (PLATFORM_TG,)).fetchone()["id"]


def _tg_of(conn, user_id: int) -> int:
    return conn.execute("SELECT tg_id FROM users WHERE id = ?", (user_id,)).fetchone()["tg_id"]


def post_entry(conn, user_id: int, kind: str, *, key: str, av: int = 0, rs: int = 0, er: int = 0,
               ref: str = "", note: str = "") -> None:
    """Единственная точка изменения баланса. av — доступные, rs — резерв, er — заработанное."""
    if conn.execute("SELECT 1 FROM ledger WHERE idem_key = ?", (key,)).fetchone():
        raise DomainError("Операция уже проведена.")
    row = conn.execute("SELECT tg_id, available_kop, reserved_kop FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None:
        raise DomainError("Пользователь не найден.")
    new_av = row["available_kop"] + av
    new_rs = row["reserved_kop"] + rs
    if row["tg_id"] != PLATFORM_TG:
        if new_av < 0:
            raise InsufficientFunds(f"Недостаточно средств. Не хватает {fmt(-new_av)}.")
        if new_rs < 0:
            raise DomainError("Ошибка резерва средств. Операция отменена.")
    conn.execute("UPDATE users SET available_kop = ?, reserved_kop = ?, earned_kop = earned_kop + ? WHERE id = ?",
                 (new_av, new_rs, er, user_id))
    conn.execute("INSERT INTO ledger(user_id, kind, available_delta, reserved_delta, earned_delta, ref, note, idem_key) "
                 "VALUES(?, ?, ?, ?, ?, ?, ?, ?)", (user_id, kind, av, rs, er, ref, note, key))


def balances(conn, tg_id: int) -> dict:
    row = require_user(conn, tg_id)
    return {"available": row["available_kop"], "reserved": row["reserved_kop"], "earned": row["earned_kop"]}


def debt_total(conn, user_id: int) -> int:
    return conn.execute("SELECT COALESCE(SUM(remaining_kop), 0) FROM user_debts WHERE debtor_id = ?",
                        (user_id,)).fetchone()[0]


def _commission(conn, reward_kop: int) -> int:
    return commission_kop(reward_kop, get_setting(conn, "commission_mode"),
                          int(get_setting(conn, "commission_percent")),
                          int(get_setting(conn, "commission_fixed_kop")))


def task_quote(conn, reward_kop: int, slots: int) -> dict:
    comm = _commission(conn, reward_kop)
    per_slot = reward_kop + comm
    return {"commission_total": comm * slots, "total": per_slot * slots}


# ---------- категории ----------

def add_category(conn, name: str) -> None:
    name = name.strip()
    if not 2 <= len(name) <= 40:
        raise DomainError("Название категории: от 2 до 40 символов.")
    try:
        conn.execute("INSERT INTO categories(name) VALUES(?)", (name,))
    except sqlite3.IntegrityError:
        raise DomainError("Такая категория уже есть.")


def list_categories(conn, active_only: bool = True):
    q = "SELECT * FROM categories" + (" WHERE is_active = 1" if active_only else "") + " ORDER BY id"
    return conn.execute(q).fetchall()


def toggle_category(conn, cat_id: int) -> None:
    conn.execute("UPDATE categories SET is_active = 1 - is_active WHERE id = ?", (cat_id,))


def creatable_categories(conn):
    return [c for c in list_categories(conn) if c["name"] in KIND_BY_NAME]


# ---------- задания ----------

def task_spec(conn, task_id: int):
    row = conn.execute("SELECT * FROM task_specs WHERE task_id = ?", (task_id,)).fetchone()
    return dict(row) if row else None


def create_task(conn, tg_id: int, *, title: str, description: str, kind: str, target: str,
                target_chat_id=None, auto_check: bool = False, slots: int, reward_kop: int,
                free: bool = False) -> Outcome:
    owner = require_user(conn, tg_id)
    title, description = title.strip(), description.strip()
    if not 1 <= len(title) <= 200:
        raise DomainError("Название: от 1 до 200 символов.")
    if not 1 <= len(description) <= 3000:
        raise DomainError("Описание: от 1 до 3000 символов.")
    if kind not in KINDS:
        raise DomainError("Неизвестная категория задания.")
    if slots < 1:
        raise DomainError("Количество исполнителей — не меньше 1.")
    min_reward = int(get_setting(conn, "min_task_reward_kop"))
    if reward_kop < min_reward:
        raise DomainError(f"Минимальная оплата за выполнение — {fmt(min_reward)}.")
    cat = conn.execute("SELECT id, is_active FROM categories WHERE name = ?", (KINDS[kind],)).fetchone()
    if cat is None or not cat["is_active"]:
        raise DomainError("Эта категория сейчас недоступна.")

    auto = bool(auto_check) and kind == "subscribe"
    proof_type = "auto" if auto else "photo"
    comm = 0 if free else _commission(conn, reward_kop)
    per_slot = reward_kop + comm
    reserve = 0 if free else per_slot * slots
    refundable = 1 if get_setting(conn, "commission_refundable") else 0
    task_id = conn.execute(
        """INSERT INTO tasks(owner_id, title, description, category_id, proof_type, reward_kop, commission_kop,
               slots_total, is_free, status, reserved_kop, commission_refundable)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (owner["id"], title, description, cat["id"], proof_type, reward_kop, comm, slots,
         int(free), TASK_ACTIVE, reserve, refundable)).lastrowid
    conn.execute("INSERT INTO task_specs(task_id, kind, target, target_chat_id, auto_check) VALUES(?,?,?,?,?)",
                 (task_id, kind, target, target_chat_id, int(auto)))
    if reserve:
        post_entry(conn, owner["id"], "task_reserve", key=f"task_reserve:{task_id}",
                   av=-reserve, rs=reserve, ref=f"task:{task_id}")
    return Outcome(result=task_id)


def _taken(conn, task_id: int) -> int:
    return conn.execute("SELECT COUNT(*) FROM submissions WHERE task_id = ? AND status IN ('pending','approved')",
                        (task_id,)).fetchone()[0]


def task_card(conn, task_id: int) -> dict | None:
    t = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if t is None:
        return None
    return {**dict(t), "slots_left": t["slots_total"] - _taken(conn, task_id)}


def random_open_task(conn, tg_id: int, category_id: int):
    user = require_user(conn, tg_id)
    return conn.execute(
        """SELECT t.id, t.title, t.description, t.reward_kop, t.slots_total, t.slots_approved,
                  (SELECT COUNT(*) FROM submissions s WHERE s.task_id = t.id AND s.status = 'pending') AS pending
           FROM tasks t
           WHERE t.status = 'active' AND t.category_id = ? AND t.owner_id != ?
             AND NOT EXISTS (SELECT 1 FROM submissions s WHERE s.task_id = t.id AND s.worker_id = ?)
             AND t.slots_approved + (SELECT COUNT(*) FROM submissions s
                                     WHERE s.task_id = t.id AND s.status = 'pending') < t.slots_total
           ORDER BY RANDOM() LIMIT 1""",
        (category_id, user["id"], user["id"])).fetchone()


def _check_can_submit(conn, task, user) -> None:
    if task is None or task["status"] != TASK_ACTIVE:
        raise DomainError("Задание больше не доступно.")
    if task["owner_id"] == user["id"]:
        raise DomainError("Нельзя выполнять собственное задание.")
    if conn.execute("SELECT 1 FROM submissions WHERE task_id = ? AND worker_id = ?",
                    (task["id"], user["id"])).fetchone():
        raise DomainError("Вы уже отправляли выполнение этого задания. Повторно выполнить нельзя.")
    if _taken(conn, task["id"]) >= task["slots_total"]:
        raise DomainError("Все места по этому заданию уже заняты.")


def submit_proof(conn, task_id: int, tg_id: int, *, proof_type: str, proof_text=None,
                 proof_file_id=None) -> Outcome:
    user = require_user(conn, tg_id)
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    _check_can_submit(conn, task, user)
    if task["proof_type"] == "auto":
        raise DomainError("Подписка для этого задания проверяется автоматически. Нажмите «Проверить подписку».")
    if proof_type != "photo" or not proof_file_id:
        raise DomainError(T("submit_need_photo"))
    sub_id = conn.execute(
        "INSERT INTO submissions(task_id, worker_id, proof_type, proof_text, proof_file_id, status) "
        "VALUES(?,?,?,?,?, 'pending')", (task_id, user["id"], proof_type, proof_text, proof_file_id)).lastrowid
    out = Outcome(result=sub_id)
    out.notify.append((_tg_of(conn, task["owner_id"]), T("submission_new_owner", title=task["title"], id=sub_id)))
    return out


def auto_complete(conn, task_id: int, tg_id: int) -> Outcome:
    """Подписка проверена ботом: заявка создаётся и сразу одобряется."""
    user = require_user(conn, tg_id)
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    _check_can_submit(conn, task, user)
    if task["proof_type"] != "auto":
        raise DomainError("Автопроверка для этого задания отключена.")
    sub_id = conn.execute("INSERT INTO submissions(task_id, worker_id, proof_type, status) "
                          "VALUES(?,?, 'auto', 'pending')", (task_id, user["id"])).lastrowid
    return approve_submission(conn, sub_id, 0)


def submission_info(conn, sub_id: int):
    return conn.execute(
        """SELECT s.*, t.title, t.reward_kop, t.commission_kop, t.is_free, t.owner_id, t.id AS task_id,
                  w.tg_id AS worker_tg, o.tg_id AS owner_tg
           FROM submissions s JOIN tasks t ON t.id = s.task_id
           JOIN users w ON w.id = s.worker_id JOIN users o ON o.id = t.owner_id
           WHERE s.id = ?""", (sub_id,)).fetchone()


def pending_submissions(conn, task_id: int) -> list:
    return conn.execute(
        """SELECT s.id, s.proof_type, s.proof_text, s.proof_file_id, u.tg_id AS worker_tg, u.username
           FROM submissions s JOIN users u ON u.id = s.worker_id
           WHERE s.task_id = ? AND s.status = 'pending' ORDER BY s.id""", (task_id,)).fetchall()


def _reject_pending(conn, task_id: int, reason: str) -> list:
    rows = conn.execute(
        """SELECT u.tg_id, t.title FROM submissions s JOIN users u ON u.id = s.worker_id
           JOIN tasks t ON t.id = s.task_id WHERE s.task_id = ? AND s.status = 'pending'""", (task_id,)).fetchall()
    conn.execute("UPDATE submissions SET status = 'rejected', reject_reason = ?, reviewed_at = datetime('now') "
                 "WHERE task_id = ? AND status = 'pending'", (reason, task_id))
    return [(r["tg_id"], T("submission_rejected", title=r["title"], reason=reason)) for r in rows]


def approve_submission(conn, sub_id: int, reviewer_tg: int) -> Outcome:
    """Одобрение: заказчик платит, награда уходит в удержание платформы на hold_minutes."""
    sub = conn.execute("SELECT * FROM submissions WHERE id = ?", (sub_id,)).fetchone()
    if sub is None or sub["status"] != "pending":
        raise DomainError("Заявка уже обработана.")
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (sub["task_id"],)).fetchone()
    if task["status"] != TASK_ACTIVE:
        raise DomainError("Задание уже закрыто.")
    if task["slots_approved"] >= task["slots_total"]:
        raise DomainError("Лимит выполнений уже достигнут.")
    cur = conn.execute("UPDATE submissions SET status = 'approved', reviewed_at = datetime('now'), reviewed_by = ? "
                       "WHERE id = ? AND status = 'pending'", (reviewer_tg, sub_id))
    if cur.rowcount != 1:
        raise DomainError("Заявка уже обработана.")

    reward, comm = task["reward_kop"], task["commission_kop"]
    per_slot = reward + comm
    key, ref = f"approve:{sub_id}", f"task:{task['id']}"
    pl = platform_id(conn)
    reserve_release = 0
    if not task["is_free"]:
        post_entry(conn, task["owner_id"], "task_payment", key=key + ":owner", rs=-per_slot, ref=ref)
        if comm:
            post_entry(conn, pl, "commission", key=key + ":comm", av=comm, ref=ref)
        reserve_release = per_slot
    post_entry(conn, pl, "hold_in", key=key + ":hold", av=reward, ref=ref)

    hold_min = int(get_setting(conn, "hold_minutes"))
    conn.execute("INSERT INTO payouts(submission_id, task_id, worker_id, amount_kop, commission_kop, status, release_at) "
                 "VALUES(?,?,?,?,?, 'held', datetime('now', ?))",
                 (sub_id, task["id"], sub["worker_id"], reward, comm, f"+{hold_min} minutes"))
    approved = task["slots_approved"] + 1
    conn.execute("UPDATE tasks SET slots_approved = ?, reserved_kop = reserved_kop - ? WHERE id = ?",
                 (approved, reserve_release, task["id"]))
    info = submission_info(conn, sub_id)
    out = Outcome(notify=[(info["worker_tg"], T("hold_notice", reward=fmt(reward), hold=fmt_minutes(hold_min)))])
    if approved >= task["slots_total"]:
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (TASK_COMPLETED, task["id"]))
        out.notify += _reject_pending(conn, task["id"], "лимит выполнений достигнут, задание закрыто.")
    return out


def reject_submission(conn, sub_id: int, reviewer_tg: int, reason: str) -> Outcome:
    sub = conn.execute("SELECT * FROM submissions WHERE id = ?", (sub_id,)).fetchone()
    if sub is None or sub["status"] != "pending":
        raise DomainError("Заявка уже обработана.")
    reason = reason.strip() or "не соответствует условиям задания."
    conn.execute("UPDATE submissions SET status = 'rejected', reject_reason = ?, reviewed_at = datetime('now'), "
                 "reviewed_by = ? WHERE id = ? AND status = 'pending'", (reason, reviewer_tg, sub_id))
    info = submission_info(conn, sub_id)
    return Outcome(notify=[(info["worker_tg"], T("submission_rejected", title=info["title"], reason=reason))])


# ---------- удержание и выплата ----------

def release_payout(conn, payout_id: int) -> Outcome:
    """Конец удержания: награда начисляется, сначала погашаются долги. Запускаются проверки подписки."""
    p = conn.execute("SELECT * FROM payouts WHERE id = ?", (payout_id,)).fetchone()
    if p is None or p["status"] != "held":
        raise DomainError("Выплата уже обработана.")
    conn.execute("UPDATE payouts SET status = 'paid', paid_at = datetime('now') WHERE id = ?", (payout_id,))
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (p["task_id"],)).fetchone()
    reward, worker = p["amount_kop"], p["worker_id"]
    ref = f"payout:{payout_id}"
    post_entry(conn, platform_id(conn), "hold_pay", key=f"release:{payout_id}:platform", av=-reward, ref=ref)
    post_entry(conn, worker, "task_reward", key=f"release:{payout_id}:worker", av=reward, er=reward, ref=ref)

    out = Outcome()
    worker_tg = _tg_of(conn, worker)
    left, repaid = reward, 0
    debts = conn.execute("SELECT * FROM user_debts WHERE debtor_id = ? AND remaining_kop > 0 ORDER BY id",
                         (worker,)).fetchall()
    for d in debts:
        if left <= 0:
            break
        take = min(d["remaining_kop"], left)
        post_entry(conn, worker, "debt_repay", key=f"debt:{d['id']}:pay:{payout_id}:d", av=-take, ref=f"debt:{d['id']}")
        post_entry(conn, d["creditor_id"], "debt_in", key=f"debt:{d['id']}:pay:{payout_id}:c", av=take,
                   ref=f"debt:{d['id']}")
        conn.execute("UPDATE user_debts SET remaining_kop = remaining_kop - ? WHERE id = ?", (take, d["id"]))
        left -= take
        repaid += take
    out.notify.append((worker_tg, T("paid_notice", reward=fmt(reward), title=task["title"])))
    if repaid:
        out.notify.append((worker_tg, T("debt_repaid", amount=fmt(repaid))))

    spec = task_spec(conn, p["task_id"])
    if spec and spec["kind"] == "subscribe" and spec["auto_check"]:
        hours = [int(h) for h in get_setting(conn, "recheck_hours")]
        for h in hours:
            conn.execute("INSERT OR IGNORE INTO sub_checks(submission_id, stage_hours, due_at, status) "
                         "VALUES(?, ?, datetime('now', ?), 'pending')", (p["submission_id"], h, f"+{h} hours"))
        if hours:
            out.notify.append((worker_tg, T("sub_warning", days=math.ceil(max(hours) / 24))))
    return out


def cancel_approval(conn, payout_id: int, admin_tg: int) -> Outcome:
    """Админ отменяет одобрение во время удержания. Средства возвращаются заказчику."""
    p = conn.execute("SELECT * FROM payouts WHERE id = ?", (payout_id,)).fetchone()
    if p is None or p["status"] != "held":
        raise DomainError("Отменить можно только одобрение во время удержания, до выплаты.")
    conn.execute("UPDATE payouts SET status = 'cancelled' WHERE id = ?", (payout_id,))
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (p["task_id"],)).fetchone()
    conn.execute("UPDATE submissions SET status = 'rejected', reject_reason = ?, reviewed_at = datetime('now'), "
                 "reviewed_by = ? WHERE id = ?", ("одобрение отменено администратором", admin_tg, p["submission_id"]))
    reward, comm = p["amount_kop"], p["commission_kop"]
    ref = f"payout:{payout_id}"
    pl = platform_id(conn)
    post_entry(conn, pl, "hold_cancel", key=f"cancel:{payout_id}:hold", av=-reward, ref=ref)
    if comm and not task["is_free"]:
        post_entry(conn, pl, "commission_reverse", key=f"cancel:{payout_id}:comm", av=-comm, ref=ref)
    if not task["is_free"]:
        total = reward + comm
        if task["status"] == TASK_ACTIVE:
            # задание ещё идёт: деньги возвращаются в резерв, слот снова свободен
            post_entry(conn, task["owner_id"], "approval_cancel", key=f"cancel:{payout_id}:owner", rs=total, ref=ref)
            conn.execute("UPDATE tasks SET reserved_kop = reserved_kop + ? WHERE id = ?", (total, task["id"]))
        else:
            post_entry(conn, task["owner_id"], "approval_cancel", key=f"cancel:{payout_id}:owner", av=total, ref=ref)
    conn.execute("UPDATE tasks SET slots_approved = slots_approved - 1 WHERE id = ?", (task["id"],))
    if task["status"] == TASK_COMPLETED:
        conn.execute("UPDATE tasks SET status = 'active' WHERE id = ?", (task["id"],))
    conn.execute("UPDATE sub_checks SET status = 'skipped' WHERE submission_id = ? AND status = 'pending'",
                 (p["submission_id"],))
    audit(conn, admin_tg, "cancel_approval", f"payout={payout_id}")
    return Outcome(notify=[
        (_tg_of(conn, p["worker_id"]), T("hold_cancelled_worker", title=task["title"])),
        (_tg_of(conn, task["owner_id"]), T("hold_cancelled_owner", title=task["title"])),
    ])


def due_payouts(conn) -> list:
    return [r["id"] for r in conn.execute(
        "SELECT id FROM payouts WHERE status = 'held' AND release_at <= datetime('now') ORDER BY id")]


def pending_holds(conn) -> list:
    return conn.execute(
        """SELECT p.id, p.amount_kop, p.release_at, t.title, u.tg_id AS worker_tg
           FROM payouts p JOIN tasks t ON t.id = p.task_id JOIN users u ON u.id = p.worker_id
           WHERE p.status = 'held' ORDER BY p.id""").fetchall()


def hold_info(conn, payout_id: int):
    return conn.execute(
        """SELECT p.*, t.title, u.tg_id AS worker_tg FROM payouts p
           JOIN tasks t ON t.id = p.task_id JOIN users u ON u.id = p.worker_id WHERE p.id = ?""",
        (payout_id,)).fetchone()


# ---------- проверки подписки и списание ----------

def due_sub_checks(conn) -> list:
    return conn.execute(
        """SELECT c.submission_id, c.stage_hours, s.task_id, u.tg_id AS worker_tg, ts.target_chat_id
           FROM sub_checks c
           JOIN submissions s ON s.id = c.submission_id
           JOIN users u ON u.id = s.worker_id
           JOIN task_specs ts ON ts.task_id = s.task_id
           WHERE c.status = 'pending' AND c.due_at <= datetime('now') AND ts.auto_check = 1
           ORDER BY c.due_at""").fetchall()


def disable_auto_for_task(conn, task_id: int) -> Outcome:
    """Бот не админ канала: автопроверки выключаются, задание переходит на ручную проверку."""
    spec = task_spec(conn, task_id)
    if not spec or not spec["auto_check"]:
        return Outcome()
    conn.execute("UPDATE task_specs SET auto_check = 0 WHERE task_id = ?", (task_id,))
    conn.execute("UPDATE tasks SET proof_type = 'photo' WHERE id = ? AND proof_type = 'auto'", (task_id,))
    conn.execute("UPDATE sub_checks SET status = 'skipped' WHERE status = 'pending' AND submission_id IN "
                 "(SELECT id FROM submissions WHERE task_id = ?)", (task_id,))
    t = conn.execute("SELECT t.title, u.tg_id AS owner_tg FROM tasks t JOIN users u ON u.id = t.owner_id "
                     "WHERE t.id = ?", (task_id,)).fetchone()
    text = T("bot_no_admin", channel=spec["target"], title=t["title"])
    notify = [(t["owner_tg"], text)] + [(a, text) for a in ADMIN_IDS]
    return Outcome(notify=notify)


def apply_sub_check(conn, sub_id: int, stage: int, subscribed: bool) -> Outcome:
    row = conn.execute("SELECT status FROM sub_checks WHERE submission_id = ? AND stage_hours = ?",
                       (sub_id, stage)).fetchone()
    if row is None or row["status"] != "pending":
        return Outcome()
    conn.execute("UPDATE sub_checks SET status = 'done', checked_at = datetime('now') "
                 "WHERE submission_id = ? AND stage_hours = ?", (sub_id, stage))
    if subscribed:
        return Outcome()
    return claw_back(conn, sub_id)


def claw_back(conn, sub_id: int) -> Outcome:
    """Исполнитель отписался: награда возвращается заказчику. Нехватка становится долгом.
    Защита от двойного списания: ключ clawback:<sub_id>:worker пишется в журнал один раз."""
    sub = submission_info(conn, sub_id)
    if sub is None or sub["status"] != "approved":
        return Outcome()
    key = f"clawback:{sub_id}"
    if conn.execute("SELECT 1 FROM ledger WHERE idem_key = ?", (key + ":worker",)).fetchone():
        return Outcome()
    conn.execute("UPDATE sub_checks SET status = 'skipped' WHERE submission_id = ? AND status = 'pending'", (sub_id,))
    reward, worker, owner = sub["reward_kop"], sub["worker_id"], sub["owner_id"]
    av = conn.execute("SELECT available_kop FROM users WHERE id = ?", (worker,)).fetchone()[0]
    paid = min(max(av, 0), reward)
    ref = f"submission:{sub_id}"
    post_entry(conn, worker, "clawback", key=key + ":worker", av=-paid, ref=ref)
    if paid:
        post_entry(conn, owner, "clawback_in", key=key + ":owner", av=paid, ref=ref)
    rest = reward - paid
    debt_line, rest_line = "", ""
    if rest:
        conn.execute("INSERT INTO user_debts(debtor_id, creditor_id, amount_kop, remaining_kop, ref) "
                     "VALUES(?,?,?,?,?)", (worker, owner, rest, rest, ref))
        debt_line = T("clawback_debt_line", debt=fmt(rest))
        rest_line = "\n" + T("clawback_owner_rest", rest=fmt(rest))
    return Outcome(notify=[
        (sub["worker_tg"], T("clawback_worker", title=sub["title"], reward=fmt(reward), debt_line=debt_line)),
        (sub["owner_tg"], T("clawback_owner", title=sub["title"], paid=fmt(paid)) + rest_line),
    ])


# ---------- остановка задания и просмотры ----------

def cancel_task(conn, task_id: int, actor_tg: int, *, by_admin: bool = False,
                reason: str = "задание остановлено заказчиком.") -> Outcome:
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if task is None or task["status"] != TASK_ACTIVE:
        raise DomainError("Задание уже не активно.")
    owner_tg = _tg_of(conn, task["owner_id"])
    if not by_admin and owner_tg != actor_tg:
        raise DomainError("Остановить задание может только его заказчик.")
    out = Outcome()
    out.notify += _reject_pending(conn, task_id, reason)
    remaining = task["slots_total"] - task["slots_approved"]
    if not task["is_free"] and task["reserved_kop"] > 0:
        kept = 0 if task["commission_refundable"] else remaining * task["commission_kop"]
        refund = task["reserved_kop"] - kept
        post_entry(conn, task["owner_id"], "task_refund", key=f"task_refund:{task_id}",
                   rs=-task["reserved_kop"], av=refund, ref=f"task:{task_id}")
        if kept:
            post_entry(conn, platform_id(conn), "task_fee_kept", key=f"task_fee_kept:{task_id}",
                       av=kept, ref=f"task:{task_id}")
        conn.execute("UPDATE tasks SET reserved_kop = 0 WHERE id = ?", (task_id,))
        fee_line = T("task_fee_line", fee=fmt(kept)) if kept else ""
        out.notify.append((owner_tg, T("task_refund_owner", title=task["title"], refund=fmt(refund),
                                       fee_line=fee_line)))
    conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (TASK_REJECTED if by_admin else TASK_CANCELLED, task_id))
    if by_admin:
        out.notify.append((owner_tg, T("task_closed_admin", title=task["title"], reason=reason)))
    audit(conn, actor_tg, "cancel_task", f"task={task_id} by_admin={by_admin}")
    return out


def owner_tasks(conn, tg_id: int) -> list:
    user = require_user(conn, tg_id)
    return conn.execute("SELECT * FROM tasks WHERE owner_id = ? ORDER BY id DESC LIMIT 30", (user["id"],)).fetchall()


def my_submissions(conn, tg_id: int) -> list:
    user = require_user(conn, tg_id)
    return conn.execute(
        """SELECT s.id, s.status, s.reject_reason, t.title, t.reward_kop FROM submissions s
           JOIN tasks t ON t.id = s.task_id WHERE s.worker_id = ? ORDER BY s.id DESC LIMIT 30""",
        (user["id"],)).fetchall()


def task_detail(conn, task_id: int) -> dict | None:
    t = conn.execute("SELECT t.*, u.tg_id AS owner_tg FROM tasks t JOIN users u ON u.id = t.owner_id WHERE t.id = ?",
                     (task_id,)).fetchone()
    if t is None:
        return None
    pending = conn.execute("SELECT COUNT(*) FROM submissions WHERE task_id = ? AND status = 'pending'",
                           (task_id,)).fetchone()[0]
    spent = t["slots_approved"] * (t["reward_kop"] + t["commission_kop"]) if not t["is_free"] else 0
    return {**dict(t), "pending": pending, "spent_kop": spent, "reserved_left_kop": t["reserved_kop"]}


def user_summary(conn, tg_id: int) -> dict | None:
    u = conn.execute("SELECT * FROM users WHERE tg_id = ? AND tg_id != 0", (tg_id,)).fetchone()
    if u is None:
        return None
    return {"tg_id": u["tg_id"], "username": u["username"], "is_blocked": bool(u["is_blocked"]),
            "available": u["available_kop"], "reserved": u["reserved_kop"], "earned": u["earned_kop"],
            "debt": debt_total(conn, u["id"])}


def active_tasks(conn) -> list:
    return conn.execute("SELECT * FROM tasks WHERE status = 'active' ORDER BY id DESC LIMIT 50").fetchall()


def user_stats(conn, tg_id: int) -> dict:
    u = require_user(conn, tg_id)

    def q(sql, *args):
        return conn.execute(sql, args).fetchone()[0]

    return {
        "available": u["available_kop"], "reserved": u["reserved_kop"], "earned": u["earned_kop"],
        "created": q("SELECT COUNT(*) FROM tasks WHERE owner_id = ?", u["id"]),
        "active": q("SELECT COUNT(*) FROM tasks WHERE owner_id = ? AND status = 'active'", u["id"]),
        "completed": q("SELECT COUNT(*) FROM tasks WHERE owner_id = ? AND status = 'completed'", u["id"]),
        "spent": q("SELECT COALESCE(SUM(slots_approved * (reward_kop + commission_kop)), 0) FROM tasks "
                   "WHERE owner_id = ? AND is_free = 0", u["id"]),
        "done": q("SELECT COUNT(*) FROM submissions WHERE worker_id = ? AND status = 'approved'", u["id"]),
        "sent": q("SELECT COUNT(*) FROM submissions WHERE worker_id = ?", u["id"]),
    }


def profile(conn, tg_id: int) -> dict:
    u = require_user(conn, tg_id)
    s = user_stats(conn, tg_id)
    return {"tg_id": u["tg_id"], "available": u["available_kop"], "reserved": u["reserved_kop"],
            "earned": u["earned_kop"], "created_tasks": s["created"], "approved_submissions": s["done"],
            "debt": debt_total(conn, u["id"])}


# ---------- пополнения (только рубли) ----------

def create_deposit(conn, tg_id: int, *, amount_kop: int, requisites: str = "", proof_text=None,
                   proof_file_id=None, proof_kind=None) -> Outcome:
    user = require_user(conn, tg_id)
    lo, hi = int(get_setting(conn, "min_deposit_kop")), int(get_setting(conn, "max_deposit_kop"))
    if not lo <= amount_kop <= hi:
        raise DomainError(f"Сумма пополнения: от {fmt(lo)} до {fmt(hi)}.")
    dep_id = conn.execute(
        "INSERT INTO deposits(user_id, method, amount_kop, status, requisites, proof_text, proof_file_id, proof_kind) "
        "VALUES(?, 'rub', ?, 'pending', ?, ?, ?, ?)",
        (user["id"], amount_kop, requisites, proof_text, proof_file_id, proof_kind)).lastrowid
    return Outcome(result=dep_id)


def confirm_deposit(conn, dep_id: int, reviewer_tg: int) -> Outcome:
    dep = conn.execute("SELECT * FROM deposits WHERE id = ?", (dep_id,)).fetchone()
    if dep is None or dep["status"] != "pending":
        raise DomainError("Заявка уже обработана.")
    amount = dep["amount_kop"]
    fee = percent_of(amount, int(get_setting(conn, "deposit_fee_percent")))
    cur = conn.execute("UPDATE deposits SET status = 'credited', processed_at = datetime('now'), reviewed_by = ? "
                       "WHERE id = ? AND status = 'pending'", (reviewer_tg, dep_id))
    if cur.rowcount != 1:
        raise DomainError("Заявка уже обработана.")
    post_entry(conn, dep["user_id"], "deposit", key=f"deposit:{dep_id}:user", av=amount - fee, ref=f"deposit:{dep_id}")
    if fee:
        post_entry(conn, platform_id(conn), "deposit_fee", key=f"deposit:{dep_id}:fee", av=fee, ref=f"deposit:{dep_id}")
    audit(conn, reviewer_tg, "confirm_deposit", f"dep={dep_id} amount={amount}")
    return Outcome(notify=[(_tg_of(conn, dep["user_id"]), T("deposit_credited", amount=fmt(amount - fee)))])


def reject_deposit(conn, dep_id: int, reviewer_tg: int, reason: str) -> Outcome:
    dep = conn.execute("SELECT * FROM deposits WHERE id = ?", (dep_id,)).fetchone()
    if dep is None or dep["status"] != "pending":
        raise DomainError("Заявка уже обработана.")
    reason = reason.strip() or "не подтверждено."
    conn.execute("UPDATE deposits SET status = 'rejected', reject_reason = ?, processed_at = datetime('now'), "
                 "reviewed_by = ? WHERE id = ? AND status = 'pending'", (reason, reviewer_tg, dep_id))
    return Outcome(notify=[(_tg_of(conn, dep["user_id"]),
                            T("deposit_rejected", amount=fmt(dep["amount_kop"]), reason=reason))])


def pending_deposits(conn) -> list:
    return conn.execute("SELECT d.*, u.tg_id FROM deposits d JOIN users u ON u.id = d.user_id "
                        "WHERE d.status = 'pending' ORDER BY d.id").fetchall()


def deposit_info(conn, dep_id: int):
    return conn.execute("SELECT d.*, u.tg_id FROM deposits d JOIN users u ON u.id = d.user_id WHERE d.id = ?",
                        (dep_id,)).fetchone()


# ---------- выводы ----------

def request_withdrawal(conn, tg_id: int, *, amount_kop: int, method: str, details: str) -> Outcome:
    user = require_user(conn, tg_id)
    debt = debt_total(conn, user["id"])
    if debt > 0:
        raise DomainError(T("withdraw_debt_block", debt=fmt(debt)))
    if method not in get_setting(conn, "withdraw_methods"):
        raise DomainError("Выберите способ вывода из списка.")
    details = details.strip()
    if not 5 <= len(details) <= 300:
        raise DomainError("Укажите реквизиты: от 5 до 300 символов.")
    lo = int(get_setting(conn, "min_withdraw_kop"))
    if amount_kop < lo:
        raise DomainError(f"Минимальная сумма вывода — {fmt(lo)}.")
    fee = int(get_setting(conn, "withdraw_fee_fixed_kop")) + percent_of(
        amount_kop, int(get_setting(conn, "withdraw_fee_percent")))
    if fee >= amount_kop:
        raise DomainError("Комиссия не меньше суммы вывода.")
    wd_id = conn.execute("INSERT INTO withdrawals(user_id, amount_kop, fee_kop, method, details, status) "
                         "VALUES(?,?,?,?,?, 'pending')", (user["id"], amount_kop, fee, method, details)).lastrowid
    post_entry(conn, user["id"], "withdraw_hold", key=f"withdraw_hold:{wd_id}",
               av=-amount_kop, rs=amount_kop, ref=f"withdraw:{wd_id}")
    return Outcome(result=(wd_id, fee))


def pay_withdrawal(conn, wd_id: int, reviewer_tg: int) -> Outcome:
    wd = conn.execute("SELECT * FROM withdrawals WHERE id = ?", (wd_id,)).fetchone()
    if wd is None or wd["status"] != "pending":
        raise DomainError("Заявка уже обработана.")
    conn.execute("UPDATE withdrawals SET status = 'paid', processed_at = datetime('now'), reviewed_by = ? "
                 "WHERE id = ? AND status = 'pending'", (reviewer_tg, wd_id))
    post_entry(conn, wd["user_id"], "withdraw_paid", key=f"withdraw_paid:{wd_id}", rs=-wd["amount_kop"],
               ref=f"withdraw:{wd_id}")
    if wd["fee_kop"]:
        post_entry(conn, platform_id(conn), "withdraw_fee", key=f"withdraw_fee:{wd_id}", av=wd["fee_kop"],
                   ref=f"withdraw:{wd_id}")
    audit(conn, reviewer_tg, "pay_withdrawal", f"wd={wd_id}")
    payout = wd["amount_kop"] - wd["fee_kop"]
    return Outcome(notify=[(_tg_of(conn, wd["user_id"]), T("withdraw_paid", payout=fmt(payout), id=wd_id))])


def reject_withdrawal(conn, wd_id: int, reviewer_tg: int, reason: str) -> Outcome:
    wd = conn.execute("SELECT * FROM withdrawals WHERE id = ?", (wd_id,)).fetchone()
    if wd is None or wd["status"] != "pending":
        raise DomainError("Заявка уже обработана.")
    reason = reason.strip() or "не подтверждено."
    conn.execute("UPDATE withdrawals SET status = 'rejected', reject_reason = ?, processed_at = datetime('now'), "
                 "reviewed_by = ? WHERE id = ? AND status = 'pending'", (reason, reviewer_tg, wd_id))
    post_entry(conn, wd["user_id"], "withdraw_refund", key=f"withdraw_refund:{wd_id}",
               rs=-wd["amount_kop"], av=wd["amount_kop"], ref=f"withdraw:{wd_id}")
    return Outcome(notify=[(_tg_of(conn, wd["user_id"]),
                            T("withdraw_rejected", amount=fmt(wd["amount_kop"]), reason=reason))])


def pending_withdrawals(conn) -> list:
    return conn.execute("SELECT w.*, u.tg_id FROM withdrawals w JOIN users u ON u.id = w.user_id "
                        "WHERE w.status = 'pending' ORDER BY w.id").fetchall()


def withdrawal_info(conn, wd_id: int):
    return conn.execute("SELECT w.*, u.tg_id FROM withdrawals w JOIN users u ON u.id = w.user_id WHERE w.id = ?",
                        (wd_id,)).fetchone()


# ---------- администрирование ----------

def find_user(conn, query: str):
    query = query.strip().lstrip("@")
    if query.isdigit():
        return conn.execute("SELECT * FROM users WHERE tg_id = ? AND tg_id != 0", (int(query),)).fetchone()
    return conn.execute("SELECT * FROM users WHERE lower(username) = lower(?) AND tg_id != 0", (query,)).fetchone()


def admin_adjust(conn, target_tg: int, delta_kop: int, reason: str, admin_tg: int) -> Outcome:
    reason = reason.strip()
    if len(reason) < 3:
        raise DomainError("Укажите причину изменения баланса (минимум 3 символа).")
    if delta_kop == 0:
        raise DomainError("Сумма изменения не может быть нулевой.")
    target = conn.execute("SELECT id FROM users WHERE tg_id = ? AND tg_id != 0", (target_tg,)).fetchone()
    if target is None:
        raise DomainError("Пользователь не найден.")
    post_entry(conn, target["id"], "admin_adjust", key=f"admin_adjust:{uuid.uuid4().hex}",
               av=delta_kop, note=f"{reason} (admin {admin_tg})")
    audit(conn, admin_tg, "admin_adjust", f"user={target_tg} delta={delta_kop} reason={reason}")
    sign = "+" if delta_kop > 0 else "−"
    return Outcome(notify=[(target_tg, T("balance_changed", delta=f"{sign}{fmt(abs(delta_kop))}", reason=reason))])


def set_blocked(conn, target_tg: int, blocked: bool, admin_tg: int) -> None:
    cur = conn.execute("UPDATE users SET is_blocked = ? WHERE tg_id = ? AND tg_id != 0", (int(blocked), target_tg))
    if cur.rowcount != 1:
        raise DomainError("Пользователь не найден.")
    audit(conn, admin_tg, "block" if blocked else "unblock", f"user={target_tg}")


def mark_bot_blocked(conn, tg_id: int) -> None:
    conn.execute("UPDATE users SET bot_blocked = 1 WHERE tg_id = ?", (tg_id,))


def broadcast_targets(conn) -> list[int]:
    return [r["tg_id"] for r in conn.execute(
        "SELECT tg_id FROM users WHERE tg_id != 0 AND is_blocked = 0 AND bot_blocked = 0")]


def user_history(conn, tg_id: int, limit: int = 15) -> list:
    return conn.execute("SELECT l.* FROM ledger l JOIN users u ON u.id = l.user_id "
                        "WHERE u.tg_id = ? ORDER BY l.id DESC LIMIT ?", (tg_id, limit)).fetchall()


def stats(conn) -> dict:
    def one(sql, *args):
        return conn.execute(sql, args).fetchone()[0]

    platform = platform_id(conn)
    return {
        "users_total": one("SELECT COUNT(*) FROM users WHERE tg_id != 0"),
        "users_new_24h": one("SELECT COUNT(*) FROM users WHERE tg_id != 0 AND created_at >= datetime('now','-1 day')"),
        "users_active_7d": one("SELECT COUNT(*) FROM users WHERE tg_id != 0 AND last_seen >= datetime('now','-7 day')"),
        "tasks_total": one("SELECT COUNT(*) FROM tasks"),
        "tasks_active": one("SELECT COUNT(*) FROM tasks WHERE status = 'active'"),
        "tasks_completed": one("SELECT COUNT(*) FROM tasks WHERE status = 'completed'"),
        "turnover_kop": one("SELECT COALESCE(SUM(t.reward_kop), 0) FROM submissions s JOIN tasks t ON t.id = s.task_id "
                            "WHERE s.status = 'approved'"),
        "deposits_kop": one("SELECT COALESCE(SUM(amount_kop), 0) FROM deposits WHERE status = 'credited'"),
        "withdrawals_kop": one("SELECT COALESCE(SUM(amount_kop), 0) FROM withdrawals WHERE status = 'paid'"),
        "platform_income_kop": one(
            "SELECT COALESCE(SUM(available_delta), 0) FROM ledger WHERE user_id = ? "
            "AND kind IN ('commission','deposit_fee','withdraw_fee','task_fee_kept')", platform),
        "pending_deposits": one("SELECT COUNT(*) FROM deposits WHERE status = 'pending'"),
        "pending_withdrawals": one("SELECT COUNT(*) FROM withdrawals WHERE status = 'pending'"),
        "pending_submissions": one("SELECT COUNT(*) FROM submissions WHERE status = 'pending'"),
        "held_payouts": one("SELECT COUNT(*) FROM payouts WHERE status = 'held'"),
    }


# ---------- кнопки главного меню ----------

def all_buttons(conn) -> list:
    return conn.execute("SELECT * FROM menu_buttons ORDER BY position, key").fetchall()


def button_by_key(conn, key: str):
    return conn.execute("SELECT * FROM menu_buttons WHERE key = ?", (key,)).fetchone()


def _check_label(label: str) -> str:
    label = label.strip()
    if not 1 <= len(label) <= 40:
        raise DomainError("Текст кнопки: от 1 до 40 символов.")
    return label


def _menu_db_error(exc: Exception) -> None:
    if "UNIQUE" in str(exc):
        raise DomainError("Кнопка с таким текстом уже есть.")
    raise exc


def set_menu_label(conn, key: str, label: str) -> None:
    try:
        conn.execute("UPDATE menu_buttons SET label = ? WHERE key = ?", (_check_label(label), key))
    except sqlite3.IntegrityError as exc:
        _menu_db_error(exc)


def _check_action(conn, action: str) -> str:
    action = action.strip()
    if action.startswith("message:"):
        if action.split(":", 1)[1] not in UI_TEXTS:
            raise DomainError("Нет сообщения с таким ключом.")
    elif action not in ALLOWED_ACTIONS:
        raise DomainError("Неизвестное действие. Доступно: " + ", ".join(sorted(ALLOWED_ACTIONS))
                          + ", message:<ключ>.")
    return action


def set_menu_action(conn, key: str, action: str) -> None:
    conn.execute("UPDATE menu_buttons SET action = ? WHERE key = ?", (_check_action(conn, action), key))


def toggle_menu_visible(conn, key: str) -> None:
    conn.execute("UPDATE menu_buttons SET visible = 1 - visible WHERE key = ?", (key,))


def move_menu(conn, key: str, direction: int) -> None:
    rows = all_buttons(conn)
    keys = [r["key"] for r in rows]
    if key not in keys:
        return
    i = keys.index(key)
    j = i + direction
    if not 0 <= j < len(rows):
        return
    a, b = rows[i], rows[j]
    conn.execute("UPDATE menu_buttons SET position = ? WHERE key = ?", (b["position"], a["key"]))
    conn.execute("UPDATE menu_buttons SET position = ? WHERE key = ?", (a["position"], b["key"]))


def add_menu_button(conn, label: str, action: str) -> None:
    label = _check_label(label)
    action = _check_action(conn, action)
    key = f"custom_{uuid.uuid4().hex[:12]}"
    position = conn.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM menu_buttons").fetchone()[0]
    row_no = conn.execute("SELECT COALESCE(MAX(row_no), 0) + 1 FROM menu_buttons").fetchone()[0]
    try:
        conn.execute("INSERT INTO menu_buttons(key, label, action, position, visible, row_no) VALUES(?,?,?,?,1,?)",
                     (key, label, action, position, row_no))
    except sqlite3.IntegrityError as exc:
        _menu_db_error(exc)


def delete_menu_button(conn, key: str) -> None:
    conn.execute("DELETE FROM menu_buttons WHERE key = ?", (key,))


def menu_rows_db(conn) -> list:
    return conn.execute("SELECT * FROM menu_buttons ORDER BY row_no, position, key").fetchall()


def layout_text(conn) -> str:
    """Текущая раскладка в виде строк: одна строка = один ряд кнопок, кнопки через «|»."""
    rows: dict = {}
    for r in menu_rows_db(conn):
        rows.setdefault(r["row_no"], []).append(r["label"] + ("" if r["visible"] else " (скрыта)"))
    return "\n".join(" | ".join(v) for _, v in sorted(rows.items()))


def parse_layout(conn, text: str) -> list:
    """Разбирает текст раскладки в список (ключ кнопки, номер ряда)."""
    by_label = {r["label"]: r["key"] for r in menu_rows_db(conn)}
    plan, seen = [], set()
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        raise DomainError("Пришлите раскладку: каждая строка — ряд кнопок, кнопки через «|».")
    for i, line in enumerate(lines):
        for label in [x.strip() for x in line.split("|") if x.strip()]:
            label = re.sub(r" \(скрыта\)$", "", label)
            if label not in by_label:
                raise DomainError(f"Нет кнопки с текстом «{label}». Текст должен совпадать с названием кнопки.")
            if label in seen:
                raise DomainError(f"Кнопка «{label}» указана дважды.")
            seen.add(label)
            plan.append((by_label[label], i))
    return plan


def save_layout(conn, plan: list) -> None:
    """Сохраняет раскладку. Кнопки, которых нет в тексте, ставятся в конец отдельными рядами."""
    for pos, (key, row) in enumerate(plan, start=1):
        conn.execute("UPDATE menu_buttons SET row_no = ?, position = ? WHERE key = ?", (row + 1, pos, key))
    placed = {k for k, _ in plan}
    rest = [r["key"] for r in menu_rows_db(conn) if r["key"] not in placed]
    base = (max(row for _, row in plan) + 2) if plan else 1
    for j, key in enumerate(rest):
        conn.execute("UPDATE menu_buttons SET row_no = ?, position = ? WHERE key = ?",
                     (base + j, len(plan) + j + 1, key))


def set_icon(conn, label: str, custom_emoji_id: str) -> None:
    icons = dict(get_setting(conn, "button_icons") or {})
    icons[label] = custom_emoji_id
    set_setting(conn, "button_icons", icons)


def clear_icon(conn, label: str) -> None:
    icons = dict(get_setting(conn, "button_icons") or {})
    icons.pop(label, None)
    set_setting(conn, "button_icons", icons)


def move_icon(conn, old: str, new: str) -> None:
    """При переименовании кнопки иконка переезжает на новый текст."""
    icons = dict(get_setting(conn, "button_icons") or {})
    if old != new and old in icons:
        icons[new] = icons.pop(old)
        set_setting(conn, "button_icons", icons)


# ============================ TELEGRAM: ОБЩЕЕ ============================

PANEL: dict[int, int] = {}   # chat_id -> message_id панели


class CreateTask(StatesGroup):
    category = State()
    title = State()
    target = State()
    description = State()
    executors = State()
    pay = State()
    confirm = State()


class Submit(StatesGroup):
    waiting = State()


class Deposit(StatesGroup):
    rub_amount = State()
    rub_proof = State()


class Withdraw(StatesGroup):
    amount = State()
    method = State()
    details = State()


class Admin(StatesGroup):
    search = State()
    adjust_amount = State()
    adjust_reason = State()
    reject_reason = State()
    setting_value = State()
    ui_value = State()
    menu_label = State()
    menu_layout = State()
    icon_wait = State()
    menu_action = State()
    new_btn_label = State()
    new_btn_action = State()
    category_name = State()
    broadcast_content = State()
    broadcast_buttons = State()
    broadcast_confirm = State()


def _btn(text: str, data: str) -> InlineKeyboardButton:
    icon = ICON_CACHE.get(text)
    if icon:
        try:
            return InlineKeyboardButton(text=text, callback_data=data, icon_custom_emoji_id=icon)
        except Exception:
            pass
    return InlineKeyboardButton(text=text, callback_data=data)


def inline(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[_btn(text, data) for text, data in row] for row in rows])


def _plain(markup):
    """Та же клавиатура без иконок (запасной вариант, если Telegram их не принял)."""
    if markup is None:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[
        [b.model_copy(update={"icon_custom_emoji_id": None}) for b in row] for row in markup.inline_keyboard])


def home_row():
    return [(B("btn:home"), "act:home")]


def cancel_row(data: str = "act:home"):
    return [(B("btn:cancel"), data)]


async def _try_delete(bot: Bot, chat_id: int, message_id: int) -> None:
    try:
        await bot.delete_message(chat_id, message_id)
    except Exception:
        pass


async def _render_once(bot: Bot, chat_id: int, text, markup=None, *, edit_id=None, entities=None) -> None:
    """Показать экран в панели. Если к экрану прикреплено медиа, оно отправляется с текстом как подписью."""
    target = edit_id or PANEL.get(chat_id)
    ents = entities or getattr(text, "ents", None) or None
    media = getattr(text, "media", None)
    if media:
        kind, fid = media
        if target:
            await _try_delete(bot, chat_id, target)
        sender = getattr(bot, f"send_{kind}")
        caption = str(text)[:1024] or None
        msg = await sender(chat_id, **{kind: fid}, caption=caption, caption_entities=ents, reply_markup=markup)
        PANEL[chat_id] = msg.message_id
        return
    if target:
        try:
            await bot.edit_message_text(str(text), chat_id=chat_id, message_id=target,
                                        reply_markup=markup, entities=ents)
            PANEL[chat_id] = target
            return
        except TelegramBadRequest as exc:
            if "not modified" in str(exc):
                PANEL[chat_id] = target
                return
            # старое сообщение было с медиа — его нельзя отредактировать текстом
            await _try_delete(bot, chat_id, target)
    msg = await bot.send_message(chat_id, str(text), reply_markup=markup, entities=ents)
    PANEL[chat_id] = msg.message_id


async def render(bot: Bot, chat_id: int, text, markup=None, *, edit_id=None, entities=None) -> None:
    try:
        return await _render_once(bot, chat_id, text, markup, edit_id=edit_id, entities=entities)
    except TelegramBadRequest as exc:
        if markup is None or not any(w in str(exc).lower() for w in ("custom", "icon", "emoji")):
            raise
        log.warning("Telegram rejected button icons, sending without them: %s", exc)
        return await _render_once(bot, chat_id, text, _plain(markup), edit_id=edit_id, entities=entities)


async def take_input(message: Message) -> None:
    try:
        await message.delete()
    except Exception:
        pass


def safe(fn):
    """Понятная ошибка пользователю вместо падения обработчика."""
    @functools.wraps(fn)
    async def wrapper(event, *args, **kwargs):
        bot = kwargs.get("bot")
        try:
            return await fn(event, *args, **kwargs)
        except (DomainError, MoneyError, ValueError) as exc:
            text = str(exc)
        except Exception:
            log.exception("handler failed")
            text = "Произошла ошибка. Попробуйте ещё раз."
        if isinstance(event, CallbackQuery):
            await event.answer(text, show_alert=True)
        elif bot is not None:
            await take_input(event)
            await render(bot, event.chat.id, text, inline([home_row()]))
    return wrapper


def extract_content(m: Message) -> dict | None:
    kind = fid = None
    if m.photo:
        kind, fid = "photo", m.photo[-1].file_id
    elif m.video:
        kind, fid = "video", m.video.file_id
    elif m.animation:
        kind, fid = "animation", m.animation.file_id
    elif m.document:
        kind, fid = "document", m.document.file_id
    elif m.audio:
        kind, fid = "audio", m.audio.file_id
    text = m.text or m.caption or ""
    ents = m.entities if m.text else m.caption_entities
    entities = [e.model_dump(exclude_none=True, mode="json") for e in (ents or [])]
    if not text and not kind:
        return None
    return {"text": text, "entities": entities, "media_kind": kind, "media_file_id": fid}


def extract_proof(m: Message):
    """(тип, текст, file_id) или None. Картинка-документ считается скриншотом."""
    if m.photo:
        return "photo", None, m.photo[-1].file_id
    if m.document and (m.document.mime_type or "").startswith("image/"):
        return "photo", None, m.document.file_id
    if m.video:
        return "video", None, m.video.file_id
    if m.document:
        return "document", None, m.document.file_id
    if m.text:
        return "text", m.text.strip(), None
    return None


async def send_proof(bot: Bot, chat_id: int, kind, fid, caption: str, markup=None):
    """Отправка скриншота. Если тип файла не совпал, пробуем другой способ."""
    senders = {"photo": bot.send_photo, "video": bot.send_video, "document": bot.send_document}
    order = [kind] if kind in senders else []
    order += [k for k in ("document", "photo") if k not in order]
    last = None
    for k in order:
        try:
            return await senders[k](chat_id, fid, caption=caption[:1024], reply_markup=markup)
        except TelegramBadRequest as exc:
            last = exc
    raise last


async def send_content(bot: Bot, chat_id: int, content: dict, markup=None):
    text = content.get("text") or ""
    entities = [MessageEntity(**e) for e in content.get("entities", [])] or None
    kind, fid = content.get("media_kind"), content.get("media_file_id")
    if kind and fid:
        sender = getattr(bot, f"send_{kind}")
        return await sender(chat_id, **{kind: fid}, caption=text or None, caption_entities=entities,
                            reply_markup=markup)
    return await bot.send_message(chat_id, text or "·", entities=entities, reply_markup=markup)


async def deliver(bot: Bot, store: Store, outcome: Outcome) -> None:
    for tg, text in outcome.notify:
        try:
            await bot.send_message(tg, str(text), entities=getattr(text, "ents", None) or None)
        except TelegramForbiddenError:
            await store.awrite(mark_bot_blocked, tg)
        except Exception:
            log.exception("notify failed for %s", tg)


def status_text(status: str) -> str:
    return TASK_STATUS_TITLES.get(status, status)


async def settings_snapshot(store: Store, *keys: str) -> list:
    return await store.aread(lambda c: [get_setting(c, k) for k in keys])


def normalize_channel(raw: str) -> str:
    m = re.search(r"(?:t\.me/|@)([A-Za-z0-9_]{5,})", raw.strip())
    if not m:
        raise DomainError("Укажите канал в формате @username или ссылку t.me/username.")
    return "@" + m.group(1)


async def bot_is_admin_in(bot: Bot, chat_id: int) -> bool:
    try:
        m = await bot.get_chat_member(chat_id, BOT_INFO["id"])
        return m.status in ("administrator", "creator")
    except Exception:
        return False


async def channel_status(bot: Bot, channel: str):
    """(chat_id, название, бот_админ). Ошибка, если канал не найден."""
    try:
        chat = await bot.get_chat(channel)
    except Exception:
        raise DomainError("Канал не найден. Проверьте @username (канал должен быть публичным).")
    return chat.id, chat.title or channel, await bot_is_admin_in(bot, chat.id)


async def check_subscription(bot: Bot, chat_id, tg: int) -> str:
    """'yes' | 'no' | 'no_access' (бот не может проверить канал)."""
    if chat_id is None:
        return "no_access"
    try:
        m = await bot.get_chat_member(chat_id, tg)
    except TelegramForbiddenError:
        return "no_access"
    except TelegramBadRequest as exc:
        msg = str(exc).lower()
        if "user not found" in msg or "participant" in msg:
            return "no"
        return "no_access"
    except Exception:
        log.exception("subscription check failed")
        return "no_access"
    return "yes" if m.status in ("creator", "administrator", "member") else "no"


async def is_subscribed(bot: Bot, store: Store, cfg: Config, tg: int) -> bool:
    if tg in cfg.admin_ids:
        return True
    (channel,) = await settings_snapshot(store, SUB_KEY)
    if not channel:
        return True
    return await check_subscription(bot, channel, tg) == "yes"


# ============================ ГЛАВНОЕ МЕНЮ ============================

async def menu_markup(store: Store, cfg: Config, tg: int) -> InlineKeyboardMarkup:
    """Кнопки меню по раскладке из админки: каждый номер ряда — отдельная строка."""
    grouped: dict = {}
    for b in await store.aread(menu_rows_db):
        if b["visible"]:
            grouped.setdefault(b["row_no"], []).append((b["label"], f"act:{b['action']}"))
    rows = [grouped[k] for k in sorted(grouped)]
    if tg in cfg.admin_ids:
        rows.append([(B("btn:menu_admin"), "act:admin")])
    return inline(rows)


async def show_home(bot: Bot, chat_id: int, store: Store, cfg: Config, tg: int, edit_id=None) -> None:
    if not await is_subscribed(bot, store, cfg, tg):
        (channel,) = await settings_snapshot(store, SUB_KEY)
        url = f"https://t.me/{channel.lstrip('@')}"
        return await render(bot, chat_id, T("not_subscribed", channel=channel),
                            inline([[(B("btn:subscribe"), url)], [(B("btn:check"), "act:home")]]), edit_id=edit_id)
    await render(bot, chat_id, fill("welcome"), await menu_markup(store, cfg, tg), edit_id=edit_id)


@router.message(CommandStart())
@safe
async def cmd_start(message: Message, bot: Bot, store: Store, cfg: Config, state: FSMContext):
    await state.clear()
    u = message.from_user
    await store.awrite(ensure_user, u.id, u.username, u.first_name)
    await take_input(message)
    PANEL.pop(message.chat.id, None)
    await show_home(bot, message.chat.id, store, cfg, u.id)


@router.message(Command("menu"))
@safe
async def cmd_menu(message: Message, bot: Bot, store: Store, cfg: Config, state: FSMContext):
    await state.clear()
    await take_input(message)
    await show_home(bot, message.chat.id, store, cfg, message.from_user.id)


@router.message(Command("cancel"))
@safe
async def cmd_cancel(message: Message, bot: Bot, store: Store, cfg: Config, state: FSMContext):
    await state.clear()
    await take_input(message)
    await show_home(bot, message.chat.id, store, cfg, message.from_user.id)


@router.message(Command("admin"))
@safe
async def cmd_admin(message: Message, bot: Bot, store: Store, cfg: Config, state: FSMContext):
    await take_input(message)
    if message.from_user.id not in cfg.admin_ids:
        return  # без ответа: не раскрываем наличие админ-панели
    await state.clear()
    await show_admin(bot, message.chat.id, cfg, store=store)


@router.message(StateFilter(None))
async def stray_message(message: Message):
    await take_input(message)


@router.callback_query(F.data.startswith("act:"))
@safe
async def cb_act(cb: CallbackQuery, bot: Bot, store: Store, cfg: Config, state: FSMContext):
    await cb.answer()
    action = cb.data.split(":", 1)[1]
    await run_action(action, bot, store, cfg, state, cb.from_user.id, cb.message.chat.id, cb.message.message_id)


async def run_action(action, bot, store, cfg, state, tg, chat_id, edit_id):
    if action == "home":
        await state.clear()
        return await show_home(bot, chat_id, store, cfg, tg, edit_id)
    if not await is_subscribed(bot, store, cfg, tg):
        return await show_home(bot, chat_id, store, cfg, tg, edit_id)
    if action == "catalog":
        return await show_categories(bot, chat_id, store, edit_id)
    if action == "create":
        return await start_create(bot, chat_id, store, state, free=False, edit_id=edit_id)
    if action == "balance":
        return await show_balance(bot, chat_id, store, tg, edit_id)
    if action == "deposit":
        return await show_deposit_menu(bot, chat_id, edit_id)
    if action == "profile":
        return await show_profile(bot, chat_id, store, tg, edit_id)
    if action == "withdraw":
        return await start_withdraw(bot, chat_id, store, state, tg, edit_id)
    if action == "my_tasks":
        return await show_my_tasks(bot, chat_id, store, tg, edit_id)
    if action == "done":
        return await show_done(bot, chat_id, store, tg, edit_id)
    if action == "admin" and tg in cfg.admin_ids:
        return await show_admin(bot, chat_id, cfg, edit_id, store=store)
    if action.startswith("message:"):
        key = action.split(":", 1)[1]
        text = fill(key) if key in UI_TEXTS else EText(UI_DEFAULTS.get(key, "·"))
        return await render(bot, chat_id, text, inline([home_row()]), edit_id=edit_id)
    await show_home(bot, chat_id, store, cfg, tg, edit_id)


# ============================ ПОИСК И ВЫПОЛНЕНИЕ ============================

async def show_categories(bot, chat_id, store, edit_id=None):
    cats = await store.aread(list_categories)
    cats = [c for c in cats if c["name"] in KIND_BY_NAME]
    if not cats:
        return await render(bot, chat_id, T("catalog_no_cats"), inline([home_row()]), edit_id=edit_id)
    rows = [(f"{KIND_ICON[KIND_BY_NAME[c['name']]]} {c['name']}", f"cat_f:{c['id']}") for c in cats]
    rows = [[r] for r in rows] + [home_row()]
    await render(bot, chat_id, T("catalog_pick"), inline(rows), edit_id=edit_id)


@router.callback_query(F.data.startswith("cat_f:"))
@safe
async def cb_find(cb: CallbackQuery, bot: Bot, store: Store, cfg: Config):
    await cb.answer()
    chat, edit = cb.message.chat.id, cb.message.message_id
    if not await is_subscribed(bot, store, cfg, cb.from_user.id):
        return await show_home(bot, chat, store, cfg, cb.from_user.id, edit)
    cat_id = int(cb.data.split(":")[1])
    t = await store.aread(random_open_task, cb.from_user.id, cat_id)
    if t is None:
        return await render(bot, chat, T("catalog_cat_empty"),
                            inline([[(B("btn:other_cat"), "act:catalog")], home_row()]), edit_id=edit)
    left = t["slots_total"] - t["slots_approved"] - t["pending"]
    text = fill("task_card", title=t["title"], description=t["description"], reward=fmt(t["reward_kop"]), left=left)
    await render(bot, chat, text, inline([
        [(B("btn:exec"), f"exec:{t['id']}")],
        [(B("btn:other_task"), f"cat_f:{cat_id}"), (B("btn:categories"), "act:catalog")],
        home_row()]), edit_id=edit)


@router.callback_query(F.data.startswith("exec:"))
@safe
async def cb_exec(cb: CallbackQuery, bot: Bot, store: Store, state: FSMContext):
    await cb.answer()
    task_id = int(cb.data.split(":")[1])
    chat, edit = cb.message.chat.id, cb.message.message_id
    t = await store.aread(task_card, task_id)
    if t is None or t["status"] != TASK_ACTIVE or t["slots_left"] <= 0:
        raise DomainError("Места закончились или задание закрыто.")
    spec = await store.aread(task_spec, task_id)
    kind = spec["kind"] if spec else "other"
    target = spec["target"] if spec else ""
    instruction = T(INSTR_KEY.get(kind, "instr_other"), target=target)
    if t["proof_type"] == "auto":
        await state.clear()
        return await render(bot, chat, T("exec_auto", instruction=instruction),
                            inline([[(B("btn:check_sub"), f"chk:{task_id}")], cancel_row()]), edit_id=edit)
    await state.set_state(Submit.waiting)
    await state.update_data(task_id=task_id)
    await render(bot, chat, T("exec_manual", instruction=instruction), inline([cancel_row()]), edit_id=edit)


@router.callback_query(F.data.startswith("chk:"))
@safe
async def cb_check_sub(cb: CallbackQuery, bot: Bot, store: Store, cfg: Config, state: FSMContext):
    await cb.answer()
    task_id = int(cb.data.split(":")[1])
    chat, edit = cb.message.chat.id, cb.message.message_id
    spec = await store.aread(task_spec, task_id)
    if not spec or spec["kind"] != "subscribe":
        raise DomainError("Для этого задания проверка подписки недоступна.")
    if not spec["auto_check"]:
        raise DomainError(T("auto_unavailable"))
    status = await check_subscription(bot, spec["target_chat_id"], cb.from_user.id)
    if status == "no_access":
        out = await store.awrite(disable_auto_for_task, task_id)
        await deliver(bot, store, out)
        await state.set_state(Submit.waiting)
        await state.update_data(task_id=task_id)
        return await render(bot, chat, T("auto_unavailable"), inline([cancel_row()]), edit_id=edit)
    if status != "yes":
        raise DomainError(T("submit_not_subscribed"))
    out = await store.awrite(auto_complete, task_id, cb.from_user.id)
    hold = await store.aread(lambda c: get_setting(c, "hold_minutes"))
    await render(bot, chat, T("submit_auto_done", hold=fmt_minutes(int(hold))), inline([home_row()]), edit_id=edit)
    await deliver(bot, store, out)


@router.message(Submit.waiting)
@safe
async def on_proof(message: Message, bot: Bot, store: Store, state: FSMContext):
    data = await state.get_data()
    proof = extract_proof(message)
    if proof is None:
        raise DomainError(T("submit_need_photo"))
    ptype, ptext, pfile = proof
    out = await store.awrite(submit_proof, data["task_id"], message.from_user.id,
                             proof_type=ptype, proof_text=ptext, proof_file_id=pfile)
    await state.clear()
    await take_input(message)
    await render(bot, message.chat.id, T("submit_sent"), inline([home_row()]))
    await deliver(bot, store, out)


# ============================ СОЗДАНИЕ ЗАДАНИЯ (7 ШАГОВ) ============================

async def start_create(bot, chat_id, store, state, *, free: bool, edit_id=None):
    await state.clear()
    cats = [c for c in await store.aread(creatable_categories)]
    if not cats:
        return await render(bot, chat_id, T("catalog_no_cats"), inline([home_row()]), edit_id=edit_id)
    await state.update_data(free=free)
    await state.set_state(CreateTask.category)
    rows = [[(f"{KIND_ICON[KIND_BY_NAME[c['name']]]} {c['name']}", f"cc:{c['id']}")] for c in cats]
    rows.append(cancel_row())
    head = B("btn:adm_addtask") if free else B("btn:create_ok")
    await render(bot, chat_id, f"{head}\n\n{T('create_step_kind')}", inline(rows), edit_id=edit_id)


@router.callback_query(F.data.startswith("cc:"), StateFilter(CreateTask.category))
@safe
async def cb_create_category(cb: CallbackQuery, bot: Bot, store: Store, state: FSMContext):
    await cb.answer()
    cat_id = int(cb.data.split(":")[1])
    cat = await store.aread(lambda c: c.execute("SELECT * FROM categories WHERE id = ?", (cat_id,)).fetchone())
    if cat is None or cat["name"] not in KIND_BY_NAME or not cat["is_active"]:
        raise DomainError("Категория недоступна.")
    kind = KIND_BY_NAME[cat["name"]]
    await state.update_data(category_id=cat_id, kind=kind, auto_check=False, target="", target_chat_id=None)
    await state.set_state(CreateTask.title)
    await render(bot, cb.message.chat.id, f"{KIND_ICON[kind]} {KINDS[kind]}\n\n{T('create_title_step')}",
                 inline([cancel_row()]), edit_id=cb.message.message_id)


@router.message(CreateTask.title)
@safe
async def on_create_title(message: Message, bot: Bot, state: FSMContext):
    await take_input(message)
    title = (message.text or "").strip()
    if not 1 <= len(title) <= 200:
        raise DomainError("Название: от 1 до 200 символов.")
    d = await state.get_data()
    await state.update_data(title=title)
    await state.set_state(CreateTask.target)
    bot_name = BOT_INFO.get("username", "")
    await render(bot, message.chat.id, T(CREATE_TARGET_KEY[d["kind"]], bot=bot_name), inline([cancel_row()]))


async def go_description(bot, chat_id, state, prefix: str = "", edit_id=None):
    await state.set_state(CreateTask.description)
    text = (prefix + "\n\n" if prefix else "") + T("create_step_desc")
    await render(bot, chat_id, text, inline([cancel_row()]), edit_id=edit_id)


async def subscribe_target_screen(bot, chat_id, state, channel: str, edit_id=None):
    chat_tg, title, is_admin = await channel_status(bot, channel)
    await state.update_data(target=channel, target_chat_id=chat_tg, auto_check=is_admin)
    if not is_admin:
        return await render(bot, chat_id, T("create_bot_not_admin", bot=BOT_INFO.get("username", ""), channel=channel),
                            inline([[(B("btn:check_again"), "ct:recheck")],
                                    [(B("btn:skip_auto"), "ct:noauto")], cancel_row()]), edit_id=edit_id)
    await go_description(bot, chat_id, state, prefix=T("create_channel_ok", channel=channel), edit_id=edit_id)


@router.message(CreateTask.target)
@safe
async def on_create_target(message: Message, bot: Bot, state: FSMContext):
    await take_input(message)
    d = await state.get_data()
    kind = d["kind"]
    raw = (message.text or "").strip()
    if kind == "subscribe":
        channel = normalize_channel(raw)
        return await subscribe_target_screen(bot, message.chat.id, state, channel)
    if kind == "start_bot":
        m = re.search(r"([A-Za-z0-9_]{5,})/?$", raw.replace("@", ""))
        if not m:
            raise DomainError("Укажите @username бота.")
        target = "@" + m.group(1)
    elif kind in ("referral", "forward"):
        if not raw.startswith(("http://", "https://")):
            raise DomainError("Пришлите ссылку, она должна начинаться с https://")
        target = raw
    else:
        if not 1 <= len(raw) <= 1000:
            raise DomainError("Текст поста: от 1 до 1000 символов.")
        target = raw
    await state.update_data(target=target, target_chat_id=None, auto_check=False)
    await go_description(bot, message.chat.id, state)


@router.callback_query(F.data == "ct:recheck", StateFilter(CreateTask.target))
@safe
async def cb_create_recheck(cb: CallbackQuery, bot: Bot, state: FSMContext):
    await cb.answer()
    d = await state.get_data()
    await subscribe_target_screen(bot, cb.message.chat.id, state, d["target"], edit_id=cb.message.message_id)


@router.callback_query(F.data == "ct:noauto", StateFilter(CreateTask.target))
@safe
async def cb_create_noauto(cb: CallbackQuery, bot: Bot, state: FSMContext):
    await cb.answer()
    await state.update_data(auto_check=False)
    await go_description(bot, cb.message.chat.id, state, prefix=T("auto_off_note"), edit_id=cb.message.message_id)


@router.message(CreateTask.description)
@safe
async def on_create_desc(message: Message, bot: Bot, state: FSMContext):
    await take_input(message)
    raw = (message.text or "").strip()
    if raw == "-":
        raw = T("create_desc_default")
    if not 1 <= len(raw) <= 3000:
        raise DomainError("Инструкция: от 1 до 3000 символов.")
    await state.update_data(description=raw)
    await state.set_state(CreateTask.executors)
    await render(bot, message.chat.id, T("create_step_slots"), inline([cancel_row()]))


@router.message(CreateTask.executors)
@safe
async def on_create_executors(message: Message, bot: Bot, state: FSMContext):
    await take_input(message)
    try:
        slots = int((message.text or "").strip())
    except ValueError:
        raise DomainError("Напишите число исполнителей, например 30.")
    if slots < 1:
        raise DomainError("Исполнителей должно быть не меньше 1.")
    await state.update_data(slots=slots)
    await state.set_state(CreateTask.pay)
    await render(bot, message.chat.id, T("create_step_pay"), inline([cancel_row()]))


@router.message(CreateTask.pay)
@safe
async def on_create_pay(message: Message, bot: Bot, store: Store, state: FSMContext):
    await take_input(message)
    reward = parse_rub(message.text or "")
    (min_reward,) = await settings_snapshot(store, "min_task_reward_kop")
    if reward < min_reward:
        raise DomainError(f"Минимальная оплата — {fmt(min_reward)}.")
    await state.update_data(reward_kop=reward)
    await state.set_state(CreateTask.confirm)
    await show_preview(bot, message.chat.id, store, state, message.from_user.id)


async def show_preview(bot, chat_id, store, state, tg, edit_id=None):
    d = await state.get_data()
    kind = d["kind"]
    check_line = "автоматическая (через Telegram)" if d.get("auto_check") else "вручную, по скриншоту"
    tgt = d.get("target", "")
    if kind == "publish":
        tgt = tgt[:100] + ("…" if len(tgt) > 100 else "")
    target_line = f"{TARGET_LABEL[kind]}: {tgt}"
    if d.get("free"):
        text = fill("create_preview_free", kind=KINDS[kind], title=d["title"], target_line=target_line,
                    slots=d["slots"], reward=fmt(d["reward_kop"]), check_line=check_line)
        return await render(bot, chat_id, text, inline([[(B("btn:create_ok"), "ct:ok")], home_row()]), edit_id=edit_id)
    quote = await store.aread(task_quote, d["reward_kop"], d["slots"])
    text = fill("create_preview", kind=KINDS[kind], title=d["title"], target_line=target_line,
                slots=d["slots"], reward=fmt(d["reward_kop"]), commission=fmt(quote["commission_total"]),
                total=fmt(quote["total"]), check_line=check_line)
    bal = await store.aread(balances, tg)
    if bal["available"] < quote["total"]:
        text = EText(str(text) + "\n\n" + T("create_no_funds", missing=fmt(quote["total"] - bal["available"])))
        markup = inline([[(B("btn:to_deposit"), "act:deposit")], home_row()])
    else:
        markup = inline([[(B("btn:create_pay_ok"), "ct:ok")], home_row()])
    await render(bot, chat_id, text, markup, edit_id=edit_id)


@router.callback_query(F.data == "ct:ok", StateFilter(CreateTask.confirm))
@safe
async def cb_create_confirm(cb: CallbackQuery, bot: Bot, store: Store, state: FSMContext):
    await cb.answer()
    d = await state.get_data()
    chat, edit = cb.message.chat.id, cb.message.message_id
    try:
        await store.awrite(create_task, cb.from_user.id, title=d["title"], description=d["description"],
                           kind=d["kind"], target=d.get("target", ""), target_chat_id=d.get("target_chat_id"),
                           auto_check=bool(d.get("auto_check")), slots=d["slots"],
                           reward_kop=d["reward_kop"], free=d.get("free", False))
    except InsufficientFunds:
        return await show_preview(bot, chat, store, state, cb.from_user.id, edit)
    warn = d["kind"] == "subscribe" and not d.get("auto_check")
    await state.clear()
    await render(bot, chat, T("task_created_warn" if warn else "task_created"), inline([home_row()]), edit_id=edit)


# ============================ БАЛАНС И ПОПОЛНЕНИЕ ============================

async def show_balance(bot, chat_id, store, tg, edit_id=None):
    b = await store.aread(balances, tg)
    debt = await store.aread(lambda c: debt_total(c, require_user(c, tg)["id"]))
    text = fill("balance_text", available=fmt(b["available"]), reserved=fmt(b["reserved"]),
                earned=fmt(b["earned"]), debt=fmt(debt))
    await render(bot, chat_id, text, inline([[(B("btn:deposit"), "act:deposit")], home_row()]), edit_id=edit_id)


async def show_deposit_menu(bot, chat_id, edit_id=None):
    await render(bot, chat_id, T("deposit_pick"),
                 inline([[(B("btn:deposit_rub"), "dep:rub")], [(B("btn:back"), "act:balance")]]), edit_id=edit_id)


@router.callback_query(F.data == "dep:rub")
@safe
async def cb_deposit(cb: CallbackQuery, bot: Bot, store: Store, state: FSMContext):
    await cb.answer()
    lo, hi = await settings_snapshot(store, "min_deposit_kop", "max_deposit_kop")
    await state.set_state(Deposit.rub_amount)
    await render(bot, cb.message.chat.id, T("deposit_amount", min=fmt(lo), max=fmt(hi)),
                 inline([[(B("btn:back"), "act:deposit")]]), edit_id=cb.message.message_id)


@router.message(Deposit.rub_amount)
@safe
async def on_rub_amount(message: Message, bot: Bot, store: Store, state: FSMContext):
    await take_input(message)
    amount = parse_rub(message.text or "")
    lo, hi, requisites = await store.aread(lambda c: (
        get_setting(c, "min_deposit_kop"), get_setting(c, "max_deposit_kop"), get_setting(c, "rub_requisites")))
    if not lo <= amount <= hi:
        raise DomainError(f"Сумма: от {fmt(lo)} до {fmt(hi)}.")
    await state.update_data(amount=amount, requisites=requisites)
    await state.set_state(Deposit.rub_proof)
    await render(bot, message.chat.id, fill("deposit_requisites", amount=fmt(amount), requisites=requisites),
                 inline([cancel_row("act:balance")]))


@router.message(Deposit.rub_proof)
@safe
async def on_rub_proof(message: Message, bot: Bot, store: Store, cfg: Config, state: FSMContext):
    proof = extract_proof(message)
    if proof is None:
        raise DomainError("Пришлите скриншот чека или подтверждение текстом.")
    data = await state.get_data()
    ptype, ptext, pfile = proof
    out = await store.awrite(create_deposit, message.from_user.id, amount_kop=data["amount"],
                             requisites=data.get("requisites", ""), proof_text=ptext,
                             proof_file_id=pfile, proof_kind=ptype)
    await state.clear()
    await take_input(message)
    await render(bot, message.chat.id, T("deposit_sent"), inline([home_row()]))
    await notify_admins_deposit(bot, store, cfg, out.result)


# ============================ ВЫВОД ============================

async def start_withdraw(bot, chat_id, store, state, tg, edit_id=None):
    await state.clear()
    debt = await store.aread(lambda c: debt_total(c, require_user(c, tg)["id"]))
    if debt > 0:
        return await render(bot, chat_id, T("withdraw_debt_block", debt=fmt(debt)), inline([home_row()]), edit_id=edit_id)
    b = await store.aread(balances, tg)
    (lo,) = await settings_snapshot(store, "min_withdraw_kop")
    await state.set_state(Withdraw.amount)
    await render(bot, chat_id, fill("withdraw_intro", available=fmt(b["available"]), min=fmt(lo)),
                 inline([home_row()]), edit_id=edit_id)


@router.message(Withdraw.amount)
@safe
async def on_withdraw_amount(message: Message, bot: Bot, store: Store, state: FSMContext):
    await take_input(message)
    amount = parse_rub(message.text or "")
    lo, methods = await settings_snapshot(store, "min_withdraw_kop", "withdraw_methods")
    if amount < lo:
        raise DomainError(f"Минимальная сумма вывода — {fmt(lo)}.")
    await state.update_data(amount=amount, methods=methods)
    await state.set_state(Withdraw.method)
    await render(bot, message.chat.id, T("withdraw_pick_method"),
                 inline([[(m, f"wm:{i}")] for i, m in enumerate(methods)] + [home_row()]))


@router.callback_query(F.data.startswith("wm:"), StateFilter(Withdraw.method))
@safe
async def cb_withdraw_method(cb: CallbackQuery, bot: Bot, store: Store, state: FSMContext):
    await cb.answer()
    data = await state.get_data()
    method = data["methods"][int(cb.data.split(":")[1])]
    hints = await settings_snapshot(store, "withdraw_hints")
    hint = (hints[0] or {}).get(method, "Укажите реквизиты для выплаты.")
    await state.update_data(method=method)
    await state.set_state(Withdraw.details)
    await render(bot, cb.message.chat.id, fill("withdraw_details", method=method, hint=hint),
                 inline([home_row()]), edit_id=cb.message.message_id)


@router.message(Withdraw.details)
@safe
async def on_withdraw_details(message: Message, bot: Bot, store: Store, cfg: Config, state: FSMContext):
    await take_input(message)
    data = await state.get_data()
    out = await store.awrite(request_withdrawal, message.from_user.id, amount_kop=data["amount"],
                             method=data["method"], details=message.text or "")
    wd_id, fee = out.result
    await state.clear()
    await render(bot, message.chat.id, T("withdraw_sent", fee=fmt(fee), payout=fmt(data["amount"] - fee)),
                 inline([home_row()]))
    await notify_admins_withdrawal(bot, store, cfg, wd_id)


# ============================ ПРОФИЛЬ И МОИ ЗАДАНИЯ ============================

async def show_profile(bot, chat_id, store, tg, edit_id=None):
    p = await store.aread(profile, tg)
    text = fill("profile_text", tg=p["tg_id"], available=fmt(p["available"]), done=p["approved_submissions"],
                created=p["created_tasks"], earned=fmt(p["earned"]), debt=fmt(p["debt"]))
    await render(bot, chat_id, text, inline([
        [(B("btn:withdraw"), "act:withdraw")],
        [(B("btn:profile_stats"), "prof:stats")],
        [(B("btn:my_tasks"), "act:my_tasks"), (B("btn:done"), "act:done")],
        home_row()]), edit_id=edit_id)


@router.callback_query(F.data == "prof:stats")
@safe
async def cb_stats(cb: CallbackQuery, bot: Bot, store: Store):
    await cb.answer()
    s = await store.aread(user_stats, cb.from_user.id)
    text = fill("stats_text_user", available=fmt(s["available"]), reserved=fmt(s["reserved"]),
                earned=fmt(s["earned"]), sent=s["sent"], done=s["done"], created=s["created"],
                active=s["active"], completed=s["completed"], spent=fmt(s["spent"]))
    await render(bot, cb.message.chat.id, text, inline([[(B("btn:back"), "act:profile")]]), edit_id=cb.message.message_id)


async def show_done(bot, chat_id, store, tg, edit_id=None):
    subs = [s for s in await store.aread(my_submissions, tg) if s["status"] == "approved"]
    lines = [f"• {s['title']} — {fmt(s['reward_kop'])}" for s in subs[:30]]
    text = "✅ Выполненные задания:\n\n" + ("\n".join(lines) if lines else "пока нет")
    await render(bot, chat_id, text, inline([[(B("btn:back"), "act:profile")]]), edit_id=edit_id)


async def show_my_tasks(bot, chat_id, store, tg, edit_id=None):
    tasks = await store.aread(owner_tasks, tg)
    rows = [[(f"📌 {t['title'][:26]} · {status_text(t['status'])}", f"mt:{t['id']}")] for t in tasks]
    rows.append([(B("btn:back"), "act:profile")])
    await render(bot, chat_id, "📁 Мои задания:" if tasks else "У вас пока нет заданий.", inline(rows), edit_id=edit_id)


@router.callback_query(F.data.startswith("mt:"))
@safe
async def cb_my_task(cb: CallbackQuery, bot: Bot, store: Store, cfg: Config):
    await cb.answer()
    task_id = int(cb.data.split(":")[1])
    d = await store.aread(task_detail, task_id)
    if d is None or (cb.from_user.id != d["owner_tg"] and cb.from_user.id not in cfg.admin_ids):
        raise DomainError("Задание не найдено.")
    rows = [[(B("btn:subs"), f"subs:{task_id}")]]
    if d["status"] == TASK_ACTIVE:
        rows.append([(B("btn:stop"), f"stop:{task_id}")])
    rows.append([(B("btn:back"), "act:my_tasks")])
    await render(bot, cb.message.chat.id,
                 f"📌 {d['title']}\nСтатус: {status_text(d['status'])}\n"
                 f"Выполнено: {d['slots_approved']} из {d['slots_total']}\nОжидают проверки: {d['pending']}\n"
                 f"Потрачено: {fmt(d['spent_kop'])}\nВ резерве: {fmt(d['reserved_left_kop'])}",
                 inline(rows), edit_id=cb.message.message_id)


@router.callback_query(F.data.startswith("stop:"))
@safe
async def cb_stop(cb: CallbackQuery, bot: Bot, store: Store, cfg: Config):
    await cb.answer()
    out = await store.awrite(cancel_task, int(cb.data.split(":")[1]), cb.from_user.id,
                             by_admin=cb.from_user.id in cfg.admin_ids)
    await render(bot, cb.message.chat.id, "⛔ Задание остановлено. Неиспользованный резерв возвращён.",
                 inline([home_row()]), edit_id=cb.message.message_id)
    await deliver(bot, store, out)


async def send_submission(bot: Bot, chat_id: int, sub: dict) -> None:
    caption = f"📥 Заявка #{sub['id']} от @{sub['username'] or sub['worker_tg']}"
    if sub["proof_text"]:
        caption += f"\n\n{sub['proof_text']}"
    markup = inline([[(B("btn:approve"), f"ok:{sub['id']}"), (B("btn:reject"), f"no:{sub['id']}")]])
    if not sub["proof_file_id"]:
        return await bot.send_message(chat_id, caption, reply_markup=markup)
    return await send_proof(bot, chat_id, sub["proof_type"], sub["proof_file_id"], caption, markup)


@router.callback_query(F.data.startswith("subs:"))
@safe
async def cb_subs(cb: CallbackQuery, bot: Bot, store: Store, cfg: Config):
    await cb.answer()
    task_id = int(cb.data.split(":")[1])
    d = await store.aread(task_detail, task_id)
    if d is None or (cb.from_user.id != d["owner_tg"] and cb.from_user.id not in cfg.admin_ids):
        raise DomainError("Нет доступа к заявкам этого задания.")
    subs = await store.aread(pending_submissions, task_id)
    if not subs:
        return await render(bot, cb.message.chat.id, "Новых заявок нет.",
                            inline([[(B("btn:back"), f"mt:{task_id}")]]), edit_id=cb.message.message_id)
    for s in subs[:20]:
        await send_submission(bot, cb.message.chat.id, dict(s))


async def _review_access(cb: CallbackQuery, cfg: Config, store: Store, sub_id: int):
    info = await store.aread(submission_info, sub_id)
    if info is None:
        raise DomainError("Заявка не найдена.")
    if cb.from_user.id != info["owner_tg"] and cb.from_user.id not in cfg.admin_ids:
        raise DomainError("Нет доступа к этой заявке.")
    return info


async def _mark_reviewed(cb: CallbackQuery, note: str) -> None:
    try:
        if cb.message.photo or cb.message.document or cb.message.video:
            await cb.message.edit_caption(caption=f"{cb.message.caption or ''}\n\n{note}", reply_markup=None)
        else:
            await cb.message.edit_text(f"{cb.message.text or ''}\n\n{note}", reply_markup=None)
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("ok:"))
@safe
async def cb_approve(cb: CallbackQuery, bot: Bot, store: Store, cfg: Config):
    sub_id = int(cb.data.split(":")[1])
    await _review_access(cb, cfg, store, sub_id)
    out = await store.awrite(approve_submission, sub_id, cb.from_user.id)
    await cb.answer("Подтверждено")
    await _mark_reviewed(cb, "✅ Подтверждено, выплата в удержании")
    await deliver(bot, store, out)


@router.callback_query(F.data.startswith("no:"))
@safe
async def cb_reject_ask(cb: CallbackQuery, bot: Bot, store: Store, cfg: Config, state: FSMContext):
    await cb.answer()
    sub_id = int(cb.data.split(":")[1])
    await _review_access(cb, cfg, store, sub_id)
    await state.set_state(Admin.reject_reason)
    await state.update_data(kind="sub", id=sub_id)
    await bot.send_message(cb.message.chat.id, "Причина отказа одним сообщением (её увидит исполнитель):")


@router.message(Admin.reject_reason)
@safe
async def on_reject_reason(message: Message, bot: Bot, store: Store, state: FSMContext):
    data = await state.get_data()
    reason, uid = message.text or "", message.from_user.id
    if data["kind"] == "sub":
        out = await store.awrite(reject_submission, data["id"], uid, reason)
    elif data["kind"] == "dep":
        out = await store.awrite(reject_deposit, data["id"], uid, reason)
    else:
        out = await store.awrite(reject_withdrawal, data["id"], uid, reason)
    await state.clear()
    await message.answer("Отказ отправлен.")
    await deliver(bot, store, out)


# ============================ УВЕДОМЛЕНИЯ АДМИНАМ (ЧЕКИ) ============================

async def notify_admins_deposit(bot, store, cfg, dep_id):
    for admin in cfg.admin_ids:
        try:
            await notify_admins_deposit_one(bot, admin, store, dep_id)
        except Exception:
            log.exception("cannot notify admin %s", admin)


async def notify_admins_withdrawal(bot, store, cfg, wd_id):
    for admin in cfg.admin_ids:
        try:
            await notify_admins_withdrawal_one(bot, admin, store, wd_id)
        except Exception:
            log.exception("cannot notify admin %s", admin)


async def notify_admins_deposit_one(bot, chat_id, store, dep_id):
    dep = await store.aread(deposit_info, dep_id)
    caption = (f"💳 Пополнение #{dep_id}\nПользователь: ID {dep['tg_id']}\n"
               f"Способ: рубли\nСумма: {fmt(dep['amount_kop'])}")
    if dep["proof_text"]:
        caption += f"\n\n{dep['proof_text']}"
    markup = inline([[(B("btn:dep_ok"), f"dep_ok:{dep_id}"), (B("btn:dep_no"), f"dep_no:{dep_id}")]])
    if dep["proof_file_id"]:
        await send_proof(bot, chat_id, dep["proof_kind"], dep["proof_file_id"], caption, markup)
    else:
        await bot.send_message(chat_id, caption, reply_markup=markup)


async def notify_admins_withdrawal_one(bot, chat_id, store, wd_id):
    w = await store.aread(withdrawal_info, wd_id)
    text = (f"💸 Вывод #{wd_id}\nПользователь: ID {w['tg_id']}\nСумма: {fmt(w['amount_kop'])}\n"
            f"Комиссия: {fmt(w['fee_kop'])}\nСпособ: {w['method']}\nРеквизиты: {w['details']}")
    await bot.send_message(chat_id, text, reply_markup=inline(
        [[(B("btn:wd_ok"), f"wd_ok:{wd_id}"), (B("btn:wd_no"), f"wd_no:{wd_id}")]]))


@router.callback_query(F.data.startswith("dep_ok:"))
@safe
async def cb_dep_ok(cb: CallbackQuery, bot: Bot, store: Store, cfg: Config):
    if cb.from_user.id not in cfg.admin_ids:
        raise DomainError("Нет доступа.")
    await cb.answer()
    out = await store.awrite(confirm_deposit, int(cb.data.split(":")[1]), cb.from_user.id)
    await _mark_reviewed(cb, "✅ Подтверждено")
    await deliver(bot, store, out)


@router.callback_query(F.data.startswith("dep_no:"))
@safe
async def cb_dep_no(cb: CallbackQuery, bot: Bot, cfg: Config, state: FSMContext):
    if cb.from_user.id not in cfg.admin_ids:
        raise DomainError("Нет доступа.")
    await cb.answer()
    await state.set_state(Admin.reject_reason)
    await state.update_data(kind="dep", id=int(cb.data.split(":")[1]))
    await bot.send_message(cb.message.chat.id, "Причина отказа одним сообщением:")


@router.callback_query(F.data.startswith("wd_ok:"))
@safe
async def cb_wd_ok(cb: CallbackQuery, bot: Bot, store: Store, cfg: Config):
    if cb.from_user.id not in cfg.admin_ids:
        raise DomainError("Нет доступа.")
    await cb.answer()
    out = await store.awrite(pay_withdrawal, int(cb.data.split(":")[1]), cb.from_user.id)
    await _mark_reviewed(cb, "✅ Выплачено")
    await deliver(bot, store, out)


@router.callback_query(F.data.startswith("wd_no:"))
@safe
async def cb_wd_no(cb: CallbackQuery, bot: Bot, cfg: Config, state: FSMContext):
    if cb.from_user.id not in cfg.admin_ids:
        raise DomainError("Нет доступа.")
    await cb.answer()
    await state.set_state(Admin.reject_reason)
    await state.update_data(kind="wd", id=int(cb.data.split(":")[1]))
    await bot.send_message(cb.message.chat.id, "Причина отказа одним сообщением:")


# ============================ АДМИН-ПАНЕЛЬ ============================

ADMIN_HEADS = {"adm", "rv", "emp", "emo", "mlay", "ico", "icr", "ug", "tg", "ub", "ut", "ur", "ue", "um",
               "mb", "mbl", "mba", "mbv", "mbu", "mbd", "mbx",
               "set", "usr_block", "usr_unblock", "usr_adj", "usr_hist", "cat_t", "cat_add", "tk", "astop",
               "hv", "hc"}


def label_of(conn, kind: str, key: str) -> str:
    if kind == "m":
        row = button_by_key(conn, key)
        if row is None:
            raise DomainError("Кнопка не найдена.")
        return row["label"]
    return B(key)


def rename_menu(conn, key: str, text: str) -> None:
    old = label_of(conn, "m", key)
    set_menu_label(conn, key, text)
    move_icon(conn, old, _check_label(text))


def rename_ui(conn, key: str, text: str) -> None:
    row = conn.execute("SELECT text FROM messages WHERE key = ?", (key,)).fetchone()
    old = row["text"] if row and row["text"] else UI_DEFAULTS[key]
    save_ui(conn, key, text, [])
    move_icon(conn, old, text)


def stats_text(s: dict) -> str:
    return (
        "📊 Статистика\n\n"
        f"Пользователей: {s['users_total']} (новых за сутки: {s['users_new_24h']}, "
        f"активных за 7 дней: {s['users_active_7d']})\n"
        f"Заданий: {s['tasks_total']} (активных: {s['tasks_active']}, завершённых: {s['tasks_completed']})\n"
        f"Оборот выплат: {fmt(s['turnover_kop'])}\nПополнения: {fmt(s['deposits_kop'])}\n"
        f"Выводы: {fmt(s['withdrawals_kop'])}\nДоход платформы: {fmt(s['platform_income_kop'])}\n\n"
        f"Ожидают: пополнений {s['pending_deposits']}, выводов {s['pending_withdrawals']}, "
        f"выполнений {s['pending_submissions']}, удержаний {s['held_payouts']}")


async def show_admin(bot, chat_id, cfg, edit_id=None, store=None):
    await render(bot, chat_id, fill("admin_panel_title"), inline([
        [(B("btn:adm_stats"), "adm:stats"), (B("btn:adm_addtask"), "adm:addtask")],
        [(B("btn:adm_deps"), "adm:deps"), (B("btn:adm_wds"), "adm:wds")],
        [(B("btn:adm_holds"), "adm:holds"), (B("btn:adm_tasks"), "adm:tasks"), (B("btn:adm_active"), "adm:active")],
        [(B("btn:adm_review"), "adm:review")],
        [(B("btn:adm_cats"), "adm:cats"), (B("btn:adm_users"), "adm:users")],
        [(B("btn:adm_settings"), "adm:settings"), (B("btn:adm_sub"), "adm:sub")],
        [(B("btn:adm_design"), "adm:design"), (B("btn:adm_broadcast"), "adm:broadcast")],
        [(B("btn:adm_menu"), "adm:menu"), (B("btn:adm_buttons"), "adm:buttons")],
        [(B("btn:adm_backup"), "adm:backup")],
        home_row()]), edit_id=edit_id)


def _back_admin():
    return [[(B("btn:admin_back"), "act:admin")]]


def ui_group_buttons(gi: int) -> list:
    return [(k, v) for k, v in UI_BUTTONS.items() if v[0] == gi]


def ui_group_texts(gi: int) -> list:
    return [(k, v) for k, v in UI_TEXTS.items() if v[0] == gi]


async def show_design(bot, chat, edit):
    await render(bot, chat, "🎨 Дизайн. Всё, что видит пользователь, меняется здесь.", inline([
        [(B("btn:adm_buttons"), "adm:buttons")],
        [(B("btn:adm_texts"), "adm:texts")],
        [(B("btn:adm_menu"), "adm:menu")],
        [(B("btn:adm_addbtn"), "adm:addbtn")],
        [(B("btn:back"), "act:admin")]]), edit_id=edit)


async def show_ui_button(bot, chat, store, key, edit):
    if key not in UI_BUTTONS:
        raise DomainError("Кнопка не найдена.")
    gi = UI_BUTTONS[key][0]
    text = f"🔘 Кнопка: {key}\n\nСейчас: {B(key)}\nПо умолчанию: {UI_DEFAULTS[key]}"
    await render(bot, chat, text, inline([
        [(B("btn:adm_edit"), f"ue:b:{key}")],
        [(B("btn:adm_reset"), f"ur:b:{key}")],
        [(B("btn:premium_icon"), f"ico:b:{key}"), (B("btn:no_icon"), f"icr:b:{key}")],
        [(B("btn:back"), f"ug:{gi}")]]), edit_id=edit)


async def show_ui_text(bot, chat, key, edit):
    if key not in UI_TEXTS:
        raise DomainError("Текст не найден.")
    gi = UI_TEXTS[key][0]
    variables = sorted(set(re.findall(r"\{(\w+)\}", UI_DEFAULTS[key])))
    hint = ("\n\nПеременные, которые подставит бот: " + ", ".join("{" + v + "}" for v in variables)
            if variables else "")
    media_note = "\n\nМедиа: прикреплено (" + MEDIA_CACHE[key][0] + ")" if key in MEDIA_CACHE else "\n\nМедиа: нет"
    head = f"✉️ {UI_TEXTS[key][1]}\n\n"
    body = fill(key)
    shift = len(head.encode("utf-16-le")) // 2
    full = EText(head + body + hint + media_note)
    full.ents = [e.model_copy(update={"offset": e.offset + shift}) for e in body.ents]
    full.media = body.media
    rows = [[(B("btn:adm_edit"), f"ue:t:{key}")]]
    if key in MEDIA_CACHE:
        rows.append([(B("btn:adm_media_del"), f"um:{key}")])
    rows.append([(B("btn:adm_reset"), f"ur:t:{key}")])
    rows.append([(B("btn:back"), f"tg:{gi}")])
    await render(bot, chat, full, inline(rows), edit_id=edit)


async def show_menu_editor(bot, chat, store, edit):
    rows = await store.aread(menu_rows_db)
    buttons = [[(f"{B('btn:visible_mark') if r['visible'] else B('btn:hidden_mark')} {r['label']}", f"mb:{r['key']}")]
               for r in rows]
    layout = await store.aread(layout_text)
    await render(bot, chat, "🏠 Главное меню. Нажмите кнопку, чтобы её изменить.\n\nСейчас расположение:\n" + layout,
                 inline(buttons + [[(B("btn:menu_layout"), "mlay")],
                                   [(B("btn:adm_addbtn"), "adm:addbtn")],
                                   [(B("btn:back"), "adm:design")]]), edit_id=edit)


EMOJIS = ["🔥", "⭐", "✅", "❌", "💰", "💸", "🎯", "📌", "📢", "🔗", "🤖", "📝", "📁", "👤", "🏠", "➕",
          "🗂", "🔎", "💳", "🎁", "🚀", "🥇", "💎", "📊", "⚡", "🔔", "✨", "🙌", "👍", "👀"]


async def show_emoji_picker(bot, chat, kind, key, edit):
    rows = [[(EMOJIS[i + j], f"emo:{kind}:{key}:{i + j}") for j in range(8) if i + j < len(EMOJIS)]
            for i in range(0, len(EMOJIS), 8)]
    back = f"mb:{key}" if kind == "m" else f"ub:{key}"
    await render(bot, chat, "😀 Выберите эмодзи — он добавится в конец текста кнопки.",
                 inline(rows + [[(B("btn:back"), back)]]), edit_id=edit)


async def show_menu_button(bot, chat, store, key, edit):
    b = await store.aread(button_by_key, key)
    if b is None:
        raise DomainError("Кнопка не найдена.")
    text = f"Кнопка: {b['label']}\nДействие: {b['action']}\nВидима: {'да' if b['visible'] else 'нет'}"
    await render(bot, chat, text, inline([
        [(B("btn:adm_label"), f"mbl:{key}"), (B("btn:adm_action"), f"mba:{key}")],
        [(B("btn:adm_show"), f"mbv:{key}")],
        [(B("btn:premium_icon"), f"ico:m:{key}"), (B("btn:no_icon"), f"icr:m:{key}")],
        [(B("btn:adm_up"), f"mbu:{key}"), (B("btn:adm_down"), f"mbd:{key}"), (B("btn:adm_delete"), f"mbx:{key}")],
        [(B("btn:back"), "adm:menu")]]), edit_id=edit)


async def show_settings(bot, chat, store, edit):
    rows = [[(k, f"set:{k}")] for k in SETTING_TYPES if k != SUB_KEY]
    await render(bot, chat, "⚙️ Настройки. Выберите параметр:", inline(rows + _back_admin()), edit_id=edit)


async def show_setting_prompt(bot, chat, store, state, key, edit=None):
    (current,) = await settings_snapshot(store, key)
    hints = {"rub": "в рублях, например 2.5", "int": "целое число", "bool": "да или нет",
             "choice": "percent или fixed", "text": "текст", "json": "JSON"}
    await state.set_state(Admin.setting_value)
    await state.update_data(key=key)
    await render(bot, chat,
                 f"{key}\nСейчас: {json.dumps(current, ensure_ascii=False)}\n"
                 f"Новое значение ({hints[SETTING_TYPES[key]]}):",
                 inline([[(B("btn:back"), "adm:settings")]]), edit_id=edit)


async def show_user_card(bot, chat, store, tg_id: int, edit=None):
    s = await store.aread(user_summary, tg_id)
    if s is None:
        raise DomainError("Пользователь не найден.")
    blk = ((B("btn:usr_block"), f"usr_block:{tg_id}") if not s["is_blocked"]
           else (B("btn:usr_unblock"), f"usr_unblock:{tg_id}"))
    text = (f"👤 @{s['username'] or '—'} · ID {s['tg_id']}\nДоступно: {fmt(s['available'])}\n"
            f"В резерве: {fmt(s['reserved'])}\nЗаработано: {fmt(s['earned'])}\nДолг: {fmt(s['debt'])}\n"
            f"Заблокирован: {'да' if s['is_blocked'] else 'нет'}")
    await render(bot, chat, text, inline([
        [blk], [(B("btn:usr_adj"), f"usr_adj:{tg_id}")], [(B("btn:usr_hist"), f"usr_hist:{tg_id}")],
        [(B("btn:admin_back"), "act:admin")]]), edit_id=edit)


@router.callback_query(F.data.func(lambda d: bool(d) and d.split(":", 1)[0] in ADMIN_HEADS))
@safe
async def cb_admin(cb: CallbackQuery, bot: Bot, store: Store, cfg: Config, state: FSMContext):
    if cb.from_user.id not in cfg.admin_ids:
        return await cb.answer("Нет доступа", show_alert=True)
    await cb.answer()
    head, _, arg = cb.data.partition(":")
    chat, edit = cb.message.chat.id, cb.message.message_id

    if head == "adm":
        return await admin_section(arg, bot, store, cfg, state, chat, edit)

    if head == "ug":
        if arg == "menu":
            return await show_menu_editor(bot, chat, store, edit)
        rows = [[(f"{B(k)}  ·  {v[1]}", f"ub:{k}")] for k, v in ui_group_buttons(int(arg))]
        return await render(bot, chat, f"🔘 {BUTTON_GROUPS[int(arg)]}. Выберите кнопку:",
                            inline(rows + [[(B("btn:back"), "adm:buttons")]]), edit_id=edit)
    if head == "tg":
        rows = [[(v[1], f"ut:{k}")] for k, v in ui_group_texts(int(arg))]
        return await render(bot, chat, f"✉️ {TEXT_GROUPS[int(arg)]}. Выберите текст:",
                            inline(rows + [[(B("btn:back"), "adm:texts")]]), edit_id=edit)
    if head == "ub":
        return await show_ui_button(bot, chat, store, arg, edit)
    if head == "ut":
        return await show_ui_text(bot, chat, arg, edit)
    if head == "ue":
        kind, _, key = arg.partition(":")
        await state.set_state(Admin.ui_value)
        await state.update_data(kind=kind, key=key)
        if kind == "b":
            prompt = f"Новый текст кнопки (сейчас: {B(key)}). До 40 символов, можно эмодзи:"
        else:
            prompt = ("Пришлите новый текст или медиа (фото, видео, GIF, аудио, файл) с подписью.\n"
                      "Подпись к медиа — до 1024 символов. Если медиа не прислать, оно сохранится прежнее.\n"
                      "Форматирование и Premium-эмодзи сохранятся.")
        return await render(bot, chat, prompt, inline([[(B("btn:back"), f"ut:{key}" if kind == "t" else f"ub:{key}")]]),
                            edit_id=edit)
    if head == "um":
        await store.awrite(set_ui_media, arg, None, None)
        return await show_ui_text(bot, chat, arg, edit)
    if head == "ur":
        kind, _, key = arg.partition(":")
        await store.awrite(reset_ui, key)
        if kind == "b":
            return await show_ui_button(bot, chat, store, key, edit)
        return await show_ui_text(bot, chat, key, edit)

    if head == "mlay":
        await state.set_state(Admin.menu_layout)
        current = await store.aread(layout_text)
        return await render(bot, chat,
                            "📐 Расположение кнопок. Пришлите раскладку: каждая строка — один ряд, "
                            "кнопки в ряду через «|». Названия должны совпадать с кнопками.\n\n"
                            f"Сейчас:\n{current}\n\nПример:\nКаталог | Создать\nБаланс\nПрофиль | Вывести",
                            inline([[(B("btn:back"), "adm:menu")]]), edit_id=edit)
    if head == "ico":
        kind, _, key = arg.partition(":")
        await state.set_state(Admin.icon_wait)
        await state.update_data(kind=kind, key=key)
        back = f"mb:{key}" if kind == "m" else f"ub:{key}"
        return await render(bot, chat, "🎨 Отправьте сообщение, в котором есть один Premium-эмодзи. "
                                       "Бот запомнит его как иконку кнопки.",
                            inline([[(B("btn:back"), back)]]), edit_id=edit)
    if head == "icr":
        kind, _, key = arg.partition(":")
        label = await store.aread(label_of, kind, key)
        await store.awrite(clear_icon, label)
        if kind == "m":
            return await show_menu_button(bot, chat, store, key, edit)
        return await show_ui_button(bot, chat, store, key, edit)
    if head == "emp":
        kind, _, key = arg.partition(":")
        return await show_emoji_picker(bot, chat, kind, key, edit)
    if head == "emo":
        kind, rest = arg.split(":", 1)
        key, idx = rest.rsplit(":", 1)
        emoji = EMOJIS[int(idx)]
        if kind == "m":
            b = await store.aread(button_by_key, key)
            if b is None:
                raise DomainError("Кнопка не найдена.")
            await store.awrite(set_menu_label, key, (b["label"] + emoji)[:40])
            return await show_menu_button(bot, chat, store, key, edit)
        await store.awrite(lambda c: save_ui(c, key, (B(key) + emoji)[:40], []))
        return await show_ui_button(bot, chat, store, key, edit)
    if head == "mb":
        return await show_menu_button(bot, chat, store, arg, edit)
    if head == "mbl":
        await state.set_state(Admin.menu_label)
        await state.update_data(key=arg)
        return await render(bot, chat, "Новый текст кнопки (до 40 символов):",
                            inline([[(B("btn:back"), f"mb:{arg}")]]), edit_id=edit)
    if head == "mba":
        await state.set_state(Admin.menu_action)
        await state.update_data(key=arg)
        return await render(bot, chat,
                            "Действие: catalog, create, balance, profile, withdraw, my_tasks, done, deposit, "
                            "support или message:<ключ текста>.", inline([[(B("btn:back"), f"mb:{arg}")]]),
                            edit_id=edit)
    if head == "mbv":
        await store.awrite(toggle_menu_visible, arg)
        return await show_menu_button(bot, chat, store, arg, edit)
    if head in ("mbu", "mbd"):
        await store.awrite(move_menu, arg, -1 if head == "mbu" else 1)
        return await show_menu_editor(bot, chat, store, edit)
    if head == "mbx":
        await store.awrite(delete_menu_button, arg)
        return await show_menu_editor(bot, chat, store, edit)

    if head == "set":
        return await show_setting_prompt(bot, chat, store, state, arg, edit)
    if head == "usr_block" or head == "usr_unblock":
        await store.awrite(set_blocked, int(arg), head == "usr_block", cb.from_user.id)
        return await show_user_card(bot, chat, store, int(arg), edit)
    if head == "usr_adj":
        await state.set_state(Admin.adjust_amount)
        await state.update_data(target=int(arg))
        return await render(bot, chat, "Сумма со знаком, в рублях: например +100 или -50.5",
                            inline([[(B("btn:back"), "act:admin")]]), edit_id=edit)
    if head == "usr_hist":
        hist = await store.aread(user_history, int(arg), 15)
        lines = [f"{h['created_at'][:16]} · {KIND_TITLES.get(h['kind'], h['kind'])}: "
                 f"{fmt(h['available_delta'] or h['reserved_delta'])}" for h in hist]
        return await render(bot, chat, "📜 История\n\n" + ("\n".join(lines) or "Операций нет."),
                            inline(_back_admin()), edit_id=edit)
    if head == "cat_t":
        await store.awrite(toggle_category, int(arg))
        return await show_cats(bot, chat, store, edit)
    if head == "cat_add":
        await state.set_state(Admin.category_name)
        return await render(bot, chat, "Название новой категории:", inline([home_row()]), edit_id=edit)
    if head == "rv":
        row = await store.aread(submission_proof, int(arg))
        if row is None:
            raise DomainError("Заявка не найдена.")
        return await send_submission(bot, chat, dict(row))
    if head == "tk":
        d = await store.aread(task_detail, int(arg))
        if d is None:
            raise DomainError("Задание не найдено.")
        spec = await store.aread(task_spec, int(arg))
        kind_line = f"\nКатегория: {KINDS.get(spec['kind'], '—')}" if spec else ""
        await render(bot, chat, f"📌 #{d['id']} {d['title']}{kind_line}\nСтатус: {status_text(d['status'])}\n"
                                f"Выполнено: {d['slots_approved']} из {d['slots_total']}, ожидают: {d['pending']}",
                     inline([[(B("btn:subs"), f"subs:{d['id']}")], [(B("btn:close"), f"astop:{d['id']}")],
                             [(B("btn:back"), "adm:tasks")]]), edit_id=edit)
        return
    if head == "astop":
        out = await store.awrite(cancel_task, int(arg), cb.from_user.id, by_admin=True,
                                 reason="задание закрыто администратором.")
        await render(bot, chat, "⛔ Задание закрыто, резерв возвращён заказчику.", inline(_back_admin()), edit_id=edit)
        return await deliver(bot, store, out)
    if head == "hv":
        p = await store.aread(hold_info, int(arg))
        if p is None:
            raise DomainError("Выплата не найдена.")
        rows = [[(B("btn:hold_cancel"), f"hc:{arg}")]] if p["status"] == "held" else []
        await render(bot, chat, f"⏳ Удержание #{arg}\nЗадание: {p['title']}\nИсполнитель: ID {p['worker_tg']}\n"
                                f"Сумма: {fmt(p['amount_kop'])}\nСтатус: {p['status']}\n"
                                f"Выплата: {p['release_at']} (UTC)",
                     inline(rows + [[(B("btn:back"), "adm:holds")]]), edit_id=edit)
        return
    if head == "hc":
        out = await store.awrite(cancel_approval, int(arg), cb.from_user.id)
        await render(bot, chat, "↩️ Одобрение отменено. Средства возвращены заказчику.",
                     inline([[(B("btn:admin_back"), "act:admin")]]), edit_id=edit)
        return await deliver(bot, store, out)


async def show_cats(bot, chat, store, edit):
    cats = await store.aread(list_categories, False)
    rows = [[(f"{B('btn:done_mark') if c['is_active'] else B('btn:off_mark')} {c['name']}", f"cat_t:{c['id']}")]
            for c in cats]
    rows.append([(B("btn:add_cat"), "cat_add")])
    await render(bot, chat, "🗂 Категории (нажмите, чтобы включить или выключить):",
                 inline(rows + _back_admin()), edit_id=edit)


async def admin_section(section, bot, store, cfg, state, chat, edit):
    if section == "stats":
        return await render(bot, chat, stats_text(await store.aread(stats)), inline(_back_admin()), edit_id=edit)
    if section == "addtask":
        return await start_create(bot, chat, store, state, free=True, edit_id=edit)
    if section == "deps":
        deps = await store.aread(pending_deposits)
        if not deps:
            return await render(bot, chat, T("admin_no_deps"), inline(_back_admin()), edit_id=edit)
        for d in deps:
            await notify_admins_deposit_one(bot, chat, store, d["id"])
        return
    if section == "wds":
        wds = await store.aread(pending_withdrawals)
        if not wds:
            return await render(bot, chat, T("admin_no_wds"), inline(_back_admin()), edit_id=edit)
        for w in wds:
            await notify_admins_withdrawal_one(bot, chat, store, w["id"])
        return
    if section == "holds":
        rows = await store.aread(pending_holds)
        if not rows:
            return await render(bot, chat, T("admin_no_holds"), inline(_back_admin()), edit_id=edit)
        buttons = [[(f"#{r['id']} · {r['title'][:24]} · {fmt(r['amount_kop'])}", f"hv:{r['id']}")] for r in rows]
        return await render(bot, chat, "⏳ Выплаты в удержании. До начисления одобрение можно отменить. Время — UTC.",
                            inline(buttons + _back_admin()), edit_id=edit)
    if section == "tasks":
        rows = await store.aread(pending_review_list)
        if not rows:
            return await render(bot, chat, "🧾 На проверке заявок нет.", inline(_back_admin()), edit_id=edit)
        buttons = [[(f"#{r['id']} · {r['title'][:24]} · @{r['username'] or r['worker_tg']}", f"rv:{r['id']}")]
                   for r in rows[:30]]
        return await render(bot, chat, "🧾 Выполнения на проверке. Выберите, чтобы проверить. "
                                       "Непроверенное в срок из настроек одобряется автоматически.",
                            inline(buttons + _back_admin()), edit_id=edit)
    if section == "review":
        rows = await store.aread(review_queue)
        if not rows:
            return await render(bot, chat, "📋 Заданий на проверке нет.",
                                inline(_back_admin()), edit_id=edit)
        await render(bot, chat,
                     f"📋 Выполнений на проверке: {len(rows)}. "
                     "Ниже карточки: можно подтвердить или отказать.",
                     inline(_back_admin()), edit_id=edit)
        for r in rows[:20]:
            await send_review_card(bot, chat, dict(r))
        return
    if section == "active":
        tasks = await store.aread(active_tasks)
        rows = [[(f"#{t['id']} {t['title'][:30]}", f"tk:{t['id']}")] for t in tasks]
        return await render(bot, chat, "📋 Активные задания:" if rows else "📋 Активных заданий нет.",
                            inline(rows + _back_admin()), edit_id=edit)
    if section == "cats":
        return await show_cats(bot, chat, store, edit)
    if section == "users":
        await state.set_state(Admin.search)
        return await render(bot, chat, T("admin_search_prompt"), inline(_back_admin()), edit_id=edit)
    if section == "settings":
        return await show_settings(bot, chat, store, edit)
    if section == "sub":
        (channel,) = await settings_snapshot(store, SUB_KEY)
        await state.set_state(Admin.setting_value)
        await state.update_data(key=SUB_KEY)
        return await render(bot, chat,
                            f"📢 Обязательная подписка. Сейчас: {channel or 'выключена'}\n\n"
                            "Введите @username канала. Бот должен быть администратором канала. "
                            "Отправьте «-», чтобы выключить.", inline(_back_admin()), edit_id=edit)
    if section == "design":
        return await show_design(bot, chat, edit)
    if section == "buttons":
        rows = [[(name, f"ug:{i}")] for i, name in enumerate(BUTTON_GROUPS)]
        return await render(bot, chat, "🔘 Кнопки. Выберите категорию:",
                            inline(rows + [[(B("btn:back"), "adm:design")]]), edit_id=edit)
    if section == "texts":
        rows = [[(name, f"tg:{i}")] for i, name in enumerate(TEXT_GROUPS)]
        return await render(bot, chat, "✉️ Тексты. Выберите категорию. Здесь же можно прикрепить медиа к экрану.",
                            inline(rows + [[(B("btn:back"), "adm:design")]]), edit_id=edit)
    if section == "menu":
        return await show_menu_editor(bot, chat, store, edit)
    if section == "addbtn":
        await state.set_state(Admin.new_btn_label)
        return await render(bot, chat, "Текст новой кнопки главного меню (до 40 символов):",
                            inline(_back_admin()), edit_id=edit)
    if section == "broadcast":
        await state.set_state(Admin.broadcast_content)
        return await render(bot, chat, T("admin_broadcast_prompt"), inline(_back_admin()), edit_id=edit)
    if section == "backup":
        path = await asyncio.to_thread(auto_backup, cfg.db_path, cfg.backup_dir)
        if path is None:
            return await render(bot, chat, "Файл базы не найден.", inline(_back_admin()), edit_id=edit)
        await bot.send_document(chat, FSInputFile(path), caption="💾 Резервная копия базы")
        return await render(bot, chat, "💾 Копия отправлена файлом. Она также сохранена в папке backups.",
                            inline(_back_admin()), edit_id=edit)


# ---------- ввод данных админом ----------

@router.message(Admin.search)
@safe
async def on_user_search(message: Message, bot: Bot, store: Store, state: FSMContext):
    await take_input(message)
    user = await store.aread(find_user, message.text or "")
    if user is None:
        raise DomainError("Пользователь не найден.")
    await state.clear()
    await show_user_card(bot, message.chat.id, store, user["tg_id"])


@router.message(Admin.adjust_amount)
@safe
async def on_adjust_amount(message: Message, bot: Bot, state: FSMContext):
    await take_input(message)
    raw = (message.text or "").strip()
    if not raw or raw[0] not in "+-":
        raise DomainError("Укажите знак + или -, например +100.")
    kop = parse_rub(raw[1:])
    await state.update_data(delta=kop if raw[0] == "+" else -kop)
    await state.set_state(Admin.adjust_reason)
    await render(bot, message.chat.id, "Причина изменения (минимум 3 символа):", inline([home_row()]))


@router.message(Admin.adjust_reason)
@safe
async def on_adjust_reason(message: Message, bot: Bot, store: Store, state: FSMContext):
    await take_input(message)
    data = await state.get_data()
    out = await store.awrite(admin_adjust, data["target"], data["delta"], message.text or "", message.from_user.id)
    await state.clear()
    await deliver(bot, store, out)
    await show_user_card(bot, message.chat.id, store, data["target"])


@router.message(Admin.setting_value)
@safe
async def on_setting_value(message: Message, bot: Bot, store: Store, state: FSMContext):
    await take_input(message)
    data = await state.get_data()
    key, raw = data["key"], (message.text or "").strip()
    kind = SETTING_TYPES[key]
    if key == SUB_KEY:
        value = "" if raw in ("-", "") else normalize_channel(raw)
    elif kind == "rub":
        value = parse_rub(raw)
    elif kind == "int":
        try:
            value = int(raw)
        except ValueError:
            raise DomainError("Введите целое число.")
        if key.endswith("percent") and not 0 <= value <= 100:
            raise DomainError("Процент: от 0 до 100.")
        if value < 0:
            raise DomainError("Значение не может быть отрицательным.")
        if key == "hold_minutes" and value > 60 * 24 * 14:
            raise DomainError("Удержание: не больше 14 дней.")
    elif kind == "bool":
        value = raw.lower() in ("да", "yes", "1", "true", "on")
    elif kind == "choice":
        if raw.lower() not in ("percent", "fixed"):
            raise DomainError("Допустимо: percent или fixed.")
        value = raw.lower()
    elif kind == "json":
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            raise DomainError("Некорректный JSON.")
        if key == "recheck_hours" and not (isinstance(value, list) and all(
                isinstance(h, int) and h > 0 for h in value)):
            raise DomainError("Нужен список целых часов, например [1, 24, 72].")
        if key == "withdraw_methods" and not (isinstance(value, list) and all(isinstance(x, str) for x in value)):
            raise DomainError("Нужен список строк.")
        if key == "withdraw_hints" and not (isinstance(value, dict) and all(
                isinstance(k, str) and isinstance(v, str) for k, v in value.items())):
            raise DomainError('Нужен объект вида {"Карта": "подсказка"}.')
    else:
        value = raw
    await store.awrite(lambda c: (set_setting(c, key, value), audit(c, message.from_user.id, "setting", key)))
    await state.clear()
    await render(bot, message.chat.id, f"✅ Сохранено: {key}", inline([[(B("btn:back"), "adm:settings")]]))


@router.message(Admin.ui_value)
@safe
async def on_ui_value(message: Message, bot: Bot, store: Store, state: FSMContext):
    await take_input(message)
    data = await state.get_data()
    key, kind = data["key"], data["kind"]
    if kind == "b":
        text = (message.text or "").strip()
        if not 1 <= len(text) <= 40:
            raise DomainError("Текст кнопки: от 1 до 40 символов.")
        await store.awrite(rename_ui, key, text)
        back = f"ub:{key}"
    else:
        content = extract_content(message)
        if content is None:
            raise DomainError("Пришлите текст или медиа.")
        media_kind, media_fid = content["media_kind"], content["media_file_id"]
        if not media_kind:
            # без нового медиа — оставляем прежнее
            media_kind, media_fid = await store.aread(get_ui_media, key)
        if media_kind and len(content["text"]) > 1024:
            raise DomainError("Подпись к медиа — не больше 1024 символов.")
        if not content["text"] and not media_kind:
            raise DomainError("Пришлите текст или медиа.")
        await store.awrite(lambda c: save_ui(c, key, content["text"], content["entities"],
                                             media_kind, media_fid))
        back = f"ut:{key}"
    await state.clear()
    await render(bot, message.chat.id, "✅ Сохранено.", inline([[(B("btn:back"), back)]]))


@router.message(Admin.menu_label)
@safe
async def on_menu_label(message: Message, bot: Bot, store: Store, state: FSMContext):
    await take_input(message)
    data = await state.get_data()
    await store.awrite(rename_menu, data["key"], message.text or "")
    await state.clear()
    await render(bot, message.chat.id, "✅ Текст кнопки сохранён.", inline([[(B("btn:back"), f"mb:{data['key']}")]]))


@router.message(Admin.menu_action)
@safe
async def on_menu_action(message: Message, bot: Bot, store: Store, state: FSMContext):
    await take_input(message)
    data = await state.get_data()
    await store.awrite(set_menu_action, data["key"], message.text or "")
    await state.clear()
    await render(bot, message.chat.id, "✅ Действие кнопки сохранено.", inline([[(B("btn:back"), f"mb:{data['key']}")]]))


@router.message(Admin.new_btn_label)
@safe
async def on_new_btn_label(message: Message, bot: Bot, state: FSMContext):
    await take_input(message)
    await state.update_data(label=message.text or "")
    await state.set_state(Admin.new_btn_action)
    await render(bot, message.chat.id, "Действие: catalog, create, balance, profile, withdraw, my_tasks, done, "
                                       "deposit, support или message:<ключ текста>.", inline([home_row()]))


@router.message(Admin.new_btn_action)
@safe
async def on_new_btn_action(message: Message, bot: Bot, store: Store, state: FSMContext):
    await take_input(message)
    data = await state.get_data()
    await store.awrite(add_menu_button, data["label"], message.text or "")
    await state.clear()
    await render(bot, message.chat.id, "✅ Кнопка добавлена.", inline([[(B("btn:back"), "adm:menu")]]))


@router.message(Admin.icon_wait)
@safe
async def on_icon_wait(message: Message, bot: Bot, store: Store, state: FSMContext):
    await take_input(message)
    data = await state.get_data()
    kind, key = data["kind"], data["key"]
    eid = next((e.custom_emoji_id for e in (message.entities or [])
                if e.type == "custom_emoji" and e.custom_emoji_id), None)
    if not eid:
        raise DomainError("В сообщении нет Premium-эмодзи. Отправьте сообщение с Premium-эмодзи.")
    label = await store.aread(label_of, kind, key)
    await store.awrite(set_icon, label, eid)
    await state.clear()
    back = f"mb:{key}" if kind == "m" else f"ub:{key}"
    await render(bot, message.chat.id, "✅ Premium-иконка сохранена для кнопки.", inline([[(B("btn:back"), back)]]))


@router.message(Admin.menu_layout)
@safe
async def on_menu_layout(message: Message, bot: Bot, store: Store, state: FSMContext):
    await take_input(message)
    plan = await store.aread(parse_layout, message.text or "")
    await store.awrite(save_layout, plan)
    await state.clear()
    await render(bot, message.chat.id, "✅ Расположение сохранено.", inline([[(B("btn:back"), "adm:menu")]]))


@router.message(Admin.category_name)
@safe
async def on_category_name(message: Message, bot: Bot, store: Store, state: FSMContext):
    await take_input(message)
    await store.awrite(add_category, message.text or "")
    await state.clear()
    await render(bot, message.chat.id, "✅ Категория добавлена.", inline([[(B("btn:back"), "adm:cats")]]))


# ---------- рассылка ----------

@router.message(Admin.broadcast_content)
@safe
async def on_broadcast_content(message: Message, bot: Bot, state: FSMContext):
    content = extract_content(message)
    if content is None:
        raise DomainError("Отправьте текст или медиа.")
    await state.update_data(content=content)
    await state.set_state(Admin.broadcast_buttons)
    await take_input(message)
    await render(bot, message.chat.id,
                 "Добавить кнопки-ссылки? Формат: «Текст - https://адрес», по одной в строке. Отправьте «-», чтобы пропустить.",
                 inline([home_row()]))


@router.message(Admin.broadcast_buttons)
@safe
async def on_broadcast_buttons(message: Message, bot: Bot, store: Store, state: FSMContext):
    await take_input(message)
    raw = (message.text or "").strip()
    rows = []
    if raw != "-":
        for line in raw.splitlines():
            if " - " not in line:
                raise DomainError("Формат строки: «Текст - https://адрес».")
            label, url = [p.strip() for p in line.split(" - ", 1)]
            if not url.startswith(("https://", "http://", "tg://")):
                raise DomainError("Ссылка должна начинаться с https://")
            rows.append([(label[:64], url)])
    data = await state.get_data()
    await state.update_data(markup_rows=rows)
    await state.set_state(Admin.broadcast_confirm)
    markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, url=u) for t, u in r] for r in rows]) \
        if rows else None
    await send_content(bot, message.chat.id, data["content"], markup)
    count = len(await store.aread(broadcast_targets))
    await render(bot, message.chat.id, f"Это предпросмотр. Отправить {count} пользователям?",
                 inline([[(B("btn:send"), "bc_go")], [(B("btn:cancel_send"), "bc_no")]]))


@router.callback_query(F.data == "bc_go", StateFilter(Admin.broadcast_confirm))
@safe
async def cb_broadcast_go(cb: CallbackQuery, bot: Bot, store: Store, cfg: Config, state: FSMContext):
    if cb.from_user.id not in cfg.admin_ids:
        raise DomainError("Нет доступа.")
    await cb.answer()
    data = await state.get_data()
    await state.clear()
    rows = data.get("markup_rows") or []
    markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, url=u) for t, u in r] for r in rows]) \
        if rows else None
    ok = failed = 0
    for tg in await store.aread(broadcast_targets):
        try:
            await send_content(bot, tg, data["content"], markup)
            ok += 1
        except TelegramForbiddenError:
            failed += 1
            await store.awrite(mark_bot_blocked, tg)
        except Exception:
            failed += 1
            log.exception("broadcast to %s failed", tg)
        await asyncio.sleep(0.05)
    await render(bot, cb.message.chat.id, f"📣 Рассылка завершена. Доставлено: {ok}. Не доставлено: {failed}.",
                 inline(_back_admin()), edit_id=cb.message.message_id)


@router.callback_query(F.data == "bc_no")
@safe
async def cb_broadcast_no(cb: CallbackQuery, bot: Bot, state: FSMContext):
    await cb.answer()
    await state.clear()
    await render(bot, cb.message.chat.id, "Рассылка отменена.", inline(_back_admin()), edit_id=cb.message.message_id)


# ============================ ПРОВЕРКА ВЫПОЛНЕНИЙ (АДМИНКА «ЗАДАНИЯ») ============================

def pending_review_list(conn) -> list:
    return conn.execute(
        """SELECT s.id, s.created_at, t.title, u.tg_id AS worker_tg, u.username
           FROM submissions s JOIN tasks t ON t.id = s.task_id JOIN users u ON u.id = s.worker_id
           WHERE s.status = 'pending' ORDER BY s.created_at, s.id""").fetchall()


def review_queue(conn) -> list:
    """Все выполнения, ожидающие проверки, с данными исполнителя и задания."""
    return conn.execute(
        """SELECT s.id, s.proof_type, s.proof_text, s.proof_file_id, s.created_at,
                  t.title, u.tg_id AS worker_tg, u.username, u.first_name
           FROM submissions s
           JOIN tasks t ON t.id = s.task_id
           JOIN users u ON u.id = s.worker_id
           WHERE s.status = 'pending' ORDER BY s.id""").fetchall()


def submission_proof(conn, sub_id: int):
    return conn.execute(
        """SELECT s.id, s.proof_type, s.proof_text, s.proof_file_id, u.tg_id AS worker_tg, u.username
           FROM submissions s JOIN users u ON u.id = s.worker_id WHERE s.id = ?""", (sub_id,)).fetchone()


def auto_due_submissions(conn, minutes: int) -> list:
    return [r["id"] for r in conn.execute(
        "SELECT id FROM submissions WHERE status = 'pending' AND created_at <= datetime('now', ?) ORDER BY id",
        (f"-{int(minutes)} minutes",))]


def auto_approve_submission(conn, sub_id: int) -> Outcome:
    out = approve_submission(conn, sub_id, 0)
    info = submission_info(conn, sub_id)
    audit(conn, 0, "auto_approve", f"sub={sub_id}")
    out.notify.append((info["owner_tg"],
                       f"⏱ Выполнение задания «{info['title']}» одобрено автоматически: время проверки истекло."))
    return out


def auto_reject_submission(conn, sub_id: int) -> Outcome:
    sub = conn.execute("SELECT status FROM submissions WHERE id = ?", (sub_id,)).fetchone()
    if sub is None or sub["status"] != "pending":
        return Outcome()
    audit(conn, 0, "auto_reject", f"sub={sub_id}")
    return reject_submission(conn, sub_id, 0, "время проверки истекло, заявка отклонена автоматически.")


async def send_review_card(bot: Bot, chat_id: int, r: dict):
    """Карточка выполнения для админа: имя исполнителя, задание, кнопки «Подтвердить» / «Отказать»."""
    if r["username"]:
        who = f"@{r['username']}"
    else:
        who = r["first_name"] or "без имени"
    caption = (f"📋 Выполнение #{r['id']}\n"
               f"Задание: {r['title']}\n"
               f"Исполнитель: {who} (ID {r['worker_tg']})\n"
               f"Отправлено: {r['created_at'][:16]} (UTC)")
    if r["proof_text"]:
        caption += f"\n\nТекст: {r['proof_text']}"
    markup = inline([[(B("btn:approve"), f"ok:{r['id']}"),
                      (B("btn:reject"), f"no:{r['id']}")]])
    if not r["proof_file_id"]:
        return await bot.send_message(chat_id, caption, reply_markup=markup)
    return await send_proof(bot, chat_id, r["proof_type"], r["proof_file_id"], caption, markup)


# ============================ ПЛАНИРОВЩИК ============================

async def process_sub_check(bot: Bot, store: Store, c: dict) -> None:
    status = await check_subscription(bot, c["target_chat_id"], c["worker_tg"])
    if status == "no_access":
        out = await store.awrite(disable_auto_for_task, c["task_id"])
        return await deliver(bot, store, out)
    out = await store.awrite(apply_sub_check, c["submission_id"], c["stage_hours"], status == "yes")
    await deliver(bot, store, out)


BACKUP_INTERVAL = 24 * 3600   # автокопия базы раз в сутки


async def scheduler(bot: Bot, store: Store, cfg: Config) -> None:
    """Каждые 30 секунд: выплаты, автоодобрение, проверки подписки. Раз в сутки — копия базы."""
    last_backup = time.time()
    while True:
        try:
            for pid in await store.aread(due_payouts):
                try:
                    out = await store.awrite(release_payout, pid)
                    await deliver(bot, store, out)
                except DomainError:
                    pass
                except Exception:
                    log.exception("release payout %s failed", pid)
        except Exception:
            log.exception("payout scheduler failed")
        try:
            minutes = int(await store.aread(lambda c: get_setting(c, "review_timeout_minutes")))
            for sid in await store.aread(auto_due_submissions, minutes):
                try:
                    try:
                        out = await store.awrite(auto_approve_submission, sid)
                    except DomainError:
                        out = await store.awrite(auto_reject_submission, sid)
                    await deliver(bot, store, out)
                except Exception:
                    log.exception("auto review of %s failed", sid)
        except Exception:
            log.exception("auto review scheduler failed")
        try:
            for c in await store.aread(due_sub_checks):
                try:
                    await process_sub_check(bot, store, dict(c))
                except Exception:
                    log.exception("sub check failed")
        except Exception:
            log.exception("sub check scheduler failed")
        if time.time() - last_backup >= BACKUP_INTERVAL:
            try:
                path = await asyncio.to_thread(auto_backup, cfg.db_path, cfg.backup_dir)
                log.info("Суточная копия базы: %s", path)
            except Exception:
                log.exception("daily backup failed")
            last_backup = time.time()
        await asyncio.sleep(30)


# ============================ ЗАПУСК ============================

async def main_async() -> None:
    # Копия базы при каждом запуске (если база уже есть)
    try:
        path = await asyncio.to_thread(auto_backup, cfg.db_path, cfg.backup_dir)
        if path:
            log.info("Копия базы при запуске: %s", path)
    except Exception:
        log.exception("startup backup failed")

    # Открытие базы: файл создаётся автоматически, если его нет
    store = Store(cfg.db_path)
    log.info("База данных: %s", os.path.abspath(cfg.db_path))
    store.write(seed)
    store.on_change = load_ui
    store.read(load_ui)

    bot = Bot(token=cfg.bot_token)
    me = await bot.get_me()
    BOT_INFO.update(id=me.id, username=me.username or "")
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    dp.workflow_data.update(store=store, cfg=cfg)
    task = asyncio.create_task(scheduler(bot, store, cfg))
    try:
        await dp.start_polling(bot)
    finally:
        task.cancel()
        store.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(main_async())