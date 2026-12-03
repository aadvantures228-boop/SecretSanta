import asyncio
import logging
import math
import secrets
import time
from html import escape

from telegram import (Update, InlineKeyboardButton as Button, InlineKeyboardMarkup,
                      ReplyKeyboardMarkup, CopyTextButton, LinkPreviewOptions)
from telegram.error import TelegramError, RetryAfter, BadRequest
from telegram.ext import (Application, CommandHandler, CallbackQueryHandler, MessageHandler,
                          filters)

import emoji as e
from config import BOT_TOKEN, DATABASE_URL, ADMIN_IDS, BOT_LINK, CHANNEL_LINK, WEATHER_BOT_LINK
from database import DB, name_key
from texts import T, t

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
# HTTP request logs may contain the bot token.
logging.getLogger('httpx').setLevel(logging.WARNING)
logging.getLogger('httpcore').setLevel(logging.WARNING)
log = logging.getLogger('santa')
MENU = ('menu_settings', 'menu_rooms', 'menu_join', 'menu_create')
MENU_LOOKUP = {label: key for key in MENU for label in T[key]}
MENU_COMMANDS = {'settings':'menu_settings','rooms':'menu_rooms','join':'menu_join','create':'menu_create'}


def esc(value):
    return escape(str(value))


def display(user):
    return '@'+user['username'] if user['username'] else user['name']


def label(value):
    return str(value).replace('\n', ' ')[:60] or '?'


def keyboard(lang):
    return ReplyKeyboardMarkup([[t(lang,k) for k in MENU[:2]], [t(lang,k) for k in MENU[2:]]],
                               resize_keyboard=True, is_persistent=True)


def b(lang,key,callback):
    return Button(t(lang,key),callback_data=callback)


def back(lang,callback):
    return [b(lang,'back',callback)]


def pages_row(page,pages,prefix):
    row = []
    if page>1:
        row.append(Button(e.LEFT, callback_data=f'{prefix}:{page-1}'))
    if page<pages:
        row.append(Button(e.RIGHT, callback_data=f'{prefix}:{page+1}'))
    return row


def markup(rows):
    return InlineKeyboardMarkup([r for r in rows if r]) if any(rows) else None


async def screen(update, text, rows=(), *, edit=True, html=True):
    kw = dict(parse_mode='HTML' if html else None, reply_markup=markup(rows),
              link_preview_options=LinkPreviewOptions(is_disabled=True))
    if update.callback_query and edit:
        try:
            return await update.callback_query.edit_message_text(text, **kw)
        except BadRequest as err:
            if 'Message is not modified' in str(err):
                return
            if not any(x in str(err).lower() for x in ('message to edit not found','message can\'t be edited','there is no text')):
                raise
    return await update.effective_message.reply_text(text, **kw)


async def notice(update, lang, key, **kwargs):
    return await screen(update,t(lang,key,**kwargs),edit=False,html=False)


def db(ctx):
    return ctx.application.bot_data['db']


async def current(update, ctx):
    if update.effective_chat.type != 'private':
        if update.callback_query:
            await update.callback_query.answer()
        await update.effective_message.reply_text(t('ru','private_only'))
        return None
    if update.callback_query:
        await update.callback_query.answer()
    return await db(ctx).touch(update.effective_user)


def state(ctx, mode, **kwargs):
    ctx.user_data['state'] = dict(mode=mode, **kwargs)


def clear(ctx):
    ctx.user_data.pop('state',None)


async def start(update, ctx):
    if update.effective_chat.type != 'private':
        return

    first_start = await db(ctx).user(
        update.effective_user.id
    ) is None

    user = await current(update, ctx)
    if not user:
        return

    clear(ctx)
    lang = user['lang']

    if first_start:
        menu = await update.effective_message.reply_text(
            t(lang, 'menu_ready'),
            reply_markup=keyboard(lang)
        )

        await screen(
            update,
            t(lang, 'welcome'),
            [[b(lang, 'help', 'help_start')]],
            edit=False,
            html=False
        )

        try:
            await menu.delete()
        except TelegramError:
            pass
    else:
        await update.effective_message.reply_text(
            t(lang, 'welcome'),
            reply_markup=keyboard(lang)
        )

async def cancel(update,ctx):
    user = await current(update,ctx)
    if not user: return
    clear(ctx)
    await update.effective_message.reply_text(t(user['lang'],'cancelled'),reply_markup=keyboard(user['lang']))


async def settings(update, ctx, user):
    lang = user['lang']

    rows = [
        [b(lang, 'language', 'language')],
        [b(lang, 'help', 'help')],
        [b(lang, 'feedback', 'feedback')],
        [Button(t(lang, 'channel'), url=CHANNEL_LINK)]
    ]

    if user['id'] in ADMIN_IDS:
        rows.append([b(lang, 'admin', 'admin')])

    await screen(update, t(lang, 'settings'), rows)

async def help_view(update,lang,source='settings'):
    rows=[[b(lang,'projects',f'projects:{source}')]]
    if source=='settings': rows.append(back(lang,'settings'))
    await screen(update,t(lang,'help_text'),rows)


async def projects_view(update,lang,source='settings',direct=False):
    rows=[[Button(t(lang,'weather_bot'),url=WEATHER_BOT_LINK)]]
    if not direct: rows.append(back(lang,'help_start' if source=='start' else 'help'))
    await screen(update,t(lang,'projects'),rows)


async def room_input_prompt(update,ctx,lang,key):
    pending=ctx.user_data['state']
    return await screen(update,t(lang,key),[[b(lang,'cancel_button',f"cancel_input:{pending['nonce']}")]],edit=False,html=False)


async def open_menu(update,ctx,user,menu):
    clear(ctx)
    if menu=='menu_settings': return await settings(update,ctx,user)
    if menu=='menu_rooms': return await rooms(update,ctx,user)
    mode='create' if menu=='menu_create' else 'join'
    state(ctx,mode+'_name',nonce=secrets.token_hex(8))
    return await room_input_prompt(update,ctx,user['lang'],'name_'+mode)


async def menu_command(update,ctx):
    user=await current(update,ctx)
    if not user: return
    command=update.effective_message.text.split()[0].split('@')[0][1:].lower()
    if command in MENU_COMMANDS:
        return await open_menu(update,ctx,user,MENU_COMMANDS[command])


async def room_unavailable(update,ctx,user,rid,origin=1):
    key='unavailable' if await db(ctx).room_exists(rid) else 'room_deleted'
    lang=user['lang']
    return await screen(update,t(lang,key),[back(lang,f'rooms:{origin}')])


async def rooms(update,ctx,user,page=1):
    lang=user['lang']
    records=await db(ctx).rooms(user['id'])
    if not records:
        return await screen(update,t(lang,'no_rooms'))
    total=max(1,math.ceil(len(records)/10)); page=max(1,min(page,total))
    rows=[[Button(label(r['name']),callback_data=f"room:{r['id']}:{page}")] for r in records[(page-1)*10:page*10]]
    rows.append(pages_row(page,total,'rooms'))
    await screen(update,t(lang,'rooms')+f' ({page}/{total})',rows)


async def room_view(update,ctx,user,rid,origin=1):
    lang=user['lang']; r=await db(ctx).room(rid,user['id'])
    if not r: return await room_unavailable(update,ctx,user,rid,origin)
    rows=[[b(lang,'participants',f'participants:{rid}:1:{origin}')]]
    if r['drawn']:
        rows.extend([[b(lang,'recipient',f'recipient:{rid}:{origin}')],[b(lang,'write_santa',f'write_santa:{rid}:{origin}')]])
    rows.append([b(lang,'notifications_on' if r['notifications'] else 'notifications_off',f'toggle_notifications:{rid}:{origin}')])
    if r['owner']==user['id']:
        if not r['drawn']: rows.append([b(lang,'draw',f'draw_confirm:{rid}:{origin}')])
        rows.append([b(lang,'delete_room',f'delete_confirm:{rid}:{origin}')])
    elif not r['drawn']:
        rows.append([b(lang,'leave',f'leave_confirm:{rid}:{origin}')])
    rows.append(back(lang,f'rooms:{origin}'))
    await screen(update,t(lang,'room',name=esc(r['name']),count=r['count'],status=t(lang,'drawn' if r['drawn'] else 'waiting')),rows)


async def participants(update,ctx,user,rid,page,origin):
    lang=user['lang']; r=await db(ctx).room(rid,user['id'])
    if not r: return await room_unavailable(update,ctx,user,rid,origin)
    members=await db(ctx).members(rid); total=max(1,math.ceil(len(members)/10)); page=max(1,min(page,total))
    rows=[]
    for m in members[(page-1)*10:page*10]:
        mid=m['id']; title=label(display(m))
        if mid==r['owner']: title=title[:45]+t(lang,'creator')
        row=[Button(title,callback_data=f'person:{rid}:{mid}:{page}:{origin}')]
        if user['id']==r['owner'] and mid!=r['owner'] and not r['drawn']:
            row.append(Button(e.TRASH,callback_data=f'remove_confirm:{rid}:{mid}:{page}:{origin}'))
        rows.append(row)
    nav=[]
    if page>1: nav.append(Button(e.LEFT,callback_data=f'participants:{rid}:{page-1}:{origin}'))
    if page<total: nav.append(Button(e.RIGHT,callback_data=f'participants:{rid}:{page+1}:{origin}'))
    rows.extend([nav,back(lang,f'room:{rid}:{origin}')])
    await screen(update,t(lang,'participant_list',count=len(members),page=page,pages=total),rows)


async def recipient(update,ctx,user,rid,origin):
    lang=user['lang']; r=await db(ctx).room(rid,user['id'])
    if not r: return await room_unavailable(update,ctx,user,rid,origin)
    target=await db(ctx).recipient(rid,user['id']); rows=[]
    text=t(lang,'not_drawn')
    if target:
        text=t(lang,'recipient_text',room=esc(r['name']),person=esc(display(target)))
        rows.append([b(lang,'write',f'write:{rid}:{origin}')])
    rows.append(back(lang,f'room:{rid}:{origin}'))
    await screen(update,text,rows)


async def admin(update,ctx):
    user=await current(update,ctx)
    if not user: return
    clear(ctx)
    if user['id'] not in ADMIN_IDS: return await notice(update,user['lang'],'unavailable')
    await admin_view(update,user['lang'])


async def admin_view(update,lang):
    await screen(update,t(lang,'admin'),[[b(lang,'inbox','inbox:1')],[b(lang,'users','users:1')],
        [b(lang,'broadcast','broadcast')],[b(lang,'stats','stats')]])


async def admin_list(update,ctx,lang,kind,page):
    if kind=='users':
        count,page,total,records=await db(ctx).users(page)
        text=t(lang,'users_page',count=count,page=page,pages=total)
        rows=[[Button(label(display(u)),callback_data=f"admin_person:{u['id']}:{page}")] for u in records]
    else:
        page,total,records=await db(ctx).inbox(page)
        text=t(lang,'inbox_page',page=page,pages=total)
        rows=[[Button(label(f"#{m['id']} · {t(lang,m['kind']+'_kind')} · {m['name']}"),callback_data=f"inbox_item:{m['id']}:{page}")] for m in records]
    if not records: text+='\n\n'+t(lang,'empty')
    rows.extend([pages_row(page,total,kind),back(lang,'admin')])
    await screen(update,text,rows)


async def deliver(bot,uid,text,rows=(),html=True):
    for attempt in range(2):
        try:
            await bot.send_message(uid,text,parse_mode='HTML' if html else None,reply_markup=markup(rows),
                                   link_preview_options=LinkPreviewOptions(is_disabled=True))
            return True
        except RetryAfter as err:
            if attempt: return False
            delay=err.retry_after
            await asyncio.sleep((delay.total_seconds() if hasattr(delay,'total_seconds') else delay)+0.2)
        except TelegramError:
            return False
    return False


async def send_draw(ctx,uid,lang,rid,name,pairs):
    sent=0
    for giver,target in pairs:
        gl=giver['lang']
        sent+=await deliver(ctx.bot,giver['id'],t(gl,'recipient_text',room=esc(name),person=esc(display(target))),
                            [[b(gl,'write',f'write:{rid}:1')],[b(gl,'write_santa',f'write_santa:{rid}:1')]])
        await asyncio.sleep(.05)
    await deliver(ctx.bot,uid,t(lang,'draw_done',sent=sent,total=len(pairs),failed=len(pairs)-sent),html=False)


async def send_deleted(ctx,name,members):
    # Mandatory notification, independent of room notification settings.
    for member in members:
        await deliver(ctx.bot,member['id'],t(member['lang'],'room_deleted_notice',name=esc(name)))
        await asyncio.sleep(.05)


async def broadcast_task(ctx,uid,lang,body):
    try:
        ids=await db(ctx).user_ids(); sent=0
        for target in ids:
            sent+=await deliver(ctx.bot,target,body,html=False)
            await asyncio.sleep(.06)
        await deliver(ctx.bot,uid,t(lang,'broadcast_done',sent=sent,total=len(ids)),html=False)
    finally:
        ctx.application.bot_data['broadcast_running']=False


async def callbacks(update,ctx):
    user=await current(update,ctx)
    if not user: return
    uid=user['id']; lang=user['lang']; d=db(ctx)
    parts=update.callback_query.data.split(':'); action=parts[0]; a=parts[1:]
    # Only the matching broadcast confirmation may consume the pending text.
    pending=ctx.user_data.get('state',{})
    if action=='cancel_input':
        if (pending.get('mode') in ('create_name','create_password','join_name','join_password')
                and len(a)==1 and pending.get('nonce')==a[0]):
            clear(ctx)
            return await screen(update,t(lang,'cancelled'),html=False)
        return await notice(update,lang,'inactive_input')
    if action!='broadcast_send': clear(ctx)
    admin_actions={'admin','users','inbox','admin_person','inbox_item','broadcast','broadcast_send','stats'}
    if action in admin_actions and uid not in ADMIN_IDS:
        return await notice(update,lang,'unavailable')
    if action=='settings': return await settings(update,ctx,user)
    if action=='language':
        return await screen(update,t(lang,'language_prompt'),[[b(lang,'ru','lang:ru'),b(lang,'en','lang:en')],back(lang,'settings')])
    if action=='lang' and a[0] in ('ru','en'):
        await d.language(uid,a[0]); await update.effective_message.reply_text(t(a[0],'language_done'),reply_markup=keyboard(a[0])); return await settings(update,ctx,await d.user(uid))
    if action in ('help','help_start'): return await help_view(update,lang,'start' if action=='help_start' else 'settings')
    if action=='projects': return await projects_view(update,lang,'start' if a and a[0]=='start' else 'settings')
    # Old keyboards must never change all rooms at once.
    if action in ('disable_messaging','toggle'):
        return await notice(update,lang,'old_toggle')
    if action=='toggle_notifications':
        rid,origin=map(int,a)
        if await d.toggle_notifications(rid,uid) is None: return await room_unavailable(update,ctx,user,rid,origin)
        return await room_view(update,ctx,user,rid,origin)
    if action=='disable_room_notifications':
        mid=int(a[0]); m=await d.message_for(mid,uid)
        if not m: return await notice(update,lang,'room_deleted' if await d.deleted_message(mid,uid) else 'unavailable')
        if await d.disable_notifications(m['room_id'],uid) is None: return await room_unavailable(update,ctx,user,m['room_id'])
        return await notice(update,lang,'notifications_disabled')
    if action=='feedback':
        state(ctx,'feedback'); return await screen(update,t(lang,'feedback_prompt'),[back(lang,'settings')])
    if action=='rooms': return await rooms(update,ctx,user,int(a[0]))
    if action=='room': return await room_view(update,ctx,user,*map(int,a))
    if action=='participants': return await participants(update,ctx,user,*map(int,a))
    if action=='recipient': return await recipient(update,ctx,user,*map(int,a))
    if action in ('person','remove_confirm','remove'):
        rid,target,page,origin=map(int,a); r=await d.room(rid,uid)
        dest=f'participants:{rid}:{page}:{origin}'
        if not r: return await room_unavailable(update,ctx,user,rid,origin)
        m=await d.member(rid,target)
        if not m: return await screen(update,t(lang,'unavailable'),[back(lang,dest)])
        if action=='person':
            return await screen(update,t(lang,'person',name=esc(m['name']),username=esc('@'+m['username'] if m['username'] else t(lang,'no_username')),date=m['joined_at'].strftime('%d.%m.%Y %H:%M'),role=t(lang,'creator') if target==r['owner'] else ''),[back(lang,dest)])
        if r['owner']!=uid or target==uid or r['drawn']: return await notice(update,lang,'unavailable')
        if action=='remove_confirm': return await screen(update,t(lang,'remove'),[[b(lang,'yes',f'remove:{rid}:{target}:{page}:{origin}')],back(lang,dest)])
        result=await d.change_membership(rid,uid,target); await notice(update,lang,result); return await participants(update,ctx,user,rid,page,origin)
    if action in ('draw_confirm','draw','delete_confirm','delete','leave_confirm','leave','write','write_santa'):
        rid,origin=map(int,a); r=await d.room(rid,uid)
        if not r: return await room_unavailable(update,ctx,user,rid,origin)
        dest=f'room:{rid}:{origin}'
        if action in ('write','write_santa'):
            if not r['drawn'] or not await d.recipient(rid,uid): return await notice(update,lang,'not_drawn')
            if not r['notifications']: return await notice(update,lang,'blocked')
            direction='giver' if action=='write' else 'recipient'
            state(ctx,'message',rid=rid,direction=direction)
            previous=f'recipient:{rid}:{origin}' if action=='write' else dest
            return await screen(update,t(lang,'message_prompt'),[back(lang,previous)],edit=False)
        if action.startswith(('draw','delete')) and r['owner']!=uid: return await notice(update,lang,'unavailable')
        if action.startswith('leave') and (r['owner']==uid or r['drawn']): return await notice(update,lang,'unavailable')
        if action.endswith('_confirm'):
            if action=='draw_confirm' and (r['drawn'] or r['count']<3): return await notice(update,lang,'locked' if r['drawn'] else 'minimum')
            return await screen(update,t(lang,action),[[b(lang,'yes',f'{action.removesuffix("_confirm")}:{rid}:{origin}')],back(lang,dest)])
        if action=='draw':
            result,name,pairs=await d.draw(rid,uid)
            if result!='draw_done': return await notice(update,lang,result)
            ctx.application.create_task(send_draw(ctx,uid,lang,rid,name,pairs),update=update)
            return await room_view(update,ctx,user,rid,origin)
        if action=='delete':
            deleted=await d.delete(rid,uid)
            if deleted is None: return await room_unavailable(update,ctx,user,rid,origin)
            name,members=deleted
            ctx.application.create_task(send_deleted(ctx,name,members),update=update)
            return await rooms(update,ctx,user,origin)
        if action=='leave':
            await notice(update,lang,await d.change_membership(rid,uid,uid)); return await rooms(update,ctx,user,origin)
    if action in ('reply','report'):
        mid=int(a[0]); m=await d.message_for(mid,uid)
        if not m: return await notice(update,lang,'room_deleted' if await d.deleted_message(mid,uid) else 'unavailable')
        if action=='report': return await notice(update,lang,'reported' if await d.report(mid,uid) else 'unavailable')
        if not await d.notifications(m['room_id'],uid): return await notice(update,lang,'blocked')
        state(ctx,'message',rid=m['room_id'],direction='recipient' if m['direction']=='giver' else 'giver')
        return await screen(update,t(lang,'message_prompt'),edit=False)
    if action=='admin': return await admin_view(update,lang)
    if action in ('users','inbox'): return await admin_list(update,ctx,lang,action,int(a[0]))
    if action=='admin_person':
        target,page=map(int,a); u=await d.admin_user(target)
        if not u: return await notice(update,lang,'unavailable')
        return await screen(update,t(lang,'admin_person',name=esc(u['name']),username=esc('@'+u['username'] if u['username'] else t(lang,'no_username')),uid=u['id'],date=u['created_at'].strftime('%d.%m.%Y %H:%M'),count=u['count']),[back(lang,f'users:{page}')])
    if action=='inbox_item':
        mid,page=map(int,a); m=await d.inbox_item(mid)
        if not m: return await notice(update,lang,'unavailable')
        return await screen(update,t(lang,'inbox_item',kind=t(lang,m['kind']+'_kind'),id=mid,name=esc(m['name']),uid=m['user_id'],date=m['created_at'].strftime('%d.%m.%Y %H:%M'),body=esc(m['body'])),[back(lang,f'inbox:{page}')])
    if action=='stats': return await screen(update,t(lang,'stats_text',**dict(await d.stats())),[back(lang,'admin')])
    if action=='broadcast':
        state(ctx,'broadcast'); return await screen(update,t(lang,'broadcast_prompt'),[back(lang,'admin')])
    if action=='broadcast_send':
        if pending.get('mode')!='broadcast_confirm' or pending.get('nonce')!=a[0]: return await notice(update,lang,'unavailable')
        clear(ctx)
        if ctx.application.bot_data.get('broadcast_running'): return await notice(update,lang,'rate')
        ctx.application.bot_data['broadcast_running']=True
        ctx.application.create_task(broadcast_task(ctx,uid,lang,pending['body']),update=update)
        return await admin_view(update,lang)
    return await notice(update,lang,'unavailable')


def valid_name(value):
    return 1<=len(value)<=60 and bool(name_key(value)) and value.isprintable() and not value.startswith('/')


def valid_password(value):
    return 4<=len(value)<=64 and value.isprintable() and not value.startswith('/')


async def input_message(update,ctx):
    user=await current(update,ctx)
    if not user: return
    uid=user['id']; lang=user['lang']; d=db(ctx); message=update.effective_message
    if message.text is None:
        if ctx.user_data.get('state',{}).get('mode') in ('create_name','create_password','join_name','join_password'):
            return await room_input_prompt(update,ctx,lang,'input_text')
        return await notice(update,lang,'input_text')
    value=message.text.strip(); menu=MENU_LOOKUP.get(value)
    if menu: return await open_menu(update,ctx,user,menu)
    p=ctx.user_data.get('state',{}); mode=p.get('mode')
    if mode in ('create_name','join_name'):
        if not valid_name(value): return await room_input_prompt(update,ctx,lang,'bad_name')
        action=mode.split('_')[0]; state(ctx,action+'_password',name=value,nonce=p['nonce'])
        return await room_input_prompt(update,ctx,lang,'password_'+action)
    if mode in ('create_password','join_password'):
        if not valid_password(value): return await room_input_prompt(update,ctx,lang,'bad_password')
        # Per-user password attempt throttle; independent of the current menu.
        now=time.monotonic(); attempts=[x for x in ctx.user_data.get('attempts',[]) if now-x<60]
        if len(attempts)>=5: return await room_input_prompt(update,ctx,lang,'rate')
        attempts.append(now); ctx.user_data['attempts']=attempts
        name=p['name']
        if mode=='create_password':
            rid=await d.create(uid,name,value)
            if rid is None:
                state(ctx,'create_name',nonce=p['nonce']); return await room_input_prompt(update,ctx,lang,'exists')
            clear(ctx); await notice(update,lang,'created')
            return await screen(update,t(lang,'invite',name=esc(name),password=esc(value),link=BOT_LINK),[[Button(t(lang,'copy_name'),copy_text=CopyTextButton(name)),Button(t(lang,'copy_password'),copy_text=CopyTextButton(value))]])
        result,rid=await d.join(uid,name,value)
        if result=='bad_credentials':
            state(ctx,'join_name',nonce=p['nonce']); await notice(update,lang,result); return await room_input_prompt(update,ctx,lang,'name_join')
        clear(ctx); await notice(update,lang,result)
        if rid: return await room_view(update,ctx,user,rid)
        return
    if mode in ('message','feedback','broadcast'):
        limit=3500 if mode=='broadcast' else 1000
        if not 1<=len(value.encode('utf-16-le'))//2<=limit: return await notice(update,lang,'length',limit=limit)
        if mode=='feedback':
            result=await d.feedback(uid,value); clear(ctx); return await notice(update,lang,'sent' if result else 'rate')
        if mode=='message':
            result,data=await d.message(p['rid'],uid,p['direction'],value); clear(ctx)
            if result!='sent': return await notice(update,lang,result)
            mid,name,target=data; tl=target['lang']
            text=t(tl,'from_santa' if p['direction']=='giver' else 'from_recipient',room=esc(name),body=esc(value))
            delivered=await deliver(ctx.bot,target['id'],text,[[b(tl,'reply',f'reply:{mid}'),b(tl,'report',f'report:{mid}')],[b(tl,'disable_room_notifications',f'disable_room_notifications:{mid}')]])
            return await notice(update,lang,'sent' if delivered else 'not_sent')
        if uid not in ADMIN_IDS: clear(ctx); return await notice(update,lang,'unavailable')
        nonce=secrets.token_hex(8); state(ctx,'broadcast_confirm',nonce=nonce,body=value)
        return await screen(update,t(lang,'broadcast_confirm',body=esc(value)),[[b(lang,'yes',f'broadcast_send:{nonce}')],back(lang,'admin')])
    return await notice(update,lang,'unknown')


async def error(update,ctx):
    log.error('Handler failed: %s',type(ctx.error).__name__)
    if isinstance(update,Update) and update.effective_chat and update.effective_chat.type=='private':
        try:
            lang='ru'; u=await db(ctx).user(update.effective_user.id)
            if u: lang=u['lang']
            await notice(update,lang,'error')
        except Exception:
            pass


async def post_init(app):
    store=DB(DATABASE_URL); app.bot_data['db']=store
    try: await store.open()
    except Exception:
        await store.close(); raise
    log.info('Database initialized')


async def post_shutdown(app):
    if app.bot_data.get('db'): await app.bot_data['db'].close()


def main():
    if not BOT_TOKEN or not DATABASE_URL:
        raise SystemExit('Set BOT_TOKEN and DATABASE_URL in .env or hosting environment')
    app=(Application.builder().token(BOT_TOKEN).concurrent_updates(False)
         .post_init(post_init).post_shutdown(post_shutdown).build())
    app.add_handler(CommandHandler('start',start))
    app.add_handler(CommandHandler('cancel',cancel))
    # Hidden administrative command: only configured administrators in private chats.
    if ADMIN_IDS:
        app.add_handler(CommandHandler('admin',admin,filters=filters.ChatType.PRIVATE & filters.User(user_id=list(ADMIN_IDS))))
    app.add_handler(CommandHandler(list(MENU_COMMANDS),menu_command))
    app.add_handler(CallbackQueryHandler(callbacks,pattern=r'^[a-z_]+(?::[a-z0-9]+)*$'))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND,input_message))
    app.add_error_handler(error)
    app.run_polling(allowed_updates=['message','callback_query'])


if __name__=='__main__':
    main()
