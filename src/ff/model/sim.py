"""Monte Carlo rest-of-season simulation -> playoff and title odds."""
from __future__ import annotations

import numpy as np


def byes_for(field: int) -> int:
    """Teams that sit out the round so the next one is a power of two: 0 for 4 or 8, 2 for 6, 1 for 7."""
    return (1 << (field - 1).bit_length()) - field if field > 1 else 0


def _play_bracket(rng: np.random.Generator, idx: dict[int, int], mu: np.ndarray, sd: np.ndarray, wins: np.ndarray,
                  bracket: list[tuple[int, int | None]], n: int,
                  this_week: dict[int, tuple[float, float]] | None = None) -> dict[int, dict]:
    """The live bracket to a champion, `n` times. Every round draws one score per team whoever is left, so two runs on
    one seed stay on common random numbers. `this_week` is the (mu, var) of the lineups in this round's games, points
    already banked included; the later rounds run on the season strengths."""
    rows = np.arange(n)
    plays: list[np.ndarray] = []   # per round, the share of runs each team has a game in
    now = this_week or {}
    mu_r = np.array([now[t][0] if t in now else mu[i] for t, i in idx.items()])
    sd_r = np.array([max(now[t][1], 0.01) ** 0.5 if t in now else sd[i] for t, i in idx.items()])
    alive = [(np.full(n, idx[h]), None if a is None else np.full(n, idx[a])) for h, a in bracket]
    while True:
        scores = rng.normal(mu_r, sd_r, size=(n, len(mu)))
        mu_r, sd_r = mu, sd
        plays.append(sum((np.bincount(side, minlength=len(mu)) for g in alive if g[1] is not None for side in g), np.zeros(len(mu))) / n)
        won = [h if a is None else np.where(scores[rows, h] > scores[rows, a], h, a) for h, a in alive]
        if len(won) == 1:
            break
        alive = [(won[i], won[i + 1] if i + 1 < len(won) else None) for i in range(0, len(won), 2)]
    champ = np.bincount(won[0], minlength=len(mu))
    still_in = {t for game in bracket for t in game if t is not None}
    return {t: {"playoff_pct": 100.0 if t in still_in else 0.0, "title_pct": round(100 * champ[i] / n, 1),
                "exp_wins": round(float(wins[:, i].mean()), 2), "play_pct": [round(100 * float(r[i]), 1) for r in plays]}
            for t, i in idx.items()}


def simulate(team_ids: list[int], records: dict[int, tuple[int, int, float]], strength: dict[int, tuple[float, float]],
             remaining: list[list[tuple[int, int]]], playoff_teams: int, playoff_rounds: int, n: int = 4000, seed: int = 7,
             bracket: list[tuple[int, int | None]] | None = None,
             this_week: dict[int, tuple[float, float]] | None = None) -> dict[int, dict]:
    """
    records: team -> (wins, losses, points_for)
    strength: team -> (mu, var) weekly optimal-lineup distribution
    remaining: per remaining week, list of (home, away) pairs
    bracket: once the playoffs are on, this round's winners-bracket games in bracket order, (team, None) for a bye. It
    is played as it stands, neighbors meeting next round (ESPN's fixed bracket): a team not in it is out, so its
    playoff_pct (the odds of playing the playoff weeks left) and title_pct are 0. Left out, the seeds are simulated.
    this_week: with a bracket, team -> (mu, var) of this round's actual lineups (`_play_bracket`)
    Returns team -> {playoff_pct, title_pct, exp_wins}, and with a bracket `play_pct`: per round from this one on, the
    odds he has a game in it (0 on a bye, 100 the round after, then his odds of getting there)
    """
    rng = np.random.default_rng(seed)
    idx = {t: i for i, t in enumerate(team_ids)}
    T = len(team_ids)
    mu = np.array([strength[t][0] for t in team_ids])
    sd = np.sqrt(np.array([max(strength[t][1], 1.0) for t in team_ids]))
    wins = np.tile(np.array([records[t][0] for t in team_ids], dtype=float), (n, 1))
    pf = np.tile(np.array([records[t][2] for t in team_ids], dtype=float), (n, 1))

    for week in remaining:
        scores = rng.normal(mu, sd, size=(n, T))
        pf += scores
        for h, a in week:
            if a is None or h is None:
                continue
            hi, ai = idx[h], idx[a]
            hw = scores[:, hi] > scores[:, ai]
            wins[:, hi] += hw
            wins[:, ai] += ~hw

    if bracket:
        return _play_bracket(rng, idx, mu, sd, wins, bracket, n, this_week)

    # Seed by wins then points-for
    order = np.lexsort((-pf, -wins), axis=1)  # shape (n, T), best first
    made = np.zeros((n, T), dtype=bool)
    for s in range(playoff_teams):
        made[np.arange(n), order[:, s]] = True

    # Playoff bracket: reseed each round, 1 vs last, etc. The top seeds sit out round one when the
    # field is not a power of two: 2 byes for 6 teams, 1 for 7 (the 4 seed used to vanish from a 7-team bracket).
    champ = np.zeros(T)
    for i in range(n):
        alive = list(order[i, :playoff_teams])
        for _ in range(playoff_rounds):
            if len(alive) == 1:
                break
            n_byes = byes_for(len(alive))
            byes, alive = alive[:n_byes], alive[n_byes:]
            nxt = []
            while len(alive) >= 2:
                a, b = alive.pop(0), alive.pop(-1)
                sa, sb = rng.normal(mu[a], sd[a]), rng.normal(mu[b], sd[b])
                nxt.append(a if sa > sb else b)
            alive = byes + sorted(nxt, key=lambda t: list(order[i]).index(t))
        if alive:
            champ[alive[0]] += 1

    return {t: {"playoff_pct": round(100 * made[:, i].mean(), 1), "title_pct": round(100 * champ[i] / n, 1),
                "exp_wins": round(float(wins[:, i].mean()), 2)} for t, i in idx.items()}
