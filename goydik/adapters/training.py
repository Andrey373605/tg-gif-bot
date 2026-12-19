"""Durable examples are independent of the short-lived online statistics."""
import json
import time

from goydik.domain.feedback import FEEDBACK_LIMIT, MIN_RATED
from goydik.domain.group_learning import GROUP_STYLE_OWNER
from goydik.domain.memory import DAY

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS group_humor (
        chat INTEGER NOT NULL, topic INTEGER NOT NULL, phrase TEXT NOT NULL,
        occasion TEXT NOT NULL, note TEXT NOT NULL, updated INTEGER NOT NULL,
        PRIMARY KEY(chat,topic,phrase))""",
    """CREATE TABLE IF NOT EXISTS learning_examples (
        id INTEGER PRIMARY KEY AUTOINCREMENT, chat INTEGER NOT NULL, message INTEGER NOT NULL,
        author INTEGER NOT NULL, created INTEGER NOT NULL, prompt TEXT NOT NULL, answer TEXT NOT NULL,
        media TEXT NOT NULL, action TEXT NOT NULL, intent TEXT NOT NULL, tone TEXT NOT NULL,
        joke INTEGER, meme INTEGER, elapsed_ms INTEGER, batch_id INTEGER, UNIQUE(chat,message))""",
    "CREATE INDEX IF NOT EXISTS learning_author ON learning_examples(chat,author)",
    "CREATE INDEX IF NOT EXISTS learning_created ON learning_examples(created)",
    "CREATE INDEX IF NOT EXISTS learning_by_chat ON learning_examples(chat,id)",
    """CREATE TABLE IF NOT EXISTS learned_batches (
        id INTEGER PRIMARY KEY AUTOINCREMENT, chat INTEGER NOT NULL, created INTEGER NOT NULL,
        source_count INTEGER NOT NULL, notes TEXT NOT NULL, stats TEXT)""",
    "CREATE INDEX IF NOT EXISTS learned_by_chat ON learned_batches(chat,id DESC)",
    """CREATE VIEW IF NOT EXISTS learned_notes AS
        SELECT b.id AS batch_id,b.chat,b.created,b.source_count,
               json_extract(n.value,'$.kind') AS kind,json_extract(n.value,'$.keywords') AS keywords,
               json_extract(n.value,'$.note') AS note FROM learned_batches b,json_each(b.notes) n""",
    """CREATE VIEW IF NOT EXISTS learning_feedback AS
        SELECT d.chat,d.message,d.created,d.action,d.intent,d.tone,d.joke,
               sum(v.source='reaction') AS emoji_votes,sum(v.source='reply') AS text_votes,
               sum(v.score>0) AS positive,sum(v.score<0) AS negative,sum(v.score) AS balance,
               CASE WHEN sum(v.score)>0 THEN 1 WHEN sum(v.score)<0 THEN -1 ELSE 0 END AS direction
        FROM deliveries d JOIN votes v USING(chat,message) GROUP BY d.chat,d.message""",
    """CREATE VIEW IF NOT EXISTS batch_input(chat,created,ids,notes,stats)
        AS SELECT NULL,NULL,NULL,NULL,NULL WHERE 0""",
    # One statement commits the result and moves exactly these examples out of the
    # pending queue. Keep raw examples and their live reactions even for empty results.
    """CREATE TRIGGER IF NOT EXISTS archive_batch INSTEAD OF INSERT ON batch_input
        BEGIN
            INSERT INTO learned_batches(chat,created,source_count,notes,stats)
            VALUES(NEW.chat,NEW.created,json_array_length(NEW.ids),NEW.notes,NEW.stats);
            UPDATE learning_examples SET batch_id=last_insert_rowid()
            WHERE chat=NEW.chat AND batch_id IS NULL AND id IN (SELECT value FROM json_each(NEW.ids));
            SELECT CASE WHEN changes()!=json_array_length(NEW.ids) THEN RAISE(ABORT,'Batch changed') END;
        END""",
    """CREATE TABLE IF NOT EXISTS learning_reactions (
        chat INTEGER, message INTEGER, actor INTEGER, emojis TEXT NOT NULL, score INTEGER NOT NULL,
        changed INTEGER NOT NULL, seq INTEGER NOT NULL, PRIMARY KEY(chat,message,actor),
        FOREIGN KEY(chat,message) REFERENCES learning_examples(chat,message) ON DELETE CASCADE)""",
    "CREATE INDEX IF NOT EXISTS learning_actor ON learning_reactions(chat,actor)",
    """CREATE TABLE IF NOT EXISTS learning_reaction_counts (
        chat INTEGER, message INTEGER, items TEXT NOT NULL, changed INTEGER NOT NULL, seq INTEGER NOT NULL,
        PRIMARY KEY(chat,message), FOREIGN KEY(chat,message) REFERENCES learning_examples(chat,message)
        ON DELETE CASCADE)""",
    # Keep one compact text signal while either the delivery or the queued example
    # exists. Both can outlive the other. The actual reply text is never copied here.
    """CREATE TABLE IF NOT EXISTS reply_feedback (
        chat INTEGER NOT NULL, message INTEGER NOT NULL, actor INTEGER NOT NULL,
        reply_id INTEGER NOT NULL, kind TEXT NOT NULL, score INTEGER NOT NULL,
        changed INTEGER NOT NULL, seq INTEGER NOT NULL, PRIMARY KEY(chat,message,actor))""",
    "CREATE INDEX IF NOT EXISTS reply_feedback_actor ON reply_feedback(chat,actor)",
    """CREATE TRIGGER IF NOT EXISTS expire_delivery_feedback AFTER DELETE ON deliveries
        WHEN NOT EXISTS (SELECT 1 FROM learning_examples WHERE chat=OLD.chat AND message=OLD.message)
        BEGIN DELETE FROM reply_feedback WHERE chat=OLD.chat AND message=OLD.message; END""",
    """CREATE TRIGGER IF NOT EXISTS expire_example_feedback AFTER DELETE ON learning_examples
        WHEN NOT EXISTS (SELECT 1 FROM deliveries WHERE chat=OLD.chat AND message=OLD.message)
        BEGIN DELETE FROM reply_feedback WHERE chat=OLD.chat AND message=OLD.message; END""",
    """CREATE VIEW IF NOT EXISTS learning_data_v3 AS
        SELECT e.id, e.created, e.prompt, e.answer, e.media, e.action, e.intent, e.tone,
               e.joke, e.meme, e.elapsed_ms,
               coalesce(nullif(a.items,'[]'), (
                   SELECT json_group_array(json(item)) FROM (
                       SELECT json_object('source',CASE WHEN r.score=0 AND t.score!=0 THEN 'reply' ELSE 'reaction' END,
                           'emojis',json(r.emojis),'score',coalesce(nullif(r.score,0),t.score,0),
                           'changed',max(r.changed,coalesce(t.changed,0)),
                           'reply_kind',nullif(t.kind,''),'reply_score',nullif(t.score,0)) AS item
                       FROM learning_reactions r LEFT JOIN reply_feedback t USING(chat,message,actor)
                       WHERE r.chat=e.chat AND r.message=e.message AND r.emojis!='[]' AND a.items IS NULL
                       UNION ALL
                       SELECT json_object('source','reply','emojis',json('[]'),'score',t.score,
                           'changed',t.changed,'reply_kind',t.kind,'reply_score',t.score)
                       FROM reply_feedback t WHERE t.chat=e.chat AND t.message=e.message AND t.score!=0
                           AND (a.items IS NOT NULL OR NOT EXISTS (
                               SELECT 1 FROM learning_reactions r WHERE r.chat=t.chat AND r.message=t.message
                               AND r.actor=t.actor AND r.emojis!='[]'))
                   )
               )) AS reactions
        FROM learning_examples e LEFT JOIN learning_reaction_counts a USING(chat,message)""",
)


def save_reaction(db, chat, message, actor, score, emojis, changed, seq):
    # An empty set records the update order, so an older event cannot undo removal.
    return db.execute("""
        INSERT INTO learning_reactions(chat,message,actor,emojis,score,changed,seq)
        SELECT ?,?,?,?,?,?,? WHERE EXISTS (
            SELECT 1 FROM learning_examples WHERE chat=? AND message=?)
        ON CONFLICT(chat,message,actor) DO UPDATE SET emojis=excluded.emojis,
            score=excluded.score, changed=excluded.changed, seq=excluded.seq
        WHERE (excluded.changed,excluded.seq)>=(changed,seq) RETURNING score
    """, (chat, message, actor, json.dumps(sorted(emojis), ensure_ascii=False), score, changed, seq,
          chat, message)).fetchall()


def save_counts(db, chat, message, counts, changed, seq):
    return bool(db.execute("""
        INSERT INTO learning_reaction_counts(chat,message,items,changed,seq)
        SELECT ?,?,?,?,? WHERE EXISTS (
            SELECT 1 FROM learning_examples WHERE chat=? AND message=?)
        ON CONFLICT(chat,message) DO UPDATE SET items=excluded.items,changed=excluded.changed,seq=excluded.seq
        WHERE (excluded.changed,excluded.seq)>=(changed,seq) RETURNING message
    """, (chat,message,json.dumps(counts, ensure_ascii=False),changed,seq,chat,message)).fetchall())


class TrainingStore:
    def __init__(self, database, clock=time.time):
        self.connection = database.connection
        self.idempotent_returning = database.idempotent_returning
        self.clock = clock

    def save_group_jokes(self, chat, notes):
        with self.connection(write=True) as db:
            self._write_jokes(db, chat, notes)

    def _write_jokes(self, db, chat, notes):
        for item in notes:
            db.execute("""INSERT INTO group_humor(chat,topic,phrase,occasion,note,updated)
                VALUES(?,?,?,?,?,?) ON CONFLICT(chat,topic,phrase) DO UPDATE SET
                occasion=excluded.occasion,note=excluded.note,updated=excluded.updated""",
                       (chat, item["topic"] or 0, item["phrase"], item["when"], item["note"], int(self.clock())))
        db.execute("""DELETE FROM group_humor WHERE rowid IN (
            SELECT rowid FROM group_humor WHERE chat=? ORDER BY updated DESC,rowid DESC LIMIT -1 OFFSET 40)""",
                   (chat,))

    def group_knowledge(self, chat):
        """Only automatic observations from this group, never personal records."""
        with self.connection() as db:
            rows = db.execute("""
                SELECT 'style',data,NULL FROM styles WHERE chat=? AND owner=?
                UNION ALL SELECT 'memory',kind,body FROM (
                    SELECT kind,body FROM memories WHERE chat=? AND owner=0 AND kind GLOB 'группа · *'
                    AND expires>? ORDER BY created DESC LIMIT 12)
                UNION ALL SELECT 'lore',name,meaning FROM (
                    SELECT name,meaning FROM lore WHERE chat=? AND auto_updated>0 ORDER BY auto_updated DESC LIMIT 12)
            """, (chat, GROUP_STYLE_OWNER, chat, int(self.clock()), chat)).fetchall()
        known = {}
        for kind, key, value in rows:
            if kind == "style":
                known[kind] = json.loads(key)
            else:
                known.setdefault(kind, {})[key.removeprefix("группа · ")] = value
        return known

    def save_insights(self, chat, items):
        if chat >= 0:
            raise ValueError("Group chat required")
        now = int(self.clock())
        counts = dict(memory=0, style=0, humor=0, lore=0)
        jokes, style = [], {}
        with self.connection(write=True) as db:
            for item in items:
                kind, key, meaning, when = (item[k] for k in ("kind", "key", "meaning", "when"))
                if kind == "humor":
                    jokes.append(dict(topic=item["topic"], phrase=key, when=when,
                                      note=f"«{key}» — {meaning}. Уместно, когда {when}"))
                elif kind == "style":
                    style[key] = meaning
                elif kind == "memory":
                    db.execute("""INSERT INTO memories(chat,owner,kind,body,created,expires)
                        VALUES(?,0,?,?,?,?) ON CONFLICT DO UPDATE SET
                        body=excluded.body,created=excluded.created,expires=excluded.expires""",
                               (chat, "группа · " + key, meaning, now, now + 60 * DAY))
                elif kind == "lore":
                    saved = db.execute("""INSERT INTO lore(chat,name,meaning,occasions,exclusions,auto_updated)
                        VALUES(?,?,?,?,'серьёзный разговор',?) ON CONFLICT(chat,name) DO UPDATE SET
                        meaning=excluded.meaning,occasions=excluded.occasions,auto_updated=excluded.auto_updated
                        WHERE lore.auto_updated>0 RETURNING id""", (chat, key, meaning, when, now)).fetchone()
                    if not saved:
                        continue
                else:
                    raise ValueError("Unknown observation")
                counts[kind] += 1
            if jokes:
                self._write_jokes(db, chat, jokes)
            if style:
                db.execute("""INSERT INTO styles(chat,owner,data) VALUES(?,?,?)
                    ON CONFLICT(chat,owner) DO UPDATE SET data=json_patch(styles.data,excluded.data)""",
                           (chat, GROUP_STYLE_OWNER, json.dumps(style, ensure_ascii=False)))
            if counts["lore"]:
                db.execute("""DELETE FROM lore WHERE id IN (SELECT id FROM lore WHERE chat=? AND auto_updated>0
                    ORDER BY popularity DESC,auto_updated DESC,id DESC LIMIT -1 OFFSET 80)""", (chat,))
            if counts["memory"]:
                db.execute("""DELETE FROM memories WHERE id IN (SELECT id FROM memories
                    WHERE chat=? AND owner=0 AND kind GLOB 'группа · *'
                    ORDER BY created DESC,id DESC LIMIT -1 OFFSET 40)""", (chat,))
        return counts

    def pending_batch(self, size, min_age, *, limit=None):
        cutoff = int(self.clock()) - min_age
        with self.connection() as db:
            rows = db.execute("""
                WITH candidate AS (
                    SELECT chat FROM learning_examples WHERE batch_id IS NULL AND created<=?
                    GROUP BY chat HAVING count(*)>=?
                    ORDER BY min(id) LIMIT 1
                )
                SELECT v.id,e.chat,v.prompt,v.answer,v.media,v.action,v.reactions,v.intent,v.tone
                FROM learning_examples e JOIN candidate c ON e.chat=c.chat JOIN learning_data_v3 v ON v.id=e.id
                WHERE e.batch_id IS NULL AND e.created<=? ORDER BY e.id LIMIT ?
            """, (cutoff, size, cutoff, limit or size)).fetchall()
            if not rows:
                return None
            # Recompute after late votes or edits. Do not send old chat text a second time.
            history = db.execute("""
                WITH rated AS (
                    SELECT e.intent,e.action,e.tone,sum(v.score) AS score
                    FROM learning_examples e JOIN votes v USING(chat,message)
                    WHERE e.chat=? AND e.batch_id IS NOT NULL
                    GROUP BY e.id HAVING sum(v.score)!=0 ORDER BY e.id DESC LIMIT ?)
                SELECT intent,action,tone,sum(score>0),sum(score<0)
                FROM rated GROUP BY intent,action,tone HAVING count(*)>=?
            """, (rows[0][1], FEEDBACK_LIMIT, MIN_RATED)).fetchall()
        prior = {(intent, action, tone): dict(approved=up, disapproved=down)
                 for intent, action, tone, up, down in history}
        turns = []
        for _, _, prompt, answer, media, action, reactions, intent, tone in rows:
            signals = json.loads(reactions or "[]")
            score = sum(r["score"] * r.get("count", 1) for r in signals)
            turn = dict(prompt=prompt[:700], answer=answer[:700], media=media[:300], action=action,
                        intent=intent, tone=tone, score=score)
            if previous := prior.pop((intent, action, tone), None):
                turn["prior"] = previous
            kinds = sorted({r["reply_kind"] for r in signals if r.get("source") == "reply"})
            if kinds:
                turn["reply_feedback"] = kinds
            turns.append(turn)
        return rows[0][1], [row[0] for row in rows], turns

    def finish_batch(self, chat, ids, notes, *, stats=None):
        if not ids:
            return False
        # The source IDs are checked and consumed in the same statement. If /forgetme
        # removed even one turn during inference, discard the entire proposed result.
        source = json.dumps(ids)
        rows = self.idempotent_returning("batch", """
            INSERT INTO batch_input
            SELECT ?,?,?,?,? WHERE (
                SELECT count(*) FROM learning_examples WHERE chat=? AND batch_id IS NULL
                    AND id IN (SELECT value FROM json_each(?))
            )=?
            RETURNING 1
        """, (chat, int(self.clock()), source, json.dumps(notes, ensure_ascii=False),
              json.dumps(stats) if stats else None, chat, source, len(ids)), foreign_keys=True)
        return bool(rows)

    def rows(self, days=0, rated=False, chat=None):
        since = int(self.clock()) - days * DAY if days else 0
        after = 0
        with self.connection() as db:
            upper = db.execute("SELECT coalesce(max(id),0) FROM learning_examples").fetchone()[0]
        while after < upper:
            # Release the DB connection before writing files or awaiting Telegram.
            condition = " AND e.chat=?" if chat is not None else ""
            params = (after, upper, since, chat) if chat is not None else (after, upper, since)
            with self.connection() as db:
                cursor = db.execute(f"""SELECT v.*,e.batch_id FROM learning_examples e
                    JOIN learning_data_v3 v ON v.id=e.id WHERE e.id>? AND e.id<=? AND e.created>=?
                    {condition} ORDER BY e.id LIMIT 64""", params)
                names = [col[0] for col in cursor.description]
                batch = cursor.fetchall()
            if not batch:
                return
            for values in batch:
                row = dict(zip(names, values))
                after = row["id"]
                reactions = json.loads(row["reactions"] or "[]")
                if rated and not reactions:
                    continue
                row["reactions"] = reactions
                row["positive"] = sum(r.get("count", 1) for r in reactions if r["score"] > 0)
                row["negative"] = sum(r.get("count", 1) for r in reactions if r["score"] < 0)
                row["neutral"] = sum(r.get("count", 1) for r in reactions if r["score"] == 0)
                row["score"] = row["positive"] - row["negative"]
                yield row
