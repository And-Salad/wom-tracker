"""Which stretch of time a gain was earned in, and what happens without Dink.

Every test here is the same shape: a gain was noticed at one reading and not
at the one before it, and the question is what span it should be attributed
to. The two that matter most are the four-hour session that crosses several
readings without moving any of them, and every case where nothing is known
and the answer has to be exactly what the app did before.
"""

from datetime import datetime, timedelta, timezone

from conftest import as_polled, snapshot

from wom.sessions import INFERRED, MEASURED, Span, resolve


def at(hour, minute=0):
    return datetime(2026, 9, 3, hour, minute, tzinfo=timezone.utc)


def login(hour, minute=0):
    return ("login", at(hour, minute))


def logout(hour, minute=0):
    return ("logout", at(hour, minute))


# -- with Dink ------------------------------------------------------------

def test_both_ends_come_from_the_plugin_when_it_reported_both():
    span = resolve(at(20, 50), at(21, 0), [login(20, 52), logout(20, 58)])
    assert span == Span(at(20, 52), at(20, 58), MEASURED, MEASURED)
    assert span.measured


def test_a_long_session_reaches_back_past_readings_that_saw_nothing():
    """The case the whole exercise exists for.

    Someone logs in at 19:00 and trains until 22:58. Our readings at 20:00,
    21:00 and 22:00 show no gain at all, because the hiscores do not move
    while they are logged in. The gain lands at 23:00, and without the login
    it would be attributed to the ten minutes before it.
    """
    span = resolve(at(22, 50), at(23, 0), [login(19), logout(22, 58)])
    assert span.start == at(19), "four hours, not ten minutes"
    assert span.end == at(22, 58)
    assert span.measured
    assert span.seconds == 14280, "three hours fifty-eight, measured at both ends"


def test_a_login_with_no_logout_yet_ends_at_our_reading():
    span = resolve(at(20, 50), at(21, 0), [login(20, 52)])
    assert span == Span(at(20, 52), at(21, 0), MEASURED, INFERRED)
    assert not span.measured, "one end is still only bracketed"


def test_a_logout_with_no_login_sharpens_only_the_end():
    """Half of Dink is better than none: the end stops being a bracket."""
    span = resolve(at(20, 50), at(21, 0), [logout(20, 58)])
    assert span == Span(at(20, 50), at(20, 58), INFERRED, MEASURED)


def test_two_sessions_in_one_interval_cover_both():
    """The gain includes both, so the span has to as well.

    Taking the later login would date four hours of training from the last
    twenty minutes of it.
    """
    span = resolve(at(18), at(21), [login(18, 10), logout(19), login(20),
                                    logout(20, 40)])
    assert span.start == at(18, 10), "the first login, not the last"
    assert span.end == at(20, 40), "the last logout, not the first"


def test_a_closed_session_before_the_window_is_not_reopened():
    """They logged out before the previous reading, so that gain was already
    counted. This one belongs to whatever happened after it."""
    span = resolve(at(20, 50), at(21, 0), [login(15), logout(16)])
    assert span == Span(at(20, 50), at(21, 0), INFERRED, INFERRED)


def test_a_login_after_the_reading_belongs_to_a_later_gain():
    span = resolve(at(20, 50), at(21, 0), [login(21, 30)])
    assert span == Span(at(20, 50), at(21, 0), INFERRED, INFERRED)


def test_a_client_left_running_is_not_a_sixteen_hour_session():
    """A login we never saw closed stops being evidence, or one gain would
    smear across two days."""
    span = resolve(at(20, 50), at(21, 0), [("login", at(21) - timedelta(hours=40))])
    assert span == Span(at(20, 50), at(21, 0), INFERRED, INFERRED)


def test_the_cutoff_is_a_boundary_not_a_vibe():
    events = [("login", at(21) - timedelta(hours=15, minutes=59))]
    assert resolve(at(20, 50), at(21), events).start != at(20, 50), "inside 16h"
    events = [("login", at(21) - timedelta(hours=16, minutes=1))]
    assert resolve(at(20, 50), at(21), events).start == at(20, 50), "outside 16h"


def test_events_may_arrive_in_any_order():
    jumbled = [logout(22, 58), login(19), logout(16), login(15)]
    assert resolve(at(22, 50), at(23), jumbled).start == at(19)


def test_an_event_with_no_timestamp_is_ignored_rather_than_fatal():
    span = resolve(at(20, 50), at(21), [("login", None), logout(20, 58)])
    assert span == Span(at(20, 50), at(20, 58), INFERRED, MEASURED)


# -- without Dink, which is most accounts for now -------------------------

def test_no_events_at_all_is_exactly_what_the_app_did_before():
    """The fallback has to be the old behaviour, not an approximation of it:
    accounts without the plugin must keep reporting what they reported."""
    span = resolve(at(20, 50), at(21, 0), [])
    assert span == Span(at(20, 50), at(21, 0), INFERRED, INFERRED)
    assert not span.measured


def test_a_span_never_starts_after_it_ends():
    """A logout recorded before the login that supposedly opened it - clock
    skew, or a retry landing out of order - must not invert the span."""
    span = resolve(at(20, 50), at(21, 0), [login(20, 59), logout(20, 52)])
    assert span.start < span.end
    assert span == Span(at(20, 50), at(20, 52), INFERRED, MEASURED)


def test_the_fallback_is_used_when_the_login_equals_the_end():
    span = resolve(at(20, 50), at(21, 0), [login(20, 58), logout(20, 58)])
    assert span == Span(at(20, 50), at(20, 58), INFERRED, MEASURED)


def test_a_span_says_what_it_is_when_a_test_fails():
    """pytest prints this on every failure in this file, so it has to name
    both ends and where each came from."""
    text = repr(resolve(at(20, 50), at(21), [logout(20, 58)]))
    assert "20:50" in text and "20:58" in text
    assert INFERRED in text and MEASURED in text


# -- reading the events back out of the database --------------------------

def test_events_are_read_back_in_a_shape_resolve_accepts(db):
    from wom.sessions import events_for
    for kind, stamp in (("login", "2026-09-03T19:00:00.000000Z"),
                        ("logout", "2026-09-03T22:58:00.000000Z")):
        db.record_session_event("zezima", kind, {"total_exp": None}, {},
                                when=stamp)
    events = events_for(db, "zezima", "2026-09-03T00:00:00.000Z",
                        "2026-09-04T00:00:00.000Z")
    span = resolve(at(22, 50), at(23), events)
    assert span.start == at(19), "the stored login has to survive the round trip"
    assert span.measured


def test_a_retried_delivery_is_placed_when_it_happened(db):
    """Dink retries what it could not deliver. A session resolved from the
    arrival time would then be shortened by however long the retry took."""
    from wom.sessions import events_for
    db.record_session_event("zezima", "login", {"total_exp": None}, {},
                            when="2026-09-03T19:40:00.000000Z",
                            happened_at="2026-09-03T19:00:00.000000Z")
    events = events_for(db, "zezima", "2026-09-03T00:00:00.000Z",
                        "2026-09-04T00:00:00.000Z")
    assert events == [("login", at(19))], "the moment, not the arrival"


def test_events_outside_the_window_are_not_read(db):
    from wom.sessions import events_for
    db.record_session_event("zezima", "login", {"total_exp": None}, {},
                            when="2026-09-01T19:00:00.000000Z")
    events = events_for(db, "zezima", "2026-09-03T00:00:00.000Z",
                        "2026-09-04T00:00:00.000Z")
    assert events == []


# -- crediting a gain to the day it was earned on --------------------------

def zone():
    from zoneinfo import ZoneInfo
    return ZoneInfo("America/New_York")


def test_a_session_that_stays_inside_one_day_crosses_nothing():
    from wom.sessions import boundary_in
    span = Span(at(14), at(17), MEASURED, MEASURED)
    assert boundary_in(span, zone()) is None


def test_a_session_across_local_midnight_finds_it():
    from wom.sessions import boundary_in, share_before
    # 21:00 to 01:00 New York is 01:00 to 05:00 UTC the next day
    span = Span(at(1), at(5), MEASURED, MEASURED)
    crossing = boundary_in(span, zone())
    assert crossing == at(4), "midnight in New York, in UTC"
    assert share_before(span, crossing) == 0.75


def test_interpolation_only_reports_what_moved():
    from wom.sessions import interpolate
    out = interpolate({"attack": 100.0, "magic": 50.0},
                      {"attack": 500.0, "magic": 50.0}, 0.25)
    assert out == {"attack": 200.0}, "magic did not move, so it says nothing"


def test_whole_kinds_are_not_split_into_fractions():
    from wom.sessions import interpolate
    out = interpolate({"zulrah": 0.0}, {"zulrah": 3.0}, 0.5, whole=True)
    assert out == {"zulrah": 2.0}, "no two thirds of a boss kill"


def test_a_crossing_session_is_credited_to_both_days(db, player):
    """The case this all exists for.

    Three quarters of the session happened before midnight, so three quarters
    of the experience belongs to the day before.
    """
    from wom.sessions import attribute
    db.save_snapshot(player["id"], snapshot("2026-09-04T00:50:00.000Z",
                                            skills={"attack": (1000, 40)}))
    db.save_snapshot(player["id"], snapshot("2026-09-04T05:10:00.000Z",
                                            skills={"attack": (401000, 60)}))
    for kind, when in (("login", "2026-09-04T01:00:00.000000Z"),
                       ("logout", "2026-09-04T05:00:00.000000Z")):
        db.record_session_event(player["username"], kind, {"total_exp": None},
                                {}, when=when)

    assert attribute(db, zone(), player, "2026-09-01") > 0
    midnight = "2026-09-04T04:00:00.000000Z"          # local midnight, in UTC
    standing = {r["metric"]: r["value"]
                for r in db.state_at(player["id"], midnight, "skill")}
    assert standing["attack"] == 301000.0, "three quarters of 400,000 gained"


def test_an_account_without_the_plugin_is_left_completely_alone(db, player):
    """The fallback, asserted on the storage rather than the rule."""
    from wom.sessions import attribute
    db.save_snapshot(player["id"], snapshot("2026-09-04T00:50:00.000Z",
                                            skills={"attack": (1000, 40)}))
    db.save_snapshot(player["id"], snapshot("2026-09-04T05:10:00.000Z",
                                            skills={"attack": (401000, 60)}))
    before = db.query("SELECT * FROM metrics ORDER BY captured_at, metric")

    assert attribute(db, zone(), player, "2026-09-01") == 0
    after = db.query("SELECT * FROM metrics ORDER BY captured_at, metric")
    assert [tuple(r) for r in after] == [tuple(r) for r in before]
    assert db.query_one("SELECT COUNT(*) AS n FROM snapshots"
                        " WHERE origin='derived'")["n"] == 0


def test_running_it_twice_does_not_double_the_correction(db, player):
    from wom.sessions import attribute
    db.save_snapshot(player["id"], snapshot("2026-09-04T00:50:00.000Z",
                                            skills={"attack": (1000, 40)}))
    db.save_snapshot(player["id"], snapshot("2026-09-04T05:10:00.000Z",
                                            skills={"attack": (401000, 60)}))
    for kind, when in (("login", "2026-09-04T01:00:00.000000Z"),
                       ("logout", "2026-09-04T05:00:00.000000Z")):
        db.record_session_event(player["username"], kind, {"total_exp": None},
                                {}, when=when)
    attribute(db, zone(), player, "2026-09-01")
    first = db.query("SELECT * FROM metrics")
    attribute(db, zone(), player, "2026-09-01")
    assert len(db.query("SELECT * FROM metrics")) == len(first)


def test_a_late_logout_corrects_rather_than_accumulates(db, player):
    """The rule will change, and a correction nobody can withdraw is worse
    than no correction."""
    from wom.sessions import attribute
    db.save_snapshot(player["id"], snapshot("2026-09-04T00:50:00.000Z",
                                            skills={"attack": (1000, 40)}))
    db.save_snapshot(player["id"], snapshot("2026-09-04T05:10:00.000Z",
                                            skills={"attack": (401000, 60)}))
    db.record_session_event(player["username"], "login", {"total_exp": None},
                            {}, when="2026-09-04T01:00:00.000000Z")
    attribute(db, zone(), player, "2026-09-01")

    db.record_session_event(player["username"], "logout", {"total_exp": None},
                            {}, when="2026-09-04T05:00:00.000000Z")
    attribute(db, zone(), player, "2026-09-01")
    midnight = "2026-09-04T04:00:00.000000Z"
    standing = {r["metric"]: r["value"]
                for r in db.state_at(player["id"], midnight, "skill")}
    assert standing["attack"] == 301000.0, "recomputed against the real end"


def test_compaction_keeps_an_interpolated_reading(db, player):
    """Thinning it would silently undo the correction."""
    db.record_derived_state(player["id"], "2026-01-05T05:00:00.000Z",
                            [("skill", "attack", 500.0)])
    db.save_snapshot(player["id"], snapshot("2026-01-05T23:00:00.000Z",
                                            skills={"attack": (900, 40)}))
    as_polled(db)
    conn = db.connect()
    with conn:
        conn.execute("UPDATE snapshots SET origin='derived'"
                     " WHERE captured_at LIKE '2026-01-05T05%'")
    db.compact_snapshots(keep_days=30)
    kept = [r["captured_at"] for r in db.query(
        "SELECT captured_at FROM snapshots WHERE captured_at < '2026-02-01'"
        " ORDER BY captured_at")]
    assert "2026-01-05T05:00:00.000Z" in kept


def test_a_zero_length_span_does_not_divide_by_it():
    from wom.sessions import share_before
    assert share_before(Span(at(3), at(3), MEASURED, MEASURED), at(3)) == 0.0


def test_a_metric_with_no_value_is_skipped():
    from wom.sessions import interpolate
    assert interpolate({"attack": 1.0}, {"attack": None, "magic": None}, 0.5) == {}


def _played(db, player, gain_at, events):
    db.save_snapshot(player["id"], snapshot("2026-09-04T00:50:00.000Z",
                                            skills={"attack": (1000, 40)}))
    db.save_snapshot(player["id"], snapshot("2026-09-04T02:00:00.000Z",
                                            skills={"attack": (1000, 40)}))
    db.save_snapshot(player["id"], snapshot(gain_at, skills={"attack": (401000, 60)}))
    for kind, when in events:
        db.record_session_event(player["username"], kind, {"total_exp": None},
                                {}, when=when)


def test_a_reading_that_moved_nothing_is_stepped_over(db, player):
    """The 02:00 reading repeats 00:50 exactly, so there is nothing to place."""
    from wom.sessions import attribute
    _played(db, player, "2026-09-04T05:10:00.000Z",
            [("login", "2026-09-04T01:00:00.000000Z"),
             ("logout", "2026-09-04T05:00:00.000000Z")])
    assert attribute(db, zone(), player, "2026-09-01") > 0


def test_a_gain_with_no_events_near_it_is_left_alone(db, player):
    """The account runs Dink, but nothing was reported around this gain.

    It must fall back rather than half-guess, or an account would be corrected
    only sometimes and nobody could say when.
    """
    from wom.sessions import attribute
    _played(db, player, "2026-09-04T05:10:00.000Z",
            [("login", "2026-08-20T01:00:00.000000Z")])
    assert attribute(db, zone(), player, "2026-09-01") == 0
    assert db.query_one("SELECT COUNT(*) AS n FROM snapshots"
                        " WHERE origin='derived'")["n"] == 0


def test_a_session_inside_one_day_is_not_divided_but_is_still_placed(db, player):
    """Nothing crosses, so there is nothing to divide - but the gain is still
    moved back to the moment the session closed rather than left at the
    reading that found it."""
    from wom.sessions import attribute
    _played(db, player, "2026-09-04T20:10:00.000Z",
            [("login", "2026-09-04T17:00:00.000000Z"),
             ("logout", "2026-09-04T20:00:00.000000Z")])
    assert attribute(db, zone(), player, "2026-09-01") > 0
    at_close = {r["metric"]: r["value"] for r in
                db.state_at(player["id"], "2026-09-04T20:00:00.000000Z", "skill")}
    assert at_close["attack"] == 401000, "all of it, at the moment it ended"


def test_a_session_that_ended_before_midnight_stays_on_that_day(db, player):
    """The case this is really for.

    Logged out at 23:55 and noticed at 00:10. No midnight falls inside that
    session, so dividing it was never going to help - the whole evening was
    being credited to the next day.
    """
    from wom.sessions import attribute
    db.save_snapshot(player["id"], snapshot("2026-09-04T22:00:00.000Z",
                                            skills={"attack": (1000, 40)}))
    # 03:55 and 04:10 UTC are 23:55 and 00:10 in New York.
    db.save_snapshot(player["id"], snapshot("2026-09-05T04:10:00.000Z",
                                            skills={"attack": (401000, 60)}))
    for kind, when in (("login", "2026-09-05T01:00:00.000000Z"),
                       ("logout", "2026-09-05T03:55:00.000000Z")):
        db.record_session_event(player["username"], kind, {"total_exp": None},
                                {}, when=when)
    assert attribute(db, zone(), player, "2026-09-01") > 0

    midnight = "2026-09-05T04:00:00.000000Z"          # local midnight, in UTC
    standing = {r["metric"]: r["value"] for r in
                db.state_at(player["id"], midnight, "skill")}
    assert standing["attack"] == 401000, (
        "the whole evening had already been earned before the day turned")


def test_a_crossing_session_that_gained_nothing_writes_nothing(db, player):
    """A reading can move a metric we do not interpolate. There is then a
    boundary and no correction to make, and an empty derived reading would be
    a row saying nothing."""
    from wom.sessions import attribute
    db.save_snapshot(player["id"], snapshot("2026-09-04T00:50:00.000Z",
                                            skills={"attack": (1000, 40)}))
    db.save_snapshot(player["id"], snapshot("2026-09-04T05:10:00.000Z",
                                            skills={"attack": (1000, 41)}))
    for kind, when in (("login", "2026-09-04T01:00:00.000000Z"),
                       ("logout", "2026-09-04T05:00:00.000000Z")):
        db.record_session_event(player["username"], kind, {"total_exp": None},
                                {}, when=when)
    assert attribute(db, zone(), player, "2026-09-01") == 0


# -- drawing the hour it was earned in, rather than the minute we found out --

def _trained(db, player, readings, events):
    """One account, some readings, and whatever Dink said around them."""
    for stamp, xp in readings:
        db.save_snapshot(player["id"], snapshot(stamp, skills={"attack": (xp, 40)}))
    for kind, when in events:
        db.record_session_event(player["username"], kind, {"total_exp": None},
                                {}, when=when)


# 20:00 to 21:00 UTC, read every fifteen minutes. The hiscores are frozen for
# the whole session, so every reading inside it repeats the value from before.
HOUR = [("2026-09-04T19:55:00.000Z", 1000),
        ("2026-09-04T20:15:00.000Z", 1000),
        ("2026-09-04T20:30:00.000Z", 1000),
        ("2026-09-04T20:45:00.000Z", 1000),
        ("2026-09-04T21:05:00.000Z", 101000)]
PLAYED = [("login", "2026-09-04T20:00:00.000000Z"),
          ("logout", "2026-09-04T21:00:00.000000Z")]


def standing_at(db, player, when):
    return {r["metric"]: r["value"]
            for r in db.state_at(player["id"], when, "skill")}["attack"]


def test_a_session_slopes_across_the_readings_it_ran_through(db, player):
    """The point of all this: an hour of training is drawn as an hour.

    Halfway through the session the account had earned about half of the
    100,000, and that is what the reading at 20:30 should now say - not the
    1,000 the frozen hiscores reported to it.
    """
    from wom.sessions import attribute
    _trained(db, player, HOUR, PLAYED)
    assert attribute(db, zone(), player, "2026-09-01") > 0

    assert standing_at(db, player, "2026-09-04T20:15:00.000Z") == 26000.0
    assert standing_at(db, player, "2026-09-04T20:30:00.000Z") == 51000.0
    assert standing_at(db, player, "2026-09-04T20:45:00.000Z") == 76000.0


def test_the_line_is_flat_until_they_log_in(db, player):
    """A reading between the previous one and the login saw nothing, because
    nothing had happened yet. Sloping from it would date the session early."""
    from wom.sessions import attribute
    _trained(db, player, [("2026-09-04T19:30:00.000Z", 1000)] + HOUR, PLAYED)
    attribute(db, zone(), player, "2026-09-01")
    assert standing_at(db, player, "2026-09-04T19:55:00.000Z") == 1000.0


def test_the_whole_gain_is_still_there_at_the_end(db, player):
    """The ramp is about the shape in between. It must not change the total,
    or every leaderboard on the site moves."""
    from wom.sessions import attribute
    _trained(db, player, HOUR, PLAYED)
    attribute(db, zone(), player, "2026-09-01")
    assert standing_at(db, player, "2026-09-04T21:00:00.000000Z") == 101000.0
    assert standing_at(db, player, "2026-09-04T21:05:00.000Z") == 101000.0


def test_a_long_session_fills_in_the_readings_before_the_gain_was_noticed(db, player):
    """A four hour session is noticed in one ten minute gap, and the readings
    that need filling in nearly all sit before it. Ramping only inside that
    gap would leave the line flat for the first three and a half hours."""
    from wom.sessions import attribute
    _trained(db, player,
             [("2026-09-04T18:55:00.000Z", 1000),
              ("2026-09-04T20:00:00.000Z", 1000),
              ("2026-09-04T21:00:00.000Z", 1000),
              ("2026-09-04T22:00:00.000Z", 1000),
              ("2026-09-04T23:05:00.000Z", 401000)],
             [("login", "2026-09-04T19:00:00.000000Z"),
              ("logout", "2026-09-04T23:00:00.000000Z")])
    attribute(db, zone(), player, "2026-09-01")
    assert standing_at(db, player, "2026-09-04T20:00:00.000Z") == 101000.0
    assert standing_at(db, player, "2026-09-04T22:00:00.000Z") == 301000.0


def test_nothing_is_ramped_without_a_login_to_ramp_from(db, player):
    """Half of Dink sharpens the end of a span, but a slope needs a start.
    Sloping up from the previous reading would assert a session nobody
    reported."""
    from wom.sessions import attribute
    _trained(db, player, HOUR, [("logout", "2026-09-04T21:00:00.000000Z")])
    attribute(db, zone(), player, "2026-09-01")
    assert standing_at(db, player, "2026-09-04T20:30:00.000Z") == 1000.0


def test_counts_are_not_smeared_across_the_hour(db, player):
    """Experience accrues; a boss count jumps. Half a Zulrah kill at 20:30 is
    not a better answer than none, and the plugin reports the real ones as
    they happen."""
    from wom.sessions import attribute
    db.save_snapshot(player["id"], snapshot("2026-09-04T19:55:00.000Z",
                                            skills={"attack": (1000, 40)},
                                            bosses={"zulrah": 10}))
    db.save_snapshot(player["id"], snapshot("2026-09-04T20:30:00.000Z",
                                            skills={"attack": (1000, 40)},
                                            bosses={"zulrah": 10}))
    db.save_snapshot(player["id"], snapshot("2026-09-04T21:05:00.000Z",
                                            skills={"attack": (101000, 60)},
                                            bosses={"zulrah": 40}))
    for kind, when in PLAYED:
        db.record_session_event(player["username"], kind, {"total_exp": None},
                                {}, when=when)
    attribute(db, zone(), player, "2026-09-01")
    midway = {r["metric"]: r["value"]
              for r in db.state_at(player["id"], "2026-09-04T20:30:00.000Z", "boss")}
    assert midway["zulrah"] == 10, "no kills invented part-way through"


def test_a_ramp_written_over_a_real_reading_is_withdrawn_again(db, player):
    """The ramp is the first thing we write at a moment Wise Old Man really
    read, so `derived` had to move from the snapshot onto the row. If it had
    not, recomputing would leave the invented values behind for good."""
    from wom.sessions import attribute
    _trained(db, player, HOUR, PLAYED)
    attribute(db, zone(), player, "2026-09-01")
    assert standing_at(db, player, "2026-09-04T20:30:00.000Z") == 51000.0

    db.clear_derived_state(player["id"], "2026-09-01")
    assert standing_at(db, player, "2026-09-04T20:30:00.000Z") == 1000.0
    assert db.query_one("SELECT COUNT(*) AS n FROM snapshots"
                        " WHERE captured_at='2026-09-04T20:30:00.000Z'")["n"] == 1, \
        "the reading itself is not a derived row and has to survive"


def test_running_it_twice_leaves_the_same_slope(db, player):
    from wom.sessions import attribute
    _trained(db, player, HOUR, PLAYED)
    attribute(db, zone(), player, "2026-09-01")
    first = db.query("SELECT * FROM metrics ORDER BY captured_at, metric")
    attribute(db, zone(), player, "2026-09-01")
    after = db.query("SELECT * FROM metrics ORDER BY captured_at, metric")
    assert [tuple(r) for r in after] == [tuple(r) for r in first]


def test_a_reported_kill_is_never_cleared_as_arithmetic(db, player):
    """`reported` rows sit at the same kind of moment and mean the opposite:
    a plugin saw it happen. Recomputing must not take them with it."""
    db.record_derived_state(player["id"], "2026-09-04T20:30:00.000Z",
                            [("boss", "zulrah", 11.0)], origin="reported")
    db.clear_derived_state(player["id"], "2026-09-01")
    kept = db.state_at(player["id"], "2026-09-04T21:00:00.000Z", "boss")
    assert {r["metric"]: r["value"] for r in kept} == {"zulrah": 11.0}


# -- and what the chart is told about it ----------------------------------

def test_the_chart_is_told_which_points_we_invented(db, player):
    """A ramped point is drawn as a guess, and a reading that merely carries
    one forward is not - it reported the hiscores correctly."""
    from wom.sessions import attribute
    _trained(db, player, HOUR, PLAYED)
    attribute(db, zone(), player, "2026-09-01")
    guessed = {row["captured_at"]: row["interpolated"]
               for row in db.metric_history(player["id"], "attack")}
    assert guessed["2026-09-04T19:55:00.000Z"] is False, "a real reading"
    assert guessed["2026-09-04T20:30:00.000Z"] is True, "part-way up the ramp"
    assert guessed["2026-09-04T21:05:00.000Z"] is False, (
        "the hiscores had caught up by here; only its provenance is old")


def test_a_ramp_does_not_blank_the_level_beside_it(db, player):
    """A derived row carries a value and nothing else. If the level went with
    it, every session would punch a hole in the level chart."""
    from wom.sessions import attribute
    _trained(db, player, HOUR, PLAYED)
    attribute(db, zone(), player, "2026-09-01")
    levels = {row["captured_at"]: row["level"]
              for row in db.metric_history(player["id"], "attack")}
    assert levels["2026-09-04T20:30:00.000Z"] == 40, "the level they still had"
    assert all(v is not None for v in levels.values())


# -- and never below the window it can be taken back from -----------------

def derived_below(db, player, since):
    return [r["captured_at"] for r in db.query(
        "SELECT captured_at FROM metrics WHERE player_id=? AND origin='derived'"
        " AND captured_at < ? ORDER BY captured_at", (player["id"], since))]


def test_a_ramp_is_never_written_below_the_window_it_is_cleared_from(db, player):
    """attribute() clears from `since` and never looks lower.

    A login can predate the window by up to sixteen hours, so the span does
    too - and a row written under `since` is one no later run can revise. If
    the session were still open when it was written it would keep values
    interpolated towards an end that later moved, leaving a kink in the line
    that nothing could ever correct.
    """
    from wom.sessions import attribute
    since = "2026-09-04T12:00:00.000000Z"
    # Logged in three hours before the window opened and still going when it
    # did, which is what reaches a span back past `since`.
    _trained(db, player,
             [("2026-09-04T09:30:00.000Z", 1000),
              ("2026-09-04T10:30:00.000Z", 1000),
              ("2026-09-04T11:30:00.000Z", 1000),
              ("2026-09-04T12:30:00.000Z", 1000),
              ("2026-09-04T13:10:00.000Z", 101000)],
             [("login", "2026-09-04T09:00:00.000000Z"),
              ("logout", "2026-09-04T13:00:00.000000Z")])

    assert attribute(db, zone(), player, since) > 0, "the session is still placed"
    assert derived_below(db, player, since) == [], (
        "written where the next run could never take it back")


def test_everything_attribution_writes_can_be_withdrawn_again(db, player):
    """The rule the module is built on, asserted on the storage: run it, then
    clear the same window, and nothing invented should survive."""
    from wom.sessions import attribute
    since = "2026-09-04T12:00:00.000000Z"
    # 10:30 has to be here and has to be flat. The reading that first
    # establishes a value carries a real metric row, and INSERT OR IGNORE
    # keeps a ramp off it - so a window whose only reading below `since` is
    # that one cannot catch this at all.
    _trained(db, player,
             [("2026-09-04T09:30:00.000Z", 1000),
              ("2026-09-04T10:30:00.000Z", 1000),
              ("2026-09-04T12:30:00.000Z", 1000),
              ("2026-09-04T13:10:00.000Z", 101000)],
             [("login", "2026-09-04T09:00:00.000000Z"),
              ("logout", "2026-09-04T13:00:00.000000Z")])
    attribute(db, zone(), player, since)
    assert db.query("SELECT 1 FROM metrics WHERE player_id=? AND origin='derived'",
                    (player["id"],)), "something was written to withdraw"

    db.clear_derived_state(player["id"], since)
    assert db.query("SELECT 1 FROM metrics WHERE player_id=? AND origin='derived'",
                    (player["id"],)) == [], "a correction nobody can withdraw"
    assert db.query("SELECT 1 FROM snapshots WHERE player_id=? AND origin='derived'",
                    (player["id"],)) == []


def test_a_midnight_below_the_floor_is_not_written_either(db, player):
    """A session that opened before the window carries its first midnight in
    with it, and that midnight is under the floor as surely as a ramp is."""
    from wom.sessions import attribute
    since = "2026-09-04T05:00:00.000000Z"
    # 02:00 to 07:00 UTC is 22:00 to 03:00 in New York, so local midnight -
    # 04:00 UTC - falls inside the session and below the window.
    _trained(db, player,
             [("2026-09-04T03:00:00.000Z", 1000),
              ("2026-09-04T05:30:00.000Z", 1000),
              ("2026-09-04T06:00:00.000Z", 1000),
              ("2026-09-04T07:30:00.000Z", 101000)],
             [("login", "2026-09-04T02:00:00.000000Z"),
              ("logout", "2026-09-04T07:00:00.000000Z")])
    attribute(db, zone(), player, since)
    assert derived_below(db, player, since) == [], (
        "the midnight split landed where nothing can revise it")


def test_the_ordinary_session_is_untouched_by_the_floor(db, player):
    """The guard must only bite at the window's edge. A session that began
    inside it still slopes across every reading it ran through."""
    from wom.sessions import attribute
    _trained(db, player, HOUR, PLAYED)
    assert attribute(db, zone(), player, "2026-09-01") > 0
    assert standing_at(db, player, "2026-09-04T20:30:00.000Z") == 51000.0


# -- when the hiscores are slow to show it --------------------------------

# Local midnight is 04:00 UTC. In at 01:00, out at 04:05, read fifteen
# seconds later while the hiscores still showed the old figure, and again
# two minutes after that - which is what wom/live_fetch.py does.
SLOW = [("2026-09-05T00:50:00.000Z", 1000),
        ("2026-09-05T04:05:15.000Z", 1000),
        ("2026-09-05T04:07:16.000Z", 101000)]
LATE = [("login", "2026-09-05T01:00:00.000000Z"),
        ("logout", "2026-09-05T04:05:00.000000Z")]
MIDNIGHT = "2026-09-05T04:00:00.000000Z"


def test_a_session_the_hiscores_were_slow_to_show_keeps_its_evening(db, player):
    """The first reading after the logout saw nothing, so the gain was
    measured from *after* the session, found no session there, and the whole
    evening went to the next day."""
    from wom.sessions import attribute
    _trained(db, player, SLOW, LATE)
    assert attribute(db, zone(), player, "2026-09-01") > 0
    assert 97000 < standing_at(db, player, MIDNIGHT) < 99000
    assert standing_at(db, player, "2026-09-05T04:05:00.000000Z") == 101000


def test_logging_straight_back_in_does_not_hide_the_session_before(db, player):
    from wom.sessions import attribute
    _trained(db, player, SLOW,
             LATE + [("login", "2026-09-05T04:05:05.000000Z")])
    attribute(db, zone(), player, "2026-09-01")
    assert 97000 < standing_at(db, player, MIDNIGHT) < 99000


def test_a_gain_long_after_a_logout_is_not_that_sessions(db, player):
    """An hour on, it is as likely a phone that never reported a login."""
    from wom.sessions import attribute
    _trained(db, player, SLOW[:2] + [("2026-09-05T05:05:00.000Z", 101000)],
             LATE)
    assert attribute(db, zone(), player, "2026-09-01") == 0


def test_a_session_already_seen_is_not_handed_a_second_gain(db, player):
    """The first reading had it all. What moved after is something else."""
    from wom.sessions import attribute
    _trained(db, player, [SLOW[0], ("2026-09-05T04:05:15.000Z", 51000),
                          SLOW[2]], LATE)
    attribute(db, zone(), player, "2026-09-01")
    assert standing_at(db, player, "2026-09-05T04:05:15.000Z") == 51000
    assert 48000 < standing_at(db, player, MIDNIGHT) < 51000
