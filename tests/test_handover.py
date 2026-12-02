"""End-to-end tests for shift handovers (交班).

Scenarios covered:
* opening snapshots the committed schedule over a half-open UTC window;
* later reschedule / cancellation leaves the opening list intact;
* an episode already owned by another open sheet is listed with its original
  sheet number, and its actual time is booked on the original sheet;
* a reschedule across shift boundaries: the actual time registered from the
  later shift still lands on the original sheet;
* close saves actual times, reports missing show/episode numbers, and the
  result is retrievable by sheet number;
* a registration and a close racing in the database: the first committed
  registration is included, one after close is rejected.
"""

from __future__ import annotations

import os
import threading
from datetime import datetime, timezone

import pytest

os.environ.setdefault("RADIO_DB_PATH", "/tmp/radio_test.db")
os.environ.setdefault("RADIO_SEED", "0")

from fastapi.testclient import TestClient  # noqa: E402

from radio import db  # noqa: E402
from radio import handover  # noqa: E402
from radio.main import app  # noqa: E402


@pytest.fixture()
def client(tmp_path, monkeypatch):
    path = str(tmp_path / "handover.db")
    monkeypatch.setenv("RADIO_DB_PATH", path)
    db.DEFAULT_DB_PATH = path
    db.init_db(path)
    with TestClient(app) as c:
        yield c


def _show(client, name="Shift Show", tz="UTC", weekday="monday",
          hour=10, minute=0, weeks=52) -> dict:
    resp = client.post("/shows", json={
        "name": name, "timezone": tz, "first_week_start": "2026-01-05",
        "num_weeks": weeks, "weekday": weekday, "hour": hour, "minute": minute,
    })
    assert resp.status_code == 201, resp.text
    return resp.json()


def _open(client, start, end) -> dict:
    resp = client.post("/handovers", json={"start_utc": start, "end_utc": end})
    assert resp.status_code == 201, resp.text
    return resp.json()


# --------------------------------------------------------------------------- #
# Opening snapshot
# --------------------------------------------------------------------------- #

def test_open_snapshots_half_open_window_with_show_episode_and_planned_time(client):
    show = _show(client)  # Mondays 10:00 UTC -> ep1 2026-01-05T10:00Z, weekly
    # Window includes ep1 (start boundary) and excludes ep2 (end boundary).
    sheet = _open(client, "2026-01-05T10:00:00Z", "2026-01-12T10:00:00Z")
    assert sheet["status"] == "open"
    assert [(i["show_id"], i["episode_no"], i["planned_air_utc"],
             i["status_at_open"])
            for i in sheet["items"]] == [
        (show["id"], 1, "2026-01-05T10:00:00Z", "scheduled"),
    ]

    # Ep2 is excluded at the exclusive end, and appears once the window opens.
    sheet2 = _open(client, "2026-01-12T10:00:00Z", "2026-01-19T10:00:00Z")
    assert [i["episode_no"] for i in sheet2["items"]] == [2]


def test_reschedule_and_cancel_after_open_do_not_change_opening_list(client):
    show = _show(client)
    sheet = _open(client, "2026-01-05T10:00:00Z", "2026-01-12T10:00:00Z")
    sid = show["id"]

    # After opening: move ep1 to a different instant, then cancel ep2.
    r = client.put(f"/shows/{sid}/episodes/1", json={
        "action": "reschedule", "air_utc": "2026-01-20T10:00:00Z",
    })
    assert r.status_code == 200, r.text
    r = client.put(f"/shows/{sid}/episodes/2", json={"action": "cancel"})
    assert r.status_code == 200, r.text

    # The original sheet still shows what was promised at handover time.
    got = client.get(f"/handovers/{sheet['id']}").json()
    line = got["items"][0]
    assert line["planned_air_utc"] == "2026-01-05T10:00:00Z"
    assert line["status_at_open"] == "scheduled"
    assert line["actual_air_utc"] is None

    # A sheet opened after the edits snapshots the new committed schedule.
    later = _open(client, "2026-01-20T10:00:00Z", "2026-01-21T00:00:00Z")
    assert [(i["episode_no"], i["status_at_open"]) for i in later["items"]] == [
        (1, "rescheduled"),
    ]


# --------------------------------------------------------------------------- #
# Ownership and cross-shift registration
# --------------------------------------------------------------------------- #

def test_episode_owned_by_another_open_sheet_is_listed_with_original_number(client):
    show = _show(client)
    first = _open(client, "2026-01-05T00:00:00Z", "2026-01-06T00:00:00Z")
    second = _open(client, "2026-01-05T00:00:00Z", "2026-01-06T00:00:00Z")

    line = second["items"][0]
    assert line["episode_no"] == 1
    assert line["original_handover_id"] == first["id"]

    # Registering through the new sheet books the record on the original sheet.
    resp = client.post(f"/handovers/{second['id']}/broadcasts", json={
        "show_id": show["id"], "episode_no": 1,
        "actual_air_utc": "2026-01-05T10:03:00Z",
    })
    assert resp.status_code == 201, resp.text
    booked = resp.json()
    assert booked["handover_id"] == first["id"]

    first_detail = client.get(f"/handovers/{first['id']}").json()
    assert first_detail["items"][0]["actual_air_utc"] == "2026-01-05T10:03:00Z"
    second_detail = client.get(f"/handovers/{second['id']}").json()
    # The new sheet shows the original number and the actual record location.
    assert second_detail["items"][0]["original_handover_id"] == first["id"]
    assert second_detail["items"][0]["actual_handover_id"] == first["id"]


def test_rescheduled_across_shifts_registers_on_original_sheet(client):
    show = _show(client)
    sid = show["id"]
    first = _open(client, "2026-01-05T00:00:00Z", "2026-01-12T00:00:00Z")

    # "节目临时改到下一班起播": ep1 moves from 2026-01-05T10Z into shift 2.
    r = client.put(f"/shows/{sid}/episodes/1", json={
        "action": "reschedule", "air_utc": "2026-01-12T15:00:00Z",
    })
    assert r.status_code == 200, r.text
    second = _open(client, "2026-01-12T12:00:00Z", "2026-01-13T00:00:00Z")

    line = second["items"][0]
    assert line["episode_no"] == 1
    assert line["planned_air_utc"] == "2026-01-12T15:00:00Z"
    assert line["original_handover_id"] == first["id"]

    # 跨班起播也记在原单: registering from shift 2 lands on shift 1.
    r = client.post(f"/handovers/{second['id']}/broadcasts", json={
        "show_id": sid, "episode_no": 1, "actual_air_utc": "2026-01-12T15:05:00Z",
    })
    assert r.status_code == 201, r.text
    assert r.json()["handover_id"] == first["id"]

    assert (client.get(f"/handovers/{first['id']}").json()["items"][0]
            ["actual_air_utc"]) == "2026-01-12T15:05:00Z"
    # The original sheet still records the original planned instant.
    assert (client.get(f"/handovers/{first['id']}").json()["items"][0]
            ["planned_air_utc"]) == "2026-01-05T10:00:00Z"


def test_registration_outside_the_sheet_is_rejected(client):
    show = _show(client)
    sheet = _open(client, "2026-01-05T00:00:00Z", "2026-01-06T00:00:00Z")
    r = client.post(f"/handovers/{sheet['id']}/broadcasts", json={
        "show_id": show["id"], "episode_no": 2,
        "actual_air_utc": "2026-01-12T10:05:00Z",
    })
    assert r.status_code == 409


# --------------------------------------------------------------------------- #
# Close and result lookup
# --------------------------------------------------------------------------- #

def test_close_saves_actual_times_and_reports_missing(client):
    a = _show(client, name="A")
    b = _show(client, name="B", hour=11)
    # Both A ep1 (10:00) and B ep1 (11:00) fall inside this window.
    sheet = _open(client, "2026-01-05T00:00:00Z", "2026-01-06T00:00:00Z")
    assert [i["show_id"] for i in sheet["items"]] == [a["id"], b["id"]]

    r = client.post(f"/handovers/{sheet['id']}/broadcasts", json={
        "show_id": a["id"], "episode_no": 1,
        "actual_air_utc": "2026-01-05T10:02:00Z",
    })
    assert r.status_code == 201, r.text

    closed = client.post(f"/handovers/{sheet['id']}/close")
    assert closed.status_code == 200, closed.text
    body = closed.json()
    assert body["status"] == "closed"
    entry_a = next(e for e in body["entries"] if e["show_id"] == a["id"])
    assert entry_a["actual_air_utc"] == "2026-01-05T10:02:00Z"
    assert entry_a["actual_handover_id"] == sheet["id"]
    missing = {(m["show_id"], m["episode_no"], m["show_name"])
               for m in body["missing"]}
    assert missing == {(b["id"], 1, "B")}

    # Result is retrievable by sheet number and equals the close response.
    result = client.get(f"/handovers/{sheet['id']}/result")
    assert result.status_code == 200
    assert result.json() == body

    # Closing again is rejected.
    assert client.post(f"/handovers/{sheet['id']}/close").status_code == 409


def test_registration_after_close_is_rejected(client):
    show = _show(client)
    sheet = _open(client, "2026-01-05T00:00:00Z", "2026-01-06T00:00:00Z")
    assert client.post(f"/handovers/{sheet['id']}/close").status_code == 200

    r = client.post(f"/handovers/{sheet['id']}/broadcasts", json={
        "show_id": show["id"], "episode_no": 1,
        "actual_air_utc": "2026-01-05T10:01:00Z",
    })
    assert r.status_code == 409

    result = client.get(f"/handovers/{sheet['id']}/result").json()
    assert result["entries"][0]["actual_air_utc"] is None
    assert result["missing"][0]["episode_no"] == 1


def test_result_of_open_sheet_is_not_available(client):
    _show(client)
    sheet = _open(client, "2026-01-05T00:00:00Z", "2026-01-06T00:00:00Z")
    assert client.get(f"/handovers/{sheet['id']}/result").status_code == 409


# --------------------------------------------------------------------------- #
# Registration vs close race (database serialisation)
# --------------------------------------------------------------------------- #

def _seed_show_and_sheet(path: str) -> tuple[int, int]:
    conn = db.connect(path)
    with db.write_tx(conn):
        cur = conn.execute(
            "INSERT INTO shows (name, timezone, first_monday, num_weeks) "
            "VALUES ('Race', 'UTC', '2026-01-05', 52)")
        sid = cur.lastrowid
        conn.execute(
            "INSERT INTO slot_rules (show_id, valid_from_week, weekday, hour, minute) "
            "VALUES (?, 1, 1, 10, 0)", (sid,))
        db.rebuild_episodes(conn, sid)
    hid = handover.open_handover(
        conn,
        datetime(2026, 1, 5, tzinfo=timezone.utc),
        datetime(2026, 1, 6, tzinfo=timezone.utc),
    )
    conn.close()
    return sid, hid


def test_registration_committed_before_close_is_included_in_result(tmp_path):
    path = str(tmp_path / "race1.db")
    db.init_db(path)
    sid, hid = _seed_show_and_sheet(path)

    # Hold an explicit write transaction open in another thread, insert the
    # registration, then let the close run; it must wait and include it.
    inserted = threading.Event()
    may_commit = threading.Event()
    errors: list[Exception] = []

    def hold_registration():
        writer = db.connect(path)  # created inside the thread it will use
        try:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute(
                "INSERT INTO broadcast_log "
                "(handover_id, show_id, episode_no, actual_air_utc, registered_at) "
                "VALUES (?, ?, 1, '2026-01-05T10:04:00Z', '2026-12-02T00:00:00Z')",
                (hid, sid),
            )
            inserted.set()
            may_commit.wait(timeout=10)
            writer.commit()
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)
            inserted.set()
        finally:
            writer.close()

    t = threading.Thread(target=hold_registration)
    t.start()
    assert inserted.wait(timeout=5)

    # The close blocks on the open write transaction; let the registration
    # commit and then collect the close result.
    closers: list[object] = []

    def run_close():
        conn = db.connect(path)
        try:
            closers.append(handover.close_handover(conn, hid))
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)
        finally:
            conn.close()

    c = threading.Thread(target=run_close)
    c.start()
    may_commit.set()
    t.join(timeout=10)
    c.join(timeout=10)
    assert not t.is_alive() and not c.is_alive()
    assert not errors

    result = closers[0]
    assert result.entries[0]["actual_air_utc"] == "2026-01-05T10:04:00Z"
    assert result.missing == []


def test_registration_after_close_commit_is_rejected(tmp_path):
    path = str(tmp_path / "race2.db")
    db.init_db(path)
    sid, hid = _seed_show_and_sheet(path)

    closer = db.connect(path)
    handover.close_handover(closer, hid)
    closer.close()

    writer = db.connect(path)
    with pytest.raises(handover.HandoverClosed):
        handover.register_broadcast(
            writer, hid, sid, 1, "2026-01-05T10:04:00Z")
    writer.close()


def test_concurrent_close_and_register_hold_the_invariant(tmp_path):
    """Whichever commits first wins; a successful registration is never lost."""
    path = str(tmp_path / "race3.db")
    db.init_db(path)
    sid, hid = _seed_show_and_sheet(path)

    outcomes: list[tuple[str, object]] = []
    barrier = threading.Barrier(2)

    def do_close():
        conn = db.connect(path)
        barrier.wait()
        try:
            result = handover.close_handover(conn, hid)
            outcomes.append(("closed", result))
        except Exception as exc:  # pragma: no cover
            outcomes.append(("close-error", exc))
        finally:
            conn.close()

    def do_register():
        conn = db.connect(path)
        barrier.wait()
        try:
            booked = handover.register_broadcast(
                conn, hid, sid, 1, "2026-01-05T10:04:00Z")
            outcomes.append(("registered", booked))
        except handover.HandoverClosed:
            outcomes.append(("rejected", None))
        finally:
            conn.close()

    threads = [threading.Thread(target=do_close),
               threading.Thread(target=do_register)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    for t in threads:
        assert not t.is_alive()

    kinds = {kind for kind, _ in outcomes}
    assert kinds == {"closed", "registered"} or kinds == {"closed", "rejected"}
    closed = next(payload for kind, payload in outcomes if kind == "closed")
    registered = [payload for kind, payload in outcomes if kind == "registered"]
    if registered:
        # A registration that committed first must be in the frozen result.
        assert closed.entries[0]["actual_air_utc"] == "2026-01-05T10:04:00Z"
    else:
        assert closed.entries[0]["actual_air_utc"] is None

    # Result lookup is always consistent with the close response.
    reader = db.connect(path)
    again = handover.closed_result(reader, hid)
    reader.close()
    assert again == closed


def test_open_and_closed_sheets_are_listable(client):
    _show(client)
    a = _open(client, "2026-01-05T00:00:00Z", "2026-01-06T00:00:00Z")
    client.post(f"/handovers/{a['id']}/close")
    listed = client.get("/handovers").json()
    assert [h["id"] for h in listed] == [a["id"]]
    assert listed[0]["status"] == "closed"
