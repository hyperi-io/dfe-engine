#  Project:      dfe-engine
#  File:         tests/integration/test_ch_coordinator.py
#  Purpose:      Adversarial tests of the ClickHouse hunt coordinator (real CH)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Live-ClickHouse tests of the insert-and-resolve claim + watermark + state.

No mocks: runs against the ClickHouse the .env configures, else a docker
ClickHouse (see conftest ch_client), in the ``dfe_db`` database that carries the
coordination tables the schema phase applies. Covers the guarantees the runner
leans on: claim exclusivity, lease expiry + reclaim, release, the cap input
(active_count), crash-safe watermark resume, and the too-aggressive overrun signal.
"""

import time
from collections.abc import Callable

import pytest

from dfe_engine.hunts.ch_coordinator import ChCoordinator, Lease
from dfe_engine.hunts.hunt_spec import HuntSpec
from dfe_engine.hunts.run_status import clear_auto_disable
from dfe_engine.hunts.runner import HuntRunner
from dfe_engine.schema.require import SchemaNotAppliedError


def _coord(ch_client, db, worker_id, *, now=None, lease_seconds=300):
    """A coordinator with a no-op settle and a still landing clock, so server load drops no claim."""
    clock = (lambda: now) if now is not None else __import__("time").time
    return ChCoordinator(
        ch_client,
        database=db,
        worker_id=worker_id,
        lease_seconds=lease_seconds,
        clock=clock,
        sleep=lambda _s: None,
        monotonic=lambda: 0.0,
    )


def test_claim_is_exclusive_between_workers(ch_client, dfe_db):
    w1 = _coord(ch_client, dfe_db, "w1")
    w2 = _coord(ch_client, dfe_db, "w2")
    w1.ensure_schema()

    assert w1.try_claim("h", fire=1000, now=100) is True
    # while w1's lease is active, a different worker cannot claim the same hunt
    assert w2.try_claim("h", fire=1000, now=105) is False
    # a re-claim by the SAME owner is idempotently true (still ours)
    assert w1.try_claim("h", fire=1000, now=106) is True


def test_a_stops_newest_clear_is_timed_by_clickhouse(ch_client, dfe_db):
    coord = _coord(ch_client, dfe_db, "w1")
    coord.ensure_schema()

    def server_now() -> int:
        rows = ch_client.query("SELECT toUnixTimestamp(now())").result_rows
        return int(rows[0][0])

    coord.record_auto_disable("h", "resource_limit:158", 5000)
    assert coord.stop_cleared_at("h") is None
    clear_auto_disable(ch_client, dfe_db, "h")
    first = coord.stop_cleared_at("h")
    # The time is in whole seconds.
    time.sleep(1.1)
    coord.record_auto_disable("h", "resource_limit:158", 5001)
    before = server_now()
    clear_auto_disable(ch_client, dfe_db, "h")

    assert first is not None
    assert first < before <= coord.stop_cleared_at("h") <= server_now()
    assert coord.auto_disabled_hunts() == {}
    assert coord.stop_cleared_at("never") is None


def test_ensure_schema_refuses_a_run_table_without_its_alert_columns(ch_client, dfe_db):
    ch_client.command(f"ALTER TABLE `{dfe_db}`.hunt_run DROP COLUMN alert_owed")

    with pytest.raises(SchemaNotAppliedError, match=r"hunt_run\.alert_owed"):
        _coord(ch_client, dfe_db, "w1").ensure_schema()


def test_lease_expiry_allows_reclaim(ch_client, dfe_db):
    w1 = _coord(ch_client, dfe_db, "w1")
    w2 = _coord(ch_client, dfe_db, "w2")
    w1.ensure_schema()

    assert (
        w1.try_claim(
            "h",
            fire=1000,
            now=100,
        )
        is True
    )  # lease_until default+100
    w1_short = _coord(ch_client, dfe_db, "w1", lease_seconds=40)
    assert w1_short.try_claim("h2", fire=1000, now=100) is True  # lease_until=140
    # still held before expiry
    assert w2.try_claim("h2", fire=1000, now=105) is False
    # after the lease expires, another worker reclaims it
    assert w2.try_claim("h2", fire=1000, now=200) is True


def test_release_frees_the_slot(ch_client, dfe_db):
    w1 = _coord(ch_client, dfe_db, "w1")
    w2 = _coord(ch_client, dfe_db, "w2")
    w1.ensure_schema()

    assert w1.try_claim("h", fire=1000, now=100) is True
    assert w1.active_count(now=105) == 1
    w1.release("h", fire=1000)
    assert w1.active_count(now=105) == 0
    # released -> a different worker can now claim immediately
    assert w2.try_claim("h", fire=1000, now=106) is True


def test_claim_release_claim_release_of_one_fire_leaves_no_lease(ch_client, dfe_db):
    """The runner re-claims a fire it released after a failure.

    The second release writes the row the first one did, and a Replicated table drops
    an insert identical to a recent one, so without the insert settings the re-claim
    stays current: a phantom lease that blocks every other worker.
    """
    w1 = _coord(ch_client, dfe_db, "w1")
    w1.ensure_schema()

    assert w1.try_claim("h", fire=1000, now=100) is True
    w1.release("h", fire=1000)
    assert w1.try_claim("h", fire=1000, now=110) is True
    w1.release("h", fire=1000)

    assert w1.active_count(now=120) == 0
    lease = w1.current_lease("h")
    assert lease is not None
    assert lease.lease_until == 0


def test_a_claim_repeated_in_the_same_second_after_a_release_holds_the_hunt(ch_client, dfe_db):
    """The repeat claim is the row the first claim wrote, and it has to land over the release."""
    w1 = _coord(ch_client, dfe_db, "w1")
    w1.ensure_schema()

    assert w1.try_claim("h", fire=1000, now=100) is True
    w1.release("h", fire=1000)
    assert w1.try_claim("h", fire=1000, now=100) is True

    assert w1.active_count(now=105) == 1
    assert w1.current_lease("h").lease_until == 400


def test_active_count_reflects_multiple_hunts(ch_client, dfe_db):
    w1 = _coord(ch_client, dfe_db, "w1")
    w1.ensure_schema()
    for i in range(3):
        assert w1.try_claim(f"h{i}", fire=1000, now=100) is True
    assert w1.active_count(now=105) == 3
    # a lease that has expired is not counted
    assert w1.active_count(now=10_000) == 0


def test_watermark_roundtrip_and_crash_resume(ch_client, dfe_db):
    w1 = _coord(ch_client, dfe_db, "w1")
    w1.ensure_schema()
    assert w1.get_watermark("h") is None
    w1.set_watermark("h", 1300)
    assert w1.get_watermark("h") == 1300
    # a fresh coordinator (crash/restart) still reads the committed watermark
    w1b = _coord(ch_client, dfe_db, "w1")
    assert w1b.get_watermark("h") == 1300
    # latest write wins
    w1.set_watermark("h", 1900)
    assert w1b.get_watermark("h") == 1900


def test_record_overrun_flags_too_aggressive(ch_client, dfe_db):
    w1 = _coord(ch_client, dfe_db, "w1")
    w1.ensure_schema()
    assert w1.get_state("h") is None
    w1.record_overrun("h")
    w1.record_overrun("h")
    state = w1.get_state("h")
    assert state is not None
    assert state.too_aggressive is True
    assert state.overrun_count == 2


def test_a_record_error_too_long_to_keep_says_it_was_cut(ch_client, dfe_db):
    coord = _coord(ch_client, dfe_db, "w1")
    coord.ensure_schema()

    coord.record_run("h", 600, 0, error="x" * 5000)

    [[error]] = ch_client.query(f"SELECT error FROM `{dfe_db}`.hunt_run FINAL").result_rows
    assert len(error) == 2000
    assert error.endswith("x ... (cut short)")


def test_requires_explicit_database():
    with pytest.raises(ValueError):
        ChCoordinator(object(), database="")


class _PeerClaimsAfterThePrecheck(ChCoordinator):
    """A real coordinator whose peer claims the hunt between this one's lease read and insert.

    That gap is where two workers can both see a hunt free.
    """

    def __init__(self, *args, peer_claims: Callable[[], None], **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._peer_claims: Callable[[], None] | None = peer_claims

    def current_lease(self, hunt_id: str) -> Lease | None:
        lease = super().current_lease(hunt_id)
        hook, self._peer_claims = self._peer_claims, None
        if hook is not None:
            hook()
        return lease


def _late_claimant(ch_client, db: str, holder: ChCoordinator, won: list[bool]):
    """Worker b, which saw the hunt free just before *holder* claimed and won it."""
    return _PeerClaimsAfterThePrecheck(
        ch_client,
        database=db,
        worker_id="b",
        sleep=lambda _s: None,
        monotonic=lambda: 0.0,
        peer_claims=lambda: won.append(holder.try_claim("h", fire=1000, now=1001)),
    )


def test_a_claim_inserted_after_the_holder_won_does_not_steal_the_hunt(ch_client, dfe_db):
    """a saw the hunt free and won. B saw it free too, but inserted after a had resolved."""
    a = _coord(ch_client, dfe_db, "a")
    a.ensure_schema()
    a_won: list[bool] = []
    b = _late_claimant(ch_client, dfe_db, a, a_won)

    assert b.try_claim("h", fire=1000, now=1001) is False
    assert a_won == [True]
    assert a.current_lease("h").owner == "a"


def test_a_refused_claim_leaves_nothing_that_holds_the_hunt(ch_client, dfe_db):
    """b's claim never landed, so once a releases the next claimant wins at once."""
    a = _coord(ch_client, dfe_db, "a")
    a.ensure_schema()
    a_won: list[bool] = []
    b = _late_claimant(ch_client, dfe_db, a, a_won)
    assert b.try_claim("h", fire=1000, now=1001) is False
    rows_by_b = ch_client.query(
        f"SELECT count() FROM `{dfe_db}`.hunt_lease WHERE hunt_id = 'h' AND owner = 'b'"
    ).result_rows[0][0]
    assert rows_by_b == 0

    a.release("h", fire=1000)
    c = _coord(ch_client, dfe_db, "c")
    assert c.try_claim("h", fire=1000, now=1002) is True


def test_a_stale_owner_releasing_late_leaves_the_successors_lease(ch_client, dfe_db):
    """a's lease ran out and b took the hunt, so a's late release must not free it for c."""
    a = _coord(ch_client, dfe_db, "a", lease_seconds=40)
    a.ensure_schema()
    assert a.try_claim("h", fire=1000, now=100) is True
    b = _coord(ch_client, dfe_db, "b")
    assert b.try_claim("h", fire=1000, now=200) is True

    a.release("h", fire=1000)

    assert b.current_lease("h").owner == "b"
    assert _coord(ch_client, dfe_db, "c").try_claim("h", fire=1000, now=201) is False


def test_a_stale_owner_cannot_renew_a_lease_a_successor_holds(ch_client, dfe_db):
    a = _coord(ch_client, dfe_db, "a", lease_seconds=40)
    a.ensure_schema()
    assert a.try_claim("h", fire=1000, now=100) is True
    b = _coord(ch_client, dfe_db, "b")
    assert b.try_claim("h", fire=1000, now=200) is True

    assert a.renew("h", fire=1000, now=201) is False
    assert b.current_lease("h").owner == "b"


def test_a_missed_claim_over_the_holder_neither_frees_the_hunt_nor_blocks_its_renewal(
    ch_client, dfe_db
):
    """b's claim landed over a's after a stood, too late to keep: its marker is ended.

    Its row is the latest and lapses first, yet a's live marker still keeps c out, and
    a's renewal lands and writes a's row over it. Real time, since a renewal is judged on
    the server's clock.
    """
    now = int(time.time())
    a = _coord(ch_client, dfe_db, "a")
    a.ensure_schema()
    assert a.try_claim("h", fire=1000, now=now) is True
    columns = ["hunt_id", "owner", "fire", "lease_until"]
    ch_client.insert(
        "hunt_lease",
        [["h", "b", 1000, now + 50], ["h#claim/b", "b", 1000, now + 50]],
        column_names=columns,
        database=dfe_db,
    )
    ch_client.insert(
        "hunt_lease", [["h#claim/b", "b", 1000, 0]], column_names=columns, database=dfe_db
    )
    assert a.current_lease("h").owner == "b"

    assert _coord(ch_client, dfe_db, "c").try_claim("h", fire=1000, now=now + 100) is False
    assert a.renew("h", fire=1000, now=now + 1) is True
    assert a.current_lease("h") == Lease(hunt_id="h", owner="a", fire=1000, lease_until=now + 301)
    assert _coord(ch_client, dfe_db, "c").try_claim("h", fire=1000, now=now + 250) is False


@pytest.mark.parametrize(
    ("claimed", "renewed", "lands"),
    [
        pytest.param(-1000, -900, False, id="statement-run-after-the-lapse"),
        pytest.param(-290, 0, False, id="inside-the-settle-and-quorum-wait"),
        pytest.param(0, 1, True, id="time-to-spare"),
    ],
)
def test_a_renewal_is_judged_on_the_server_clock(ch_client, dfe_db, claimed, renewed, lands):
    """A renewal's own time can be stale by the time the server runs it, so it is not trusted.

    a claims *claimed* seconds from now, then renews with a time *renewed* seconds from
    now. The renewal lands only while the server finds more than a settle and a quorum
    wait left, 12s, so a claim 10s short of lapsing is not renewed.
    """
    now = int(time.time())
    a = _coord(ch_client, dfe_db, "a")
    a.ensure_schema()
    assert a.try_claim("h", fire=1000, now=now + claimed) is True

    assert a.renew("h", fire=1000, now=now + renewed) is lands
    held_until = now + (renewed if lands else claimed) + 300
    assert a.current_lease("h") == Lease(hunt_id="h", owner="a", fire=1000, lease_until=held_until)


class _LongWorker:
    """A worker whose statements outlast the lease, then asks whether a peer could claim."""

    def __init__(self, client, peer: ChCoordinator, *, outlast: int) -> None:
        self._client = client
        self._peer = peer
        self._outlast = outlast
        self.peer_claimed: list[bool] = []

    def hold_for_safe_horizon(self, spec: HuntSpec, fire: int) -> bool:
        return False

    def retain(self, hunt_ids) -> None:
        """Keeps nothing by hunt."""

    def retry_alerts(self) -> None:
        """Owes no alert."""

    def run(self, spec: HuntSpec, fire: int) -> None:
        # The runner's own client, as a hunt statement uses it, while the lease is renewed.
        # ClickHouse caps one sleep() at 3s, so the run is several of them.
        for _ in range(self._outlast // 3 + 1):
            self._client.command("SELECT sleep(3)")
        self.peer_claimed.append(self._peer.try_claim(spec.hunt_id, fire))


def test_a_run_longer_than_its_lease_keeps_the_hunt_from_peers(ch_params, ch_client, dfe_db):
    import clickhouse_connect

    client = clickhouse_connect.get_client(**ch_params, autogenerate_session_id=False)
    # Near the shortest lease the coordinator accepts, three times a settle and a quorum wait.
    lease = 40
    holder = ChCoordinator(
        client,
        database=dfe_db,
        worker_id="holder",
        lease_seconds=lease,
        sleep=lambda _s: None,
        monotonic=lambda: 0.0,
    )
    holder.ensure_schema()
    peer = ChCoordinator(
        ch_client, database=dfe_db, worker_id="peer", sleep=lambda _s: None, monotonic=lambda: 0.0
    )
    worker = _LongWorker(client, peer, outlast=lease)
    spec = HuntSpec(hunt_id="long", interval_seconds=60, queries=["SELECT 1"])
    runner = HuntRunner(holder, worker, {"long": spec})  # ty: ignore[invalid-argument-type]  # a worker carrying only run() and the hold

    assert runner.tick(int(time.time())) == 1

    assert worker.peer_claimed == [False]
    # Released once the run ends, so the next claimant gets it at once.
    released = holder.current_lease("long")
    assert released is not None
    assert released.lease_until == 0
    assert peer.try_claim("long", fire=released.fire) is True
