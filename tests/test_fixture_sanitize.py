"""The fixture sanitizer (``lineups_agent.fixture_sanitize``, ``scripts/sanitize_fixture.py``)
on synthetic pages: every name and secret here is made up."""

import subprocess
import sys
from pathlib import Path

from lineups_agent import fixture_sanitize as fs

YAHOO = """<html><head><title>Hoop Dreams - Dunk Squad | Fantasy Basketball | Yahoo!</title>
<script>var guid = "GUIDSECRET123";</script><style>.x{}</style><meta name="a">
</head><body><!-- a comment with owner@mail.example.com -->
<div id="yspcontentuh">Signed in as Mike Manager</div>
<a href="https://basketball.fantasysports.yahoo.com/nba/2902">Hoop Dreams</a>
<a href="/nba/2902/5">Dunk Squad</a>
<a href="/nba/2902/6/team?week=3">Rival Crew</a>
<a href="/nba/2902/7">League 4</a>
<a href="/nba/2902/8"><img alt="icon"></a>
<select name="fteam"><option value="NONE">All Teams</option><option value="9">Bench Mob</option></select>
<table id="settings-table"><tr><td>League Name:</td><td>Hoop Dreams</td></tr>
<tr><td>Max Teams:</td><td>12</td></tr></table>
<span class="user-id">Jo</span>
<a href="https://profiles.sports.yahoo.com/profile/mikem42">Mike Manager</a>
<a href="https://profiles.sports.yahoo.com/profile/mikem43">View Profile</a>
<a href="https://profiles.sports.yahoo.com/profile/zed">Profile</a>
<a href="https://profiles.sports.yahoo.com/profile/Pat">Pat Owner</a>
<a class="name" href="/nba/players/6001">Pat Owner Jr</a>
<p title="Dunk Squad by Mike Manager" alt="Mike Manager">Mike Manager leads Dunk Squad
and Rival Crew; Bench Mob trails. Mail owner@mail.example.com, not chat@6x.png.</p>
<a href="/nba/players/6002">Rival Crew Smith</a>
<form><input name="crumb" value="c1"><input name="__VIEWSTATE" value="v">
<input name="__VIEWSTATEFIELDCOUNT" value="2"><input name="other" value="kept"></form>
<a href="https://basketball.fantasysports.yahoo.com/nba/2902?crumb=abc&x=1">go</a>
<a href="https://fantasysports.yahoo.com/league/hoopdreams">custom</a>

</body></html>"""

BBM = """<html><head></head><body><nav class="navbar">Mike Manager</nav>
<select name="pageTitleRowLeague"><option>_1. Hoop Dreams  (Yahoo!)</option>
<option>2. Other League  (Yahoo!)</option><option>3.</option></select>
<table><tr><th>Name</th><th>Own</th><th>Owner</th></tr>
<tr><td>Kyle Kuzma</td><td><span title="Dunk Squad">D</span></td><td>Rival Crew</td></tr>
<tr><td>Aaron Nesmith</td><td><span title="My Team">M</span></td><td>My Team</td></tr>
<tr><td>short</td></tr>
<tr><td>Someone</td><td><div class="range-badge"><span>bar</span></div></td><td></td></tr>
</table>
<table><tr><th>Own</th></tr><tr><td><span title="Bench Mob">B</span></td></tr></table>
<table><tr><td>no header</td></tr></table>
</body></html>"""


def test_a_yahoo_page_keeps_no_name_or_secret(capsys):
    out = fs.sanitize(YAHOO, "yahoo", ["Mike Manager"], name_map={"Bench Mob": "Team 9"})
    for secret in (
        "GUIDSECRET123",
        "Hoop Dreams",
        "Dunk Squad",
        "Bench Mob",
        "Mike Manager",
        "owner@mail.example.com",
        "mikem42",
        "hoopdreams",
        "comment",
        "Signed in",
        ">Jo<",
    ):
        assert secret not in out, secret
    assert "<title>League 1 - Team 1 | Fantasy Basketball | Yahoo!</title>" in out
    assert ">Team 2</a>" in out and "League 4" in out and ">Team 9</option>" in out
    assert "Rival Crew Smith" in out  # a player link keeps its text
    assert "Rival Crew" not in out.replace("Rival Crew Smith", "")
    assert "Pat Owner Jr" in out and "/profile/manager-" in out
    assert "chat@6x.png" in out and "user@example.com" in out
    assert 'value="X"' in out and 'value="2"' in out and 'value="kept"' in out
    assert "crumb=X" in out and "fantasysports.yahoo.com/league/example" in out
    assert out.count('<meta charset="utf-8">') == 1
    warned = capsys.readouterr().err
    assert "'Jo' is shorter than 4" in warned
    assert "'Pat Owner' also occurs in player/team text" in warned


def test_a_bbm_page_relabels_leagues_and_teams_and_keeps_the_owners_team():
    out = fs.sanitize(BBM, "bbm", keep_teams=["My Team"])
    assert "Hoop Dreams" not in out and "Other League" not in out
    assert "Dunk Squad" not in out and "Rival Crew" not in out and "Bench Mob" not in out
    assert out.count("My Team") == 2 and "Mike Manager" not in out
    assert 'title="Team 1"' in out and "bar" not in out
    assert "Kyle Kuzma" in out


def test_the_command_writes_the_sanitized_page(tmp_path, capsys):
    src, dst = tmp_path / "in.html", tmp_path / "out" / "page.html"
    src.write_text(YAHOO, encoding="utf-8")
    argv = ["yahoo", str(src), str(dst), "--name", "Mike Manager", "--map", "Hoop Dreams=League 5"]
    assert fs.main(argv) == 0
    assert "<title>League 5 - Team 1" in dst.read_text(encoding="utf-8")
    assert capsys.readouterr().out.startswith(f"{dst}: ")


def test_the_script_runs_the_package_sanitizer(tmp_path):
    src, dst = tmp_path / "in.html", tmp_path / "out.html"
    src.write_text(BBM, encoding="utf-8")
    script = Path(__file__).parents[1] / "scripts" / "sanitize_fixture.py"
    run = subprocess.run(
        [sys.executable, str(script), "bbm", str(src), str(dst)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr
    assert "Hoop Dreams" not in dst.read_text(encoding="utf-8")


def test_a_page_with_no_names_only_loses_its_scripts():
    page = "<html><body><script>x()</script><p>Kyle Kuzma</p></body></html>"
    expected = '<html><head><meta charset="utf-8"></head><body><p>Kyle Kuzma</p></body></html>'
    assert fs.sanitize(page, "yahoo") == expected
