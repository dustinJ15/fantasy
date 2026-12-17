"""IR / trade / drop / hold for a hurt player: the worked examples from docs/plans/injured-player-decision.md."""
import pytest

from ff.model.injuries import decide, fill_spot, week_weights
from ff.model.season import TITLE_RUN_MULT
from tests.conftest import P

REG, PLAYOFF_WEEKS = 14, [15, 16, 17]


def hurt(p, weeks_out, weeks_remaining, week, status="OUT"):
    """Give a conftest player an injury horizon the way `blend` would."""
    p.mu_ros_active = p.mu_ros
    p.weeks_out = min(weeks_out, weeks_remaining)
    p.avail_ros = (weeks_remaining - p.weeks_out) / weeks_remaining
    p.mu_ros = round(p.mu_ros_active * p.avail_ros, 2)
    p.return_week = week + int(weeks_out) if 1 <= weeks_out < weeks_remaining else None
    p.sources = {"espn_status": status}
    return p


def roster():
    return [P(1, "QB1", "QB", 20), P(2, "RB1", "RB", 15), P(3, "RB2", "RB", 12), P(4, "RB3", "RB", 10), P(5, "RB4", "RB", 6),
            P(6, "WR1", "WR", 14), P(7, "WR2", "WR", 12), P(8, "WR3", "WR", 9), P(9, "TE1", "TE", 9), P(10, "TE2", "TE", 4),
            P(11, "K", "K", 8), P(12, "D", "D/ST", 7)]


def fa(delta, name="FA", pos="RB", slot="RB"):
    return [{"name": name, "pos": pos, "slot": slot, "delta_over_starter": delta, "streamer": False}]


def run(mine, week, playoff_pct, ir_slots=0, waivers=(), trades=(), starters=None, repl=None, handcuffs=(), memory=None, values=None):
    wr = 17 - week + 1
    starters = starters if starters is not None else {p.espn_id for p in mine if p.weeks_out < 1 and p.name not in ("RB4", "TE2")}
    return decide(mine, {"QB": 1, "RB": 2, "WR": 2, "TE": 1, "RB/WR/TE": 1, "K": 1, "D/ST": 1}, week, wr, REG, playoff_pct,
                  ir_slots, list(waivers), list(trades), values or {}, starters, repl, list(handcuffs), memory)


def test_week_weights_follow_the_bracket_once_there_is_one():
    w = week_weights(15, 3, REG, 100, {15: 0.0, 16: 100.0, 17: 50.0})
    assert w == {15: 0.0, 16: 1.5, 17: 0.75}


def test_week_weights_count_playoff_weeks_by_my_odds():
    """The same number the trade pricing uses (`season.week_weight`): odds times TITLE_RUN_MULT in the playoffs."""
    w = week_weights(3, 15, REG, 60)
    assert sum(w.values()) == pytest.approx(12 + 3 * 0.6 * TITLE_RUN_MULT) and w[14] == 1.0 and w[15] == pytest.approx(0.6 * TITLE_RUN_MULT)
    assert week_weights(3, 15, REG, 0)[15] == 0.0 and week_weights(3, 15, REG, 100)[15] > 1.0


def test_season_ender_goes_to_an_open_ir_slot():
    mine = roster(); hurt(mine[1], 15, 15, 3)
    (row,) = run(mine, 3, 60, ir_slots=1, waivers=fa(1.5))
    assert row["name"] == "RB1" and row["verdict"] == "ir" and row["hold_value"] == 0 and row["drop_value"] == pytest.approx(1.5 * 14.7, abs=0.1)


def test_season_ender_with_no_ir_slot_is_a_drop_even_with_nothing_to_add():
    mine = roster(); hurt(mine[1], 15, 15, 3)
    (row,) = run(mine, 3, 60)
    assert row["verdict"] == "drop" and "dead roster spot" in row["why"][0]


def test_four_weeks_in_week_three_is_a_hold():
    mine = roster(); hurt(mine[6], 4, 15, 3)  # WR2, 12/g
    (row,) = run(mine, 3, 60, waivers=fa(1.0, pos="WR", slot="WR"))
    assert row["verdict"] == "hold" and row["return_week"] == 7
    assert row["back_eff"] == pytest.approx(10.7) and row["w_eff"] == pytest.approx(14.7)  # 8 regular weeks + 3 playoff weeks at 0.9
    assert row["hold_value"] > row["drop_value"] == pytest.approx(14.7, abs=0.1)


def test_same_injury_in_week_eleven_flips_on_contention_and_on_the_pickup():
    def te_out(pct, delta):
        mine = roster(); hurt(mine[8], 4, 7, 11)  # TE1 back week 15, playoffs only
        return run(mine, 11, pct, waivers=fa(delta, pos="TE", slot="TE"))[0]
    low = te_out(20, 0.8)
    assert low["back_eff"] == pytest.approx(0.9) and low["w_eff"] == pytest.approx(4.9) and low["verdict"] == "hold"
    assert te_out(20, 2.0)["verdict"] == "drop"        # margin met, and he is the cheapest drop
    high = te_out(90, 2.0)
    assert high["verdict"] == "hold" and high["hold_value"] == pytest.approx(high["hold_ppw"] * 3 * 0.9 * TITLE_RUN_MULT, abs=0.1)


def test_not_the_cheapest_drop_means_hold_and_names_who_is():
    mine = roster(); hurt(mine[6], 4, 7, 11)  # WR2 nets 5.1/wk over the stretch; a 3/g RB4 is the cheaper cut
    mine[4].mu_ros = mine[4].mu_ros_active = 3.0
    (row,) = run(mine, 11, 20, waivers=fa(3.0, pos="WR", slot="WR"))
    assert row["verdict"] == "hold" and any("RB4 is the cheaper drop" in w for w in row["why"])


def test_ir_slot_taken_by_a_lesser_stash_is_a_swap():
    mine = roster(); hurt(mine[1], 6, 15, 3)            # RB1, 15/g, back week 9
    hurt(mine[9], 15, 15, 3); mine[9].slot = "IR"        # TE2 on IR, done for the year
    rows = run(mine, 3, 60, ir_slots=1)
    row = next(r for r in rows if r["name"] == "RB1")
    assert row["verdict"] == "ir" and row["ir_occupant"] == "TE2"
    assert not any(r["name"] == "TE2" for r in rows)     # stashed and still out: no row of his own


def test_a_locked_occupant_is_not_swapped_out_and_the_row_says_when():
    """Oct 10: McMillan's game had kicked off Thursday, ESPN locked him in the IR slot, and the card said to swap
    Monangai in for him. A locked occupant cannot leave the slot until the week rolls; the stash holds and says so."""
    mine = roster(); hurt(mine[1], 6, 15, 3)
    hurt(mine[9], 15, 15, 3); mine[9].slot = "IR"; mine[9].locked = True
    row = next(r for r in run(mine, 3, 60, ir_slots=1) if r["name"] == "RB1")
    assert row["verdict"] == "hold" and row["ir_occupant"] is None and row["ir_locked"] == "TE2"
    assert row["why"] == ["TE2 is worth less the rest of the way (0 vs 76 pts), but TE2's game has kicked off and ESPN locks the IR slot "
                          "until the week rolls; swap him in on Tuesday"]


def test_an_unlocked_occupant_is_preferred_over_a_locked_one():
    mine = roster(); hurt(mine[1], 6, 15, 3)
    hurt(mine[9], 15, 15, 3); mine[9].slot = "IR"; mine[9].locked = True
    hurt(mine[4], 15, 15, 3); mine[4].slot = "IR"
    row = next(r for r in run(mine, 3, 60, ir_slots=2) if r["name"] == "RB1")
    assert row["verdict"] == "ir" and row["ir_occupant"] == "RB4"


def test_a_locked_player_is_not_moved_to_ir_today():
    """His game has kicked off: ESPN will not move him into the slot until Tuesday, and the row says so."""
    mine = roster(); hurt(mine[1], 6, 15, 3); mine[1].locked = True
    (row,) = run(mine, 3, 60, ir_slots=1)
    assert row["verdict"] == "hold" and row["ir_locked"] == "RB1"
    assert row["why"] == ["move him to IR on Tuesday, not today: his game has kicked off and ESPN locks him until the week rolls on Tuesday"]


def test_a_locked_occupant_espn_wants_off_ir_is_no_row_today():
    mine = roster(); hurt(mine[1], 1, 15, 3, status="QUESTIONABLE"); mine[1].slot = "IR"; mine[1].locked = True
    assert run(mine, 3, 60, ir_slots=1) == []


def test_a_locked_dead_spot_holds_until_tuesday():
    mine = roster(); hurt(mine[1], 15, 15, 3); mine[1].locked = True
    (row,) = run(mine, 3, 60)
    assert row["verdict"] == "hold"
    assert row["why"] == ["out for the season, dead roster spot, but his game has kicked off and ESPN locks him until the week rolls "
                          "on Tuesday; cut him then if the card still says so"]


def test_a_stash_still_listed_out_stays_on_ir_whatever_the_guessed_return():
    """An Out defaults to one week; that guess used to print "he is back" on every stash still listed Out."""
    mine = roster(); hurt(mine[1], 1, 15, 3); mine[1].slot = "IR"
    assert run(mine, 3, 60, ir_slots=1) == []


def test_a_stash_espn_no_longer_calls_ir_eligible_must_be_activated():
    """ESPN flags the roster the moment the designation leaves the IR set; that, not a date, is the trigger."""
    mine = roster(); hurt(mine[1], 0.3, 15, 3, status="QUESTIONABLE"); mine[1].slot = "IR"
    (row,) = run(mine, 3, 60, ir_slots=1)
    assert row["verdict"] == "activate" and row["espn_status"] == "QUESTIONABLE" and "questionable" in row["why"][0]
    mine = roster(); hurt(mine[1], 0, 15, 3, status="ACTIVE"); mine[1].slot = "IR"
    (row,) = run(mine, 3, 60, ir_slots=1)
    assert row["verdict"] == "activate"


def test_a_sendable_package_that_ships_him_is_the_verdict():
    mine = roster(); hurt(mine[1], 4, 15, 3)
    trades = [{"sendable": True, "rival": "Them", "give": ["RB1"], "get": ["Star"]}, {"sendable": False, "rival": "X", "give": ["RB1"], "get": ["Y"]}]
    (row,) = run(mine, 3, 60, trades=trades)
    assert row["verdict"] == "trade" and row["trades"] == [{"rival": "Them", "get": ["Star"]}]


def test_out_this_week_only_still_gets_a_row_but_holds():
    mine = roster(); hurt(mine[6], 1, 15, 3)
    (row,) = run(mine, 3, 60, waivers=fa(1.0, pos="WR", slot="WR"))
    assert row["verdict"] == "hold" and row["return_week"] == 4


def test_one_ir_slot_goes_to_the_more_valuable_player_only():
    mine = roster(); hurt(mine[1], 4, 15, 3); hurt(mine[3], 2, 15, 3)  # RB1 15/g and RB3 10/g, one slot
    rows = {r["name"]: r["verdict"] for r in run(mine, 3, 60, ir_slots=1)}
    assert rows["RB1"] == "ir" and rows["RB3"] == "hold"


def test_one_week_out_does_not_take_an_open_ir_slot():
    mine = roster(); hurt(mine[6], 1, 15, 3)
    (row,) = run(mine, 3, 60, ir_slots=1)
    assert row["verdict"] == "hold" and row["ir_eligible"]


def test_ir_slot_goes_to_the_long_absence_not_the_better_player():
    mine = roster(); hurt(mine[1], 1, 15, 3); hurt(mine[4], 4, 15, 3, status="INJURY_RESERVE")  # RB1 out a week, RB4 on NFL IR
    rows = {r["name"]: r["verdict"] for r in run(mine, 3, 60, ir_slots=1)}
    assert rows == {"RB1": "hold", "RB4": "ir"}


def test_two_stashes_do_not_both_swap_with_the_same_occupant():
    mine = roster(); hurt(mine[1], 6, 15, 3); hurt(mine[2], 6, 15, 3)   # RB1 and RB2, both back week 9
    hurt(mine[9], 15, 15, 3); mine[9].slot = "IR"                          # TE2 on IR, done for the year
    rows = {r["name"]: r for r in run(mine, 3, 60, ir_slots=1)}
    assert rows["RB1"]["verdict"] == "ir" and rows["RB1"]["ir_occupant"] == "TE2"
    assert rows["RB2"]["verdict"] == "hold" and rows["RB2"]["ir_occupant"] is None


def _backup_out(mu, fa_vorp, weeks=4):
    """A bench RB at `mu`/g who would not start on return, out `weeks`, vs a pickup who would not start either."""
    mine = roster(); mine[4].mu = mine[4].mu_ros = mu; hurt(mine[4], weeks, 15, 3)
    starters = {p.espn_id for p in mine if p.name != "RB4"}
    w = [{"name": "FA", "pos": "RB", "slot": "RB", "delta_over_starter": -3.0, "vorp": fa_vorp, "streamer": False}]
    return run(mine, 3, 60, waivers=w, starters=starters, repl={"RB": 8.0})[0]


def test_a_backup_below_the_wire_is_dropped_for_a_pickup_above_it():
    row = _backup_out(5.0, 4.0)  # the Jonathon Brooks case: 5/g when back, replacement is 8
    assert row["hold_value"] == 0 and row["drop_value"] == pytest.approx(14.7, abs=0.1)
    assert row["verdict"] == "drop" and "FA" in row["why"][0] and row["best_fa"]["ppw"] == pytest.approx(1.0)


def test_a_backup_above_the_wire_is_held_over_a_marginal_pickup():
    row = _backup_out(9.5, 1.0)  # the Josh Jacobs case: clear of replacement (8) though behind every RB starter
    assert row["hold_value"] == pytest.approx(0.25 * 1.5 * 10.7, abs=0.1) and row["verdict"] == "hold"


def test_just_above_the_wire_is_a_hold_that_says_what_he_is_worth():
    row = _backup_out(8.5, 0.0)  # clears replacement by half a point, so not dead, and the pickup adds nothing
    assert row["verdict"] == "hold" and row["why"][0] == "worth 1 pts on return vs 0 from FA"


def test_below_the_wire_on_return_is_a_dead_spot_even_with_nothing_to_add():
    row = _backup_out(5.0, 0.0)  # 5/g when back, replacement is 8, no pickup worth anything
    assert row["verdict"] == "drop" and "dead roster spot" in row["why"][0]


def test_a_dead_spot_that_is_not_the_cheapest_cut_holds_and_names_the_cheaper_one():
    mine = roster(); mine[4].mu = mine[4].mu_ros = 5.0; hurt(mine[4], 4, 15, 3)   # RB4 dead weight, 4 weeks
    mine[9].mu = mine[9].mu_ros = 2.0                                             # TE2 at 2/g is cheaper still
    starters = {p.espn_id for p in mine if p.name not in ("RB4", "TE2")}
    (row,) = run(mine, 3, 60, starters=starters, repl={"RB": 8.0})
    assert row["verdict"] == "hold" and "TE2 is the cheaper drop" in row["why"][0]


def test_the_drop_row_ranks_the_cut_by_the_ledger_cost_not_mu_ros_alone():
    """The dead RB4 holds by `mu_ros` alone because TE2 is a hair cheaper; the market prices TE2 like a starter, so
    the checklist ledger would never cut him. The Drop row has to agree with the ledger (B6b)."""
    mine = roster(); mine[4].mu = mine[4].mu_ros = 5.0; hurt(mine[4], 4, 15, 3)   # RB4 dead weight, 3.67/wk netted
    mine[9].mu = mine[9].mu_ros = 3.0                                             # TE2 cheaper by mu_ros alone
    starters = {p.espn_id for p in mine if p.name not in ("RB4", "TE2")}
    (row,) = run(mine, 3, 60, starters=starters, repl={"RB": 8.0}, values={"10": {"redraft_value": 2400, "trend_30d": 0}})
    assert row["verdict"] == "drop" and "dead roster spot" in row["why"][0]


def test_the_drop_row_keeps_my_rb1_handcuff_over_a_dead_spot():
    mine = roster(); mine[4].mu = mine[4].mu_ros = 5.0; hurt(mine[4], 4, 15, 3)   # RB4 dead weight
    mine[3].mu = mine[3].mu_ros = 3.0                                             # RB3 cheaper by mu_ros, but he backs up RB1
    starters = {p.espn_id for p in mine if p.name not in ("RB3", "RB4", "TE2")}
    cuffs = [{"starter": "RB1", "handcuff": "RB3", "owner_team_id": 1, "est_value": 2.0}]
    (row,) = run(mine, 3, 60, starters=starters, repl={"RB": 8.0}, handcuffs=cuffs)
    assert row["verdict"] == "drop"
    (row,) = run(mine, 3, 60, starters=starters, repl={"RB": 8.0})
    assert row["verdict"] == "hold" and "RB3 is the cheaper drop" in row["why"][0]


# ---------- who fills the freed spot ----------

def depth_fa(name, pos="RB", score=1.0):
    return {"name": name, "pos": pos, "slot": pos, "delta_over_starter": -3.0, "vorp": -1.0, "score": score, "streamer": False}


def test_a_freed_spot_names_a_pickup_even_when_nobody_on_the_wire_beats_replacement():
    mine = roster(); hurt(mine[1], 15, 15, 3)  # RB1 done for the year, no IR slot: a drop, with no add on the row
    (row,) = run(mine, 3, 60, waivers=[depth_fa("Body A", score=2.0), depth_fa("Body B", score=5.0)])
    assert row["verdict"] == "drop" and "add" not in row  # who takes the spot is the checklist's call (B12)
    assert fill_spot("RB", ["RB", "RB/WR/TE"], [depth_fa("Body A", score=2.0), depth_fa("Body B", score=5.0)], [], set()) == \
        {"name": "Body B", "pos": "RB", "kind": "depth", "why": "best body on the wire, depth only"}


def test_a_free_agent_handcuff_beats_a_depth_body_for_the_freed_spot():
    cuffs = [{"starter": "RB2", "handcuff": "Backup", "owner_team_id": None, "est_value": 1.1},
             {"starter": "RB1", "handcuff": "Owned Guy", "owner_team_id": 4, "est_value": 3.0}]
    add = fill_spot("RB", ["RB", "RB/WR/TE"], [depth_fa("Body B", score=5.0)], cuffs, set())
    assert add["name"] == "Backup" and add["why"] == "handcuff for RB2"


def test_a_real_upgrade_still_comes_first_and_two_spots_get_two_names():
    cuffs = [{"starter": "RB3", "handcuff": "Backup", "owner_team_id": None, "est_value": 1.1}]
    wire = fa(1.5, name="Starter FA") + [depth_fa("Body B")]
    first = fill_spot("RB", ["RB", "RB/WR/TE"], wire, cuffs, set())
    assert first["name"] == "Starter FA" and first["kind"] == "upgrade"
    assert fill_spot("RB", ["RB", "RB/WR/TE"], wire, cuffs, {first["name"]})["name"] == "Backup"


def test_an_ir_swap_frees_nothing():
    mine = roster(); hurt(mine[1], 6, 15, 3)
    hurt(mine[9], 15, 15, 3); mine[9].slot = "IR"
    row = next(r for r in run(mine, 3, 60, ir_slots=1, waivers=[depth_fa("Body B")]) if r["name"] == "RB1")
    assert row["verdict"] == "ir" and row["ir_occupant"] == "TE2"


def test_an_open_spot_with_no_player_leaving_still_gets_a_name():
    cuffs = [{"starter": "RB1", "handcuff": "Backup", "owner_team_id": None, "est_value": 1.1}]
    assert fill_spot(None, None, [depth_fa("Body B")], cuffs, set())["name"] == "Backup"
    assert fill_spot(None, None, [depth_fa("Body B")], cuffs, {"Backup"})["name"] == "Body B"
    assert fill_spot(None, None, [], [], set()) is None


def test_a_dropped_backup_qb_is_replaced_by_the_best_skill_body_not_another_qb():
    pool = [dict(depth_fa("Some QB", pos="QB", score=1.5), mu_ros=8.0), dict(depth_fa("Better QB", pos="QB", score=1.5), mu_ros=16.0),
            dict(depth_fa("Skill WR", pos="WR", score=5.0), mu_ros=10.0)]
    assert fill_spot("QB", ["QB"], pool, [], set())["name"] == "Skill WR"
    tied = [dict(depth_fa("Low RB", score=1.5), mu_ros=5.0), dict(depth_fa("High RB", score=1.5), mu_ros=9.0)]
    assert fill_spot("RB", ["RB", "RB/WR/TE"], tied, [], set())["name"] == "High RB"


def test_depth_never_names_a_third_qb_kicker_or_dst():
    """Oct 20: two QBs on bye and the Drop row added a third as "depth only". A one-starter position holds two at most
    from depth; an upgrade (he would start) still goes through."""
    wire = [dict(depth_fa("Some QB", pos="QB", score=9.0), mu_ros=16.0), dict(depth_fa("Body RB", score=1.0), mu_ros=5.0)]
    assert fill_spot(None, None, wire, [], set(), {"QB": 2})["name"] == "Body RB"
    assert fill_spot(None, None, wire, [], set(), {"QB": 1})["name"] == "Some QB"
    assert fill_spot(None, None, [wire[0]], [], set(), {"QB": 2}) is None
    assert fill_spot(None, None, fa(1.5, name="Starting QB", pos="QB", slot="QB"), [], set(), {"QB": 2})["kind"] == "upgrade"


# ---------- a bouncing ESPN tag: just off IR, tagged Out again ----------

def test_a_player_who_just_came_off_ir_is_not_re_stashed_for_a_short_absence():
    """Daniels, Oct 3: activated Wednesday, Out again Saturday with a two-week guess. The stash rented a bench body
    for four days. Now a hold, with the bounce as the first reason."""
    mine = roster(); hurt(mine[1], 2, 15, 3)
    memory = {2: {"left_days": 3, "stashed": "2026-09-20", "added": []}}
    (row,) = run(mine, 3, 60, ir_slots=1, memory=memory)
    assert row["verdict"] == "hold"
    assert row["why"][0] == "came off IR 3 days ago and ESPN's tag is bouncing; not worth the round trip for ~2 wks"
    assert row["stash"] == memory[2]


def test_a_real_absence_or_an_old_exit_still_takes_the_slot():
    mine = roster(); hurt(mine[1], 4, 15, 3)
    (row,) = run(mine, 3, 60, ir_slots=1, memory={2: {"left_days": 3, "stashed": None, "added": []}})
    assert row["verdict"] == "ir"  # four weeks is a real absence, back he goes
    mine = roster(); hurt(mine[1], 2, 15, 3)
    (row,) = run(mine, 3, 60, ir_slots=1, memory={2: {"left_days": 20, "stashed": None, "added": []}})
    assert row["verdict"] == "ir"  # left the slot three weeks ago, that was a different injury
    (row,) = run(mine, 3, 60, ir_slots=1, memory={2: {"left_days": None, "stashed": None, "added": []}})
    assert row["verdict"] == "ir"  # never left it


def test_the_same_morning_he_comes_off_ir_counts_as_a_bounce():
    mine = roster(); hurt(mine[1], 2, 15, 3)
    (row,) = run(mine, 3, 60, ir_slots=1, memory={2: {"left_days": 0, "stashed": None, "added": []}})
    assert row["verdict"] == "hold" and row["why"][0].startswith("came off IR today")


def test_the_cheapest_cut_prices_a_qb3_at_a_tenth_of_his_points():
    """The Drop row and the ledger rank by the same number: a 15-a-game QB3 behind two healthy QBs is cheaper to cut
    than a 4-a-game TE2 (`depth_share`), and the hold row names him as the cheaper drop."""
    mine = roster() + [P(13, "QB2", "QB", 17), P(14, "QB3", "QB", 15)]
    hurt(mine[6], 4, 15, 3)  # WR2, four weeks
    starters = {p.espn_id for p in mine if p.weeks_out < 1 and p.name not in ("RB4", "TE2", "QB2", "QB3")}
    (row,) = run(mine, 3, 60, waivers=fa(6.0, pos="WR", slot="WR"), starters=starters)  # the pickup clears the hold margin
    assert row["verdict"] == "hold" and "QB3 is the cheaper drop" in row["why"][0]
    # in a superflex league the QB3 keeps his number and the TE2 is the cut
    sf = decide(mine, {"QB": 1, "OP": 1, "RB": 2, "WR": 2, "TE": 1, "RB/WR/TE": 1, "K": 1, "D/ST": 1}, 3, 15, REG, 60, 0,
                fa(6.0, pos="WR", slot="WR"), [], {}, starters, None, [], None)
    assert "TE2 is the cheaper drop" in sf[0]["why"][0]
