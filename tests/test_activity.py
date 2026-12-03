import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'source'))
_source_dir = None

def load_bot_modules():
    """Import cogs that read config and timezone files without leaving that directory as the cwd."""
    global _source_dir
    if 'calendar_cog' in sys.modules and 'raid_cog' in sys.modules:
        return
    if _source_dir is None:
        _source_dir = tempfile.TemporaryDirectory()
        folder = Path(_source_dir.name)
        (folder / 'config.json').write_text((ROOT / 'source/example-config.json').read_text())
        for filename in ('common_timezones.txt', 'timezones.txt', 'list-of-raids.csv'):
            (folder / filename).write_text((ROOT / 'source' / filename).read_text())
    previous = os.getcwd()
    os.chdir(_source_dir.name)
    try:
        import calendar_cog
        import raid_cog
        sys.modules.setdefault('calendar_cog', calendar_cog)
        sys.modules.setdefault('raid_cog', raid_cog)
    finally:
        os.chdir(previous)

import discord
from aiohttp.test_utils import TestClient, TestServer

from activity_api import ActivityAPI
from event_store import EventStore
from planning_cog import PlanningCog


def schema(conn):
    conn.executescript('''
        CREATE TABLE Raids (
            raid_id integer primary key, channel_id integer not null, guild_id integer not null,
            organizer_id integer not null, name text not null, tier text, time integer not null,
            roster boolean not null, size integer);
        CREATE TABLE Players (
            raid_id integer not null, player_id integer not null, byname text not null,
            timestamp integer, unavailable boolean, Guardian boolean,
            primary key (raid_id, player_id));
        CREATE TABLE Specs (player_id integer primary key, Guardian integer);
        CREATE TABLE Settings (guild_id integer primary key, raid_leader integer, calendar text, calendar_event_id integer);
    ''')


class CalendarButtonTests(unittest.IsolatedAsyncioTestCase):
    async def test_subscribe_grants_the_raider_role_and_profile_opens(self):
        load_bot_modules()
        from calendar_cog import CalendarView
        from command_panel import ProfileView
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.execute('CREATE TABLE Settings (guild_id integer primary key, raider_role integer)')
        conn.execute('CREATE TABLE Timezone (player_id integer primary key, timezone text)')
        conn.execute('INSERT INTO Settings VALUES (1, 44)')
        role = NS(id=44)
        member = NS(id=9, roles=[], add_roles=AsyncMock())
        guild = NS(id=1, get_role=lambda role_id: role if role_id == 44 else None)
        bot = NS(conn=conn, role_names=(), get_cog=lambda name: panel if name == 'CommandPanel' else None)
        panel = NS(bot=bot)
        view = CalendarView(NS(conn=conn, bot=bot))
        ids = [child.custom_id for child in view.children]
        self.assertEqual(ids, ['calendar:subscribe', 'calendar:profile'])
        interaction = NS(
            guild=guild, guild_id=1, user=member,
            response=NS(send_message=AsyncMock()), followup=NS(send=AsyncMock()))
        subscribe = next(child for child in view.children if child.custom_id == 'calendar:subscribe')
        await subscribe.callback(interaction)
        member.add_roles.assert_awaited_once_with(role, reason='Grima profile')
        self.assertIn('subscribed', interaction.response.send_message.await_args.args[0])

        member.roles = [role]
        member.add_roles.reset_mock()
        interaction.response.send_message.reset_mock()
        await subscribe.callback(interaction)
        member.add_roles.assert_not_awaited()
        self.assertIn('subscribed', interaction.response.send_message.await_args.args[0])

        conn.execute('UPDATE Settings SET raider_role=NULL')
        interaction.response.send_message.reset_mock()
        await subscribe.callback(interaction)
        self.assertIn('/settings', interaction.response.send_message.await_args.args[0])

        interaction.response.send_message.reset_mock()
        await next(child for child in view.children if child.custom_id == 'calendar:profile').callback(interaction)
        opened = interaction.response.send_message.await_args.kwargs['view']
        self.assertIsInstance(opened, ProfileView)
        self.assertEqual(opened.user_id, 9)


class ActivityApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)
        schema(self.conn)
        load_bot_modules()
        from calendar_cog import CalendarCog
        from raid_cog import RaidCog
        self.guilds = {}
        self.cogs = {}
        self.bot = NS(conn=self.conn, token='bot', user=NS(id=111), http_session=None,
                      get_guild=lambda gid: self.guilds.get(int(gid)),
                      get_cog=lambda name: self.cogs.get(name))
        self.calendar = CalendarCog(self.bot)
        self.store = EventStore(self.conn)
        self.events = NS(store=self.store, refresh=AsyncMock())
        self.planning = PlanningCog(self.bot)
        self.raids = RaidCog.__new__(RaidCog)
        self.raids.bot = self.bot
        self.raids.conn = self.conn
        self.raids.event_store = self.store
        self.raids.resolve_raid_id = lambda raid_id: raid_id
        self.cogs.update(CalendarCog=self.calendar, PlanningCog=self.planning, EventsCog=self.events, RaidCog=self.raids)
        start = int(time.time()) + 100000
        self.conn.execute('INSERT INTO Settings (guild_id, raid_leader) VALUES (1, 77)')
        self.conn.execute('INSERT INTO Settings (guild_id, raid_leader) VALUES (2, 88)')
        self.conn.execute('INSERT INTO Raids VALUES (100, 50, 1, 9, ?, ?, ?, 0, 12)', ('Folly', 'T2', start))
        self.conn.execute('INSERT INTO Raids VALUES (200, 60, 2, 9, ?, ?, ?, 0, 12)', ('Mirrored', 'T2', start))
        self.conn.execute('INSERT INTO Players VALUES (100, 9007199254740993, ?, ?, 0, 1)', ('Alice', start))
        self.store.write('INSERT INTO SharedEvents (raid_id, duration, lock_delay) VALUES (100, 3600, 600)')
        self.store.write('INSERT INTO SharedEvents (raid_id, duration, lock_delay) VALUES (200, 3600, 600)')
        self.store.write('INSERT INTO EventCopies (raid_id, guild_id, thread_id, message_id, voice_category_id) VALUES (200, 1, 70, 71, 0)')
        self.conn.commit()
        role = NS(id=77)
        member = NS(id=9, roles=[role], guild_permissions=NS(administrator=False))
        outsider = NS(id=9, roles=[], guild_permissions=NS(administrator=False))
        self.guilds[1] = NS(id=1, get_role=lambda role_id: NS(id=role_id), fetch_member=AsyncMock(return_value=member))
        self.guilds[2] = NS(id=2, get_role=lambda role_id: NS(id=role_id), fetch_member=AsyncMock(return_value=outsider))
        self.api = ActivityAPI(self.bot, 'secret', '111')

        async def exchange(code):
            self.assertEqual(code, 'good')
            return 9

        async def verify(instance_id, user_id):
            self.assertEqual((instance_id, user_id), ('instance', 9))
            return {'guild_id': '1', 'channel_id': '5'}

        self.api.exchange = exchange
        self.api.verify_instance = verify
        self.client = TestClient(TestServer(self.api.app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def token(self):
        resp = await self.client.post('/api/session', json={'code': 'good', 'instance_id': 'instance'})
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        return {'Authorization': 'Bearer ' + body['token']}

    async def test_outsider_cannot_load_or_publish_a_raid(self):
        headers = await self.token()
        listed = await self.client.get('/api/raids', headers=headers)
        self.assertEqual(listed.status, 200)
        self.assertEqual({row['raid_id'] for row in (await listed.json())['raids']}, {100, 200})
        denied = await self.client.get('/api/raids/200', headers=headers)
        self.assertEqual(denied.status, 403)
        self.assertIn('source server', (await denied.json())['error'])

    async def test_leader_publish_round_trip(self):
        headers = await self.token()
        loaded = await self.client.get('/api/raids/100', headers=headers)
        self.assertEqual(loaded.status, 200)
        body = await loaded.json()
        self.assertEqual(body['revision'], 0)
        self.assertEqual(body['session']['grimaEventId'], '100')
        session = dict(format='vanguard-raid-planner-session', version=6, grimaEventId='100',
                       hasGenerated=True, dirty=False, teams=[dict(
                           label='Folly', members=[dict(id='9007199254740993', c='Guardian', spec='Blue', role='Tank')])])
        saved = await self.client.post('/api/raids/100/plan', headers=headers,
                                       json={'expected_revision': 0, 'session': session})
        self.assertEqual(saved.status, 200, await saved.text())
        self.assertEqual((await saved.json())['revision'], 1)
        self.events.refresh.assert_awaited()
        self.assertEqual(self.planning.plan(100)['revision'], 1)
