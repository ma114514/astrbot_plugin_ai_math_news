"""SQLite persists the editorial queue, daily cutoffs and per-group send claims."""

import json
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime

from .review import Review
from .settings import BJ, Settings
from .sources import Item

DAY = 86400
BATCH = 6
SCAN_LIMIT = 120
RECHECK_SLOTS = 4 * BATCH
RETRY_BASE = 15 * 60
RETRY_CAP = 6 * 3600
ARXIV_ID = re.compile(
    r"(?:arxiv\s*:\s*|arxiv\.org/(?:abs|pdf)/)(\d{4}\.\d{4,5})(?!\d)", re.IGNORECASE
)


def paper_id(item: Item):
    """A single explicit paper reference can join an announcement with the paper."""
    if hit := ARXIV_ID.search(item.url):
        return hit[1]
    refs = set(ARXIV_ID.findall(item.title + " " + item.text))
    return refs.pop() if len(refs) == 1 else None


def local(stamp):
    return (
        datetime.fromtimestamp(stamp, BJ).strftime("%m-%d %H:%M") if stamp else "暂无"
    )


class Store:
    def __init__(self, path):
        self.path = path

    @contextmanager
    def db(self):
        con = sqlite3.connect(self.path, timeout=5)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        try:
            with con:
                con.execute("BEGIN IMMEDIATE")
                yield con
        finally:
            con.close()

    def initialize(self):
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS input(
                    url TEXT PRIMARY KEY, item TEXT NOT NULL, first_seen INTEGER NOT NULL,
                    state TEXT NOT NULL DEFAULT 'new', checked INTEGER DEFAULT 0, searched INTEGER DEFAULT 0);
                CREATE INDEX IF NOT EXISTS pending ON input(state,checked);
                CREATE TABLE IF NOT EXISTS review_retry(
                    url TEXT PRIMARY KEY REFERENCES input(url) ON DELETE CASCADE,
                    failed_at INTEGER NOT NULL, next_attempt INTEGER NOT NULL,
                    attempts INTEGER NOT NULL, error TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS story(
                    id INTEGER PRIMARY KEY, signature TEXT UNIQUE NOT NULL, title TEXT NOT NULL,
                    paper TEXT UNIQUE, body TEXT NOT NULL, score INTEGER NOT NULL, created INTEGER NOT NULL,
                    state TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS edition(day TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS delivery(
                    issue TEXT NOT NULL, target TEXT NOT NULL, body TEXT NOT NULL,
                    created INTEGER NOT NULL,state TEXT NOT NULL DEFAULT 'pending',
                    retry INTEGER DEFAULT 0, error TEXT DEFAULT '',
                    PRIMARY KEY(issue,target));
                CREATE INDEX IF NOT EXISTS ready ON delivery(state,retry);
                CREATE TABLE IF NOT EXISTS health(
                    name TEXT PRIMARY KEY, checked INTEGER NOT NULL, success INTEGER NOT NULL,
                    amount INTEGER NOT NULL,error TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS scan(
                    id INTEGER PRIMARY KEY CHECK(id=1), started INTEGER, finished INTEGER,
                    added INTEGER, selected INTEGER, skipped INTEGER, error TEXT);
            """)
            db.execute(
                "UPDATE delivery SET state='unknown',error='发送时中断' WHERE state='sending'"
            )

    def begin(self, now):
        with self.db() as db:
            db.execute("REPLACE INTO scan VALUES(1,?,0,0,0,0,'')", (now,))
            db.execute("DELETE FROM input WHERE first_seen<?", (now - 90 * DAY,))
            db.execute(
                "DELETE FROM story WHERE created<? AND state!='daily'",
                (now - 90 * DAY,),
            )
            db.execute("DELETE FROM delivery WHERE created<?", (now - 30 * DAY,))
            db.execute(
                "UPDATE input SET state='expired' WHERE state IN ('new','hold') AND first_seen<?",
                (now - 3 * DAY,),
            )
            db.execute(
                "DELETE FROM review_retry WHERE url IN (SELECT url FROM input WHERE state='expired')"
            )

    def finish(self, now, error):
        with self.db() as db:
            db.execute("UPDATE scan SET finished=?,error=?", (now, error))

    def ingest(self, name, items, error, now):
        with self.db() as db:
            db.execute(
                """INSERT INTO health VALUES (?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET
                checked=excluded.checked, amount=excluded.amount,error=excluded.error,
                success=CASE WHEN excluded.error='' THEN excluded.checked ELSE success END""",
                (name, now, 0 if error else now, len(items), error),
            )
            added = 0
            for item in items:
                payload = json.dumps(asdict(item), ensure_ascii=False)
                inserted = db.execute(
                    "INSERT OR IGNORE INTO input(url,item,first_seen) VALUES (?,?,?)",
                    (item.url, payload, now),
                ).rowcount
                added += inserted
                if not inserted:
                    # A fresh abstract or a longer search extract may supply missing evidence.
                    db.execute(
                        """UPDATE input SET item=?,checked=0 WHERE url=? AND state IN ('new','hold')
                               AND ((json_extract(item,'$.source') LIKE 'Tavily%' AND length(item) < ?) OR (? AND item!=?))""",
                        (
                            payload,
                            item.url,
                            len(payload),
                            not name.startswith("Tavily"),
                            payload,
                        ),
                    )
            db.execute("UPDATE scan SET added=added+?", (added,))

    def followups(self, now):
        with self.db() as db:
            rows = db.execute(
                """SELECT item,url FROM input WHERE state='hold' AND searched<=?
                  AND NOT EXISTS (SELECT 1 FROM review_retry r
                                  WHERE r.url=input.url AND r.next_attempt>?)
                ORDER BY searched, first_seen LIMIT 2""",
                (now - DAY, now),
            ).fetchall()
            db.executemany(
                "UPDATE input SET searched=? WHERE url=?",
                [(now, r["url"]) for r in rows],
            )
            return [Item(**json.loads(r["item"])) for r in rows]

    def candidates(self, now):
        """Start with one fresh batch, then the oldest untouched inputs and due retries."""
        with self.db() as db:
            unread = """SELECT rowid,item FROM input WHERE state='new'
                        AND NOT EXISTS (SELECT 1 FROM review_retry WHERE url=input.url) """
            # Even if two failed batches stopped the last scan, new arrivals get
            # into the first batch. Other unread rows retain their FIFO order.
            fresh = dict(
                db.execute(unread + "ORDER BY first_seen DESC,rowid LIMIT ?", (BATCH,))
            )
            fresh.update(
                db.execute(unread + "ORDER BY first_seen,rowid LIMIT ?", (SCAN_LIMIT,))
            )
            due = [
                row[0]
                for row in db.execute(
                    """SELECT i.item FROM input i LEFT JOIN review_retry r ON r.url=i.url
                       WHERE i.state IN ('new','hold') AND
                         (r.next_attempt<=? OR
                          (r.url IS NULL AND i.state='hold' AND i.checked<=?))
                       ORDER BY coalesce(r.next_attempt, i.checked+?), i.first_seen, i.rowid
                       LIMIT ?""",
                    (now, now - 6 * 3600, 6 * 3600, SCAN_LIMIT),
                )
            ]
        # Reserve up to four batches for retries and held leads. Both queues
        # can use the other's spare capacity without exceeding the scan limit.
        count = SCAN_LIMIT - min(RECHECK_SLOTS, len(due))
        payloads = list(fresh.values())[:count]
        payloads.extend(due[: SCAN_LIMIT - len(payloads)])
        return [Item(**json.loads(payload)) for payload in payloads]

    @staticmethod
    def _retry(db, url, error, now):
        row = db.execute(
            "SELECT attempts FROM review_retry WHERE url=?", (url,)
        ).fetchone()
        attempts = row[0] + 1 if row else 1
        delay = min(RETRY_CAP, RETRY_BASE * 2 ** min(attempts - 1, 5))
        db.execute(
            """INSERT INTO review_retry(url,failed_at,next_attempt,attempts,error)
               VALUES(?,?,?,?,?) ON CONFLICT(url) DO UPDATE SET
               failed_at=excluded.failed_at, next_attempt=excluded.next_attempt,
               attempts=excluded.attempts, error=excluded.error""",
            (url, now, now + delay, attempts, error[:160]),
        )
        db.execute("UPDATE input SET checked=? WHERE url=?", (now, url))

    def recent(self, now):
        with self.db() as db:
            return [
                r[0]
                for r in db.execute(
                    "SELECT title FROM story WHERE created>=? ORDER BY id DESC LIMIT 80",
                    (now - 30 * DAY,),
                )
            ]

    @staticmethod
    def _queue(db, issue, targets, body, now):
        db.executemany(
            "INSERT OR IGNORE INTO delivery(issue,target,body,created) VALUES (?,?,?,?)",
            [(issue, g, body, now) for g in targets],
        )

    def apply(self, items: list[Item], review: Review, groups, now):
        with self.db() as db:
            selected = 0
            for story in review.stories:
                signature = re.sub(r"[\W_]+", "", story.title.casefold())
                paper = paper_id(items[story.primary - 1])
                if re.search("撤回|更正|撤稿|勘误", story.title):
                    paper = None
                body = story.format(items)
                cur = db.execute(
                    """INSERT OR IGNORE INTO story(signature,title,paper,body,score,created,state)
                    VALUES (?,?,?,?,?,?,?)""",
                    (signature, story.title, paper, body, story.score, now, story.kind),
                )
                if cur.rowcount:
                    selected += 1
                    if story.kind == "flash":
                        self._queue(
                            db,
                            f"快讯 {cur.lastrowid}",
                            groups,
                            "【AI for Math 快讯】\n" + body,
                            now,
                        )
            held = set(review.hold)
            done = set(review.skip)
            for story in review.stories:
                done.update(story.ids)
            for i, item in enumerate(items, 1):
                if i not in held and i not in done:
                    self._retry(db, item.url, review.error or "模型未给出有效结果", now)
                    continue
                db.execute("DELETE FROM review_retry WHERE url=?", (item.url,))
                db.execute(
                    "UPDATE input SET state=?,checked=? WHERE url=?",
                    ("hold" if i in held else "done", now, item.url),
                )
            db.execute(
                "UPDATE scan SET selected=selected+?,skipped=skipped+?",
                (selected, len(review.skip)),
            )

    def digest(self, settings: Settings, now):
        current = datetime.fromtimestamp(now, BJ)
        if current.time() < settings.daily:
            return
        day = current.date().isoformat()
        with self.db() as db:
            if not db.execute(
                "INSERT OR IGNORE INTO edition VALUES (?)", (day,)
            ).rowcount:
                return
            rows = db.execute(
                """SELECT body FROM story WHERE state='daily' AND created>=?
                ORDER BY score DESC,created DESC,id LIMIT ?""",
                (now - DAY * 2, settings.limit),
            ).fetchall()
            # A cutoff consumes even the lower-ranked stories, so yesterday's overflow
            # cannot drift into tomorrow's edition.
            db.execute("UPDATE story SET state='closed' WHERE state='daily'")
            if rows:
                body = "\n\n".join(f"{i}. {r[0]}" for i, r in enumerate(rows, 1))
                self._queue(
                    db,
                    "日报 " + day,
                    settings.groups,
                    f"【AI for Math 日报 · {day}】\n\n" + body,
                    now,
                )

    def due(self, groups, now):
        with self.db() as db:
            db.execute(
                """UPDATE delivery SET state='expired',error='超过一天未送达'
                       WHERE state='pending' AND created<=?""",
                (now - DAY,),
            )
            return [
                (r["issue"], r["target"], r["body"])
                for r in db.execute(
                    """SELECT issue,target,body FROM delivery WHERE state='pending' AND retry<=?
                ORDER BY created,rowid""",
                    (now,),
                )
                if r["target"] in groups
            ]

    def claim(self, issue, target):
        with self.db() as db:
            return bool(
                db.execute(
                    """UPDATE delivery SET state='sending'
                      WHERE issue=? AND target=? AND state='pending'""",
                    (issue, target),
                ).rowcount
            )

    def sent(self, issue, target, state, now, error=""):
        with self.db() as db:
            db.execute(
                """UPDATE delivery SET state=?,retry=?,error=?
                WHERE issue=? AND target=? AND state='sending'""",
                (state, now + 600, error, issue, target),
            )

    def status(self):
        with self.db() as db:
            scan = db.execute("SELECT * FROM scan").fetchone()
            if not scan:
                return "尚未开始检查"
            parts = [
                f"最近检查 {local(scan['started'])}"
                + ("（进行中）" if not scan["finished"] else "")
            ]
            for r in db.execute(
                "SELECT * FROM health WHERE checked>=? ORDER BY name",
                (scan["started"],),
            ):
                msg = f"{r['name']}  {r['amount']} 条"
                if r["error"]:
                    msg += f" · {r['error']}（上次成功 {local(r['success'])}）"
                parts.append(msg)
            if scan["error"]:
                parts.append("筛选未完成，保留候选待重试 · " + scan["error"])
            parts.append(
                f"本轮新增 {scan['added']}，入选 {scan['selected']}，筛除 {scan['skipped']}"
            )
            hold = db.execute(
                "SELECT count(*) FROM input WHERE state='hold'"
            ).fetchone()[0]
            waiting = db.execute(
                "SELECT count(*) FROM story WHERE state='daily'"
            ).fetchone()[0]
            backlog = db.execute(
                "SELECT count(*) FROM input WHERE state='new'"
            ).fetchone()[0]
            parts.append(f"待筛选 {backlog}，待核实 {hold}，日报候选 {waiting}")
            retries = db.execute(
                "SELECT count(*) AS total,min(next_attempt) AS earliest FROM review_retry"
            ).fetchone()
            if retries["total"]:
                parts.append(
                    f"其中筛选失败 {retries['total']} 条，最早可重试时间 {local(retries['earliest'])}"
                )
            issues = db.execute("""SELECT issue,target,state,error FROM delivery
                WHERE state IN ('unknown','expired') OR (state='pending' AND error!='')
                ORDER BY created DESC LIMIT 6""").fetchall()
            for r in issues:
                label = {
                    "unknown": "待确认",
                    "expired": "已停止重试",
                    "pending": "待重试",
                }[r["state"]]
                parts.append(
                    f"{r['issue']} · 群尾号 {r['target'].rsplit(':', 1)[1][-4:]} {label}（{r['error']}）"
                )
            last = db.execute(
                "SELECT issue FROM delivery WHERE state='sent' ORDER BY created DESC,rowid DESC LIMIT 1"
            ).fetchone()
            parts.append(f"最近成功投递 {last[0]}" if last else "暂无成功投递")
            return "\n".join(parts)
