"""HTTP API for the Vanguard activity. Discord's iframe cannot read the bot database directly."""
import base64
import hashlib
import hmac
import logging
import time

from aiohttp import web

from planning import export_session, import_plan

log = logging.getLogger(__name__)
PORT = 8787
TOKEN_TTL = 3600


class ActivityAPI:
    def __init__(self, bot, client_secret, client_id=None):
        self.bot = bot
        self.client_secret = client_secret
        self.client_id = client_id

    def application_id(self):
        if self.client_id:
            return str(self.client_id)
        user = getattr(self.bot, 'user', None)
        if user is None:
            raise RuntimeError('Activity client id is not configured.')
        return str(user.id)

    def mint(self, user_id, instance_id):
        exp = int(time.time()) + TOKEN_TTL
        body = f'{int(user_id)}:{instance_id}:{exp}'.encode()
        sig = hmac.new(self.client_secret.encode(), body, hashlib.sha256).hexdigest()
        return base64.urlsafe_b64encode(body).decode().rstrip('=') + '.' + sig

    def read_token(self, header):
        if not header or not header.startswith('Bearer '):
            raise PermissionError('Sign in from the Discord activity.')
        token = header.removeprefix('Bearer ').strip()
        try:
            body_b64, sig = token.split('.', 1)
            pad = '=' * ((4 - len(body_b64) % 4) % 4)
            body = base64.urlsafe_b64decode(body_b64 + pad)
            expected = hmac.new(self.client_secret.encode(), body, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig, expected):
                raise ValueError
            user_s, instance_id, exp_s = body.decode().split(':', 2)
            if int(exp_s) < time.time():
                raise PermissionError('Activity sign-in expired. Reopen the planner.')
            return int(user_s), instance_id
        except PermissionError:
            raise
        except Exception as exc:
            raise PermissionError('Sign in from the Discord activity.') from exc

    async def exchange(self, code):
        session = self.bot.http_session
        async with session.post('https://discord.com/api/oauth2/token', data={
            'client_id': self.application_id(),
            'client_secret': self.client_secret,
            'grant_type': 'authorization_code',
            'code': code,
        }) as resp:
            payload = await resp.json(content_type=None)
            if resp.status != 200 or 'access_token' not in payload:
                raise PermissionError('Discord did not accept this activity sign-in.')
            access = payload['access_token']
        async with session.get('https://discord.com/api/users/@me',
                                headers={'Authorization': f'Bearer {access}'}) as resp:
            user = await resp.json(content_type=None)
            if resp.status != 200 or 'id' not in user:
                raise PermissionError('Discord did not accept this activity sign-in.')
            return int(user['id'])

    async def verify_instance(self, instance_id, user_id):
        session = self.bot.http_session
        url = f'https://discord.com/api/v10/applications/{self.application_id()}/activity-instances/{instance_id}'
        async with session.get(url, headers={'Authorization': f'Bot {self.bot.token}'}) as resp:
            if resp.status != 200:
                raise PermissionError('This activity is no longer open.')
            data = await resp.json(content_type=None)
        users = {str(user) for user in data.get('users') or []}
        if str(user_id) not in users:
            raise PermissionError('You are not in this activity.')
        location = data.get('location') or {}
        if not location.get('guild_id'):
            raise PermissionError('Open the planner from a server calendar.')
        return location

    async def guild_member(self, guild_id, user_id):
        guild = self.bot.get_guild(int(guild_id)) if hasattr(self.bot, 'get_guild') else None
        if guild is None:
            raise PermissionError('Grima is not in that server.')
        try:
            return guild, await guild.fetch_member(int(user_id))
        except Exception as exc:
            raise PermissionError('Grima could not confirm your roles on that server.') from exc

    async def calendar_leader(self, user_id, guild_id):
        guild, member = await self.guild_member(guild_id, user_id)
        calendar = self.bot.get_cog('CalendarCog')
        if calendar is None or not calendar.is_raid_leader(member, guild):
            raise PermissionError('This control requires the configured raid leader role.')
        return guild

    async def source_leader(self, user_id, raid_id):
        raids = self.bot.get_cog('RaidCog')
        if raids is None:
            return False
        return await raids.has_raid_leader_role(type('User', (), {'id': int(user_id)})(), None, int(raid_id))

    def planning(self):
        planning = self.bot.get_cog('PlanningCog')
        if planning is None:
            raise RuntimeError('Planner integration is unavailable.')
        return planning

    def raids_for(self, guild_id):
        calendar = self.bot.get_cog('CalendarCog')
        rows = calendar.activity_raids(int(guild_id)) if calendar else []
        return [dict(raid_id=row[0], name=row[1], tier=row[2] or '', time=row[3]) for row in rows]

    def session_for(self, raid_id):
        planning = self.planning()
        event = planning.store.event(int(raid_id))
        if not event:
            raise ValueError('That raid is not available.')
        if planning.store.one('SELECT 1 FROM EventPolls WHERE raid_id=? AND resolved=0', (int(raid_id),)):
            raise ValueError('Resolve the poll before planning this raid.')
        data = export_session(event, planning.players(int(raid_id)), planning.specs())
        plan = planning.plan(int(raid_id))
        return dict(revision=plan['revision'] if plan else 0, session=data)

    async def publish(self, raid_id, body):
        planning = self.planning()
        event = planning.store.event(int(raid_id))
        if not event:
            raise ValueError('That raid is not available.')
        session = body.get('session') if isinstance(body, dict) else None
        expected = body.get('expected_revision') if isinstance(body, dict) else None
        if not isinstance(session, dict) or not isinstance(expected, int) or isinstance(expected, bool):
            raise ValueError('Send the plan and the revision you loaded.')
        teams = import_plan(session, event, planning.players(int(raid_id)), planning.specs(), require_identity=True)
        revision = planning.save(event, teams, expected)
        planning.ensure_signups(int(raid_id), teams)
        await planning.sync(int(raid_id))
        return revision

    def app(self):
        application = web.Application(client_max_size=2_000_000)
        application.router.add_post('/api/session', self.session_login)
        application.router.add_get('/api/raids', self.raid_list)
        application.router.add_get('/api/raids/{raid_id}', self.raid_session)
        application.router.add_post('/api/raids/{raid_id}/plan', self.raid_publish)
        return application

    async def session_login(self, request):
        try:
            body = await request.json()
            code = body.get('code') if isinstance(body, dict) else None
            instance_id = body.get('instance_id') if isinstance(body, dict) else None
            if not isinstance(code, str) or not isinstance(instance_id, str) or not code or not instance_id:
                raise ValueError('Missing activity sign-in.')
            user_id = await self.exchange(code)
            location = await self.verify_instance(instance_id, user_id)
            await self.calendar_leader(user_id, location['guild_id'])
        except (PermissionError, ValueError) as exc:
            return web.json_response({'error': str(exc)}, status=403 if isinstance(exc, PermissionError) else 400)
        return web.json_response({'token': self.mint(user_id, instance_id), 'user_id': str(user_id)})

    async def authorized(self, request):
        user_id, instance_id = self.read_token(request.headers.get('Authorization'))
        location = await self.verify_instance(instance_id, user_id)
        await self.calendar_leader(user_id, location['guild_id'])
        return user_id, int(location['guild_id'])

    async def raid_list(self, request):
        try:
            _user_id, guild_id = await self.authorized(request)
        except PermissionError as exc:
            return web.json_response({'error': str(exc)}, status=403)
        return web.json_response({'raids': self.raids_for(guild_id)})

    async def raid_session(self, request):
        try:
            user_id, _guild_id = await self.authorized(request)
            raid_id = int(request.match_info['raid_id'])
            if not await self.source_leader(user_id, raid_id):
                raise PermissionError('Planning this raid requires its source server’s raid leader role.')
            payload = self.session_for(raid_id)
        except PermissionError as exc:
            return web.json_response({'error': str(exc)}, status=403)
        except (ValueError, KeyError) as exc:
            return web.json_response({'error': str(exc)}, status=400)
        return web.json_response(payload)

    async def raid_publish(self, request):
        try:
            user_id, _guild_id = await self.authorized(request)
            raid_id = int(request.match_info['raid_id'])
            if not await self.source_leader(user_id, raid_id):
                raise PermissionError('Planning this raid requires its source server’s raid leader role.')
            body = await request.json()
            revision = await self.publish(raid_id, body)
        except PermissionError as exc:
            return web.json_response({'error': str(exc)}, status=403)
        except (ValueError, KeyError) as exc:
            return web.json_response({'error': str(exc)}, status=400)
        return web.json_response({'revision': revision})

    async def serve(self):
        runner = web.AppRunner(self.app())
        await runner.setup()
        await web.TCPSite(runner, '0.0.0.0', PORT).start()
        log.info('Activity API listening on %s', PORT)
        return runner
