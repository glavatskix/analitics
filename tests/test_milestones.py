"""Offline regression harness; no real YouTube, Redis, or Telegram requests."""
import json
import sys
import types
import unittest
from unittest.mock import patch
from pathlib import Path
from datetime import datetime, timedelta, timezone

# The harness works even without production deps installed.
flask = types.ModuleType("flask")
class Response:
    def __init__(self, value):
        self.value = value
        self.status_code = 200
        self.headers = {}
class Flask:
    def __init__(self, *args):
        self.routes = {}
        self.logger = types.SimpleNamespace(warning=lambda *a: None)
    def route(self, path, methods=None):
        def decorate(f):
            self.routes[path] = f
            return f
        return decorate
    def get(self, path):
        return self.route(path, ["GET"])
flask.Flask = Flask
flask.request = types.SimpleNamespace(args={}, headers={})
flask.jsonify = Response
requests = types.ModuleType("requests")
requests.RequestException = type("RequestException", (Exception,), {})
def prohibited(*a, **k):
    raise AssertionError("Unexpected network")
requests.post = prohibited
sys.modules["flask"] = flask
sys.modules["requests"] = requests
source = globals().get("SOURCE")
if source is None:
    source = (Path(__file__).resolve().parents[1] / "api" / "index.py").read_text()
m = types.ModuleType("analytics_under_test")
exec(compile(source, "api/index.py", "exec"), m.__dict__)
m.urllib.request.urlopen = prohibited
now = datetime(2026, 12, 24, 4, 0, tzinfo=timezone.utc) # 09:00 Yekaterinburg
later = now + timedelta(hours=3)

def video(views=30, days=1, public=True, published=None, title="Demo"):
    return {"title": title, "views": views, "public": public,
            "published_at": (published or now-timedelta(days=days)).isoformat()}

def snap(subs=0, videos=None, hidden=False, cid="test", title="Example"):
    return {"channel_id": cid, "title": title, "subs": subs,
            "subs_hidden": hidden, "videos": videos or {}}

class ApiTests(unittest.TestCase):
    def test_raw_channel_id_and_previous_identifier_forms(self):
        cid = "UC" + "Ab9_-" * 4 + "X7"
        self.assertEqual(len(cid), 24)
        forms = {
            cid: ("id", cid),
            "  " + cid + "  ": ("id", cid),
            "https://www.youtube.com/channel/" + cid + "/videos?x=1": ("id", cid),
            "https://www.youtube.com/@MyChannel/videos?x=1": ("handle", "MyChannel"),
            "@MyChannel": ("handle", "MyChannel"),
            "MyChannel": ("handle", "MyChannel"),
            "@" + cid: ("handle", cid),
            "UC123": ("handle", "UC123"),
        }
        for value, expected in forms.items():
            with self.subTest(value=value):
                self.assertEqual(m.extract_channel_identifier(value), expected)

    def test_nine_bare_ids_digest_uses_id_not_forHandle(self):
        # Synthetic IDs, no real channels or external calls in the public repo.
        ids = ["UC" + str(i) * 22 for i in range(1, 10)]
        lookups, saved = [], []
        def fake_api(endpoint, params, timeout=20):
            if endpoint == "channels":
                self.assertIn("id", params)
                self.assertNotIn("forHandle", params)
                cid = params["id"]
                self.assertIn(cid, ids)
                lookups.append(cid)
                return {"items": [{"id": cid, "snippet": {"title": "Channel " + cid[-1]},
                    "statistics": {"subscriberCount": "42"},
                    "contentDetails": {"relatedPlaylists": {"uploads": "uploads-" + cid}}}]}
            if endpoint == "playlistItems":
                return {"items": []}
            raise AssertionError(endpoint)
        with patch.object(m, "MY_CHANNELS", ids), patch.object(m, "api_get", side_effect=fake_api), \
             patch.object(m, "get_snapshot", return_value=None), \
             patch.object(m, "save_snapshot", side_effect=lambda key, value: saved.append(key)):
            digest, report = m.build_digest()
        self.assertEqual(lookups, ids)
        self.assertEqual(report["failed_channels"], 0)
        self.assertEqual(len(report["channels"]), 9)
        self.assertEqual(len(saved), 9)
        self.assertNotIn("Не удалось проверить", digest)

    def test_fetch_metadata_exact_parts_and_hidden_count(self):
        calls=[]
        def fake_api(endpoint,params,timeout=20):
            calls.append((endpoint,params,timeout))
            if endpoint=="channels":
                return {"items":[{"id":"test","snippet":{"title":"Demo"},"statistics":{"hiddenSubscriberCount":True},
                       "contentDetails":{"relatedPlaylists":{"uploads":"uploads"}}}]}
            if endpoint=="playlistItems":
                return {"items":[{"snippet":{"title":"Unlisted","resourceId":{"videoId":"v"}}},
                                 {"snippet":{"title":"Removed","resourceId":{"videoId":"gone"}}}]}
            if endpoint=="videos":
                return {"items":[{"id":"v","statistics":{"viewCount":"120"},"snippet":{"publishedAt":now.isoformat()},
                        "status":{"privacyStatus":"unlisted"}}]}
            raise AssertionError(endpoint)
        with patch.object(m,"api_get",side_effect=fake_api):
            result=m.fetch_channel_snapshot("https://www.youtube.com/channel/test",recent_count=20,api_timeout=3)
        self.assertTrue(result["subs_hidden"])
        self.assertFalse(result["videos"]["v"]["public"])
        self.assertEqual(result["videos"]["v"]["views"],120)
        self.assertNotIn("gone", result["videos"])
        self.assertEqual(calls[0][1]["id"],"test")
        self.assertEqual(calls[1][1]["maxResults"],20)
        self.assertEqual(calls[2][1]["part"],"statistics,snippet,status")
        self.assertEqual([x[2] for x in calls],[3,3,3])
    def test_redis_error_envelope_is_not_silently_accepted(self):
        response=types.SimpleNamespace(raise_for_status=lambda: None,json=lambda: {"error":"bad"})
        with patch.multiple(m,UPSTASH_URL="fake",UPSTASH_TOKEN="x"),patch.object(m.requests,"post",return_value=response):
            with self.assertRaises(RuntimeError): m.redis_command("SET","test","value")
    def test_telegram_explicit_rejection_and_transport_ambiguity(self):
        with patch.multiple(m,TELEGRAM_TOKEN="secret",TELEGRAM_CHAT_ID="chat"),patch.object(m.requests,"post") as post:
            post.return_value=types.SimpleNamespace(status_code=429,json=lambda:{"ok":False},
                            raise_for_status=lambda:None)
            with self.assertRaises(m.MilestoneRejected): m.telegram_send_milestone("Example")
            post.side_effect=TimeoutError("timeout")
            with self.assertRaises(TimeoutError): m.telegram_send_milestone("Example")

class TransitionTests(unittest.TestCase):
    def test_baseline_silent_all_old_thresholds(self):
        state, events = m.milestone_transition(snap(9, {"v":video(1500)}), None, now)
        self.assertEqual(events, [])
        self.assertEqual(state["videos"]["v"]["peak"], 1500)
        self.assertEqual(state["max_subs"], 9)
        self.assertTrue(state["eligible"])
    def test_subscriber_high_water(self):
        start, _ = m.milestone_transition(snap(0), None, now)
        next_state, events = m.milestone_transition(snap(1), start, later)
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]["first"])
        s, e = m.milestone_transition(snap(0), next_state, later)
        self.assertEqual(e, [])
        s, e = m.milestone_transition(snap(1), s, later)
        self.assertEqual(e, [])
        _, e = m.milestone_transition(snap(3), s, later)
        self.assertEqual(e[0]["increase"], 2)
    def test_threshold_jump_highest_and_repeats(self):
        start, _ = m.milestone_transition(snap(5, {"v":video(99)}), None, now)
        s, e = m.milestone_transition(snap(5, {"v":video(730)}), start, later)
        self.assertEqual([(x["kind"],x["threshold"]) for x in e],[("views",500)])
        self.assertEqual(e[0]["crossed"],[100,500])
        s,e=m.milestone_transition(snap(5, {"v":video(480)}),s,later)
        self.assertEqual(e,[])
        s,e=m.milestone_transition(snap(5, {"v":video(750)}),s,later)
        self.assertEqual(e,[])
        _,e=m.milestone_transition(snap(5, {"v":video(1000)}),s,later)
        self.assertEqual(e[0]["threshold"],1000)
    def test_new_video_vs_older_untracked_or_private(self):
        start,_=m.milestone_transition(snap(7),None,now)
        _,e=m.milestone_transition(snap(7,{
          "new":video(1200,published=now+timedelta(minutes=1)),
          "older":video(1500), "private":video(2500,public=False,published=now),
          "future":video(1500,published=later+timedelta(hours=1)),
          "old":video(1000,days=31)}),start,later)
        self.assertEqual([(x["id"],x["threshold"]) for x in e],[("new",1000)])
    def test_large_and_retiring_channels(self):
        initial,_=m.milestone_transition(snap(1500,{"v":video(10)}),None,now)
        _,e=m.milestone_transition(snap(1550,{"v":video(150)}),initial,later)
        self.assertEqual(e,[])
        initial,_=m.milestone_transition(snap(999),None,now)
        s,e=m.milestone_transition(snap(1000),initial,later)
        self.assertEqual(e[0]["count"],1000)
        self.assertFalse(s["eligible"])
        _,e=m.milestone_transition(snap(1010),s,later+timedelta(hours=3))
        self.assertEqual(e,[])
    def test_hidden_subscribers_then_first_visible_silent(self):
        s,e=m.milestone_transition(snap(0,hidden=True),None,now)
        self.assertIsNone(s["eligible"])
        self.assertEqual(e,[])
        s,e=m.milestone_transition(snap(23,{"v":video(900,published=now)},hidden=False),s,later)
        self.assertTrue(s["eligible"])
        self.assertEqual(e,[])
        _,e=m.milestone_transition(snap(24,{"v":video(1000,published=now)},hidden=True),s,later)
        self.assertEqual([x["kind"] for x in e],["views"])
    def test_prune_old_snapshot_and_preserve_missing_recent(self):
        s,_=m.milestone_transition(snap(7,{"v":video(101),"old":video(1000,days=29)}),None,now)
        s,e=m.milestone_transition(snap(7),s,now+timedelta(days=2))
        self.assertIn("v",s["videos"])
        self.assertNotIn("old",s["videos"])
        _,e=m.milestone_transition(snap(7,{"v":video(600)}),s,now+timedelta(days=2))
        self.assertEqual(e[0]["threshold"],500)

class FakeRedis:
    def __init__(self):
        self.values={}
        self.calls=[]
        self.fail_final=False
        self.sets=0
    def command(self,*args,**kw):
        self.calls.append(args)
        op=args[0]
        if op=="SET":
            if args[1]==m.MILESTONE_LOCK_KEY:
                if args[1] in self.values: return None
            if args[1]==m.MILESTONE_STATE_KEY:
                self.sets+=1
                if self.fail_final and self.sets==3: return None
            self.values[args[1]]=args[2]
            return "OK"
        if op=="GET": return self.values.get(args[1])
        if op=="EVAL":
            if self.values.get(args[3])==args[4]:
                self.values.pop(args[3],None)
                return 1
            return 0
        raise AssertionError(args)
    def state(self):
        return json.loads(self.values[m.MILESTONE_STATE_KEY])

class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.rdb=FakeRedis()
        self.sent=[]
        self.observation=snap(0,{"v":video(99)})
        self.cfg=patch.multiple(m,UPSTASH_URL="fake",UPSTASH_TOKEN="x",YOUTUBE_API_KEY="y",
                           TELEGRAM_TOKEN="z",TELEGRAM_CHAT_ID="c",MY_CHANNELS=["test"],
                           DIGEST_SECRET="auth",REPORT_READ_KEY="private")
        self.cfg.start(); self.addCleanup(self.cfg.stop)
        self.patches=[
          patch.object(m,"redis_command",side_effect=self.rdb.command),
          patch.object(m,"fetch_channel_snapshot",side_effect=lambda *a,**k:self.observation),
          patch.object(m,"telegram_send_milestone",side_effect=self.sent.append)]
        for p in self.patches: p.start(); self.addCleanup(p.stop)
    def test_quiet_hours_and_lock(self):
        result=m.run_milestones(now-timedelta(hours=1))
        self.assertEqual(result["skipped"],"quiet_hours")
        self.assertEqual(self.rdb.calls,[])
        self.rdb.values[m.MILESTONE_LOCK_KEY]="another"
        self.assertEqual(m.run_milestones(now)["skipped"],"already_running")
    def test_service_baseline_then_send_once(self):
        self.assertEqual(m.run_milestones(now)["alerts"],0)
        self.assertEqual(self.sent,[])
        self.observation=snap(1,{"v":video(600)})
        self.assertEqual(m.run_milestones(later)["alerts"],2)
        self.assertEqual(len(self.sent),1)
        self.assertIn("первый подписчик",self.sent[0])
        self.assertIn("500 просмотров",self.sent[0])
        self.assertEqual(m.run_milestones(later)["alerts"],0)
        self.assertEqual(len(self.sent),1)
        self.assertNotIn(m.MILESTONE_LOCK_KEY,self.rdb.values)
        self.assertFalse(any(k.startswith("digest_snapshot:") for k in self.rdb.values))
    def test_confirmed_telegram_rejection_queues_retry(self):
        m.run_milestones(now)
        self.observation=snap(2,{"v":video(200)})
        with patch.object(m,"telegram_send_milestone",side_effect=m.MilestoneRejected("rejected")):
            r=m.run_milestones(later)
        self.assertFalse(r["ok"])
        self.assertEqual(len(self.rdb.state()["pending"]),2)
        self.assertEqual(m.run_milestones(later)["alerts"],2)
        self.assertEqual(len(self.sent),1)
        self.assertEqual(self.rdb.state()["pending"],[])
    def test_ambiguous_network_wont_duplicate(self):
        m.run_milestones(now)
        self.observation=snap(1,{"v":video(200)})
        with patch.object(m,"telegram_send_milestone",side_effect=TimeoutError("timeout")):
            r=m.run_milestones(later)
        self.assertFalse(r["ok"])
        self.assertEqual(len(self.rdb.state()["inflight"]),2)
        r=m.run_milestones(later)
        self.assertIn("previous_milestone_delivery_uncertain",r["errors"])
        self.assertEqual(r["alerts"],0)
        self.assertEqual(self.sent,[])
    def test_redis_final_failure_wont_duplicate(self):
        m.run_milestones(now)
        self.observation=snap(1,{"v":video(200)})
        self.rdb.fail_final=True
        with self.assertRaises(RuntimeError): m.run_milestones(later)
        self.assertEqual(len(self.sent),1)
        self.rdb.fail_final=False
        m.run_milestones(later)
        self.assertEqual(len(self.sent),1)
    def test_failed_channel_keeps_snapshot_and_no_spam(self):
        m.run_milestones(now)
        before=self.rdb.state()["channels"]["test"]
        with patch.object(m,"fetch_channel_snapshot",side_effect=RuntimeError("secret x")):
            r=m.run_milestones(later)
        self.assertFalse(r["ok"])
        self.assertEqual(self.rdb.state()["channels"]["test"],before)
        self.assertEqual(self.sent,[])
    def test_batched_overflow_not_truncated(self):
        events=[{"kind":"views","title":"A"*100,"video":"V"*100,"id":str(i),
                 "views":100,"threshold":100,"crossed":[100]} for i in range(60)]
        batch,rest=m.milestone_batch(events)
        self.assertLessEqual(len(m.milestone_format(batch)),3600)
        self.assertGreater(len(rest),0)
        self.assertEqual(batch+rest,events)
    def test_routes_auth_and_legacy_digest_report(self):
        self.assertIn("/api/digest",m.app.routes)
        self.assertIn("/api/milestones",m.app.routes)
        self.assertIn("/api/report",m.app.routes)
        m.request.args={"secret":"bad"}
        r,status=m.milestones()
        self.assertEqual(status,401)
        m.request.args={"secret":"auth"}
        r,status=m.milestones()
        # Real wall time may be quiet; route still responds shape/status.
        self.assertEqual(status,200)
        report={"version":1,"collected_at":"example", "channels":[]}
        m.request.headers={"Authorization":"Bearer private"}
        with patch.object(m,"get_snapshot",return_value=report):
            r=m.read_report()
        self.assertEqual(r.value,report)
        self.assertEqual(r.headers["Cache-Control"],"private, no-store")
        with patch.object(m,"get_snapshot",return_value={"subs":0,"videos":{}}),patch.object(m,"save_snapshot") as save:
            text,report=m.build_digest()
            self.assertIn("Подписчиков",text)
            self.assertEqual(report["channels"][0]["id"],"test")
            self.assertEqual(save.call_args.args[0],"digest_snapshot:test")
        with patch.object(m,"build_digest",return_value=("legacy",{"channels":[{"id":"test"}]})),patch.object(m,"telegram_send_message") as tg:
            r=m.digest()
        self.assertTrue(r.value["ok"]); self.assertEqual(r.value["sent"],"legacy")
        tg.assert_called_once_with("legacy")
        self.assertTrue(any(c[0]=="SET" and c[1]==m.REPORT_KEY for c in self.rdb.calls))
if __name__=="__main__":
    unittest.main(verbosity=2)
