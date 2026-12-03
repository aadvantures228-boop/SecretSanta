import asyncio
import hashlib
import hmac
import secrets
import unicodedata
from lottery import draw_cycle

SCHEMA = '''
CREATE TABLE IF NOT EXISTS santa_users (
 id BIGINT PRIMARY KEY, name TEXT NOT NULL, username TEXT,
 lang TEXT NOT NULL DEFAULT 'ru', messaging BOOLEAN NOT NULL DEFAULT TRUE,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS santa_rooms (
 id BIGSERIAL PRIMARY KEY, name TEXT NOT NULL, name_key TEXT UNIQUE NOT NULL,
 password_hash TEXT NOT NULL, owner BIGINT NOT NULL REFERENCES santa_users(id),
 drawn BOOLEAN NOT NULL DEFAULT FALSE, created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS santa_members (
 room_id BIGINT REFERENCES santa_rooms(id) ON DELETE CASCADE,
 user_id BIGINT REFERENCES santa_users(id), joined_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 notifications BOOLEAN NOT NULL DEFAULT TRUE,
 PRIMARY KEY(room_id,user_id));
-- Upgrade Beta 1.0 once, respecting existing opt-outs.
DO $$ BEGIN
 IF NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='santa_members'::regclass AND attname='notifications' AND NOT attisdropped) THEN
  ALTER TABLE santa_members ADD COLUMN notifications BOOLEAN NOT NULL DEFAULT TRUE;
  UPDATE santa_members m SET notifications=u.messaging FROM santa_users u WHERE u.id=m.user_id;
 END IF;
END; $$;
CREATE TABLE IF NOT EXISTS santa_room_bans (
 room_id BIGINT NOT NULL REFERENCES santa_rooms(id) ON DELETE CASCADE,
 user_id BIGINT NOT NULL REFERENCES santa_users(id),
 PRIMARY KEY(room_id,user_id));
CREATE TABLE IF NOT EXISTS santa_pairs (
 room_id BIGINT NOT NULL REFERENCES santa_rooms(id) ON DELETE CASCADE,
 giver BIGINT NOT NULL, recipient BIGINT NOT NULL,
 PRIMARY KEY(room_id,giver), UNIQUE(room_id,recipient), CHECK(giver<>recipient),
 FOREIGN KEY(room_id,giver) REFERENCES santa_members(room_id,user_id) ON DELETE CASCADE,
 FOREIGN KEY(room_id,recipient) REFERENCES santa_members(room_id,user_id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS santa_messages (
 id BIGSERIAL PRIMARY KEY, room_id BIGINT NOT NULL REFERENCES santa_rooms(id) ON DELETE CASCADE,
 sender BIGINT NOT NULL REFERENCES santa_users(id), receiver BIGINT NOT NULL REFERENCES santa_users(id),
 direction TEXT NOT NULL CHECK(direction IN ('giver','recipient')), body TEXT NOT NULL,
 reported BOOLEAN NOT NULL DEFAULT FALSE, created_at TIMESTAMPTZ NOT NULL DEFAULT now());
-- Minimal references for old inline reply/report buttons after cascading deletion.
CREATE TABLE IF NOT EXISTS santa_deleted_message_refs (
 id BIGINT PRIMARY KEY, receiver BIGINT NOT NULL);
CREATE TABLE IF NOT EXISTS santa_inbox (
 id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES santa_users(id),
 kind TEXT NOT NULL, body TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS santa_members_user_idx ON santa_members(user_id);
CREATE INDEX IF NOT EXISTS santa_messages_sender_idx ON santa_messages(sender,created_at);
'''

def name_key(name):
    return unicodedata.normalize('NFKC', name).casefold().strip()

def password_hash(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1).hex()
    return salt + ':' + digest

def password_ok(password, encoded):
    return hmac.compare_digest(password_hash(password, encoded.split(':')[0]), encoded)

class DB:
    def __init__(self, dsn):
        self.dsn, self.pool = dsn, None

    async def open(self):
        import asyncpg
        self.pool = await asyncpg.create_pool(self.dsn, min_size=1, max_size=5, command_timeout=20, statement_cache_size=0, server_settings={'timezone':'UTC'})
        await self.pool.execute(SCHEMA)

    async def close(self):
        if self.pool:
            await self.pool.close()

    async def touch(self, user):
        return await self.pool.fetchrow('''INSERT INTO santa_users(id,name,username,lang) VALUES($1,$2,$3,$4)
            ON CONFLICT(id) DO UPDATE SET name=excluded.name,username=excluded.username RETURNING *''',
            user.id,user.full_name,user.username,'en' if (user.language_code or '').startswith('en') else 'ru')

    async def user(self,uid):
        return await self.pool.fetchrow('SELECT * FROM santa_users WHERE id=$1',uid)

    async def language(self,uid,lang):
        await self.pool.execute('UPDATE santa_users SET lang=$2 WHERE id=$1',uid,lang)

    async def toggle_notifications(self,rid,uid):
        return await self.pool.fetchval('UPDATE santa_members SET notifications=NOT notifications WHERE room_id=$1 AND user_id=$2 RETURNING notifications',rid,uid)

    async def disable_notifications(self,rid,uid):
        return await self.pool.fetchval('UPDATE santa_members SET notifications=FALSE WHERE room_id=$1 AND user_id=$2 RETURNING notifications',rid,uid)

    async def notifications(self,rid,uid):
        return await self.pool.fetchval('SELECT notifications FROM santa_members WHERE room_id=$1 AND user_id=$2',rid,uid)

    async def create(self,uid,name,password):
        hashed = await asyncio.to_thread(password_hash,password)
        async with self.pool.acquire() as c, c.transaction():
            rid = await c.fetchval('INSERT INTO santa_rooms(name,name_key,password_hash,owner) VALUES($1,$2,$3,$4) ON CONFLICT(name_key) DO NOTHING RETURNING id',name,name_key(name),hashed,uid)
            if rid is None:
                return None
            await c.execute('INSERT INTO santa_members(room_id,user_id) VALUES($1,$2)',rid,uid)
            return rid

    async def join(self,uid,name,password):
        r = await self.pool.fetchrow('SELECT id,password_hash FROM santa_rooms WHERE name_key=$1',name_key(name))
        if not r or not await asyncio.to_thread(password_ok,password,r['password_hash']):
            return 'bad_credentials',None
        async with self.pool.acquire() as c, c.transaction():
            room = await c.fetchrow('SELECT * FROM santa_rooms WHERE id=$1 FOR UPDATE',r['id'])
            if not room:
                return 'bad_credentials',None
            if await c.fetchval('SELECT 1 FROM santa_members WHERE room_id=$1 AND user_id=$2',r['id'],uid):
                return 'already',r['id']
            if await c.fetchval('SELECT 1 FROM santa_room_bans WHERE room_id=$1 AND user_id=$2',r['id'],uid):
                return 'banned',None
            if room['drawn']:
                return 'locked',None
            await c.execute('INSERT INTO santa_members(room_id,user_id) VALUES($1,$2)',r['id'],uid)
            return 'joined',r['id']

    async def rooms(self,uid):
        return await self.pool.fetch('SELECT r.id,r.name FROM santa_rooms r JOIN santa_members m ON m.room_id=r.id WHERE m.user_id=$1 ORDER BY m.joined_at DESC,r.id DESC',uid)

    async def room(self,rid,uid):
        return await self.pool.fetchrow('''SELECT r.id,r.name,r.owner,r.drawn,m.notifications,(SELECT count(*) FROM santa_members WHERE room_id=r.id) AS count
            FROM santa_rooms r JOIN santa_members m ON m.room_id=r.id WHERE r.id=$1 AND m.user_id=$2''',rid,uid)

    async def room_exists(self,rid):
        return bool(await self.pool.fetchval('SELECT 1 FROM santa_rooms WHERE id=$1',rid))

    async def deleted_message(self,mid,uid):
        return bool(await self.pool.fetchval('SELECT 1 FROM santa_deleted_message_refs WHERE id=$1 AND receiver=$2',mid,uid))

    async def members(self,rid):
        return await self.pool.fetch('SELECT u.*,m.joined_at FROM santa_members m JOIN santa_users u ON u.id=m.user_id WHERE m.room_id=$1 ORDER BY m.joined_at DESC,u.id DESC',rid)

    async def member(self,rid,uid):
        return await self.pool.fetchrow('SELECT u.*,m.joined_at FROM santa_members m JOIN santa_users u ON u.id=m.user_id WHERE m.room_id=$1 AND u.id=$2',rid,uid)

    async def change_membership(self,rid,actor,target):
        async with self.pool.acquire() as c, c.transaction():
            r = await c.fetchrow('SELECT * FROM santa_rooms WHERE id=$1 FOR UPDATE',rid)
            if not r or target==r['owner'] or (actor!=target and actor!=r['owner']):
                return 'unavailable'
            if r['drawn']:
                return 'locked'
            result = await c.execute('DELETE FROM santa_members WHERE room_id=$1 AND user_id=$2',rid,target)
            if result!='DELETE 1':
                return 'unavailable'
            if actor!=target:
                await c.execute('INSERT INTO santa_room_bans(room_id,user_id) VALUES($1,$2) ON CONFLICT DO NOTHING',rid,target)
                return 'removed'
            return 'left'

    async def delete(self,rid,uid):
        async with self.pool.acquire() as c, c.transaction():
            room = await c.fetchrow('SELECT name,owner FROM santa_rooms WHERE id=$1 FOR UPDATE',rid)
            if not room or room['owner']!=uid:
                return None
            members = await c.fetch('SELECT u.id,u.lang FROM santa_members m JOIN santa_users u ON u.id=m.user_id WHERE m.room_id=$1',rid)
            await c.execute('INSERT INTO santa_deleted_message_refs(id,receiver) SELECT id,receiver FROM santa_messages WHERE room_id=$1 ON CONFLICT DO NOTHING',rid)
            await c.execute('DELETE FROM santa_rooms WHERE id=$1',rid)
            return room['name'], members

    async def draw(self,rid,uid):
        async with self.pool.acquire() as c, c.transaction():
            r = await c.fetchrow('SELECT * FROM santa_rooms WHERE id=$1 FOR UPDATE',rid)
            if not r or r['owner']!=uid:
                return 'unavailable',None,None
            if r['drawn']:
                return 'locked',None,None
            members = await c.fetch('SELECT u.* FROM santa_members m JOIN santa_users u ON u.id=m.user_id WHERE m.room_id=$1',rid)
            if len(members)<3:
                return 'minimum',None,None
            lookup = {m['id']:m for m in members}
            pairs = draw_cycle(lookup)
            await c.executemany('INSERT INTO santa_pairs(room_id,giver,recipient) VALUES($1,$2,$3)',[(rid,a,b) for a,b in pairs.items()])
            await c.execute('UPDATE santa_rooms SET drawn=TRUE WHERE id=$1',rid)
            return 'draw_done',r['name'],[(lookup[a],lookup[b]) for a,b in pairs.items()]

    async def recipient(self,rid,uid):
        return await self.pool.fetchrow('SELECT u.* FROM santa_pairs p JOIN santa_users u ON u.id=p.recipient WHERE p.room_id=$1 AND p.giver=$2',rid,uid)

    async def message(self,rid,uid,direction,body):
        async with self.pool.acquire() as c, c.transaction():
            room = await c.fetchrow('SELECT name,drawn FROM santa_rooms WHERE id=$1 FOR UPDATE',rid)
            if not room:
                return 'room_deleted',None
            if not room['drawn']:
                return 'unavailable',None
            if direction=='giver':
                target = await c.fetchval('SELECT recipient FROM santa_pairs WHERE room_id=$1 AND giver=$2',rid,uid)
            elif direction=='recipient':
                target = await c.fetchval('SELECT giver FROM santa_pairs WHERE room_id=$1 AND recipient=$2',rid,uid)
            else:
                return 'unavailable',None
            if target is None:
                return 'unavailable',None
            users = await c.fetch('SELECT * FROM santa_users WHERE id=ANY($1::bigint[]) ORDER BY id FOR UPDATE',[uid,target])
            settings = await c.fetch('SELECT notifications FROM santa_members WHERE room_id=$1 AND user_id=ANY($2::bigint[]) ORDER BY user_id FOR UPDATE',rid,[uid,target])
            if len(settings)!=2 or not all(m['notifications'] for m in settings):
                return 'blocked',None
            if await c.fetchval("SELECT count(*) FROM santa_messages WHERE sender=$1 AND created_at>now()-interval '1 minute'",uid)>=5:
                return 'rate',None
            mid = await c.fetchval('INSERT INTO santa_messages(room_id,sender,receiver,direction,body) VALUES($1,$2,$3,$4,$5) RETURNING id',rid,uid,target,direction,body)
            return 'sent',(mid,room['name'],next(u for u in users if u['id']==target))

    async def message_for(self,mid,uid):
        return await self.pool.fetchrow('SELECT * FROM santa_messages WHERE id=$1 AND receiver=$2',mid,uid)

    async def report(self,mid,uid):
        async with self.pool.acquire() as c,c.transaction():
            m = await c.fetchrow('UPDATE santa_messages SET reported=TRUE WHERE id=$1 AND receiver=$2 AND NOT reported RETURNING *',mid,uid)
            if not m:
                return False
            await c.execute('INSERT INTO santa_inbox(user_id,kind,body) VALUES($1,$2,$3)',uid,'report',f"Room ID: {m['room_id']}\nMessage ID: {mid}\nSender ID: {m['sender']}\n\n{m['body']}")
            return True

    async def feedback(self,uid,body):
        async with self.pool.acquire() as c,c.transaction():
            await c.fetchval('SELECT id FROM santa_users WHERE id=$1 FOR UPDATE',uid)
            if await c.fetchval("SELECT count(*) FROM santa_inbox WHERE user_id=$1 AND kind='feedback' AND created_at>now()-interval '1 minute'",uid)>=3:
                return False
            await c.execute('INSERT INTO santa_inbox(user_id,kind,body) VALUES($1,$2,$3)',uid,'feedback',body)
            return True

    async def users(self,page):
        count = await self.pool.fetchval('SELECT count(*) FROM santa_users')
        pages = max(1,(count+9)//10)
        page = max(1,min(page,pages))
        rows = await self.pool.fetch('SELECT * FROM santa_users ORDER BY created_at DESC,id DESC LIMIT 10 OFFSET $1',(page-1)*10)
        return count,page,pages,rows

    async def admin_user(self,uid):
        return await self.pool.fetchrow('SELECT u.*,(SELECT count(*) FROM santa_members WHERE user_id=u.id) AS count FROM santa_users u WHERE id=$1',uid)

    async def inbox(self,page):
        count = await self.pool.fetchval('SELECT count(*) FROM santa_inbox')
        pages = max(1,(count+9)//10)
        page = max(1,min(page,pages))
        rows = await self.pool.fetch('SELECT i.*,u.name FROM santa_inbox i JOIN santa_users u ON u.id=i.user_id ORDER BY i.id DESC LIMIT 10 OFFSET $1',(page-1)*10)
        return page,pages,rows

    async def inbox_item(self,mid):
        return await self.pool.fetchrow('SELECT i.*,u.name FROM santa_inbox i JOIN santa_users u ON u.id=i.user_id WHERE i.id=$1',mid)

    async def stats(self):
        return await self.pool.fetchrow('''SELECT (SELECT count(*) FROM santa_users) AS users,
        (SELECT count(*) FROM santa_rooms) AS rooms,(SELECT count(*) FROM santa_rooms WHERE drawn) AS drawn,
        (SELECT count(*) FROM santa_members) AS members''')

    async def user_ids(self):
        return [r['id'] for r in await self.pool.fetch('SELECT id FROM santa_users ORDER BY id')]
