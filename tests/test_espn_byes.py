"""A playoff bye through the real `espn_api` Matchup: ESPN sends one side, and the class leaves `away_team` unset."""
from types import SimpleNamespace

from espn_api.football.matchup import Matchup

from ff.sources import espn


def test_snapshot_survives_a_bye_matchup(monkeypatch):
    bye = Matchup({"home": {"teamId": 1, "totalPoints": 0.0}, "playoffTierType": "WINNERS_BRACKET"})
    game = Matchup({"home": {"teamId": 2, "totalPoints": 0.0}, "away": {"teamId": 3, "totalPoints": 0.0}, "playoffTierType": "WINNERS_BRACKET"})
    bye.home_team = SimpleNamespace(team_id=1)
    game.home_team, game.away_team = SimpleNamespace(team_id=2), SimpleNamespace(team_id=3)
    assert not hasattr(bye, "away_team")
    rows = espn.matchup_rows([bye, game])
    assert [(r["home"], r["away"], r["tier"]) for r in rows] == [(1, None, "WINNERS_BRACKET"), (2, 3, "WINNERS_BRACKET")]
