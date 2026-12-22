import unittest
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord

from utils import layout_helpers


def _error(status, cls=discord.HTTPException):
    return cls(MagicMock(status=status, reason='x'), 'x')


class UpsertPersistentMessageTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.message = MagicMock(edit=AsyncMock(), delete=AsyncMock())
        self.channel = MagicMock(send=AsyncMock(return_value=MagicMock(id=9)))
        self.channel.get_partial_message.return_value = self.message

    async def _upsert(self, message_id=5):
        return await layout_helpers.upsert_persistent_message(self.channel, message_id, MagicMock())

    async def test_edits_existing(self):
        self.assertEqual(await self._upsert(), 5)
        self.channel.send.assert_not_awaited()

    async def test_temporary_failure_does_not_post_second_message(self):
        for error in (
            _error(503, discord.DiscordServerError), _error(429), aiohttp.ClientConnectionError(), TimeoutError(),
        ):
            self.message.edit.side_effect = error
            with self.assertRaises(type(error)):
                await self._upsert()
        self.channel.send.assert_not_awaited()
        self.message.delete.assert_not_awaited()

    async def test_missing_message_is_posted_again(self):
        self.message.edit.side_effect = _error(404, discord.NotFound)
        self.assertEqual(await self._upsert(), 9)
        self.message.delete.assert_not_awaited()

    async def test_rejected_edit_replaces_message(self):
        self.message.edit.side_effect = _error(400)
        self.assertEqual(await self._upsert(), 9)
        self.message.delete.assert_awaited_once()

    async def test_first_post(self):
        self.assertEqual(await self._upsert(None), 9)
        self.channel.get_partial_message.assert_not_called()


class FallbackResponseTest(unittest.IsolatedAsyncioTestCase):
    async def test_failure_notice_uses_layout_view(self):
        for done in (True, False):
            interaction = MagicMock()
            interaction.response.is_done.return_value = done
            sender = AsyncMock(side_effect=[ValueError('x'), None])
            interaction.response.send_message = interaction.followup.send = sender
            await layout_helpers.send_response(interaction, layout_helpers.info_view('본문'))
            last = sender.await_args
            self.assertEqual(last.args, ())
            self.assertIsInstance(last.kwargs['view'], discord.ui.LayoutView)


if __name__ == '__main__':
    unittest.main()
