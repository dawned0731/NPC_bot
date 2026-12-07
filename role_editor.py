"""Opt-in self-service roles. Public entry persists; private sessions are ephemeral."""
from __future__ import annotations

import asyncio
import logging
import math
from typing import Literal

import discord
from discord import app_commands
from discord.ext import commands
from firebase_admin import db

LOG = logging.getLogger(__name__)
NO_PING = discord.AllowedMentions.none()
GROUPS = {'game': '게임 역할', 'mbti': 'MBTI'}
PRIVILEGED = ('administrator', 'manage_guild', 'manage_roles', 'manage_channels',
              'manage_webhooks', 'manage_messages', 'manage_threads', 'manage_events',
              'kick_members', 'ban_members', 'moderate_members', 'mention_everyone',
              'mute_members', 'deafen_members', 'move_members')


def options(config, group):
    return sorted((config.get(group) or {}).items(), key=lambda item: (item[1].get('order', 0), item[0]))


def held(member):
    return {str(role.id) for role in member.roles}


def selected_text(config, member, group):
    ids = held(member)
    labels = [discord.utils.escape_markdown(item['label']) for rid, item in options(config, group) if rid in ids]
    text = ' · '.join(labels) or '선택한 역할 없음'
    return text[:1000] + ('…' if len(text) > 1000 else '')


def public_embed(config):
    embed = discord.Embed(title='🌿 나의 게임과 MBTI', color=0x86B89A,
        description='함께 즐기는 게임이나 MBTI가 달라졌나요?\n아래 **정보 변경하기!** 버튼으로 자유롭게 수정해주세요.\n\n'
                    '🎮 **게임 역할** — 여러 개를 선택하거나 해제할 수 있어요.\n'
                    '🧩 **MBTI** — 하나를 선택할 수 있고, 다시 누르면 해제돼요.\n\n'
                    '수정 화면은 **본인에게만** 보여요. 역할은 버튼을 누를 때 바로 반영됩니다.')
    embed.add_field(name='선택 가능한 항목', value=f"게임 {len(config.get('game') or {})}개 · MBTI {len(config.get('mbti') or {})}개")
    embed.set_footer(text='초록: 적용 중 · 회색: 미선택 · 빨강: 이번 수정에서 해제')
    return embed


class ConfigStore:
    async def get(self, guild_id):
        return await asyncio.to_thread(lambda: db.reference(f'role_editor/config/{guild_id}').get()) or {}

    async def put(self, guild_id, config):
        await asyncio.to_thread(lambda: db.reference(f'role_editor/config/{guild_id}').set(config))


class RoleEditor:
    def __init__(self, bot, admission, store=None):
        self.bot, self.admission = bot, admission
        self.store = store or ConfigStore()
        self.locks = {}

    def lock(self, guild_id):
        # Catalog changes and role operations cannot race inside this process.
        return self.locks.setdefault(guild_id, asyncio.Lock())

    async def admission_config(self, guild_id):
        return await self.admission.config(guild_id) if self.admission else {}

    async def authorize_member(self, member):
        config = await self.admission_config(member.guild.id)
        if config.get('enabled') and not member.guild_permissions.administrator:
            member_role = str(config.get('member_role_id') or 0)
            if member_role not in held(member):
                raise ValueError('입장 안내를 모두 마친 뒤 역할을 수정할 수 있어요.')
        return config

    def validate_role(self, guild, role, admission):
        if not role or role.is_default() or role.managed:
            raise ValueError('삭제된 역할, @everyone, 봇·연동 역할은 사용할 수 없습니다.')
        me = guild.me
        if not me or not me.guild_permissions.manage_roles:
            raise ValueError('봇에 역할 관리 권한이 필요합니다.')
        if role >= me.top_role:
            raise ValueError(f"'{role.name}' 역할을 봇의 가장 높은 역할보다 아래로 배치해주세요.")
        if any(getattr(role.permissions, flag, False) for flag in PRIVILEGED):
            raise ValueError('관리·운영 권한이 있는 역할은 자율 수정 목록에 등록할 수 없습니다.')
        protected = {str(admission.get('member_role_id') or 0)}
        for group, entries in (admission.get('questions') or {}).items():
            if group != 'interests':
                protected.update(str(item.get('role_id') or 0) for item in (entries or {}).values())
        if str(role.id) in protected:
            raise ValueError('입장 기본 역할·성별·나이·계절 역할은 이 화면에서 변경할 수 없습니다.')

    async def set_role(self, member, config, group, role_id, enabled, admission):
        catalog = config.get(group) or {}
        if role_id not in catalog:
            raise ValueError('관리자가 수정 목록을 변경했습니다. 현재 목록에서 다시 선택해주세요.')
        role = member.guild.get_role(int(role_id))
        self.validate_role(member.guild, role, admission)
        current = held(member)
        others = []
        if group == 'mbti' and enabled:
            for rid in catalog:
                if rid != role_id and rid in current:
                    other = member.guild.get_role(int(rid))
                    self.validate_role(member.guild, other, admission)
                    others.append(other)
        # Use Discord's individual role endpoints. Never replace all member roles.
        if enabled and role_id not in current:
            await member.add_roles(role, reason='회원 본인의 정보 변경', atomic=True)
        if not enabled and role_id in current:
            await member.remove_roles(role, reason='회원 본인의 정보 변경', atomic=True)
        if others:
            await member.remove_roles(*others, reason='회원 본인의 MBTI 변경', atomic=True)

    async def open(self, interaction):
        # Component defer defaults to editing the PUBLIC source message.
        # thinking=True creates a separate ephemeral response for this member.
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            async with self.lock(interaction.guild_id):
                config = await self.store.get(interaction.guild_id)
                if (interaction.channel_id != config.get('channel_id')
                        or interaction.message.id != config.get('message_id')):
                    raise ValueError('이전 안내입니다. 현재 지정된 역할 수정 채널의 버튼을 이용해주세요.')
                member = await interaction.guild.fetch_member(interaction.user.id)
                await self.authorize_member(member)
                view = PrivateEditor(self, interaction, config, member)
                await interaction.edit_original_response(embed=view.embed(), view=view, allowed_mentions=NO_PING)
        except Exception as error:
            await interaction.edit_original_response(content=error_text(error), embed=None, view=None, allowed_mentions=NO_PING)

    async def publish(self, guild, channel, config):
        if channel.guild.id != guild.id:
            raise ValueError('현재 서버의 채널을 선택해주세요.')
        permissions = channel.permissions_for(guild.me)
        if not all(getattr(permissions, p) for p in ('view_channel', 'send_messages', 'embed_links', 'read_message_history')):
            raise ValueError('지정 채널에서 봇의 채널 보기·메시지 보내기·링크 첨부·메시지 기록 보기 권한을 확인해주세요.')
        # Removed server roles cannot be selected in Discord's role picker.
        # Refreshing the panel cleans those stale catalog entries as well.
        for group in GROUPS:
            config[group] = {rid: item for rid, item in (config.get(group) or {}).items()
                             if guild.get_role(int(rid)) is not None}
        previous = await self.store.get(guild.id)
        message = None
        if previous.get('channel_id') == channel.id and previous.get('message_id'):
            try:
                message = await channel.fetch_message(previous['message_id'])
            except discord.NotFound:
                pass
        if message:
            await message.edit(embed=public_embed(config), view=PublicEntry(self), allowed_mentions=NO_PING)
        else:
            message = await channel.send(embed=public_embed(config), view=PublicEntry(self), allowed_mentions=NO_PING)
        config.update(channel_id=channel.id, message_id=message.id)
        await self.store.put(guild.id, config)
        if previous.get('channel_id') and previous['channel_id'] != channel.id:
            old_channel = guild.get_channel(previous['channel_id'])
            if old_channel and previous.get('message_id'):
                try:
                    old = await old_channel.fetch_message(previous['message_id'])
                    await old.edit(view=None)
                except discord.HTTPException:
                    LOG.warning('Could not disable old role editor panel guild=%s', guild.id)

    async def configure(self, interaction, group, action, role, label):
        if not is_admin(interaction):
            return await interaction.response.send_message('서버 관리자만 설정할 수 있습니다.', ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        try:
            async with self.lock(interaction.guild_id):
                config = await self.store.get(interaction.guild_id)
                if interaction.channel_id != config.get('channel_id'):
                    raise ValueError('먼저 /역할수정채널지정으로 채널을 지정한 뒤, 해당 채널에서 실행해주세요.')
                rid = str(role.id)
                catalog = config.setdefault(group, {})
                if action == '추가':
                    self.validate_role(interaction.guild, role, await self.admission_config(interaction.guild_id))
                    other_group = 'mbti' if group == 'game' else 'game'
                    if rid in (config.get(other_group) or {}):
                        raise ValueError('같은 역할을 게임과 MBTI에 중복 등록할 수 없습니다.')
                    if rid not in catalog and len(catalog) >= 100:
                        raise ValueError('분류별로 최대 100개 역할을 등록할 수 있습니다.')
                    title = (label if label is not None else role.name).strip()
                    if not title or len(title) > 80:
                        raise ValueError('표시 이름은 1~80자로 입력해주세요.')
                    order = catalog.get(rid, {}).get('order', max((v.get('order', 0) for v in catalog.values()), default=0) + 1)
                    catalog[rid] = {'label': title, 'order': order}
                    result = f'{GROUPS[group]} 목록에 **{discord.utils.escape_markdown(title)}**을 등록했습니다.'
                else:
                    if rid not in catalog:
                        raise ValueError('이 분류에 등록되지 않은 역할입니다.')
                    del catalog[rid]
                    result = '수정 목록에서 삭제했습니다. 기존 회원에게 부여된 역할은 유지됩니다.'
                await self.publish(interaction.guild, interaction.channel, config)
            await interaction.edit_original_response(content=result, allowed_mentions=NO_PING)
        except Exception as error:
            await interaction.edit_original_response(content=error_text(error), allowed_mentions=NO_PING)


def is_admin(interaction):
    return interaction.guild is not None and interaction.user.guild_permissions.administrator


def error_text(error):
    if isinstance(error, ValueError):
        return str(error)
    LOG.error('Role editor operation failed', exc_info=(type(error), error, error.__traceback__))
    if isinstance(error, discord.Forbidden):
        return '역할을 변경할 권한이 부족합니다. 관리자에게 봇 권한과 역할 순서를 확인해달라고 알려주세요.'
    return '처리 결과를 확인하지 못했습니다. 정보 변경하기를 다시 열어 현재 역할을 확인해주세요.'


class PublicEntry(discord.ui.View):
    def __init__(self, service):
        super().__init__(timeout=None)
        self.service = service

    @discord.ui.button(label='정보 변경하기!', style=discord.ButtonStyle.primary, custom_id='npc:role-editor:open:v1')
    async def open_button(self, interaction: discord.Interaction, button):
        if interaction.guild is None:
            return await interaction.response.send_message('서버의 역할 수정 채널에서 이용해주세요.', ephemeral=True)
        await self.service.open(interaction)


class PrivateEditor(discord.ui.View):
    def __init__(self, service, origin, config, member):
        super().__init__(timeout=600)
        self.service, self.origin, self.config, self.member = service, origin, config, member
        self.owner = member.id
        self.group = None
        self.page = 0
        self.removed = set()
        self.revision = 0
        self.finished = False
        self.status = ''
        self.rebuild()

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner or interaction.guild_id != self.origin.guild_id:
            await interaction.response.send_message('본인의 수정 화면에서 이용해주세요.', ephemeral=True)
            return False
        return True

    def embed(self):
        embed = discord.Embed(title='✅ 정보 수정을 마쳤어요!' if self.finished else '🌿 내 정보 변경하기', color=0x86B89A,
            description=('현재 적용된 역할이에요. 다시 바꾸려면 채널의 **정보 변경하기!** 버튼을 눌러주세요.' if self.finished
                         else '수정할 항목을 골라주세요. 버튼을 누를 때 바로 반영돼요.'))
        embed.add_field(name='🎮 현재 게임 역할', value=selected_text(self.config, self.member, 'game'), inline=False)
        embed.add_field(name='🧩 현재 MBTI', value=selected_text(self.config, self.member, 'mbti'), inline=False)
        if self.group and not self.finished:
            embed.add_field(name=GROUPS[self.group] + ' 수정', value='초록: 적용 중 · 회색: 미선택 · 빨강: 이번 수정에서 해제\n'
                            + ('게임은 여러 개 선택할 수 있어요.' if self.group == 'game' else '새 MBTI를 고르면 기존 MBTI가 해제돼요.'), inline=False)
            if not self.config.get(self.group):
                embed.add_field(name='아직 등록된 항목이 없어요', value='관리자에게 역할 목록 등록을 요청해주세요.', inline=False)
        if self.status:
            embed.add_field(name='처리 결과', value=self.status[:1000], inline=False)
        embed.set_footer(text='본인에게만 보이는 화면 · 변경사항 반영 완료' if self.finished
                         else '본인에게만 보이는 화면 · 변경사항은 즉시 반영 · 10분 동안 조작이 없으면 종료')
        return embed

    def button(self, label, action, *, style=discord.ButtonStyle.secondary, row=0, disabled=False, role_id=None, enabled=None):
        revision = self.revision
        button = discord.ui.Button(label=label, style=style, row=row, disabled=disabled)
        async def clicked(interaction):
            await self.handle(interaction, action, revision, role_id=role_id, enabled=enabled)
        button.callback = clicked
        self.add_item(button)

    def rebuild(self):
        self.clear_items()
        if self.finished:
            return
        if self.group is None:
            self.button('게임 역할 수정', 'game', style=discord.ButtonStyle.primary)
            self.button('MBTI 수정', 'mbti', style=discord.ButtonStyle.primary)
            self.button('수정완료!', 'done', style=discord.ButtonStyle.success, row=1)
            return
        # Discord supports at most five buttons per row. MBTI uses 4 x 4.
        width = 4 if self.group == 'mbti' else 5
        page_size = width * 4
        entries = options(self.config, self.group)
        pages = max(1, math.ceil(len(entries) / page_size))
        self.page = min(max(0, self.page), pages - 1)
        current = held(self.member)
        for n, (rid, item) in enumerate(entries[self.page * page_size:(self.page + 1) * page_size]):
            selected = rid in current
            style = discord.ButtonStyle.success if selected else (discord.ButtonStyle.danger if rid in self.removed else discord.ButtonStyle.secondary)
            exists = self.member.guild.get_role(int(rid)) is not None
            self.button(item['label'], 'role', style=style, row=n // width, disabled=not exists, role_id=rid, enabled=not selected)
        self.button('이전 화면', 'home', row=4)
        if pages > 1:
            self.button('◀', 'prev', row=4, disabled=self.page == 0)
            self.button(f'{self.page + 1} / {pages}', 'page', row=4, disabled=True)
            self.button('▶', 'next', row=4, disabled=self.page + 1 == pages)
        self.button('수정완료!', 'done', style=discord.ButtonStyle.primary, row=4)

    async def handle(self, interaction, action, revision, *, role_id=None, enabled=None):
        if not await self.interaction_check(interaction):
            return
        await interaction.response.defer()
        async with self.service.lock(interaction.guild_id):
            if self.finished:
                return
            try:
                self.config = await self.service.store.get(interaction.guild_id)
                if self.config.get('channel_id') != interaction.channel_id:
                    raise ValueError('역할 수정 채널이 변경되었습니다. 새 채널에서 다시 열어주세요.')
                self.member = await interaction.guild.fetch_member(self.owner)
                admission = await self.service.authorize_member(self.member)
                self.status = ''
                if revision == self.revision:
                    if action == 'role':
                        before = held(self.member)
                        try:
                            await self.service.set_role(self.member, self.config, self.group, role_id, enabled, admission)
                        finally:
                            # Includes partial Discord failures; never claim an unconfirmed role change.
                            self.member = await interaction.guild.fetch_member(self.owner)
                            self.removed.update(before - held(self.member))
                    elif action in GROUPS:
                        self.group, self.page = action, 0
                    elif action == 'home':
                        self.group, self.page = None, 0
                    elif action == 'prev':
                        self.page -= 1
                    elif action == 'next':
                        self.page += 1
                    elif action == 'done':
                        self.finished = True
                        self.stop()
                    self.revision += 1
            except Exception as error:
                self.status = error_text(error)
            self.rebuild()
            await interaction.edit_original_response(embed=self.embed(), view=None if self.finished else self, allowed_mentions=NO_PING)

    async def on_timeout(self):
        self.finished = True
        try:
            await self.origin.edit_original_response(content='수정 시간이 종료됐어요. 이미 변경한 역할은 유지됩니다. 다시 변경하려면 채널의 버튼을 눌러주세요.', embed=None, view=None)
        except discord.HTTPException:
            pass


class RoleEditorCommands(commands.Cog):
    def __init__(self, service):
        self.service = service

    @app_commands.command(name='역할수정채널지정', description='회원이 게임 역할과 MBTI를 수정할 채널에 안내를 게시합니다')
    @app_commands.describe(채널='정보 변경하기 버튼을 게시할 채널')
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.checks.has_permissions(administrator=True)
    async def channel(self, interaction: discord.Interaction, 채널: discord.TextChannel):
        if not is_admin(interaction):
            return await interaction.response.send_message('서버 관리자만 설정할 수 있습니다.', ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        try:
            async with self.service.lock(interaction.guild_id):
                config = await self.service.store.get(interaction.guild_id)
                await self.service.publish(interaction.guild, 채널, config)
            await interaction.edit_original_response(content=f'{채널.mention}에 역할 수정 안내를 게시했습니다.\n해당 채널에서 /역할수정게임, /역할수정mbti로 기존 역할을 등록해주세요.', allowed_mentions=NO_PING)
        except Exception as error:
            await interaction.edit_original_response(content=error_text(error), allowed_mentions=NO_PING)

    @app_commands.command(name='역할수정게임', description='지정 채널에서 수정 가능한 게임 역할을 추가하거나 삭제합니다')
    @app_commands.describe(작업='수정 목록에 추가 또는 삭제', 역할='서버에 이미 존재하는 게임 역할', 표시이름='버튼에 표시할 짧은 이름 (생략하면 역할 이름)')
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.checks.has_permissions(administrator=True)
    async def game(self, interaction: discord.Interaction, 작업: Literal['추가', '삭제'], 역할: discord.Role, 표시이름: str | None = None):
        await self.service.configure(interaction, 'game', 작업, 역할, 표시이름)

    @app_commands.command(name='역할수정mbti', description='지정 채널에서 수정 가능한 MBTI 역할을 추가하거나 삭제합니다')
    @app_commands.describe(작업='수정 목록에 추가 또는 삭제', 역할='서버에 이미 존재하는 MBTI 역할', 표시이름='버튼에 표시할 MBTI 이름 (생략하면 역할 이름)')
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.checks.has_permissions(administrator=True)
    async def mbti(self, interaction: discord.Interaction, 작업: Literal['추가', '삭제'], 역할: discord.Role, 표시이름: str | None = None):
        await self.service.configure(interaction, 'mbti', 작업, 역할, 표시이름)


async def install(bot, admission, store=None):
    service = RoleEditor(bot, admission, store)
    bot.add_view(PublicEntry(service))
    async def restore_entry():
        # Client.clear() during login recovery clears discord.py's view registry.
        bot.add_view(PublicEntry(service))
    bot.add_listener(restore_entry, 'on_ready')
    await bot.add_cog(RoleEditorCommands(service))
    return service
