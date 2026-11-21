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
import hmac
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
REPORT_READ_KEY = os.environ.get("REPORT_READ_KEY", "")
REPORT_KEY = "digest_report:v1"
RECENT_VIDEOS_COUNT = 5


def redis_command(*args, timeout=10):
    if not UPSTASH_URL or not UPSTASH_TOKEN:
        return None
    resp = requests.post(UPSTASH_URL, headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
                          json=list(args), timeout=timeout)
    resp.raise_for_status()
    return resp.json().get("result")


def get_snapshot(key, timeout=10):
    raw = redis_command("GET", key, timeout=timeout)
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
        by_id = {item["id"]: item for item in stats_data.get("items", [])}
        for video_id in video_ids:
            if video_id in by_id:
                videos[video_id] = {
                    "title": video_titles.get(video_id, "?"),
                    "views": int(by_id[video_id]["statistics"].get("viewCount", 0)),
                }

    return {"channel_id": channel_id, "title": title, "subs": subs, "videos": videos}


def build_digest():
    lines = [f"☀️ Утренняя сводка по каналам — {datetime.now(timezone.utc).strftime('%d.%m.%Y')}\n"]
    errors = []

    channels = []
    collected_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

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
        report_videos = []
        for vid, vdata in current["videos"].items():
            prev_views = prev_videos.get(vid, {}).get("views", vdata["views"])
            views_delta = vdata["views"] - prev_views
            report_videos.append({
                "id": vid, "title": vdata["title"], "views": vdata["views"],
                "delta": views_delta if "views" in prev_videos.get(vid, {}) else None,
            })
            vsign = "+" if views_delta >= 0 else ""
            short_title = vdata["title"][:50] + ("…" if len(vdata["title"]) > 50 else "")
            lines.append(f"  • {short_title}: {vdata['views']:,} ({vsign}{views_delta})".replace(",", " "))
        lines.append("")

        channels.append({
            "id": current["channel_id"], "title": current["title"], "subscribers": current["subs"],
            "delta": subs_delta if "subs" in previous else None,
            "previous_at": previous.get("collected_at"), "videos": report_videos,
        })
        save_snapshot(snap_key, {**current, "collected_at": collected_at})

    if errors:
        lines.append("⚠️ Не удалось проверить:")
        lines.extend(f"  {e}" for e in errors)

    return "\n".join(lines), {
        "version": 1, "collected_at": collected_at, "failed_channels": len(errors), "channels": channels,
    }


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
        text, report = build_digest()
        telegram_send_message(text)
        if REPORT_READ_KEY and report["channels"]:
            try:
                redis_command("SET", REPORT_KEY, json.dumps(report, ensure_ascii=False), timeout=2)
            except requests.RequestException:
                app.logger.warning("Could not cache the analytics report")
        return jsonify({"ok": True, "sent": text})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

@app.get("/api/report")
def read_report():
    if not REPORT_READ_KEY:
        return report_response({"error": "report_disabled"}, 404)
    expected = ("Bearer " + REPORT_READ_KEY).encode()
    supplied = request.headers.get("Authorization", "").encode()
    if not hmac.compare_digest(supplied, expected):
        return report_response({"error": "unauthorized"}, 401)
    try:
        report = get_snapshot(REPORT_KEY, timeout=5)
    except requests.RequestException:
        return report_response({"error": "report_unavailable"}, 503)
    if not report:
        return report_response({"error": "report_pending"}, 404)
    return report_response(report, 200)


def report_response(payload, status):
    response = jsonify(payload)
    response.status_code = status
    response.headers["Cache-Control"] = "private, no-store"
    return response
