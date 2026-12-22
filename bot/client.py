import discord
from discord.ext import commands


class ScrimBot(commands.Bot):

    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.guilds = True
        intents.members = True

        super().__init__(
            command_prefix='!',
            intents=intents,
            help_command=None,
            # 팀명과 닉네임에 적은 멘션이 알림을 보내지 않게 하고, 알릴 곳에서만 켬
            allowed_mentions=discord.AllowedMentions.none(),
        )
