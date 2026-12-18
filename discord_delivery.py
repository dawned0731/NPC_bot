"""Bounded Discord delivery for the two public attendance commands."""
import asyncio
import logging
import time
from collections import deque

import discord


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
            async with asyncio.timeout(120):
                while self.paused():
                    await asyncio.sleep(max(0, self.rest_until - time.monotonic()))
                async with self.delayed_send:
                    if self.pending.get(key) is not asyncio.current_task() or self.paused():
                        return
                    if acknowledged:
                        await interaction.edit_original_response(**payload)
                    else:
                        member = interaction.guild.get_member(interaction.user.id)
                        channel = interaction.channel
                        if not member or not channel or not channel.permissions_for(member).view_channel:
                            return
                        await channel.send(**payload, allowed_mentions=discord.AllowedMentions.none())
                    logging.info("[attendance] delayed result sent command=%s", key[-1])
        except TimeoutError:
            logging.warning("[attendance] delayed delivery timed out command=%s", key[-1])
        except discord.HTTPException as error:
            if not self.limited(error):
                logging.warning("[attendance] delayed delivery failed status=%s", error.status)
        except Exception:
            logging.exception("[attendance] delayed delivery failed command=%s", key[-1])
        finally:
            if self.pending.get(key) is asyncio.current_task():
                self.pending.pop(key, None)
