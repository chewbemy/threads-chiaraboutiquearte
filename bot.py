#!/usr/bin/env python3
"""Threads autopost bot for ChiaraBoutiqueArte.

One run = at most one original post, followed by a first reply from the
same account with an Etsy link and the discount code. Runs alternate
between a plain profile post and a post tagged for a Threads community.
Text is written by Claude and published through the official Threads API.
State lives in state/posted.json so that reruns never double-post and
Claude never repeats itself.

Animated posts (config "visual"): when enabled, every regular post is a
looping plum-and-gold video made by code (zodiac signs, tarot, constellations,
moon phases, elements, planets) with a caption written from templates: no AI
credits, no API cost. Cadence, communities, ramp-up and the Etsy link in the
first reply every few posts work exactly as for text posts.

A ramp-up (config "ramp") raises the daily number of posts step by step
during the first days. Once every 24 hours the same run also publishes a "ghost post" (a question
that Threads archives by itself after 24 hours).

Env vars:
  ANTHROPIC_API_KEY     required (unless DRY_RUN with FAKE_TEXT)
  THREADS_ACCESS_TOKEN  required unless DRY_RUN=1
  THREADS_USER_ID       optional, default "me"
  ANTHROPIC_MODEL       optional, overrides config.json
  OPENROUTER_API_KEY    optional: if set, the models in config "openrouter_models"
                        are tried first (fallback: Claude)
  DRY_RUN=1             generate and print, publish nothing, save nothing
  FORCE=1               ignore the time window, gap and daily cap guards
"""
import datetime as dt
import difflib
import json
import os
import random
import re
import subprocess
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).parent
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
STATE_FILE = ROOT / "state" / "posted.json"

THREADS_HOST = os.environ.get("THREADS_API_HOST", "https://graph.threads.net/v1.0")
THREADS_USER = os.environ.get("THREADS_USER_ID", "me")
DRY_RUN = os.environ.get("DRY_RUN") == "1"
FORCE = os.environ.get("FORCE") == "1"
PUBLISH_WAIT = int(os.environ.get("PUBLISH_WAIT", "5"))  # text needs no media processing
MAX_LEN = 450  # Threads allows 500; we keep a margin


def log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------- state
def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"counter": 0, "posts": []}


def save_state(state):
    state["posts"] = state["posts"][-400:]
    if "ghosts" in state:
        state["ghosts"] = state["ghosts"][-60:]
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def threads_len(text):
    """Threads counts emojis by their UTF-8 byte length; be conservative."""
    return sum(1 if ord(ch) < 0x2000 else len(ch.encode("utf-8")) for ch in text)


def emojis_in(text):
    """Symbols and pictographs in the text (variation selectors and joiners ignored)."""
    return [ch for ch in text if ord(ch) >= 0x2190 and ch not in "\ufe0f\u200d"]


def emoji_rule():
    e = CONFIG["emoji"]
    return (
        f"Emojis: use {e['min']} to {e['max']} per post, ONLY from this set: {' '.join(e['palette'])}. "
        f"{e['note']} Vary which ones you pick and where they sit (opening, between lines, "
        "closing); do not copy the emoji pattern of the recent posts."
    )


# ---------------------------------------------------------------- planning
def focus():
    """config "focus": one community for every post and one product for every link."""
    return CONFIG.get("focus") or {}


def focus_products():
    """Products allowed in the link reply. With a focus product, only that one (and none
    while it is inactive, e.g. before the Etsy listing exists)."""
    products = [p for p in CONFIG["products"] if p.get("active", True) and p.get("url")]
    pid = focus().get("product")
    if pid:
        return [p for p in products if p["id"] == pid]
    return products


def pick_rotating(options, recent, key):
    """Pick the option used least recently (never used first)."""
    last_seen = {}
    for i, post in enumerate(recent):
        last_seen[post.get(key)] = i
    return min(options, key=lambda o: last_seen.get(o["id"], -1))


def plan_post(state, allow_links=True):
    recent = state["posts"]
    counter = state["counter"] + 1
    products = focus_products()
    communities = [c for c in CONFIG.get("communities", []) if c.get("active", True)]
    every = CONFIG.get("community_every", 0)

    community = None
    forced = {c["id"]: c for c in communities}.get(focus().get("community"))
    if forced:
        community = forced
    elif communities and every and counter % every == 0:
        community = pick_rotating(communities, [p for p in recent if p.get("community")], "community")

    product = None
    link_every = CONFIG.get("link_every", 0)
    if allow_links and products and link_every and counter % link_every == 0:
        pool = products
        if community:
            pool = [p for p in products if set(p["pillars"]) & set(community["pillars"])] or products
        product = pick_rotating(pool, [p for p in recent if p.get("product")], "product")

    allowed = {p["id"] for p in CONFIG["pillars"]}
    if focus().get("pillars"):
        allowed &= set(focus()["pillars"])
    if community:
        allowed &= set(community["pillars"])
    if product and allowed & set(product["pillars"]):
        allowed &= set(product["pillars"])
    pillars = [p for p in CONFIG["pillars"] if p["id"] in allowed] or CONFIG["pillars"]
    pillar = pick_rotating(pillars, recent, "pillar")
    fmt = pick_rotating(CONFIG["formats"], recent, "format")
    return counter, pillar, fmt, product, community


def ramp_day(state, now):
    """0 on the day of the first post, 1 the day after, and so on."""
    started = state.get("started")
    if not started:
        return 0
    return (now.date() - dt.date.fromisoformat(started)).days


def daily_cap(state, now):
    ramp = CONFIG.get("ramp") or {}
    steps = ramp.get("posts_per_day") or []
    full = CONFIG.get("max_posts_per_24h", 24)
    if not ramp.get("enabled") or not steps:
        return full
    day = ramp_day(state, now)
    return min(steps[day], full) if day < len(steps) else full


def links_allowed(state, now):
    ramp = CONFIG.get("ramp") or {}
    if not ramp.get("enabled"):
        return True
    return ramp_day(state, now) + 1 >= ramp.get("links_from_day", 1)


def should_run(state, now):
    """Return a reason to skip this run, or None to go ahead."""
    hours = CONFIG.get("active_hours_utc")
    start = 0
    window_minutes = 24 * 60
    if hours:
        start, end = hours["start"], hours["end"]
        inside = start <= now.hour < end if start < end else (now.hour >= start or now.hour < end)
        if not inside:
            return f"outside the active window ({start}:00-{end}:00 UTC)"
        window_minutes = ((end - start) % 24 or 24) * 60
    cap = daily_cap(state, now)
    posts = state["posts"]
    # "today" = the current window, which may run past midnight UTC
    elapsed = ((now.hour - start) % 24) * 60 + now.minute
    opened = now - dt.timedelta(minutes=elapsed, seconds=now.second)
    done = sum(1 for p in posts if dt.datetime.fromisoformat(p["date"]) >= opened)
    if done >= cap:
        return f"{done} posts today, cap is {cap} (day {ramp_day(state, now) + 1} of the ramp-up)"
    # spread today's posts evenly over the window: post number N is due at N/cap of it
    due = done * window_minutes / cap
    if elapsed + 5 < due:
        return f"next post is due {due - elapsed:.0f} minutes from now ({done}/{cap} done today)"
    if posts:
        last = dt.datetime.fromisoformat(posts[-1]["date"])
        minutes = (now - last).total_seconds() / 60
        # no catch-up bursts if the bot starts late in the day
        spacing = max(CONFIG.get("min_gap_minutes", 20), (window_minutes / cap) // 30 * 30 - 5)
        if minutes < spacing:
            return f"last post was {minutes:.0f} minutes ago (today's minimum spacing: {spacing:.0f})"
    return None


# ---------------------------------------------------------------- Claude
def build_prompt(pillar, fmt, product, recent_texts):
    v = CONFIG["voice"]
    rules = "\n".join(f"- {r}" for r in CONFIG["rules"])
    system = (
        f"You write posts for the Threads account of {v['name']}.\n"
        f"Who she is: {v['persona']}\n"
        f"Tone: {v['tone']}\n"
        f"Language: {v['language']}.\n\n"
        f"Hard rules:\n{rules}\n- {emoji_rule()}\n"
        f"- The post must be at most {CONFIG['max_post_chars']} characters.\n"
        "- Output ONLY a JSON object, no markdown fences, no commentary."
    )
    user = [
        f"Write ONE original Threads post.",
        f"Theme: {pillar['name']} - {pillar['brief']}",
        f"Format: {fmt['name']} - {fmt['brief']}",
    ]
    if product:
        user.append(
            "This post will be followed by a reply from the same account that links to a "
            f"product: \"{product['name']}\" ({product['brief']}). The post itself must stand "
            "alone as valuable content and must NOT mention the product or any shop. "
            "Also write the reply: one or two warm, low-pressure sentences (max 180 characters) "
            "that connect the post to the product. Do not include any URL, price or discount "
            "code in the reply; they are added automatically."
        )
        user.append('Return: {"post": "...", "reply": "..."}')
    else:
        user.append('Return: {"post": "..."}')
    if recent_texts:
        joined = "\n---\n".join(recent_texts)
        user.append(
            "These are the most recent posts. Do not repeat their ideas, openings or "
            f"phrasing:\n---\n{joined}\n---"
        )
    return system, "\n\n".join(user)


LAST_MODEL = None


def call_openrouter(system, user, model):
    resp = requests.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {os.environ['OPENROUTER_API_KEY']}",
            "content-type": "application/json",
        },
        json={
            "model": model,
            "max_tokens": 1500,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        },
        timeout=90,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"OpenRouter error {resp.status_code}: {resp.text[:300]}")
    data = resp.json()
    if data.get("error"):
        raise RuntimeError(f"OpenRouter error: {str(data['error'])[:300]}")
    return data["choices"][0]["message"].get("content") or ""


def call_anthropic(system, user, model):
    resp = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": os.environ["ANTHROPIC_API_KEY"],
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        json={
            "model": model,
            "max_tokens": 1500,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        },
        timeout=90,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Claude API error {resp.status_code}: {resp.text[:500]}")
    data = resp.json()
    if data.get("stop_reason") not in (None, "end_turn"):
        log(f"model stop_reason: {data.get('stop_reason')}")
    return "".join(b.get("text", "") for b in data["content"] if b.get("type") == "text")


def call_claude(system, user):
    """Ask the text model. Tries the OpenRouter models in config.json first (test of
    GLM-5.3-Flash), then falls back to Claude, so the account never stops posting."""
    global LAST_MODEL
    if os.environ.get("OPENROUTER_API_KEY"):
        for model in CONFIG.get("openrouter_models", []):
            try:
                text = call_openrouter(system, user, model)
                if text.strip():
                    LAST_MODEL = model
                    log(f"text model: {model}")
                    return text
            except Exception as exc:  # noqa: BLE001
                log(f"{model} failed, trying the next model: {exc}")
    model = os.environ.get("ANTHROPIC_MODEL") or CONFIG["model"]
    LAST_MODEL = model
    log(f"text model: {model}")
    return call_anthropic(system, user, model)


def parse_json(raw):
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end == -1:
        raise ValueError(f"no JSON object in model output: {raw[:200]!r}")
    return json.loads(raw[start : end + 1])


def check_text(text, recent_texts, limit, min_emoji=0, max_emoji=None):
    """Return a reason string if the text is not acceptable, else None."""
    if not text or not text.strip():
        return "empty"
    found = emojis_in(text)
    palette = set("".join(CONFIG["emoji"]["palette"]))
    outside = [ch for ch in found if ch not in palette]
    if outside:
        return f"emoji outside the allowed set: {' '.join(sorted(set(outside)))}"
    max_emoji = CONFIG["emoji"]["max"] if max_emoji is None else max_emoji
    if not min_emoji <= len(found) <= max_emoji:
        return f"{len(found)} emojis (allowed: {min_emoji} to {max_emoji})"
    if threads_len(text) > limit:
        return f"too long ({threads_len(text)} > {limit})"
    if re.search(r"https?://|www\.", text):
        return "contains a link"
    if text.count("#") > 1:
        return "more than one hashtag"
    low = text.lower()
    for banned in CONFIG.get("banned_phrases", []):
        if banned.lower() in low:
            return f"banned phrase: {banned}"
    for old in recent_texts:
        if difflib.SequenceMatcher(None, low, old.lower()).ratio() > 0.6:
            return "too similar to a recent post"
    return None


def generate(pillar, fmt, product, state):
    recent_texts = [p["text"] for p in state["posts"][-CONFIG.get("memory_posts", 25):]]
    system, user = build_prompt(pillar, fmt, product, recent_texts)
    problem = None
    for attempt in range(1, 4):
        prompt = user if not problem else f"{user}\n\nYour previous attempt was rejected: {problem}. Fix it. Reply with ONLY the JSON object, no other text."
        try:
            out = parse_json(call_claude(system, prompt))
        except (ValueError, json.JSONDecodeError) as exc:
            problem = f"invalid JSON ({exc})"
            log(f"attempt {attempt}: {problem}")
            continue
        post = (out.get("post") or "").strip()
        reply = (out.get("reply") or "").strip() if product else ""
        problem = check_text(post, recent_texts, CONFIG["max_post_chars"], min_emoji=CONFIG["emoji"]["min"])
        if not problem and product:
            problem = check_text(reply, [], 200, max_emoji=1)
            if problem:
                problem = f"reply {problem}"
        if not problem:
            return post, reply
        log(f"attempt {attempt}: {problem}")
    raise RuntimeError(f"could not get a valid post after 3 attempts: {problem}")


def generate_ghost(state):
    g = CONFIG["ghost"]
    v = CONFIG["voice"]
    recent = [p["text"] for p in state.get("ghosts", [])[-30:]]
    system = (
        f"You write for the Threads account of {v['name']}.\nTone: {v['tone']}\n"
        f"Language: {v['language']}.\n- {emoji_rule()}\n"
        "- No links, no hashtags, no product or shop mentions, no engagement bait.\n"
        "- Never state today's date, weekday, season, moon phase or sky positions.\n"
        "- Output ONLY a JSON object, no markdown fences."
    )
    user = (
        f"Write ONE short question for a Threads ghost post (it disappears after 24 hours and "
        f"people answer privately). {g['brief']} Maximum {g['max_chars']} characters.\n"
        'Return: {"post": "..."}'
    )
    if recent:
        user += "\n\nRecent questions, do not repeat their ideas:\n- " + "\n- ".join(recent)
    problem = None
    for attempt in range(1, 4):
        prompt = user if not problem else f"{user}\n\nYour previous attempt was rejected: {problem}. Fix it. Reply with ONLY the JSON object, no other text."
        try:
            text = (parse_json(call_claude(system, prompt)).get("post") or "").strip()
        except (ValueError, json.JSONDecodeError) as exc:
            problem = f"invalid JSON ({exc})"
            continue
        problem = check_text(text, recent, g["max_chars"], min_emoji=CONFIG["emoji"]["min"])
        if not problem and "?" not in text:
            problem = "it is not a question"
        if not problem:
            return text
        log(f"ghost attempt {attempt}: {problem}")
    raise RuntimeError(f"could not get a valid ghost question: {problem}")


def ghost_due(state, now):
    g = CONFIG.get("ghost") or {}
    if not g.get("enabled"):
        return False
    ghosts = state.get("ghosts", [])
    if not ghosts:
        return True
    last = dt.datetime.fromisoformat(ghosts[-1]["date"])
    return (now - last).total_seconds() >= g.get("every_hours", 24) * 3600 - 600


def run_ghost(state):
    text = generate_ghost(state)
    log("\n--- GHOST POST ---\n" + text)
    if DRY_RUN:
        return
    ghost_id = publish(text, extra={"is_ghost_post": "true"})
    log(f"Published ghost post {ghost_id}")
    state.setdefault("ghosts", []).append(
        {"date": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "text": text, "thread_id": ghost_id}
    )
    save_state(state)


def build_reply(reply_intro, product):
    parts = [reply_intro]
    coupon = CONFIG.get("coupon") or {}
    if coupon.get("code"):
        parts.append(coupon["text"].format(code=coupon["code"]))
    parts.append(product["url"])
    text = "\n\n".join(parts)
    if threads_len(text) > MAX_LEN:
        text = "\n\n".join([reply_intro, product["url"]])
    return text


# ---------------------------------------------------------------- Threads
def threads_post(path, params):
    token = os.environ["THREADS_ACCESS_TOKEN"]
    resp = requests.post(
        f"{THREADS_HOST}/{path}", data={**params, "access_token": token}, timeout=60
    )
    try:
        body = resp.json()
    except ValueError:
        body = {"raw": resp.text[:300]}
    if resp.status_code != 200 or "id" not in body:
        raise RuntimeError(f"Threads API error on {path} ({resp.status_code}): {body}")
    return body["id"]


def publish(text, reply_to=None, topic_tag=None, extra=None):
    params = {"media_type": "TEXT", "text": text, **(extra or {})}
    if reply_to:
        params["reply_to_id"] = reply_to
    elif topic_tag:
        params["topic_tag"] = topic_tag
    container = threads_post(f"{THREADS_USER}/threads", params)
    time.sleep(PUBLISH_WAIT)  # short pause, then retry below if the container is not ready
    last = None
    for attempt in range(3):
        try:
            return threads_post(f"{THREADS_USER}/threads_publish", {"creation_id": container})
        except RuntimeError as exc:
            last = exc
            log(f"publish attempt {attempt + 1} failed: {exc}")
            time.sleep(15)
    raise last


# ---------------------------------------------------------------- animated posts
class VisualFallback(Exception):
    """Video could not be made or published: nothing went out, post text instead."""


VISUAL_COMMUNITY_PILLARS = {
    "astrology": ["astrology", "moon"],
    "manifestation": ["scripting", "money", "moon", "journaling"],
}


def git(*args):
    out = subprocess.run(["git", "-c", "user.name=threads-bot",
                          "-c", "user.email=threads-bot@users.noreply.github.com", *args],
                         cwd=ROOT, capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {out.stderr.strip()[:400]}")
    return out.stdout.strip()


def push_media(path, keep_days):
    """Commit the video (and drop old ones) so that it has a public URL."""
    media_dir = path.parent
    cutoff = time.time() - keep_days * 86400
    for old in media_dir.glob("*.mp4"):
        if old != path and old.stat().st_mtime < cutoff:
            old.unlink()
    git("add", "-A", str(media_dir.relative_to(ROOT)))
    git("commit", "-m", f"media: {path.name}")
    for attempt in range(3):
        try:
            git("pull", "--rebase")
            git("push")
            break
        except RuntimeError as exc:
            if attempt == 2:
                raise
            log(f"push retry: {exc}")
            time.sleep(5)
    return git("rev-parse", "HEAD")


def media_url(rel_path, sha):
    repo = os.environ.get("GITHUB_REPOSITORY", "chewbemy/threads-chiaraboutiquearte")
    host = (CONFIG.get("visual") or {}).get("host", "jsdelivr")
    if host == "raw":
        return f"https://raw.githubusercontent.com/{repo}/{sha}/{rel_path}"
    return f"https://cdn.jsdelivr.net/gh/{repo}@{sha}/{rel_path}"


def wait_for_url(url, seconds=90):
    for _ in range(seconds // 5):
        try:
            r = requests.head(url, timeout=15, allow_redirects=True)
            if r.status_code == 200:
                return
        except requests.RequestException:
            pass
        time.sleep(5)
    raise RuntimeError(f"video not reachable at {url} (is the repository public?)")


def publish_video(video_url, text, topic_tag=None, wait_max=300):
    params = {"media_type": "VIDEO", "video_url": video_url, "text": text}
    if topic_tag:
        params["topic_tag"] = topic_tag
    container = threads_post(f"{THREADS_USER}/threads", params)
    token = os.environ["THREADS_ACCESS_TOKEN"]
    waited = 0
    while waited < wait_max:
        time.sleep(10)
        waited += 10
        st = requests.get(f"{THREADS_HOST}/{container}",
                          params={"fields": "status,error_message", "access_token": token}, timeout=30).json()
        status = st.get("status")
        if status == "FINISHED":
            return threads_post(f"{THREADS_USER}/threads_publish", {"creation_id": container})
        if status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Threads could not process the video: {st}")
    raise RuntimeError("Threads did not finish processing the video in time")


class _LibraryDone(Exception):
    def __init__(self, thread_id):
        super().__init__(thread_id)
        self.thread_id = thread_id


def geometry_due(state, now):
    """Sacred geometry posts (config "geometry"): a daily quota that grows day by day
    (per_day list, counted from start_date) and replaces regular posts, spread evenly."""
    g = CONFIG.get("geometry") or {}
    if not g.get("enabled") or not g.get("start_date"):
        return False
    day = (now.date() - dt.date.fromisoformat(g["start_date"])).days
    steps = g.get("per_day") or []
    if day < 0 or not steps:
        return False
    quota = steps[min(day, len(steps) - 1)]
    today = now.date().isoformat()
    todays = [p for p in state["posts"] if p.get("date", "")[:10] == today]
    done = sum(1 for p in todays if str(p.get("subject", "")).startswith("geometry:"))
    if done >= quota:
        return False
    # spread: one geometry post every (cap / quota) posts
    cap = max(1, daily_cap(state, now))
    every = max(1, cap // max(1, quota))
    return len(todays) % every == every - 1 or len(todays) >= cap - (quota - done)


def run_visual(state, now):
    from visuals import captions, render
    from visuals.pick import pick_subject

    vis = CONFIG["visual"]
    rng = random.Random()
    recent = state["posts"]
    counter = state["counter"] + 1
    history = [p.get("subject") for p in recent if p.get("subject")]
    communities = {c["id"]: c for c in CONFIG.get("communities", []) if c.get("active", True)}
    every = CONFIG.get("community_every", 0)

    # focus.share: most posts are zodiac signs / constellations in Astrology Threads (with the
    # pack link); the rest are tests: other subjects (tarot, moon, planets, elements) in the
    # other communities, without links, to keep learning what else works.
    share = focus().get("share", 1.0) if focus() else 1.0
    testing = bool(focus()) and rng.random() >= share
    geo = geometry_due(state, now)
    if geo:
        testing = False
        subject = pick_subject(history, today=now.date(), avoid_last=vis.get("geometry_avoid_last", 6), rng=rng,
                               kinds=["geometry"])
        gcfg = CONFIG.get("geometry") or {}
        allc = {c["id"]: c for c in CONFIG.get("communities", [])}   # geometry may use communities kept off for the rest
        rota = [cid for cid in gcfg.get("communities", []) if cid in allc]
        n_geo = sum(1 for p in recent if str(p.get("subject", "")).startswith("geometry:"))
        community = allc[rota[n_geo % len(rota)]] if rota else None
    elif testing:
        focus_kinds = set(vis.get("kinds") or [])
        test_kinds = [k for k in ("tarot", "moon", "planet", "element") if k not in focus_kinds]
        # half of the tests are Major Arcana (tarot deck on Etsy, Tarot Threads community)
        if "tarot" in test_kinds and rng.random() < vis.get("tarot_test_share", 0.5):
            test_kinds = ["tarot"]
        subject = pick_subject(history, today=now.date(), avoid_last=vis.get("avoid_last", 30), rng=rng,
                               kinds=test_kinds or None)
        others = [c for cid, c in communities.items() if cid != focus().get("community")]
        community = pick_rotating(others, [p for p in recent if p.get("test") and p.get("community")],
                                  "community") if others else None
        if subject["kind"] == "tarot" and "tarot" in communities:
            community = communities["tarot"]
    else:
        # the new engraving videos (signs) get most of the focus posts; signs may repeat
        # after a few posts (good ones are worth reposting), constellations fill the rest
        if "sign" in (vis.get("kinds") or []) and rng.random() < vis.get("sign_share", 0.5):
            subject = pick_subject(history, today=now.date(), avoid_last=vis.get("sign_avoid_last", 6),
                                   rng=rng, kinds=["sign"])
        else:
            subject = pick_subject(history, today=now.date(), avoid_last=vis.get("avoid_last", 30), rng=rng,
                                   kinds=vis.get("kinds"), zodiac_constellations=vis.get("zodiac_constellations", False))
        if focus().get("community") in communities:
            community = communities[focus()["community"]]
        else:
            community = communities.get(subject["community"]) if every and counter % every == 0 else None

    product = None
    link_every = CONFIG.get("link_every", 0)
    products = [] if (testing or geo) else focus_products()
    if testing and subject["kind"] == "tarot":
        products = [p for p in CONFIG.get("products", []) if p.get("active", True) and "tarot" in p.get("pillars", [])]
    if links_allowed(state, now) and products and link_every and counter % link_every == 0:
        wanted = set(VISUAL_COMMUNITY_PILLARS.get(subject["community"], []))
        pool = [p for p in products if set(p["pillars"]) & wanted] or products
        product = pick_rotating(pool, [p for p in recent if p.get("product")], "product")

    palette = CONFIG["emoji"]["palette"]
    recent_texts = [p["text"] for p in recent[-CONFIG.get("memory_posts", 25):]]
    # templates: try several and keep the one least similar to the recent posts
    best, best_score = None, 2.0
    for _ in range(12):
        candidate = captions.make_caption(subject, palette, rng)
        if check_text(candidate, [], CONFIG["max_post_chars"], min_emoji=CONFIG["emoji"]["min"]):
            continue
        score = max((difflib.SequenceMatcher(None, candidate.lower(), t.lower()).ratio() for t in recent_texts), default=0)
        if score < best_score:
            best, best_score = candidate, score
        if score <= 0.6:
            break
    caption = best or captions.make_caption(subject, palette, rng)
    # bio call to action: on some posts WITHOUT the link reply, one short line that points
    # to the shop link in the bio (config "bio_cta"), to bring more visits to the shop
    cta = CONFIG.get("bio_cta") or {}
    if cta.get("enabled") and not product and cta.get("lines") and rng.random() < cta.get("share", 0.25):
        line = rng.choice(cta["lines"])
        if len(emojis_in(caption)) + len(emojis_in(line)) > CONFIG["emoji"]["max"]:
            line = line.rstrip(" " + "".join(CONFIG["emoji"]["palette"]))  # keep the emoji cap
        if threads_len(caption) + 2 + threads_len(line) <= CONFIG["max_post_chars"]:
            caption = f"{caption}\n\n{line}"
    if product and product.get("reply_intros"):
        intro = rng.choice(product["reply_intros"])
        intro = f"{intro} {rng.choice(palette)}" if rng.random() < 0.6 else intro
    else:
        intro = captions.make_reply_intro(palette, rng)
    reply = build_reply(intro, product) if product else ""

    log(f"Post #{counter} | {'TEST ' if testing else ''}VIDEO {subject['key']} | "
        f"{'community: ' + community['topic_tag'] if community else 'profile post'} | "
        f"product: {product['id'] if product else '-'}")
    log("\n--- CAPTION ---\n" + caption)
    if reply:
        log("\n--- FIRST REPLY ---\n" + reply)

    media_dir = ROOT / vis.get("media_dir", "media")
    media_dir.mkdir(exist_ok=True)
    path = media_dir / f"{now.strftime('%Y%m%d-%H%M%S')}-{subject['key'].replace(':', '-')}.mp4"
    library = vis.get("library") or {}
    try:
        if subject["key"] in library:
            # pre-rendered "engraving v4" video (gold on violet), already hosted: no render, no push
            url = library[subject["key"]]
            log(f"Library video for {subject['key']}: {url}")
            if DRY_RUN:
                log("\nDRY_RUN=1: nothing published, state not saved.")
                return 0
            wait_for_url(url)
            thread_id = publish_video(url, caption, topic_tag=community["topic_tag"] if community else None)
            raise _LibraryDone(thread_id)
        t0 = time.time()
        render.render(subject, rng.randrange(10 ** 9), str(path))
        log(f"Rendered {path.name} in {time.time() - t0:.0f}s ({path.stat().st_size // 1024} KB)")
        if DRY_RUN:
            log("\nDRY_RUN=1: video rendered, nothing published, state not saved.")
            return 0
        sha = push_media(path, vis.get("keep_days", 3))
        url = media_url(str(path.relative_to(ROOT)), sha)
        wait_for_url(url)
        thread_id = publish_video(url, caption, topic_tag=community["topic_tag"] if community else None)
    except _LibraryDone as done:
        thread_id = done.thread_id
    except Exception as exc:  # nothing was published: the caller falls back to a text post
        raise VisualFallback(str(exc)) from exc
    log(f"\nPublished video post {thread_id}")
    entry = {
        "date": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "text": caption,
        "pillar": "visual:" + subject["kind"],
        "test": testing,
        "format": "video",
        "subject": subject["key"],
        "product": product["id"] if product else None,
        "community": community["id"] if community else None,
        "thread_id": thread_id,
        "reply_id": None,
    }
    state["counter"] = counter
    state.setdefault("started", entry["date"][:10])
    state["posts"].append(entry)
    save_state(state)

    if reply:
        try:
            entry["reply_id"] = publish(reply, reply_to=thread_id)
            log(f"Published reply {entry['reply_id']}")
            save_state(state)
        except RuntimeError as exc:
            log(f"Post is live but the reply failed: {exc}")
            return 1
    return 0


# ---------------------------------------------------------------- shop photo posts
def shop_due(state, now):
    """Photo posts of the real pendants (config "shop_posts"): daily quota growing from
    start_date, each with a first reply linking its Etsy listing. Spread over the day."""
    g = CONFIG.get("shop_posts") or {}
    if not g.get("enabled") or not g.get("start_date") or not g.get("items"):
        return False
    day = (now.date() - dt.date.fromisoformat(g["start_date"])).days
    steps = g.get("per_day") or []
    if day < 0 or not steps:
        return False
    quota = steps[min(day, len(steps) - 1)]
    today = now.date().isoformat()
    todays = [p for p in state["posts"] if p.get("date", "")[:10] == today]
    done = sum(1 for p in todays if str(p.get("subject", "")).startswith("shop:"))
    if done >= quota:
        return False
    cap = max(1, daily_cap(state, now))
    every = max(2, cap // max(1, quota))
    return len(todays) % every == every // 2 or len(todays) >= cap - (quota - done)


def publish_image(image_url, text, topic_tag=None, wait_max=120):
    params = {"media_type": "IMAGE", "image_url": image_url, "text": text}
    if topic_tag:
        params["topic_tag"] = topic_tag
    container = threads_post(f"{THREADS_USER}/threads", params)
    token = os.environ["THREADS_ACCESS_TOKEN"]
    waited = 0
    while waited < wait_max:
        time.sleep(5)
        waited += 5
        st = requests.get(f"{THREADS_HOST}/{container}",
                          params={"fields": "status,error_message", "access_token": token}, timeout=30).json()
        status = st.get("status")
        if status == "FINISHED":
            return threads_post(f"{THREADS_USER}/threads_publish", {"creation_id": container})
        if status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Threads could not process the image: {st}")
    raise RuntimeError("Threads did not finish processing the image in time")


def run_shop(state, now):
    g = CONFIG["shop_posts"]
    rng = random.Random()
    recent = state["posts"]
    shop_hist = [p.get("subject") for p in recent if str(p.get("subject", "")).startswith("shop:")]
    last = shop_hist[-(len(g["items"]) - 1):] if len(g["items"]) > 1 else []
    pool = [i for i in g["items"] if "shop:" + i["id"] not in last] or g["items"]
    item = rng.choice(pool)
    allc = {c["id"]: c for c in CONFIG.get("communities", [])}
    rota = [cid for cid in g.get("communities", []) if cid in allc]
    if item.get("communities"):
        rota = [cid for cid in item["communities"] if cid in allc] or rota
    community = allc[rota[len(shop_hist) % len(rota)]] if rota else None
    hooks = item.get("hooks") or g["hooks"]
    palette = CONFIG["emoji"]["palette"]
    recent_texts = [p["text"] for p in recent[-CONFIG.get("memory_posts", 25):]]
    best, best_score = None, 2.0
    for _ in range(10):
        hook = rng.choice(hooks).format(e=rng.choice(palette))
        cand = f"{hook}\n\n{rng.choice(item['lines'])}"
        score = max((difflib.SequenceMatcher(None, cand.lower(), t.lower()).ratio() for t in recent_texts), default=0)
        if score < best_score:
            best, best_score = cand, score
        if score <= 0.6:
            break
    caption = best
    intro = rng.choice(g["reply_intros"])
    product = {"id": "shop_" + item["id"], "url": item["url"]}
    reply = build_reply(intro, product)
    counter = state["counter"] + 1
    log(f"Post #{counter} | SHOP PHOTO {item['id']} | "
        f"{'community: ' + community['topic_tag'] if community else 'profile post'}")
    log("\n--- CAPTION ---\n" + caption + "\n--- FIRST REPLY ---\n" + reply)
    if DRY_RUN:
        log("\nDRY_RUN=1: nothing published, state not saved.")
        return 0
    try:
        sha = git("log", "-1", "--format=%H", "--", item["image"])
        url = media_url(item["image"], sha)
        wait_for_url(url)
        thread_id = publish_image(url, caption, topic_tag=community["topic_tag"] if community else None)
    except Exception as exc:
        raise VisualFallback(str(exc)) from exc
    log(f"\nPublished shop photo post {thread_id}")
    entry = {
        "date": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "text": caption, "pillar": "shop", "test": False, "format": "image",
        "subject": "shop:" + item["id"], "product": product["id"],
        "community": community["id"] if community else None,
        "thread_id": thread_id, "reply_id": None,
    }
    state["counter"] = counter
    state.setdefault("started", entry["date"][:10])
    state["posts"].append(entry)
    save_state(state)
    try:
        entry["reply_id"] = publish(reply, reply_to=thread_id)
        log(f"Published reply {entry['reply_id']}")
        save_state(state)
    except RuntimeError as exc:
        log(f"Post is live but the reply failed: {exc}")
        return 1
    return 0


# ---------------------------------------------------------------- Moon Tarot Wheel videos
def wheel_due(state, now):
    """One spin-of-the-wheel video with a mini reading per slot (config "wheel": hours_utc),
    replacing a regular post. per_day grows from start_date."""
    g = CONFIG.get("wheel") or {}
    if not g.get("enabled") or not g.get("start_date"):
        return False
    day = (now.date() - dt.date.fromisoformat(g["start_date"])).days
    steps = g.get("per_day") or [1]
    if day < 0:
        return False
    slots = sorted(g.get("hours_utc") or [19])[: steps[min(day, len(steps) - 1)]]
    today = now.date().isoformat()
    done = sum(1 for p in state["posts"] if p.get("date", "")[:10] == today
               and str(p.get("subject", "")).startswith("wheel:"))
    return done < sum(1 for h in slots if now.hour >= h)


def run_wheel(state, now):
    g = CONFIG["wheel"]
    items = json.loads((ROOT / g["items_file"]).read_text(encoding="utf-8"))
    hist = [p["subject"] for p in state["posts"] if str(p.get("subject", "")).startswith("wheel:")]
    recent = set(hist[-(len(items) - 1):])
    item = next((i for i in items if "wheel:" + i["id"] not in recent), items[0])
    allc = {c["id"]: c for c in CONFIG.get("communities", [])}
    rota = [cid for cid in g.get("communities", []) if cid in allc]
    community = allc[rota[len(hist) % len(rota)]] if rota else None
    hook = g["hooks"][len(hist) % len(g["hooks"])].format(card=item["card"], e=random.choice(CONFIG["emoji"]["palette"]))
    caption = f"{hook}\n\n{item['text']}\n\n{item['ask']}"
    # the shop link goes only under one post every link_every, never in the post itself
    reply = ""
    if len(hist) % g.get("link_every", 2) == g.get("link_every", 2) - 1:
        reply = f"{random.choice(g['reply_intros'])}\n\n{g['url']}"
    counter = state["counter"] + 1
    log(f"Post #{counter} | WHEEL {item['id']} | "
        f"{'community: ' + community['topic_tag'] if community else 'profile post'}")
    log("\n--- CAPTION ---\n" + caption + ("\n--- FIRST REPLY ---\n" + reply if reply else ""))
    if DRY_RUN:
        log("\nDRY_RUN=1: nothing published, state not saved.")
        return 0
    try:
        wait_for_url(item["video"])
        thread_id = publish_video(item["video"], caption, topic_tag=community["topic_tag"] if community else None)
    except Exception as exc:
        raise VisualFallback(str(exc)) from exc
    log(f"\nPublished wheel post {thread_id}")
    entry = {
        "date": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "text": caption, "pillar": "tarot", "test": True, "format": "video",
        "subject": "wheel:" + item["id"], "product": "moon_tarot_wheel" if reply else None,
        "community": community["id"] if community else None,
        "thread_id": thread_id, "reply_id": None,
    }
    state["counter"] = counter
    state.setdefault("started", entry["date"][:10])
    state["posts"].append(entry)
    save_state(state)
    if reply:
        try:
            entry["reply_id"] = publish(reply, reply_to=thread_id)
            log(f"Published reply {entry['reply_id']}")
            save_state(state)
        except RuntimeError as exc:
            log(f"Post is live but the reply failed: {exc}")
            return 1
    return 0


# ---------------------------------------------------------------- daily horoscope (text only)
SIGN_DATES = [("Aries","Mar 21 – Apr 19"),("Taurus","Apr 20 – May 20"),("Gemini","May 21 – Jun 20"),
    ("Cancer","Jun 21 – Jul 22"),("Leo","Jul 23 – Aug 22"),("Virgo","Aug 23 – Sep 22"),
    ("Libra","Sep 23 – Oct 22"),("Scorpio","Oct 23 – Nov 21"),("Sagittarius","Nov 22 – Dec 21"),
    ("Capricorn","Dec 22 – Jan 19"),("Aquarius","Jan 20 – Feb 18"),("Pisces","Feb 19 – Mar 20")]


def run_horoscope(state, now):
    """Text-only 'today's horoscope for <sign>' post in Astrology Threads (config "horoscope")."""
    from visuals import captions
    recent = state["posts"]
    counter = state["counter"] + 1
    done = [p.get("subject") for p in recent[-12:] if str(p.get("subject", "")).startswith("horoscope:")]
    signs = [s for s in SIGN_DATES if "horoscope:" + s[0].lower() not in done] or SIGN_DATES
    sign, dates = random.choice(signs)
    communities = {c["id"]: c for c in CONFIG.get("communities", []) if c.get("active", True)}
    community = communities.get((focus() or {}).get("community", "astrology"))
    palette = " ".join(CONFIG["emoji"]["palette"])
    day = now.strftime("%A, %B %-d")
    system = ("You write short daily horoscopes for Threads as Chiara: warm, simple, concrete, never fearful, "
              "never medical, financial or legal advice. English for an international audience. Reply with ONLY JSON.")
    user = (f"Write today's horoscope for {sign} ({dates}). Today is {day}.\n"
            f"Start exactly with: '{sign} · today' on the first line, then a blank line, then 2-3 short sentences: "
            "one about energy or mood, one small practical suggestion for today, optionally one about love or work. "
            "End with a short question or invitation that makes people reply. "
            f"Use 2 or 3 emoji only from this set: {palette}. Max 380 characters, no hashtags, no links.\n"
            'JSON: {"post": "..."}')
    recent_texts = [p["text"] for p in recent[-CONFIG.get("memory_posts", 25):]]
    post, problem = None, None
    for attempt in range(3):
        prompt = user if not problem else f"{user}\n\nPrevious attempt rejected: {problem}. Fix it."
        try:
            post = (parse_json(call_claude(system, prompt)).get("post") or "").strip()
        except (ValueError, json.JSONDecodeError) as exc:
            problem = f"invalid JSON ({exc})"
            continue
        problem = check_text(post, recent_texts, CONFIG["max_post_chars"], min_emoji=CONFIG["emoji"]["min"])
        if not problem:
            break
    if problem:
        raise VisualFallback(f"horoscope text rejected: {problem}")
    product = None
    link_every = CONFIG.get("link_every", 0)
    products = focus_products()
    if links_allowed(state, now) and products and link_every and counter % link_every == 0:
        product = pick_rotating(products, [p for p in recent if p.get("product")], "product")
    reply = build_reply(captions.make_reply_intro(CONFIG["emoji"]["palette"], random.Random()), product) if product else ""
    log(f"Post #{counter} | HOROSCOPE {sign} | community: {community['topic_tag'] if community else '-'}")
    log("\n--- POST ---\n" + post)
    if DRY_RUN:
        log("\nDRY_RUN=1: nothing published, state not saved.")
        return 0
    thread_id = publish(post, topic_tag=community["topic_tag"] if community else None)
    entry = {"date": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "text": post,
             "pillar": "horoscope", "test": False, "format": "text", "subject": "horoscope:" + sign.lower(),
             "product": product["id"] if product else None, "community": community["id"] if community else None,
             "thread_id": thread_id, "reply_id": None}
    state["counter"] = counter
    state["posts"].append(entry)
    save_state(state)
    if reply:
        try:
            entry["reply_id"] = publish(reply, reply_to=thread_id)
            save_state(state)
        except RuntimeError as exc:
            log(f"Post is live but the reply failed: {exc}")
            return 1
    return 0


# ---------------------------------------------------------------- main
def main():
    state = load_state()
    now = dt.datetime.now(dt.timezone.utc)
    if not (FORCE or DRY_RUN):
        skip = should_run(state, now)
        if skip:
            log(f"Skipping: {skip}.")
            return 0

    if ghost_due(state, now):
        try:
            run_ghost(state)
        except RuntimeError as exc:  # the regular post must go out anyway
            log(f"Ghost post failed: {exc}")

    if wheel_due(state, now):
        try:
            return run_wheel(state, now)
        except (VisualFallback, OSError, ValueError, KeyError) as exc:
            log(f"Wheel post not possible this time ({exc}); regular post instead.")

    if shop_due(state, now):
        try:
            return run_shop(state, now)
        except VisualFallback as exc:
            log(f"Shop photo post not possible this time ({exc}); regular post instead.")

    hz = CONFIG.get("horoscope") or {}
    if hz.get("enabled") and random.random() < hz.get("share", 0.3) and not geometry_due(state, now):
        try:
            return run_horoscope(state, now)
        except (VisualFallback, RuntimeError) as exc:
            log(f"Horoscope post not possible this time ({exc}); video instead.")

    if (CONFIG.get("visual") or {}).get("enabled"):
        try:
            return run_visual(state, now)
        except VisualFallback as exc:
            log(f"Video post not possible this time ({exc}); posting text instead.")

    counter, pillar, fmt, product, community = plan_post(state, links_allowed(state, now))
    log(
        f"Post #{counter} | {'community: ' + community['topic_tag'] if community else 'profile post'}"
        f" | theme: {pillar['id']} | format: {fmt['id']} | product: {product['id'] if product else '-'}"
    )

    post, reply_intro = generate(pillar, fmt, product, state)
    reply = build_reply(reply_intro, product) if product else ""
    log("\n--- POST ---\n" + post)
    if reply:
        log("\n--- FIRST REPLY ---\n" + reply)

    if DRY_RUN:
        log("\nDRY_RUN=1: nothing published, state not saved.")
        return 0

    thread_id = publish(post, topic_tag=community["topic_tag"] if community else None)
    log(f"\nPublished post {thread_id}")
    entry = {
        "date": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "text": post,
        "pillar": pillar["id"],
        "format": fmt["id"],
        "model": LAST_MODEL,
        "product": product["id"] if product else None,
        "community": community["id"] if community else None,
        "thread_id": thread_id,
        "reply_id": None,
    }
    state["counter"] = counter
    state.setdefault("started", entry["date"][:10])
    state["posts"].append(entry)
    save_state(state)  # save right away: a failed reply must not cause a duplicate post

    if reply:
        try:
            entry["reply_id"] = publish(reply, reply_to=thread_id)
            log(f"Published reply {entry['reply_id']}")
            save_state(state)
        except RuntimeError as exc:
            log(f"Post is live but the reply failed: {exc}")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
