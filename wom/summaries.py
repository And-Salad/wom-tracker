"""Written summaries of a player's period, generated with the Claude API.

The expensive half of this file is deliberately small. Everything Claude sees
is assembled here as a compact digest - a few hundred tokens of numbers we
already have - so a summary costs a fraction of a cent and the prompt stays the
only thing worth tuning.

Nothing is generated unless the data actually moved: each summary records a
hash of its digest, and an unchanged digest is skipped rather than re-billed.
"""

import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone

from . import gameplay, periods, winners
from .config import data_dir, group_only
from .icons import SKILL_ORDER
from .scheduler import zone
from .util import fmt_datetime, fmt_hours, fmt_int, parse_api_time, pretty_metric

log = logging.getLogger(__name__)

# Sonnet 5 at low effort. Turning a table of numbers into a few paragraphs sits
# well inside Sonnet's range, and at $2/$10 per million tokens a summary costs
# well under a cent. Change `summary_model` in the config to try another.
DEFAULT_MODEL = "claude-sonnet-5"
DEFAULT_EFFORT = "low"

# The scheduled summaries ride the first update of the local day: the day
# just gone, the week behind it on Mondays, the month behind it on the 1st.
# They used to wait for six in the morning, which was the first update slot
# after midnight when there were only four a day. There are now one hundred
# and forty four, so the first one after the window closes is minutes old
# rather than hours, and nothing is gained by sitting on it.

# A ceiling, not a target: the prompt sets the length, the model is never told
# this number, and only what is written is billed. It has to be well clear of
# the few paragraphs wanted because thinking counts toward it too - at 1200 a
# model that thought for a while had its note cut off mid-sentence.
MAX_TOKENS = 8000

# What a note is assumed to come to, for the estimate printed before spending.
TYPICAL_TOKENS = 1200

# Per million tokens, for the estimate the CLI prints before spending anything.
PRICING = {"claude-opus-5": (5.0, 25.0), "claude-opus-4-8": (5.0, 25.0),
           "claude-sonnet-5": (2.0, 10.0), "claude-haiku-5-5": (0.1, 0.5)}

# Offered on the admin page, cheapest last.
SUMMARY_MODELS = ("claude-opus-5", "claude-sonnet-5", "claude-haiku-5-5")

# Choices the page used to offer, and what a config that still holds one
# means now. Haiku 4.5 refuses the effort setting every request here sends,
# so nothing was ever written with it.
REPLACED_MODELS = {"claude-haiku-4-5": "claude-haiku-5-5"}

# How hard the model works before answering, which moves both the bill and the
# quality. Offered beside the model because it is the same kind of decision:
# it was a setting only reachable by hand-editing config.json on the volume,
# which for a hosted deployment meant it was not reachable at all.
SUMMARY_EFFORTS = ("low", "medium", "high")

DEFAULT_PROMPT = """\
You write short progress notes about Old School RuneScape players for a small
group of friends who track each other's accounts.

You will be given one player's figures for a single period. Write 2-4 short
paragraphs, in plain prose, addressed to the group rather than to the player.

- Lead with whatever is genuinely the most interesting thing in the numbers.
- Name specific skills, bosses and totals. Numbers are the point.
- Note what they clearly focused on, and anything that stopped or started.
- If a milestone was hit in the period, mention it.
- If the period was quiet, say so plainly and briefly. Do not invent activity
  or pad it out.

Do not use headings, bullet points, or emoji. Do not congratulate or cheerlead.
Do not speculate about intentions beyond what the numbers support.

Write only conclusions you have already checked, and never correct yourself on
the page: no "wait", no "actually", no claim revised halfway through. Work the
comparison out first, and if the figures do not support it, write a different
sentence.

The figures come from periodic snapshots, not continuous tracking, and a "Data
coverage" line says what this period was actually measured from and to.

- When the baseline sits before the period opened, the totals span that gap as
  well. Say so, and describe the work as spread across the dark stretch rather
  than done in a burst here - it was logged when the reading landed, not
  necessarily earned in this period.
- When the earliest reading falls well inside the period, whatever came before
  it is missing. Say the figures are a partial view rather than a quiet spell.
- When no pair of readings covers the period at all, do not report it as
  inactivity. Say plainly that the account was not measured, and write nothing
  else about their progress.
- Otherwise say nothing about coverage. Only raise it when it changes how the
  numbers should be read.

Some players' own game clients report what happened during a session - a quest
finished, an achievement diary done, a combat task, a pet, which drop filled a
collection log slot. Where a digest carries a "Reported" block, prefer
those over the raw totals for what to actually write about: they are the things
somebody would tell the group. They are opt-in per player, so an account with
none of them was not silent, it was not reporting - never read an empty block
as a quiet period, and never compare two players on how much of it they have.

A reported event says all it knows about itself. Where a collection log entry
names its source, that is what dropped it; where it names none, the item is
all you have, and the item alone is what you write. Never take the source from
somewhere else in the block - the boss they killed most that day, the tasks
they were doing - and never say what dropped something because it sounds like
it should have. A log slot beside a night at Alchemical Hydra was a medium
clue, and the recap that put the two together made a drop up.
"""


def base_prompt_path(kind="player"):
    return _prompt_file("summary_prompt" if kind == "player" else "group_prompt")


def period_prompt_path(period_key, kind="player"):
    stem = "summary_prompt" if kind == "player" else "group_prompt"
    return _prompt_file("{}_{}".format(stem, period_key))


GROUP_PROMPT = """\
You write a short group round-up for a handful of friends who track each
other's Old School RuneScape accounts.

You will be given one period's figures, side by side, for the players who were
active in it - at most the ten who did the most by the competition's rule.

Begin your reply with a single line naming the winner, exactly:

    WINNER: <the account's display name, spelled as given>

Copy the name from the digest's "Winner:" line exactly, or write
"WINNER: nobody" wherever that line names nobody - whether because the period
was empty or because too little of a month was watched for it to count. That
line is read by the site, not by the group, so give it one name and nothing
else. Then leave a blank line and write the paragraphs.

Write exactly three short paragraphs, in plain prose, addressed to the group.

- Open with the winner the digest names and say plainly why they won by the
  competition's rule. The digest's "Competition:" line states that rule, and
  it is not the same on both boards - do not describe one board's rule while
  reporting the other's standings. Do not judge it yourself and do not name a
  different winner: the standings in the digest are the answer, and the site
  colours a calendar by them. If it was close, say so and name the runner-up.
  Where the digest says the month is not awarded, open by saying so and why -
  too few of its days were watched with everyone on file - and crown nobody.
  The standings still stand as a record of who did the most work; they are
  just not a title.
- Then pick out what is actually notable: a standout skill or boss, someone who
  changed what they were doing, anyone whose numbers fell away from their usual.
- Give the standings as a list, in the digest's order, and list exactly the
  accounts the digest lists. It is the competition's rule that decides the
  order, not raw experience. Where that rule counts experience only up to
  level 99, an account that spent the period past 99 in everything can place
  low on a big number - say so where it happens rather than leaving it looking
  like an error.
- The digest carries only the accounts that were active in the period, and at
  most the top ten of them. Everyone else is left out on purpose. Write about
  the ones you are given, name nobody you were not given, and never say who
  went quiet or that anyone was missing - you cannot see them, so anything you
  say about them is invented. Where the digest says how many were left out,
  it is fine to say in passing that the rest did nothing measurable, but do
  not name them or guess at why.
- Close with a comparison or two that puts the numbers in perspective - who is
  pulling ahead, who is gaining on whom, how the group did overall.

Do not use headings, bullet points, or emoji. Do not congratulate or cheerlead,
and do not hand out consolation prizes. If nobody did much, say so. Try to
add in dry humor or ways to get a little laugh without swinging for the
fences.

Write only conclusions you have already checked. Work out whether a comparison
is true before you start the sentence, and if the figures do not support it,
write a different sentence. Never correct yourself on the page: no "wait", no
"actually", no revising a claim halfway through. A round-up that argues with
itself in front of the group is worse than one that says less. Each account's
standings line carries two figures - what counts toward the cap and the total -
so read the one you mean before saying who out-gained whom.

Coverage is not the same for every player: each one's "Coverage" line says what
their figures were actually measured from and to. A player measured across a
long gap has everything from that gap folded into their totals, and a player
with no readings at all shows zeros that mean "not seen", not "did nothing".
Never rank someone up or down on that without saying it is why, and never name
a winner on a total that spans a longer stretch than everyone else's.

Some players' own game clients report what happened during a session - a quest
finished, an achievement diary done, a combat task, a pet, which drop filled a
collection log slot. Where a digest carries a "Reported" block, prefer
those over the raw totals for what to actually write about: they are the things
somebody would tell the group. They are opt-in per player, so an account with
none of them was not silent, it was not reporting - never read an empty block
as a quiet period, and never compare two players on how much of it they have.

A reported event says all it knows about itself. Where a collection log entry
names its source, that is what dropped it; where it names none, the item is
all you have, and the item alone is what you write. Never take the source from
somewhere else in the block - the boss they killed most that day, the tasks
they were doing - and never say what dropped something because it sounds like
it should have. A log slot beside a night at Alchemical Hydra was a medium
clue, and the recap that put the two together made a drop up.
"""


def prompt_path(config=None, period=None, kind="player"):
    """Which file supplies the prompt for a period.

    One base file covers every period. Drop in a `summary_prompt_week.txt`
    (or _day, _month - and `group_prompt_*` for the round-up) and that period
    uses it instead: a daily note and a monthly retrospective often want
    different instructions, but nobody should have to maintain six files to
    get started.
    """
    stem = "summary_prompt" if kind == "player" else "group_prompt"
    if period is not None:
        key = period if isinstance(period, str) else period.key
        specific = _prompt_file("{}_{}".format(stem, key))
        if os.path.exists(specific):
            return specific
    return _prompt_file(stem)


def _prompt_file(name):
    return os.path.join(data_dir(), name + ".txt")


def load_prompt(config=None, period=None, kind="player"):
    """The tunable system prompt, created from the default on first use."""
    path = prompt_path(config, period, kind)
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(DEFAULT_PROMPT if kind == "player" else GROUP_PROMPT)
    with open(path, encoding="utf-8") as handle:
        return handle.read().strip()


# What a player's own client reported while they were playing. Wise Old Man's
# milestones are 99s and thresholds - real, but a thin slice of an evening.
# These are the things somebody would actually mention: a quest finished, a
# diary done, a pet, which drop filled a collection log slot. They are stored
# whole as they arrive and the Milestones page has always read them; the
# round-up, the one thing whose job is writing about the period, was the last
# thing that never saw them.
#
# Deaths are not among them, though they arrive on the same webhook and have
# their own shelf in the Gallery. A round-up is about what somebody did, and a
# recap that reaches for the deaths is writing about the thing they would
# least like read back to them.
REPORTED_KINDS = gameplay.FEED_KINDS

REPORTED_LABELS = {"collection": "Collection log", "quest": "Quest",
                   "diary": "Diary", "combat_task": "Combat task",
                   "pet": "Pet"}

# Said in both digests wherever the block appears at all. This is the one part
# of a digest that is opt-in per player: it arrives only from accounts that
# put the URL in a second box in Dink. An empty block therefore means "we were
# not told", exactly as an empty coverage window means "not measured" - and a
# model left to guess would read it as an account that did nothing worth
# reporting, which is the opposite of true for whoever has not opted in.
REPORTED_CAVEAT = ("(Reported events are opt-in per player. An account with"
                   " none is one we were not told about, not one that did"
                   " nothing.)")


def _reported(database, player_ids, since, until, limit=40):
    """[(display name, one line)] for what was reported during a window."""
    if not player_ids:
        return []
    out = []
    for row in database.feed_events(REPORTED_KINDS, player_ids=player_ids,
                                    since=since, until=until, limit=limit):
        try:
            payload = json.loads(row["payload"] or "{}")
        except ValueError:
            payload = {}
        label = REPORTED_LABELS.get(row["kind"], row["kind"])
        detail = gameplay.detail(row["kind"], payload)
        name = (row["subject"] or "").strip()
        text = "{}: {}".format(label, name) if name else label
        if detail:
            text += " ({})".format(detail)
        out.append((row["display_name"] or row["username"], text))
    # Oldest first, so a list of an evening reads in the order it happened.
    return list(reversed(out))


# -- the digest -----------------------------------------------------------

def build_digest(database, config, player, window):
    """Everything Claude is told about one player's window, as plain text.

    Everything as it stood when the window closed, never as it stands now.
    The hash of this decides whether a note is written again, and with
    today's total in it a finished window looked changed every time the
    player gained anything: one player's failed note then had the whole group
    written, and paid for, again on every run until it went through.
    """
    since, until = window.start_iso(), window.end_iso()
    lines = ["Player: {}".format(player["display_name"]),
             "Account type: {}".format(pretty_metric(player["type"] or "unknown")),
             "Period: {} ({})".format(window.label, _period_noun(window.period))]
    lines += _coverage(database, player, window)

    overall = database.overall_at(player["id"], until)
    if overall:
        lines.append("At the end of the period: total level {}, {} total XP".format(
            fmt_int(overall["level"]), fmt_int(overall["value"])))
    hours = database.values_at(player["id"], until, "computed")
    if hours:
        lines.append("Efficient hours by then: {} played, {} bossed".format(
            fmt_hours(hours.get("ehp")), fmt_hours(hours.get("ehb"))))

    skills = database.metric_gains(player["id"], since, "skill", until=until)
    total_xp = sum(v for k, v in skills.items() if k != "overall")
    lines.append("")
    lines.append("Experience gained this period: {}".format(fmt_int(total_xp)))
    ranked = [(m, v) for m, v in skills.items() if m != "overall" and v]
    ranked.sort(key=lambda kv: -kv[1])
    if ranked:
        lines.append("XP by skill (largest first):")
        for metric, value in ranked:
            lines.append("  {:<14} {}".format(pretty_metric(metric), fmt_int(value)))
    else:
        lines.append("No experience gained this period.")

    levels = _levels_gained(database, player, since, until)
    if levels:
        lines.append("")
        lines.append("Levels gained: " + ", ".join(
            "{} +{} (now {})".format(pretty_metric(m), gained, now)
            for m, gained, now in levels))

    bosses = database.metric_gains(player["id"], since, "boss", until=until)
    killed = sorted(((m, v) for m, v in bosses.items() if v), key=lambda kv: -kv[1])
    lines.append("")
    if killed:
        lines.append("Boss kills this period:")
        for metric, value in killed:
            lines.append("  {:<28} {}".format(pretty_metric(metric), fmt_int(value)))
    else:
        lines.append("No boss kills this period.")

    activities = database.metric_gains(player["id"], since, "activity", until=until)
    done = sorted(((m, v) for m, v in activities.items() if v), key=lambda kv: -kv[1])
    if done:
        lines.append("")
        lines.append("Clues, collection log and other activities:")
        for metric, value in done:
            lines.append("  {:<28} +{}".format(pretty_metric(metric), fmt_int(value)))

    milestones = [row for row in database.achievements(
        player_ids=[player["id"]], since=since, limit=50)
        if row["achieved_at"] and row["achieved_at"] < until]
    if milestones:
        lines.append("")
        lines.append("Milestones reached this period:")
        for row in milestones:
            lines.append("  {} ({})".format(
                row["name"], fmt_datetime(row["achieved_at"], "%d %b")))

    reported = _reported(database, [player["id"]], since, until)
    if reported:
        lines.append("")
        lines.append("Reported by their own client this period:")
        for _who, text in reported:
            lines.append("  " + text)
        lines.append(REPORTED_CAVEAT)

    return "\n".join(lines)


def _week_context(database, players, window, board):
    """What a weekly round-up needs beyond the week's own totals.

    A week is not judged in its own right on either leaderboard - the day and
    the month are - so on the figures alone it would read as a third
    competition nobody is playing. What it is for is review: who took each of
    its days, and where that leaves the month it sits in.
    """

    lines = ["", "Days of this week, and who took each:"]
    won = winners.daily_winners(database, players, window.start, window.end,
                                board=board)
    names = {p["username"]: p["display_name"] for p in players}
    tally = {}
    for day in sorted(won):
        found = won[day]
        if found["live"]:
            continue
        if found["winner"]:
            tally[found["winner"]] = tally.get(found["winner"], 0) + 1
            lines.append("  {}: {}".format(day, names.get(found["winner"],
                                                          found["winner"])))
        else:
            lines.append("  {}: nobody ({})".format(
                day, found["reason"] or "no result"))
    if tally:
        lines.append("  Days taken this week: {}".format(", ".join(
            "{} {}".format(names.get(u, u), n)
            for u, n in sorted(tally.items(), key=lambda kv: -kv[1]))))

    start, end = winners.month_range(window.end)
    # As far as this week, and no further. Run on to today, the digest of a
    # finished week changed daily, and was written again whenever asked.
    end = min(end, window.end)
    points = winners.month_points(database, players, start, end, board=board)
    counted = winners.counted_days(database, players, start, end, board)
    lines.append("")
    lines.append("The month so far ({} - {} days counted), running average"
                 " points per day, which is what the month is awarded on:"
                 .format(start.strftime("%B %Y"), counted))
    scored = [(u, v) for u, v in sorted(points.items(), key=lambda kv: -kv[1])
              if v]
    if scored:
        # Same trim as the standings above: a month table with a tail of
        # zeroes is the roster, not the race.
        for username, score in scored[:TOP_N]:
            lines.append("  {}: {:.2f}".format(names.get(username, username),
                                               score))
        if len(scored) > TOP_N:
            lines.append("  ({} more scored below these.)"
                         .format(len(scored) - TOP_N))
    else:
        lines.append("  Not enough days counted yet to stand anybody up.")
    return lines


# How the order was arrived at, said once per board. This used to be three
# lines of Maxing spelled out here whatever board was asking, so a Grinding
# digest opened by naming Grinding as the competition and then explained its
# own standings by a rule that has no cap and no 99 in it. Two contradictory
# statements of the rule in one digest, and the model got to pick.
STANDINGS_RULE = {
    "maxing": ["Standings by the Maxing rule - a ninety-nine takes a day, then",
               "two beat one; failing that, experience counted only up to level",
               "99 in each skill, since past that a skill stops levelling."],
    "grinding": ["Standings by the Grinding rule - total experience gained, all",
                 "of it, with no cap at level 99 and no credit for reaching",
                 "one."],
}


# How many of the standings the round-up is actually shown. A roster grows
# and a recap that lists all of it reads as a phone book: the tail is the same
# sentence about somebody who did nothing, and the model spends its three
# paragraphs on them instead of on the month. Ten is enough for a podium, a
# midfield and a bubble.
TOP_N = 10


def _was_active(row, stirred=()):
    """Did this account actually do anything in the period?

    Any experience at all counts, on either board - the cap only changes how
    much of it is scored, never whether it happened. A row of zeros is either
    a quiet period or an unmeasured one, and neither is worth a line.
    """
    return bool(row["nines"] or row["raw"] or row["capped"]
                or row["name"] in stirred)


def _stirred(database, players, since, until):
    """Display names of accounts the standings row alone would miss.

    The standings measure the period the way the calendar does, between the
    readings that bracket its days; the blocks below measure it from the
    window's own edges. The two disagree at the margins, and an account the
    charts credit with a session should not drop out of the round-up because
    the other measurement rounded it to nothing.

    Reported events count here as well, and have to: a diary, a quest step or
    a collection log slot can land without moving a single skill, and those
    are exactly the things a round-up would rather write about than totals.
    """
    stirred = {who for who, _text in _reported(
        database, [player["id"] for player in players], since, until,
        limit=400)}
    for player in players:
        if player["display_name"] in stirred:
            continue
        skills = database.metric_gains(player["id"], since, "skill", until=until)
        if any(value for metric, value in skills.items() if metric != "overall"):
            stirred.add(player["display_name"])
    return stirred


def _shortlist(ranked, stirred=()):
    """The rows the digest actually carries, and a line about the rest.

    The full ranking still decides the winner and still decides the order -
    only what is written out is trimmed, so the calendar square and the
    round-up cannot disagree about who won.
    """
    active = [row for row in ranked if _was_active(row, stirred)]
    shown = active[:TOP_N]
    idle = len(ranked) - len(active)
    note = []
    if idle or len(active) > len(shown):
        note.append("Listed below are the top {} of the {} accounts that were"
                    " active; {} of the {} tracked did nothing measurable in"
                    " this period.".format(len(shown), len(active), idle,
                                           len(ranked)))
        note.append("Write about the accounts listed and no others. Do not"
                    " name the ones left out or read their absence as having"
                    " gone quiet.")
    return shown, note


def _ranking_lines(ranked, board="maxing", shown=None, note=(), called=None,
                   names=None):
    """The order the group's own rule puts them in, for the digest.

    Worked out here rather than left to the model, so the round-up and the
    calendar square beside it cannot name different winners. `shown` is the
    slice of that order actually written out; the winner and whether the
    month counts still come from the whole of it.

    `called` is the calendar's own verdict on a day, from daily_winners, and
    where it is given the winner is simply copied from it. Working the day
    out again here missed the calendar's other tests - a day not everybody
    was tracked through, or one the tracker never polled, is blank on the
    calendar, and the round-up for it was handing it to the top row anyway.
    """

    averaged = ranked and ranked[0]["points"] is not None
    voided = bool(ranked and ranked[0].get("voided"))
    lines = list(STANDINGS_RULE.get(board, STANDINGS_RULE["maxing"]))
    lines.extend(note)
    if voided:
        lines.append("This month is not awarded: only {} of its days were watched"
                     .format(ranked[0].get("days")))
        lines.append("with everyone on file, and a month needs {}. Say so plainly -"
                     .format(winners.MIN_MONTH_DAYS))
        lines.append("the order below is who did the most work, not who won:")
    elif averaged:
        lines.append("Over a period longer than a day the order is the average of")
        lines.append("its days, so one big day does not decide the whole of it:")
    else:
        lines.append("")
    for place, row in enumerate(ranked if shown is None else shown, start=1):
        lines.append("  {}. {} - {}{} new 99s, {} xp toward 99s,"
                     " {} xp in total{}".format(
            place, row["name"],
            "{:.2f} pts a day, ".format(row["points"]) if averaged else "",
            row["nines"], fmt_int(row["capped"]), fmt_int(row["raw"]),
            "  (only measured from partway into the period)" if row["short"] else ""))
    # Decided the same way the calendar decides it, or a month with no day
    # the whole group was tracked through would still be handed to somebody.
    top = ranked[0] if ranked else None
    empty = ("nobody - too little of the month was watched for it to count"
             if voided else "nobody - the period was empty")
    if called is not None:
        winner = ((names or {}).get(called["winner"], called["winner"])
                  if called["winner"] else None)
        if called["reason"]:
            empty = "nobody - {}".format(called["reason"])
    elif top is None or voided:
        winner = None
    elif averaged:
        winner = top["name"] if top["points"] else None
    else:
        # The board's own test, not "any experience": a Maxing day spent
        # entirely past 99 has raw experience and no score, and is empty.
        winner = top["name"] if winners.moved(top, board) else None
    lines.append("")
    lines.append("Winner: {}".format(winner or empty))
    lines.append("")
    return lines


# How each competition is judged, said plainly enough for the round-up to
# judge the same way rather than reaching for the most obvious number.
BOARD_RULES = {
    "maxing": "Maxing - judged on experience gained up to level 99 in each"
              " skill. Reaching a 99 takes the period outright, and experience"
              " past 99 does not count.",
    "grinding": "Grinding - judged on total experience gained, all of it, with"
                " no cap and no special credit for reaching a 99.",
}


def build_group_digest(database, config, players, window, board="maxing"):
    """The period's figures for the players who actually played it.

    Built from the same numbers the individual summaries use rather than from
    their prose: comparisons need the figures, and this way the round-up does
    not depend on the individual write-ups having been generated first.

    Only the top ten accounts that moved are written out. The whole roster used
    to go in, which as it grew meant most of the digest - and most of what the
    model had to work with - was rows of zeroes belonging to people who were
    not there.

    The competition's own rule goes at the top, because the two boards are the
    same figures judged differently and a round-up handed only the numbers
    would pick the winner the numbers suggest rather than the one who won.
    """

    since, until = window.start_iso(), window.end_iso()
    ranked = winners.ranking(database, players, window, board=board)
    shown, note = _shortlist(ranked, _stirred(database, players, since, until))
    # Ranking order, and only the accounts written up above: a figures block
    # for somebody the standings never named is a paragraph waiting to happen
    # about a player the round-up was told to leave out.
    by_username = {player["username"]: player for player in players}
    compared = [by_username[row["username"]] for row in shown
                if row["username"] in by_username]

    lines = ["Competition: {}".format(BOARD_RULES.get(board, board)),
             "Period: {} ({})".format(window.label, _period_noun(window.period)),
             "Players compared: {} of {} tracked".format(len(compared),
                                                         len(players)), ""]
    called = None
    if window.period == "day":
        called = winners.daily_winners(database, players, window.start,
                                       window.end, board=board).get(window.key)
    lines.extend(_ranking_lines(
        ranked, board, shown=shown, note=note, called=called,
        names={p["username"]: p["display_name"] for p in players}))
    if window.period == "week":
        lines.extend(_week_context(database, players, window, board))

    said = False
    for player in compared:
        skills = database.metric_gains(player["id"], since, "skill", until=until)
        total_xp = sum(v for k, v in skills.items() if k != "overall")
        top = sorted(((m, v) for m, v in skills.items() if m != "overall" and v),
                     key=lambda kv: -kv[1])[:3]
        bosses = database.metric_gains(player["id"], since, "boss", until=until)
        kills = sum(bosses.values())
        best_boss = max(bosses.items(), key=lambda kv: kv[1]) if bosses else None
        activities = database.metric_gains(player["id"], since, "activity", until=until)
        levels = _levels_gained(database, player, since, until)
        milestones = [row["name"] for row in database.achievements(
            player_ids=[player["id"]], since=since, limit=25)
            if row["achieved_at"] and row["achieved_at"] < until]
        # As the window closed, for the reason build_digest gives.
        overall = database.overall_at(player["id"], until)

        lines.append("{} ({})".format(
            player["display_name"], pretty_metric(player["type"] or "unknown")))
        lines.append("  XP gained: {}".format(fmt_int(total_xp)))
        lines.append("  Top skills: {}".format(
            ", ".join("{} {}".format(pretty_metric(m), fmt_int(v)) for m, v in top)
            or "none"))
        lines.append("  Boss kills: {}{}".format(
            fmt_int(kills),
            "  (most: {} {})".format(pretty_metric(best_boss[0]), fmt_int(best_boss[1]))
            if best_boss else ""))
        if levels:
            lines.append("  Levels: {}".format(", ".join(
                "{} +{} (now {})".format(pretty_metric(m), g, n)
                for m, g, n in levels)))
        clues = sum(v for m, v in activities.items() if m.startswith("clue_scrolls_")
                    and m != "clue_scrolls_all")
        log_slots = activities.get("collections_logged", 0)
        if clues or log_slots:
            lines.append("  Clues: {}   Collection log: +{}".format(
                fmt_int(clues), fmt_int(log_slots)))
        if milestones:
            lines.append("  Milestones: {}".format("; ".join(milestones[:6])))
        reported = [text for _who, text
                    in _reported(database, [player["id"]], since, until, limit=12)]
        if reported:
            lines.append("  Reported: {}".format("; ".join(reported)))
            said = True
        if overall:
            lines.append("  Standing: total level {}, {} total XP".format(
                fmt_int(overall["level"]), fmt_int(overall["value"])))
        # Coverage varies wildly between players, and a ranking that ignores
        # that is a ranking of who happened to be measured.
        #
        # Not `note`: that name holds the shortlist's instruction about the
        # accounts left out, which _ranking_lines has already been given. It
        # survives only because nothing reads it after this point, which is
        # not a property worth leaving for the next edit to discover.
        for line in _coverage(database, player, window):
            lines.append("  " + line.replace("Data coverage: ", "Coverage: ").strip())
        lines.append("")

    # Only where somebody reported something. Said against a roster where
    # nobody has opted in, it explains an absence nothing on the page can see.
    if said:
        lines.append(REPORTED_CAVEAT)

    return "\n".join(lines).rstrip()


def _coverage(database, player, window):
    """How well the stored readings actually cover this window.

    Gains are the difference between two snapshots, and Wise Old Man only has
    the snapshots it has. When the one a window is measured from sits days or
    weeks outside it, the figures cover that whole stretch: the experience was
    logged when the reading landed, not necessarily earned in this period.
    Telling Claude that is the difference between a fair note and an invented
    burst of activity.
    """
    since, until = window.start_iso(), window.end_iso()
    start, end = database.snapshot_bounds(player["id"], since, until)
    counted = database.query_one(
        "SELECT COUNT(*) AS n FROM snapshots WHERE player_id=?"
        " AND captured_at>=? AND captured_at<?", (player["id"], since, until))
    inside = counted["n"] if counted else 0

    if start is None or end is None or start["id"] == end["id"]:
        lines = ["Data coverage: no pair of readings covers this period. Every"
                 " figure below is zero because nothing was measured, not"
                 " because nothing was done."]
        anchor = _nearest_reading(database, player, window)
        if anchor:
            lines.append("  " + anchor)
        return lines

    opened = parse_api_time(since)
    measured = parse_api_time(start["captured_at"])
    lines = ["Data coverage: {} reading{} inside the period, measured from {}"
             " to {}.".format(inside, "" if inside == 1 else "s",
                              fmt_datetime(start["captured_at"], "%d %b %H:%M"),
                              fmt_datetime(end["captured_at"], "%d %b %H:%M"))]
    behind = (opened - measured).total_seconds()
    if behind > 6 * 3600:
        lines.append(
            "  That baseline is {} before the period even opened, so the"
            " figures below span that gap as well. The account was not seen"
            " during it: treat the totals as work spread across the whole"
            " stretch, logged when the reading finally landed, rather than as"
            " a burst inside this period.".format(_duration(behind)))
    elif -behind > 6 * 3600:
        lines.append(
            "  There is no reading from the start of the period - the earliest"
            " is {} into it, so anything done before that is missing from the"
            " figures below.".format(_duration(-behind)))
    return lines


def _nearest_reading(database, player, window):
    """Where this account stood at the reading closest to an unmeasured window.

    A window that predates tracking has nothing to report, and saying only
    "nothing was measured" leaves the reader with no idea who this person is.
    The nearest reading either side is not a measurement of the period, and the
    prompts are told to present it as the landmark it is rather than as a
    figure for the window.
    """
    opened, closed = window.start_iso(), window.end_iso()
    before = database.query_one(
        "SELECT id, captured_at FROM snapshots WHERE player_id=? AND captured_at<?"
        " ORDER BY captured_at DESC LIMIT 1", (player["id"], opened))
    after = database.query_one(
        "SELECT id, captured_at FROM snapshots WHERE player_id=? AND captured_at>=?"
        " ORDER BY captured_at ASC LIMIT 1", (player["id"], closed))
    if before is None and after is None:
        return "  Nothing is stored for this account from any date."
    if before is None:
        chosen, side = after, "after"
    elif after is None:
        chosen, side = before, "before"
    else:
        edge = parse_api_time(opened)
        chosen, side = (
            (before, "before")
            if abs((edge - parse_api_time(before["captured_at"])).total_seconds())
            <= abs((parse_api_time(after["captured_at"]) - edge).total_seconds())
            else (after, "after"))
    # Keyed by when the reading was taken, not by a snapshot id: the metrics
    # table stopped carrying one when it went to storing only what changed, so
    # this query had been raising on every window an account was not tracked
    # through - which is precisely the case this whole function exists for.
    overall = database.overall_at(player["id"], chosen["captured_at"])
    if overall is None:
        return None
    return ("Nearest reading {} this period: {} - total level {}, {} XP."
            " That is a landmark, not a figure for the period.".format(
                side, fmt_datetime(chosen["captured_at"], "%d %b %Y"),
                fmt_int(overall["level"]), fmt_int(overall["value"])))


def _duration(seconds):
    days = int(seconds // 86400)
    if days >= 1:
        return "{} day{}".format(days, "" if days == 1 else "s")
    hours = max(1, int(seconds // 3600))
    return "{} hour{}".format(hours, "" if hours == 1 else "s")


def _period_noun(period):
    return {"day": "one day", "week": "one week",
            "month": "one month"}.get(period, period)


def _levels_gained(database, player, since, until=None):
    """(metric, levels gained, level at the end) for skills that levelled up."""
    out = []
    for skill in SKILL_ORDER + ("overall",):
        rows = database.metric_history(player["id"], skill, "skill", since=since)
        if until:
            rows = [r for r in rows if r["captured_at"] < until]
        levels = [r["level"] for r in rows if r["level"] is not None]
        if len(levels) >= 2 and levels[-1] > levels[0]:
            out.append((skill, int(levels[-1] - levels[0]), int(levels[-1])))
    return out


def digest_hash(digest):
    return hashlib.sha256(digest.encode("utf-8")).hexdigest()[:16]


# -- the call -------------------------------------------------------------

class SummaryError(Exception):
    """Generating a summary failed; the caller decides whether that matters."""


def _client(config):
    import anthropic
    key = (config.get("anthropic_api_key") or "").strip()
    if key:
        return anthropic.Anthropic(api_key=key)
    # No key in the config: fall back to the environment or a logged-in
    # profile, which is how the SDK resolves credentials by default.
    if not (os.environ.get("ANTHROPIC_API_KEY")
            or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        raise SummaryError(
            "no Anthropic API key - add one under Options, or set ANTHROPIC_API_KEY")
    return anthropic.Anthropic()


def setting(config, name, kind="player", fallback=None):
    """A model or effort setting, which the round-up may have its own of.

    One pair covered both kinds, and they are not the same job: a player note
    is a paragraph of colour, where a round-up has to follow a stated rule,
    respect a computed winner and handle a month it must not award. Left
    unset the round-up uses whatever the notes use, which is what every
    config written before this said.
    """
    chosen = ""
    if kind == "group":
        chosen = (config.get("group_" + name) or "").strip()
    chosen = chosen or (config.get("summary_" + name) or "").strip() or fallback
    return REPLACED_MODELS.get(chosen, chosen)


def estimate(config, system, digest, kind="player"):
    """Token count and cost for a request, without sending it."""
    client = _client(config)
    model = setting(config, "model", kind, DEFAULT_MODEL)
    counted = client.messages.count_tokens(
        model=model, system=system,
        messages=[{"role": "user", "content": digest}])
    input_rate, output_rate = PRICING.get(model, PRICING[DEFAULT_MODEL])
    cost = (counted.input_tokens * input_rate
            + TYPICAL_TOKENS * output_rate) / 1e6
    return counted.input_tokens, cost


def generate(config, system, digest, kind="player"):
    """Ask Claude for one summary. Returns (text, usage dict)."""
    import anthropic
    client = _client(config)
    model = setting(config, "model", kind, DEFAULT_MODEL)
    effort = setting(config, "effort", kind, DEFAULT_EFFORT)
    try:
        response = client.messages.create(
            model=model,
            max_tokens=MAX_TOKENS,
            output_config={"effort": effort},
            system=system,
            messages=[{"role": "user", "content": digest}],
        )
    except anthropic.AuthenticationError as exc:
        raise SummaryError("the Anthropic API key was rejected") from exc
    except anthropic.PermissionDeniedError as exc:
        raise SummaryError("that API key is not allowed to use this model") from exc
    except anthropic.NotFoundError as exc:
        raise SummaryError("unknown model: {}".format(model)) from exc
    except anthropic.RateLimitError as exc:
        raise SummaryError(
            "rate limited by the Anthropic API; try again shortly") from exc
    except anthropic.APIStatusError as exc:
        raise SummaryError("Anthropic API error {}: {}".format(
            exc.status_code, exc.message)) from exc
    except anthropic.APIConnectionError as exc:
        raise SummaryError("could not reach the Anthropic API") from exc

    if response.stop_reason == "refusal":
        raise SummaryError("the model declined to answer")
    # Half a note reads as a whole one until its last line, and stored it
    # would stand: the window counts as written.
    if response.stop_reason == "max_tokens":
        raise SummaryError("the answer was cut off at {} tokens".format(
            MAX_TOKENS))
    text = "\n".join(block.text for block in response.content if block.type == "text")
    if not text.strip():
        raise SummaryError("the model returned nothing")
    usage = {"input_tokens": response.usage.input_tokens,
             "output_tokens": response.usage.output_tokens, "model": model}
    return text.strip(), usage


# -- orchestration --------------------------------------------------------

def summarise_player(database, config, player, window, force=False):
    """Generate and store one summary for one window. Returns (text, note)."""
    digest = build_digest(database, config, player, window)
    fingerprint = digest_hash(digest)
    existing = database.summary(player["id"], window.period, window.key)
    if existing and existing["digest_hash"] == fingerprint and not force:
        return existing["text"], "unchanged"

    system = load_prompt(config, window.period)
    text, usage = generate(config, system, digest)
    database.save_summary(player["id"], window, text, fingerprint, usage,
                          digest=digest, prompt_hash=digest_hash(system))
    return text, "generated ({} in, {} out)".format(
        usage["input_tokens"], usage["output_tokens"])


def due_periods(database, now=None, config=None):
    """Which summaries today owes, on the calendar the schedule runs on.

    The first update after midnight covers the day just gone. Mondays add the
    week behind them, and the first of the month adds the month. Nothing is
    time-gated beyond that: a window is owed from the moment it closes until
    something writes it, which is also what catches up a machine that was off
    on the day it should have run.

    Everything is judged in the configured time zone so it lines up with the
    update schedule rather than drifting against the viewer's own clock.
    """

    now = (now or datetime.now(timezone.utc)).astimezone(zone())

    # A period is owed when its newest complete window has not been written
    # yet. That is what catches up a machine asleep on the day itself: the
    # Monday window stays unwritten until something writes it.
    # Only the group is owed anything. A celebrity never gets a note, so
    # counting one here would call every window unwritten for ever.
    roster = [p["id"] for p in group_only(database.players(), config or {})]
    owed = []
    for period in periods.SUMMARY_PERIODS:
        window = periods.latest_window(period, now)
        if _missing(database, period, window.key, roster):
            owed.append(period)
    return owed


def _missing(database, period, window_key, roster):
    """True when this window still needs writing - player notes or the group one.

    Every tracked account has to have one, not merely somebody. Asked whether
    any note existed for the window, one player's failed call - a rate limit,
    a dropped connection - called the window done for all of them and nothing
    ever went back for it, because a window is only ever offered while it is
    owed. The same answer meant an account added on Tuesday never got the
    windows the others already had.

    Costing nothing to be wrong about: the notes that do exist are skipped on
    their unchanged digest without reaching the API, so a window reopened for
    one player is one call, not a roster's worth.
    """
    if not roster:
        return False            # nobody to write about; nothing is owed
    written = database.query_one(
        "SELECT COUNT(DISTINCT player_id) AS n FROM summaries"
        " WHERE period=? AND window_key=? AND player_id IN ({})".format(
            ",".join("?" * len(roster))),
        [period, window_key] + roster)
    if not written or written["n"] < len(roster):
        return True
    # Only the periods the group recap covers can be owed one. Asked about a
    # week, this used to answer "missing" forever - there is no weekly group
    # recap to find - so every run re-wrote every player's weekly note.
    if period not in periods.GROUP_PERIODS:
        return False
    # Every board owes its own round-up for the window. Asking about one of
    # them would call the window done while the other had nothing written.
    return any(database.group_summary(period, window_key, board) is None
               for board in winners.BOARDS)


def maybe_write_summaries(database, config, now=None):
    """Write whatever summaries the calendar owes, after an update pass.

    Updates run every hour; summaries do not. Returns how many were
    actually written - zero when the feature is off, when today's are already
    done, or when nothing a summary describes has changed.
    """
    if not config.get("summaries_enabled"):
        return 0

    keys = due_periods(database, now, config)
    if not keys:
        return 0
    players = group_only(database.players(), config)
    if not players:
        return 0

    results = summarise_all(database, config, players, keys)
    written = sum(1 for r in results
                  if not r.get("failed") and r["note"].startswith("generated"))
    log.info("summaries: wrote %d across %s", written, ", ".join(keys))
    return written


def summarise_group(database, config, players, window, force=False,
                    board="maxing"):
    """Generate and store one board's group round-up for one window."""
    digest = build_group_digest(database, config, players, window, board)
    fingerprint = digest_hash(digest)
    existing = database.group_summary(window.period, window.key, board)
    if existing and existing["digest_hash"] == fingerprint and not force:
        return existing["text"], "unchanged"

    system = load_prompt(config, window.period, kind="group")
    text, usage = generate(config, system, digest, kind="group")
    winner, text = split_winner(text, players)
    database.save_group_summary(window, text, fingerprint, usage, winner=winner,
                                board=board, digest=digest,
                                prompt_hash=digest_hash(system))
    return text, "generated ({} in, {} out)".format(
        usage["input_tokens"], usage["output_tokens"])


WINNER_LINE = re.compile(r"^\s*WINNER:\s*(.+?)\s*$", re.IGNORECASE)


def split_winner(text, players):
    """Pull the named winner off the front of a round-up, if it named one.

    The prompt asks for one line before the prose so the calendar on the
    Round-ups page has something to colour a day by. It is taken off the text
    rather than left in it: the line is for the machine, and a reader should
    see the paragraphs the round-up has always been.

    A name that matches no tracked account is dropped rather than stored. The
    model is asked for an exact display name and usually gives one, but a
    calendar keyed on a name nothing can look up would just be blank squares
    that look like a bug.
    """
    lines = (text or "").lstrip().splitlines()
    if not lines:
        return None, text
    match = WINNER_LINE.match(lines[0])
    if match is None:
        return None, text
    rest = "\n".join(lines[1:]).lstrip("\n")
    named = match.group(1).strip().strip(".").lower()
    for player in players:
        if named in (player["username"], (player["display_name"] or "").lower()):
            return player["username"], rest
    if named in ("none", "nobody", "no one", "-"):
        return None, rest
    log.warning("round-up named a winner nothing matches: %r", match.group(1))
    return None, rest


def summarise_all(database, config, players, period_keys=None, force=False,
                  progress=None, now=None):
    """Write the newest complete window of each period. Returns result dicts."""
    keys = period_keys or ["day"]
    results = []
    for player in players:
        for key in keys:
            window = periods.latest_window(key, now)
            entry = {"player": player["display_name"], "period": window.label}
            try:
                _text, note = summarise_player(database, config, player, window, force)
                entry["note"] = note
            except SummaryError as exc:
                entry["note"] = "failed: {}".format(exc)
                entry["failed"] = True
                log.warning("summary failed for %s/%s: %s",
                            player["display_name"], key, exc)
            except Exception as exc:
                entry["note"] = "failed: {}".format(exc)
                entry["failed"] = True
                log.exception("summary crashed for %s/%s", player["display_name"], key)
            results.append(entry)
            if progress:
                progress(entry)

    # One recap per window per board, after the individual notes, and only
    # for the windows a leaderboard has something to say about - a quarter or
    # a year has no result to put beside it on either.
    #
    # It always compares the whole roster, never the caller's subset: there is
    # a single stored recap per window, so writing one from a partial
    # selection would file a two-player comparison as the verdict for everyone.

    # The group, which is the whole roster less the celebrities: a famous
    # account would win every round-up it was allowed into.
    roster = group_only(database.players(), config)
    for key in [k for k in keys if k in periods.GROUP_PERIODS]:
        window = periods.latest_window(key, now)
        for board in winners.BOARDS:
            label = winners.BOARD_LABELS[board]
            entry = {"player": label, "period": window.label}
            try:
                _text, note = summarise_group(database, config, roster, window,
                                              force, board=board)
                entry["note"] = note
            except SummaryError as exc:
                entry["note"] = "failed: {}".format(exc)
                entry["failed"] = True
                log.warning("%s round-up failed for %s: %s", label, key, exc)
            except Exception as exc:
                entry["note"] = "failed: {}".format(exc)
                entry["failed"] = True
                log.exception("%s round-up crashed for %s", label, key)
            results.append(entry)
            if progress:
                progress(entry)
    return results
