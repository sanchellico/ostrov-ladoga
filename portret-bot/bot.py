#!/usr/bin/env python3
"""Портрет (One2one) — парная игра: загадай человека → характеристика за 7 мин → оценка %.

Ведущий: /new → /who Имя
Гость: пишет текст
После таймера: текст гостя → ведущему, ведущий ставит % точности.
Всё в личке бота (супергруппа только для кнопки входа в сессию).
"""
from __future__ import annotations

import json
import os
import random
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG = BASE / "config.json"
DATA = BASE / "data"
DB = DATA / "rounds.db"

TG_UA = "PortretBot/1.0 (Telegram pair characteristic game)"
JOIN_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_CYR_TO_LAT = str.maketrans({
    "А": "A", "а": "A", "В": "B", "в": "B", "С": "C", "с": "C",
    "Е": "E", "е": "E", "Н": "H", "н": "H", "К": "K", "к": "K",
    "М": "M", "м": "M", "О": "O", "о": "O", "Р": "P", "р": "P",
    "Т": "T", "т": "T", "Х": "X", "х": "X", "У": "Y", "у": "Y",
})

_BOT_USERNAME: str | None = None


def load_config() -> dict:
    with CONFIG.open(encoding="utf-8") as f:
        return json.load(f)


def cfg() -> dict:
    c = load_config()
    token = (c.get("token") or os.environ.get("BOT_TOKEN") or "").strip()
    if not token:
        raise SystemExit("BOT token missing in config.json")
    return {
        "token": token,
        "proxy": (c.get("proxy") or "https://tg-proxy.sanchellico.workers.dev/bot").rstrip("/"),
        "task_sec": int(c.get("task_sec") or c.get("reveal_delay_sec") or 420),
        "discussion_group_id": c.get("discussion_group_id") or None,
        "bot_username": (c.get("bot_username") or "").strip().lstrip("@") or None,
        "bot_name": (c.get("bot_name") or "Портрет").strip(),
    }


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def normalize_join_code(raw: str) -> str:
    s = (raw or "").strip().translate(_CYR_TO_LAT)
    m = re.search(r"(?i)(?:^|[^\w])join[_/\s-]*([A-Z0-9]{3,8})\b", s)
    if m:
        return m.group(1).upper()
    return re.sub(r"[^A-Za-z0-9]", "", s).upper()


def tg_api(c: dict, method: str, payload: dict | None = None, http_get: bool = False) -> dict:
    base = c["proxy"].rstrip("/")
    url = f"{base}{c['token']}/{method}"
    headers = {"User-Agent": TG_UA, "Accept": "application/json"}
    if http_get:
        if payload:
            url += "?" + urllib.parse.urlencode(
                {k: (json.dumps(v) if isinstance(v, (list, dict)) else v) for k, v in payload.items()}
            )
        req = urllib.request.Request(url, headers=headers, method="GET")
    else:
        headers = {**headers, "Content-Type": "application/json"}
        req = urllib.request.Request(
            url, data=json.dumps(payload or {}).encode("utf-8"), headers=headers, method="POST"
        )
    with urllib.request.urlopen(req, timeout=90) as resp:
        return json.load(resp)


def send_text(
    c: dict,
    chat_id: int,
    text: str,
    parse_mode: str | None = None,
    reply_markup: dict | None = None,
) -> None:
    payload: dict = {
        "chat_id": int(chat_id),
        "text": (text or "")[:4000],
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup:
        payload["reply_markup"] = reply_markup
    tg_api(c, "sendMessage", payload)


def html_escape(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def bot_username(c: dict) -> str:
    global _BOT_USERNAME
    configured = (c.get("bot_username") or "").strip().lstrip("@")
    if configured:
        return configured
    if _BOT_USERNAME:
        return _BOT_USERNAME
    try:
        data = tg_api(c, "getMe", http_get=True)
        _BOT_USERNAME = ((data.get("result") or {}).get("username") or "").strip()
    except Exception as e:
        print(f"getMe failed: {e}", flush=True)
        _BOT_USERNAME = ""
    return _BOT_USERNAME or ""


def session_join_url(c: dict, join_code: str) -> str | None:
    uname = bot_username(c)
    code = (join_code or "").strip().upper()
    if not uname or not code:
        return None
    return f"https://t.me/{uname}?start=join_{code}"


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def make_join_code(conn: sqlite3.Connection) -> str:
    for _ in range(40):
        code = "".join(random.choice(JOIN_ALPHABET) for _ in range(4))
        if not conn.execute(
            "SELECT 1 FROM rounds WHERE join_code=? AND finished=0", (code,)
        ).fetchone():
            return code
    return "".join(random.choice(JOIN_ALPHABET) for _ in range(6))


def db() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rounds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            join_code TEXT,
            host_user_id INTEGER NOT NULL,
            host_chat_id INTEGER NOT NULL,
            host_username TEXT,
            guest_user_id INTEGER,
            guest_chat_id INTEGER,
            guest_username TEXT,
            person_name TEXT,
            description TEXT,
            rating INTEGER,
            created_at TEXT NOT NULL,
            task_deadline TEXT,
            finished INTEGER NOT NULL DEFAULT 0,
            topic_id INTEGER,
            discussion_chat_id INTEGER
        )
        """
    )
    for col, decl in [
        ("person_name", "TEXT"),
        ("description", "TEXT"),
        ("rating", "INTEGER"),
        ("task_deadline", "TEXT"),
        ("guest_user_id", "INTEGER"),
        ("guest_chat_id", "INTEGER"),
        ("guest_username", "TEXT"),
        ("topic_id", "INTEGER"),
        ("discussion_chat_id", "INTEGER"),
        ("finished", "INTEGER NOT NULL DEFAULT 0"),
    ]:
        _ensure_column(conn, "rounds", col, decl)
    conn.commit()
    return conn


def label(username: str | None, user_id: int) -> str:
    if username:
        return f"@{username}"
    return f"id{user_id}"


def active_round_for_user(conn: sqlite3.Connection, user_id: int) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT * FROM rounds
        WHERE finished=0 AND (host_user_id=? OR guest_user_id=?)
        ORDER BY id DESC LIMIT 1
        """,
        (user_id, user_id),
    ).fetchone()


def mins_left(deadline: str | None) -> int:
    if not deadline:
        return 0
    try:
        left = (parse_iso(deadline) - utcnow()).total_seconds()
        return max(0, int((left + 59) // 60))
    except Exception:
        return 0


def create_session_forum_topic(c: dict, conn: sqlite3.Connection, round_id: int, join_code: str) -> None:
    group_id = c.get("discussion_group_id")
    if not group_id:
        return
    join_url = session_join_url(c, join_code)
    try:
        res = tg_api(
            c,
            "createForumTopic",
            {"chat_id": int(group_id), "name": f"Пара {join_code}"[:128], "icon_color": 16766590},
        )
        topic_id = (res.get("result") or {}).get("message_thread_id")
        if not topic_id:
            return
        conn.execute(
            "UPDATE rounds SET topic_id=?, discussion_chat_id=? WHERE id=?",
            (int(topic_id), int(group_id), round_id),
        )
        conn.commit()
        if join_url:
            text = (
                f"👥 Парная сессия <b>{html_escape(join_code)}</b>\n\n"
                f"👉 <a href=\"{html_escape(join_url)}\">Войти вторым участником</a>\n"
                f"или /join_{html_escape(join_code)} в боте\n\n"
                "Тренировка идёт в личке с ботом — в топике только вход."
            )
            tg_api(
                c,
                "sendMessage",
                {
                    "chat_id": int(group_id),
                    "message_thread_id": int(topic_id),
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                    "reply_markup": {
                        "inline_keyboard": [[{"text": "🔮 Войти в пару", "url": join_url}]]
                    },
                },
            )
    except Exception as e:
        print(f"createForumTopic failed: {e}", flush=True)


def start_pair(c: dict, conn: sqlite3.Connection, chat_id: int, user_id: int, username: str | None) -> None:
    active = active_round_for_user(conn, user_id)
    if active:
        send_text(
            c,
            chat_id,
            f"Вы уже в сессии {active['join_code']}. /status или /leave",
        )
        return

    join_code = make_join_code(conn)
    now = utcnow()
    cur = conn.execute(
        """
        INSERT INTO rounds (
            join_code, host_user_id, host_chat_id, host_username,
            created_at, finished
        ) VALUES (?, ?, ?, ?, ?, 0)
        """,
        (join_code, user_id, chat_id, username, iso(now)),
    )
    round_id = int(cur.lastrowid)
    conn.commit()
    create_session_forum_topic(c, conn, round_id, join_code)

    join_url = session_join_url(c, join_code)
    mins = max(1, c["task_sec"] // 60)
    body = (
        "Вы ведущий.\n\n"
        "1) Дождитесь второго участника\n"
        "2) После команды <code>/who</code> назовите человека, которого загадали "
        "(можете не указывать имя)\n"
        f"3) После вашей команды второй участник пишет характеристику — {mins} мин\n"
        "4) Вам придёт текст — оцените точность описания числом 0–100\n\n"
        f"Код сессии: <b>{html_escape(join_code)}</b>\n"
        "Приглашение ушло в супергруппу — второй входит оттуда."
    )
    if not join_url:
        body += f"\nИли вручную: /join_{join_code}"
    send_text(c, chat_id, body, parse_mode="HTML")


def join_pair(
    c: dict,
    conn: sqlite3.Connection,
    chat_id: int,
    user_id: int,
    username: str | None,
    code: str,
) -> None:
    code = normalize_join_code(code)
    if not code:
        send_text(c, chat_id, "Формат: /join_AB12")
        return
    active = active_round_for_user(conn, user_id)
    if active:
        send_text(c, chat_id, f"Сначала выйдите: /leave (сейчас {active['join_code']})")
        return

    row = conn.execute(
        "SELECT * FROM rounds WHERE upper(join_code)=? AND finished=0", (code,)
    ).fetchone()
    if not row:
        send_text(c, chat_id, f"Сессия {code} не найдена или уже завершена.")
        return
    if int(row["host_user_id"]) == user_id:
        send_text(c, chat_id, "Вы уже ведущий этой сессии.")
        return
    if row["guest_user_id"] and int(row["guest_user_id"]) != user_id:
        send_text(c, chat_id, "В этой паре уже есть второй игрок.")
        return

    conn.execute(
        """
        UPDATE rounds SET guest_user_id=?, guest_chat_id=?, guest_username=?
        WHERE id=?
        """,
        (user_id, chat_id, username, row["id"]),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM rounds WHERE id=?", (row["id"],)).fetchone()

    send_text(
        c,
        chat_id,
        f"Вы второй участник в сессии {code}.\n"
        "Ждите, пока ведущий назовёт человека командой /who …\n"
        "Потом напишите характеристику — первое, что придёт в голову.",
    )
    try:
        send_text(
            c,
            int(row["host_chat_id"]),
            f"{label(username, user_id)} присоединился.\n"
            "Назовите человека: /who Имя (или «друг с работы»)",
        )
    except Exception as e:
        print(f"notify host join failed: {e}", flush=True)

    if row["person_name"]:
        start_task_timer(c, conn, row)


def set_who(
    c: dict,
    conn: sqlite3.Connection,
    chat_id: int,
    user_id: int,
    person: str,
) -> None:
    row = active_round_for_user(conn, user_id)
    if not row:
        send_text(c, chat_id, "Сначала /new")
        return
    if int(row["host_user_id"]) != user_id:
        send_text(c, chat_id, "Человека называет только ведущий.")
        return
    if row["finished"]:
        send_text(c, chat_id, "Сессия уже завершена.")
        return
    person = (person or "").strip()
    if len(person) < 2:
        send_text(c, chat_id, "Пример: /who Маша из универа")
        return
    if row["person_name"]:
        send_text(c, chat_id, f"Уже задано: «{row['person_name']}». Новый раунд: /leave → /new")
        return

    conn.execute("UPDATE rounds SET person_name=? WHERE id=?", (person, row["id"]))
    conn.commit()
    row = conn.execute("SELECT * FROM rounds WHERE id=?", (row["id"],)).fetchone()
    send_text(c, chat_id, f"Загадано: «{person}».")
    if not row["guest_user_id"]:
        send_text(c, chat_id, "Ждём второго игрока по вашей ссылке.")
        return
    start_task_timer(c, conn, row)


def start_task_timer(c: dict, conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    """Start 7-minute writing window for guest. Name stays hidden from guest."""
    if row["task_deadline"] or row["finished"] or not row["person_name"] or not row["guest_user_id"]:
        return
    deadline = datetime.fromtimestamp(utcnow().timestamp() + c["task_sec"], tz=timezone.utc)
    conn.execute(
        "UPDATE rounds SET task_deadline=? WHERE id=?",
        (iso(deadline), row["id"]),
    )
    conn.commit()
    mins = max(1, c["task_sec"] // 60)
    person = row["person_name"]
    try:
        send_text(
            c,
            int(row["guest_chat_id"]),
            "Ведущий загадал человека (имя скрыто до сдачи ответа).\n\n"
            "Напишите характеристику — первое, что приходит в голову "
            "(о ком речь ведущий подскажет вам сам).\n"
            "Отправьте текст сообщением.\n"
            f"Время: ~{mins} мин. Готово раньше — /done",
        )
    except Exception as e:
        print(f"notify guest task failed: {e}", flush=True)
    try:
        send_text(
            c,
            int(row["host_chat_id"]),
            f"Таймер запущен (~{mins} мин).\n"
            f"Гость пишет характеристику на «{person}» — имя в боте ему не показывают.\n"
            "Подскажите ему о ком речь устно/в другом чате, если нужно.",
        )
    except Exception as e:
        print(f"notify host task failed: {e}", flush=True)


def save_guest_text(
    c: dict,
    conn: sqlite3.Connection,
    chat_id: int,
    user_id: int,
    text: str,
) -> None:
    row = active_round_for_user(conn, user_id)
    if not row:
        send_text(c, chat_id, "Нет активной сессии. /new или /join_КОД")
        return
    if int(row["guest_user_id"] or 0) != user_id:
        if int(row["host_user_id"]) == user_id:
            send_text(
                c,
                chat_id,
                "Вы ведущий: /who Имя — задать человека, потом ждите текст гостя и оцените числом 0–100.",
            )
        return
    if not row["person_name"] or not row["task_deadline"]:
        send_text(c, chat_id, "Ещё рано: ведущий должен сделать /who …")
        return
    if row["finished"]:
        send_text(c, chat_id, "Сессия уже завершена.")
        return

    text = (text or "").strip()
    if len(text) < 3:
        send_text(c, chat_id, "Слишком коротко. Напишите пару предложений.")
        return

    prev = (row["description"] or "").strip()
    desc = (prev + "\n" + text).strip() if prev else text
    conn.execute("UPDATE rounds SET description=? WHERE id=?", (desc, row["id"]))
    conn.commit()
    send_text(
        c,
        chat_id,
        f"Принято ({len(desc)} символов). Можно дополнить ещё сообщением или /done.\n"
        f"До конца ~{mins_left(row['task_deadline'])} мин.",
    )


def save_rating(
    c: dict,
    conn: sqlite3.Connection,
    chat_id: int,
    user_id: int,
    score: int,
) -> None:
    ensure_extra_cols(conn)
    row = active_round_for_user(conn, user_id)
    if not row:
        send_text(c, chat_id, "Нет сессии для оценки.")
        return
    if int(row["host_user_id"]) != user_id:
        send_text(c, chat_id, "Оценку ставит ведущий (тот, кто загадал человека).")
        return
    if not (row["description"] or "").strip():
        send_text(c, chat_id, "Ещё нет текста от гостя.")
        return
    if row["rating"] is not None:
        send_text(c, chat_id, f"Уже оценено: {row['rating']}%.")
        return
    if score < 0 or score > 100:
        send_text(c, chat_id, "Число 0–100.")
        return

    person = row["person_name"] or "?"
    if score > 70:
        conn.execute(
            """
            UPDATE rounds SET rating=?, finished=1, share_host=NULL, share_guest=NULL, share_done=0
            WHERE id=?
            """,
            (score, row["id"]),
        )
        conn.commit()
        offer = (
            f"Оценка: {score}% за описание «{person}».\n\n"
            "Хотите опубликовать пример характеристики в супергруппе "
            "(без имени человека — только текст и %)?\n"
            "Нужно согласие обоих.\n"
            "/share_yes — да\n"
            "/share_no — нет"
        )
        send_text(c, chat_id, offer)
        if row["guest_chat_id"]:
            try:
                send_text(
                    c,
                    int(row["guest_chat_id"]),
                    f"Ведущий оценил характеристику «{person}»: {score}%.\n\n"
                    "Предложение: опубликовать пример в супергруппе "
                    "(имя человека не покажем).\n"
                    "Нужно согласие обоих.\n"
                    "/share_yes — да\n"
                    "/share_no — нет",
                )
            except Exception as e:
                print(f"notify guest rating failed: {e}", flush=True)
        return

    conn.execute(
        "UPDATE rounds SET rating=?, finished=1, share_done=1 WHERE id=?",
        (score, row["id"]),
    )
    conn.commit()
    send_text(
        c,
        chat_id,
        f"Принято: {score}% за описание «{person}». Сессия закрыта. /new — ещё раз.",
    )
    if row["guest_chat_id"]:
        try:
            send_text(
                c,
                int(row["guest_chat_id"]),
                f"Ведущий оценил вашу характеристику «{person}»: {score}%.\n/new — новая пара.",
            )
        except Exception as e:
            print(f"notify guest rating failed: {e}", flush=True)


def handle_share_vote(
    c: dict,
    conn: sqlite3.Connection,
    chat_id: int,
    user_id: int,
    agree: bool,
) -> None:
    ensure_extra_cols(conn)
    # Allow finished rounds still waiting for share votes
    row = conn.execute(
        """
        SELECT * FROM rounds
        WHERE (host_user_id=? OR guest_user_id=?)
          AND rating IS NOT NULL AND rating > 70
          AND COALESCE(share_done,0)=0
        ORDER BY id DESC LIMIT 1
        """,
        (user_id, user_id),
    ).fetchone()
    if not row:
        send_text(c, chat_id, "Сейчас нет предложения публикации. /new")
        return

    is_host = int(row["host_user_id"]) == user_id
    is_guest = int(row["guest_user_id"] or 0) == user_id
    if not is_host and not is_guest:
        send_text(c, chat_id, "Вы не участник этой сессии.")
        return

    col = "share_host" if is_host else "share_guest"
    current = row[col]
    if current is not None:
        send_text(c, chat_id, "Вы уже ответили на предложение публикации.")
        return

    val = 1 if agree else 0
    conn.execute(f"UPDATE rounds SET {col}=? WHERE id=?", (val, row["id"]))
    conn.commit()
    row = conn.execute("SELECT * FROM rounds WHERE id=?", (row["id"],)).fetchone()

    if not agree:
        conn.execute("UPDATE rounds SET share_done=1 WHERE id=?", (row["id"],))
        conn.commit()
        send_text(c, chat_id, "Ок, в супергруппу не публикуем.")
        other = int(row["guest_chat_id"] if is_host else row["host_chat_id"])
        try:
            send_text(c, other, "Напарник отказался публиковать пример в супергруппе.")
        except Exception:
            pass
        return

    send_text(c, chat_id, "Ваш голос: да. Ждём второго участника…")
    h = row["share_host"]
    g = row["share_guest"]
    if h == 1 and g == 1:
        publish_share_example(c, conn, row)
    elif h == 1 or g == 1:
        other = int(row["guest_chat_id"] if is_host else row["host_chat_id"])
        try:
            send_text(c, other, "Напарник согласен опубликовать. Ваш ответ: /share_yes или /share_no")
        except Exception:
            pass


def publish_share_example(c: dict, conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    group_id = c.get("discussion_group_id") or row["discussion_chat_id"]
    desc = (row["description"] or "").strip()
    score = int(row["rating"] or 0)
    code = row["join_code"] or "?"
    text = (
        f"📌 Пример из «{c.get('bot_name') or 'Портрет'}» (сессия {code})\n"
        f"Точность по оценке ведущего: {score}%\n\n"
        f"{desc[:3500]}"
    )
    ok = False
    if group_id:
        payload: dict = {
            "chat_id": int(group_id),
            "text": text,
            "disable_web_page_preview": True,
        }
        if row["topic_id"]:
            payload["message_thread_id"] = int(row["topic_id"])
        try:
            tg_api(c, "sendMessage", payload)
            ok = True
        except Exception as e:
            print(f"share publish failed: {e}", flush=True)
            # retry without topic
            if "message_thread_id" in payload:
                payload.pop("message_thread_id", None)
                try:
                    tg_api(c, "sendMessage", payload)
                    ok = True
                except Exception as e2:
                    print(f"share publish retry failed: {e2}", flush=True)

    conn.execute("UPDATE rounds SET share_done=1 WHERE id=?", (row["id"],))
    conn.commit()
    msg = (
        "Опубликовано в супергруппе."
        if ok
        else "Не удалось отправить в супергруппу (проверьте, что бот админ). Сессия закрыта."
    )
    for cid in filter(None, [row["host_chat_id"], row["guest_chat_id"]]):
        try:
            send_text(c, int(cid), msg + "\n/new — ещё раз.")
        except Exception:
            pass


def leave(c: dict, conn: sqlite3.Connection, chat_id: int, user_id: int) -> None:
    row = active_round_for_user(conn, user_id)
    if not row:
        send_text(c, chat_id, "Вы не в сессии.")
        return
    code = row["join_code"]
    conn.execute("UPDATE rounds SET finished=1 WHERE id=?", (row["id"],))
    conn.commit()
    send_text(c, chat_id, f"Сессия {code} закрыта. /new — начать снова.")
    other_chat = None
    if int(row["host_user_id"]) == user_id:
        other_chat = row["guest_chat_id"]
    else:
        other_chat = row["host_chat_id"]
    if other_chat:
        try:
            send_text(c, int(other_chat), f"Напарник вышел. Сессия {code} закрыта.")
        except Exception:
            pass


def status(c: dict, conn: sqlite3.Connection, chat_id: int, user_id: int) -> None:
    row = active_round_for_user(conn, user_id)
    if not row:
        send_text(c, chat_id, "Нет активной сессии. /new")
        return
    is_host = int(row["host_user_id"]) == user_id
    role = "ведущий" if is_host else "гость"
    writing_closed = int(row["writing_closed"] or 0) == 1
    if not row["person_name"]:
        person_disp = "ещё не задан (/who)"
    elif not is_host and not writing_closed:
        person_disp = "скрыто до сдачи характеристики"
    else:
        person_disp = row["person_name"]
    parts = [
        f"Сессия {row['join_code']} ({role})",
        f"Человек: {person_disp}",
        f"Гость: {'да' if row['guest_user_id'] else 'ждём'}",
        f"Текст: {'есть' if (row['description'] or '').strip() else 'нет'}",
        f"Оценка: {row['rating'] if row['rating'] is not None else '—'}",
    ]
    if row["task_deadline"] and row["rating"] is None and (row["description"] is not None or True):
        # show timer only while writing
        if parse_iso(row["task_deadline"]) > utcnow() and not (row["description"] and parse_iso(row["task_deadline"]) <= utcnow()):
            pass
        left = mins_left(row["task_deadline"])
        if left > 0 and row["rating"] is None:
            parts.append(f"Таймер: ~{left} мин")
    send_text(c, chat_id, "\n".join(parts))


def close_due_writing(c: dict, conn: sqlite3.Connection) -> None:
    ensure_writing_closed_col(conn)
    now = utcnow()
    rows = conn.execute(
        """
        SELECT * FROM rounds
        WHERE finished=0 AND writing_closed=0
          AND person_name IS NOT NULL AND guest_user_id IS NOT NULL
          AND task_deadline IS NOT NULL AND rating IS NULL
        ORDER BY id ASC LIMIT 20
        """
    ).fetchall()
    for row in rows:
        try:
            dl = parse_iso(row["task_deadline"])
        except Exception:
            continue
        if dl > now:
            continue
        finish_writing_phase(c, conn, row, "таймер")


def ensure_extra_cols(conn: sqlite3.Connection) -> None:
    _ensure_column(conn, "rounds", "writing_closed", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "rounds", "share_host", "INTEGER")
    _ensure_column(conn, "rounds", "share_guest", "INTEGER")
    _ensure_column(conn, "rounds", "share_done", "INTEGER NOT NULL DEFAULT 0")


def ensure_writing_closed_col(conn: sqlite3.Connection) -> None:
    ensure_extra_cols(conn)


def finish_writing_phase(c: dict, conn: sqlite3.Connection, row: sqlite3.Row, reason: str) -> None:
    ensure_writing_closed_col(conn)
    row = conn.execute("SELECT * FROM rounds WHERE id=?", (row["id"],)).fetchone()
    if not row or row["finished"] or int(row["writing_closed"] or 0) == 1:
        return

    conn.execute("UPDATE rounds SET writing_closed=1 WHERE id=?", (row["id"],))
    conn.commit()

    desc = (row["description"] or "").strip()
    person = row["person_name"] or "?"

    if not desc:
        try:
            send_text(
                c,
                int(row["host_chat_id"]),
                f"Время вышло ({reason}), гость ничего не написал. /leave → /new",
            )
        except Exception:
            pass
        if row["guest_chat_id"]:
            try:
                send_text(c, int(row["guest_chat_id"]), "Время вышло, текста нет.")
            except Exception:
                pass
        conn.execute("UPDATE rounds SET finished=1 WHERE id=?", (row["id"],))
        conn.commit()
        return

    host_msg = (
        f"Характеристика на «{person}» "
        f"от {label(row['guest_username'], int(row['guest_user_id']))}:\n\n"
        f"{desc}\n\n"
        "Оцените точность одним числом от 0 до 100 (например: 75)"
    )
    try:
        send_text(c, int(row["host_chat_id"]), host_msg)
    except Exception as e:
        print(f"send to host failed: {e}", flush=True)
    if row["guest_chat_id"]:
        try:
            send_text(
                c,
                int(row["guest_chat_id"]),
                f"Текст ушёл ведущему.\n"
                f"Загаданный человек был: «{person}».\n"
                "Ждите оценку (0–100%).",
            )
        except Exception:
            pass


def handle_update(c: dict, conn: sqlite3.Connection, update: dict) -> None:
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return
    # ignore group noise except we don't process groups for gameplay
    chat = msg.get("chat") or {}
    if chat.get("type") in {"group", "supergroup"}:
        return

    chat_id = chat.get("id")
    user = msg.get("from") or {}
    user_id = user.get("id")
    username = user.get("username")
    if not chat_id or not user_id:
        return

    text = (msg.get("text") or "").strip()
    if not text:
        return

    ensure_writing_closed_col(conn)

    parts = text.split(maxsplit=1)
    raw_cmd = parts[0]
    cmd = raw_cmd.lower().split("@")[0]
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd.startswith("/join_"):
        arg = cmd[len("/join_") :] + ((" " + arg) if arg else "")
        cmd = "/join"

    if cmd == "/start":
        if arg.lower().startswith("join_"):
            join_pair(c, conn, int(chat_id), int(user_id), username, arg)
            return
        mins = max(1, c["task_sec"] // 60)
        send_text(
            c,
            int(chat_id),
            f"Вас приветствуетъ «{c['bot_name']}» — тренировка для двоих.\n\n"
            "Я соединю вас в пару. Ведущий загадывает человека, которого хорошо знает "
            "(имя можно не указывать).\n"
            f"Второй участник пишет его характеристику — на это {mins} мин, "
            "можно отправлять несколькими сообщениями. Как сделали — жмите /done.\n"
            "Текст приходит ведущему, он оценивает точность от 0 до 100%.\n"
            "Если оценка выше 70% — можете поделиться примером в супергруппе "
            "(без имени), если согласны оба: /share_yes или /share_no.\n\n"
            "Команды:\n"
            "/new — создать пару (вы ведущий)\n"
            "/join_КОД — войти вторым\n"
            "/who Имя — загадать человека (ведущий)\n"
            "/done — сдать текст раньше срока (гость)\n"
            "/share_yes · /share_no — согласие на публикацию\n"
            "/status · /leave",
        )
        return

    if cmd == "/new":
        start_pair(c, conn, int(chat_id), int(user_id), username)
        return
    if cmd == "/join":
        join_pair(c, conn, int(chat_id), int(user_id), username, arg)
        return
    if cmd == "/who":
        set_who(c, conn, int(chat_id), int(user_id), arg)
        return
    if cmd == "/done":
        row = active_round_for_user(conn, int(user_id))
        if not row or int(row["guest_user_id"] or 0) != int(user_id):
            send_text(c, int(chat_id), "/done — только для гостя, когда пишете характеристику.")
            return
        if not (row["description"] or "").strip():
            send_text(c, int(chat_id), "Сначала напишите текст.")
            return
        finish_writing_phase(c, conn, row, "гость нажал /done")
        return
    if cmd == "/share_yes":
        handle_share_vote(c, conn, int(chat_id), int(user_id), True)
        return
    if cmd == "/share_no":
        handle_share_vote(c, conn, int(chat_id), int(user_id), False)
        return
    if cmd == "/leave":
        leave(c, conn, int(chat_id), int(user_id))
        return
    if cmd == "/status":
        status(c, conn, int(chat_id), int(user_id))
        return
    if cmd == "/help":
        send_text(
            c,
            int(chat_id),
            "/new /join_КОД /who /done /share_yes /share_no /status /leave",
        )
        return

    # bare number = rating from host
    if re.fullmatch(r"\d{1,3}", text):
        save_rating(c, conn, int(chat_id), int(user_id), int(text))
        return

    # otherwise guest description text
    save_guest_text(c, conn, int(chat_id), int(user_id), text)


def main() -> None:
    c = cfg()
    conn = db()
    ensure_writing_closed_col(conn)
    offset = 0
    print(
        f"portret-bot started, task_sec={c['task_sec']}, bot=@{bot_username(c) or '?'}",
        flush=True,
    )
    while True:
        try:
            close_due_writing(c, conn)
            data = tg_api(
                c,
                "getUpdates",
                {"offset": offset, "timeout": 25, "allowed_updates": ["message"]},
            )
            for upd in data.get("result") or []:
                offset = max(offset, int(upd["update_id"]) + 1)
                try:
                    handle_update(c, conn, upd)
                except Exception as e:
                    print(f"update failed: {e}", flush=True)
        except Exception as e:
            print(f"poll error: {e}", flush=True)
            time.sleep(3)


if __name__ == "__main__":
    main()
