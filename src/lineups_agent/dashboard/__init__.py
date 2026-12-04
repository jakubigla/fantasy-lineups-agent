"""The cockpit: a local page where the owner judges what the agent would do (shadow) and
did (live) on their lineups (ADR 0003).

- ``model``: events, verdicts and status in, view models out. No HTTP, no HTML.
- ``render``: view models in, HTML out, every value escaped.
- ``server``: the on-demand localhost server (stdlib ``http.server``).
- ``launch``: reuse a server that answers, else start one detached.

It reads and writes only local state and never imports the browser package.
"""
