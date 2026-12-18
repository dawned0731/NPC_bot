"""Bounded Discord delivery for the two public attendance commands."""
import asyncio
import logging
import math
import time
from collections import deque
from datetime import datetime, timedelta, timezone

import discord

KST = timezone(timedelta(hours=9))


class DiscordDelivery:
    def __init__(self, retry_after):
        self.retry_after = retry_after
        self.rest_until = self.callback_until = 0.0
        self.pending = {}
        self.delayed_send = asyncio.Lock()
        self.notices = deque(maxlen=200)
        self.sender = None

    async def notify(self, channel, *args, **kwargs):
        """Deliver background notices without interrupting XP and title grants."""
        if not self.paused() and not self.notices:
            try:
                await channel.send(*args, **kwargs)
                return
            except discord.HTTPException as error:
                if not self.limited(error):
                    logging.warning("[discord] background notice failed status=%s", error.status)
                    return
        self.notices.append((time.monotonic(), channel, args, kwargs))
        if self.sender is None or self.sender.done():
            self.sender = asyncio.create_task(self._flush())

    async def _flush(self):
        while self.notices:
            if self.paused():
                await asyncio.sleep(max(0, self.rest_until - time.monotonic()))
                continue
            created, channel, args, kwargs = self.notices.popleft()
            if time.monotonic() - created > 300:
                continue
            try:
                await channel.send(*args, **kwargs)
            except Exception as error:
                if not self.limited(error):
                    logging.exception("[discord] background notice failed")
            await asyncio.sleep(1)

    def limited(self, error, *, callback=False):
        if not isinstance(error, discord.HTTPException) or error.status != 429:
            return False
        delay = self.retry_after(error)
        # Cloudflare may return only a message, without a numeric retry time.
        until = time.monotonic() + (60 if delay is None else delay + 0.25)
        self.rest_until = max(self.rest_until, until)
        if callback:
            self.callback_until = max(self.callback_until, until)
        logging.warning("[discord] HTTP 429 callback=%s retry_after=%s", callback, delay)
        return True

    def paused(self):
        return time.monotonic() < self.rest_until

    def remaining(self):
        return max(0, math.ceil(self.rest_until - time.monotonic()))

    async def acknowledge(self, interaction):
        # Interaction callbacks have a separate budget from ordinary bot REST.
        if time.monotonic() < self.callback_until:
            return False
        try:
            await interaction.response.defer()
            return True
        except discord.HTTPException as error:
            if not self.limited(error, callback=True):
                raise
            return False

    async def result(self, interaction, acknowledged, **payload):
        """Only public results. Never replay the command or retry uncertain sends."""
        key = (interaction.guild.id, interaction.user.id, interaction.command.name)
        if acknowledged:
            try:
                await interaction.followup.send(**payload)
                logging.info("[attendance] immediate result sent command=%s", key[-1])
                previous = self.pending.pop(key, None)
                if previous is not None:
                    previous.cancel()
                return
            except discord.HTTPException as error:
                if not self.limited(error):
                    raise

        # A rejected initial callback cannot use its webhook after the deadline.
        # Coalesce repeated failed invocations, keeping only the latest result.
        task = asyncio.create_task(self._delayed(key, interaction, acknowledged, payload))
        previous = self.pending.get(key)
        self.pending[key] = task
        if previous is not None:
            previous.cancel()

    async def _delayed(self, key, interaction, acknowledged, payload):
        try:
            # The server's Retry-After can exceed both the old 120s wait
            # and Discord's 15-minute interaction token lifetime. Only put
            # the timeout on a send, never on the required cooldown.
            for _ in range(3):
                async with self.delayed_send:
                    if self.pending.get(key) is not asyncio.current_task():
                        return
                    while self.paused():
                        await asyncio.sleep(max(0, self.rest_until - time.monotonic()))
                    try:
                        async with asyncio.timeout(30):
                            sent = await self._send_once(interaction, acknowledged, payload)
                    except discord.HTTPException as error:
                        if self.limited(error):
                            continue
                        raise
                    if not sent:
                        logging.warning("[attendance] channel access lost command=%s", key[-1])
                        return
                    logging.info("[attendance] delayed result sent command=%s", key[-1])
                    return
            logging.warning("[attendance] repeated 429 delivery stopped command=%s", key[-1])
        except TimeoutError:
            logging.warning("[attendance] delayed delivery timed out command=%s", key[-1])
        except discord.HTTPException as error:
            logging.warning("[attendance] delayed delivery failed status=%s", error.status)
        except Exception:
            logging.exception("[attendance] delayed delivery failed command=%s", key[-1])
        finally:
            if self.pending.get(key) is asyncio.current_task():
                self.pending.pop(key, None)

    async def _send_once(self, interaction, acknowledged, payload):
        # A result snapshot can be from an earlier day. Never re-run XP logic.
        message = dict(payload)
        now = datetime.now(KST)
        requested = interaction.created_at.astimezone(KST)
        if now - requested >= timedelta(minutes=2):
            message["content"] = f"Discord 응답이 지연됐어요. {requested:%m월 %d일 %H시 %M분} 요청 당시의 결과입니다."
        if requested.date() != now.date():
            message.pop("view", None)
            embed = message["embed"].copy()
            if interaction.command.name == "출석":
                embed.title = f"{requested:%m월 %d일} 출석 기록"
                embed.description = "해당 날짜의 출석이 기록됐어요."
                embed.set_footer(text="현재 기록은 /출석으로 확인해주세요.")
                if len(embed.fields) > 3:
                    embed.remove_field(3)
                message["embed"] = embed
        if acknowledged and not interaction.is_expired():
            try:
                await interaction.edit_original_response(**message)
                return True
            except discord.NotFound as error:
                if error.code != 10015:  # Unknown Webhook. Never recreate a deleted message.
                    raise
        member = interaction.guild.get_member(interaction.user.id)
        channel = interaction.guild.get_channel_or_thread(interaction.channel_id)
        if not member or not channel or not channel.permissions_for(member).view_channel:
            return False
        await channel.send(**message, allowed_mentions=discord.AllowedMentions.none())
        return True
