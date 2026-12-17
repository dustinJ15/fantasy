"""Which trade offers Dustin has already been emailed about (TODO C8, 2026-12-16).

Two things fire the trade-offer routine: the Gmail doorbell, within two minutes, and the trade-poll workflow, hours
later. The poller used to know only its own fires, so one offer brought two emails. Now the routine records each offer
id after the email has gone out, one empty file per id under data/projlog/alerted/ on the `projlog` branch, and both
the poller and the next routine run skip the ids on record. A run that fails before its email records nothing, so the
poller still fires for it. One file per id, so two runs at once never overwrite each other's record.

    python3 scripts/trade_alerts.py record offers.json     # the routine, after the send
    python3 scripts/trade_alerts.py new offers.json        # prints the offers nobody has been emailed about, as JSON
        [--fired seen_ids.txt]   also skip the ids in this file (the poller's own fires)
        [--grace-min 30]         also skip offers younger than this: the doorbell's run takes several minutes, and a
                                 poll in that gap would fire a second one. The next poll picks the offer up.

Stdlib only. Offers are the JSON list `ff incoming --json` prints; `id` is ESPN's transaction id.
"""
import argparse
import json
import re
import sys
import time
from pathlib import Path

ALERTED_DIR = Path("data/projlog/alerted")


def file_name(offer_id) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(offer_id))


def record(offers: list[dict], folder: Path = ALERTED_DIR) -> int:
    folder.mkdir(parents=True, exist_ok=True)
    ids = {file_name(o["id"]) for o in offers if o.get("id")}
    for i in ids:
        (folder / i).touch()
    return len(ids)


def unalerted(offers: list[dict], folder: Path = ALERTED_DIR, fired: set[str] = frozenset(), grace_min: float = 0,
              now: float | None = None) -> list[dict]:
    """The offers still owed an alert. An offer with no id or no proposal time is never skipped for lacking it."""
    now = time.time() if now is None else now
    out = []
    for o in offers:
        oid, sent = o.get("id"), o.get("proposed_ts")
        if oid and (str(oid) in fired or (folder / file_name(oid)).exists()):
            continue
        if grace_min and sent and now - sent / 1000 < grace_min * 60:
            continue
        out.append(o)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("action", choices=["record", "new"])
    ap.add_argument("offers", help="file holding the `ff incoming --json` list")
    ap.add_argument("--fired", help="file of offer ids already fired, one per line")
    ap.add_argument("--grace-min", type=float, default=0)
    args = ap.parse_args(argv)
    offers = json.loads(Path(args.offers).read_text())
    if args.action == "record":
        print(f"recorded {record(offers)} offer(s) as emailed")
        return 0
    fired = set()
    if args.fired and Path(args.fired).exists():
        fired = {ln.strip() for ln in Path(args.fired).read_text().splitlines() if ln.strip()}
    new = unalerted(offers, fired=fired, grace_min=args.grace_min)
    print(f"{len(offers)} offer(s), {len(new)} to alert", file=sys.stderr)
    print(json.dumps(new, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
