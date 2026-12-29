#!/usr/bin/env python3
"""
17_prop_odds.py -- the next NBA slate's player-prop prices from OddsPapi (v5 API) -> site/data/nba_2027_prop_odds.csv

Same script as the Gridiron Ledger's, pointed at basketball. It can share the same RAPIDAPI_KEY secret.

Rebuilt for OddsPapi v5 (https://docs.oddspapi.io): base https://v5.oddspapi.io/en, key sent in the X-API-Key header.
  * The API key is read from the ODDSPAPI_KEY environment variable. NEVER paste it into a file in this repo: the
    repo is public. In GitHub: Settings -> Secrets and variables -> Actions -> New repository secret, name it
    ODDSPAPI_KEY. (The workflow passes it in, see daily_refresh.yml.)
  * The NBA plays almost every night, so it runs every day by default (ODDS_RUN_DAYS="0,1,2,3,4,5,6", Monday=0), but only in the
    afternoon refresh (ODDS_MIN_UTC_HOUR, default 15 = 10am ET), when the day's props are posted, and only for games in the next
    ODDS_DAYS_AHEAD days (default 1). About 4 lookups plus one request per game: roughly 15 a day, 450 a month. If that is too
    much for your plan, set ODDS_RUN_DAYS to fewer days. Set ODDS_FORCE=1 to run any time.
    It also skips if the last good pull was under ODDS_MIN_HOURS ago (default 1.5) -- read from the status file's own
    timestamp, because a fresh checkout in GitHub Actions gives every file a brand-new date.
  * It never overwrites a good CSV with an empty result (props post late; a thin pull should not wipe the page).
  * Extra columns the dashboard reads: stat (normalized stat name), ou (over / under / yes / no), fetched.

Runs as its own workflow step (continue-on-error): if anything here fails, the rest of the refresh is unaffected.

WHERE PRICES COME FROM (Dec 2026 change)
  1. SportsGameOdds, when SPORTSGAMEODDS_KEY is set. It bills one "object" per GAME however many props and books come back,
     so a pull costs about 8 of the free plan's 2,500 a month. Four pulls a day is roughly 1,000.
  2. OddsPapi, as the backup, when SportsGameOdds has no key or fails. Its free plan is 250 requests a month and a pull
     costs 11 to 21, which is why prices went missing from Dec 5 to Dec 27.
  If both fail, the last good CSV stays and the status file says why.

Run it by hand:   SPORTSGAMEODDS_KEY=xxxx ODDS_FORCE=1 python3 17_prop_odds.py
Old way:          RAPIDAPI_KEY=xxxx ODDS_FORCE=1 python3 17_prop_odds.py   (or ODDSPAPI_KEY=... for the direct oddspapi.io API)
"""
import csv
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone

import requests

from nba_common import SEASON, PROCESSED_DIR

# Two ways in. RapidAPI (RAPIDAPI_KEY set): host odds-api1.p.rapidapi.com, key in x-rapidapi-key. Direct (ODDSPAPI_KEY): v5.oddspapi.io.
RAPID_HOST = os.environ.get("ODDS_RAPIDAPI_HOST", "odds-api1.p.rapidapi.com").strip()
USE_RAPID = bool(os.environ.get("RAPIDAPI_KEY", "").strip())
BASE_URL = f"https://{RAPID_HOST}" if USE_RAPID else "https://v5.oddspapi.io/en"
WANT_BOOKS = [b.strip() for b in os.environ.get("ODDS_BOOKS", "fanduel,draftkings").split(",") if b.strip()]
DAYS_AHEAD = int(os.environ.get("ODDS_DAYS_AHEAD", "1"))
RUN_DAYS = {int(x) for x in os.environ.get("ODDS_RUN_DAYS", "0,1,2,3,4,5,6").split(",") if x.strip().isdigit()}
MIN_UTC_HOUR = int(os.environ.get("ODDS_MIN_UTC_HOUR", "15"))
MIN_HOURS_BETWEEN_RUNS = float(os.environ.get("ODDS_MIN_HOURS", "1.5"))
OUT_FILE = PROCESSED_DIR / f"nba_{SEASON}_prop_odds.csv"
STATUS_FILE = PROCESSED_DIR / f"nba_{SEASON}_prop_odds_status.csv"   # one row: what the last real attempt did and why
# Every night's main line for the Power 5 stats, kept for the season so past picks can be graded against the line
# that was actually posted (prop_odds.csv only ever holds the latest pull).
HISTORY_FILE = PROCESSED_DIR / f"nba_{SEASON}_prop_history.csv"
HISTORY_STATS = {"Points", "Rebounds", "Assists", "3PM", "Pts+Reb+Ast"}
HISTORY_FIELDS = ["Date", "Player", "Stat", "Line", "Over", "Under", "Fetched"]
FIELDS = ["game", "kickoff", "player", "market", "stat", "line", "side", "ou", "decimal_odds", "american_odds",
          "book", "active", "fetched"]

calls_used = 0
_KEY = ""


def api_get(endpoint, **params):
    """GET one v5 endpoint. The key goes in a header so it never lands in a URL or a log line."""
    global calls_used
    params = {k: v for k, v in params.items() if v is not None}
    for attempt in (1, 2):
        hdrs = {"x-rapidapi-key": _KEY, "x-rapidapi-host": RAPID_HOST} if USE_RAPID else {"X-API-Key": _KEY}
        resp = requests.get(f"{BASE_URL}/{endpoint}", params=params, headers=hdrs, timeout=40)
        calls_used += 1
        print(f"[prop odds] GET /{endpoint} {({k: v for k, v in params.items() if k != 'playerIds'})} -> HTTP {resp.status_code}")
        if resp.status_code == 429 and attempt == 1 and "monthly" not in resp.text.lower():   # no point retrying a used-up month
            try:
                wait = float(resp.json().get("error", {}).get("retryAfterSec", 5))
            except Exception:
                wait = 5
            time.sleep(min(wait, 30) + 0.5)
            continue
        break
    if not resp.ok:
        raise requests.HTTPError(f"HTTP {resp.status_code} on /{endpoint}: {resp.text[:300]}", response=resp)
    time.sleep(0.3)
    return resp.json()


def to_american(dec):
    try:
        dec = float(dec)
    except (TypeError, ValueError):
        return ""
    if dec <= 1:
        return ""
    return f"+{round((dec - 1) * 100)}" if dec >= 2 else str(round(-100 / (dec - 1)))


# Market name -> the stat names the dashboard uses. Order matters: the combined markets are tested first.
_P, _R, _A = r"(?:points?|pts)", r"(?:rebounds?|rebs?|reb)", r"(?:assists?|asts?|ast)"
_J = r"\W*(?:\+|and|&|,)\W*"
STAT_PATTERNS = [
    (r"quarter|half|\b[1-4](?:st|nd|rd|th)\b|\bq[1-4]\b", ""),   # period markets: not mapped
    (r"team.{0,12}first (?:basket|field goal|fg|scorer)|first (?:basket|field goal|fg|scorer).{0,12}team", "Team First Basket"),
    (r"first (?:basket|field goal|fg|scorer|to score)", "First Basket"),
    (r"double\s*-?\s*double", "Double Double"),
    (r"triple\s*-?\s*double", "Triple Double"),
    (rf"{_P}{_J}{_R}{_J}{_A}|\bpra\b", "Pts+Reb+Ast"),
    (rf"{_P}{_J}{_R}", "Pts+Reb"),
    (rf"{_P}{_J}{_A}", "Pts+Ast"),
    (rf"{_R}{_J}{_A}", "Reb+Ast"),
    (r"steals?\W*(?:\+|and|&)\W*blocks?|blocks?\W*(?:\+|and|&)\W*steals?", "Stl+Blk"),
    (r"three|3[\s-]?(?:pt|point|pointers?)|\b3pm\b|threes made", "3PM"),
    (_P, "Points"),
    (_R, "Rebounds"),
    (_A, "Assists"),
    (r"steals?", "Steals"),
    (r"blocks?", "Blocks"),
    (r"turnovers?", "Turnovers"),
]


_COMBOS = {frozenset("PRA"): "Pts+Reb+Ast", frozenset("PR"): "Pts+Reb", frozenset("PA"): "Pts+Ast", frozenset("RA"): "Reb+Ast"}


def normalize_stat(market_name):
    """Market name -> the dashboard's stat name. Combined markets are matched by WHICH stats they name, in any order
    ("Points + Assists + Rebounds" is PRA; "Assists + Rebounds" is Reb+Ast, not Rebounds)."""
    n = str(market_name or "").lower()
    n = re.sub(r"\(?incl(?:uding|\.)?\s*overtime\)?", " ", n)
    for pat, stat in STAT_PATTERNS[:5]:                      # period markets, first basket, double/triple doubles
        if re.search(pat, n):
            return stat
    if re.search(r"\bfirst\b", n):                         # "first point", "first 3 point FG": yes/no races, not stat lines
        return ""
    if re.search(r"\bpra\b", n):
        return "Pts+Reb+Ast"
    three = re.search(r"three|3[\s-]?(?:pt|point|pointers?)|\b3pm\b|threes made", n)
    has = set()
    if re.search(rf"\b{_P}\b", n) and not (three and len(re.findall(rf"\b{_P}\b", n)) == 1):
        has.add("P")
    if re.search(rf"\b{_R}\b", n):
        has.add("R")
    if re.search(rf"\b{_A}\b", n):
        has.add("A")
    if len(has) >= 2:
        return _COMBOS.get(frozenset(has), "")
    for pat, stat in STAT_PATTERNS[9:]:                      # steals+blocks, threes, then the single stats
        if re.search(pat, n):
            return stat
    return ""


YES_STATS = {"First Basket", "Team First Basket", "Double Double", "Triple Double"}


def normalize_ou(side):
    s = str(side or "").strip().lower()
    for word in ("over", "under", "yes", "no"):
        if s.startswith(word):
            return word
    return ""


def start_epoch(v):
    """startTime comes as epoch seconds in one version and an ISO string in another."""
    if v in (None, ""):
        return 0
    try:
        n = float(v)
        return int(n / 1000) if n > 1e11 else int(n)
    except (TypeError, ValueError):
        try:
            return int(datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp())
        except ValueError:
            return 0


def normalize_odds(data):
    """Return ({book: {key: quote}}, {playerId: name}) from either response layout.
    v5: data['odds'][book][key] = {marketId, outcomeId, playerId, price, ...}
    v4: data['bookmakerOdds'][book]['markets'][marketId]['outcomes'][outcomeId]['players'][playerId] = {price, active, playerName}"""
    names = {}
    if isinstance(data, dict) and isinstance(data.get("odds"), dict):
        return data["odds"], names
    out = {}
    for book, bk in ((data or {}).get("bookmakerOdds") or {}).items():
        quotes = out.setdefault(book, {})
        for mid, md in (bk.get("markets") or {}).items():
            for oid, od in (md.get("outcomes") or {}).items():
                for pid, pl in (od.get("players") or {}).items():
                    if not isinstance(pl, dict) or str(pid) in ("0", ""):
                        continue
                    if pl.get("playerName"):
                        names[int(pid)] = pl["playerName"]
                    quotes[f"{mid}:{oid}:{pid}"] = {"marketId": int(mid), "outcomeId": int(oid), "playerId": int(pid), "price": pl.get("price"),
                                                    "priceAmerican": None, "active": pl.get("active", True), "marketActive": True}
    return out, names


def flip_name(name):
    """OddsPapi lists players as 'Last, First'; the dashboard uses 'First Last'."""
    name = str(name or "").strip()
    if "," in name:
        last, first = [x.strip() for x in name.split(",", 1)]
        return f"{first} {last}".strip()
    return name


def build_rows(fixture_odds, markets, players, fetched):
    """fixture_odds: list of (game label, kickoff iso, odds dict book -> {key -> quote})."""
    outcome_names = {}
    for m in markets.values():
        for o in m.get("outcomes", []) or []:
            outcome_names[o.get("outcomeId")] = o.get("outcomeName")
    rows = []
    for game, kickoff, odds in fixture_odds:
        for book, quotes in (odds or {}).items():
            if book not in WANT_BOOKS:      # only the books you asked for, even if the API sends more
                continue
            for _k, q in (quotes or {}).items():
                pid = q.get("playerId") or 0
                if not pid:
                    continue
                m = markets.get(q.get("marketId"))
                if not m or not m.get("playerProp"):
                    continue
                price = q.get("price")
                side = outcome_names.get(q.get("outcomeId"), "")
                am = q.get("priceAmerican")
                rows.append({
                    "game": game, "kickoff": kickoff, "player": flip_name(players.get(pid, "")), "market": m.get("marketName") or "",
                    "stat": normalize_stat(m.get("marketName")), "line": "" if m.get("handicap") in (None, 0, 0.0) else m.get("handicap"),
                    # First basket / double-double markets list each player as a "yes" outcome, often named after the player.
                    "side": side, "ou": normalize_ou(side) or ("yes" if normalize_stat(m.get("marketName")) in YES_STATS else ""), "decimal_odds": price,
                    "american_odds": (f"{am:+d}" if isinstance(am, int) else to_american(price)),
                    "book": book, "active": bool(q.get("active", True) and q.get("marketActive", True)), "fetched": fetched,
                    "_main": q.get("mainLine"),
                })
    for r in rows:
        r.pop("_main", None)
    return [r for r in rows if r["player"]]


def et_date_of(kickoff):
    """'2026-11-12T00:30Z' -> '2026-11-11' (the NBA's game date is the US Eastern date)."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.strptime(kickoff, "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc).astimezone(ZoneInfo("America/New_York")).date().isoformat()
    except Exception:
        return str(kickoff)[:10]


def update_history(rows, fetched):
    """Main line per player + stat + game date (both sides posted beats one-sided, then the pair priced closest to
    even -- the same rule the dashboard uses), merged into the season history. A later pull replaces the same night."""
    groups = {}
    for r in rows:
        if r["stat"] not in HISTORY_STATS or r["ou"] not in ("over", "under") or r["line"] in ("", None) or not r["active"]:
            continue
        try:
            line, dec = float(r["line"]), float(r["decimal_odds"])
        except (TypeError, ValueError):
            continue
        if dec <= 1:
            continue
        k = (et_date_of(r["kickoff"]), r["player"], r["stat"])
        g = groups.setdefault(k, {}).setdefault(line, {"over": 0.0, "under": 0.0})
        g[r["ou"]] = max(g[r["ou"]], dec)
    new = {}
    for (d, pl, st), lines in groups.items():
        def score(item):
            o, u = item[1]["over"], item[1]["under"]
            return abs(1 / o - 1 / u) if o and u else 1 + abs((o or u) - 1.91)
        line, best = min(lines.items(), key=score)
        new[(d, pl, st)] = {"Date": d, "Player": pl, "Stat": st, "Line": line, "Over": best["over"] or "", "Under": best["under"] or "", "Fetched": fetched}
    if not new:
        return 0
    old = {}
    if HISTORY_FILE.exists():
        with open(HISTORY_FILE, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                old[(r["Date"], r["Player"], r["Stat"])] = r
    old.update(new)
    with open(HISTORY_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=HISTORY_FIELDS)
        w.writeheader()
        w.writerows(sorted(old.values(), key=lambda r: (r["Date"], r["Player"], r["Stat"])))
    print(f"[prop odds] line history: {len(new)} main lines saved for {len({k[0] for k in new})} date(s); {len(old)} in the season file")
    return len(new)


def write_status(outcome, detail="", games="", rows="", calls=""):
    """The dashboard's Prop Prices tab shows this, so you can see why there are no prices without opening the Actions log."""
    detail = re.sub(r"\s+", " ", str(detail))[:600]
    with open(STATUS_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["ran_at", "outcome", "detail", "games", "rows", "calls"])
        w.writerow([datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), outcome, detail, games, rows, calls])
    print(f"[prop odds] {outcome}: {detail}")


def should_run():
    if os.environ.get("ODDS_FORCE") == "1":
        return True
    if datetime.now(timezone.utc).hour < MIN_UTC_HOUR:
        print(f"Too early for props (before {MIN_UTC_HOUR}:00 UTC); they post during the day. Keeping the existing file.")
        return False
    if date.today().weekday() not in RUN_DAYS:
        print(f"Not a prop-odds day (today is weekday {date.today().weekday()}, runs on {sorted(RUN_DAYS)}). "
              f"Set ODDS_FORCE=1 to run anyway. Keeping the existing file.")
        return False
    last = last_good_pull()
    if last is not None:
        age_h = (datetime.now(timezone.utc) - last).total_seconds() / 3600
        if age_h < MIN_HOURS_BETWEEN_RUNS:
            print(f"Prop odds were refreshed {age_h:.1f}h ago; skipping to save requests.")
            return False
    return True


def last_good_pull():
    """When the last successful pull ran (from the status file -- file dates reset on every checkout)."""
    try:
        with open(STATUS_FILE, newline="", encoding="utf-8") as f:
            row = next(csv.DictReader(f))
        if row.get("outcome") != "ok":
            return None
        return datetime.strptime(row["ran_at"], "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
    except Exception:
        return None


# ---------------------------------------------------------------- SportsGameOdds (one object per game, props included)
SGO_URL = os.environ.get("SGO_BASE_URL", "https://api.sportsgameodds.com/v2").rstrip("/")
SGO_STATS = {   # statID -> (the dashboard's stat name, readable market name)
    "points": ("Points", "Player Points"), "rebounds": ("Rebounds", "Player Rebounds"), "assists": ("Assists", "Player Assists"),
    "threePointersMade": ("3PM", "Player 3 Point FG"), "steals": ("Steals", "Player Steals"), "blocks": ("Blocks", "Player Blocks"),
    "turnovers": ("Turnovers", "Player Turnovers"), "blocks+steals": ("Stl+Blk", "Player Steals + Blocks"),
    "points+rebounds+assists": ("Pts+Reb+Ast", "Player Points + Rebounds + Assists"),
    "points+rebounds": ("Pts+Reb", "Player Points + Rebounds"), "points+assists": ("Pts+Ast", "Player Points + Assists"),
    "rebounds+assists": ("Reb+Ast", "Player Rebounds + Assists"),
    "doubleDouble": ("Double Double", "Player Double Double"), "tripleDouble": ("Triple Double", "Player Triple Double"),
}


class SGOError(Exception):
    """Something the backup source should take over for."""


def sgo_get(path, key, **params):
    global calls_used
    for attempt in (1, 2):
        try:
            resp = requests.get(f"{SGO_URL}/{path}", params=params, headers={"x-api-key": key}, timeout=60)
        except requests.RequestException as e:
            if attempt == 1:
                time.sleep(3)
                continue
            raise SGOError(f"could not reach SportsGameOdds ({type(e).__name__})")
        calls_used += 1
        print(f"[prop odds] GET SportsGameOdds /{path} -> HTTP {resp.status_code}")
        if (resp.status_code == 429 or resp.status_code >= 500) and attempt == 1:
            time.sleep(float(os.environ.get("SGO_RETRY_WAIT", "65")) if resp.status_code == 429 else 5)   # the free limit is per minute
            continue
        break
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if not resp.ok or body.get("success") is False:
        err = SGOError(f"HTTP {resp.status_code}: {str(body.get('error') or resp.text)[:220]}")
        err.status = resp.status_code
        raise err
    return body


def slate_end(now=None):
    """The end of the current NBA night: 5am US Eastern. So a pull only pays for tonight's games."""
    from zoneinfo import ZoneInfo
    now = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York"))
    end = now.replace(hour=5, minute=0, second=0, microsecond=0)
    if now >= end:
        end += timedelta(days=1)
    return (end + timedelta(days=max(0, DAYS_AHEAD - 1))).astimezone(timezone.utc)


def american_to_decimal(v):
    try:
        a = float(str(v).replace("+", ""))
    except (TypeError, ValueError):
        return None
    if abs(a) < 100:
        return None
    return round(1 + (a / 100 if a > 0 else 100 / -a), 4)


def plain_name(name):
    """'Nikola Jokic' with or without the accent has to match the box scores the same way as before."""
    import unicodedata
    return unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode().strip()


def sgo_rows(events, fetched, books):
    """SportsGameOdds events -> the same rows build_rows() makes. Returns (rows, statIDs we don't use)."""
    rows, unknown = [], set()
    for ev in events:
        teams = ev.get("teams") or {}
        nm = lambda side: ((teams.get(side) or {}).get("names") or {}).get("long") or (teams.get(side) or {}).get("teamID") or side
        ts = start_epoch((ev.get("status") or {}).get("startsAt"))
        kickoff = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%MZ") if ts else ""
        game, people = f"{nm('home')} vs {nm('away')}", ev.get("players") or {}
        for odd in (ev.get("odds") or {}).values():
            pid = odd.get("playerID") or odd.get("statEntityID")
            if pid in (None, "", "all", "home", "away") or odd.get("periodID") != "game" or odd.get("cancelled"):
                continue
            side, bet = str(odd.get("sideID") or "").lower(), odd.get("betTypeID")
            if bet not in ("ou", "yn") or side not in ("over", "under", "yes", "no"):
                continue
            who = people.get(pid) or {}
            player = plain_name(who.get("name") or f"{who.get('firstName') or ''} {who.get('lastName') or ''}")
            if not player:   # LEBRON_JAMES_1_NBA -> Lebron James
                player = " ".join(w.capitalize() for w in re.sub(r"_\d+_[A-Z]+$", "", str(pid)).split("_"))
            stat, market = SGO_STATS.get(odd.get("statID"), ("", ""))
            if not stat:
                unknown.add(str(odd.get("statID")))
                continue
            binary = stat in YES_STATS
            if binary:
                side = {"over": "yes", "under": "no"}.get(side, side)
            elif bet != "ou":
                continue
            seen = set()
            for book, q in (odd.get("byBookmaker") or {}).items():
                if book not in books or not isinstance(q, dict):
                    continue
                alts = q.get("altLines") or []
                for one in [q] + list(alts.values() if isinstance(alts, dict) else alts):   # the main line first, then alternates
                    if not isinstance(one, dict):
                        continue
                    dec, line = american_to_decimal(one.get("odds")), one.get("overUnder")
                    if dec is None or one.get("available") is False:
                        continue
                    try:
                        line = "" if binary else float(line)
                    except (TypeError, ValueError):
                        continue
                    if (book, line) in seen:
                        continue
                    seen.add((book, line))
                    rows.append({"game": game, "kickoff": kickoff, "player": player, "market": ("" if binary else "Over Under ") + market, "stat": stat,
                                 "line": line, "side": side.capitalize(), "ou": side, "decimal_odds": dec, "american_odds": to_american(dec),
                                 "book": book, "active": True, "fetched": fetched})
    return rows, unknown


def pull_sgo(key):
    """One pull. Returns (rows, note, number of games). Raises SGOError when the backup should be tried."""
    now = datetime.now(timezone.utc)
    stamp = lambda d: d.strftime("%Y-%m-%dT%H:%M:%SZ")
    base = {"leagueID": "NBA", "oddsAvailable": "true", "started": "false", "bookmakerID": ",".join(WANT_BOOKS), "limit": 25,
            "startsAfter": stamp(now), "startsBefore": stamp(slate_end(now)), "includeAltLines": "true"}
    events, cursor, note = [], None, ""
    while True:
        prm = dict(base, **({"cursor": cursor} if cursor else {}))
        try:
            body = sgo_get("events", key, **prm)
        except SGOError as e:
            if events:                         # a later page failed: keep the games we have
                note = f" Stopped early: {e}."
                break
            if getattr(e, "status", None) in (400, 403) and "includeAltLines" in base:
                print(f"[prop odds] alternate lines refused ({e}); asking for main lines only")
                base.pop("includeAltLines")
                note = " Main lines only: the plan refused alternate lines."
                continue
            if getattr(e, "status", None) == 404:   # some plans answer an empty slate this way
                break
            raise
        page = body.get("data") or []
        events += page
        cursor = body.get("nextCursor")
        if not page or not cursor or len(events) >= 60:
            break
    rows, unknown = sgo_rows(events, now.strftime("%Y-%m-%dT%H:%MZ"), set(WANT_BOOKS))
    got = sorted({r["book"] for r in rows})
    missing = [b for b in WANT_BOOKS if b not in got]
    left = ""
    try:                                       # free to ask; tells you how much of the month is left
        m = (((sgo_get("account/usage", key).get("data") or {}).get("rateLimits") or {}).get("per-month")) or {}
        used = next((v for k, v in m.items() if re.search(r"(entit|object)", k, re.I) and re.search(r"(current|used)", k, re.I)), None)
        top = next((v for k, v in m.items() if re.search(r"(entit|object)", k, re.I) and re.search(r"max", k, re.I)), None)
        if used is not None:
            left = f" Used {used} of {top} this month."
    except Exception:
        pass
    note = (f"SportsGameOdds: {len(rows)} prices from {len(got)} books, {len(events)} games." + (f" No prices from {', '.join(missing)}." if rows and missing else "")
            + note + left + (f" Not used: {'; '.join(sorted(unknown)[:8])}." if unknown else ""))
    return rows, note, len(events)


def save(rows, note, games):
    with open(OUT_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    try:
        if os.environ.get("ODDS_NO_HISTORY") != "1":
            update_history(rows, rows[0]["fetched"])
    except Exception as exc:
        print(f"[prop odds] line history not updated: {exc}")
    write_status("ok", note, games=games, rows=len(rows), calls=calls_used)


def main():
    """SportsGameOdds first, OddsPapi if that can't deliver."""
    key = os.environ.get("SPORTSGAMEODDS_KEY", "").strip()
    if not key:
        return main_oddspapi()
    if not should_run():
        return 0
    try:
        rows, note, games = pull_sgo(key)
    except SGOError as e:
        why = f"SportsGameOdds failed: {e}"
    else:
        if rows:
            save(rows, note, games)
            return 0
        if not games:
            write_status("no games", "SportsGameOdds has no upcoming NBA games with odds tonight.", games=0, calls=calls_used)
            return 0
        why = "SportsGameOdds listed games but no player props yet"
    print(f"[prop odds] {why}")
    if not (os.environ.get("RAPIDAPI_KEY", "").strip() or os.environ.get("ODDSPAPI_KEY", "").strip()):
        write_status("api error" if "failed" in why else "no props", why + ". No backup key is set, so the last good prices stay.", calls=calls_used)
        return 1 if "failed" in why else 0
    print("[prop odds] trying the backup, OddsPapi")
    return main_oddspapi()


def main_oddspapi():
    global _KEY
    _KEY = (os.environ.get("RAPIDAPI_KEY", "") or os.environ.get("ODDSPAPI_KEY", "")).strip()
    print(f"[prop odds] starting. via {'RapidAPI ' + RAPID_HOST if USE_RAPID else 'oddspapi.io direct'}. key present: {bool(_KEY)} (length {len(_KEY)}), force: {os.environ.get('ODDS_FORCE')!r}")
    if not _KEY:
        write_status("no key", "No key reached the workflow. Add RAPIDAPI_KEY as a repository secret (Settings, Secrets and variables, Actions, Repository secrets) and make sure the NEW daily_refresh.yml is in .github/workflows/ so it is passed to the step.")
        return 0
    if not should_run():
        return 0

    # Basketball and the NBA are looked up by name below. The two numbers here are only a fallback guess if that lookup is refused.
    sport_id, tournament_id = 11, 132
    try:
        sports = api_get("sports")
        sport_id = next((s["sportId"] for s in sports if str(s.get("sportName", "")).strip().lower() == "basketball"), sport_id)
        tournaments = api_get("tournaments", sportId=sport_id)
        bad = ("wnba", "ncaa", "g league", "g-league", "summer", "preseason", "nbl")
        nba = [t for t in tournaments if str(t.get("tournamentName", "")).strip().lower() == "nba"] or \
              [t for t in tournaments if "nba" in (str(t.get("tournamentSlug", "")) + " " + str(t.get("tournamentName", ""))).lower()
               and not any(b in (str(t.get("tournamentSlug", "")) + " " + str(t.get("tournamentName", ""))).lower() for b in bad)]
        if nba:
            tournament_id = nba[0]["tournamentId"]
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code in (401, 403, 429):
            write_status("api error", f"{e}. 401/403: the key was rejected (check it is the RapidAPI key for this API and that you are subscribed). 429: request limit used up.", calls=calls_used)
            return 1
        print(f"[prop odds] sport/tournament lookup unavailable ({e}); using sport {sport_id}, tournament {tournament_id}")
    print(f"[prop odds] sport {sport_id}, tournament {tournament_id}")

    # Only ask for books that actually publish player props.
    books = []
    try:
        listed = api_get("bookmakers", playerProps="true")
        avail = {b.get("slug") for b in listed if b.get("active", True)}
        books = [b for b in WANT_BOOKS if b in avail]
        print(f"[prop odds] player-prop books available: {sorted(avail)[:40]}; using {books}")
    except Exception as e:
        print(f"[prop odds] couldn't list bookmakers ({e}); asking for the default list")
        books = WANT_BOOKS
    if not books:
        write_status("no books", "None of the wanted books offer player props on your plan. Available: " + ", ".join(sorted(avail)[:30]) + ". Set ODDS_BOOKS to pick others.", calls=calls_used)
        return 0
    book_param = ",".join(books)

    now = int(time.time())
    iso_from, iso_to = date.today().isoformat(), (date.today() + timedelta(days=DAYS_AHEAD + 1)).isoformat()
    fixtures = None
    errors = []
    styles = [("fixtures", {"sportId": sport_id, "tournamentId": tournament_id, "startTimeFrom": now - 3600, "startTimeTo": now + DAYS_AHEAD * 86400}),
              ("fixtures", {"sportId": sport_id, "tournamentId": tournament_id, "from": iso_from, "to": iso_to}),
              ("fixtures", {"sportId": sport_id, "tournamentId": tournament_id}),
              ("fixtures", {"tournamentId": tournament_id}),
              ("fixtures", {"sportId": sport_id}),
              ("fixtures", {})]
    for path, prm in styles:
        try:
            fixtures = api_get(path, **prm)
            if isinstance(fixtures, dict):   # some wrappers nest the list
                fixtures = next((v for v in fixtures.values() if isinstance(v, list)), [])
            break
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code in (401, 403, 429):
                write_status("api error", f"/fixtures -> {e}", calls=calls_used)
                return 1
            errors.append(f"{sorted(prm)} -> {str(e)[:160]}")
            print(f"[prop odds] /fixtures rejected {sorted(prm)} ({e}); trying the next style")
    if fixtures is None:
        write_status("api error", "/fixtures rejected every request. Errors: " + " | ".join(errors[:3]) + f" (host {RAPID_HOST if USE_RAPID else 'direct'}, sport {sport_id}, tournament {tournament_id})", calls=calls_used)
        return 1
    window_end = now + DAYS_AHEAD * 86400
    games = []
    for f in fixtures:
        ts = start_epoch(f.get("startTime"))
        st = (f.get("status") or {}).get("statusId", 0)
        if st not in (0, 1):
            continue
        if ts and not (now - 3600 <= ts <= window_end):
            continue
        games.append(f)
    print(f"{len(games)} NBA fixtures in the next {DAYS_AHEAD} days")
    if not games:
        write_status("no games", f"{len(fixtures)} fixtures came back for the NBA (tournament {tournament_id}), none upcoming in the next {DAYS_AHEAD} days.", games=0, calls=calls_used)
        return 0

    fixture_odds = []
    players = {}   # playerId -> name, filled from the odds when they carry names, else from /players
    for g in games:
        parts = g.get("participants") or {}
        label = f"{parts.get('participant1Name')} vs {parts.get('participant2Name')}"
        ts = start_epoch(g.get("startTime"))
        kickoff = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%MZ") if ts else ""
        try:
            data = api_get("fixtures/odds", fixtureId=g["fixtureId"], bookmakers=book_param)   # all lines; the dashboard hides alternates
        except requests.HTTPError as e:
            print(f"  skipped {label} ({e})")
            continue
        odds, names = normalize_odds(data)
        players.update(names)
        fixture_odds.append((label, kickoff, odds))

    mk = api_get("markets", sportId=sport_id)
    markets = {m["marketId"]: m for m in mk}

    needed = sorted({q.get("playerId") for _, _, o in fixture_odds for qs in o.values() for q in qs.values() if q.get("playerId")})
    for i in range(0, len(needed), 150):
        chunk = [n for n in needed[i:i + 150] if n not in players]
        if not chunk:
            continue
        try:
            for pl in api_get("players", playerIds=",".join(map(str, chunk))):
                players[pl["playerId"]] = pl.get("playerName")
        except requests.HTTPError as e:
            print(f"  player lookup failed for a chunk ({e})")

    fetched = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    rows = build_rows(fixture_odds, markets, players, fetched)
    if not rows:
        total = sum(len(qs) for _, _, o in fixture_odds for qs in o.values())
        pp = sum(1 for _, _, o in fixture_odds for qs in o.values() for q in qs.values() if q.get("playerId"))
        write_status("no props", f"{len(games)} games, {total} prices came back, {pp} were player prices, none usable. NBA props usually post the morning of the game (try again later in the day). Books asked: {book_param}.", games=len(games), rows=0, calls=calls_used)
        return 0
    with open(OUT_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    try:
        if os.environ.get("ODDS_NO_HISTORY") != "1":   # the evening closing-line check doesn't touch the afternoon history
            update_history(rows, fetched)
    except Exception as exc:   # the history is a bonus: never let it break the main file
        print(f"[prop odds] line history not updated: {exc}")
    unknown = sorted({r["market"] for r in rows if not r["stat"]})
    print(f"Saved {len(rows)} prop lines to {OUT_FILE.name} ({calls_used} API calls)")
    write_status("ok", f"{len(rows)} prices from {len({r['book'] for r in rows})} books. {len(unknown)} market types not mapped to a stat." + (" Unmapped: " + "; ".join(map(str, unknown[:8])) if unknown else ""), games=len(games), rows=len(rows), calls=calls_used)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # non-critical step: report and move on
        try:
            write_status("crashed", f"{type(exc).__name__}: {exc}", calls=calls_used)
        except Exception:
            pass
        print(f"Prop odds step failed: {exc}", file=sys.stderr)
        sys.exit(1)
