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
import uuid
from zoneinfo import ZoneInfo
from concurrent.futures import ThreadPoolExecutor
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
MILESTONE_STATE_KEY = "digest_milestones:v1"
MILESTONE_LOCK_KEY = "digest_milestones:lock:v1"
MILESTONE_VIEWS = (100, 500, 1000)
MILESTONE_RECENT_VIDEOS = 20
MILESTONE_VIDEO_DAYS = 30
MILESTONE_SUBSCRIBER_CEILING = 1000
LOCAL_TZ = ZoneInfo("Asia/Yekaterinburg")


def redis_command(*args, timeout=10):
    if not UPSTASH_URL or not UPSTASH_TOKEN:
        return None
    resp = requests.post(UPSTASH_URL, headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
                          json=list(args), timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    if "error" in data or "result" not in data:
        raise RuntimeError("Redis command failed")
    return data["result"]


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


def api_get(endpoint, params, timeout=20):
    url = f"https://www.googleapis.com/youtube/v3/{endpoint}?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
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
    # A bare canonical YouTube channel ID is not a handle. Preserve explicit
    # @handles even if they happen to look like channel IDs.
    if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", url):
        return "id", url
    return "handle", url


def fetch_channel_snapshot(identifier, recent_count=RECENT_VIDEOS_COUNT, api_timeout=20):
    kind, value = extract_channel_identifier(identifier)
    params = {"part": "snippet,statistics,contentDetails", "key": YOUTUBE_API_KEY}
    if kind == "id":
        params["id"] = value
    else:
        params["forHandle"] = f"@{value}"
    data = api_get("channels", params, timeout=api_timeout)
    if not data.get("items"):
        raise RuntimeError(f"Канал не найден: {identifier}")
    channel = data["items"][0]
    channel_id = channel["id"]
    title = channel["snippet"]["title"]
    stats = channel.get("statistics", {})
    subs = int(stats.get("subscriberCount", 0))
    subs_hidden = bool(stats.get("hiddenSubscriberCount") or "subscriberCount" not in stats)
    uploads_playlist = channel["contentDetails"]["relatedPlaylists"]["uploads"]

    playlist_data = api_get("playlistItems", {"part": "snippet", "playlistId": uploads_playlist,
                                                "maxResults": recent_count, "key": YOUTUBE_API_KEY}, timeout=api_timeout)
    video_items = playlist_data.get("items", [])
    video_ids = [it["snippet"]["resourceId"]["videoId"] for it in video_items]
    video_titles = {it["snippet"]["resourceId"]["videoId"]: it["snippet"]["title"] for it in video_items}

    videos = {}
    if video_ids:
        stats_data = api_get("videos", {"part": "statistics,snippet,status", "id": ",".join(video_ids), "key": YOUTUBE_API_KEY}, timeout=api_timeout)
        by_id = {item["id"]: item for item in stats_data.get("items", [])}
        for video_id in video_ids:
            if video_id in by_id:
                videos[video_id] = {
                    "title": video_titles.get(video_id, "?"),
                    "views": int(by_id[video_id]["statistics"].get("viewCount", 0)),
                    "published_at": by_id[video_id].get("snippet", {}).get("publishedAt"),
                    "public": by_id[video_id].get("status", {}).get("privacyStatus") == "public",
                }

    return {"channel_id": channel_id, "title": title, "subs": subs,
            "subs_hidden": subs_hidden, "videos": videos}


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
        subs_suffix = f"{sign}{subs_delta} с прошлого замера" if "subs" in previous else "первый замер"
        lines.append(f"Подписчиков: {current['subs']:,} ({subs_suffix})".replace(",", " "))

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
            views_suffix = f"{vsign}{views_delta}" if "views" in prev_videos.get(vid, {}) else "первый замер"
            lines.append(f"  • {short_title}: {vdata['views']:,} ({views_suffix})".replace(",", " "))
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


def telegram_send_message(text, timeout=30):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    max_len = 4000
    chunks = [text[i:i + max_len] for i in range(0, len(text), max_len)] or [""]
    for chunk in chunks:
        resp = requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": chunk}, timeout=timeout)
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

# Independent daytime milestone snapshots. The morning digest retains its own
# baseline. The first successful scan is deliberately silent, including after
# adding new channels; public counts cannot identify individual subscribers.

def milestone_datetime(value):
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc) if dt.tzinfo else None
    except (ValueError, TypeError):
        return None


def milestone_transition(current, previous, now):
    """Pure transition: new high-water subscriber count and crossed view
    thresholds. Never backfill already attained milestones at first scan.
    Only channels first observed below 1000 public subscribers are tracked.
    A channel reaching 1000 gets its final milestone and then retires."""
    old = previous if isinstance(previous, dict) else None
    subs = current.get("subs")
    hidden = current.get("subs_hidden", True)
    valid_subs = isinstance(subs, int) and not hidden and subs >= 0
    known = old is not None and old.get("eligible") is not None
    eligible = old["eligible"] if known else (subs < MILESTONE_SUBSCRIBER_CEILING if valid_subs else None)
    active = eligible is True
    old_high = old.get("max_subs", subs) if known else subs
    if not isinstance(old_high, int):
        old_high = subs if valid_subs else 0
    high = max(old_high, subs) if valid_subs else old_high
    events = []
    if known and active and valid_subs and subs > old_high:
        events.append({"kind": "subs", "title": str(current["title"])[:100], "count": subs,
                       "increase": subs - old_high,
                       "first": old_high == 0 and subs == 1})
    prior_at = milestone_datetime(old.get("checked_at")) if old else None
    tracked = old.get("videos", {}) if old else {}
    new_videos = {}
    cutoff = now - timedelta(days=MILESTONE_VIDEO_DAYS)
    for vid, info in current.get("videos", {}).items():
        published = milestone_datetime(info.get("published_at"))
        views = info.get("views")
        if not (info.get("public") and published and cutoff <= published <= now
                and isinstance(views, int) and views >= 0):
            continue
        prev = tracked.get(vid)
        if isinstance(prev, dict):
            previous_peak = max(0, int(prev.get("peak", 0)))
        else:
            # Newly published since prior scan: count thresholds actually
            # reached. Existing untracked uploads establish a silent baseline.
            previous_peak = 0 if known and prior_at and published >= prior_at else views
        reached = [t for t in MILESTONE_VIEWS if previous_peak < t <= views]
        if known and active and reached:
            events.append({"kind": "views", "title": str(current["title"])[:100],
                           "video": str(info.get("title", "?"))[:100],
                           "id": vid, "views": views, "threshold": reached[-1],
                           "crossed": reached})
        new_videos[vid] = {"peak": max(previous_peak, views),
                           "published_at": info["published_at"]}
    for vid, info in tracked.items():
        p = milestone_datetime(info.get("published_at")) if isinstance(info, dict) else None
        if vid not in new_videos and p and p >= cutoff:
            new_videos[vid] = info
    new_videos = dict(sorted(new_videos.items(),
                             key=lambda item: item[1]["published_at"], reverse=True)[:60])
    retired = active and valid_subs and subs >= MILESTONE_SUBSCRIBER_CEILING
    return {"eligible": False if retired else eligible,
            "max_subs": high if valid_subs or known else None,
            "checked_at": now.isoformat(),
            "videos": new_videos}, events


def milestone_format(events):
    lines = ["🎉 Новые достижения на YouTube"]
    for event in events:
        if event["kind"] == "subs":
            if event["first"]:
                lines.append(f"✨ {event['title']}: первый подписчик!")
            else:
                lines.append(f"👤 {event['title']}: {event['count']:,} подписчиков, +{event['increase']} к предыдущему максимуму".replace(",", " "))
        else:
            lines.append(f"🚀 {event['title']}: {event['threshold']:,} просмотров!\n"
                         f"{event['video']} — сейчас {event['views']:,}\n"
                         f"https://youtu.be/{event['id']}".replace(",", " "))
    return "\n\n".join(lines)


def milestone_error(e):
    text = str(e)
    for token in (YOUTUBE_API_KEY, TELEGRAM_TOKEN, UPSTASH_TOKEN, DIGEST_SECRET, REPORT_READ_KEY, TELEGRAM_CHAT_ID):
        if token:
            text = text.replace(token, "[скрыто]")
    return text[:250]


class MilestoneRejected(RuntimeError):
    """Telegram conclusively rejected the message; retry the saved batch."""


def telegram_send_milestone(text):
    if len(text) > 3900:
        raise ValueError("milestone message exceeds safe maximum")
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    resp = requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": text,
                                    "disable_web_page_preview": True}, timeout=3)
    # A Telegram JSON response with ok=false is a confirmed rejection.
    # A timeout/transport error, 5xx or malformed response is ambiguous.
    if resp.status_code < 500:
        try:
            data = resp.json()
        except ValueError:
            resp.raise_for_status()
            raise RuntimeError("Unexpected Telegram response")
        if data.get("ok") is False:
            raise MilestoneRejected("Telegram rejected milestone message")
        resp.raise_for_status()
        if data.get("ok") is True:
            return
    resp.raise_for_status()
    raise RuntimeError("Unexpected Telegram response")


def milestone_batch(events):
    # One message per run, retain overflow for future scans; never cut a line.
    n = 0
    for i in range(1, len(events) + 1):
        if len(milestone_format(events[:i])) > 3600:
            break
        n = i
    return events[:n], events[n:]


def save_milestone_state(state):
    if redis_command("SET", MILESTONE_STATE_KEY,
                     json.dumps(state, ensure_ascii=False), timeout=3) != "OK":
        raise RuntimeError("Could not save milestone state")


def run_milestones(now=None):
    now = now or datetime.now(timezone.utc)
    if not 9 <= now.astimezone(LOCAL_TZ).hour <= 21:
        return {"ok": True, "skipped": "quiet_hours", "alerts": 0}
    if not (UPSTASH_URL and UPSTASH_TOKEN and YOUTUBE_API_KEY and TELEGRAM_TOKEN and TELEGRAM_CHAT_ID and MY_CHANNELS):
        return {"ok": False, "error": "missing_configuration"}
    lock = uuid.uuid4().hex
    if redis_command("SET", MILESTONE_LOCK_KEY, lock, "NX", "EX", 120, timeout=2) != "OK":
        return {"ok": True, "skipped": "already_running", "alerts": 0}
    try:
        raw = redis_command("GET", MILESTONE_STATE_KEY, timeout=2)
        if raw:
            state = json.loads(raw)
            if not isinstance(state, dict) or not isinstance(state.get("channels"), dict):
                raise ValueError("invalid_milestone_state")
        else:
            state = {"version": 1, "channels": {}}
        channels = dict(state["channels"])
        pending = state.get("pending", [])
        if not isinstance(pending, list):
            raise ValueError("invalid_milestone_pending")
        # A previous sending attempt without confirmation is ambiguous.
        # Never resend it automatically (it may already be visible in Telegram).
        errors = ["previous_milestone_delivery_uncertain"] if state.get("inflight") else []
        events, checked = list(pending), 0
        seen = set()
        def snapshot(identifier):
            try:
                return fetch_channel_snapshot(identifier, recent_count=MILESTONE_RECENT_VIDEOS, api_timeout=3), None
            except Exception as e:
                return None, milestone_error(e)
        with ThreadPoolExecutor(max_workers=12) as pool:
            observations = list(pool.map(snapshot, MY_CHANNELS))
        for current, error in observations:
            if error is not None:
                errors.append(error)
                continue
            try:
                cid = current["channel_id"]
                if cid in seen:
                    continue
                seen.add(cid)
                entry, new_events = milestone_transition(current, channels.get(cid), now)
                channels[cid] = entry
                checked += 1
                events.extend(new_events)
            except Exception as e:
                errors.append(milestone_error(e))
        # Commit new high watermarks plus a pending queue before making
        # any external send. Mark the intended batch inflight atomically:
        # a crash or network timeout never replays an ambiguous delivery.
        batch, rest = milestone_batch(events)
        next_state = {"version": 1, "channels": channels, "pending": rest,
                      "inflight": batch}
        if checked or events or state.get("inflight"):
            save_milestone_state(next_state)
        sent = 0
        if batch:
            try:
                telegram_send_milestone(milestone_format(batch))
            except MilestoneRejected as e:
                next_state["pending"] = batch + rest
                next_state["inflight"] = []
                save_milestone_state(next_state)
                errors.append(milestone_error(e))
            except Exception:
                # Do not expose URL/token or retry an uncertain delivery.
                # Preserve all unsent pending events, log the uncertain batch.
                errors.append("milestone_delivery_uncertain")
            else:
                sent = len(batch)
                next_state["inflight"] = []
                save_milestone_state(next_state)
        return {"ok": not errors, "checked_channels": checked, "alerts": sent,
                "pending_alerts": len(next_state["pending"]),
                "baseline_created": not bool(raw), "errors": errors}
    finally:
        # Release only this invocation's lock; another invocation could have
        # acquired it after expiry.
        try:
            redis_command("EVAL", "if redis.call('GET',KEYS[1])==ARGV[1] then return redis.call('DEL',KEYS[1]) else return 0 end",
                          1, MILESTONE_LOCK_KEY, lock, timeout=2)
        except Exception:
            app.logger.warning("Milestone lock release unavailable; it will expire")


@app.route("/api/milestones", methods=["GET", "POST"])
def milestones():
    secret = request.args.get("secret", "")
    if not DIGEST_SECRET or not hmac.compare_digest(secret.encode(), DIGEST_SECRET.encode()):
        return jsonify({"error": "Неверный или отсутствующий secret"}), 401
    try:
        result = run_milestones()
        return jsonify(result), 200 if result.get("ok") else 503
    except Exception as e:
        return jsonify({"ok": False, "error": milestone_error(e)}), 500
