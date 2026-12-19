"""Chat-local state in the bot's existing SQLite/libSQL database."""
import json
import logging
import re
import time
from dataclasses import asdict

from goydik.adapters import training
from goydik.adapters.analytics import DELIVERY_FIELDS, install_analytics
from goydik.application.ports import StorageError
from goydik.domain.dialogue import Style
from goydik.domain.feedback import FEEDBACK_LIMIT, ReplyFeedback
from goydik.domain.gifs import MAX_SIZE, PER_CHAT
from goydik.domain.group_learning import GROUP_STYLE_OWNER
from goydik.domain.memory import DAY, KINDS, Fact, Meme, Recall, change_style, short
from goydik.domain.training import confirmed_notes

log = logging.getLogger(__name__)
ANIMATION_FIELDS = ("id", "uid", "about", "size", "mime")
DELIVERY_SQL = ", ".join(f"{key} {spec}" for key, spec in DELIVERY_FIELDS.items())

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS memories (
        id INTEGER PRIMARY KEY AUTOINCREMENT, chat INTEGER NOT NULL, owner INTEGER NOT NULL,
        kind TEXT NOT NULL, body TEXT NOT NULL, created INTEGER NOT NULL, expires INTEGER NOT NULL,
        UNIQUE(chat, owner, kind, body))""",
    "CREATE INDEX IF NOT EXISTS memory_owner ON memories(chat, owner, id DESC)",
    "CREATE UNIQUE INDEX IF NOT EXISTS group_memory_key ON memories(chat,kind) WHERE owner=0 AND kind GLOB 'группа · *'",
    "CREATE INDEX IF NOT EXISTS memory_expiry ON memories(expires) WHERE expires>0",
    """CREATE TABLE IF NOT EXISTS styles (
        chat INTEGER, owner INTEGER, data TEXT NOT NULL, PRIMARY KEY(chat, owner))""",
    """CREATE TABLE IF NOT EXISTS lore (
        id INTEGER PRIMARY KEY AUTOINCREMENT, chat INTEGER NOT NULL, name TEXT NOT NULL,
        meaning TEXT NOT NULL, occasions TEXT NOT NULL, exclusions TEXT NOT NULL,
        popularity INTEGER DEFAULT 0, last_used INTEGER DEFAULT 0, auto_updated INTEGER NOT NULL DEFAULT 0,
        UNIQUE(chat, name))""",
    """CREATE TABLE IF NOT EXISTS animations (
        chat INTEGER, uid TEXT, file_id TEXT NOT NULL, about TEXT NOT NULL, size INTEGER,
        mime TEXT, updated INTEGER NOT NULL, PRIMARY KEY(chat, uid))""",
    "CREATE INDEX IF NOT EXISTS gifs_recent ON animations(chat, updated DESC)",
    f"""CREATE TRIGGER IF NOT EXISTS limit_chat_animations AFTER INSERT ON animations
        BEGIN
            DELETE FROM animations WHERE rowid IN (
                SELECT rowid FROM animations WHERE chat=NEW.chat
                ORDER BY updated DESC,rowid DESC LIMIT -1 OFFSET {PER_CHAT}
            );
        END""",
    "CREATE INDEX IF NOT EXISTS gifs_missing_description ON animations(chat,uid) WHERE about=''",
    """CREATE TABLE IF NOT EXISTS media_cache (
        chat INTEGER, kind TEXT, uid TEXT, file_id TEXT NOT NULL, about TEXT NOT NULL, updated INTEGER NOT NULL,
        PRIMARY KEY(chat, kind, uid))""",
    "CREATE INDEX IF NOT EXISTS media_recent ON media_cache(chat,kind,updated DESC)",
    "CREATE INDEX IF NOT EXISTS media_expiry ON media_cache(updated)",
    """CREATE TRIGGER IF NOT EXISTS limit_media_cache AFTER INSERT ON media_cache
        BEGIN
            DELETE FROM media_cache WHERE rowid IN (
                SELECT rowid FROM media_cache WHERE chat=NEW.chat AND kind=NEW.kind
                ORDER BY updated DESC,rowid DESC LIMIT -1 OFFSET 256
            );
        END""",
    """CREATE TABLE IF NOT EXISTS joke_stats (
        chat INTEGER, joke INTEGER REFERENCES jokes(id) ON DELETE CASCADE,
        last_used_at INTEGER DEFAULT 0, usage_count INTEGER DEFAULT 0, positive_reactions INTEGER DEFAULT 0,
        negative_reactions INTEGER DEFAULT 0, cooldown INTEGER DEFAULT 172800, tags TEXT DEFAULT '',
        PRIMARY KEY(chat, joke))""",
    f"""CREATE TABLE IF NOT EXISTS deliveries (
        chat INTEGER, message INTEGER, joke INTEGER, meme INTEGER, fingerprint TEXT, created INTEGER, {DELIVERY_SQL},
        PRIMARY KEY(chat, message))""",
    "CREATE INDEX IF NOT EXISTS delivery_recent ON deliveries(chat, created DESC)",
    """CREATE TABLE IF NOT EXISTS votes (
        chat INTEGER, message INTEGER, actor INTEGER, score INTEGER,
        source TEXT NOT NULL DEFAULT 'reaction', PRIMARY KEY(chat, message, actor),
        FOREIGN KEY(chat, message) REFERENCES deliveries(chat, message) ON DELETE CASCADE)""",
    # This empty view passes optional inputs to a single server-side statement.
    # Only learning_examples ever stores the text. A duplicate never fires the trigger.
    """CREATE VIEW IF NOT EXISTS delivery_input(
        chat,message,joke,meme,fingerprint,created,action,intent,tone,gif_uid,elapsed_ms,retried,
        tags,author,prompt,answer,media)
        AS SELECT NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL WHERE 0""",
    """CREATE TRIGGER IF NOT EXISTS save_delivery INSTEAD OF INSERT ON delivery_input
        BEGIN
            INSERT INTO deliveries(chat,message,joke,meme,fingerprint,created,action,intent,tone,gif_uid,elapsed_ms,retried)
            VALUES(NEW.chat,NEW.message,NEW.joke,NEW.meme,NEW.fingerprint,NEW.created,NEW.action,
                   NEW.intent,NEW.tone,NEW.gif_uid,NEW.elapsed_ms,NEW.retried);
            INSERT INTO learning_examples(chat,message,author,created,prompt,answer,media,action,intent,tone,
                                          joke,meme,elapsed_ms)
            SELECT NEW.chat,NEW.message,NEW.author,NEW.created,NEW.prompt,NEW.answer,NEW.media,NEW.action,
                   NEW.intent,NEW.tone,NEW.joke,nullif(NEW.meme,0),NEW.elapsed_ms
            WHERE NEW.author IS NOT NULL;
            INSERT INTO joke_stats(chat,joke,last_used_at,usage_count,tags)
            SELECT NEW.chat,NEW.joke,NEW.created,1,NEW.tags
            WHERE NEW.joke>0 AND EXISTS(SELECT 1 FROM jokes WHERE id=NEW.joke)
            ON CONFLICT(chat,joke) DO UPDATE SET last_used_at=excluded.last_used_at,
                usage_count=usage_count+1,tags=excluded.tags;
            UPDATE lore SET popularity=popularity+1,last_used=NEW.created WHERE chat=NEW.chat AND id=NEW.meme;
        END""",
)


def install(db):
    # Avoid dozens of redundant network round trips inside BEGIN IMMEDIATE on warm starts.
    existing = {row[0] for row in db.execute("SELECT name FROM sqlite_schema").fetchall()}
    if "save_batch" in existing:
        db.execute("DROP TRIGGER save_batch")
    if "learning_examples" in existing and not any(
        row[1] == "batch_id" for row in db.execute("PRAGMA table_info(learning_examples)").fetchall()
    ):
        db.execute("ALTER TABLE learning_examples ADD COLUMN batch_id INTEGER")
    for sql in (*SCHEMA, *training.SCHEMA):
        name = re.search(r"IF NOT EXISTS (\w+)", sql)
        if not name or name[1] not in existing:
            db.execute(sql)
    if not any(row[1] == "source" for row in db.execute("PRAGMA table_info(votes)").fetchall()):
        db.execute("ALTER TABLE votes ADD COLUMN source TEXT NOT NULL DEFAULT 'reaction'")
    if "lore" in existing and not any(row[1] == "auto_updated" for row in db.execute("PRAGMA table_info(lore)").fetchall()):
        db.execute("ALTER TABLE lore ADD COLUMN auto_updated INTEGER NOT NULL DEFAULT 0")
    if not any(row[1] == "stats" for row in db.execute("PRAGMA table_info(learned_batches)").fetchall()):
        db.execute("ALTER TABLE learned_batches ADD COLUMN stats TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS learning_pending ON learning_examples(chat,id) WHERE batch_id IS NULL")
    # Keep the existing public view name pointing at the current export schema.
    view = db.execute("SELECT sql FROM sqlite_schema WHERE type='view' AND name='learning_data'").fetchone()
    if not view or "e.batch_id" not in view[0]:
        db.execute("DROP VIEW IF EXISTS learning_data")
        db.execute("""CREATE VIEW learning_data AS SELECT v.*,e.batch_id FROM learning_data_v3 v
                      JOIN learning_examples e ON e.id=v.id""")
    install_analytics(db)


class StateStore:
    def __init__(self, database, clock=time.time):
        self.connection = database.connection
        self.autocommit_returning = database.autocommit_returning
        self.idempotent_returning = database.idempotent_returning
        self.cleanup = database.cleanup
        self.clock = clock

    def groups(self):
        with self.connection() as db:
            rows = db.execute("""SELECT chat FROM deliveries WHERE chat<0
                UNION SELECT chat FROM animations WHERE chat<0
                UNION SELECT chat FROM styles WHERE chat<0
                UNION SELECT chat FROM group_humor WHERE chat<0
                UNION SELECT chat FROM lore WHERE chat<0
                UNION SELECT chat FROM memories WHERE chat<0
                UNION SELECT chat FROM learning_examples WHERE chat<0
                ORDER BY chat LIMIT 50""").fetchall()
        return [row[0] for row in rows]

    def add_fact(self, chat, owner, kind, body):
        now = int(self.clock())
        ttl = KINDS[kind]
        with self.connection(write=True) as db:
            db.execute("DELETE FROM memories WHERE expires > 0 AND expires <= ?", (now,))
            return db.execute("""
                INSERT INTO memories(chat, owner, kind, body, created, expires) VALUES (?,?,?,?,?,?)
                ON CONFLICT(chat,owner,kind,body) DO UPDATE SET created=excluded.created, expires=excluded.expires
                RETURNING id
            """, (chat, owner, kind, short(body), now, now + ttl if ttl else 0)).fetchone()[0]

    def facts(self, chat, owner, page=0):
        with self.connection() as db:
            rows = db.execute("""
                SELECT id,kind,body,created,expires FROM memories WHERE chat=? AND owner=?
                AND (expires=0 OR expires>?) ORDER BY id DESC LIMIT 9 OFFSET ?
            """, (chat, owner, int(self.clock()), page * 8)).fetchall()
        return [Fact(*row) for row in rows]

    def forget(self, chat, owner, item=None, *, promise=False):
        with self.connection(write=True) as db:
            if item is not None:
                return bool(db.execute("""DELETE FROM memories WHERE chat=? AND owner=? AND id=?
                                       AND (?=0 OR kind='обещание') RETURNING id""",
                                       (chat, owner, item, int(promise))).fetchall())
            db.execute("DELETE FROM learning_reactions WHERE chat=? AND actor=?", (chat, owner))
            db.execute("DELETE FROM reply_feedback WHERE chat=? AND actor=?", (chat, owner))
            db.execute("DELETE FROM learning_examples WHERE chat=? AND author=?", (chat, owner))
            if chat == owner:
                db.execute("DELETE FROM media_cache WHERE chat=?", (chat,))
            # Remove the contribution of still-attributable votes before erasing them.
            db.execute("""
                WITH revoked AS (
                    SELECT d.joke,sum(v.score>0) AS up,sum(v.score<0) AS down
                    FROM votes v JOIN deliveries d ON d.chat=v.chat AND d.message=v.message
                    WHERE v.chat=? AND v.actor=? AND d.joke>0 GROUP BY d.joke)
                UPDATE joke_stats SET
                    positive_reactions=max(0,positive_reactions-revoked.up),
                    negative_reactions=max(0,negative_reactions-revoked.down)
                FROM revoked WHERE joke_stats.chat=? AND joke_stats.joke=revoked.joke
            """, (chat, owner, chat))
            db.execute("""
                WITH revoked AS (
                    SELECT d.meme,sum(v.score) AS score
                    FROM votes v JOIN deliveries d ON d.chat=v.chat AND d.message=v.message
                    WHERE v.chat=? AND v.actor=? AND d.meme>0 GROUP BY d.meme)
                UPDATE lore SET popularity=popularity-revoked.score FROM revoked
                WHERE lore.chat=? AND lore.id=revoked.meme
            """, (chat, owner, chat))
            for table, field in (("memories", "owner"), ("styles", "owner"), ("votes", "actor")):
                db.execute(f"DELETE FROM {table} WHERE chat=? AND {field}=?", (chat, owner))
            return True

    def style(self, chat, owner, key=None, value=None):
        with self.connection(write=key is not None) as db:
            row = db.execute("SELECT data FROM styles WHERE chat=? AND owner=?", (chat, owner)).fetchone()
            style = Style(**json.loads(row[0])) if row else Style()
            if key is not None:
                style = change_style(style, key, value)
                db.execute("INSERT OR REPLACE INTO styles VALUES (?,?,?)", (chat, owner, json.dumps(asdict(style))))
            return style

    def add_meme(self, chat, name, meaning, when, avoid):
        with self.connection(write=True) as db:
            return db.execute("""
                INSERT INTO lore(chat,name,meaning,occasions,exclusions) VALUES (?,?,?,?,?)
                ON CONFLICT(chat,name) DO UPDATE SET meaning=excluded.meaning,
                  occasions=excluded.occasions, exclusions=excluded.exclusions, auto_updated=0 RETURNING id
            """, (chat, short(name, 48).casefold(), short(meaning, 120), short(when, 80), short(avoid, 80))).fetchone()[0]

    def delete_meme(self, chat, item):
        with self.connection(write=True) as db:
            return bool(db.execute("DELETE FROM lore WHERE chat=? AND id=? RETURNING id", (chat, item)).fetchall())

    def memes(self, chat, page=0):
        with self.connection() as db:
            rows = db.execute("""
                SELECT id,name,meaning,occasions,exclusions,popularity,last_used FROM lore
                WHERE chat=? ORDER BY popularity DESC,id DESC LIMIT 7 OFFSET ?
            """, (chat, page * 6)).fetchall()
        return [Meme(*row) for row in rows]

    def recall(self, chat, owner):
        now = int(self.clock())
        # One round trip even for a remote database. Owner zero means no known participant.
        with self.connection() as db:
            rows = db.execute("""
                SELECT 'style',data,NULL,NULL,NULL,NULL,NULL,NULL FROM (
                    SELECT data FROM styles WHERE chat=? AND owner IN (0,?) ORDER BY owner ASC LIMIT 1)
                UNION ALL SELECT 'group_style',data,NULL,NULL,NULL,NULL,NULL,NULL
                    FROM styles WHERE chat=? AND owner=?
                UNION ALL SELECT 'group_fact',kind,body,NULL,NULL,NULL,NULL,NULL FROM (
                    SELECT kind,body FROM memories WHERE chat=? AND owner=0 AND kind LIKE 'группа · %'
                    AND expires>? ORDER BY created DESC LIMIT 40)
                UNION ALL SELECT 'fact',id,kind,body,created,expires,NULL,NULL FROM (
                    SELECT * FROM memories WHERE chat=? AND owner=? AND owner>0 AND (expires=0 OR expires>?)
                    ORDER BY created DESC LIMIT 50)
                UNION ALL SELECT 'meme',id,name,meaning,occasions,exclusions,popularity,last_used FROM (
                    SELECT * FROM lore WHERE chat=? ORDER BY popularity DESC,id DESC LIMIT 100)
                UNION ALL SELECT 'idea',fingerprint,NULL,NULL,NULL,NULL,NULL,NULL FROM (
                    SELECT fingerprint FROM deliveries WHERE chat=? AND created>? AND fingerprint!=''
                    ORDER BY created DESC LIMIT 40)
                UNION ALL SELECT 'learned',notes,NULL,NULL,NULL,NULL,NULL,NULL FROM (
                    SELECT notes FROM learned_batches WHERE chat=? AND notes!='[]' ORDER BY id DESC LIMIT 100)
                UNION ALL SELECT 'humor',topic,phrase,occasion,note,NULL,NULL,NULL FROM (
                    SELECT topic,phrase,occasion,note FROM group_humor WHERE chat=? ORDER BY updated DESC LIMIT 40)
                UNION ALL SELECT 'rating',intent,action,tone,gif_uid,score,NULL,NULL FROM (
                    SELECT d.intent,d.action,d.tone,d.gif_uid,sum(v.score) AS score
                    FROM deliveries d JOIN votes v USING(chat,message)
                    WHERE d.chat=? AND (d.chat<0 OR d.created>=?) AND d.action IN ('reply','gif','sticker')
                    GROUP BY d.chat,d.message HAVING sum(v.score)!=0 ORDER BY d.created DESC,d.message DESC LIMIT ?)
            """, (chat, owner, chat, GROUP_STYLE_OWNER, chat, now, chat, owner, now, chat, chat, now - 7 * DAY, chat,
                  chat, chat, now - 30 * DAY, FEEDBACK_LIMIT)).fetchall()
        result = Recall()
        batches = []
        for kind, *data in rows:
            if kind == "style":
                result.style = Style(**json.loads(data[0]))
            elif kind == "group_style":
                result.group_style = json.loads(data[0])
            elif kind == "group_fact":
                result.group_facts.append((data[0].removeprefix("группа · "), data[1]))
            elif kind == "fact":
                result.facts.append(Fact(*data[:5]))
            elif kind == "meme":
                result.memes.append(Meme(*data))
            elif kind == "learned":
                batches.append(json.loads(data[0]))
            elif kind == "humor":
                result.learned.append(dict(kind="humor", topic=data[0] or None, phrase=data[1],
                                           keywords=data[2], note=data[3]))
            elif kind == "rating":
                result.feedback.add(*data[:5])
            else:
                result.fingerprints.add(data[0])
        result.learned.extend(confirmed_notes(batches))
        return result

    def cached(self, chat, kind, uid):
        with self.connection() as db:
            return db.execute("""SELECT file_id,about,updated FROM media_cache
                WHERE chat=? AND kind=? AND uid=? AND updated>=?""",
                              (chat, kind, uid, int(self.clock()) - 30 * DAY)).fetchone()

    def cache(self, chat, kind, uid, file_id, about=""):
        now = int(self.clock())
        self.idempotent_returning("media_cache", """
            INSERT OR REPLACE INTO media_cache VALUES (?,?,?,?,?,?) RETURNING 1
        """, (chat, kind, uid, file_id, about[:300], now))
        self.cleanup(now)

    def evict(self, chat, kind, uid):
        with self.connection(write=True) as db:
            db.execute(
                "DELETE FROM media_cache WHERE chat=? AND kind=? AND uid=?", (chat, kind, uid))

    def undescribed_animations(self, after=None, limit=20):
        cursor = "AND (chat,uid)>(?,?)" if after is not None else ""
        params = (MAX_SIZE, *(after or ()), limit)
        with self.connection() as db:
            rows = db.execute(f"""SELECT chat,file_id,uid,about,size,mime FROM animations
                WHERE about='' AND (size IS NULL OR size<=?) {cursor}
                ORDER BY chat,uid LIMIT ?""", params).fetchall()
        return [(chat, dict(zip(ANIMATION_FIELDS, values))) for chat, *values in rows]

    def animations(self, chat):
        with self.connection() as db:
            rows = db.execute("""
                SELECT file_id,uid,about,size,mime FROM animations WHERE chat=? ORDER BY updated DESC,rowid DESC LIMIT ?
            """, (chat, PER_CHAT)).fetchall()
        return [dict(zip(ANIMATION_FIELDS, row)) for row in reversed(rows)]

    def save_animation(self, chat, gif, *, generated=False):
        # The insert trigger enforces the limit in the same statement. No remote
        # transaction spans requests, even for an entirely new animation.
        update = ("about=CASE WHEN animations.about='' THEN excluded.about ELSE animations.about END"
                  if generated else """
                    file_id=excluded.file_id, updated=excluded.updated, size=excluded.size, mime=excluded.mime,
                    about=CASE WHEN excluded.about='' THEN animations.about ELSE excluded.about END""")
        rows = self.autocommit_returning(f"""
            INSERT INTO animations(chat,uid,file_id,about,size,mime,updated) VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(chat,uid) DO UPDATE SET {update}
            RETURNING file_id,uid,about,size,mime
        """, (chat, gif["uid"], gif["id"], gif["about"][:300], gif.get("size"), gif.get("mime"),
              int(self.clock() * 1000000)))
        if not rows:
            raise StorageError("Animation write returned no row")
        return dict(zip(ANIMATION_FIELDS, rows[0]))

    def fill_animation(self, chat, uid, about):
        # A concurrent admin edit, file_id refresh or deletion wins, including
        # when the previous attempt committed but the client lost its response.
        rows = self.autocommit_returning("""
            UPDATE animations SET about=CASE WHEN about='' THEN ? ELSE about END,
                updated=CASE WHEN about='' THEN ? ELSE updated END
            WHERE chat=? AND uid=? RETURNING file_id,uid,about,size,mime
        """, (about[:300], int(self.clock() * 1000000), chat, uid))
        return dict(zip(ANIMATION_FIELDS, rows[0])) if rows else None

    def remove_animation(self, chat, uid):
        with self.connection(write=True) as db:
            db.execute("DELETE FROM animations WHERE chat=? AND uid=?", (chat, uid))

    def record(self, chat, message, joke, meme, fingerprint, tags, *, action="reply", intent="",
               tone="", uid="", elapsed_ms=None, retried=False, example=None, created=None):
        now = int(self.clock()) if created is None else created
        eligible = example and chat < 0 and message > 0 and action in {"reply", "gif", "sticker"}
        if not eligible:
            reason = "private" if chat >= 0 else "no_sent_message" if message <= 0 else "ineligible"
            log.info("db.skip learning_examples reason=%s action=%s message=%s", reason, action, message)
        content = (example.author, example.prompt, example.answer, example.media) if eligible else (None,) * 4
        # The unique key guards all side effects, even if the previous response was lost.
        rows = self.idempotent_returning("delivery", """
            INSERT INTO delivery_input
            SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?,
                   CASE WHEN NOT EXISTS(SELECT 1 FROM learning_examples WHERE chat=? AND message=?) THEN ? END,
                   ?,?,?
            WHERE NOT EXISTS(SELECT 1 FROM deliveries WHERE chat=? AND message=?)
            RETURNING author IS NOT NULL
        """, (chat, message, joke, meme, fingerprint, now, action, intent, tone, uid, elapsed_ms,
              int(retried), tags, chat, message, *content, chat, message))
        if not rows:
            log.info("db.skip deliveries.INSERT=0 reason=duplicate message=%s", message)
            return
        log.info("db.delivery deliveries.INSERT=1 learning_examples.INSERT=%s message=%s action=%s "
                 "intent=%s joke=%s meme=%s retried=%s elapsed_ms=%s",
                 rows[0][0], message, action, intent, joke or 0, meme or 0, int(retried), elapsed_ms)
        self.cleanup(now)

    def reaction_counts(self, chat, message, counts, changed, seq):
        with self.connection() as db:
            if not db.execute("SELECT 1 FROM learning_examples WHERE chat=? AND message=?",
                              (chat, message)).fetchone():
                log.info("db.skip learning_reaction_counts reason=no_pending_example message=%s", message)
                return False
        with self.connection(write=True) as db:
            return training.save_counts(db, chat, message, counts, changed, seq)

    def record_reply_feedback(self, chat, message, actor, reply_id, feedback: ReplyFeedback | None, changed, seq):
        if chat >= 0 or message <= 0 or actor <= 0 or reply_id <= 0:
            return False
        cutoff = int(self.clock()) - 30 * DAY
        with self.connection(write=True) as db:
            # A neutral edit retracts only the vote inferred from that exact reply.
            # An edit of an older reply must never override a newer opinion.
            kind, score = (feedback.kind, feedback.score) if feedback else ("", 0)
            accepted = db.execute("""
                INSERT INTO reply_feedback(chat,message,actor,reply_id,kind,score,changed,seq)
                SELECT ?,?,?,?,?,?,?,? WHERE (
                    EXISTS(SELECT 1 FROM deliveries WHERE chat=? AND message=? AND (chat<0 OR created>=?)
                        AND action IN ('reply','gif','sticker'))
                    OR EXISTS(SELECT 1 FROM learning_examples WHERE chat=? AND message=?))
                AND (?!=0 OR EXISTS(SELECT 1 FROM reply_feedback
                    WHERE chat=? AND message=? AND actor=? AND reply_id=?))
                ON CONFLICT(chat,message,actor) DO UPDATE SET reply_id=excluded.reply_id,
                    kind=excluded.kind,score=excluded.score,changed=excluded.changed,seq=excluded.seq
                WHERE (excluded.reply_id,excluded.changed,excluded.seq)>=(reply_id,changed,seq)
                RETURNING score
            """, (chat, message, actor, reply_id, kind, score, changed, seq,
                  chat, message, cutoff, chat, message, score, chat, message, actor, reply_id)).fetchall()
            if not accepted:
                log.info("db.skip reply_feedback reason=unmatched_or_stale message=%s", message)
                return False
            self._apply_vote(db, chat, message, actor, None, cutoff)
            return True

    def vote(self, chat, message, actor, score, *, emojis=None, changed=None, seq=0):
        if message <= 0:
            return
        now = int(self.clock())
        with self.connection() as db:
            live, archived = db.execute("""
                SELECT EXISTS(SELECT 1 FROM deliveries WHERE chat=? AND message=? AND (chat<0 OR created>=?)),
                       EXISTS(SELECT 1 FROM learning_examples WHERE chat=? AND message=?)
            """, (chat, message, now - 30 * DAY, chat, message)).fetchone()
        if not (live or archived):
            log.info("db.skip votes learning_reactions reason=no_delivery_or_example message=%s", message)
            return False
        if not archived:
            log.info("db.skip learning_reactions reason=no_pending_example message=%s", message)
        if not live:
            log.info("db.skip votes reason=no_live_delivery message=%s", message)
        with self.connection(write=True) as db:
            if archived:
                if emojis is None:
                    emojis = ["👍" if score > 0 else "👎"] if score else []
                if not training.save_reaction(db, chat, message, actor, score, emojis, changed or now, seq):
                    # The batch may have finished between the read and BEGIN. A live
                    # delivery can still receive a vote even if its example is gone.
                    pending = db.execute("SELECT 1 FROM learning_examples WHERE chat=? AND message=?",
                                         (chat, message)).fetchone()
                    if pending or not live:
                        log.info("db.skip learning_reactions reason=stale_or_removed message=%s", message)
                        return False
                    log.info("db.skip learning_reactions reason=batch_completed message=%s", message)
            if not live:
                return archived
            self._apply_vote(db, chat, message, actor, score, now - 30 * DAY)
            return True

    @staticmethod
    def _apply_vote(db, chat, message, actor, reaction, cutoff):
        # None means only the text changed. Explicit +/- emoji takes precedence.
        row = db.execute("""
            SELECT d.joke,d.meme,coalesce(v.score,0),v.source,coalesce(t.score,0)
            FROM deliveries d LEFT JOIN votes v ON d.chat=v.chat AND d.message=v.message AND v.actor=?
            LEFT JOIN reply_feedback t ON t.chat=d.chat AND t.message=d.message AND t.actor=?
            WHERE d.chat=? AND d.message=? AND (d.chat<0 OR d.created>=?)
        """, (actor, actor, chat, message, cutoff)).fetchone()
        if not row:
            return
        joke, meme, old, previous_source, inferred = row
        if reaction is None and previous_source == "reaction":
            return
        score = reaction or inferred
        source = "reaction" if reaction else "reply"
        if score == old and (not score or source == previous_source):
            return
        if score:
            db.execute("""INSERT OR REPLACE INTO votes(chat,message,actor,score,source)
                          VALUES (?,?,?,?,?)""", (chat, message, actor, score, source))
        else:
            db.execute("DELETE FROM votes WHERE chat=? AND message=? AND actor=?", (chat, message, actor))
        if old == score:
            return
        if joke:
            db.execute("""UPDATE joke_stats SET positive_reactions=max(0,positive_reactions+?),
                negative_reactions=max(0,negative_reactions+?) WHERE chat=? AND joke=?""",
                       (int(score > 0) - int(old > 0), int(score < 0) - int(old < 0), chat, joke))
        if meme:
            db.execute("UPDATE lore SET popularity=popularity+? WHERE chat=? AND id=?",
                       (score - old, chat, meme))
