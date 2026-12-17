"""End-to-end over the synthetic demo league: analyze_league -> report.render, no network."""
from datetime import UTC, datetime

import pytest

from ff import demo, email_html, report
from ff.model.season import TITLE_RUN_MULT
from ff.packet import PACKET_VERSION, analyze_league

FakeXW = demo.FakeCrosswalk
make_snapshot = demo.make_snapshot


def test_end_to_end_synthetic(monkeypatch):
    monkeypatch.setattr("ff.packet.fantasycalc.by_espn_id", lambda **kw: {})
    snap = make_snapshot()
    blk = analyze_league(snap, FakeXW(), {}, {}, {}, {}, overrides=None, sims=300)
    assert blk["my_team_id"] == 1
    assert sum(len(v) for v in blk["lineup_win"]["slots"].values()) == 9
    assert blk["lineup_win"]["p_win"] is not None
    assert abs(sum(o["title_pct"] for o in blk["odds"].values()) - 100) < 2
    assert blk["waivers"] and all(w["bid"] <= blk["faab_remaining"] for w in blk["waivers"])
    assert blk["settings"]["ir_slots"] == 1 and blk["settings"]["reg_season_weeks"] == 14
    # the playoff-week weight the season pricing used for me: the settings' weeks, my odds times TITLE_RUN_MULT
    pw = blk["playoff_weight"]
    me = blk["odds"][str(blk["my_team_id"])]
    assert pw["weeks"] == blk["settings"]["playoff_weeks"] == [15, 16] and pw["playoff_pct"] == me["playoff_pct"]
    assert pw["weight"] == pytest.approx(TITLE_RUN_MULT * me["playoff_pct"] / 100, abs=1e-3) and pw["mult"] == TITLE_RUN_MULT
    md = "\n".join(report._detail_matchup(blk))
    assert ("playoff weeks 15-16 weighted ×" in md) == (abs(pw["weight"] - 1.0) >= 0.05)
    hurt = {r["name"]: r for r in blk["injuries"]}
    ir_guy = next(p for p in blk["roster"] if p["sources"]["espn_status"] == "INJURY_RESERVE")
    assert ir_guy["weeks_out"] == 4 and ir_guy["mu_ros"] < ir_guy["mu_ros_active"] and hurt[ir_guy["name"]]["verdict"] == "ir"
    assert any(x["kind"] == "injury" for x in report.todos(blk))
    packet = {"version": PACKET_VERSION, "generated": "2026-09-10T07:00:00", "season": 2026,
              "shared": {"injury_watchlist": [], "exposure": {}, "trending_adds": [], "usage_error": None, "unmatched_ids": []},
              "leagues": [blk]}
    md = report.render(packet)
    assert "Demo League" in md and "## Waivers" in md and "## League odds" in md and "Lineup" in md
    # incoming offer: evaluated, first in the checklist, outgoing listed separately
    inc = blk["incoming_trades"]
    by_id = {r["espn_id"]: r["name"] for r in snap["roster"]}
    offer = snap["pending_trades"][0]
    give, get = [by_id[i] for i in offer["give"]], [by_id[i] for i in offer["get"]]
    rival2, rival3 = snap["teams"][1]["name"], snap["teams"][2]["name"]
    assert len(inc) == 1 and inc[0]["verdict"] in ("accept", "decline", "counter") and inc[0]["rival"] == rival2
    assert inc[0]["give"] == give and inc[0]["get"] == get and "my_title_delta" in inc[0]
    assert len(blk["outgoing_trades"]) == 1 and blk["outgoing_trades"][0]["rival"] == rival3
    # the open offer is priced for the ledger (`ledger.offer_hold`): my lineup delta, and the scan's p(accept) when it built the same package
    out = blk["outgoing_trades"][0]
    assert isinstance(out["my_delta_ppw"], float) and "p_accept" in out and "price_error" not in out
    first = report.todos(blk)[0]
    assert first["kind"] == "trade_in" and f"{rival2} offers {get[0]} for your {give[0]}, {give[1]}" in first["text"]
    assert "## Incoming offers" in md and "Your open offers" in md
    short = report.render(packet, reads={"demo": {"reply": "thanks but no", "reply_to": rival2}}, only_incoming=True)
    assert short.startswith("# FF trade offer") and f"Reply to {rival2}" in short and "## Waivers" not in short
    # overrides flow through, including the season horizon into the research list
    done = {str(ir_guy["espn_id"]): {"weeks_out": "season", "note": "torn ACL"}}
    blk3 = analyze_league(snap, FakeXW(), {}, {}, {}, {}, overrides=done, sims=100)
    gone = next(p for p in blk3["roster"] if p["espn_id"] == ir_guy["espn_id"])
    assert gone["mu_ros"] == 0 and gone["return_week"] is None and gone["sources"]["weeks_out_source"] == "override"
    assert {r["verdict"] for r in blk3["injuries"] if r["espn_id"] == ir_guy["espn_id"]} == {"ir"}


def _starters(blk: dict, key: str) -> set[str]:
    return {name for names in blk[key]["slots"].values() for name in names}


def test_p_zero_override_sits_the_starter(monkeypatch):
    """A `p_zero` of 1.0 in overrides.json is a sit, not a note: this week's EV goes to zero, the player leaves both
    lineups and the card's lineup row, the EV-ordered roster puts him in the zero tail, and the horizon counts the game
    missed. (The old assertion ended in `or any(p_zero == 1.0)`, which the override itself made true, so an `ev` that
    ignored sit risk still passed.)"""
    monkeypatch.setattr("ff.packet.fantasycalc.by_espn_id", lambda **kw: {})
    snap = make_snapshot()
    base = analyze_league(snap, FakeXW(), {}, {}, {}, {}, overrides=None, sims=100)
    star = base["roster"][0]  # EV-ordered: the top healthy starter
    assert star["p_zero"] < 0.1 and star["name"] in _starters(base, "lineup_ev") & _starters(base, "lineup_win")
    base_lineup = next(x for x in report.todos(base) if x["kind"] == "lineup")
    assert f"{star['name']}: bench → " in base_lineup["text"]  # the demo benches him; the card says start him
    blk = analyze_league(snap, FakeXW(), {}, {}, {}, {}, overrides={str(star["espn_id"]): {"p_zero": 1.0}}, sims=100)
    me = next(p for p in blk["roster"] if p["espn_id"] == star["espn_id"])
    assert me["p_zero"] == 1.0 and me["ev"] == 0.0 and "llm:p_zero" in me["flags"]
    assert me["mu"] == star["mu"]  # sit risk, not a downgrade: the when-he-plays number is untouched
    assert me["weeks_out"] == 1.0 and me["return_week"] == blk["week"] + 1 and me["mu_ros"] < star["mu_ros"]
    assert me["name"] not in _starters(blk, "lineup_ev") | _starters(blk, "lineup_win")
    assert sum(len(v) for v in blk["lineup_win"]["slots"].values()) == 9  # the backup fills the slot
    assert all(p["ev"] == 0.0 for p in blk["roster"][blk["roster"].index(me):])
    lineup = next(x for x in report.todos(blk) if x["kind"] == "lineup")
    assert star["name"] not in lineup["text"] and f"{star['name']}: bench → " not in lineup["text"]


def test_two_bye_qbs_leave_the_slot_empty_and_the_header_counts_the_wire_body(monkeypatch):
    """B15: both my QBs on bye. The lineup leaves QB empty rather than seat a zero, the waiver table flags the best wire
    QB as a START NOW at QB, and `lineup_after` is the P(win) once he is in, which the card prints next to today's."""
    monkeypatch.setattr("ff.packet.fantasycalc.by_espn_id", lambda **kw: {})
    snap = make_snapshot()
    for r in snap["roster"]:
        if r["fantasy_team_id"] == 1 and r["pos"] == "QB":
            r["bye"] = True
    blk = analyze_league(snap, FakeXW(), {}, {}, {}, {}, overrides=None, sims=100)
    assert blk["lineup_win"]["slots"]["QB"] == [report.EMPTY_SLOT] and blk["lineup_ev"]["slots"]["QB"] == [report.EMPTY_SLOT]
    assert sum(len(v) for v in blk["lineup_win"]["slots"].values()) == 9  # the marker holds the seat
    top_qb = max((w for w in blk["waivers"] if w["pos"] == "QB"), key=lambda w: w["delta_week"])
    assert top_qb["week_slot"] == "QB" and 0.9 * top_qb["mu_week"] <= top_qb["delta_week"] <= top_qb["mu_week"]  # his whole EV
    after = blk["lineup_after"]
    assert after["adds"] == [top_qb["name"]] and after["p_win"] > blk["lineup_win"]["p_win"] + 0.01
    assert after["slots"]["QB"] == [top_qb["name"]]
    rows = {x["id"]: x for x in report.todos(blk)}
    assert [x["id"] for x in rows.values() if (x.get("add") or {}).get("name") == top_qb["name"]]  # a row adds him
    assert rows["lineup"]["moves"][-1].startswith("QB: nobody plays this week (") and " on bye)" in rows["lineup"]["moves"][-1]
    assert f"{top_qb['name']} once the add above is through" in rows["lineup"]["moves"][-1]
    assert not any(": QB → bench" in m or "bench → QB" in m for m in rows["lineup"]["moves"])
    assert "today, ~" in report.win_note(blk)


def _trade(rival: str, give: list[str], get: list[str], mine: float, theirs: float, **kw) -> dict:
    return {"rival": rival, "give": give, "get": get, "my_delta_ppw": mine, "their_delta_ppw": theirs, "sendable": theirs >= 0,
            "must_try": False, "pushed": None, "why": [], "drops": [], "accept_word": None, "p_accept": None,
            "after_line": None, "fallback": None, "rival_after": [], **kw}


def _trade_rows(blk: dict, trades: list[dict]) -> list[dict]:
    blk["trades"] = trades
    return [t for t in report.todos(blk) if t["kind"] == "trade"]


def test_card_lists_every_worth_sending_trade(monkeypatch):
    """The trade card: the one pushed package first, then sendable packages in scan order, `TRADE_ROWS` rows in all,
    and never a reach (a package only I like). Hand-built packages over the demo block, so each row's id, label and
    text is known before the card is rendered."""
    monkeypatch.setattr("ff.packet.fantasycalc.by_espn_id", lambda **kw: {})
    blk = analyze_league(make_snapshot(), FakeXW(), {}, {}, {}, {}, overrides=None, sims=100)
    assert report.TRADE_ROWS == 2
    reach = _trade("Bye Week Blues", ["Pat Reach"], ["Vic Target"], 4.0, -0.8)  # my biggest gain, but he loses
    fair = _trade("Sunday Scaries", ["Al Fair"], ["Bo Swap"], 1.1, 0.3)
    big = _trade("Ctrl+Alt+Delete Kelce", ["Cy Big"], ["Dee Star"], 2.6, 0.1, must_try=True, accept_word="he'd likely take it", p_accept=0.7)
    even = _trade("Bye Week Blues", ["Ed Even"], ["Fy Even"], 0.9, 0.0)
    rows = _trade_rows(blk, [reach, fair, big, even])
    assert [r["id"] for r in rows] == ["trade:dee-star", "trade:bo-swap"]  # pushed first, then scan order; `even` is over the cap
    assert [r["label"] for r in rows] == ["Trade (do this one)", "Trade (worth sending)"]
    assert [r["push"] for r in rows] == [True, False] and all(r["worth"] for r in rows)
    assert rows[0]["rival"] == "Ctrl+Alt+Delete Kelce" and rows[0]["give"] == ["Cy Big"] and rows[0]["get"] == ["Dee Star"]
    assert rows[0]["text"] == "offer Ctrl+Alt+Delete Kelce your Cy Big for Dee Star: +2.6/wk for you, +0.1 for them, he'd likely take it (70%)"
    assert rows[0]["detail"] == ["first ask: +2.6 pts/wk by the math; skip it with a reason and it stops"]
    assert rows[1]["text"] == "offer Sunday Scaries your Al Fair for Bo Swap: +1.1/wk for you, +0.3 for them" and rows[1]["detail"] == []
    assert rows[0]["p_accept"] == 0.7 and rows[1]["p_accept"] is None and rows[0]["drops"] == [] and rows[0]["warn"] == []
    # a neutral package reads "neutral for them"; with no push the sendable ones fill the card in scan order
    rows = _trade_rows(blk, [reach, even, fair])
    assert [r["id"] for r in rows] == ["trade:fy-even", "trade:bo-swap"] and not any(r["push"] for r in rows)
    assert rows[0]["text"] == "offer Bye Week Blues your Ed Even for Fy Even: +0.9/wk for you, neutral for them"
    # two packages the math flags: only the bigger gain is pushed, the other is demoted and not on the card this morning
    small = _trade("Sunday Scaries", ["Gus Small"], ["Hal Small"], 2.2, 0.2, must_try=True)
    rows = _trade_rows(blk, [fair, small, big])
    assert [(r["id"], r["push"]) for r in rows] == [("trade:dee-star", True), ("trade:bo-swap", False)]
    assert small["must_try"] is False and big["must_try"] is True
    # Claude's remembered push leads even when the math no longer calls it sendable, with his note and the day count
    held = _trade("Bye Week Blues", ["Ian Hold"], ["Jo Hold"], 1.4, -0.2, pushed={"source": "claude", "days": 3, "note": "he needs a QB"})
    rows = _trade_rows(blk, [fair, held])
    assert [(r["id"], r["label"], r["worth"]) for r in rows] == [("trade:jo-hold", "Trade (do this one)", False), ("trade:bo-swap", "Trade (worth sending)", True)]
    assert rows[0]["detail"][-1] == "asked 3 mornings running: he needs a QB; skip it with a reason and it stops"
    # nothing sendable: no trade row at all, not a "reach" row
    assert _trade_rows(blk, [reach]) == [] and _trade_rows(blk, []) == []


def test_every_scanned_candidate_says_whether_it_is_sendable_and_why_not(monkeypatch):
    """B16: `why_not` is set exactly when a package is not sendable, and the packet's title-odds re-sim gates it."""
    monkeypatch.setattr("ff.packet.fantasycalc.by_espn_id", lambda **kw: {})
    blk = analyze_league(make_snapshot(), FakeXW(), {}, {}, {}, {}, overrides=None, sims=100)
    assert blk["trades"] and any("my_title_delta" in t for t in blk["trades"][:3])
    for t in blk["trades"]:
        assert (t["why_not"] is None) == t["sendable"]
        if t.get("my_title_delta", 0.0) < 0:
            assert not t["sendable"] and "lowers my title odds" in t["why_not"]


def test_empty_offer_has_zero_title_delta(monkeypatch):
    """A3: trade and offer rows compare a re-sim against the baseline with common random numbers, so an offer that
    moves nobody reads 0.0 at any draw count; a re-sim on its own seed used to read up to +-1.5 title points."""
    monkeypatch.setattr("ff.packet.fantasycalc.by_espn_id", lambda **kw: {})
    snap = make_snapshot()
    null = {**snap["pending_trades"][0], "give": [], "get": []}
    snap["pending_trades"] = [null]
    for sims in (100, 300):
        blk = analyze_league(snap, FakeXW(), {}, {}, {}, {}, overrides=None, sims=sims)
        inc = blk["incoming_trades"]
        assert len(inc) == 1 and inc[0]["my_title_delta"] == 0.0 and inc[0]["their_title_delta"] == 0.0
        assert type(inc[0]["my_title_delta"]) is float


def _bench_best_rb(snap: dict, tid: int) -> tuple[dict, dict]:
    """Swap the rival's top RB to the bench and his fourth RB into the slot; returns (benched, promoted)."""
    rbs = sorted((r for r in snap["roster"] if r["fantasy_team_id"] == tid and r["pos"] == "RB"), key=lambda r: -r["proj_week"])
    best, scrub = rbs[0], rbs[-1]
    assert best["slot"] == "RB" and scrub["slot"] == "BE"
    best["slot"], scrub["slot"] = "BE", "RB"
    return best, scrub


def _fill_flex(snap: dict, tid: int) -> None:
    wr = sorted((r for r in snap["roster"] if r["fantasy_team_id"] == tid and r["pos"] == "WR" and r["slot"] == "BE"), key=lambda r: -r["proj_week"])[0]
    wr["slot"] = "RB/WR/TE"


def test_a_set_lineup_on_sunday_is_the_opponents_strength(monkeypatch):
    """A4: from Saturday on the rival's lineup is set and visible in each player's `slot`, so a rival who benched his
    best RB projects for less than the optimizer's guess; midweek, with a slot still open, the optimizer stands."""
    monkeypatch.setattr("ff.packet.fantasycalc.by_espn_id", lambda **kw: {})
    sunday, wednesday = datetime(2026, 10, 11, 14, tzinfo=UTC), datetime(2026, 10, 7, 14, tzinfo=UTC)
    snap = make_snapshot()
    opp = snap["matchups"][0]["away"]
    run = lambda s, now: analyze_league(s, FakeXW(), {}, {}, {}, {}, overrides=None, sims=100, now=now)
    full = run(snap, sunday)["opponent"]
    best, scrub = _bench_best_rb(snap, opp)
    benched = run(snap, sunday)["opponent"]
    assert benched["lineup"] == "set" and full["lineup"] == "set"
    drop = full["mu"] - benched["mu"]
    assert 0.5 * (best["proj_week"] - scrub["proj_week"]) < drop < 1.5 * (best["proj_week"] - scrub["proj_week"]), (full, benched)
    # midweek the flex is still empty (the demo never fills it), so the optimizer's lineup is the forecast
    mid = run(snap, wednesday)["opponent"]
    assert mid["lineup"] == "projected" and mid["mu"] > benched["mu"]
    # ...even when every starter slot is filled: on a Tuesday that is last week's lineup nobody has touched, so
    # "set" is a word for `LINEUP_SET_DAYS` only and midweek the optimizer's number stands (B17)
    _fill_flex(snap, opp)
    mid_full = run(snap, wednesday)["opponent"]
    assert mid_full["lineup"] == "projected" and mid_full["mu"] == mid["mu"]
    # fixtures and the demo pass no `now`: a complete lineup reads as set there, so nothing changes with the calendar
    assert run(snap, None)["opponent"]["lineup"] == "set"


def test_an_accepted_trade_is_applied_to_the_rosters_before_it_processes(monkeypatch):
    """Oct 13: the Hubbard trade was accepted Tuesday and processed Wednesday. Until then ESPN keeps the players on
    their old rosters, so the card named one of them as a claim's drop (ESPN refuses) and put another in Sunday's
    lineup. The packet now moves them up front: the incoming player is mine (on the bench, `pending_trade` "in"),
    the outgoing ones are gone from every row but the Accepted one, today's open spots are still today's bodies,
    and the spots the trade frees are listed with who fills them."""
    monkeypatch.setattr("ff.packet.fantasycalc.by_espn_id", lambda **kw: {})
    base_snap = make_snapshot()
    base = analyze_league(base_snap, FakeXW(), {}, {}, {}, {}, overrides=None, sims=100)
    snap = make_snapshot()
    by_id = {r["espn_id"]: r["name"] for r in snap["roster"]}
    out = snap["pending_trades"][1]
    extra = next(r["espn_id"] for r in snap["roster"] if r["fantasy_team_id"] == 1 and r["pos"] == "WR" and r["slot"] == "BE")
    out.update({"accepted": True, "process_ts": 1791986732413, "give": out["give"] + [extra]})  # a 2-for-1 I send
    give, get = [by_id[i] for i in out["give"]], [by_id[i] for i in out["get"]]
    blk = analyze_league(snap, FakeXW(), {}, {}, {}, {}, overrides=None, sims=100)
    names = {p["name"]: p for p in blk["roster"]}
    assert get[0] in names and names[get[0]]["pending_trade"] == "in" and names[get[0]]["slot"] == "BE"
    assert not any(n in names for n in give)
    assert blk["pending_moves"] == [{"id": "out-1", "in": get, "out": give, "process_ts": 1791986732413}]
    assert blk["open_spots"] == base["open_spots"] and blk["trade_spots_after"] == 1
    assert len(blk["trade_adds_after"]) == 1 and blk["trade_adds_after"][0]["name"] not in {a["name"] for a in blk["open_spot_adds"]}
    acc = [t for t in blk["outgoing_trades"] if t.get("accepted")]
    assert len(acc) == 1 and acc[0]["give"] == give and acc[0]["get"] == get and acc[0]["processes_iso"]
    assert len(blk["incoming_trades"]) == 1  # the other proposal is still an offer to rule on
    rows = report.todos(blk)
    sent = next(x for x in rows if x["kind"] == "sent")
    assert "is accepted, processes" in sent["text"] and "1 bench spot open then" in sent["text"]
    assert f"add {blk['trade_adds_after'][0]['name']}" in sent["text"]
    for x in rows:
        if x["kind"] != "sent":
            assert not any(n in x["text"] for n in give), (x["kind"], x["text"])
    # the rival's side: he has my two, not his one
    rival_rows = [p for p in snap["roster"] if p["fantasy_team_id"] == 3]
    assert rival_rows and blk["rival_needs"]  # his roster still prices (no crash on the moved bodies)


def test_the_packet_carries_the_leagues_clocks_and_a_claim_says_when_it_lands(monkeypatch):
    monkeypatch.setattr("ff.packet.fantasycalc.by_espn_id", lambda **kw: {})
    snap = make_snapshot()
    snap["settings"].update({"waiver_hours": 24, "waiver_process_days": ["MONDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"],
                             "trade_revision_hours": 24, "veto_votes": 4})
    claimed = snap["pending_claims"][0]["add_id"]   # the demo's claim in lands on ESPN's stamp, not the computed run
    claimable = next(r for r in snap["free_agents"] if r["pos"] in ("RB", "WR") and r["espn_id"] != claimed)
    claimable["waiver_status"] = "WAIVERS"
    now = datetime(2026, 9, 15, 14, 0, tzinfo=UTC)   # a Tuesday
    blk = analyze_league(snap, FakeXW(), {}, {}, {}, {}, overrides=None, sims=100, now=now)
    d = blk["deadlines"]
    assert d["waiver_run_source"] == "default" and d["waiver_run_word"] == "Wed 1:00 AM"
    assert d["offer_executes_word"] == "Wed 8:00 AM" and d["trade_review_hours"] == 24
    assert blk["settings"]["trade_revision_hours"] == 24 and blk["settings"]["waiver_process_days"][0] == "MONDAY"
    ws = [w for w in blk["waivers"] if w.get("on_waivers") and not w.get("claimed")]   # a claim I have in lands on ESPN's own stamp
    assert ws and all(w["lands"] == "Wed 1:00 AM" for w in ws)
    assert blk["incoming_trades"][0]["executes"] == "Wed 8:00 AM"
    md = "\n".join(report._detail_matchup(blk))
    assert "waivers run Wed 1:00 AM · a trade executes 24h after acceptance" in md
    # ESPN's own stamp wins when a claim is pending
    snap["waiver_run_ts"] = int(datetime(2026, 9, 16, 7, 0, tzinfo=UTC).timestamp() * 1000)
    blk2 = analyze_league(snap, FakeXW(), {}, {}, {}, {}, overrides=None, sims=100, now=now)
    assert blk2["deadlines"]["waiver_run_source"] == "espn" and blk2["deadlines"]["waiver_run_word"] == "Wed 1:00 AM"


def test_usage_reaches_the_rest_of_season_level_through_the_crosswalk(monkeypatch):
    """D1: `usage.signals` (gsis_id -> season opportunity) is matched through the crosswalk in `_projs` and moves
    `mu_ros` on the matched receiver and nobody else; the demo's FakeCrosswalk maps espn_id N to gsis `gN`."""
    snap = make_snapshot()
    star = next(p for p in snap["roster"] if p["fantasy_team_id"] == snap["my_team_id"] and p["pos"] == "WR")
    star["actual_season"], star["games_played"] = 80.0, 4
    base = analyze_league(snap, FakeXW(), {}, {}, {}, {}, overrides=None, sims=50)
    usage = {f"g{star['espn_id']}": {"flags": [], "games": 4, "ppg": 20.0, "xfp_pg": 16.0, "tgt_share": 0.26, "tgt_pg": 8.0, "carry_pg": 0.0}}
    blk = analyze_league(snap, FakeXW(), {}, {}, {}, usage, overrides=None, sims=50)
    mine = {p["espn_id"]: p for p in base["roster"]}
    moved = {p["espn_id"]: p for p in blk["roster"]}
    assert moved[star["espn_id"]]["mu_ros"] < mine[star["espn_id"]]["mu_ros"]
    from ff.model.projections import OPPORTUNITY_WEIGHT
    assert moved[star["espn_id"]]["sources"]["opp_mult"] == pytest.approx(1 - 0.2 * OPPORTUNITY_WEIGHT["WR"], abs=0.001)
    assert moved[star["espn_id"]]["usage"]["tgt_share"] == 0.26   # the usage cell still renders from the same dict
    others = [eid for eid in mine if eid != star["espn_id"]]
    assert all(moved[e]["mu_ros"] == mine[e]["mu_ros"] for e in others)


def test_the_opponent_factor_reaches_this_weeks_number_through_the_scoreboards_opponent(monkeypatch):
    """D10 step 2: `analyze_league` hands `_projs` the defense table keyed by nflverse team and position; a player's
    opponent is the scoreboard line's `opp` (ESPN's abbreviation, LAR -> LA), so the demo QB facing the Rams reads
    their QB factor on `sources.def_mult` and `mu`, this week only, and nobody else moves."""
    from ff.model import projections
    monkeypatch.setattr(projections, "OPPONENT_K", {"QB": 0.2, "RB": 0.25, "WR": 0.1, "TE": 0.2})
    snap = make_snapshot()
    qb = next(p for p in snap["roster"] if p["fantasy_team_id"] == snap["my_team_id"] and p["pos"] == "QB")
    line = {"opp": "LAR", "home": True, "implied": None, "spread": None, "total": None, "kickoff": None, "indoor": False}
    lines = {qb["team"]: line}
    defense = {("LA", "QB"): {"factor": 1.4, "games": 6, "raw": 1.3, "allowed_pg": 24.0},
               ("LA", "RB"): {"factor": 0.5, "games": 6, "raw": 0.6, "allowed_pg": 12.0}}
    base = analyze_league(snap, FakeXW(), {}, {}, {}, {}, overrides=None, sims=50, lines=lines)
    blk = analyze_league(snap, FakeXW(), {}, {}, {}, {}, overrides=None, sims=50, lines=lines, defense=defense)
    mine = {p["espn_id"]: p for p in base["roster"]}
    moved = {p["espn_id"]: p for p in blk["roster"]}
    assert moved[qb["espn_id"]]["sources"]["def_mult"] == 1.08 and moved[qb["espn_id"]]["sources"]["def_factor"] == 1.4
    assert moved[qb["espn_id"]]["mu"] == pytest.approx(mine[qb["espn_id"]]["mu"] * 1.08, abs=0.02)
    assert moved[qb["espn_id"]]["mu_ros"] == mine[qb["espn_id"]]["mu_ros"] and "def:x1.08" in moved[qb["espn_id"]]["flags"]
    others = [eid for eid in mine if eid != qb["espn_id"] and mine[eid]["team"] != qb["team"]]
    assert others and all(moved[e]["mu"] == mine[e]["mu"] and moved[e]["sources"]["def_mult"] == 1.0 for e in others)
    # the RB on the same team faces the same defense at his own position's factor: a stingy run defense, held to the cap
    rb = next((p for p in blk["roster"] if p["team"] == qb["team"] and p["pos"] == "RB"), None)
    if rb is not None:
        assert rb["sources"]["def_mult"] == 0.9


def test_the_claims_i_have_in_mark_the_wire_and_ride_the_block(monkeypatch):
    """B20: `espn.pending_claims` ids come in on the snapshot; `packet.pending_claims` names them, marks (or adds) the
    waiver row with ESPN's own landing clock, keeps the claimed bodies out of the open-spot adds, and the card prints
    each claim once with nothing else naming the body or the drop."""
    monkeypatch.setattr("ff.packet.fantasycalc.by_espn_id", lambda **kw: {})
    snap = make_snapshot()
    snap.pop("pending_claims")
    base = analyze_league(snap, FakeXW(), {}, {}, {}, {}, overrides=None, sims=50)
    ranked = base["waivers"][0]
    unranked = next(fa for fa in snap["free_agents"] if fa["espn_id"] not in {w["espn_id"] for w in base["waivers"]})
    run = int(datetime(2026, 10, 7, 7, 0, tzinfo=UTC).timestamp() * 1000)   # Wed 03:00 ET
    snap["pending_claims"] = [
        {"id": "c1", "add_id": ranked["espn_id"], "drop_id": 104, "bid": 9, "process_ts": run, "proposed_ts": run - 3600_000, "status": "PENDING", "scoring_period": 5},
        {"id": "c2", "add_id": unranked["espn_id"], "drop_id": None, "bid": 3, "process_ts": run, "proposed_ts": run - 3600_000, "status": "PENDING", "scoring_period": 5},
    ]
    blk = analyze_league(snap, FakeXW(), {}, {}, {}, {}, overrides=None, sims=50)
    claims = blk["pending_claims"]
    assert [c["add"] for c in claims] == [ranked["name"], unranked["name"]]
    assert claims[0]["drop"] == "Malik Okafor" and claims[0]["bid"] == 9 and claims[0]["lands"] == "Wed 1:00 AM" and claims[0]["lands_ts"] == run
    assert claims[1]["drop"] is None and claims[1]["add_pos"] == unranked["pos"]
    w1 = next(w for w in blk["waivers"] if w["name"] == ranked["name"])
    assert w1["claimed"] == {"id": "c1", "bid": 9, "drop": "Malik Okafor", "drop_id": 104, "status": "PENDING"}
    assert w1["on_waivers"] is True and w1["lands"] == "Wed 1:00 AM" and w1["delta_week"] == ranked["delta_week"]
    w2 = next(w for w in blk["waivers"] if w["name"] == unranked["name"])
    assert w2["claimed"]["drop"] is None and w2["delta_week"] == 0.0 and w2["mu_ros"] is not None and w2["on_waivers"] is True
    # the claim into the one open spot has it: no open-spot add, and neither claimed body is anyone's depth
    assert base["open_spots"] == 1 and len(base["open_spot_adds"]) == 1
    assert blk["open_spots"] == 1 and blk["open_spot_adds"] == []
    rows = report.todos(blk)
    claim_rows = [x for x in rows if x.get("claimed")]
    assert [x["add"]["name"] for x in claim_rows] == [ranked["name"], unranked["name"]]
    assert all(x["label"] == "Waiver (claim in)" and x["text"].startswith("claim in: ") for x in claim_rows)
    for name in (ranked["name"], unranked["name"], "Malik Okafor"):
        assert [x["id"] for x in rows if name in report.row_adds(x) or x.get("drop") == name] == [f"waiver:{report.slug(x['add']['name'])}" for x in claim_rows if x["add"]["name"] == name or x.get("drop") == name]
    assert report.card_lint(blk) == []
    # a claimed body below the wire pull's depth keeps the name the snapshot gave him
    snap["pending_claims"] = [{"id": "c3", "add_id": 999999, "add_name": "Nobody Famous", "add_pos": "WR", "add_team": "GB", "drop_id": None,
                              "bid": 1, "process_ts": run, "proposed_ts": run, "status": "PENDING", "scoring_period": 5}]
    blk3 = analyze_league(snap, FakeXW(), {}, {}, {}, {}, overrides=None, sims=50)
    assert blk3["pending_claims"][0]["add"] == "Nobody Famous"
    row = next(x for x in report.todos(blk3) if x.get("claimed"))
    assert row["text"] == "claim in: Nobody Famous (WR) ($1), lands Wed 1:00 AM"


def _playoffs(matchups: list[tuple[int, int | None, str]]) -> dict:
    snap = make_snapshot()
    snap["week"] = 15
    snap["matchups"] = [{"home": h, "away": a, "home_score": 0.0, "away_score": 0, "tier": t} for h, a, t in matchups]
    return snap


def _card(blk: dict) -> tuple[str, str]:
    packet = {"version": PACKET_VERSION, "generated": "2026-12-15T07:00:00", "season": 2026, "leagues": [blk],
              "shared": {"injury_watchlist": [], "injured": [], "exposure": {}, "trending_adds": [], "usage_error": None, "unmatched_ids": []}}
    return report.render(packet), email_html.render_email(packet)


def test_a_playoff_bye_spends_nothing_on_this_week(monkeypatch):
    """2026-12-15: on a first-round bye the card said to claim a kicker for +1.9 and reorder the lineup, "vs None"."""
    monkeypatch.setattr("ff.packet.fantasycalc.by_espn_id", lambda **kw: {})
    W = "WINNERS_BRACKET"
    blk = analyze_league(_playoffs([(1, None, W), (2, 3, W), (4, 5, "LOSERS_CONSOLATION_LADDER")]), FakeXW(), {}, {}, {}, {}, sims=200)
    assert blk["playoff_status"] == "bye" and blk["idle"] is True
    # the same card with a game to play does carry one-week rows, so the bye is what removes them
    streamer = {**blk["waivers"][0], "name": "Wire Kicker", "pos": "K", "streamer": True, "delta_week": 5.0, "claimed": False}
    blk["waivers"] = [streamer]
    assert any(x["kind"] in ("stream", "cover") for x in report.todos({**blk, "idle": False}))
    rows = report.todos(blk)
    assert not [x for x in rows if x["kind"] in ("stream", "cover") or x["id"] == "waiver:wire-kicker"]
    assert next(x for x in rows if x["kind"] == "lineup")["text"] == "no game this week, nothing to set"
    assert not [w for w in report.card_lint(blk) if "seats" in w]
    for out in _card(blk):
        assert "playoff bye this week" in out and "vs None" not in out and "TBD" not in out
    me = blk["odds"]["1"]
    assert me["playoff_pct"] == 100.0 and me["title_pct"] > 0 and blk["odds"]["4"]["title_pct"] == 0.0


def test_knocked_out_of_the_playoffs_reads_as_out(monkeypatch):
    """Every week left weighs nothing to me then: the pricing has to survive it and the odds have to say it."""
    monkeypatch.setattr("ff.packet.fantasycalc.by_espn_id", lambda **kw: {})
    W, C = "WINNERS_BRACKET", "WINNERS_CONSOLATION_LADDER"
    blk = analyze_league(_playoffs([(2, 3, W), (4, 5, W), (1, 6, C)]), FakeXW(), {}, {}, {}, {}, sims=200)
    assert blk["playoff_status"] == "out" and blk["idle"] is False
    assert blk["odds"]["1"]["playoff_pct"] == blk["odds"]["1"]["title_pct"] == 0.0
    for out in _card(blk):
        assert "out of the playoffs, vs " in out
    gone = analyze_league(_playoffs([(2, 3, W), (4, 5, W), (1, None, C)]), FakeXW(), {}, {}, {}, {}, sims=100)
    assert gone["idle"] is True and "no game this week" in _card(gone)[0]


def test_knocked_out_the_card_is_the_lineup_and_nothing_to_claim(monkeypatch):
    """A consolation team still got "swap in this kicker" (2026-12-16): nothing left there is worth a claim."""
    monkeypatch.setattr("ff.packet.fantasycalc.by_espn_id", lambda **kw: {})
    W, C = "WINNERS_BRACKET", "WINNERS_CONSOLATION_LADDER"
    blk = analyze_league(_playoffs([(2, 3, W), (4, 5, W), (1, 6, C)]), FakeXW(), {}, {}, {}, {}, sims=100)
    blk["waivers"] = [{**blk["waivers"][0], "name": "Wire Kicker", "pos": "K", "streamer": True, "delta_week": 5.0, "claimed": False}]
    assert any(x["kind"] in ("stream", "cover") for x in report.todos({**blk, "playoff_status": "alive"}))
    rows = report.todos(blk)
    assert [x["kind"] for x in rows] == ["trade_in", "lineup"]   # the fixture's open offer still wants an answer
    rows = rows[1:]
    assert "out of the playoffs" in rows[0]["detail"][-1]


def test_a_one_week_injury_on_a_bye_costs_nothing(monkeypatch):
    """The bye week weighs nothing, so a starter out only this week keeps his full rest-of-season number."""
    monkeypatch.setattr("ff.packet.fantasycalc.by_espn_id", lambda **kw: {})
    W = "WINNERS_BRACKET"
    snap = _playoffs([(1, None, W), (2, 3, W)])
    snap["settings"]["matchup_periods"] = {w: [w] for w in range(1, 18)}
    hurt = next(r for r in snap["roster"] if r["fantasy_team_id"] == 1 and r["pos"] == "WR")
    hurt["injury_status"] = "OUT"
    blk = analyze_league(snap, FakeXW(), {}, {}, {}, {}, sims=200)
    p = next(r for r in blk["roster"] if r["espn_id"] == hurt["espn_id"])
    assert p["weeks_out"] == 1 and p["mu_ros"] == p["mu_ros_active"] > 0
    by = blk["playoff_weight"]["by_week"]
    assert by["15"] == 0.0 and by["16"] == 1.5 and "15 ×0.0, 16 ×1.5" in report.playoff_weight_note(blk)


def test_the_regular_season_has_no_bracket(monkeypatch):
    monkeypatch.setattr("ff.packet.fantasycalc.by_espn_id", lambda **kw: {})
    blk = analyze_league(make_snapshot(), FakeXW(), {}, {}, {}, {}, sims=100)
    assert blk["playoff_status"] is None and blk["idle"] is False
