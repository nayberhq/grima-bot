from datetime import datetime, timedelta, timezone
import asyncio
import builtins
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'source'))
# Upstream modules read configuration and translation globals at import time.
previous_cwd = os.getcwd()
previous_translate = getattr(builtins, '_', None)
scratch = tempfile.TemporaryDirectory()
os.chdir(scratch.name)
for filename in ('common_timezones.txt', 'timezones.txt', 'list-of-raids.csv'):
    Path(filename).write_text((ROOT / 'source' / filename).read_text())
Path('config.json').write_text((ROOT / 'source/example-config.json').read_text())
builtins._ = lambda value: value
import discord
from database import create_table
from event_store import EventStore, forum_title, mirror_keys
from events_cog import (
    POLL_LEAD, CreateEventModal, CreationView, EventsCog, PollModal, TimePollChoicesView, TimePollModal,
    choices_from_values, find_template, hour_choices, parse_hour_range, parse_timeframe,
    poll_select_options,
)
from raid_cog import RaidCog, RaidView
from calendar_cog import CalendarCog


def tearDownModule():
    os.chdir(previous_cwd)
    scratch.cleanup()
    if previous_translate is None:
        del builtins._
    else:
        builtins._ = previous_translate


def forbidden():
    return discord.Forbidden(NS(status=403, reason='Forbidden'), 'test denial')


def public_thread(channel_id):
    channel = Mock(spec=discord.Thread, id=channel_id, send=AsyncMock(return_value=NS(delete=AsyncMock())))
    channel.type = discord.ChannelType.public_thread
    return channel


def assert_silent_follow(case, channel, user):
    channel.send.assert_awaited_once()
    args, kwargs = channel.send.await_args
    case.assertEqual(args, (user.mention,))
    case.assertTrue(kwargs['silent'])
    mentions = kwargs['allowed_mentions']
    case.assertEqual(list(mentions.users), [user])
    case.assertFalse(mentions.everyone)
    case.assertFalse(mentions.roles)
    channel.send.return_value.delete.assert_awaited_once()


def database():
    conn = sqlite3.connect(':memory:')
    for table in ('raid', 'player', 'assign', 'settings', 'specs'):
        create_table(conn, table)
    return conn


def insert_raid(store, raid_id=100, start=None):
    start = int(time.time()) + 7200 if start is None else start
    store.write('''INSERT INTO Raids
        (raid_id,channel_id,guild_id,organizer_id,name,time,roster,size)
        VALUES (?,100,1,9,'Folly',?,0,12)''', (raid_id, start))
    store.configure(1, 10, 11, 3600, 600)
    store.add_event(raid_id, store.settings(1))
    store.add_copy(raid_id, 1, 100, 100, 11)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.conn = database()
        self.addCleanup(self.conn.close)
        self.store = EventStore(self.conn)
        insert_raid(self.store, start=1000)

    def test_copy_maps_to_single_event_and_duplicate_rejected(self):
        self.store.add_copy(100, 2, 200, 201, 22)
        self.assertEqual(self.store.resolve(201), 100)
        self.assertEqual(self.store.resolve(200), 100)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.add_copy(100, 2, 202, 203, 22)

    def test_end_and_delayed_lock_boundaries(self):
        event = self.store.event(100)
        self.assertFalse(self.store.ended(event, 4599))
        self.assertTrue(self.store.ended(event, 4600))
        self.assertFalse(self.store.lock_due(event, 5199))
        self.assertTrue(self.store.lock_due(event, 5200))

    def test_tokens_rotate_and_revoke(self):
        first = self.store.share(100)
        second = self.store.share(100)
        self.assertIsNone(self.store.by_token(first))
        self.assertEqual(self.store.by_token(second)['raid_id'], 100)
        self.store.write('UPDATE SharedEvents SET share_token=NULL')
        self.assertIsNone(self.store.by_token(second))

    def test_marker_parser(self):
        key = 'aB0_' * 8
        key2 = 'zY9-' * 8
        self.assertEqual(mirror_keys(f'mirrorkey:{key}\nmirrorkey:{key}'), [key])
        self.assertEqual(mirror_keys(f'notmirrorkey:{key} mirrorkey:short mirrorkey:{key}x'), [])
        embed = discord.Embed(title='Shared Event', description=f'Join via mirrorkey:{key}')
        embed.add_field(name='Extra', value=f'mirrorkey:{key2}')
        msg = NS(content='', embeds=[embed])
        self.assertEqual(mirror_keys(msg), [key, key2])

    def test_title_uses_destination_timezone_and_truncates(self):
        # 2026-11-02 01:00 UTC is still Sunday on the Pacific coast.
        from datetime import datetime, timezone
        timestamp = int(datetime(2026, 11, 2, 1, tzinfo=timezone.utc).timestamp())
        self.assertEqual(forum_title('Folly', timestamp, 'America/Los_Angeles'), 'Sunday Folly')
        self.assertEqual(forum_title('Folly', timestamp, 'UTC'), 'Monday Folly')
        self.assertEqual(len(forum_title('x' * 200, timestamp, 'UTC')), 100)

    def test_migrations_preserve_existing_data(self):
        second = EventStore(self.conn)
        self.assertEqual(second.event(100)['name'], 'Folly')

    def test_hour_range_uses_evening_for_plain_numbers(self):
        self.assertEqual(parse_hour_range('5-10'), list(range(17, 23)))
        self.assertEqual(parse_hour_range('5pm - 10pm'), list(range(17, 23)))
        self.assertEqual(parse_hour_range('17-22'), list(range(17, 23)))
        self.assertEqual(parse_hour_range('9am-11am'), [9, 10, 11])
        with self.assertRaises(ValueError):
            parse_hour_range('10-5')
        import pytz
        from datetime import date, datetime
        hours, tz = parse_timeframe('5 to 10 pm pst', pytz.UTC)
        self.assertEqual(hours, list(range(17, 23)))
        self.assertEqual(tz.zone, 'America/Los_Angeles')
        choices = hour_choices(date(2026, 11, 13), hours, tz)
        pacific = pytz.timezone('America/Los_Angeles')
        self.assertEqual(datetime.fromtimestamp(choices[0]['starts'], pacific).hour, 17)
        self.assertEqual(datetime.fromtimestamp(choices[-1]['starts'], pacific).hour, 22)
        self.assertEqual(parse_timeframe('5pm to 10pm', pytz.UTC)[0], list(range(17, 23)))
        self.assertEqual(parse_timeframe('9am to 11am', pytz.UTC)[0], [9, 10, 11])
        self.assertIsNone(find_template('poll'))
        self.assertEqual(find_template('Garden')['name'], 'Pagru-kirít, the Garden of Corpses')
        self.assertEqual(find_template('Thrâng')['size'], 6)

    def test_poll_tie_keeps_the_first_listed_choice(self):
        self.store.add_poll(100, [
            {'name': 'Garden', 'size': 6, 'creep': 0},
            {'name': 'Caves', 'size': 3, 'creep': 0},
        ])
        self.assertTrue(self.store.poll_open(100))
        self.assertIsNone(self.store.winning_choice(100))
        self.store.replace_votes(100, 1, [0])
        self.store.replace_votes(100, 2, [1])
        self.assertEqual(self.store.winning_choice(100)['name'], 'Garden')
        self.store.replace_votes(100, 3, [1])
        self.assertEqual(self.store.winning_choice(100)['name'], 'Caves')
        self.store.replace_votes(100, 2, [0])
        self.assertEqual(self.store.winning_choice(100)['name'], 'Garden')
        self.assertEqual(
            {row['position'] for row in self.store.rows('SELECT position FROM PollVotes WHERE user_id=2')},
            {0})

    def test_outbox_snapshots_destinations(self):
        self.store.add_copy(100, 2, 200, 200, 22)
        self.store.queue_announcement(100, 'Starting soon', 9)
        self.store.add_copy(100, 3, 300, 300, 33)
        self.assertEqual({x['thread_id'] for x in self.store.pending_announcements()}, {100, 200})


class EventTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.conn = database()
        self.addCleanup(self.conn.close)
        self.channels = {}
        self.guilds = {1: NS(id=1), 2: NS(id=2)}
        self.raids = RaidCog.__new__(RaidCog)
        self.raids.conn = self.conn
        self.raids.role_names = ('Warden',)
        self.raids.creep_names = ()
        self.raids.class_emojis = []
        self.raids.slots_class_names = [('Warden',)] * 12
        self.raids.spec_emojis = []
        self.raids.emojis_dict = {'Warden': 'W'}
        self.raids.specs = ['', 'Red', 'Blue', 'Red_Blue', 'Yellow']
        self.raids.calendar_cog = NS(update_calendar=AsyncMock(), ensure_calendar_event=AsyncMock(),
            is_raid_leader=lambda member, guild: getattr(member, 'leader', False))
        self.cogs = {'RaidCog': self.raids, 'TimeCog': NS(get_server_timezone=lambda guild_id: 'UTC')}
        self.bot = NS(conn=self.conn, get_channel=lambda cid: self.channels.get(cid),
            get_guild=lambda gid: self.guilds.get(gid), get_cog=lambda name: self.cogs.get(name), add_view=Mock())
        self.cog = EventsCog(self.bot)
        self.cogs['EventsCog'] = self.cog
        self.raids.bot = self.bot
        self.raids.event_store = self.cog.store
        insert_raid(self.cog.store)
        self.cog.store.configure(2, 20, 22, 10800, 3600)
        self.thread = self.make_thread(100)
        self.channels[10]=NS(create_invite=AsyncMock(return_value=NS(url='https://discord.gg/owner')))

    def make_thread(self, thread_id):
        post = NS(edit=AsyncMock())
        thread = NS(id=thread_id, locked=False, archived=False,
            edit=AsyncMock(), fetch_message=AsyncMock(), get_partial_message=Mock(return_value=post), send=AsyncMock(return_value=NS(id=thread_id+10000)))
        self.channels[thread_id] = thread
        return thread

    async def test_poll_button_lists_every_template_within_menu_limits(self):
        early, later = poll_select_options()
        self.assertLessEqual(len(early), 25)
        self.assertLessEqual(len(later), 25)
        self.assertGreaterEqual(len(early) + len(later), 2)
        modal = PollModal(self.cog)
        self.assertEqual(len(modal.children), 5)
        menus = []
        def walk(components):
            for component in components:
                if component.get('type') == 3:
                    menus.append(component)
                if component.get('component'):
                    walk([component['component']])
                if component.get('components'):
                    walk(component['components'])
        walk(modal.to_components())
        self.assertTrue(menus)
        self.assertTrue(all('disabled' not in menu for menu in menus))
        panel = CreationView(self.cog, 'misc')
        self.assertEqual([button.label for button in panel.children[-3:]], ['Content Poll', 'Time Poll', 'My timezone'])
        created = CreateEventModal(self.cog, {'name': 'Custom'}, guild_id=1, user_id=9)
        self.assertEqual(created.aim.label, 'Aim')
        self.assertIn('server UTC', created.when.placeholder)
        self.assertIn('not set', created.when.placeholder)
        time_modal = TimePollModal(self.cog)
        self.assertEqual([child.label for child in time_modal.children], ['Title', 'Day', 'Timeframe'])
        self.assertIn('server UTC', time_modal.timeframe.placeholder)
        self.assertIn('not set', time_modal.timeframe.placeholder)
        self.assertTrue(panel.is_persistent())
        chosen = choices_from_values([early[1].value, later[0].value, early[0].value])
        self.assertEqual(chosen[0]['name'], early[0].description)
        self.assertEqual(chosen[1]['name'], early[1].description)
        self.assertEqual(len(chosen), 3)
        self.assertTrue(any(getattr(child, 'component', None) and child.component.custom_id == 'poll-tiers' for child in modal.children))

    async def test_timezone_button_saves_without_raid_leader_role(self):
        from database import select_one
        create_table(self.conn, 'timezone')
        panel = CreationView(self.cog, 'misc')
        button = panel.children[-1]
        user = NS(id=42)
        interaction = NS(user=user, guild=self.guilds[1], guild_id=1, response=NS(send_message=AsyncMock()))
        await button.callback(interaction)
        interaction.response.send_message.assert_awaited_once()
        self.assertNotIn('raid leader', interaction.response.send_message.await_args.args[0])
        view = interaction.response.send_message.await_args.kwargs['view']
        view.menu._values = ['America/Chicago']
        pick = NS(user=user, guild_id=1, response=NS(edit_message=AsyncMock(), send_message=AsyncMock()))
        await view.chosen(pick)
        self.assertEqual(select_one(self.conn, 'Timezone', ['timezone'], ['player_id'], [42]), 'America/Chicago')
        time_cog = self.bot.get_cog('TimeCog')
        time_cog.get_personal_timezone = lambda user_id: select_one(
            self.conn, 'Timezone', ['timezone'], ['player_id'], [user_id])
        created = CreateEventModal(self.cog, {'name': 'Custom'}, guild_id=1, user_id=42)
        self.assertIn('you America/Chicago', created.when.placeholder)
        from raid_cog import ConfigureModal
        settings = ConfigureModal(self.raids, 100, guild_id=1, user_id=42)
        time_field = next(child for child in settings.children if child.custom_id == 'time')
        self.assertIn('blank keeps current', time_field.placeholder)
        self.assertIn('server UTC', time_field.placeholder)
        self.assertIn('you America/Chicago', time_field.placeholder)
        view.menu._values = ['__server__']
        await view.chosen(pick)
        self.assertIsNone(select_one(self.conn, 'Timezone', ['timezone'], ['player_id'], [42]))

    async def test_startup_refreshes_the_posted_custom_card(self):
        self.cog.store.write("INSERT INTO CreationPanels VALUES (1, 777, 1, 'misc')")
        message = NS(edit=AsyncMock())
        self.channels[777] = NS(id=777, get_partial_message=Mock(return_value=message))
        await self.cog.refresh_custom_panels()
        view = message.edit.await_args.kwargs['view']
        self.assertEqual(view.children[-1].label, 'My timezone')

    async def test_private_poll_menus_acknowledge_a_selection(self):
        view = TimePollChoicesView(self.cog, 1, 'Friday', [])
        interaction = NS(response=NS(is_done=lambda: False, defer=AsyncMock()))
        await view.early.callback(interaction)
        interaction.response.defer.assert_awaited_once()

    async def test_time_poll_is_saved_without_a_tier(self):
        self.cog.store.configure(1, 10, 11, 3600, 600)
        settings = self.cog.store.settings(1)
        thread = self.make_thread(500)
        self.cog.create_origin = AsyncMock(return_value=(thread, NS(id=500), settings))
        start = int(time.time()) + 200000
        raid_id = await self.cog.create_time_poll(1, 9, 'Friday raid', [
            {'name': '5:00 PM', 'size': 0, 'creep': 0, 'starts': start},
            {'name': '6:00 PM', 'size': 0, 'creep': 0, 'starts': start + 3600},
        ], template={'name': 'Garden', 'size': 6, 'creep': 0})
        self.assertEqual(self.cog.store.event(raid_id)['tier'], '')

    async def test_same_event_can_be_offered_at_several_tiers(self):
        later = poll_select_options()[1]
        palace = next(option for option in later if option.label == 'Palace')
        garden = next(option for option in later if option.label == 'Garden')
        chosen = choices_from_values([garden.value, palace.value], ['T3', 'T2'])
        self.assertEqual([(choice['name'], choice['tier']) for choice in chosen], [
            ('Ekal-nêbi, the Fallen Palace', 'T2'),
            ('Ekal-nêbi, the Fallen Palace', 'T3'),
            ('Pagru-kirít, the Garden of Corpses', 'T2'),
            ('Pagru-kirít, the Garden of Corpses', 'T3'),
        ])
        start = int(time.time()) + 100000
        self.cog.store.write('UPDATE Raids SET time=? WHERE raid_id=100', (start,))
        self.cog.store.add_poll(100, chosen)
        await self.cog.reconcile(100, start - POLL_LEAD - 5)
        shown = self.thread.get_partial_message.return_value.edit.await_args.kwargs['embed'].fields[0].value
        self.assertIn('Ekal-nêbi, the Fallen Palace T2', shown)
        self.assertIn('Pagru-kirít, the Garden of Corpses T3', shown)
        self.cog.store.replace_votes(100, 1, [3])
        await self.cog.reconcile(100, start - POLL_LEAD)
        event = self.cog.store.event(100)
        self.assertEqual(event['name'], 'Pagru-kirít, the Garden of Corpses')
        self.assertEqual(event['tier'], 'T3')

    async def test_held_choices_keep_their_tiers(self):
        later = poll_select_options()[1]
        palace = next(option for option in later if option.label == 'Palace')
        garden = next(option for option in later if option.label == 'Garden')
        held = choices_from_values([palace.value, garden.value], ['T2', 'T3'])
        start = int(time.time()) + 200000
        self.cog.store.write('UPDATE Raids SET time=? WHERE raid_id=100', (start,))
        self.cog.store.add_poll(100, [
            {'name': '5:00 PM', 'size': 0, 'creep': 0, 'starts': start},
            {'name': '6:00 PM', 'size': 0, 'creep': 0, 'starts': start + 3600},
        ], kind='time', closes_at=int(time.time()) - 1, held=held)
        self.cog.store.replace_votes(100, 4, [0])
        await self.cog.reconcile(100, time.time())
        self.assertEqual(
            [(choice['name'], choice['tier']) for choice in self.cog.store.poll_choices(100)],
            [(choice['name'], choice['tier']) for choice in held])

    async def test_poll_converts_winner_into_the_same_signup(self):
        start = int(time.time()) + 100000
        self.cog.store.write('UPDATE Raids SET time=? WHERE raid_id=100', (start,))
        self.cog.store.add_poll(100, [
            {'name': 'Pagru-kirít, the Garden of Corpses', 'size': 6, 'creep': 0},
            {'name': 'The Treasure Caves of Hurum Kâna', 'size': 3, 'creep': 0},
        ])
        self.cog.store.replace_votes(100, 1, [0])
        self.cog.store.replace_votes(100, 2, [0, 1])
        await self.cog.reconcile(100, start - POLL_LEAD - 5)
        self.assertTrue(self.cog.store.poll_open(100))
        self.assertIsNone(self.cog.store.event(100)['share_token'])
        edited = self.thread.get_partial_message.return_value.edit.await_args.kwargs
        self.assertNotIn('mirrorkey', edited['embed'].description)
        self.assertIn('Garden', edited['embed'].fields[0].value)
        await self.cog.reconcile(100, start - POLL_LEAD)
        event = self.cog.store.event(100)
        self.assertEqual(event['name'], 'Pagru-kirít, the Garden of Corpses')
        self.assertEqual(event['size'], 6)
        self.assertFalse(self.cog.store.poll_open(100))
        self.assertTrue(event['share_token'])
        view = self.thread.get_partial_message.return_value.edit.await_args.kwargs['view']
        self.assertIsInstance(view, RaidView)

    async def test_poll_without_votes_is_cancelled_and_not_mirrored(self):
        from network_cog import NetworkCog
        start = int(time.time()) + 100000
        self.cog.store.write('UPDATE Raids SET time=? WHERE raid_id=100', (start,))
        self.cog.store.add_poll(100, [
            {'name': 'Garden', 'size': 6, 'creep': 0},
            {'name': 'Caves', 'size': 3, 'creep': 0},
        ])
        self.channels[800] = NS(id=800, send=AsyncMock(return_value=NS(id=801)))
        self.cog.store.write('INSERT INTO NetworkSettings VALUES (1,800)')
        await self.cog.reconcile(100, start - POLL_LEAD)
        await NetworkCog(self.bot).tick()
        event = self.cog.store.event(100)
        self.assertTrue(event['cancelled'])
        self.assertIsNone(event['share_token'])
        self.assertFalse(self.cog.store.poll_open(100))
        self.channels[800].send.assert_not_awaited()
        description = self.thread.get_partial_message.return_value.edit.await_args.kwargs['embeds'][0].description
        self.assertIn('no votes', description)

    async def test_poll_announcement_has_no_mirror_code_until_conversion(self):
        from network_cog import NetworkCog
        start = int(time.time()) + 100000
        self.cog.store.write('UPDATE Raids SET time=? WHERE raid_id=100', (start,))
        self.cog.store.add_poll(100, [
            {'name': 'Garden', 'size': 6, 'creep': 0},
            {'name': 'Caves', 'size': 3, 'creep': 0},
        ])
        self.cog.store.replace_votes(100, 5, [0])
        self.channels[800] = NS(id=800, send=AsyncMock(return_value=NS(id=801)))
        self.cog.store.write('INSERT INTO NetworkSettings VALUES (1,800)')
        network = NetworkCog(self.bot)
        await self.cog.deliver_poll_announcements()
        await network.tick()
        self.assertEqual(self.channels[800].send.await_count, 1)
        self.assertNotIn('mirrorkey', self.channels[800].send.call_args.args[0])
        self.assertIn('raid poll', self.channels[800].send.call_args.args[0])
        self.assertIsNone(self.cog.store.event(100)['share_token'])
        await self.cog.reconcile(100, start - POLL_LEAD)
        self.cogs['NetworkCog'] = network
        self.assertEqual(await self.cog.announce_event(100), 'Announcement sent.')
        self.assertEqual(self.channels[800].send.await_count, 2)
        self.assertIn('mirrorkey', self.channels[800].send.call_args.args[0])

    async def test_time_poll_becomes_the_named_event(self):
        start = int(time.time()) + 100000
        self.cog.store.write('UPDATE Raids SET time=? WHERE raid_id=100', (start,))
        self.cog.store.add_poll(100, [
            {'name': '5:00 PM', 'size': 0, 'creep': 0, 'starts': start},
            {'name': '6:00 PM', 'size': 0, 'creep': 0, 'starts': start + 3600},
        ], kind='time', closes_at=int(time.time()) - 1, template={'name': 'Garden', 'size': 6, 'creep': 0})
        self.cog.store.replace_votes(100, 1, [0])
        self.cog.store.replace_votes(100, 2, [0])
        self.cog.store.replace_votes(100, 3, [1])
        self.channels[800] = NS(id=800, send=AsyncMock(return_value=NS(id=801)))
        self.cog.store.write('INSERT INTO NetworkSettings VALUES (1,800)')
        from network_cog import NetworkCog
        network = NetworkCog(self.bot)
        network.invite_check_at = time.time() + 3600
        await self.cog.deliver_poll_announcements()
        await network.tick()
        self.assertNotIn('mirrorkey', self.channels[800].send.call_args.args[0])
        self.assertIn(f'<t:{start}:t>', self.channels[800].send.call_args.args[0])
        self.conn.execute("INSERT INTO Players(raid_id,player_id,byname,timestamp,unavailable,Warden) VALUES (100,99,'Bob',1,0,1)")
        await self.cog.reconcile(100, time.time())
        notice = self.thread.send.await_args.args[0]
        self.assertIn('<@1>', notice)
        self.assertIn('<@2>', notice)
        self.assertIn('<@3>', notice)
        self.assertNotIn('<@99>', notice)
        self.assertIn('You voted in the last poll', notice)
        self.assertIn('this event', notice)
        self.assertIn('Garden', notice)
        self.assertIn('Please sign up', notice)
        event = self.cog.store.event(100)
        self.assertEqual(event['name'], 'Garden')
        self.assertEqual(event['size'], 6)
        self.assertEqual(int(event['time']), start)
        self.assertFalse(self.cog.store.poll_open(100))
        self.assertTrue(event['share_token'])
        self.cogs['NetworkCog'] = network
        self.assertEqual(await self.cog.announce_event(100), 'Announcement sent.')
        self.assertIn('mirrorkey', self.channels[800].send.call_args.args[0])

    async def test_time_poll_becomes_content_poll_before_the_event(self):
        from network_cog import NetworkCog
        start = int(time.time()) + 200000
        self.cog.store.write('UPDATE Raids SET time=? WHERE raid_id=100', (start,))
        self.cog.store.add_poll(100, [
            {'name': '5:00 PM', 'size': 0, 'creep': 0, 'starts': start},
            {'name': '6:00 PM', 'size': 0, 'creep': 0, 'starts': start + 3600},
        ], kind='time', closes_at=int(time.time()) - 1, held=[
            {'name': 'Garden', 'size': 6, 'creep': 0},
            {'name': 'Caves', 'size': 3, 'creep': 0},
        ])
        self.cog.store.replace_votes(100, 4, [1])
        self.channels[800] = NS(id=800, send=AsyncMock(return_value=NS(id=801)))
        self.cog.store.write('INSERT INTO NetworkSettings VALUES (1,800)')
        network = NetworkCog(self.bot)
        network.invite_check_at = time.time() + 3600
        await self.cog.deliver_poll_announcements()
        self.conn.execute("INSERT INTO Players(raid_id,player_id,byname,timestamp,unavailable,Warden) VALUES (100,99,'Bob',1,0,1)")
        await self.cog.reconcile(100, time.time())
        notice = self.thread.send.await_args.args[0]
        self.assertIn('<@4>', notice)
        self.assertNotIn('<@99>', notice)
        self.assertIn('You voted in the last poll', notice)
        self.assertIn('this poll', notice)
        self.assertIn('Please vote', notice)
        poll = self.cog.store.poll_row(100)
        self.assertEqual(poll['kind'], 'content')
        self.assertFalse(poll['resolved'])
        self.assertEqual([choice['name'] for choice in self.cog.store.poll_choices(100)], ['Garden', 'Caves'])
        self.assertEqual(int(self.cog.store.event(100)['time']), start + 3600)
        self.assertIsNone(self.cog.store.event(100)['share_token'])
        await self.cog.deliver_poll_announcements()
        self.assertEqual(self.channels[800].send.await_count, 2)
        self.assertNotIn('mirrorkey', self.channels[800].send.call_args.args[0])
        self.cog.store.replace_votes(100, 4, [0])
        self.thread.send.reset_mock()
        await self.cog.reconcile(100, start + 3600 - POLL_LEAD)
        notice = self.thread.send.await_args.args[0]
        self.assertIn('<@4>', notice)
        self.assertIn('this event', notice)
        self.assertIn('Garden', notice)
        self.assertIn('Please sign up', notice)
        event = self.cog.store.event(100)
        self.assertEqual(event['name'], 'Garden')
        self.assertTrue(event['share_token'])
        self.cogs['NetworkCog'] = network
        self.assertEqual(await self.cog.announce_event(100), 'Announcement sent.')
        self.assertIn('mirrorkey', self.channels[800].send.call_args.args[0])

    async def test_open_time_poll_stays_off_the_calendar(self):
        start = int(time.time()) + 100000
        self.cog.store.write('UPDATE Raids SET time=? WHERE raid_id=100', (start,))
        self.cog.store.add_poll(100, [
            {'name': '5:00 PM', 'size': 0, 'creep': 0, 'starts': start},
            {'name': '6:00 PM', 'size': 0, 'creep': 0, 'starts': start + 3600},
        ], kind='time', closes_at=start, template={'name': 'Garden', 'size': 6, 'creep': 0})
        calendar = CalendarCog(self.bot)
        self.assertNotIn(100, [row[1] for row in calendar._calendar_raids(1)])
        embeds = calendar.calendar_embeds(1)
        self.assertEqual([embed.title for embed in embeds], ['Server links', 'Open polls', 'Scheduled runs:'])
        self.assertIn('/1/100/100', embeds[1].description)
        self.assertIn('time poll', embeds[1].description)
        self.assertNotIn('/1/100/100', ''.join(field.value for field in embeds[-1].fields))

    async def test_content_poll_is_listed_as_a_poll_and_on_the_schedule(self):
        start = int(time.time()) + 100000
        self.cog.store.write('UPDATE Raids SET name=?, time=? WHERE raid_id=100', ('Friday poll', start))
        self.cog.store.add_poll(100, [
            {'name': 'Garden', 'size': 6, 'creep': 0},
            {'name': 'Caves', 'size': 3, 'creep': 0},
        ])
        self.cog.store.add_copy(100, 2, 200, 201, 22)
        calendar = CalendarCog(self.bot)
        embeds = calendar.calendar_embeds(2)
        self.assertEqual([embed.title for embed in embeds], ['Server links', 'Open polls', 'Scheduled runs:'])
        self.assertIn('/2/200/201', embeds[1].description)
        self.assertIn(f'<t:{start}:f>', embeds[1].description)
        runs = ''.join(field.value for field in embeds[-1].fields)
        self.assertIn('Friday poll (poll)', runs)
        self.assertIn('/2/200/201', runs)

    async def test_missing_cards_are_posted_into_an_existing_panel_channel(self):
        from network_cog import NetworkCog
        self.cog.store.write("INSERT INTO CreationPanels VALUES (1, 777, 1, 'misc')")
        sent = []

        async def send(*args, **kwargs):
            sent.append(kwargs['embed'].title)
            return NS(id=7000 + len(sent))

        self.channels[777] = NS(id=777, send=AsyncMock(side_effect=send),
                                get_partial_message=Mock(return_value=NS(delete=AsyncMock())))
        await NetworkCog(self.bot).post_missing_panels()
        self.assertIn('Seasonal & PvMP', sent)
        self.assertNotIn('Custom', sent)

    async def test_persistent_creation_buttons(self):
        panel = CreationView(self.cog, 'cluster')
        self.assertTrue(panel.is_persistent())
        self.assertEqual([button.label for button in panel.children], ['Folly', 'Wailing Hold', 'Palace', 'Garden', 'Hunter Dailies', 'SI Farm', 'Treasure Caves (3m)'])

    async def test_duplicate_concurrent_sync_creates_one_post(self):
        token = self.cog.store.share(100)
        target = self.make_thread(200)
        forum = NS(create_thread=AsyncMock(return_value=NS(thread=target, message=NS(id=200))))
        self.cog.validate_destinations = AsyncMock(return_value=forum)
        results = await asyncio.gather(self.cog.sync_event(2, token), self.cog.sync_event(2, token))
        self.assertEqual(sorted(created for _, created in results), [False, True])
        forum.create_thread.assert_awaited_once()
        self.assertEqual(self.cog.store.resolve(200), 100)
        self.assertEqual(len(self.cog.store.copies(100)), 2)

    async def test_leader_controls_require_source_role_without_owner_or_admin_bypass(self):
        self.cog.store.write('INSERT OR REPLACE INTO Settings(guild_id,raid_leader) VALUES (1,77)')
        member = NS(id=9, roles=[], guild_permissions=NS(administrator=True))
        stale = NS(id=9, roles=[])
        self.guilds[1].get_member = Mock(return_value=stale)
        self.guilds[1].fetch_member = AsyncMock(return_value=member)
        self.assertFalse(await self.raids.has_raid_leader_role(member, self.guilds[2], 100))
        member.roles = [NS(id=88)]
        self.assertFalse(await self.raids.has_raid_leader_role(member, self.guilds[2], 100))
        member.roles = [NS(id=77)]
        self.assertTrue(await self.raids.has_raid_leader_role(member, self.guilds[2], 100))
        self.guilds[1].fetch_member.reset_mock()
        clicker = NS(id=9, guild=self.guilds[1], roles=[NS(id=77)])
        self.assertTrue(await self.raids.has_raid_leader_role(clicker, self.guilds[1], 100))
        self.guilds[1].fetch_member.assert_not_awaited()
        self.cog.store.write('UPDATE Settings SET raid_leader=NULL WHERE guild_id=1')
        self.assertTrue(await self.raids.has_raid_leader_role(member, self.guilds[1], 100))
        self.cog.store.write('UPDATE Settings SET raid_leader=77 WHERE guild_id=1')
        self.guilds[1].get_role = lambda role_id: None
        member.roles = []
        self.assertTrue(await self.raids.has_raid_leader_role(member, self.guilds[1], 100))
        from calendar_cog import CalendarCog
        calendar = CalendarCog.__new__(CalendarCog)
        calendar.conn = self.conn
        plain = NS(id=3, roles=[], guild_permissions=NS(administrator=False))
        self.assertTrue(calendar.is_raid_leader(plain, self.guilds[1]))
        self.guilds[1].get_role = lambda role_id: NS(id=role_id)
        self.assertFalse(calendar.is_raid_leader(plain, self.guilds[1]))
        plain.roles = [NS(id=77)]
        self.assertTrue(calendar.is_raid_leader(plain, self.guilds[1]))

    async def test_button_rows_order_and_denied_leader_callbacks(self):
        self.raids.class_emojis = [discord.PartialEmoji(name=f'Class{n}',id=123456789012345678+n) for n in range(12)]
        view = RaidView(self.raids, planner_url='https://nayberhq.github.io/vanguard-raid-planner/')
        self.assertEqual([c.custom_id for c in view.children if c.row==0], ['raid_view:settings','raid_view:import','raid_view:vanguard','raid_view:poll','raid_view:announce'])
        self.assertEqual([c.custom_id for c in view.children if c.row==1], ['raid_view:check','raid_view:cancel','raid_view:profile'])
        self.assertNotIn('raid_view:select', [c.custom_id for c in view.children])
        self.assertNotIn('raid_view:refresh', [c.custom_id for c in view.children])
        self.assertNotIn('raid_view:activity', [c.custom_id for c in view.children])
        self.assertEqual([len([c for c in view.children if c.row==row]) for row in range(5)], [5,3,4,4,4])
        self.assertEqual(str(next(c for c in view.children if c.custom_id=='raid_view:poll').emoji), '\U0001F5F3')
        self.assertEqual(str(next(c for c in view.children if c.custom_id=='raid_view:announce').emoji), '\U0001F4E3')
        self.assertEqual(str(next(c for c in view.children if c.custom_id=='raid_view:profile').emoji), '\U0001F464')
        for cid in ('raid_view:vanguard','raid_view:import'):
            self.assertEqual(next(c for c in view.children if c.custom_id==cid).style, discord.ButtonStyle.primary)

        self.raids.has_raid_leader_role = AsyncMock(return_value=False)
        i=NS(user=NS(id=9),guild=self.guilds[1],message=NS(id=100),response=NS(send_message=AsyncMock(),send_modal=AsyncMock(),defer=AsyncMock()))
        for cid in ('raid_view:settings','raid_view:import'):
            i.response.send_message.reset_mock()
            await next(c for c in view.children if c.custom_id==cid).callback(i)
            i.response.send_message.assert_awaited_once()
        i.response.send_message.reset_mock()
        await next(c for c in view.children if c.custom_id=='raid_view:vanguard').callback(i)
        self.assertIn('unavailable', i.response.send_message.await_args.args[0])
        i.response.send_modal.assert_not_awaited()
        from raid_cog import ConfigureModal
        self.cog.store.write("UPDATE Raids SET boss=? WHERE raid_id=100", ("Line one\nLine two",))
        opened = ConfigureModal(self.raids, 100)
        aim = next(child for child in opened.children if child.custom_id == 'boss')
        self.assertEqual(aim.style, discord.TextStyle.paragraph)
        self.assertEqual(opened.to_dict()['components'][2]['components'][0]['value'], "Line one\nLine two")
        i.response.defer.assert_not_awaited()
        modal=NS(raid_cog=self.raids,raid_id=100)
        i.response.send_message.reset_mock()
        await ConfigureModal.on_submit(modal,i)
        i.response.send_message.assert_awaited_once()


    async def test_signup_and_cancel_from_mirror_use_canonical_roster(self):
        self.cog.store.add_copy(100, 2, 200, 200, 22)
        self.make_thread(200)
        view = RaidView(self.raids)
        role = NS(id=80, name='Warden')
        user = NS(id=99, roles=[role], display_name='Remote Warden', mention='<@99>')
        interaction = NS(message=NS(id=200), user=user,
            guild=NS(id=2, roles=[role]), channel=self.channels[200],
            response=NS(send_message=AsyncMock(), defer=AsyncMock()))
        interaction.channel = public_thread(200)
        await view.sign_up_class(interaction, 'Warden')
        assert_silent_follow(self, interaction.channel, user)
        interaction.channel.send.reset_mock()
        await view.sign_up_class(interaction, 'Champion')
        interaction.channel.send.assert_not_awaited()
        rows = self.conn.execute('SELECT raid_id,player_id,Warden,Champion FROM Players').fetchall()
        self.assertEqual(rows, [(100, 99, 1, 1)])
        for thread_id in (100, 200):
            self.channels[thread_id].get_partial_message.return_value.edit.assert_awaited()
        await view.sign_up_cancel(interaction)
        interaction.channel.remove_user.assert_not_called()
        self.assertEqual(self.conn.execute('SELECT count(*) FROM Players').fetchone()[0], 0)

    async def test_partner_admin_cannot_edit_source_event(self):
        self.cog.store.add_copy(100, 2, 200, 200, 22)
        self.guilds[1].get_member = lambda uid: NS(id=uid, leader=True)
        self.guilds[1].fetch_member = AsyncMock(return_value=NS(id=88, leader=False, roles=[]))
        user = NS(id=88, guild_permissions=NS(administrator=True))
        interaction = NS(user=user, guild=self.guilds[2])
        self.assertFalse(await self.cog.can_manage(interaction, 100))
        self.assertFalse(await self.raids.has_raid_permission(user, self.guilds[2], 200))

    async def test_ended_event_rejects_signup(self):
        self.cog.store.write('UPDATE Raids SET time=?', (int(time.time())-4000,))
        interaction = NS(message=NS(id=100), guild=NS(id=1), response=NS(send_message=AsyncMock()))
        self.assertFalse(await self.raids.check_signup(interaction))
        interaction.response.send_message.assert_awaited_once()

    async def test_voice_created_hour_before_start_then_locked_after_delay(self):
        now = int(time.time())
        self.cog.store.write('UPDATE Raids SET time=?', (now,))
        voice = NS(id=500, name='event-100', members=[NS(id=99)], delete=AsyncMock(), edit=AsyncMock())
        self.channels[500] = voice
        category = Mock(spec=discord.CategoryChannel)
        category.voice_channels = []
        category.guild = self.guilds[1]
        self.channels[11] = category
        self.guilds[1].create_voice_channel = AsyncMock(return_value=voice)
        await self.cog.reconcile(100, now-3601)
        self.guilds[1].create_voice_channel.assert_not_awaited()
        await self.cog.reconcile(100, now-3600)
        self.guilds[1].create_voice_channel.assert_awaited_once()
        await self.cog.reconcile(100, now-1)
        voice.delete.assert_not_awaited()
        await self.cog.reconcile(100, now)
        await self.cog.reconcile(100, now+1)
        self.guilds[1].create_voice_channel.assert_awaited_once()
        await self.cog.reconcile(100, now+3600)
        voice.delete.assert_not_awaited()
        self.assertFalse(self.cog.store.copies(100)[0]['locked'])
        await self.cog.reconcile(100, now+4200)
        self.assertTrue(self.cog.store.copies(100)[0]['locked'])
        voice.members = []
        await self.cog.reconcile(100, now+4201)
        voice.delete.assert_awaited_once()
        self.assertIsNone(self.cog.store.copies(100)[0]['voice_id'])

    async def test_posting_an_event_does_not_require_a_voice_category(self):
        forum = Mock(spec=discord.ForumChannel)
        forum.guild = NS(id=1, me=NS())
        forum.flags = NS(require_tag=False)
        forum.permissions_for = lambda _member: NS(
            view_channel=True, send_messages=True, send_messages_in_threads=True,
            embed_links=True, read_message_history=True, manage_threads=True,
        )
        thread = self.make_thread(900)
        forum.create_thread = AsyncMock(return_value=NS(thread=thread, message=NS(id=901)))
        self.channels[10] = forum
        self.cog.store.configure(1, 10, 0, 3600, 600)
        checked = await self.cog.validate_destinations(self.cog.store.settings(1))
        self.assertIs(checked, forum)
        self.cog.store.configure(1, 10, 404, 3600, 600)
        origin = await self.cog.create_origin(1, 'Folly', 'T2', int(time.time()) + 3600)
        self.assertIsNotNone(origin)
        self.assertEqual(origin[2]['voice_category_id'], 404)

    async def test_unset_voice_category_skips_creation_and_the_event_link(self):
        now = int(time.time())
        self.cog.store.write('UPDATE Raids SET time=?', (now,))
        self.cog.store.write('UPDATE EventCopies SET voice_category_id=0 WHERE guild_id=1')
        self.guilds[1].create_voice_channel = AsyncMock()
        await self.cog.reconcile(100, now)
        self.guilds[1].create_voice_channel.assert_not_awaited()
        embed = self.thread.get_partial_message.return_value.edit.call_args.kwargs['embeds'][0]
        self.assertNotIn('Event voice channel', [field.name for field in embed.fields])
        self.assertIsNone(self.cog.store.copies(100)[0]['voice_id'])

    async def test_mirrors_link_owner_voice_and_invite_without_creating_voice(self):
        now=int(time.time())
        self.cog.store.write('UPDATE Raids SET time=?',(now,))
        self.cog.store.add_copy(100,2,200,200,0)
        mirror=self.make_thread(200)
        voice=NS(id=500,members=[],delete=AsyncMock(),edit=AsyncMock())
        category = Mock(spec=discord.CategoryChannel)
        category.voice_channels = []
        category.guild = self.guilds[1]
        self.channels[500] = voice
        self.channels[11] = category
        self.guilds[1].create_voice_channel=AsyncMock(return_value=voice)
        self.guilds[2].create_voice_channel=AsyncMock()
        await self.cog.reconcile(100,now)
        self.guilds[1].create_voice_channel.assert_awaited_once()
        self.guilds[2].create_voice_channel.assert_not_awaited()
        embed=mirror.get_partial_message.return_value.edit.call_args.kwargs['embeds'][0]
        values=[f.value for f in embed.fields]
        self.assertIn('https://discord.com/channels/1/500',values)
        self.assertIn('https://discord.gg/owner',values)
        self.assertIsNone(self.cog.store.copies(100)[1]['voice_id'])

    async def test_old_mirror_voice_waits_until_empty_then_retires(self):
        self.cog.store.add_copy(100,2,200,200,22);self.make_thread(200)
        self.cog.store.write('UPDATE EventCopies SET voice_id=600 WHERE guild_id=2')
        voice=NS(id=600,members=[NS(id=99)],delete=AsyncMock(),edit=AsyncMock())
        self.channels[600]=voice
        await self.cog.reconcile(100)
        voice.delete.assert_not_awaited()
        voice.members=[]
        await self.cog.reconcile(100)
        voice.delete.assert_awaited_once()
        self.assertIsNone(self.cog.store.copies(100)[1]['voice_id'])

    async def test_restart_after_end_does_not_create_voice(self):
        self.guilds[1].create_voice_channel = AsyncMock()
        self.cog.store.write('UPDATE Raids SET time=?', (int(time.time())-5000,))
        await self.cog.reconcile(100)
        self.guilds[1].create_voice_channel.assert_not_awaited()
        self.assertTrue(self.cog.store.copies(100)[0]['locked'])

    async def test_announcement_failure_does_not_block_other_servers(self):
        self.cog.store.add_copy(100, 2, 200, 200, 22)
        other = self.make_thread(200)
        self.thread.send.side_effect = forbidden()
        self.cog.store.queue_announcement(100, 'Hello', 9)
        with self.assertLogs('events_cog', level='ERROR'):
            await self.cog.deliver_announcements()
        other.send.assert_awaited_once()
        self.assertEqual(len(self.cog.store.pending_announcements()), 1)
        self.thread.send.side_effect = None
        await asyncio.gather(self.cog.deliver_announcements(), self.cog.deliver_announcements())
        self.assertEqual(other.send.await_count, 1)
        self.assertEqual(self.cog.store.pending_announcements(), [])

    async def test_watcher_cursor_retries_network_failure(self):
        self.cog.store.write('UPDATE EventSettings SET watch_sync=1 WHERE guild_id=2')
        key = self.cog.store.share(100)
        self.cog.store.write('INSERT INTO EventWatches VALUES (2,900,0)')
        messages = [NS(id=1, content='no marker'), NS(id=2, content=f'mirrorkey:{key}')]
        async def history(*, limit, oldest_first, after):
            for message in messages:
                if message.id > after.id:
                    yield message
        self.channels[900] = NS(history=history)
        self.cog.sync_event = AsyncMock(side_effect=forbidden())
        await self.cog.scan_watches()
        self.assertEqual(self.cog.store.one('SELECT * FROM EventWatches')['last_message_id'], 2)
        self.assertEqual(len(self.cog.store.rows('SELECT * FROM WatchFailures')),1)
        self.cog.sync_event.side_effect = None
        from network_cog import NetworkCog
        await NetworkCog(self.bot).tick()
        self.assertEqual(self.cog.store.rows('SELECT * FROM WatchFailures'),[])
        await self.cog.scan_watches()
        self.assertEqual(self.cog.store.one('SELECT * FROM EventWatches')['last_message_id'], 2)
        self.cog.sync_event.assert_awaited_with(2, key)
        count = self.cog.sync_event.await_count
        await self.cog.scan_watches()
        self.assertEqual(self.cog.sync_event.await_count, count)

    async def test_fixable_watch_setup_failure_is_durable(self):
        self.cog.store.write('UPDATE EventSettings SET watch_sync=1 WHERE guild_id=2')
        key=self.cog.store.share(100)
        self.cog.store.write('INSERT INTO EventWatches VALUES (2,900,0)')
        async def history(**kwargs):
            if kwargs['after'].id<1:yield NS(id=1,content='mirrorkey:'+key)
        self.channels[900]=NS(history=history)
        self.cog.sync_event=AsyncMock(side_effect=ValueError('Configure forum'))
        await self.cog.scan_watches()
        self.assertEqual(len(self.cog.store.rows('SELECT * FROM WatchFailures')),1)
        from network_cog import NetworkCog
        await NetworkCog(self.bot).tick()
        self.assertEqual(len(self.cog.store.rows('SELECT * FROM WatchFailures')),1)
        self.cog.sync_event.side_effect=None
        await NetworkCog(self.bot).tick()
        self.assertEqual(self.cog.store.rows('SELECT * FROM WatchFailures'),[])

    async def test_push_publishes_once_and_only_discovery(self):
        from network_cog import NetworkCog
        self.channels[800]=NS(id=800,send=AsyncMock(return_value=NS(id=801)))
        self.cog.store.write('INSERT INTO NetworkSettings VALUES (1,800)')
        network=NetworkCog(self.bot)
        self.cogs['NetworkCog'] = network
        await network.tick();await network.tick()
        self.channels[800].send.assert_not_awaited()
        self.assertEqual(await self.cog.announce_event(100), 'Announcement sent.')
        self.assertIn('mirrorkey:',self.channels[800].send.call_args.args[0])
        self.cog.store.touch(100)
        self.assertEqual(await self.cog.announce_event(100), 'This event was already announced.')
        self.channels[800].send.assert_awaited_once()

    async def test_announcement_draft_waits_for_manual_publish(self):
        from network_cog import NetworkCog
        self.cog.store.write('UPDATE EventSettings SET watch_sync=1 WHERE guild_id=2')
        key=self.cog.store.share(100)
        self.cog.store.write('INSERT INTO EventWatches VALUES (2,900,0)')
        message=NS(id=1,content='mirrorkey:'+key,flags=NS(crossposted=False))
        async def history(**kwargs):
            if kwargs['after'].id<1:yield message
        channel=Mock(spec=discord.TextChannel)
        channel.is_news.return_value=True
        channel.history=history
        channel.fetch_message=AsyncMock(return_value=message)
        self.channels[900]=channel
        self.cog.sync_event=AsyncMock()
        await self.cog.scan_watches()
        self.cog.sync_event.assert_not_awaited()
        self.assertEqual(len(self.cog.store.rows('SELECT * FROM PendingPublications')),1)
        await NetworkCog(self.bot).tick()
        self.cog.sync_event.assert_not_awaited()
        message.flags.crossposted=True
        # Fresh cog simulates restart: pending publication lives in the database.
        await NetworkCog(self.bot).tick()
        self.cog.sync_event.assert_awaited_once_with(2,key)
        self.assertEqual(self.cog.store.rows('SELECT * FROM PendingPublications'),[])

    async def test_network_push_never_crossposts(self):
        from network_cog import NetworkCog
        message=NS(id=801,publish=AsyncMock())
        self.channels[800]=NS(id=800,send=AsyncMock(return_value=message))
        self.cog.store.write('INSERT INTO NetworkSettings VALUES (1,800)')
        self.cogs['NetworkCog'] = NetworkCog(self.bot)
        self.assertEqual(await self.cog.announce_event(100), 'Announcement sent.')
        self.channels[800].send.assert_awaited_once()
        message.publish.assert_not_awaited()

    async def test_blocked_server_cannot_resync(self):
        from event_store import InvalidShare
        self.cog.store.write('INSERT INTO EventBlocks VALUES (100,2)')
        with self.assertRaises(InvalidShare):await self.cog.sync_event(2,self.cog.store.share(100))

    async def test_missing_mirror_is_recreated(self):
        self.cog.store.add_copy(100,2,200,200,22)
        old=self.make_thread(200)
        old.fetch_message.side_effect=discord.NotFound(NS(status=404,reason='Not Found'),'missing')
        new=self.make_thread(201)
        forum=NS(create_thread=AsyncMock(return_value=NS(thread=new,message=NS(id=201))))
        self.cog.validate_destinations=AsyncMock(return_value=forum)
        thread,created=await self.cog.sync_event(2,self.cog.store.share(100))
        self.assertEqual(thread,201)
        self.assertTrue(created)
        self.assertEqual(len(self.cog.store.copies(100)),2)
        self.assertEqual(self.cog.store.resolve(201),100)

    async def test_inline_signup_saves_spec_and_canonical_player(self):
        from signup_picker import SignupPicker
        picker=SignupPicker(self.raids,100,99,'Warden');picker.spec=2
        user=NS(id=99,display_name='Warden',roles=[],mention='<@99>')
        i=NS(user=user,guild=NS(id=2),channel=self.thread,response=NS(edit_message=AsyncMock(),send_message=AsyncMock()))
        i.channel = public_thread(100)
        await picker.submit.callback(i)
        assert_silent_follow(self, i.channel, user)
        i.response.edit_message.assert_awaited_once()
        i.channel.send.reset_mock()
        await picker.submit.callback(i)
        i.channel.send.assert_not_awaited()
        self.assertEqual(self.cog.store.one('SELECT raid_id,player_id,Warden FROM Players'),dict(raid_id=100,player_id=99,Warden=1))
        saved_spec = self.conn.execute('SELECT Warden FROM Specs WHERE player_id=99').fetchone()[0]
        for tier_idx in range(5):
            self.assertEqual((saved_spec >> (tier_idx * 3)) & 0b111, 2)

    async def test_saved_specs_auto_apply_on_signup_from_any_synced_server(self):
        self.cog.store.write("UPDATE Raids SET tier='T3' WHERE raid_id=100")
        self.cog.store.add_copy(100, 2, 200, 200, 22)
        self.make_thread(200)
        # Save Red+Blue (0b011 = 3) across all tiers for user 777 by Discord user ID
        all_tiers_val = 3 * (1 + 8 + 64 + 512 + 4096)
        self.conn.execute('INSERT INTO Specs (player_id, Warden) VALUES (?, ?)', (777, all_tiers_val))
        self.conn.commit()
        view = RaidView(self.raids)
        user = NS(id=777, roles=[], display_name='CrossServerWarden', mention='<@777>')
        interaction = NS(
            message=NS(id=200),
            user=user,
            guild=NS(id=2, roles=[]),
            channel=self.channels[200],
            response=NS(send_message=AsyncMock(), defer=AsyncMock()),
        )
        interaction.channel = public_thread(200)
        await view.sign_up_all(interaction)
        assert_silent_follow(self, interaction.channel, user)
        # Should NOT prompt with SignupPicker; should immediately sign up on canonical raid 100
        self.assertIsNone(interaction.response.send_message.call_args.kwargs.get('view'))
        self.assertEqual(
            self.cog.store.one('SELECT raid_id,player_id,Warden FROM Players WHERE player_id=777'),
            dict(raid_id=100, player_id=777, Warden=1),
        )

    async def test_calendar_includes_mirror_and_omits_ended_events(self):
        self.cog.store.add_copy(100, 2, 200, 200, 22)
        calendar = CalendarCog(self.bot)
        runs = calendar.calendar_embeds(2)[-1]
        self.assertEqual(len(runs.fields), 1)
        self.assertIn('/2/200/200', runs.fields[0].value)
        self.cog.store.write('UPDATE Raids SET time=?', (int(time.time())-5000,))
        self.assertEqual(len(calendar.calendar_embeds(2)[-1].fields), 0)

    def test_spec_icon_fallbacks(self):
        self.raids.specs = ['', 'Red', 'Blue', 'Red_Blue', 'Yellow', 'Red_Yellow', 'Blue_Yellow', 'Triple']
        self.raids.emojis_dict = {'Warden': 'W', 'Warden_Red': 'R', 'Warden_Blue': 'B'}
        self.assertEqual(self.raids.spec_icon('Warden', 0b011), 'RB')
        self.raids.emojis_dict['Warden_Red_Blue'] = 'RB2'
        self.assertEqual(self.raids.spec_icon('Warden', 0b011), 'RB2')
        self.raids.emojis_dict = {'Warden': 'W'}
        self.assertEqual(self.raids.spec_icon('Warden', 0b011), 'W')

    def test_untiered_roster_uses_specs_from_any_tier(self):
        self.raids.specs = ['', 'Red', 'Blue', 'Red_Blue', 'Yellow', 'Red_Yellow', 'Blue_Yellow', 'Triple']
        self.raids.emojis_dict = {'Warden': 'W', 'Warden_Red': 'R', 'Warden_Blue': 'B'}
        self.conn.execute("INSERT INTO Players(raid_id,player_id,byname,timestamp,unavailable,Warden) VALUES (100,99,'Bob',1,0,1)")
        self.conn.execute('INSERT INTO Specs(player_id,Warden) VALUES (99,?)', (2 << 3,))
        self.assertIn('Bob B', ''.join(self.raids.build_raid_players(100)))
        self.conn.execute('UPDATE Specs SET Warden=? WHERE player_id=99', (1 | (2 << 6),))
        self.assertIn('Bob RB', ''.join(self.raids.build_raid_players(100)))
        self.conn.execute("UPDATE Raids SET tier='T2' WHERE raid_id=100")
        self.assertIn('Bob W', ''.join(self.raids.build_raid_players(100)))

    async def test_calendar_groups_runs_by_server_day(self):
        calendar = CalendarCog(self.bot)
        base = int(time.time()) + 86400 * 3
        base -= base % 86400
        raids = [
            (10, 1, 'Folly', 'T1', base + 3600, 1),
            (11, 2, 'Palace', '', base + 7200, 1),
            (12, 3, 'Garden', 'T2', base + 86400 + 3600, 1),
        ]
        embed = calendar.calendar_runs_embed(1, raids)
        self.assertEqual(len(embed.fields), 2)
        self.assertEqual(len(embed.fields[0].value.split('\n')), 2)
        self.assertIn(f'<t:{base + 3600}:f> · ', embed.fields[0].value)
        self.assertIn('[Garden T2]', embed.fields[1].value)

    async def test_event_poll_keeps_signups_and_updates_the_mirror(self):
        from events_cog import CONVERT_LENGTH
        start = int(time.time()) + 6 * 3600
        self.cog.store.write('UPDATE Raids SET time=? WHERE raid_id=100', (start,))
        self.conn.execute("INSERT INTO Players(raid_id,player_id,byname,timestamp,unavailable,Warden) VALUES (100,99,'Bob',1,0,1)")
        mirror = self.make_thread(200)
        self.cog.store.add_copy(100, 2, 200, 200, 22)
        token = self.cog.store.share(100)
        await self.cog.reconcile(100, time.time())
        view = self.thread.get_partial_message.return_value.edit.await_args.kwargs['view']
        self.assertIn('raid_view:poll', [child.custom_id for child in view.children])
        await self.cog.convert_to_poll(100, [
            {'name': 'Garden', 'size': 6, 'creep': 0},
            {'name': 'Caves', 'size': 3, 'creep': 0},
        ])
        self.assertIn('<@99>', self.thread.send.await_args.args[0])
        self.assertIn('<@99>', mirror.send.await_args.args[0])
        self.assertEqual(self.cog.store.event(100)['share_token'], token)
        self.assertEqual(self.cog.store.event(100)['name'], 'Folly')
        self.cog.store.replace_votes(100, 5, [0])
        self.thread.send.reset_mock()
        await self.cog.reconcile(100, time.time() + CONVERT_LENGTH)
        notice = self.thread.send.await_args.args[0]
        self.assertIn('<@5>', notice)
        self.assertNotIn('<@99>', notice)
        self.assertIn('You voted in the last poll', notice)
        self.assertIn('this event', notice)
        self.assertIn('Garden', notice)
        self.assertIn('Please sign up', notice)
        event = self.cog.store.event(100)
        self.assertEqual(event['name'], 'Garden')
        self.assertEqual(event['size'], 6)
        self.assertEqual(event['share_token'], token)
        self.assertEqual(self.conn.execute('SELECT byname FROM Players WHERE raid_id=100').fetchone()[0], 'Bob')
        self.assertGreater(mirror.get_partial_message.return_value.edit.await_count, 0)

    async def test_event_poll_with_no_votes_keeps_the_original_event(self):
        from events_cog import CONVERT_LENGTH
        start = int(time.time()) + 6 * 3600
        self.cog.store.write('UPDATE Raids SET time=? WHERE raid_id=100', (start,))
        self.conn.execute("INSERT INTO Players(raid_id,player_id,byname,timestamp,unavailable,Warden) VALUES (100,99,'Bob',1,0,1)")
        await self.cog.convert_to_poll(100, [
            {'name': 'Garden', 'size': 6, 'creep': 0},
            {'name': 'Caves', 'size': 3, 'creep': 0},
        ])
        await self.cog.reconcile(100, time.time() + CONVERT_LENGTH)
        event = self.cog.store.event(100)
        self.assertEqual(event['name'], 'Folly')
        self.assertFalse(event['cancelled'])
        self.assertFalse(self.cog.store.poll_open(100))
        self.assertEqual(self.conn.execute('SELECT byname FROM Players WHERE raid_id=100').fetchone()[0], 'Bob')

    async def test_signups_are_pinged_an_hour_before_start(self):
        start = int(time.time()) + 1800
        self.cog.store.write('UPDATE Raids SET time=? WHERE raid_id=100', (start,))
        self.conn.execute("INSERT INTO Players(raid_id,player_id,byname,timestamp,unavailable,Warden) VALUES (100,99,'Bob',1,0,1)")
        self.cog.store.write('UPDATE EventCopies SET voice_id=500 WHERE thread_id=100')
        self.channels[500] = NS(id=500, members=[NS(id=1)], delete=AsyncMock(), edit=AsyncMock())
        await self.cog.reconcile(100, time.time())
        self.assertIn('<@99>', self.thread.send.await_args.args[0])
        self.assertIn(f'<t:{start}:R>', self.thread.send.await_args.args[0])
        self.assertEqual(self.cog.store.event(100)['start_pinged'], 1)
        sent = self.thread.send.await_count
        await self.cog.reconcile(100, time.time())
        self.assertEqual(self.thread.send.await_count, sent)

    async def test_poll_button_hides_inside_four_hours(self):
        start = int(time.time()) + 3 * 3600
        self.cog.store.write('UPDATE Raids SET time=? WHERE raid_id=100', (start,))
        await self.cog.reconcile(100, time.time())
        view = self.thread.get_partial_message.return_value.edit.await_args.kwargs['view']
        self.assertNotIn('raid_view:poll', [child.custom_id for child in view.children])

    async def test_calendar_server_links_embed_for_mirrored_hosts(self):
        self.cog.store.add_copy(100, 2, 200, 200, 22)
        self.cog.store.write('INSERT OR REPLACE INTO SourceInvites VALUES (1, ?)', ('https://discord.gg/host',))
        calendar = CalendarCog(self.bot)
        embeds = calendar.calendar_embeds(2)
        self.assertEqual(len(embeds), 2)
        self.assertEqual(embeds[0].title, 'Server links')
        self.assertIn('https://discord.gg/host', embeds[0].description)
        self.cog.store.write('UPDATE SharedEvents SET cancelled=1 WHERE raid_id=100')
        after_cancel = calendar.calendar_embeds(2)
        self.assertEqual(len(after_cancel), 1)
        self.assertEqual(after_cancel[0].title, 'Scheduled runs:')
        self.assertEqual(len(after_cancel[0].fields), 0)

    async def test_cancel_refreshes_calendars_on_owner_and_mirrors(self):
        self.make_thread(200)
        self.cog.store.add_copy(100, 2, 200, 200, 22)
        self.raids.calendar_cog.update_calendar.reset_mock()
        await self.cog.cancel(100)
        updated = {call.args[0] for call in self.raids.calendar_cog.update_calendar.await_args_list}
        self.assertEqual(updated, {1, 2})

    async def test_reconcile_refreshes_calendars_on_owner_and_mirrors_when_event_ends(self):
        self.make_thread(200)
        self.cog.store.add_copy(100, 2, 200, 200, 22)
        self.cog.store.write('UPDATE Raids SET time=1000 WHERE raid_id=100')
        self.raids.calendar_cog.update_calendar.reset_mock()
        await self.cog.reconcile(100, 4600)
        updated = {call.args[0] for call in self.raids.calendar_cog.update_calendar.await_args_list}
        self.assertEqual(updated, {1, 2})
        calls = self.raids.calendar_cog.update_calendar.await_count
        await self.cog.reconcile(100, 4600)
        self.assertEqual(self.raids.calendar_cog.update_calendar.await_count, calls)

    async def test_all_cluster_presets_build_views_and_deploy_in_release_order(self):
        from events_cog import PRESETS
        from network_cog import NetworkCog
        expected_order = ['angmar', 'moria_mirkwood', 'isengard_rohan', 'helms_mordor', 'morgul_gundabad', 'umbar_morgoth', 'seasonal', 'cluster', 'misc']
        self.assertEqual(list(PRESETS.keys()), expected_order)
        for key in expected_order:
            self.assertTrue(PRESETS[key].get('image', '').startswith('https://lotro-wiki.com/images/'))
            view = CreationView(self.cog, key)
            self.assertTrue(view.is_persistent())
            self.assertGreater(len(view.children), 0)
            for idx, btn in enumerate(view.children):
                self.assertEqual(btn.row, idx // 5)
        sent_titles = []
        sent_images = []
        async def send(*args, **kwargs):
            sent_titles.append(kwargs['embed'].title)
            sent_images.append(kwargs['embed'].image.url)
            return NS(id=5000 + len(sent_titles))
        self.channels[777] = NS(id=777, send=AsyncMock(side_effect=send), get_partial_message=Mock(return_value=NS(delete=AsyncMock())))
        network = NetworkCog(self.bot)
        await network.deploy_all_panels(1, 777)
        self.assertEqual(sent_titles, [PRESETS[k]['title'] for k in expected_order])
        self.assertEqual(sent_images, [PRESETS[k]['image'] for k in expected_order])

    async def test_setup_smoke_test_validates_permissions_and_applies_settings(self):
        from network_cog import NetworkCog
        network = NetworkCog(self.bot)
        self.bot.get_cog = lambda name: {'RaidCog': self.raids, 'EventsCog': self.cog, 'NetworkCog': network}.get(name)
        guild = NS(id=1, me=NS(guild_permissions=NS(manage_events=True)))
        interaction = NS(guild=guild, user=NS(id=9))

        forum = Mock(spec=discord.ForumChannel)
        forum.id = 10
        forum.guild = guild
        forum.mention = '<#10>'
        forum.flags = NS(require_tag=True)
        forum.permissions_for = lambda _: NS(
            view_channel=True, send_messages=True, send_messages_in_threads=False,
            embed_links=True, read_message_history=True, manage_threads=True,
            create_public_threads=True, create_instant_invite=True,
        )

        ann = Mock(spec=discord.TextChannel)
        ann.id = 12
        ann.guild = guild
        ann.mention = '<#12>'
        ann.permissions_for = lambda _: NS(view_channel=True, send_messages=False, read_message_history=True)

        panel_ch = Mock(spec=discord.TextChannel)
        panel_ch.id = 13
        panel_ch.guild = guild
        panel_ch.mention = '<#13>'
        panel_ch.permissions_for = lambda _: NS(view_channel=True, send_messages=True, embed_links=True, read_message_history=True)
        panel_ch.send = AsyncMock(side_effect=lambda *a, **kw: NS(id=9000 + panel_ch.send.await_count))
        panel_ch.get_partial_message = Mock(return_value=NS(delete=AsyncMock()))
        self.channels[13] = panel_ch

        voice_cat = Mock(spec=discord.CategoryChannel)
        voice_cat.id = 11
        voice_cat.guild = guild
        voice_cat.name = 'Raid Voice'
        voice_cat.permissions_for = lambda _: NS(view_channel=True, manage_channels=False)

        ok, fail_embed = await self.cog.smoke_test_and_apply_setup(
            interaction=interaction,
            raid_forum=forum,
            announcement_channel=ann,
            panel_channel=panel_ch,
            voice_category=voice_cat,
        )
        self.assertFalse(ok)
        self.assertIn('Send Messages in Posts', fail_embed.description)
        self.assertIn('Require people to select tags', fail_embed.description)
        self.assertIn('Send Messages', fail_embed.description)
        self.assertIn('Manage Channels', fail_embed.description)

        # Now fix permissions and verify setup succeeds
        forum.flags = NS(require_tag=False)
        forum.permissions_for = lambda _: NS(
            view_channel=True, send_messages=True, send_messages_in_threads=True,
            embed_links=True, read_message_history=True, manage_threads=True,
            create_public_threads=True, create_instant_invite=True,
        )
        ann.permissions_for = lambda _: NS(view_channel=True, send_messages=True, read_message_history=True)
        voice_cat.permissions_for = lambda _: NS(view_channel=True, manage_channels=True)
        watch_ch = Mock(spec=discord.TextChannel)
        watch_ch.id = 14
        watch_ch.guild = guild
        watch_ch.mention = '<#14>'
        watch_ch.permissions_for = lambda _: NS(view_channel=True, read_message_history=True)
        async def empty_history(**kwargs):
            if False:
                yield
        watch_ch.history = empty_history
        leader_role = NS(id=55, mention='<@&55>')
        raider_role = NS(id=44, mention='<@&44>')
        kin_role = NS(id=66, mention='<@&66>')

        ok2, ok_embed = await self.cog.smoke_test_and_apply_setup(
            interaction=interaction,
            raid_forum=forum,
            announcement_channel=ann,
            panel_channel=panel_ch,
            voice_category=voice_cat,
            watch_channel=watch_ch,
            leader_role=leader_role,
            raider_role=raider_role,
            kin_role=kin_role,
            kin_icon='🛡️',
            server_timezone='America/New_York',
        )
        self.assertTrue(ok2)
        self.assertIn('Server Setup Complete', ok_embed.title)
        self.assertEqual(self.cog.store.settings(1)['forum_id'], 10)
        self.assertEqual(self.cog.store.settings(1)['voice_category_id'], 11)
        self.assertEqual(self.cog.store.one('SELECT push_id FROM NetworkSettings WHERE guild_id=1')['push_id'], 12)
        self.assertEqual(self.cog.store.one('SELECT source_channel_id FROM EventWatches WHERE guild_id=1')['source_channel_id'], 14)
        self.assertEqual(self.conn.execute('SELECT raid_leader, raider_role, priority, server FROM Settings WHERE guild_id=1').fetchone(), (55, 44, 66, 'America/New_York'))
        self.assertIn('**Raider Role:** <@&44>', ok_embed.description)
        self.assertEqual(len(self.cog.store.rows('SELECT * FROM CreationPanels WHERE guild_id=1')), 9)

    async def test_setup_skips_panel_redeploy_when_unchanged(self):
        from events_cog import PRESETS
        from network_cog import NetworkCog
        network = NetworkCog(self.bot)
        network.deploy_all_panels = AsyncMock()
        self.bot.get_cog = lambda name: {'RaidCog': self.raids, 'EventsCog': self.cog, 'NetworkCog': network}.get(name)
        for index, preset in enumerate(PRESETS.keys()):
            self.cog.store.write(
                'INSERT INTO CreationPanels VALUES (?,?,?,?)',
                (9100 + index, 13, 1, preset),
            )
        guild = NS(id=1, me=NS(guild_permissions=NS(manage_events=True)))
        interaction = NS(guild=guild, user=NS(id=9))
        forum = Mock(spec=discord.ForumChannel)
        forum.id = 10
        forum.guild = guild
        forum.mention = '<#10>'
        forum.flags = NS(require_tag=False)
        forum.permissions_for = lambda _: NS(
            view_channel=True, send_messages=True, send_messages_in_threads=True,
            embed_links=True, read_message_history=True, manage_threads=True,
            create_instant_invite=True,
        )
        ann = Mock(spec=discord.TextChannel)
        ann.id = 12
        ann.guild = guild
        ann.mention = '<#12>'
        ann.permissions_for = lambda _: NS(view_channel=True, send_messages=True, read_message_history=True)
        panel_ch = Mock(spec=discord.TextChannel)
        panel_ch.id = 13
        panel_ch.guild = guild
        panel_ch.mention = '<#13>'
        panel_ch.permissions_for = lambda _: NS(view_channel=True, send_messages=True, embed_links=True, read_message_history=True)
        voice_cat = Mock(spec=discord.CategoryChannel)
        voice_cat.id = 11
        voice_cat.guild = guild
        voice_cat.name = 'Raid Voice'
        voice_cat.permissions_for = lambda _: NS(view_channel=True, manage_channels=True)
        ok, embed = await self.cog.smoke_test_and_apply_setup(
            interaction=interaction,
            raid_forum=forum,
            announcement_channel=ann,
            panel_channel=panel_ch,
            voice_category=voice_cat,
        )
        self.assertTrue(ok)
        network.deploy_all_panels.assert_not_awaited()
        self.assertIn('panels unchanged', embed.description)

    async def test_setup_preserves_watch_cursor(self):
        from network_cog import NetworkCog
        network = NetworkCog(self.bot)
        network.deploy_all_panels = AsyncMock()
        self.bot.get_cog = lambda name: {'RaidCog': self.raids, 'EventsCog': self.cog, 'NetworkCog': network}.get(name)
        self.cog.store.write('INSERT INTO EventWatches VALUES (1,14,999)')
        guild = NS(id=1, me=NS(guild_permissions=NS(manage_events=True)))
        interaction = NS(guild=guild, user=NS(id=9))
        forum = Mock(spec=discord.ForumChannel)
        forum.id = 10
        forum.guild = guild
        forum.mention = '<#10>'
        forum.flags = NS(require_tag=False)
        forum.permissions_for = lambda _: NS(
            view_channel=True, send_messages=True, send_messages_in_threads=True,
            embed_links=True, read_message_history=True, manage_threads=True,
            create_instant_invite=True,
        )
        ann = Mock(spec=discord.TextChannel)
        ann.id = 12
        ann.guild = guild
        ann.mention = '<#12>'
        ann.permissions_for = lambda _: NS(view_channel=True, send_messages=True, read_message_history=True)
        panel_ch = Mock(spec=discord.TextChannel)
        panel_ch.id = 13
        panel_ch.guild = guild
        panel_ch.mention = '<#13>'
        panel_ch.permissions_for = lambda _: NS(view_channel=True, send_messages=True, embed_links=True, read_message_history=True)
        voice_cat = Mock(spec=discord.CategoryChannel)
        voice_cat.id = 11
        voice_cat.guild = guild
        voice_cat.name = 'Raid Voice'
        voice_cat.permissions_for = lambda _: NS(view_channel=True, manage_channels=True)
        watch_ch = Mock(spec=discord.TextChannel)
        watch_ch.id = 14
        watch_ch.guild = guild
        watch_ch.mention = '<#14>'
        watch_ch.permissions_for = lambda _: NS(view_channel=True, read_message_history=True)
        async def empty_history(**kwargs):
            if False:
                yield
        watch_ch.history = empty_history
        ok, embed = await self.cog.smoke_test_and_apply_setup(
            interaction=interaction,
            raid_forum=forum,
            announcement_channel=ann,
            panel_channel=panel_ch,
            voice_category=voice_cat,
            watch_channel=watch_ch,
        )
        self.assertTrue(ok)
        self.assertEqual(self.cog.store.one('SELECT last_message_id FROM EventWatches WHERE guild_id=1')['last_message_id'], 999)
        self.assertIn('unchanged cursor', embed.description)

    def _watch_channel(self, guild, channel_id, *, readable=True):
        channel = Mock(spec=discord.TextChannel)
        channel.id = channel_id
        channel.guild = guild
        channel.mention = f'<#{channel_id}>'
        channel.name = f'pull-{channel_id}'
        channel.permissions_for = lambda _: NS(view_channel=readable, read_message_history=readable)

        async def history(**kwargs):
            if False:
                yield
        channel.history = history
        return channel

    def _setup_channels(self, guild):
        forum = Mock(spec=discord.ForumChannel)
        forum.id = 10
        forum.guild = guild
        forum.mention = '<#10>'
        forum.flags = NS(require_tag=False)
        forum.permissions_for = lambda _: NS(
            view_channel=True, send_messages=True, send_messages_in_threads=True,
            embed_links=True, read_message_history=True, manage_threads=True,
            create_instant_invite=True,
        )
        ann = Mock(spec=discord.TextChannel)
        ann.id = 12
        ann.guild = guild
        ann.mention = '<#12>'
        ann.permissions_for = lambda _: NS(view_channel=True, send_messages=True, read_message_history=True)
        panel_ch = Mock(spec=discord.TextChannel)
        panel_ch.id = 13
        panel_ch.guild = guild
        panel_ch.mention = '<#13>'
        panel_ch.permissions_for = lambda _: NS(view_channel=True, send_messages=True, embed_links=True, read_message_history=True)
        voice_cat = Mock(spec=discord.CategoryChannel)
        voice_cat.id = 11
        voice_cat.guild = guild
        voice_cat.name = 'Raid Voice'
        voice_cat.permissions_for = lambda _: NS(view_channel=True, manage_channels=True)
        return forum, ann, panel_ch, voice_cat

    async def test_setup_adds_watches_without_removing_the_rest(self):
        from network_cog import NetworkCog
        network = NetworkCog(self.bot)
        network.deploy_all_panels = AsyncMock()
        self.bot.get_cog = lambda name: {'RaidCog': self.raids, 'EventsCog': self.cog, 'NetworkCog': network}.get(name)
        self.cog.store.write('INSERT INTO EventWatches VALUES (1,14,999)')
        guild = NS(id=1, me=NS(guild_permissions=NS(manage_events=True)))
        interaction = NS(guild=guild, user=NS(id=9))
        forum, ann, panel_ch, voice_cat = self._setup_channels(guild)
        second = self._watch_channel(guild, 15)
        ok, embed = await self.cog.smoke_test_and_apply_setup(
            interaction=interaction,
            raid_forum=forum,
            announcement_channel=ann,
            panel_channel=panel_ch,
            voice_category=voice_cat,
            watch_channels=[second],
        )
        self.assertTrue(ok, embed.description if embed else None)
        watched = {row['source_channel_id']: row['last_message_id'] for row in self.cog.watch_rows(1)}
        self.assertEqual(set(watched), {14, 15})
        self.assertEqual(watched[14], 999)
        self.assertIn('watching new messages', embed.description)

        ok, _embed = await self.cog.smoke_test_and_apply_setup(
            interaction=interaction,
            raid_forum=forum,
            announcement_channel=ann,
            panel_channel=panel_ch,
            voice_category=voice_cat,
        )
        self.assertTrue(ok)
        self.assertEqual({row['source_channel_id'] for row in self.cog.watch_rows(1)}, {14, 15})

    async def test_watch_panel_adds_and_removes_any_number_of_channels(self):
        from setup_editor import WatchListView
        guild = NS(id=1, me=NS(), get_channel_or_thread=lambda cid: NS(name=f'pull-{cid}'))
        for channel_id in range(100, 126):
            self.cog.store.write('INSERT INTO EventWatches VALUES (1,?,1)', (channel_id,))
        view = WatchListView(self.cog, guild, user_id=9)
        self.assertEqual(len(view.children[1].options), 25)
        nxt = next(child for child in view.children if getattr(child, 'label', None) == 'Next')
        interaction = NS(user=NS(id=9), response=NS(edit_message=AsyncMock(), send_message=AsyncMock()))
        await nxt.callback(interaction)
        self.assertEqual(view.page, 1)
        self.assertEqual([option.value for option in view.children[1].options], ['125'])

        remove = view.children[1]
        remove._values = ['125']
        await remove.callback(interaction)
        self.assertEqual({row['source_channel_id'] for row in self.cog.watch_rows(1)}, set(range(100, 125)))
        self.assertEqual(view.page, 0)

        fresh = WatchListView(self.cog, guild, user_id=9)
        added_ok = self._watch_channel(guild, 200)
        added_bad = self._watch_channel(guild, 201, readable=False)
        add = fresh.children[0]
        add._values = [added_ok, added_bad, added_ok]
        await add.callback(interaction)
        watched = {row['source_channel_id'] for row in self.cog.watch_rows(1)}
        self.assertIn(200, watched)
        self.assertNotIn(201, watched)
        self.assertIn('<#200>', fresh.notice)
        self.assertIn('missing', fresh.notice)

        clear = next(child for child in fresh.children if getattr(child, 'label', None) == 'Remove all')
        await clear.callback(interaction)
        self.assertEqual(self.cog.watch_rows(1), [])
        self.assertIn('Stopped watching', fresh.notice)

    async def test_smoke_test_names_every_missing_required_channel_and_check_error(self):
        guild = NS(id=1, me=NS(guild_permissions=NS(manage_events=True)))
        interaction = NS(guild=guild, user=NS(id=9))
        forum, ann, panel_ch, voice_cat = self._setup_channels(guild)
        ok, embed = await self.cog.smoke_test_and_apply_setup(
            interaction=interaction,
            raid_forum=None,
            announcement_channel=ann,
            panel_channel=None,
            voice_category=voice_cat,
        )
        self.assertFalse(ok)
        self.assertIn('These are the problems', embed.description)
        self.assertIn('**Raid Forum (required):** not set.', embed.description)
        self.assertIn('**Event Panel Channel (required):** not set.', embed.description)
        self.assertNotIn('**Voice Category (required):** not set.', embed.description)

        voice_cat.permissions_for = Mock(side_effect=RuntimeError('category exploded'))
        ok, embed = await self.cog.smoke_test_and_apply_setup(
            interaction=interaction,
            raid_forum=forum,
            announcement_channel=ann,
            panel_channel=panel_ch,
            voice_category=voice_cat,
        )
        self.assertFalse(ok)
        self.assertIn('Voice Category', embed.description)
        self.assertIn('category exploded', embed.description)

        ok, embed = await self.cog.smoke_test_and_apply_setup(
            interaction=interaction,
            raid_forum=forum,
            announcement_channel=ann,
            panel_channel=panel_ch,
            voice_category=None,
        )
        self.assertTrue(ok)
        self.assertIn('will not create or link a voice channel', embed.description)
        self.assertEqual(self.cog.store.settings(1)['voice_category_id'], 0)

    async def test_setup_reset_clears_only_this_servers_configuration(self):
        from setup_editor import load_setup_draft
        self.cog.store.configure(1, 10, 11, 3600, 600, instance_forum_id=15, watch_sync=0)
        self.cog.store.write('INSERT OR REPLACE INTO NetworkSettings VALUES (?,?)', (1, 12))
        self.cog.store.write('INSERT OR REPLACE INTO EventWatches VALUES (?,?,?)', (1, 14, 0))
        self.cog.store.write('INSERT OR REPLACE INTO WatchCalendar VALUES (?,?)', (1, 100))
        self.cog.store.write("INSERT OR REPLACE INTO EventTemplates VALUES (?,?,?)", (1, 'description', 'Bring food'))
        self.cog.store.write('INSERT OR REPLACE INTO CreationPanels VALUES (?,?,?,?)', (501, 13, 1, 'intro'))
        self.cog.store.write('INSERT OR REPLACE INTO SourceInvites VALUES (?,?)', (1, 'https://discord.gg/owner'))
        self.cog.store.configure(2, 20, 22, 10800, 3600)
        self.conn.execute(
            '''INSERT OR REPLACE INTO Settings
               (guild_id, raid_leader, priority, icon, server, calendar, guild_events, rss)
               VALUES (1, 55, 66, ?, ?, ?, 1, 16)''',
            ('🛡️', 'America/New_York', '13/900'),
        )
        self.conn.execute('UPDATE Settings SET raider_role=44 WHERE guild_id=1')
        self.conn.commit()
        panel = NS(delete=AsyncMock())
        calendar = NS(delete=AsyncMock())
        channel = NS(
            get_partial_message=Mock(side_effect=lambda mid: panel if mid == 501 else calendar),
        )
        self.channels[13] = channel
        self.guilds[1].get_channel = lambda cid: self.channels.get(cid)
        self.raids.calendar_cog.remove_calendar_event = AsyncMock()
        interaction = NS(
            guild=self.guilds[1],
            response=NS(send_message=AsyncMock(), defer=AsyncMock()),
            followup=NS(send=AsyncMock()),
        )

        await self.cog.setup_reset_command(interaction, False)
        self.assertIsNotNone(self.cog.store.settings(1))
        interaction.response.send_message.assert_awaited()

        await self.cog.reset_guild_setup(self.guilds[1])
        self.assertIsNone(self.cog.store.settings(1))
        self.assertIsNone(self.cog.store.one('SELECT push_id FROM NetworkSettings WHERE guild_id=1'))
        self.assertEqual(self.cog.watch_rows(1), [])
        self.assertIsNone(self.cog.store.one('SELECT raid_id FROM WatchCalendar WHERE guild_id=1'))
        self.assertIsNone(self.cog.store.one("SELECT body FROM EventTemplates WHERE guild_id=1"))
        self.assertEqual(self.cog.store.rows('SELECT * FROM CreationPanels WHERE guild_id=1'), [])
        self.assertIsNone(self.cog.store.one('SELECT url FROM SourceInvites WHERE guild_id=1'))
        self.assertEqual(self.cog.store.settings(2)['forum_id'], 20)
        self.assertIsNotNone(self.cog.store.event(100))
        panel.delete.assert_awaited_once()
        calendar.delete.assert_awaited_once()
        self.raids.calendar_cog.remove_calendar_event.assert_awaited_once()
        draft = load_setup_draft(self.cog.store, self.conn, 1)
        self.assertEqual(draft.raid_forum_id, 0)
        self.assertEqual(draft.announcement_id, 0)
        self.assertEqual(draft.leader_role_id, 0)
        self.assertEqual(draft.raider_role_id, 0)
        self.assertEqual(draft.server_timezone, '')

    async def test_setting_a_channel_checks_permissions_immediately(self):
        from setup_editor import SetupDraft, SetupEditorView
        guild = NS(id=1, me=NS())
        forum, _, _, _ = self._setup_channels(guild)
        errors, notes = await self.cog.probe_setup_channel(guild, forum, 'raid_forum')
        self.assertEqual(errors, [])
        self.assertEqual(notes, [])
        forum.permissions_for = lambda _: NS(
            view_channel=True, send_messages=False, send_messages_in_threads=True,
            embed_links=True, read_message_history=True, manage_threads=True,
            create_instant_invite=True,
        )
        errors, _notes = await self.cog.probe_setup_channel(guild, forum, 'raid_forum')
        self.assertTrue(any('Send Messages (Create Posts)' in error for error in errors))

        view = SetupEditorView(self.cog, 9, SetupDraft(), guild_id=1)
        select = view.children[0]
        select._values = [forum]
        interaction = NS(
            guild=guild, user=NS(id=9),
            response=NS(edit_message=AsyncMock()),
            followup=NS(send=AsyncMock()),
        )
        await select.callback(interaction)
        self.assertTrue(view.children[0].placeholder.startswith('⚠️'))
        self.assertIn('Send Messages (Create Posts)', interaction.followup.send.await_args.args[0])
        self.assertIn('⚠️ Raid forum', view.embed().fields[0].value)
        self.assertEqual(view.draft.raid_forum_id, 10)

        forum.permissions_for = lambda _: NS(
            view_channel=True, send_messages=True, send_messages_in_threads=True,
            embed_links=True, read_message_history=True, manage_threads=True,
            create_instant_invite=True,
        )
        select = view.children[0]
        select._values = [forum]
        interaction.followup.send.reset_mock()
        await select.callback(interaction)
        self.assertTrue(view.children[0].placeholder.startswith('✅'))
        interaction.followup.send.assert_not_awaited()

    async def test_channel_select_partial_is_loaded_before_the_type_check(self):
        guild = NS(id=1, me=NS())
        forum, _, _, _ = self._setup_channels(guild)

        class Partial:
            id = forum.id
            guild_id = guild.id
            mention = '<#10>'

            def resolve(self):
                return None

            async def fetch(self):
                return forum

        errors, notes = await self.cog.probe_setup_channel(guild, Partial(), 'raid_forum')
        self.assertEqual(errors, [])
        self.assertEqual(notes, [])

        class Hidden:
            id = 99
            mention = '<#99>'

            def resolve(self):
                return None

            async def fetch(self):
                raise discord.Forbidden(Mock(status=403, reason='Forbidden'), 'Missing Access')

        errors, _notes = await self.cog.probe_setup_channel(guild, Hidden(), 'raid_forum')
        self.assertTrue(errors)
        self.assertNotIn('Must be a Forum Channel', errors[0])
        self.assertIn('cannot see', errors[0])

    def test_settings_hides_save_until_required_channels_are_set(self):
        from setup_editor import SetupDraft, SetupEditorView
        draft = SetupDraft()
        view = SetupEditorView(self.cog, 9, draft, guild_id=1)
        self.assertEqual(view.children[0].placeholder, 'Raid forum (required)')
        self.assertFalse(any(getattr(child, 'label', None) == 'Save' for child in view.children))
        self.assertIn('Missing: Raid forum, Announcement push, Event panels', view.embed().description)
        self.assertIn('**Raid forum (required)**', view.embed().description)
        self.assertNotIn('Voice category', view.embed().description)
        draft.raid_forum_id = 10
        draft.announcement_id = 12
        draft.panel_id = 13
        view.reload()
        self.assertTrue(any(getattr(child, 'label', None) == 'Save' for child in view.children))
        view.page = 3
        view.reload()
        calendar = next(child for child in view.children if getattr(child, 'placeholder', None) == 'Watch channel calendar (optional)')
        sync = next(child for child in view.children if getattr(child, 'placeholder', None) == 'Watch channel event syncing (optional)')
        watch = next(child for child in view.children if getattr(child, 'placeholder', None) == 'Watch channel (optional)')
        self.assertIsInstance(watch, discord.ui.ChannelSelect)
        self.assertEqual(calendar.options[0].default, True)
        self.assertEqual(sync.options[1].default, True)
        self.assertIn('On by default', view.embed().description)
        self.assertIn('Off by default', view.embed().description)

    async def test_settings_pages_open_through_the_last_page(self):
        from setup_editor import SetupDraft, SetupEditorView
        draft = SetupDraft()
        draft.raid_forum_id = 10
        draft.announcement_id = 12
        draft.panel_id = 13
        draft.leader_role_id = 20
        draft.kin_role_id = 21
        draft.calendar_id = 30
        draft.rss_id = 31
        draft.server_timezone = 'America/Los_Angeles'
        draft.description_template_preview = 'Bring consumables.'
        view = SetupEditorView(self.cog, 9, draft, guild_id=1)
        interaction = NS(user=NS(id=9), response=NS(edit_message=AsyncMock(), send_message=AsyncMock()), followup=NS(send=AsyncMock()))
        for expected in range(1, 6):
            nxt = next(child for child in view.children if getattr(child, 'label', None) == 'Next')
            await nxt.callback(interaction)
            self.assertEqual(view.page, expected)
            self.assertIn(f'page {expected + 1}/6', view.embed().description)
            self.assertIs(view.children[0].view, view)
        self.assertIn('Bring consumables.', view.embed().fields[0].value)
        self.assertIn('How to write the template message', [field.name for field in view.embed().fields])
        back = next(child for child in view.children if getattr(child, 'label', None) == 'Back')
        await back.callback(interaction)
        self.assertEqual(view.page, 4)
        self.assertIn('page 5/6', view.embed().description)

    async def test_failed_settings_page_keeps_the_buttons_that_are_still_showing(self):
        from setup_editor import SetupDraft, SetupEditorView
        draft = SetupDraft()
        draft.raid_forum_id = 10
        draft.announcement_id = 12
        draft.panel_id = 13
        view = SetupEditorView(self.cog, 9, draft, guild_id=1)
        view.page = 4
        view.reload()
        shown = list(view.children)
        real_embed = view.embed

        def explode():
            if view.page == 5:
                raise RuntimeError('template preview failed')
            return real_embed()

        view.embed = explode
        interaction = NS(user=NS(id=9), response=NS(edit_message=AsyncMock(), send_message=AsyncMock(), is_done=lambda: False), followup=NS(send=AsyncMock()))
        nxt = next(child for child in shown if getattr(child, 'label', None) == 'Next')
        await nxt.callback(interaction)
        self.assertEqual(view.page, 4)
        self.assertEqual(view.children, shown)
        self.assertIs(shown[0].view, view)
        interaction.response.edit_message.assert_not_awaited()
        interaction.response.send_message.assert_awaited()
        self.assertIn('template preview failed', interaction.response.send_message.await_args.args[0])

    async def test_clearing_a_channel_menu_unsets_it(self):
        from setup_editor import SetupDraft, SetupEditorView
        draft = SetupDraft()
        draft.raid_forum_id = 10
        draft.announcement_id = 12
        draft.panel_id = 13
        view = SetupEditorView(self.cog, 9, draft, guild_id=1)
        select = view.children[0]
        interaction = NS(
            guild=NS(id=1, me=NS()), user=NS(id=9), data={'values': []},
            response=NS(edit_message=AsyncMock()),
            followup=NS(send=AsyncMock()),
        )
        await select.callback(interaction)
        self.assertEqual(view.draft.raid_forum_id, 0)
        self.assertFalse(any(getattr(child, 'label', None) == 'Save' for child in view.children))
        self.assertFalse(view.children[0].default_values)

    async def test_settings_watch_select_adds_the_channel_immediately(self):
        from setup_editor import SetupDraft, SetupEditorView
        guild = NS(id=1, me=NS())
        view = SetupEditorView(self.cog, 9, SetupDraft(), guild_id=1)
        view.page = 3
        view.reload()
        watch = next(child for child in view.children if getattr(child, 'placeholder', None) == 'Watch channel (optional)')
        channel = self._watch_channel(guild, 14)
        watch._values = [channel]
        interaction = NS(
            guild=guild, user=NS(id=9),
            response=NS(edit_message=AsyncMock()),
            followup=NS(send=AsyncMock()),
        )
        await watch.callback(interaction)
        self.assertEqual(self.cog.watch_rows(1)[0]['source_channel_id'], 14)
        shown = next(child for child in view.children if getattr(child, 'placeholder', '').endswith('Watch channel (optional)'))
        self.assertTrue(shown.placeholder.startswith('✅'))
        self.assertIn('<#14>', view.embed().fields[-1].value)
        interaction.followup.send.assert_not_awaited()

    async def test_watch_add_loads_a_partial_channel_before_the_type_check(self):
        guild = NS(id=1, me=NS())
        real = self._watch_channel(guild, 14)

        class Partial:
            id = 14
            guild_id = 1
            mention = '<#14>'

            def resolve(self):
                return None

            async def fetch(self):
                return real

        errors, added, kept = await self.cog.add_watch_channels(guild, [Partial()])
        self.assertEqual(errors, [])
        self.assertEqual(kept, [])
        self.assertEqual(added[0].id, 14)
        self.assertEqual(self.cog.watch_rows(1)[0]['source_channel_id'], 14)

    async def test_calendar_only_watch_lists_the_event_without_a_raid_post(self):
        self.cog.store.configure(2, 20, 22, 10800, 3600, watch_sync=0)
        self.cog.store.configure(2, 20, 22, 10800, 3600)
        self.assertEqual(self.cog.store.settings(2)['watch_sync'], 0)
        token = self.cog.store.share(100)
        await self.cog.deliver_watched_code(2, token)
        self.assertFalse(self.cog.store.rows('SELECT * FROM EventCopies WHERE guild_id=2'))
        self.assertEqual(self.cog.store.one('SELECT raid_id FROM WatchCalendar WHERE guild_id=2')['raid_id'], 100)
        runs = CalendarCog(self.bot).calendar_embeds(2)[-1]
        self.assertIn('Folly', runs.fields[0].value)
        self.assertIn('https://discord.com/channels/1/100/100', runs.fields[0].value)

        self.cog.store.configure(2, 20, 22, 10800, 3600, watch_sync=1)
        forum = NS(create_thread=AsyncMock(return_value=NS(thread=self.make_thread(200), message=NS(id=201))))
        self.cog.validate_destinations = AsyncMock(return_value=forum)
        created, failed = await self.cog.materialize_watch_calendar(2)
        self.assertEqual(failed, [])
        self.assertEqual(created, 1)
        self.assertIsNone(self.cog.store.one('SELECT 1 FROM WatchCalendar WHERE guild_id=2'))
        self.assertEqual(self.cog.store.one('SELECT thread_id FROM EventCopies WHERE guild_id=2')['thread_id'], 200)

    async def test_forum_routing_tier_then_instance_then_default(self):
        self.cog.store.configure(1, 10, 11, 3600, 600)
        default_only = self.cog.store.settings(1)
        self.assertEqual(self.cog.store.select_forum_id(default_only, size=6, tier='T3'), 10)
        self.assertEqual(self.cog.store.select_forum_id(default_only, size=12, tier='T5'), 10)

        self.cog.store.configure(1, 10, 11, 3600, 600, instance_forum_id=15, t3_forum_id=103)
        mixed = self.cog.store.settings(1)
        self.assertEqual(self.cog.store.select_forum_id(mixed, size=6, tier='T3'), 103)
        self.assertEqual(self.cog.store.select_forum_id(mixed, size=6, tier='T2'), 15)
        self.assertEqual(self.cog.store.select_forum_id(mixed, size=12, tier='T2'), 10)
        self.assertEqual(self.cog.store.select_forum_id(mixed, size=12, tier='T2c'), 10)
        self.assertEqual(self.cog.store.select_forum_id(mixed, size=12, tier='T3'), 103)
        self.assertEqual(self.cog.store.select_forum_id(mixed, size=24, tier=''), 10)

        self.cog.store.configure(
            1, 10, 11, 3600, 600,
            t1_forum_id=101, t2_forum_id=102, t3_forum_id=103, t4_forum_id=104, t5_forum_id=105,
        )
        tiers = self.cog.store.settings(1)
        self.assertEqual(self.cog.store.select_forum_id(tiers, size=6, tier='T1'), 101)
        self.assertEqual(self.cog.store.select_forum_id(tiers, size=12, tier='T2c'), 102)
        self.assertEqual(self.cog.store.select_forum_id(tiers, size=12, tier='T5'), 105)

    async def test_announcement_and_description_templates_with_description_command(self):
        from network_cog import NetworkCog
        from planning_cog import PlanningCog
        self.guilds[1].name = 'Vanguard'
        self.cog.store.write("UPDATE Raids SET tier='T3', boss='Bring consumables' WHERE raid_id=100")
        self.cog.store.write("INSERT OR REPLACE INTO SourceInvites VALUES (1, 'https://discord.gg/vanguard')")
        planning = PlanningCog(self.bot)
        network = NetworkCog(self.bot)
        self.bot.get_cog = lambda name: {'RaidCog': self.raids, 'EventsCog': self.cog, 'PlanningCog': planning, 'NetworkCog': network, 'TimeCog': NS(get_server_timezone=lambda guild_id: 'UTC')}.get(name)

        self.cog.store.write(
            'INSERT OR REPLACE INTO EventTemplates VALUES (?,?,?)',
            (1, 'description', 'Must have tier 3 deed and Discord voice.'),
        )
        await self.cog.refresh(100)
        saved = self.cog.store.one("SELECT body FROM EventTemplates WHERE guild_id=1 AND kind='description'")
        self.assertEqual(saved['body'], 'Must have tier 3 deed and Discord voice.')

        # Verify event embed description matches description.txt template
        edit_kwargs = self.thread.get_partial_message.return_value.edit.call_args.kwargs
        desc = edit_kwargs['embeds'][0].description
        self.assertIn('Folly T3\nBring consumables', desc)
        self.assertIn('----------------------------------------------\n\nMust have tier 3 deed and Discord voice.\n\n----------------------------------------------', desc)
        self.assertIn('Not in the Vanguard discord? join here!\nhttps://discord.gg/vanguard', desc)
        self.assertIn('mirrorkey:', desc)

        # Verify outgoing announcement matches announcement.txt template
        self.bot.fetch_invite = AsyncMock(return_value=NS(guild=NS(id=1), url='https://discord.gg/vanguard'))
        self.channels[800] = NS(id=800, send=AsyncMock(return_value=NS(id=801)))
        self.cog.store.write('INSERT OR REPLACE INTO NetworkSettings VALUES (1, 800)')
        self.assertEqual(await self.cog.announce_event(100), 'Announcement sent.')
        ann_body = self.channels[800].send.call_args.args[0]
        self.assertIn('Vanguard is hosting an event!', ann_body)
        self.assertIn('Folly T3 at <t:', ann_body)
        self.assertIn('Bring consumables', ann_body)
        self.assertIn('<#100>', ann_body)
        self.assertIn('Not in the Vanguard discord? join here!\nhttps://discord.gg/vanguard', ann_body)
        self.assertIn('mirrorkey:', ann_body)

    async def test_roster_cards_are_embedded_in_event_post(self):
        import json
        from planning_cog import PlanningCog
        planning = PlanningCog(self.bot)
        self.bot.get_cog = lambda name: {'RaidCog': self.raids, 'EventsCog': self.cog, 'PlanningCog': planning, 'TimeCog': NS(get_server_timezone=lambda guild_id: 'UTC')}.get(name)
        team = dict(label='Folly', members=[])
        self.cog.store.write('INSERT INTO EventPlans VALUES (100,1,?)', (json.dumps([team, team]),))
        await planning.sync(100)
        embeds = self.thread.get_partial_message.return_value.edit.call_args.kwargs['embeds']
        self.assertEqual(len(embeds), 3)
        self.assertTrue(embeds[1].title.startswith('Run 1'))
        self.assertLessEqual(sum(len(e) for e in embeds), 6000)

    def test_format_event_description_sections(self):
        event = dict(name='Folly', tier='T3', guild_id=1, boss='Bring consumables')
        desc = self.cog.format_event_description(
            event,
            template_text='Must have deed.',
            invite_url='https://discord.gg/x',
        )
        self.assertIn('Folly T3\nBring consumables', desc)
        self.assertIn('Must have deed.', desc)
        self.assertIn('Not in the', desc)

    async def test_calendar_displays_network_embed_emoji_or_kin_name_fallback(self):
        from event_store import extract_origin_badge
        key = self.cog.store.share(100)
        relayed_embed = NS(
            title=None,
            description=f'1 test is hosting an event!\nmirrorkey:{key}',
            url=None,
            footer=None,
            fields=[],
            author=NS(
                name='One',
                icon_url='https://cdn.discordapp.com/emojis/1542002113201180672.png?size=128',
                proxy_icon_url=None,
            ),
        )
        relayed_msg = NS(id=50, content='', embeds=[relayed_embed])
        kin_name, emoji_str, icon_url = extract_origin_badge(relayed_msg)
        self.assertEqual(kin_name, 'One')
        self.assertEqual(emoji_str, '<:net_one_180672:1542002113201180672>')

        # Watcher scans relayed message and records GuildIdentity for source guild 1
        self.cog.store.write('INSERT INTO EventWatches VALUES (2, 900, 0)')
        async def history(**kwargs):
            if kwargs['after'].id < 50:
                yield relayed_msg
        self.channels[900] = NS(history=history)
        target = self.make_thread(200)
        forum = NS(create_thread=AsyncMock(return_value=NS(thread=target, message=NS(id=200))))
        self.cog.validate_destinations = AsyncMock(return_value=forum)
        await self.cog.scan_watches()

        calendar = CalendarCog(self.bot)
        embed_with_icon = calendar.calendar_embeds(2)[-1]
        self.assertIn('<:net_one_180672:1542002113201180672> [Folly]', embed_with_icon.fields[0].value)

        # Fallback to kin name when emoji is absent
        self.cog.store.write("UPDATE GuildIdentity SET emoji=NULL WHERE guild_id=1")
        embed_with_name = calendar.calendar_embeds(2)[-1]
        self.assertIn('**[One]** [Folly]', embed_with_name.fields[0].value)

    def _open_forum(self, channel_id, guild):
        forum = Mock(spec=discord.ForumChannel)
        forum.id = channel_id
        forum.guild = guild
        forum.mention = f'<#{channel_id}>'
        forum.flags = NS(require_tag=False)
        forum.permissions_for = lambda _: NS(
            view_channel=True, send_messages=True, send_messages_in_threads=True,
            embed_links=True, read_message_history=True, manage_threads=True,
            create_instant_invite=True,
        )
        return forum

    def _open_text(self, channel_id, guild):
        channel = Mock(spec=discord.TextChannel)
        channel.id = channel_id
        channel.guild = guild
        channel.mention = f'<#{channel_id}>'
        channel.permissions_for = lambda _: NS(
            view_channel=True, send_messages=True, embed_links=True, read_message_history=True)
        return channel

    def _open_category(self, channel_id, guild):
        category = Mock(spec=discord.CategoryChannel)
        category.id = channel_id
        category.guild = guild
        category.name = 'Raid Voice'
        category.permissions_for = lambda _: NS(view_channel=True, manage_channels=True)
        return category

    def _fetch_saved_channels(self, channels):
        async def fetch_channel(channel_id):
            if channel_id not in channels:
                raise not_found()
            return channels[channel_id]
        self.bot.fetch_channel = fetch_channel

    async def test_unknown_channel_on_create_offers_troubleshooting(self):
        import events_cog
        user = NS(id=9, leader=True)
        interaction = NS(
            user=user, guild=self.guilds[1], guild_id=1,
            response=NS(defer=AsyncMock(), send_message=AsyncMock()),
            followup=NS(send=AsyncMock()),
            channel=NS(id=13),
        )
        self.raids.post_raid = AsyncMock(side_effect=not_found())
        modal = CreateEventModal(self.cog, {'name': 'Garden', 'size': 6}, guild_id=1, user_id=9)
        original = events_cog.Time.converter
        events_cog.Time.converter = staticmethod(lambda *args: int(time.time()) + 3600)
        before = self.conn.total_changes
        try:
            await modal.on_submit(interaction)
        finally:
            events_cog.Time.converter = original
        self.assertEqual(self.conn.total_changes, before)
        text = interaction.followup.send.await_args.args[0]
        view = interaction.followup.send.await_args.kwargs['view']
        self.assertIn('no longer exists, or the bot cannot see it', text)
        self.assertNotIn('404', text)
        self.assertEqual(view.children[0].label, 'Troubleshooting')
        self.assertTrue(interaction.followup.send.await_args.kwargs['ephemeral'])

    async def test_troubleshooting_reports_dead_instance_forum_without_writing(self):
        guild = NS(id=1, me=NS(guild_permissions=NS(manage_events=True)))
        self._fetch_saved_channels({
            10: self._open_forum(10, guild),
            12: self._open_text(12, guild),
            13: self._open_text(13, guild),
            11: self._open_category(11, guild),
        })
        self.cog.store.configure(1, 10, 11, 3600, 600, instance_forum_id=15)
        self.cog.store.write('INSERT OR REPLACE INTO NetworkSettings VALUES (?,?)', (1, 12))
        self.cog.store.write('INSERT INTO CreationPanels VALUES (?,?,?,?)', (501, 13, 1, 'misc'))
        before = self.conn.total_changes
        view_interaction = NS(
            user=NS(id=9), guild=guild,
            response=NS(defer=AsyncMock(), send_message=AsyncMock(), is_done=lambda: False),
            followup=NS(send=AsyncMock()),
        )
        from events_cog import TroubleshootView
        view = TroubleshootView(self.cog, 9)
        stranger = NS(user=NS(id=8), response=NS(send_message=AsyncMock()))
        self.assertFalse(await view.interaction_check(stranger))
        await view.children[0].callback(view_interaction)
        self.assertEqual(self.conn.total_changes, before)
        embed = view_interaction.followup.send.await_args.kwargs['embed']
        self.assertIn('Instance Forum', embed.description)
        self.assertIn('no longer exists', embed.description)
        self.assertIn('Raid Forum', embed.fields[0].value)
        self.assertEqual(self.cog.store.settings(1)['forum_id'], 10)
        self.assertEqual(self.cog.store.settings(1)['instance_forum_id'], 15)
        self.assertEqual(len(self.cog.store.rows('SELECT * FROM CreationPanels WHERE guild_id=1')), 1)

    async def test_troubleshooting_pass_does_not_write_settings(self):
        guild = NS(id=1, me=NS(guild_permissions=NS(manage_events=True)))
        self._fetch_saved_channels({
            10: self._open_forum(10, guild),
            12: self._open_text(12, guild),
            13: self._open_text(13, guild),
            11: self._open_category(11, guild),
        })
        self.cog.store.configure(1, 10, 11, 3600, 600)
        self.cog.store.write('INSERT OR REPLACE INTO NetworkSettings VALUES (?,?)', (1, 12))
        self.cog.store.write('INSERT INTO CreationPanels VALUES (?,?,?,?)', (502, 13, 1, 'misc'))
        before = self.conn.total_changes
        embed = await self.cog.troubleshoot_saved_setup(guild)
        self.assertEqual(self.conn.total_changes, before)
        self.assertEqual(embed.title, 'Permission smoke test passed')
        self.assertIn('Raid Forum', embed.description)
        self.assertEqual(self.cog.store.settings(1)['forum_id'], 10)
        self.assertEqual(self.cog.store.settings(1)['instance_forum_id'], 0)

    def test_raider_role_sits_on_the_roles_page(self):
        from setup_editor import SetupDraft, SetupEditorView
        draft = SetupDraft()
        draft.raid_forum_id = 10
        draft.announcement_id = 12
        draft.panel_id = 13
        view = SetupEditorView(self.cog, 9, draft, guild_id=1)
        view.page = 2
        view.reload()
        self.assertTrue(any(getattr(child, 'placeholder', None) == 'RSS (optional)' for child in view.children))
        view.page = 4
        view.reload()
        self.assertTrue(any(getattr(child, 'placeholder', None) == 'Raider role (optional)' for child in view.children))
        self.assertFalse(any(getattr(child, 'placeholder', None) == 'RSS (optional)' for child in view.children))
        self.assertIn('Raider role', view.embed().description)

    async def test_announce_button_is_leader_only_and_profile_opens(self):
        from command_panel import ProfileView
        from network_cog import NetworkCog
        view = RaidView(self.raids)
        self.raids.has_raid_leader_role = AsyncMock(return_value=False)
        interaction = NS(
            user=NS(id=9), guild=self.guilds[1], guild_id=1, message=NS(id=100),
            response=NS(send_message=AsyncMock()), followup=NS(send=AsyncMock()),
        )
        await next(child for child in view.children if child.custom_id == 'raid_view:announce').callback(interaction)
        self.assertIn('raid leader', interaction.response.send_message.await_args.args[0])
        self.raids.has_raid_leader_role.return_value = True
        self.channels[800] = NS(id=800, send=AsyncMock(return_value=NS(id=801)))
        self.cog.store.write('INSERT INTO NetworkSettings VALUES (1,800)')
        self.cogs['NetworkCog'] = NetworkCog(self.bot)
        interaction.response.send_message.reset_mock()
        await next(child for child in view.children if child.custom_id == 'raid_view:announce').callback(interaction)
        self.assertEqual(interaction.response.send_message.await_args.args[0], 'Announcement sent.')
        interaction.response.send_message.reset_mock()
        await next(child for child in view.children if child.custom_id == 'raid_view:announce').callback(interaction)
        self.assertEqual(interaction.response.send_message.await_args.args[0], 'This event was already announced.')

        self.bot.role_names = ('Warden',)
        self.conn.execute('CREATE TABLE IF NOT EXISTS Timezone (player_id INTEGER PRIMARY KEY, timezone TEXT)')
        self.cogs['CommandPanel'] = NS(bot=self.bot)
        interaction.response.send_message.reset_mock()
        await next(child for child in view.children if child.custom_id == 'raid_view:profile').callback(interaction)
        opened = interaction.response.send_message.await_args.kwargs['view']
        self.assertIsInstance(opened, ProfileView)
        self.assertEqual(opened.user_id, 9)
        self.assertTrue(interaction.response.send_message.await_args.kwargs['ephemeral'])

    async def test_saving_a_profile_grants_the_raider_role(self):
        from command_panel import ProfileView, grant_raider_role
        self.conn.execute('INSERT INTO Settings (guild_id, raider_role) VALUES (1, 44)')
        role = NS(id=44)
        member = NS(id=9, roles=[], add_roles=AsyncMock())
        guild = NS(id=1, get_role=lambda role_id: role if role_id == 44 else None)
        self.assertIsNone(await grant_raider_role(self.bot, member, guild))
        member.add_roles.assert_awaited_once_with(role, reason='Grima profile')
        member.roles = [role]
        member.add_roles.reset_mock()
        self.assertIsNone(await grant_raider_role(self.bot, member, guild))
        member.add_roles.assert_not_awaited()
        member.roles = []
        member.add_roles.side_effect = forbidden()
        self.assertEqual(await grant_raider_role(self.bot, member, guild), 'The Raider role could not be applied.')

        self.bot.role_names = ('Warden',)
        panel = NS(bot=self.bot)
        self.conn.execute('CREATE TABLE IF NOT EXISTS Timezone (player_id INTEGER PRIMARY KEY, timezone TEXT)')
        self.conn.execute('INSERT INTO Specs (player_id, Warden) VALUES (9, 1)')
        view = ProfileView(panel, 9, 1)
        self.assertTrue(view.has_saved_spec)
        member.add_roles.side_effect = None
        member.roles = []
        interaction = NS(
            user=member, guild=guild, guild_id=1,
            response=NS(edit_message=AsyncMock(), send_message=AsyncMock()),
            followup=NS(send=AsyncMock()),
        )
        pending = list(view.children)
        save = None
        while pending:
            child = pending.pop()
            if getattr(child, 'label', None) == 'Save':
                save = child
                break
            pending.extend(getattr(child, 'children', []) or [])
        await save.callback(interaction)
        member.add_roles.assert_awaited()
        interaction.followup.send.assert_not_awaited()

    async def test_calendar_pings_only_a_newly_listed_raid(self):
        self.conn.execute("INSERT INTO Settings (guild_id, calendar, raider_role) VALUES (1, '5/6', 44)")
        calendar = CalendarCog(self.bot)
        calendar.remember_current_notices(1)
        posted = NS(id=99)
        removed = NS(delete=AsyncMock())
        channel = NS(id=5, send=AsyncMock(return_value=posted), get_partial_message=Mock(return_value=removed))
        self.channels[5] = channel
        await calendar.update_calendar(1)
        channel.send.assert_awaited_once()
        self.assertIn('embeds', channel.send.await_args.kwargs)
        channel.get_partial_message.assert_called_with(6)
        removed.delete.assert_awaited_once()
        self.assertEqual(self.conn.execute('SELECT calendar FROM Settings WHERE guild_id=1').fetchone()[0], '5/99')
        start = int(time.time()) + 8000
        self.cog.store.write('''INSERT INTO Raids
            (raid_id,channel_id,guild_id,organizer_id,name,tier,time,roster,size)
            VALUES (101,101,1,9,'Garden','T2',?,0,12)''', (start,))
        self.cog.store.add_event(101, self.cog.store.settings(1))
        self.cog.store.add_copy(101, 1, 101, 101, 11)
        await calendar.update_calendar(1)
        self.assertEqual(channel.send.await_count, 3)
        body = channel.send.await_args_list[1].args[0]
        self.assertIn('<@&44>', body)
        self.assertIn('Garden T2', body)
        self.assertIn('https://discord.com/channels/1/101/101', body)
        self.assertEqual(channel.send.await_args_list[1].kwargs['allowed_mentions'].roles[0].id, 44)
        self.assertIn('embeds', channel.send.await_args_list[2].kwargs)
        await calendar.update_calendar(1)
        self.assertEqual(channel.send.await_count, 4)
        message = NS(guild=self.guilds[1], author=NS(bot=False, id=3), channel=channel, id=8)
        await calendar.on_message(message)
        self.assertEqual(channel.send.await_count, 5)
        await calendar.on_message(NS(guild=self.guilds[1], author=NS(bot=True, id=1), channel=channel, id=99))
        self.assertEqual(channel.send.await_count, 5)


def not_found():
    return discord.NotFound(Mock(status=404, reason='nf'), 'missing')


class CalendarEventTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.execute('CREATE TABLE Settings (guild_id INTEGER PRIMARY KEY, guild_events INTEGER, calendar TEXT)')
        self.conn.execute('CREATE TABLE Raids (raid_id INTEGER PRIMARY KEY, channel_id INTEGER, guild_id INTEGER, '
                          'name TEXT, tier TEXT, boss TEXT, time INTEGER)')
        self.cog = CalendarCog(NS(conn=self.conn, get_cog=lambda name: None, guilds=[]))
        self.created = NS(id=77)
        self.guild = NS(id=1, create_scheduled_event=AsyncMock(return_value=self.created),
                        fetch_scheduled_event=AsyncMock())

    def settings(self, events, calendar, event_id=None):
        self.conn.execute('INSERT OR REPLACE INTO Settings (guild_id, guild_events, calendar, calendar_event_id) VALUES (1,?,?,?)',
                          (events, calendar, event_id))

    def stored_id(self):
        return self.conn.execute('SELECT calendar_event_id FROM Settings WHERE guild_id=1').fetchone()[0]

    async def test_creates_event_scheduled_for_tomorrow(self):
        self.settings(1, '5/6')
        await self.cog.ensure_calendar_event(self.guild)
        kwargs = self.guild.create_scheduled_event.await_args.kwargs
        self.assertEqual(kwargs['location'], 'https://discord.com/channels/1/5/6')
        self.assertIn('Full calendar: https://discord.com/channels/1/5/6', kwargs['description'])
        lead = kwargs['start_time'] - datetime.now(timezone.utc)
        self.assertTrue(timedelta(hours=23) < lead <= timedelta(days=1))
        self.assertEqual(self.stored_id(), 77)

    async def test_skips_without_setting_or_calendar(self):
        for events, calendar in ((0, '5/6'), (1, None)):
            self.settings(events, calendar)
            await self.cog.ensure_calendar_event(self.guild)
        self.guild.create_scheduled_event.assert_not_awaited()

    async def test_pushes_start_back_to_tomorrow_when_close(self):
        self.settings(1, '5/6', 77)
        event = NS(status=discord.EventStatus.scheduled, location='https://discord.com/channels/1/5/6',
                   description=self.cog.calendar_event_description(1, '5', '6'),
                   start_time=datetime.now(timezone.utc) + timedelta(hours=2), edit=AsyncMock())
        self.guild.fetch_scheduled_event.return_value = event
        await self.cog.ensure_calendar_event(self.guild)
        self.assertEqual(set(event.edit.await_args.kwargs), {'start_time', 'end_time'})
        event.start_time = datetime.now(timezone.utc) + timedelta(hours=20)
        event.edit.reset_mock()
        await self.cog.ensure_calendar_event(self.guild)
        event.edit.assert_not_awaited()

    async def test_replaces_live_event_with_scheduled_one(self):
        self.settings(1, '5/6', 50)
        live = NS(status=discord.EventStatus.active, delete=AsyncMock())
        self.guild.fetch_scheduled_event.return_value = live
        await self.cog.ensure_calendar_event(self.guild)
        live.delete.assert_awaited_once()
        self.guild.create_scheduled_event.assert_awaited_once()

    async def test_recreates_missing_event(self):
        self.settings(1, '5/6', 50)
        self.guild.fetch_scheduled_event.side_effect = not_found()
        await self.cog.ensure_calendar_event(self.guild)
        self.guild.create_scheduled_event.assert_awaited_once()
        self.assertEqual(self.stored_id(), 77)

    async def test_disabling_removes_event(self):
        self.settings(0, '5/6', 77)
        event = NS(delete=AsyncMock())
        self.guild.fetch_scheduled_event.return_value = event
        await self.cog.ensure_calendar_event(self.guild)
        event.delete.assert_awaited_once()
        self.assertIsNone(self.stored_id())


class LiveEventTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.executescript("""
            CREATE TABLE Settings (guild_id INTEGER PRIMARY KEY, guild_events INTEGER, calendar TEXT);
            CREATE TABLE Raids (raid_id INTEGER PRIMARY KEY, channel_id INTEGER, guild_id INTEGER,
                                name TEXT, tier TEXT, boss TEXT, time INTEGER);
            INSERT INTO Settings VALUES (1, 1, NULL);
        """)
        self.cog = CalendarCog(NS(conn=self.conn, get_cog=lambda name: None, guilds=[]))
        self.live = NS(id=88, start=AsyncMock(), delete=AsyncMock())
        self.guild = NS(id=1, create_scheduled_event=AsyncMock(return_value=self.live),
                        fetch_scheduled_event=AsyncMock(return_value=self.live))

    def raid(self, raid_id, offset):
        now = int(datetime.now(timezone.utc).timestamp())
        self.conn.execute('INSERT INTO Raids VALUES (?,5,1,?,?,NULL,?)', (raid_id, 'Run', 'T2', now + offset))

    async def test_only_running_events_go_live_and_are_removed_after(self):
        self.raid(10, -600)
        self.raid(11, 7 * 86400)
        await self.cog.sync_live_events(self.guild)
        self.guild.create_scheduled_event.assert_awaited_once()
        self.assertEqual(self.guild.create_scheduled_event.await_args.kwargs['name'], 'Run T2')
        self.live.start.assert_awaited_once()
        await self.cog.sync_live_events(self.guild)
        self.guild.create_scheduled_event.assert_awaited_once()
        self.conn.execute('UPDATE Raids SET time=time-86400 WHERE raid_id=10')
        await self.cog.sync_live_events(self.guild)
        self.live.delete.assert_awaited_once()
        self.assertEqual(self.conn.execute('SELECT count(*) FROM LiveEvents').fetchone()[0], 0)

    async def test_description_lists_next_five_unstarted_runs(self):
        self.raid(10, -600)
        for n in range(7):
            self.raid(20 + n, 3600 * (n + 1))
        text = self.cog.calendar_event_description(1, 5, 6)
        self.assertLessEqual(len(text), 1000)
        self.assertNotIn('/5/10', text)
        self.assertEqual([n for n in range(20, 27) if f'/5/{n}' in text], [20, 21, 22, 23, 24])
        self.assertTrue(text.endswith('Full calendar: https://discord.com/channels/1/5/6'))

    async def test_disabled_server_gets_no_live_events(self):
        self.conn.execute('UPDATE Settings SET guild_events=0')
        self.raid(10, -600)
        await self.cog.sync_live_events(self.guild)
        self.guild.create_scheduled_event.assert_not_awaited()



if __name__ == '__main__':
    unittest.main()
