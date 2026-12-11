import json
import sqlite3
from datetime import datetime


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


STATUSES = {"open", "done", "cancelled"}


def replace(conn: sqlite3.Connection, meeting_id: int, actions: list[dict]) -> None:
    ts = now_str()
    conn.execute("DELETE FROM action_item WHERE meeting_id=?", (meeting_id,))
    for a in actions:
        status = str(a.get("status") or "open")
        if status not in STATUSES:
            status = "open"
        conn.execute(
            "INSERT INTO action_item (meeting_id, owner, task, due, quote,"
            " segment_ids, status, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (meeting_id, a.get("owner", ""), a["task"], a.get("due", ""),
             a.get("quote", ""), json.dumps(a.get("segment_ids") or [],
                                            ensure_ascii=False),
             status, ts, ts),
        )


def set_status(conn: sqlite3.Connection, meeting_id: int, action_id: int,
               status: str) -> bool:
    if status not in STATUSES:
        return False
    cursor = conn.execute(
        "UPDATE action_item SET status=?, updated_at=?"
        " WHERE id=? AND meeting_id=?",
        (status, now_str(), action_id, meeting_id))
    return cursor.rowcount > 0


def _row(r) -> dict:
    d = dict(r)
    d["segment_ids"] = json.loads(d["segment_ids"])
    return d


def list_for(conn: sqlite3.Connection, meeting_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM action_item WHERE meeting_id=? ORDER BY id", (meeting_id,)
    ).fetchall()
    return [_row(r) for r in rows]


def open_for(conn: sqlite3.Connection, meeting_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM action_item WHERE meeting_id=? AND status='open' ORDER BY id",
        (meeting_id,),
    ).fetchall()
    return [_row(r) for r in rows]
