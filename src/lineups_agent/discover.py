"""Offline tooling for the Yahoo discovery run: fetch pages, sanitize, save."""

from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path
from typing import Protocol

from selectolax.lexbor import LexborHTMLParser

from lineups_agent.browser.guard import GuardRules
from lineups_agent.browser.session import PageResult
from lineups_agent.sanitize import sanitize
from lineups_agent.yahoo import urls

BASE = "https://basketball.fantasysports.yahoo.com"
_MID1 = re.compile(r"/nba/(\d+)/matchup\?[^#]*?\bmid1=(\d+)")
_TEAM_HREF = re.compile(r"/nba/(\d+)/(\d+)(?:[/?#]|$)")
_LEAGUE_HREF = re.compile(r"/nba/(\d+)/?$")


class _Fetcher(Protocol):
    def fetch(self, url: str) -> PageResult: ...


def find_teams(home_html: str) -> list[tuple[str, str]]:
    """Return (league_id, my_team_id) pairs from the Yahoo NBA home page.

    H2H leagues: the ``li[data-target]`` row links to ``/nba/<L>/matchup?...mid1=<T>``
    and ``mid1`` is my team. Roto leagues (live layout, ``Teams - Rotisserie`` table):
    each row holds my team link ``/nba/<L>/<T>`` followed by the league link
    ``/nba/<L>`` of the same league; the team name varies, so only hrefs count.
    Older roto fallback: under an ``h3`` league link, the first ``/nba/<L>/<T>`` link
    in a row without ``data-target`` is my team. One pair per league, page order.
    """
    root = LexborHTMLParser(home_html).css_first("#gamehome-teams")
    if root is None:
        return []
    found: dict[str, str] = {}
    current: str | None = None
    pending: tuple[str, str] | None = None  # last /nba/<L>/<T> link seen
    for node in root.traverse():
        if node.tag == "h3":
            link = node.css_first("a[href]")
            m = _LEAGUE_HREF.search(link.attributes.get("href") or "") if link else None
            current = m.group(1) if m else None
            pending = None
        elif node.tag == "a":
            href = node.attributes.get("href") or ""
            if m := _LEAGUE_HREF.search(href):
                if pending is not None and pending[0] == m.group(1):
                    found.setdefault(*pending)
                pending = None
            elif m := _TEAM_HREF.search(href):
                pending = (m.group(1), m.group(2))
        elif node.tag == "li":
            target = node.attributes.get("data-target") or ""
            m = _MID1.search(target.replace("&amp;", "&"))
            if m:
                found.setdefault(m.group(1), m.group(2))
                continue
            if current is None or current in found or target:
                continue
            for a in node.css("a[href]"):
                m = _TEAM_HREF.search(a.attributes.get("href") or "")
                if m and m.group(1) == current:
                    found[current] = m.group(2)
                    break
    return list(found.items())


def discover(
    account: str,
    session: _Fetcher,
    out_dir: Path,
    teams: list[tuple[str, str]] | None = None,
    *,
    today: date,
) -> list[Path]:
    """Fetch home, settings, standings and team pages; save them sanitized under
    ``out_dir``. Standings only for an account the guard lets read them
    (``[standings_get]``): any other would be a refused, alarming request."""
    out_dir.mkdir(parents=True, exist_ok=True)
    standings = account in GuardRules.load().standings_accounts
    written: list[Path] = []

    def save(name: str, html: str) -> str:
        clean = sanitize(html)
        path = out_dir / name
        path.write_text(clean, encoding="utf-8")
        written.append(path)
        return clean

    home = session.fetch(f"{BASE}/nba")
    save("home.html", home.html)
    if teams is None:
        teams = find_teams(home.html)
    tomorrow = today + timedelta(days=1)
    for league, team in teams:
        save(
            f"settings_{league}.html",
            session.fetch(f"{BASE}/nba/{league}/settings").html,
        )
        if standings:
            save(f"standings_{league}.html", session.fetch(urls.standings(league)).html)
        team_page = session.fetch(f"{BASE}/nba/{league}/{team}")
        team_clean = save(f"team_{league}.html", team_page.html)
        save(
            f"team_{league}_tomorrow.html",
            session.fetch(f"{BASE}/nba/{league}/{team}?date={tomorrow.isoformat()}").html,
        )
        save(
            f"team_{league}_season.html",
            session.fetch(f"{BASE}/nba/{league}/{team}?stat1=S_AS_2026").html,
        )
        links = sorted(
            {
                href
                for a in LexborHTMLParser(team_clean).css("a[href]")
                if f"/nba/{league}/" in (href := a.attributes.get("href") or "")
            }
        )
        links_path = out_dir / f"links_{league}.txt"
        links_path.write_text("\n".join(links) + "\n", encoding="utf-8")
        written.append(links_path)
    return written
