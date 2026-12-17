"""Local inbox retention. Never rewind delivery when removing message bodies."""

import time

DAY = 86400
KEEP_SECONDS = 7 * DAY
KEEP_THREADS = 100


class ThreadGone(ValueError):
    """The Hub no longer has a thread referenced by a pending job."""


def prune(db):
    with db:
        db.execute("begin immediate")
        db.execute("create temp table if not exists expired(id integer primary key)")
        db.execute("delete from expired")
        # A queued message has no job yet. Protect its entire thread, including
        # earlier turns, until all workers and outstanding retries are done.
        db.execute(
            """
            insert into expired
            with incoming as (
                select i.id,json_extract(i.payload,'$.thread') as thread,
                       json_extract(i.payload,'$.created') as created,
                       coalesce(j.done,0) as done,
                       (select max(at) from duty where mid=i.id) as activity
                from inbox i left join jobs j on j.id=i.id
            ), finished as (
                select thread,max(max(coalesce(created,0),coalesce(activity,0))) as last_at,
                       max(id) as newest
                from incoming group by thread having min(done)=1
            ), ranked as (
                select thread,last_at,row_number() over(order by last_at desc,newest desc) as n
                from finished
            )
            select id from incoming join ranked using(thread)
            where last_at<=? or n>?
            """,
            (int(time.time()) - KEEP_SECONDS, KEEP_THREADS),
        )
        if not db.execute("select 1 from expired limit 1").fetchone():
            return False
        db.execute("delete from duty where mid in expired")
        db.execute("delete from jobs where id in expired")
        db.execute("delete from inbox where id in expired")
        return True
