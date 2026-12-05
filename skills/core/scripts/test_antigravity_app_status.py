"""Native step status values, read as the hosts define them.

The App (2.36.0) and agy (1.5.25) embed the same CortexStepStatus enum: UNSPECIFIED 0, PENDING 1,
RUNNING 2, DONE 3, INVALID 4, CLEARED 5, CANCELED 6, ERROR 7, GENERATING 8, WAITING 9, QUEUED 11,
INTERRUPTED 12. Only DONE is a finished call whose typed result can be read. CLEARED rows are
the host's own trimmed history (a run of the oldest steps of a long conversation, typed result
removed); CANCELED and ERROR rows have no typed result either. Rows here are synthetic.
"""
import pytest

import antigravity_app_store as store
from test_antigravity_app import CID, home  # noqa: F401
from test_antigravity_app_native import COMMAND, Store, command_payload, edit_args, edit_payload

pytestmark = pytest.mark.platform

IN_PROGRESS = {"PENDING": 1, "RUNNING": 2, "GENERATING": 8, "WAITING": 9, "QUEUED": 11}
# In progress, but never seen on a tool row at Stop: may never move on (an approval never given,
# a row left queued), so they are unverified, never Pending.
UNOBSERVED_IN_PROGRESS = {"PENDING": 1, "GENERATING": 8, "WAITING": 9, "QUEUED": 11}
NOT_DONE = {"UNSPECIFIED": 0, "INVALID": 4, "CLEARED": 5, "CANCELED": 6, "ERROR": 7, "INTERRUPTED": 12,
            "UNKNOWN": 13}


def test_the_host_enum_is_named():
    assert (store.STATUS_PENDING, store.STATUS_RUNNING, store.STATUS_DONE, store.STATUS_INVALID,
            store.STATUS_CLEARED, store.STATUS_CANCELED, store.STATUS_ERROR, store.STATUS_GENERATING,
            store.STATUS_WAITING, store.STATUS_QUEUED, store.STATUS_INTERRUPTED) == (1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 12)
    assert store.DONE_STATUSES == frozenset({3})
    assert store.IN_PROGRESS_STATUSES == frozenset(IN_PROGRESS.values())
    assert store.PENDING_STATUSES == frozenset({2})
    assert store.IN_PROGRESS_STATUSES <= store.KNOWN_STATUSES


def cleared(payload):
    """A row as the host leaves it once cleared, cancelled or failed: no typed result (field 140.2.6)."""
    top = store.fields(payload)
    return payload[:payload.index(b"\xe2\x08")] if 140 in top else payload  # drop field 140


@pytest.fixture
def db(home):  # noqa: F811
    home, repo = home
    db = Store(home)
    yield repo, db
    db.close()


def test_a_running_step_is_pending(db):
    repo, db = db
    target = str(repo / "a.md")
    db.put(5, command_payload(str(repo), step=5, status=2))
    db.put(7, edit_payload(target, status=2))
    with pytest.raises(store.Pending):
        store.command(CID, 5, COMMAND)
    with pytest.raises(store.Pending):
        store.edit(CID, 7, "write_file", target)


@pytest.mark.parametrize("name", sorted(UNOBSERVED_IN_PROGRESS))
def test_other_in_progress_steps_are_unverified_and_named(db, name):
    repo, db = db
    target = str(repo / "a.md")
    status = UNOBSERVED_IN_PROGRESS[name]
    db.put(5, command_payload(str(repo), step=5, status=status))
    db.put(7, edit_payload(target, status=status))
    for read in (lambda: store.command(CID, 5, COMMAND), lambda: store.edit(CID, 7, "write_file", target)):
        with pytest.raises(store.Unverified) as caught:
            read()
        assert not isinstance(caught.value, (store.Pending, store.UnrecognizedShape))
        assert f"status {name} (in progress, not observed at Stop)" in str(caught.value)
        assert f"(status {status})" in str(caught.value)


@pytest.mark.parametrize("name", sorted(NOT_DONE))
@pytest.mark.parametrize("typed", [True, False])
def test_a_step_that_is_not_done_is_never_read_as_done(db, name, typed):
    """Whatever its payload keeps, a CLEARED, CANCELED, ERROR, ... row proves nothing, and a
    cleared edit row with no typed result is not mistaken for an unrecognised edit shape."""
    repo, db = db
    target = str(repo / "a.md")
    status = NOT_DONE[name]
    rows = {5: command_payload(str(repo), step=5, status=status),
            7: edit_payload(target, status=status, args=edit_args(target))}
    for idx, row in rows.items():
        db.put(idx, row if typed else cleared(row))
    for read in (lambda: store.command(CID, 5, COMMAND), lambda: store.edit(CID, 7, "write_file", target)):
        with pytest.raises(store.Unverified) as caught:
            read()
        assert not isinstance(caught.value, (store.UnrecognizedShape,)), caught.value
        assert f"status {status}" in str(caught.value), caught.value
    assert store.recover_edits(CID, -1, 10)["edits"] == []


def test_reasons_name_what_the_host_did(db):
    repo, db = db
    target = str(repo / "a.md")
    for status, words in ((5, "cleared"), (6, "cancelled"), (7, "failed")):
        db.put(7, cleared(edit_payload(target, status=status)))
        with pytest.raises(store.Unverified, match=words):
            store.edit(CID, 7, "write_file", target)


def test_only_done_rows_are_recovered(db):
    repo, db = db
    for idx, status in enumerate((3, 5, 6, 7, 2, 4, 3), start=1):
        db.put(idx, edit_payload(str(repo / f"f{idx}.md"), step=idx, status=status, call_id=f"c{idx}"))
    assert [e["step"] for e in store.recover_edits(CID, -1, 10)["edits"]] == [1, 7]


def test_doctor_census_counts_statuses_and_flags_unknown_values(db):
    repo, db = db
    target = str(repo / "a.md")
    db.put(1, cleared(edit_payload(target, step=1, status=5)))
    db.put(2, edit_payload(target, step=2))
    db.put(3, cleared(command_payload(str(repo), step=3, status=7)))
    report = store.edit_shape_report()
    assert report["status"] == "recognized" and report["statuses"] == {"3": 1, "5": 1, "7": 1}
    assert report["unknown_statuses"] == []
    db.put(4, edit_payload(target, step=4, status=13))
    report = store.edit_shape_report()
    assert report["unknown_statuses"] == [13]


def test_doctor_census_counts_only_the_tool_steps_the_reader_decodes(db):
    """Other step types and NULL statuses are not read by the adapter, so they are not counted
    (and an odd value on them is no reason to warn)."""
    repo, db = db
    target = str(repo / "a.md")
    db.put(1, edit_payload(target, step=1))
    db.put(2, edit_payload(target, step=2), status=13, step_type=15)  # not a tool step
    db.put(3, edit_payload(target, step=3), status=13, step_format=1)  # another format
    db.db.execute("INSERT INTO steps VALUES (4, 132, NULL, x'', 0, x'', x'')")
    report = store.edit_shape_report()
    assert report["statuses"] == {"3": 1} and report["unknown_statuses"] == []


def test_doctor_census_counts_only_edit_and_command_calls(db):
    """A new status on a tool the reader never verifies (read_file) loses no edit or command,
    so it is not counted and doctor does not warn; even if its arguments name a counted tool."""
    repo, db = db
    target = str(repo / "a.md")
    db.put(1, edit_payload(target, step=1))
    db.put(2, command_payload(str(repo), step=2))
    db.put(3, edit_payload(target, step=3, name="edit_file", status=7))
    db.put(4, edit_payload(target, step=4, name="read_file", status=13))
    db.put(5, edit_payload(target, step=5, name="read_file", status=13,
                           args={"Path": target, "Note": "run_command write_file edit_file"}))
    report = store.edit_shape_report()
    assert report["statuses"] == {"3": 2, "7": 1} and report["unknown_statuses"] == []
    db.put(6, command_payload(str(repo), step=6, status=13, call_id="call-new-status"))
    assert store.edit_shape_report()["unknown_statuses"] == [13]
