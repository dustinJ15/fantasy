from ff.model.sim import byes_for, simulate


def test_sim_favors_strong_team():
    ids = [1, 2, 3, 4]
    rec = {t: (0, 0, 0.0) for t in ids}
    strength = {1: (130, 200), 2: (100, 200), 3: (100, 200), 4: (100, 200)}
    remaining = [[(1, 2), (3, 4)], [(1, 3), (2, 4)], [(1, 4), (2, 3)]] * 3
    r = simulate(ids, rec, strength, remaining, playoff_teams=2, playoff_rounds=1, n=500)
    assert r[1]["playoff_pct"] > 90 and r[1]["title_pct"] > r[2]["title_pct"]
    assert abs(sum(v["title_pct"] for v in r.values()) - 100) < 1.0


def test_four_identical_teams_split_the_odds_evenly():
    """Nothing in the sim may favour a seat: not the home/away column, the lexsort tiebreak, the bracket's pop(0)/pop(-1)
    pairing or the seed-order reseeding. Four equal teams on a round robin each sit near 25% for the title. n=4000 puts
    the standard error of a 25% share at 0.7pp, so 3pp is over four sigma; the seed is fixed, so the run is repeatable."""
    ids = [11, 12, 13, 14]
    rec = {t: (0, 0, 0.0) for t in ids}
    strength = {t: (100, 200) for t in ids}
    remaining = [[(11, 12), (13, 14)], [(11, 13), (12, 14)], [(11, 14), (12, 13)]] * 3
    r = simulate(ids, rec, strength, remaining, playoff_teams=2, playoff_rounds=1, n=4000, seed=7)
    for t in ids:
        assert abs(r[t]["title_pct"] - 25) < 3.0, (t, r[t])
        assert abs(r[t]["playoff_pct"] - 50) < 3.0, (t, r[t])
        assert abs(r[t]["exp_wins"] - 4.5) < 0.1, (t, r[t])
    assert abs(sum(v["title_pct"] for v in r.values()) - 100) < 1.0
    # a four-team bracket: every seat is in, two rounds, and the title is still a quarter each
    r4 = simulate(ids, rec, strength, remaining, playoff_teams=4, playoff_rounds=2, n=4000, seed=7)
    for t in ids:
        assert r4[t]["playoff_pct"] == 100.0 and abs(r4[t]["title_pct"] - 25) < 3.0, (t, r4[t])


def test_every_seed_of_a_seven_team_bracket_can_win_it():
    """Byes used to exist only for a six-team field: with seven, the 4 seed fell out of the pairing and read 0.0%."""
    assert [byes_for(k) for k in (2, 4, 5, 6, 7, 8)] == [0, 0, 3, 2, 1, 0]
    ids = list(range(1, 9))
    rec = {t: (20 - t, t, 0.0) for t in ids}   # the seeds are the ids; team 8 misses
    r = simulate(ids, rec, {t: (100, 200) for t in ids}, [], playoff_teams=7, playoff_rounds=3, n=4000)
    assert abs(r[1]["title_pct"] - 25) < 3.0   # the bye: two games to win instead of three
    for t in range(2, 8):
        assert abs(r[t]["title_pct"] - 12.5) < 3.0, (t, r[t])
    assert r[8]["title_pct"] == 0.0


def test_a_live_bracket_is_played_as_it_stands():
    """Week 16: the records still seed team 5 first, but he lost last week and is not in the bracket."""
    ids = [1, 2, 3, 4, 5]
    rec = {1: (8, 6, 0.0), 2: (7, 7, 0.0), 3: (7, 7, 0.0), 4: (6, 8, 0.0), 5: (14, 0, 0.0)}
    strength = {t: (100, 200) for t in ids}
    r = simulate(ids, rec, strength, [], playoff_teams=4, playoff_rounds=3, n=4000, bracket=[(1, 4), (2, 3)])
    assert r[5]["title_pct"] == r[5]["playoff_pct"] == 0.0
    assert all(r[t]["playoff_pct"] == 100.0 and abs(r[t]["title_pct"] - 25) < 3.0 for t in (1, 2, 3, 4))
    # a bye is a round not played, and the bye meets the neighbor's winner
    b = simulate(ids, rec, strength, [], playoff_teams=4, playoff_rounds=3, n=4000, bracket=[(1, None), (2, 3)])
    assert abs(b[1]["title_pct"] - 50) < 3.0 and abs(b[2]["title_pct"] - 25) < 3.0


def test_the_bracket_says_how_likely_each_round_is_played():
    """A bye round is not played, the round after it is certain, and the final waits on the semi."""
    ids = [1, 2, 3, 4, 5]
    rec = {t: (8, 6, 0.0) for t in ids}
    r = simulate(ids, rec, {t: (100, 200) for t in ids}, [], playoff_teams=4, playoff_rounds=3, n=4000,
                 bracket=[(1, None), (2, 3), (4, None), (5, None)])
    assert r[1]["play_pct"][:2] == [0.0, 100.0] and abs(r[1]["play_pct"][2] - 50) < 3.0
    assert r[2]["play_pct"][0] == 100.0 and abs(r[2]["play_pct"][1] - 50) < 3.0 and abs(r[2]["play_pct"][2] - 25) < 3.0


def test_a_lead_this_week_moves_the_title_odds_and_only_this_round():
    ids = [1, 2, 3, 4]
    rec = {t: (8, 6, 0.0) for t in ids}
    kw = dict(playoff_teams=4, playoff_rounds=2, n=4000, bracket=[(1, 4), (2, 3)])
    even = simulate(ids, rec, {t: (100, 200) for t in ids}, [], **kw)
    up = simulate(ids, rec, {t: (100, 200) for t in ids}, [], this_week={1: (140, 10), 4: (90, 10)}, **kw)
    assert abs(even[1]["title_pct"] - 25) < 3.0
    assert up[4]["title_pct"] == 0.0 and up[1]["play_pct"] == [100.0, 100.0] and abs(up[1]["title_pct"] - 50) < 3.0
