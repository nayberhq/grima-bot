import asyncio
import csv
import datetime
import discord
from discord import app_commands
from discord.ext import commands
from discord.ext import tasks
from enum import Enum
import emoji as Emoji
import hashlib
import itertools
import json
from pathlib import Path
import logging
import random
import re
import time
from typing import Optional

from database import create_table, count, delete, read_config_key, select, select_le, select_one, select_order, upsert
from time_cog import Time
from events_cog import time_entry_placeholder
from utils import get_match
from event_store import EventStore

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Create Enumerator class
try:
    with open('config.json', 'r') as f:
        config = json.load(f)
except FileNotFoundError:
    logger.warning(f"No config file found. Please create the file 'config.json', see GitHub for an example.")
role_names = read_config_key(config, 'CLASSES', True)
duo_spec = read_config_key(config, 'DUOSPEC', False)
Classes = Enum("Classes", role_names)

sign_up_delay = 3
assign_delay = 10

class RaidCog(commands.Cog):

    # Load raid (nick)names and size
    raid_lookup = dict()
    raid_size = dict()
    with open('list-of-raids.csv', 'r') as f:
        reader = csv.reader(f)
        for row in reader:
            raid_lookup[row[0]] = row[1]
            raid_size[row[1]] = int(row[2])

    def __init__(self, bot):
        self.bot = bot
        self.conn = bot.conn
        self.event_store = EventStore(self.conn)
        self.role_names = bot.role_names
        self.creep_names = bot.creep_names
        self.slots_class_names = bot.slots_class_names
        self.time_cog = bot.get_cog('TimeCog')
        self.calendar_cog = bot.get_cog('CalendarCog')

        create_table(self.conn, 'raid')
        create_table(self.conn, 'player')
        create_table(self.conn, 'assign')
        create_table(self.conn, 'specs')

        raids = select(self.conn, 'Raids', ['raid_id'])
        self.raids = [raid[0] for raid in raids]
        logger.info("We have loaded {} raids in memory.".format(len(self.raids)))

        self.update_call = {}

        # Emojis
        host_guild = bot.get_guild(bot.host_id)
        creep_guild = bot.get_guild(bot.creep_id)
        if not host_guild:
            # Use first guild as host
            host_guild = bot.guilds[0]
        if not creep_guild:
            # Use first guild as host
            creep_guild = bot.guilds[0]
        logger.info("Using emoji from {0}.".format(host_guild))
        logger.info("Using creep and multi spec emoji from {0}.".format(creep_guild))
        self.class_emojis = [emoji for emoji in host_guild.emojis if emoji.name in self.role_names]
        self.creep_emojis = [emoji for emoji in creep_guild.emojis if emoji.name in self.creep_names]
        specs = ["Red", "Blue", "Red_Blue", "Yellow", "Red_Yellow", "Blue_Yellow", "Triple"]
        self.specs = [""] + specs
        spec_names = ["_".join(element) for element in itertools.product(self.role_names, specs)]
        single_spec_emojis = [emoji for emoji in host_guild.emojis if emoji.name in spec_names]
        multi_spec_emojis = [emoji for emoji in creep_guild.emojis if emoji.name in spec_names]
        self.spec_emojis = single_spec_emojis + multi_spec_emojis
        self.emojis_dict = {emoji.name: str(emoji) for emoji in self.class_emojis + self.creep_emojis + self.spec_emojis}

        # Add raid views
        self.bot.add_view(RaidView(self))
        self.bot.add_view(CreepView(self))

    def spec_icon(self, name, mask):
        combined = self.emojis_dict.get(name + "_" + self.specs[mask])
        if combined:
            return combined
        singles = [self.emojis_dict.get(f"{name}_{color}") for bit, color in ((1, 'Red'), (2, 'Blue'), (4, 'Yellow')) if mask & bit]
        singles = [s for s in singles if s]
        return ''.join(singles) or self.emojis_dict.get(name, f"[{name}]")

    async def reload_emojis(self):
        """Prefer application emojis over host-guild emojis; returns True when any were loaded."""
        if not hasattr(self.bot, 'fetch_application_emojis'):
            return False
        try:
            app_emojis = await self.bot.fetch_application_emojis()
        except discord.HTTPException:
            app_emojis = []
        if not app_emojis:
            return False
        by_name = {e.name: e for e in app_emojis}
        for e in self.class_emojis + self.creep_emojis + self.spec_emojis:
            by_name.setdefault(e.name, e)
        specs = ["Red", "Blue", "Red_Blue", "Yellow", "Red_Yellow", "Blue_Yellow", "Triple"]
        spec_names = ["_".join(element) for element in itertools.product(self.role_names, specs)]
        self.class_emojis = [by_name[name] for name in self.role_names if name in by_name]
        self.creep_emojis = [by_name[name] for name in (self.creep_names or ()) if name in by_name]
        self.spec_emojis = [by_name[name] for name in spec_names if name in by_name]
        self.emojis_dict = {e.name: str(e) for e in self.class_emojis + self.creep_emojis + self.spec_emojis}
        for role in self.role_names:
            for suffix in ('T1', 'T2', 'Tstar'):
                emoji = by_name.get(f'{role}_{suffix}')
                if emoji:
                    self.emojis_dict[emoji.name] = str(emoji)
        return True

    async def sync_spec_emojis(self, emoji_dir=Path(__file__).resolve().parents[1] / 'emojis'):
        """Upload ring-style `{Class}_{Color}.webp` art as application emojis when it changed."""
        if not hasattr(self.bot, 'create_application_emoji'):
            return []
        self.conn.execute('CREATE TABLE IF NOT EXISTS EmojiArt (name TEXT PRIMARY KEY, sha TEXT)')
        known = dict(self.conn.execute('SELECT name, sha FROM EmojiArt').fetchall())
        try:
            existing = {}
            for e in await self.bot.fetch_application_emojis():
                existing.setdefault(e.name, []).append(e)
        except discord.HTTPException:
            logger.warning('Could not list application emojis', exc_info=True)
            return []
        files = {p.stem.replace('-', '').lower(): p for p in Path(emoji_dir).glob('*.webp')}
        plain = {
            p.stem.replace('-', '').lower(): p
            for p in Path(emoji_dir).glob('*.png') if '_' not in p.stem
        }
        replaced = []

        async def upload(name, data):
            sha = hashlib.sha256(data).hexdigest()
            if known.get(name) == sha and name in existing:
                return
            try:
                for old in existing.get(name, ()):
                    await old.delete()
                await self.bot.create_application_emoji(name=name, image=data)
            except discord.HTTPException:
                logger.warning('Could not replace emoji %s', name, exc_info=True)
                return
            self.conn.execute('INSERT OR REPLACE INTO EmojiArt (name, sha) VALUES (?, ?)', (name, sha))
            known[name] = sha
            replaced.append(name)

        for role in self.role_names:
            for color in ('Red', 'Blue', 'Yellow'):
                name = f'{role}_{color}'
                path = files.get(name.replace('-', '').lower())
                if path is not None:
                    await upload(name, path.read_bytes())
            base = plain.get(role.replace('-', '').lower())
            if base is None:
                continue
            try:
                from tier_icons import TIER_LABELS, render_tier_icon
                source = base.read_bytes()
                for label, suffix in TIER_LABELS:
                    await upload(f'{role}_{suffix}', render_tier_icon(source, label))
            except Exception:
                logger.warning('Could not draw tier icons for %s', role, exc_info=True)
        self.conn.commit()
        if replaced:
            logger.info('Uploaded ring-style emojis: %s', ', '.join(replaced))
        return replaced

    async def cog_load(self):
        await self.sync_spec_emojis()
        if await self.reload_emojis():
            self.bot.add_view(RaidView(self))
            self.bot.add_view(CreepView(self))
            self.conn.execute('UPDATE SharedEvents SET revision=revision+1')
            self.conn.commit()
        if self.calendar_cog:
            await self.calendar_cog.remove_legacy_raid_events()
        self.background_task.start()

    async def cog_unload(self):
        self.background_task.cancel()

    async def handle_raid_command(self, interaction, name, tier, time, aim, creep=False):
            new_raid = False
            channel = interaction.channel
            guild = interaction.guild
            perms = channel.permissions_for(guild.me)
            if not (perms.send_messages and perms.embed_links):
                content = _("Missing permissions to access this channel.")
            else:
                try:
                    timestamp = Time().converter(self.bot, guild.id, interaction.user.id, time)
                except commands.BadArgument as e:
                    content = str(e)
                else:
                    content = _("Posting a new raid!")
                    new_raid = True
            await interaction.response.send_message(content, ephemeral=True)
            if new_raid:
                if tier and int(tier[1]) > 2:
                    roster = True
                else:
                    roster = False
                await self.post_raid(name, tier, aim, timestamp, roster, guild.id, channel, interaction.user.id, creep)

    async def roles_respond(self, interaction: discord.Interaction):
        await interaction.response.send_message(_("Removing your class roles..."))
        member = interaction.user
        try:
            await member.remove_roles(*[role for role in member.roles if role.name in self.role_names])
            content = _("Successfully removed your class roles.")
        except discord.Forbidden:
            content = _("I am missing permissions to manage the class roles!")
        await interaction.edit_original_response(content=content)

    async def specs_respond(self, interaction: discord.Interaction, classes: Classes, spec: app_commands.Choice[int], tier: Optional[app_commands.Range[int, 0, 5]]=0):
        if spec.value & 0b1000:
            msg = _("<@{0}> loving you is easy when your colours are like my dreams \U0001F3B6").format(interaction.user.id)
            await interaction.response.send_message(msg)
            return
        if duo_spec and classes.name in duo_spec and (spec.value & 0b100):
            await interaction.response.send_message(_("Invalid specialization."))
            return
        if tier==0:
            value = spec.value + 8*spec.value + 64*spec.value + 512*spec.value + 4096*spec.value
        else:
            value = select_one(self.conn, 'Specs', [classes.name], ['player_id'], [interaction.user.id])
            if not value:
                value = 0
            value &= ~(8**(tier-1) * 0b111)
            value |= 8**(tier-1) * spec.value
        upsert(self.conn, 'Specs', [classes.name], [value], ['player_id'], [interaction.user.id])
        self.conn.commit()
        await interaction.response.send_message(_("Updated your {0} specialization.").format(classes.name), ephemeral=True)
        events = self.bot.get_cog('EventsCog')
        if events:
            rows = self.conn.execute('SELECT raid_id FROM Players WHERE player_id=? AND unavailable=0', (interaction.user.id,)).fetchall()
            for (rid,) in rows:
                if self.event_store.event(rid):
                    self.event_store.touch(rid)
                    await events.refresh(rid)

    async def list_respond(self, interaction: discord.Interaction, raid_number: Optional[int]=1, cut_off: Optional[int]=24):
        if not self.calendar_cog.is_raid_leader(interaction.user, interaction.guild):
            await interaction.response.send_message(_("You must be a raid leader to list players."))
            return
        conn = self.conn
        raids = select_order(conn, 'Raids', ['raid_id', 'name', 'time'], 'time', ['guild_id'], [interaction.guild_id])
        if raid_number > len(raids):
            await interaction.response.send_message(_("Cannot list raid {0}: only {1} raids exist.").format(raid_number, len(raids)))
            return
        elif raid_number < 1:
            await interaction.response.send_message(_("Please provide a positive integer."))
            return
        raid_id, raid_name, raid_time = raids[raid_number-1]
        player_data = select_order(conn, 'Players', ['byname', 'timestamp'], 'timestamp', ['raid_id', 'unavailable'], [raid_id, False])

        # build the embed
        cutoff_time = raid_time - 3600 * cut_off
        embed_title = _("**Sign up list for {0} on <t:{1}>**").format(raid_name, raid_time)
        embed = discord.Embed(title=embed_title, colour=discord.Colour(0x3498db))
        players_on = ["\u200b"]
        players_off = ["\u200b"]
        times_on = ["\u200b"]
        times_off = ["\u200b"]
        for row in player_data:
            if row[1]:
                time = row[1]
                if time < cutoff_time:
                    players_on.append(row[0])
                    times_on.append(f"<t:{time}:R>")
                else:
                    players_off.append(row[0])
                    times_off.append(f"<t:{time}:R>")
            else:
                players_on.append(row[0])
                times_on.append("\u200b")
        players_on = "\n".join(players_on)
        players_off = "\n".join(players_off)
        times_on = "\n".join(times_on)
        times_off = "\n".join(times_off)
        embed.add_field(name=_("Players:"), value=players_on)
        embed.add_field(name=_("Sign up time:"), value=times_on)
        embed.add_field(name="\u200b", value="\u200b")
        embed.add_field(name=_("Late players:"), value=players_off)
        embed.add_field(name=_("Sign up time:"), value=times_off)
        embed.add_field(name="\u200b", value="\u200b")
        await interaction.response.send_message(embed=embed)

    async def list_raids_respond(self, interaction: discord.Interaction):
        raids = select(self.conn, 'Players', ['raid_id'], ['player_id', 'unavailable'], [interaction.user.id, False])
        for i, raid in enumerate(raids):
            raid_data = select_one(self.conn, 'Raids', ['channel_id', 'guild_id', 'name', 'time'], ['raid_id'], [raid[0]])
            raids[i] = raid + raid_data
        # sort by raid time instead of creation time
        raids.sort(key=lambda x: int(x[4]))
        # build the embed
        embed_title = _("**You are signed up for the following events:**")
        embed = discord.Embed(title=embed_title, colour=discord.Colour(0x3498db))
        for raid in raids[:25]:
            raid_id, channel_id, guild_id, name, time = raid
            field_name = f"{name} at <t:{time}>"
            field_text = f"https://discord.com/channels/{guild_id}/{channel_id}/{raid_id}"
            embed.add_field(name=field_name, value=field_text, inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    def get_raid_name(self, name):
        try:
            name = self.raid_lookup[name.lower()]
        except KeyError:
            names = list(self.raid_lookup.values())
            match = get_match(name, names)
            if match[0]:
                name = match[0]
        return name[:256]

    def get_raid_size(self, full_name):
        try:
            size = self.raid_size[full_name]
        except KeyError:
            size = 12
        return size

    async def post_raid(self, name, tier, boss, timestamp, roster, guild_id, channel, author_id, creep=False,
                        size=None, duration=None):
        full_name = name[:256] if size is not None else self.get_raid_name(name)
        raid_size = size or self.get_raid_size(full_name)
        raid_time = datetime.datetime.utcfromtimestamp(timestamp)
        tag_name = name[:96]
        tag = f'{tag_name}{raid_time.day}{raid_time.hour}'
        # Check if time is in near future. Otherwise parsed date was likely unintended.
        current_time = int(time.time())
        if current_time + 31536000 < timestamp:
            error_message = _("Events must start within 1 year <@{0}>. Your event on {1} UTC will not be saved.").format(
                author_id, raid_time)
            await channel.send(error_message)
            return
        if current_time > timestamp:
            error_message = _("Events must start in the future <@{0}>. Your event on {1} UTC will not be saved.").format(
                author_id, raid_time)
            await channel.send(error_message)
            return
        if current_time + 604800 < timestamp:
            error_message = _("Please check the date <@{0}>. You are posting a raid for: {1} UTC.").format(
                author_id, raid_time)
            await channel.send(error_message, delete_after=30)
        events = self.bot.get_cog('EventsCog')
        origin = await events.create_origin(guild_id, full_name, tier, timestamp, size=raid_size) if events else None
        if origin:
            channel, post, settings = origin
            tag = None  # Shared events use user IDs; guild roles cannot span servers.
        else:
            post = await channel.send('\u200B')
        raid_id = post.id
        raid_columns = ['channel_id', 'guild_id', 'organizer_id', 'name', 'tier', 'boss', 'time', 'roster', 'tag', 'size']
        raid_values = [channel.id, guild_id, author_id, full_name, tier, boss, timestamp, roster, tag, raid_size]
        upsert(self.conn, 'Raids', raid_columns, raid_values, ['raid_id'], [raid_id])
        if origin:
            events.store.add_event(raid_id, settings, creep, duration)
            events.store.add_copy(raid_id, guild_id, channel.id, post.id, settings['voice_category_id'])
        else:
            await channel.guild.create_role(mentionable=True, name=tag)
        if not creep:
            self.roster_init(raid_id, raid_size)
            embed = self.build_raid_message(raid_id, "\u200B", None)
            await post.edit(embed=embed, view=RaidView(self, raid_id=raid_id))
        else:
            embed = self.build_raid_message(raid_id, "\u200B", None)
            await post.edit(embed=embed, view=CreepView(self))
        self.raids.append(raid_id)
        self.conn.commit()
        logger.info("Created new raid: {0} at {1} for guild {2}.".format(full_name, raid_time, guild_id))
        await self.calendar_cog.update_calendar(guild_id)
        if origin:
            await events.refresh(raid_id)
        return raid_id

    def roster_init(self, raid_id, raid_size):
        available = _("<Open>")
        assignment_columns = ['player_id', 'byname', 'class_name']
        number_of_slots = min(len(self.slots_class_names), raid_size)
        for i in range(number_of_slots):
            assignment_values = [None, available, ','.join(self.slots_class_names[i])]
            upsert(self.conn, 'Assignment', assignment_columns, assignment_values, ['raid_id', 'slot_id'], [raid_id, i])

    async def member_for_role_check(self, guild, user):
        """Roles on a cached member go stale without the members intent. Trust the interaction member, otherwise fetch."""
        if getattr(getattr(user, 'guild', None), 'id', None) == guild.id and hasattr(user, 'roles'):
            return user
        return await guild.fetch_member(user.id)

    async def has_raid_leader_role(self, user, guild, raid_id):
        """Source-server leader controls. With no raid leader role, anyone may use them."""
        raid_id = self.resolve_raid_id(raid_id)
        event = self.event_store.event(raid_id)
        if event and self.event_store.ended(event, time.time()):
            return False
        origin_id = event['guild_id'] if event else select_one(self.conn, 'Raids', ['guild_id'], ['raid_id'], [raid_id])
        if not origin_id:
            return False
        role_id = select_one(self.conn, 'Settings', ['raid_leader'], ['guild_id'], [origin_id])
        if not role_id:
            return True
        origin = self.bot.get_guild(origin_id)
        if not origin:
            return False
        getter = getattr(origin, 'get_role', None)
        if getter is not None and getter(role_id) is None:
            return True
        try:
            member = await self.member_for_role_check(origin, user)
        except (discord.NotFound, discord.Forbidden):
            return False
        return any(role.id == role_id for role in member.roles)

    async def has_raid_permission(self, user, guild, raid_id, channel=None):
        raid_id = self.resolve_raid_id(raid_id)
        if not select_one(self.conn, 'Raids', ['raid_id'], ['raid_id'], [raid_id]):
            return False
        event = self.event_store.event(raid_id)
        if event:
            if self.event_store.ended(event, time.time()):
                return False
            if user.id == event['organizer_id']:
                return True
            origin = self.bot.get_guild(event['guild_id'])
            if not origin:
                return False
            try:
                member = await self.member_for_role_check(origin, user)
            except (discord.NotFound, discord.Forbidden):
                return False
            return self.calendar_cog.is_raid_leader(member, origin)
        if user.guild_permissions.administrator:
            return True

        organizer_id = select_one(self.conn, 'Raids', ['organizer_id'], ['raid_id'], [raid_id])
        if organizer_id == user.id:
            return True

        raid_leader_id = select_one(self.conn, 'Settings', ['raid_leader'], ['guild_id'], [guild.id])
        if not raid_leader_id:
            return True
        getter = getattr(guild, 'get_role', None)
        raid_leader = getter(raid_leader_id) if getter else None
        if raid_leader is None or raid_leader in user.roles:
            return True
        if channel:
            perm_msg = _("You do not have permission to change the raid settings.")
            await channel.send(perm_msg, delete_after=15)
        return False

    def resolve_raid_id(self, message_id):
        return self.event_store.resolve(message_id)

    async def check_signup(self, interaction):
        raid_id = self.resolve_raid_id(interaction.message.id)
        if not select_one(self.conn, 'Raids', ['raid_id'], ['raid_id'], [raid_id]):
            await interaction.response.send_message('This event no longer exists.', ephemeral=True)
            return False
        event = self.event_store.event(raid_id)
        if event and self.event_store.one('SELECT 1 FROM EventBlocks WHERE raid_id=? AND guild_id=?',(raid_id,interaction.guild.id)):
            await interaction.response.send_message('This server is disconnected from the event.',ephemeral=True)
            return False
        if event and self.event_store.ended(event, time.time()):
            await interaction.response.send_message('This event has ended.', ephemeral=True)
            return False
        return True

    def already_available(self, raid_id, player_id):
        return self.conn.execute(
            'SELECT 1 FROM Players WHERE raid_id=? AND player_id=? AND unavailable=0',
            (raid_id, player_id),
        ).fetchone() is not None

    async def follow_thread(self, channel, user):
        if getattr(channel, 'type', None) not in (
                discord.ChannelType.public_thread,
                discord.ChannelType.private_thread,
                discord.ChannelType.news_thread):
            return
        try:
            message = await channel.send(
                user.mention, silent=True,
                allowed_mentions=discord.AllowedMentions(users=[user], everyone=False, roles=False))
            await message.delete()
        except discord.HTTPException:
            logger.warning('Could not add %s to thread %s', user.id, getattr(channel, 'id', None))

    async def update_raid_post(self, raid_id, channel, delay=assign_delay):
        raid_id = self.resolve_raid_id(raid_id)
        events = self.bot.get_cog('EventsCog')
        if events and self.event_store.event(raid_id):
            self.event_store.touch(raid_id)
            await events.refresh(raid_id)
            return
        try:
            self.update_call[raid_id] += 1
        except KeyError:
            self.update_call[raid_id] = 0
        update_call = self.update_call[raid_id]
        await asyncio.sleep(delay)
        # If someone is spamming buttons only send the last update
        if update_call < self.update_call[raid_id]:
            return
        available = self.build_raid_players(raid_id)
        unavailable = self.build_raid_players(raid_id, available=False)
        embed = self.build_raid_message(raid_id, available, unavailable)
        if not embed:
            return
        post = channel.get_partial_message(raid_id)
        try:
            await post.edit(embed=embed, view=RaidView(self, raid_id=raid_id))
        except discord.Forbidden:
            try:
                await channel.send(_("Missing permissions to edit the raid post."))
            except discord.Forbidden:
                logger.warning(f"Missing access to {channel.id} in {channel.guild.id}.")
        except discord.HTTPException as e:
            logger.warning(e)
            msg = "The above error occurred sending the following messages as embed:"
            error_msg = "\n".join([msg, embed.title, embed.description, str(embed.fields)])
            logger.warning(error_msg)
            await channel.send(_("That's an error. Check the logs."))

    def build_raid_message(self, raid_id, embed_texts_av, embed_texts_unav):
        try:
            name, tier, time, boss, roster, organizer_id, tag = select_one(self.conn, 'Raids', ['name', 'tier', 'time', 'boss', 'roster', 'organizer_id', 'tag'],
                                                    ['raid_id'], [raid_id])
        except TypeError:
            logger.info("The raid has been deleted during editing.")
            return
        timestamp = int(time)
        number_of_players = count(self.conn, 'Players', 'player_id', ['raid_id', 'unavailable'], [raid_id, False])

        if tier:
            embed_title = f"{name} {tier}\n<t:{timestamp}:F>"
        else:
            embed_title = f"{name}\n<t:{timestamp}:F>"
        embed_description = f"Organiser: <@{organizer_id}>\n"
        if tag:
            embed_description += f"Tag: {tag}\n\n"
        if boss:
            embed_description += _("Aim: {0}").format(boss)

        embed = discord.Embed(title=embed_title, colour=discord.Colour(0x3498db), description=embed_description)
        if roster and not self.event_store.event(raid_id):
            result = select(self.conn, 'Assignment', ['byname, class_name', 'spec'], ['raid_id'], [raid_id])
            number_of_slots = len(result)
            # Add first half
            embed_name = _("Selected line up:")
            embed_text = ""
            if number_of_slots > 12:
                left_size = number_of_slots // 2
            else:
                left_size = min(number_of_slots, 6)
            for row in result[:left_size]:
                class_names = row[1].split(',')
                spec = row[2]
                for class_name in class_names:
                    if spec:
                        assigned_class = class_name + "_" + self.specs[spec]
                    else:
                        assigned_class = class_name
                    embed_text = embed_text + self.emojis_dict[assigned_class]
                embed_text = embed_text + ": " + row[0] + "\n"
            embed.add_field(name=embed_name, value=embed_text)
            # Add second half
            embed_name = "\u200B"
            embed_text = ""
            for row in result[left_size:]:
                class_names = row[1].split(',')
                spec = row[2]
                for class_name in class_names:
                    if spec:
                        assigned_class = class_name + "_" + self.specs[spec]
                    else:
                        assigned_class = class_name
                    embed_text = embed_text + self.emojis_dict[assigned_class]
                embed_text = embed_text + ": " + row[0] + "\n"
            embed.add_field(name=embed_name, value=embed_text)
            embed.add_field(name="\u200B", value="\u200B")
        # Add a field for each embed text
        for i in range(len(embed_texts_av)):
            if i == 0:
                embed_name = _("The following {0} players are available:").format(number_of_players)
            else:
                embed_name = "\u200B"
            embed.add_field(name=embed_name, value=embed_texts_av[i])
        if len(embed_texts_av) == 1:
            embed.add_field(name="\u200B", value="\u200B")
        if embed_texts_unav:
            number_of_unav_players = count(self.conn, 'Players', 'player_id', ['raid_id', 'unavailable'],
                                           [raid_id, True])
            for i in range(len(embed_texts_unav)):
                if i == 0:
                    embed_name = _("The following {0} players are unavailable:").format(number_of_unav_players)
                else:
                    embed_name = "\u200B"
                embed.add_field(name=embed_name, value=embed_texts_unav[i])
        return embed

    def build_raid_players(self, raid_id, available=True, block_size=6):
        columns = ['raid_id', 'player_id', 'byname']
        if available:
            columns.extend(self.role_names)
            columns.extend(self.creep_names)
        unavailable = not available
        result = select(self.conn, 'Players', columns, ['raid_id', 'unavailable'], [raid_id, unavailable])
        tier = select_one(self.conn, 'Raids', ['Tier'], ['raid_id'], [raid_id])
        tier_digits = ''.join(filter(str.isdigit, tier or ''))
        tier_num = int(tier_digits) if tier_digits else 1
        player_strings = []
        if result:
            number_of_players = len(result)
            number_of_fields = ((number_of_players - 1) // block_size) + 1
            # Create the player strings
            for row in result:
                i = 2
                if available:
                    specs = select_one(self.conn, 'Specs', self.role_names, ['player_id'], [row[1]])
                    if isinstance(specs, int):
                        specs = (specs,)
                    player_string = row[i]
                    player_string += " "
                    for name in [*self.role_names, *self.creep_names]:
                        i = i + 1
                        if row[i]:
                            # No specs for creeps
                            if i < len(self.role_names) + 3 and specs and specs[i-3]:
                                if tier_digits:
                                    spec = (specs[i-3] >> (tier_num - 1) * 3) & 0b111
                                else:
                                    spec = 0
                                    for t in range(5):
                                        spec |= (specs[i-3] >> t * 3) & 0b111
                                if spec:
                                    player_string += self.spec_icon(name, spec)
                                else:
                                    player_string += self.emojis_dict.get(name, f"[{name}]")
                            else:
                                player_string += self.emojis_dict.get(name, f"[{name}]")
                else:
                    player_string = "\u274C " + row[i]
                player_string = player_string + "\n"
                player_strings.append(player_string)
            # Sort the strings by length
            player_strings.sort(key=len, reverse=True)
        else:
            if not available:
                return None
            number_of_players = 0
            number_of_fields = 1
        # Compute number of fields
        msg = [""] * number_of_fields
        # Add the players to the fields, spreading large strings.
        number_of_players_added = 0
        remainder = number_of_players % block_size
        if remainder:
            cap_index_last_field = number_of_fields * remainder
        else:
            cap_index_last_field = number_of_fields * block_size
        for player_string in player_strings:
            if number_of_players_added < cap_index_last_field:
                index = number_of_players_added % number_of_fields
            else:
                index = number_of_players_added % (number_of_fields - 1)
            number_of_players_added = number_of_players_added + 1
            msg[index] = msg[index] + player_string
        # Do not send an empty embed if there are no players.
        if msg[0] == "":
            msg[0] = "\u200B"
        # Check if the length does not exceed embed limit and split if we can.
        if len(max(msg, key=len)) >= 1024 and block_size >= 2:
            msg = self.build_raid_players(raid_id, block_size=block_size // 2)
        return msg

    def process_name(self, guild_id, user):
        role_id = select_one(self.conn, 'Settings', ['priority'], ['guild_id'], [guild_id])
        icon = select_one(self.conn, 'Settings', ['icon'], ['guild_id'], [guild_id])
        if not icon:
            ident = self.event_store.one('SELECT emoji FROM GuildIdentity WHERE guild_id=?', (guild_id,))
            icon = ident['emoji'] if (ident and ident.get('emoji')) else "\U0001F46A"
        if role_id in [role.id for role in user.roles]:
            byname = f"{icon} {user.display_name}"
        else:
            if icon in user.display_name:
                byname = "iMAhACkEr"
            else:
                byname = user.display_name
        return byname

    @tasks.loop(seconds=300)
    async def background_task(self):
        bot = self.bot
        if self.calendar_cog:
            await self.calendar_cog.ensure_all_calendar_events()
        expiry_time = 7200  # Delete raids after 2 hours.
        notify_time = 300  # Notify raiders 5 minutes before.
        current_time = datetime.datetime.now().timestamp()

        cutoff = current_time + notify_time + 1
        raids = select_le(self.conn, 'Raids', ['raid_id', 'channel_id', 'time', 'roster'], ['time'], [cutoff])
        raid_start_msgs = [
            _("Gondor calls for aid! {} will you answer?"),
            _("It's a dangerous business, {}, going out your door."),
            _("I made a promise Mr Frodo. A promise. \"Don't you leave him {}.\""),
            _("This task was appointed to you {}. And if you do not find a way, no one will."),
            _("Let this be the hour when we draw swords together {}."),
            _("A red sun rises. Blood will be spilt this night {}."),
            _("I can't carry it for you, but I can carry you {}."),
            _("Looks like raiding's back on the menu, {}."),
        ]
        for raid in raids:
            raid_id = int(raid[0])
            if self.event_store.event(raid_id):
                continue  # Forum events have durable end/lock/voice cleanup instead.
            channel_id = int(raid[1])
            timestamp = int(raid[2])
            roster = int(raid[3])
            channel = bot.get_channel(channel_id)
            if not channel:
                await self.cleanup_old_raid(raid_id, "Raid channel has been deleted.")
                continue
            try:
                post = await channel.fetch_message(raid_id)
            except discord.NotFound:
                await self.cleanup_old_raid(raid_id, "Raid post already deleted.")
            except discord.Forbidden:
                await self.cleanup_old_raid(raid_id, "We are missing required permissions to see raid post.")
            except discord.DiscordServerError:
                logger.warning("Discord server error when fetching the raid message.")
            else:
                if current_time > timestamp + expiry_time:
                    await self.cleanup_old_raid(raid_id, "Deleted expired raid post.")
                    await post.delete()
                elif current_time < timestamp:
                    raid_start_msg = random.choice(raid_start_msgs)
                    players = select(self.conn, 'Assignment', ['player_id'], ['raid_id'], [raid_id])
                    player_ids = ["<@{}>".format(player[0]) for player in players if player[0]]
                    if not player_ids:
                        player_id = select_one(self.conn, 'Raids', ['organizer_id'], ['raid_id'], [raid_id])
                        player_ids = ["<@{}>".format(player_id)]
                    player_msg = " ".join(player_ids)
                    raid_start_msg = raid_start_msg.format(player_msg)
                    raid_start_msg = raid_start_msg + _(" We are forming for the raid now.")
                    try:
                        await channel.send(raid_start_msg, delete_after=notify_time * 2)
                    except discord.Forbidden:
                        logger.warning("Missing permissions to send raid notification to channel {0}".format(channel.id))

        self.conn.commit()
        logger.debug("Completed raid background task.")

    async def cleanup_old_raid(self, raid_id, message):
        logger.info(message)
        tag, guild_id = select_one(self.conn, 'Raids', ['tag', 'guild_id'], ['raid_id'], [raid_id])
        guild = self.bot.get_guild(guild_id)
        if guild:
            role = discord.utils.get(guild.roles, name=tag)
            if role:
                await role.delete()
        delete(self.conn, 'Raids', ['raid_id'], [raid_id])
        delete(self.conn, 'Players', ['raid_id'], [raid_id])
        delete(self.conn, 'Assignment', ['raid_id'], [raid_id])
        logger.info("Deleted old raid from database.")
        await self.calendar_cog.update_calendar(guild_id)
        try:
            self.raids.remove(raid_id)
        except ValueError:
            logger.info("Raid already deleted from memory.")
        try:
            del self.update_call[raid_id]
        except KeyError:
            logger.info("Raid cache already deleted from memory.")

    @background_task.before_loop
    async def before_background_task(self):
        await self.bot.wait_until_ready()

    @background_task.error
    async def handle_error(self, exception):
        logger.error("Raid background task failed.")
        logger.error(exception, exc_info=True)


async def open_event_profile(raid_cog, interaction):
    from command_panel import open_profile
    await open_profile(raid_cog.bot, interaction)


async def announce_from_event(raid_cog, interaction):
    raid_id = raid_cog.resolve_raid_id(interaction.message.id)
    if not await raid_cog.has_raid_leader_role(interaction.user, interaction.guild, raid_id):
        await interaction.response.send_message(
            'This control requires the source server’s configured raid leader role.', ephemeral=True)
        return
    events = raid_cog.bot.get_cog('EventsCog')
    if events is None or not hasattr(events, 'announce_event'):
        await interaction.response.send_message('Announcements are unavailable.', ephemeral=True)
        return
    await interaction.response.send_message(await events.announce_event(raid_id), ephemeral=True)


class RaidView(discord.ui.View):
    def __init__(self, raid_cog, raid_id=None, planner_url=None, show_poll=True):
        super().__init__(timeout=None)
        self.raid_cog = raid_cog
        self.conn = raid_cog.conn
        self._init_planner_buttons(raid_id=raid_id, planner_url=planner_url, show_poll=show_poll)
        for index, emoji in enumerate(raid_cog.class_emojis):
            row = 2 + index//4
            self.add_item(EmojiButton(emoji, row))
        order = {'raid_view:settings':0, 'raid_view:import':1, 'raid_view:vanguard':2, 'raid_view:poll':3,
                 'raid_view:announce':4, 'raid_view:check':0, 'raid_view:cancel':1, 'raid_view:profile':2}
        items = sorted(self.children, key=lambda c: (c.row or 0, order.get(c.custom_id, 2)))
        self.clear_items()
        for item in items:
            self.add_item(item)


    @discord.ui.button(emoji="\U0001F6E0\uFE0F", style=discord.ButtonStyle.blurple, custom_id='raid_view:settings', row=0)
    async def settings(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self.raid_cog.has_raid_leader_role(interaction.user, interaction.guild, self.raid_cog.resolve_raid_id(interaction.message.id)):
            perm_msg = _("You do not have permission to change the raid settings.")
            await interaction.response.send_message(perm_msg, ephemeral=True)
            return
        modal = ConfigureModal(
            self.raid_cog, self.raid_cog.resolve_raid_id(interaction.message.id),
            interaction.guild.id, interaction.user.id)
        await interaction.response.send_modal(modal)

    @discord.ui.button(emoji="\u274C", style=discord.ButtonStyle.red, custom_id='raid_view:cancel', row=1)
    async def red_cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.sign_up_cancel(interaction)

    @discord.ui.button(emoji="\u2705", style=discord.ButtonStyle.green, custom_id='raid_view:check', row=1)
    async def green_check(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.sign_up_all(interaction)

    @discord.ui.button(emoji='\U0001F4E3', style=discord.ButtonStyle.secondary, custom_id='raid_view:announce', row=0)
    async def announce(self, interaction: discord.Interaction, button: discord.ui.Button):
        await announce_from_event(self.raid_cog, interaction)

    @discord.ui.button(emoji='\U0001F464', style=discord.ButtonStyle.secondary, custom_id='raid_view:profile', row=1)
    async def profile(self, interaction: discord.Interaction, button: discord.ui.Button):
        await open_event_profile(self.raid_cog, interaction)

    def _init_planner_buttons(self, raid_id=None, planner_url=None, show_poll=True):
        if show_poll:
            poll_btn = discord.ui.Button(emoji='\U0001F5F3', style=discord.ButtonStyle.secondary, custom_id='raid_view:poll', row=0)
            poll_btn.callback = self.convert_poll
            self.add_item(poll_btn)
        btn = discord.ui.Button(emoji="\U0001F4CB", style=discord.ButtonStyle.primary, custom_id='raid_view:vanguard', row=0)
        btn.callback = self.vanguard
        self.add_item(btn)
        inbox_btn = discord.ui.Button(emoji="\U0001F4E5", style=discord.ButtonStyle.primary, custom_id='raid_view:import', row=0)
        inbox_btn.callback = self.inbox_import
        self.add_item(inbox_btn)

    async def convert_poll(self, interaction: discord.Interaction):
        if not await self.require_leader(interaction):
            return
        from events_cog import CONVERT_CUTOFF, ConvertChoicesView
        raid_id = self.raid_cog.resolve_raid_id(interaction.message.id)
        event = self.raid_cog.event_store.event(raid_id)
        if not event or self.raid_cog.event_store.ended(event, time.time()):
            await interaction.response.send_message('This event has ended.', ephemeral=True)
            return
        if self.raid_cog.event_store.poll_open(raid_id):
            await interaction.response.send_message('This event is already a poll.', ephemeral=True)
            return
        if time.time() > int(event['time']) - CONVERT_CUTOFF:
            await interaction.response.send_message('It is too late to change this event.', ephemeral=True)
            return
        events = self.raid_cog.bot.get_cog('EventsCog')
        view = ConvertChoicesView(events, interaction.user.id, raid_id)
        await interaction.response.send_message(
            'Pick what this event could become. Choose at least 2 and at most 25.',
            view=view, ephemeral=True)

    async def require_leader(self, interaction):
        raid_id = self.raid_cog.resolve_raid_id(interaction.message.id)
        if await self.raid_cog.has_raid_leader_role(interaction.user, interaction.guild, raid_id):
            return True
        await interaction.response.send_message('This control requires the source server’s configured raid leader role.', ephemeral=True)
        return False

    async def inbox_import(self, interaction: discord.Interaction):
        if not await self.require_leader(interaction):
            return
        planning = self.raid_cog.bot.get_cog('PlanningCog')
        if not planning:
            await interaction.response.send_message('Planner integration is unavailable.', ephemeral=True)
            return
        raid_id = self.raid_cog.resolve_raid_id(interaction.message.id)
        await planning.open_import_modal(interaction, raid_id=raid_id)

    async def vanguard(self, interaction: discord.Interaction):
        planning = self.raid_cog.bot.get_cog('PlanningCog')
        if not planning:
            await interaction.response.send_message('Planner integration is unavailable.', ephemeral=True)
            return
        await planning.open_planner(interaction)

    async def sign_up_class(self, i, class_name):
        if not await self.raid_cog.check_signup(i):
            return
        if self.raid_cog.event_store.event(self.raid_cog.resolve_raid_id(i.message.id)):
            msg = 'Signed up. Your selection is shared across linked servers.'
        else:
            try:
                role = discord.utils.get(i.guild.roles, name=class_name)
                if role is None:
                    role = await i.guild.create_role(mentionable=True, name=class_name)
                if role not in i.user.roles:
                    await i.user.add_roles(role)
            except discord.Forbidden:
                msg = _("Error: Missing 'Manage roles' permission to assign the class role.")
            else:
                msg = _("Your sign up has been received and the raid post will be updated momentarily.")
        raid_id = self.raid_cog.resolve_raid_id(i.message.id)
        timestamp = int(time.time())
        byname = self.raid_cog.process_name(i.guild.id, i.user)

        spec = select_one(self.conn, 'Specs', [class_name], ['player_id'], [i.user.id])
        tier = select_one(self.conn, 'Raids', ['Tier'], ['raid_id'], [raid_id])
        tier_digits = ''.join(filter(str.isdigit, tier or ''))
        if tier_digits:
            tier_num = int(tier_digits)
            if spec is None or not ((spec >> (tier_num - 1) * 3) & 0b111):
                if self.raid_cog.event_store.event(raid_id):
                    from signup_picker import SignupPicker
                    await i.response.send_message('Choose your specialization to finish signing up.',view=SignupPicker(self.raid_cog,raid_id,i.user.id,class_name),ephemeral=True)
                    return
                err_msg = _("You have not yet set a {0} specialization for tier {1}. Please first use /profile.").format(class_name, tier_num)
                await i.response.send_message(err_msg, ephemeral=True)
                return

        sign_up = not select_one(self.conn, 'Players', [class_name], eq_columns=['player_id', 'raid_id'], eq_values=[i.user.id, raid_id])
        if not sign_up:
            sign_ups = select_one(self.conn, 'Players', self.raid_cog.role_names, eq_columns=['player_id', 'raid_id'], eq_values=[i.user.id, raid_id])
            signed_up_classes = sum(filter(None, sign_ups))
            if signed_up_classes == 1:
                await self.sign_up_cancel(i)
                return
        new_signup = not self.raid_cog.already_available(raid_id, i.user.id)
        upsert(self.conn, 'Players', ['byname', 'timestamp', 'unavailable', class_name],
               [byname, timestamp, False, sign_up], ['player_id', 'raid_id'], [i.user.id, raid_id])
        self.conn.commit()
        await i.response.send_message(msg, ephemeral=True, delete_after=sign_up_delay)
        if new_signup:
            await self.raid_cog.follow_thread(i.channel, i.user)
        await self.raid_cog.update_raid_post(raid_id, i.channel, delay=sign_up_delay)

    async def sign_up_all(self, i):
        if not await self.raid_cog.check_signup(i):
            return
        raid_id = self.raid_cog.resolve_raid_id(i.message.id)
        is_shared = bool(self.raid_cog.event_store.event(raid_id))
        specs = select_one(self.conn, 'Specs', self.raid_cog.role_names, ['player_id'], [i.user.id])
        if isinstance(specs, int):
            specs = (specs,)
        tier = select_one(self.conn, 'Raids', ['Tier'], ['raid_id'], [raid_id])
        tier_digits = ''.join(filter(str.isdigit, tier or ''))
        tier_num = int(tier_digits) if tier_digits else 1

        timestamp = int(time.time())
        columns = ['byname', 'timestamp', 'unavailable']
        byname = self.raid_cog.process_name(i.guild.id, i.user)
        values = [byname, timestamp, False]

        if specs:
            for index, name in enumerate(self.raid_cog.role_names):
                spec = specs[index]
                if spec and ((spec >> (tier_num - 1) * 3) & 0b111):
                    columns.append(name)
                    values.append(True)

        if len(columns) == 3:
            if is_shared:
                from signup_picker import SignupPicker
                await i.response.send_message('Choose a class and specialization.', view=SignupPicker(self.raid_cog,raid_id,i.user.id), ephemeral=True)
                return
            if tier_digits:
                err_msg = _("You have not assigned yourself any class roles yet for this tier, please set a class specialization first with /profile.")
                await i.response.send_message(err_msg, ephemeral=True)
                return

        new_signup = not self.raid_cog.already_available(raid_id, i.user.id)
        upsert(self.conn, 'Players', columns, values, ['player_id', 'raid_id'], [i.user.id, raid_id])
        self.conn.commit()
        if is_shared:
            await i.response.send_message('Signed up with your saved specializations. Your selection is shared across linked servers.', ephemeral=True, delete_after=sign_up_delay)
        else:
            await i.response.defer()
        if new_signup:
            await self.raid_cog.follow_thread(i.channel, i.user)
        await self.raid_cog.update_raid_post(raid_id, i.channel, delay=0)

    async def sign_up_cancel(self, i):
        if not await self.raid_cog.check_signup(i):
            return
        await i.response.defer()
        raid_id = self.raid_cog.resolve_raid_id(i.message.id)
        timestamp = int(time.time())
        assigned_slot = select_one(self.conn, 'Assignment', ['slot_id'], ['player_id', 'raid_id'],
                                   [i.user.id, raid_id])
        if assigned_slot is not None:
            class_name = select_one(self.conn, 'Assignment', ['class_name'], ['player_id', 'raid_id'],
                                    [i.user.id, raid_id])
            organizer_id = select_one(self.conn, 'Raids', ['organizer_id'], ['raid_id'], [raid_id])
            error_msg = _("<@{2}>, {0} has cancelled their availability. "
                          "Please note they were assigned to {1} in the raid.").format(i.user.mention, class_name, organizer_id)
            await i.channel.send(error_msg)

            tag = select_one(self.conn, 'Raids', ['tag'], ['raid_id'], [raid_id])
            role = discord.utils.get(i.guild.roles, name=tag)
            if role:
                await i.user.remove_roles(role)

            class_names = ','.join(self.raid_cog.slots_class_names[assigned_slot])
            assign_columns = ['player_id', 'byname', 'class_name', 'spec']
            assign_values = [None, _("<Open>"), class_names, 0]
            upsert(self.conn, 'Assignment', assign_columns, assign_values, ['raid_id', 'slot_id'],
                   [raid_id, assigned_slot])
        r = select_one(self.conn, 'Players', ['byname'], ['player_id', 'raid_id'], [i.user.id, raid_id])
        if r:
            delete(self.conn, 'Players', ['player_id', 'raid_id'], [i.user.id, raid_id])
        else:
            byname = self.raid_cog.process_name(i.guild.id, i.user)
            upsert(self.conn, 'Players', ['byname', 'timestamp', 'unavailable'], [byname, timestamp, True],
                   ['player_id', 'raid_id'], [i.user.id, raid_id])
        self.conn.commit()
        await self.raid_cog.update_raid_post(raid_id, i.channel, delay=0)


class CreepView(discord.ui.View):
    def __init__(self, raid_cog):
        super().__init__(timeout=None)
        self.raid_cog = raid_cog
        self.conn = raid_cog.conn
        # For better visual appearance divide creep classes equally over three rows
        for index, emoji in enumerate(raid_cog.creep_emojis):
            self.add_item(EmojiButton(emoji, (index+2)//3))

    async def sign_up_class(self, i, creep_name):
        if not await self.raid_cog.check_signup(i):
            return
        raid_id = self.raid_cog.resolve_raid_id(i.message.id)
        timestamp = int(time.time())
        byname = self.raid_cog.process_name(i.guild.id, i.user)
        new_signup = not self.raid_cog.already_available(raid_id, i.user.id)
        upsert(self.conn, 'Players', ['byname', 'timestamp', 'unavailable', creep_name],
               [byname, timestamp, False, True], ['player_id', 'raid_id'], [i.user.id, raid_id])
        self.conn.commit()
        msg = _("Your sign up has been received and the raid post will be updated momentarily.")
        await i.response.send_message(msg, ephemeral=True, delete_after=sign_up_delay)
        if new_signup:
            await self.raid_cog.follow_thread(i.channel, i.user)
        await self.raid_cog.update_raid_post(raid_id, i.channel, delay=sign_up_delay)

    async def sign_up_cancel(self, i):
        if not await self.raid_cog.check_signup(i):
            return
        await i.response.defer()
        raid_id = self.raid_cog.resolve_raid_id(i.message.id)
        timestamp = int(time.time())
        r = select_one(self.conn, 'Players', ['byname'], ['player_id', 'raid_id'], [i.user.id, raid_id])
        if r:
            delete(self.conn, 'Players', ['player_id', 'raid_id'], [i.user.id, raid_id])
        else:
            byname = self.raid_cog.process_name(i.guild.id, i.user)
            upsert(self.conn, 'Players', ['byname', 'timestamp', 'unavailable'], [byname, timestamp, True],
                   ['player_id', 'raid_id'], [i.user.id, raid_id])
        self.conn.commit()
        await self.raid_cog.update_raid_post(raid_id, i.channel, delay=0)

    @discord.ui.button(emoji="\U0001F6E0\uFE0F", style=discord.ButtonStyle.blurple, custom_id='creep_view:settings')
    async def settings(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self.raid_cog.has_raid_permission(interaction.user, interaction.guild, self.raid_cog.resolve_raid_id(interaction.message.id)):
            perm_msg = _("You do not have permission to change the raid settings.")
            await interaction.response.send_message(perm_msg, ephemeral=True)
            return
        modal = ConfigureModal(
            self.raid_cog, self.raid_cog.resolve_raid_id(interaction.message.id),
            interaction.guild.id, interaction.user.id)
        await interaction.response.send_modal(modal)

    @discord.ui.button(emoji="\u274C", style=discord.ButtonStyle.red, custom_id='creep_view:cancel')
    async def red_cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.sign_up_cancel(interaction)

    @discord.ui.button(emoji='\U0001F4E3', style=discord.ButtonStyle.secondary, custom_id='creep_view:announce', row=3)
    async def announce(self, interaction: discord.Interaction, button: discord.ui.Button):
        await announce_from_event(self.raid_cog, interaction)

    @discord.ui.button(emoji='\U0001F464', style=discord.ButtonStyle.secondary, custom_id='creep_view:profile', row=3)
    async def profile(self, interaction: discord.Interaction, button: discord.ui.Button):
        await open_event_profile(self.raid_cog, interaction)


class EmojiButton(discord.ui.Button):
    def __init__(self, emoji, row=None):
        super().__init__(emoji=emoji, custom_id=emoji.name, row=row)

    async def callback(self, interaction: discord.Interaction):
        class_name = self.custom_id
        await self.view.sign_up_class(interaction, class_name)


class SelectView(discord.ui.View):
    def __init__(self, raid_cog, raid_id):
        super().__init__(timeout=900)
        self.raid_cog = raid_cog
        self.raid_id = raid_id
        self.conn = raid_cog.conn

        self.slot = -1
        self.player = None

        raid_size, tier = select_one(self.conn, 'Raids', ['size', 'tier'], ['raid_id'], [self.raid_id])

        self.add_item(SlotSelect(raid_size))
        self.add_item(PlayerSelect(raid_cog.conn, raid_id))

        if tier:
            self.add_item(SpecSelect())

        self.add_item(ClassSelect(raid_cog.class_emojis))

    async def on_timeout(self):
        self.conn.commit()


class SlotSelect(discord.ui.Select):
    def __init__(self, number_of_slots):
        options = [
                discord.SelectOption(label=_("Automatic"), value=-1)
        ]
        for i in range(number_of_slots):
            options.append(discord.SelectOption(label=i+1, value=i))
        super().__init__(placeholder=_("Slot (automatic)"), options=options)

    async def callback(self, interaction: discord.Interaction):
        self.view.slot = int(self.values[0])
        await interaction.response.defer()


class PlayerSelect(discord.ui.Select):
    def __init__(self, conn, raid_id):
        available = select(conn, 'Players', ['player_id, byname'], ['raid_id', 'unavailable'], [raid_id, False])
        if len(available) > 25:
            available = available[:25]  # discord API limit is 25 options
        options = []
        for player in available:
            options.append(discord.SelectOption(value=player[0], label=player[1]))
        super().__init__(placeholder=_("Player"), options=options)

    async def callback(self, interaction: discord.Interaction):
        self.view.player = self.values[0]
        await interaction.response.defer()

class SpecSelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(value=0b000, label='Spec (unspecified)'),
            discord.SelectOption(value=0b001, label='Red \U0001F534'),
            discord.SelectOption(value=0b010, label='Blue \U0001F535'),
            discord.SelectOption(value=0b100, label='Yellow \U0001F7E1'),
        ]
        super().__init__(placeholder=_('Spec (unspecified)'), options=options)

    async def callback(self, interaction: discord.Interaction):
        self.view.spec = int(self.values[0])
        await interaction.response.defer()

class ClassSelect(discord.ui.Select):
    def __init__(self, class_emojis):
        options = []
        for emoji in class_emojis:
            options.append(discord.SelectOption(label=emoji.name, emoji=emoji))
        options.append(discord.SelectOption(label=_("Remove"), value='remove', emoji="\u274C"))
        super().__init__(placeholder=_("Class"), options=options)

    async def callback(self, interaction: discord.Interaction):
        raid_id = self.view.raid_id
        if not await self.view.raid_cog.has_raid_permission(interaction.user, interaction.guild, raid_id):
            await interaction.response.send_message('You can no longer edit this event.', ephemeral=True)
            return
        if self.view.player is None:
            msg = _("Please select a player first.")
            await interaction.response.send_message(msg, ephemeral=True)
            return

        #no members intent so fetch
        try:
            member = await interaction.guild.fetch_member(int(self.view.player))
        except discord.NotFound:
            member = None  # A shared-roster player may belong only to a partner server.
        tag, tier = select_one(self.view.conn, 'Raids', ['tag', 'tier'], ['raid_id'], [self.view.raid_id])
        role = discord.utils.get(interaction.guild.roles, name=tag)

        if self.values[0] == 'remove':
            byname = select_one(self.view.conn, 'Players', ['byname'], ['player_id', 'raid_id'],
                            [self.view.player, raid_id])
            self.clear_assignment()
            if role and member:
                await member.remove_roles(role)
            msg = _("Removed {0} from the selected line up.").format(byname)
            await interaction.response.send_message(msg, ephemeral=True, delete_after=assign_delay)
            await self.view.raid_cog.update_raid_post(raid_id, interaction.channel)
            return

        signup = select_one(self.view.conn, 'Players', [self.values[0], 'byname'], ['player_id', 'raid_id'],
                            [self.view.player, raid_id])

        if not signup or not signup[0]:
            msg = _("{0} did not sign up with {1}.").format(signup[1] if signup else 'This player', self.values[0])
            await interaction.response.send_message(msg, ephemeral=True)
            return

        #Check spec for tiered events
        chosen_spec = ""
        try:
            if self.view.spec:
                # Parse tier to integer (e.g. T2c)
                tier = int(''.join(filter(str.isdigit, tier)))
                spec = select_one(self.view.conn, 'Specs', self.values, ['player_id'], [self.view.player])
                chosen_spec = self.view.raid_cog.specs[self.view.spec]
                if not ((spec or 0) >> (tier-1)*3) & self.view.spec:
                    msg = _("{0} does not specialize in {1}.").format(signup[1], chosen_spec)
                    await interaction.response.send_message(msg, ephemeral=True)
                    return
        except AttributeError as e:
            self.view.spec = 0


        if self.view.slot == -1:
            search = '%' + self.values[0] + '%'
            slot_id = select_one(self.view.conn, 'Assignment', ['slot_id'], ['raid_id'], [raid_id], ['player_id'],
                                 ['class_name'], [search])
            if slot_id is None:
                slot_id = select_one(self.view.conn, 'Assignment', ['slot_id'], ['raid_id'], [raid_id], ['player_id'])
        else:
            slot_id = self.view.slot
        if slot_id is None:
            msg = _("There are no slots available. "
                    "Please select a slot manually to overwrite.")
            await interaction.response.send_message(msg, ephemeral=True)
            return

        player_id = select_one(self.view.conn, 'Assignment', ['player_id'], ['slot_id', 'raid_id'], [slot_id, raid_id])
        if player_id and role:
            try:
                old_member = await interaction.guild.fetch_member(player_id)
            except discord.NotFound:
                old_member = None
            if old_member:
                await old_member.remove_roles(role)

        self.clear_assignment()
        assignment_columns = ['player_id', 'byname', 'class_name', 'spec']
        assignment_values = [self.view.player, signup[1], self.values[0], self.view.spec]
        upsert(self.view.conn, 'Assignment', assignment_columns, assignment_values, ['raid_id', 'slot_id'],
               [raid_id, slot_id])

        if chosen_spec:
            chosen_spec += " "
        msg = _("Assigned {0} to {2}{1}.").format(signup[1], self.values[0], chosen_spec)
        await interaction.response.send_message(msg, ephemeral=True, delete_after=assign_delay)

        self.view.conn.commit()
        if role and member:
            try:
                await member.add_roles(role)
            except discord.Forbidden:
                logger.warning("Error: Missing 'Manage roles' permissions for {interaction.guild}.")
            except Exception as e:
                logger.error(e, exc_info=True)
                logger.error("Failed to assign tag role.")
        else:
            logger.warning(f'No role exists for raid {raid_id}.')

        await self.view.raid_cog.update_raid_post(raid_id, interaction.channel)

    def clear_assignment(self):
        slot = select_one(self.view.conn, 'Assignment', ['slot_id', 'byname'], ['player_id', 'raid_id'],
                          [self.view.player, self.view.raid_id])
        if slot is not None:
            assignment_columns = ['player_id', 'byname', 'class_name', 'spec']
            class_names = ','.join(self.view.raid_cog.slots_class_names[slot[0]])
            assignment_values = [None, _("<Open>"), class_names, 0]
            upsert(self.view.conn, 'Assignment', assignment_columns, assignment_values, ['raid_id', 'slot_id'],
                   [self.view.raid_id, slot[0]])


class ConfigureModal(discord.ui.Modal):

    def __init__(self, raid_cog, raid_id, guild_id=None, user_id=None):
        super().__init__(title='Raid Settings')
        self.raid_cog = raid_cog
        self.calendar_cog = raid_cog.bot.get_cog('CalendarCog')
        self.raid_id = raid_id
        self.conn = raid_cog.conn
        try:
            name, tier, aim, = select_one(self.conn, 'Raids', ['name', 'tier', 'boss'],
                                            ['raid_id'], [raid_id])
        except TypeError:
            logger.info("The raid has been deleted during editing.")
            return
        name_field = discord.ui.TextInput(custom_id='name', label='Name', default=self._modal_text(name, 256), max_length=256)
        tier_field = discord.ui.TextInput(custom_id='tier', label='Tier', required=False, default=self._modal_text(tier, 8), max_length=8)
        aim_field = discord.ui.TextInput(
            custom_id='boss', label='Aim', required=False, default=self._modal_text(aim, 4000, paragraph=True),
            max_length=4000, style=discord.TextStyle.paragraph)
        time_field = discord.ui.TextInput(
            custom_id='time', label='Time', required=False,
            placeholder=time_entry_placeholder(raid_cog.bot, guild_id, user_id, '', keep_current=True),
            max_length=64)
        delete_field = discord.ui.TextInput(custom_id='delete', label='Delete', required=False, placeholder=_("Type 'delete' here to delete the raid."), max_length=8)
        self.add_item(name_field)
        self.add_item(tier_field)
        self.add_item(aim_field)
        self.add_item(time_field)
        self.add_item(delete_field)

    @staticmethod
    def _modal_text(value, limit, paragraph=False):
        text = '' if value is None else str(value)
        if not paragraph:
            text = text.replace('\r', ' ').replace('\n', ' ')
        return text[:limit]

    async def on_submit(self, interaction: discord.Interaction):
        if not await self.raid_cog.has_raid_leader_role(interaction.user, interaction.guild, self.raid_id):
            await interaction.response.send_message('You can no longer edit this event.', ephemeral=True)
            return
        text_fields = interaction.data['components']
        raid_columns = [field['components'][0]['custom_id'] for field in text_fields]
        raid_values = [field['components'][0]['value'] for field in text_fields]
        # delete parsing
        delete_index = raid_columns.index('delete')
        delete_input = raid_values[delete_index]
        if delete_input.lower() == 'delete':
            await self.delete_raid(interaction)
            self.stop()
            return
        raid_columns.pop(delete_index)
        raid_values.pop(delete_index)
        tier_value = raid_values[raid_columns.index('tier')].upper()
        if tier_value and tier_value not in ('T1', 'T2', 'T2C', 'T3', 'T4', 'T5'):
            await interaction.response.send_message('Choose tier T1–T5, T2c, or leave it blank.', ephemeral=True)
            return
        # default response
        resp_msg = _("The raid settings have been successfully updated! Changes will be reflected momentarily.")
        # time parsing
        time_index = raid_columns.index('time')
        time_input = raid_values[time_index]
        if time_input:
            try:
                timestamp = Time().converter(self.raid_cog.bot, interaction.guild_id, interaction.user.id, time_input)
            except commands.BadArgument:
                resp_msg = _("Failed to parse time argument: ") + time_input
                raid_columns.pop(time_index)
                raid_values.pop(time_index)
            else:
                current_time = int(time.time())
                if timestamp <= current_time or current_time + 31536000 < timestamp:
                    raid_time = datetime.datetime.utcfromtimestamp(timestamp)
                    resp_msg = _("Events must start within 1 year. Your edit to {0} UTC will not be saved.").format(raid_time)
                    raid_columns.pop(time_index)
                    raid_values.pop(time_index)
                else:
                    raid_values[time_index] = timestamp
                    events = self.raid_cog.bot.get_cog('EventsCog')
                    if events:
                        events.store.write(
                            'UPDATE SharedEvents SET convert_closed=0, start_pinged=0 WHERE raid_id=?',
                            (self.raid_id,))
        else:
            raid_columns.pop(time_index)
            raid_values.pop(time_index)
        # write to database
        upsert(self.conn, 'Raids', raid_columns, raid_values, ['raid_id'], [self.raid_id])
        self.conn.commit()
        # respond
        await interaction.response.send_message(resp_msg, ephemeral=True, delete_after=assign_delay)
        # Update corresponding discord posts and events
        await self.raid_cog.update_raid_post(self.raid_id, interaction.channel)
        source_guild_id = select_one(self.conn, 'Raids', ['guild_id'], ['raid_id'], [self.raid_id])
        source_guild = self.raid_cog.bot.get_guild(source_guild_id)
        events = self.raid_cog.bot.get_cog('EventsCog')
        if events:
            await events.refresh_calendars_for_raid(self.raid_id)
        elif source_guild_id:
            await self.calendar_cog.update_calendar(source_guild_id)
        self.stop()

    async def delete_raid(self, interaction: discord.Interaction):
        await interaction.response.defer()
        events = self.raid_cog.bot.get_cog('EventsCog')
        if events and events.store.event(self.raid_id):
            event = events.store.event(self.raid_id)
            await events.cancel(self.raid_id)
            return
        # remove from memory first
        await self.raid_cog.cleanup_old_raid(self.raid_id, "Raid deleted via button.")
        # so deletion doesn't trigger another clean up
        post = interaction.channel.get_partial_message(self.raid_id)
        try:
            await post.delete()
        except discord.NotFound:
            pass


async def setup(bot):
    await bot.add_cog(RaidCog(bot))
    logger.info("Loaded Raid Cog.")
