"""One alert per trade offer (C8, 2026-12-16): the routine records what it emailed, the poller and a second run skip it."""
import importlib.util
import json
from pathlib import Path

from tests.test_projlog_push import SKIPS, Scratch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("trade_alerts", ROOT / "scripts" / "trade_alerts.py")
alerts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(alerts)

NOW = 1_800_000_000
A = {"id": "aaa-1", "proposed_ts": (NOW - 3 * 3600) * 1000}
B = {"id": "bbb-2", "proposed_ts": (NOW - 5 * 60) * 1000}


def test_an_emailed_offer_is_skipped_and_one_the_doorbell_missed_still_fires(tmp_path):
    assert alerts.unalerted([A, B], tmp_path, now=NOW) == [A, B]   # nothing on record: a run that died first included
    assert alerts.record([A], tmp_path / "alerted") == 1
    assert alerts.unalerted([A, B], tmp_path / "alerted", now=NOW) == [B]


def test_the_poller_skips_its_own_fires_and_leaves_a_fresh_offer_to_the_doorbell(tmp_path):
    assert alerts.unalerted([A, B], tmp_path, fired={"aaa-1"}, now=NOW) == [B]
    assert alerts.unalerted([A, B], tmp_path, grace_min=30, now=NOW) == [A]
    assert alerts.unalerted([B], tmp_path, grace_min=30, now=NOW + 3 * 3600) == [B]   # the next poll takes it
    assert alerts.unalerted([{"id": "c"}, {}], tmp_path, grace_min=30, now=NOW) == [{"id": "c"}, {}]


def test_the_command_line_prints_json_alone_on_stdout(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "offers.json").write_text(json.dumps([A, B]))
    (tmp_path / "seen.txt").write_text("bbb-2\n")
    alerts.main(["new", "offers.json", "--fired", "seen.txt"])
    assert json.loads(capsys.readouterr().out) == [A]
    alerts.main(["record", "offers.json"])
    capsys.readouterr()
    alerts.main(["new", "offers.json", "--fired", "absent.txt"])
    assert json.loads(capsys.readouterr().out) == []


def test_the_trade_run_pushes_its_records_and_not_its_stale_copy_of_the_rest(tmp_path):
    s = Scratch(tmp_path)
    s.script("--restore")
    alerts.record([A], s.clone / "data/projlog/alerted")
    (s.clone / SKIPS).write_text("stale\n")
    before = s.remote_git("show", f"projlog:{SKIPS}")
    s.env["PROJLOG_ONLY"] = "data/projlog/alerted"
    r = s.script("trade alert")
    assert r.returncode == 0, r.stderr
    assert s.remote_git("show", f"projlog:{SKIPS}") == before
    assert s.remote_git("ls-tree", "--name-only", "projlog", "data/projlog/alerted/") == "data/projlog/alerted/aaa-1"
    s.env["PROJLOG_ONLY"] = "data/projlog/../.."
    assert s.script("no").returncode == 1


def test_skill_and_workflow_use_the_record():
    skill = (ROOT / ".claude/skills/trade-offer/SKILL.md").read_text()
    assert skill.index("ff email offer.md") < skill.index("trade_alerts.py record offers.json") < skill.index("PROJLOG_ONLY=data/projlog/alerted")
    wf = (ROOT / ".github/workflows/trade-poll.yml").read_text()
    assert wf.index("projlog_push.sh --restore") < wf.index("trade_alerts.py new all.json") < wf.index("/fire")
