"""Replay a season through the same code and score it against what happened (TODO D8, ROADMAP 8).

Without this, a model change is a vibe. The replay is one league's season as ESPN archived it, pulled once by
`ff replay-pull` into `data/replay/<season>-<league>.json` (`pull_replay`): every matchup, both rosters as they were
set, ESPN's pre-kickoff projection and the actual for every rostered player, in that league's scoring. Two scorers read
it. `lineup_calibration` is the P(win) question: the number `model/lineup.py` puts on a lineup, applied to the lineups
that actually played, against who actually won (a reliability table, the Brier score), and what the optimizer's
lineup would have scored next to the one the manager set. `trade_hits` is the trade question: every offer of mine
ESPN executed (`rulings.record_outcomes`), the points the players I got scored against the ones I gave, week by week
after the trade, next to the delta the scan promised.

What the archive keeps and what it lost, so the replay is honest about which half of the model it scores:
- `projected_points` per scoring period is the projection ESPN showed before that week's kickoff (statSourceId 1),
  and `points` is the final; that is the forecast and the truth. No Sleeper, no FantasyPros, no Vegas line and no
  forecast for a past week, so the replay's `mu` is ESPN's number alone and the blend is not scored here (the projlog
  does that for the live season, `ff accuracy`).
- Injury designations are the player's today, not the week's, so the replay carries none: everyone sits at the
  `p_zero` floor, except that ESPN projects zero for a player it knew was out, so a zero on a week with a game reads
  as a certain zero (`row_proj`). The sit-risk half of the model (`P_ZERO`, `QUESTIONABLE_BY_WEEKDAY`) is not scored
  by a replay; the projlog's rows carry it.
- The sigma is the house prior (`BASE_SIGMA`, `CV_FLOOR`), exactly what the live lineup uses, so the calibration
  table is a test of that prior: over-confident P(win) (an 80% bin that wins 65%) says the sigma is too small.
- A matchup spread over two scoring periods (a two-week final) is skipped: ESPN's per-period box score carries the
  period's roster but the matchup's running total. `skipped_weeks` names them.
- Version 2 adds `players`, the universe (TODO D12, `docs/plans/scanner-replay.md`): every player in ESPN's
  ownership-sorted list, with the preseason season total and his projection and actual for every period, so the
  scanner replay can build the week-w wire (the universe minus the week-w rosters: ESPN keeps no past pool, the
  probe found) and the rest-of-season prior the live scan has. `universe_missing` counts the rostered players the
  list does not reach (or carries without a `stats` block); each is priced from his box-score rows alone.
- The season total is read on the pull day, and ESPN zeroes the season row of a player on IR or Out that day (D19:
  Hurts with 82 points banked read `projected_points` 0), so a body hurt today has no total in any replayed week,
  which the live packet never saw: at week 1 he had one. The pull keeps `total_zeroed` (no total, IR or Out today:
  the one thing it reads from today's designation) and the prior tables set those bodies aside, since what the
  pre-injury total was is not in the archive. The 2026 replay's "rostered, no total" row was those bodies (Hurts,
  Achane, Pittman, Dart), priced healthy at week w and dark after: a selection on the future, not a pricing bias.
"""
from __future__ import annotations

import json
from datetime import date
from math import log
from pathlib import Path
from typing import Any

from .config import DATA_DIR, LeagueRef
from .model.lineup import Lineup, as_set, optimize, win_prob
from .model.projections import NFL_GAMES, PRIOR_FADE_GAMES, PlayerProj, blend, opponent_mult, opportunity_mult, per_game, season_pg, vegas_mult
from .model.season import SeasonCtx, greedy_lineup
from .model.sim import simulate
from .model.trades import lineup_strength, scan
from .model.usage import nfl_team
from .model.vbd import own_starter_value, replacement_levels
from .model.waivers import CLAIM_WORTHY_PPW, rank_free_agents
from .sources import espn

REPLAY_DIR = DATA_DIR / "replay"
REPLAY_VERSION = 3
# Reliability bins over P(win): ten of 10 points each. A season of one league is ~80 matchups, three leagues ~250,
# so the middle bins hold 30-50 each and the tails a handful; the table prints n so a thin bin is read as thin.
BINS = 10
# A side's recorded score and the sum of its starters' actuals should agree to this; a larger gap is a roster entry the
# box score did not carry (counted in `score_mismatch`, never silently fixed).
SCORE_TOL = 0.05
# A P(win) lineup that differs from the highest-points lineup is the only place the objective can earn or lose anything;
# `optimizer.differs` scores those weeks alone, and this is the sample under which the row says so.
DIFFERS_MIN_N = 20
# ESPN keeps a completed season's scores but not its lineups: every week of 2025 came back without a roster on either
# side (checked 2026-10-20 on all three leagues with the mMatchupScore, mScoreboard, mBoxscore and mMatchup views, the
# leagueHistory endpoint, and mRoster, which returns the final roster whatever `scoringPeriodId` says). espn-api raises
# a KeyError from inside its box score for that; `pull_replay` turns it into this, so the finding reads as a finding.
NO_LINEUPS = ("{name}: ESPN serves no lineups for {season} (week {week} came back without a roster), only the scores. "
              "A completed season cannot be replayed; the current season replays up to last week (--season <this year>).")


def replay_path(season: int, name: str) -> Path:
    return REPLAY_DIR / f"{season}-{name}.json"


# ---------- the pull: ESPN's archived box scores into the replay file ----------

def _row(p) -> dict:
    """One roster entry of a box score, as the replay keeps it. `p` is an espn-api BoxPlayer (or anything with the
    same attributes): `projected_points` is ESPN's number before that week's kickoff, `points` the final."""
    return {"espn_id": int(p.playerId), "name": p.name, "pos": p.position, "team": getattr(p, "proTeam", None),
            "eligible": [s for s in p.eligibleSlots if s not in espn.NON_STARTER], "slot": p.slot_position,
            "proj": round(float(p.projected_points or 0.0), 2), "actual": round(float(p.points or 0.0), 2),
            "bye": bool(getattr(p, "on_bye_week", False))}


def _team_id(t) -> int | None:
    return getattr(t, "team_id", t) if t is not None else None


def _first_kickoff(lineup: list) -> str | None:
    """The earliest game date among the period's players, ISO date: the clock a trade's `closed` date is placed on."""
    dates = [getattr(p, "game_date", None) for p in lineup]
    dates = [d for d in dates if d is not None]
    return min(dates).date().isoformat() if dates else None


# The designations under which ESPN zeroes a player's season row (`projected_total_points` 0 with points banked) on the
# day of the pull: IR and Out, the 2026 probe (D19) found; Questionable and Doubtful leave the total alone, and a
# no-total body under them is one ESPN never projected (a backup, a fill-in QB: the D13 body).
TOTAL_ZEROED_STATUSES = ("INJURY_RESERVE", "OUT")


def _universe_row(p, pull_week: int | None = None) -> dict:
    """One player of the universe pull, as the replay keeps him. `p` is an espn-api Player from `espn.player_universe`
    (or anything with the same attributes): `stats[period]` carries `projected_points` (ESPN's number before that
    period's kickoff, the box score's) and `points` (the final) for every period the season has played; period 0 is
    the season row, whose `projected_points` is the total still to come on the pull day (`proj_season`, over the
    `proj_games_left` from `pull_week` on: today's read on him, not week w's, a leak the prior tables carry), zero
    for a player ESPN never projected and, on the pull day, for one it lists on IR or Out (`total_zeroed`: the
    total he had is not in the archive, so the prior tables set him aside rather than read him as the D13 body)."""
    weeks, byes = {}, espn.bye_weeks(p)
    for per, st in (p.stats or {}).items():
        if int(per) < 1:
            continue
        row = {}
        if "projected_points" in st:
            row["proj"] = round(float(st["projected_points"] or 0.0), 2)
        if "points" in st:
            row["actual"] = round(float(st["points"] or 0.0), 2)
        if row:
            weeks[int(per)] = row
    return {"espn_id": int(p.playerId), "name": p.name, "pos": p.position, "team": getattr(p, "proTeam", None),
            "eligible": [s for s in p.eligibleSlots if s not in espn.NON_STARTER],
            "proj_season": round(float(getattr(p, "projected_total_points", 0) or 0.0), 2),
            "total_zeroed": not float(getattr(p, "projected_total_points", 0) or 0.0) and str(getattr(p, "injuryStatus", None) or "").upper() in TOTAL_ZEROED_STATUSES,
            **({"proj_games_left": espn.games_left(pull_week, byes)} if pull_week else {}), "bye_weeks": byes, "weeks": weeks}


def universe(players: list, rostered: set[int], pull_week: int | None = None) -> tuple[dict[int, dict], int, int]:
    """The universe as the replay keeps it: espn_id -> `_universe_row` for every pulled player with a `stats` block,
    the size of the pull, and how many of `rostered` (everyone on any replayed week's roster) it does not hold. A
    player with no `stats` block at all (the probe found one, a season-long 0.0 on a bench) has neither the season
    total nor a period, so he is left out and counted: the scan prices him from his box-score rows alone."""
    out = {int(p.playerId): _universe_row(p, pull_week) for p in players if p.stats}
    return out, len(players), sum(pid not in out for pid in rostered)


def pull_replay(ref: LeagueRef, league, season: int, weeks: list[int] | None = None, today: date | None = None) -> dict:
    """One league's season from ESPN's box scores (read-only). `league` is a connected espn-api League for `season`.

    Only the scoring periods that are a whole matchup period are pulled (the regular season everywhere, and a
    playoff round that is one week); a week that is one half of a two-week matchup goes to `skipped_weeks`. A week
    nobody has played yet (every score zero) is left out, so the current season replays up to last week.

    The universe (`players`) is one `espn.player_universe` pull at the current period: the probe found that one
    pull carries every period's projection and actual, and that the pull's own period changes nothing else the
    replay reads (the ownership, designation and team it carries are today's and are not kept)."""
    s = espn.settings(ref, league)
    single = {per[0]: m for m, per in s.matchup_periods.items() if len(per) == 1}
    multi = sorted(w for m, per in s.matchup_periods.items() if len(per) > 1 for w in per)
    weeks = list(weeks) if weeks else sorted(w for w in single if w <= league.current_week)
    out_weeks, cache = [], {}
    for w in weeks:
        if w not in single:
            continue
        matchups, players = [], []
        try:
            boxes = league.box_scores(w, player_team_cache=cache)
        except KeyError as exc:
            if "rosterForCurrentScoringPeriod" not in str(exc):
                raise
            raise SystemExit(NO_LINEUPS.format(name=ref.name, season=season, week=w)) from exc
        for b in boxes:
            home, away = _team_id(b.home_team), _team_id(b.away_team)
            if home is None or away is None or not b.home_lineup or not b.away_lineup:
                continue   # a bye in the fantasy schedule
            players += list(b.home_lineup) + list(b.away_lineup)
            matchups.append({"home": home, "away": away, "home_score": round(float(b.home_score), 2), "away_score": round(float(b.away_score), 2),
                             "playoff": bool(getattr(b, "is_playoff", False)),
                             "home_roster": [_row(p) for p in b.home_lineup], "away_roster": [_row(p) for p in b.away_lineup]})
        if not matchups or all(m["home_score"] == 0 and m["away_score"] == 0 for m in matchups):
            continue   # not played yet
        out_weeks.append({"week": w, "first_kickoff": _first_kickoff(players), "matchups": matchups})
    rostered = {r["espn_id"] for wk in out_weeks for m in wk["matchups"] for r in m["home_roster"] + m["away_roster"]}
    uni, size, missing = universe(espn.player_universe(league, league.current_week), rostered, league.current_week)
    return {"version": REPLAY_VERSION, "season": season, "league": ref.name, "pulled": (today or date.today()).isoformat(),
            "settings": {"name": s.name, "team_count": s.team_count, "lineup_slots": s.lineup_slots, "ppr": s.ppr,
                         "reg_season_weeks": s.reg_season_weeks, "playoff_weeks": s.playoff_weeks,
                         # the scanner replay's inputs: the sim's bracket size, the roster size and ESPN's position caps
                         "playoff_team_count": s.playoff_team_count, "bench_slots": s.bench_slots, "position_limits": dict(s.position_limits or {})},
            "skipped_weeks": [w for w in multi if w <= league.current_week], "weeks": out_weeks,
            "universe_size": size, "universe_missing": missing, "players": uni}


def save_replay(rep: dict) -> Path:
    REPLAY_DIR.mkdir(parents=True, exist_ok=True)
    out = replay_path(rep["season"], rep["league"])
    out.write_text(json.dumps(rep, indent=1))
    return out


def load_replay(path: str | Path) -> dict:
    """The replay file back as `pull_replay` built it: JSON strings the `players` keys and each player's `weeks`
    keys, so both come back as ints. An older file is refused; the box-score half is unchanged, so
    `ff replay-pull` again is the whole fix."""
    rep = json.loads(Path(path).read_text())
    if rep.get("version") != REPLAY_VERSION:
        raise SystemExit(f"{path}: replay version {rep.get('version')}, this code reads {REPLAY_VERSION} "
                         f"(version 2 added the player universe, 3 the games its totals cover); re-run `ff replay-pull`")
    rep["players"] = {int(pid): {**row, "weeks": {int(w): v for w, v in row["weeks"].items()}} for pid, row in rep["players"].items()}
    return rep


# ---------- the lineup question ----------

def row_proj(row: dict, week: int) -> PlayerProj:
    """The replay row through `projections.blend` with ESPN as the only source: the house sigma on ESPN's number, the
    `p_zero` floor (the archive keeps no designation), a bye at zero. ESPN's zero on a week with a game is a player it
    knew was out (or never projected): a certain zero, so his seat prices as empty rather than as 0 ± sigma."""
    r = {"espn_id": row["espn_id"], "name": row["name"], "pos": row["pos"], "team": row.get("team"), "eligible": list(row["eligible"]),
         "slot": row["slot"], "fantasy_team_id": None, "injury_status": None, "proj_week": row["proj"], "actual_week": row["actual"],
         "proj_season": 0.0, "percent_owned": 0.0, "pos_rank": None, "bye": bool(row.get("bye"))}
    p = blend(r, None, None, weeks_remaining=1, week=week)
    if row["proj"] <= 0 and not row.get("bye"):
        p.p_zero = 1.0
    return p


def _realized(lu: Lineup, actual: dict[int, float]) -> float:
    return round(sum(actual[p.espn_id] for ps in lu.assignment.values() for p in ps), 2)


def side(rows: list[dict], opp_rows: list[dict], slots: dict[str, int], week: int) -> dict[str, Any]:
    """One team's week: the lineup the manager set (`set`), the highest-points lineup (`ev`) and the P(win) lineup
    against the opponent's set lineup (`win`), each with the P(win) the model put on it before kickoff and the points
    it actually scored. The opponent's distribution is his set lineup, which is what the live packet uses from
    Saturday on (`LINEUP_SET_DAYS`); nothing here looks at an actual before choosing."""
    mine = [row_proj(r, week) for r in rows]
    theirs = [row_proj(r, week) for r in opp_rows]
    actual = {r["espn_id"]: float(r["actual"]) for r in rows}
    opp = as_set(theirs, slots)
    set_lu = as_set(mine, slots, opp.mu, opp.var)
    ev_lu = optimize(mine, slots, objective="ev")
    win_lu = optimize(mine, slots, opp_mu=opp.mu, opp_var=opp.var)
    starters = lambda lu: frozenset(p.espn_id for ps in lu.assignment.values() for p in ps)
    return {"p_set": set_lu.p_win, "p_ev": win_prob(ev_lu.mu, ev_lu.var, opp.mu, opp.var), "p_win": win_lu.p_win,
            "pts_set": _realized(set_lu, actual), "pts_ev": _realized(ev_lu, actual), "pts_win": _realized(win_lu, actual),
            "win_gain": win_lu.win_gain or 0.0, "differs": starters(win_lu) != starters(ev_lu)}


def _won(mine: float, theirs: float) -> float:
    return 1.0 if mine > theirs else 0.0 if mine < theirs else 0.5


def _rate(xs: list[float]) -> float | None:
    return round(sum(xs) / len(xs), 3) if xs else None


def lineup_calibration(rep: dict, bins: int = BINS) -> dict[str, Any]:
    """Score every matchup in the replay.

    `calibration` is the model's P(win) for the home side's set lineup against the away side's, one row per matchup,
    against who won: `brier` (0.25 is a coin flip), `log_loss`, `ece` (the n-weighted gap between what each bin
    predicted and what it won) and the `bins` themselves (`p_mean` against `won`, with n). The away side is the same
    row mirrored, so it is not counted twice.

    `optimizer` is one row per team-week: the points and the win rate of the set, the highest-points and the P(win)
    lineup, each against the opponent's recorded score; `ev_over_set` is what the manager left on the bench by the
    projections' own ranking; `differs` is the weeks the P(win) lineup was not the highest-points lineup, the only
    weeks the objective can earn or lose anything, with both lineups' win rates there and the P(win) the model said
    it was buying (`gain_promised`) next to what it bought (`gain_realized`)."""
    slots = rep["settings"]["lineup_slots"]
    rows: list[tuple[float, float]] = []
    tw: list[dict] = []
    mismatch = 0
    for wk in rep["weeks"]:
        for m in wk["matchups"]:
            h = side(m["home_roster"], m["away_roster"], slots, wk["week"])
            a = side(m["away_roster"], m["home_roster"], slots, wk["week"])
            mismatch += abs(h["pts_set"] - m["home_score"]) > SCORE_TOL
            mismatch += abs(a["pts_set"] - m["away_score"]) > SCORE_TOL
            rows.append((h["p_set"], _won(m["home_score"], m["away_score"])))
            tw.append({**h, "opp": m["away_score"], "week": wk["week"], "team": m["home"]})
            tw.append({**a, "opp": m["home_score"], "week": wk["week"], "team": m["away"]})
    n = len(rows)
    out: dict[str, Any] = {"league": rep.get("league"), "season": rep.get("season"), "weeks": [w["week"] for w in rep["weeks"]],
                           "score_mismatch": int(mismatch)}
    if not n:
        out.update(calibration=None, optimizer=None)
        return out
    eps = 1e-6
    brier = sum((p - w) ** 2 for p, w in rows) / n
    ll = -sum(w * log(max(p, eps)) + (1 - w) * log(max(1 - p, eps)) for p, w in rows) / n
    table = []
    for i in range(bins):
        lo, hi = i / bins, (i + 1) / bins
        inb = [(p, w) for p, w in rows if lo <= p < hi or (i == bins - 1 and p == 1.0)]
        table.append({"lo": round(lo, 2), "hi": round(hi, 2), "n": len(inb),
                      "p_mean": _rate([p for p, _ in inb]), "won": _rate([w for _, w in inb])})
    ece = sum(b["n"] / n * abs(b["p_mean"] - b["won"]) for b in table if b["n"])
    out["calibration"] = {"n": n, "brier": round(brier, 4), "log_loss": round(ll, 4), "ece": round(ece, 4), "bins": table}
    diff = [t for t in tw if t["differs"]]
    opt = {"team_weeks": len(tw),
           "pts": {k: round(sum(t[f"pts_{k}"] for t in tw) / len(tw), 2) for k in ("set", "ev", "win")},
           "win_rate": {k: _rate([_won(t[f"pts_{k}"], t["opp"]) for t in tw]) for k in ("set", "ev", "win")},
           "ev_over_set": round(sum(t["pts_ev"] - t["pts_set"] for t in tw) / len(tw), 2),
           "differs": {"n": len(diff), "min_n": DIFFERS_MIN_N,
                       "win_rate": {k: _rate([_won(t[f"pts_{k}"], t["opp"]) for t in diff]) for k in ("ev", "win")},
                       "gain_promised": _rate([t["win_gain"] for t in diff]),
                       "gain_realized": (round(_rate([_won(t["pts_win"], t["opp"]) for t in diff]) - _rate([_won(t["pts_ev"], t["opp"]) for t in diff]), 3)
                                         if diff else None)}}
    out["optimizer"] = opt
    return out


# ---------- the trade question ----------

def weekly_actuals(rep: dict) -> dict[str, dict[int, float]]:
    """name -> {week: actual} for everyone rostered in the replay, in the league's scoring. A player on nobody's
    roster that week is absent, which `score_trade` counts as a missing week rather than a zero."""
    out: dict[str, dict[int, float]] = {}
    for wk in rep["weeks"]:
        for m in wk["matchups"]:
            for r in m["home_roster"] + m["away_roster"]:
                out.setdefault(r["name"], {})[wk["week"]] = float(r["actual"])
    return out


def week_after(rep: dict, day: str | None) -> int | None:
    """The first replayed week whose first kickoff is after `day` (ISO date): the first week a trade closed on `day`
    could have changed a lineup. None when the replay has no kickoff dates or no week after it."""
    if not day:
        return None
    for wk in rep["weeks"]:
        if wk.get("first_kickoff") and wk["first_kickoff"] > day:
            return wk["week"]
    return None


def score_trade(o: dict, actuals: dict[str, dict[int, float]], from_week: int | None, through_week: int) -> dict:
    """One executed offer against the replay: per week from `from_week` to `through_week` (exclusive), the points the
    players I got scored minus the ones I gave, averaged into `realized_ppw`; a week any of them is unrostered is
    `missing`, not zero. `predicted_ppw` is the scan's delta when the outcome recorded one, and `hit` says the two
    agree in sign (None without a prediction or a scored week)."""
    give, get = list(o.get("give") or []), list(o.get("get") or [])
    deltas, missing = [], 0
    for w in range(from_week or through_week, through_week):
        g = [actuals.get(n, {}).get(w) for n in get]
        v = [actuals.get(n, {}).get(w) for n in give]
        if any(x is None for x in g + v):
            missing += 1
            continue
        deltas.append(sum(g) - sum(v))
    realized = round(sum(deltas) / len(deltas), 2) if deltas else None
    pred = o.get("predicted_ppw")
    hit = None if realized is None or pred is None else (realized > 0) == (pred > 0)
    return {"league": o.get("league"), "rival": o.get("rival"), "give": give, "get": get, "closed": o.get("closed"),
            "from_week": from_week, "weeks": len(deltas), "missing": missing, "realized_ppw": realized,
            "predicted_ppw": pred, "hit": hit}


def trade_hits(outcomes: dict[str, dict], replays: dict[str, dict]) -> list[dict]:
    """Every accepted offer in the outcome log scored against its league's replay (`replays` is league name -> replay).
    An offer whose league has no replay, or that closed after the last replayed week, is listed with no weeks."""
    out = []
    for o in outcomes.values():
        if o.get("status") != "accepted":
            continue
        rep = replays.get(o.get("league"))
        if rep is None or not rep["weeks"]:
            out.append(score_trade(o, {}, None, 0))
            continue
        through = max(w["week"] for w in rep["weeks"]) + 1
        out.append(score_trade(o, weekly_actuals(rep), week_after(rep, o.get("closed")), through))
    return out


# ---------- the acceptance scorecard against the answers (2026-11-22) ----------
# Eight offers went out between 2026-10-07 and 2026-11-22 with 0.43 to 0.95 printed on them; one was accepted, six
# lapsed unanswered, one I withdrew. `acceptance.score` is a product of researched factors, "meant to be tuned against
# the outcome log, not believed to two decimals", and until now nothing laid the two side by side. The bins are the
# card's own words (`acceptance.BUCKETS`): under SENDABLE is never a row, SENDABLE to 0.6 reads "coin flip", 0.6 and up
# "he'd likely take it". An offer counts once it is closed by his answer or the clock (`rulings.CLOSED`); a counter is
# his package, not a yes to mine, and a withdrawal is my hand, so neither is graded. `predicted` averages the recorded
# `p_accept`; offers that predate the field are counted in `n` and `accepted` and not in the Brier.
ACCEPT_BINS = ((0.0, 0.35), (0.35, 0.6), (0.6, 1.01))


def acceptance_table(outcomes: dict[str, dict]) -> dict[str, Any]:
    """The printed acceptance odds against what the rivals did: `n` closed offers, how many were accepted, the mean
    `p_accept` on the ones that carried it, the Brier score of those, the bins, and every status's count. The
    `prior` factor the scan already blends in (`rulings.history`) is per rival; this is the scorecard as a whole."""
    from .rulings import CLOSED
    closed = [o for o in outcomes.values() if o.get("status") in CLOSED]
    status = {}
    for o in outcomes.values():
        status[o.get("status") or "?"] = status.get(o.get("status") or "?", 0) + 1
    scored = [(float(o["p_accept"]), float(o["status"] == "accepted")) for o in closed if o.get("p_accept") is not None]
    bins = []
    for lo, hi in ACCEPT_BINS:
        xs = [(p, y) for p, y in scored if lo <= p < hi]
        bins.append({"lo": lo, "hi": min(hi, 1.0), "n": len(xs),
                     "predicted": round(sum(p for p, _ in xs) / len(xs), 3) if xs else None,
                     "accepted": round(sum(y for _, y in xs) / len(xs), 3) if xs else None})
    return {"n": len(closed), "accepted": sum(1 for o in closed if o["status"] == "accepted"),
            "scored": len(scored),
            "predicted": round(sum(p for p, _ in scored) / len(scored), 3) if scored else None,
            "brier": round(sum((p - y) ** 2 for p, y in scored) / len(scored), 4) if scored else None,
            "bins": bins, "status": status}


# ---------- the scanner replay: every package the scan would have proposed, graded (TODO D12) ----------
# `docs/plans/scanner-replay.md`. Each replayed regular-season week w, each team as `my_id`: the rosters from the
# week-w box scores and the wire from the universe (minus everyone rostered that week), priced as the live scan prices
# them (`replay_proj`: ESPN's week-w number, the season to date from the universe's periods under w, the preseason
# total as the fading prior), the record as of week w, the playoff odds from the sim on the replayed later matchups,
# and no chart (`CHART_OFF`). Every package the hard rules let through is kept, then scored against the weeks after w.

# The reliability bins over a package's promised `my_delta_ppw`, points a week: the scan's own floor is 0.75, so the
# first bin is the marginal rows; `MUST_TRY_PPW` (2) splits the middle.
SCAN_BINS = ((0.0, 1.0), (1.0, 2.0), (2.0, 4.0), (4.0, None))
# The card ranks a team-week's packages by `p_accept × my_delta_ppw` and prints a few; the `top3` tables are the
# sample the card would have shown.
TOP_PER_TEAM_WEEK = 3
# Draws per week for the playoff odds (the acceptance score's `playoff_pct` signal and the playoff-week weights). The
# packet runs 4000 once; the replay runs the sim once per replayed week.
SCAN_SIMS = 1000
CHART_OFF = ("FantasyCalc keeps no archive: the scan ran with no market values, so no package read as a lowball, asked for "
             "a star or carried a throw-in, and p_accept ran on the other signals")


def season_to_date(player: dict | None, week: int) -> tuple[float, int]:
    """(points, games) over periods 1..week-1 of a universe row. A period with an actual is a game played, a zero on a
    game week included (as ESPN's `appliedAverage` counts it); a bye has no row and counts none."""
    if not player:
        return 0.0, 0
    pts = [v["actual"] for per, v in player["weeks"].items() if per < week and "actual" in v]
    return round(sum(pts), 2), len(pts)


def pool_row(player: dict, week: int) -> dict:
    """A universe player as a box-score-shaped row for `replay_proj`: on the wire at week `week`, ESPN's projection for
    that period (none: a zero, a certain one unless it is his bye)."""
    wk = player["weeks"].get(week) or {}
    return {"espn_id": player["espn_id"], "name": player["name"], "pos": player["pos"], "team": player.get("team"),
            "eligible": list(player["eligible"]), "slot": "", "proj": float(wk.get("proj") or 0.0),
            "bye": week in set(player.get("bye_weeks") or [])}


def replay_proj(row: dict, universe: dict[int, dict], week: int, weeks_remaining: int, team_id: int | None = None) -> PlayerProj:
    """The week-w box-score row (or `pool_row`) as the live scan would have priced him: `blend` with ESPN as the only
    source and the rest-of-season inputs the universe keeps (`proj_season` over `proj_games_left`, `actual_season` and
    `games_played` over periods 1..w-1, `bye_weeks`). A player the universe does not reach is priced from the row alone
    (this week's number, no prior). ESPN's zero on a game week is a player it knew was out: a certain zero this week
    and out this one week (`weeks_out` 1), healthy from the next, since the archive keeps no designation; the
    package that touches him is flagged `touches_zero` and the tables print with and without them."""
    u = universe.get(row["espn_id"])
    pts, games = season_to_date(u, week)
    r = {"espn_id": row["espn_id"], "name": row["name"], "pos": row["pos"], "team": row.get("team"), "eligible": list(row["eligible"]),
         "slot": row.get("slot") or "", "fantasy_team_id": team_id, "injury_status": None, "proj_week": row["proj"],
         "proj_season": (u or {}).get("proj_season") or 0.0, "proj_games_left": (u or {}).get("proj_games_left"), "actual_season": pts, "games_played": games,
         "percent_owned": 0.0, "pos_rank": None, "bye": bool(row.get("bye")), "bye_weeks": list((u or {}).get("bye_weeks") or [])}
    zero = row["proj"] <= 0 and not row.get("bye")
    ov = {str(row["espn_id"]): {"weeks_out": 1}} if zero else None
    p = blend(r, None, None, weeks_remaining=weeks_remaining, overrides=ov, week=week)
    if zero:
        p.p_zero = 1.0
        p.flags = [f for f in p.flags if f != "llm:weeks_out"] + ["replay:zero"]
    return p


def _week_rosters(wk: dict) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = {}
    for m in wk["matchups"]:
        out[m["home"]] = m["home_roster"]
        out[m["away"]] = m["away_roster"]
    return out


def standings_at(rep: dict, week: int) -> dict[int, tuple[int, int, float]]:
    """team -> (wins, losses, points for) over the replayed weeks before `week`, from the recorded scores (a tie is
    neither). Every team the replay has seen gets a row, so a team on a fantasy bye still has its record."""
    out: dict[int, list] = {}
    for wk in rep["weeks"]:
        for m in wk["matchups"]:
            h, a = out.setdefault(m["home"], [0, 0, 0.0]), out.setdefault(m["away"], [0, 0, 0.0])
            if wk["week"] >= week:
                continue
            h[2] += m["home_score"]; a[2] += m["away_score"]
            if m["home_score"] > m["away_score"]:
                h[0] += 1; a[1] += 1
            elif m["home_score"] < m["away_score"]:
                a[0] += 1; h[1] += 1
    return {t: (won, lost, round(pf, 2)) for t, (won, lost, pf) in out.items()}


def schedule_after(rep: dict, week: int, reg_season_weeks: int | None) -> list[list[tuple[int, int]]]:
    """The replayed regular-season matchups after `week`, one list of (home, away) per week: the sim's remaining
    schedule (fixed before the season, so not a leak). A week not yet replayed is not in it, so the odds at week w
    of a live season are over the weeks the replay holds, not the whole season."""
    return [[(m["home"], m["away"]) for m in wk["matchups"]] for wk in rep["weeks"]
            if wk["week"] > week and (reg_season_weeks is None or wk["week"] <= reg_season_weeks)]


def playoff_odds(rep: dict, week: int, rosters: dict[int, list[PlayerProj]], sims: int = SCAN_SIMS) -> dict[int, float] | None:
    """Each team's playoff odds as of week `week`: the sim on the week-w record, the week-w rest-of-season lineup
    strength and the replayed later matchups. None when the settings carry no bracket size (an older file)."""
    s = rep["settings"]
    n_teams = s.get("playoff_team_count")
    if not n_teams:
        return None
    ids = list(rosters)
    standings = standings_at(rep, week)
    records = {t: standings.get(t, (0, 0, 0.0)) for t in ids}
    strength = {t: lineup_strength(ps, s["lineup_slots"]) for t, ps in rosters.items()}
    remaining = [[(h, a) for h, a in pairs if h in rosters and a in rosters] for pairs in schedule_after(rep, week, s.get("reg_season_weeks"))]
    odds = simulate(ids, records, strength, remaining, int(n_teams), max(len(s.get("playoff_weeks") or []), 1), n=sims)
    return {t: float(o["playoff_pct"]) for t, o in odds.items()}


class WeekInputs:
    """A replayed week priced as the live packet prices it, the inputs the scan and the claim ranking share: every
    team's roster as `PlayerProj` (`rosters`), the wire (`pool`: the universe minus everyone rostered that week, anyone
    with a rest-of-season number), `repl` over both, and the `SeasonCtx` over the weeks to `through` (exclusive) with
    the wire as the fallback body. Nothing here reads an actual from week `week` on: the season to date stops at
    `week - 1`, the lineups and the wire are priced on the week's projections."""

    def __init__(self, rep: dict, week: int, through: int):
        s = rep["settings"]
        self.slots: dict[str, int] = s["lineup_slots"]
        self.week, self.W = week, max(through - week, 1)
        self.reg: int | None = s.get("reg_season_weeks")
        wk = next(w for w in rep["weeks"] if w["week"] == week)
        uni = rep["players"]
        self.rosters: dict[int, list[PlayerProj]] = {tid: [replay_proj(r, uni, week, self.W, tid) for r in rows] for tid, rows in _week_rosters(wk).items()}
        rostered = {p.espn_id for ps in self.rosters.values() for p in ps}
        pool = [replay_proj(pool_row(pl, week), uni, week, self.W) for pid, pl in uni.items() if pid not in rostered]
        self.pool: list[PlayerProj] = [p for p in pool if p.mu_ros > 0]
        self.everyone: list[PlayerProj] = [p for ps in self.rosters.values() for p in ps]
        self.repl: dict[str, float] = replacement_levels(self.everyone + self.pool, self.slots, s["team_count"])
        self.ctx = SeasonCtx.build(week, self.W, self.reg, None, fas=self.pool, playoff_weeks=s.get("playoff_weeks"))


def scan_week(rep: dict, week: int, through: int, sims: int = SCAN_SIMS) -> list[dict]:
    """Every package `trades.scan` would have proposed in week `week`, for every team with a roster that week as
    `my_id`, priced and not yet scored. `through` is one past the last week the pricing covers (`weeks_remaining` is
    `through - week`). Nothing here reads an actual from week `week` on (`WeekInputs`); the record the sim and the
    acceptance score read stops at `week - 1` too."""
    s = rep["settings"]
    inp = WeekInputs(rep, week, through)
    slots, reg, rosters, everyone, repl, ctx = inp.slots, inp.reg, inp.rosters, inp.everyone, inp.repl, inp.ctx
    odds = playoff_odds(rep, week, rosters, sims)
    standings = standings_at(rep, week)
    team_meta = {t: {"wins": standings.get(t, (0, 0, 0.0))[0], "losses": standings.get(t, (0, 0, 0.0))[1], "name": f"team {t}"} for t in rosters}
    limits = s.get("position_limits") or {}
    roster_max = sum(slots.values()) + int(s["bench_slots"]) if s.get("bench_slots") else None
    by_id = {p.espn_id: p for p in everyone}
    wire = [p.espn_id for p in ctx.fa_pool]
    out = []
    for tid in rosters:
        cands = scan(tid, rosters, slots, repl, team_meta, {}, max_per_rival=10**6, top=10**6, limits=limits, roster_max=roster_max,
                     ctx=ctx, playoff_pct=odds, reg_season_weeks=reg)
        for rank, c in enumerate(cands, 1):
            ids = c["give_ids"] + c["get_ids"]
            out.append({"week": week, "team": tid, "rank": rank, "rival_team_id": c["rival_team_id"],
                        "give": c["give"], "get": c["get"], "give_ids": c["give_ids"], "get_ids": c["get_ids"],
                        "drops": [d["name"] for d in c["drops"]], "my_delta_ppw": c["my_delta_ppw"], "their_delta_ppw": c["their_delta_ppw"],
                        "p_accept": c["p_accept"], "score": c["score"], "sendable": c["sendable"], "must_try": c["must_try"],
                        "touches_zero": any(by_id[i].p_zero >= 1.0 and not by_id[i].bye for i in ids), "wire_ids": wire})
    return out


class _Body:
    """What `greedy_lineup` reads of a player: the id and the slots he may fill."""
    __slots__ = ("espn_id", "eligible")

    def __init__(self, row: dict):
        self.espn_id, self.eligible = row["espn_id"], row["eligible"]


def by_week(rep: dict) -> tuple[dict[int, dict[int, float]], dict[int, dict[int, float]]]:
    """(proj, actual) as espn_id -> {week: value}: the universe (a bye week, which has no row, as a zero), overlaid by
    the box scores (the two agree on every rostered week, the probe found; the box score alone carries a player the
    universe does not reach). A week absent from both is `missing` to the scorer, never a zero."""
    proj: dict[int, dict[int, float]] = {}
    actual: dict[int, dict[int, float]] = {}
    weeks = [w["week"] for w in rep["weeks"]]
    for pid, pl in rep["players"].items():
        for w, v in pl["weeks"].items():
            if "proj" in v:
                proj.setdefault(pid, {})[w] = float(v["proj"])
            if "actual" in v:
                actual.setdefault(pid, {})[w] = float(v["actual"])
        for w in pl.get("bye_weeks") or []:
            if w in weeks:
                proj.setdefault(pid, {}).setdefault(w, 0.0)
                actual.setdefault(pid, {}).setdefault(w, 0.0)
    for wk in rep["weeks"]:
        for m in wk["matchups"]:
            for r in m["home_roster"] + m["away_roster"]:
                proj.setdefault(r["espn_id"], {})[wk["week"]] = float(r["proj"])
                actual.setdefault(r["espn_id"], {})[wk["week"]] = float(r["actual"])
    return proj, actual


def _lineup_points(bodies: list[_Body], t: int, proj: dict, actual: dict, slots: dict[str, int]) -> float:
    """The highest-points lineup of `bodies` for week `t`, seated on that week's projections and scored on its actuals
    (the leakage rule: the seat never sees the actual). A seated body with no actual that week scores nothing."""
    vals = [(b, proj.get(b.espn_id, {}).get(t, 0.0)) for b in bodies]
    _, used = greedy_lineup(vals, slots)
    return sum(actual.get(i, {}).get(t, 0.0) for i in used)


def score_packages(rep: dict, cands: list[dict], through: int | None = None) -> list[dict]:
    """Each package of `scan_week` against the weeks after its own, `through` exclusive (default: one past the last
    replayed week), two ways. `realized_ppw` is `score_trade`'s raw definition, the players I get minus the ones I
    give, bench or not. `realized_lineup_ppw` is what `my_delta_ppw` forecasts: the week-w roster with and without
    the swap (the cap drops gone too), each seated by the highest-points lineup on that week's projections and scored
    with its actuals, the difference averaged. The wire bodies the pricing assumed (`wire_ids`, the week-w `fa_pool`)
    sit in both lineups, since the promise was priced with them as the fallback for a lost slot; everything is frozen
    at week w, the team's later moves not replayed.
    A week any traded player has no actual for is `missing`, not zero. `hit` is the sign of the lineup number
    against the promise."""
    slots = rep["settings"]["lineup_slots"]
    through = through or (max(w["week"] for w in rep["weeks"]) + 1 if rep["weeks"] else 0)
    proj, actual = by_week(rep)
    rows_at = {w["week"]: _week_rosters(w) for w in rep["weeks"]}
    base: dict[tuple[int, int, int], float] = {}
    for c in cands:
        rows = rows_at[c["week"]]
        mine = {r["espn_id"]: r for r in rows[c["team"]]}
        theirs = {r["espn_id"]: r for r in rows[c["rival_team_id"]]}
        gone = set(c["give_ids"]) | {i for i, r in mine.items() if r["name"] in set(c["drops"])}
        wire = [_Body(rep["players"][i]) for i in c.get("wire_ids") or [] if i in rep["players"] and i not in mine]
        before = [_Body(r) for r in mine.values()] + wire
        after = [_Body(r) for i, r in mine.items() if i not in gone] + [_Body(theirs[i]) for i in c["get_ids"]] + wire
        raw, lu, missing = [], [], 0
        for t in range(c["week"] + 1, through):
            if any(t not in actual.get(i, {}) for i in c["give_ids"] + c["get_ids"]):
                missing += 1
                continue
            raw.append(sum(actual[i][t] for i in c["get_ids"]) - sum(actual[i][t] for i in c["give_ids"]))
            key = (c["team"], c["week"], t)
            if key not in base:
                base[key] = _lineup_points(before, t, proj, actual, slots)
            lu.append(_lineup_points(after, t, proj, actual, slots) - base[key])
        realized_lu = round(sum(lu) / len(lu), 2) if lu else None
        c.update(weeks=len(lu), missing=missing, realized_ppw=round(sum(raw) / len(raw), 2) if raw else None,
                 realized_lineup_ppw=realized_lu,
                 hit=None if realized_lu is None else (realized_lu > 0) == (c["my_delta_ppw"] > 0))
    return cands


def _mean(xs: list[float]) -> float | None:
    return round(sum(xs) / len(xs), 2) if xs else None


def scan_table(cands: list[dict]) -> dict[str, Any]:
    """n, the hit rate, the promised mean against the two realized means, and the reliability rows by promised bin
    (`SCAN_BINS`), over the scored packages in `cands`. A bin that promises 3 and realizes 1 is the season pricing
    reading too much into a week-w projection; one that realizes 3 is a forecast worth sending."""
    sc = [c for c in cands if c["realized_lineup_ppw"] is not None]
    rows = []
    for lo, hi in SCAN_BINS:
        inb = [c for c in sc if c["my_delta_ppw"] >= lo and (hi is None or c["my_delta_ppw"] < hi)]
        rows.append({"lo": lo, "hi": hi, "n": len(inb), "hit": _rate([float(c["hit"]) for c in inb]),
                     "pred_mean": _mean([c["my_delta_ppw"] for c in inb]), "realized_mean": _mean([c["realized_lineup_ppw"] for c in inb])})
    return {"n": len(sc), "unscored": len(cands) - len(sc), "hit": _rate([float(c["hit"]) for c in sc]),
            "pred_mean": _mean([c["my_delta_ppw"] for c in sc]), "realized_mean": _mean([c["realized_lineup_ppw"] for c in sc]),
            "realized_raw_mean": _mean([c["realized_ppw"] for c in sc]), "bins": rows}


def scan_hits(rep: dict, sims: int = SCAN_SIMS, weeks: list[int] | None = None) -> dict[str, Any]:
    """The scanner replay of one league: every regular-season week with a later replayed week (`weeks` narrows it),
    every team as `my_id`, `scan_week` then `score_packages`, into the tables (`scan_table`) over every package and
    over the top `TOP_PER_TEAM_WEEK` per team-week by the card's ranking, each split by `touches_zero`."""
    reg = rep["settings"].get("reg_season_weeks")
    played = [w["week"] for w in rep["weeks"] if reg is None or w["week"] <= reg]
    through = max(played) + 1 if played else 0
    scored = [w for w in played if w + 1 < through and (not weeks or w in weeks)]
    cands: list[dict] = []
    for w in scored:
        cands += scan_week(rep, w, through, sims)
    score_packages(rep, cands, through)
    top = [c for c in cands if c["rank"] <= TOP_PER_TEAM_WEEK]

    def split(cs: list[dict]) -> dict:
        return {"every": scan_table(cs), "clean": scan_table([c for c in cs if not c["touches_zero"]]),
                "touches_zero": scan_table([c for c in cs if c["touches_zero"]])}

    return {"league": rep.get("league"), "season": rep.get("season"), "weeks": scored, "through": through - 1 if scored else None,
            "team_weeks": len({(c["week"], c["team"]) for c in cands}), "candidates": len(cands), "sims": sims, "chart": CHART_OFF,
            "all": split(cands), "top3": split(top)}


# ---------- the claim rows: every free agent the ranking would have listed, graded (TODO D12 step 4) ----------
# Each replayed regular-season week w, each team as me: `waivers.rank_free_agents` over the week-w wire against the
# team's rest-of-season starters (the packet's `my_lineup`: the highest-points lineup of everyone's `ros()` view) and
# its week-w highest-points lineup (`week_lineup`), as the live packet calls it, with no trending (Sleeper keeps no
# archive) and no budget (the three leagues run priority, which the replay cannot price: `priority_cost` is off).
# A row makes two claims the weeks after can grade: `delta_over_starter`, the claimed body over the weakest starter
# he displaces at `slot` for the rest of the season, and `delta_week`, his edge over the weakest week-w starter at
# `week_slot` this week, which the card prints as START NOW at `START_NOW_PPW`.

# The START NOW bar `rank_free_agents` and the card (`report._waiver_items`) print at: a one-week edge under it is not
# a row the manager would have acted on this week.
START_NOW_PPW = 1.5
# The reliability bins over a claim's promised `delta_over_starter`: the rows under zero are bench adds (a body worth
# holding, not a starter), `CLAIM_WORTHY_PPW` (1) is the upgrade row's bar, the rest as `SCAN_BINS`.
CLAIM_BINS = ((None, 0.0), (0.0, 1.0), (1.0, 2.0), (2.0, 4.0), (4.0, None))
TRENDING_OFF = ("Sleeper keeps no archive of adds and ESPN none of the waiver order: the ranking ran with no trending signal and "
                "the priority a claim spends was not priced; the grade is what the claim bought, not whether the priority was worth it")


def _weakest(starters: list[PlayerProj], key: str) -> int | None:
    return min(starters, key=lambda s: getattr(s, key)).espn_id if starters else None


def _week_edge(p: PlayerProj, week_lineup: dict[str, list[PlayerProj]], slots: dict[str, int]) -> tuple[float, str, int | None]:
    """`rank_free_agents`'s one-week read of `p` again, with the body it displaces: (delta_week, week_slot, the weakest
    week starter's id, None when the seat he fills is empty and scores zero). Nothing is locked in a replay."""
    best: tuple[float, str, int | None] = (0.0, "", None)
    for ws, starters in week_lineup.items():
        if ws not in p.eligible:
            continue
        seats = slots.get(ws, len(starters))
        if len(starters) < seats:
            d, sid = p.ev, None
        else:
            weakest = min(starters, key=lambda s: s.ev)
            d, sid = p.ev - weakest.ev, weakest.espn_id
        if d > best[0]:
            best = (round(d, 2), ws, sid)
    return best


def _claim_row(p: PlayerProj, r: dict, my_lineup: dict[str, list[PlayerProj]], week_lineup: dict[str, list[PlayerProj]],
               slots: dict[str, int], week: int, team: int, rank: int | None, zeroed: bool = False) -> dict:
    """One claim row as the replay keeps it: what `rank_free_agents` said (`r`) plus the two bodies it displaces.
    `zeroed` is the universe's `total_zeroed` for the claimed body (on IR or Out on the pull day, D19)."""
    d_week, week_slot, week_sid = _week_edge(p, week_lineup, slots)
    starter_id = _weakest(my_lineup.get(r["slot"]) or [], "mu_ros") if r["slot"] else None
    starter_zero = any(s.espn_id == starter_id and s.p_zero >= 1.0 and not s.bye for ps in my_lineup.values() for s in ps)
    return {"week": week, "team": team, "rank": rank, "espn_id": p.espn_id, "name": p.name, "pos": p.pos,
            "delta_over_starter": r["delta_over_starter"], "slot": r["slot"], "starter_id": starter_id,
            "delta_week": r["delta_week"], "week_slot": r["week_slot"], "week_starter_id": week_sid if r["week_slot"] == week_slot else None,
            "streamer": r["streamer"], "score": r["score"], "mu_ros": p.mu_ros,
            "claim_worthy": (not r["streamer"]) and r["delta_over_starter"] >= CLAIM_WORTHY_PPW,
            "start_now": r["delta_week"] >= START_NOW_PPW,
            "touches_zero": (p.p_zero >= 1.0 and not p.bye) or starter_zero,
            # ESPN gave him no preseason total: `season_pg` had no prior to fade and his rest-of-season price is his
            # last game or two (D13)
            "no_prior": not p.sources.get("prior_pg"),
            # ESPN zeroed the total he had because he is on IR or Out on the pull day (D19): a known-hurt body, not the
            # D13 one, so the tables read him apart from `no_prior`
            "zeroed": zeroed}


def _zeroed(rep: dict, espn_id: int) -> bool:
    """The universe's `total_zeroed` for one body (False on a file pulled before the flag)."""
    return bool((rep["players"].get(espn_id) or {}).get("total_zeroed"))


def _team_lineups(mine: list[PlayerProj], slots: dict[str, int]) -> tuple[dict, list[PlayerProj], dict]:
    """(my_lineup, my_bench, week_lineup) as the packet hands them to `rank_free_agents`: the rest-of-season starters
    from everyone's `ros()` view, the bench without an IR occupant, and the week's highest-points lineup."""
    ros_lu = optimize([p.ros() for p in mine], slots, objective="ev")
    week_lu = optimize(mine, slots, objective="ev")
    return ros_lu.assignment, [p for p in ros_lu.bench if p.slot != "IR"], week_lu.assignment


def claim_week(rep: dict, week: int, through: int) -> list[dict]:
    """Every free agent `rank_free_agents` would have listed in week `week`, for every team with a roster that week,
    priced and not yet scored (`_claim_row`); `rank` is the ranking's order, the skill rows first as the card prints
    them. `through` as in `scan_week`. Nothing here reads an actual from week `week` on (`WeekInputs`)."""
    inp = WeekInputs(rep, week, through)
    out = []
    for tid, mine in inp.rosters.items():
        my_lineup, my_bench, week_lineup = _team_lineups(mine, inp.slots)
        rows = rank_free_agents(inp.pool, my_lineup, my_bench, inp.repl, inp.W, 0, {}, top=10**6, week_lineup=week_lineup, lineup_slots=inp.slots)
        by_id = {p.espn_id: p for p in inp.pool}
        for rank, r in enumerate(rows, 1):
            out.append(_claim_row(by_id[r["espn_id"]], r, my_lineup, week_lineup, inp.slots, week, tid, rank, _zeroed(rep, r["espn_id"])))
    return out


def adds_week(rep: dict, week: int, through: int) -> tuple[list[dict], int]:
    """The adds the managers actually made between week `week` and the next replayed week (a player on no week-w roster
    and on one in week w+1), each priced at week w for the team that added him exactly as a claim row is, so the
    card's rows and the managers' moves grade on one scale. Returns the rows and how many adds could not be priced
    (the player is not in the universe, or has no rest-of-season number: nothing to say about him)."""
    weeks = [w["week"] for w in rep["weeks"]]
    if week not in weeks or weeks.index(week) + 1 >= len(weeks):
        return [], 0
    nxt = rep["weeks"][weeks.index(week) + 1]
    inp = WeekInputs(rep, week, through)
    rostered = {p.espn_id for p in inp.everyone}
    by_id = {p.espn_id: p for p in inp.pool}
    out, unpriced = [], 0
    for tid, rows in _week_rosters(nxt).items():
        mine = inp.rosters.get(tid)
        if mine is None:
            continue
        added = [r for r in rows if r["espn_id"] not in rostered]
        if not added:
            continue
        my_lineup, _, week_lineup = _team_lineups(mine, inp.slots)
        for r in added:
            p = by_id.get(r["espn_id"])
            if p is None:
                unpriced += 1
                continue
            d_start, slot = own_starter_value(p, my_lineup)
            d_week, week_slot, _ = _week_edge(p, week_lineup, inp.slots)
            fake = {"delta_over_starter": d_start, "slot": slot, "delta_week": d_week, "week_slot": week_slot,
                    "streamer": p.pos in ("K", "D/ST"), "score": None}
            out.append(_claim_row(p, fake, my_lineup, week_lineup, inp.slots, week, tid, None, _zeroed(rep, p.espn_id)))
    return out, unpriced


def score_claims(rep: dict, rows: list[dict], through: int | None = None) -> list[dict]:
    """Each claim row (or manager's add) against what happened, two ways. `realized_over_starter`: over the weeks after
    its own, `through` exclusive (default: one past the last replayed week), the claimed player's actual minus the
    displaced starter's (`starter_id`, fixed at week w), averaged; a week either has no actual for is `missing`, not
    zero; `hit` is its sign against `delta_over_starter`. `realized_week`: the claimed player's week-w actual minus the
    displaced week starter's (zero for an empty seat), `hit_week` its sign against `delta_week`; both None for a row
    the card would not have printed as START NOW (`start_now`). `claimed_dark` and `starter_dark` say the claimed body,
    or the displaced starter, scored zero in every graded week (a fill-in whose starter came back, a body hurt the next
    week, a bye when one week is graded); `dark` is either, and the tables read with and without them so the rows where
    both stayed on the field read on their own (D13). The week-w actual is read here and nowhere else."""
    through = through or (max(w["week"] for w in rep["weeks"]) + 1 if rep["weeks"] else 0)
    _, actual = by_week(rep)
    for c in rows:
        mine, theirs = actual.get(c["espn_id"], {}), actual.get(c["starter_id"], {}) if c["starter_id"] is not None else None
        deltas, missing, mine_pts, theirs_pts = [], 0, [], []
        for t in range(c["week"] + 1, through):
            if theirs is None or t not in mine or t not in theirs:
                missing += 1
                continue
            deltas.append(mine[t] - theirs[t])
            mine_pts.append(mine[t])
            theirs_pts.append(theirs[t])
        realized = round(sum(deltas) / len(deltas), 2) if deltas else None
        claimed_dark = bool(deltas) and all(x == 0.0 for x in mine_pts)
        starter_dark = bool(deltas) and all(x == 0.0 for x in theirs_pts)
        c.update(weeks=len(deltas), missing=missing, realized_over_starter=realized,
                 hit=None if realized is None else (realized > 0) == (c["delta_over_starter"] > 0), realized_week=None, hit_week=None,
                 claimed_dark=claimed_dark, starter_dark=starter_dark, dark=claimed_dark or starter_dark)
        if c["start_now"] and c["week"] in mine:
            base = actual.get(c["week_starter_id"], {}).get(c["week"], 0.0) if c["week_starter_id"] is not None else 0.0
            c["realized_week"] = round(mine[c["week"]] - base, 2)
            c["hit_week"] = c["realized_week"] > 0
    return rows


def claim_table(rows: list[dict]) -> dict[str, Any]:
    """n, the distinct claimed players behind it (`bodies`: one wire player's next month swings every team's row on him
    at once, so n is rows, not outcomes), the hit rate, the promised mean against the realized mean, and the reliability
    rows by promised `delta_over_starter` (`CLAIM_BINS`), over the scored rows. `week` is the same read of the START NOW
    rows on their one-week promise (`delta_week` against `realized_week`)."""
    sc = [c for c in rows if c["realized_over_starter"] is not None]
    bins = []
    for lo, hi in CLAIM_BINS:
        inb = [c for c in sc if (lo is None or c["delta_over_starter"] >= lo) and (hi is None or c["delta_over_starter"] < hi)]
        bins.append({"lo": lo, "hi": hi, "n": len(inb), "hit": _rate([float(c["hit"]) for c in inb]),
                     "pred_mean": _mean([c["delta_over_starter"] for c in inb]), "realized_mean": _mean([c["realized_over_starter"] for c in inb])})
    wk = [c for c in rows if c["realized_week"] is not None]
    return {"n": len(sc), "bodies": len({c.get("espn_id") for c in sc} - {None}),
            "unscored": len(rows) - len(sc), "hit": _rate([float(c["hit"]) for c in sc]),
            "pred_mean": _mean([c["delta_over_starter"] for c in sc]), "realized_mean": _mean([c["realized_over_starter"] for c in sc]),
            "bins": bins,
            "week": {"n": len(wk), "hit": _rate([float(c["hit_week"]) for c in wk]),
                     "pred_mean": _mean([c["delta_week"] for c in wk]), "realized_mean": _mean([c["realized_week"] for c in wk])}}


def claim_hits(rep: dict, weeks: list[int] | None = None) -> dict[str, Any]:
    """The claim replay of one league: every regular-season week with a later replayed week (`weeks` narrows it),
    every team as me, `claim_week` then `score_claims`, into the tables (`claim_table`) over every row, the card's
    first claim per team-week (`top1`), the claim-worthy rows (`delta_over_starter` at or over `CLAIM_WORTHY_PPW`, the
    rows `priority_cost` prices live), each split by `touches_zero` and again by `dark` (`nobody_dark`: the claimed body
    and the displaced starter both scored in some graded week, the rows that grade the ranking; `went_dark`: one of
    them scored zero in every graded week); then by the claimed body's preseason total (`no_prior`: ESPN never gave him
    one, the D13 body; `zeroed`: ESPN zeroed the one he had because he is on IR or Out on the pull day, D19, a
    known-hurt body read apart) and the dark rows the same way (`dark_no_prior`, `dark_zeroed`); and the managers'
    actual adds (`adds`) scored the same way, the comparison that says whether the wire read or the ranking has the
    edge. `zeroed_known` is False on a file pulled before the flag: its `no_prior` rows then still carry the zeroed
    bodies, and `ff replay-pull` again is the fix."""
    reg = rep["settings"].get("reg_season_weeks")
    played = [w["week"] for w in rep["weeks"] if reg is None or w["week"] <= reg]
    through = max(played) + 1 if played else 0
    scored = [w for w in played if w + 1 < through and (not weeks or w in weeks)]
    rows: list[dict] = []
    adds: list[dict] = []
    unpriced = 0
    for w in scored:
        rows += claim_week(rep, w, through)
        a, u = adds_week(rep, w, through)
        adds += a
        unpriced += u
    score_claims(rep, rows, through)
    score_claims(rep, adds, through)

    def split(cs: list[dict]) -> dict:
        dark = [c for c in cs if c["dark"]]
        return {"every": claim_table(cs), "clean": claim_table([c for c in cs if not c["touches_zero"]]),
                "touches_zero": claim_table([c for c in cs if c["touches_zero"]]),
                "nobody_dark": claim_table([c for c in cs if not c["dark"]]), "went_dark": claim_table(dark),
                "no_prior": claim_table([c for c in cs if c["no_prior"] and not c["zeroed"]]),
                "zeroed": claim_table([c for c in cs if c["zeroed"]]),
                "dark_no_prior": claim_table([c for c in dark if c["no_prior"] and not c["zeroed"]]),
                "dark_zeroed": claim_table([c for c in dark if c["zeroed"]])}

    return {"league": rep.get("league"), "season": rep.get("season"), "weeks": scored, "through": through - 1 if scored else None,
            "team_weeks": len({(c["week"], c["team"]) for c in rows}), "rows": len(rows), "trending": TRENDING_OFF,
            "zeroed_known": any("total_zeroed" in u for u in rep["players"].values()),
            "all": split(rows), "top1": split([c for c in rows if c["rank"] == 1]), "claim_worthy": split([c for c in rows if c["claim_worthy"]]),
            "adds": {**claim_table(adds), "unpriced": unpriced}}


# ---------- the rest-of-season prior (D17) ----------
# The price `blend` puts on every body at week w (`mu_ros_active`, his healthy per-game level: the number behind every
# hold, trade, drop and claim row) against his points a game over the weeks after it, rostered and wire apart, under the
# prior `season_pg` fades today and the alternatives D17 named. The claim tables found the wire body *with* a preseason
# total under-priced by it (his total is a backup's and he is already producing); this scorer says what each
# alternative costs the rostered body, whom the claim tables never scored.

# A wire body is `near` a starter when he is within this of the weakest rest-of-season starter he could displace on
# some roster (`own_starter_value`): the rows the claim ranking prints, as D13 and D17 sampled them.
PRIOR_NEAR_PPW = 3.0
# The `faster` variant's fade, against `PRIOR_FADE_GAMES` (6)
PRIOR_FAST_FADE = 3
PRIOR_VARIANTS = ("stays", "faster", "larger", "week", "none")


def prior_prices(p: PlayerProj) -> dict[str, float]:
    """`mu_ros_active` again from the inputs `blend` keeps in `sources`, under each prior `season_pg` could fade.
    `stays`: what `blend` priced (the preseason total per game, else this week's matchup-neutral number, over
    `PRIOR_FADE_GAMES`), to the rounding of `sources`; `faster`: the same prior over `PRIOR_FAST_FADE` games; `larger`:
    the larger of the total and this week's number; `week`: this week's number whether or not he has a total; `none`:
    his own games alone. Each is then shrunk to this week's number as `per_game` does when he plays it."""
    s = p.sources
    games, week_pg, opp = int(s.get("games_played") or 0), float(s.get("mu_neutral") or 0.0), float(s.get("opp_mult") or 1.0)
    ytd = s.get("ytd_pg") * opp if s.get("ytd_pg") is not None else None
    total = s.get("prior_pg") if s.get("prior_src") == "season" else None
    week = week_pg if week_pg > 0 else None
    plays = p.p_zero < 0.5 and not p.bye
    cur = total if total is not None else week
    priors = {"stays": (cur, PRIOR_FADE_GAMES), "faster": (cur, PRIOR_FAST_FADE), "larger": (max(total or 0.0, week or 0.0) or None, PRIOR_FADE_GAMES),
              "week": (week if week is not None else total, PRIOR_FADE_GAMES), "none": (None, PRIOR_FADE_GAMES)}
    return {k: round(per_game(season_pg(ytd, games, pr, fade), week_pg, plays), 2) for k, (pr, fade) in priors.items()}


def prior_week(rep: dict, week: int, through: int) -> list[dict]:
    """Every body priced in week `week`, rostered (`WeekInputs.everyone`) and wire (`pool`), with his price under each
    prior (`prices`, from `prior_prices`), whether ESPN gave him a preseason total (`total`) and whether it zeroed the
    one he had on the pull day (`zeroed`, the universe's `total_zeroed`: a body on IR or Out today, the one leak from
    today the archive carries), and for a wire body whether he is `near` a starter (within `PRIOR_NEAR_PPW` of the
    weakest rest-of-season starter he could displace on any roster). Not yet scored. Nothing here reads an actual
    from week `week` on (`WeekInputs`)."""
    inp = WeekInputs(rep, week, through)
    lineups = [_team_lineups(mine, inp.slots)[0] for mine in inp.rosters.values()]

    def near(p: PlayerProj) -> bool:
        return any(slot and d >= -PRIOR_NEAR_PPW for d, slot in (own_starter_value(p, lu) for lu in lineups))

    out = []
    for kind, ps in (("rostered", inp.everyone), ("wire", inp.pool)):
        for p in ps:
            out.append({"week": week, "espn_id": p.espn_id, "name": p.name, "pos": p.pos, "kind": kind,
                        "near": kind == "wire" and near(p), "total": p.sources.get("prior_src") == "season",
                        "zeroed": bool((rep["players"].get(p.espn_id) or {}).get("total_zeroed")),
                        "bye_weeks": list(p.bye_weeks), "price": p.mu_ros_active, "prices": prior_prices(p)})
    return out


def score_prior(rep: dict, rows: list[dict], through: int | None = None) -> list[dict]:
    """Each row against his points a game over the weeks after its own, `through` exclusive (default: one past the
    last replayed week): every later week with an actual is a game, a zero on a game week included (as ESPN's
    `appliedAverage` counts it, and as a body who went dark scored), his bye weeks none; a week with no actual is
    `missing`, not a zero. `after_pg` is None with no graded week; `dark` says he scored zero in every one. The
    week-w actual is read nowhere."""
    through = through or (max(w["week"] for w in rep["weeks"]) + 1 if rep["weeks"] else 0)
    _, actual = by_week(rep)
    for r in rows:
        mine, byes = actual.get(r["espn_id"], {}), set(r["bye_weeks"])
        pts = [mine[t] for t in range(r["week"] + 1, through) if t in mine and t not in byes]
        r.update(weeks=len(pts), missing=sum(1 for t in range(r["week"] + 1, through) if t not in mine and t not in byes),
                 after_pg=round(sum(pts) / len(pts), 2) if pts else None, dark=bool(pts) and all(x == 0.0 for x in pts))
    return rows


def prior_table(rows: list[dict]) -> dict[str, Any]:
    """n, the distinct bodies behind it, and for each prior its bias (the price minus his points a game after, averaged:
    over zero is over-priced) and mean absolute error, over the scored rows."""
    sc = [r for r in rows if r["after_pg"] is not None]
    out: dict[str, Any] = {"n": len(sc), "bodies": len({r["espn_id"] for r in sc}), "unscored": len(rows) - len(sc)}
    for k in PRIOR_VARIANTS:
        out[k] = {"bias": _mean([r["prices"][k] - r["after_pg"] for r in sc]), "mae": _mean([abs(r["prices"][k] - r["after_pg"]) for r in sc])}
    return out


def prior_hits(rep: dict, weeks: list[int] | None = None) -> dict[str, Any]:
    """The prior replay of one league: every regular-season week with a later replayed week (`weeks` narrows it),
    `prior_week` then `score_prior`, into tables (`prior_table`) for the rostered bodies, the wire, and the wire bodies
    near a starter, each split by whether ESPN gave him a preseason total (`total`, the D17 body; `no_total`, the D13
    body; `zeroed`, the body whose total ESPN zeroed on the pull day because he is on IR or Out today, D19: priced as
    the D13 body but a known-hurt one, so he is read apart) and again to the rows where he scored in some graded week
    (`on_field`). `zeroed_known` is False on a file pulled before the flag existed: its `no_total` rows then still
    carry the zeroed bodies, and `ff replay-pull` again is the fix."""
    reg = rep["settings"].get("reg_season_weeks")
    played = [w["week"] for w in rep["weeks"] if reg is None or w["week"] <= reg]
    through = max(played) + 1 if played else 0
    scored = [w for w in played if w + 1 < through and (not weeks or w in weeks)]
    rows: list[dict] = []
    for w in scored:
        rows += prior_week(rep, w, through)
    score_prior(rep, rows, through)

    def split(rs: list[dict]) -> dict:
        return {prior: {"every": prior_table(sub), "on_field": prior_table([r for r in sub if not r["dark"]])}
                for prior, sub in (("total", [r for r in rs if r["total"]]), ("no_total", [r for r in rs if not r["total"] and not r["zeroed"]]),
                                   ("zeroed", [r for r in rs if r["zeroed"]]))}

    return {"league": rep.get("league"), "season": rep.get("season"), "weeks": scored, "through": through - 1 if scored else None,
            "rows": len(rows), "variants": PRIOR_VARIANTS, "fades": {"stays": PRIOR_FADE_GAMES, "faster": PRIOR_FAST_FADE},
            "zeroed_known": any("total_zeroed" in u for u in rep["players"].values()),
            "rostered": split([r for r in rows if r["kind"] == "rostered"]), "wire": split([r for r in rows if r["kind"] == "wire"]),
            "near": split([r for r in rows if r["near"]])}


# ---------- the blend question (D10 step 5) ----------
# The fitted weekly number is the historical model on its own: his level so far (`season_pg` over his league-scoring
# points a game through last week, moved by `opportunity_mult` and its trend, ESPN's preseason total per game as the
# fading prior), times this week's implied total (`vegas_mult`) and opponent (`opponent_mult`). ESPN's weekly number
# never enters it, so its error and ESPN's are two reads of the same player-week, and the inverse-error weight between
# them says what the fitted number is worth as a source of `blend` (`docs/plans/fitted-projection.md`, step 5).

FIT_POSITIONS = ("QB", "RB", "WR", "TE")
# The replay's sources: ESPN's number, the same with the implied total on it, with the opponent on that too (`blend`'s
# arithmetic on ESPN alone: the card's number for a player Sleeper does not reach), and the fitted number.
FIT_SOURCES = ("espn", "espn_vegas", "espn_matchup", "fitted")
# A row is scored when ESPN projected him for at least this: the universe holds every body ESPN lists, and a 0.3
# projection on a third-string back is a row neither source is asked about by the card.
FIT_MIN_PROJ = 3.0


class FitInputs:
    """What the fitted number reads beside the replay, each through the week before the one priced: `usage` week ->
    gsis_id -> `usage.signals` over weeks 1..week-1 (empty for week 1); `defense` week -> (nflverse team, pos) ->
    `usage.opponent_factor_index` through week-1; `games` (week, nflverse team) -> {opp, implied} off nflverse's
    closing lines; `gsis` espn_id -> gsis_id (the crosswalk)."""

    def __init__(self, usage: dict[int, dict[str, dict]], defense: dict[int, dict], games: dict[tuple[int, str], dict], gsis: dict[int, str]):
        self.usage, self.defense, self.games, self.gsis = usage, defense, games, gsis


def week_games(sched) -> dict[tuple[int, str], dict]:
    """(week, team) -> {opp, implied} for every regular-season game in an nflverse `schedules` frame; `implied` is None
    without a closing line (`opfit.implied_lines`'s arithmetic: the home side's total is `total / 2 + spread / 2`)."""
    out: dict[tuple[int, str], dict] = {}
    for g in sched.iter_rows(named=True):
        if g.get("game_type") != "REG":
            continue
        tot, spr = g.get("total_line"), g.get("spread_line")
        has = tot is not None and spr is not None
        wk, home, away = int(g["week"]), g["home_team"], g["away_team"]
        out[(wk, home)] = {"opp": away, "implied": tot / 2 + spr / 2 if has else None}
        out[(wk, away)] = {"opp": home, "implied": tot / 2 - spr / 2 if has else None}
    return out


def fit_inputs(season: int, weeks: list[int], espn_ids: set[int]) -> FitInputs:
    """`FitInputs` off nflverse (the network; no cookies) and the crosswalk."""
    from .ids import Crosswalk
    from .model import usage as usage_mod
    from .sources import nflverse
    usage = {w: (usage_mod.signals(usage_mod.season_summary(season, w - 1)) if w > 1 else {}) for w in weeks}
    defense = {w: usage_mod.opponent_factor_index(season, w - 1) for w in weeks}
    xw = Crosswalk()
    gsis = {pid: g for pid in espn_ids if (g := (xw.by_espn.get(str(pid)) or {}).get("gsis_id"))}
    return FitInputs(usage, defense, week_games(nflverse.schedules(season)), gsis)


def fitted_week(u: dict, week: int, inp: FitInputs) -> dict | None:
    """The fitted weekly number for universe row `u` in week `week` and the multipliers behind it, or None when he has
    neither a game so far nor a preseason total (no level). Reads his actuals over weeks 1..week-1 only."""
    pos = u["pos"]
    pts, games = season_to_date(u, week)
    ytd = pts / games if games else None
    usage = inp.usage.get(week, {}).get(inp.gsis.get(u["espn_id"], ""))
    opp_mult = opportunity_mult(pos, usage) if ytd is not None else 1.0
    prior = (u.get("proj_season") or 0.0) / (u.get("proj_games_left") or NFL_GAMES) or None
    level = season_pg(ytd * opp_mult if ytd is not None else None, games, prior)
    if level is None:
        return None
    team = nfl_team(u.get("team"))
    g = inp.games.get((week, team)) or {}
    v = vegas_mult(pos, g.get("implied"))
    d = opponent_mult(pos, inp.defense.get(week, {}).get((g.get("opp"), pos))) if g.get("opp") else 1.0
    return {"fitted": level * v * d, "level": level, "vegas_mult": v, "def_mult": d, "opp_mult": opp_mult}


def fit_rows(rep: dict, inp: FitInputs) -> list[dict]:
    """Every player-week of one replay the scorer grades: a position in FIT_POSITIONS, a week with ESPN's number of at
    least FIT_MIN_PROJ and an actual, not his bye; `rostered` when he was on a roster that week. Each row carries every
    FIT_SOURCES number and the actual."""
    played = [w["week"] for w in rep["weeks"]]
    rostered = {wk["week"]: {r["espn_id"] for m in wk["matchups"] for r in m["home_roster"] + m["away_roster"]} for wk in rep["weeks"]}
    out = []
    for pid, u in rep["players"].items():
        if u["pos"] not in FIT_POSITIONS:
            continue
        byes = set(u.get("bye_weeks") or [])
        for w in played:
            v = u["weeks"].get(w) or {}
            if w in byes or "actual" not in v or "proj" not in v or float(v["proj"]) < FIT_MIN_PROJ:
                continue
            f = fitted_week(u, w, inp)
            if f is None:
                continue
            espn_pts = float(v["proj"])
            out.append({"league": rep.get("league"), "week": w, "espn_id": pid, "pos": u["pos"], "rostered": pid in rostered.get(w, set()),
                        "espn": espn_pts, "espn_vegas": espn_pts * f["vegas_mult"], "espn_matchup": espn_pts * f["vegas_mult"] * f["def_mult"],
                        "fitted": f["fitted"], "actual": float(v["actual"])})
    return out


def inverse_error_weights(rows: list[dict], sources: tuple[str, ...]) -> dict[str, float] | None:
    """Each source's weight in the mix, proportional to one over its mean squared error over `rows`; None with no row."""
    if not rows:
        return None
    inv = {s: 1.0 / max(sum((r[s] - r["actual"]) ** 2 for r in rows) / len(rows), 1e-9) for s in sources}
    tot = sum(inv.values())
    return {s: x / tot for s, x in inv.items()}


def mix_oos(rows: list[dict], sources: tuple[str, ...]) -> tuple[float | None, float | None]:
    """(mean absolute error, bias) of the inverse-error mix scored leave-one-week-out: each week's rows mixed at the
    weights fitted on the other weeks. None with fewer than two weeks."""
    weeks = sorted({r["week"] for r in rows})
    if len(weeks) < 2:
        return None, None
    errs = []
    for w in weeks:
        wt = inverse_error_weights([r for r in rows if r["week"] != w], sources)
        errs += [sum(wt[s] * r[s] for s in sources) - r["actual"] for r in rows if r["week"] == w]
    return _mean([abs(e) for e in errs]), _mean(errs)


def fit_table(rows: list[dict], sources: tuple[str, ...], mix: tuple[str, ...], min_n: int) -> list[dict]:
    """One row per position: n, each source's mean absolute error and bias (forecast minus actual), the inverse-error
    weights of `mix` over every row, and the mix scored out of sample (`mix_oos`). `counts` is False under `min_n`:
    the weights print but nothing is adopted (D2's rule, `projlog.FIT_MIN_N`)."""
    out = []
    for pos in FIT_POSITIONS:
        rs = [r for r in rows if r["pos"] == pos]
        row: dict[str, Any] = {"pos": pos, "n": len(rs), "counts": len(rs) >= min_n, "min_n": min_n}
        for s in sources:
            row[s] = {"mae": _mean([abs(r[s] - r["actual"]) for r in rs]), "bias": _mean([r[s] - r["actual"] for r in rs])}
        row["weights"] = inverse_error_weights(rs, mix)
        row["mix"] = dict(zip(("mae", "bias"), mix_oos(rs, mix)))
        out.append(row)
    return out


def projlog_sources(season: int, through_week: int) -> dict[tuple[str, int, int], dict[str, float]]:
    """(league, espn_id, week) -> {espn_pts, sleeper_pts, blend}: the morning forecast the projlog scored for that
    player-week (`projlog.scored_rows`, his last one before kickoff)."""
    from . import projlog
    out: dict[tuple[str, int, int], dict[str, float]] = {}
    for r in projlog.scored_rows(projlog._logs(season), through_week):
        out.setdefault((r["league"], int(r["espn_id"]), r["week"]), {})[r["source"]] = r["mu"]
    return out


def fit_hits(reps: list[dict], inp_by_season: dict[int, FitInputs], logged: dict | None = None, min_n: int | None = None) -> dict[str, Any]:
    """The blend question over every replay, pooled: `replay` (every graded player-week, FIT_SOURCES, ESPN and the
    fitted number mixed), `both` (the rows where the fitted number is at FIT_MIN_PROJ too: selecting on ESPN's number
    alone leans the sample toward ESPN, since a body it rates high and the fitted number does not is kept and the
    reverse is not), `rostered` (the rostered rows) and `projlog` (the rows the projlog also scored,
    with Sleeper and the live blend beside them; the mix is ESPN, Sleeper and the fitted number, `blend`'s two stat
    sources and the candidate third). `logged` is `projlog_sources`' map; None skips that table. A projlog row written
    before 2026-10-08 has no `league` and so no league's scoring to match: it does not join."""
    from .projlog import FIT_MIN_N
    n_min = FIT_MIN_N if min_n is None else min_n
    rows = [r for rep in reps for r in fit_rows(rep, inp_by_season[rep["season"]])]
    out: dict[str, Any] = {"seasons": sorted({rep["season"] for rep in reps}), "leagues": [rep.get("league") for rep in reps],
                           "weeks": sorted({r["week"] for r in rows}), "min_proj": FIT_MIN_PROJ,
                           "replay": fit_table(rows, FIT_SOURCES, ("espn", "fitted"), n_min),
                           "both": fit_table([r for r in rows if r["fitted"] >= FIT_MIN_PROJ], FIT_SOURCES, ("espn", "fitted"), n_min),
                           "rostered": fit_table([r for r in rows if r["rostered"]], FIT_SOURCES, ("espn", "fitted"), n_min)}
    if logged is not None:
        both = []
        for r in rows:
            lg = logged.get((r["league"], r["espn_id"], r["week"])) or {}
            if lg.get("sleeper_pts") is not None and lg.get("blend") is not None:
                both.append({**r, "sleeper": lg["sleeper_pts"], "blend": lg["blend"]})
        out["projlog"] = fit_table(both, ("espn", "sleeper", "blend", "fitted"), ("espn", "sleeper", "fitted"), n_min)
    return out
