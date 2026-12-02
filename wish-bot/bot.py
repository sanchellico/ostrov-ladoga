#!/usr/bin/env python3
"""Пожелание — тренировка для двоих: ведущий задумывает человека → участник пишет ему пожелание.

Ведущий: /new → /who Имя (имя можно не указывать)
Участник: пишет пожелание в стихах или прозе, можно несколькими сообщениями → /done
После /done или таймера: пожелание → ведущему, он оценивает отклик 0–100%.
Оценка >70% и согласие обоих → пример в супергруппу (без имени).
Всё в личке бота (супергруппа — только для входа в сессию и публикаций).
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

TG_UA = "WishBot/1.0 (Telegram pair wish training)"
JOIN_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_CYR_TO_LAT = str.maketrans({
    "А": "A", "а": "A", "В": "B", "в": "B", "С": "C", "с": "C",
    "Е": "E", "е": "E", "Н": "H", "н": "H", "К": "K", "к": "K",
    "М": "M", "м": "M", "О": "O", "о": "O", "Р": "P", "р": "P",
    "Т": "T", "т": "T", "Х": "X", "х": "X", "У": "Y", "у": "Y",
})
SHARE_MIN_RATING = 70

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
        "task_sec": int(c.get("task_sec") or 600),
        "discussion_group_id": c.get("discussion_group_id") or None,
        "bot_username": (c.get("bot_username") or "").strip().lstrip("@") or None,
        "bot_name": (c.get("bot_name") or "Пожелание").strip(),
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
            wish TEXT,
            rating INTEGER,
            created_at TEXT NOT NULL,
            task_deadline TEXT,
            writing_closed INTEGER NOT NULL DEFAULT 0,
            finished INTEGER NOT NULL DEFAULT 0,
            share_host INTEGER,
            share_guest INTEGER,
            share_done INTEGER NOT NULL DEFAULT 0,
            topic_id INTEGER,
            discussion_chat_id INTEGER
        )
        """
    )
    conn.commit()
    return conn


def words_ru(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} слово"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} слова"
    return f"{n} слов"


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


def create_session_forum_topic(
    c: dict, conn: sqlite3.Connection, round_id: int, join_code: str, host_label: str
) -> None:
    group_id = c.get("discussion_group_id")
    if not group_id:
        return
    join_url = session_join_url(c, join_code)
    mins = max(1, c["task_sec"] // 60)
    try:
        res = tg_api(
            c,
            "createForumTopic",
            {"chat_id": int(group_id), "name": f"Пожелание {join_code}"[:128], "icon_color": 16749490},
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
                f"🎁 Новая сессия пожелания <b>{html_escape(join_code)}</b>\n"
                f"Длительность: ~{mins} мин\n"
                f"Ведущий {html_escape(host_label)} задумал человека — "
                "напишите ему пожелание!\n\n"
                f"👉 <a href=\"{html_escape(join_url)}\">Войти участником</a>\n"
                f"или /join_{html_escape(join_code)} в боте\n\n"
                "Тренировка идёт в личке с ботом — в топике только вход и лучшие пожелания."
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
                        "inline_keyboard": [[{"text": "🎁 Написать пожелание", "url": join_url}]]
                    },
                },
            )
    except Exception as e:
        print(f"createForumTopic failed: {e}", flush=True)


def start_pair(c: dict, conn: sqlite3.Connection, chat_id: int, user_id: int, username: str | None) -> None:
    active = active_round_for_user(conn, user_id)
    if active:
        send_text(c, chat_id, f"Вы уже в сессии {active['join_code']}. /status или /leave")
        return

    join_code = make_join_code(conn)
    cur = conn.execute(
        """
        INSERT INTO rounds (
            join_code, host_user_id, host_chat_id, host_username,
            created_at, finished
        ) VALUES (?, ?, ?, ?, ?, 0)
        """,
        (join_code, user_id, chat_id, username, iso(utcnow())),
    )
    round_id = int(cur.lastrowid)
    conn.commit()
    create_session_forum_topic(c, conn, round_id, join_code, label(username, user_id))

    join_url = session_join_url(c, join_code)
    mins = max(1, c["task_sec"] // 60)
    body = (
        "Вы ведущий.\n\n"
        "1) Дождитесь участника\n"
        "2) Командой <code>/who</code> обозначьте человека, которого задумали "
        "(можете не указывать имя: «/who подруга детства»)\n"
        f"3) Участник пишет ему пожелание — в стихах или прозе, {mins} мин\n"
        "4) Вам придёт пожелание — оцените, насколько оно откликнулось, числом 0–100\n\n"
        f"Код сессии: <b>{html_escape(join_code)}</b>\n"
        "Приглашение ушло в супергруппу — участник входит оттуда."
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
        send_text(c, chat_id, "В этой сессии уже есть участник.")
        return

    conn.execute(
        "UPDATE rounds SET guest_user_id=?, guest_chat_id=?, guest_username=? WHERE id=?",
        (user_id, chat_id, username, row["id"]),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM rounds WHERE id=?", (row["id"],)).fetchone()

    mins = max(1, c["task_sec"] // 60)
    send_text(
        c,
        chat_id,
        f"Вы участник сессии {code}.\n\n"
        "Ведущий задумал человека. Как только он его обозначит — "
        f"напишите этому человеку пожелание: в стихах или в прозе, как придёт.\n"
        f"На это ~{mins} мин, можно отправлять несколькими сообщениями.\n"
        "Как сделали — жмите /done.",
    )
    try:
        send_text(
            c,
            int(row["host_chat_id"]),
            f"{label(username, user_id)} присоединился.\n"
            "Обозначьте человека: /who Имя (или «друг с работы»)",
        )
    except Exception as e:
        print(f"notify host join failed: {e}", flush=True)

    if row["person_name"]:
        start_task_timer(c, conn, row)


def set_who(c: dict, conn: sqlite3.Connection, chat_id: int, user_id: int, person: str) -> None:
    row = active_round_for_user(conn, user_id)
    if not row:
        send_text(c, chat_id, "Сначала /new")
        return
    if int(row["host_user_id"]) != user_id:
        send_text(c, chat_id, "Человека обозначает только ведущий.")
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
    send_text(c, chat_id, f"Задумано: «{person}».")
    if not row["guest_user_id"]:
        send_text(c, chat_id, "Ждём участника из супергруппы.")
        return
    start_task_timer(c, conn, row)


def start_task_timer(c: dict, conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    if row["task_deadline"] or row["finished"] or not row["person_name"] or not row["guest_user_id"]:
        return
    deadline = datetime.fromtimestamp(utcnow().timestamp() + c["task_sec"], tz=timezone.utc)
    conn.execute("UPDATE rounds SET task_deadline=? WHERE id=?", (iso(deadline), row["id"]))
    conn.commit()
    mins = max(1, c["task_sec"] // 60)
    try:
        send_text(
            c,
            int(row["guest_chat_id"]),
            "Ведущий задумал человека (имя откроется после сдачи).\n\n"
            "Напишите ему пожелание — в стихах или в прозе, как пришло.\n"
            f"Время: ~{mins} мин. Можно несколькими сообщениями. Готово — /done",
        )
    except Exception as e:
        print(f"notify guest task failed: {e}", flush=True)
    try:
        send_text(
            c,
            int(row["host_chat_id"]),
            f"Таймер запущен (~{mins} мин).\n"
            f"Участник пишет пожелание для «{row['person_name']}» — имя в боте ему не показывают.",
        )
    except Exception as e:
        print(f"notify host task failed: {e}", flush=True)


def save_guest_text(c: dict, conn: sqlite3.Connection, chat_id: int, user_id: int, text: str) -> None:
    row = active_round_for_user(conn, user_id)
    if not row:
        send_text(c, chat_id, "Нет активной сессии. /new или /join_КОД")
        return
    if int(row["guest_user_id"] or 0) != user_id:
        if int(row["host_user_id"]) == user_id:
            send_text(
                c,
                chat_id,
                "Вы ведущий: /who Имя — обозначить человека, потом ждите пожелание "
                "и оцените его числом 0–100.",
            )
        return
    if not row["person_name"] or not row["task_deadline"]:
        send_text(c, chat_id, "Ещё рано: ведущий должен обозначить человека (/who).")
        return
    if int(row["writing_closed"] or 0) == 1:
        send_text(c, chat_id, "Пожелание уже сдано — ждите оценку ведущего.")
        return

    text = (text or "").strip()
    if len(text) < 3:
        send_text(c, chat_id, "Слишком коротко — напишите хотя бы пару слов.")
        return

    prev = (row["wish"] or "").strip()
    wish = (prev + "\n" + text).strip() if prev else text
    conn.execute("UPDATE rounds SET wish=? WHERE id=?", (wish, row["id"]))
    conn.commit()
    send_text(
        c,
        chat_id,
        f"Принято ({words_ru(len(wish.split()))}). Можно дополнить ещё сообщением или /done.\n"
        f"До конца ~{mins_left(row['task_deadline'])} мин.",
    )


def save_rating(c: dict, conn: sqlite3.Connection, chat_id: int, user_id: int, score: int) -> None:
    row = active_round_for_user(conn, user_id)
    if not row:
        send_text(c, chat_id, "Нет сессии для оценки.")
        return
    if int(row["host_user_id"]) != user_id:
        send_text(c, chat_id, "Оценку ставит ведущий (тот, кто задумал человека).")
        return
    if not (row["wish"] or "").strip() or int(row["writing_closed"] or 0) == 0:
        send_text(c, chat_id, "Пожелание ещё не сдано.")
        return
    if row["rating"] is not None:
        send_text(c, chat_id, f"Уже оценено: {row['rating']}%.")
        return
    if score < 0 or score > 100:
        send_text(c, chat_id, "Число 0–100.")
        return

    person = row["person_name"] or "?"
    if score > SHARE_MIN_RATING:
        conn.execute("UPDATE rounds SET rating=?, finished=1 WHERE id=?", (score, row["id"]))
        conn.commit()
        send_text(
            c,
            chat_id,
            f"Оценка: {score}% за пожелание для «{person}».\n\n"
            "Хотите поделиться этим пожеланием в супергруппе "
            "(без имени человека — только текст и %)?\n"
            "Нужно согласие обоих: /share_yes или /share_no",
        )
        if row["guest_chat_id"]:
            try:
                send_text(
                    c,
                    int(row["guest_chat_id"]),
                    f"Ведущий оценил ваше пожелание для «{person}»: {score}% — оно откликнулось!\n\n"
                    "Можете поделиться им в супергруппе (имя человека не покажем).\n"
                    "Нужно согласие обоих: /share_yes или /share_no",
                )
            except Exception as e:
                print(f"notify guest rating failed: {e}", flush=True)
        return

    conn.execute("UPDATE rounds SET rating=?, finished=1, share_done=1 WHERE id=?", (score, row["id"]))
    conn.commit()
    send_text(c, chat_id, f"Принято: {score}% за пожелание для «{person}». Сессия закрыта. /new — ещё раз.")
    if row["guest_chat_id"]:
        try:
            send_text(
                c,
                int(row["guest_chat_id"]),
                f"Ведущий оценил ваше пожелание для «{person}»: {score}%.\n/new — новая сессия.",
            )
        except Exception as e:
            print(f"notify guest rating failed: {e}", flush=True)


def handle_share_vote(c: dict, conn: sqlite3.Connection, chat_id: int, user_id: int, agree: bool) -> None:
    row = conn.execute(
        """
        SELECT * FROM rounds
        WHERE (host_user_id=? OR guest_user_id=?)
          AND rating IS NOT NULL AND rating > ?
          AND share_done=0
        ORDER BY id DESC LIMIT 1
        """,
        (user_id, user_id, SHARE_MIN_RATING),
    ).fetchone()
    if not row:
        send_text(c, chat_id, "Сейчас нет предложения поделиться. /new")
        return

    is_host = int(row["host_user_id"]) == user_id
    col = "share_host" if is_host else "share_guest"
    if row[col] is not None:
        send_text(c, chat_id, "Вы уже ответили.")
        return

    conn.execute(f"UPDATE rounds SET {col}=? WHERE id=?", (1 if agree else 0, row["id"]))
    conn.commit()
    row = conn.execute("SELECT * FROM rounds WHERE id=?", (row["id"],)).fetchone()
    other = int(row["guest_chat_id"] if is_host else row["host_chat_id"])

    if not agree:
        conn.execute("UPDATE rounds SET share_done=1 WHERE id=?", (row["id"],))
        conn.commit()
        send_text(c, chat_id, "Хорошо, в супергруппу не публикуем.")
        try:
            send_text(c, other, "Напарник решил не публиковать пожелание в супергруппе.")
        except Exception:
            pass
        return

    if row["share_host"] == 1 and row["share_guest"] == 1:
        publish_share(c, conn, row)
        return
    send_text(c, chat_id, "Ваш ответ: да. Ждём напарника…")
    try:
        send_text(c, other, "Напарник согласен поделиться пожеланием. Ваш ответ: /share_yes или /share_no")
    except Exception:
        pass


def publish_share(c: dict, conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    group_id = c.get("discussion_group_id") or row["discussion_chat_id"]
    wish = (row["wish"] or "").strip()
    author = label(row["guest_username"], int(row["guest_user_id"]))
    text = (
        f"🎁 Пожелание из сессии {row['join_code']}\n"
        f"Автор: {author} · отклик у ведущего: {int(row['rating'] or 0)}%\n\n"
        f"{wish[:3500]}\n\n"
        f"Спасибо, {author}!"
    )
    ok = False
    if group_id:
        payload: dict = {"chat_id": int(group_id), "text": text, "disable_web_page_preview": True}
        if row["topic_id"]:
            payload["message_thread_id"] = int(row["topic_id"])
        try:
            tg_api(c, "sendMessage", payload)
            ok = True
        except Exception as e:
            print(f"share publish failed: {e}", flush=True)
            if payload.pop("message_thread_id", None) is not None:
                try:
                    tg_api(c, "sendMessage", payload)
                    ok = True
                except Exception as e2:
                    print(f"share publish retry failed: {e2}", flush=True)

    conn.execute("UPDATE rounds SET share_done=1 WHERE id=?", (row["id"],))
    conn.commit()
    msg = (
        "Пожелание опубликовано в супергруппе."
        if ok
        else "Не удалось отправить в супергруппу (проверьте, что бот админ)."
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
    conn.execute("UPDATE rounds SET finished=1, share_done=1 WHERE id=?", (row["id"],))
    conn.commit()
    send_text(c, chat_id, f"Сессия {code} закрыта. /new — начать снова.")
    other_chat = row["guest_chat_id"] if int(row["host_user_id"]) == user_id else row["host_chat_id"]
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
    writing_closed = int(row["writing_closed"] or 0) == 1
    if not row["person_name"]:
        person_disp = "ещё не обозначен (/who)"
    elif not is_host and not writing_closed:
        person_disp = "скрыт до сдачи пожелания"
    else:
        person_disp = row["person_name"]
    wish = (row["wish"] or "").strip()
    parts = [
        f"Сессия {row['join_code']} ({'ведущий' if is_host else 'участник'})",
        f"Человек: {person_disp}",
        f"Участник: {'есть' if row['guest_user_id'] else 'ждём'}",
        f"Пожелание: {words_ru(len(wish.split())) if wish else 'нет'}{' (сдано)' if writing_closed else ''}",
        f"Оценка: {row['rating'] if row['rating'] is not None else '—'}",
    ]
    left = mins_left(row["task_deadline"])
    if left > 0 and not writing_closed:
        parts.append(f"Таймер: ~{left} мин")
    send_text(c, chat_id, "\n".join(parts))


def close_due_writing(c: dict, conn: sqlite3.Connection) -> None:
    now = utcnow()
    rows = conn.execute(
        """
        SELECT * FROM rounds
        WHERE finished=0 AND writing_closed=0
          AND person_name IS NOT NULL AND guest_user_id IS NOT NULL
          AND task_deadline IS NOT NULL
        ORDER BY id ASC LIMIT 20
        """
    ).fetchall()
    for row in rows:
        try:
            if parse_iso(row["task_deadline"]) > now:
                continue
        except Exception:
            continue
        finish_writing_phase(c, conn, row, "время вышло")


def finish_writing_phase(c: dict, conn: sqlite3.Connection, row: sqlite3.Row, reason: str) -> None:
    row = conn.execute("SELECT * FROM rounds WHERE id=?", (row["id"],)).fetchone()
    if not row or row["finished"] or int(row["writing_closed"] or 0) == 1:
        return
    conn.execute("UPDATE rounds SET writing_closed=1 WHERE id=?", (row["id"],))
    conn.commit()

    wish = (row["wish"] or "").strip()
    person = row["person_name"] or "?"

    if not wish:
        conn.execute("UPDATE rounds SET finished=1, share_done=1 WHERE id=?", (row["id"],))
        conn.commit()
        for cid, msg in (
            (row["host_chat_id"], f"{reason.capitalize()}, участник ничего не написал. /new — ещё раз."),
            (row["guest_chat_id"], "Время вышло, пожелания нет. /new — ещё раз."),
        ):
            if cid:
                try:
                    send_text(c, int(cid), msg)
                except Exception:
                    pass
        return

    try:
        send_text(
            c,
            int(row["host_chat_id"]),
            f"Пожелание для «{person}» "
            f"от {label(row['guest_username'], int(row['guest_user_id']))}:\n\n"
            f"{wish}\n\n"
            "Насколько оно откликнулось? Оцените одним числом от 0 до 100 (например: 80)",
        )
    except Exception as e:
        print(f"send to host failed: {e}", flush=True)
    if row["guest_chat_id"]:
        try:
            send_text(
                c,
                int(row["guest_chat_id"]),
                "Пожелание ушло ведущему.\n"
                f"Человек, которого он задумал: «{person}».\n"
                "Ждите оценку (0–100%).",
            )
        except Exception:
            pass


def handle_update(c: dict, conn: sqlite3.Connection, update: dict) -> None:
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return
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

    parts = text.split(maxsplit=1)
    cmd = parts[0].lower().split("@")[0]
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd.startswith("/join_"):
        arg = cmd[len("/join_"):] + ((" " + arg) if arg else "")
        cmd = "/join"

    if cmd == "/start":
        if arg.lower().startswith("join_"):
            join_pair(c, conn, int(chat_id), int(user_id), username, arg)
            return
        mins = max(1, c["task_sec"] // 60)
        send_text(
            c,
            int(chat_id),
            f"Вас приветствуетъ «{c['bot_name']}» — тренировка для созидателей.\n\n"
            "Я соединю вас в пару. Ведущий задумывает человека, которого хорошо знает "
            "(имя можно не указывать).\n"
            "Участник пишет этому человеку пожелание — в стихах или в прозе, как придёт. "
            f"На это {mins} мин, можно отправлять несколькими сообщениями. "
            "Как сделали — жмите /done.\n"
            "Пожелание приходит ведущему, он оценивает, насколько оно откликнулось, от 0 до 100%.\n"
            f"Если оценка выше {SHARE_MIN_RATING}% — можете поделиться пожеланием в супергруппе "
            "(без имени), если согласны оба: /share_yes или /share_no.\n\n"
            "Команды:\n"
            "/new — создать сессию (вы ведущий)\n"
            "/join_КОД — войти участником\n"
            "/who Имя — обозначить человека (ведущий)\n"
            "/done — сдать пожелание раньше срока (участник)\n"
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
            send_text(c, int(chat_id), "/done — для участника, когда пожелание написано.")
            return
        if not (row["wish"] or "").strip():
            send_text(c, int(chat_id), "Сначала напишите пожелание.")
            return
        finish_writing_phase(c, conn, row, "участник нажал /done")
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
        send_text(c, int(chat_id), "/new /join_КОД /who /done /share_yes /share_no /status /leave")
        return
    if cmd.startswith("/"):
        send_text(c, int(chat_id), "Не знаю такой команды. /help")
        return

    if re.fullmatch(r"\d{1,3}", text):
        row = active_round_for_user(conn, int(user_id))
        if row and int(row["host_user_id"]) == int(user_id):
            save_rating(c, conn, int(chat_id), int(user_id), int(text))
            return

    save_guest_text(c, conn, int(chat_id), int(user_id), text)


def main() -> None:
    c = cfg()
    conn = db()
    offset = 0
    print(f"wish-bot started, task_sec={c['task_sec']}, bot=@{bot_username(c) or '?'}", flush=True)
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
