import asyncio
from types import SimpleNamespace

import pytest


@pytest.fixture(autouse=True)
def target(monkeypatch):
    monkeypatch.setenv('HUGINN_WELCOME_CHAT_ID', '-1001')


USER = {'id': 72, 'is_bot': False, 'first_name': 'Member'}
BOT = {'id': 73, 'is_bot': True, 'first_name': 'Bot'}


def change(old, new, user=USER):
    return {'chat': {'id': -1001, 'type': 'supergroup'}, 'date': 100, 'from': USER,
            'old_chat_member': {'user': user, 'status': old}, 'new_chat_member': {'user': user, 'status': new}}


def test_only_target_group_and_real_joins(chat, monkeypatch):
    async def run():
        clock = SimpleNamespace(monotonic=lambda: 100)
        monkeypatch.setattr('huginn.app.time', clock)
        async with chat.app:
            chat.bot.groups.enable_chat(-1002, 'Other')
            await chat.send(None, -1002, new_chat_members=[USER])
            await chat.dispatch(chat_member=change('left', 'member'))
            chat.bot.groups.enable_chat(-1001, 'ArkClash')
            await chat.send(None, -1001, new_chat_members=[BOT])
            await chat.dispatch(chat_member=change('left', 'member', BOT))
            await chat.dispatch(chat_member=change('member', 'left'))
            await chat.dispatch(chat_member=change('member', 'member'))
            assert not chat.sent
            await chat.dispatch(chat_member=change('left', 'member'))
            await chat.send(None, -1001, new_chat_members=[USER])
            await chat.send(None, -1001, new_chat_members=[{**USER, 'id': 92}])
            assert len(chat.sent) == 1
            welcome = chat.sent[0]
            assert welcome['chat_id'] == -1001 and welcome['disable_notification']
            assert 'ArkClash 用户群！\n\n' in welcome['text'] and '订阅链接' in welcome['text']
            assert all(cmd in welcome['text'] for cmd in ('/download', '/diagnose', '/issue'))
            buttons = welcome['reply_markup']['inline_keyboard'][0]
            assert [b['url'] for b in buttons] == [f'https://github.com/{chat.bot.cfg.github_repo}/{p}' for p in ('releases', 'issues')]
            clock.monotonic = lambda: 131
            await chat.send(None, -1001, new_chat_members=[BOT, USER, {**USER, 'id': 95}])
            assert len(chat.sent) == 2
            chat.create.assert_not_awaited()
    asyncio.run(run())
