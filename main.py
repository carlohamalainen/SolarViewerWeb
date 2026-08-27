"""SolarViewerWeb, Datastar edition.

Same pages as the original (home list, per-field data viewer), but every dynamic
part of the page is rendered here on the server and pushed to the browser over a
single Server-Sent Events stream. Datastar patches the fragments into the DOM;
there is no hand-written JavaScript.

Uses Quart (Flask's async twin: same routing, templates and url_for) so the SSE
streams can be plain async generators, and the datastar-py SDK for the SSE
events, the response decorator, signal reading and the data-* attributes.
"""
import asyncio
import datetime
import logging
import sqlite3
import sys
import time
import zoneinfo

import quart
from datastar_py import ServerSentEventGenerator as SSE
from datastar_py import attribute_generator
from datastar_py.quart import datastar_response, read_signals

import config
from monitored_fields import monitored_fields

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
log = logging.getLogger('solarviewer')

db_file = config.SQLITE_DB_PATH
display_tz = zoneinfo.ZoneInfo(getattr(config, 'DISPLAY_TZ', 'Australia/Melbourne'))
refresh_seconds = getattr(config, 'REFRESH_SECONDS', 2)

RANGE_CHOICES = (6, 12, 24, 48)

app = quart.Quart(__name__)
# Templates write Datastar attributes as {{ data.on('click', ...) }} etc. instead of raw data-* strings.
app.jinja_env.globals['data'] = attribute_generator


# --------------------------------------------------------------------------- data

def query(sql, params=()):
    t0 = time.perf_counter()
    with sqlite3.connect(db_file) as conn:
        rows = conn.execute(sql, params).fetchall()
    log.debug('query %d rows in %.1f ms: %s %r', len(rows), (time.perf_counter() - t0) * 1000, sql, params)
    return rows


def latest_values():
    """{data_type: (timestamp, value)} for every field, from the newest sample."""
    rows = query("""SELECT data_type, timestamp, data_value FROM inverter_records
                    WHERE timestamp = (SELECT MAX(timestamp) FROM inverter_records)""")
    return {dt: (ts, val) for dt, ts, val in rows}


def series(data_type, start, end):
    return query("""SELECT timestamp, data_value FROM inverter_records
                    WHERE data_type = ? AND timestamp > ? AND timestamp <= ? ORDER BY timestamp""",
                 (data_type, start, end))


def to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------- formatting

def local(ts):
    return datetime.datetime.fromtimestamp(ts, display_tz)


def hms(seconds):
    seconds = max(0, int(seconds))
    return '%02d:%02d:%02d' % (seconds // 3600, seconds % 3600 // 60, seconds % 60)


def granularity_for(hours):
    # Same ladder as the original graph endpoint.
    if hours <= 6:
        return 60
    if hours <= 12:
        return 5 * 60
    if hours <= 24:
        return 10 * 60
    return 60 * 60


def thin(rows, granularity):
    """Keep one row per `granularity` seconds, always including the last one."""
    out = []
    for ts, val in rows:
        if not out or ts >= out[-1][0] + granularity:
            out.append((ts, val))
    if rows and out[-1] != rows[-1]:
        out.append(rows[-1])
    return out


# ------------------------------------------------------------------------- graph

def build_graph(data_type, hours):
    """Everything _graph.jinja needs, with points already in SVG space."""
    field = monitored_fields[data_type]
    now = time.time()
    start = now - hours * 3600
    rows = [(ts, v) for ts, v in ((ts, to_float(v)) for ts, v in series(data_type, start, now)) if v is not None]
    rows = thin(rows, granularity_for(hours))

    W, H = 960, 400
    ML, MR, MT, MB = 56, 16, 40, 36
    pw, ph = W - ML - MR, H - MT - MB
    limits = field.get('limits', {'min': 0, 'max': 1})
    y0, y1 = limits['min'], limits['max']

    def sx(ts):
        return ML + (ts - start) / (now - start) * pw

    def sy(v):
        v = min(max(v, y0), y1)
        return MT + (1 - (v - y0) / (y1 - y0)) * ph

    points = [(sx(ts), sy(v), ts, v) for ts, v in rows]

    # Horizontal gridlines: 5 steps of the field's limits.
    ygrid = []
    for i in range(6):
        v = y0 + (y1 - y0) * i / 5
        ygrid.append({'y': sy(v), 'label': ('%g' % v)})

    # Vertical gridlines on the hour, thinned to ~8 labels.
    step_h = max(1, round(hours / 8))
    first = local(start).replace(minute=0, second=0, microsecond=0) + datetime.timedelta(hours=1)
    xgrid = []
    t = first
    while t.timestamp() <= now:
        if t.hour % step_h == 0:
            xgrid.append({'x': sx(t.timestamp()), 'label': t.strftime('%H:%M')})
        t += datetime.timedelta(hours=1)

    stats = None
    if points:
        lo = min(points, key=lambda p: p[3])
        hi = max(points, key=lambda p: p[3])
        last = points[-1]

        def label(p, shown, near=70):
            # Keep label text inside the plot area; drop it if it would sit on top of an earlier label.
            x = min(max(p[0], ML + 30), ML + pw - 30)
            if any(abs(x - q['x']) < near and abs(p[1] - q['y']) < 20 for q in shown):
                return None
            return {'x': x, 'y': p[1], 'v': p[3]}

        stats = {'last': {'x': last[0], 'y': last[1], 'v': last[3]}}
        stats['max'] = label(hi, [stats['last']]) if hi[3] != last[3] else None
        stats['min'] = label(lo, [q for q in (stats['last'], stats['max']) if q]) if lo[3] not in (last[3], hi[3]) else None

    return {
        'w': W, 'h': H, 'ml': ML, 'mt': MT, 'pw': pw, 'ph': ph,
        'polyline': ' '.join('%.1f,%.1f' % (x, y) for x, y, _, _ in points),
        'area': ('%.1f,%.1f ' % (points[0][0], MT + ph)
                 + ' '.join('%.1f,%.1f' % (x, y) for x, y, _, _ in points)
                 + ' %.1f,%.1f' % (points[-1][0], MT + ph)) if points else '',
        'ygrid': ygrid, 'xgrid': xgrid, 'stats': stats, 'n': len(points),
        'title': f'{data_type} - {hours} hours to {local(now).strftime("%Y-%m-%d %H:%M:%S")}',
        'unit': field.get('unit', ''),
    }


# ------------------------------------------------------------------- fragments

async def render_home_list():
    latest = latest_values()
    now = time.time()
    items = []
    for data_type, field in monitored_fields.items():
        ts, val = latest.get(data_type, (None, None))
        items.append({'data_type': data_type, 'value': val, 'unit': field.get('unit', ''),
                      'age': hms(now - ts) if ts else None})
    return await quart.render_template('_home_list.jinja', items=items)


async def render_latest(data_type):
    latest = latest_values().get(data_type)
    now = time.time()
    return await quart.render_template('_latest.jinja', data_type=data_type,
                                       value=latest[1] if latest else None,
                                       age=hms(now - latest[0]) if latest else None,
                                       unit=monitored_fields[data_type].get('unit', ''))


async def render_graph(data_type, hours):
    return await quart.render_template('_graph.jinja', data_type=data_type, hours=hours,
                                       g=build_graph(data_type, hours))


async def stream(render):
    """Yield `render()`'s fragments as patch-elements events every refresh interval, until the client goes away."""
    n = 0
    try:
        while True:
            t0 = time.perf_counter()
            for html in await render():
                yield SSE.patch_elements(html)
            # The page's live/stale dot keys off the arrival of this signal.
            yield SSE.patch_signals({'tickMs': int(time.time() * 1000)})
            n += 1
            log.debug('stream tick %d rendered in %.1f ms', n, (time.perf_counter() - t0) * 1000)
            await asyncio.sleep(refresh_seconds)
    finally:
        log.info('stream closed after %d ticks', n)


# ------------------------------------------------------------------------ routes

@app.route('/')
async def index():
    return await quart.render_template('home.jinja', monitored_fields=monitored_fields,
                                       initial=await render_home_list())


@app.route('/ui/home')
@datastar_response
async def ui_home():
    log.info('home stream opened')
    async for event in stream(lambda: asyncio.gather(render_home_list())):
        yield event


@app.route('/data_viewer/<string:data_type>')
async def data_viewer(data_type):
    if data_type not in monitored_fields:
        quart.abort(404)
    return await quart.render_template('data_viewer.jinja', data_type=data_type,
                                       field=monitored_fields[data_type], ranges=RANGE_CHOICES,
                                       initial_latest=await render_latest(data_type),
                                       initial_graph=await render_graph(data_type, 24))


@app.route('/ui/data_viewer/<string:data_type>')
@datastar_response
async def ui_data_viewer(data_type):
    if data_type not in monitored_fields:
        quart.abort(404)
    signals = await read_signals() or {}
    hours = signals.get('hours', 24)
    hours = hours if hours in RANGE_CHOICES else 24
    log.info('data_viewer stream opened: %s, %sh', data_type, hours)
    graphable = monitored_fields[data_type].get('graphable', False)

    def render():
        parts = [render_latest(data_type)]
        if graphable:
            parts.append(render_graph(data_type, hours))
        return asyncio.gather(*parts)

    async for event in stream(render):
        yield event


# ----------------------------------------------------------------------- startup

def check_db_version():
    version = query('SELECT version FROM db_version LIMIT 1')[0][0]
    if version != 2:
        log.error('Invalid DB version %s', version)
        sys.exit(1)
    log.info('database %s ok (schema v%s)', db_file, version)


check_db_version()

if __name__ == '__main__':
    app.run(debug=config.SERVER_DEBUG, host=config.SERVER_HOST, port=config.SERVER_PORT)
