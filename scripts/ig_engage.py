#!/usr/bin/env python3
"""Comment-keyword delivery from GitHub Actions (no Mac needed).

For every published post in schedule/*.json (last 7 days) that has "cta": {"kw","dm","reply"}, read its comments and send
each commenter who wrote the keyword ONE private reply (Instagram allows one per comment, within 7 days), plus a short public reply.
Mode lives in engage/config.json: {"mode": "dry"|"on"|"off", "runner": "github"|"mac"}; default dry (logs what it would send, sends nothing). Only the runner named in config acts (GitHub cron is throttled; the Mac loop, scheduler/engage_local.py, polls every 60s).
State: engage/state.json {seen, done_users, sent_today, day}; log: engage/log.json (last 200 events).
Only the standard library. The token comes from the IG_TOKEN secret and is never printed.
"""
import datetime as dt, glob, json, os, re, subprocess, sys, time, urllib.error, urllib.parse, urllib.request

IG = os.environ.get("IG_BASE", "https://graph.instagram.com")   # IG_BASE only for tests
MAX_PER_DAY = 60
WEEK = 7 * 86400
TOKEN = os.environ.get("IG_TOKEN", "")
RUNNER = os.environ.get("RUNNER", "github")   # the Mac loop (engage_local.py) sets RUNNER=mac


def _err(e):
    return e.read().decode()[:300].replace(TOKEN, "***")


def ig_get(path, params):
    q = urllib.parse.urlencode(dict(params, access_token=TOKEN))
    try:
        with urllib.request.urlopen(f"{IG}/{path}?{q}", timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Instagram {path}: {_err(e)}")


def ig_post(path, body):
    """JSON body, token in the header so it never appears in a URL."""
    req = urllib.request.Request(f"{IG}/{path}", json.dumps(body).encode(),
                                 headers={"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Instagram {path}: {_err(e)}")


_PY = None   # character -> toneless pinyin, from pinyin_map.json next to this script (built by build_pinyin_map.py)


def _py():
    global _PY
    if _PY is None:
        _PY = {}
        try:
            for syl, chars in json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "pinyin_map.json"))).items():
                for c in chars:
                    _PY[c] = syl
        except Exception:
            pass
    return _PY


_NOISE = re.compile(r"[\s\u3000，。！？、；：,.!?~…·\-_*]+")


def _cjk(s):
    return bool(re.search(r"[\u3400-\u9fff]", s or ""))


def _one(text, kw):
    kw = (kw or "").strip(" 「」\"“”")
    if not kw:
        return False
    if _cjk(kw):   # Chinese keyword: no word boundaries; also Simplified/Traditional and same-pronunciation (tones ignored) variants
        t = _NOISE.sub("", text or "").lower()
        if kw.lower() in t:
            return True
        py = _py()
        k = [py.get(c, c.lower()) for c in kw]
        tt = [py.get(c, c.lower()) for c in t]
        return any(tt[i:i + len(k)] == k for i in range(len(tt) - len(k) + 1))
    plural = "s?" if re.fullmatch(r"[A-Za-z]+", kw) else ""   # people write PROMPTS as often as PROMPT
    return re.search(rf"(?<![\w]){re.escape(kw)}{plural}(?![\w])", text or "", re.I) is not None


def kw_match(text, kw, aliases=()):
    """True when the comment holds the keyword or one of its aliases (e.g. an English twin like "prompt")."""
    return any(_one(text, k) for k in [kw, *aliases])


def load(path, default):
    try:
        return json.load(open(path))
    except Exception:
        return default


def save_all(files, msg):
    if os.environ.get("NO_GIT"):
        return
    subprocess.run(["git", "config", "user.name", "scheduled-engage"], check=True)
    subprocess.run(["git", "config", "user.email", "noreply@github.com"], check=True)
    subprocess.run(["git", "add", *files], check=True)
    if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode == 0:
        return
    subprocess.run(["git", "commit", "-qm", msg], check=True)
    for _ in range(4):
        if subprocess.run(["git", "push", "-q"]).returncode == 0:
            return
        subprocess.run(["git", "pull", "-q", "--rebase", "--autostash"], check=False)
    raise RuntimeError("could not push engage state")


def main():
    os.makedirs("engage", exist_ok=True)
    cfg = load("engage/config.json", {"mode": "dry"})
    mode = cfg.get("mode", "dry")
    if mode == "off":
        print("engage off")
        return
    if cfg.get("runner", "github") != RUNNER:   # only one runner may send; config.json "runner": "github" (default) or "mac"
        print(f"runner is {cfg.get('runner', 'github')}, not {RUNNER}: nothing to do")
        return
    st = load("engage/state.json", {})
    seen, done = st.setdefault("seen", {}), st.setdefault("done_users", {})
    today = time.strftime("%Y-%m-%d", time.gmtime())
    if st.get("day") != today:
        st["day"], st["sent_today"] = today, 0
    log = load("engage/log.json", [])
    now = time.time()
    def eligible(job):
        cta = job.get("cta")
        if job.get("status") != "published" or not (cta and cta.get("kw") and cta.get("dm")):
            return False
        try:
            return now - dt.datetime.fromisoformat(job["finished"]).timestamp() <= WEEK
        except Exception:
            return True
    if not any(eligible(load(p_, {})) for p_ in glob.glob("schedule/*.json")):
        print("no published post with a keyword in the last 7 days")   # saves API calls on the 60s Mac loop
        return
    me = ig_get("me", {"fields": "user_id,username"})
    my_id, my_name = str(me.get("user_id")), me.get("username", "")
    media = {m["permalink"].rstrip("/"): m["id"] for m in ig_get("me/media", {"fields": "id,permalink", "limit": 30}).get("data", [])}
    for path in sorted(glob.glob("schedule/*.json")):
        job = load(path, {})
        cta, link = job.get("cta"), (job.get("link") or "").rstrip("/")
        if job.get("status") != "published" or not (cta and cta.get("kw") and cta.get("dm")) or link not in media:
            continue
        try:
            when = dt.datetime.fromisoformat(job["finished"]).timestamp()
        except Exception:
            when = now
        if now - when > WEEK:
            continue
        media_id = media[link]
        try:
            comments = ig_get(f"{media_id}/comments", {"fields": "id,text,username,from", "limit": 50}).get("data", [])
        except RuntimeError as e:
            log.append({"t": now, "post": job["date"], "event": "comments_failed", "error": str(e)[:200]})
            continue
        for c in reversed(comments):  # oldest first
            if c["id"] in seen:
                continue
            seen[c["id"]] = now
            user = c.get("username", "")
            if user == my_name or str((c.get("from") or {}).get("id", "")) == my_id or not kw_match(c.get("text"), cta["kw"], cta.get("aliases") or ()):
                continue
            key = f"{media_id}:{user}"
            if key in done:
                continue
            ev = {"t": now, "post": job["date"], "user": user, "comment": (c.get("text") or "")[:60]}
            if st["sent_today"] >= MAX_PER_DAY:
                log.append(dict(ev, event="daily_limit"))
                continue
            if mode != "on":
                log.append(dict(ev, event="dry_would_send", chars=len(cta["dm"])))
                done[key] = "dry"
                continue
            try:
                ig_post(f"{my_id}/messages", {"recipient": {"comment_id": c["id"]}, "message": {"text": cta["dm"][:1000]}})
                st["sent_today"] += 1
                done[key] = now
                log.append(dict(ev, event="sent"))
                if cta.get("reply"):
                    try:
                        ig_post(f"{c['id']}/replies", {"message": cta["reply"][:300]})
                    except RuntimeError as e:
                        log.append(dict(ev, event="public_reply_failed", error=str(e)[:160]))
            except RuntimeError as e:
                done[key] = "failed"
                log.append(dict(ev, event="send_failed", error=str(e)[:300]))
    for k in [k for k, t in seen.items() if now - t > WEEK]:
        del seen[k]
    json.dump(st, open("engage/state.json", "w"), indent=1)
    json.dump(log[-200:], open("engage/log.json", "w"), ensure_ascii=False, indent=1)
    if not os.path.exists("engage/config.json"):
        json.dump(cfg, open("engage/config.json", "w"))
    save_all(["engage"], f"engage {mode}")
    print("engage", mode, "ok")


if __name__ == "__main__":
    main()
