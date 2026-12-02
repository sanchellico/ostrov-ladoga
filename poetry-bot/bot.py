#!/usr/bin/env python3
"""Поэзия — тренировка стихосложения.

Бот даёт первую строку (он и есть «ведущий»).
Участник копит текст сообщениями (≥N слов в итоге), затем /done.
Публикация в супергруппу — только когда двое в одной сессии
сдали стих и оба нажали /share_yes.
"""
from __future__ import annotations

import html
import json
import os
import random
import re
import sqlite3
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG = BASE / "config.json"
OPENINGS = BASE / "openings.json"
DATA = BASE / "data"
DB = DATA / "rounds.db"

TG_UA = "PoetryBot/1.0 (Telegram verse-completion training)"
JOIN_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
MAX_PARTICIPANTS = 2
_CYR_TO_LAT = str.maketrans({
    "А": "A", "а": "A", "В": "B", "в": "B", "С": "C", "с": "C",
    "Е": "E", "е": "E", "Н": "H", "н": "H", "К": "K", "к": "K",
    "М": "M", "м": "M", "О": "O", "о": "O", "Р": "P", "р": "P",
    "Т": "T", "т": "T", "Х": "X", "х": "X", "У": "Y", "у": "Y",
})

_BOT_USERNAME: str | None = None
_OPENINGS_CACHE: list[dict] | None = None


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
        "min_words": max(5, int(c.get("min_words") or c.get("min_lines") or 30)),
        "session_sec": max(60, int(c.get("session_sec") or 1800)),
        "discussion_group_id": c.get("discussion_group_id") or None,
        "bot_username": (c.get("bot_username") or "").strip().lstrip("@") or None,
        "bot_name": (c.get("bot_name") or "Поэзия").strip(),
    }


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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
    return html.escape(s or "", quote=False)


def bot_username(c: dict) -> str | None:
    global _BOT_USERNAME
    if c.get("bot_username"):
        return c["bot_username"]
    if _BOT_USERNAME:
        return _BOT_USERNAME
    try:
        me = tg_api(c, "getMe", http_get=True)
        _BOT_USERNAME = ((me.get("result") or {}).get("username") or "").strip() or None
    except Exception as e:
        print(f"getMe failed: {e}", flush=True)
        _BOT_USERNAME = None
    return _BOT_USERNAME


def session_join_url(c: dict, join_code: str) -> str | None:
    uname = bot_username(c)
    if not uname:
        return None
    return f"https://t.me/{uname}?start=join_{join_code}"


def label(username: str | None, user_id: int) -> str:
    if username:
        return f"@{username}"
    return f"id{user_id}"


def load_openings() -> list[dict]:
    global _OPENINGS_CACHE
    if _OPENINGS_CACHE is not None:
        return _OPENINGS_CACHE
    with OPENINGS.open(encoding="utf-8") as f:
        data = json.load(f)
    _OPENINGS_CACHE = [x for x in data if (x.get("line") or "").strip()]
    if not _OPENINGS_CACHE:
        raise SystemExit("openings.json is empty")
    return _OPENINGS_CACHE


def pick_opening(conn: sqlite3.Connection) -> dict:
    openings = load_openings()
    recent = {
        r["opening_id"]
        for r in conn.execute(
            "SELECT opening_id FROM rounds WHERE opening_id IS NOT NULL ORDER BY id DESC LIMIT 12"
        ).fetchall()
    }
    pool = [o for o in openings if o.get("id") not in recent] or openings
    return random.choice(pool)


def mins_left(closes_at: str | None) -> int:
    if not closes_at:
        return 0
    try:
        left = (datetime.strptime(closes_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) - utcnow()).total_seconds()
        return max(0, int(left // 60))
    except Exception:
        return 0


def format_duration(sec: int) -> str:
    mins = max(1, sec // 60)
    if mins < 60:
        return f"~{mins} мин"
    hours = mins // 60
    rem = mins % 60
    if rem:
        return f"~{hours} ч {rem} мин"
    return f"~{hours} ч"


def verse_lines(text: str) -> list[str]:
    return [ln.strip() for ln in (text or "").splitlines() if ln.strip()]


def word_count(text: str) -> int:
    return len(re.findall(r"[^\s]+", (text or "").strip()))


def poem_word_count(lines: list[str]) -> int:
    return word_count("\n".join(lines))


def norm_line(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip()).rstrip(" .…,;:!")


def build_full_poem(first_line: str, body: str) -> list[str]:
    first = (first_line or "").strip()
    lines = verse_lines(body)
    if not lines:
        return [first] if first else []
    if first and norm_line(lines[0]) == norm_line(first):
        return lines
    if first:
        return [first] + lines
    return lines


def append_draft(existing: str, chunk: str) -> str:
    chunk = (chunk or "").strip()
    if not chunk:
        return (existing or "").strip()
    existing = (existing or "").strip()
    if not existing:
        return chunk
    return existing + "\n" + chunk


def _ensure_column(conn: sqlite3.Connection, table: str, col: str, decl: str) -> None:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        conn.commit()


def db() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rounds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            join_code TEXT NOT NULL,
            opening_id TEXT,
            first_line TEXT NOT NULL,
            published INTEGER NOT NULL DEFAULT 0,
            closed INTEGER NOT NULL DEFAULT 0,
            topic_id INTEGER,
            discussion_chat_id INTEGER,
            created_at TEXT NOT NULL
        )
        """
    )
    for col, decl in [
        ("opening_id", "TEXT"),
        ("published", "INTEGER NOT NULL DEFAULT 0"),
        ("closed", "INTEGER NOT NULL DEFAULT 0"),
        ("topic_id", "INTEGER"),
        ("discussion_chat_id", "INTEGER"),
        ("closes_at", "TEXT"),
    ]:
        _ensure_column(conn, "rounds", col, decl)

    # Old schema had host_user_id NOT NULL — rebuild cleanly
    cols = {r[1]: r for r in conn.execute("PRAGMA table_info(rounds)").fetchall()}
    host = cols.get("host_user_id")
    if host is not None and int(host[3] or 0) == 1:
        print("migrating rounds: recreate without legacy NOT NULL host_user_id", flush=True)
        conn.execute("DROP TABLE IF EXISTS entries")
        conn.execute("DROP TABLE IF EXISTS rounds")
        conn.execute(
            """
            CREATE TABLE rounds (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                join_code TEXT NOT NULL,
                opening_id TEXT,
                first_line TEXT NOT NULL,
                published INTEGER NOT NULL DEFAULT 0,
                closed INTEGER NOT NULL DEFAULT 0,
                topic_id INTEGER,
                discussion_chat_id INTEGER,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.commit()

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            round_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            username TEXT,
            draft_text TEXT,
            poem_text TEXT,
            share_vote INTEGER,
            created_at TEXT NOT NULL,
            UNIQUE(round_id, user_id)
        )
        """
    )
    for col, decl in [
        ("done_at", "TEXT"),
        ("voiced_at", "TEXT"),
        ("voice_file_id", "TEXT"),
        ("voice_chat_id", "INTEGER"),
        ("voice_message_id", "INTEGER"),
        ("shared", "INTEGER NOT NULL DEFAULT 0"),
    ]:
        _ensure_column(conn, "entries", col, decl)
    conn.commit()
    return conn


def make_join_code(conn: sqlite3.Connection) -> str:
    for _ in range(40):
        code = "".join(random.choice(JOIN_ALPHABET) for _ in range(4))
        row = conn.execute(
            "SELECT 1 FROM rounds WHERE join_code=? AND closed=0", (code,)
        ).fetchone()
        if not row:
            return code
    return "".join(random.choice(JOIN_ALPHABET) for _ in range(6))


def active_entry_for_user(conn: sqlite3.Connection, user_id: int) -> tuple[sqlite3.Row, sqlite3.Row] | None:
    row = conn.execute(
        """
        SELECT e.*, r.join_code, r.first_line, r.opening_id, r.published, r.closed,
               r.topic_id, r.discussion_chat_id, r.created_at AS round_created_at
        FROM entries e
        JOIN rounds r ON r.id = e.round_id
        WHERE e.user_id=? AND r.closed=0
        ORDER BY e.id DESC LIMIT 1
        """,
        (user_id,),
    ).fetchone()
    if not row:
        return None
    rnd = conn.execute("SELECT * FROM rounds WHERE id=?", (row["round_id"],)).fetchone()
    return row, rnd


def entries_for_round(conn: sqlite3.Connection, round_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM entries WHERE round_id=? ORDER BY id ASC", (round_id,)
        ).fetchall()
    )


def add_entry(
    conn: sqlite3.Connection,
    round_id: int,
    user_id: int,
    chat_id: int,
    username: str | None,
) -> sqlite3.Row:
    conn.execute(
        """
        INSERT INTO entries (round_id, user_id, chat_id, username, draft_text, created_at)
        VALUES (?, ?, ?, ?, '', ?)
        """,
        (round_id, user_id, chat_id, username, iso(utcnow())),
    )
    conn.commit()
    return conn.execute(
        "SELECT * FROM entries WHERE round_id=? AND user_id=?",
        (round_id, user_id),
    ).fetchone()


def create_session_forum_topic(
    c: dict,
    conn: sqlite3.Connection,
    round_id: int,
    join_code: str,
    starter_label: str,
    duration_sec: int,
) -> None:
    group_id = c.get("discussion_group_id")
    if not group_id:
        return
    join_url = session_join_url(c, join_code)
    duration = format_duration(duration_sec)
    try:
        res = tg_api(
            c,
            "createForumTopic",
            {"chat_id": int(group_id), "name": f"Стих {join_code}"[:128], "icon_color": 9367192},
        )
        topic_id = (res.get("result") or {}).get("message_thread_id")
        if not topic_id:
            return
        conn.execute(
            "UPDATE rounds SET topic_id=?, discussion_chat_id=? WHERE id=?",
            (int(topic_id), int(group_id), round_id),
        )
        conn.commit()
        who = html_escape(starter_label)
        text = (
            f"✍️ Новая сессия стиха <b>{html_escape(join_code)}</b>\n"
            f"Длительность: {html_escape(duration)}\n\n"
            f"Участник пока один ({who}) — присоединяйтесь!\n"
        )
        if join_url:
            text += (
                f"\n👉 <a href=\"{html_escape(join_url)}\">Войти в сессию</a>\n"
                f"или /join_{html_escape(join_code)} в боте"
            )
        else:
            text += f"\nВ боте: /join_{html_escape(join_code)}"
        payload: dict = {
            "chat_id": int(group_id),
            "message_thread_id": int(topic_id),
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if join_url:
            payload["reply_markup"] = {
                "inline_keyboard": [[{"text": "✍️ Войти в сессию", "url": join_url}]]
            }
        tg_api(c, "sendMessage", payload)
    except Exception as e:
        print(f"createForumTopic failed: {e}", flush=True)


def start_session(c: dict, conn: sqlite3.Connection, chat_id: int, user_id: int, username: str | None) -> None:
    if active_entry_for_user(conn, user_id):
        send_text(c, chat_id, "Вы уже в сессии. /status или /leave")
        return

    opening = pick_opening(conn)
    first_line = (opening.get("line") or "").strip()
    join_code = make_join_code(conn)
    session_sec = c["session_sec"]
    closes = utcnow().timestamp() + session_sec
    closes_at = iso(datetime.fromtimestamp(closes, tz=timezone.utc))
    cur = conn.execute(
        """
        INSERT INTO rounds (
            join_code, opening_id, first_line, published, closed, closes_at, created_at
        ) VALUES (?, ?, ?, 0, 0, ?, ?)
        """,
        (join_code, opening.get("id"), first_line, closes_at, iso(utcnow())),
    )
    round_id = int(cur.lastrowid)
    conn.commit()
    add_entry(conn, round_id, user_id, chat_id, username)
    create_session_forum_topic(
        c,
        conn,
        round_id,
        join_code,
        label(username, user_id),
        session_sec,
    )

    send_text(
        c,
        chat_id,
        f"Сессия <b>{html_escape(join_code)}</b> "
        f"({html_escape(format_duration(session_sec))})\n\n"
        f"Первая строка:\n«{html_escape(first_line)}»\n\n"
        "Продолжите стихосложение (4-х стишьем или более), "
        "можно несколькими сообщениями.\n"
        "Готово — /done",
        parse_mode="HTML",
    )


def join_session(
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
    if active_entry_for_user(conn, user_id):
        send_text(c, chat_id, "Сначала выйдите: /leave")
        return

    rnd = conn.execute(
        "SELECT * FROM rounds WHERE upper(join_code)=? AND closed=0", (code,)
    ).fetchone()
    if not rnd:
        send_text(c, chat_id, f"Сессия {code} не найдена или уже закрыта.")
        return
    if rnd["closes_at"] and mins_left(rnd["closes_at"]) <= 0:
        conn.execute("UPDATE rounds SET closed=1 WHERE id=?", (rnd["id"],))
        conn.commit()
        send_text(c, chat_id, f"Сессия {code} уже истекла.")
        return

    existing = conn.execute(
        "SELECT * FROM entries WHERE round_id=? AND user_id=?",
        (rnd["id"], user_id),
    ).fetchone()
    if existing:
        send_text(c, chat_id, f"Вы уже в сессии {code}. Пишите продолжение или /done.")
        return

    n = len(entries_for_round(conn, int(rnd["id"])))
    if n >= MAX_PARTICIPANTS:
        send_text(c, chat_id, f"В сессии {code} уже {MAX_PARTICIPANTS} участника.")
        return

    add_entry(conn, int(rnd["id"]), user_id, chat_id, username)
    left = mins_left(rnd["closes_at"]) if rnd["closes_at"] else None
    time_bit = f" Осталось ~{left} мин." if left is not None else ""
    send_text(
        c,
        chat_id,
        f"Вы в сессии {code}.{time_bit}\n\n"
        f"Первая строка:\n«{rnd['first_line']}»\n\n"
        "Продолжите стихосложение (4-х стишьем или более), "
        "можно несколькими сообщениями.\n"
        "Готово — /done.",
    )
    # notify others
    for e in entries_for_round(conn, int(rnd["id"])):
        if int(e["user_id"]) == user_id:
            continue
        try:
            send_text(
                c,
                int(e["chat_id"]),
                f"{label(username, user_id)} вошёл в сессию {code}.",
            )
        except Exception:
            pass


def leave(c: dict, conn: sqlite3.Connection, chat_id: int, user_id: int) -> None:
    pair = active_entry_for_user(conn, user_id)
    if not pair:
        send_text(c, chat_id, "Вы не в сессии.")
        return
    entry, rnd = pair
    code = rnd["join_code"]
    others = [e for e in entries_for_round(conn, int(rnd["id"])) if int(e["user_id"]) != user_id]
    conn.execute("DELETE FROM entries WHERE id=?", (entry["id"],))
    if not others:
        conn.execute("UPDATE rounds SET closed=1 WHERE id=?", (rnd["id"],))
        conn.commit()
        send_text(c, chat_id, f"Вы вышли. Сессия {code} закрыта. /new — снова.")
        return
    conn.commit()
    send_text(c, chat_id, f"Вы вышли из сессии {code}.")
    for e in others:
        try:
            send_text(c, int(e["chat_id"]), f"{label(entry['username'], user_id)} вышел из сессии {code}.")
        except Exception:
            pass


def status(c: dict, conn: sqlite3.Connection, chat_id: int, user_id: int) -> None:
    pair = active_entry_for_user(conn, user_id)
    if not pair:
        send_text(c, chat_id, "Нет активной сессии. /new")
        return
    entry, rnd = pair
    ents = entries_for_round(conn, int(rnd["id"]))
    draft_lines = build_full_poem(rnd["first_line"] or "", entry["draft_text"] or "")
    words = poem_word_count(draft_lines)
    poem_done = is_poem_done(entry)
    voiced = is_voiced(entry)
    share = entry["share_vote"]
    if share is None:
        share_s = "—"
    elif int(share) == 0:
        share_s = "нет"
    elif int(share) == 2:
        share_s = "текст+голос"
    else:
        share_s = "только текст"
    others = []
    for e in ents:
        if int(e["user_id"]) == user_id:
            continue
        st = "сдал" if is_poem_done(e) else "пишет"
        if is_poem_done(e) and is_voiced(e):
            st = "сдал+голос"
        others.append(f"{label(e['username'], int(e['user_id']))} ({st})")
    elapsed = (
        format_elapsed(entry_work_started_at(entry), entry["done_at"]) if poem_done else "—"
    )
    send_text(
        c,
        chat_id,
        f"Сессия {rnd['join_code']}\n"
        f"Первая строка: «{rnd['first_line']}»\n"
        f"До конца: ~{mins_left(rnd['closes_at'])} мин\n"
        f"Участников: {len(ents)}/{MAX_PARTICIPANTS}\n"
        f"Ваш черновик: {words} слов, {len(draft_lines)} строк"
        f"{' (сдан)' if poem_done else ''}\n"
        f"Озвучка: {'да' if voiced else 'нет'}\n"
        f"Время до /done: {elapsed}\n"
        f"Публикация: {share_s}"
        f"{' (уже в группе)' if int(entry['shared'] or 0) == 1 else ''}\n"
        f"Другие: {', '.join(others) if others else 'пока никого'}",
    )


def is_poem_done(entry: sqlite3.Row) -> bool:
    return bool((entry["poem_text"] or "").strip())


def is_voiced(entry: sqlite3.Row) -> bool:
    return bool(entry["voice_message_id"] or entry["voice_file_id"])


def others_who_done(conn: sqlite3.Connection, round_id: int, user_id: int) -> list[sqlite3.Row]:
    return [
        e
        for e in entries_for_round(conn, round_id)
        if int(e["user_id"]) != user_id and is_poem_done(e)
    ]


def format_elapsed(start_s: str | None, end_s: str | None) -> str:
    """Wall-clock elapsed between two ISO timestamps (second precision, UTC)."""
    if not start_s or not end_s:
        return "?"
    try:
        a = datetime.strptime(start_s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        b = datetime.strptime(end_s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        secs = max(0, int((b - a).total_seconds()))
    except Exception:
        return "?"
    if secs < 60:
        return f"{secs} сек"
    mins = secs // 60
    rem = secs % 60
    if mins < 60:
        return f"{mins} мин" if rem == 0 else f"{mins} мин {rem} сек"
    hours = mins // 60
    m = mins % 60
    return f"{hours} ч {m} мин" if m else f"{hours} ч"


def entry_work_started_at(entry: sqlite3.Row) -> str | None:
    """Personal timer starts when this participant joined (not when session was created)."""
    return (entry["created_at"] or "").strip() or None


def offer_voice(c: dict, chat_id: int) -> None:
    send_text(
        c,
        chat_id,
        "Озвучьте своё стихосложение голосовым сообщением в этот чат.\n"
        "(Запишите voice и отправьте боту.)",
    )


def offer_share(c: dict, chat_id: int) -> None:
    send_text(
        c,
        chat_id,
        "В сессии уже есть другие участники, сдавшие стих.\n"
        "Поделиться вашим результатом в супергруппе?\n"
        "/share_text — только текст\n"
        "/share_voice — текст и озвучка\n"
        "/share_no — нет",
    )


def maybe_offer_share_after_voice(
    c: dict,
    conn: sqlite3.Connection,
    entry: sqlite3.Row,
    rnd: sqlite3.Row,
) -> None:
    if entry["share_vote"] is not None or int(entry["shared"] or 0) == 1:
        return
    others = others_who_done(conn, int(rnd["id"]), int(entry["user_id"]))
    if others:
        offer_share(c, int(entry["chat_id"]))
    else:
        send_text(
            c,
            int(entry["chat_id"]),
            "Голос принят. Когда в этой сессии появится ещё хотя бы один "
            "участник, сдавший стих (/done), предложим публикацию в супергруппе.",
        )


def prompt_share_for_ready_voices(c: dict, conn: sqlite3.Connection, round_id: int) -> None:
    """When someone new finishes /done, offer share to those who already voiced."""
    ents = entries_for_round(conn, round_id)
    for e in ents:
        if not is_voiced(e) or e["share_vote"] is not None or int(e["shared"] or 0) == 1:
            continue
        if others_who_done(conn, round_id, int(e["user_id"])):
            try:
                offer_share(c, int(e["chat_id"]))
            except Exception:
                pass


def finalize_poem(c: dict, conn: sqlite3.Connection, chat_id: int, user_id: int) -> None:
    pair = active_entry_for_user(conn, user_id)
    if not pair:
        send_text(c, chat_id, "Нет активной сессии.")
        return
    entry, rnd = pair
    if is_poem_done(entry):
        if not is_voiced(entry):
            offer_voice(c, chat_id)
        elif entry["share_vote"] is None and others_who_done(conn, int(rnd["id"]), user_id):
            offer_share(c, chat_id)
        else:
            send_text(c, chat_id, "Стих уже сдан. Ждите озвучку / публикацию или /leave.")
        return

    full_lines = build_full_poem(rnd["first_line"] or "", entry["draft_text"] or "")
    words = poem_word_count(full_lines)
    min_words = c["min_words"]
    if words < min_words:
        send_text(
            c,
            chat_id,
            f"Ещё мало слов: {words} из {min_words}.\n"
            "Допишите продолжение сообщением, потом снова /done.",
        )
        return

    poem = "\n".join(full_lines)
    now = iso(utcnow())
    conn.execute(
        "UPDATE entries SET poem_text=?, draft_text=?, done_at=? WHERE id=?",
        (poem, entry["draft_text"] or "", now, entry["id"]),
    )
    conn.commit()
    send_text(c, chat_id, f"Стих принят:\n\n{poem}\n")
    offer_voice(c, chat_id)
    prompt_share_for_ready_voices(c, conn, int(rnd["id"]))


def handle_voice(
    c: dict,
    conn: sqlite3.Connection,
    chat_id: int,
    user_id: int,
    username: str | None,
    msg: dict,
) -> None:
    pair = active_entry_for_user(conn, user_id)
    if not pair:
        send_text(c, chat_id, "Нет активной сессии. /new или /join_КОД")
        return
    entry, rnd = pair
    if not is_poem_done(entry):
        send_text(c, chat_id, "Сначала сдайте текст стиха: допишите и нажмите /done.")
        return
    if is_voiced(entry):
        send_text(c, chat_id, "Голос уже принят.")
        if entry["share_vote"] is None and others_who_done(conn, int(rnd["id"]), user_id):
            offer_share(c, chat_id)
        return

    voice = msg.get("voice") or {}
    file_id = voice.get("file_id")
    mid = msg.get("message_id")
    if not file_id or not mid:
        send_text(c, chat_id, "Не удалось принять голосовое. Попробуйте ещё раз.")
        return

    now = iso(utcnow())
    conn.execute(
        """
        UPDATE entries
        SET voice_file_id=?, voice_chat_id=?, voice_message_id=?, voiced_at=?, username=COALESCE(?, username)
        WHERE id=?
        """,
        (file_id, int(chat_id), int(mid), now, username, entry["id"]),
    )
    conn.commit()
    entry = conn.execute("SELECT * FROM entries WHERE id=?", (entry["id"],)).fetchone()
    maybe_offer_share_after_voice(c, conn, entry, rnd)


def handle_draft_message(
    c: dict,
    conn: sqlite3.Connection,
    chat_id: int,
    user_id: int,
    text: str,
) -> None:
    pair = active_entry_for_user(conn, user_id)
    if not pair:
        send_text(c, chat_id, "Нет активной сессии. /new или /join_КОД")
        return
    entry, rnd = pair

    if is_poem_done(entry):
        if not is_voiced(entry):
            send_text(c, chat_id, "Стих сдан. Пришлите голосовое сообщение с озвучкой.")
        elif entry["share_vote"] is None and others_who_done(conn, int(rnd["id"]), user_id):
            send_text(c, chat_id, "Ответьте: /share_text, /share_voice или /share_no")
        else:
            send_text(
                c,
                chat_id,
                "Ваш стих уже готов. Сессия ещё открыта.\n"
                f"Код для второго: /join_{rnd['join_code']}",
            )
        return

    new_draft = append_draft(entry["draft_text"] or "", text)
    conn.execute("UPDATE entries SET draft_text=? WHERE id=?", (new_draft, entry["id"]))
    conn.commit()

    full_lines = build_full_poem(rnd["first_line"] or "", new_draft)
    words = poem_word_count(full_lines)
    min_words = c["min_words"]
    preview = "\n".join(full_lines)

    if words < min_words:
        send_text(
            c,
            chat_id,
            f"Пока {words} слов (нужно ≥{min_words}). Черновик сохранён.\n\n"
            f"{preview}\n\n"
            "Пришлите ещё текст — он добавится к уже написанному.",
        )
        return

    send_text(
        c,
        chat_id,
        f"Сейчас {words} слов ({len(full_lines)} строк):\n\n"
        f"{preview}\n\n"
        "На этом закончим? /done\n"
        "Или продолжим сюжет — пришлите ещё текст.",
    )


def publish_entry(
    c: dict,
    conn: sqlite3.Connection,
    rnd: sqlite3.Row,
    entry: sqlite3.Row,
    include_voice: bool,
) -> bool:
    group_id = c.get("discussion_group_id") or rnd["discussion_chat_id"]
    code = rnd["join_code"] or "?"
    author = label(entry["username"], int(entry["user_id"]))
    started = entry_work_started_at(entry)
    elapsed = format_elapsed(started, entry["done_at"])
    poem = (entry["poem_text"] or "").strip()
    text = (
        f"✍️ Сессия {code}\n"
        f"Благодарим {author} за выполнение задания, с которым "
        f"участник кстати справился за {elapsed} "
        f"(с входа в сессию до /done).\n\n"
        f"{poem[:3000]}"
    )

    ok = False
    if group_id:
        payload: dict = {
            "chat_id": int(group_id),
            "text": text,
            "disable_web_page_preview": True,
        }
        if rnd["topic_id"]:
            payload["message_thread_id"] = int(rnd["topic_id"])
        try:
            tg_api(c, "sendMessage", payload)
            ok = True
        except Exception as e:
            print(f"share text failed: {e}", flush=True)
            if "message_thread_id" in payload:
                payload.pop("message_thread_id", None)
                try:
                    tg_api(c, "sendMessage", payload)
                    ok = True
                except Exception as e2:
                    print(f"share text retry failed: {e2}", flush=True)

        if include_voice and entry["voice_chat_id"] and entry["voice_message_id"]:
            fwd: dict = {
                "chat_id": int(group_id),
                "from_chat_id": int(entry["voice_chat_id"]),
                "message_id": int(entry["voice_message_id"]),
            }
            if rnd["topic_id"]:
                fwd["message_thread_id"] = int(rnd["topic_id"])
            try:
                tg_api(c, "forwardMessage", fwd)
                ok = True
            except Exception as e:
                print(f"forward voice failed: {e}", flush=True)
                if "message_thread_id" in fwd:
                    fwd.pop("message_thread_id", None)
                    try:
                        tg_api(c, "forwardMessage", fwd)
                        ok = True
                    except Exception as e2:
                        print(f"forward voice retry failed: {e2}", flush=True)

    vote = 2 if include_voice else 1
    conn.execute(
        "UPDATE entries SET shared=1, share_vote=? WHERE id=?",
        (vote, entry["id"]),
    )
    conn.execute("UPDATE rounds SET published=1 WHERE id=?", (rnd["id"],))
    conn.commit()
    return ok


def handle_share_vote(
    c: dict,
    conn: sqlite3.Connection,
    chat_id: int,
    user_id: int,
    mode: str,
) -> None:
    """mode: 'no' | 'text' | 'voice'"""
    pair = active_entry_for_user(conn, user_id)
    if not pair:
        send_text(c, chat_id, "Сейчас нет активной сессии для публикации.")
        return
    entry, rnd = pair
    if not is_poem_done(entry):
        send_text(c, chat_id, "Сначала сдайте стих: /done")
        return
    if not is_voiced(entry):
        send_text(c, chat_id, "Сначала озвучьте стих голосовым сообщением.")
        return
    if int(entry["shared"] or 0) == 1:
        send_text(c, chat_id, "Ваш результат уже опубликован.")
        return
    if entry["share_vote"] is not None:
        send_text(c, chat_id, "Вы уже ответили на предложение публикации.")
        return
    if not others_who_done(conn, int(rnd["id"]), user_id):
        send_text(
            c,
            chat_id,
            "Пока нет других участников, сдавших стих в этой сессии. "
            "Публикацию предложим, когда появится второй сдавший.",
        )
        return

    if mode == "no":
        conn.execute("UPDATE entries SET share_vote=0 WHERE id=?", (entry["id"],))
        conn.commit()
        send_text(c, chat_id, "Ок, в супергруппу не публикуем. Сессия остаётся открытой.")
        return

    include_voice = mode == "voice"
    if include_voice and not (entry["voice_chat_id"] and entry["voice_message_id"]):
        send_text(c, chat_id, "Нет сохранённой озвучки — публикую только текст.")
        include_voice = False

    ok = publish_entry(c, conn, rnd, entry, include_voice)
    kind = "текст и озвучку" if include_voice else "только текст"
    send_text(
        c,
        chat_id,
        (
            f"Опубликовано в супергруппе ({kind}). Спасибо!\nСессия ещё открыта."
            if ok
            else "Не удалось опубликовать (проверьте права бота в группе)."
        )
        + "\n/leave — выйти, /new — новая сессия.",
    )


def close_due_sessions(c: dict, conn: sqlite3.Connection) -> None:
    now = iso(utcnow())
    rows = conn.execute(
        """
        SELECT * FROM rounds
        WHERE closed=0 AND closes_at IS NOT NULL AND closes_at <= ?
        """,
        (now,),
    ).fetchall()
    for rnd in rows:
        conn.execute("UPDATE rounds SET closed=1 WHERE id=?", (rnd["id"],))
        conn.commit()
        for e in entries_for_round(conn, int(rnd["id"])):
            try:
                send_text(
                    c,
                    int(e["chat_id"]),
                    f"Время сессии {rnd['join_code']} вышло. Сессия закрыта.\n/new — снова.",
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

    # Voice message = озвучка
    if msg.get("voice"):
        handle_voice(c, conn, int(chat_id), int(user_id), username, msg)
        return

    text = (msg.get("text") or "").strip()
    if not text:
        return

    parts = text.split(maxsplit=1)
    raw_cmd = parts[0]
    cmd = raw_cmd.lower().split("@")[0]
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd.startswith("/join_"):
        arg = cmd[len("/join_") :] + ((" " + arg) if arg else "")
        cmd = "/join"

    if cmd == "/start":
        if arg.lower().startswith("join_"):
            join_session(c, conn, int(chat_id), int(user_id), username, arg)
            return
        send_text(
            c,
            int(chat_id),
            f"Вас приветствуетъ «{c['bot_name']}» — тренировка стихосложения.\n\n"
            "Я задам начальную строчку. Продолжите стихосложение "
            "(4-х стишьем или более), можно отправлять несколькими сообщениями.\n"
            f"Минимум {c['min_words']} слов. Сессия {format_duration(c['session_sec'])}.\n"
            "Как сделали — жмите /done и озвучьте стих голосом; можете поделиться "
            "результатом в супергруппе, если есть и другие участники сессии, "
            "сдавшие моё задание: /share_text или /share_voice.\n\n"
            "Команды:\n"
            "/new — новая сессия\n"
            "/join_КОД — войти\n"
            "/done — сдать стих\n"
            "/share_text · /share_voice · /share_no\n"
            "/status · /leave",
        )
        return

    if cmd == "/new":
        start_session(c, conn, int(chat_id), int(user_id), username)
        return
    if cmd == "/join":
        join_session(c, conn, int(chat_id), int(user_id), username, arg)
        return
    if cmd == "/done":
        finalize_poem(c, conn, int(chat_id), int(user_id))
        return
    if cmd == "/share_text":
        handle_share_vote(c, conn, int(chat_id), int(user_id), "text")
        return
    if cmd == "/share_voice":
        handle_share_vote(c, conn, int(chat_id), int(user_id), "voice")
        return
    if cmd in ("/share_yes", "/share_no"):
        # /share_yes kept as hint to choose mode
        if cmd == "/share_yes":
            offer_share(c, int(chat_id))
        else:
            handle_share_vote(c, conn, int(chat_id), int(user_id), "no")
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
            "/new /join_КОД /done /share_text /share_voice /share_no /status /leave",
        )
        return
    handle_draft_message(c, conn, int(chat_id), int(user_id), text)


def main() -> None:
    c = cfg()
    load_openings()
    conn = db()
    offset = 0
    print(
        f"poetry-bot started, min_words={c['min_words']}, session_sec={c['session_sec']}, "
        f"openings={len(load_openings())}, bot=@{bot_username(c) or '?'}",
        flush=True,
    )
    while True:
        try:
            close_due_sessions(c, conn)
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
