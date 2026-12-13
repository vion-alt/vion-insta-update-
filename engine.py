import itertools, json, random, os, re, shutil, threading, time, traceback
from datetime import datetime, timezone

from instagrapi import Client
from instagrapi.exceptions import (TwoFactorRequired, LoginRequired, ClientForbiddenError, ClientThrottledError,
                                   RateLimitError, PleaseWaitFewMinutes, FeedbackRequired)
from instagrapi.types import DirectMessage
from instagrapi.extractors import extract_direct_thread

import config
import logs
from menu import IG_MENU, SEP


class State:
    """Persistent settings (delay, attack texts, admins)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.data = {"delay": config.DEFAULT_DELAY, "attacks": [], "tg_admins": [], "ig_admins": [], "tg_access": [], "chat_delays": {}, "deep_cool": [], "workers": config.SEND_WORKERS}
        if os.path.exists(config.STATE_FILE):
            try:
                self.data.update(json.load(open(config.STATE_FILE)))
            except Exception as ex:
                # never silently start empty (that would wipe every /access grant): keep the broken file
                print(f"WARNING: could not read {config.STATE_FILE}: {ex}")
                try:
                    shutil.copy(config.STATE_FILE, config.STATE_FILE + ".broken")
                except Exception:
                    pass

    def save(self):
        with self.lock:
            tmp = config.STATE_FILE + ".tmp"
            with open(tmp, "w") as f:           # write then rename, so a kill mid-write can't corrupt it
                json.dump(self.data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, config.STATE_FILE)

    def __getitem__(self, k):
        return self.data[k]

    def __setitem__(self, k, v):
        self.data[k] = v
        self.save()

    def set_delay(self, val):
        try:
            d = float(val)
            if d < config.MIN_DELAY:
                raise ValueError
        except ValueError:
            return "usage: setdelay <seconds> e.g. 0.1"
        self["delay"] = d
        return f"delay set to {d}s"

    def set_admin(self, key, user, add):
        u = norm(user)
        if add and (not u or u == "username"):
            return "give a real username, e.g. !add @someone"
        lst = [a for a in self.data.get(key, []) if norm(a) != u]
        if add:
            lst.append(u)
        self[key] = lst
        return f"@{u} is {'now' if add else 'no longer'} an admin"


def norm(u):
    return (u or "").strip().lstrip("@").lower()


ALL_ENGINES = []              # every live hosted account (used by !join)
HOSTED_PKS = set()             # Instagram ids of every account this bot hosts (any user)

def fmt_ms(ms):
    """Latency with a traffic light: green under 300 ms, yellow under 800, red above, warning if no answer."""
    if ms is None:
        return "⚠️ no response"
    return f"{'🟢' if ms < 300 else '🟡' if ms < 800 else '🔴'} {ms} ms"


IG_COMMANDS = ("menu", "ping", "status", "stopall", "setdelay", "add", "dis", "swipe", "swipe1", "swipe2",
               "sreact", "react", "nclock", "pfplock", "nc", "attack", "kick", "addbots", "follow", "addmem", "kickbanned", "setworkers", "approve", "stopbot", "startbot")
DENIED = "⚠️ Access denied. You can't use this bot or its commands, you're not superior enough to vion."
COOL_WAIT = 300      # deep sleep after Instagram limits or blocks the account (seconds)
LIMIT_ERRORS = (ClientThrottledError, RateLimitError, PleaseWaitFewMinutes, FeedbackRequired, ClientForbiddenError)
COOL_STEPS = (300, 600, 1200, 2400, 3600)   # seconds: 5, 10, 20, 40, 60 min; repeats at the cap
COOL_RESET = 6 * 3600                       # a quiet stretch this long resets the steps
DENIED_COOLDOWN = 600         # tell the same person "access denied" once per 10 min (shared by all accounts)
_CLAIM_LOCK = threading.Lock()
_DENIED_AT = {}               # (thread_id, user_pk) -> last denial time, shared across every hosted account
_ADDING = set()               # chats where !addbots is running right now
_MENU_CLAIMED = {}            # (thread_id, message_id) -> time; first account to claim answers the !menu


_SUB = str.maketrans("0123456789", "₀₁₂₃₄₅₆₇₈₉")


class Tally:
    """Counts messages sent by one swipe/attack so each one ends with a small number (₁ ₂ ... ₁₁₂)."""
    def __init__(self):
        self.n = 0
        self.lock = threading.Lock()

    def take(self):
        with self.lock:
            self.n += 1
            return "₍" + str(self.n).translate(_SUB) + "₎"

    def undo(self):
        with self.lock:
            self.n = max(0, self.n - 1)


def apply_workers(state, val):
    """Set the number of parallel senders for every hosted account (1-10, default 3)."""
    try:
        n = int(val)
    except (TypeError, ValueError):
        return f"workers: {state.data.get('workers', config.SEND_WORKERS)}. usage: setworkers <1-10>"
    if not 1 <= n <= 10:
        return "workers must be between 1 and 10"
    state["workers"] = n
    for e in list(ALL_ENGINES):
        if e.cl:
            e.set_workers(n)
    return f"workers set to {n} for every hosted account"


def claim_menu(tid, mid):
    """True for exactly one hosted account per !menu message, so a group with several accounts gets one menu."""
    now = time.time()
    with _CLAIM_LOCK:
        for k in [k for k, t in _MENU_CLAIMED.items() if now - t > 300]:
            del _MENU_CLAIMED[k]
        if (tid, mid) in _MENU_CLAIMED:
            return False
        _MENU_CLAIMED[(tid, mid)] = now
        return True

STOP_KINDS = ("swipe", "swipe1", "swipe2", "attack", "nclock", "pfplock", "nc", "sreact", "react")
NC_HEARTS = ("🤍", "🩷", "🩶", "🖤")


class Engine:
    def __init__(self, notify, state):
        self._notify = notify         # notify(text) -> sends a Telegram message to the owner
        self.state = state            # shared settings (delay, attack texts, admins)
        self.dir = None               # this account's folder (session + creds)
        self.cl = None
        self.username = None
        self.owner_pk = None
        self.tg_owner = config.OWNER_ID   # Telegram user id that hosts/controls this account
        self.on_dead = None           # callback(engine) when Instagram logs the session out
        self.api = threading.RLock()  # instagrapi client is not thread-safe
        self.tasks = {}               # key -> Event
        self.task_defs = {}           # key -> (fn, workers, tid): lets a paused task be started again
        self.paused = None            # snapshot taken by /stop, restored by /start
        self.cool_snap = None         # snapshot taken when Instagram limits the account, restored when it wakes
        self.nclocks = {}             # thread_id -> title
        self.pfplocks = {}            # thread_id -> {"path": saved photo file, "ts": last restore time}
        self.tallies = {}             # (kind, thread_id[, user_pk]) -> Tally for swipe1/swipe2 replies
        self.swipe1 = {}              # (thread_id, user_pk) -> text
        self.denied_at = {}           # (thread_id, user_pk) -> last time we told them no
        self.swipe2 = {}              # thread_id -> text (reply to every new message from anyone)
        self.sreact = {}              # thread_id -> emoji (react to every new message sent by this account)
        self.react = {}               # (thread_id, user_pk) -> emoji (react to every new message from that person)
        self.latest = {}              # (thread_id, user_pk) -> newest DirectMessage
        self.seen = set()
        self.start_ts = time.time()
        self.poller = None
        self.last_rtt = 0
        self.started = time.time()
        self.poll_gen = 0
        self._cool_lock = threading.Lock()
        self.cool_until = 0           # epoch seconds; while in the future the account is cooling down
        self.cool_level = 0
        self.cool_last = 0

    def notify(self, text):
        self._notify(f"@{self.username}: {text}" if self.username else text)
        self.log(text, "⚠️")

    def log(self, text, icon="ℹ️"):
        """Send to the log bot: the owner always, plus the Telegram user who hosts this account."""
        logs.log(f"📡 @{self.username or '?'}\n{text}", self.tg_owner, icon)

    # ------------------------------------------------------------ login
    @property
    def logged_in(self):
        return self.cl is not None and self.owner_pk is not None

    def _session_client(self, sessionid, settings=None):
        """Build a client from the sessionid cookie without the library's fragile profile lookup."""
        sid = sessionid.strip().strip('"\'')
        m = re.match(r"^\d+", sid)
        if len(sid) < 30 or not m:
            raise RuntimeError("That doesn't look like a sessionid (it starts with digits then %3A).")
        cl = Client()
        if settings:
            cl.load_settings(settings)
        cl.settings["cookies"] = {"sessionid": sid}
        cl.init()
        pk = m.group()
        cl.authorization_data = {"ds_user_id": pk, "sessionid": sid, "should_use_header_over_cookies": True}
        cl.private.cookies.set("ds_user_id", pk)
        cl.private.headers.update(cl.base_headers)
        cl.private.headers.update({"Authorization": cl.authorization})
        try:                      # prove the session works (this is the call the bot depends on)
            cl.direct_threads(amount=1, thread_message_limit=1)
        except ClientForbiddenError:
            # Session is valid but Instagram is restricting the DM inbox (action block). Keep the
            # login; the poller retries slowly until the restriction lifts.
            self.notify("Warning: Instagram is blocking DM access for this account right now "
                        "(error 1404006). It is logged in; the account will sleep 5 minutes at a time until DMs work again.")
        except LoginRequired:
            raise RuntimeError("Instagram says this session is not valid (expired, logged out, or "
                               "revoked). In the browser, log in again and copy a fresh sessionid.")
        try:
            cl.username = cl.user_info_v1(int(pk)).username
        except Exception:
            cl.username = f"id{pk}"
        return cl, sid

    def _save(self, cl, sid):
        self.dir = os.path.join(config.ACCOUNTS_DIR, str(cl.user_id))
        os.makedirs(self.dir, exist_ok=True)
        cl.dump_settings(os.path.join(self.dir, "session.json"))
        creds = os.path.join(self.dir, "creds.json")
        json.dump({"username": cl.username, "sessionid": sid, "tg_owner": self.tg_owner}, open(creds, "w"))
        os.chmod(creds, 0o600)

    def login_session(self, sessionid):
        cl, sid = self._session_client(sessionid)
        self._save(cl, sid)
        self._attach(cl, cl.username)

    def restore(self, path):
        """Re-login on restart from an account folder (creds.json + session.json)."""
        creds = json.load(open(os.path.join(path, "creds.json")))
        self.tg_owner = creds.get("tg_owner", config.OWNER_ID)
        sess = os.path.join(path, "session.json")
        cl, sid = self._session_client(creds["sessionid"], sess if os.path.exists(sess) else None)
        self._save(cl, sid)
        self._attach(cl, cl.username)

    @staticmethod
    def _clone(cl):
        c2 = Client(settings=cl.get_settings())
        c2.request_timeout = 0
        c2.authorization_data = dict(cl.authorization_data)
        c2.private.cookies.set("ds_user_id", str(cl.user_id))
        c2.private.headers.update(c2.base_headers)
        c2.private.headers.update({"Authorization": c2.authorization})
        c2.username = cl.username
        return c2

    def _attach(self, cl, username):
        self.stopall()
        # Separate connections: one for polling/admin calls, several for sending, so a slow
        # inbox poll never blocks a send and sends run in parallel.
        self.cl, self.username = self._clone(cl), username
        self._base = cl
        self.senders = [(self._clone(cl), threading.Lock()) for _ in range(self.state.data.get("workers", config.SEND_WORKERS))]
        self._rr = itertools.count()
        self.ping_cl = self._clone(cl)       # dedicated connection so ping never queues behind polling/sending
        self.ping_lock = threading.Lock()
        self.owner_pk = str(cl.user_id)
        HOSTED_PKS.add(self.owner_pk)
        if self not in ALL_ENGINES:
            ALL_ENGINES.append(self)
        self.seen.clear()
        self.start_ts = time.time()
        self.started = time.time()
        self.poll_gen += 1
        self.poller = threading.Thread(target=self._poll, args=(self.poll_gen,), daemon=True)
        self.poller.start()

    def logout(self):
        self.stopall()
        self.poll_gen += 1
        if self.dir and os.path.isdir(self.dir):
            shutil.rmtree(self.dir, ignore_errors=True)
        HOSTED_PKS.discard(self.owner_pk)
        if self in ALL_ENGINES:
            ALL_ENGINES.remove(self)
        self.cl = self.owner_pk = None

    # ------------------------------------------------------------ helpers
    def delay(self, tid=None):
        """Reply delay: this chat's own setting (from !setdelay) if any, else the global default."""
        per = self.state.data.get("chat_delays", {}).get(f"{self.owner_pk}:{tid}")
        return float(per if per is not None else self.state["delay"])

    def set_chat_delay(self, tid, val):
        key = f"{self.owner_pk}:{tid}"
        cd = dict(self.state.data.get("chat_delays", {}))
        if str(val).lower() in ("reset", "default"):
            cd.pop(key, None)
            self.state["chat_delays"] = cd
            return f"this chat now uses the default delay ({self.state['delay']}s)"
        try:
            d = float(val)
            if d < config.MIN_DELAY:
                raise ValueError
        except ValueError:
            return "usage: !setdelay <seconds> (this chat only) or !setdelay reset"
        cd[key] = d
        self.state["chat_delays"] = cd
        return f"delay for this chat set to {d}s"

    def fast_threads(self, limit=4, msgs=5):
        """Small inbox request (the library's default asks for 20 threads and takes ~4s)."""
        cl = self.cl
        params = {
            **cl._direct_request_tracking_params(),
            "visual_message_return_type": "unseen",
            "thread_message_limit": msgs,
            "persistentBadging": "true",
            "limit": limit,
            "is_prefetching": "false",
            "fetch_reason": "initial_snapshot",
            "include_old_mrs": "false",
            "no_pending_badge": "true",
            "push_disabled": cl._bool_to_ig_string(cl.push_disabled),
        }
        res = cl.private_request("direct_v2/inbox/", params=params)
        return [extract_direct_thread(t) for t in res.get("inbox", {}).get("threads", [])]

    def ping(self):
        if not self.logged_in:
            return None
        with self.ping_lock:                 # own client: independent of the poller's lock and connection
            cl = self.ping_cl
            try:
                cl.private_request("direct_v2/get_presence/")   # warm-up: reuses/open the connection
            except Exception:
                pass
            t = time.perf_counter()
            cl.private_request("direct_v2/get_presence/")
            return round((time.perf_counter() - t) * 1000)

    @staticmethod
    def _chunks(text, limit=900):
        sep = SEP if SEP in text else "\n\n"
        out, cur = [], ""
        for block in text.split(sep):
            if cur and len(cur) + len(block) + len(sep) > limit:
                out.append(cur)
                cur = block
            else:
                cur = f"{cur}{sep}{block}" if cur else block
            while len(cur) > limit:
                out.append(cur[:limit])
                cur = cur[limit:]
        if cur:
            out.append(cur)
        return out

    # ------------------------------------------------------------ cooldown
    @property
    def cooling(self):
        return self.deep_cooled or time.time() < self.cool_until

    @property
    def deep_cooled(self):
        """Manual deep sleep (/cool): no polling, no sending, until /dcool. Survives restarts."""
        return str(self.owner_pk) in self.state.data.get("deep_cool", [])

    def set_deep_cool(self, on):
        pk = str(self.owner_pk)
        cur = [x for x in self.state.data.get("deep_cool", []) if x != pk]
        if on:
            cur.append(pk)
        self.state["deep_cool"] = cur
        if on:
            self.stopall()
        else:
            self.cool_until = 0
            self.cool_level = 0

    def cool_left(self):
        return max(0, int(self.cool_until - time.time()))

    def _cool(self, err):
        """Instagram limited this account: stop everything and stay quiet until the wait is over, so the
        limit can clear instead of being extended by more requests."""
        with self._cool_lock:
            if self.cooling:
                return
            now = time.time()
            if now - self.cool_last > COOL_RESET:
                self.cool_level = 0
            wait = COOL_WAIT                      # fixed 5 minutes, then the same tasks start again by themselves
            self.cool_last = now
            self.cool_until = now + wait
            gen = self.poll_gen
        snap = self._snapshot()
        self.stopall(forget=False)
        self.cool_snap = snap if self._snap_count(snap) else None
        self.notify(f"🧊 Instagram limited this account ({type(err).__name__}). Deep sleep for {wait // 60} min: "
                    f"nothing is sent or polled meanwhile. "
                    + ("Your running tasks start again by themselves afterwards." if self.cool_snap else ""))

        def wake():
            while gen == self.poll_gen and self.cooling:
                time.sleep(2)
            if gen == self.poll_gen:
                n = self.resume("cool_snap")
                self.notify("✅ Deep sleep over, the account is active again."
                            + (f" Restarted {n} task(s)." if n else ""))
        threading.Thread(target=wake, daemon=True).start()

    def send(self, thread_id, text, reply_to=None, cancelled=None, tally=None, autodelete=0):
        """cancelled() is checked again right before the request goes out (after waiting for a free
        connection), so a stop command drops everything still queued instead of letting it send.
        autodelete=N removes the sent message again after N seconds (used for command answers)."""
        sent = None
        for part in (self._chunks(text) if len(text) > 900 else [text]):
            if part[:1] in ("!", "-"):
                # The account's own messages are read back by the poller. A message that starts with
                # ! or - (menu pieces like "!add @username") would be run as a command, so put an
                # invisible character in front.
                part = "\u200b" + part
            if cancelled and cancelled() or self.cooling:
                return sent
            snd = self.senders
            cl, lk = snd[next(self._rr) % len(snd)]
            with lk:
                if cancelled and cancelled():
                    return sent
                tag = tally.take() if tally else None
                try:
                    sent = cl.direct_send(part + (tag or ""), thread_ids=[int(thread_id)], reply_to_message=reply_to)
                except LIMIT_ERRORS as e:
                    if tally:
                        tally.undo()
                    self._cool(e)
                    return sent
                except Exception:
                    if tally:
                        tally.undo()
                    raise
            if autodelete and sent is not None and getattr(sent, "id", None):
                self.delete_later(thread_id, sent.id, autodelete)
        return sent

    def delete_later(self, thread_id, message_id, secs):
        """Unsend one of THIS account's own messages after `secs` seconds. Never raises; skipped while the
        account is cooling down or in deep sleep."""
        def go():
            time.sleep(secs)
            if self.cooling:
                return
            try:
                snd = self.senders
                cl, lk = snd[next(self._rr) % len(snd)]
                with lk:
                    cl.direct_message_delete(int(thread_id), message_id)
            except Exception as e:
                self.log(f"auto-delete failed: {type(e).__name__}: {str(e)[:120]}", "⚠️")
        threading.Thread(target=go, daemon=True).start()

    def ping_text(self):
        try:
            ms = self.ping()
        except Exception:
            ms = None
        return f"『 🏓 𝗣𝗢𝗡𝗚 』\n━━━━━━━━━━━━\n➤ 📡 @{self.username}: {fmt_ms(ms)}"

    def task_counts(self, tid=None):
        """What is running, as (label, count) pairs. tid=None counts every chat, otherwise just that chat."""
        def here(k):
            return tid is None or k == tid
        c = {
            "swipe": sum(1 for k in self.tasks if k[0] == "swipe" and here(k[1])),
            "attack": sum(1 for k in self.tasks if k[0] == "attack" and here(k[1])),
            "swipe1": sum(1 for k in self.swipe1 if here(k[0])),
            "swipe2": sum(1 for k in self.swipe2 if here(k)),
            "sreact": sum(1 for k in self.sreact if here(k)),
            "react": sum(1 for k in self.react if here(k[0])),
            "nclock": sum(1 for k in self.nclocks if here(k)),
            "pfplock": sum(1 for k in self.pfplocks if here(k)),
            "nc": sum(1 for k in self.tasks if k[0] == "nc" and here(k[1])),
        }
        return [(n, v) for n, v in c.items() if v]

    def tasks_line(self, tid=None):
        t = self.task_counts(tid)
        return ", ".join(f"{n} ×{v}" for n, v in t) if t else "none running"

    def uptime_text(self):
        h, r = divmod(int(time.time() - self.started), 3600)
        return f"{h}h {r // 60}m"

    def status_text(self, tid=None, ms=...):
        """Block for one hosted account: ping, uptime, delay and what is running (this chat and overall)."""
        if not self.logged_in:
            return f"➤ 📡 @{self.username}: not logged in"
        if ms is ...:
            try:
                ms = self.ping()
            except Exception:
                ms = None
        if self.cooling:
            ms = None
        out = (f"➤ 📡 @{self.username}: " + ("🧊 deep sleep (/dcool to wake)" if self.deep_cooled else f"🧊 cooling down, {self.cool_left() // 60 + 1} min left" if self.cooling else fmt_ms(ms)) + "\n"
               f"    ⏱ Uptime {self.uptime_text()} · Delay {self.delay(tid)}s")
        if tid is not None:
            out += f"\n    ▸ This chat: {self.tasks_line(tid)}"
        out += f"\n    ▸ All chats: {self.tasks_line()}"
        if self.paused:
            out += f"\n    ⏸ Paused ({self._snap_count(self.paused)}): !startbot or /startbot @{self.username} resumes"
        return out

    def running(self):
        return {
            "tasks": [k for k in self.tasks],
            "nclocks": len(self.nclocks),
            "pfplocks": len(self.pfplocks),
            "swipe1": len(self.swipe1),
            "swipe2": len(self.swipe2),
        }

    STATE_DICTS = ("nclocks", "pfplocks", "swipe1", "swipe2", "sreact", "react")

    def _snapshot(self):
        snap = {"defs": dict(self.task_defs)}
        for name in self.STATE_DICTS:
            snap[name] = dict(getattr(self, name))
        return snap

    @staticmethod
    def _snap_count(snap):
        return len(snap["defs"]) + sum(len(snap[n]) for n in Engine.STATE_DICTS)

    def pause(self):
        """/stop: stop this account's tasks but remember them, so /start can run the same ones again."""
        snap = self._snapshot()
        if self.paused:                                   # pausing twice keeps what was already paused
            snap["defs"] = {**self.paused["defs"], **snap["defs"]}
            for name in self.STATE_DICTS:
                snap[name] = {**self.paused[name], **snap[name]}
        self.stopall(forget=False)
        self.paused = snap if self._snap_count(snap) else None
        return self._snap_count(snap)

    def resume(self, attr="paused"):
        snap = getattr(self, attr)
        setattr(self, attr, None)
        if not snap or self.cooling:
            return 0
        for name in self.STATE_DICTS:
            getattr(self, name).update(snap[name])
        for key, (fn, workers, tid) in snap["defs"].items():
            self._start(key, fn, workers, tid)
        return self._snap_count(snap)

    def stopall(self, forget=True):
        n = len(self.tasks) + len(self.nclocks) + len(self.pfplocks) + len(self.swipe1) + len(self.swipe2) + len(self.sreact) + len(self.react)
        if forget:                                        # an explicit stop also drops anything /start could bring back
            self.paused = self.cool_snap = None
        for ev in list(self.tasks.values()):
            ev.set()
        self.tasks.clear()
        self.task_defs.clear()
        self.nclocks.clear()
        self.pfplocks.clear()
        self.swipe1.clear()
        self.swipe2.clear()
        self.sreact.clear()
        self.react.clear()
        return n

    def stopchat(self, tid, kind=None, uid=None):
        """Stop running commands in ONE chat only. kind: swipe/swipe1/attack/nclock (None = all of them)."""
        n = 0
        for key in list(self.tasks):
            k, ktid = key[0], key[1]
            if ktid != tid or kind not in (None, k):
                continue
            if uid is not None and not (k in ("attack", "swipe1") and key[2] == uid):
                continue
            self.tasks.pop(key).set()
            self.task_defs.pop(key, None)
            n += 1
        if kind in (None, "swipe1"):
            for key in list(self.swipe1):
                if key[0] == tid and uid in (None, key[1]):
                    del self.swipe1[key]
                    n += 1
        if kind in (None, "react"):
            for key in list(self.react):
                if key[0] == tid and uid in (None, key[1]):
                    del self.react[key]
                    n += 1
        if kind in (None, "sreact") and uid is None and self.sreact.pop(tid, None) is not None:
            n += 1
        if kind in (None, "swipe2") and uid is None and self.swipe2.pop(tid, None) is not None:
            n += 1
        if kind in (None, "nclock") and uid is None and self.nclocks.pop(tid, None) is not None:
            n += 1
        if kind in (None, "pfplock") and uid is None and self.pfplocks.pop(tid, None) is not None:
            n += 1
        return n

    def _start(self, key, fn, workers=None, tid=None):
        if key in self.tasks:
            self.tasks[key].set()
        ev = threading.Event()
        self.tasks[key] = ev
        self.task_defs[key] = (fn, workers, tid)
        n = workers or max(1, min(10, int(self.state.data.get("workers", config.SEND_WORKERS))))   # follows /setworkers
        alive = [n]

        def run():
            try:
                fn(ev)
            except Exception as e:
                if not ev.is_set():
                    self.notify(f"Task {key} stopped on error: {e}")
                ev.set()
            finally:
                alive[0] -= 1
                if alive[0] == 0 and self.tasks.get(key) is ev:
                    self.tasks.pop(key, None)
                    self.task_defs.pop(key, None)
        # Workers must not fire in the same instant: worker i starts i/n of one delay later (plus a little
        # random jitter), so requests are spread evenly across the delay, never exactly together.
        base = self.account_offset()          # several hosted accounts: each starts ACCOUNT_GAP after the previous one
        slot = config.WORKER_GAP
        for i in range(n):
            off = base + i * slot + random.uniform(0, slot * 0.3)
            threading.Thread(target=lambda off=off: (ev.wait(off), run()), daemon=True).start()

    # ------------------------------------------------------------ polling
    def _poll(self, gen):
        bad = 0
        blocked = 0
        # Spread accounts out so they don't all hit the CPU/network at the same instant.
        time.sleep(random.uniform(0, 1.0))
        while gen == self.poll_gen:
            if self.cooling:
                time.sleep(2)
                continue
            try:
                t0 = time.perf_counter()
                with self.api:
                    threads = self.fast_threads()
                self.last_rtt = round((time.perf_counter() - t0) * 1000)
                bad = 0
                if blocked:
                    self.notify("Instagram DM access is back. The account is working.")
                blocked = 0
                for th in threads:
                    self._thread(th)
            except (ClientThrottledError, RateLimitError, PleaseWaitFewMinutes):
                if gen == self.poll_gen:
                    self._cool(Exception("rate limited"))
            except ClientForbiddenError:
                if gen == self.poll_gen:
                    # DMs blocked: deep sleep for 5 minutes, then wake and restart the same tasks
                    self._cool(Exception("DM access blocked"))
                    while gen == self.poll_gen and self.cooling:
                        time.sleep(2)
                    continue
            except LoginRequired:
                bad += 1
                if bad >= 3 and gen == self.poll_gen:   # session really logged out by Instagram
                    name = self.username
                    self.logout()                       # stops tasks, deletes saved session files
                    self.notify(f"@{name} was logged out by Instagram. It has been removed; use /login to add it again.")
                    if self.on_dead:
                        self.on_dead(self)
                    return
                time.sleep(5)
            except Exception as e:
                traceback.print_exc()
                self.log(f"poll error: {type(e).__name__}: {e}", "❌")
                time.sleep(5)
            time.sleep(config.POLL_INTERVAL)

    def _thread(self, th):
        tid = th.id
        msgs = sorted(th.messages, key=lambda m: m.timestamp.timestamp())
        users = {str(u.pk): u.username for u in th.users}
        for m in msgs:
            if m.user_id:
                self.latest[(tid, str(m.user_id))] = m
        new = [m for m in msgs if m.id not in self.seen]
        for m in msgs:
            self.seen.add(m.id)
        # name lock: react to changes only
        want = self.nclocks.get(tid)
        if want is not None and th.thread_title != want:
            try:
                with self.api:
                    self.cl.direct_thread_update_title(int(tid), want)
            except Exception as e:
                self.notify(f"Name lock failed: {e}")
        for m in new:
            if m.timestamp.timestamp() < self.start_ts - 2:
                continue
            if tid in self.pfplocks and self._is_photo_change(m):
                self._restore_photo(tid)
            self._message(th, m, users)

    NON_MESSAGE_TYPES = ("action_log", "reaction", "reactions", "reaction_log", "thread_title_updated",
                         "thread_image", "video_call_event", "live_viewer_invite", "folder")

    @staticmethod
    def _is_photo_change(m):
        """True when this system event says someone changed the group photo."""
        t = (getattr(m, "item_type", None) or "").lower()
        if "thread_image" in t:
            return True
        desc = str(getattr(m, "action_log", None) or "").lower()
        return "photo" in desc and ("changed" in desc or "updated" in desc or "removed" in desc)

    @staticmethod
    def _find_image_url(obj):
        """Look through the raw thread data for the group photo URL (key names are a best guess)."""
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k in ("thread_image", "image", "image_url", "group_image") or k.endswith("_image_url"):
                    if isinstance(v, str) and v.startswith("http"):
                        return v
                    if isinstance(v, dict):
                        u = v.get("url") or (v.get("image_versions2", {}).get("candidates") or [{}])[0].get("url")
                        if u:
                            return u
                u = Engine._find_image_url(v)
                if u:
                    return u
        elif isinstance(obj, list):
            for v in obj:
                u = Engine._find_image_url(v)
                if u:
                    return u
        return None

    def _save_photo(self, tid):
        """Download the group's current photo to disk; returns the file path or None."""
        with self.api:
            raw = self.cl.private_request(f"direct_v2/threads/{tid}/")
        url = self._find_image_url(raw.get("thread", raw))
        if not url:
            return None
        import urllib.request
        d = os.path.join(config.DATA_DIR, "pfplock")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, f"{self.owner_pk}_{tid}.jpg")
        with urllib.request.urlopen(url, timeout=30) as r, open(path, "wb") as f:
            f.write(r.read())
        return path

    def _restore_photo(self, tid):
        info = self.pfplocks.get(tid)
        if not info or time.time() - info["ts"] < 20:      # ignore the event our own restore causes
            return
        info["ts"] = time.time()
        try:
            with open(info["path"], "rb") as f:
                data = f.read()
            with self.api:
                media_id = self.cl._photo_rupload(data, f"{int(time.time()*1000)}")
                self.cl.private_request(f"direct_v2/threads/{tid}/update_thread_image/",
                                        data={"upload_id": str(media_id), "_uuid": self.cl.uuid})
            self.log(f"group photo restored in chat {tid}", "🖼")
        except Exception as e:
            self.log(f"photo lock could not restore the photo in chat {tid}\n{type(e).__name__}: {str(e)[:300]}", "❌")

    @classmethod
    def _is_event(cls, m):
        """True for system events (someone reacted, left, was added, renamed the chat), not real messages."""
        t = (getattr(m, "item_type", None) or "").lower()
        if t in cls.NON_MESSAGE_TYPES or t.endswith("_log") or "reaction" in t:
            return True
        return bool(getattr(m, "action_log", None))

    def account_offset(self):
        """This account's place among the hosted accounts, as a small delay, so accounts never fire together."""
        try:
            return ALL_ENGINES.index(self) * config.ACCOUNT_GAP
        except ValueError:
            return 0.0

    def set_workers(self, n):
        """Resize this account's pool of parallel senders (applies immediately)."""
        cur = self.senders
        if n <= len(cur):
            self.senders = cur[:n]
        else:
            self.senders = cur + [(self._clone(self._base), threading.Lock()) for _ in range(n - len(cur))]

    def follow_user(self, username):
        with self.api:
            pk = self.cl.user_id_from_username(username)
            if not self.cl.user_follow(pk):
                raise RuntimeError("Instagram refused the follow")

    def _react_async(self, tid, m, emoji, still_on):
        def go():
            try:
                if not still_on():
                    return
                snd = self.senders
                cl, lk = snd[next(self._rr) % len(snd)]
                with lk:
                    if not still_on():
                        return
                    cl.direct_send_reaction(int(tid), m.id, emoji)
            except Exception as e:
                self.notify(f"react failed: {e}")
        threading.Thread(target=go, daemon=True).start()

    def _deny(self, tid, uid, m, word):
        """Tell a non-admin who tried a real command that they can't (not for random '!text')."""
        if word != "stop" and word not in IG_COMMANDS:
            return
        now = time.time()
        with _CLAIM_LOCK:
            if now - _DENIED_AT.get((tid, uid), 0) < DENIED_COOLDOWN:
                return
            _DENIED_AT[(tid, uid)] = now
        self.log(f"blocked !{word} from non-admin {uid} in chat {tid}", "🚫")
        threading.Thread(target=lambda: self._safe_send(tid, DENIED, m), daemon=True).start()

    def _safe_send(self, tid, text, reply_to):
        try:
            self.send(tid, text, reply_to=reply_to)
        except Exception as e:
            self.notify(f"could not send denial: {e}")

    def _is_ig_admin(self, sender):
        admins = self.state.data.get(f"ig_admins:{self.owner_pk}", []) \
            + self.state.data.get(f"ig_admins_tg:{self.tg_owner}", [])      # set with /add in Telegram: also covers accounts hosted later
        return norm(sender) in [norm(a) for a in admins]

    def _is_tg_admin(self, sender):
        """Admins added from Telegram with /add: the only ones (besides the account itself) who may pause/resume it."""
        return norm(sender) in [norm(a) for a in self.state.data.get(f"ig_admins_tg:{self.tg_owner}", [])]

    def _message(self, th, m, users):
        tid, uid = th.id, str(m.user_id)
        text = (m.text or "").strip()
        sender = users.get(uid) or (self.username if uid == self.owner_pk else "")
        is_owner = uid == self.owner_pk or bool(m.is_sent_by_viewer)
        if text.startswith("!"):
            if is_owner or self._is_ig_admin(sender):
                self.log(f"{text[:200]}\nby @{sender or uid} in chat {tid}", "▶️")
                try:
                    self._command(th, m, text, users, is_owner)
                except Exception as e:
                    self.log(f"command failed: {text[:100]}\n{type(e).__name__}: {e}", "❌")
                    self.send(tid, f"error: {str(e)[:80]}", reply_to=m, autodelete=config.AUTODELETE_SECS)
                name = text[1:].split()[0].lower() if text[1:].split() else ""
                if is_owner and name not in ("menu", "ping", "status"):
                    self.delete_later(tid, m.id, config.AUTODELETE_SECS)   # our own command goes too
            else:
                self._deny(tid, uid, m, text[1:].split(" ")[0].lower())
            return
        if text.startswith("-") and text[1:].split(" ")[0].lower() in STOP_KINDS:
            if is_owner or self._is_ig_admin(sender):
                self.log(f"{text[:100]}\nby @{sender or uid} in chat {tid}", "⏹")
                try:
                    self._stop_command(th, text, users, m)
                except Exception as e:
                    self.log(f"command failed: {text[:100]}\n{type(e).__name__}: {e}", "❌")
                    self.send(tid, f"error: {str(e)[:80]}", reply_to=m, autodelete=config.AUTODELETE_SECS)
                if is_owner:
                    self.delete_later(tid, m.id, config.AUTODELETE_SECS)
            else:
                self._deny(tid, uid, m, "stop")
            return
        if self._is_event(m):       # reactions, joins/leaves, name changes etc. are not messages: never auto-respond
            return
        if is_owner and tid in self.sreact:
            self._react_async(tid, m, self.sreact[tid], lambda: tid in self.sreact)
        elif (tid, uid) in self.react and not is_owner:
            self._react_async(tid, m, self.react[(tid, uid)], lambda: (tid, uid) in self.react)
        handle = (sender or "").lstrip("@")
        mention = f"@{handle} " if handle else ""          # mention the person we are replying to
        if tid in self.swipe2 and not is_owner and uid not in HOSTED_PKS:   # never answer our own other accounts: no reply loops
            def go2(text=self.swipe2[tid], m=m):
                try:
                    time.sleep(self.account_offset())
                    self.send(tid, text, reply_to=m, cancelled=lambda: tid not in self.swipe2,
                              tally=self.tallies.setdefault(("swipe2", tid), Tally()))
                except Exception as e:
                    self.notify(f"swipe2 failed: {e}")
            threading.Thread(target=go2, daemon=True).start()
        if (tid, uid) in self.swipe1 and not is_owner and uid not in HOSTED_PKS:    # one reply per new message
            def go1(text=mention + self.swipe1[(tid, uid)], m=m):
                try:
                    time.sleep(self.account_offset())
                    self.send(tid, text, reply_to=m, cancelled=lambda: (tid, uid) not in self.swipe1,
                              tally=self.tallies.setdefault(("swipe1", tid, uid), Tally()))
                except Exception as e:
                    self.notify(f"swipe1 failed: {e}")
            threading.Thread(target=go1, daemon=True).start()

    def _find_message(self, th, msg_id):
        """Full message object (with the client_context Instagram needs to thread a reply)."""
        for x in th.messages:
            if x.id == msg_id:
                return x
        try:
            with self.api:
                for x in self.cl.direct_messages(int(th.id), amount=40):
                    if x.id == msg_id:
                        return x
        except Exception:
            pass
        return self._ref(msg_id)

    @staticmethod
    def _ref(msg_id):
        return DirectMessage(id=str(msg_id), timestamp=datetime.now(timezone.utc))

    def _uid_of(self, users, name):
        n = norm(name)
        for pk, un in users.items():
            if norm(un) == n:
                return pk
        return None

    # ------------------------------------------------------------ commands
    def _command(self, th, m, text, users, is_owner):
        tid = th.id
        parts = text.split()
        cmd = parts[0][1:].lower()
        args = parts[1:]
        rest = text[len(parts[0]):].strip()

        cmd_msg = self._find_message(th, m.id)      # answer as a reply to the command message

        keep = cmd in ("menu", "ping", "status")       # these answers stay; every other answer self-deletes

        def say(t):
            self.send(tid, t, reply_to=cmd_msg, autodelete=0 if keep else config.AUTODELETE_SECS)

        if cmd == "menu":
            if claim_menu(tid, m.id):
                say(IG_MENU)
        elif cmd == "ping":
            say(self.ping_text())
        elif cmd == "status":
            say("『 📊 𝗦𝗧𝗔𝗧𝗨𝗦 』\n━━━━━━━━━━━━\n" + self.status_text(tid))
        elif cmd == "stopall":
            n = self.stopchat(tid)          # only this chat; Telegram /stopall stops everything
            say(f"stopped everything in this chat ({n})")
        elif cmd in ("stopbot", "startbot"):
            sender = users.get(str(m.user_id)) or ""
            if not (is_owner or self._is_tg_admin(sender)):
                return say("only the account itself or an admin added with /add in Telegram can do this")
            if args and args[0].lstrip("@").lower() != (self.username or "").lower():
                return                                   # addressed to another hosted account: it answers
            if cmd == "stopbot":
                n = self.pause()
                say(f"⏸ @{self.username}: paused {n} task(s). !startbot resumes them" if n else f"@{self.username}: nothing running")
            else:
                n = self.resume()
                say(f"▶️ @{self.username}: resumed {n} task(s)" if n else
                    f"@{self.username}: nothing paused" + (" (in deep sleep)" if self.cooling else ""))
        elif cmd == "setworkers":
            say(apply_workers(self.state, args[0] if args else ""))
        elif cmd == "setdelay":
            say(self.set_chat_delay(tid, args[0] if args else ""))
        elif cmd in ("add", "dis"):
            if not args:
                return say(f"usage: !{cmd} @username")
            say(self.set_admin(f"ig_admins:{self.owner_pk}", args[0], cmd == "add"))
        elif cmd == "kick":
            if not args:
                return say("usage: !kick @username")
            uid = self._uid_of(users, args[0])
            if not uid:
                return say("user not found in this chat")
            if uid == self.owner_pk or uid in HOSTED_PKS:
                return say("can't kick a hosted account")
            with self.api:
                res = self.cl.private_request(
                    f"direct_v2/threads/{tid}/remove_users/",
                    data={"_uuid": self.cl.uuid, "user_ids": json.dumps([uid])},
                    with_signature=False)
            say(f"kicked {args[0]}" if res.get("status") == "ok" else f"could not kick {args[0]}")
        elif cmd == "approve":
            with self.api:
                res = self.cl.private_request(f"direct_v2/threads/{tid}/participant_requests/",
                                              params={"page_size": 100})
                pending = [str(u.get("pk") or u.get("id")) for u in (res.get("users") or [])]
                pending = [p for p in pending if p and p != "None"]
                if not pending:
                    return say("no pending requests in this chat")
                res = self.cl.private_request(
                    f"direct_v2/threads/{tid}/approve_participant_requests/",
                    data={"_uuid": self.cl.uuid, "user_ids": json.dumps(pending)},
                    with_signature=False)
            say(f"approved {len(pending)} pending member(s)" if res.get("status") == "ok"
                else "could not approve (is this account an admin of the group?)")
        elif cmd == "kickbanned":
            targets = [(pk, un) for pk, un in users.items() if pk != self.owner_pk and pk not in HOSTED_PKS]
            self.send(tid, f"checking {len(targets)} member(s) for banned/deactivated accounts...", reply_to=cmd_msg)   # kept

            def run_kb():
                gone, err = [], None
                for i, (pk, un) in enumerate(targets):
                    if i:
                        time.sleep(random.uniform(1, 2))
                    try:
                        with self.api:
                            res = self.cl.private_request(f"users/{pk}/info/")
                        if not (res.get("user") or {}).get("username"):
                            gone.append((pk, un))
                    except LIMIT_ERRORS as ex:
                        err = f"stopped early, Instagram limited the lookups ({type(ex).__name__})"
                        break
                    except Exception as ex:
                        if "NotFound" in type(ex).__name__ or "not found" in str(ex).lower() or "404" in str(ex):
                            gone.append((pk, un))
                if gone:
                    kicked, failed = [], []
                    for pk, un in gone:          # one at a time: a single bad id fails a whole batch
                        try:
                            with self.api:
                                r2 = self.cl.private_request(
                                    f"direct_v2/threads/{tid}/remove_users/",
                                    data={"_uuid": self.cl.uuid, "user_ids": json.dumps([pk])},
                                    with_signature=False)
                            (kicked if r2.get("status") == "ok" else failed).append(un or pk)
                        except Exception as ex:
                            failed.append(un or pk)
                            self.log(f"kickbanned could not remove {un or pk}: {type(ex).__name__}: {str(ex)[:200]}", "❌")
                        time.sleep(random.uniform(1, 2))
                    msg = f"found {len(gone)} banned/deactivated: kicked {len(kicked)}" + (f", failed {len(failed)}: " + ", ".join(failed) if failed else "")
                else:
                    msg = "no banned or deactivated accounts found"
                self.send(tid, msg + (f"\n{err}" if err else ""), reply_to=cmd_msg)   # kept: it lists the accounts that could not be kicked
            threading.Thread(target=run_kb, daemon=True).start()
        elif cmd == "addbots":
            # Every hosted account in this chat sees the command; exactly one of them (and only one run per chat
            # at a time) does the adding, so accounts never add each other at the same moment.
            if not claim_menu(tid, ("addbots", m.id)):
                return
            with _CLAIM_LOCK:
                if tid in _ADDING:
                    return say("already adding accounts to this chat, wait for it to finish")
                _ADDING.add(tid)
            have = set(users) | {self.owner_pk}
            todo = [e for e in list(ALL_ENGINES)
                    if e.tg_owner == self.tg_owner and e.cl and e.owner_pk not in have]
            if not todo:
                with _CLAIM_LOCK:
                    _ADDING.discard(tid)
                return say("all your hosted accounts are already in this chat")
            say(f"adding {len(todo)} hosted account(s)...")

            def run_ab():
                ok, bad = [], []
                for i, e in enumerate(todo):
                    if i:
                        time.sleep(random.uniform(2, 4))
                    try:
                        with self.api:
                            res = self.cl.private_request(
                                f"direct_v2/threads/{tid}/add_user/",
                                data={"_uuid": self.cl.uuid, "user_ids": json.dumps([str(e.owner_pk)])},
                                with_signature=False)
                        (ok if res.get("status") == "ok" else bad).append("@" + e.username)
                    except Exception as ex:
                        bad.append("@" + e.username)
                        self.log(f"addbots could not add @{e.username}: {type(ex).__name__}: {str(ex)[:200]}", "❌")
                with _CLAIM_LOCK:
                    _ADDING.discard(tid)
                self.send(tid, "added: " + (", ".join(ok) or "none") + ("\nfailed: " + ", ".join(bad) if bad else ""),
                          reply_to=cmd_msg, autodelete=config.AUTODELETE_SECS)
            threading.Thread(target=run_ab, daemon=True).start()
        elif cmd == "follow":
            uname = (args[0] if args else "").lstrip("@")
            if not uname:
                return say("usage: !follow <username>")
            if not claim_menu(tid, ("follow", m.id)):      # one account runs it for the whole group
                return
            group = [e for e in list(ALL_ENGINES) if e.cl and not e.cooling]      # global: every hosted account, in this chat or not
            say(f"following @{uname} with {len(group)} account(s)...")

            def run_follow():
                ok, bad = [], []
                for i, e in enumerate(group):
                    if i:
                        time.sleep(random.uniform(3, 6))      # spread follows out
                    try:
                        e.follow_user(uname)
                        ok.append("@" + e.username)
                    except Exception as ex:
                        bad.append(f"@{e.username} ({type(ex).__name__}: {str(ex)[:80]})")
                self.send(tid, "followed: " + (", ".join(ok) or "none") + ("\nfailed: " + "; ".join(bad) if bad else ""),
                          reply_to=cmd_msg, autodelete=config.AUTODELETE_SECS)
            threading.Thread(target=run_follow, daemon=True).start()
        elif cmd == "addmem":
            uname = (args[0] if args else "").lstrip("@")
            if not uname:
                return say("usage: !addmem <username>")
            try:
                with self.api:
                    pk = self.cl.user_id_from_username(uname)
                    res = self.cl.private_request(
                        f"direct_v2/threads/{tid}/add_user/",
                        data={"_uuid": self.cl.uuid, "user_ids": json.dumps([str(pk)])},
                        with_signature=False)
                ok = res.get("status") == "ok"
            except Exception as ex:
                ok = False
                self.log(f"addmem @{uname} failed: {type(ex).__name__}: {str(ex)[:300]}", "❌")
            say(f"added @{uname}" if ok else f"couldn't add @{uname} (their privacy settings may not allow it)")
        elif cmd == "swipe":
            if not rest:
                return say("usage: !swipe <text> (as a reply to a message)")
            if not m.reply:
                return say("reply to a message with !swipe <text>")
            target = self._find_message(th, m.reply.id)

            tally = Tally()

            def loop(ev):
                while not ev.is_set():
                    self.send(tid, rest, reply_to=target, cancelled=ev.is_set, tally=tally)
                    ev.wait(self.delay(tid))
            self._start(("swipe", tid), loop, tid=tid)
        elif cmd == "swipe1":
            if len(args) < 2:
                return say("usage: !swipe1 @username <text>")
            uid = self._uid_of(users, args[0])
            if not uid:
                return say("user not found in this chat")
            # one reply per NEW message from that person (not a loop), mentioning them
            self.swipe1[(tid, uid)] = text.split(None, 2)[2]
            self.tallies[("swipe1", tid, uid)] = Tally()
            say(f"replying once to every new message from {args[0]}. Stop with -swipe1 {args[0]} or !stopall")
        elif cmd == "swipe2":
            if not rest:
                return say("usage: !swipe2 <text>")
            self.swipe2[tid] = rest
            self.tallies[("swipe2", tid)] = Tally()
            say("replying to every new message in this chat. Stop with -swipe2 or !stopall")
        elif cmd == "sreact":
            if not args:
                return say("usage: !sreact <emoji>")
            self.sreact[tid] = args[0]
            say(f"reacting {args[0]} to every new message sent from this account in this chat. Stop with -sreact")
        elif cmd == "react":
            if not args:
                return say("usage: !react <emoji> (as a reply to the person's message)")
            if not m.reply:
                return say("reply to that person's message with !react <emoji>")
            target = self._find_message(th, m.reply.id)
            uid = str(getattr(target, "user_id", "") or getattr(m.reply, "user_id", "") or "")
            if not uid or uid == "None":
                return say("could not tell who that message is from")
            self.react[(tid, uid)] = args[0]
            say(f"reacting {args[0]} to every new message from {users.get(uid, 'them')}. Stop with -react")
        elif cmd == "nclock":
            if not rest:
                return say("usage: !nclock <text>")
            if not th.is_group:
                return say("name lock works in group chats")
            if ("nc", tid) in self.tasks:            # a rename loop would fight the lock
                self.tasks.pop(("nc", tid)).set()
            self.nclocks[tid] = rest
            if th.thread_title != rest:
                with self.api:
                    self.cl.direct_thread_update_title(int(tid), rest)
        elif cmd == "pfplock":
            if not th.is_group:
                return say("photo lock works in group chats")
            path = self._save_photo(tid)
            if not path:
                return say("couldn't read this group's current photo (does it have one?)")
            self.pfplocks[tid] = {"path": path, "ts": 0}
            say("group photo locked. Stop with -pfplock")
        elif cmd == "nc":
            if not rest:
                return say("usage: !nc <text>")
            if not th.is_group:
                return say("name changer works in group chats")
            self.nclocks.pop(tid, None)               # the lock would fight the loop
            name_hearts = itertools.cycle(NC_HEARTS)

            def loop(ev):
                # Never stops on its own: a failed rename (Instagram's generic "something went wrong", a limit,
                # a block) only costs a short pause, then the next rename is tried. Stop it with -nc / !stopall.
                fails, last_log = 0, 0.0
                while not ev.is_set():
                    snd = self.senders
                    cl, lk = snd[next(self._rr) % len(snd)]
                    wait = self.delay(tid)
                    with lk:
                        if ev.is_set():
                            return
                        try:
                            cl.direct_thread_update_title(int(tid), f"{rest} {next(name_hearts)}")
                            fails = 0
                        except Exception as e:
                            fails += 1
                            if time.time() - last_log > 15:          # log at most every 15 s, not every failure
                                last_log = time.time()
                                self.log(f"rename failed ({fails} in a row), retrying: {type(e).__name__}: {str(e)[:120]}", "⚠️")
                            wait = max(wait, min(0.25 * fails, 3))   # short growing pause, 3 s at most
                    ev.wait(wait)
            self._start(("nc", tid), loop, tid=tid)      # all sender connections rename in parallel (was one)
            say("changing the group name in a loop. Stop with -nc or !stopall")
        elif cmd == "attack":
            if not args:
                return say("usage: !attack @username")
            uid = self._uid_of(users, args[0])
            if not uid:
                return say("user not found in this chat")
            if not self.state["attacks"]:
                return say("no attack texts saved. Use /add attack <text> in Telegram")

            counter = itertools.count()
            tally = Tally()
            handle = (users.get(uid) or args[0]).lstrip("@")

            def loop(ev):
                while not ev.is_set():
                    texts = self.state["attacks"]
                    if not texts:
                        return
                    tgt = self.latest.get((tid, uid))
                    if tgt:
                        self.send(tid, f"@{handle} {texts[next(counter) % len(texts)]}", reply_to=tgt, cancelled=ev.is_set, tally=tally)
                    ev.wait(self.delay(tid))
            self._start(("attack", tid, uid), loop, tid=tid)
        else:
            say("unknown command. Try !menu")

    def _stop_command(self, th, text, users, m=None):
        """-swipe / -swipe1 [@user] / -attack [@user] / -nclock: stop one kind of command in this chat."""
        tid = th.id
        reply = self._find_message(th, m.id) if m is not None else None     # answer as a reply to the command
        parts = text.split()
        kind = parts[0][1:].lower()
        uid = None
        if kind == "react" and len(parts) == 1 and m is not None and m.reply:
            t = self._find_message(th, m.reply.id)
            uid = str(getattr(t, "user_id", "") or "") or None
        elif len(parts) > 1 and kind in ("swipe1", "attack", "react"):
            uid = self._uid_of(users, parts[1])
            if not uid:
                return self.send(tid, "user not found in this chat", reply_to=reply, autodelete=config.AUTODELETE_SECS)
        n = self.stopchat(tid, kind, uid)
        self.send(tid, f"stopped {kind}" + (" for that person" if uid else "") if n else f"no {kind} running in this chat", reply_to=reply, autodelete=config.AUTODELETE_SECS)

    def set_delay(self, val):
        return self.state.set_delay(val)

    def set_admin(self, key, user, add):
        return self.state.set_admin(key, user, add)
