"""Narrated demo of the account cancellation service (读者注销).

Run:  python3 -m licensing.demo_erasure

The story mirrors the exercise. A reader un-registers while their old player is
still holding two leases in different return states:

  * lease-001 already carries a sealed LIMITED provisional slip (a frozen
    counter is proven; only the real signed proof is still missing);
  * lease-002 was never sealed and the device then goes missing (no trustworthy
    counter has reached the desk).

The cancellation service must:
  1. make the person unfindable to librarian search and block new borrowing,
     without deleting either obligation or moving a single credit;
  2. keep the chapter pool conserved and still run the daily inventory while
     the device is lost;
  3. accept the late, sealed, device-signed slips through OPAQUE TOKENS when the
     device is trusted-recovered -- the device attests, the person stays erased;
  4. show the contrasting guardian-withdrawal application, which keeps the
     identity for lawful audit while blocking borrowing and reconciling the
     same return record.

All timestamps are simulated and all signatures are toy HMACs. No real keys.
"""
from __future__ import annotations

from .cancellation import CancellationService, ObligationState, RequestKind
from .clock import SimClock
from .desk import Desk
from .model import LeaseScope
from .player import Player
from .reader import ReaderCapability


def banner(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def main() -> None:
    clock = SimClock(0)
    desk = Desk(clock, {"ch1": 8, "ch2": 8})
    svc = CancellationService(desk, clock)
    A = Player("player-A", clock)
    A.online = True
    reader = ReaderCapability(A, desk)

    # ------------------------------------------------ business 1: LIMITED
    banner("1. Two leases are left behind; the first already has a sealed slip")
    r1 = desk.issue_lease("ch1", "player-A", "traveller", plays=6,
                          scope=LeaseScope.FULL, ttl=3600)
    A.bind(r1.lease)
    A.prefetch(r1.lease.lease_id)
    reader.play(r1.lease.lease_id, "ch1.s1")
    reader.play(r1.lease.lease_id, "ch1.s2")      # 2 truly consumed
    A.online = False
    A.seal(r1.lease.lease_id)
    rep = A.sealed_report(r1.lease.lease_id)
    lim = desk.provisional_return(
        r1.lease.lease_id, online=False,
        sealed_report=rep["sealed"],
        reported_consumed=rep["plays_consumed"],
    )
    print(f"   ch1 slip: {lim.receipt.status.value}, "
          f"{lim.receipt.credits_returned} credits provisionally returned")

    # ------------------------------------------------ business 2: PENDING
    A.online = True
    r2 = desk.issue_lease("ch2", "player-A", "traveller", plays=4,
                          scope=LeaseScope.FULL, ttl=3600)
    A.bind(r2.lease)
    A.prefetch(r2.lease.lease_id)
    reader.play(r2.lease.lease_id, "ch2.s1")      # 1 consumed, never reported
    print("   ch2 lease still open and unsealed; the device then goes missing.")
    A.online = False

    # ------------------------------------------------ erasure application
    banner("2. The reader un-registers while the old machine is out of contact")
    req = svc.submit("traveller", RequestKind.ERASURE)
    print(f"   request {req.request_id}: {len(req.obligations)} anonymised "
          f"obligation(s), complete={req.complete}")
    for o in req.obligations.values():
        print(f"     {o.token}: lease={o.lease_id} ch={o.chapter_id} "
              f"dev={o.device_id} state={o.state.value} "
              f"expected={o.expected.value} (no personal name anywhere)")
    print("   librarian search for 'traveller':",
          desk.search_by_borrower("traveller"))
    print("   new lease under the erased identity is refused:",
          not desk.issue_lease("ch1", "player-X", "traveller", 1,
                               LeaseScope.FULL, 100).ok)

    # ------------------------------------------------ inventory still runs
    banner("3. Today's inventory runs anyway; the chapter books still balance")
    inv = svc.daily_inventory()
    print(f"   conservation_ok={inv['conservation_ok']}")
    for ch, v in inv["chapters"].items():
        print(f"     {ch}: total={v['total']} available={v['available']} "
              f"reserved_or_spent={v['reserved_or_spent']}")
    print("   waiting obligations:",
          [w["token"] + "=" + w["state"] for w in inv["obligations_waiting"]])

    # ------------------------------------------------ trusted recovery
    banner("4. The device is trusted-recovered: purge, then settle via tokens")
    A.online = True
    for token, stub in req.obligations.items():
        out = svc.recover_device(token, A)
        print(f"   {token}: {out.message}; status={out.receipt.status.value} "
              f"returned={out.receipt.credits_returned}")
    print("   device cache after purge:",
          A.cached_segments(r1.lease.lease_id),
          A.cached_segments(r2.lease.lease_id))
    print("   erasure complete:", req.complete,
          "| identity retained:", req.identity_retained)
    print("   'traveller' still findable:",
          bool(desk.search_by_borrower("traveller")),
          "| service subject lookup:", svc.request_for_subject("traveller"))
    inv2 = svc.daily_inventory()
    print(f"   final conservation_ok={inv2['conservation_ok']}, "
          f"waiting={len(inv2['obligations_waiting'])}")

    # ------------------------------------------------ guardian withdrawal
    banner("5. Contrast: a guardian withdrawal over the same return record")
    B = Player("player-B", clock)
    B.online = True
    rw = desk.issue_lease("ch1", "player-B", "ward", plays=4,
                          scope=LeaseScope.FULL, ttl=3600)
    B.bind(rw.lease)
    B.prefetch(rw.lease.lease_id)
    B.open(rw.lease.lease_id, "ch1.s1")
    B.seal(rw.lease.lease_id)
    wreq = svc.submit("ward", RequestKind.GUARDIAN_WITHDRAWAL)
    wtoken = next(iter(wreq.obligations))
    print("   borrowing blocked:",
          not desk.issue_lease("ch1", "player-B", "ward", 1,
                               LeaseScope.FULL, 100).ok)
    print("   lawful lookup retained:",
          [x.lease.lease_id for x in desk.search_by_borrower("ward")])
    wout = svc.reconcile(wtoken, B.return_proof(rw.lease.lease_id))
    print(f"   same return record settles: {wout.receipt.status.value}, "
          f"returned={wout.receipt.credits_returned}")
    print("   after completion identity retained:", wreq.identity_retained,
          "| subject lookup:", svc.request_for_subject("ward") is not None)

    banner("CANCELLATION-SERVICE AUDIT LOG")
    for line in svc.audit():
        print("   " + line)
    print("\nDone. Every balance is conserved; every late slip was attested by "
          "a device, never by the erased person.")


if __name__ == "__main__":
    main()
