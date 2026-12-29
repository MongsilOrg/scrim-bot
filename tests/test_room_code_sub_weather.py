import unittest
from datetime import datetime
from types import SimpleNamespace

from commands import room_code
from tests.test_room_code_logic import _FakeChannel
from utils.helpers import KST


def _notice(weather_line):
    children = [SimpleNamespace(content="## 1라운드"), SimpleNamespace(content=weather_line)]
    return SimpleNamespace(components=[SimpleNamespace(children=children)], embeds=[])


class SubWeatherFromChannelTest(unittest.IsolatedAsyncioTestCase):
    def test_chosen_sub_weather(self):
        self.assertEqual(room_code._chosen_sub_weather(_notice("날씨: `비`, `강풍`\n시작: `20:00`")), "강풍")
        self.assertIsNone(room_code._chosen_sub_weather(_notice("날씨: `비`, 서브 날씨는 아래 버튼으로 선택해주세요.")))
        self.assertEqual(room_code._chosen_sub_weather(_notice("🌤️ `비` / `자색 안개`")), "자색 안개")

    def test_new_notice_is_read_back(self):
        view = room_code.RoomCodeView(2, '123456', '`비`, `강풍`', '20:45', '<@&1>', 'A')
        children = view.children[0].children
        self.assertRegex(children[0].content, r"^## 2라운드\n### <t:\d+:t> 시작\n<@&1>$")
        start = int(children[0].content.split(':')[1])
        self.assertEqual(datetime.fromtimestamp(start, KST).strftime('%H:%M'), '20:45')
        notice = SimpleNamespace(components=[SimpleNamespace(children=children)])
        self.assertTrue(room_code._is_scrim_notice_message(notice))
        self.assertEqual(room_code._chosen_sub_weather(notice), '강풍')

    async def test_deleted_notice_frees_weather(self):
        notices = [_notice("날씨: `모래바람`, `무풍`"), _notice("날씨: `비`, `벼락`")]
        self.assertEqual(room_code.used_sub_weathers(notices), ["무풍", "벼락"])
        # 두 번째 공지를 지우고 다시 올리는 경우
        self.assertEqual(room_code.used_sub_weathers(notices[:1]), ["무풍"])
        self.assertEqual(await room_code.get_round_number(_FakeChannel(notices[:1])), 2)


if __name__ == "__main__":
    unittest.main()
