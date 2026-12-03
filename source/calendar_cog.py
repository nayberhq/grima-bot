import asyncio
import dateparser
import discord
import logging
import pytz
import re
import sqlite3

from datetime import datetime, timedelta, timezone
from discord import app_commands
from discord.ext import commands

from database import select_one, select_order, upsert
from utils import chunks
from event_store import EventStore

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


@app_commands.guild_only()
class CalendarCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.conn = bot.conn
        EventStore(self.conn)
        columns = {r[1] for r in self.conn.execute('PRAGMA table_info(Settings)')}
        if 'calendar_event_id' not in columns:
            self.conn.execute('ALTER TABLE Settings ADD COLUMN calendar_event_id INTEGER')
        if 'raider_role' not in columns:
            self.conn.execute('ALTER TABLE Settings ADD COLUMN raider_role INTEGER')
        self.conn.execute('CREATE TABLE IF NOT EXISTS LiveEvents (guild_id INTEGER, raid_id INTEGER, event_id INTEGER, '
                          'PRIMARY KEY (guild_id, raid_id))')
        self.conn.execute('CREATE TABLE IF NOT EXISTS CalendarNotified (guild_id INTEGER, raid_id INTEGER, '
                          'PRIMARY KEY (guild_id, raid_id))')
        self.conn.execute('CREATE TABLE IF NOT EXISTS CalendarNoticeSeed (guild_id INTEGER PRIMARY KEY)')
        self.conn.commit()
        self._seed_saved_calendars()
        self.time_cog = bot.get_cog('TimeCog')
        self.upcoming_events = None
        self.cached_events_at = None
        self._calendars_refreshed = False
        self._stick_locks = {}

    async def cog_load(self):
        self.bot.add_view(CalendarView(self))

    @commands.Cog.listener()
    async def on_ready(self):
        if self._calendars_refreshed:
            return
        self._calendars_refreshed = True
        await self.refresh_saved_calendars()

    async def refresh_saved_calendars(self):
        """Replace the calendar buttons on messages saved before this version."""
        try:
            rows = self.conn.execute(
                "SELECT guild_id FROM Settings WHERE calendar IS NOT NULL AND calendar != ''").fetchall()
        except sqlite3.OperationalError:
            return
        for (guild_id,) in rows:
            await self.update_calendar(guild_id)

    def is_raid_leader(self, user, guild):
        """True when this server has no raid leader role, or the member holds it."""
        if getattr(getattr(user, 'guild_permissions', None), 'administrator', False):
            return True
        raid_leader_id = select_one(self.conn, 'Settings', ['raid_leader'], ['guild_id'], [guild.id])
        if not raid_leader_id:
            return True
        getter = getattr(guild, 'get_role', None)
        raid_leader = getter(raid_leader_id) if getter else None
        if raid_leader is None:
            return True
        return raid_leader in user.roles

    async def post_calendar(self, guild_id, channel):
        embeds = self.calendar_embeds(guild_id)
        msg = await channel.send(embeds=embeds, view=CalendarView(self))
        ids = "{0}/{1}".format(channel.id, msg.id)
        upsert(self.conn, 'Settings', ['calendar'], [ids], ['guild_id'], [guild_id])
        self.conn.commit()
        self.remember_current_notices(guild_id)
        await self.ensure_calendar_event(channel.guild)

    async def update_calendar(self, guild_id):
        conn = self.bot.conn
        res = select_one(conn, 'Settings', ['calendar'], ['guild_id'], [guild_id])
        if not res:
            return
        result = res.split("/")
        chn_id = int(result[0])
        msg_id = int(result[1])
        chn = self.bot.get_channel(chn_id)
        try:
            msg = chn.get_partial_message(msg_id)
        except AttributeError:
            logger.warning("Calendar channel not found for guild {0}.".format(guild_id))
            res = upsert(conn, 'Settings', ['calendar'], [None], ['guild_id'], [guild_id])
            if res:
                conn.commit()
            await self._drop_calendar_event(guild_id)
            return

        try:
            await self.notify_raiders(guild_id, chn)
            await self.stick_calendar(guild_id, chn)
            guild = self.bot.get_guild(guild_id) if hasattr(self.bot, 'get_guild') else None
            if guild:
                await self.ensure_calendar_event(guild)
        except discord.Forbidden:
            logger.warning("Calendar access restricted for guild {0}.".format(guild_id))
            return
        except discord.NotFound:
            logger.warning("Calendar post not found for guild {0}.".format(guild_id))
            upsert(conn, 'Settings', ['calendar'], [None], ['guild_id'], [guild_id])
            conn.commit()
            await self._drop_calendar_event(guild_id)
            return
        except discord.HTTPException as e:
            logger.warning("Failed to update calendar for guild {0}.".format(guild_id))
            logger.warning(e)
            return

    async def _drop_calendar_event(self, guild_id):
        guild = self.bot.get_guild(guild_id)
        if guild:
            await self.remove_calendar_event(guild)

    def _open_poll_kind(self):
        return '''(SELECT p.kind FROM EventPolls p WHERE p.raid_id=r.raid_id AND p.resolved=0)'''

    def _calendar_raids(self, guild_id):
        conn = self.bot.conn
        poll_kind = self._open_poll_kind()
        return conn.execute(f'''SELECT r.channel_id,r.raid_id,r.name,r.tier,r.time,r.guild_id,{poll_kind},r.guild_id FROM Raids r
            LEFT JOIN SharedEvents e USING (raid_id) WHERE r.guild_id=?
            AND (e.raid_id IS NULL OR (e.cancelled=0 AND r.time+e.duration>CAST(strftime('%s','now') AS INTEGER)))
            AND NOT EXISTS (SELECT 1 FROM EventPolls tp WHERE tp.raid_id=r.raid_id AND tp.kind='time' AND tp.resolved=0)
            UNION ALL SELECT c.thread_id,c.message_id,r.name,r.tier,r.time,r.guild_id,{poll_kind},c.guild_id
            FROM EventCopies c JOIN Raids r USING (raid_id) JOIN SharedEvents e USING (raid_id)
            WHERE c.guild_id=? AND r.guild_id!=? AND e.cancelled=0
            AND r.time+e.duration>CAST(strftime('%s','now') AS INTEGER)
            AND NOT EXISTS (SELECT 1 FROM EventPolls tp WHERE tp.raid_id=r.raid_id AND tp.kind='time' AND tp.resolved=0)
            UNION ALL SELECT r.channel_id,r.raid_id,r.name,r.tier,r.time,r.guild_id,{poll_kind},r.guild_id
            FROM WatchCalendar w JOIN Raids r USING (raid_id) JOIN SharedEvents e USING (raid_id)
            WHERE w.guild_id=? AND r.guild_id!=? AND e.cancelled=0
            AND r.time+e.duration>CAST(strftime('%s','now') AS INTEGER)
            AND NOT EXISTS (SELECT 1 FROM EventCopies c WHERE c.raid_id=r.raid_id AND c.guild_id=w.guild_id)
            AND NOT EXISTS (SELECT 1 FROM EventPolls tp WHERE tp.raid_id=r.raid_id AND tp.kind='time' AND tp.resolved=0)
            ORDER BY 5''', (guild_id, guild_id, guild_id, guild_id, guild_id)).fetchall()

    def _calendar_polls(self, guild_id):
        """Open polls posted on this server, including mirrors of a poll that already has copies."""
        return self.bot.conn.execute('''SELECT c.thread_id,c.message_id,r.name,r.tier,r.time,r.guild_id,p.kind,c.guild_id
            FROM EventCopies c JOIN Raids r USING (raid_id) JOIN SharedEvents e USING (raid_id)
            JOIN EventPolls p ON p.raid_id=r.raid_id AND p.resolved=0
            WHERE c.guild_id=? AND c.locked=0 AND e.cancelled=0
            AND (p.kind='time' OR r.time+e.duration>CAST(strftime('%s','now') AS INTEGER))
            UNION ALL SELECT r.channel_id,r.raid_id,r.name,r.tier,r.time,r.guild_id,p.kind,r.guild_id
            FROM WatchCalendar w JOIN Raids r USING (raid_id) JOIN SharedEvents e USING (raid_id)
            JOIN EventPolls p ON p.raid_id=r.raid_id AND p.resolved=0
            WHERE w.guild_id=? AND e.cancelled=0
            AND NOT EXISTS (SELECT 1 FROM EventCopies c WHERE c.raid_id=r.raid_id AND c.guild_id=w.guild_id)
            AND (p.kind='time' OR r.time+e.duration>CAST(strftime('%s','now') AS INTEGER))
            ORDER BY 5''', (guild_id, guild_id)).fetchall()

    def calendar_server_links_embed(self, guild_id, raids, extra=()):
        shown = list(raids[:20]) + list(extra)
        host_ids = []
        seen = set()
        if any(r[5] == guild_id for r in shown):
            host_ids.append(guild_id)
            seen.add(guild_id)
        for raid in shown:
            source_guild_id = raid[5]
            if source_guild_id not in seen:
                host_ids.append(source_guild_id)
                seen.add(source_guild_id)
        if not host_ids:
            return None
        store = EventStore(self.conn)
        lines = []
        for source_guild_id in host_ids:
            invite_row = store.one('SELECT url FROM SourceInvites WHERE guild_id=?', (source_guild_id,))
            url = invite_row['url'] if invite_row else _('Invite unavailable')
            source_guild = self.bot.get_guild(source_guild_id) if hasattr(self.bot, 'get_guild') else None
            fallback_name = getattr(source_guild, 'name', None) if source_guild else None
            name = fallback_name or f'Server {source_guild_id}'
            badge = store.guild_badge(source_guild_id, fallback_name=fallback_name)
            prefix = f"{badge} " if badge else ""
            lines.append(f"{prefix}**{name}**: {url}")
        return discord.Embed(
            title=_('Server links'),
            description='\n'.join(lines),
            colour=discord.Colour(0x3498db),
        )

    def _server_tz(self, guild_id):
        name = None
        time_cog = self.bot.get_cog('TimeCog') if hasattr(self.bot, 'get_cog') else None
        if time_cog:
            name = time_cog.get_server_timezone(guild_id)
        name = name or getattr(self.bot, 'server_tz', None) or 'UTC'
        try:
            return pytz.timezone(name)
        except pytz.UnknownTimeZoneError:
            return pytz.utc

    def _run_line(self, guild_id, raid, store):
        source_guild_id = raid[5]
        source_guild = self.bot.get_guild(source_guild_id) if hasattr(self.bot, 'get_guild') else None
        fallback_name = getattr(source_guild, 'name', None) if source_guild else None
        badge = store.guild_badge(source_guild_id, fallback_name=fallback_name)
        prefix = f"{badge} " if badge else ""
        label = f"{raid[2]} {raid[3]}" if raid[3] else raid[2]
        if len(raid) > 6 and raid[6]:
            label = f"{label} (poll)"
        link_guild = raid[7] if len(raid) > 7 and raid[7] else guild_id
        link = f"https://discord.com/channels/{link_guild}/{raid[0]}/{raid[1]}"
        return f"<t:{int(raid[4])}:f> · {prefix}[{label}](<{link}>)"

    def _poll_line(self, guild_id, poll, store):
        line = self._run_line(guild_id, poll, store)
        if poll[6] == 'time':
            source_guild_id = poll[5]
            source_guild = self.bot.get_guild(source_guild_id) if hasattr(self.bot, 'get_guild') else None
            fallback_name = getattr(source_guild, 'name', None) if source_guild else None
            badge = store.guild_badge(source_guild_id, fallback_name=fallback_name)
            prefix = f"{badge} " if badge else ""
            label = f"{poll[2]} {poll[3]}" if poll[3] else poll[2]
            link_guild = poll[7] if len(poll) > 7 and poll[7] else guild_id
            link = f"https://discord.com/channels/{link_guild}/{poll[0]}/{poll[1]}"
            return f"{prefix}[{label} (time poll)](<{link}>)"
        return line

    def calendar_polls_embed(self, guild_id, polls):
        if not polls:
            return None
        store = EventStore(self.conn)
        lines = [self._poll_line(guild_id, poll, store) for poll in polls[:20]]
        return discord.Embed(
            title=_('Open polls'),
            description='\n'.join(lines),
            colour=discord.Colour(0x3498db),
        )

    def calendar_runs_embed(self, guild_id, raids):
        store = EventStore(self.conn)
        title = _("Scheduled runs:")
        desc = _("Click the link to sign up!")
        embed = discord.Embed(title=title, description=desc, colour=discord.Colour(0x3498db))
        tz = self._server_tz(guild_id)
        days = []
        for raid in raids[:20]:
            day = datetime.fromtimestamp(int(raid[4]), tz)
            header = f"{day.strftime('%A, %b')} {day.day} ({day.strftime('%Z')})"
            if not days or days[-1][0] != header:
                days.append((header, []))
            days[-1][1].append(self._run_line(guild_id, raid, store))
        for header, lines in days:
            name, value = header, ''
            for line in lines:
                if value and len(value) + 1 + len(line) > 1024:
                    embed.add_field(name=name, value=value, inline=False)
                    name, value = f"{header} (cont.)", ''
                value = f"{value}\n{line}" if value else line
            embed.add_field(name=name, value=value, inline=False)
        embed.set_footer(text=_("Last updated"))
        embed.timestamp = datetime.now()
        return embed

    def _seed_saved_calendars(self):
        """Record raids already on each calendar so the first run after this change does not ping them."""
        try:
            rows = self.conn.execute(
                "SELECT guild_id FROM Settings WHERE calendar IS NOT NULL AND calendar != ''").fetchall()
        except sqlite3.OperationalError:
            return
        for (guild_id,) in rows:
            if self.conn.execute('SELECT 1 FROM CalendarNoticeSeed WHERE guild_id=?', (guild_id,)).fetchone():
                continue
            self.remember_current_notices(guild_id)

    def remember_current_notices(self, guild_id):
        for row in self.notice_raids(guild_id):
            self.conn.execute(
                'INSERT OR IGNORE INTO CalendarNotified (guild_id, raid_id) VALUES (?,?)', (guild_id, row[0]))
        self.conn.execute('INSERT OR IGNORE INTO CalendarNoticeSeed (guild_id) VALUES (?)', (guild_id,))
        self.conn.commit()

    def notice_raids(self, guild_id):
        """Raid ids currently shown on this server's calendar, with a link to the thread."""
        rows = self.bot.conn.execute('''
            SELECT raid_id, name, tier, time, channel_id, message_id, link_guild FROM (
                SELECT r.raid_id, r.name, r.tier, r.time, r.channel_id, r.raid_id AS message_id, r.guild_id AS link_guild
                FROM Raids r LEFT JOIN SharedEvents e USING (raid_id) WHERE r.guild_id=?
                AND (e.raid_id IS NULL OR (e.cancelled=0 AND r.time+e.duration>CAST(strftime('%s','now') AS INTEGER)))
                AND NOT EXISTS (SELECT 1 FROM EventPolls tp WHERE tp.raid_id=r.raid_id AND tp.kind='time' AND tp.resolved=0)
                UNION
                SELECT r.raid_id, r.name, r.tier, r.time, c.thread_id, c.message_id, c.guild_id
                FROM EventCopies c JOIN Raids r USING (raid_id) JOIN SharedEvents e USING (raid_id)
                WHERE c.guild_id=? AND r.guild_id!=? AND e.cancelled=0
                AND r.time+e.duration>CAST(strftime('%s','now') AS INTEGER)
                AND NOT EXISTS (SELECT 1 FROM EventPolls tp WHERE tp.raid_id=r.raid_id AND tp.kind='time' AND tp.resolved=0)
                UNION
                SELECT r.raid_id, r.name, r.tier, r.time, r.channel_id, r.raid_id, r.guild_id
                FROM WatchCalendar w JOIN Raids r USING (raid_id) JOIN SharedEvents e USING (raid_id)
                WHERE w.guild_id=? AND r.guild_id!=? AND e.cancelled=0
                AND r.time+e.duration>CAST(strftime('%s','now') AS INTEGER)
                AND NOT EXISTS (SELECT 1 FROM EventCopies c WHERE c.raid_id=r.raid_id AND c.guild_id=w.guild_id)
                AND NOT EXISTS (SELECT 1 FROM EventPolls tp WHERE tp.raid_id=r.raid_id AND tp.kind='time' AND tp.resolved=0)
                UNION
                SELECT r.raid_id, r.name, r.tier, r.time, c.thread_id, c.message_id, c.guild_id
                FROM EventCopies c JOIN Raids r USING (raid_id) JOIN SharedEvents e USING (raid_id)
                JOIN EventPolls p ON p.raid_id=r.raid_id AND p.resolved=0
                WHERE c.guild_id=? AND c.locked=0 AND e.cancelled=0
                AND (p.kind='time' OR r.time+e.duration>CAST(strftime('%s','now') AS INTEGER))
                UNION
                SELECT r.raid_id, r.name, r.tier, r.time, r.channel_id, r.raid_id, r.guild_id
                FROM WatchCalendar w JOIN Raids r USING (raid_id) JOIN SharedEvents e USING (raid_id)
                JOIN EventPolls p ON p.raid_id=r.raid_id AND p.resolved=0
                WHERE w.guild_id=? AND e.cancelled=0
                AND NOT EXISTS (SELECT 1 FROM EventCopies c WHERE c.raid_id=r.raid_id AND c.guild_id=w.guild_id)
                AND (p.kind='time' OR r.time+e.duration>CAST(strftime('%s','now') AS INTEGER))
            )''', (guild_id, guild_id, guild_id, guild_id, guild_id, guild_id, guild_id)).fetchall()
        found = {}
        for row in rows:
            found[row[0]] = row
        return list(found.values())

    async def notify_raiders(self, guild_id, channel):
        """Mention the Raider role once for each raid that newly appears on the calendar."""
        if not self.conn.execute('SELECT 1 FROM CalendarNoticeSeed WHERE guild_id=?', (guild_id,)).fetchone():
            self.remember_current_notices(guild_id)
            return
        current = self.notice_raids(guild_id)
        known = {row[0] for row in self.conn.execute(
            'SELECT raid_id FROM CalendarNotified WHERE guild_id=?', (guild_id,))}
        fresh = [row for row in current if row[0] not in known]
        role_id = select_one(self.conn, 'Settings', ['raider_role'], ['guild_id'], [guild_id])
        if not role_id:
            for row in fresh:
                self.conn.execute(
                    'INSERT OR IGNORE INTO CalendarNotified (guild_id, raid_id) VALUES (?,?)', (guild_id, row[0]))
            self.conn.commit()
            return
        mention = discord.Object(id=int(role_id))
        sent = False
        for raid_id, name, tier, when, channel_id, message_id, link_guild in fresh:
            label = f"{name} {tier}".strip() if tier else str(name)
            link = f"https://discord.com/channels/{link_guild}/{channel_id}/{message_id}"
            try:
                await channel.send(
                    f"<@&{int(role_id)}> {label} <t:{int(when)}:F>\n{link}",
                    allowed_mentions=discord.AllowedMentions(everyone=False, users=False, roles=[mention]))
            except (discord.HTTPException, AttributeError):
                logger.warning("Could not notify raiders about raid %s", raid_id, exc_info=True)
                continue
            sent = True
            self.conn.execute(
                'INSERT OR IGNORE INTO CalendarNotified (guild_id, raid_id) VALUES (?,?)', (guild_id, raid_id))
        self.conn.commit()
        return sent

    @commands.Cog.listener()
    async def on_message(self, message):
        """Keep the calendar as the last message in its channel."""
        if not getattr(message, 'guild', None) or getattr(getattr(message, 'author', None), 'bot', False):
            return
        stored = select_one(self.conn, 'Settings', ['calendar'], ['guild_id'], [message.guild.id])
        if not stored or '/' not in str(stored):
            return
        channel_id, _message_id = str(stored).split('/', 1)
        channel = getattr(message, 'channel', None)
        if channel is None or str(getattr(channel, 'id', '')) != channel_id:
            return
        await self.stick_calendar(message.guild.id, channel)

    async def stick_calendar(self, guild_id, channel):
        """Repost the calendar so it stays at the bottom of the channel."""
        lock = self._stick_locks.setdefault(guild_id, asyncio.Lock())
        async with lock:
            await self._stick_calendar(guild_id, channel)

    async def _stick_calendar(self, guild_id, channel):
        stored = select_one(self.conn, 'Settings', ['calendar'], ['guild_id'], [guild_id])
        old_channel_id = old_message_id = None
        if stored and '/' in str(stored):
            old_channel_id, old_message_id = str(stored).split('/', 1)
        try:
            message = await channel.send(embeds=self.calendar_embeds(guild_id), view=CalendarView(self))
        except (discord.HTTPException, AttributeError):
            logger.warning("Could not repost the calendar for guild %s", guild_id, exc_info=True)
            return
        channel_id = getattr(channel, 'id', None) or old_channel_id
        upsert(self.conn, 'Settings', ['calendar'], [f"{channel_id}/{message.id}"], ['guild_id'], [guild_id])
        self.conn.commit()
        if old_message_id and str(message.id) != str(old_message_id):
            try:
                await channel.get_partial_message(int(old_message_id)).delete()
            except (discord.HTTPException, AttributeError, ValueError):
                logger.warning("Could not remove the previous calendar message %s", old_message_id, exc_info=True)

    def activity_raids(self, guild_id):
        """Scheduled runs a leader can open from the calendar activity. Open polls are excluded."""
        return self.bot.conn.execute('''
            SELECT DISTINCT raid_id, name, tier, time, guild_id FROM (
                SELECT r.raid_id, r.name, r.tier, r.time, r.guild_id FROM Raids r
                LEFT JOIN SharedEvents e USING (raid_id) WHERE r.guild_id=?
                AND (e.raid_id IS NULL OR (e.cancelled=0 AND r.time+e.duration>CAST(strftime('%s','now') AS INTEGER)))
                AND NOT EXISTS (SELECT 1 FROM EventPolls p WHERE p.raid_id=r.raid_id AND p.resolved=0)
                UNION
                SELECT r.raid_id, r.name, r.tier, r.time, r.guild_id
                FROM EventCopies c JOIN Raids r USING (raid_id) JOIN SharedEvents e USING (raid_id)
                WHERE c.guild_id=? AND r.guild_id!=? AND e.cancelled=0
                AND r.time+e.duration>CAST(strftime('%s','now') AS INTEGER)
                AND NOT EXISTS (SELECT 1 FROM EventPolls p WHERE p.raid_id=r.raid_id AND p.resolved=0)
                UNION
                SELECT r.raid_id, r.name, r.tier, r.time, r.guild_id
                FROM WatchCalendar w JOIN Raids r USING (raid_id) JOIN SharedEvents e USING (raid_id)
                WHERE w.guild_id=? AND r.guild_id!=? AND e.cancelled=0
                AND r.time+e.duration>CAST(strftime('%s','now') AS INTEGER)
                AND NOT EXISTS (SELECT 1 FROM EventCopies c WHERE c.raid_id=r.raid_id AND c.guild_id=w.guild_id)
                AND NOT EXISTS (SELECT 1 FROM EventPolls p WHERE p.raid_id=r.raid_id AND p.resolved=0)
            ) ORDER BY time''', (guild_id, guild_id, guild_id, guild_id, guild_id)).fetchall()

    def calendar_embeds(self, guild_id):
        raids = self._calendar_raids(guild_id)
        polls = self._calendar_polls(guild_id)
        embeds = []
        links = self.calendar_server_links_embed(guild_id, raids, polls)
        if links is not None:
            embeds.append(links)
        polls_embed = self.calendar_polls_embed(guild_id, polls)
        if polls_embed is not None:
            embeds.append(polls_embed)
        embeds.append(self.calendar_runs_embed(guild_id, raids))
        return embeds

    def calendar_embed(self, guild_id):
        return self.calendar_runs_embed(guild_id, self._calendar_raids(guild_id))

    CALENDAR_EVENT_NAME = "Raid calendar"
    CALENDAR_EVENT_LEAD = timedelta(days=1)
    CALENDAR_EVENT_RENEW = timedelta(hours=12)
    CALENDAR_EVENT_LENGTH = timedelta(hours=1)

    CALENDAR_EVENT_UPCOMING = 5
    EVENT_DESCRIPTION_LIMIT = 1000

    def calendar_event_description(self, guild_id, channel_id, msg_id):
        """Next runs that have not started, plus the full calendar link, within Discord's limit."""
        now = datetime.now(timezone.utc).timestamp()
        calendar = f"https://discord.com/channels/{guild_id}/{channel_id}/{msg_id}"
        footer = f"Full calendar: {calendar}"
        upcoming = [r for r in self._calendar_raids(guild_id) if int(r[4]) > now][:self.CALENDAR_EVENT_UPCOMING]
        lines = []
        for raid in upcoming:
            start = int(raid[4])
            label = f"{raid[2]} {raid[3]}" if raid[3] else raid[2]
            if len(raid) > 6 and raid[6]:
                label = f"{label} (poll)"
            link_guild = raid[7] if len(raid) > 7 and raid[7] else guild_id
            lines.append(f"<t:{start}:f> (<t:{start}:R>) · {label}\n"
                         f"https://discord.com/channels/{link_guild}/{raid[0]}/{raid[1]}")
        header = "Next runs:" if lines else "No upcoming runs yet."
        while lines and len("\n\n".join([header, *lines, footer])) > self.EVENT_DESCRIPTION_LIMIT:
            lines.pop()
        return "\n\n".join([header, *lines, footer])[:self.EVENT_DESCRIPTION_LIMIT]

    async def ensure_calendar_event(self, guild):
        """Keep one event scheduled for tomorrow pointing at the calendar, or remove it."""
        row = self.conn.execute('SELECT guild_events, calendar, calendar_event_id FROM Settings WHERE guild_id=?',
                                (guild.id,)).fetchone()
        if not row or not row[0] or not row[1] or '/' not in str(row[1]):
            await self.remove_calendar_event(guild)
            return
        channel_id, msg_id = str(row[1]).split('/')
        location = f"https://discord.com/channels/{guild.id}/{channel_id}/{msg_id}"
        description = self.calendar_event_description(guild.id, channel_id, msg_id)
        now = datetime.now(timezone.utc)
        start_time = now + self.CALENDAR_EVENT_LEAD
        end_time = start_time + self.CALENDAR_EVENT_LENGTH
        event = None
        if row[2]:
            try:
                event = await guild.fetch_scheduled_event(row[2], with_counts=False)
            except discord.NotFound:
                event = None
            except discord.HTTPException:
                logger.warning("Could not fetch calendar event for guild %s", guild.id, exc_info=True)
                return
        try:
            if event is not None and event.status != discord.EventStatus.scheduled:
                if event.status == discord.EventStatus.active:
                    await event.delete()
                event = None
            if event is None:
                event = await guild.create_scheduled_event(
                    name=self.CALENDAR_EVENT_NAME, start_time=start_time, end_time=end_time,
                    entity_type=discord.EntityType.external, privacy_level=discord.PrivacyLevel.guild_only,
                    location=location, description=description)
                upsert(self.conn, 'Settings', ['calendar_event_id'], [event.id], ['guild_id'], [guild.id])
                self.conn.commit()
                return
            changes = {}
            if event.location != location:
                changes['location'] = location
            if event.description != description:
                changes['description'] = description
            if event.start_time - now < self.CALENDAR_EVENT_RENEW:
                changes['start_time'] = start_time
                changes['end_time'] = end_time
            if changes:
                await event.edit(**changes)
        except discord.Forbidden:
            logger.warning("Missing manage events permission for guild {0}".format(guild.id))
        except discord.HTTPException:
            logger.warning("Could not update calendar event for guild %s", guild.id, exc_info=True)

    async def remove_calendar_event(self, guild):
        event_id = select_one(self.conn, 'Settings', ['calendar_event_id'], ['guild_id'], [guild.id])
        if not event_id:
            return
        try:
            event = await guild.fetch_scheduled_event(event_id, with_counts=False)
            await event.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException:
            logger.warning("Could not delete calendar event for guild %s", guild.id, exc_info=True)
            return
        upsert(self.conn, 'Settings', ['calendar_event_id'], [None], ['guild_id'], [guild.id])
        self.conn.commit()

    async def ensure_all_calendar_events(self):
        for guild in self.bot.guilds:
            await self.ensure_calendar_event(guild)
            await self.sync_live_events(guild)

    def _live_runs(self, guild_id, now):
        return self.conn.execute('''SELECT r.raid_id, r.channel_id, r.raid_id, r.name, r.tier, r.boss,
                r.time + COALESCE(e.duration, 7200) FROM Raids r LEFT JOIN SharedEvents e USING (raid_id)
            WHERE r.guild_id=? AND COALESCE(e.cancelled, 0)=0 AND r.time<=? AND r.time+COALESCE(e.duration, 7200)>?
            UNION ALL SELECT r.raid_id, c.thread_id, c.message_id, r.name, r.tier, r.boss, r.time+e.duration
            FROM EventCopies c JOIN Raids r USING (raid_id) JOIN SharedEvents e USING (raid_id)
            WHERE c.guild_id=? AND r.guild_id!=? AND e.cancelled=0 AND r.time<=? AND r.time+e.duration>?''',
            (guild_id, now, now, guild_id, guild_id, now, now)).fetchall()

    async def sync_live_events(self, guild):
        """Show a live Discord event only while a run on this server's calendar is happening."""
        now = datetime.now(timezone.utc)
        enabled = select_one(self.conn, 'Settings', ['guild_events'], ['guild_id'], [guild.id])
        live = {row[0]: row for row in self._live_runs(guild.id, int(now.timestamp()))} if enabled else {}
        tracked = dict(self.conn.execute('SELECT raid_id, event_id FROM LiveEvents WHERE guild_id=?', (guild.id,)).fetchall())
        for raid_id, event_id in tracked.items():
            if raid_id in live:
                continue
            try:
                event = await guild.fetch_scheduled_event(event_id, with_counts=False)
                await event.delete()
            except discord.NotFound:
                pass
            except discord.HTTPException:
                logger.warning("Could not remove live event %s", event_id, exc_info=True)
                continue
            self.conn.execute('DELETE FROM LiveEvents WHERE guild_id=? AND raid_id=?', (guild.id, raid_id))
        for raid_id, (_raid, channel_id, msg_id, name, tier, boss, end_ts) in live.items():
            if raid_id in tracked:
                continue
            try:
                event = await guild.create_scheduled_event(
                    name=" ".join(filter(None, [name, tier])), start_time=now + timedelta(minutes=1),
                    end_time=datetime.fromtimestamp(end_ts, tz=timezone.utc),
                    entity_type=discord.EntityType.external, privacy_level=discord.PrivacyLevel.guild_only,
                    location=f"https://discord.com/channels/{guild.id}/{channel_id}/{msg_id}",
                    description=boss or None)
                await event.start()
            except discord.Forbidden:
                logger.warning("Missing manage events permission for guild {0}".format(guild.id))
                break
            except discord.HTTPException:
                logger.warning("Could not create live event for raid %s", raid_id, exc_info=True)
                continue
            self.conn.execute('INSERT OR REPLACE INTO LiveEvents VALUES (?,?,?)', (guild.id, raid_id, event.id))
        self.conn.commit()

    async def remove_legacy_raid_events(self):
        """Delete per-raid scheduled events left by older versions."""
        rows = self.conn.execute('SELECT raid_id, guild_id, event_id FROM Raids WHERE event_id IS NOT NULL').fetchall()
        for raid_id, guild_id, event_id in rows:
            guild = self.bot.get_guild(guild_id)
            if guild:
                try:
                    event = await guild.fetch_scheduled_event(event_id, with_counts=False)
                    await event.delete()
                except discord.NotFound:
                    pass
                except discord.HTTPException:
                    logger.warning("Could not delete legacy event %s", event_id, exc_info=True)
                    continue
            self.conn.execute('UPDATE Raids SET event_id=NULL WHERE raid_id=?', (raid_id,))
        self.conn.commit()

    async def get_events(self):
        current_time = datetime.now().timestamp()
        if self.cached_events_at and self.cached_events_at + 86400 > current_time:
            return self.upcoming_events

        event_url = "https://www.lotro.com/news/lotro-public-event-schedule-en"
        async with self.bot.http_session.get(event_url) as resp:
            if not resp.ok:
                logger.warning("Could not connect to lotro.com")
                return self.upcoming_events
            text = await resp.text()

        stripped = re.sub('<[^<]+?>', '', text)
        stripped = stripped.replace('\xa0', '')
        stripped = stripped.replace('&gt;', '>')
        # Let us hope this questionable pattern is stable enough
        pattern = r'ALL TIMES EASTERN/SERVER TIME(.*)Ends \(Eastern Time\)(.*)Share On:'

        prog = re.compile(pattern, flags=re.DOTALL)
        result = prog.search(stripped)
        events_data = result.group(2).strip().splitlines() + ['']
        events = [chunk for chunk in chunks(events_data, 5)]
        parsed_events = [(event[0], self.parse_event_time(event[1]), self.parse_event_time(event[2])) for event in events]

        cutoff_unlock = current_time - 30 * 86400
        cutoff_past = current_time - 86400
        cutoff_future = current_time + 60 * 86400

        upcoming_events = []
        for event in parsed_events:
            start_time = current_time
            if event[1]:
                start_time = event[1]
            if event[2]:
                if cutoff_past < event[2] and start_time < cutoff_future:
                    upcoming_events.append(event)
            else:
                if cutoff_unlock < start_time < cutoff_future:
                    upcoming_events.append(event)
            if start_time > cutoff_future:
                break

        self.cached_events_at = current_time
        self.upcoming_events = upcoming_events
        return upcoming_events

    async def events_embed(self, guild_id):
        events = await self.get_events()
        events = events[:25]

        title = _("Upcoming events:")
        embed = discord.Embed(title=title, colour=discord.Colour(0x3498db))
        for e in events:
            time_str = ""
            if e[1] and e[2]:
                time_str = f"<t:{e[1]}> -- <t:{e[2]}>"
            else:
                if e[1]:
                    time_str = f"From <t:{e[1]}>"
                if e[2]:
                    time_str = f"At <t:{e[2]}>"
            embed.add_field(name=e[0], value=time_str, inline=False)
        embed.set_footer(text=_("Last updated"))
        embed.timestamp = datetime.fromtimestamp(self.cached_events_at)
        return embed

    def parse_event_time(self, time_string):
        if not time_string:
            return None
        time_string = time_string.casefold()
        time_string = time_string.replace(" eastern", "")
        time_string = time_string.replace("approximately ", "")
        time = dateparser.parse(time_string)
        try:
            time = pytz.timezone("America/New_York").localize(time).timestamp()
        except:
            logger.info(f"Calendar failed to parse: {time_string}")
            return None
        return int(time)

    async def events_respond(self, interaction: discord.Interaction):
        await interaction.response.send_message(_("Waiting for lotro.com to respond..."))
        events = await self.events_embed(interaction.guild_id)
        await interaction.edit_original_response(content='', embed=events)


class CalendarView(discord.ui.View):
    """Subscribe and Profile on the calendar message."""

    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label='Subscribe', style=discord.ButtonStyle.primary, custom_id='calendar:subscribe')
    async def subscribe(self, interaction: discord.Interaction, button: discord.ui.Button):
        from command_panel import grant_raider_role
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message('Open this from a server calendar.', ephemeral=True)
            return
        role_id = select_one(self.cog.conn, 'Settings', ['raider_role'], ['guild_id'], [guild.id])
        if not role_id:
            await interaction.response.send_message(
                'Set a Raider role in /settings before subscribing.', ephemeral=True)
            return
        note = await grant_raider_role(self.cog.bot, interaction.user, guild)
        if note:
            await interaction.response.send_message(note, ephemeral=True)
            return
        await interaction.response.send_message('You are subscribed to calendar notices.', ephemeral=True)

    @discord.ui.button(label='Profile', style=discord.ButtonStyle.secondary, custom_id='calendar:profile')
    async def profile(self, interaction: discord.Interaction, button: discord.ui.Button):
        from command_panel import open_profile
        await open_profile(self.cog.bot, interaction)


async def setup(bot):
    await bot.add_cog(CalendarCog(bot))
    logger.info("Loaded Calendar Cog.")
