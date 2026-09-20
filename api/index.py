"""
Ежедневная сводка по всем твоим YouTube-каналам — прирост подписчиков и просмотры
недавних видео, одним сообщением в Telegram каждое утро.

Переменные окружения (в панели Vercel):
  YOUTUBE_API_KEY           — можно тот же ключ, что и в остальных инструментах, или
                               отдельный, если не хочешь делить квоту
  TELEGRAM_TOKEN            — токен бота, которому присылать сводку (можно рабочий бот)
  TELEGRAM_CHAT_ID          — твой числовой chat ID
  UPSTASH_REDIS_REST_URL    — можно ту же базу, что у других инструментов
  UPSTASH_REDIS_REST_TOKEN
  DIGEST_SECRET             — придуманный тобой пароль для защиты адреса
  MY_CHANNELS               — твои каналы через запятую: ссылки, @хэндлы или просто имена
                               например: "@KlangTrance,@FollowMeDeep,ElariaTrance"
"""

import os
import re
import json
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime, timedelta, timezone
import requests
from flask import Flask, request, jsonify

app = Flask(__name__)

YOUTUBE_API_KEY = os.environ.get("YOUTUBE_API_KEY", "")
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
DIGEST_SECRET = os.environ.get("DIGEST_SECRET", "")
UPSTASH_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
UPSTASH_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
MY_CHANNELS = [c.strip() for c in os.environ.get("MY_CHANNELS", "").split(",") if c.strip()]
RECENT_VIDEOS_COUNT = 5


def redis_command(*args):
    if not UPSTASH_URL or not UPSTASH_TOKEN:
        return None
    resp = requests.post(UPSTASH_URL, headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
                          json=list(args), timeout=10)
    resp.raise_for_status()
    return resp.json().get("result")


def get_snapshot(key):
    raw = redis_command("GET", key)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def save_snapshot(key, value):
    redis_command("SET", key, json.dumps(value, ensure_ascii=False))


def api_get(endpoint, params):
    url = f"https://www.googleapis.com/youtube/v3/{endpoint}?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(url, timeout=20) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode())
            reason = body.get("error", {}).get("message", str(e))
        except Exception:
            reason = str(e)
        raise RuntimeError(f"YouTube API вернул ошибку ({e.code}): {reason}")


def extract_channel_identifier(url):
    """Понимает и /channel/UC..., и /@handle, и просто вставленный хэндл без ссылки."""
    url = url.strip()
    if "/channel/" in url:
        return "id", url.split("/channel/")[-1].split("?")[0].split("/")[0]
    if "/@" in url:
        return "handle", url.split("/@")[-1].split("?")[0].split("/")[0]
    if url.startswith("@"):
        return "handle", url[1:]
    return "handle", url


def fetch_channel_snapshot(identifier):
    kind, value = extract_channel_identifier(identifier)
    params = {"part": "snippet,statistics,contentDetails", "key": YOUTUBE_API_KEY}
    if kind == "id":
        params["id"] = value
    else:
        params["forHandle"] = f"@{value}"
    data = api_get("channels", params)
    if not data.get("items"):
        raise RuntimeError(f"Канал не найден: {identifier}")
    channel = data["items"][0]
    channel_id = channel["id"]
    title = channel["snippet"]["title"]
    subs = int(channel.get("statistics", {}).get("subscriberCount", 0))
    uploads_playlist = channel["contentDetails"]["relatedPlaylists"]["uploads"]

    playlist_data = api_get("playlistItems", {"part": "snippet", "playlistId": uploads_playlist,
                                                "maxResults": RECENT_VIDEOS_COUNT, "key": YOUTUBE_API_KEY})
    video_items = playlist_data.get("items", [])
    video_ids = [it["snippet"]["resourceId"]["videoId"] for it in video_items]
    video_titles = {it["snippet"]["resourceId"]["videoId"]: it["snippet"]["title"] for it in video_items}

    videos = {}
    if video_ids:
        stats_data = api_get("videos", {"part": "statistics", "id": ",".join(video_ids), "key": YOUTUBE_API_KEY})
        for item in stats_data.get("items", []):
            videos[item["id"]] = {
                "title": video_titles.get(item["id"], "?"),
                "views": int(item["statistics"].get("viewCount", 0)),
            }

    return {"channel_id": channel_id, "title": title, "subs": subs, "videos": videos}


def build_digest():
    lines = [f"☀️ Утренняя сводка по каналам — {datetime.now(timezone.utc).strftime('%d.%m.%Y')}\n"]
    errors = []

    for identifier in MY_CHANNELS:
        try:
            current = fetch_channel_snapshot(identifier)
        except Exception as e:
            errors.append(f"{identifier}: {e}")
            continue

        snap_key = f"digest_snapshot:{current['channel_id']}"
        previous = get_snapshot(snap_key) or {}

        subs_delta = current["subs"] - previous.get("subs", current["subs"])
        sign = "+" if subs_delta >= 0 else ""
        lines.append(f"📺 {current['title']}")
        lines.append(f"Подписчиков: {current['subs']:,} ({sign}{subs_delta} за день)".replace(",", " "))

        prev_videos = previous.get("videos", {})
        for vid, vdata in current["videos"].items():
            prev_views = prev_videos.get(vid, {}).get("views", vdata["views"])
            views_delta = vdata["views"] - prev_views
            vsign = "+" if views_delta >= 0 else ""
            short_title = vdata["title"][:50] + ("…" if len(vdata["title"]) > 50 else "")
            lines.append(f"  • {short_title}: {vdata['views']:,} ({vsign}{views_delta})".replace(",", " "))
        lines.append("")

        save_snapshot(snap_key, current)

    if errors:
        lines.append("⚠️ Не удалось проверить:")
        lines.extend(f"  {e}" for e in errors)

    return "\n".join(lines)


def telegram_send_message(text):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    max_len = 4000
    chunks = [text[i:i + max_len] for i in range(0, len(text), max_len)] or [""]
    for chunk in chunks:
        resp = requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": chunk}, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram отклонил сообщение: {data.get('description', data)}")


@app.route("/", methods=["GET", "POST"])
@app.route("/api/digest", methods=["GET", "POST"])
def digest():
    secret = request.args.get("secret", "")
    if not DIGEST_SECRET or secret != DIGEST_SECRET:
        return jsonify({"error": "Неверный или отсутствующий secret"}), 401
    if not MY_CHANNELS:
        return jsonify({"error": "Не заданы каналы в MY_CHANNELS"}), 400
    try:
        text = build_digest()
        telegram_send_message(text)
        return jsonify({"ok": True, "sent": text})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
