"""The trend rule (engine/trends.py): who is trending across Yahoo, on synthetic rows and on
the sanitized trends and free-agent pages."""

from dataclasses import replace
from datetime import date
from pathlib import Path

from lineups_agent.engine.adds import candidates
from lineups_agent.engine.trends import Trend, TrendRule, events
from lineups_agent.models import FreeAgent, TrendPlayer
from lineups_agent.yahoo.parsers import parse_free_agents, parse_trends

ADDS = Path(__file__).parent / "fixtures/yahoo/roto/adds"
RULE = TrendRule(
    min_adds=1500, min_adds_per_drop=5.0, min_rise=3, min_rise_ratio=1.25, max_rostered=60
)


def row(yid="1", adds=0, drops=0, rostered=10, name="Jo Smith", team="UTA") -> TrendPlayer:
    return TrendPlayer(yid, name, team, ("SG",), None, rostered, adds, drops)


def agent(yid="1", rostered=10, change=None, name="Jo Smith", team="UTA") -> FreeAgent:
    return FreeAgent(
        yid, name, team, ("SG",), None, "FA", None, False, rostered, change, None, None
    )


def ids(trends) -> list[str]:
    return [t.yahoo_id for t in trends]


def test_large_adds_and_a_rostered_jump_trend_a_steady_high_rostered_player_does_not():
    surging = row("1", adds=8400, drops=120, rostered=11)
    steady = row("2", adds=1600, drops=1500, rostered=92, name="Al Star")  # churned
    before = [row("1", adds=300, rostered=3), row("2", adds=900, drops=850, rostered=92)]
    (t,) = RULE.trends([surging, steady], before)
    assert t == Trend("1", "Jo Smith", "UTA", 8400, 3, 11)
    assert t.reason == "+8,400 adds today, 3% → 11% rostered"


def test_adds_need_both_the_absolute_and_the_relative_threshold():
    assert ids(RULE.trends([row(adds=1500, drops=300)])) == ["1"]  # exactly both
    assert RULE.trends([row(adds=1499, drops=0)]) == ()  # too few
    assert RULE.trends([row(adds=1500, drops=301)]) == ()  # too many drops for them


def test_a_rise_needs_both_its_points_and_its_ratio():
    before = [row("1", rostered=12), row("2", rostered=40), row("3", rostered=0)]
    now = [row("1", rostered=15), row("2", rostered=49), row("3", rostered=3)]
    # 12 → 15: +3, ×1.25 both pass; 40 → 49: +9 but ×1.225; 0 → 3: +3, from nothing.
    assert ids(RULE.trends(now, before)) == ["1", "3"]
    assert RULE.trends([row("1", rostered=14)], before[:1]) == ()  # +2 points, ×1.17
    assert RULE.trends([row("1", rostered=4)], [row("1", rostered=2)]) == ()  # ×2, +2 only


def test_a_player_rostered_above_the_ceiling_never_trends():
    high = [row("1", adds=9000, rostered=61), row("2", adds=9000, rostered=60)]
    assert ids(RULE.trends(high)) == ["2"]
    rising = [row("1", rostered=70)]
    assert RULE.trends(rising, [row("1", rostered=40)]) == ()  # +30 points, but at 70%
    fas = [agent("3", rostered=61, change=30), agent("4", rostered=60, change=30)]
    assert ids(RULE.trends((), (), fas)) == ["4"]


def test_a_league_hears_of_a_trend_until_it_decided_on_him_then_once_his_adds_double():
    t = Trend("1", "Jo Smith", "UTA", 3000, None, 20)
    quiet = Trend("2", "Al Star", "UTA", None, 5, 12)  # a rise with no adds known
    assert RULE.pending([t, quiet], "L1", {}) == (t, quiet)
    asked = {("L1", "1"): 1500, ("L1", "2"): 0, ("L2", "1"): 1501}
    assert RULE.pending([t, quiet], "L1", asked) == (t,)  # 3,000 is twice 1,500
    assert RULE.pending([t, quiet], "L2", asked) == (quiet,)  # 3,000 is short of 3,002
    assert RULE.pending([replace(t, adds=None)], "L1", asked) == ()
    assert RULE.pending([quiet], "L1", {("L1", "2"): 0}) == ()  # 0 adds known: never again


def test_without_a_previous_read_the_free_agent_list_change_gives_the_rise():
    now = [row("1", rostered=11), row("2", rostered=11)]
    fas = [agent("1", rostered=11, change=8), agent("2", rostered=11, change=1)]
    (t,) = RULE.trends(now, (), fas)
    assert (t.yahoo_id, t.adds, t.rostered_before, t.rostered) == ("1", 0, 3, 11)
    # The previous read wins over the list's daily change.
    assert RULE.trends(now, [row("1", rostered=10)], fas) == ()


def test_a_free_agent_off_the_trends_page_trends_on_his_rostered_change_alone():
    fas = [
        agent("7", rostered=12, change=7, name="Sidy Cissoko", team="POR"),
        agent("8", rostered=40, change=2),  # a small rise
        agent("9", rostered=None, change=None),  # a view without % rostered
        agent("11", rostered=None, change=9),  # a change without its % (never seen): skipped
        agent("10", rostered=20, change=None),  # no change shown
    ]
    (t,) = RULE.trends((), (), fas + fas[:1])  # the same player in two leagues: once
    assert t == Trend("7", "Sidy Cissoko", "POR", None, 5, 12)
    assert t.reason == "5% → 12% rostered"


def test_a_player_on_both_reads_is_one_trend_from_the_trends_page():
    (t,) = RULE.trends([row("1", adds=5000, rostered=30)], (), [agent("1", 30, change=20)])
    assert (t.adds, t.rostered_before) == (5000, 10)


def test_a_reason_without_a_known_rise_gives_the_rostered_share_alone():
    assert Trend("1", "Jo", "UTA", 1500, None, 20).reason == "+1,500 adds today, 20% rostered"


def test_the_default_rule_finds_a_handful_on_an_ordinary_days_page_and_no_high_rostered_one():
    """V2: the saved page of an ordinary day (17:40 ET) has 17 players past 1,500 adds, some
    88% and 74% rostered; the default rule keeps the 3 with the most adds, none above 60%."""
    rows = parse_trends((ADDS / "trends.html").read_text())
    found = TrendRule().trends(rows)
    assert [(t.name, t.adds, t.rostered) for t in found] == [
        ("Brice Sensabaugh", 8154, 20),
        ("Sam Merrill", 4580, 7),
        ("Klay Thompson", 3679, 48),
    ]
    assert TrendRule() == TrendRule(
        min_adds=3500,
        min_adds_per_drop=10.0,
        min_rise=3,
        min_rise_ratio=1.25,
        max_rostered=60,
        reask_adds_ratio=2.0,
    )


def test_trending_events_make_free_agents_candidates_and_not_rostered_players():
    """#29 acceptance: on the sanitized trends page and #17's free-agent page of the same
    league, a trending free agent (Khaman Maluach, FA) is a candidate; a trending player on
    the team (Ace Bailey: on the roster, so not on the free-agent page) is not, and nor is a
    trending player on waivers (Bones Hyland, W)."""
    rows = parse_trends((ADDS / "trends.html").read_text())
    agents = parse_free_agents((ADDS / "players_2902.html").read_text(), date(2026, 12, 2))
    rule = replace(RULE, min_adds=1000, max_rostered=100)
    found = rule.trends(rows, (), agents)
    assert {"10447", "10462", "6568"} <= set(ids(found))  # Maluach, Bailey, Hyland trend
    evs = events(found)
    maluach = next(e for e in evs if e.person_id == 10447)
    assert (maluach.kind, maluach.player, maluach.team, maluach.game_id) == (
        "trending",
        "Khaman Maluach",
        "PHX",
        "",
    )
    assert maluach.beneficiaries == ("Khaman Maluach",)
    assert maluach.reason == "+1,998 adds today, 36% rostered"  # the FA list says no change
    assert maluach.key == "trending:10447:"
    picked = {c.agent.yahoo_id: c for c in candidates(evs, agents)}
    assert "10447" in picked and picked["10447"].events == (maluach,)
    assert "10462" not in picked  # rostered in this league
    assert "6568" not in picked  # on waivers: a claim, never made
