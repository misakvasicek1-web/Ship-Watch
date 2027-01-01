import json
import tempfile
import unittest
from pathlib import Path
from ship_tracker import parse_feed, process_snapshot, open_db, discord_message, location, event_kind

BASE = 1_798_000_000_000


def ship(id='ship-1', guild='Example Guild', sailing=0, speed=0, x=10, z=20, **extra):
    return dict(id=id, n='Example Vessel', g=guild, k='frigate', w='Caeldun',
                s=sailing, v=speed, x=x, z=z, h=90, st='trade', **extra)


def snapshot(seconds, *ships):
    return parse_feed(dict(v=1, t=BASE + seconds*1000, every=10000, ships=list(ships)))


class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'test.sqlite3'
        self.db = open_db(self.path)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def scan(self, feed, guilds=('Example Guild',)):
        return process_snapshot(self.db, feed, guilds)

    def test_complete_voyage_and_persistence(self):
        self.assertEqual(self.scan(snapshot(0, ship(lg='Start Guild', ld='HOME'))), [])
        departed = self.scan(snapshot(60, ship(sailing=1, speed=5, x=100)))[0]
        self.assertEqual(departed['event'], 'DEPARTED')
        self.assertEqual(departed['origin']['x'], 10)
        self.assertEqual(departed['origin']['location'], "Start Guild's land")
        self.assertEqual(self.scan(snapshot(120, ship(sailing=1, speed=6, x=250))), [])
        self.assertEqual(self.scan(snapshot(180, ship(sailing=1, speed=0, x=300)))[0]['event'], 'STOPPED')
        self.db.close()
        self.db = open_db(self.path)
        self.assertEqual(self.scan(snapshot(240, ship(sailing=1, speed=5, x=400)))[0]['event'], 'RESUMED')
        moored = self.scan(snapshot(300, ship(x=500, z=100, lg='Arrival Guild', ld='NEUTRAL')))[0]
        self.assertEqual(moored['event'], 'MOORED')
        self.assertEqual(moored['location'], "Arrival Guild's land")
        self.assertEqual(moored['origin']['x'], 10)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM events').fetchone()[0], 4)
        self.assertIn('Detected between', [f['name'] for f in discord_message(moored)['embeds'][0]['fields']])
        self.assertEqual(discord_message(moored)['allowed_mentions'], {'parse': []})

    def test_first_scan_and_guild_filter(self):
        self.assertEqual(self.scan(snapshot(0, ship(sailing=1, speed=4), ship(id='other', guild='Other Guild'))), [])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM states').fetchone()[0], 1)
        self.assertEqual(self.scan(snapshot(60, ship(sailing=1, speed=5), ship(id='other', guild='Other Guild', sailing=1, speed=6))), [])

    def test_empty_snapshot_and_duplicate_do_not_create_arrival(self):
        self.scan(snapshot(0, ship(sailing=1, speed=4)))
        self.assertEqual(self.scan(snapshot(60)), [])
        self.assertEqual(self.scan(snapshot(60, ship())), [])
        self.assertEqual(self.scan(snapshot(30, ship())), [])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM events').fetchone()[0], 0)

    def test_scope_and_guild_changes_rebaseline(self):
        self.scan(snapshot(0, ship()))
        self.assertEqual(self.scan(snapshot(60, ship(sailing=1, speed=6)), ('Other Guild',)), [])
        self.assertEqual(self.scan(snapshot(120, ship(sailing=1, speed=6))), [])

    def test_stale_shard_ignored(self):
        self.scan(snapshot(60, ship(sailing=1, speed=5, shard='north')))
        stale = parse_feed({'v': 1, 't': BASE+120000, 'every': 10000,
              'merge': {'shards': {'north': {'t': BASE+60000}}},
              'ships': [ship(shard='north')]})
        self.assertEqual(self.scan(stale), [])

    def test_labels_and_anchor_raise(self):
        self.assertEqual(event_kind('MOORED', 'STOPPED'), 'DEPARTED')
        self.assertEqual(event_kind('STOPPED', 'MOORED'), 'MOORED')
        s = snapshot(0, ship(ld='WILDERNESS'))[2][0]
        self.assertEqual(location(s, []), 'Wilderness')
        self.assertEqual(location(s, [{'name': 'Example Port', 'x': 10, 'z': 20, 'radius': 50}]), 'Near Example Port (configured radius)')
        self.assertEqual(snapshot(0, ship(sailing=1, speed=.049))[2][0]['status'], 'STOPPED')
        self.assertEqual(snapshot(0, ship(sailing=1, speed=.05))[2][0]['status'], 'SAILING')

    def test_malformed_and_duplicate_records_rejected(self):
        with self.assertRaises(ValueError):
            snapshot(0, ship(), ship())
        with self.assertRaises(ValueError):
            snapshot(0, ship(x=None))
        with self.assertRaises(ValueError):
            parse_feed({'error': 'unavailable'})

    def test_event_outbox(self):
        process_snapshot(self.db, snapshot(0, ship()), ['example guild'], (), True)
        process_snapshot(self.db, snapshot(60, ship(sailing=1, speed=5)), ['example guild'], (), True)
        row = self.db.execute('SELECT pending,data FROM events').fetchone()
        self.assertEqual(row['pending'], 1)
        self.assertEqual(json.loads(row['data'])['event'], 'DEPARTED')


if __name__ == '__main__':
    unittest.main()
