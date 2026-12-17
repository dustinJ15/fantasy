"""Build the versioned DecisionPacket: shared NFL context + one analysis block per league."""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import UTC, date, datetime

from .cache import HOUR, cached_json
from .config import PACKET_DIR, LeagueRef, env, leagues
from .ids import Crosswalk
from .model import deadlines
from .model import usage as usage_mod
from .model.clock import apply_clock, kickoff_day, week_state
from .model.injuries import decide as decide_injuries
from .model.injuries import fill_spot
from .model.lineup import Lineup, as_set, compare, is_complete, optimize
from .model.projections import PlayerProj, blend
from .model.season import TITLE_RUN_MULT, SeasonCtx, after_this_week, week_weight
from .model.sim import simulate
from .model.trades import apply_title_delta, counter_from_scan, drop_already_offered, evaluate, lineup_strength, needs, scan
from .model.vbd import own_starter_value, replacement_levels
from .model.waivers import handcuffs, rank_free_agents
from .rulings import drop_recently_skipped, history, ir_memory, load_ir_moves, load_outcomes, load_pushes, load_skips, mark_pushed, note_ir_roster, record_outcomes, save_ir_moves
from .sources import espn, fantasycalc, sleeper, vegas, weather

PACKET_VERSION = 6
AMBIGUOUS = {"QUESTIONABLE", "DOUBTFUL", "PROBABLE", "DAY_TO_DAY"}
# ESPN and Sleeper spell one team differently; Sleeper's DEF projections are keyed by its own abbreviation.
SLEEPER_TEAM = {"WSH": "WAS"}
# Saturday, Sunday, Monday: the rival's lineup is the one he set, not the optimizer's guess (ESPN rolls the week Tuesday).
LINEUP_SET_DAYS = {5, 6, 0}


def league_snapshot(ref: LeagueRef, force: bool = False) -> dict:
    def fetch():
        lg = espn.connect(ref)
        week = lg.current_week
        return espn.snapshot(ref, lg, week)
    return cached_json(f"espn_{ref.name}", HOUR / 4, fetch, force)


def _projs(snap: dict, xw: Crosswalk, fp_index: dict, inj: dict, weeks_remaining: int, overrides: dict | None,
           sl_proj: dict | None = None, lines: dict | None = None, week: int | None = None,
           weekday: int | None = None, wx: dict | None = None,
           usage_sig: dict | None = None, defense: dict | None = None) -> tuple[list[PlayerProj], list[PlayerProj]]:
    """`wx` is team -> kickoff forecast (`weather.by_team`); None or a missing team reads as calm. `usage_sig` is
    gsis_id -> season-to-date opportunity (`usage.signals`); None or an unmatched player leaves his level alone.
    `defense` is (nflverse team, pos) -> this season's points-allowed factor through last week
    (`usage.opponent_factor_index`); his opponent comes from `lines` (ESPN's abbreviation, `usage.nfl_team` maps it),
    so no line or no factor leaves this week's number alone."""
    ppr = snap["settings"].get("ppr", 1.0)
    key = "pts_ppr" if ppr >= 0.75 else ("pts_half_ppr" if ppr > 0 else "pts_std")
    sl_proj, lines, wx, usage_sig, defense = sl_proj or {}, lines or {}, wx or {}, usage_sig or {}, defense or {}

    def mk(rows):
        out = []
        for r in rows:
            fp = xw.fp_row(fp_index, r["espn_id"], r["name"], r["pos"])
            if r["pos"] == "D/ST":
                sp = sl_proj.get(f"DEF:{SLEEPER_TEAM.get(r['team'], r['team'])}")
            else:
                sid = xw.sleeper_id(r["espn_id"], r["name"], r["pos"])
                sp = sl_proj.get(sid) if sid else None
            spts = float(sp[key]) if sp and sp.get(key) is not None else None
            ln = lines.get(r["team"]) or {}
            gsis = (xw.lookup(r["espn_id"], r["name"], r["pos"]) or {}).get("gsis_id") if usage_sig else None
            opp = defense.get((usage_mod.nfl_team(ln.get("opp")), r["pos"])) if ln.get("opp") else None
            out.append(blend(r, fp, inj.get(str(r["espn_id"])), weeks_remaining, overrides,
                             sleeper_pts=spts, implied_total=ln.get("implied"), week=week, weekday=weekday,
                             weather=wx.get(r["team"]), usage=usage_sig.get(gsis) if gsis else None, opponent=opp))
        return out
    return mk(snap["roster"]), mk(snap["free_agents"])


def injured_entry(p: dict, league: str) -> dict:
    """One row of `shared.injured`, the research list for return timelines: Claude's `weeks_out` override lands here."""
    src = p["sources"]
    return {"name": p["name"], "pos": p["pos"], "team": p["team"], "league": league, "espn_id": p["espn_id"],
            "espn_status": src.get("espn_status"), "sleeper_status": src.get("sleeper_status"),
            "sleeper_roster_status": src.get("sleeper_roster_status"), "body_part": src.get("body_part"), "notes": src.get("sleeper_notes"),
            "weeks_out": p["weeks_out"], "weeks_out_source": src.get("weeks_out_source"), "return_week": p.get("return_week"),
            "mu_ros_active": p.get("mu_ros_active"),
            "slot": p.get("slot"), "override_note": src.get("override_note")}


def _ms_iso(ms) -> str | None:
    return datetime.fromtimestamp(ms / 1000).isoformat(timespec="minutes") if ms else None


def _hours_left(ms, now=None) -> float | None:
    if not ms:
        return None
    if now is None or now.tzinfo is None:
        now = datetime.now(UTC)
    return round((datetime.fromtimestamp(ms / 1000, tz=UTC) - now).total_seconds() / 3600, 1)


def apply_accepted_trades(by_team: dict, pending: list[dict], my_id: int | None) -> list[dict]:
    """A trade both sides have accepted is a done deal waiting on ESPN's processing clock (the league's review
    period, a day or so): the players sit on their old rosters until then but play for their new ones on Sunday.
    Oct 13: the Hubbard trade was accepted Tuesday morning and processed Wednesday 8:05 AM; until this, the card
    named a player in it as the drop for a claim (ESPN refuses: he is in a pending trade) and moved another into
    Sunday's lineup. Move them now, in place, so the lineup, the injury rule, the wire and the scan see each roster
    as it will be; each moved player lands on the bench with `pending_trade` "in" (joins my roster) or "out". Today's
    open spots are still counted on today's bodies (`analyze_league`): ESPN keeps the roster full until it processes.
    Returns one {id, in, out, process_ts} per trade applied (names)."""
    if my_id is None:
        return []
    by_id = {p.espn_id: p for ps in by_team.values() for p in ps}
    moves = []
    for tx in pending:
        if not tx.get("accepted"):
            continue
        rid = tx.get("rival_team_id")
        ins, outs = [], []
        for pid in tx.get("get") or []:
            p = by_id.get(pid)
            if p is None or p.fantasy_team_id == my_id:
                continue
            by_team[p.fantasy_team_id].remove(p)
            p.fantasy_team_id, p.slot, p.pending_trade = my_id, "BE", "in"
            by_team[my_id].append(p); ins.append(p.name)
        for pid in tx.get("give") or []:
            p = by_id.get(pid)
            if p is None or p.fantasy_team_id != my_id or rid is None:
                continue
            by_team[my_id].remove(p)
            p.fantasy_team_id, p.slot, p.pending_trade = rid, "BE", "out"
            by_team[rid].append(p); outs.append(p.name)
        if ins or outs:
            moves.append({"id": tx.get("id"), "in": ins, "out": outs, "process_ts": tx.get("process_ts")})
    return moves


def _price_open_offer(my_id: int, rid: int, give: list[PlayerProj], get: list[PlayerProj], by_team: dict, slots: dict,
                      repl: dict, values: dict, limits: dict, ctx, playoff_pct: dict, reg_season_weeks: int,
                      cands: list[dict]) -> dict:
    """`my_delta_ppw` and `p_accept` for an offer of mine still open: the scan's own numbers when it priced the same
    package this morning (`cands`, before `drop_already_offered` removed it), else the lineup delta from `evaluate`
    with `p_accept` None (the ledger then uses the acceptance prior). A failure to price is a note, never a dead
    briefing: {price_error}."""
    gives, gets = {p.name for p in give}, {p.name for p in get}
    match = next((c for c in cands if set(c.get("give") or []) == gives and set(c.get("get") or []) == gets), None)
    if match is not None:
        return {"my_delta_ppw": match.get("my_delta_ppw"), "p_accept": match.get("p_accept")}
    try:
        ev = evaluate(my_id, rid, give, get, by_team, slots, repl, values, limits=limits, ctx=ctx, playoff_pct=playoff_pct,
                      reg_season_weeks=reg_season_weeks, _counter_search=False)
    except Exception as e:  # noqa: BLE001 - a side number on the Sent row; the card must still render
        return {"my_delta_ppw": None, "p_accept": None, "price_error": f"{type(e).__name__}: {e}"}
    return {"my_delta_ppw": ev.get("my_delta_ppw"), "p_accept": None}


def pending_claims(raw: list[dict], waivers: list[dict], fas: list[PlayerProj], mine: list[PlayerProj],
                   my_lineup: dict[str, list[PlayerProj]]) -> list[dict]:
    """The claims I already have in (`espn.pending_claims`), with names: each one's add becomes (or marks) a row in
    `waivers` with `claimed` = {id, bid, drop, drop_id, status} and ESPN's own `processDate` as its landing clock, so
    every builder that reads the wire sees the claim; the list returned rides the league block as `pending_claims`
    for the ledger (the drop is spent, the add held, before any row prints) and `report.card_lint`. A claimed body the
    ranker left off the table gets a plain row (his value over my starters, no this-week number) so the card can
    still print him; one not in the pool at all keeps the name ESPN gave the snapshot (B20: the 2026-10-20 card
    proposed the claims Dustin had placed that morning and spent the drops they spend)."""
    fa_by_id = {p.espn_id: p for p in fas}
    mine_by_id = {p.espn_id: p for p in mine}
    out = []
    for c in raw or []:
        add, drop = fa_by_id.get(c.get("add_id")), mine_by_id.get(c.get("drop_id"))
        lands = datetime.fromtimestamp(c["process_ts"] / 1000, UTC) if c.get("process_ts") else None
        w = next((w for w in waivers if w.get("espn_id") == c.get("add_id")), None)
        if w is None:
            name = add.name if add else c.get("add_name") or f"ESPN #{c.get('add_id')}"
            pos = add.pos if add else c.get("add_pos") or "?"
            d_start, slot = own_starter_value(add, my_lineup) if add else (0.0, "")
            w = {"espn_id": c.get("add_id"), "name": name, "pos": pos, "team": add.team if add else c.get("add_team"),
                 "mu_week": round(add.mu, 2) if add else None, "mu_ros": round(add.mu_ros, 2) if add else None,
                 "delta_over_starter": d_start, "slot": slot, "delta_week": 0.0, "week_slot": "", "vorp": 0.0, "bid": c.get("bid") or 0,
                 "score": 0.0, "streamer": pos in ("K", "D/ST"), "why": [], "percent_owned": None, "on_waivers": True}
            waivers.append(w)
        w["on_waivers"] = True   # a claim lands on waiver day whatever his waiver status reads now
        w["lands"], w["lands_ts"] = deadlines.word(lands), deadlines.ms(lands)
        w["claimed"] = {"id": c.get("id"), "bid": c.get("bid") or 0, "drop": drop.name if drop else None,
                        "drop_id": c.get("drop_id"), "status": c.get("status")}
        out.append({"id": c.get("id"), "add": w["name"], "add_id": c.get("add_id"), "add_pos": w["pos"],
                    "drop": drop.name if drop else None, "drop_id": c.get("drop_id"), "bid": c.get("bid") or 0,
                    "lands": w["lands"], "lands_ts": w["lands_ts"], "status": c.get("status")})
    return out


def analyze_league(snap: dict, xw: Crosswalk, fp_index: dict, inj: dict, trending: dict, usage_sig: dict,
                   overrides: dict | None = None, sims: int = 3000, sl_proj: dict | None = None, lines: dict | None = None,
                   now=None, skips: dict | None = None, pushes: dict | None = None, offer_history: dict | None = None,
                   ir_moves: dict | None = None, wx: dict | None = None, defense: dict | None = None) -> dict:
    """`ir_moves` is the IR-slot memory (`rulings.load_ir_moves`), updated in place with this roster; the real build
    passes it and saves it afterwards, tests and the demo leave it out. `wx` is team -> kickoff forecast
    (`weather.by_team`) for the wind discount; left out, every game is calm. `defense` is the opponent factor table
    (`usage.opponent_factor_index`, through last week); left out, every matchup is average."""
    s = snap["settings"]
    week = snap["week"]
    slots = s["lineup_slots"]
    total_weeks = len(s["matchup_periods"])
    weeks_remaining = max(total_weeks - week + 1, 1)
    my_id = snap["my_team_id"]
    # `now` is only ever passed by the real build (and by tests that want a specific day); without it the
    # projections use the Friday sit-risk numbers, so fixtures and the demo do not change with the calendar.
    now_dt = now if (now is not None and getattr(now, "tzinfo", None) is not None) else datetime.now(UTC)
    rostered, fas = _projs(snap, xw, fp_index, inj, weeks_remaining, overrides, sl_proj, lines, week=week,
                           weekday=now_dt.weekday() if now is not None else None, wx=wx, usage_sig=usage_sig,
                           defense=defense)
    apply_clock(rostered, snap["roster"], lines or {}, now)
    apply_clock(fas, snap["free_agents"], lines or {}, now, free_agents=True)
    pool = rostered + fas
    repl = replacement_levels(pool, slots, s["team_count"])
    by_team: dict[int, list[PlayerProj]] = defaultdict(list)
    for p in rostered:
        by_team[p.fantasy_team_id].append(p)
    # an accepted trade ESPN has not processed yet: the rosters as they will be on Sunday
    pending_moves = apply_accepted_trades(by_team, snap.get("pending_trades") or [], my_id)
    teams = {t["team_id"]: t for t in snap["teams"]}

    # matchup + opponent
    opp_id = None
    for m in snap["matchups"]:
        if my_id in (m["home"], m["away"]):
            opp_id = m["away"] if m["home"] == my_id else m["home"]
    bracket = winners_bracket(snap["matchups"])
    status = playoff_status(bracket, my_id)
    if status == "bye":   # nothing I start this week counts: my roster and the wire are worth what they give from next week
        for p in by_team.get(my_id, []) + fas:
            nxt = after_this_week(p, weeks_remaining)
            p.mu_ros, p.avail_ros = nxt.mu_ros, nxt.avail_ros
    # With a bracket this round runs on the lineups in it (`this_week` below), so the season strength is the rounds after.
    def season_strength(ps: list[PlayerProj]) -> tuple[float, float]:
        return lineup_strength([after_this_week(p, weeks_remaining) for p in ps] if bracket else ps, slots)

    strength = {tid: season_strength(ps) for tid, ps in by_team.items()}
    opp_mu, opp_var = strength.get(opp_id, (None, None))
    opp_lineup = None

    def week_lineup(tid: int) -> tuple[Lineup, str]:
        # His lineup is set and visible in each player's `slot` from Saturday on; earlier in the week it is last
        # week's carried over (every slot filled, nobody has touched it), so the optimizer is the better guess and
        # the card never calls a Tuesday lineup "set" (B17). Fixtures and the demo pass no `now`: a complete lineup
        # reads as set there, so nothing changes with the calendar.
        shown = as_set(by_team[tid], slots)
        set_day = now_dt.weekday() in LINEUP_SET_DAYS if now is not None else is_complete(shown, slots)
        return (shown, "set") if set_day else (optimize(by_team[tid], slots, objective="ev"), "projected")

    if opp_id:
        opp_week, opp_lineup = week_lineup(opp_id)
        opp_mu, opp_var = opp_week.mu, opp_week.var

    mine = by_team.get(my_id, [])
    # This week's lineup is the one Dustin clicks: a healthy starter the exact search benches for under
    # `MIN_SWAP_GAIN` keeps his seat (`hold`, B18). Everything priced for the season below runs the exact search.
    ev_lu = optimize(mine, slots, objective="ev", hold=True)
    win_lu = optimize(mine, slots, opp_mu=opp_mu, opp_var=opp_var, hold=True) if opp_mu is not None else ev_lu
    current = {p.slot: [] for p in mine}
    for p in mine:
        current.setdefault(p.slot, []).append(p)
    current_starters = [p for p in mine if p.slot not in espn.NON_STARTER]
    cur_mu = sum(p.ev for p in current_starters)
    wstate = week_state(mine, by_team.get(opp_id, []), espn.NON_STARTER)
    for m in snap["matchups"]:
        if my_id in (m["home"], m["away"]) and (m.get("home_score") or m.get("away_score")):
            wstate["espn_my_score"] = m["home_score"] if m["home"] == my_id else m["away_score"]
            wstate["espn_opp_score"] = m["away_score"] if m["home"] == my_id else m["home_score"]

    # season sim
    ids = list(by_team.keys())
    records = {t: (teams[t]["wins"], teams[t]["losses"], teams[t]["points_for"]) for t in ids}
    remaining = []
    for w in range(week, s["reg_season_weeks"] + 1):
        pairs, seen = [], set()
        for t in ids:
            sched = teams[t]["schedule"]
            if w - 1 < len(sched):
                o = sched[w - 1]
                key = tuple(sorted((t, o))) if o else None
                if key and key not in seen:
                    seen.add(key); pairs.append((t, o))
        remaining.append(pairs)
    n_rounds = max(len(s["playoff_weeks"]), 1)
    # this round of the bracket is the lineups in it: his designations, his empty seats, the points already banked
    this_week = None
    if bracket:
        this_week = {t: win_lu if t == my_id else week_lineup(t)[0] for g in bracket if g[1] is not None for t in g if t in by_team}
        this_week = {t: (lu.mu, lu.var) for t, lu in this_week.items()}
    odds = simulate(ids, records, strength, remaining, s["playoff_team_count"], n_rounds, n=sims, bracket=bracket, this_week=this_week)
    # my odds of playing each playoff week left, once there is a bracket (None before: the weights use `playoff_pct`)
    my_play = (odds.get(my_id) or {}).get("play_pct")
    play_pct = {week + i: v for i, v in enumerate(my_play[:weeks_remaining])} if my_play and status != "out" else None

    def title_deltas(st2: dict, rid: int) -> tuple[float, float]:
        """Title-odds change for me and the rival if the rosters were as `st2` prices them.

        Common random numbers: the re-sim uses the baseline's seed and draw count, so the two runs see the same
        scores and a null trade reads exactly 0.0; the delta is the trade, not seed noise (a 1500-draw re-sim on a
        different seed used to read up to +-1.5 title points with no trade at all)."""
        o2 = simulate(ids, records, st2, remaining, s["playoff_team_count"], n_rounds, n=sims, bracket=bracket, this_week=this_week)
        return (round(float(o2[my_id]["title_pct"] - odds[my_id]["title_pct"]), 1),
                round(float(o2[rid]["title_pct"] - odds[rid]["title_pct"]), 1))

    # waivers
    my_lineup_ros = optimize([p.ros() for p in mine], slots, objective="ev")
    my_lineup = my_lineup_ros.assignment
    # Dropping an IR occupant frees an IR slot, not a bench spot, so he is not the bench a pickup competes with.
    my_bench = [p for p in my_lineup_ros.bench if p.slot != "IR"]
    if s["faab"]:
        budget = s["faab_budget"] - teams[my_id]["faab_spent"] if my_id in teams else 0
        rival_max = max((s["faab_budget"] - t["faab_spent"] for tid, t in teams.items() if tid != my_id), default=None)
    else:
        budget, rival_max = 0, None
    waivers = rank_free_agents(fas, my_lineup, my_bench, repl, weeks_remaining, budget, trending, rival_max,
                               week_lineup=win_lu.assignment, lineup_slots=slots)
    for w in waivers:
        w["kickoff_day"] = kickoff_day((lines or {}).get(w["team"]))  # a Thursday pickup has to be in before Thursday
    # the league's clocks: when a claim placed now lands, when an offer accepted now executes, when the trade processes
    dl = deadlines.build(now_dt, s, lines or {}, snap.get("waiver_run_ts"), pending_moves)
    drops_ts = snap.get("recent_drops") or {}
    for w in waivers:
        if not w.get("on_waivers"):
            continue
        lands = deadlines.clears_at(drops_ts.get(str(w.get("espn_id"))), s.get("waiver_hours"), s.get("waiver_process_days"), now_dt)
        if lands is None and dl.get("waiver_run_ts"):
            lands = datetime.fromtimestamp(dl["waiver_run_ts"] / 1000, UTC)
        w["lands"], w["lands_ts"] = deadlines.word(lands), deadlines.ms(lands)
    # the claims I already have in: a marked (or added) waiver row each, and the pair for the ledger and the lint
    claims = pending_claims(snap.get("pending_claims") or [], waivers, fas, mine, my_lineup) if my_id else []
    my_rbs = [p for p in my_lineup.get("RB", [])]
    cuffs = handcuffs(my_rbs, pool)
    lineup_after = _lineup_after(mine, fas, waivers, win_lu, slots, opp_mu, opp_var)

    # trades
    values = fantasycalc.by_espn_id(num_teams=s["team_count"], ppr=s["ppr"])
    team_meta = {tid: {"name": t["name"], "wins": t["wins"], "losses": t["losses"],
                       "trades": t.get("trades"), "acquisitions": t.get("acquisitions")} for tid, t in teams.items()}
    # The season as the trade math sees it: each remaining week on its own, byes and return dates priced, the best
    # free agents as the bodies the wire supplies, playoff weeks weighted by each team's odds.
    season_ctx = SeasonCtx.build(week, weeks_remaining, s["reg_season_weeks"], None, fas=fas, playoff_weeks=s.get("playoff_weeks"))
    playoff_by_team = {tid: o["playoff_pct"] for tid, o in odds.items()}
    # What a playoff week weighs for me (`season.week_weight`: my odds times TITLE_RUN_MULT), for the card to print.
    my_ctx = season_ctx.with_odds(s["reg_season_weeks"], playoff_by_team.get(my_id))
    playoff_weight = {"weeks": sorted(my_ctx.playoff_weeks), "weight": my_ctx.playoff_weight,
                      "playoff_pct": playoff_by_team.get(my_id), "mult": TITLE_RUN_MULT}
    if play_pct:
        playoff_weight["by_week"] = {str(t): week_weight(t, my_ctx.playoff_weeks, None, play_pct) for t in play_pct}
    by_id = {p.espn_id: p for ps in by_team.values() for p in ps}
    # The trade deadline closes the scan: the offers Dustin could still send are none.
    deadline_ms = int(s.get("trade_deadline_ms") or 0)
    trades_closed = bool(deadline_ms) and now_dt.timestamp() * 1000 > deadline_ms
    limits = s.get("position_limits") or {}
    roster_max = sum(slots.values()) + int(s.get("bench_slots") or 0)
    trades_all = scan(my_id, by_team, slots, repl, team_meta, values, limits=limits,
                      roster_max=roster_max if s.get("bench_slots") else None, ctx=season_ctx, playoff_pct=playoff_by_team,
                      reg_season_weeks=s["reg_season_weeks"], history=offer_history) if (my_id and not trades_closed) else []
    trades = drop_already_offered(trades_all, snap.get("pending_trades"), by_id)
    trades = drop_recently_skipped(trades, skips or {}, snap["ref"]["name"], now_dt.date())
    trades = mark_pushed(trades, pushes or {}, snap["ref"]["name"], now_dt.date())
    # attach title-odds delta for the top few (one re-sim each; do 3)
    for c in trades[:3]:
        rid = c["rival_team_id"]
        give = {p.espn_id for p in mine if p.name in c["give"]}
        get = [p for p in by_team[rid] if p.name in c["get"]]
        cut = {d["name"] for d in c.get("drops") or []}
        new_mine = [p for p in mine if p.espn_id not in give and p.name not in cut] + get
        new_theirs = [p for p in by_team[rid] if p.name not in c["get"]] + [p for p in mine if p.espn_id in give]
        st2 = dict(strength); st2[my_id] = season_strength(new_mine); st2[rid] = season_strength(new_theirs)
        apply_title_delta(c, *title_deltas(st2, rid))

    # hurt players: IR / trade / drop / hold, from the waiver and trade results above. The IR-slot memory is noted
    # first so the morning a player comes off IR already counts against re-stashing him.
    me_odds = odds.get(my_id) or {}
    ir_events: list[str] = []
    ir_mem: dict[int, dict] = {}
    if ir_moves is not None and my_id:
        ir_events = note_ir_roster(ir_moves, snap["ref"]["name"], [{"espn_id": p.espn_id, "name": p.name, "slot": p.slot} for p in mine],
                                   now_dt.date())
        ir_mem = ir_memory(ir_moves, snap["ref"]["name"], now_dt.date())
    injuries = decide_injuries(mine, slots, week, weeks_remaining, s["reg_season_weeks"], None if status == "out" else me_odds.get("playoff_pct"),
                               s.get("ir_slots", 0), waivers, trades, values,
                               {p.espn_id for ps in win_lu.assignment.values() for p in ps}, repl, cuffs, ir_mem, play_pct) if my_id else []

    # bench spots already open (a drop made, nobody added): name who fills each one, after the hurt-player rows.
    # `mine` is the roster after any accepted trade; the bodies ESPN counts today are the ones before it, and a spot
    # the trade itself needs (a 1-for-2 I receive) is not open today either. The spots it frees open when it
    # processes (`trade_spots_after`, with who fills them), never on today's rows.
    n_in = sum(len(m["in"]) for m in pending_moves); n_out = sum(len(m["out"]) for m in pending_moves)
    bodies_after = len([p for p in mine if p.slot != "IR"])
    has_bench = bool(my_id and s.get("bench_slots"))
    open_after = max(roster_max - bodies_after, 0) if has_bench else 0
    open_spots = max(min(roster_max - (bodies_after + n_out - n_in), open_after), 0) if has_bench else 0
    spots_after = open_after - open_spots
    used: set[str] = {c["add"] for c in claims}
    held = Counter(p.pos for p in mine)
    held.update(c["add_pos"] for c in claims)
    open_adds, after_adds = [], []
    for _ in range(open_spots - sum(1 for c in claims if not c.get("drop"))):   # a claim into an open spot has it
        a = fill_spot(None, None, waivers, cuffs, used, held)
        if not a:
            break
        open_adds.append(a); used.add(a["name"]); held[a["pos"]] += 1
    for _ in range(spots_after):
        a = fill_spot(None, None, waivers, cuffs, used, held)
        if not a:
            break
        after_adds.append(a); used.add(a["name"]); held[a["pos"]] += 1

    # offers other managers sent me (and mine still open), from ESPN's pending transactions. A trade both sides have
    # accepted sits in the same view until ESPN processes it (the league's review period); it is a done deal waiting
    # on the clock, not an offer to rule on, so it rides `outgoing_trades` with `accepted` whoever proposed it.
    incoming, outgoing = [], []
    for tx in snap.get("pending_trades") or []:
        rid = tx.get("rival_team_id")
        give = [by_id[i] for i in tx["give"] if i in by_id]
        get = [by_id[i] for i in tx["get"] if i in by_id]
        unmatched = [i for i in tx["give"] + tx["get"] if i not in by_id]
        base = {"id": tx["id"], "rival_team_id": rid, "rival": teams.get(rid, {}).get("name"),
                "proposed_iso": _ms_iso(tx.get("proposed_ts")), "expires_iso": _ms_iso(tx.get("expires_ts")),
                "hours_left": _hours_left(tx.get("expires_ts"), now), "proposed_ts": tx.get("proposed_ts"),
                "expires_ts": tx.get("expires_ts"), "unmatched_ids": unmatched,
                "accepted": bool(tx.get("accepted")), "process_ts": tx.get("process_ts"),
                "processes_iso": _ms_iso(tx.get("process_ts")),
                "executes": dl.get("offer_executes_word"), "executes_after_kickoff": dl.get("offer_after_kickoff")}
        if tx.get("accepted") or tx.get("direction") != "incoming" or rid is None:
            row = {**base, "give": [p.name for p in give], "get": [p.name for p in get]}
            if not tx.get("accepted") and rid is not None and (give or get):
                # What the offer is worth to me and how likely it lands: the ledger prices a drop of a body in it
                # (`ledger.offer_hold`), since ESPN will not drop a player in a pending trade and the click has to
                # cancel the offer first (Oct 29: Rodgers, QB3, sat in a 2-for-2 the card could not weigh).
                row.update(_price_open_offer(my_id, rid, give, get, by_team, slots, repl, values, limits, season_ctx,
                                             playoff_by_team, s["reg_season_weeks"], trades_all))
            outgoing.append(row)
            continue
        ev = evaluate(my_id, rid, give, get, by_team, slots, repl, values, limits=limits, ctx=season_ctx,
                      playoff_pct=playoff_by_team, reg_season_weeks=s["reg_season_weeks"])
        # `evaluate`'s own counter search only perturbs what I give, so it comes up empty on an offer whose problem is
        # what he put up. Fall back to the best package the scan already found against this same rival, so a COUNTER
        # badge always lands with a swap to name instead of "the price is off". `trades_all` is the pre-filter scan:
        # a counter is a package he has not seen, so the already-offered and recently-skipped filters do not apply.
        if ev["verdict"] == "counter" and not ev.get("counter"):
            ev["counter"] = counter_from_scan(trades_all, rid, {p.name for p in give})
        cut = {d["name"] for d in ev.get("drops") or []}
        new_mine = [p for p in mine if p.espn_id not in {g.espn_id for g in give} and p.name not in cut] + get
        new_theirs = [p for p in by_team.get(rid, []) if p.espn_id not in {g.espn_id for g in get}] + give
        st2 = dict(strength); st2[my_id] = season_strength(new_mine); st2[rid] = season_strength(new_theirs)
        ev["my_title_delta"], ev["their_title_delta"] = title_deltas(st2, rid)
        incoming.append({**base, **ev})
    incoming.sort(key=lambda t: t.get("proposed_ts") or 0, reverse=True)

    # usage signals, market values and the game (opponent, implied total, kickoff day) on my roster
    def enrich(p: PlayerProj) -> dict:
        d = p.to_dict()
        x = xw.lookup(p.espn_id, p.name, p.pos) or {}
        g = x.get("gsis_id")
        d["usage"] = usage_sig.get(g) if g else None
        v = values.get(str(p.espn_id))
        d["market"] = {"redraft_value": v["redraft_value"], "rank": v["overall_rank"], "trend_30d": v["trend_30d"]} if v else None
        ln = (lines or {}).get(p.team)
        d["odds_line"] = {"opp": ln["opp"], "home": ln.get("home"), "implied": ln["implied"], "spread": ln["spread"], "total": ln["total"],
                          "kickoff": ln["kickoff"], "day": kickoff_day(ln)} if ln else None
        return d

    rival_needs = {tid: needs(ps, slots, repl) for tid, ps in by_team.items() if tid != my_id}
    return {
        "name": snap["ref"]["name"], "league_name": s["name"], "week": week, "weeks_remaining": weeks_remaining,
        "settings": {k: s.get(k) for k in ("team_count", "lineup_slots", "faab", "faab_budget", "playoff_team_count", "playoff_weeks", "ppr",
                                           "reg_season_weeks", "ir_slots", "bench_slots", "trade_deadline_ms", "position_limits", "waiver_order",
                                           "waiver_hours", "waiver_process_days", "trade_revision_hours", "veto_votes")},
        "trade_deadline_iso": _ms_iso(deadline_ms), "trades_closed": trades_closed,
        "playoff_weight": playoff_weight,
        # "bye" | "alive" | "out" once the bracket is set, None before; `idle`: no game this week, nothing I start counts
        "playoff_status": status, "idle": status is not None and opp_id is None,
        "my_team_id": my_id, "my_record": f"{teams[my_id]['wins']}-{teams[my_id]['losses']}" if my_id in teams else None,
        "week_state": wstate,
        "faab_remaining": budget if s["faab"] else None,
        "waiver_rank": teams[my_id]["waiver_rank"] if my_id in teams else None,
        "opponent": {"team_id": opp_id, "name": teams[opp_id]["name"] if opp_id in teams else None, "mu": round(opp_mu, 1) if opp_mu else None,
                     "sd": round(opp_var ** 0.5, 1) if opp_var else None, "lineup": opp_lineup},
        "roster": [enrich(p) for p in sorted(mine, key=lambda p: (-p.ev))],
        "current_lineup_mu": round(cur_mu, 1),
        "lineup_ev": ev_lu.to_dict(), "lineup_win": win_lu.to_dict(), "lineup_diff": compare(ev_lu, win_lu),
        "lineup_after": lineup_after,
        "replacement": repl,
        "waivers": waivers, "handcuffs": cuffs, "trades": trades, "injuries": injuries,
        "open_spots": open_spots, "open_spot_adds": open_adds, "ir_events": ir_events,
        "pending_moves": pending_moves, "trade_spots_after": spots_after, "trade_adds_after": after_adds,
        "pending_claims": claims, "deadlines": dl, "clocks_error": snap.get("clocks_error"),
        "incoming_trades": incoming, "outgoing_trades": outgoing,
        "pending_trades_error": snap.get("pending_trades_error"),
        "trade_resolutions": snap.get("trade_resolutions") or {}, "trade_resolutions_error": snap.get("trade_resolutions_error"),
        "odds": {str(tid): {**o, "name": teams[tid]["name"], "record": f"{teams[tid]['wins']}-{teams[tid]['losses']}", "is_me": tid == my_id} for tid, o in odds.items()},
        "rival_needs": {str(tid): {pos: ("hole" if v["hole"] else "surplus" if v["surplus"] else "") for pos, v in n.items() if pos not in ("K", "D/ST")} for tid, n in rival_needs.items()},
        "standings": sorted([{"name": t["name"], "record": f"{t['wins']}-{t['losses']}", "pf": round(t["points_for"], 1), "faab_left": (s["faab_budget"] - t["faab_spent"]) if s["faab"] else None, "waiver_rank": t["waiver_rank"], "is_me": tid == my_id}
                             for tid, t in teams.items()], key=lambda x: -x["pf"]),
    }


def winners_bracket(matchups: list[dict]) -> list[tuple[int, int | None]] | None:
    """This round's title games in ESPN's bracket order, (team, None) for a bye; None outside the playoffs."""
    games = [(m["home"], m["away"]) if m["home"] is not None else (m["away"], None)
             for m in matchups if m.get("tier") == "WINNERS_BRACKET"]
    return games or None


def playoff_status(bracket: list[tuple[int, int | None]] | None, team_id: int | None) -> str | None:
    """"bye" (through to the next round), "alive" (a title game this week) or "out"; None outside the playoffs."""
    if not bracket:
        return None
    game = next((g for g in bracket if team_id in g), None)
    if game is None:
        return "out"
    return "bye" if game[1] is None else "alive"


def _lineup_after(mine: list[PlayerProj], fas: list[PlayerProj], waivers: list[dict], win_lu: Lineup,
                  slots: dict[str, int], opp_mu: float | None, opp_var: float | None) -> dict | None:
    """The week's lineup once the card's pickups are in: `optimize` again with a wire body in each seat the
    recommended lineup left empty (both QBs on bye, the only K on IR), plus `adds`, the names. The header prints its
    P(win) next to today's (`report.win_note`), so "win 25%" on a card that fills two slots by Wednesday is not the
    number Dustin remembers. None when no seat is empty or the wire has nobody for it.

    The body per seat is the first in the waiver table (the list the rows read, in its order) whose this-week slot is
    that seat, free agent or claim: the same choice the START NOW, cover and stream rows make at an empty slot."""
    open_seats = dict(win_lu.holes)
    if not open_seats:
        return None
    by_id = {p.espn_id: p for p in fas}
    fills: list[PlayerProj] = []
    for w in waivers:
        ws = w.get("week_slot")
        if not ws or open_seats.get(ws, 0) <= 0 or w["espn_id"] not in by_id:
            continue
        open_seats[ws] -= 1
        fills.append(by_id[w["espn_id"]])
    if not fills:
        return None
    after = (optimize(mine + fills, slots, opp_mu=opp_mu, opp_var=opp_var, hold=True) if opp_mu is not None
             else optimize(mine + fills, slots, objective="ev", hold=True))
    return {**after.to_dict(), "adds": [p.name for p in fills]}


def _opponent_factors(season: int, week: int) -> dict:
    """The defenses' points-allowed factors through the week before the one the league is pricing
    (`usage.opponent_factor_index`: the week's own box score never enters); empty when nflverse has nothing yet or is
    down (every matchup then reads average, as before)."""
    try:
        return usage_mod.opponent_factor_index(season, week - 1)
    except Exception:
        return {}


def _sleeper_projections(season: int, week: int) -> dict:
    """Sleeper's weekly projections for the week the league is pricing; empty when the week is unknown or Sleeper is down
    (the blend then runs on ESPN and FantasyPros alone, as before)."""
    if not week:
        return {}
    try:
        return sleeper.projections(season, week)
    except Exception:
        return {}


def build(only: str | None = None, overrides_path: str | None = None, force: bool = False, sims: int = 3000) -> dict:
    e = env()
    overrides = json.load(open(overrides_path)) if overrides_path else None
    xw = Crosswalk()
    fp_index = xw.fp_weekly_index()
    inj = sleeper.injury_table()
    trending = {}
    sl_players = sleeper.players()
    for t in sleeper.trending("add", 24, 100):
        eid = (sl_players.get(t["player_id"]) or {}).get("espn_id")
        if eid:
            trending[str(eid)] = t["count"]
    try:
        summary = usage_mod.season_summary(e.season)
        usage_sig = usage_mod.signals(summary)
    except Exception as exc:  # nflverse may lag early in the week
        usage_sig = {}
        usage_err = str(exc)
    else:
        usage_err = None
    # ESPN's un-parameterised scoreboard stays on last week until Tuesday night (fantasy leagues roll Tuesday morning),
    # so always ask for the league's week; otherwise the clock locks every player as already played. Sleeper's
    # `/state/nfl` week rolls on its own clock, so on Monday and Tuesday it can differ from ESPN's `current_week`:
    # the Sleeper projections are fetched for the league's week too, the one `apply_clock` and `week_state` price.
    lines_by_week: dict[int, dict] = {}
    sl_proj_by_week: dict[int, dict] = {}
    wx_by_week: dict[int, dict] = {}
    defense_by_week: dict[int, dict] = {}

    skips, pushes, outcomes, ir_moves = load_skips(), load_pushes(), load_outcomes(), load_ir_moves()
    league_blocks, watch, injured, exposure = [], [], [], defaultdict(list)
    for ref in leagues(only):
        snap = league_snapshot(ref, force)
        wk = int(snap.get("week") or 0)
        if wk not in lines_by_week:
            lines_by_week[wk] = vegas.implied_totals(wk or None)
            sl_proj_by_week[wk] = _sleeper_projections(e.season, wk)
            wx_by_week[wk] = weather.by_team(lines_by_week[wk])
            defense_by_week[wk] = _opponent_factors(e.season, wk) if usage_err is None else {}
        lines, sl_proj, wx, defense = lines_by_week[wk], sl_proj_by_week[wk], wx_by_week[wk], defense_by_week[wk]
        blk = analyze_league(snap, xw, fp_index, inj, trending, usage_sig, overrides, sims, sl_proj, lines,
                             now=datetime.now(UTC), skips=skips, pushes=pushes, offer_history=history(outcomes, ref.name),
                             ir_moves=ir_moves, wx=wx, defense=defense)
        for p in blk["roster"]:
            exposure[p["name"]].append(ref.name)
            st = (p["sources"].get("espn_status") or p["sources"].get("sleeper_status") or "").upper()
            if st in AMBIGUOUS:
                watch.append({"name": p["name"], "pos": p["pos"], "team": p["team"], "league": ref.name, "status": st,
                              "notes": p["sources"].get("sleeper_notes"), "espn_id": p["espn_id"], "p_zero": p["p_zero"],
                              "override_note": p["sources"].get("override_note"), "locked": p.get("locked", False)})
            if p.get("weeks_out", 0) >= 1 or p.get("slot") == "IR":
                injured.append(injured_entry(p, ref.name))
            ln = lines.get(p["team"])
            if ln and not ln["indoor"]:
                p["weather"] = wx.get(p["team"])
        league_blocks.append(blk)

    packet = {
        "version": PACKET_VERSION, "generated": datetime.now().isoformat(timespec="seconds"), "season": e.season,
        "shared": {
            "injury_watchlist": watch,
            "injured": injured,
            "exposure": {k: v for k, v in exposure.items() if len(v) > 1},
            "trending_adds": [{"espn_id": k, "count": v} for k, v in sorted(trending.items(), key=lambda kv: -kv[1])[:15]],
            "usage_error": usage_err, "unmatched_ids": xw.unmatched[:50],
            "pending_trades_error": {b["name"]: b["pending_trades_error"] for b in league_blocks if b.get("pending_trades_error")} or None,
            "incoming_trade_count": sum(len(b["incoming_trades"]) for b in league_blocks),
        },
        "leagues": league_blocks,
    }
    # What ESPN did with the offers I sent: opened the morning they show, closed the morning they are gone.
    packet["shared"]["offer_outcomes"] = record_outcomes(packet, now=datetime.now(UTC))
    # Who moved in or out of an IR slot since the last run (noted per league above, before the injury rule ran).
    save_ir_moves(ir_moves)
    packet["shared"]["ir_moves"] = [e for b in league_blocks for e in b.get("ir_events") or []]
    PACKET_DIR.mkdir(parents=True, exist_ok=True)
    out = PACKET_DIR / f"{date.today().isoformat()}.json"
    out.write_text(json.dumps(packet, indent=1, default=str))
    packet["_path"] = str(out)
    return packet
