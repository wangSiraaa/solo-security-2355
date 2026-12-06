"""Tests for the account cancellation / erasure service (读者注销).

The departure scenario the exercise cares about:

  * A reader un-registers and demands that librarian-searchable private
    footprints disappear.
  * Their old player may still be holding leases: some already carry a sealed
    LIMITED provisional slip (a counter is proven), some were never sealed (no
    trustworthy counter, the device is effectively missing).
  * Already-consumed credits must stay spent and the chapter pool must stay
    conserved; a LATE sealed return proof must still free the remainder.
  * The cancellation service is independent of the desk, holds its own scope
    and authority, cleans only what it may, and afterwards exposes just one
    minimal reconciliation entry: an OPAQUE TOKEN (never the person's name).
  * A guardian-withdrawal application over the SAME return record keeps the
    identity for lawful audit instead of erasing it; borrowing lookup and
    reconciliation must behave correctly in each kind.
  * An erasure that coincides with a lost device must not stop the daily
    inventory; when the device is trusted-recovered, only proof-bearing records
    are sealed/kept and the personal history must never become searchable again.
"""
from __future__ import annotations

import unittest

from licensing.clock import SimClock
from licensing.cancellation import (
    CancellationService,
    ObligationState,
    RequestKind,
)
from licensing.desk import Desk
from licensing.model import LeaseScope, ReturnProof, ReturnStatus
from licensing.player import Player


def fresh():
    clock = SimClock(0)
    desk = Desk(clock, {"ch1": 8, "ch2": 8})
    svc = CancellationService(desk, clock)
    a = Player("player-A", clock)
    b = Player("player-B", clock)
    a.online = b.online = True
    return clock, desk, svc, a, b


def conserved(desk: Desk, chapter_id: str) -> int:
    """total == available + outstanding(active) + spent(all)."""
    total = desk.total[chapter_id]
    avail = desk.pool[chapter_id]
    outstanding = 0
    spent = 0
    for rec in desk.leases.values():
        if rec.lease.chapter_id != chapter_id:
            continue
        spent += rec.plays_consumed
        if rec.state.value == "active":
            outstanding += (
                rec.lease.plays_total
                - rec.plays_consumed
                - rec.provisional_released
            )
    return avail + outstanding + spent


class TestErasureRemovesFootprints(unittest.TestCase):
    def test_person_unsearchable_blocked_and_audit_scrubbed(self):
        clock, desk, svc, a, _ = fresh()
        r = desk.issue_lease("ch1", "player-A", "traveller", 4,
                             LeaseScope.FULL, 3600)
        a.bind(r.lease)
        a.prefetch(r.lease.lease_id)
        a.open(r.lease.lease_id, "ch1.s1")

        req = svc.submit("traveller", RequestKind.ERASURE)
        # The librarian's borrower search no longer finds the person.
        self.assertEqual(desk.search_by_borrower("traveller"), [])
        # The identity can never take out a new lease again.
        again = desk.issue_lease("ch1", "player-A", "traveller", 1,
                                 LeaseScope.FULL, 3600)
        self.assertFalse(again.ok)
        # The historic audit line no longer carries the personal name.
        self.assertFalse(
            any("borrower=traveller" in line for line in desk.audit())
        )
        # The lease itself (the obligation) still exists, anonymised.
        rec = desk.lease_state(r.lease.lease_id)
        self.assertNotIn("traveller", rec.lease.borrower_id)
        self.assertTrue(rec.lease.borrower_id.startswith("<erased:"))
        # Re-submitting is idempotent: no duplicate request.
        self.assertIs(svc.submit("traveller", RequestKind.ERASURE), req)

    def test_stub_has_no_personal_name_and_is_token_lookup_only(self):
        clock, desk, svc, a, _ = fresh()
        r = desk.issue_lease("ch1", "player-A", "traveller", 4,
                             LeaseScope.FULL, 3600)
        a.bind(r.lease)
        req = svc.submit("traveller", RequestKind.ERASURE)
        token = next(iter(req.obligations))
        stub = svc.obligation_for_token(token)
        self.assertIsNotNone(stub)
        self.assertNotIn("traveller", str(stub.__dict__))
        # There is no name-based reconciliation surface on the service.
        self.assertFalse(hasattr(svc, "obligation_for_borrower"))


class TestTwoKindsOfOutstandingBusiness(unittest.TestCase):
    def _two_businesses(self):
        clock, desk, svc, a, _ = fresh()

        # Business 1: SEALED with a LIMITED provisional slip. A counter is
        # already proven; only the real signed proof is still missing.
        r_lim = desk.issue_lease("ch1", "player-A", "traveller", 6,
                                 LeaseScope.FULL, 3600)
        a.bind(r_lim.lease)
        a.prefetch(r_lim.lease.lease_id)
        a.open(r_lim.lease.lease_id, "ch1.s1")
        a.open(r_lim.lease.lease_id, "ch1.s2")   # truly consumed 2
        a.online = False
        a.seal(r_lim.lease.lease_id)
        rep = a.sealed_report(r_lim.lease.lease_id)
        lim = desk.provisional_return(
            r_lim.lease.lease_id, online=False,
            sealed_report=rep["sealed"],
            reported_consumed=rep["plays_consumed"],
        )
        self.assertEqual(lim.receipt.status, ReturnStatus.LIMITED)

        # Business 2: still ACTIVE and never sealed. No trustworthy counter has
        # reached the desk; the device then goes missing.
        a.online = True
        r_pend = desk.issue_lease("ch2", "player-A", "traveller", 4,
                                  LeaseScope.FULL, 3600)
        a.bind(r_pend.lease)
        a.prefetch(r_pend.lease.lease_id)
        self.assertTrue(a.open(r_pend.lease.lease_id, "ch2.s1"))  # consumed 1
        a.online = False   # device then goes out of contact

        return clock, desk, svc, a, r_lim, r_pend

    def test_residues_differ_between_confirmed_and_unsealed(self):
        clock, desk, svc, a, r_lim, r_pend = self._two_businesses()
        req = svc.submit("traveller", RequestKind.ERASURE)
        stubs = list(req.obligations.values())
        by_lease = {o.lease_id: o for o in stubs}

        confirmed = by_lease[r_lim.lease.lease_id]
        lacking = by_lease[r_pend.lease.lease_id]

        # The sealed/LIMITED business awaits only the signed proof...
        self.assertEqual(confirmed.state, ObligationState.AWAITING_PROOF)
        self.assertEqual(confirmed.expected, ReturnStatus.LIMITED)
        self.assertTrue(confirmed.sealed)
        self.assertEqual(confirmed.known_consumed, 2)
        # ...and its provisional release already happened (4 of 6 back).
        self.assertEqual(desk.pool_status()["ch1"]["available"], 8 - 2)

        # The unsealed business awaits a seal and nothing was reclaimed.
        self.assertEqual(lacking.state, ObligationState.AWAITING_SEAL)
        self.assertEqual(lacking.expected, ReturnStatus.PENDING)
        self.assertFalse(lacking.sealed)
        self.assertEqual(desk.pool_status()["ch2"]["available"], 8 - 4)

        # Both stubs are anonymous.
        for o in stubs:
            self.assertNotIn("traveller", str(o.__dict__))

    def test_late_legal_slips_settle_through_tokens_with_device_attesting(self):
        clock, desk, svc, a, r_lim, r_pend = self._two_businesses()
        req = svc.submit("traveller", RequestKind.ERASURE)
        by_lease = {o.lease_id: o for o in req.obligations.values()}

        # The old machine reappears. Each legal chapter return slip is a normal
        # sealed, device-signed proof; the DEVICE is the witness, not the erased
        # person. It goes through the token entry as ordinary settlement.
        a.online = True
        proof_lim = a.return_proof(r_lim.lease.lease_id)
        out1 = svc.reconcile(by_lease[r_lim.lease.lease_id].token, proof_lim)
        self.assertTrue(out1.ok)
        self.assertEqual(out1.receipt.status, ReturnStatus.SETTLED)
        # Provisional already returned 4; reconciliation adds delta 0, never
        # double-counting.
        self.assertEqual(out1.receipt.credits_returned, 4)
        self.assertEqual(desk.pool_status()["ch1"]["available"], 8 - 2)

        a.seal(r_pend.lease.lease_id)
        proof_pend = a.return_proof(r_pend.lease.lease_id)
        out2 = svc.reconcile(by_lease[r_pend.lease.lease_id].token, proof_pend)
        self.assertTrue(out2.ok)
        self.assertEqual(out2.receipt.credits_returned, 3)  # 4 - 1 consumed
        self.assertEqual(desk.pool_status()["ch2"]["available"], 8 - 1)

        # Every obligation fulfilled -> the identity is now fully erased.
        self.assertTrue(req.complete)
        self.assertFalse(req.identity_retained)
        self.assertIsNone(svc.request_for_subject("traveller"))
        # Reconciliation never reintroduced the name into the desk.
        self.assertEqual(desk.search_by_borrower("traveller"), [])
        self.assertEqual(conserved(desk, "ch1"), 8)
        self.assertEqual(conserved(desk, "ch2"), 8)

    def test_reconcile_rejects_wrong_binding_unknown_token_and_double(self):
        clock, desk, svc, a, r_lim, r_pend = self._two_businesses()
        req = svc.submit("traveller", RequestKind.ERASURE)
        by_lease = {o.lease_id: o for o in req.obligations.values()}
        a.online = True
        good = a.return_proof(r_lim.lease.lease_id)

        # Unknown token.
        self.assertFalse(svc.reconcile("obl-9999", good).ok)
        # A proof from the other lease cannot settle this stub (binding).
        a.seal(r_pend.lease.lease_id)
        other = a.return_proof(r_pend.lease.lease_id)
        self.assertFalse(
            svc.reconcile(by_lease[r_lim.lease.lease_id].token, other).ok
        )
        # Pool untouched by the rejected attempts.
        before = desk.pool_status()["ch1"]["available"]
        # Settle once, then refuse the duplicate.
        self.assertTrue(
            svc.reconcile(by_lease[r_lim.lease.lease_id].token, good).ok
        )
        self.assertFalse(
            svc.reconcile(by_lease[r_lim.lease.lease_id].token, good).ok
        )
        self.assertEqual(desk.pool_status()["ch1"]["available"], before)


class TestGuardianWithdrawal(unittest.TestCase):
    def test_same_return_record_identity_retained_but_blocked_and_reconcilable(self):
        clock, desk, svc, a, _ = fresh()
        r = desk.issue_lease("ch1", "player-A", "ward", 4,
                             LeaseScope.FULL, 3600)
        a.bind(r.lease)
        a.prefetch(r.lease.lease_id)
        a.open(r.lease.lease_id, "ch1.s1")
        a.seal(r.lease.lease_id)

        req = svc.submit("ward", RequestKind.GUARDIAN_WITHDRAWAL)
        # New borrowing is blocked...
        self.assertFalse(
            desk.issue_lease("ch1", "player-A", "ward", 1,
                            LeaseScope.FULL, 3600).ok
        )
        # ...but lawful lookup is preserved: the lease still names the ward.
        found = desk.search_by_borrower("ward")
        self.assertEqual([x.lease.lease_id for x in found], [r.lease.lease_id])
        self.assertEqual(
            desk.lease_state(r.lease.lease_id).lease.borrower_id, "ward"
        )

        # The same valid return record settles through the same token path.
        token = next(iter(req.obligations))
        proof = a.return_proof(r.lease.lease_id)
        out = svc.reconcile(token, proof)
        self.assertTrue(out.ok)
        self.assertEqual(out.receipt.credits_returned, 3)

        # Withdrawal, unlike erasure, retains the identity after completion.
        self.assertTrue(req.complete)
        self.assertTrue(req.identity_retained)
        self.assertIsNotNone(svc.request_for_subject("ward"))
        self.assertEqual(conserved(desk, "ch1"), 8)

    def test_erasure_and_withdrawal_diverge_on_lookup_only(self):
        for kind, erased in ((RequestKind.ERASURE, True),
                             (RequestKind.GUARDIAN_WITHDRAWAL, False)):
            clock, desk, svc, a, _ = fresh()
            r = desk.issue_lease("ch1", "player-A", "person", 3,
                                 LeaseScope.FULL, 3600)
            a.bind(r.lease)
            a.open(r.lease.lease_id, "ch1.s1")
            a.seal(r.lease.lease_id)
            req = svc.submit("person", kind)
            token = next(iter(req.obligations))
            out = svc.reconcile(token, a.return_proof(r.lease.lease_id))
            self.assertTrue(out.ok)
            self.assertEqual(
                desk.search_by_borrower("person") == [], erased
            )
            self.assertEqual(
                svc.request_for_subject("person") is None, erased
            )


class TestLostDeviceAndInventory(unittest.TestCase):
    def test_erasure_with_missing_device_then_inventory_then_recovery(self):
        clock, desk, svc, a, _ = fresh()
        r = desk.issue_lease("ch2", "player-A", "traveller", 6,
                             LeaseScope.FULL, 3600)
        a.bind(r.lease)
        a.prefetch(r.lease.lease_id)
        a.open(r.lease.lease_id, "ch2.s1")
        a.open(r.lease.lease_id, "ch2.s2")

        # Erasure while the old machine is out of contact: it is NOT handed over.
        req = svc.submit("traveller", RequestKind.ERASURE)
        token = next(iter(req.obligations))
        stub = svc.obligation_for_token(token)
        self.assertEqual(stub.state, ObligationState.AWAITING_SEAL)

        # Today's stock-take still runs to completion and stays conserved.
        inv = svc.daily_inventory()
        self.assertTrue(inv["conservation_ok"])
        self.assertEqual(len(inv["obligations_waiting"]), 1)
        self.assertEqual(inv["obligations_waiting"][0]["token"], token)
        self.assertEqual(conserved(desk, "ch2"), 8)

        # The device is trusted-recovered later: seal, keep only proof-bearing
        # records, purge the listening history, then settle.
        a.online = True
        out = svc.recover_device(token, a)
        self.assertTrue(out.ok)
        self.assertEqual(out.receipt.status, ReturnStatus.SETTLED)
        self.assertEqual(out.receipt.credits_returned, 4)  # 6 - 2 consumed

        # Personal history is gone from the device and never searchable again.
        self.assertEqual(a.cached_segments(r.lease.lease_id), [])
        self.assertEqual(
            [e.kind.value for e in a.states[r.lease.lease_id].log], ["seal"]
        )
        self.assertEqual(desk.search_by_borrower("traveller"), [])
        self.assertIsNone(svc.request_for_subject("traveller"))

        # The counter was retained, so the proof still verifies.
        self.assertEqual(a.states[r.lease.lease_id].plays_consumed, 2)
        inv2 = svc.daily_inventory()
        self.assertTrue(inv2["conservation_ok"])
        self.assertEqual(inv2["obligations_waiting"], [])
        self.assertEqual(inv2["obligations_fulfilled"], 1)

    def test_recovery_rejects_wrong_device(self):
        clock, desk, svc, a, b = fresh()
        r = desk.issue_lease("ch1", "player-A", "traveller", 4,
                             LeaseScope.FULL, 3600)
        a.bind(r.lease)
        svc.submit("traveller", RequestKind.ERASURE)
        req = svc.request_for_subject("traveller")
        token = next(iter(req.obligations))
        # player-B never held this lease.
        self.assertFalse(svc.recover_device(token, b).ok)

    def test_reachable_device_at_application_is_sealed_and_purged(self):
        clock, desk, svc, a, _ = fresh()
        r = desk.issue_lease("ch1", "player-A", "traveller", 4,
                             LeaseScope.FULL, 3600)
        a.bind(r.lease)
        a.prefetch(r.lease.lease_id)
        a.open(r.lease.lease_id, "ch1.s1")
        self.assertNotEqual(a.cached_segments(r.lease.lease_id), [])

        # The device is reachable when the application is filed.
        req = svc.submit("traveller", RequestKind.ERASURE, players=[a])
        st = a.states[r.lease.lease_id]
        self.assertTrue(st.sealed)
        self.assertEqual(a.cached_segments(r.lease.lease_id), [])
        # Counter preserved; the late proof still works via the stub.
        token = next(iter(req.obligations))
        out = svc.reconcile(token, a.return_proof(r.lease.lease_id))
        self.assertTrue(out.ok)
        self.assertEqual(out.receipt.credits_returned, 3)


class TestErasureLifecycleConservation(unittest.TestCase):
    def test_already_settled_lease_leaves_no_waiting_obligation(self):
        clock, desk, svc, a, _ = fresh()
        r = desk.issue_lease("ch1", "player-A", "traveller", 4,
                             LeaseScope.FULL, 3600)
        a.bind(r.lease)
        a.prefetch(r.lease.lease_id)
        a.open(r.lease.lease_id, "ch1.s1")
        a.seal(r.lease.lease_id)
        settled = desk.settle_return(a.return_proof(r.lease.lease_id))
        self.assertEqual(settled.receipt.status, ReturnStatus.SETTLED)

        req = svc.submit("traveller", RequestKind.ERASURE)
        self.assertEqual(len(req.obligations), 1)
        only = next(iter(req.obligations.values()))
        self.assertEqual(only.state, ObligationState.FULFILLED)
        # Nothing left to wait for: the erasure completes at once.
        self.assertTrue(req.complete)
        self.assertIsNone(svc.request_for_subject("traveller"))
        self.assertEqual(conserved(desk, "ch1"), 8)

    def test_conservation_holds_through_pending_limited_and_late_settle(self):
        clock, desk, svc, a, _ = fresh()
        # One LIMITED (sealed, provisional) and one PENDING (unsealed) lease.
        r1 = desk.issue_lease("ch1", "player-A", "traveller", 6,
                              LeaseScope.FULL, 3600)
        a.bind(r1.lease)
        a.prefetch(r1.lease.lease_id)
        a.open(r1.lease.lease_id, "ch1.s1")
        a.open(r1.lease.lease_id, "ch1.s2")
        a.online = False
        a.seal(r1.lease.lease_id)
        rep = a.sealed_report(r1.lease.lease_id)
        desk.provisional_return(r1.lease.lease_id, online=False,
                                sealed_report=rep["sealed"],
                                reported_consumed=rep["plays_consumed"])

        a.online = True
        r2 = desk.issue_lease("ch2", "player-A", "traveller", 4,
                              LeaseScope.FULL, 3600)
        a.bind(r2.lease)
        a.prefetch(r2.lease.lease_id)
        self.assertTrue(a.open(r2.lease.lease_id, "ch2.s1"))
        a.online = False   # the device carrying the open lease goes missing

        self.assertEqual(conserved(desk, "ch1"), 8)
        self.assertEqual(conserved(desk, "ch2"), 8)
        req = svc.submit("traveller", RequestKind.ERASURE)
        self.assertEqual(conserved(desk, "ch1"), 8)
        self.assertEqual(conserved(desk, "ch2"), 8)

        # An offline PENDING slip via the stub still reclaims nothing.
        pending_stub = next(
            o for o in req.obligations.values()
            if o.state == ObligationState.AWAITING_SEAL
        )
        pend = svc.receive_provisional(
            pending_stub.token, online=False, sealed_report=False,
            reported_consumed=None,
        )
        self.assertEqual(pend.receipt.status, ReturnStatus.PENDING)
        self.assertEqual(conserved(desk, "ch2"), 8)

        a.online = True
        for stub in req.obligations.values():
            a.seal(stub.lease_id)
            proof = a.return_proof(stub.lease_id)
            self.assertTrue(svc.reconcile(stub.token, proof).ok)
        self.assertEqual(conserved(desk, "ch1"), 8)
        self.assertEqual(conserved(desk, "ch2"), 8)


if __name__ == "__main__":
    unittest.main()
