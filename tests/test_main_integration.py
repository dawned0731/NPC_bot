"""Import the actual bot with all external I/O replaced, then run its entry points."""
import asyncio
import copy
import importlib.util
import os
from pathlib import Path
import socket
import sys
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import firebase_admin
from test_season_storage import MemoryDB, PRE
from test_season_transition import fixture
from season_transition import KST


class Clock(datetime):
    value = datetime(2026, 11, 30, 22, 59, 59, tzinfo=KST)
    @classmethod
    def now(cls, tz=None):
        return cls.value.astimezone(tz) if tz else cls.value.replace(tzinfo=None)


class MainIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stack = []
        def start(p):
            self.stack.append(p)
            self.addCleanup(p.stop)
            return p.start()
        start(patch.object(socket.socket, 'connect', side_effect=AssertionError('Network forbidden in tests')))
        start(patch.dict(os.environ, {'FIREBASE_KEY_JSON': '{}', 'DISCORD_TOKEN': 'offline-test', 'DISCORD_GUILD_ID': '0'}))
        start(patch('dotenv.load_dotenv'))
        start(patch.object(firebase_admin, 'get_app', return_value=object()))
        start(patch('firebase_admin.db.reference', side_effect=AssertionError('Live DB forbidden')))
        spec = importlib.util.spec_from_file_location('_npc_offline_test', Path('main.py'))
        self.main = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = self.main
        spec.loader.exec_module(self.main)
        root = fixture()
        root['season_state'].pop('preseason_cleared_for')
        self.db = MemoryDB(root)
        self.main.db = self.db
        self.main.settlement_service.g['db'] = self.db
        self.main.datetime = Clock
        Clock.value = datetime(2026, 11, 30, 22, 59, 59, tzinfo=KST)
        start(patch('season_runtime.datetime', Clock))
        start(patch('season_policy.datetime', Clock))
        self.channel = SimpleNamespace(send=AsyncMock(), permissions_for=lambda m: SimpleNamespace(view_channel=True, send_messages=True, embed_links=True))
        self.guild = SimpleNamespace(id=1, me=object(), owner_id=1, members=[], get_channel=lambda i: self.channel,
                                     get_channel_or_thread=lambda i: self.channel)
        self.main.ensure_guild_member_cache_complete = AsyncMock(return_value=(True, ''))

    async def asyncTearDown(self):
        await self.main.bot.close()
        sys.modules.pop('_npc_offline_test', None)
        for p in reversed(self.stack):
            p.stop()

    def interaction(self, command='출석'):
        return SimpleNamespace(extras={}, guild=self.guild, channel=self.channel, command=SimpleNamespace(name=command),
            created_at=datetime.now(KST), is_expired=lambda: False, channel_id=123,
            user=SimpleNamespace(id=42, bot=False, display_name='테스트', display_avatar=SimpleNamespace(url='https://example.com/a.png')),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()), edit_original_response=AsyncMock())

    def http_error(self, status=429, retry=30):
        response = SimpleNamespace(status=status, reason='error', headers={'Retry-After': str(retry)})
        return self.main.discord.HTTPException(response, 'blocked')

    async def test_429_checkin_saved_once_ranking_and_delayed_delivery(self):
        m = self.main
        m.update_role_and_nick = AsyncMock()
        m.get_channel_from_cfg = AsyncMock(return_value=None)
        self.db.root['exp_data']['42']['exp'] = 0
        i, duplicate, ranking = self.interaction(), self.interaction(), self.interaction('출석랭킹')
        self.guild.get_member = lambda uid: i.user
        self.guild.members = [i.user]
        i.response.defer.side_effect = self.http_error(retry=0.2)
        await asyncio.gather(m.attend.callback(i), m.attend.callback(duplicate))
        self.assertEqual(self.db.root[m.ATTENDANCE_DB_KEY]['42']['total_days'], 1)
        self.assertEqual(self.db.root['exp_data']['42']['exp'], 12000)
        self.assertEqual(len(m.delivery.pending), 1)
        await m.attend_ranking.callback(ranking)
        self.assertEqual(len(m.delivery.pending), 2)
        self.channel.send.assert_not_awaited()
        i.followup.send.assert_not_awaited()
        duplicate.response.defer.assert_not_awaited()
        ranking.response.defer.assert_not_awaited()
        self.assertTrue(m.delivery.paused())
        await asyncio.gather(*m.delivery.pending.values())
        self.assertEqual(self.channel.send.await_count, 2)
        self.assertEqual({call.kwargs['embed'].title for call in self.channel.send.await_args_list},
                         {'오늘의 출석', '🏅 출석 랭킹'})

    async def test_rank_429_delivers_actual_ranking_after_backoff(self):
        m = self.main
        i = self.interaction('출석랭킹')
        self.guild.members = [i.user, SimpleNamespace(id=43, bot=False, display_name='회원')]
        self.guild.get_member = lambda uid: i.user
        self.db.root[m.ATTENDANCE_DB_KEY] = {
            '42': {'total_days': 10, 'streak': 3}, '43': {'total_days': 10, 'streak': 4},
            '44': {'total_days': 500}, '45': 'malformed'}
        i.response.defer.side_effect = self.http_error(retry=0)
        await m.attend_ranking.callback(i)
        self.channel.send.assert_not_awaited()
        await asyncio.gather(*m.delivery.pending.values())
        embed = self.channel.send.await_args.kwargs['embed']
        self.assertIn('1위. 회원', embed.description)
        self.assertIn('2위', embed.fields[0].value)
        self.assertNotIn('500일', embed.description)
        self.assertFalse(m.delivery.pending)

    async def test_429_after_commit_retries_result_only(self):
        m = self.main
        i = self.interaction()
        m.update_role_and_nick = AsyncMock(side_effect=RuntimeError('nickname unavailable'))
        m.get_channel_from_cfg = AsyncMock(return_value=None)
        i.followup.send.side_effect = self.http_error(retry=0)
        with self.assertLogs(level='ERROR'):
            await m.attend.callback(i)
        await asyncio.gather(*m.delivery.pending.values())
        i.edit_original_response.assert_awaited_once()
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.db.root[m.ATTENDANCE_DB_KEY]['42']['total_days'], 1)

    async def test_403_does_not_publish_fallback_or_charge_recovery_on_429(self):
        m = self.main
        i = self.interaction()
        i.response.defer.side_effect = self.http_error(status=403)
        before = copy.deepcopy(self.db.root)
        with self.assertRaises(m.discord.HTTPException):
            await m.attend.callback(i)
        i.data = {'custom_id': 'attendance:recover:42:2026-11-30'}
        i.response.defer.side_effect = self.http_error()
        await m.attendance_recovery_interaction(i)
        self.assertEqual(self.db.root, before)
        self.channel.send.assert_not_awaited()

    async def test_checkin_waits_for_short_season_probe(self):
        m = self.main
        m.update_role_and_nick = AsyncMock()
        m.get_channel_from_cfg = AsyncMock(return_value=None)
        async with m.SEASON_GATE.exclusive():
            task = asyncio.create_task(m.attend.callback(self.interaction()))
            await asyncio.sleep(0)
            self.assertFalse(task.done())
        await task
        self.assertEqual(self.db.root[m.ATTENDANCE_DB_KEY]['42']['total_days'], 1)

    async def test_no_fallback_after_lost_access(self):
        m = self.main
        i = self.interaction('출석랭킹')
        self.guild.get_member = lambda uid: i.user
        i.response.defer.side_effect = self.http_error(retry=0)
        await m.attend_ranking.callback(i)
        self.channel.permissions_for = lambda member: SimpleNamespace(view_channel=False)
        await asyncio.gather(*m.delivery.pending.values())
        self.channel.send.assert_not_awaited()

    async def test_long_retry_after_never_shortened_and_no_rest_retry(self):
        m = self.main
        i = self.interaction()
        i.response.defer.side_effect = self.http_error(retry=600)
        start = m.time.monotonic()
        self.assertFalse(await m.delivery.acknowledge(i))
        self.assertGreaterEqual(m.delivery.callback_until, start + 600)
        m.delivery.limited(self.http_error(retry=1))
        self.assertGreaterEqual(m.delivery.rest_until, start + 600)
        await m.delivery.notify(self.channel, 'notice')
        await asyncio.sleep(0)
        self.channel.send.assert_not_awaited()
        m.delivery.sender.cancel()
        await asyncio.gather(m.delivery.sender, return_exceptions=True)

    async def test_48_minute_limit_and_second_429_resend_only_once(self):
        m = self.main
        i = self.interaction()
        self.guild.get_member = lambda uid: i.user
        i.response.defer.side_effect = self.http_error(retry=2908)
        self.channel.send.side_effect = [self.http_error(retry=1805), None]
        m.update_role_and_nick = AsyncMock()
        m.get_channel_from_cfg = AsyncMock(return_value=None)
        self.db.root['exp_data']['42']['exp'] = 0
        seconds = 0
        delays = []

        async def advance(delay):
            nonlocal seconds
            delays.append(delay)
            seconds += delay
            i.created_at -= timedelta(seconds=delay)

        with patch('discord_delivery.time', SimpleNamespace(monotonic=lambda: seconds)), \
                patch('discord_delivery.asyncio.sleep', side_effect=advance):
            await m.attend.callback(i)
            await asyncio.gather(*m.delivery.pending.values())
        self.assertEqual(delays, [2908.25, 1805.25])
        self.assertEqual(self.channel.send.await_count, 2)
        self.assertIn('요청 당시', self.channel.send.await_args.kwargs['content'])
        self.assertEqual(self.db.root['exp_data']['42']['exp'], 12000)
        self.assertEqual(self.db.root[m.ATTENDANCE_DB_KEY]['42']['total_days'], 1)
        self.assertFalse(m.delivery.pending)

    async def test_expired_webhook_uses_original_channel_no_stale_recovery_button(self):
        m = self.main
        i = self.interaction()
        self.guild.get_member = lambda uid: i.user
        i.created_at -= timedelta(days=1)
        i.is_expired = lambda: True
        i.followup.send.side_effect = self.http_error(retry=0)
        embed = m.discord.Embed(title='출석 완료')
        for name in ('출석 기록', '오늘 받은 경험치', '레벨', '연속 출석 복구'):
            embed.add_field(name=name, value='기록')
        await m.delivery.result(i, True, embed=embed, view=m.discord.ui.View())
        await asyncio.gather(*m.delivery.pending.values())
        i.edit_original_response.assert_not_awaited()
        self.channel.send.assert_awaited_once()
        payload = self.channel.send.await_args.kwargs
        self.assertNotIn('view', payload)
        self.assertEqual(len(payload['embed'].fields), 3)
        self.assertIn('출석 기록', payload['embed'].title)

    async def test_rate_limit_status_restores_after_cooldown(self):
        m = self.main
        m.bot.is_ready = lambda: True
        m.bot.change_presence = AsyncMock()
        m.delivery.limited(self.http_error(retry=2908), callback=True)
        await m.response_status_task.coro()
        self.assertIn('재개 예정', m.bot.change_presence.await_args.kwargs['activity'].name)
        m.delivery.rest_until = 0
        await m.response_status_task.coro()
        self.assertEqual(m.bot.change_presence.await_args.kwargs['activity'].name, m.NORMAL_PRESENCE)

    async def test_level100_rechecks_balance_after_season_probe(self):
        m = self.main
        Clock.value = datetime(2026, 11, 20, 10, tzinfo=KST)
        self.db.root['season_state'].update(settled=False, status='regular')
        self.db.root['season_rewards']['2026_fall'] = {'title_name': '가을 기록'}
        member = self.interaction().user
        member.guild = self.guild
        member.send = AsyncMock()
        started = asyncio.Event()
        wait_available = m.SEASON_GATE.wait_available

        async def wait_for_probe():
            started.set()
            await wait_available()

        with patch.object(m.SEASON_GATE, 'wait_available', wait_for_probe):
            async with m.SEASON_GATE.exclusive():
                task = asyncio.create_task(m.maybe_award_level100(member, 100, reason='voice_xp'))
                await asyncio.wait_for(started.wait(), timeout=2)
                self.assertFalse(task.done())
                self.db.root['exp_data']['42']['exp'] = 0
            self.assertEqual((await task)['reason'], 'season_or_balance_changed')
        member.send.assert_not_awaited()
        self.db.root['exp_data']['42']['exp'] = m.SEASON_TOTAL_XP_TO_MAX
        self.assertTrue((await m.maybe_award_level100(member, 100, reason='attendance'))['awarded'])
        self.assertFalse((await m.maybe_award_level100(member, 100, reason='voice_xp'))['awarded'])
        member.send.assert_awaited_once()

    async def test_voice_ticks_wait_for_short_periodic_season_check(self):
        m = self.main
        self.guild.voice_channels = [SimpleNamespace(id=9999, category=None, members=[
            SimpleNamespace(id=n, bot=False, display_name=str(n)) for n in range(50, 55)])]
        self.guild.stage_channels = []
        m.get_channel_from_cfg = AsyncMock(return_value=None)
        m.update_role_and_nick = AsyncMock()
        m.aseason_xp_enabled = AsyncMock(return_value=True)
        m.aget_guild_config = AsyncMock(return_value={})
        with patch.object(type(m.bot), 'guilds', new=property(lambda _: [self.guild])):
            async with m.SEASON_GATE.exclusive():
                voice = asyncio.create_task(m.voice_xp_task.coro())
                mission = asyncio.create_task(m.repeat_vc_mission_task.coro())
                await asyncio.sleep(0)
                self.assertFalse(voice.done())
                self.assertFalse(mission.done())
            await asyncio.gather(voice, mission)
        for uid in range(50, 55):
            record = self.db.root['exp_data'][str(uid)]
            self.assertEqual(record['voice_minutes'], 1)
            self.assertEqual(record['_mission']['repeat_vc']['minutes'], 1)

    async def test_vc_rewards_grouped_and_no_lost_xp_on_429(self):
        m = self.main
        members = [SimpleNamespace(id=n, bot=False, display_name=str(n)) for n in range(50, 55)]
        self.guild.voice_channels = [SimpleNamespace(id=9999, category=None, members=members)]
        self.guild.stage_channels = []
        m.get_channel_from_cfg = AsyncMock(return_value=self.channel)
        m.update_role_and_nick = AsyncMock()
        self.channel.send.side_effect = [self.http_error(retry=0), None]
        self.db.root['mission_data'] = {
            str(member.id): {'date': '2026-11-30', 'repeat_vc': {'minutes': 14}} for member in members}
        with patch.object(type(m.bot), 'guilds', new=property(lambda _: [self.guild])):
            await m.repeat_vc_mission_task.coro()
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.channel.send.await_args.args[0].count('1500XP'), 5)
        await m.delivery.sender
        self.assertEqual(self.channel.send.await_count, 2)
        for member in members:
            self.assertEqual(self.db.root['exp_data'][str(member.id)]['exp'], 1500)

    async def test_title_retry_uses_latest_equipped_title(self):
        m = self.main
        member = SimpleNamespace(id=42, guild=self.guild, bot=False, display_name='테스트',
                                 edit=AsyncMock(side_effect=[self.http_error(), None]))
        self.guild.get_member = lambda uid: member
        m.aget_equipped_title_text = AsyncMock(side_effect=['이전', '현재'])
        self.assertFalse(await m.apply_member_title(member, 1))
        self.assertIn((1, 42), m._PENDING_TITLES)
        await m.voice_count_channel_task.coro()
        member.edit.assert_awaited_once()
        m.delivery.rest_until = 0
        with patch.object(m.bot, 'get_guild', return_value=self.guild):
            await m.voice_count_channel_task.coro()
        self.assertIn('현재', member.edit.await_args.kwargs['nick'])
        self.assertFalse(m._PENDING_TITLES)

    async def test_full_module_commands_serialize_and_expected_features_remain(self):
        commands = {c.name: c for c in self.main.bot.tree.get_commands()}
        for name in ('시즌관리', '시즌정보', '정보', '랭킹', '활동', '출석', '출석랭킹', '칭호관리', '연결끊기', '정산재개'):
            self.assertIn(name, commands)
        for name in ('현재시즌초기화', '다음시즌준비', '시즌보상설정'):
            self.assertNotIn(name, commands)
        for command in commands.values():
            payload = command.to_dict(self.main.bot.tree)
            self.assertLessEqual(len(payload['description']), 100)
        self.assertTrue(commands['시즌관리'].default_permissions.administrator)
        self.assertEqual(len(self.main.season_boundary_task.time), 2)
        self.assertEqual({t.hour for t in self.main.season_boundary_task.time}, {0, 23})
        for t in self.main.season_boundary_task.time:
            self.assertEqual(t.utcoffset().total_seconds(), 9 * 3600)

    async def test_actual_23_reset_00_open_and_late_commit_and_retry(self):
        m = self.main
        state = await m.aget_effective_season_state()
        self.assertEqual(m.season_policy.multiplier(state), 10)
        self.assertEqual(m.calculate_level(1381600), 1257)
        async with m.get_user_state_lock('42'):
            await m.afirebase_root_update_strict({'exp_data/42': {'exp': 99999}, 'mission_data/42': {'text_count': 29}})
        old_state = copy.deepcopy(m.season_policy.STATE.get())
        Clock.value = datetime(2026, 11, 30, 23, 0, tzinfo=KST)
        await m.process_season_start_if_needed(self.guild)
        self.assertEqual(self.db.root['exp_data']['42']['exp'], 0)
        state = await m.aget_effective_season_state()
        self.assertEqual(m.season_policy.multiplier(state), 0)
        m.season_policy.bind(old_state)
        with self.assertRaises(ValueError):
            await m.afirebase_root_update_strict({'exp_data/42': {'exp': 88888}})
        Clock.value = datetime(2026, 12, 1, 0, 0, tzinfo=KST)
        result = await m.process_season_start_if_needed(self.guild)
        self.assertTrue(result['processed'], result)
        state = await m.aget_effective_season_state()
        self.assertEqual(state['current_season_id'], '2026_winter')
        self.assertEqual(m.season_policy.multiplier(state), 1)
        self.assertEqual(m.calculate_level(1381600), 100)
        async with m.get_user_state_lock('42'):
            await m.afirebase_root_update_strict({'exp_data/42': {'exp': 30}})
        await m.process_season_start_if_needed(self.guild)
        self.assertEqual(self.db.root['exp_data']['42']['exp'], 30)
        self.assertNotIn('preseason_archives', self.db.root)
        self.channel.send.assert_awaited()

    async def test_actual_attendance_preseason_10x_then_locked_zero_and_retry(self):
        m = self.main
        m.update_role_and_nick = AsyncMock()
        m.get_channel_from_cfg = AsyncMock(return_value=None)
        self.db.root['exp_data']['42']['exp'] = 0
        await m.attend.callback(self.interaction())
        self.assertEqual(self.db.root['exp_data']['42']['exp'], 12000)
        await m.attend.callback(self.interaction())
        self.assertEqual(self.db.root['exp_data']['42']['exp'], 12000)
        # A different member can attend during the maintenance hour, at 0 XP.
        Clock.value = datetime(2026, 11, 30, 23, 30, tzinfo=KST)
        i = self.interaction(); i.user.id = 99
        await m.attend.callback(i)
        self.assertEqual(self.db.root.get('exp_data', {}).get('99', {}).get('exp', 0), 0)
        self.assertEqual(self.db.root[m.ATTENDANCE_DB_KEY]['99']['total_days'], 1)
        self.assertGreater(self.db.root['exp_data']['99']['last_activity'], 0)

    async def test_calendar_leap_year_and_original_dates(self):
        m = self.main
        for year, kind, end, pre in ((2026, 'spring', '2026-05-24', '2026-05-25'), (2026, 'summer', '2026-08-24', '2026-08-25'), (2026, 'fall', '2026-11-23', '2026-11-24'), (2027, 'winter', '2028-02-22', '2028-02-23')):
            dates = m._season_dates_for_type(year, kind)
            self.assertEqual(str(dates['regular_end']), end)
            self.assertEqual(str(dates['preseason_start']), pre)

    async def test_actual_chat_voice_and_mission_rewards_for_both_phases(self):
        m = self.main
        m.update_role_and_nick = AsyncMock()
        m.get_channel_from_cfg = AsyncMock(return_value=None)
        m.bot.process_commands = AsyncMock()
        member = SimpleNamespace(id=42, bot=False, display_name='테스트', mention='<@42>', roles=[], guild=self.guild)
        vc = SimpleNamespace(id=9999, category=None, members=[member])
        self.guild.voice_channels = [vc]
        self.guild.stage_channels = []
        self.guild.get_member = lambda uid: None
        message = SimpleNamespace(author=member, guild=self.guild, webhook_id=None, content='테스트 대화',
                                  channel=SimpleNamespace(id=9999, send=AsyncMock()))
        for pre, factor in ((True, 10), (False, 1)):
            Clock.value = datetime(2026, 11, 30 if pre else 20, 12, tzinfo=KST)
            state = dict(fixture()['season_state'], settled=pre, status='preseason' if pre else 'regular')
            self.db.root = {'season_state': state, 'exp_data': {'42': {'exp': 0}},
                'mission_data': {'42': {'date': Clock.value.strftime('%Y-%m-%d'), 'text': {'count': 29}, 'repeat_vc': {'minutes': 14}}}}
            m._last_user_ts.clear()
            with patch.object(m.random, 'randint', return_value=2):
                await m.on_message(message)
            self.assertEqual(self.db.root['exp_data']['42']['exp'], (2 + 300) * factor)
            self.assertTrue((await m.aget_user_mission('42', Clock.value.strftime('%Y-%m-%d')))['text']['completed'])
            with patch.object(type(m.bot), 'guilds', new=property(lambda _: [self.guild])):
                with patch.object(m.random, 'randint', return_value=2):
                    await m.voice_xp_task.coro()
                self.assertEqual(self.db.root['exp_data']['42']['exp'], (2 + 300 + 2) * factor)
                vc.members = [member] + [SimpleNamespace(id=n, bot=False) for n in range(43, 47)]
                # Only the first member has 14 minutes; others accrue one minute.
                await m.repeat_vc_mission_task.coro()
                self.assertEqual(self.db.root['exp_data']['42']['exp'], (2 + 300 + 2 + 150) * factor)
                vc.members = [member]

    async def test_manual_adjustments_not_multiplied_and_maintenance_rejects(self):
        m = self.main
        m.update_role_and_nick = AsyncMock()
        m.get_channel_from_cfg = AsyncMock(return_value=None)
        self.db.root['exp_data']['42']['exp'] = 0
        member = SimpleNamespace(id=42, mention='<@42>', display_name='테스트')
        await m.grant_xp.callback(self.interaction(), member, 100)
        await m.deduct_xp.callback(self.interaction(), member, 30)
        self.assertEqual(self.db.root['exp_data']['42']['exp'], 70)
        Clock.value = datetime(2026, 11, 30, 23, 0, tzinfo=KST)
        await m.grant_xp.callback(self.interaction(), member, 100)
        await m.deduct_xp.callback(self.interaction(), member, 30)
        self.assertEqual(self.db.root['exp_data']['42']['exp'], 70)

    async def test_actual_settlement_commits_official_record_once_and_starts_preseason(self):
        from season_safety import fingerprint
        m = self.main
        self.guild.get_member = lambda uid: None
        self.db.root['season_state']['settled'] = False
        self.db.root['season_rewards']['2026_fall'] = {'title_name': '가을 기록'}
        state = await m.aget_effective_season_state()
        signature = fingerprint(state, self.db.root['season_rewards']['2026_fall'], self.db.root['exp_data'])
        async with m.SEASON_GATE.exclusive():
            await m.settlement_service.commit(self.interaction(), signature)
        self.assertEqual(self.db.root['exp_data']['42']['exp'], 0)
        self.assertEqual(self.db.root['season_records']['2026_fall']['42']['final_exp'], 1381600)
        self.assertTrue(self.db.root['season_settlement']['core_done'])
        self.assertEqual(m.season_policy.multiplier(await m.aget_effective_season_state()), 10)
        self.db.root['exp_data']['42']['exp'] = 500
        with self.assertRaises(ValueError):
            await m.settlement_service.commit(self.interaction(), signature)
        await m.settlement_service.resume(self.guild)
        self.assertEqual(self.db.root['exp_data']['42']['exp'], 500)

    async def test_missing_preparation_recovers_after_admin_configuration(self):
        m = self.main
        self.db.root['season_state']['next_ready'] = False
        Clock.value = datetime(2026, 12, 1, 0, 10, tzinfo=KST)
        await m.process_season_start_if_needed(self.guild)
        self.assertEqual(self.db.root['exp_data']['42']['exp'], 1381600)
        self.assertEqual(self.db.root['season_state']['status'], 'locked')
        paths = len(self.db.paths)
        await m.process_season_start_if_needed(self.guild)
        self.assertNotIn('', self.db.paths[paths:])
        self.db.root['season_state']['next_ready'] = True
        result = await m.process_season_start_if_needed(self.guild)
        self.assertTrue(result['processed'], result)
        self.assertEqual(self.db.root['exp_data']['42']['exp'], 0)
        self.assertEqual(self.db.root['season_state']['current_season_id'], '2026_winter')

    async def test_brief_voice_visit_records_activity_during_maintenance(self):
        Clock.value = datetime(2026, 11, 30, 23, 30, tzinfo=KST)
        member = SimpleNamespace(id=99, bot=False)
        await self.main.record_voice_activity(member, SimpleNamespace(channel=None), SimpleNamespace(channel=object()))
        self.assertGreater(self.db.root['exp_data']['99']['last_activity'], 0)
        self.assertEqual(self.db.root['exp_data']['99'].get('exp', 0), 0)

    async def test_startup_installs_role_editor_alongside_existing_commands(self):
        m = self.main
        m.start_web_app = AsyncMock()
        m._safe_start = AsyncMock()
        original = {c.name for c in m.bot.tree.get_commands()}
        await m._main()
        registered = {c.name for c in m.bot.tree.get_commands()}
        self.assertTrue(original <= registered)
        self.assertTrue({'역할수정채널지정', '역할수정게임', '역할수정mbti', '입장검사'} <= registered)
        self.assertLessEqual(len(registered), 100)
        for command in m.bot.tree.get_commands():
            command.to_dict(m.bot.tree)
        m._safe_start.assert_awaited_once()
