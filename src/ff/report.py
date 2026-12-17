"""Render a DecisionPacket to markdown. Works with no LLM."""
from __future__ import annotations

import re
from collections import Counter
from datetime import date, datetime
from zoneinfo import ZoneInfo

from .ledger import RISKY_TO_SIT, Spots, bench, drop_candidate, drop_cost, drop_note, drop_order, drop_verdict_note, free_drops, handcuff_for, market_value, sit_note, weeks_left, weeks_word
from .model import acceptance
from .model import waivers as waivers_model
from .model.injuries import fill_spot
from .model.lineup import EMPTY_SLOT, NEVER_STARTS_AT

HOME_TZ = ZoneInfo("America/Denver")   # Dustin's clock, for the times ESPN stamps on a trade


def slug(text: str) -> str:
    """Stable, typeable id fragment: 'Jameson Williams' -> 'jameson-williams'."""
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", str(text).lower())).strip("-")


def week_ev(p: dict) -> float:
    """What he is expected to score this week: `ev` from the packet (`mu × (1 − p_zero)`), 0 on a bye; an older
    packet without the field gets the same product. The roster table prints this, not μ, so 17.84 never sits next
    to an Out designation (B17)."""
    if p.get("bye"):
        return 0.0
    if p.get("ev") is not None:
        return float(p["ev"])
    return float(p.get("mu") or 0.0) * (1.0 - (p.get("p_zero") or 0.0))


def _flags(p: dict) -> str:
    f = [x for x in p.get("flags", []) if not x.startswith("fp:")]
    g = p["sources"].get("grade")
    if g:
        f.append(g)
    # The μ the wk column no longer prints, for a body likely to sit: what the slot gets if he does play.
    if not p.get("bye") and (p.get("p_zero") or 0.0) >= RISKY_TO_SIT and (p.get("mu") or 0.0) > 0:
        f.append(f"μ {p['mu']:.1f} if he plays")
    if (p.get("weeks_out") or 0) >= 1:
        f.append(f"out ~{p['weeks_out']:.0f}w" + (f", back wk {p['return_week']}" if p.get("return_week") else " (season)"))
    return ", ".join(f)


NON_STARTER = {"BE", "IR", "", "FA"}

# Kickoff days in the order the moves fall due; a day the packet does not know reads as Sunday.
DAY_ORDER = {"Thu": 0, "Fri": 1, "Sat": 2, "Sun": 3, "Mon": 4}


def game_note(p: dict) -> str:
    """"vs KC 27.5 Thu" / "@DET 21.0 Sun": the opponent, Vegas implied team total and kickoff day from `odds_line`
    (the packet's copy of the scoreboard line); empty when the packet has no line for his team."""
    ln = p.get("odds_line") or {}
    if not ln.get("opp"):
        return ""
    out = f"{'@' if ln.get('home') is False else 'vs '}{ln['opp']}"
    if ln.get("implied") is not None:
        out += f" {ln['implied']:.1f}"
    if ln.get("day"):
        out += f" {ln['day']}"
    return out


def usage_note(p: dict) -> str:
    """The one usage figure worth a cell: target share for a receiver, carries a game for a back (`model/usage.py`,
    season to date), targets a game when the share column is blank, and the 30-day market move when nflverse has
    nothing on him. Empty when there is no number; nothing is invented."""
    u = p.get("usage") or {}
    if p.get("pos") == "RB" and (u.get("carry_pg") or 0) >= 1:
        return f"{u['carry_pg']:.0f} car/g"
    if u.get("tgt_share") is not None:
        return f"tgt {u['tgt_share']:.0%}"
    if (u.get("tgt_pg") or 0) >= 1:
        return f"{u['tgt_pg']:.0f} tgt/g"
    trend = (p.get("market") or {}).get("trend_30d")
    return f"mkt {trend:+.0f}/30d" if trend else ""


def due_note(day: str | None) -> str:
    """", set by Thu" on a move for a player whose game is before Sunday, " (Mon)" for a Monday one, nothing for
    Sunday or an unknown day: the lineup locks player by player at kickoff, so a Thursday move is today's."""
    if day in ("Thu", "Fri", "Sat"):
        return f", set by {day}"
    return " (Mon)" if day == "Mon" else ""


def is_empty(name: str) -> bool:
    """The EMPTY marker `lineup.to_dict` prints for a seat nobody startable could fill (older packets spelled it
    the same way, in parentheses)."""
    return name == EMPTY_SLOT or name.startswith("(")


def sit_word(p: dict) -> str:
    """Why he scores nothing this week, in two words: "on bye", "on IR", "out" (a designation or a researched scratch
    at `NEVER_STARTS_AT`), else the sit risk as a percentage."""
    if p.get("bye"):
        return "on bye"
    if p.get("slot") == "IR" or "INJURY_RESERVE" in str((p.get("sources") or {}).get("espn_status") or ""):
        return "on IR"
    if (p.get("p_zero") or 0.0) >= NEVER_STARTS_AT:
        return "out"
    return f"{p.get('p_zero') or 0.0:.0%} to sit"


def _slot_positions(slot: str) -> set[str]:
    """The positions a slot seats: "RB/WR/TE" is three, "OP" is a QB or a flex body, a plain slot is itself."""
    if slot == "OP":
        return {"QB", "RB", "WR", "TE"}
    return set(slot.split("/"))


def _empty_slot_lines(lg: dict, fills: list[dict]) -> list[str]:
    """One line per slot the lineup leaves empty: who I hold for it and why none of them plays, then what the card
    does about it. "QB: nobody plays this week (Trevor Lawrence, Justin Herbert on bye); Bo Nix once the claim lands
    Wed 1:00 AM"; a free agent reads "once the add above is through"; with no row adding a body, "pick one up".
    `fills` are the bodies the rows above add whose this-week slot is one of the empty ones (B15)."""
    rec_names = {n for names in lg["lineup_win"]["slots"].values() for n in names}
    out = []
    for slot, names in lg["lineup_win"]["slots"].items():
        n_empty = sum(1 for n in names if is_empty(n))
        if not n_empty:
            continue
        pos = _slot_positions(slot)
        held = [p for p in lg["roster"] if p["pos"] in pos and p["name"] not in rec_names
                and (p.get("bye") or (p.get("p_zero") or 0.0) >= NEVER_STARTS_AT or (p.get("mu") or 0.0) <= 0)]
        groups: dict[str, list[str]] = {}
        for p in held:
            groups.setdefault(sit_word(p), []).append(p["name"])
        why = ", ".join(f"{', '.join(ns)} {w}" for w, ns in groups.items())
        line = f"{slot}: nobody plays this week" + (f" ({why})" if why else "")
        mine = [w for w in fills if (w.get("week_slot") or w["pos"]) == slot][:n_empty]
        if mine:
            line += "; " + " and ".join(
                f"{w['name']} once the claim lands {w.get('lands') or 'on waiver day'}" if w.get("on_waivers")
                else f"{w['name']} once the add above is through" for w in mine)
        else:
            line += "; pick one up"
        out.append(line)
    return out


def _lineup_changes(lg: dict) -> list[str]:
    """Explicit moves to get from the current ESPN slots to the recommended lineup, as an ordered chain:
    'X: bench -> FLEX' or 'Y: WR -> FLEX', with slots freed in an order that works in the app. Inside each group the
    earliest kickoff goes first and a Thursday player's move says so (`due_note`); the groups keep the app order.
    A slot the lineup leaves empty is `_empty_slot_lines`' business (the lineup row prints those last), and a zero
    sitting in it today is not moved to the bench: nobody replaces him, so the click changes nothing (Oct 20:
    "Lawrence: QB → bench · Herbert: bench → QB", both on bye)."""
    cur = {p["name"]: p["slot"] for p in lg["roster"]}
    day = {p["name"]: (p.get("odds_line") or {}).get("day") for p in lg["roster"]}
    rec = {n: s for s, names in lg["lineup_win"]["slots"].items() for n in names if not is_empty(n)}
    empty = {s for s, names in lg["lineup_win"]["slots"].items() if any(is_empty(n) for n in names)}
    by_day = lambda n: DAY_ORDER.get(day.get(n), DAY_ORDER["Sun"])  # noqa: E731
    moves = []
    # starters who are dropped entirely (not the zero in a slot that stays empty: benching him changes nothing)
    for n in sorted((n for n, s in cur.items() if s not in NON_STARTER and n not in rec and s not in empty), key=by_day):
        moves.append(f"{n}: {cur[n]} → bench{due_note(day.get(n))}")
    # starters changing slot
    for n in sorted((n for n, s in rec.items() if cur.get(n) not in NON_STARTER and cur.get(n) != s), key=by_day):
        moves.append(f"{n}: {cur[n]} → {rec[n]}{due_note(day.get(n))}")
    # bench players coming in
    for n in sorted((n for n in rec if cur.get(n) in NON_STARTER), key=by_day):
        moves.append(f"{n}: bench → {rec[n]}{due_note(day.get(n))}")
    return moves


# The ledger lives in `ff.ledger`; these names stay importable from here (tests and CLAUDE.md know them by these names).
_Spots = Spots
_drop_cost, _drop_order, _drop_candidate, _drop_note = drop_cost, drop_order, drop_candidate, drop_note
_bench, _sit_note, _market_value, _weeks_left, _handcuff_for = bench, sit_note, market_value, weeks_left, handcuff_for


# Below this many starters still to play, naming them is the point (Monday morning: two guys decide the week).
# Above it the names are a roster dump — the count is the whole signal.
NAME_LEFT_AT = 3


def opponent_words(lg: dict) -> str:
    """"vs Rival", "playoff bye this week", "out of the playoffs, vs Rival" in a consolation game. Both headers."""
    name, status = (lg.get("opponent") or {}).get("name"), lg.get("playoff_status")
    if status == "bye":
        return "playoff bye this week"
    if status == "out":
        return "out of the playoffs, " + (f"vs {name}" if name else "no game this week")
    return f"vs {name or 'TBD'}"


def phase_line(lg: dict) -> str | None:
    """One plain sentence about where the week stands, or None before kickoff (or with no game this week)."""
    if lg.get("idle"):
        return None
    ws = lg.get("week_state") or {}
    ph = ws.get("phase", "pre")
    if ph == "pre":
        return None
    me, op = ws.get("espn_my_score", ws.get("my_points")), ws.get("espn_opp_score", ws.get("opp_points"))
    if ph == "final":
        res = "W" if (me or 0) > (op or 0) else ("L" if (me or 0) < (op or 0) else "T")
        return f"Week {lg['week']} final: {res} {me}–{op}"
    left = ws.get("my_left") or []
    ol = ws.get("opp_left") or []
    who = f" ({', '.join(left)})" if 0 < len(left) <= NAME_LEFT_AT else ""
    return f"Week {lg['week']} in progress: you {me} – {op} · {len(left)} starters left{who} vs their {len(ol)}"


def sendable(t: dict) -> bool:
    """Worth putting in front of a rival: helps them too, and I am not overpaying at market value."""
    return bool(t.get("sendable", t["their_delta_ppw"] >= 0))


def push_line(t: dict) -> str:
    """Why this trade is at the top and how to make it stop: the day count and the reason (Claude's note or the math).
    Detail-line material: "first ask: +2.3 pts/wk by the math; skip it with a reason and it stops"."""
    p = t.get("pushed") or {}
    days = int(p.get("days") or 1)
    why = p.get("note") or f"+{t['my_delta_ppw']:.1f} pts/wk by the math"
    asked = f"asked {days} mornings running" if days > 1 else "first ask"
    return f"{asked}: {why}; skip it with a reason and it stops"


# Trade rows on the card. Two: a third is where the laughed-at packages used to live.
TRADE_ROWS = 2

# A row's `text` is the click, one sentence; the reasons, clocks and numbers ride in `detail` (the grey line under
# it in the email, the parenthetical in the markdown). Oct 13: the Accepted row ran to 90 words on a phone.
MAX_ROW_WORDS = 30


def words(text: str) -> int:
    return len(text.split())


def _spot_words(drop: str | None, suffix: str) -> tuple[str, list[str]]:
    """Split a `Spots.take` suffix into the click ("; drop X", or "; cancel your offer to Them, then drop X" for a body
    in an open offer of mine) and the reason behind it for the detail line."""
    def unwrap(x: str) -> str:
        m = re.match(r"^\((.*?)\)(.*)$", x.strip())   # the first parenthetical opened up; what follows it stays as is
        return (m.group(1) + m.group(2)) if m else x.strip()
    if drop:
        click, sep, rest = suffix.partition(" (")   # the click runs to the first parenthetical, which is the numbers
        rest = unwrap(sep.strip() + rest) if sep else ""
        return click.rstrip(), [f"{drop}: {rest}"] if rest else []
    rest = unwrap(suffix)
    return "", [rest] if rest else []


def trade_tag(t: dict) -> str:
    return "worth sending" if sendable(t) else "a reach, send only if bored"


VERDICT_WORD = {"accept": "ACCEPT", "decline": "DECLINE", "counter": "COUNTER"}


def executes_note(dl: dict, lead: str) -> str:
    """"; if he accepts today it executes Wed 12:05 PM" from the league's deadlines block (the trade review period),
    with the kickoff caveat when that clock is past the next game: a player whose game has started by then is
    locked and moves for next week only. Empty without a review period."""
    w = dl.get("offer_executes_word")
    if not w:
        return ""
    out = f"; {lead} {w}"
    if dl.get("offer_after_kickoff"):
        out += f", after the {dl.get('next_kickoff_word') or 'next'} kickoff: a player whose game has started by then is locked until next week"
    return out


def counter_note(t: dict) -> str | None:
    """The counter to send back, in words, for an offer the card badges COUNTER. One helper both renderers call.

    Two kinds reach the packet and they do not carry the same promise. `_counter`'s own swap (`source: "fair"`) is
    fair on his chart by construction, since the search refuses anything outside FAIR_BAND. The scan fallback
    (`source: "scan"`, `trades.counter_from_scan`) is only the best ask available against him, so it prints its
    chance of a yes rather than claiming fairness: a 40% package is worth sending and worth knowing is a 40%.
    """
    c = t.get("counter")
    if t.get("verdict") != "counter" or not c:
        return None
    note = f"counter with your {', '.join(c['give'])} for {', '.join(c['get'])}"
    bits = []
    if c.get("my_delta_ppw") is not None:
        bits.append(f"{c['my_delta_ppw']:+.1f} for you")
    if c.get("source") == "scan":
        if c.get("p_accept") is not None:
            bits.append(f"{c['p_accept']:.0%} he takes it")
    else:
        bits.append("fair on his chart")
    return note + (f" ({', '.join(bits)})" if bits else "")


def incoming_parts(t: dict) -> tuple[str, list[str]]:
    """(the offer in one sentence, the detail behind it): what moves and what it does for each side on the line; the
    title odds, the expiry, the cut ESPN demands, the counter and the execution clock underneath."""
    text = (f"{t['rival']} offers {', '.join(t['get']) or 'nothing'} for your {', '.join(t['give']) or 'nothing'}: "
            f"{t['my_delta_ppw']:+.1f} pts/wk for you, {t['their_delta_ppw']:+.1f} for them")
    detail = []
    if t.get("my_title_delta") is not None:
        detail.append(f"title odds {t['my_title_delta']:+.1f}")
    if t.get("hours_left") is not None:
        detail.append(f"expires in {t['hours_left']:.0f}h")
    if t.get("drops"):
        detail.append("accepting means dropping " + ", ".join(f"{d['name']} ({d['cap']}-{d['pos']} cap)" for d in t["drops"]))
    if counter_note(t):
        detail.append(counter_note(t))
    if t.get("executes"):
        ex = f"accept now and it executes {t['executes']}"
        if t.get("executes_after_kickoff"):
            ex += ", after the next kickoff: a player whose game has started by then is locked until next week"
        detail.append(ex)
    return text, detail


def incoming_line(t: dict) -> str:
    """The offer and its detail in one line, for the terminal and the detail tables."""
    text, detail = incoming_parts(t)
    return text + ("; " + "; ".join(detail) if detail else "")


# Slots the flex cannot cover, so the last healthy body at the position is the whole slot.
COVER_POS = ("QB", "TE", "K", "D/ST")
# The model's why-vocabulary is first person ("leaves me no backup QB"); the checklist is addressed to Dustin.
TO_DUSTIN = (("leaves me ", "leaves you "), ("market says I give", "market says you give"), ("for me", "for you"),
             ("I get the best player", "you get the best player"), ("lowers my title odds", "lowers your title odds"),
             ("I give more at market", "you give more at market"))


def to_dustin(s: str) -> str:
    for a, b in TO_DUSTIN:
        s = s.replace(a, b)
    return s


def _cover_items(lg: dict, spots: Spots, added: set[str]) -> list[dict]:
    """A starter at a slot the flex cannot cover is in real doubt and nothing healthy sits behind him.

    The optimizer never proposes this: a backup kicker is worth ~nothing in expectation, so he loses every ranking
    we have right up to the Sunday his starter is scratched and the slot scores zero. It is still a button to press.

    The button has to work: the body named is a free agent when there is one (a player still on waivers clears on
    waiver day, not before kickoff; he is the fallback, worded as the claim he is), and the add spends a roster spot
    on the ledger like every other pickup, so the row names the drop (B7). A waiver row above that already adds a
    body at the position is the cover; the row is skipped then. The stream row runs after this one and steps aside
    the same way, so a K or D/ST who is out, on IR or on bye gets one row, not a Cover and a Stream (B14).
    """
    slots = lg["settings"]["lineup_slots"]
    rec = lg["lineup_win"]["slots"]
    by_name = {p["name"]: p for p in lg["roster"]}
    starters = {n for ns in rec.values() for n in ns}
    pos_added = {w["pos"] for w in lg["waivers"] if w["name"] in added}
    out = []
    for pos in COVER_POS:
        if not slots.get(pos):
            continue
        risky = [by_name[n] for n in rec.get(pos, []) if n in by_name and not by_name[n].get("locked")
                 and (by_name[n]["p_zero"] >= RISKY_TO_SIT or by_name[n]["bye"])]
        # The lineup leaves the slot empty when nobody I hold there can play (B15): the need is the same, and the
        # body I hold for it (on IR, on bye) is the one the row names.
        if any(is_empty(n) for n in rec.get(pos, [])):
            risky += [p for p in lg["roster"] if p["pos"] == pos and p["name"] not in starters]
        if not risky:
            continue
        if any(p["pos"] == pos and p["name"] not in starters and p["mu_ros"] > 0 and p["p_zero"] < RISKY_TO_SIT
               for p in lg["roster"]):
            continue  # a healthy body on the bench already covers it
        if pos in pos_added:
            continue  # a waiver row above already brings one in
        who = risky[0]
        pool = [w for w in lg["waivers"] if w["pos"] == pos and w["name"] not in added]
        fa = next((w for w in pool if not w.get("on_waivers")), pool[0] if pool else None)
        risk = sit_word(who)  # "on IR" / "out" when the designation is the reason, the percentage for a researched Questionable (B17)
        drop, suffix = spots.take(adding=pos, lands_ts=(fa or {}).get("lands_ts"))
        click, detail = _spot_words(drop, suffix)
        if fa is None:
            plan = "grab a startable one off the wire before kickoff"
        elif fa.get("on_waivers"):
            plan = f"claim {fa['name']} ({fa['team']})"
            detail = [f"nobody at {pos} is a free agent; the claim lands {fa.get('lands') or 'on waiver day'}", *_claim_detail(lg, fa), *detail]
        else:
            plan = f"add {fa['name']} ({fa['team']}) before kickoff"
        if fa is not None:
            added.add(fa["name"])
        out.append({"kind": "cover", "id": f"cover:{slug(pos)}", "label": f"Cover {pos}", "pos": pos,
                    "text": f"{who['name']} is {risk} and your only {pos}: {plan}{click}", "detail": detail, "add": fa, "drop": drop})
    return out


def _add_verb(lg: dict, w: dict) -> str:
    """"claim" for a player still on waivers (the click is a claim that processes on waiver day, and in a priority
    league it goes to the highest priority), "add" for a free agent who is yours the moment you click. The bid, the
    priority and the landing time are `_claim_detail`."""
    return "claim" if w.get("on_waivers") else "add"


def _claim_detail(lg: dict, w: dict) -> list[str]:
    """"waivers: bid $12, lands Wed 1:00 AM" / "waivers: you are priority #7, lands Wed 1:00 AM" on a claim; nothing
    on a free agent."""
    if not w.get("on_waivers"):
        return []
    pri = lg.get("waiver_rank")
    faab = lg.get("faab_remaining") is not None
    how = f"bid ${w['bid']}" if faab and w.get("bid") else (f"you are priority #{pri}" if pri else "")
    lands = f"lands {w['lands']}" if w.get("lands") else "lands on waiver day"
    return ["waivers: " + ", ".join(x for x in (how, lands) if x)]


INJURY_LABEL = {"ir": "IR", "hold": "Holding", "drop": "Drop", "trade": "Hurt (trade)", "activate": "Activate"}
# Verdicts that move a player off the roster or out the door: Claude has to rule on them, like trade rows.
INJURY_NEEDS_RULING = ("drop", "trade")


def _stash_note(r: dict, drop: str | None) -> str:
    """", added when he was stashed Oct 3" when the drop an activation takes is the body that stash brought in."""
    st = r.get("stash") or {}
    if not drop or drop not in (st.get("added") or []):
        return ""
    try:
        when = date.fromisoformat(st["stashed"]).strftime("%b %-d")
    except (KeyError, TypeError, ValueError):
        return ", added when he was stashed"
    return f", added when he was stashed {when}"


def _injury_items(lg: dict, spots: Spots | None = None) -> list[dict]:
    """One row per hurt player, the verb decided by `model.injuries`; this only puts words on the numbers.

    Rows lead with the click (move to IR, drop X) so the checklist reads as a sequence. A hold is not a click, so it
    comes back as kind `hold` and the renderers print it below the list, not in it. The ledger is where the spots
    go: an IR move credits the bench spot it frees (`Spots.free`), a Drop-verdict player is the ledger's first drop
    for any row that needs one (`ledger.free_drops`), and an activation draws its spot here. When the drop an
    activation takes is a player who has his own Drop row, that row folds into this one (one click, one drop); a
    Drop row the rows below take folds the same way, in `todos`. Who takes a spot nobody wanted is `_depth_adds`,
    after every other row."""
    spots = spots or Spots(lg, lg.get("open_spots") or 0, set())
    drop_rows = {r["name"]: r for r in lg.get("injuries") or [] if r["verdict"] == "drop"}
    # A hurt player a claim I already have in drops is that claim's drop, not an IR move or a Drop row: the claim-in
    # row names him (`_claimed_item`, with the verdict he had), and nothing below does (B20).
    claimed_drops = {c["drop"] for c in lg.get("pending_claims") or [] if c.get("drop")}
    # An IR move frees a bench spot (a swap with the occupant frees nothing): credit it before any row draws one.
    for r in lg.get("injuries") or []:
        if r["verdict"] == "ir" and not r.get("ir_occupant") and r["name"] not in claimed_drops:
            spots.free(r["name"])
    # Every activation draws its spot before any row prints. `injuries.decide` orders rows by `mu_ros_active`, so the
    # Drop row an activation folds in can come first; folding on the fly then printed "drop Dart" on both rows.
    taken = {r["name"]: spots.take(for_whom=r["name"]) for r in lg.get("injuries") or [] if r["verdict"] == "activate"}
    folded = {drop for drop, _ in taken.values() if drop in drop_rows}
    out = []
    for r in lg.get("injuries") or []:
        if r["name"] in folded or (r["name"] in claimed_drops and r["verdict"] in ("ir", "drop")):
            continue
        who, v = f"{r['name']} ({r['pos']})", r["verdict"]
        if v == "hold" and r["weeks_out"] < 2:
            continue  # out one game and worth keeping: the lineup row already handles him, this would be the injury report
        back = f", back wk {r['return_week']}" if r.get("return_week") else ""
        horizon = f"out {weeks_word(r)}{back}"
        kind, cut = "injury", None  # `cut`: the body this row drops, for `card_lint`
        detail = [horizon]
        if v == "ir":
            text = f"move {who} to IR"
            if r.get("ir_occupant"):
                text += f" in place of {r['ir_occupant']}"
        elif v == "activate":
            st = (r.get("espn_status") or "active").replace("_", " ").lower()
            text = f"move {who} off IR"
            detail = [f"ESPN lists him {st}, so the slot has to be cleared"]
            drop, suffix = taken[r["name"]]
            cut = drop
            # The drop is the body the stash brought in: say so, so a round trip reads as one (Daniels, Oct 3 to 7).
            came_in = _stash_note(r, drop)
            if drop in folded:
                d = drop_rows[drop]
                text += f"; drop {drop} to make room"
                detail.append(f"{drop} ({d['pos']}): {drop_verdict_note(d)}{came_in}")
            else:
                click, more = _spot_words(drop, suffix)
                text += (click + " to make room") if drop else ""
                if drop:
                    detail += [m + came_in for m in more] if more else ([f"{drop}{came_in}"] if came_in else [])
                else:
                    detail += more
        elif v == "drop":
            text, cut = f"drop {who}", r["name"]
            cuff = handcuff_for(lg, r["name"])
            # The Handcuffs line lists him and the Drop row cuts him: say both (the handcuff value is already in
            # `drop_cost`; the words were missing, B17).
            detail = [f"{horizon}, handcuff for {cuff}, but worth ~{r['hold_value']:.0f} pts the rest of the way even then" if cuff
                      else f"{horizon}, worth ~{r['hold_value']:.0f} pts the rest of the way"]
        elif v == "trade":
            t = r["trades"][0]
            text = f"the offer to {t['rival']} for {', '.join(t['get'])} ships {who}; else hold"
        else:
            kind = "hold"
            games = f"{r['back_eff']:.0f} game{'s' if r['back_eff'] >= 1.5 else ''}"
            text = f"{who} {horizon}"
            detail = [f"{games} at ~{r['mu_ros_active']:.0f}/g on return"]
            if r.get("why"):
                detail.append(r["why"][0])
        out.append({"kind": kind, "id": f"injury:{slug(r['name'])}", "label": INJURY_LABEL[v], "verdict": v, "name": r["name"], "pos": r["pos"],
                    "text": text, "detail": detail, "drop": cut, "trade_ids": [f"trade:{slug('-'.join(t['get']))}" for t in r.get("trades") or []]})
    return out


def _depth_adds(lg: dict, rows: list[dict], spots: Spots, added: set[str]) -> None:
    """Depth comes last: a body for each spot still open after every row that needs one, on the row that frees it.
    An IR move whose spot nobody above took reads "move X to IR, then add Y"; a Drop row nobody took reads "drop X;
    add Y" and counts the drop. `fill_spot` picks Y (an upgrade, a handcuff, else the best body by the waiver score)
    off `added` and the live position counts, so it never names a body a row above adds and never a third QB/K/D/ST."""
    by_name = {p["name"]: p for p in lg["roster"]}
    handcuffs = lg.get("handcuffs") or []
    for row in rows:
        if row.get("verdict") == "ir" and row["name"] in spots.freed:
            spots.freed.remove(row["name"])
            lead = ", then add "
        elif row.get("verdict") == "drop":
            spots.dropped.append(row["name"])
            spots.note(drop=row["name"])
            lead = "; add "
        else:
            continue
        a = fill_spot(row["pos"], (by_name.get(row["name"]) or {}).get("eligible"), lg.get("waivers") or [], handcuffs, added, spots.counts)
        if not a:
            continue
        added.add(a["name"])
        spots.note(add_pos=a["pos"])
        row.setdefault("adds", []).append(a["name"])
        row["text"] += f"{lead}{a['name']} ({a['pos']})"
        row["detail"].append(f"{a['name']}: {a['why']}")


def _offer_items(lg: dict) -> list[dict]:
    """One row per offer someone sent me, with the verdict in the label: the first thing to answer."""
    out = []
    for t in lg.get("incoming_trades") or []:
        text, detail = incoming_parts(t)
        out.append({"kind": "trade_in", "id": f"offer:{slug('-'.join(t['get']) or t['rival'] or 'offer')}",
                    "label": f"Incoming offer ({VERDICT_WORD[t['verdict']]})", "verdict": t["verdict"], "text": text, "detail": detail})
    return out


def _pickup_move(lg: dict, w: dict) -> str:
    """"Keon Coleman: free agent → WR over Wan'Dale Robinson once the add above is through": a pickup who starts
    this week is a lineup move too, so it rides on the lineup row with the rest, after the add, and is worded so
    the lineup above it still stands when he was gone by the time Dustin clicked (Oct 10: he was)."""
    slot = w.get("week_slot") or w["pos"]
    by_name = {p["name"]: p for p in lg["roster"]}
    names = [n for n in lg["lineup_win"]["slots"].get(slot) or [] if n in by_name and not by_name[n].get("locked")]
    over = min(names, key=lambda n: (1 - (by_name[n].get("p_zero") or 0.0)) * by_name[n]["mu"], default=None)
    return (f"{w['name']}: free agent → {slot}" + (f" over {over}" if over else "") + " once the add above is through"
            + due_note(w.get("kickoff_day")))


def _lineup_item(lg: dict, above: list[dict] = ()) -> dict:
    """The lineup row: the moves in app order before kickoff, only the unplayed slots mid-week, a pointer to next
    week once the week is final. `above` are the rows before it; the bodies they add (`add`) reach the lineup row two
    ways. A free agent the START NOW waiver row adds is a move printed last, conditional on the add (`_pickup_move`),
    so the lineup is set once, after the roster moves; a claim at a filled slot is not (he lands on waiver day, and
    the lineup above still stands). An add at a slot the lineup left empty is named on that slot's line whether he is
    a free agent or a claim: nothing stands there (`_empty_slot_lines`, B15)."""
    ph = (lg.get("week_state") or {}).get("phase", "pre")
    if lg.get("idle") and ph != "final":
        return {"kind": "lineup", "id": "lineup", "label": "Lineup", "moves": [], "text": "no game this week, nothing to set"}
    empty = {s for s, names in lg["lineup_win"]["slots"].items() if any(is_empty(n) for n in names)}
    adds = [(r["kind"], r["add"]) for r in above if r.get("add")]
    fills = [w for _, w in adds if (w.get("week_slot") or w["pos"]) in empty]
    pickups = [w for k, w in adds if k == "waiver" and not w.get("on_waivers") and w not in fills]
    ch = (_lineup_changes(lg) + [_pickup_move(lg, w) for w in pickups] + _empty_slot_lines(lg, fills)) if ph != "final" else []
    # a player an accepted trade brings in is on the bench the morning it processes; his move waits for that
    arriving = {p["name"] for p in lg.get("roster") or [] if p.get("pending_trade") == "in"}
    ch = [f"{c} (once the accepted trade processes)" if c.split(":")[0] in arriving else c for c in ch]
    if ph == "final":
        return {"kind": "lineup", "id": "lineup", "label": "Lineup", "moves": [],
                "text": f"week {lg['week']} is over; set next week's lineup once ESPN rolls to week {lg['week'] + 1} (Tuesday)"}
    if ch:
        return {"kind": "lineup", "id": "lineup", "label": "Lineup (in order)" if ph == "pre" else "Lineup (only unplayed slots)",
                "text": " · ".join(ch), "moves": ch}
    return {"kind": "lineup", "id": "lineup", "label": "Lineup", "text": "leave as is" if ph == "pre" else "nothing left to change", "moves": []}


def _claimed_item(lg: dict, w: dict) -> dict:
    """The row for a claim I already have in: "claim in: X (WR) ($12, drop Y), lands Wed 1:00 AM". No verb and no
    new drop: the click was made in the app, the drop is spent on the ledger and the add held (B20). The row carries
    `add` like any waiver row so the lineup row reads him as a claim (he fills an empty slot once the claim lands)."""
    c = w["claimed"]
    inside = ", ".join(x for x in (f"${c['bid']}" if c.get("bid") else "", f"drop {c['drop']}" if c.get("drop") else "") if x)
    detail = ["placed in the app; nothing to click, cancel it there if the research says so"]
    if (w.get("delta_week") or 0.0) >= 1.5:
        detail.append(f"+{w['delta_week']:.0f} pts this week at {w['week_slot']}{due_note(w.get('kickoff_day'))}")
    if (w.get("delta_over_starter") or 0.0) > 0:
        detail.append(f"+{w['delta_over_starter']:.1f}/wk over your {w['slot']}")
    if not c.get("drop"):
        detail.append("into an open bench spot")
    r = next((r for r in lg.get("injuries") or [] if r["name"] == c.get("drop")), None)
    if r is not None and r.get("verdict") in ("ir", "hold"):
        back = f", back wk {r['return_week']}" if r.get("return_week") else ""
        detail.append(f"{r['name']} had an {INJURY_LABEL[r['verdict']].upper()} verdict (out {weeks_word(r)}{back}): the claim cuts him instead, your call")
    return {"kind": "waiver", "id": f"waiver:{slug(w['name'])}", "label": "Waiver (claim in)",
            "text": f"claim in: {w['name']} ({w['pos']}){f' ({inside})' if inside else ''}, lands {w.get('lands') or 'on waiver day'}",
            "detail": detail, "add": w, "drop": c.get("drop"), "claimed": True}


# A wire body at a slot a claim I already have in fills is a row only when he beats the claimed one by this much
# (points this week for a START NOW row, points a week for an upgrade); under it the claim stands and he is not a row.
COMPETING_GAIN = 1.0
# Upgrade rows a league's card prints. The first is the best claim-worthy body on the wire; a second prints only at a
# different slot, and only when the body coming in is worth `SECOND_ROW_MARGIN` a week more than the spot costs him
# (`Spots.peek`: an open spot or a Drop-verdict player is free, a named drop costs `drop_cost`). One row a morning
# hid the second real upgrade on a two-hole roster (2026-10-29); the gate keeps it from cutting a body worth keeping
# for a marginal one.
MAX_UPGRADE_ROWS = 2
SECOND_ROW_MARGIN = waivers_model.CLAIM_WORTHY_PPW


def _competing(lg: dict, w: dict, key: str) -> tuple[dict, float] | None:
    """(the claimed body at this row's slot, how far `w` is above him by `key`), or None when no claim I have in
    fills the slot. The slot is this week's (`delta_week`) or the season's (`delta_over_starter`), else the position."""
    slot_key = "week_slot" if key == "delta_week" else "slot"
    slot = w.get(slot_key) or w["pos"]
    rivals = [c for c in lg["waivers"] if c.get("claimed") and c is not w
              and ((c.get(slot_key) or c["pos"]) == slot or c["pos"] == w["pos"])]
    if not rivals:
        return None
    c = max(rivals, key=lambda c: c.get(key) or 0.0)
    return c, (w.get(key) or 0.0) - (c.get(key) or 0.0)


def _competing_note(lg: dict, w: dict, key: str) -> str:
    """"; you have a claim in on Z; this one is +2.0 over him, your call" when a claim I already have in brings a body
    in at the slot this row fills. Claude rules on it in reads.json: the card does not cancel a claim, and does not
    pretend the one it prefers is the only one."""
    hit = _competing(lg, w, key)
    if hit is None:
        return ""
    c, gap = hit
    return f"; you have a claim in on {c['name']}; this one is +{gap:.1f} over him, your call"


def _clear_of_claims(lg: dict, ws: list[dict], key: str) -> list[dict]:
    """The rows worth printing next to the claims I have in: a body at a slot no claim fills, or one at least
    `COMPETING_GAIN` better than the claimed body there (the 2026-10-21 card offered a second QB claim +0.2 over the
    one already in)."""
    return [w for w in ws if (hit := _competing(lg, w, key)) is None or hit[1] >= COMPETING_GAIN]


def _waiver_items(lg: dict, spots: Spots, added: set[str]) -> list[dict]:
    """The claims I already have in first, one row each with no verb (`_claimed_item`); then at most one pickup who
    starts this week and `MAX_UPGRADE_ROWS` who upgrade a slot for the season (the second at another slot, and only
    when he out-values his drop by `SECOND_ROW_MARGIN`); each spends a spot on the ledger and goes into
    `added` so no row below brings him in again. A claim in a rolling-priority league also says whether the priority
    it spends is worth it (`_priority_note`); a row at a slot a claim I have in already fills says so and leaves the
    call to Claude (`_competing_note`). The wire moves between the sync and the click (Oct 10: the pickup was on
    another roster by noon), so each row names the next body on the list as the fallback. Every row carries the body
    it adds as `add`; the lineup row folds a free agent who starts this week in as a move, and names any add at a
    slot the lineup left empty (`_lineup_item`)."""
    out = []
    for w in lg["waivers"]:
        if w.get("claimed") and w["name"] not in added:
            added.add(w["name"])
            out.append(_claimed_item(lg, w))
    starts = [w for w in lg["waivers"] if not lg.get("idle") and not w["streamer"] and w.get("delta_week", 0) >= 1.5 and w["name"] not in added]
    ups = [w for w in lg["waivers"] if not w["streamer"] and w["delta_over_starter"] >= waivers_model.CLAIM_WORTHY_PPW and w not in starts and w["name"] not in added]
    starts, ups = _clear_of_claims(lg, starts, "delta_week"), _clear_of_claims(lg, ups, "delta_over_starter")
    for w in starts[:1]:
        drop, suffix = spots.take(adding=w["pos"], lands_ts=w.get("lands_ts"))
        click, spot = _spot_words(drop, suffix)
        added.add(w["name"])
        nxt = next((x for x in starts if x is not w), None)
        detail = [f"+{w['delta_week']:.0f} pts this week{due_note(w.get('kickoff_day'))}", *_claim_detail(lg, w), *_priority_detail(lg, w), *spot]
        if nxt:
            detail.append(f"if he is gone, {nxt['name']} ({nxt['pos']}, +{nxt['delta_week']:.0f} this week)")
        out.append({"kind": "waiver", "id": f"waiver:{slug(w['name'])}", "label": "Waiver",
                    "text": f"{_add_verb(lg, w)} {w['name']} ({w['pos']}) and start him at {w['week_slot']}{click}{_competing_note(lg, w, 'delta_week')}",
                    "detail": detail, "add": w, "drop": drop})
    printed: list[dict] = []
    for w in ups:
        if len(printed) >= MAX_UPGRADE_ROWS:
            break
        if printed:
            if w["slot"] in {x["slot"] for x in printed}:
                continue  # the first row already fills this slot; a second body there is its fallback, not a row
            _, cost = spots.peek(adding=w["pos"], lands_ts=w.get("lands_ts"))
            if cost is None or not waivers_model.second_row_worth_it(w.get("mu_ros"), cost, SECOND_ROW_MARGIN):
                continue
        drop, suffix = spots.take(adding=w["pos"], lands_ts=w.get("lands_ts"))
        click, spot = _spot_words(drop, suffix)
        added.add(w["name"])
        printed.append(w)
        nxt = next((x for x in ups if x not in printed and x["slot"] == w["slot"]), None) or next((x for x in ups if x not in printed), None)
        detail = [f"+{w['delta_over_starter']:.1f}/wk over your {w['slot']}{due_note(w.get('kickoff_day'))}", *_claim_detail(lg, w), *_priority_detail(lg, w), *spot]
        if nxt:
            detail.append(f"if he is gone, {nxt['name']} ({nxt['pos']}, +{nxt['delta_over_starter']:.1f}/wk)")
        out.append({"kind": "waiver_up", "id": f"waiver:{slug(w['name'])}", "label": "Waiver (upgrade)",
                    "text": f"{_add_verb(lg, w)} {w['name']} ({w['pos']}){click}{_competing_note(lg, w, 'delta_over_starter')}",
                    "detail": detail, "add": w, "drop": drop})
    return out


def _priority_detail(lg: dict, w: dict) -> list[str]:
    n = _priority_note(lg, w)
    return [n[2:]] if n else []


def _priority_note(lg: dict, w: dict) -> str:
    """"; worth it: +2.1/wk now vs ~0.7/wk of future claims given up" or "; pass: you'd give up priority #2 for
    +0.3/wk (~0.7/wk of future claims)" on a claim in a rolling-priority league (`model.waivers.priority_cost`, the
    wire's claim-worthy upgrades as the sample of future claims). Empty for a free agent, a FAAB league, a league
    whose order resets weekly, or when the order or my rank is unknown."""
    if not w.get("on_waivers") or lg.get("faab_remaining") is not None:
        return ""
    s = lg.get("settings") or {}
    deltas = [x["delta_over_starter"] for x in lg["waivers"] if not x["streamer"] and x["delta_over_starter"] >= waivers_model.CLAIM_WORTHY_PPW]
    cost = waivers_model.priority_cost(lg.get("waiver_rank"), s.get("team_count"), deltas, weeks_left(lg), s.get("waiver_order"))
    if cost is None:
        return ""
    gain = waivers_model.claim_gain(w["delta_over_starter"], 0.0 if lg.get("idle") else w.get("delta_week") or 0.0, weeks_left(lg))
    if waivers_model.claim_worth_it(gain, cost):
        return f"; worth it: +{gain:.1f}/wk now vs ~{cost:.1f}/wk of future claims given up"
    return f"; pass: you'd give up priority #{lg['waiver_rank']} for +{gain:.1f}/wk (~{cost:.1f}/wk of future claims)"


def _stream_items(lg: dict, spots: Spots, added: set[str]) -> list[dict]:
    """The one streamer (K, D/ST) worth swapping in this week at each position. A stream is a swap: the specialist
    he replaces (the current starter at the slot) is the drop, named on the row and counted on the ledger, so no row
    below names him again and a Drop verdict on him folds in here. The number is `delta_week`, this week's gap over
    the body he replaces; `delta_over_starter` is the rest-of-season gap and belongs to the waiver table.

    The cover row runs first (it is the need): a position it already brings a body in at, or a body a row above
    adds, is never a second row. Oct 20 (B14): Boswell was the Stream row and the Cover row, three rows named the
    kicker, and the Stream row printed +5.2 (rest of season) for a +8.4 week. When the current K or D/ST is out, on
    IR or on bye, the cover row is the stream row. With nobody at the position to swap out (the slot is empty, or
    he is locked), the add takes a spot from the ledger like any pickup.
    """
    rec = lg["lineup_win"]["slots"]
    by_name = {p["name"]: p for p in lg["roster"]}
    pos_added = {w["pos"] for w in lg["waivers"] if w["name"] in added}
    out: list[dict] = []
    for w in lg["waivers"]:
        pos = w["pos"]
        if not w["streamer"] or (w.get("delta_week") or 0.0) < 1.5 or w["name"] in added or pos in pos_added:
            continue
        # The starter at the slot first, then any other body I hold at the position: a row above may already have
        # spent the starter (a Drop-verdict K is the free drop), and the swap still leaves one K, not two.
        mine = [n for n in rec.get(pos, []) if n in by_name] + [p["name"] for p in lg["roster"] if p["pos"] == pos and p["name"] not in rec.get(pos, [])]
        cur = next((n for n in mine if not by_name[n].get("locked") and n not in spots.reserved and n not in spots.dropped), None)
        if cur is not None:
            spots.swap(adding=pos, drop=cur)
            _, detail = _spot_words(cur, f"; drop {cur}{drop_note(lg, cur)}")
            text, drop = f"swap in {w['name']} for {cur} at {pos}", cur
        else:
            drop, suffix = spots.take(adding=pos, lands_ts=w.get("lands_ts"))
            click, detail = _spot_words(drop, suffix)
            text = f"swap in {w['name']} at {pos}{click}"
        added.add(w["name"])
        pos_added.add(pos)
        out.append({"kind": "stream", "id": f"stream:{slug(w['name'])}", "label": "Stream", "text": text,
                    "detail": [f"+{w['delta_week']:.1f} this week{due_note(w.get('kickoff_day'))}", *_claim_detail(lg, w), *detail], "add": w, "drop": drop})
    return out


def _open_spot_items(lg: dict, spots: Spots, added: set[str]) -> list[dict]:
    """Bench spots still open after the rows above: name who fills each, never someone the card already adds."""
    out = []
    for a in lg.get("open_spot_adds") or []:
        if spots.open <= 0:
            break
        if a["name"] in added:
            continue
        spots.fill(a["pos"])
        added.add(a["name"])
        w = next((w for w in lg["waivers"] if w["name"] == a["name"]), None)
        out.append({"kind": "waiver", "id": f"open:{slug(a['name'])}", "label": "Open spot",
                    "text": f"{_add_verb(lg, w) if w else 'add'} {a['name']} ({a['pos']}) to the open bench spot",
                    "detail": [a["why"], *(_claim_detail(lg, w) if w else [])], "adds": [a["name"]]})
    return out


def _sent_items(lg: dict, spots: Spots | None = None) -> list[dict]:
    """The deadline, once it has passed, the trades accepted and waiting on ESPN's clock, and the offers I already
    sent. Those are the reason half the "why didn't it know that" moments happen: without them the card re-proposes
    a deal sitting in the rival's inbox with a day left. `spots` is the ledger after the rows above: the spots an
    accepted trade frees are listed less the ones a claim landing after it already took."""
    out = []
    if lg.get("trades_closed"):
        out.append({"kind": "sent", "id": "deadline", "label": "Trades", "text": "the trade deadline passed; the rest of the way is waivers only",
                    "detail": [f"deadline {(lg.get('trade_deadline_iso') or '')[:10]}"]})
    spots_said = False
    for t in lg.get("outgoing_trades") or []:
        if t.get("accepted"):
            give, get = ", ".join(t["give"]) or "nothing", ", ".join(t["get"]) or "nothing"
            text = f"the {get} trade is accepted{processes_note(t)}"
            detail = [f"your {give} for {get} with {t['rival'] or 'them'}; this card already counts it ({get} on your roster for Sunday, {give} off it)"]
            n_all = int(lg.get("trade_spots_after") or 0)
            n = spots.after_open if spots is not None else n_all
            if n_all and not spots_said:
                spots_said = True
                adds = (lg.get("trade_adds_after") or [])[:n]
                taken = n_all - n
                text += f"; {n_all} bench spot{'s' if n_all != 1 else ''} open then"
                if adds:
                    text += ": add " + ", ".join(f"{a['name']} ({a['pos']})" for a in adds)
                    detail += [f"{a['name']}: {a['why']}" for a in adds]
                if taken:
                    detail.append(f"{taken} of the spots {'goes' if taken == 1 else 'go'} to the claim above, which lands after it")
                dl = lg.get("deadlines") or {}
                if dl.get("waiver_run_ts") and t.get("process_ts") and dl["waiver_run_ts"] < t["process_ts"]:
                    detail.append(f"the waiver run ({dl.get('waiver_run_word')}) comes first, so a claim placed today still needs a drop")
            out.append({"kind": "sent", "id": f"sent:{slug('-'.join(t['get']) or t['rival'] or 'sent')}", "label": "Accepted", "text": text, "detail": detail})
            continue
        give, get = ", ".join(t["give"]) or "nothing", ", ".join(t["get"]) or "nothing"
        detail = [f"{t['hours_left']:.0f}h left"] if t.get("hours_left") is not None else []
        if t.get("my_delta_ppw") is not None:
            p_acc = acceptance.BASE if t.get("p_accept") is None else float(t["p_accept"])
            detail.append(f"{p_acc:.0%} to land{'' if t.get('p_accept') is not None else ' (the scan did not price this package; the prior)'} for {float(t['my_delta_ppw']):+.1f}/wk")
        cancelled = [g for g in t["give"] if spots is not None and g in spots.dropped]
        if cancelled:
            # A row above cuts a body in this offer: the click there says cancel first, and this row is the reminder
            # why (ESPN will not drop a player in a pending trade), not a second thing to weigh.
            out.append({"kind": "sent", "id": f"sent:{slug('-'.join(t['get']) or t['rival'] or 'sent')}", "label": "Cancel",
                        "text": f"cancel your {give} for {get} offer to {t['rival'] or 'them'}: the row above drops {', '.join(cancelled)}",
                        "detail": ["ESPN will not drop a player in a pending trade; re-send the offer without him if you still want the deal", *detail]})
            continue
        out.append({"kind": "sent", "id": f"sent:{slug('-'.join(t['get']) or t['rival'] or 'sent')}", "label": "Already sent",
                    "text": f"your {give} for {get} is still waiting on {t['rival'] or 'them'}", "detail": detail})
    return out


def processes_note(t: dict) -> str:
    """When ESPN executes an accepted trade: ", processes Wed 8:05 AM" in Dustin's clock (`HOME_TZ`) from `process_ts`
    on the row, `processes_iso` (machine-local) as the fallback; empty when the clock is unknown."""
    ms = t.get("process_ts")
    if ms:
        dt = datetime.fromtimestamp(ms / 1000, tz=HOME_TZ)
        return f", processes {dt.strftime('%a %I:%M %p').replace(' 0', ' ')}"
    iso = t.get("processes_iso")
    return f", processes {iso}" if iso else ""


def _pushed(lg: dict) -> list[dict]:
    """The one package to keep at the top until Dustin sends or skips it, and the trades list cleaned so the rulings
    memory only sees that one.

    One push at a time: a remembered one first (Claude's, or the math's from an earlier morning), else the biggest
    gain the math flags today. Two pushes that ship the same player would be alternatives, not a to-do list. A math
    push is only as good as this morning's math: once the row stops being `sendable` (a rival move left me overpaying
    at market, or the package no longer helps him) the memory does not keep it at "do this one". Claude's push
    carries his note as the reason and stays until he sends or skips it."""
    remembered = [t for t in lg["trades"] if t.get("pushed") and ((t["pushed"] or {}).get("source") == "claude" or sendable(t))]
    flagged = sorted([t for t in lg["trades"] if t.get("must_try")], key=lambda t: -t["my_delta_ppw"])
    pushed = (remembered or flagged)[:1]
    for t in lg["trades"]:
        if t not in pushed:
            t["must_try"] = False  # the card's word is final: rulings memory only records the row that was pushed
            t.pop("pushed", None)
    return pushed


# Depth and market warnings that ride along with a trade row: the card is the whole HTML email, so a caveat that only
# reached the detail tables would never be seen on a phone.
TRADE_WARN_PREFIXES = ("leaves me", "leaves them", "market says I", "they start", "they have to cut a body",
                       "he reads it as a lowball", "I get the best player", "they'd have to stream")


def accept_note(t: dict) -> str:
    """", coin flip (42%)": the bucket word and the number behind it (`model/acceptance.py`); the word alone on an
    older packet, nothing when the scan did not score it."""
    word = f", {t['accept_word']}" if t.get("accept_word") else ""
    return word + (f" ({t['p_accept']:.0%})" if t.get("p_accept") is not None else "")


def opponent_warn(t: dict, lg: dict) -> str | None:
    """"he is your opponent this week; accepted today it executes before kickoff": a package to the man I play Sunday
    changes both lineups in the matchup it is meant to win, and the row should say so before the paste goes out.
    "after the kickoff" when the league's review period runs past it (`deadlines.offer_after_kickoff`); None for
    anyone else, or an older packet with no opponent."""
    opp = (lg.get("opponent") or {}).get("team_id")
    if not opp or t.get("rival_team_id") != opp:
        return None
    dl = lg.get("deadlines") or {}
    if dl.get("offer_after_kickoff"):
        return f"he is your opponent this week; accepted today it executes after the {dl.get('next_kickoff_word') or 'next'} kickoff"
    return "he is your opponent this week; accepted today it executes before kickoff"


def _trade_item(t: dict, spots: Spots, push: bool, lg: dict | None = None) -> dict:
    """One package to go send: the offer, what it does for each side, the cut ESPN's position cap forces in the trade
    screen (without it the paste goes out and the screen answers "Too many players with default position WR"), what
    he is left with where I ask (so the paste cannot tell a one-QB team it is set at QB), the fallback, the push."""
    warn = [to_dustin(w) for w in t["why"] if w.startswith(TRADE_WARN_PREFIXES)]
    if lg and opponent_warn(t, lg):
        warn.append(opponent_warn(t, lg))
    them = "neutral for them" if abs(t["their_delta_ppw"]) < 0.05 else f"{t['their_delta_ppw']:+.1f} for them"
    drops, cut = spots.cut(t)
    text = (f"offer {t['rival'] or 'them'} your {', '.join(t['give'])} for {', '.join(t['get'])}: "
            f"+{t['my_delta_ppw']:.1f}/wk for you, {them}{accept_note(t)}")
    detail = []
    if cut:
        detail.append(cut.strip("; "))
    if t.get("after_line"):
        detail.append(t["after_line"])
    if t.get("fallback"):
        detail.append(t["fallback"]["text"])
    ex = executes_note((lg or {}).get("deadlines") or {}, "if he accepts today it executes")
    if ex:
        detail.append(ex[2:])
    if push:
        detail.append(push_line(t))
    thin_after = [r["pos"] for r in t.get("rival_after") or [] if any(st["wire"] for st in r["starters"]) or not r["starters"]]
    return {"kind": "trade", "id": f"trade:{slug('-'.join(t['get']))}", "label": "Trade (do this one)" if push else f"Trade ({trade_tag(t)})",
            "worth": sendable(t), "push": push, "rival": t.get("rival"), "give": list(t["give"]), "get": list(t["get"]), "warn": warn,
            "drops": drops, "text": text, "detail": detail, "thin_after": thin_after, "p_accept": t.get("p_accept")}


def _trade_items(lg: dict, spots: Spots, pushed: list[dict]) -> list[dict]:
    """The pushed package first, then the packages that help both sides, `TRADE_ROWS` rows in all unless the push
    needs more. No "reach" row: an offer only he would decline is not a thing to do today, and printing one anyway
    taught the card to nag about packages nobody takes."""
    return [_trade_item(t, spots, bool(t.get("pushed") or t.get("must_try")), lg) for t in trade_rows(lg, pushed)]


def trade_rows(lg: dict, pushed: list[dict]) -> list[dict]:
    """The packages that get a row: the push, then the sendable ones in scan order, `TRADE_ROWS` in all."""
    return pushed + [t for t in lg["trades"] if sendable(t) and t not in pushed][:max(TRADE_ROWS - len(pushed), 0)]


# Candidates the detail tables list under the rows, so a package the card left off is seen with its reason.
DETAIL_TRADES = 3


def row_word(t: dict, rows: list[dict]) -> str:
    """"row" / "not a row: costs him 0.6/wk": whether a candidate in the detail is on the card and, when not, the floor
    it missed (`trades.why_not_sendable`, the title-odds gate in `trades.apply_title_delta`). Oct 20: the detail led
    with a package that cost the rival 0.7/wk and lowered my title odds, and nothing said why it was not a row."""
    if any(t is r for r in rows):
        return "row"
    if sendable(t):
        return f"not a row: behind the {TRADE_ROWS} on the card"
    return "not a row" + (f": {t['why_not']}" if t.get("why_not") else "")


def trade_candidates(lg: dict) -> list[tuple[dict, str, str | None]]:
    """The detail's candidates, rows first, then the sendable, then the rest in scan order, `DETAIL_TRADES` in all:
    (package, its row word, the opponent warning or None). Shared by both renderers."""
    rows = trade_rows(lg, _pushed(lg))
    on_card = {id(r) for r in rows}
    cands = sorted(lg["trades"], key=lambda t: (id(t) not in on_card, not sendable(t)))[:DETAIL_TRADES]
    return [(t, row_word(t, rows), opponent_warn(t, lg)) for t in cands]


def _ledger(lg: dict) -> Spots:
    """The league's roster-spot ledger before any row has spent a spot. Players an injury row already moves (to IR,
    out in a trade) are not drop candidates for anyone else."""
    reserved = {r["name"] for r in lg.get("injuries") or [] if r["verdict"] in ("ir", "trade")}
    n_open = lg["open_spots"] if lg.get("open_spots") is not None else len(lg.get("open_spot_adds") or [])
    return Spots(lg, n_open, reserved)


def todos(lg: dict) -> list[dict]:
    """The literal things to do today in one league, in the order Dustin clicks through ESPN: answer an offer, the
    roster moves (IR, pickups with their drop, the drops nobody took with their add), then the lineup once the roster
    is what it will be, then trades to go send. Each item: {id, kind, label, text, moves?}. kind ∈ trade_in | lineup | injury |
    waiver | waiver_up | stream | cover | sent | trade | hold. Holds come last and the renderers print them as a
    footnote, not a step. Shared by both renderers.

    The lineup comes after the adds because an add changes it: the card used to say "set it this way" and then,
    two rows down, "add X and start him at WR", so the lineup was set twice and the first setting was wrong the
    moment the add went through. Now the pickup's start is a move on the lineup row, conditional on the add.

    A team out of the playoffs gets the offers, an activation ESPN is waiting on and the lineup row, nothing else.

    This is only the order and the push selection: each row kind has its own builder above, and the builders share
    one ledger (`ff.ledger.Spots`) so an activation and a pickup never spend the same drop. The ledger decides who
    takes a freed spot, in the order the card prints: an IR move's spot and a Drop-verdict player go to the first
    row that needs a spot (the waiver, the cover), and depth (`_depth_adds`) gets only what is still open after.

    `id` is stable for a given packet, so reads.json can rule on one row by name instead of arguing with the
    whole card in prose. Player names make the ids readable; `_unique_ids` keeps them unique within a league
    (two packages for the same player read `trade:<get>-for-<give>`, an Open-spot row is `open:<name>`).
    """
    out = _offer_items(lg)
    spots = _ledger(lg)
    inj = _injury_items(lg, spots)  # credits each IR move's spot and draws each activation's; the Drop-verdict players are the free drops
    dead = lg.get("playoff_status") == "out"
    out += [i for i in inj if i["verdict"] == "activate" or (i["verdict"] == "ir" and not dead)]
    added: set[str] = set()
    if dead:
        # The title run is over: nothing here is worth a claim, a drop or a trade. What ESPN needs done stays (an offer
        # to answer, an IR slot that blocks the lineup), then a fair lineup for the consolation game.
        row = _lineup_item(lg)
        return _unique_ids(out + [{**row, "detail": [*(row.get("detail") or []), "out of the playoffs: no more claims or drops here"]}])
    wv = _waiver_items(lg, spots, added)
    out += wv
    if not lg.get("idle"):  # no game this week: a one-week body is a claim spent on points that never count
        out += _cover_items(lg, spots, added)  # the need first: a stream at a position it covers is the same row (B14)
        out += _stream_items(lg, spots, added)
    # A Drop row a pickup above took as its drop folded into that row (B12); the rest print, and then depth fills
    # whatever spot is still open: the IR moves' and these drops', then the ones that were open this morning.
    left = [i for i in inj if i["verdict"] == "drop" and i["name"] not in spots.dropped]
    out += left
    _depth_adds(lg, [i for i in inj if i["verdict"] == "ir"] + left, spots, added)
    out += _open_spot_items(lg, spots, added)
    out += [_lineup_item(lg, out)]
    out += _sent_items(lg, spots)
    out += _trade_items(lg, spots, _pushed(lg))
    out += [i for i in inj if i["verdict"] == "trade"]
    out += [i for i in inj if i["kind"] == "hold"]
    return _unique_ids(out)


def _unique_ids(out: list[dict]) -> list[dict]:
    """One id per row, in place. `trade:<get>` says nothing about what I send, so two packages for the same player
    would share it and a `skip` in reads.json would strike both; those grow `-for-<give>`. Anything else still shared
    (two bodies whose names slug alike) gets a counter. A lone row keeps its short id, which is what reads.json and the
    rulings memory already use. Injury rows name the trade rows that ship the player by id, so they follow the rename.
    """
    shared = {k for k, n in Counter(x["id"] for x in out).items() if n > 1}
    for x in out:
        if x["id"] in shared and x["kind"] == "trade":
            x["id"] = f"{x['id']}-for-{slug('-'.join(x['give'])) or 'nothing'}"
    seen: Counter = Counter()
    for x in out:
        seen[x["id"]] += 1
        if seen[x["id"]] > 1:
            x["id"] = f"{x['id']}-{seen[x['id']]}"
    by_get: dict[str, list[str]] = {}
    for x in out:
        if x["kind"] == "trade":
            by_get.setdefault(f"trade:{slug('-'.join(x['get']))}", []).append(x["id"])
    for x in out:
        if x.get("trade_ids"):
            x["trade_ids"] = [i for tid in x["trade_ids"] for i in by_get.get(tid) or [tid]]
    return out


RULINGS = ("do", "skip", "amend", "push")  # push: do, and keep it at the top every morning until sent or skipped


def apply_reads(items: list[dict], r: dict | None) -> list[dict]:
    """Merge Claude's per-row verdicts from reads.json into the checklist.

    The card is the model's math and the read is judgment, and they are allowed to disagree — but the email has to
    end with one answer per row, not a card saying do it and a paragraph underneath saying don't. `skip` strikes the
    row and prints the reason on it; `amend` keeps it with the correction attached.
    """
    ruling = (r or {}).get("items") or {}
    for it in items:
        v = ruling.get(it["id"])
        if isinstance(v, str):
            v = {"verdict": v}
        v = v or {}
        it["ruling"] = (v.get("verdict") or "").lower() or None
        it["ruling_note"] = v.get("note")
    # Trades that ship the same player are alternatives, not a to-do list, and the card has to say so. Computed
    # after the rulings because a skipped row is no longer an alternative to anything: if two of three are struck,
    # the survivor is just the move.
    committed: dict[str, None] = {}
    for it in items:
        if it["kind"] != "trade" or it.get("ruling") == "skip":
            continue
        dup = next((g for g in it.get("give") or [] if g in committed), None)
        if dup:
            it["warn"] = [*it.get("warn", []), f"ships the same {dup} as the offer above, so these are alternatives, pick one"]
        committed.update(dict.fromkeys(it.get("give") or []))
    return items


# Sit risk worth a line in the card. An untouched Questionable sits at exactly 0.30, so anything at or below that is
# a designation rather than a decision, and listing them all just reprints the injury report beside the checklist.
# Above it means the research (or a bye) actually moved the number.
SIT_RISK_SHOWN = 0.35


def why_parts(lg: dict) -> list[str]:
    """Short reasons behind the checklist: the starters actually in doubt, and the game script when it moved a slot."""
    if lg.get("idle"):
        return []
    lw = lg["lineup_win"]
    starters = {n for names in lw["slots"].values() for n in names}
    flagged = [p for p in lg["roster"] if p["name"] in starters and not p.get("locked") and (p["p_zero"] >= SIT_RISK_SHOWN or p["bye"])]
    flagged.sort(key=lambda p: -p["p_zero"])
    why = []
    if flagged:
        why.append("; ".join(f"{p['name']} {sit_word(p)}" for p in flagged[:2]))
    ph = (lg.get("week_state") or {}).get("phase", "pre")
    # P(win) is already a badge at the top of the card. The game script only earns a line when it actually changed
    # something: that is exactly when the P(win) lineup differs from the plain highest-points one.
    if lg.get("lineup_diff") and lw.get("p_win") is not None and ph != "final":
        why.append(game_script(lw["p_win"]) + ", so this is not the highest-points lineup" + win_gain_note(lw))
    if ph != "final":
        why += [hold_note(h) for h in lw.get("held") or []]
        why += [f"{m['name']} plays {m['day']}, so the flex waits for {m['for']}" for m in lw.get("late_flex") or []]
    return why


def hold_note(h: dict) -> str:
    """"+0.8 at QB is noise, leave Caleb Williams in": a healthy starter the exact search would bench for under
    `lineup.MIN_SWAP_GAIN` points keeps his seat (`Lineup.held`, B18); the why line says so, so the lineup row's
    silence about him is a ruling, not a miss. The body who would have come in is in the packet (`for`) for the
    detail; the line stays short."""
    return f"+{h['gain']:.1f} at {h['slot']} is noise, leave {h['name']} in"


def held_line(lw: dict) -> str:
    """The detail's one line on the holds: "Held under the swap floor: Caleb Williams at QB over Kyler Murray
    (+0.8)"; empty when nothing was held (or an older packet has no `held`)."""
    held = lw.get("held") or []
    if not held:
        return ""
    return "Held under the swap floor: " + "; ".join(
        f"{h['name']} at {h['slot']}" + (f" over {h['for']}" if h.get("for") else "") + f" (+{h['gain']:.1f})" for h in held)


def game_script(p_win: float) -> str:
    return "underdog, favor upside" if p_win < 0.42 else ("favorite, play it safe" if p_win > 0.58 else "coin flip")


def win_after_note(lg: dict) -> str:
    """"~45% once Bo Nix and Chris Boswell are in": the P(win) with the card's pickups in the seats the lineup left
    empty (`packet.lineup_after`), when it differs from today's by a point or more; empty otherwise, or on an older
    packet without the number. Both renderers print it next to today's P(win) so "win 25%" on a card that fills
    two slots by Wednesday is not the number Dustin remembers (B15)."""
    lw, after = lg["lineup_win"], lg.get("lineup_after") or {}
    pw, pa, adds = lw.get("p_win"), after.get("p_win"), after.get("adds") or []
    if pw is None or pa is None or not adds or abs(pa - pw) < 0.01:
        return ""
    names = adds[0] if len(adds) == 1 else ", ".join(adds[:-1]) + " and " + adds[-1]
    return f"~{pa:.0%} once {names} {'is' if len(adds) == 1 else 'are'} in"


def win_note(lg: dict) -> str:
    """"win 25%", or "win 25% today, ~45% once Bo Nix is in" when the card's adds move it (`win_after_note`)."""
    pw = lg["lineup_win"].get("p_win")
    if pw is None:
        return "win ?"
    after = win_after_note(lg)
    return f"win {pw:.0%} today, {after}" if after else f"win {pw:.0%}"


def win_gain_note(lw: dict) -> str:
    """The P(win) the recommended lineup buys over the highest-points one, as ' (+2.1 pp P(win))'; empty when the
    packet has no number (an older packet, or no opponent)."""
    g = lw.get("win_gain")
    return f" (+{g * 100:.1f} pp P(win))" if g else ""


def watchlist(packet: dict) -> list[dict]:
    """Cross-league injury watch, one row per player instead of one per (player, league).

    Only two kinds of row survive: someone in this week's lineup, and someone the research actually turned up
    something on. A bare designation on a bench player is the injury report, not a briefing. A player on the Out
    line (`shared.injured`, a return timeline with a number) is not also a watch: Mike Evans read Doubtful in Watch
    and "out ~1 wk" in Out on the same card (B17).
    """
    starters = {lg["name"]: {n for ns in lg["lineup_win"]["slots"].values() for n in ns} for lg in packet["leagues"]}
    out = {w["name"] for w in packet["shared"].get("injured") or []}
    rows: dict[str, dict] = {}
    for w in packet["shared"]["injury_watchlist"]:
        if w.get("locked") or w["name"] in out:
            continue  # already played this week, or on the Out line; nothing to decide here
        starting = w["name"] in starters.get(w["league"], set())
        if not starting and not w.get("override_note"):
            continue
        r = rows.get(w["name"])
        if r is None:
            r = rows[w["name"]] = {**w, "leagues": []}
            r["starting"] = False
        r["leagues"].append(w["league"])
        r["starting"] = r["starting"] or starting
        r["override_note"] = r.get("override_note") or w.get("override_note")
        r["p_zero"] = max(r.get("p_zero") or 0.0, w.get("p_zero") or 0.0)
    return sorted(rows.values(), key=lambda r: (not r["starting"], -(r["p_zero"] or 0.0), r["name"]))


def injured_list(packet: dict) -> list[dict]:
    """Cross-league return timelines, one row per player, longest absence first."""
    rows: dict[str, dict] = {}
    for w in packet["shared"].get("injured") or []:
        r = rows.get(w["name"])
        if r is None:
            r = rows[w["name"]] = {**w, "leagues": []}
        r["leagues"].append(w["league"])
        r["override_note"] = r.get("override_note") or w.get("override_note")
        if (w.get("weeks_out") or 0) > (r.get("weeks_out") or 0):
            r["weeks_out"], r["return_week"] = w["weeks_out"], w.get("return_week")  # the longer absence sets the date
    return sorted(rows.values(), key=lambda r: (-(r["weeks_out"] or 0), r["name"]))


def note_word(w: dict) -> str:
    """" — <Claude's note>" without its trailing period: the Watch and Out lines are joined with "; ", and a note
    ending in "." printed "back around week 12.;" (B17). Empty when there is no note."""
    note = (w.get("override_note") or "").strip().rstrip(".")
    return f" — {note}" if note else ""


def watch_line(w: dict) -> str:
    """One watchlist entry with the override note (Claude's research) if there is one."""
    return f"{w['name']} {w['status'].title()} ({', '.join(w.get('leagues') or [w['league']])}){note_word(w)}"


def injured_line(w: dict) -> str:
    when = "the season" if w.get("return_week") is None and (w.get("weeks_out") or 0) >= 4 else f"~{w['weeks_out']:.0f} wk{'s' if w['weeks_out'] >= 1.5 else ''}"
    back = f", back wk {w['return_week']}" if w.get("return_week") else ""
    return f"{w['name']} out {when}{back} ({', '.join(w.get('leagues') or [w['league']])}){note_word(w)}"


AI_TELLS = [
    ("—", "em dash; use a comma or a period"),
    (r"\bnot (?:just |only |merely )?\w[\w' ]{0,30}, but\b", "'not X, but Y' reframe"),
    (r"\b(worth noting|that said|ultimately|it's important to|in today's|game-changer|leverage|robust|seamless|delve)\b", "stock AI phrase"),
    (r"\b(projection|projected|model|points per week|ppw|Claude)\b", "paste message mentions the model or numbers"),
]


def voice_lint(reads: dict) -> list[str]:
    """Flag the well-known AI-writing tells in Claude's prose so the routine can rewrite before sending.
    The last pattern only applies to the paste message (a real person receives it)."""
    import re
    out = []
    for lg, r in reads.items():
        for field in ("read", "paste", "reply"):
            txt = (r or {}).get(field) or ""
            if not txt:
                continue
            for pat, why in AI_TELLS[:3] + (AI_TELLS[3:] if field in ("paste", "reply") else []):
                if re.search(pat, txt, flags=re.I):
                    out.append(f"{lg}.{field}: {why}")
            if field in ("paste", "reply") and len(txt) > 280:
                out.append(f"{lg}.{field}: too long for a chat message ({len(txt)} chars)")
    return out


def detail_line(x: dict) -> str:
    """The grey line under a row, joined: "+3 pts this week · waivers: priority #7, lands Wed 1:00 AM"."""
    return " · ".join(d for d in x.get("detail") or [] if d)


def hold_line(x: dict) -> str:
    """A hurt player kept on the bench: not a step, a footnote under the list, with Claude's note if there is one."""
    line = x["text"] + (f" ({detail_line(x)})" if detail_line(x) else "")
    if x.get("ruling") == "skip":
        line = f"~~{line}~~"
    if x.get("ruling_note"):
        line += f" ({x['ruling_note']})"
    return line


def item_line(x: dict) -> str:
    """One checklist row for the markdown body, with Claude's ruling folded into it rather than argued below it."""
    label, text = x["label"], x["text"]
    if x.get("ruling") == "skip":
        label, text = f"~~{label}~~", f"~~{text}~~"
    line = f"**{label}:** {text}"
    if detail_line(x) and x.get("ruling") != "skip":
        line += f" _({detail_line(x)})_"
    if x.get("warn") and x.get("ruling") != "skip":
        line += f" — {'; '.join(x['warn'])}"
    if x.get("ruling_note"):
        line += f" — **{'skip' if x.get('ruling') == 'skip' else 'note'}:** {x['ruling_note']}"
    return line


def read_lint(packet: dict, reads: dict | None) -> list[str]:
    """Check reads.json against the checklist it is ruling on: typo'd ids silently do nothing, and a trade row with
    no ruling is the old failure mode — three offers on the card and a paragraph that only picks one."""
    reads = reads or {}
    out = []
    ids_by_league = {lg["name"]: {x["id"]: x for x in todos(lg)} for lg in packet["leagues"]}
    for name in reads:
        if name not in ids_by_league:
            out.append(f"{name}: no league by that name in the packet ({', '.join(ids_by_league) or 'none'})")
    for name, known in ids_by_league.items():
        ruled = (reads.get(name) or {}).get("items") or {}
        for key, v in ruled.items():
            if key not in known:
                out.append(f"{name}.items['{key}']: no such row; ids are {', '.join(known)}")
                continue
            verdict = (v if isinstance(v, str) else (v or {}).get("verdict") or "").lower()
            if verdict not in RULINGS:
                out.append(f"{name}.items['{key}']: verdict must be one of {', '.join(RULINGS)}, got '{verdict}'")
            elif verdict != "do" and not (isinstance(v, dict) and v.get("note")):
                out.append(f"{name}.items['{key}']: '{verdict}' needs a note saying why")
            elif verdict == "push" and known[key]["kind"] != "trade":
                out.append(f"{name}.items['{key}']: 'push' is for trade rows only")
        # A paste that tells him he is "set at QB" when the row says the wire starts for him at QB after the trade
        # is the 2026-10-07 failure: the prose contradicted the math on a fact the rival knows better than anyone.
        paste = ((reads.get(name) or {}).get("paste") or "").lower()
        for key, x in known.items():
            if x["kind"] == "trade" and paste and ruled.get(key) is not None and (ruled[key] if isinstance(ruled[key], str) else (ruled[key] or {}).get("verdict", "")).lower() != "skip":
                for pos in x.get("thin_after") or []:
                    if any(phrase in paste for phrase in (f"set at {pos.lower()}", f"deep at {pos.lower()}", f"{pos.lower()} depth", f"spare {pos.lower()}")):
                        out.append(f"{name}.paste: says he is set at {pos}, but the row says the wire starts for him at {pos} after the trade")
        for key, x in known.items():
            if x["kind"] == "trade" and key not in ruled:
                out.append(f"{name}.items['{key}']: trade row has no ruling (do / skip / amend)")
            if x["kind"] == "injury" and x.get("verdict") in INJURY_NEEDS_RULING and key not in ruled:
                out.append(f"{name}.items['{key}']: {x['verdict']} verdict on a hurt player has no ruling (do / skip / amend)")
    return out


def row_adds(x: dict) -> list[str]:
    """The bodies a row brings in: the wire body it carries as `add` (a waiver, cover or stream row) and the depth or
    open-spot adds it names (`adds`). Every builder that spends a spot sets one of them, so `card_lint` reads the
    rows' fields and never their words."""
    out = [x["add"]["name"]] if x.get("add") else []
    return out + [n for n in x.get("adds") or [] if n not in out]


def card_lint(lg: dict, rows: list[dict] | None = None) -> list[str]:
    """Check the card as a whole, after the rows are built and Claude's rulings are in (a skipped row is off the
    card). Every row on the Oct 20 card was right about its own numbers; the mess was five builders spending the same
    spots in the wrong order, which no row test sees. These are the five contradictions that card carried (B19):

    1. a body is added by at most one row (Boswell: the Stream row and the Cover row);
    2. no row cuts a healthy body while a Drop-verdict player, a free drop, is still unspent on it or any row above
       (Henderson for a kicker, with Grupe's Drop row two lines down);
    3. no recommended starter scores 0 this week while a bench or wire body eligible for the slot would score (Grupe
       seated at K: the optimizer never seats a zero since B15, so a seated one is a stale packet);
    4. the Stream and Cover rows never bring a body in at the same position;
    5. every trade candidate in the detail says whether it is a row and, when not, why (`row_word`);
    6. no row adds a body I already have a claim in on, or spends the drop that claim spends (B20).

    `ff render-email` prints each warning next to `read_lint`'s. The fix for a warning is a `skip` on the extra row in
    reads.json today, and a TODO line for the builder that let it through; a note under the other row is not a ruling.
    """
    rows = [x for x in (todos(lg) if rows is None else rows) if x.get("ruling") != "skip"]
    out: list[str] = []
    # 6. (B20) no row adds a body I already have a claim in on, or spends the drop that claim spends; the claim-in
    #    rows are records of clicks made in the app, so they are not adds here and never cut a healthy body
    claims = lg.get("pending_claims") or []
    claimed_adds = {c["add"] for c in claims if c.get("add")}
    claimed_drops = {c["drop"]: c["add"] for c in claims if c.get("drop")}
    for x in rows:
        if x.get("claimed"):
            continue
        for n in row_adds(x):
            if n in claimed_adds:
                out.append(f"{x['id']} adds {n}, who you already have a claim in on: skip it")
        if x.get("drop") in claimed_drops:
            out.append(f"{x['id']} drops {x['drop']}, the drop your claim on {claimed_drops[x['drop']]} already spends: skip it or amend the drop")
    seen: dict[str, str] = {}
    for x in rows:
        if x.get("claimed"):
            continue
        for n in row_adds(x):
            if n in seen:
                out.append(f"{n} is added by two rows ({seen[n]} and {x['id']}): skip one")
            else:
                seen[n] = x["id"]
    free, spent = free_drops(lg), set(claimed_drops)
    for x in rows:
        d = x.get("drop")
        if not d or x.get("claimed"):
            continue
        left = [n for n in free if n not in spent and n != d]
        if d not in free and left:
            out.append(f"{x['id']} cuts {d} while {', '.join(left)} (Drop verdict, a free drop) still "
                       f"{'stands' if len(left) == 1 else 'stand'}: the free drop goes first")
        spent.add(d)
    if (lg.get("week_state") or {}).get("phase", "pre") != "final" and not lg.get("idle"):
        rec = lg["lineup_win"]["slots"]
        by_name = {p["name"]: p for p in lg["roster"]}
        starters = {n for ns in rec.values() for n in ns}
        for slot, names in rec.items():
            pos = _slot_positions(slot)
            for n in names:
                p = by_name.get(n)
                if p is None or p.get("locked") or week_ev(p) > 0:
                    continue
                live = [q["name"] for q in lg["roster"] if q["name"] not in starters and q["pos"] in pos and q.get("slot") != "IR"
                        and not q.get("locked") and week_ev(q) > 0]
                live += [w["name"] for w in lg.get("waivers") or [] if w["pos"] in pos and (w.get("week_slot") or w["pos"]) == slot
                         and (w.get("delta_week") or 0.0) > 0 and w["name"] not in live]
                if live:
                    out.append(f"the lineup seats {n} at {slot} for 0 this week while {', '.join(live)} would score: the optimizer "
                               f"never seats a zero, so the packet is stale (re-run ff packet)")
    covered = {x["pos"] for x in rows if x["kind"] == "cover" and x.get("pos")}
    for x in rows:
        if x["kind"] == "stream" and x.get("add") and x["add"]["pos"] in covered:
            out.append(f"Stream and Cover both bring a {x['add']['pos']} in ({x['id']} and cover:{slug(x['add']['pos'])}): skip one")
    for t, word, _ in trade_candidates(lg):
        if word == "not a row":
            out.append(f"the detail lists {', '.join(t['get'])} for {', '.join(t['give'])} as not a row and does not say why: "
                       f"the scan set no why_not (an old packet; re-run ff packet)")
    return out


def action_card(packet: dict, reads: dict | None = None, show_ids: bool | None = None) -> str:
    """Checklist-first: literal things to do today per league, then a one-line why and Claude's read.

    `show_ids` prints each row's reads.json key. It defaults to on exactly when there are no reads yet, which is the
    draft the routine reads before writing its rulings; the copy that reaches Dustin never carries them.
    """
    L = [f"# FF briefing — {packet['generated'][:10]}", ""]
    sh = packet["shared"]
    show_ids = (not reads) if show_ids is None else show_ids
    reads = reads or {}
    for lg in packet["leagues"]:
        me = lg["odds"].get(str(lg["my_team_id"])) or {}
        final = (lg.get("week_state") or {}).get("phase") == "final"
        L.append(f"## {lg['league_name']}")
        L.append(f"_{lg['my_record']} · {opponent_words(lg)}{'' if final or lg.get('idle') else ' · ' + win_note(lg)} · playoffs {me.get('playoff_pct', '?')}% · title {me.get('title_pct', '?')}%_")
        pl = phase_line(lg)
        if pl:
            L.append(f"**{pl}**")
        L.append("")
        r = reads.get(lg["name"]) or {}
        rows = apply_reads(todos(lg), r)
        for x in (x for x in rows if x["kind"] != "hold"):
            L.append(f"- {item_line(x)}" + (f"  `[{x['id']}]`" if show_ids else ""))
        holds = [x for x in rows if x["kind"] == "hold"]
        if holds:
            L.append("")
            L.append("**Holding:** " + "; ".join(hold_line(x) + (f"  `[{x['id']}]`" if show_ids else "") for x in holds))
        L.append("")
        why = why_parts(lg)
        if why:
            L.append("_Why: " + " · ".join(why) + "_")
        if r.get("read"):
            L.append(f"**Claude's read:** {r['read']}")
        if r.get("paste"):
            L.append(f"**Paste to {r.get('paste_to') or 'the rival'}:** \"{r['paste']}\"")
        if r.get("reply"):
            L.append(f"**Reply to {r.get('reply_to') or 'the offer'}:** \"{r['reply']}\"")
        L.append("")
    watch = watchlist(packet)
    if watch:
        L.append("**Watch:** " + "; ".join(watch_line(w) for w in watch))
    hurt = injured_list(packet)
    if hurt:
        L.append("**Out:** " + "; ".join(injured_line(w) for w in hurt))
    if sh["exposure"]:
        L.append("**Exposure:** " + ", ".join(f"{k} ({len(v)}x)" for k, v in sh["exposure"].items()))
    return "\n".join(line if (not line or line.startswith("#") or line.startswith("- ")) else line + "  " for line in L)


def offer_rows(lg: dict, r: dict | None) -> list[dict]:
    """The incoming-offer rows of one league with Claude's rulings folded in, in `incoming_trades` order: the same
    `offer:` ids and `skip` / `amend` / `do` mechanics as the briefing card, so the alert email ends with one answer per
    offer instead of a verdict badge and a read underneath arguing with it."""
    return [x for x in apply_reads(todos(lg), r) if x["kind"] == "trade_in"]


def offer_card(packet: dict, reads: dict | None = None, show_ids: bool | None = None) -> str:
    """Just the incoming offers (for the alert email): verdict line, why, and Claude's reply, per league with an offer.
    `show_ids` prints each row's reads.json key, on by default exactly when there are no reads yet (the draft the
    trade-offer routine reads before ruling)."""
    show_ids = (not reads) if show_ids is None else show_ids
    reads = reads or {}
    L = [f"# FF trade offer — {packet['generated'][:10]}", ""]
    for lg in packet["leagues"]:
        if not lg.get("incoming_trades"):
            continue
        L.append(f"## {lg['league_name']}")
        L.append("")
        r = reads.get(lg["name"]) or {}
        for t, x in zip(lg["incoming_trades"], offer_rows(lg, r)):
            why = f". {'; '.join(t['why']) or 'even swap on paper'}"
            x = {**x, "label": VERDICT_WORD[t["verdict"]], "text": x["text"] + why}
            L.append(f"- {item_line(x)}" + (f"  `[{x['id']}]`" if show_ids else ""))
        L.append("")
        if r.get("read"):
            L.append(f"**Claude's read:** {r['read']}")
        if r.get("reply"):
            L.append(f"**Reply to {r.get('reply_to') or 'the offer'}:** \"{r['reply']}\"")
        L.append("")
    if len(L) == 2:
        L.append("No incoming offers pending.")
    return "\n".join(line if (not line or line.startswith("#") or line.startswith("- ")) else line + "  " for line in L)


def render(packet: dict, detail: bool = True, reads: dict | None = None, only_incoming: bool = False) -> str:
    """Action card first; full tables after a divider (omit with detail=False). only_incoming: just the offer card."""
    if only_incoming:
        return offer_card(packet, reads)
    head = action_card(packet, reads)
    if not detail:
        return head
    return head + "\n\n---\n\n_Full detail below._\n\n" + render_detail(packet)


def render_detail(packet: dict) -> str:
    """The full tables after the card: the shared blocks, then one section per league."""
    L = _detail_shared(packet)
    for lg in packet["leagues"]:
        L += _detail_matchup(lg) + _detail_roster(lg) + _detail_trades(lg) + _detail_odds(lg)
    return "\n".join(L)


def _detail_shared(packet: dict) -> list[str]:
    L = []
    sh = packet["shared"]
    L.append(f"# Detail — {packet['generated'][:10]}\n")
    if sh["injury_watchlist"]:
        L.append("## Injury watchlist (ambiguous designations on my rosters)")
        for w in sh["injury_watchlist"]:
            risk = "already played this week" if w.get("locked") else sit_word(w)
            L.append(f"- **{w['name']}** ({w['pos']}, {w['team']}) — {w['status']} in *{w['league']}*; {risk}" + (f"; {w['notes']}" if w.get("notes") else "") + (f"; {w['override_note']}" if w.get("override_note") else ""))
        L.append("")
    if sh["exposure"]:
        L.append("## Exposure (held in 2+ leagues)")
        L.append(", ".join(f"{k} ({', '.join(v)})" for k, v in sh["exposure"].items()))
        L.append("")
    if sh.get("usage_error"):
        L.append(f"> usage metrics unavailable: {sh['usage_error']}\n")
    if sh.get("pending_trades_error"):
        L.append(f"> could not read pending trades: {sh['pending_trades_error']}\n")
    return L


def playoff_weight_note(lg: dict) -> str:
    """" · playoff weeks weighted ×1.4" from the packet's `playoff_weight` (`season.week_weight`), or nothing when
    no playoff week is left or the weight is a plain 1."""
    pw = lg.get("playoff_weight") or {}
    if lg.get("playoff_status") == "out":
        return ""
    if by := pw.get("by_week"):
        return " · playoff weeks weighted " + ", ".join(f"{t} ×{v:.1f}" for t, v in by.items())
    w = pw.get("weight")
    if w is None or not pw.get("weeks") or abs(w - 1.0) < 0.05:
        return ""
    wks = pw["weeks"]
    span = f"week {wks[0]}" if len(wks) == 1 else f"weeks {wks[0]}-{wks[-1]}"
    return f" · playoff {span} weighted ×{w:.1f}"


def clocks_line(lg: dict) -> str:
    """" · waivers run Wed 1:00 AM · a trade executes 24h after acceptance": the league's clocks from the deadlines
    block, for the header of both renderers. Empty when the packet predates the block."""
    dl = lg.get("deadlines") or {}
    parts = []
    if dl.get("waiver_run_word"):
        parts.append(f"waivers run {dl['waiver_run_word']}")
    if dl.get("trade_review_hours") is not None:
        parts.append(f"a trade executes {dl['trade_review_hours']}h after acceptance")
    return "".join(f" · {p}" for p in parts)


def _detail_matchup(lg: dict) -> list[str]:
    """The league header, the odds line, the matchup and the recommended lineup."""
    L = [f"\n---\n# {lg['league_name']} (`{lg['name']}`) — Week {lg['week']}"]
    acq = f"FAAB left ${lg['faab_remaining']}" if lg.get("faab_remaining") is not None else f"waiver priority #{lg.get('waiver_rank')}"
    L.append(f"Record {lg['my_record']} · {acq} · weeks remaining {lg['weeks_remaining']}{clocks_line(lg)}  ")
    me = lg["odds"].get(str(lg["my_team_id"])) or {}
    if me:
        L.append(f"Playoff odds **{me['playoff_pct']}%** · title odds **{me['title_pct']}%** · expected wins {me['exp_wins']}{playoff_weight_note(lg)}")
    opp = lg["opponent"]
    if opp.get("name"):
        theirs = "their set lineup" if opp.get("lineup") == "set" else "their projected lineup"
        L.append(f"\n## Matchup vs {opp['name']} ({theirs} {opp['mu']} ± {opp['sd']})")
    lw, le = lg["lineup_win"], lg["lineup_ev"]
    L.append(f"Recommended lineup (max P(win){' = ' + str(lw['p_win']) if lw.get('p_win') is not None else ''}), proj {lw['mu']} ± {lw['sd']}; current ESPN lineup proj {lg['current_lineup_mu']}")
    L.append("")
    by_name = {p["name"]: p for p in lg["roster"]}
    for slot, names in lw["slots"].items():
        L.append(f"- {slot}: " + ", ".join(n + (f" ({game_note(by_name[n])})" if n in by_name and game_note(by_name[n]) else "") for n in names))
    if lg["lineup_diff"]:
        L.append(f"Differs from the pure-points lineup ({le['mu']}){win_gain_note(lw)}: " + "; ".join(f"{d['name']} in {d['in']} lineup ({d['ev']} ± {d['sd']})" for d in lg["lineup_diff"]))
    if held_line(lw):
        L.append(held_line(lw))
    L.append("")
    L.append(f"Bench: {', '.join(lw['bench'])}")
    return L


def _detail_roster(lg: dict) -> list[str]:
    """The roster table, the waiver table and the handcuffs."""
    L = ["\n## My roster (this week expected pts · ROS/g · game · usage · flags)", "| player | pos | wk | ROS/g | game | usage | flags |", "|---|---|---|---|---|---|---|"]
    for p in lg["roster"]:
        L.append(f"| {p['name']} | {p['pos']} | {week_ev(p):.1f} | {p['mu_ros']} | {game_note(p)} | {usage_note(p)} | {_flags(p)} |")

    L.append("\n## Waivers")
    if lg["waivers"]:
        faab = lg.get("faab_remaining") is not None
        L.append("| target | pos | wk μ | ROS/g | vs my starter | " + ("bid | " if faab else "") + "why |")
        L.append("|---|---|---|---|---|" + ("---|" if faab else "") + "---|")
        for w in lg["waivers"][:6]:
            d = (f"+{w['delta_over_starter']:.1f} at {w['slot']}" if w['delta_over_starter'] > 0 else f"depth ({w['delta_over_starter']:.1f} vs {w['slot']})") if w['slot'] else "depth"
            L.append(f"| {w['name']} | {w['pos']} | {w['mu_week']} | {w['mu_ros']} | {d} | " + (f"${w['bid']} | " if faab else "") + f"{'; '.join(w['why'][:4])} |")
    else:
        L.append("Nothing worth a claim.")
    if lg["handcuffs"]:
        L.append("")
        L.append("Handcuffs: " + "; ".join(f"{h['handcuff']} for {h['starter']} ({'FA' if h['owner_team_id'] is None else 'owned'})" for h in lg["handcuffs"]))
    return L


def _detail_trades(lg: dict) -> list[str]:
    """Incoming offers, my open offers and the scan's candidates."""
    L = ["\n## Incoming offers"]
    if lg.get("incoming_trades"):
        for t in lg["incoming_trades"]:
            mk = f" · market {t['market_get']} for {t['market_give']}" if t.get("market_give") and t.get("market_get") else ""
            L.append(f"- **{VERDICT_WORD[t['verdict']]}** — {incoming_line(t)}{mk}. {'; '.join(t['why']) or 'even swap on paper'}")
    else:
        L.append("None pending.")
    if lg.get("outgoing_trades"):
        L.append("Your open offers: " + "; ".join(
            f"{', '.join(t['give'])} for {', '.join(t['get'])} with {t['rival']} (accepted{processes_note(t)})" if t.get("accepted")
            else f"{', '.join(t['give'])} for {', '.join(t['get'])} to {t['rival']}" for t in lg["outgoing_trades"]))

    L.append("\n## Trade candidates")
    if lg["trades"]:
        for t, word, opp in trade_candidates(lg):
            td = f" · title odds me {t.get('my_title_delta', '?'):+} / them {t.get('their_title_delta', '?'):+}" if "my_title_delta" in t else ""
            pa = f" · p(accept) {t['p_accept']:.2f} ({t.get('accept_word') or 'he would decline'}: {'; '.join(t.get('accept_why') or [])})" if t.get("p_accept") is not None else ""
            after = f" · {t['after_line']}" if t.get("after_line") else ""
            why = "; ".join([*t["why"], *([opp] if opp else [])])
            L.append(f"- **{word}** — **Give {', '.join(t['give'])} → get {', '.join(t['get'])}** from {t['rival']}: me {t['my_delta_ppw']:+.1f} ppw, them {t['their_delta_ppw']:+.1f} ppw{td}{pa}{after}. {why}")
    else:
        L.append("No mutually beneficial package found this week.")
    return L


def _detail_odds(lg: dict) -> list[str]:
    L = ["\n## League odds", "| team | record | playoff % | title % | exp wins |", "|---|---|---|---|---|"]
    for _tid, o in sorted(lg["odds"].items(), key=lambda kv: -kv[1]["title_pct"]):
        L.append(f"| {'**' if o['is_me'] else ''}{o['name']}{'**' if o['is_me'] else ''} | {o['record']} | {o['playoff_pct']} | {o['title_pct']} | {o['exp_wins']} |")
    L.append("\nRival needs: " + "; ".join(f"{lg['odds'].get(tid, {}).get('name', tid)}: " + ", ".join(f"{pos} {v}" for pos, v in n.items() if v) for tid, n in lg["rival_needs"].items()))
    return L
