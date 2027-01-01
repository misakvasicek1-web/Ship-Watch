#!/usr/bin/env python3
"""Read-only watcher for the official Settlers III public Dynmap ship feed."""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import gzip
import json
import logging
import math
import os
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

FEED_URL = 'https://play.settlers-mc.org/settlers/ships.json'
MAP_URL = 'https://play.settlers-mc.org/'
DEFAULT_INTERVAL = 60
MIN_INTERVAL = 30
MAX_BODY = 8_000_000
SPEED_THRESHOLD = 0.05  # matches the status displayed in official Dynmap
EVENTS = {
    'DEPARTED': ('🚢 Ship departed', 0x2ECC71),
    'STOPPED': ('🟡 Ship stopped at sea', 0xF1C40F),
    'RESUMED': ('💨 Ship resumed sailing', 0x3498DB),
    'MOORED': ('⚓ Ship moored', 0x9B59B6),
}
LOG = logging.getLogger('ship-tracker')


def utc(ms):
    return dt.datetime.fromtimestamp(ms / 1000, tz=dt.timezone.utc).isoformat(timespec='seconds')


def number(value, field):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f'Invalid numeric field {field}')
    return value


def status(ship):
    if ship['s'] == 0:
        return 'MOORED'
    return 'SAILING' if ship['v'] >= SPEED_THRESHOLD else 'STOPPED'


def parse_feed(payload):
    if not isinstance(payload, dict) or payload.get('v') != 1 or not isinstance(payload.get('ships'), list):
        raise ValueError('Unexpected public ship feed format')
    t = number(payload.get('t'), 't')
    if t <= 0:
        raise ValueError('Invalid feed timestamp')
    every = number(payload.get('every', 10000), 'every')
    if every <= 0:
        raise ValueError('Invalid feed refresh interval')
    shards = payload.get('merge', {}).get('shards', {})
    result = []
    seen = set()
    for item in payload['ships']:
        if not isinstance(item, dict):
            raise ValueError('Invalid ship record')
        for field in ('id', 'n', 'w'):
            if not isinstance(item.get(field), str) or not item[field]:
                raise ValueError(f'Invalid ship field {field}')
        if item['id'] in seen:
            raise ValueError('Duplicate ship ID; refusing snapshot')
        seen.add(item['id'])
        # Only the fields visible on the public ship card are retained. No player tracking.
        for field in ('x', 'z', 'v', 'h'):
            number(item.get(field), field)
        if item.get('s') not in (0, 1):
            raise ValueError('Invalid ship state')
        shard = str(item.get('shard', ''))
        observed_ms = number(shards.get(shard, {}).get('t', t), 'shard timestamp')
        if observed_ms <= 0:
            raise ValueError('Invalid shard timestamp')
        result.append(dict(id=item['id'], name=item['n'], world=item['w'],
                           guild=str(item.get('g') or ''), kind=str(item.get('k') or 'Ship'),
                           flag=str(item.get('st') or ''), x=item['x'], z=item['z'],
                           speed=item['v'], heading=item['h'], status=status(item),
                           land=str(item.get('lg') or '') if not item['s'] else '',
                           land_relation=str(item.get('ld') or '') if not item['s'] else '',
                           observed_ms=int(observed_ms), shard=shard))
    return int(t), int(every), result


def read_public_feed():
    request = urllib.request.Request(FEED_URL, headers={
        'Accept': 'application/json', 'Accept-Encoding': 'gzip',
        'User-Agent': 'CaeldunShipTracker/1.0', 'Cache-Control': 'no-cache',
    })
    with urllib.request.urlopen(request, timeout=20) as response:
        # Never silently follow a redirect to another provider.
        if response.geturl() != FEED_URL:
            raise ValueError('Unexpected redirect from official Dynmap')
        raw = response.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            raise ValueError('Ship feed exceeds size limit')
        if response.headers.get('Content-Encoding', '').lower() == 'gzip':
            import io
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
                raw = stream.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                raise ValueError('Decompressed ship feed exceeds size limit')
    return parse_feed(json.loads(raw))


def make_map_link(ship):
    return MAP_URL + '?' + urllib.parse.urlencode({
        'worldname': ship['world'], 'mapname': 'flat', 'zoom': 5,
        'x': round(ship['x']), 'z': round(ship['z']),
    })


def port_name(ship, ports):
    matches = []
    for port in ports:
        if port.get('world', 'Caeldun') != ship['world']:
            continue
        distance = math.hypot(ship['x'] - port['x'], ship['z'] - port['z'])
        if distance <= port['radius']:
            matches.append((distance, port['name']))
    return min(matches)[1] if matches else ''


def location(ship, ports):
    port = port_name(ship, ports)
    if port:
        return f'Near {port} (configured radius)'
    if ship['status'] == 'MOORED':
        if ship['land']:
            return f"{ship['land']}'s land"
        if ship['land_relation'] == 'WILDERNESS':
            return 'Wilderness'
    return 'Unknown named location; use map coordinates'


def open_db(path):
    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(db_path, timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript('''
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS states(id TEXT PRIMARY KEY, data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS trips(id TEXT PRIMARY KEY, origin TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS events(
            event_id INTEGER PRIMARY KEY AUTOINCREMENT, ship_id TEXT NOT NULL,
            observed_ms INTEGER NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL,
            pending INTEGER NOT NULL DEFAULT 0,
            UNIQUE(ship_id, observed_ms, kind)
        );
    ''')
    return db


def meta(db, key, default=None):
    row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    return row['value'] if row else default


def set_meta(db, key, value):
    db.execute('INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
               (key, str(value)))


def event_kind(old, new):
    if old == new:
        return None
    if old == 'MOORED':
        return 'DEPARTED'
    if new == 'MOORED':
        return 'MOORED'
    return 'STOPPED' if new == 'STOPPED' else 'RESUMED'


def process_snapshot(db, feed, guilds, ports=(), webhook_enabled=False):
    timestamp, every, ships = feed
    scope = sorted({g.casefold().strip() for g in guilds if g.strip()})
    if not scope:
        raise ValueError('Configure at least one watched guild before tracking')
    scope_key = json.dumps(scope, ensure_ascii=False)
    produced = []
    with db:
        if timestamp <= int(meta(db, 'last_feed', '0')) and meta(db, 'scope') == scope_key:
            return produced  # cached/out-of-order response cannot cause alerts
        if meta(db, 'scope') != scope_key:
            # Rebaseline when watched guilds change; do not infer events from another scope.
            db.execute('DELETE FROM states')
            db.execute('DELETE FROM trips')
            set_meta(db, 'scope', scope_key)
        for ship in ships:
            if ship['guild'].casefold().strip() not in scope:
                # A ship may change guild: when it re-enters scope, start a new baseline.
                db.execute('DELETE FROM states WHERE id=?', (ship['id'],))
                db.execute('DELETE FROM trips WHERE id=?', (ship['id'],))
                continue
            row = db.execute('SELECT data FROM states WHERE id=?', (ship['id'],)).fetchone()
            prior = json.loads(row['data']) if row else None
            if prior and ship['observed_ms'] <= prior['observed_ms']:
                continue
            kind = event_kind(prior['status'], ship['status']) if prior else None
            if prior and prior['guild'].casefold() != ship['guild'].casefold():
                kind = None
                db.execute('DELETE FROM trips WHERE id=?', (ship['id'],))
            if kind:
                if kind == 'DEPARTED':
                    origin = {**prior, 'location': location(prior, ports)}
                    db.execute('INSERT OR REPLACE INTO trips VALUES (?,?)', (ship['id'], json.dumps(origin)))
                trip = db.execute('SELECT origin FROM trips WHERE id=?', (ship['id'],)).fetchone()
                origin = json.loads(trip['origin']) if trip else None
                event = dict(event=kind, ship=ship, location=location(ship, ports),
                             prior_observed_ms=prior['observed_ms'], prior_position=[prior['x'], prior['z']],
                             origin=origin, map_url=make_map_link(ship), source=FEED_URL)
                cur = db.execute('INSERT OR IGNORE INTO events(ship_id, observed_ms, kind, data, pending) VALUES (?,?,?,?,?)',
                                 (ship['id'], ship['observed_ms'], kind, json.dumps(event, ensure_ascii=False), int(webhook_enabled)))
                if cur.rowcount:
                    event['event_id'] = cur.lastrowid
                    produced.append(event)
                if kind == 'MOORED':
                    db.execute('DELETE FROM trips WHERE id=?', (ship['id'],))
            db.execute('INSERT INTO states VALUES (?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',
                       (ship['id'], json.dumps(ship, ensure_ascii=False)))
        # A missing ship is never interpreted as an arrival or sinking.
        set_meta(db, 'last_feed', timestamp)
    return produced


def discord_message(event):
    s = event['ship']
    title, color = EVENTS[event['event']]
    fields = [
        {'name': 'Ship', 'value': s['name'][:1024], 'inline': True},
        {'name': 'Guild', 'value': s['guild'][:1024], 'inline': True},
        {'name': 'Type / flag', 'value': f"{s['kind']} / {s['flag'] or 'unknown'}"[:1024], 'inline': True},
        {'name': 'Status', 'value': s['status'], 'inline': True},
        {'name': 'Position (X, Z)', 'value': f"{round(s['x']):,}, {round(s['z']):,}", 'inline': True},
        {'name': 'Speed / heading', 'value': f"{s['speed']:.1f} b/s / {s['heading'] % 360:.0f}°", 'inline': True},
        {'name': 'Location', 'value': event['location'][:1024], 'inline': False},
    ]
    if event.get('origin'):
        origin = event['origin']
        fields.append({'name': 'Last observed departure point', 'value': f"{origin['location']} · X {round(origin['x'])}, Z {round(origin['z'])}"[:1024], 'inline': False})
        if event['event'] == 'MOORED':
            fields.append({'name': 'Displacement (not sailed distance)', 'value': f"{math.hypot(s['x']-origin['x'], s['z']-origin['z']):,.0f} blocks", 'inline': False})
    # The source snapshot timestamp is not an exact time of the real transition.
    fields.append({'name': 'Detected between', 'value': f"<t:{event['prior_observed_ms']//1000}:T> – <t:{s['observed_ms']//1000}:T>", 'inline': False})
    return {'allowed_mentions': {'parse': []}, 'embeds': [{
        'title': title, 'color': color, 'url': event['map_url'],
        'fields': fields, 'timestamp': utc(s['observed_ms']),
        'footer': {'text': f"Official Dynmap · Event #{event.get('event_id', '?')} · click title for map"},
    }]}


def validated_webhook():
    url = os.environ.get('DISCORD_WEBHOOK_URL', '').strip()
    if not url:
        return ''
    u = urllib.parse.urlparse(url)
    if u.scheme != 'https' or u.netloc not in ('discord.com', 'discordapp.com') or not u.path.startswith('/api/webhooks/') or u.query or u.fragment:
        raise ValueError('DISCORD_WEBHOOK_URL must be an HTTPS Discord webhook URL without query parameters')
    return url


def deliver_pending(db, webhook):
    if not webhook:
        return
    rows = db.execute('SELECT event_id,data FROM events WHERE pending=1 ORDER BY event_id LIMIT 20').fetchall()
    for row in rows:
        event = json.loads(row['data'])
        event['event_id'] = row['event_id']
        request = urllib.request.Request(webhook + '?wait=true',
                  data=json.dumps(discord_message(event), ensure_ascii=False).encode(),
                  headers={'Content-Type': 'application/json', 'User-Agent': 'CaeldunShipTracker/1.0'}, method='POST')
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                if not 200 <= response.status < 300:
                    raise RuntimeError('Discord rejected message')
                response.read()
        except urllib.error.HTTPError as error:
            LOG.warning('Discord HTTP %s; event remains pending for retry (webhook URL not logged)', error.code)
            break
        except (OSError, RuntimeError):
            LOG.warning('Discord send failed; event remains pending for retry (webhook URL not logged)')
            break
        with db:
            db.execute('UPDATE events SET pending=0 WHERE event_id=?', (row['event_id'],))


def load_config(path, guild_override):
    config = json.loads(Path(path).read_text(encoding='utf-8')) if Path(path).exists() else {}
    guilds = guild_override if guild_override else config.get('guilds', [])
    if not isinstance(guilds, list) or not all(isinstance(g, str) and g.strip() for g in guilds):
        raise ValueError('guilds must be a list of non-empty strings')
    ports = config.get('ports', [])
    if not isinstance(ports, list):
        raise ValueError('ports must be a list')
    for p in ports:
        if not isinstance(p, dict) or not isinstance(p.get('name'), str) or not p['name']:
            raise ValueError('Every configured port needs a name')
        for field in ('x', 'z', 'radius'):
            number(p.get(field), field)
        if p['radius'] <= 0:
            raise ValueError('Port radius must be positive')
    return guilds, ports


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default='config.json')
    parser.add_argument('--db', default='ship_tracker.sqlite3')
    parser.add_argument('--guild', action='append', help='Exact guild name (repeat for multiple guilds); overrides config')
    parser.add_argument('--interval', type=int, default=DEFAULT_INTERVAL, help='Polling seconds; minimum 30')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true', help='Check official API without saving positions or sending messages')
    mode.add_argument('--list-guilds', action='store_true', help='Show public guild names and counts')
    mode.add_argument('--once', action='store_true', help='Process one snapshot, then exit')
    mode.add_argument('--history', action='store_true', help='Print recorded events as newline-delimited JSON; no network calls')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    if args.interval < MIN_INTERVAL:
        parser.error(f'interval must be at least {MIN_INTERVAL} seconds')
    if args.history:
        with open_db(args.db) as db:
            for row in db.execute('SELECT event_id,data FROM events ORDER BY event_id'):
                event = json.loads(row['data'])
                event['event_id'] = row['event_id']
                print(json.dumps(event, ensure_ascii=False))
        return 0
    if args.check or args.list_guilds:
        try:
            t, every, ships = read_public_feed()
        except (OSError, ValueError, KeyError) as error:
            LOG.error('Public feed unavailable or invalid (%s)', type(error).__name__)
            return 1
        print(f'Official feed: {FEED_URL}\nSnapshot: {utc(t)}\nRefresh: {every/1000:g} s\nShips: {len(ships)}')
        if args.list_guilds:
            for guild, count in sorted(collections.Counter(s['guild'] for s in ships if s['guild']).items(), key=lambda item: item[0].casefold()):
                print(f'{guild}: {count}')
        else:
            for state, count in sorted(collections.Counter(s['status'] for s in ships).items()):
                print(f'{state}: {count}')
        return 0
    try:
        guilds, ports = load_config(args.config, args.guild)
        webhook = validated_webhook()
    except (OSError, ValueError, TypeError) as error:
        parser.error(f'Invalid configuration: {error}')
    if not guilds:
        parser.error('Add exact guild names in config.json or pass --guild. Use --list-guilds to find them.')
    LOG.info('Watching %d guilds, interval %ds; Discord %s', len(guilds), args.interval, 'enabled' if webhook else 'disabled')
    failures = 0
    db = open_db(args.db)
    try:
        while True:
            try:
                feed = read_public_feed()
                previous = meta(db, 'last_feed')
                events = process_snapshot(db, feed, guilds, ports, bool(webhook))
                for event in events:
                    print(json.dumps(event, ensure_ascii=False), flush=True)
                LOG.info('Snapshot %s; %d new events%s', utc(feed[0]), len(events), ' (same or older snapshot)' if previous and feed[0] <= int(previous) else '')
                failures = 0
                deliver_pending(db, webhook)
            except (OSError, ValueError, KeyError, TypeError) as error:
                failures += 1
                LOG.warning('Poll failed (%s); existing states retained', type(error).__name__)
                if args.once:
                    return 1
            if args.once:
                return 0
            # Never hammer the public server after an error.
            time.sleep(max(args.interval, min(900, args.interval * (2 ** min(failures, 4)))))
    except KeyboardInterrupt:
        LOG.info('Tracker stopped; database retained')
        return 0
    finally:
        db.close()


if __name__ == '__main__':
    raise SystemExit(main())
