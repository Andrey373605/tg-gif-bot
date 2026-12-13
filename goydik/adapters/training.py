"""Durable examples are independent of the short-lived online statistics."""
import json
import time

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
        joke INTEGER, meme INTEGER, elapsed_ms INTEGER, UNIQUE(chat,message))""",
    "CREATE INDEX IF NOT EXISTS learning_author ON learning_examples(chat,author)",
    "CREATE INDEX IF NOT EXISTS learning_created ON learning_examples(created)",
    "CREATE INDEX IF NOT EXISTS learning_by_chat ON learning_examples(chat,id)",
    """CREATE TABLE IF NOT EXISTS learned_batches (
        id INTEGER PRIMARY KEY AUTOINCREMENT, chat INTEGER NOT NULL, created INTEGER NOT NULL,
        source_count INTEGER NOT NULL, notes TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS learned_by_chat ON learned_batches(chat,id DESC)",
    """CREATE VIEW IF NOT EXISTS learned_notes AS
        SELECT b.id AS batch_id,b.chat,b.created,b.source_count,
               json_extract(n.value,'$.kind') AS kind,json_extract(n.value,'$.keywords') AS keywords,
               json_extract(n.value,'$.note') AS note FROM learned_batches b,json_each(b.notes) n""",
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


def save_example(db, chat, message, now, example, action, intent, tone, joke, meme, elapsed_ms):
    db.execute("""INSERT OR IGNORE INTO learning_examples
        (chat,message,author,created,prompt,answer,media,action,intent,tone,joke,meme,elapsed_ms)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
               (chat, message, example.author, now, example.prompt, example.answer, example.media,
                action, intent, tone, joke, meme or None, elapsed_ms))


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
        self.clock = clock

    def save_group_jokes(self, chat, notes):
        with self.connection(write=True) as db:
            for item in notes:
                db.execute("""INSERT INTO group_humor(chat,topic,phrase,occasion,note,updated)
                    VALUES(?,?,?,?,?,?) ON CONFLICT(chat,topic,phrase) DO UPDATE SET
                    occasion=excluded.occasion,note=excluded.note,updated=excluded.updated""",
                           (chat, item["topic"] or 0, item["phrase"], item["when"], item["note"], int(self.clock())))
            db.execute("""DELETE FROM group_humor WHERE rowid IN (
                SELECT rowid FROM group_humor WHERE chat=? ORDER BY updated DESC,rowid DESC LIMIT -1 OFFSET 40)""",
                       (chat,))

    def pending_batch(self, size, min_age):
        cutoff = int(self.clock()) - min_age
        with self.connection() as db:
            rows = db.execute("""
                WITH candidate AS (
                    SELECT chat FROM learning_examples WHERE created<=? GROUP BY chat HAVING count(*)>=?
                    ORDER BY min(id) LIMIT 1
                )
                SELECT v.id,e.chat,v.prompt,v.answer,v.media,v.action,v.reactions
                FROM learning_examples e JOIN candidate c ON e.chat=c.chat JOIN learning_data_v3 v ON v.id=e.id
                WHERE e.created<=? ORDER BY e.id LIMIT ?
            """, (cutoff, size, cutoff, size)).fetchall()
        if not rows:
            return None
        turns = []
        for _, _, prompt, answer, media, action, reactions in rows:
            signals = json.loads(reactions or "[]")
            score = sum(r["score"] * r.get("count", 1) for r in signals)
            turn = dict(prompt=prompt[:700], answer=answer[:700], media=media[:300], action=action, score=score)
            kinds = sorted({r["reply_kind"] for r in signals if r.get("source") == "reply"})
            if kinds:
                turn["reply_feedback"] = kinds
            turns.append(turn)
        return rows[0][1], [row[0] for row in rows], turns

    def finish_batch(self, chat, ids, notes):
        placeholders = ",".join("?" for _ in ids)
        with self.connection(write=True) as db:
            retained = db.execute(f"SELECT count(*) FROM learning_examples WHERE chat=? AND id IN ({placeholders})",
                                  (chat, *ids)).fetchone()[0]
            if retained != len(ids):
                return False
            db.execute(f"DELETE FROM learning_examples WHERE chat=? AND id IN ({placeholders})", (chat, *ids))
            if notes:
                db.execute("INSERT INTO learned_batches(chat,created,source_count,notes) VALUES (?,?,?,?)",
                           (chat, int(self.clock()), len(ids), json.dumps(notes, ensure_ascii=False)))
                db.execute("""DELETE FROM learned_batches WHERE chat=? AND id IN (
                    SELECT id FROM learned_batches WHERE chat=? ORDER BY id DESC LIMIT -1 OFFSET 12)""",
                           (chat, chat))
            return True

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
                cursor = db.execute(f"""SELECT v.* FROM learning_examples e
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
