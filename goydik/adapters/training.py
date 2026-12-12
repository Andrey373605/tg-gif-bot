"""Durable examples are independent of the short-lived online statistics."""
import json
import time

from goydik.domain.memory import DAY

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS learning_examples (
        id INTEGER PRIMARY KEY AUTOINCREMENT, chat INTEGER NOT NULL, message INTEGER NOT NULL,
        author INTEGER NOT NULL, created INTEGER NOT NULL, prompt TEXT NOT NULL, answer TEXT NOT NULL,
        media TEXT NOT NULL, action TEXT NOT NULL, intent TEXT NOT NULL, tone TEXT NOT NULL,
        joke INTEGER, meme INTEGER, elapsed_ms INTEGER, UNIQUE(chat,message))""",
    "CREATE INDEX IF NOT EXISTS learning_author ON learning_examples(chat,author)",
    "CREATE INDEX IF NOT EXISTS learning_created ON learning_examples(created)",
    """CREATE TABLE IF NOT EXISTS learning_reactions (
        chat INTEGER, message INTEGER, actor INTEGER, emojis TEXT NOT NULL, score INTEGER NOT NULL,
        changed INTEGER NOT NULL, seq INTEGER NOT NULL, PRIMARY KEY(chat,message,actor),
        FOREIGN KEY(chat,message) REFERENCES learning_examples(chat,message) ON DELETE CASCADE)""",
    "CREATE INDEX IF NOT EXISTS learning_actor ON learning_reactions(chat,actor)",
    """CREATE VIEW IF NOT EXISTS learning_data AS
        SELECT e.id, e.created, e.prompt, e.answer, e.media, e.action, e.intent, e.tone,
               e.joke, e.meme, e.elapsed_ms,
               (SELECT json_group_array(json_object('emojis',json(r.emojis),'score',r.score,'changed',r.changed))
                FROM learning_reactions r WHERE r.chat=e.chat AND r.message=e.message AND r.emojis!='[]') AS reactions
        FROM learning_examples e""",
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


class TrainingStore:
    def __init__(self, database, clock=time.time):
        self.connection = database.connection
        self.clock = clock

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
                    JOIN learning_data v ON v.id=e.id WHERE e.id>? AND e.id<=? AND e.created>=?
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
                row["positive"] = sum(r["score"] > 0 for r in reactions)
                row["negative"] = sum(r["score"] < 0 for r in reactions)
                row["neutral"] = len(reactions) - row["positive"] - row["negative"]
                row["score"] = row["positive"] - row["negative"]
                yield row
