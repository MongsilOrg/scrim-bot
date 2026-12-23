import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp

from models.team_data import TeamData
from services import discord_service
from services.discord_service import DiscordService


class FakeRole(SimpleNamespace):
    def __hash__(self):
        return hash(self.name)

    def is_default(self):
        return self.name == '@everyone'


EVERYONE, OTHER, A, B = (FakeRole(name=n) for n in ('@everyone', '기타', 'A조', 'B조'))


def member(name, roles):
    m = SimpleNamespace(display_name=name, roles=list(roles))
    m.edit = AsyncMock()
    m.add_roles = AsyncMock()
    m.remove_roles = AsyncMock()
    return m


class RoleUpdatesTest(unittest.IsolatedAsyncioTestCase):
    async def test_split_between_edit_and_role_calls(self):
        service = DiscordService(processor=SimpleNamespace(), team_data_manager=SimpleNamespace())
        moved = member('이동', [EVERYONE, OTHER, A])
        singles = [member(f'추가{i}', [EVERYONE]) for i in range(4)]
        updates = [(m, set(), {A}) for m in singles] + [(moved, {A}, {B})]

        await service._apply_role_updates(updates)

        moved.edit.assert_awaited_once_with(roles=[OTHER, B])
        moved.add_roles.assert_not_awaited()
        moved.remove_roles.assert_not_awaited()
        edited = sum(m.edit.await_count for m in singles)
        added = sum(m.add_roles.await_count for m in singles)
        self.assertEqual((edited, added), (1, 3))

    async def test_remove_only_member(self):
        service = DiscordService(processor=SimpleNamespace(), team_data_manager=SimpleNamespace())
        left = member('제외', [EVERYONE, B])

        await service._apply_role_updates([(left, {B}, set())])

        left.remove_roles.assert_awaited_once_with(B)
        left.edit.assert_not_awaited()


class FailedRoleAlertTest(unittest.IsolatedAsyncioTestCase):
    async def _assign(self, members, participants):
        service = DiscordService(processor=SimpleNamespace(client='client'), team_data_manager=SimpleNamespace())
        guild = SimpleNamespace(roles=[A, B], members=members, get_member={m.id: m for m in members}.get)
        groups = [[('팀', TeamData(name='팀', players=participants), 0)]]
        send = AsyncMock(return_value=True)
        with patch.object(discord_service.settings, 'GROUP_CHANNEL_IDS', {'A': 1, 'B': 2}), \
                patch.object(discord_service.asyncio, 'sleep', AsyncMock()), \
                patch.object(discord_service.alerts, 'send', send):
            await service.handle_discord_roles(guild, groups)
        return send

    def _named(self, name, user_id, roles):
        m = member(name, roles)
        m.id, m.name, m.nick, m.global_name, m.bot = user_id, name, None, None, False
        return m

    async def test_failed_member_is_listed(self):
        moved, joined = self._named('이동', 1, [EVERYONE, B]), self._named('추가', 2, [EVERYONE])
        moved.edit.side_effect = aiohttp.ClientConnectionError()

        send = await self._assign([moved, joined], ['이동', '추가'])

        joined.add_roles.assert_awaited_once_with(A)
        text = send.await_args.args[1].children[0].children[0].content
        self.assertIn('<@1> A조 추가, B조 제거', text)
        self.assertNotIn('<@2>', text)

    async def test_long_list_is_shortened(self):
        members = [self._named(f'선수{i}', i, [EVERYONE]) for i in range(60)]
        for m in members:
            m.edit.side_effect = m.add_roles.side_effect = TimeoutError()

        send = await self._assign(members, [m.name for m in members])

        text = send.await_args.args[1].children[0].children[0].content
        self.assertIn('외 40명', text)

    async def test_success_sends_nothing(self):
        send = await self._assign([self._named('추가', 2, [EVERYONE])], ['추가'])
        send.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
