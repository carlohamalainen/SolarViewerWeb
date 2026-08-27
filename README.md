# SolarViewerWeb (Datastar prototype)

A fork of [SolarViewerWeb](https://github.com/AlexVerrico/SolarViewerWeb) with the same pages and
layout, but the UI is pushed from the backend with [Datastar](https://data-star.dev) over
Server-Sent Events instead of rendering matplotlib PNGs.

What changed:

* No matplotlib / numpy / pillow. The graph is an SVG rendered server-side from the same
  `inverter_records` table, with a time-proportional x axis.
* The page opens one SSE stream (`/ui/home` or `/ui/data_viewer/<type>`); the server re-renders the "latest value" and the
  graph every `REFRESH_SECONDS` and patches them into the page. No page reloads, no hand-written JS.
* The "seconds since page load" counter and the 6h/12h/24h/48h range buttons are Datastar signals.
* SSE events, the response decorator, signal reading and the `data-*` attributes all come from the
  [datastar-py](https://github.com/starfederation/datastar-python) SDK (`{{ data.on(...) }}` in the templates).
* Queries are parameterised; timestamps come from `DISPLAY_TZ` instead of a hard-coded +10h.

Requires Quart (Flask's async twin) and the datastar-py SDK.

Run:

    python -m venv .venv && ./.venv/bin/python -m pip install -r requirements.txt
    cp config.example.py config.py   # point SQLITE_DB_PATH at the SolarMonitor database
    python main.py

To try it without an inverter, use SolarMonitor's `--demo` mode:

    (cd ../SolarMonitor && python main.py --demo --backfill-hours 24)
    (cd ../SolarMonitor && while true; do python main.py --demo; sleep 60; done) &
