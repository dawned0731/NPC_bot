import asyncio
import copy
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
from discord.ext import commands

from role_editor import RoleEditor, PrivateEditor, PublicEntry, RoleEditorCommands, install


class Store:
    def __init__(self, config=None):
        self.config = copy.deepcopy(config or {})
        self.put = AsyncMock(side_effect=self.save)

    async def get(self, guild_id):
        return copy.deepcopy(self.config)

    async def save(self, guild_id, config):
        self.config = copy.deepcopy(config)


class Role:
    def __init__(self, rid, **permissions):
        self.id, self.name = rid, f'역할 {rid}'
        self.managed = False
        self.permissions = discord.Permissions(**permissions)

    def is_default(self):
        return self.id == 0

    def __ge__(self, other):
        return self.id >= other.id


class Guild:
    def __init__(self):
        self.id = 77
        self.roles = {i: Role(i) for i in range(101)}
        self.ids = {1, 50, 99}
        self.calls = []
        self.fail_remove = False
        self.me = SimpleNamespace(top_role=Role(1000), guild_permissions=discord.Permissions(manage_roles=True))
        self.channels = {}
        self.fetch_member = AsyncMock(side_effect=lambda uid: Member(self, uid))

    def get_role(self, rid):
        return self.roles.get(rid)

    def get_channel(self, cid):
        return self.channels.get(cid)


class Member:
    def __init__(self, guild, uid=42, admin=False):
        self.guild, self.id = guild, uid
        self.roles = [guild.roles[i] for i in guild.ids if i in guild.roles]
        self.guild_permissions = discord.Permissions(administrator=admin)

    async def add_roles(self, *roles, **kwargs):
        self.guild.calls.append(('add', [r.id for r in roles], kwargs))
        self.guild.ids.update(r.id for r in roles)

    async def remove_roles(self, *roles, **kwargs):
        if self.guild.fail_remove:
            response = SimpleNamespace(status=403, reason='Forbidden')
            raise discord.Forbidden(response, 'permissions changed')
        self.guild.calls.append(('remove', [r.id for r in roles], kwargs))
        self.guild.ids.difference_update(r.id for r in roles)


def configured():
    return {'channel_id': 10, 'message_id': 123,
            'game': {'1': {'label': '롤', 'order': 1}, '2': {'label': '발로란트', 'order': 2}},
            'mbti': {str(i): {'label': label, 'order': i} for i, label in enumerate(
                ['ISTJ', 'ISFJ', 'INFJ', 'INTJ', 'ISTP', 'ISFP', 'INFP', 'INTP',
                 'ESTP', 'ESFP', 'ENFP', 'ENTP', 'ESTJ', 'ESFJ', 'ENFJ', 'ENTJ'], start=50)}}


class EditorFixture:
    def setUp(self):
        self.guild = Guild()
        self.store = Store(configured())
        self.admission = SimpleNamespace(config=AsyncMock(return_value={
            'enabled': True, 'member_role_id': 99, 'questions': {'year': {'year': {'role_id': 98}}, 'interests': {'game': {'role_id': 1}}}}))
        self.service = RoleEditor(None, self.admission, self.store)
        self.origin = self.interaction()
        self.view = PrivateEditor(self.service, self.origin, configured(), Member(self.guild))

    def interaction(self, uid=42, admin=False, channel_id=10):
        channel = self.guild.channels.get(channel_id)
        return SimpleNamespace(guild_id=self.guild.id, guild=self.guild, channel_id=channel_id, channel=channel,
            user=Member(self.guild, uid, admin), message=SimpleNamespace(id=123),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()), edit_original_response=AsyncMock())

    def button(self, label):
        return next(b for b in self.view.children if b.label == label)

    async def click(self, label, interaction=None):
        i = interaction or self.interaction()
        await self.button(label).callback(i)
        return i


class EditorTests(EditorFixture, unittest.IsolatedAsyncioTestCase):
    async def test_initial_summary_private_entry_and_member_roles(self):
        await self.service.open(self.origin)
        self.origin.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        sent = self.origin.edit_original_response.await_args.kwargs
        self.assertIn('롤', sent['embed'].fields[0].value)
        self.assertIn('ISTJ', sent['embed'].fields[1].value)
        self.assertEqual([b.label for b in sent['view'].children], ['게임 역할 수정', 'MBTI 수정', '수정완료!'])
        self.assertEqual(self.guild.calls, [])

    async def test_game_add_remove_colors_and_no_extra_messages(self):
        await self.click('게임 역할 수정')
        self.assertEqual(self.button('롤').style, discord.ButtonStyle.success)
        self.assertEqual(self.button('발로란트').style, discord.ButtonStyle.secondary)
        i = await self.click('발로란트')
        self.assertIn(2, self.guild.ids)
        self.assertEqual(self.button('발로란트').style, discord.ButtonStyle.success)
        self.assertEqual(i.response.send_message.await_count, 0)
        self.assertEqual(i.edit_original_response.await_count, 1)
        await self.click('발로란트')
        self.assertNotIn(2, self.guild.ids)
        self.assertEqual(self.button('발로란트').style, discord.ButtonStyle.danger)
        await self.click('이전 화면')
        await self.click('게임 역할 수정')
        self.assertEqual(self.button('발로란트').style, discord.ButtonStyle.danger)
        self.assertIn(99, self.guild.ids)
        self.assertTrue(all(call[2]['atomic'] for call in self.guild.calls))

    async def test_mbti_four_buttons_four_rows_and_exclusive_switch(self):
        await self.click('MBTI 수정')
        for row in range(4):
            self.assertEqual(sum(b.row == row for b in self.view.children), 4)
        self.assertEqual(self.button('수정완료!').row, 4)
        await self.click('ENFP')
        self.assertIn(60, self.guild.ids)
        self.assertNotIn(50, self.guild.ids)
        self.assertEqual(self.button('ISTJ').style, discord.ButtonStyle.danger)
        self.assertEqual(self.button('ENFP').style, discord.ButtonStyle.success)
        self.assertEqual(self.guild.ids & {1, 99}, {1, 99})
        await self.click('ENFP')
        self.assertFalse(self.guild.ids & set(range(50, 66)))

    async def test_duplicate_old_click_does_not_toggle_twice(self):
        await self.click('게임 역할 수정')
        button = self.button('발로란트')
        await asyncio.gather(button.callback(self.interaction()), button.callback(self.interaction()))
        self.assertIn(2, self.guild.ids)
        self.assertEqual(len(self.guild.calls), 1)

    async def test_done_removes_view_and_stale_buttons_cannot_mutate(self):
        await self.click('게임 역할 수정')
        stale = self.button('롤')
        i = await self.click('수정완료!')
        self.assertTrue(self.view.finished)
        self.assertIsNone(i.edit_original_response.await_args.kwargs['view'])
        await stale.callback(self.interaction())
        self.assertEqual(self.guild.calls, [])

    async def test_owner_check_and_admission_gate(self):
        i = self.interaction(uid=43)
        await self.click('게임 역할 수정', i)
        i.response.send_message.assert_awaited_once()
        self.assertIsNone(self.view.group)
        self.guild.ids.discard(99)
        await self.service.open(self.origin)
        self.assertIn('입장 안내', self.origin.edit_original_response.await_args.kwargs['content'])
        self.assertEqual(self.guild.calls, [])

    async def test_changed_config_deleted_role_and_privilege_escalation_rechecked(self):
        await self.click('게임 역할 수정')
        self.store.config['game'].pop('2')
        await self.click('발로란트')
        self.assertIn('목록', self.view.status)
        self.assertNotIn(2, self.guild.ids)
        self.guild.roles[1].permissions.administrator = True
        await self.click('롤')
        self.assertIn('관리', self.view.status)
        self.assertIn(1, self.guild.ids)
        self.guild.roles.pop(1)
        await self.click('이전 화면')
        await self.click('게임 역할 수정')
        self.assertTrue(self.button('롤').disabled)

    async def test_role_hierarchy_and_protected_admission_roles(self):
        admission = await self.service.admission_config(self.guild.id)
        for rid in (0, 98, 99):
            with self.assertRaises(ValueError):
                self.service.validate_role(self.guild, self.guild.roles[rid], admission)
        self.guild.me.top_role = Role(2)
        with self.assertRaises(ValueError):
            self.service.validate_role(self.guild, self.guild.roles[2], admission)
        self.service.validate_role(self.guild, self.guild.roles[1], admission)

    async def test_pagination_stays_within_discord_limits(self):
        self.store.config['game'] = {str(i): {'label': f'게임 {i}', 'order': i} for i in range(1, 46)}
        await self.click('게임 역할 수정')
        self.assertEqual(len(self.view.children), 25)
        for row in range(5):
            self.assertLessEqual(sum(b.row == row for b in self.view.children), 5)
        await self.click('▶')
        self.assertEqual(self.view.page, 1)
        self.assertEqual(self.view.children[0].label, '게임 21')

    async def test_partial_mbti_failure_reports_actual_state_without_losing_other_roles(self):
        await self.click('MBTI 수정')
        self.guild.fail_remove = True
        with self.assertLogs('role_editor', level='ERROR'):
            await self.click('ENFP')
        self.assertIn('권한', self.view.status)
        self.assertEqual(self.button('ISTJ').style, discord.ButtonStyle.success)
        self.assertEqual(self.button('ENFP').style, discord.ButtonStyle.success)
        self.assertIn(99, self.guild.ids)
        self.guild.fail_remove = False
        await self.click('ISTJ')
        self.assertEqual(self.guild.ids & set(range(50, 66)), {60})

    async def test_fresh_role_fetch_prevents_stale_screen_from_removing_external_add(self):
        await self.click('게임 역할 수정')
        self.guild.ids.add(2)
        await self.click('발로란트')
        self.assertIn(2, self.guild.ids)
        self.assertEqual(self.guild.calls, [])

    async def test_timeout_retains_changes_and_closes_screen(self):
        await self.click('게임 역할 수정')
        await self.click('발로란트')
        await self.view.on_timeout()
        self.assertIn(2, self.guild.ids)
        self.assertIsNone(self.origin.edit_original_response.await_args.kwargs['view'])

    async def test_old_public_panel_cannot_open_after_channel_move(self):
        self.store.config['channel_id'] = 11
        await self.service.open(self.origin)
        self.assertIn('이전 안내', self.origin.edit_original_response.await_args.kwargs['content'])


class ConfigurationTests(EditorFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.message = SimpleNamespace(id=123, edit=AsyncMock())
        self.channel = SimpleNamespace(id=10, guild=self.guild, mention='<#10>',
            permissions_for=lambda me: SimpleNamespace(view_channel=True, send_messages=True, embed_links=True, read_message_history=True),
            fetch_message=AsyncMock(return_value=self.message), send=AsyncMock(return_value=self.message))
        self.guild.channels[10] = self.channel

    async def test_catalog_add_delete_and_rename_no_member_mutation(self):
        i = self.interaction(admin=True)
        await self.service.configure(i, 'game', '추가', self.guild.roles[3], '새 게임')
        self.assertEqual(self.store.config['game']['3']['label'], '새 게임')
        await self.service.configure(self.interaction(admin=True), 'game', '추가', self.guild.roles[3], '변경 이름')
        self.assertEqual(len(self.store.config['game']), 3)
        await self.service.configure(self.interaction(admin=True), 'game', '삭제', self.guild.roles[1], None)
        self.assertNotIn('1', self.store.config['game'])
        self.assertIn(1, self.guild.ids)
        self.assertEqual(self.guild.calls, [])
        self.assertEqual(self.channel.send.await_count, 0)

    async def test_admin_and_channel_restrictions_and_duplicate_group(self):
        await self.service.configure(self.interaction(), 'game', '추가', self.guild.roles[3], None)
        self.store.put.assert_not_awaited()
        await self.service.configure(self.interaction(admin=True, channel_id=11), 'game', '추가', self.guild.roles[3], None)
        self.store.put.assert_not_awaited()
        i = self.interaction(admin=True)
        await self.service.configure(i, 'mbti', '추가', self.guild.roles[1], None)
        self.assertIn('중복', i.edit_original_response.await_args.kwargs['content'])

    async def test_channel_command_reuses_message_and_recreates_deleted_panel(self):
        cog = RoleEditorCommands(self.service)
        await cog.channel.callback(cog, self.interaction(admin=True), self.channel)
        self.message.edit.assert_awaited_once()
        self.channel.send.assert_not_awaited()
        self.channel.fetch_message.side_effect = discord.NotFound(SimpleNamespace(status=404, reason='Not Found'), 'gone')
        await cog.channel.callback(cog, self.interaction(admin=True), self.channel)
        self.channel.send.assert_awaited_once()

    async def test_install_registers_admin_commands_and_persistent_public_entry(self):
        bot = commands.Bot(command_prefix='!', intents=discord.Intents.none())
        try:
            await install(bot, self.admission, self.store)
            names = {c.name for c in bot.tree.get_commands()}
            self.assertEqual(names, {'역할수정채널지정', '역할수정게임', '역할수정mbti'})
            for c in bot.tree.get_commands():
                self.assertTrue(c.guild_only)
                self.assertTrue(c.default_permissions.administrator)
                c.to_dict(bot.tree)
            self.assertTrue(PublicEntry(self.service).is_persistent())
            self.assertTrue(any(v.is_persistent() for v in bot.persistent_views))
            bot._connection.clear()
            self.assertFalse(bot.persistent_views)
            for callback in bot.extra_events['on_ready']:
                await callback()
            self.assertTrue(any(v.is_persistent() for v in bot.persistent_views))
        finally:
            await bot.close()

    async def test_refresh_removes_deleted_role_catalog_entries(self):
        self.guild.roles.pop(2)
        await self.service.publish(self.guild, self.channel, await self.store.get(self.guild.id))
        self.assertNotIn('2', self.store.config['game'])
