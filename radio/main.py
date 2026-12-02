"""FastAPI application: editor endpoints and the UTC schedule query."""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse, RedirectResponse

from . import db
from .db import CollisionError, connect, rebuild_episodes, write_tx
from .handover import (
    HandoverError as HandoverDomainError,
    close_handover,
    closed_result,
    get_handover,
    list_entries,
    list_handovers,
    open_handover,
    register_broadcast,
)
from .schemas import (
    BroadcastOut,
    BroadcastRegister,
    EpisodeOut,
    HandoverCloseOut,
    HandoverDetailOut,
    HandoverItemOut,
    HandoverOpen,
    HandoverOut,
    MissingItemOut,
    OverrideUpsert,
    ScheduleRow,
    ShowCreate,
    ShowOut,
    SlotRuleOut,
    SlotUpdate,
)
from .scheduling import (
    get_timezone,
    monday_of,
    parse_iso_utc,
    to_iso_z,
)


@asynccontextmanager
async def lifespan(app: FastAPI) -> Any:
    import os

    db.init_db(seed=os.environ.get("RADIO_SEED", "0") == "1")
    yield


app = FastAPI(
    title="社区电台周播节目单 API",
    description=(
        "Manage weekly radio shows with IANA timezones, DST-aware scheduling "
        "(gap -> skip, fold -> earlier instant), per-episode overrides and "
        "transactional same-instant collision rejection. "
        "Try the demo flow in **Try it out** below."
    ),
    version="1.0.0",
    lifespan=lifespan,
)


def get_conn() -> sqlite3.Connection:
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


@app.exception_handler(HandoverDomainError)
async def _handover_error_handler(request, exc: HandoverDomainError):
    """Map handover domain errors (404/409/…) to HTTP responses."""
    headers = ({"X-Handover-Id": str(exc.owner_id)}
               if exc.owner_id is not None else None)
    return JSONResponse(status_code=exc.status_code,
                        content={"detail": exc.detail}, headers=headers)


# --------------------------------------------------------------------------- #
# Health / docs
# --------------------------------------------------------------------------- #

@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/health", tags=["meta"])
def health(conn: sqlite3.Connection = Depends(get_conn)) -> dict[str, str]:
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    return {"status": "ok", "journal_mode": str(mode).lower()}


# --------------------------------------------------------------------------- #
# Shows
# --------------------------------------------------------------------------- #

@app.post("/shows", response_model=ShowOut, status_code=201, tags=["shows"])
def create_show(payload: ShowCreate,
                conn: sqlite3.Connection = Depends(get_conn)) -> ShowOut:
    try:
        get_timezone(payload.timezone)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    first_monday = monday_of(payload.first_week_start)
    try:
        with write_tx(conn):
            cur = conn.execute(
                "INSERT INTO shows (name, timezone, first_monday, num_weeks) "
                "VALUES (?, ?, ?, ?)",
                (payload.name, payload.timezone,
                 first_monday.isoformat(), payload.num_weeks),
            )
            show_id = cur.lastrowid
            conn.execute(
                "INSERT INTO slot_rules (show_id, valid_from_week, weekday, hour, minute) "
                "VALUES (?, 1, ?, ?, ?)",
                (show_id, payload.weekday_number, payload.hour, payload.minute),
            )
            rebuild_episodes(conn, show_id)
    except sqlite3.IntegrityError as exc:
        _raise_integrity(exc)
    return _get_show(conn, show_id)


@app.get("/shows", response_model=list[ShowOut], tags=["shows"])
def list_shows(conn: sqlite3.Connection = Depends(get_conn)) -> list[ShowOut]:
    rows = conn.execute(
        "SELECT id, name, timezone, first_monday, num_weeks FROM shows ORDER BY id"
    ).fetchall()
    return [ShowOut(**dict(row)) for row in rows]


@app.get("/shows/{show_id}", response_model=ShowOut, tags=["shows"])
def get_show(show_id: int, conn: sqlite3.Connection = Depends(get_conn)) -> ShowOut:
    return _get_show(conn, show_id)


def _get_show(conn: sqlite3.Connection, show_id: int) -> ShowOut:
    row = conn.execute(
        "SELECT id, name, timezone, first_monday, num_weeks FROM shows WHERE id = ?",
        (show_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"show {show_id} not found")
    return ShowOut(**dict(row))


# --------------------------------------------------------------------------- #
# Regular slot changes (from a given week onward)
# --------------------------------------------------------------------------- #

@app.put("/shows/{show_id}/slot", response_model=list[SlotRuleOut],
         tags=["editor: regular slot"])
def update_slot(show_id: int, payload: SlotUpdate,
                conn: sqlite3.Connection = Depends(get_conn)) -> list[SlotRuleOut]:
    _ensure_show(conn, show_id)
    if payload.valid_from_week < 1:
        raise HTTPException(422, "valid_from_week must be >= 1")
    try:
        with write_tx(conn):
            conn.execute(
                "INSERT INTO slot_rules (show_id, valid_from_week, weekday, hour, minute) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (show_id, valid_from_week) DO UPDATE SET "
                "weekday = excluded.weekday, hour = excluded.hour, minute = excluded.minute",
                (show_id, payload.valid_from_week,
                 payload.weekday_number, payload.hour, payload.minute),
            )
            try:
                rebuild_episodes(conn, show_id)
            except CollisionError as exc:
                raise HTTPException(status_code=409, detail=_conflict_detail(exc))
    except sqlite3.IntegrityError as exc:
        _raise_integrity(exc)
    return list_slot_rules(show_id, conn)


@app.get("/shows/{show_id}/slot-rules", response_model=list[SlotRuleOut],
         tags=["editor: regular slot"])
def list_slot_rules(show_id: int,
                    conn: sqlite3.Connection = Depends(get_conn)) -> list[SlotRuleOut]:
    _ensure_show(conn, show_id)
    rows = conn.execute(
        "SELECT valid_from_week, weekday, hour, minute FROM slot_rules "
        "WHERE show_id = ? ORDER BY valid_from_week",
        (show_id,),
    ).fetchall()
    return [SlotRuleOut(**dict(row)) for row in rows]


# --------------------------------------------------------------------------- #
# Per-episode overrides (fixed UTC instant or suspension); number never changes
# --------------------------------------------------------------------------- #

@app.put("/shows/{show_id}/episodes/{episode_no}", response_model=EpisodeOut,
         tags=["editor: single episode"])
def upsert_override(show_id: int, episode_no: int, payload: OverrideUpsert,
                    conn: sqlite3.Connection = Depends(get_conn)) -> EpisodeOut:
    show = _ensure_show(conn, show_id)
    if not 1 <= episode_no <= show.num_weeks:
        raise HTTPException(
            422,
            f"episode_no {episode_no} out of range 1..{show.num_weeks}",
        )
    if payload.action == "reschedule" and payload.air_utc is None:
        raise HTTPException(422, "air_utc is required when action is 'reschedule'")

    try:
        with write_tx(conn):
            if payload.action == "clear":
                conn.execute(
                    "DELETE FROM episode_overrides WHERE show_id = ? AND episode_no = ?",
                    (show_id, episode_no),
                )
            else:
                air_utc = (
                    to_iso_z(payload.air_utc) if payload.air_utc is not None else None
                )
                conn.execute(
                    "INSERT INTO episode_overrides (show_id, episode_no, action, air_utc, note) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT (show_id, episode_no) DO UPDATE SET "
                    "action = excluded.action, air_utc = excluded.air_utc, "
                    "note = excluded.note",
                    (show_id, episode_no, payload.action, air_utc, payload.note),
                )
            try:
                rebuild_episodes(conn, show_id)
            except CollisionError as exc:
                raise HTTPException(status_code=409, detail=_conflict_detail(exc))
    except sqlite3.IntegrityError as exc:
        _raise_integrity(exc)

    row = conn.execute(
        "SELECT e.show_id, s.name AS show_name, e.episode_no, e.status, e.air_utc, e.local_date "
        "FROM episodes e JOIN shows s ON s.id = e.show_id "
        "WHERE e.show_id = ? AND e.episode_no = ?",
        (show_id, episode_no),
    ).fetchone()
    return EpisodeOut(**_with_utc(row))


@app.get("/shows/{show_id}/episodes", response_model=list[EpisodeOut],
         tags=["editor: single episode"])
def list_episodes(show_id: int,
                  conn: sqlite3.Connection = Depends(get_conn)) -> list[EpisodeOut]:
    _ensure_show(conn, show_id)
    rows = conn.execute(
        "SELECT e.show_id, s.name AS show_name, e.episode_no, e.status, e.air_utc, e.local_date "
        "FROM episodes e JOIN shows s ON s.id = e.show_id "
        "WHERE e.show_id = ? ORDER BY e.episode_no",
        (show_id,),
    ).fetchall()
    return [EpisodeOut(**_with_utc(row)) for row in rows]


# --------------------------------------------------------------------------- #
# Schedule query: half-open UTC range [start, end), one indexed range scan
# --------------------------------------------------------------------------- #

@app.get("/schedule", response_model=list[ScheduleRow], tags=["schedule"])
def get_schedule(
    start: datetime = Query(description="Range start (inclusive), timezone-aware"),
    end: datetime = Query(description="Range end (exclusive), timezone-aware"),
    conn: sqlite3.Connection = Depends(get_conn),
) -> list[ScheduleRow]:
    if start.tzinfo is None or end.tzinfo is None:
        raise HTTPException(422, "start and end must be timezone-aware ISO-8601 datetimes")
    if not end > start:
        raise HTTPException(422, "end must be strictly after start")
    start_utc = to_iso_z(start)
    end_utc = to_iso_z(end)
    # Only episodes that actually go on air have an air_utc and are indexed.
    rows = conn.execute(
        "SELECT e.show_id, s.name AS show_name, e.episode_no, e.status, "
        "       e.air_utc, e.local_date "
        "FROM episodes e JOIN shows s ON s.id = e.show_id "
        "WHERE e.air_utc >= ? AND e.air_utc < ? "
        "ORDER BY e.air_utc, e.show_id, e.episode_no",
        (start_utc, end_utc),
    ).fetchall()
    return [ScheduleRow(**_with_utc(row)) for row in rows]


# --------------------------------------------------------------------------- #
# Shift handovers (交班)
# --------------------------------------------------------------------------- #

@app.post("/handovers", response_model=HandoverDetailOut, status_code=201,
          tags=["handover"])
def open_shift(payload: HandoverOpen,
               conn: sqlite3.Connection = Depends(get_conn)) -> HandoverDetailOut:
    """Open a shift over ``[start_utc, end_utc)`` and snapshot the schedule.

    The opening list is taken from the committed schedule currently being
    served; later reschedules or cancellations do not rewrite it.  If another
    open sheet already owns an episode, the new line shows that sheet number in
    ``original_handover_id`` and the actual air time stays on the original sheet.
    """
    handover_id = open_handover(conn, payload.start_utc, payload.end_utc)
    return _handover_detail(conn, handover_id)


@app.get("/handovers", response_model=list[HandoverOut], tags=["handover"])
def list_shift_handovers(
    conn: sqlite3.Connection = Depends(get_conn),
) -> list[HandoverOut]:
    return [_handover_out(row) for row in list_handovers(conn)]


@app.get("/handovers/{handover_id}", response_model=HandoverDetailOut,
         tags=["handover"])
def get_shift_handover(handover_id: int,
                       conn: sqlite3.Connection = Depends(get_conn)
                       ) -> HandoverDetailOut:
    """Opening list plus actual air times (frozen once closed)."""
    return _handover_detail(conn, handover_id)


@app.post("/handovers/{handover_id}/broadcasts", response_model=BroadcastOut,
          status_code=201, tags=["handover"])
def register_shift_broadcast(handover_id: int, payload: BroadcastRegister,
                             conn: sqlite3.Connection = Depends(get_conn)
                             ) -> BroadcastOut:
    """Register the actual UTC start instant for a listed episode.

    Cross-shift broadcasts are booked on the sheet that owns the episode; the
    response's ``handover_id`` tells the operator which sheet the record
    actually landed on.  Aiming a registration at a closed sheet returns 409
    with the owning open sheet in the ``X-Handover-Id`` header, if any.
    """
    booked_on = register_broadcast(
        conn, handover_id, payload.show_id, payload.episode_no,
        to_iso_z(payload.actual_air_utc),
    )

    row = conn.execute(
        "SELECT b.handover_id, b.show_id, s.name AS show_name, b.episode_no, "
        "       b.actual_air_utc, b.registered_at "
        "FROM broadcast_log b JOIN shows s ON s.id = b.show_id "
        "WHERE b.show_id = ? AND b.episode_no = ?",
        (payload.show_id, payload.episode_no),
    ).fetchone()
    assert row is not None and row["handover_id"] == booked_on
    return BroadcastOut(**_with_utc(row))


@app.post("/handovers/{handover_id}/close", response_model=HandoverCloseOut,
          tags=["handover"])
def close_shift_handover(handover_id: int,
                         conn: sqlite3.Connection = Depends(get_conn)
                         ) -> HandoverCloseOut:
    """Close the shift, freezing the roster and reporting missing episodes.

    Only registrations committed before this close appear in the result;
    registrations racing the close are serialised by SQLite, and one arriving
    after the freeze is rejected with ``409``.
    """
    return _close_out(close_handover(conn, handover_id))


@app.get("/handovers/{handover_id}/result", response_model=HandoverCloseOut,
         tags=["handover"])
def get_shift_result(handover_id: int,
                     conn: sqlite3.Connection = Depends(get_conn)
                     ) -> HandoverCloseOut:
    """Look up a closed handover's result by its number."""
    return _close_out(closed_result(conn, handover_id))


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _ensure_show(conn: sqlite3.Connection, show_id: int):
    row = conn.execute(
        "SELECT id, name, timezone, first_monday, num_weeks FROM shows WHERE id = ?",
        (show_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"show {show_id} not found")
    from .scheduling import ShowSpec
    from datetime import date as date_type

    return ShowSpec(
        id=row["id"], timezone=row["timezone"],
        first_monday=date_type.fromisoformat(row["first_monday"]),
        num_weeks=row["num_weeks"],
    )


def _close_out(result) -> HandoverCloseOut:
    return HandoverCloseOut(
        id=result.handover_id,
        status=result.status,
        start_utc=parse_iso_utc(result.start_utc),
        end_utc=parse_iso_utc(result.end_utc),
        opened_at=parse_iso_utc(result.opened_at),
        closed_at=parse_iso_utc(result.closed_at),
        entries=[_item_out(e) for e in result.entries],
        missing=[MissingItemOut(**_with_utc(m)) for m in result.missing],
    )


def _handover_out(row: sqlite3.Row) -> HandoverOut:
    data = _with_utc(dict(row))
    return HandoverOut(**data)


def _handover_detail(conn: sqlite3.Connection, handover_id: int) -> HandoverDetailOut:
    handover = get_handover(conn, handover_id)
    entries = list_entries(conn, handover_id,
                           frozen=handover["status"] == "closed")
    return HandoverDetailOut(
        **_with_utc(dict(handover)),
        items=[_item_out(e) for e in entries],
    )


def _item_out(entry: dict[str, Any]) -> HandoverItemOut:
    data = _with_utc(entry)
    return HandoverItemOut(
        show_id=data["show_id"],
        show_name=data["show_name"],
        episode_no=data["episode_no"],
        planned_air_utc=data["planned_air_utc"],
        status_at_open=data["status_at_open"],
        original_handover_id=data.get("original_handover_id"),
        actual_air_utc=data.get("actual_air_utc"),
        actual_handover_id=data.get("actual_handover_id"),
    )


def _with_utc(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    data = dict(row)
    for key in ("air_utc", "actual_air_utc", "planned_air_utc",
                "start_utc", "end_utc", "opened_at", "closed_at",
                "registered_at"):
        if data.get(key):
            data[key] = parse_iso_utc(data[key])
    return data


def _conflict_detail(exc: CollisionError) -> dict[str, Any]:
    return {
        "error": "collision",
        "message": str(exc),
        "conflicts": [dict(row) for row in exc.conflicts],
    }


def _raise_integrity(exc: sqlite3.IntegrityError) -> None:
    message = str(exc)
    if "ux_episodes_air_utc" in message:
        raise HTTPException(status_code=409,
                            detail="collision: another episode already occupies that UTC instant")
    if "UNIQUE" in message and "shows.name" in message:
        raise HTTPException(status_code=409, detail="a show with that name already exists")
    raise HTTPException(status_code=409, detail=message)
