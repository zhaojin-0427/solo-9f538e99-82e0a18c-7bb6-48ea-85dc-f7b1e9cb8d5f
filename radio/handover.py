"""Shift handover ("交班") domain logic.

A *handover* is a shift sheet opened with a UTC half-open window
``[start_utc, end_utc)`` (start inclusive, end exclusive).  Opening it
snapshots, from the same committed schedule the API already serves, the
episodes that are planned to air inside that window: show, episode number and
planned UTC instant.  Later reschedules or cancellations do **not** rewrite
that snapshot, so looking up the original sheet still shows the arrangement
as it stood at shift open.

Ownership / where actual air time is recorded
---------------------------------------------
The actual broadcast instant of an episode is booked on the handover that
*owns* it:

* ownership is the earliest **open** handover whose opening snapshot lists the
  episode.  At open time a new sheet records that owning sheet number on the
  line (``original_handover_id``) whenever another sheet already owns the
  episode, so the operator can see where the recording belongs;
* a reschedule that moves an episode across shift boundaries does not move
  ownership while the original sheet is still open, so a cross-shift
  broadcast is still booked on the original sheet;
* a registration sent to a sheet that lists the episode but does not own it
  is redirected to the owner and stored there (the response reports the
  owning sheet number);
* if the owning sheet is closed first, the next open sheet listing the
  episode becomes the owner, and a registration against a closed sheet is
  rejected.  Every episode has at most one actual-broadcast record overall.

Close ("结班") freezes the result atomically: actual times registered before
the close are saved into the sheet, and lines without any record are reported
as missing (show + episode number).  Registration and close serialize in the
database (``BEGIN IMMEDIATE``): the first committed registration is included
in the result, a registration arriving after the close is rejected.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .db import write_tx
from .scheduling import parse_iso_utc, to_iso_z

STATUS_OPEN = "open"
STATUS_CLOSED = "closed"

_REASON_MISSING = "no broadcast record"
_REASON_OWNED = "owned by another open handover, no record yet"


class HandoverError(Exception):
    """Base error; ``status_code`` and ``detail`` are surfaced by the API."""

    status_code = 400

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail
        self.owner_id: int | None = None


class HandoverNotFound(HandoverError):
    status_code = 404

    def __init__(self, handover_id: int):
        super().__init__(f"handover {handover_id} not found")


class HandoverClosed(HandoverError):
    status_code = 409

    def __init__(self, handover_id: int, owner_id: int | None = None):
        if owner_id is not None:
            detail = (f"handover {handover_id} is closed; register on handover "
                      f"{owner_id} instead")
        else:
            detail = f"handover {handover_id} is closed"
        super().__init__(detail)
        self.owner_id = owner_id


class HandoverStillOpen(HandoverError):
    status_code = 409

    def __init__(self, handover_id: int):
        super().__init__(f"handover {handover_id} is not closed yet")


class EpisodeNotOnHandover(HandoverError):
    status_code = 409

    def __init__(self, show_id: int, episode_no: int, handover_id: int):
        super().__init__(
            f"episode show {show_id} / #{episode_no} is not on handover "
            f"{handover_id}"
        )


class DuplicateBroadcast(HandoverError):
    status_code = 409

    def __init__(self, show_id: int, episode_no: int, already_on: int):
        super().__init__(
            f"episode show {show_id} / #{episode_no} already has an actual "
            f"air time on handover {already_on}"
        )


# --------------------------------------------------------------------------- #
# Queries
# --------------------------------------------------------------------------- #

def get_handover(conn: sqlite3.Connection, handover_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT id, start_utc, end_utc, status, opened_at, closed_at "
        "FROM handovers WHERE id = ?",
        (handover_id,),
    ).fetchone()
    if row is None:
        raise HandoverNotFound(handover_id)
    return row


def list_handovers(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, start_utc, end_utc, status, opened_at, closed_at "
        "FROM handovers ORDER BY id"
    ).fetchall()


def list_entries(conn: sqlite3.Connection, handover_id: int,
                 *, frozen: bool) -> list[dict]:
    """One line per snapshot item.

    ``frozen=True`` (closed sheets) reads the values saved at close;
    ``frozen=False`` reads the live actual-broadcast record, if any.
    """
    frozen_actual = (
        "h.final_actual_air_utc AS actual_air_utc, "
        "h.final_actual_handover_id AS actual_handover_id"
        if frozen else
        "b.actual_air_utc AS actual_air_utc, b.handover_id AS actual_handover_id"
    )
    join = "" if frozen else (
        "LEFT JOIN broadcast_log b "
        "ON b.show_id = h.show_id AND b.episode_no = h.episode_no "
    )
    rows = conn.execute(
        f"SELECT h.handover_id, s.name AS show_name, h.show_id, h.episode_no, "
        f"       h.planned_air_utc, h.status_at_open, h.original_handover_id, "
        f"       {frozen_actual} "
        f"FROM handover_items h JOIN shows s ON s.id = h.show_id {join}"
        f"WHERE h.handover_id = ? "
        f"ORDER BY h.planned_air_utc, h.show_id, h.episode_no",
        (handover_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def episode_record(conn: sqlite3.Connection, show_id: int,
                   episode_no: int) -> sqlite3.Row | None:
    """The single actual-broadcast record of an episode, if any."""
    return conn.execute(
        "SELECT handover_id, actual_air_utc, registered_at FROM broadcast_log "
        "WHERE show_id = ? AND episode_no = ?",
        (show_id, episode_no),
    ).fetchone()


def owner_of(conn: sqlite3.Connection, show_id: int,
             episode_no: int) -> int | None:
    """Earliest open handover whose snapshot lists this episode."""
    row = conn.execute(
        "SELECT MIN(h.handover_id) AS owner FROM handover_items h "
        "JOIN handovers ho ON ho.id = h.handover_id "
        "WHERE h.show_id = ? AND h.episode_no = ? AND ho.status = 'open'",
        (show_id, episode_no),
    ).fetchone()
    return row["owner"] if row and row["owner"] is not None else None


def _owner_before(conn: sqlite3.Connection, show_id: int, episode_no: int,
                  exclude_handover: int) -> int | None:
    row = conn.execute(
        "SELECT MIN(h.handover_id) AS owner FROM handover_items h "
        "JOIN handovers ho ON ho.id = h.handover_id "
        "WHERE h.show_id = ? AND h.episode_no = ? AND ho.status = 'open' "
        "  AND h.handover_id <> ?",
        (show_id, episode_no, exclude_handover),
    ).fetchone()
    return row["owner"] if row and row["owner"] is not None else None


# --------------------------------------------------------------------------- #
# Open: snapshot the planned episodes inside [start, end)
# --------------------------------------------------------------------------- #

def _snapshot_episodes(conn: sqlite3.Connection, start: datetime,
                       end: datetime) -> list[sqlite3.Row]:
    """Committed episodes whose planned UTC instant lies in ``[start, end)``.

    The materialised table is queried through its index with a slightly
    widened, whole-second string range, then filtered exactly on parsed
    datetimes.  The widening keeps the string comparison correct even when a
    stored instant carries fractional seconds (``…:00.5Z`` sorts before
    ``…:00Z`` lexicographically).
    """
    start = start.astimezone(timezone.utc)
    end = end.astimezone(timezone.utc)
    low = to_iso_z(start.replace(microsecond=0) - timedelta(seconds=1))
    high = to_iso_z(end.replace(microsecond=0) + timedelta(seconds=1))
    rows = conn.execute(
        "SELECT e.show_id, e.episode_no, e.status, e.air_utc "
        "FROM episodes e WHERE e.air_utc >= ? AND e.air_utc < ? "
        "ORDER BY e.air_utc, e.show_id, e.episode_no",
        (low, high),
    ).fetchall()
    return [
        row for row in rows
        if start <= parse_iso_utc(row["air_utc"]) < end
    ]


def open_handover(conn: sqlite3.Connection, start: datetime,
                  end: datetime) -> int:
    """Create a handover and snapshot the schedule for its UTC window."""
    start_utc = to_iso_z(start)
    end_utc = to_iso_z(end)
    with write_tx(conn):
        opened_at = _now_utc()
        cur = conn.execute(
            "INSERT INTO handovers (start_utc, end_utc, status, opened_at) "
            "VALUES (?, ?, 'open', ?)",
            (start_utc, end_utc, opened_at),
        )
        handover_id = cur.lastrowid

        for ep in _snapshot_episodes(conn, start, end):
            original = _owner_before(conn, ep["show_id"], ep["episode_no"],
                                     handover_id)
            conn.execute(
                "INSERT INTO handover_items "
                "(handover_id, show_id, episode_no, planned_air_utc, "
                " status_at_open, original_handover_id) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (handover_id, ep["show_id"], ep["episode_no"],
                 ep["air_utc"], ep["status"], original),
            )
    return handover_id


# --------------------------------------------------------------------------- #
# Register actual air time
# --------------------------------------------------------------------------- #

def register_broadcast(conn: sqlite3.Connection, handover_id: int,
                       show_id: int, episode_no: int, actual_utc: str) -> int:
    """Book the actual broadcast instant; return the sheet it was booked on.

    If ``handover_id`` lists the episode but another open sheet owns it, the
    record is redirected to the owner (cross-shift broadcasts stay on the
    original sheet).  A registration aimed at a closed sheet is rejected.
    """
    with write_tx(conn):
        handover = get_handover(conn, handover_id)
        owner = owner_of(conn, show_id, episode_no)

        if handover["status"] != STATUS_OPEN:
            raise HandoverClosed(handover_id, owner)

        item = conn.execute(
            "SELECT 1 FROM handover_items "
            "WHERE handover_id = ? AND show_id = ? AND episode_no = ?",
            (handover_id, show_id, episode_no),
        ).fetchone()
        if item is None:
            raise EpisodeNotOnHandover(show_id, episode_no, handover_id)
        if owner is None:  # defensive: the sheet itself must be open then
            owner = handover_id

        existing = episode_record(conn, show_id, episode_no)
        if existing is not None:
            raise DuplicateBroadcast(show_id, episode_no,
                                     existing["handover_id"])

        try:
            conn.execute(
                "INSERT INTO broadcast_log "
                "(handover_id, show_id, episode_no, actual_air_utc, registered_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (owner, show_id, episode_no, actual_utc, _now_utc()),
            )
        except sqlite3.IntegrityError:
            # A concurrent registration for the same episode slipped in
            # between our read and write; keep the first one.
            existing = episode_record(conn, show_id, episode_no)
            raise DuplicateBroadcast(
                show_id, episode_no,
                existing["handover_id"] if existing else owner,
            )
    return owner


# --------------------------------------------------------------------------- #
# Close: freeze the result, keep broadcast times registered before close
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class CloseResult:
    handover_id: int
    status: str
    start_utc: str
    end_utc: str
    opened_at: str
    closed_at: str
    entries: list[dict]
    missing: list[dict]


def _missing(entries: list[dict]) -> list[dict]:
    return [
        {
            "show_id": e["show_id"],
            "show_name": e["show_name"],
            "episode_no": e["episode_no"],
            "planned_air_utc": e["planned_air_utc"],
            "reason": (_REASON_OWNED if e["original_handover_id"]
                       else _REASON_MISSING),
        }
        for e in entries if e["actual_air_utc"] is None
    ]


def _result(handover: sqlite3.Row, entries: list[dict],
            closed_at: str) -> CloseResult:
    return CloseResult(
        handover_id=handover["id"],
        status=handover["status"],
        start_utc=handover["start_utc"],
        end_utc=handover["end_utc"],
        opened_at=handover["opened_at"],
        closed_at=closed_at,
        entries=entries,
        missing=_missing(entries),
    )


def close_handover(conn: sqlite3.Connection, handover_id: int) -> CloseResult:
    """Freeze the sheet: save actual times, mark lines with no record missing.

    Registration and close share the database write lock, so a registration
    that commits first is included here and one that arrives afterwards is
    rejected by :func:`register_broadcast`.
    """
    with write_tx(conn):
        handover = get_handover(conn, handover_id)
        if handover["status"] != STATUS_OPEN:
            raise HandoverClosed(handover_id)

        entries = list_entries(conn, handover_id, frozen=False)
        for entry in entries:
            conn.execute(
                "UPDATE handover_items "
                "SET final_actual_air_utc = ?, final_actual_handover_id = ? "
                "WHERE handover_id = ? AND show_id = ? AND episode_no = ?",
                (
                    entry["actual_air_utc"],
                    entry["actual_handover_id"],
                    handover_id,
                    entry["show_id"],
                    entry["episode_no"],
                ),
            )

        closed_at = _now_utc()
        conn.execute(
            "UPDATE handovers SET status = 'closed', closed_at = ? WHERE id = ?",
            (closed_at, handover_id),
        )
        handover = get_handover(conn, handover_id)

    return _result(handover, entries, closed_at)


def closed_result(conn: sqlite3.Connection, handover_id: int) -> CloseResult:
    """Recompose the frozen result of a closed handover by its number."""
    handover = get_handover(conn, handover_id)
    if handover["status"] != STATUS_CLOSED:
        raise HandoverStillOpen(handover_id)
    entries = list_entries(conn, handover_id, frozen=True)
    return _result(handover, entries, handover["closed_at"])


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
