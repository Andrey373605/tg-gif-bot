"""SQLite/libSQL model telemetry and aggregate-only queries for admin views."""
import time
from hashlib import sha256

from goydik.domain.analytics import Adaptations, MediaStats, ModelStats, Overview, QueueStats, Ranking, ReactionStats
from goydik.domain.feedback import FEEDBACK_LIMIT, MIN_RATED, Signal
from goydik.domain.memory import DAY
from goydik.domain.group_learning import GROUP_STYLE_OWNER
from goydik.domain.routing import Attempt, HORIZON, WINDOW

ATTEMPTS = """
    CREATE TABLE IF NOT EXISTS model_attempts (
        token TEXT PRIMARY KEY, created INTEGER NOT NULL, task TEXT NOT NULL, model TEXT NOT NULL,
        milliseconds INTEGER NOT NULL, outcome TEXT NOT NULL, fallback INTEGER NOT NULL, parallel INTEGER NOT NULL)
"""
DELIVERY_FIELDS = {
    "action": "TEXT NOT NULL DEFAULT 'legacy'",
    "intent": "TEXT NOT NULL DEFAULT ''",
    "tone": "TEXT NOT NULL DEFAULT ''",
    "gif_uid": "TEXT NOT NULL DEFAULT ''",
    "elapsed_ms": "INTEGER",
    "retried": "INTEGER NOT NULL DEFAULT 0",
}
# Aggregate votes first so two voters never count as two answers.
PER_MESSAGE = """
    WITH per_message AS (
        SELECT d.*, sum(CASE WHEN v.score>0 THEN 1 ELSE 0 END) AS positive,
            sum(CASE WHEN v.score<0 THEN 1 ELSE 0 END) AS negative
        FROM deliveries d LEFT JOIN votes v ON v.chat=d.chat AND v.message=d.message
        WHERE d.created>=? GROUP BY d.chat,d.message)
"""


def install_analytics(db):
    existing = {row[1] for row in db.execute("PRAGMA table_info(deliveries)").fetchall()}
    for name, definition in DELIVERY_FIELDS.items():
        if name not in existing:
            db.execute(f"ALTER TABLE deliveries ADD COLUMN {name} {definition}")
    db.execute("CREATE INDEX IF NOT EXISTS all_deliveries ON deliveries(created)")
    db.execute(ATTEMPTS)
    db.execute("CREATE INDEX IF NOT EXISTS attempt_recent ON model_attempts(created)")


class AnalyticsStore:
    def __init__(self, database, clock=time.time):
        self.connection = database.connection
        self.idempotent_returning = database.idempotent_returning
        self.clock = clock

    def since(self, days):
        return int(self.clock()) - days * DAY

    def save_attempts(self, batch):
        if not batch:
            return
        slots = ",".join(["(?,?,?,?,?,?,?,?)"] * len(batch))
        values = [int(value) if isinstance(value, bool) else value for sample in batch for value in sample]
        self.idempotent_returning("metrics", f"INSERT OR IGNORE INTO model_attempts VALUES {slots} RETURNING 1",
                                  values)

    def recent_attempts(self):
        with self.connection() as db:
            rows = db.execute("""
                SELECT token,created,task,model,milliseconds,outcome,fallback,parallel FROM (
                    SELECT *,rowid AS seq,row_number() OVER (
                        PARTITION BY task,model ORDER BY created DESC,rowid DESC) AS position
                    FROM model_attempts WHERE created>=? AND outcome NOT IN ('cancelled','blocked'))
                WHERE position<=? ORDER BY created,seq
            """, (int(self.clock()) - HORIZON, WINDOW)).fetchall()
        return [Attempt(*row) for row in rows]

    def model_stats(self, days, task):
        with self.connection() as db:
            rows = db.execute("""
                WITH ranked AS (
                    SELECT *, row_number() OVER (PARTITION BY model,outcome ORDER BY milliseconds) AS n,
                        count(*) OVER (PARTITION BY model,outcome) AS total
                    FROM model_attempts WHERE created>=? AND (?='all' OR task=?))
                SELECT model,count(*),sum(outcome='ok'),sum(outcome NOT IN ('ok','cancelled','blocked')),
                    sum(outcome='timeout'),sum(outcome='429'),sum(outcome='cancelled'),sum(outcome='blocked'),
                    sum(fallback),sum(parallel),
                    max(CASE WHEN outcome='ok' AND n=(total+1)/2 THEN milliseconds END),
                    max(CASE WHEN outcome='ok' AND n=(95*total+99)/100 THEN milliseconds END)
                FROM ranked GROUP BY model ORDER BY count(*) DESC,model LIMIT 12
            """, (self.since(days), task, task)).fetchall()
        return [ModelStats(*row) for row in rows]

    def reaction_stats(self, chat):
        with self.connection() as db:
            row = db.execute("""
                WITH recent AS (
                    SELECT chat,message FROM deliveries WHERE chat=? AND message>0 AND created>=?
                )
                SELECT (SELECT count(*) FROM recent),
                       (SELECT count(*) FROM recent JOIN votes USING(chat,message)),
                       count(*),
                       count(*) FILTER (WHERE v.reactions!='[]')
                FROM learning_examples e JOIN learning_data_v3 v ON v.id=e.id
                WHERE e.chat=? AND e.batch_id IS NULL
            """, (chat, self.since(30), chat)).fetchone()
        return ReactionStats(*row)

    def overview(self, days):
        with self.connection() as db:
            rows = db.execute(PER_MESSAGE + """
                , current AS (SELECT * FROM per_message WHERE action!='legacy')
                SELECT action,intent,count(*),sum(positive),sum(negative),sum(positive+negative>0),
                    sum(retried),sum(elapsed_ms),count(elapsed_ms),(SELECT count(DISTINCT chat) FROM current)
                FROM current GROUP BY action,intent
            """, (self.since(days),)).fetchall()
        actions, intents = {}, {}
        up = down = rated = duration = measured = chats = retries = 0
        for action, intent, count, pos, neg, votes, retry, ms, timed, chats in rows:
            actions[action] = actions.get(action, 0) + count
            if intent:
                intents[intent] = intents.get(intent, 0) + count
            up += pos
            down += neg
            rated += votes
            retries += retry
            if action not in {"silence", "error"}:
                duration += ms or 0
                measured += timed
        return Overview(chats, actions, intents, up, down, rated, duration // measured if measured else None, retries)

    def rankings(self, days, category):
        expression = {"jokes": "joke", "gifs": "gif_uid", "tones": "tone", "formats": "action"}[category]
        condition = {"jokes": "joke>0", "gifs": "gif_uid!=''", "tones": "tone!='' AND action='reply'",
                     "formats": "action IN ('reply','gif','sticker')"}[category]
        with self.connection() as db:
            rows = db.execute(PER_MESSAGE + f"""
                , grouped AS (
                    SELECT {expression} AS label,count(*) AS uses,sum(positive) AS up,sum(negative) AS down,
                        sum(positive+negative>0) AS rated
                    FROM per_message WHERE {condition} GROUP BY {expression})
                SELECT * FROM (
                    SELECT * FROM grouped ORDER BY up-down DESC,uses DESC,label LIMIT 8)
                UNION SELECT * FROM (
                    SELECT * FROM grouped WHERE down>up ORDER BY down-up DESC,uses DESC,label LIMIT 5)
            """, (self.since(days),)).fetchall()
        def label(value):
            if category == "gifs":
                return sha256(value.encode()).hexdigest()[:8]
            return str(value)
        entries = [Ranking(label(row[0]), *row[1:]) for row in rows]
        return sorted(entries, key=lambda x: (x.positive - x.negative, x.uses), reverse=True)

    def learning_counts(self):
        with self.connection() as db:
            return db.execute("""SELECT (SELECT count(*) FROM group_humor),
                (SELECT count(*) FROM learned_notes),
                (SELECT count(*) FROM learning_examples WHERE batch_id IS NULL)""").fetchone()

    def queue_stats(self, size, min_age):
        now = int(self.clock())
        with self.connection() as db:
            row = db.execute("""
                WITH pending AS (
                    SELECT chat,count(*) AS total,sum(created<=?) AS mature,min(created) AS oldest
                    FROM learning_examples WHERE batch_id IS NULL GROUP BY chat)
                SELECT count(*),coalesce(sum(total),0),coalesce(sum(mature),0),
                       coalesce(max(mature),0),count(*) FILTER(WHERE mature>=?),
                       coalesce(?-min(oldest),0),
                       (SELECT count(*) FROM learning_data WHERE batch_id IS NULL AND reactions!='[]'),
                       (SELECT count(*) FROM learned_batches),
                       (SELECT count(*) FROM learned_batches WHERE notes='[]'),
                       (SELECT created FROM learned_batches ORDER BY id DESC LIMIT 1),
                       (SELECT json_array_length(notes) FROM learned_batches ORDER BY id DESC LIMIT 1),
                       (SELECT count(*) FROM learning_examples WHERE batch_id IS NOT NULL),
                       (SELECT count(*) FROM styles WHERE owner=?),
                       (SELECT count(*) FROM memories WHERE owner=0 AND kind GLOB 'группа · *' AND expires>?),
                       (SELECT count(*) FROM lore WHERE auto_updated>0)
                FROM pending
            """, (now - min_age, size, now, GROUP_STYLE_OWNER, now)).fetchone()
        return QueueStats(*row)

    def adaptations(self):
        # Same rolling window as recall, grouped within each chat before combining totals.
        with self.connection() as db:
            rows = db.execute("""
                WITH scored AS (
                    SELECT d.chat,d.intent,d.action,d.tone,d.gif_uid,
                        row_number() OVER (PARTITION BY d.chat ORDER BY d.created DESC,d.message DESC) AS position,
                        CASE WHEN sum(v.score)>0 THEN 1 ELSE -1 END AS direction
                    FROM deliveries d JOIN votes v USING(chat,message)
                    WHERE (d.chat<0 OR d.created>=?) AND d.action IN ('reply','gif','sticker')
                    GROUP BY d.chat,d.message HAVING sum(v.score)!=0),
                rated AS (SELECT * FROM scored WHERE position<=?),
                signals AS (
                    SELECT 'tone' AS kind,count(*) AS rated,sum(direction) AS balance FROM rated
                    WHERE tone!='' AND action='reply' AND intent NOT IN ('gif','sticker') GROUP BY chat,intent,tone
                    UNION ALL SELECT 'interval',count(*),sum(direction) FROM rated
                    WHERE action='gif' AND intent NOT IN ('gif','sticker') GROUP BY chat,intent
                    UNION ALL SELECT 'gif',count(*),sum(direction) FROM rated WHERE gif_uid!='' GROUP BY chat,gif_uid)
                SELECT kind,rated,balance,count(*) FROM signals WHERE rated>=? GROUP BY kind,rated,balance
            """, (self.since(30), FEEDBACK_LIMIT, MIN_RATED)).fetchall()
        up = down = faster = slower = suppressed = 0
        for kind, rated, balance, count in rows:
            bias = Signal(rated, balance).adjustment()
            if kind == "tone":
                up += count if bias > 0 else 0
                down += count if bias < 0 else 0
            elif kind == "interval":
                faster += count if bias >= 0.3 else 0
                slower += count if bias <= -0.3 else 0
            elif bias <= -0.3:
                suppressed += count
        return Adaptations(up, down, faster, slower, suppressed)

    def media_stats(self):
        with self.connection() as db:
            row = db.execute("""
                SELECT count(*),count(NULLIF(about,'')),
                    (SELECT count(*) FROM media_cache WHERE kind='converted' AND updated>=?),
                    (SELECT count(*) FROM media_cache WHERE kind='photo' AND updated>=?)
                FROM animations
            """, (self.since(30), self.since(30))).fetchone()
        return MediaStats(*row)
