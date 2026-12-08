"""Приглашения в канал, привязанные к конкретному покупателю."""
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

from aiogram.enums import ChatMemberStatus, ChatType


class ChannelAccess:
    def __init__(self, store, bot):
        self.store = store
        self.bot = bot

    def init_schema(self):
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS course_invites (
                link TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
                course_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
                expires_at INTEGER NOT NULL
            )""")

    async def validate_channel(self, channel_id):
        chat = await self.bot.get_chat(channel_id)
        if chat.type != ChatType.CHANNEL:
            raise ValueError("Укажите канал, а не группу или личный чат.")
        me = await self.bot.get_me()
        member = await self.bot.get_chat_member(chat.id, me.id)
        if member.status != ChatMemberStatus.CREATOR and not (
            member.status == ChatMemberStatus.ADMINISTRATOR and member.can_invite_users
        ):
            raise ValueError("Добавьте бота администратором канала с правом приглашать пользователей.")
        return chat

    async def invitation(self, user_id, course_id):
        if not self.store.owns(user_id, course_id):
            raise ValueError("Этот курс ещё не оплачен.")
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            row = conn.execute("SELECT channel_id FROM courses WHERE id=?", (course_id,)).fetchone()
        if not row or not row[0]:
            raise ValueError("Канал курса ещё не настроен. Обратитесь в поддержку.")
        channel_id = row[0]
        expires = datetime.now(timezone.utc) + timedelta(days=1)
        invite = await self.bot.create_chat_invite_link(
            chat_id=channel_id, name=f"course:{course_id}:user:{user_id}"[:32],
            expire_date=expires, creates_join_request=True,
        )
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute(
                "INSERT INTO course_invites(link,user_id,course_id,channel_id,expires_at) VALUES (?,?,?,?,?)",
                (invite.invite_link, user_id, course_id, channel_id, int(expires.timestamp())),
            )
        return invite.invite_link

    def eligible(self, link, user_id, channel_id):
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            row = conn.execute("""SELECT i.course_id FROM course_invites i
                JOIN courses c ON c.id=i.course_id AND c.channel_id=i.channel_id
                WHERE i.link=? AND i.user_id=? AND i.channel_id=? AND i.expires_at>?""",
                (link, user_id, channel_id, int(datetime.now(timezone.utc).timestamp())),
            ).fetchone()
        return bool(row and self.store.owns(user_id, row[0]))

    def managed_link(self, link):
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            return conn.execute("SELECT 1 FROM course_invites WHERE link=?", (link,)).fetchone() is not None
