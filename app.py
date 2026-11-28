"""
NSCLP site.

Based on the official SCLP-Web (TheHaloDeveloper), with the frontend taken
wholesale and the backend adapted:

  - no Roblox sign-in (so no ROBLOX_* secrets, no session handling)
  - staff comes from the sheet's credits tab, not a local Discord bot
  - Tower of the Day rotates daily from the sheet the NSCLP bot writes,
    rather than weekly on a fixed schedule
  - data rebuilds on the first request after it goes stale, which works on
    Vercel; a background thread would not survive between requests

Everything else - the power-mean pack XP, /data.js with content-hash
caching, parallel sheet fetching - is theirs.
"""

import base64
import hashlib
import json
import math
import os
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import pycountry
import requests
from dotenv import load_dotenv
from flask import (Flask, jsonify, make_response, redirect, render_template,
                   request, session, url_for)
from werkzeug.middleware.proxy_fix import ProxyFix

load_dotenv()

# ===========================================================================
# CONFIG
# ===========================================================================

SHEET_ID = os.getenv("SHEET_ID", "1GcbxyVskhfp-reab4yksg74vlsEkMyZIWQE6AkA7jxE")
SITE_NAME = os.getenv("SITE_NAME", "NSCLP Official")
SITE_TAGLINE = os.getenv("SITE_TAGLINE", "Non-Soul Crushing Leaderboard Project")
DISCORD_INVITE = os.getenv("DISCORD_INVITE", "https://discord.gg/t9crQndHyn")

# (upper limit, name) - a tower is the first tier whose limit it falls under
diffs = [(900, "Insane"), (1000, "Extreme"), (1100, "Terrifying"),
         (1200, "Catastrophic"), (1300, "Horrific"), (1400, "Unreal"),
         (99999, "Nil")]


def tower_xp_for(difficulty):
    return math.floor((3 ** ((difficulty - 800) / 100)) * 100)


# The bot picks a new tower every 24 hours
SCOTW_PERIOD = 24 * 60 * 60

# Colours for the credits list, by role name (lowercased). Anything not
# listed renders in the default text colour.
ROLE_COLORS = {
    "owners": "#1abc9c", "owner": "#1abc9c",
    "developer": "#82c075", "developers": "#82c075",
    "managers": "#9b59b6", "manager": "#9b59b6",
    "former staff": "#49559e",
}

# ===========================================================================

REFRESH_SECONDS = int(os.getenv("REFRESH_SECONDS", "900"))

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

# ---------------------------------------------------------------------------
# Roblox sign-in.
#
# ROBLOX_CLIENT_ID / ROBLOX_CLIENT_SECRET come from the OAuth app registered
# at create.roblox.com (redirect URI must be <site>/callback, scopes
# "openid profile"). If either is missing, the site runs with no sign-in
# instead of failing to boot.
#
# The session cookie is signed with a key derived from the client secret, so
# it stays the same across deploys without storing another secret.
# ---------------------------------------------------------------------------

ROBLOX_CLIENT_ID = os.getenv("ROBLOX_CLIENT_ID")
ROBLOX_CLIENT_SECRET = os.getenv("ROBLOX_CLIENT_SECRET")
LOGIN_ENABLED = bool(ROBLOX_CLIENT_ID and ROBLOX_CLIENT_SECRET)

app.secret_key = hashlib.sha256(
    f"session-{ROBLOX_CLIENT_SECRET or os.getenv('GOOGLE_SHEETS_API_KEY', 'nsclp')}".encode()
).hexdigest()
app.config.update(SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_HTTPONLY=True,
                  PERMANENT_SESSION_LIFETIME=timedelta(days=30))


def player_identity(player):
    """What ?u= uses to address a player: their userid if the sheet has one."""
    return str(player.get("userid") or player.get("username", "")).strip()


def profile_for(user, data):
    """The signed-in Roblox account's row on the leaderboard, if they have one."""
    if not user:
        return None
    uid = str(user.get("id", ""))
    name = str(user.get("name", "")).lower()
    for p in data["players"]:
        if str(p.get("userid", "")).strip() == uid or str(p.get("username", "")).lower() == name:
            return player_identity(p)
    return None

player_sorts = ([("xp", "Level/XP"), ("completions", "NSCs Beaten"),
                 ("packs", "Packs Completed"), ("hardest", "Hardest Tower")]
                + [(f"most-{name.lower()}", f"{name} Towers") for _, name in diffs[:6]])


def diff_name(d):
    return next(name for limit, name in diffs if d < limit)


def get_data(r):
    url = f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET_ID}/values/{r}"
    res = requests.get(url, params={"key": os.getenv("GOOGLE_SHEETS_API_KEY")}, timeout=20)
    if not res.ok:
        raise RuntimeError(f"sheets request for {r} failed with {res.status_code}")
    values = res.json().get("values", [])
    if len(values) < 2:
        return []

    headers = [h.strip() for h in values[0]]
    data = []
    for row in values[1:]:
        item = {}
        for i, header in enumerate(headers):
            val = row[i] if i < len(row) else ""
            if header.lower() == "completions":
                # isdigit guards against stray text in the completions cell,
                # which otherwise takes the whole site down
                item[header] = [int(x) for x in val.split(",") if x.strip().isdigit()]
            else:
                item[header] = val
        data.append(item)
    return data


@app.after_request
def cache_headers(response):
    if request.path.startswith("/static/") or request.path == "/favicon.ico":
        response.headers["Cache-Control"] = (
            "public, max-age=31536000, immutable" if "v" in request.args
            else "public, max-age=86400")
    elif "Cache-Control" not in response.headers:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.context_processor
def template_globals():
    def static_v(name):
        path = os.path.join(app.static_folder, name)
        return f"/static/{name}?v={int(os.path.getmtime(path))}"
    user = session.get("user") if LOGIN_ENABLED else None
    profile = None
    if user:
        try:
            profile = profile_for(user, current())
        except Exception as e:
            print(f"profile lookup failed: {e}")
    return {"static_v": static_v, "user": user, "profile": profile,
            "login_enabled": LOGIN_ENABLED,
            "nav_pages": ["Home", "Towers", "Leaderboard", "Packs", "SCoTW"],
            "site_name": SITE_NAME, "site_tagline": SITE_TAGLINE,
            "discord_invite": DISCORD_INVITE}


@app.route("/favicon.ico")
def favicon():
    return app.send_static_file("images/sclp.png")


# ---------------------------------------------------------------------------
# OAuth 2.0 with PKCE. Roblox gives back only the user id and username -
# no email, no friends, nothing it can act on. The access token is used
# once, here, and never stored.
# ---------------------------------------------------------------------------

@app.route("/login")
def login():
    if not LOGIN_ENABLED:
        return redirect("/")
    verifier = secrets.token_urlsafe(64)
    state = secrets.token_urlsafe(16)
    session["oauth"] = {"state": state, "verifier": verifier}
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return redirect("https://apis.roblox.com/oauth/v1/authorize?" + urlencode({
        "client_id": ROBLOX_CLIENT_ID,
        "redirect_uri": url_for("callback", _external=True),
        "scope": "openid profile",
        "response_type": "code",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }))


@app.route("/callback")
def callback():
    oauth = session.pop("oauth", None)
    code = request.args.get("code")
    if not LOGIN_ENABLED or not oauth or not code:
        return redirect("/")
    if not secrets.compare_digest(request.args.get("state", ""), oauth["state"]):
        return redirect("/")
    try:
        token = requests.post("https://apis.roblox.com/oauth/v1/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": url_for("callback", _external=True),
            "client_id": ROBLOX_CLIENT_ID,
            "client_secret": ROBLOX_CLIENT_SECRET,
            "code_verifier": oauth["verifier"],
        }, timeout=10)
        if not token.ok:
            print(f"token exchange failed: {token.status_code} {token.text[:200]}")
            return redirect("/")
        info = requests.get(
            "https://apis.roblox.com/oauth/v1/userinfo",
            headers={"Authorization": f"Bearer {token.json()['access_token']}"},
            timeout=10)
        user = info.json() if info.ok else None
    except (requests.RequestException, KeyError, ValueError) as e:
        print(f"oauth callback failed: {e}")
        user = None
    if not user or not user.get("sub"):
        return redirect("/")
    session.permanent = True
    session["user"] = {"id": str(user["sub"]),
                       "name": user.get("preferred_username") or user.get("name") or ""}
    return redirect("/")


@app.route("/logout")
def logout():
    session.pop("user", None)
    return redirect("/")


def country_code(x):
    return pycountry.countries.lookup(x).alpha_2.lower()


def parse_tower(tower):
    tower["id"] = int(tower["id"])
    tower["difficulty"] = int(tower["difficulty"])
    tower["xp"] = tower_xp_for(tower["difficulty"])
    parts = [part.strip() for part in (tower.get("places") or "").split(";") if part.strip()]
    tower["creators"] = [c.strip() for c in (tower.get("creators") or "").split(",") if c.strip()]
    tower["places"] = [p.split(",") for p in parts]

    if not tower.get("game"):
        tower["game"] = None
    else:
        tower["places"].append(["Place", ""])

    tower["quality"] = (tower.get("quality") or "").strip() or None


def parse_packs(raw, tower_by_id):
    """Pack bonus is a power mean, so harder towers count for more, with a
    size bonus past three towers. Taken from SCLP-Web."""
    packs = []
    for pack in raw:
        if not (pack.get("id") or "").strip():
            continue
        ids = [int(pack[f"tower{i}"]) for i in range(1, 11)
               if str(pack.get(f"tower{i}", "")).strip().isdigit()]
        base_scores = [tower_by_id[tid]["xp"] for tid in ids if tid in tower_by_id]
        n = len(base_scores)
        if n > 0:
            power_mean = pow(sum(pow(s, 1.5) for s in base_scores) / n, 1 / 1.5)
            final_xp = math.floor(power_mean * (1.0 + (n - 3) * 0.10))
        else:
            final_xp = 0
        packs.append({"id": pack["id"], "name": pack.get("name", ""),
                      "towers": ids, "xp": final_xp})
    return sorted(packs, key=lambda p: p["xp"])


def build_staff(credits_rows):
    """Group the credits tab into the {name, color, members} shape the
    frontend expects, in the order roles first appear on the sheet."""
    order, members = [], {}
    for row in credits_rows:
        name = (row.get("username") or "").strip()
        role = (row.get("role") or "").strip()
        if not name or not role:
            continue
        if role not in members:
            members[role] = []
            order.append(role)
        if name not in members[role]:
            members[role].append(name)
    return [{"name": role, "color": ROLE_COLORS.get(role.lower()),
             "members": members[role]} for role in order]


tower_fields = ["id", "name", "difficulty", "rank", "xp", "places", "game",
                "creators", "quality", "time/length", "alternate name(s)",
                "previous name(s)"]


def build():
    ranges = ["comps!A:C", "towers!A:Q", "games!A:C", "nationalities!A:B",
              "scotwpoints!A:B", "credits!A:B", "packs!A:M"]
    with ThreadPoolExecutor(max_workers=len(ranges)) as pool:
        (players, towers, games, countries,
         scotw_points, credits_rows, raw_packs) = pool.map(get_data, ranges)

    flags = {}
    for c in countries:
        name = (c.get("username") or "").strip()
        if not name:
            continue
        try:
            flags[name] = country_code(c["nationality"])
        except Exception:
            pass

    clean_towers = []
    for tower in towers:
        try:
            parse_tower(tower)
        except (ValueError, TypeError, KeyError):
            print(f"Skipping tower with bad data: {tower.get('name', '?')}")
            continue
        clean_towers.append(tower)
    towers = clean_towers
    tower_by_id = {t["id"]: t for t in towers}

    # a username listed twice has both rows combined rather than one winning
    merged = {}
    for p in players:
        name = (p.get("username") or "").strip()
        if not name:
            continue
        if name in merged:
            merged[name]["completions"] = list(set(merged[name]["completions"])
                                               | set(p["completions"]))
        else:
            p["username"] = name
            merged[name] = p
    players = list(merged.values())

    for p in players:
        p["completions"] = list(set(p["completions"]))
        p["nationality"] = flags.get(p["username"])
        p["xp"] = sum(tower_by_id[i]["xp"] for i in p["completions"] if i in tower_by_id)

    towers.sort(key=lambda t: (-t["difficulty"], -t["id"]))
    for rank, tower in enumerate(towers, 1):
        tower["rank"] = rank

    packs = parse_packs(raw_packs, tower_by_id)

    diff_totals = {}
    for tower in towers:
        d = diff_name(tower["difficulty"])
        diff_totals[d] = diff_totals.get(d, 0) + 1

    # the frontend rebuilds these itself; kept here only for the share-preview
    # victor counts in page_meta()
    victors_by_tower = {t["id"]: 0 for t in towers}
    pack_victors = {p["id"]: 0 for p in packs}

    player_packs = {}
    for player in players:
        done = set(player["completions"])
        finished = [pk for pk in packs if pk["towers"] and done.issuperset(pk["towers"])]
        player_packs[player["username"]] = finished
        player["total_xp"] = player["xp"] + sum(pk["xp"] for pk in finished)

    # name breaks ties so ranks don't shuffle between refreshes
    players.sort(key=lambda p: (-p["total_xp"], p["username"].lower()))
    for rank, player in enumerate(players, 1):
        player["rank"] = rank

    for player in players:
        name = player["username"]
        for tid in player["completions"]:
            if tid in tower_by_id:
                victors_by_tower[tid] += 1
        for pk in player_packs[name]:
            pack_victors[pk["id"]] += 1

    page = {
        "players": players,
        "towers": [{k: t[k] for k in tower_fields if k in t} for t in towers],
        "games": games,
        "packs": packs,
        "diff_totals": diff_totals,
    }
    script = "".join(
        f"{name}={json.dumps(value, separators=(',', ':'), ensure_ascii=False)};"
        for name, value in page.items())

    staff = build_staff(credits_rows)
    return {
        "players": players,
        "towers": towers,
        "packs": packs,
        "victors_by_tower": victors_by_tower,
        "pack_victors": pack_victors,
        "scotw_points": scotw_points,
        "staff": staff,
        "roles": {m: g["name"] for g in staff for m in g["members"]},
        "role_colors": {g["name"]: g["color"] for g in staff},
        "script": script,
        "version": hashlib.md5(script.encode()).hexdigest()[:12],
    }


# ---------------------------------------------------------------------------
# Refresh. SCLP-Web rebuilds hourly in a background thread, which assumes a
# long-running server; on Vercel threads don't survive between requests, so
# this rebuilds on the first request after the data goes stale instead.
# ---------------------------------------------------------------------------

_state = {"data": None, "at": 0.0}
_lock = threading.Lock()


def current():
    if _state["data"] is not None and time.time() - _state["at"] < REFRESH_SECONDS:
        return _state["data"]
    with _lock:
        if _state["data"] is not None and time.time() - _state["at"] < REFRESH_SECONDS:
            return _state["data"]
        try:
            _state["data"] = build()
            _state["at"] = time.time()
        except Exception as e:
            if _state["data"] is None:
                raise
            print(f"Refresh failed, serving previous data: {e}")
            _state["at"] = time.time() - REFRESH_SECONDS + 60
    return _state["data"]


for attempt in range(3):
    try:
        current()
        break
    except Exception as e:
        print(f"startup build error (attempt {attempt + 1}): {e}")
        if attempt < 2:
            time.sleep(5)


def level_of(xp):
    level, need = 0, 175
    while xp >= need:
        xp -= need
        level += 1
        need = 150 + 25 * (level + 1) ** 2
    return level


def page_meta(data):
    meta = {"title": SITE_NAME, "description": SITE_TAGLINE}
    user_value = request.args.get("u", "")
    tower_id = request.args.get("t", "")
    pack_id = request.args.get("pk", "")

    player = None
    if user_value:
        target = user_value.strip().lower()
        player = next((p for p in data["players"]
                       if str(p.get("username", "")).lower() == target
                       or str(p.get("userid", "")).strip().lower() == target), None)
    tower = next((t for t in data["towers"] if str(t["id"]) == tower_id), None) if tower_id else None
    pack = next((p for p in data["packs"] if p["id"] == pack_id), None) if pack_id else None

    short = SITE_NAME.split()[0]
    if player:
        meta["title"] = f'{player["username"]} - {short}'
        meta["description"] = (f'Rank #{player["rank"]} | Level {level_of(player["total_xp"])} | '
                               f'{player["total_xp"]:,} XP | {len(player["completions"])} beaten')
    elif tower:
        meta["title"] = f'{tower["name"]} - {short}'
        meta["description"] = (f'{diff_name(tower["difficulty"])} ({tower["difficulty"] / 100:g}) | '
                               f'Rank #{tower["rank"]} | '
                               f'{data["victors_by_tower"][tower["id"]]} victors')
    elif pack:
        meta["title"] = f'{pack["name"]} - {short}'
        meta["description"] = (f'{len(pack["towers"])} towers | {pack["xp"]:,} bonus XP | '
                               f'{data["pack_victors"][pack["id"]]} victors')
    return meta


@app.route("/")
def home():
    data = current()
    return render_template(
        "index.html",
        js={"cool_members": [], "staff": data["staff"], "roles": data["roles"],
            "role_colors": data["role_colors"], "scotw_points": data["scotw_points"],
            "diffs": diffs, "me": session.get("user") if LOGIN_ENABLED else None},
        version=data["version"], diffs=diffs, player_sorts=player_sorts,
        meta=page_meta(data))


@app.route("/data.js")
def data_js():
    data = current()
    response = make_response(data["script"])
    response.headers["Content-Type"] = "application/javascript; charset=utf-8"
    response.headers["Cache-Control"] = (
        "public, max-age=31536000, immutable"
        if request.args.get("v") == data["version"] else "no-store")
    return response


@app.route("/tower_data")
def tower_data():
    return jsonify(current()["towers"])


@app.route("/tower_data_csv")
def tower_data_csv():
    towers = sorted(current()["towers"], key=lambda t: t["difficulty"])
    lines = ["difficulty,name"] + [f'{t["difficulty"]},{t["name"]}' for t in towers]
    response = make_response("\n".join(lines))
    response.headers["Content-Type"] = "text/csv"
    response.headers["Content-Disposition"] = "attachment; filename=tower_data.csv"
    return response


@app.route("/privacy-policy")
def privacy_policy():
    return render_template("privacy_policy.html",
                           meta={"title": f"Privacy Policy - {SITE_NAME.split()[0]}",
                                 "description": f"Privacy Policy for {SITE_NAME}"})


@app.route("/terms-of-service")
def terms_of_service():
    return render_template("terms_of_service.html",
                           meta={"title": f"Terms of Service - {SITE_NAME.split()[0]}",
                                 "description": f"Terms of Service for {SITE_NAME}"})


scotw_cache = {"time": 0, "value": None}


@app.route("/get_scotw")
def get_scotw():
    """
    Tower of the Day. The NSCLP Discord bot writes the tower id to scotw!A2
    and a unix timestamp to B2; the site only reads them. Target is when the
    current tower expires, 24 hours after it was picked.
    """
    if time.time() - scotw_cache["time"] > 60:
        try:
            rows = get_data("scotw!A:B")
            value = {"Tower": None, "Time": None, "Target": None}
            if rows:
                tower = str(rows[0].get("Tower", "")).strip()
                started = str(rows[0].get("Time", "")).strip()
                if tower.isdigit() and started.isdigit():
                    value = {"Tower": tower, "Time": started,
                             "Target": int(started) + SCOTW_PERIOD}
            scotw_cache.update(time=time.time(), value=value)
        except Exception as e:
            print(f"get_scotw failed: {e}")
            if scotw_cache["value"] is None:
                return jsonify({"Tower": None, "Time": None, "Target": None})
    return jsonify(scotw_cache["value"])


if __name__ == "__main__":
    app.run(host="0.0.0.0", debug=True, port=5000)
