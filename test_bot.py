import ast
import unittest
from itertools import permutations
from pathlib import Path
from string import Formatter

from database import DB, name_key, password_hash, password_ok
from unittest.mock import AsyncMock, MagicMock, patch
from contextlib import asynccontextmanager
from lottery import draw_cycle
from texts import T, t


class Tests(unittest.TestCase):
    def test_cycles(self):
        for n in (3, 4, 5, 10, 100):
            for _ in range(100):
                pairs = draw_cycle(range(n))
                self.assertEqual(set(pairs), set(range(n)))
                self.assertEqual(set(pairs.values()), set(range(n)))
                seen, node = set(), 0
                for _ in range(n):
                    self.assertNotIn(node, seen)
                    seen.add(node)
                    node = pairs[node]
                self.assertEqual(node, 0)
                self.assertEqual(len(seen), n)

    def test_invalid_cycle(self):
        for ids in ([], [1,2], [1,2,2]):
            with self.assertRaises(ValueError):
                draw_cycle(ids)

    def test_possible_cycles(self):
        # For four members all six possible single cycles are observed.
        expected = set()
        for rest in permutations((1,2,3)):
            order = (0,) + rest
            expected.add(tuple(sorted(zip(order, order[1:] + order[:1]))))
        observed = {tuple(sorted(draw_cycle(range(4)).items())) for _ in range(500)}
        self.assertEqual(observed, expected)

    def test_password(self):
        a, b = password_hash('snow2027'), password_hash('snow2027')
        self.assertNotEqual(a,b)
        self.assertTrue(password_ok('snow2027',a))
        self.assertFalse(password_ok('other',a))
        self.assertNotIn('snow2027',a)

    def test_normalization(self):
        self.assertEqual(name_key('  Новый ГОД  '),name_key('новый год'))
        self.assertEqual(name_key('Ｓａｎｔａ'),name_key('Santa'))

    def test_translations(self):
        for key,(ru,en) in T.items():
            fields = lambda x: {f for _,f,_,_ in Formatter().parse(x) if f is not None}
            self.assertEqual(fields(ru),fields(en),key)
            for lang in ('ru','en'):
                self.assertTrue(t(lang,key,**{f:'test' for f in fields(ru)}))

    def test_static_text_keys(self):
        tree = ast.parse(Path(__file__).with_name('main.py').read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if isinstance(node,ast.Call) and isinstance(node.func,ast.Name):
                pos={'t':1,'b':1,'notice':2}.get(node.func.id)
                if pos is not None and len(node.args)>pos:
                    arg=node.args[pos]
                    if isinstance(arg,ast.Constant) and isinstance(arg.value,str):
                        self.assertIn(arg.value,T)

    def test_invite(self):
        for lang in ('ru','en'):
            text = t(lang,'invite',name='Test',password='snow2027',link='https://t.me/Secrt_Santa_robot')
            self.assertIn('<code>Test</code>',text)
            self.assertIn('<code>snow2027</code>',text)
            self.assertIn('https://t.me/Secrt_Santa_robot',text)

class RoomTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = DB('unused')
        self.c = AsyncMock()
        self.db.pool = MagicMock()
        self.db.pool.fetchrow = AsyncMock()
        self.db.pool.fetchval = AsyncMock()
        @asynccontextmanager
        async def acquire():
            yield self.c
        @asynccontextmanager
        async def transaction():
            yield
        self.db.pool.acquire.side_effect = acquire
        self.c.transaction = transaction

    async def test_removed_user_banned(self):
        self.c.fetchrow.return_value = {'owner': 10, 'drawn': False}
        self.c.execute.side_effect = ['DELETE 1', 'INSERT 0 1']
        self.assertEqual(await self.db.change_membership(5, 10, 20), 'removed')
        self.assertIn('santa_room_bans', self.c.execute.call_args.args[0])
        self.assertEqual(self.c.execute.call_args.args[1:], (5,20))

    async def test_voluntary_leave_not_banned(self):
        self.c.fetchrow.return_value = {'owner': 10, 'drawn': False}
        self.c.execute.return_value = 'DELETE 1'
        self.assertEqual(await self.db.change_membership(5, 20, 20), 'left')
        self.assertEqual(self.c.execute.await_count, 1)

    async def test_banned_join(self):
        self.db.pool.fetchrow.return_value = {'id':5,'password_hash':password_hash('snow')}
        self.c.fetchrow.return_value = {'drawn':False}
        self.c.fetchval.side_effect = [None,1]
        self.assertEqual(await self.db.join(20,'room','snow'), ('banned',None))
        self.c.execute.assert_not_awaited()

    async def test_notifications_scoped(self):
        self.db.pool.fetchval.return_value = False
        self.assertIs(await self.db.toggle_notifications(5,20),False)
        q,*args = self.db.pool.fetchval.call_args.args
        self.assertIn('room_id=$1 AND user_id=$2',q)
        self.assertEqual(args,[5,20])
        await self.db.disable_notifications(6,20)
        self.assertEqual(self.db.pool.fetchval.call_args.args[1:],(6,20))

    async def test_message_to_santa(self):
        self.c.fetchrow.return_value = {'name':'room','drawn':True}
        self.c.fetchval.side_effect = [10,0,123]
        self.c.fetch.side_effect = [[{'id':10},{'id':20}],[{'notifications':True},{'notifications':True}]]
        result,data = await self.db.message(5,20,'recipient','hello')
        self.assertEqual((result,data),('sent',(123,'room',{'id':10})))
        self.assertIn('SELECT giver',self.c.fetchval.call_args_list[0].args[0])
        self.assertEqual(self.c.fetchval.call_args.args[1:],(5,20,10,'recipient','hello'))

    async def test_muted_room_blocks_message(self):
        self.c.fetchrow.return_value = {'name':'room','drawn':True}
        self.c.fetchval.return_value = 10
        self.c.fetch.side_effect = [[{'id':10},{'id':20}],[{'notifications':True},{'notifications':False}]]
        self.assertEqual(await self.db.message(5,20,'recipient','hello'),('blocked',None))
        self.assertEqual(self.c.fetchval.await_count,1)

    async def test_delete_snapshots_members_and_old_message_refs(self):
        self.c.fetchrow.return_value={'owner':10,'name':'Room'}
        members=[{'id':10,'lang':'ru'},{'id':20,'lang':'en'}]
        self.c.fetch.return_value=members
        self.assertEqual(await self.db.delete(5,10),('Room',members))
        calls=self.c.execute.await_args_list
        self.assertIn('santa_deleted_message_refs',calls[0].args[0])
        self.assertIn('DELETE FROM santa_rooms',calls[1].args[0])
        self.assertEqual(calls[0].args[1:],(5,))
        self.assertEqual(calls[1].args[1:],(5,))

    async def test_delete_rejects_non_owner(self):
        self.c.fetchrow.return_value={'owner':10,'name':'Room'}
        self.assertIsNone(await self.db.delete(5,20))
        self.c.execute.assert_not_awaited()

    def test_room_menu_before_and_after_draw(self):
        # Execute just the view function, without importing Telegram libraries.
        import asyncio
        import types
        tree = ast.parse(Path(__file__).with_name('main.py').read_text(encoding='utf-8'))
        view = next(n for n in tree.body if isinstance(n,ast.AsyncFunctionDef) and n.name=='room_view')
        store = MagicMock()
        store.room = AsyncMock()
        screen = AsyncMock()
        env = dict(db=lambda ctx:store,b=lambda lang,key,callback:(key,callback),back=lambda lang,callback:[('back',callback)],t=t,esc=str,screen=screen)
        exec(compile(ast.Module(body=[view],type_ignores=[]),'main.py','exec'),env)
        for drawn in (False,True):
            for owner in (10,20):
                store.room.return_value = dict(name='room',owner=owner,drawn=drawn,count=3,notifications=True)
                asyncio.run(env['room_view'](None,None,{'id':20,'lang':'ru'},5))
                keys = [key for row in screen.call_args.args[2] for key,callback in row]
                self.assertEqual('recipient' in keys,drawn)
                self.assertEqual('write_santa' in keys,drawn)
                self.assertIn('notifications_on',keys)


class Update102Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import asyncio
        import secrets
        from types import SimpleNamespace
        from html import escape
        self.store = MagicMock()
        self.ctx = SimpleNamespace(user_data={}, bot=object())
        self.user = {'id':20,'lang':'ru'}
        self.update = SimpleNamespace(effective_message=SimpleNamespace(text='',reply_text=AsyncMock()),callback_query=SimpleNamespace(data=''))
        self.screen = AsyncMock()
        self.notice = AsyncMock()
        self.deliver = AsyncMock(return_value=True)
        self.env = dict(db=lambda ctx:self.store, current=AsyncMock(return_value=self.user),
                        t=t, b=lambda lang,key,callback:(key,callback), back=lambda lang,callback:[('back',callback)],
                        screen=self.screen,notice=self.notice,deliver=self.deliver,esc=escape,
                        display=lambda u:u['name'],keyboard=lambda lang:'keyboard',
                        asyncio=SimpleNamespace(sleep=AsyncMock()),secrets=secrets,
                        MENU_COMMANDS={'rooms':'menu_rooms','join':'menu_join','create':'menu_create','settings':'menu_settings'},
                        MENU_LOOKUP={label:key for key in ('menu_rooms','menu_join','menu_create','menu_settings') for label in T[key]},
                        ADMIN_IDS=set(),valid_name=lambda x:bool(x))
        tree=ast.parse(Path(__file__).with_name('main.py').read_text(encoding='utf-8'),feature_version=(3,11))
        names={'state','clear','start','cancel','help_view','open_menu','menu_command','room_input_prompt','input_message','callbacks','room_unavailable','send_draw','send_deleted','admin'}
        funcs=[n for n in tree.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name in names]
        exec(compile(ast.Module(body=funcs,type_ignores=[]),'main.py','exec'),self.env)

    async def test_draw_notifies_everyone(self):
        self.store.notifications=AsyncMock(return_value=False)
        users=[dict(id=i,lang='ru' if i!=2 else 'en',name=str(i)) for i in (1,2,3)]
        await self.env['send_draw'](self.ctx,1,'ru',5,'Room',list(zip(users,users[1:]+users[:1])))
        self.assertEqual([x.args[1] for x in self.deliver.await_args_list],[1,2,3,1])
        self.store.notifications.assert_not_awaited()
        self.assertIn('3/3',self.deliver.await_args.args[2])

    async def test_deleted_notifies_all_languages(self):
        self.store.notifications=AsyncMock(return_value=False)
        await self.env['send_deleted'](self.ctx,'<Room>',[dict(id=1,lang='ru'),dict(id=2,lang='en')])
        self.assertEqual([x.args[1] for x in self.deliver.await_args_list],[1,2])
        self.assertIn('&lt;Room&gt;',self.deliver.await_args_list[0].args[2])
        self.assertIn('deleted',self.deliver.await_args_list[1].args[2])
        self.store.notifications.assert_not_awaited()

    async def test_missing_room_and_no_membership_are_distinct(self):
        self.store.room_exists=AsyncMock(side_effect=[False,True])
        for key in ('room_deleted','unavailable'):
            await self.env['room_unavailable'](self.update,self.ctx,self.user,5,2)
            self.assertEqual(self.screen.await_args.args[1],t('ru',key))
            self.assertEqual(self.screen.await_args.args[2],[[('back','rooms:2')]])

    async def test_deleted_message_buttons(self):
        self.store.message_for=AsyncMock(return_value=None)
        self.store.deleted_message=AsyncMock(return_value=True)
        for action in ('reply','report','disable_room_notifications'):
            self.update.callback_query.data=action+':123'
            await self.env['callbacks'](self.update,self.ctx)
            self.assertEqual(self.notice.await_args.args[2],'room_deleted')
            self.store.deleted_message.assert_awaited_with(123,20)

    async def test_start_has_help_button_and_main_keyboard(self):
        await self.env['start'](self.update,self.ctx)
        self.update.effective_message.reply_text.assert_awaited_once_with(t('ru','menu_ready'),reply_markup='keyboard')
        self.assertEqual(self.screen.await_args.args[2],[[('help','help_start')]])
        await self.env['help_view'](self.update,'ru','start')
        self.assertEqual(self.screen.await_args.args[2],[[('projects','projects:start')]])

    async def test_cancel_from_name_and_password(self):
        for action in ('create','join'):
            for advance in (False,True):
                await self.env['open_menu'](self.update,self.ctx,self.user,'menu_'+action)
                nonce=self.ctx.user_data['state']['nonce']
                self.assertEqual(self.screen.await_args.args[2],[[('cancel_button','cancel_input:'+nonce)]])
                if advance:
                    self.update.effective_message.text='Room name'
                    await self.env['input_message'](self.update,self.ctx)
                    self.assertEqual(self.ctx.user_data['state']['mode'],action+'_password')
                    self.assertEqual(self.screen.await_args.args[2],[[('cancel_button','cancel_input:'+nonce)]])
                self.update.callback_query.data='cancel_input:'+nonce
                await self.env['callbacks'](self.update,self.ctx)
                self.assertNotIn('state',self.ctx.user_data)
                self.assertEqual(self.screen.await_args.args[1],t('ru','cancelled'))

    async def test_stale_cancel_does_not_cancel_new_input(self):
        await self.env['open_menu'](self.update,self.ctx,self.user,'menu_create')
        old=self.ctx.user_data['state']['nonce']
        await self.env['open_menu'](self.update,self.ctx,self.user,'menu_join')
        self.update.callback_query.data='cancel_input:'+old
        await self.env['callbacks'](self.update,self.ctx)
        self.assertEqual(self.ctx.user_data['state']['mode'],'join_name')
        self.assertEqual(self.notice.await_args.args[2],'inactive_input')

    async def test_main_menu_commands(self):
        self.env['settings']=AsyncMock()
        self.env['rooms']=AsyncMock()
        for command in ('settings','rooms','join','create'):
            self.update.effective_message.text='/'+command+'@Secrt_Santa_robot'
            await self.env['menu_command'](self.update,self.ctx)
            if command in ('settings','rooms'):
                self.env[command].assert_awaited_once()
            else:
                self.assertEqual(self.ctx.user_data['state']['mode'],command+'_name')

    async def test_admin_requires_authorized_id(self):
        self.env['admin_view']=AsyncMock()
        await self.env['admin'](self.update,self.ctx)
        self.env['admin_view'].assert_not_awaited()
        self.assertEqual(self.notice.await_args.args[2],'unavailable')
        self.env['ADMIN_IDS']={self.user['id']}
        await self.env['admin'](self.update,self.ctx)
        self.env['admin_view'].assert_awaited_once_with(self.update,self.user['lang'])

    async def test_extra_commands_do_not_open_views(self):
        self.env['open_menu']=AsyncMock()
        for command in ('help','language','feedback','projects','channel'):
            self.update.effective_message.text='/'+command
            await self.env['menu_command'](self.update,self.ctx)
        self.env['open_menu'].assert_not_awaited()
        self.screen.assert_not_awaited()

    async def test_slash_cancel(self):
        await self.env['open_menu'](self.update,self.ctx,self.user,'menu_create')
        await self.env['cancel'](self.update,self.ctx)
        self.assertNotIn('state',self.ctx.user_data)
        self.update.effective_message.reply_text.assert_awaited_once_with(t('ru','cancelled'),reply_markup='keyboard')


if __name__ == '__main__':
    unittest.main()
