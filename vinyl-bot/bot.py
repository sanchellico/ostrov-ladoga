#!/usr/bin/env python3
"""Какая пластинка? — шуточный бот.

/new — эмодзи-загадка → угадай песню (3/2/1 очка).
/discogs — случайная пластинка из коллекции Discogs → угадай исполнителя или альбом.
  Подсказки лесенкой: год и жанр → лейбл и страна → один трек → обложка (5…1 очков).
Ответ — просто текстом; /hint — подсказка; /skip — снять пластинку.
"""
from __future__ import annotations

import difflib
import json
import os
import random
import re
import sqlite3
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG = BASE / "config.json"
RECORDS = BASE / "records.json"
DATA = BASE / "data"
DB = DATA / "vinyl.db"
DISCOGS_CACHE = DATA / "discogs_collection.json"
DISCOGS_CACHE_TTL = 12 * 3600
DISCOGS_API = "https://api.discogs.com"

TG_UA = "VinylDaddyBot/1.0 (Telegram joke song guessing)"
DISCOGS_UA = "VinylDaddyBot/1.0 +https://t.me/vynil_daddy_bot"

EMOJI_MAX_POINTS = 3
DISCOGS_MAX_POINTS = 5

NEEDLE = [
    "🎶 Шшш… щёлк… игла опустилась.",
    "📀 Сдул пыль с конверта, ставлю на 33 оборота…",
    "🎶 Хрр-хрр… патефон прогрет, слушаем.",
    "📀 Достал из дедушкиной коллекции. Тише, играет!",
]
CRATE = [
    "📦 Роюсь в ящике с винилом… вот эта!",
    "📀 Вытянул наугад с полки. Конверт не показываю!",
    "🎶 Из настоящей коллекции, между прочим. Стыдно не узнать!",
    "📦 Пыльная, но своя. Что за пластинка?",
]
MISS = [
    "Мимо! Даже граммофон поперхнулся.",
    "Не-а. Пластинка скрипит от смеха.",
    "Близко… к другой пластинке.",
    "Нет. Соседи уже стучат по батарее.",
    "Мимо кассы. То есть мимо конверта.",
]
HIT = [
    "🎉 В точку! Зал аплодирует стоя.",
    "🎉 Есть! Бабушка на кухне подпевает.",
    "🎉 Угадали! Можно на «Утреннюю почту».",
]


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
        "bot_name": (c.get("bot_name") or "Какая пластинка?").strip(),
        "discogs_username": (c.get("discogs_username") or "").strip(),
        "discogs_token": (c.get("discogs_token") or "").strip(),
        "owner_claim_code": (c.get("owner_claim_code") or "").strip(),
        "live_max_sec": int(c.get("live_max_sec") or 5400),
    }


def load_records() -> list[dict]:
    with RECORDS.open(encoding="utf-8") as f:
        return json.load(f)


# ---------- Telegram ----------

def html_escape(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def tg_api(c: dict, method: str, payload: dict | None = None) -> dict:
    url = f"{c['proxy']}{c['token']}/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload or {}).encode("utf-8"),
        headers={"User-Agent": TG_UA, "Accept": "application/json", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        return json.load(resp)


def tg_upload_photo(c: dict, chat_id: int, photo: bytes, caption: str) -> None:
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in (("chat_id", str(chat_id)), ("caption", caption)):
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode()
        )
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"cover.jpg\"\r\n"
        "Content-Type: image/jpeg\r\n\r\n".encode()
        + photo
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(
        f"{c['proxy']}{c['token']}/sendPhoto",
        data=b"".join(parts),
        headers={"User-Agent": TG_UA, "Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        json.load(resp)


def send_text(
    c: dict, chat_id: int, text: str, reply_markup: dict | None = None, parse_mode: str | None = None
) -> None:
    payload: dict = {"chat_id": int(chat_id), "text": text[:4000], "disable_web_page_preview": True}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    if parse_mode:
        payload["parse_mode"] = parse_mode
    tg_api(c, "sendMessage", payload)


def send_cover(c: dict, chat_id: int, url: str, caption: str) -> None:
    try:
        tg_api(c, "sendPhoto", {"chat_id": int(chat_id), "photo": url, "caption": caption})
        return
    except Exception as e:
        print(f"sendPhoto by url failed: {e}", flush=True)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": DISCOGS_UA})
        with urllib.request.urlopen(req, timeout=30) as resp:
            tg_upload_photo(c, chat_id, resp.read(), caption)
        return
    except Exception as e:
        print(f"cover upload failed: {e}", flush=True)
    send_text(c, chat_id, caption + "\n(обложка не загрузилась — видимо, конверт помялся)")


# ---------- Discogs ----------

def discogs_get(c: dict, path: str, params: dict | None = None) -> dict:
    url = f"{DISCOGS_API}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    headers = {"User-Agent": DISCOGS_UA, "Accept": "application/json"}
    if c["discogs_token"]:
        headers["Authorization"] = f"Discogs token={c['discogs_token']}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def clean_artist(name: str) -> str:
    name = re.sub(r"\s*\(\d+\)$", "", (name or "").strip())
    if name.endswith(", The"):
        name = "The " + name[:-5]
    return name


def fetch_collection(c: dict) -> list[dict]:
    user = urllib.parse.quote(c["discogs_username"])
    items: list[dict] = []
    page, pages = 1, 1
    while page <= pages:
        data = discogs_get(
            c,
            f"/users/{user}/collection/folders/0/releases",
            {"page": page, "per_page": 100, "sort": "added"},
        )
        pages = int((data.get("pagination") or {}).get("pages") or 1)
        for r in data.get("releases") or []:
            bi = r.get("basic_information") or {}
            artists = [clean_artist(a.get("name", "")) for a in bi.get("artists") or []]
            items.append({
                "id": bi.get("id") or r.get("id"),
                "title": (bi.get("title") or "").strip(),
                "artists": [a for a in artists if a],
                "year": bi.get("year") or 0,
                "genres": bi.get("genres") or [],
                "styles": bi.get("styles") or [],
                "labels": [l.get("name", "") for l in bi.get("labels") or [] if l.get("name")],
                "cover": bi.get("cover_image") or "",
            })
        page += 1
        if page <= pages:
            time.sleep(1.2)
    return [i for i in items if i["title"]]


def collection(c: dict) -> list[dict]:
    try:
        if DISCOGS_CACHE.exists() and time.time() - DISCOGS_CACHE.stat().st_mtime < DISCOGS_CACHE_TTL:
            return json.loads(DISCOGS_CACHE.read_text(encoding="utf-8"))
    except Exception:
        pass
    items = fetch_collection(c)
    DATA.mkdir(parents=True, exist_ok=True)
    DISCOGS_CACHE.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
    return items


def release_details(c: dict, release_id: int) -> dict:
    try:
        d = discogs_get(c, f"/releases/{int(release_id)}")
    except Exception as e:
        print(f"release {release_id} failed: {e}", flush=True)
        return {}
    tracks = [
        (t.get("title") or "").strip()
        for t in d.get("tracklist") or []
        if (t.get("type_") or "track") == "track" and (t.get("title") or "").strip()
    ]
    return {"country": d.get("country") or "", "tracks": tracks}


# ---------- DB ----------

def db() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS players (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            score INTEGER NOT NULL DEFAULT 0,
            solved INTEGER NOT NULL DEFAULT 0,
            played INTEGER NOT NULL DEFAULT 0,
            current INTEGER,
            hints INTEGER NOT NULL DEFAULT 0,
            misses INTEGER NOT NULL DEFAULT 0,
            seen TEXT NOT NULL DEFAULT '[]'
        );
        """
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(players)").fetchall()}
    for col, decl in (
        ("cur_kind", "TEXT"),
        ("cur_data", "TEXT"),
        ("seen_discogs", "TEXT NOT NULL DEFAULT '[]'"),
        ("chat_id", "INTEGER"),
        ("notify", "INTEGER NOT NULL DEFAULT 1"),
        ("is_owner", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if col not in cols:
            conn.execute(f"ALTER TABLE players ADD COLUMN {col} {decl}")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS live_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_id INTEGER NOT NULL,
            artist TEXT NOT NULL,
            title TEXT NOT NULL,
            cover TEXT,
            started_at REAL NOT NULL,
            ended_at REAL
        );
        CREATE TABLE IF NOT EXISTS live_guesses (
            session_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            username TEXT,
            points INTEGER NOT NULL,
            at REAL NOT NULL,
            PRIMARY KEY (session_id, user_id)
        );
        """
    )
    live_cols = {r[1] for r in conn.execute("PRAGMA table_info(live_sessions)").fetchall()}
    if "cover" not in live_cols:
        conn.execute("ALTER TABLE live_sessions ADD COLUMN cover TEXT")
    conn.commit()
    return conn


def player(conn: sqlite3.Connection, user_id: int, username: str | None, chat_id: int) -> sqlite3.Row:
    conn.execute(
        "INSERT INTO players (user_id, username, chat_id) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, chat_id=excluded.chat_id",
        (user_id, username, chat_id),
    )
    conn.commit()
    return conn.execute("SELECT * FROM players WHERE user_id=?", (user_id,)).fetchone()


# ---------- matching ----------

def norm(s: str) -> str:
    s = (s or "").lower().replace("ё", "е")
    s = re.sub(r"[^\w\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return re.sub(r"^the ", "", s)


_RU_LAT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh", "з": "z",
    "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p",
    "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "ts", "ч": "ch",
    "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def translit(s: str) -> str:
    return "".join(_RU_LAT.get(ch, ch) for ch in s)


def matches_any(guess: str, keys: list[str]) -> bool:
    g = norm(guess)
    if len(g) < 2:
        return False
    variants = {g, translit(g)}
    for key in keys:
        k = norm(key)
        if not k:
            continue
        for v in variants:
            if len(k) >= 3 and k in v:
                return True
            if difflib.SequenceMatcher(None, v, k).ratio() >= 0.8:
                return True
    return False


def points_ru(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} очко"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} очка"
    return f"{n} очков"


# ---------- current record ----------

def current(p: sqlite3.Row) -> dict | None:
    """Unified view: {kind, answer_keys, title, artist, ...}."""
    if p["cur_kind"] == "discogs" and p["cur_data"]:
        d = json.loads(p["cur_data"])
        artists = [a for a in d.get("artists", []) if a.lower() not in ("various", "various artists")]
        return {
            "kind": "discogs",
            "data": d,
            "keys": [d["title"], *artists],
            "reveal": f"«{d['title']}» — {', '.join(d['artists']) or '?'}"
            + (f" ({d['year']})" if d.get("year") else ""),
            "max": DISCOGS_MAX_POINTS,
        }
    if p["current"] is not None:
        records = load_records()
        idx = int(p["current"])
        if 0 <= idx < len(records):
            rec = records[idx]
            return {
                "kind": "emoji",
                "data": rec,
                "keys": [rec["title"], *rec.get("keys", [])],
                "reveal": f"«{rec['title']}» — {rec['artist']}",
                "max": EMOJI_MAX_POINTS,
            }
    return None


def clear_current(conn: sqlite3.Connection, user_id: int) -> None:
    conn.execute(
        "UPDATE players SET current=NULL, cur_kind=NULL, cur_data=NULL WHERE user_id=?", (user_id,)
    )
    conn.commit()


# ---------- game actions ----------

def new_emoji(c: dict, conn: sqlite3.Connection, chat_id: int, p: sqlite3.Row) -> None:
    records = load_records()
    seen = set(json.loads(p["seen"] or "[]"))
    pool = [i for i in range(len(records)) if i not in seen] or list(range(len(records)))
    if len(pool) == len(records):
        seen = set()
    idx = random.choice(pool)
    seen.add(idx)
    conn.execute(
        "UPDATE players SET current=?, cur_kind='emoji', cur_data=NULL, hints=0, misses=0, "
        "played=played+1, seen=? WHERE user_id=?",
        (idx, json.dumps(sorted(seen)), p["user_id"]),
    )
    conn.commit()
    send_text(
        c,
        chat_id,
        f"{random.choice(NEEDLE)}\n\n{records[idx]['emoji']}\n\n"
        "Что за песня? Пишите название.\n"
        "/hint — подсказка · /skip — снять пластинку",
    )


def new_discogs(c: dict, conn: sqlite3.Connection, chat_id: int, p: sqlite3.Row) -> None:
    if not c["discogs_username"]:
        send_text(c, chat_id, "Коллекция Discogs ещё не подключена. Пока играем в эмодзи: /new")
        return
    try:
        items = collection(c)
    except Exception as e:
        print(f"discogs collection failed: {e}", flush=True)
        send_text(c, chat_id, "Ящик с пластинками заклинило (Discogs не отвечает). Попробуйте позже или /new.")
        return
    if not items:
        send_text(c, chat_id, "Коллекция пуста — или спрятана. /new — эмодзи-режим.")
        return
    seen = set(json.loads(p["seen_discogs"] or "[]"))
    pool = [i for i in items if i["id"] not in seen]
    if not pool:
        seen, pool = set(), items
    rec = dict(random.choice(pool))
    seen.add(rec["id"])
    conn.execute(
        "UPDATE players SET current=NULL, cur_kind='discogs', cur_data=?, hints=0, misses=0, "
        "played=played+1, seen_discogs=? WHERE user_id=?",
        (json.dumps(rec, ensure_ascii=False), json.dumps(sorted(seen)), p["user_id"]),
    )
    conn.commit()
    fmt = "сборник" if any(a.lower().startswith("various") for a in rec["artists"]) else "альбом"
    send_text(
        c,
        chat_id,
        f"{random.choice(CRATE)}\n\n"
        f"💿 В коллекции {len(items)} пластинок — достал одну наугад ({fmt}).\n"
        "Угадайте исполнителя или название альбома.\n"
        f"Без подсказок — {DISCOGS_MAX_POINTS} очков, каждая подсказка −1.\n"
        "/hint — подсказка · /skip — снять пластинку",
    )


def emoji_hint(rec: dict, hints: int) -> str:
    if hints == 0:
        return f"💿 Пластинка заела на имени исполнителя: «{rec['artist'][0]}…»"
    if hints == 1:
        return f"💿 Протёр рукавом — исполнитель: {rec['artist']}."
    return f"💿 Больше подсказок нет, только «{rec['title'][0]}…» в названии. Дальше — /skip."


def discogs_hint(c: dict, conn: sqlite3.Connection, chat_id: int, p: sqlite3.Row, d: dict) -> bool:
    """Send the next ladder hint. Returns False when hints are exhausted."""
    hints = int(p["hints"])
    if hints == 0:
        genre = ", ".join((d.get("styles") or d.get("genres") or [])[:3]) or "жанр не указан"
        year = d.get("year") or "год не указан"
        send_text(c, chat_id, f"💿 Подсказка 1: {year}, {genre}.")
        return True
    if hints in (1, 2) and "tracks" not in d:
        d.update(release_details(c, d["id"]))
        d.setdefault("tracks", [])
        conn.execute(
            "UPDATE players SET cur_data=? WHERE user_id=?",
            (json.dumps(d, ensure_ascii=False), p["user_id"]),
        )
        conn.commit()
    if hints == 1:
        label = ", ".join(d.get("labels", [])[:2]) or "без лейбла"
        country = d.get("country") or "страна неизвестна"
        send_text(c, chat_id, f"💿 Подсказка 2: лейбл {label}, {country}.")
        return True
    if hints == 2:
        title_n = norm(d["title"])
        tracks = [t for t in d.get("tracks", []) if norm(t) != title_n]
        if tracks:
            send_text(c, chat_id, f"💿 Подсказка 3: на пластинке есть трек «{random.choice(tracks)}».")
        else:
            send_text(c, chat_id, "💿 Подсказка 3: треклист стёрся от старости. Держите сразу обложку — /hint.")
        return True
    if hints == 3:
        if d.get("cover"):
            send_cover(c, chat_id, d["cover"], "💿 Подсказка 4: конверт! Теперь-то узнаете?")
        else:
            send_text(c, chat_id, "💿 Подсказка 4: обложки нет — конверт потерялся. Остаётся /skip.")
        return True
    send_text(c, chat_id, "💿 Подсказки кончились. Ещё попытка — или /skip.")
    return False


def hint(c: dict, conn: sqlite3.Connection, chat_id: int, p: sqlite3.Row) -> None:
    cur = current(p)
    if not cur:
        send_text(c, chat_id, "Пластинка не играет. /new — эмодзи, /discogs — из коллекции.")
        return
    if cur["kind"] == "emoji":
        send_text(c, chat_id, emoji_hint(cur["data"], int(p["hints"])))
        used = True
    else:
        used = discogs_hint(c, conn, chat_id, p, cur["data"])
    if used:
        conn.execute("UPDATE players SET hints=hints+1 WHERE user_id=?", (p["user_id"],))
        conn.commit()


def skip(c: dict, conn: sqlite3.Connection, chat_id: int, p: sqlite3.Row) -> None:
    cur = current(p)
    if not cur:
        send_text(c, chat_id, "Пластинка не играет. /new — эмодзи, /discogs — из коллекции.")
        return
    clear_current(conn, p["user_id"])
    again = "/discogs" if cur["kind"] == "discogs" else "/new"
    send_text(
        c,
        chat_id,
        f"📀 Снимаю пластинку… Это была {cur['reveal']}.\nНичего, в следующий раз! {again} — следующая.",
    )


def guess(c: dict, conn: sqlite3.Connection, chat_id: int, p: sqlite3.Row, text: str) -> None:
    cur = current(p)
    if not cur:
        send_text(c, chat_id, "Сейчас ничего не играет. /new — эмодзи, /discogs — из коллекции.")
        return
    if not matches_any(text, cur["keys"]):
        conn.execute("UPDATE players SET misses=misses+1 WHERE user_id=?", (p["user_id"],))
        conn.commit()
        tail = " Подсказка — /hint." if int(p["misses"]) >= 1 and int(p["hints"]) == 0 else ""
        send_text(c, chat_id, random.choice(MISS) + tail)
        return
    pts = max(1, cur["max"] - int(p["hints"]))
    conn.execute(
        "UPDATE players SET current=NULL, cur_kind=NULL, cur_data=NULL, "
        "score=score+?, solved=solved+1 WHERE user_id=?",
        (pts, p["user_id"]),
    )
    conn.commit()
    again = "/discogs" if cur["kind"] == "discogs" else "/new"
    send_text(
        c,
        chat_id,
        f"{random.choice(HIT)}\n{cur['reveal']}.\n"
        f"+{points_ru(pts)} · всего {points_ru(int(p['score']) + pts)}\n{again} — следующая пластинка.",
    )
    if cur["kind"] == "discogs" and cur["data"].get("cover") and int(p["hints"]) < 4:
        send_cover(c, chat_id, cur["data"]["cover"], "📀 Вот она, красавица.")


def top(c: dict, conn: sqlite3.Connection, chat_id: int) -> None:
    rows = conn.execute(
        "SELECT * FROM players WHERE score>0 ORDER BY score DESC, solved DESC LIMIT 10"
    ).fetchall()
    if not rows:
        send_text(c, chat_id, "Хит-парад пока пуст. Станьте первым: /new")
        return
    medals = ["🥇", "🥈", "🥉"]
    lines = ["🏆 Хит-парад:"]
    for i, r in enumerate(rows):
        name = f"@{r['username']}" if r["username"] else f"id{r['user_id']}"
        place = medals[i] if i < 3 else f"{i + 1}."
        lines.append(f"{place} {name} — {r['score']} (угадано {r['solved']})")
    send_text(c, chat_id, "\n".join(lines))


def stats(c: dict, chat_id: int, p: sqlite3.Row) -> None:
    send_text(c, chat_id, f"Ваши очки: {p['score']}\nУгадано: {p['solved']} из {p['played']}")


# ---------- live session (owner plays a real record) ----------

LIVE_FIRST_POINTS = 5
LIVE_POINTS = 3


def active_live(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM live_sessions WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1"
    ).fetchone()


def is_owner(p: sqlite3.Row) -> bool:
    return int(p["is_owner"] or 0) == 1


def menu_markup(c: dict, conn: sqlite3.Connection) -> dict:
    live = active_live(conn)
    live_btn = (
        {"text": "🔴 Живая пластинка — играет!", "callback_data": "live"}
        if live
        else {"text": "🔒 Живая пластинка — пока тишина", "callback_data": "live"}
    )
    rows = [[live_btn], [{"text": "🎲 Эмодзи-загадка", "callback_data": "emoji"}]]
    if c["discogs_username"]:
        rows.append([{"text": "📦 Пластинка из коллекции", "callback_data": "discogs"}])
    return {"inline_keyboard": rows}


def claim_owner(c: dict, conn: sqlite3.Connection, chat_id: int, p: sqlite3.Row, code: str) -> None:
    if not c["owner_claim_code"] or code.strip() != c["owner_claim_code"]:
        send_text(c, chat_id, "Такой пластинки нет в каталоге. /help")
        return
    conn.execute("UPDATE players SET is_owner=1 WHERE user_id=?", (p["user_id"],))
    conn.commit()
    send_text(
        c,
        chat_id,
        "🎩 Теперь вы ведущий.\n\n"
        "Когда по-настоящему ставите пластинку:\n"
        "/live — начать живую сессию (спрошу, что играет)\n"
        "/clue текст — подсказка всем участникам\n"
        "/stop — снять пластинку и открыть ответ",
    )


def live_start_prompt(c: dict, conn: sqlite3.Connection, chat_id: int, p: sqlite3.Row) -> None:
    if not is_owner(p):
        send_text(c, chat_id, "Живую сессию запускает только ведущий.")
        return
    live = active_live(conn)
    if live:
        send_text(c, chat_id, f"Уже играет «{live['title']}» — {live['artist']}. Сначала /stop.")
        return
    conn.execute(
        "UPDATE players SET current=NULL, cur_kind='owner_setup', cur_data=NULL WHERE user_id=?",
        (p["user_id"],),
    )
    conn.commit()
    if c["discogs_username"]:
        send_text(
            c,
            chat_id,
            "🎧 Что играет? Напишите часть названия или исполнителя — найду в коллекции.\n"
            "Или сразу: Исполнитель — Альбом\n\n"
            "Передумали — /cancel",
            reply_markup={"inline_keyboard": [[{"text": "🎲 Случайная из коллекции", "callback_data": "liverandom"}]]},
        )
        return
    send_text(
        c,
        chat_id,
        "🎧 Что играет? Напишите одним сообщением:\n"
        "Исполнитель — Альбом\n"
        "Например: Pink Floyd — The Wall\n\n"
        "Передумали — /cancel",
    )


def live_setup_text(c: dict, conn: sqlite3.Connection, chat_id: int, p: sqlite3.Row, text: str) -> None:
    parts = re.split(r"\s+[—–-]\s+", text.strip(), maxsplit=1)
    if len(parts) == 2 and all(x.strip() for x in parts):
        create_live(c, conn, chat_id, p, parts[0].strip(), parts[1].strip())
        return
    if not c["discogs_username"]:
        send_text(c, chat_id, "Нужно так: Исполнитель — Альбом (через тире с пробелами). Или /cancel")
        return
    q = norm(text)
    try:
        items = collection(c)
    except Exception as e:
        print(f"discogs collection failed: {e}", flush=True)
        send_text(c, chat_id, "Discogs не отвечает. Напишите вручную: Исполнитель — Альбом")
        return
    found = [i for i in items if q and q in norm(" ".join(i["artists"]) + " " + i["title"])]
    if not found:
        send_text(c, chat_id, "В коллекции такого не нашёл. Попробуйте иначе или: Исполнитель — Альбом")
        return
    rows = [
        [{
            "text": f"{', '.join(i['artists'])} — {i['title']}"[:60] + (f" ({i['year']})" if i.get("year") else ""),
            "callback_data": f"livepick:{i['id']}",
        }]
        for i in found[:8]
    ]
    more = f"\nПоказал 8 из {len(found)} — уточните запрос." if len(found) > 8 else ""
    send_text(c, chat_id, f"Нашёл в коллекции — какая играет?{more}", reply_markup={"inline_keyboard": rows})


def live_pick(c: dict, conn: sqlite3.Connection, chat_id: int, p: sqlite3.Row, data: str) -> None:
    if not is_owner(p) or p["cur_kind"] != "owner_setup":
        send_text(c, chat_id, "Выбор устарел. /live — начать заново.")
        return
    try:
        items = collection(c)
    except Exception:
        send_text(c, chat_id, "Discogs не отвечает. Напишите вручную: Исполнитель — Альбом")
        return
    if data == "liverandom":
        item = random.choice(items) if items else None
    else:
        rid = data.split(":", 1)[1]
        item = next((i for i in items if str(i["id"]) == rid), None)
    if not item:
        send_text(c, chat_id, "Не нашёл эту пластинку. /live — заново.")
        return
    artist = ", ".join(item["artists"]) or "?"
    if data == "liverandom":
        send_text(c, chat_id, f"🎲 Жребий пал на: {artist} — {item['title']}. Ставьте на проигрыватель!")
    create_live(c, conn, chat_id, p, artist, item["title"], item.get("cover") or "")


def create_live(
    c: dict, conn: sqlite3.Connection, chat_id: int, p: sqlite3.Row, artist: str, title: str, cover: str = ""
) -> None:
    cur = conn.execute(
        "INSERT INTO live_sessions (owner_id, artist, title, cover, started_at) VALUES (?, ?, ?, ?, ?)",
        (p["user_id"], artist, title, cover, time.time()),
    )
    conn.execute("UPDATE players SET cur_kind=NULL WHERE user_id=?", (p["user_id"],))
    conn.commit()
    session_id = int(cur.lastrowid)
    listeners = conn.execute(
        "SELECT user_id, chat_id FROM players WHERE notify=1 AND chat_id IS NOT NULL AND user_id<>?",
        (p["user_id"],),
    ).fetchall()
    sent = 0
    for r in listeners:
        try:
            send_text(
                c,
                int(r["chat_id"]),
                "🔴 Ведущий поставил настоящую пластинку! Сессия живая.\n"
                "Назовите исполнителя или альбом.\n"
                "Первому верно услышавшему — 5 очков, остальным — по 3.\n\n"
                "🎁 Победитель получит не только фрагмент играющего диска, в котором явно "
                "кроется смысл, но и, в большинстве случаев, саму пластинку!",
                reply_markup={"inline_keyboard": [[{"text": "🎧 Участвовать", "callback_data": "live"}]]},
            )
            sent += 1
        except Exception as e:
            print(f"live notify {r['user_id']} failed: {e}", flush=True)
        time.sleep(0.05)
    send_text(
        c,
        chat_id,
        f"🔴 Живая сессия №{session_id}: «{title}» — {artist}.\n"
        f"Разослал приглашение: {sent}.\n"
        "/clue текст — подсказка · /stop — снять пластинку",
    )


def live_join(c: dict, conn: sqlite3.Connection, chat_id: int, p: sqlite3.Row) -> None:
    live = active_live(conn)
    if not live:
        send_text(
            c,
            chat_id,
            "🔒 Сейчас настоящая пластинка не играет. Как только ведущий её поставит — пришлю уведомление.\n"
            "А пока — /new, эмодзи-загадка.",
        )
        return
    if int(live["owner_id"]) == int(p["user_id"]):
        send_text(c, chat_id, "Вы сами поставили эту пластинку 🙂 /clue — подсказка, /stop — снять.")
        return
    done = conn.execute(
        "SELECT points FROM live_guesses WHERE session_id=? AND user_id=?", (live["id"], p["user_id"])
    ).fetchone()
    if done:
        send_text(c, chat_id, f"Вы уже верно назвали эту пластинку (+{points_ru(int(done['points']))}). Ждём, пока ведущий снимет её.")
        return
    conn.execute(
        "UPDATE players SET current=NULL, cur_kind='live', cur_data=?, hints=0, misses=0 WHERE user_id=?",
        (str(live["id"]), p["user_id"]),
    )
    conn.commit()
    send_text(
        c,
        chat_id,
        "🎧 Вы в живой сессии. Игла на пластинке, музыка настоящая!\n"
        "Пишите исполнителя или название альбома.\n"
        "Подсказки присылает ведущий. /skip — выйти из сессии.",
    )


def live_guess(c: dict, conn: sqlite3.Connection, chat_id: int, p: sqlite3.Row, text: str) -> None:
    live = active_live(conn)
    if not live or str(live["id"]) != (p["cur_data"] or ""):
        clear_current(conn, p["user_id"])
        send_text(c, chat_id, "Эта пластинка уже снята. /start — меню.")
        return
    if not matches_any(text, [live["artist"], live["title"]]):
        send_text(c, chat_id, random.choice(MISS))
        return
    first = not conn.execute("SELECT 1 FROM live_guesses WHERE session_id=?", (live["id"],)).fetchone()
    pts = LIVE_FIRST_POINTS if first else LIVE_POINTS
    conn.execute(
        "INSERT OR IGNORE INTO live_guesses (session_id, user_id, username, points, at) VALUES (?, ?, ?, ?, ?)",
        (live["id"], p["user_id"], p["username"], pts, time.time()),
    )
    conn.execute(
        "UPDATE players SET current=NULL, cur_kind=NULL, cur_data=NULL, score=score+?, solved=solved+1, "
        "played=played+1 WHERE user_id=?",
        (pts, p["user_id"]),
    )
    conn.commit()
    send_text(
        c,
        chat_id,
        "🎉 В точку! Как такое вообще возможно? Вы — лучший! Просто гений!\n"
        f"«{live['title']}» — {live['artist']}.\n"
        f"+{points_ru(pts)} · всего {points_ru(int(p['score']) + pts)}"
        + ("\n\n🏆 Вы — победитель! Ведущий свяжется с вами насчёт пластинки." if first else ""),
    )
    owner = conn.execute("SELECT chat_id FROM players WHERE user_id=?", (live["owner_id"],)).fetchone()
    if owner and owner["chat_id"]:
        who = f"@{p['username']}" if p["username"] else f"id{p['user_id']}"
        msg = f"🎯 {html_escape(who)} верно назвал{' первым' if first else ''}: «{html_escape(text)}»."
        if first:
            msg += (
                f"\n🏆 Это победитель — "
                f"<a href=\"tg://user?id={int(p['user_id'])}\">написать ему</a>"
            )
        try:
            send_text(c, int(owner["chat_id"]), msg, parse_mode="HTML")
        except Exception as e:
            print(f"notify owner failed: {e}", flush=True)


def live_clue(c: dict, conn: sqlite3.Connection, chat_id: int, p: sqlite3.Row, clue: str) -> None:
    if not is_owner(p):
        send_text(c, chat_id, "Подсказки в живой сессии даёт ведущий.")
        return
    live = active_live(conn)
    if not live:
        send_text(c, chat_id, "Живая сессия не идёт. /live — начать.")
        return
    if not clue.strip():
        send_text(c, chat_id, "Пример: /clue британцы, 1979, двойной альбом")
        return
    rows = conn.execute(
        "SELECT chat_id FROM players WHERE cur_kind='live' AND cur_data=? AND chat_id IS NOT NULL",
        (str(live["id"]),),
    ).fetchall()
    for r in rows:
        try:
            send_text(c, int(r["chat_id"]), f"🎩 Подсказка от ведущего: {clue.strip()}")
        except Exception:
            pass
    send_text(c, chat_id, f"Подсказка ушла: {len(rows)} слушателям.")


def live_stop(c: dict, conn: sqlite3.Connection, live: sqlite3.Row, reason: str) -> None:
    conn.execute("UPDATE live_sessions SET ended_at=? WHERE id=?", (time.time(), live["id"]))
    conn.commit()
    guessed = conn.execute(
        "SELECT * FROM live_guesses WHERE session_id=? ORDER BY at", (live["id"],)
    ).fetchall()
    names = [f"@{g['username']}" if g["username"] else f"id{g['user_id']}" for g in guessed]
    reveal = f"«{live['title']}» — {live['artist']}"
    listeners = conn.execute(
        "SELECT user_id, chat_id FROM players WHERE cur_kind='live' AND cur_data=? AND chat_id IS NOT NULL",
        (str(live["id"]),),
    ).fetchall()
    cover = live["cover"] or ""
    finale = f"📀 Ведущий снял пластинку. Это была {reveal}."
    for r in listeners:
        try:
            if cover:
                send_cover(c, int(r["chat_id"]), cover, finale)
                send_text(c, int(r["chat_id"]), "/start — меню.")
            else:
                send_text(c, int(r["chat_id"]), finale + "\n/start — меню.")
        except Exception:
            pass
    conn.execute(
        "UPDATE players SET cur_kind=NULL, cur_data=NULL WHERE cur_kind='live' AND cur_data=?",
        (str(live["id"]),),
    )
    conn.commit()
    owner = conn.execute("SELECT chat_id FROM players WHERE user_id=?", (live["owner_id"],)).fetchone()
    if owner and owner["chat_id"]:
        if names:
            summary = f"🏆 Победитель: {names[0]}" + (f"\nТакже верно назвали: {', '.join(names[1:])}" if names[1:] else "")
        else:
            summary = "Верно не назвал никто."
        try:
            send_text(c, int(owner["chat_id"]), f"📀 Сессия закрыта ({reason}). {reveal}.\n{summary}")
        except Exception:
            pass


def close_stale_live(c: dict, conn: sqlite3.Connection) -> None:
    live = active_live(conn)
    if live and time.time() - float(live["started_at"]) > c["live_max_sec"]:
        live_stop(c, conn, live, "пластинка доиграла по таймеру")


def welcome(c: dict) -> str:
    return (
        f"Вас приветствуетъ «{c['bot_name']}» — шуточный бот.\n"
        "Все остальные тренировки — настоящие, а эта — for fun, или…\n\n"
        "Иногда сессия становится настоящей: ведущий ставит живую пластинку — "
        "слушайте… и считывайте информацию!\n"
        "Победитель — первый, кто верно назовёт исполнителя или альбом, — получит не только "
        "фрагмент играющего диска, в котором явно кроется смысл, но и, в большинстве случаев, "
        "саму пластинку 🎁\n\n"
        "В остальное время — эмодзи-загадки"
        + (" и пластинки из коллекции Discogs" if c["discogs_username"] else "")
        + ". Чем меньше подсказок — тем больше очков.\n\n"
        "Команды:\n"
        "/live — войти в живую сессию\n"
        "/new — эмодзи-загадка\n"
        + ("/discogs — пластинка из коллекции\n" if c["discogs_username"] else "")
        + "/hint — подсказка · /skip — снять пластинку\n"
        "/top — хит-парад · /stats — ваши очки\n"
        "/mute · /unmute — уведомления о живых сессиях"
    )


def handle_callback(c: dict, conn: sqlite3.Connection, cq: dict) -> None:
    user = cq.get("from") or {}
    chat_id = ((cq.get("message") or {}).get("chat") or {}).get("id") or user.get("id")
    if not chat_id or not user.get("id"):
        return
    data = cq.get("data") or ""
    if data == "liverandom" or data.startswith("livepick:"):
        try:
            tg_api(c, "answerCallbackQuery", {"callback_query_id": cq["id"]})
        except Exception:
            pass
        p = player(conn, int(user["id"]), user.get("username"), int(chat_id))
        live_pick(c, conn, chat_id, p, data)
        return
    locked = data == "live" and not active_live(conn)
    try:
        tg_api(
            c,
            "answerCallbackQuery",
            {
                "callback_query_id": cq["id"],
                "text": "🔒 Пластинка пока не играет — пришлю уведомление, когда ведущий её поставит."
                if locked
                else "",
                "show_alert": locked,
            },
        )
    except Exception:
        pass
    if locked:
        return
    p = player(conn, int(user["id"]), user.get("username"), int(chat_id))
    if data == "live":
        live_join(c, conn, chat_id, p)
    elif data == "emoji":
        new_emoji(c, conn, chat_id, p)
    elif data == "discogs":
        new_discogs(c, conn, chat_id, p)


def handle_update(c: dict, conn: sqlite3.Connection, update: dict) -> None:
    if update.get("callback_query"):
        handle_callback(c, conn, update["callback_query"])
        return
    msg = update.get("message") or {}
    chat = msg.get("chat") or {}
    if chat.get("type") != "private":
        return
    user = msg.get("from") or {}
    chat_id, user_id = chat.get("id"), user.get("id")
    text = (msg.get("text") or "").strip()
    if not chat_id or not user_id or not text:
        return

    p = player(conn, int(user_id), user.get("username"), int(chat_id))
    parts = text.split(maxsplit=1)
    cmd = parts[0].lower().split("@")[0]
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/start", "/help"):
        send_text(c, chat_id, welcome(c), reply_markup=menu_markup(c, conn))
    elif cmd == "/owner":
        claim_owner(c, conn, chat_id, p, arg)
    elif cmd == "/live":
        if is_owner(p) and not active_live(conn):
            live_start_prompt(c, conn, chat_id, p)
        else:
            live_join(c, conn, chat_id, p)
    elif cmd == "/cancel" and p["cur_kind"] == "owner_setup":
        clear_current(conn, p["user_id"])
        send_text(c, chat_id, "Отменено. Пластинка осталась в конверте.")
    elif cmd == "/clue":
        live_clue(c, conn, chat_id, p, arg)
    elif cmd == "/stop":
        live = active_live(conn)
        if not is_owner(p):
            send_text(c, chat_id, "Снять пластинку может только ведущий.")
        elif not live:
            send_text(c, chat_id, "Сейчас ничего не играет.")
        else:
            live_stop(c, conn, live, "вы сняли пластинку")
    elif cmd == "/mute":
        conn.execute("UPDATE players SET notify=0 WHERE user_id=?", (p["user_id"],))
        conn.commit()
        send_text(c, chat_id, "🔕 Уведомления о живых сессиях выключены. /unmute — включить.")
    elif cmd == "/unmute":
        conn.execute("UPDATE players SET notify=1 WHERE user_id=?", (p["user_id"],))
        conn.commit()
        send_text(c, chat_id, "🔔 Буду сообщать, когда ведущий ставит настоящую пластинку.")
    elif p["cur_kind"] == "owner_setup" and not cmd.startswith("/"):
        live_setup_text(c, conn, chat_id, p, text)
    elif p["cur_kind"] == "live" and cmd == "/skip":
        clear_current(conn, p["user_id"])
        send_text(c, chat_id, "Вышли из живой сессии. Ответ пришлю, если вернётесь до конца — /live.")
    elif p["cur_kind"] == "live" and cmd == "/hint":
        send_text(c, chat_id, "В живой сессии подсказки даёт ведущий — ждите 🎩")
    elif p["cur_kind"] == "live" and not cmd.startswith("/"):
        live_guess(c, conn, chat_id, p, text)
    elif cmd in ("/new", "/play"):
        new_emoji(c, conn, chat_id, p)
    elif cmd in ("/discogs", "/crate"):
        new_discogs(c, conn, chat_id, p)
    elif cmd == "/hint":
        hint(c, conn, chat_id, p)
    elif cmd == "/skip":
        skip(c, conn, chat_id, p)
    elif cmd == "/top":
        top(c, conn, chat_id)
    elif cmd == "/stats":
        stats(c, chat_id, p)
    elif cmd.startswith("/"):
        send_text(c, chat_id, "Такой пластинки нет в каталоге. /help")
    else:
        guess(c, conn, chat_id, p, text)


def main() -> None:
    c = cfg()
    conn = db()
    offset = 0
    print(
        f"vinyl-bot started, records={len(load_records())}, discogs={c['discogs_username'] or '-'}",
        flush=True,
    )
    while True:
        try:
            close_stale_live(c, conn)
            data = tg_api(
                c,
                "getUpdates",
                {"offset": offset, "timeout": 25, "allowed_updates": ["message", "callback_query"]},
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
