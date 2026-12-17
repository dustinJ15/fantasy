"""What to do with a hurt player: IR-stash, trade, drop, or hold.

One verdict per rostered player with an injury horizon, from numbers the packet already has: his per-game value on
return against the lineup I would field without him plus what he is worth as depth, the best free agent's value on the
same scale, whether an IR slot makes the stash free, and remaining weeks weighted by my playoff odds (`season.week_weight`: a
week-15 return is worth almost nothing to a team at 20% and more than a regular week to a team at 90%). Claude supplies `weeks_out`; nothing
here reads prose.
"""
from __future__ import annotations

from dataclasses import replace

from .lineup import optimize
from .projections import SLEEPER_ROSTER_MULTI_WEEK, PlayerProj
from .season import playoff_week_set, week_weight
from .vbd import own_starter_value

# ESPN lets these designations into the IR slot in a default league (IR always; OUT since 2020). A league can be
# stricter; the snapshot cannot tell, so this is the one constant to change if the app refuses the move.
IR_ELIGIBLE = {"INJURY_RESERVE", "IR", "OUT"}
# A drop is final and a rival can claim him; a hold is re-evaluated tomorrow. So the free agent has to beat him by a
# margin: 3 season points, or a quarter of what he is still worth, whichever is larger.
DROP_MARGIN = 3.0
DROP_RATIO = 0.25
NOT_DROPPABLE = ("K", "D/ST")
ONE_STARTER = ("QB", "K", "D/ST")
# The third body at a one-starter position (a QB3 in a one-QB league) starts only when both ahead of him are out the
# same week, so his roster spot yields about a tenth of his points, not all of them: by `mu_ros` alone a 15-a-game QB3
# outranked every WR5 and was never the cut (Oct 29: Rodgers, QB3 in L1, held over a 5-a-game bench body). The QB2 is
# insurance the lineup uses on a bye or an injury and keeps his full number; a superflex / OP league starts two.
THIRD_BODY_SHARE = 0.1
# A bench player is mostly insurance: he starts in the weeks a starter is hurt or on bye. Count a quarter of his margin
# over the wire (the position's replacement level) for that, on top of any lineup spot he wins outright. Without this
# term a hurt backup and the best pickup both score 0 against the starting lineup and the rule can never drop anyone.
DEPTH_WEIGHT = 0.25
# The IR slot is for a real absence. Stashing a one-week Out means activating him next week and dropping someone then.
IR_MIN_WEEKS = 2
# ESPN's tag bounces: Questionable Wednesday, Out Saturday, Questionable the next Wednesday. A player who came off IR in
# the last IR_REENTRY_DAYS is not stashed again for a short absence (the round trip costs a drop each way and rents a
# bench body for days); only a real one, IR_REENTRY_WEEKS or more, is worth sending him back.
IR_REENTRY_DAYS = 10
IR_REENTRY_WEEKS = 3
# ESPN locks a player the moment his NFL game kicks off, until the week rolls on Tuesday: no drop, no move into or
# out of the IR slot. `model/clock.py` sets `locked` from the kickoff; a locked body is never named as today's move,
# the row says why and what day it becomes possible (McMillan, Oct 10: locked in the IR slot since Thursday night,
# and the card told Dustin to swap him out).
LOCKED_WHY = "his game has kicked off and ESPN locks him until the week rolls on Tuesday"
# What cutting a player the market would pay for costs, in points a week per 1000 of FantasyCalc redraft value.
# A bench body the market prices at 2500 (about overall rank 50) is trade bait, so he carries +2.5 a week over his
# `mu_ros`; a WR4 nobody would trade for sits near 300 (+0.3) or is not listed at all (+0). It is a thumb on the
# scale, not a veto: a market number cannot save a player who is several points a week behind the next body.
MARKET_DROP_PPW = 1.0
# The 30-day trend rides on the value at half weight: the market pays more next week for a player it is warming to,
# and a player it is cooling on is the easier cut of two priced the same today.
MARKET_TREND_WEIGHT = 0.5


def market_value(m: dict | None) -> float | None:
    """FantasyCalc redraft value with the 30-day trend folded in, or None when the market does not list him.
    `m` is the `market` block on a roster row or a `fantasycalc.by_espn_id` entry (`redraft_value`, `trend_30d`)."""
    v = (m or {}).get("redraft_value")
    if v is None:
        return None
    return float(v) + MARKET_TREND_WEIGHT * float(m.get("trend_30d") or 0)


def superflex(slots: dict[str, int] | None) -> bool:
    """True when a lineup slot seats a QB beside the QB slot ("OP", "QB/RB/WR/TE"): a second QB starts, so no QB is depth."""
    return any(k == "OP" or ("QB" in k.split("/") and k != "QB") for k in (slots or {}))


def depth_share(pos: str, ahead: int, slots: dict[str, int] | None) -> float:
    """The share of a bench body's points his roster spot is worth: `THIRD_BODY_SHARE` for the third or later body at a
    one-starter position (two healthier bodies ahead of him, one starting slot, no superflex), 1.0 for everyone else."""
    if pos in ONE_STARTER and ahead >= 2 and int((slots or {}).get(pos, 1) or 1) <= 1 and not superflex(slots):
        return THIRD_BODY_SHARE
    return 1.0


def bodies_ahead(pos: str, mu_ros: float, roster_pos_ros: list[tuple[str, float, str]]) -> int:
    """How many of my bodies at `pos`, off the IR slot, are worth more the rest of the season than `mu_ros`.
    `roster_pos_ros` is (pos, mu_ros, slot) per roster body, the one shape both callers can build."""
    return sum(1 for q_pos, q_ros, q_slot in roster_pos_ros if q_pos == pos and q_slot != "IR" and (q_ros or 0.0) > mu_ros)


def drop_cost(mu_ros: float, *, market: dict | None = None, handcuff_value: float = 0.0, sit_this_week: float = 0.0,
              weeks_out: float = 0.0, mu_ros_active: float | None = None, weeks_remaining: int = 1,
              depth_share: float = 1.0, offer_hold: float = 0.0) -> float:
    """What cutting a bench body costs me, in points a week; the one number the Drop row (`cheapest` in `decide`) and
    the checklist ledger (`ledger.drop_order`) both rank by, so they agree on who goes.

    `mu_ros` (what the roster spot yields per remaining week) plus `MARKET_DROP_PPW` per 1000 of market value (B6:
    a player someone would trade for is trade bait, not a cut), plus `handcuff_value` (`waivers.handcuffs`
    `est_value`: the insurance a backup to one of my RB starters carries, which a cut throws away too), minus the
    share of this week he gives a Sunday pickup nothing for. `sit_this_week` is 1 on a bye, else his `p_zero`; it
    is counted only past what `weeks_out` already netted out of `mu_ros` (an Out has his game out of `mu_ros`
    already, a bye never is), and it is worth one week in `weeks_remaining`, so it is a tie-breaker in September
    and a quarter of his value with four weeks left. `depth_share` (`depth_share()`) scales the points his spot
    yields: a QB3 behind two healthy QBs is a tenth of his number. `offer_hold` is what cancelling the open offer he
    sits in forgoes (`ledger.offer_hold`: the offer's chance times my gain a week), since ESPN will not drop a player
    in a pending trade and the click has to cancel it first."""
    share = max(min(depth_share, 1.0), 0.0)
    cost = mu_ros * share + MARKET_DROP_PPW * (market_value(market) or 0.0) / 1000.0 + max(handcuff_value or 0.0, 0.0) + max(offer_hold or 0.0, 0.0)
    unused = max(min(sit_this_week, 1.0) - min(weeks_out or 0.0, 1.0), 0.0)
    per_game = (mu_ros_active if mu_ros_active is not None else mu_ros) * share
    return cost - unused * per_game / max(int(weeks_remaining or 1), 1)


def player_drop_cost(p: PlayerProj, weeks_remaining: int, market: dict | None = None, handcuffs: list[dict] = (),
                     roster: list[PlayerProj] | None = None, slots: dict[str, int] | None = None) -> float:
    """`drop_cost` for a `PlayerProj`: his bye and `p_zero` are this week's, the handcuff list names him by name;
    with `roster` and `slots`, a third body at a one-starter position is priced at `THIRD_BODY_SHARE`."""
    cuff = sum(h.get("est_value") or 0.0 for h in handcuffs if h.get("handcuff") == p.name)
    ahead = bodies_ahead(p.pos, p.mu_ros, [(q.pos, q.mu_ros, q.slot) for q in roster or [] if q.espn_id != p.espn_id])
    return drop_cost(p.mu_ros, market=market, handcuff_value=cuff, sit_this_week=1.0 if p.bye else p.p_zero,
                     weeks_out=p.weeks_out, mu_ros_active=p.mu_ros_active, weeks_remaining=weeks_remaining,
                     depth_share=depth_share(p.pos, ahead, slots) if roster is not None else 1.0)


def week_weights(week: int, weeks_remaining: int, reg_season_weeks: int, playoff_pct: float | None,
                 play_pct: dict[int, float] | None = None) -> dict[int, float]:
    """Weight of each remaining matchup week: 1 in the regular season, my playoff odds times `season.TITLE_RUN_MULT`
    in the playoffs (`season.week_weight`, the same number the trade pricing uses), or `play_pct` week by week."""
    po = playoff_week_set(week, weeks_remaining, reg_season_weeks)
    return {t: week_weight(t, po, playoff_pct, play_pct) for t in range(week, week + max(weeks_remaining, 1))}


def ir_eligible(p: PlayerProj) -> bool:
    st = (p.sources.get("espn_status") or "").upper()
    return st in IR_ELIGIBLE or (p.sources.get("sleeper_roster_status") or "") in SLEEPER_ROSTER_MULTI_WEEK


def _hold_ppw(p: PlayerProj, roster: list[PlayerProj], slots: dict[str, int], repl: dict[str, float]) -> float:
    """His per-game value on return: over the weakest starter in the rest-of-season lineup I field without him, plus
    his depth value over the wire."""
    without = optimize([q.ros() for q in roster if q.espn_id != p.espn_id], slots, objective="ev").assignment
    healthy = replace(p, mu_ros=p.mu_ros_active)
    d, _ = own_starter_value(healthy, without)
    return max(d, 0.0) + DEPTH_WEIGHT * max((p.mu_ros_active or 0.0) - repl.get(p.pos, 0.0), 0.0)


def fa_ppw(w: dict) -> float:
    """A free agent's per-week value on the same scale as `_hold_ppw`: lineup upgrade plus depth over replacement."""
    return max(w.get("delta_over_starter") or 0.0, 0.0) + DEPTH_WEIGHT * max(w.get("vorp") or 0.0, 0.0)


def _best_fa(p: PlayerProj, waivers: list[dict]) -> dict | None:
    """Best free agent for the spot he would free: one who fills a slot he could, else the best overall."""
    skill = [w for w in waivers if not w.get("streamer")]
    fit = [w for w in skill if w.get("slot") in p.eligible or w.get("pos") == p.pos]
    pool = fit or skill
    return max(pool, key=fa_ppw) if pool else None


def fill_spot(pos: str | None, eligible: list[str] | None, waivers: list[dict], handcuffs: list[dict], used: set[str],
              held: dict[str, int] | None = None) -> dict | None:
    """Who takes a bench spot nobody on the card wanted: the one an IR move or a drop frees (`pos` and `eligible`
    are the player leaving) or an already open one (`pos` is None). Being below the wire is the right bar for
    cutting him and the wrong one for filling the spot: an empty slot is worth less than any body. Order: a pickup
    who would start or beats replacement, else a free-agent handcuff for one of my RB1s, else the best body at his
    position by the waiver score, else the best body on the wire. `used` keeps two spots from naming the same
    player (the rows above already add those). `held` is bodies per position as the rows above leave the roster: a
    depth body at a one-starter position (QB, K, D/ST) is never named when two are already held (B12: the card
    added a fourth QB as "depth only"). Report time calls this (`report.todos`), after every row that needs a spot
    has taken one, so a freed spot goes to need before depth."""
    held = held or {}
    skill = [w for w in waivers if not w.get("streamer") and w["name"] not in used]
    # Like for like only at the flex positions. A backup at a one-starter position (QB, K, D/ST) is near-worthless
    # in a bench spot, so losing one is no reason to add another; the best skill body on the wire is.
    fit = [w for w in skill if pos is not None and pos not in ONE_STARTER
           and (w.get("slot") in (eligible or []) or w.get("pos") == pos)]
    best = max(fit or skill, key=fa_ppw) if (fit or skill) else None
    if best and fa_ppw(best) > 0:
        return {"name": best["name"], "pos": best["pos"], "kind": "upgrade", "why": f"+{fa_ppw(best):.1f}/wk"}
    cuff = max((h for h in handcuffs if h.get("owner_team_id") is None and h["handcuff"] not in used),
               key=lambda h: h.get("est_value", 0), default=None)
    if cuff:
        return {"name": cuff["handcuff"], "pos": "RB", "kind": "handcuff", "why": f"handcuff for {cuff['starter']}"}
    by_score = lambda w: (w.get("score", 0), w.get("mu_ros", 0))  # the waiver score ties at the trend cap; per-game breaks it
    depth = lambda ws: [w for w in ws if not (w["pos"] in ONE_STARTER and held.get(w["pos"], 0) >= 2)]  # noqa: E731
    body = max(depth(fit), key=by_score, default=None) or max(depth(skill), key=by_score, default=None)
    if body:
        return {"name": body["name"], "pos": body["pos"], "kind": "depth", "why": "best body on the wire, depth only"}
    return None


def decide(mine: list[PlayerProj], slots: dict[str, int], week: int, weeks_remaining: int, reg_season_weeks: int,
           playoff_pct: float | None, ir_slots: int, waivers: list[dict], trades: list[dict], values: dict[str, dict],
           starters_week: set[int], repl: dict[str, float] | None = None, handcuffs: list[dict] | None = None,
           ir_memory: dict[int, dict] | None = None, play_pct: dict[int, float] | None = None) -> list[dict]:
    """One entry per hurt player (weeks_out >= 1, or already in the IR slot), most valuable first.

    `repl` is the league's replacement level per position (`vbd.replacement_levels`), the floor for depth value.
    `handcuffs` is `waivers.handcuffs` output, for the handcuff value in `player_drop_cost`.
    `ir_memory` is `rulings.ir_memory` for this league: when he last left the IR slot and who came in when he was
    stashed, so a bouncing tag does not re-stash him and the activate row can name the body the stash added.
    `play_pct` is my odds of playing each playoff week once the bracket is set."""
    repl = repl or {}
    handcuffs = handcuffs or []
    ir_memory = ir_memory or {}
    weights = week_weights(week, weeks_remaining, reg_season_weeks, playoff_pct, play_pct)
    w_eff = sum(weights.values())
    hurt = [p for p in mine if p.weeks_out >= 1 or p.slot == "IR"]
    if not hurt:
        return []
    on_ir = [p for p in mine if p.slot == "IR"]
    ir_open = max(ir_slots - len(on_ir), 0)

    calc: dict[int, dict] = {}
    for p in hurt:
        back_eff = sum(v for t, v in weights.items() if p.return_week is not None and t >= p.return_week)
        hold_ppw = _hold_ppw(p, mine, slots, repl)
        fa = _best_fa(p, waivers)
        drop_ppw = fa_ppw(fa) if fa else 0.0
        calc[p.espn_id] = {"back_eff": back_eff, "hold_ppw": hold_ppw, "hold_value": hold_ppw * back_eff,
                           "fa": fa, "drop_value": drop_ppw * w_eff}

    # The open IR slots go to the stashes worth the most, not to whoever is listed first: a one-week Out never takes
    # the slot from a four-week IR player. Ties (two dead spots) go to the better player when healthy.
    # Just activated and tagged Out again: not back in the slot unless the absence is a real one.
    bounced = {p.espn_id for p in hurt if p.slot != "IR" and p.weeks_out < IR_REENTRY_WEEKS
               and (ir_memory.get(p.espn_id) or {}).get("left_days") is not None
               and ir_memory[p.espn_id]["left_days"] <= IR_REENTRY_DAYS}
    worth_stashing = [p for p in hurt if p.slot != "IR" and ir_eligible(p) and p.weeks_out >= IR_MIN_WEEKS and p.espn_id not in bounced]
    # Locked (his game has kicked off): he cannot go into the slot today, and a locked occupant cannot come out of it.
    stashable = [p for p in worth_stashing if not p.locked]
    locked_stash = {p.espn_id for p in worth_stashing if p.locked}
    stashable.sort(key=lambda q: (-calc[q.espn_id]["hold_value"], -(q.mu_ros_active or 0)))
    to_ir = {p.espn_id for p in stashable[:ir_open]}
    stash_ids = {p.espn_id for p in stashable}
    swappable = [p for p in on_ir if not p.locked]  # occupants not yet promised to someone
    locked_occ = [p for p in on_ir if p.locked]
    occ_value = lambda q: calc.get(q.espn_id, {}).get("hold_value", q.mu_ros * w_eff)  # noqa: E731
    # The cheapest cut, for the drop rows: not this week's starters, not K/DST, not anyone in or headed to the IR slot.
    # Ranked by `drop_cost`, the same number the checklist ledger uses, so a Drop row never names a body the ledger
    # would keep (the market's rookie, my RB1's handcuff) and never holds one the ledger is about to cut.
    droppable = [p for p in mine if p.espn_id not in starters_week and p.pos not in NOT_DROPPABLE and p.slot != "IR"
                 and p.espn_id not in to_ir]
    cost = lambda p: player_drop_cost(p, weeks_remaining, values.get(str(p.espn_id)), handcuffs, mine, slots)  # noqa: E731
    # A locked body sorts last, the same as the ledger: ESPN refuses the drop until Tuesday.
    cheapest = min(droppable, key=lambda p: (p.locked, cost(p))) if droppable else None

    out = []
    for p in sorted(hurt, key=lambda q: -(q.mu_ros_active or 0)):
        c = calc[p.espn_id]
        v = values.get(str(p.espn_id)) or {}
        sends = [t for t in trades if t.get("sendable") and p.name in (t.get("give") or [])]
        row = {
            "espn_id": p.espn_id, "name": p.name, "pos": p.pos, "slot": p.slot, "weeks_out": p.weeks_out,
            "return_week": p.return_week, "avail_ros": p.avail_ros, "mu_ros_active": p.mu_ros_active,
            "hold_ppw": round(c["hold_ppw"], 2), "hold_value": round(c["hold_value"], 1), "drop_value": round(c["drop_value"], 1),
            "back_eff": round(c["back_eff"], 1), "w_eff": round(w_eff, 1),
            "ir_eligible": ir_eligible(p), "ir_open": ir_open, "ir_occupant": None,
            "best_fa": ({"name": c["fa"]["name"], "pos": c["fa"]["pos"], "delta_over_starter": c["fa"]["delta_over_starter"],
                         "ppw": round(fa_ppw(c["fa"]), 2)} if c["fa"] else None),
            "trades": [{"rival": t.get("rival"), "get": list(t.get("get") or [])} for t in sends],
            "market": ({"redraft_value": v.get("redraft_value"), "trend_30d": v.get("trend_30d")} if v else None),
            "stash": ir_memory.get(p.espn_id),  # when he was last stashed / left the slot, and who came in
            "why": [],
        }
        why = row["why"]
        gap = c["drop_value"] - c["hold_value"]
        margin = max(DROP_MARGIN, DROP_RATIO * c["hold_value"])
        # A dead roster spot needs no pickup to justify the drop: out for the season, back only after my season is
        # over, or below the wire when he is back (he would not start and a free agent as good is always there).
        dead = ("out for the season, dead roster spot" if p.avail_ros == 0
                else "back only after my season is decided, dead roster spot" if c["back_eff"] <= 0
                else "no better than the wire when he is back, dead roster spot" if c["hold_value"] <= 0 else None)
        row["espn_status"] = p.sources.get("espn_status")
        if p.slot == "IR":
            # ESPN decides when a stash has to leave the slot: the moment his designation is no longer one the IR
            # slot accepts, the roster is flagged and lineup moves are blocked until he is activated. A guessed
            # return week is not that signal: an Out defaults to one week, which used to print "he is back" on
            # every player still listed Out.
            if not ir_eligible(p):
                if p.locked:
                    continue  # ESPN wants the slot cleared and will not let him move until Tuesday: nothing to click today
                row["verdict"] = "activate"
                why.append(f"ESPN lists him {(row['espn_status'] or 'active').replace('_', ' ').lower()}, the IR slot has to be cleared")
            else:
                continue  # stashed and still out: nothing to do
        elif p.espn_id in to_ir:
            row["verdict"] = "ir"; why.append("IR slot open, the stash is free")
        elif p.espn_id in stash_ids and (swappable or locked_occ):
            # Swap with the occupant when he is worth less the rest of the way. A locked occupant is the same swap
            # on Tuesday; today the row holds and says so, instead of naming a move the app refuses.
            occ = min(swappable, key=occ_value) if swappable else None
            if occ is not None and occ_value(occ) < c["hold_value"]:
                row["verdict"] = "ir"; row["ir_occupant"] = occ.name
                swappable.remove(occ)
                why.append(f"{occ.name} is worth less the rest of the way ({occ_value(occ):.0f} vs {c['hold_value']:.0f} pts)")
            else:
                lo = min(locked_occ, key=occ_value, default=None)
                if lo is not None and occ_value(lo) < c["hold_value"]:
                    row["verdict"] = "hold"; row["ir_locked"] = lo.name
                    why.append(f"{lo.name} is worth less the rest of the way ({occ_value(lo):.0f} vs {c['hold_value']:.0f} pts), but "
                               f"{lo.name}'s game has kicked off and ESPN locks the IR slot until the week rolls; swap him in on Tuesday")
        elif p.espn_id in locked_stash and (ir_open > len(to_ir) or any(occ_value(q) < c["hold_value"] for q in on_ir)):
            row["verdict"] = "hold"; row["ir_locked"] = p.name
            why.append(f"move him to IR on Tuesday, not today: {LOCKED_WHY}")
        if p.espn_id in bounced:
            days = ir_memory[p.espn_id]["left_days"]
            ago = "today" if days == 0 else ("1 day ago" if days == 1 else f"{days} days ago")
            wks = f"~{p.weeks_out:.0f} wk" + ("s" if p.weeks_out >= 1.5 else "")
            why.append(f"came off IR {ago} and ESPN's tag is bouncing; not worth the round trip for {wks}")
        if "verdict" not in row:
            if sends:
                row["verdict"] = "trade"; why.append("a rival takes him in a package that helps me")
            elif p.locked and (dead or (c["fa"] and gap >= margin)):
                row["verdict"] = "hold"
                why.append(f"{dead or 'a drop by the numbers'}, but {LOCKED_WHY}; cut him then if the card still says so")
            elif c["fa"] and gap >= margin and cheapest is not None and cheapest.espn_id == p.espn_id:
                row["verdict"] = "drop"
                why.append(f"{c['fa']['name']} adds {c['drop_value']:.0f} pts the rest of the way vs {c['hold_value']:.0f} for him")
            elif dead and (cheapest is None or cheapest.espn_id == p.espn_id or p.espn_id not in {q.espn_id for q in droppable}):
                row["verdict"] = "drop"; why.append(dead)
            else:
                row["verdict"] = "hold"
                if dead:
                    why.append(f"{dead}, but {cheapest.name} is the cheaper drop")
                elif c["fa"] and gap >= margin:
                    why.append(f"{cheapest.name} is the cheaper drop" if cheapest else "nobody else to drop")
                elif not c["fa"]:
                    why.append(f"worth {c['hold_value']:.0f} pts on return and nothing on the wire to add")
                else:
                    why.append(f"worth {c['hold_value']:.0f} pts on return vs {c['drop_value']:.0f} from {c['fa']['name']}")
        out.append(row)
    # Who takes the spot an IR move or a drop frees is the checklist's call (`report.todos`, via `fill_spot`), once
    # every row that needs a spot has taken one: named here, the depth body spent the spot before the cover row and
    # the waiver row could (B12).
    return out
