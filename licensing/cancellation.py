"""The account cancellation service (reader "un-registering" / 注销).

This service is deliberately SEPARATE from the lending desk. The desk exists to
issue leases and reclaim credits; the cancellation service exists to make a
departed person's private footprints unfindable by ordinary librarian search,
WITHOUT losing the obligations the desk still has to reconcile. It holds its
own processing authority, its own application scope and its own audit trail,
and exposes only the minimum reconciliation surface needed afterwards.

What must survive an erasure
----------------------------
A reader's *identity* and *what they heard* can disappear, but a chapter's
credit accounting cannot. For every lease the person leaves behind, the
service writes an independently checkable **obligation stub** keyed by an opaque
token (never by the person's name). The stub names only facts the desk needs:
chapter, device, the reservation size, the counter boundary already known, and
which kind of receipt is still expected:

  * SETTLED (a valid sealed proof already seen)  -> no stub, nothing pending.
  * LIMITED (sealed, provisional, real proof still missing)
      -> stub awaits the device's signed proof; the late proof is attested by
         the DEVICE's key, not by the erased person.
  * PENDING / still-active (not sealed, no trustworthy counter)
      -> stub awaits a seal; nothing may be reclaimed on the person's say-so.

Two application kinds
---------------------
  * ERASURE (注销): personal links are rewritten to opaque markers and the
    identity is blocked for good -- the person must stay unsearchable even if a
    lost device later reappears.
  * GUARDIAN_WITHDRAWAL (预约监护人撤回): legal/guardian action. New borrowing is
    blocked and the person's search is suspended, but the identity-to-stub link
    is retained inside this service (a withdrawal can be lawfully audited), and
    reconciliation follows the same token path.

Two ways an outstanding obligation can be closed
-------------------------------------------------
  * A legal chapter return slip (a sealed, device-signed ReturnProof) arrives on
    the desk -> normal settlement, driven through the stub so no personal name
    is ever reintroduced.
  * Trusted recovery of a recovered/lost device: the service seals it, keeps
    only the records needed for the proof, purges the personal history, then
    settles.

Every chapter is also checked on every daily inventory run, which completes
even when a device is out of contact -- it simply reports the waiting stubs.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional

from .clock import SimClock
from .desk import Desk, DeskResult
from .model import LeaseState, ReturnProof, ReturnStatus


class RequestKind(str, Enum):
    ERASURE = "erasure"                       # 注销: clean personal records
    GUARDIAN_WITHDRAWAL = "guardian-withdrawal"  # 预约监护人撤回


class ObligationState(str, Enum):
    AWAITING_SEAL = "awaiting-seal"       # device not sealed yet (PENDING case)
    AWAITING_PROOF = "awaiting-proof"     # sealed; signed proof missing (LIMITED)
    FULFILLED = "fulfilled"               # settled via a valid sealed proof


@dataclass
class Obligation:
    """An anonymised, independently checkable return obligation.

    Contains NO personal name: it is keyed by an opaque token and speaks only of
    a lease, chapter and device. The desk can reconcile from this alone.
    """
    token: str
    request_id: str
    lease_id: str
    chapter_id: str
    device_id: str
    plays_total: int
    known_consumed: int
    sealed: bool
    state: ObligationState
    expected: ReturnStatus          # the receipt type still owed
    created_at: int
    receipt: Optional[object] = None

    @property
    def pending(self) -> bool:
        return self.state != ObligationState.FULFILLED


@dataclass
class ErasureRequest:
    request_id: str
    kind: RequestKind
    subject_id: str
    at: int
    obligations: Dict[str, Obligation] = field(default_factory=dict)
    # GUARDIAN_WITHDRAWAL keeps the subject link for lawful audit; ERASURE drops
    # it as soon as every obligation is fulfilled.
    identity_retained: bool = True
    completed_at: Optional[int] = None

    @property
    def open_obligations(self) -> List[Obligation]:
        return [o for o in self.obligations.values() if o.pending]

    @property
    def complete(self) -> bool:
        return not self.open_obligations


class CancellationService:
    def __init__(self, desk: Desk, clock: SimClock) -> None:
        self.desk = desk
        self.clock = clock
        self.requests: Dict[str, ErasureRequest] = {}
        # The ONLY post-erasure lookup surface: opaque token -> obligation.
        self._by_token: Dict[str, Obligation] = {}
        # Subject -> request id, used to answer an application and de-duplicate.
        self._by_subject: Dict[str, str] = {}
        self._rqseq = itertools.count(1)
        self._tokseq = itertools.count(1)
        self._audit: List[str] = []

    # ------------------------------------------------------------------ util
    def _log(self, msg: str) -> None:
        self._audit.append(msg)

    def audit(self) -> List[str]:
        return list(self._audit)

    def _next_request_id(self) -> str:
        return f"cancel-{next(self._rqseq):03d}"

    def _next_token(self) -> str:
        return f"obl-{next(self._tokseq):04d}"

    def obligation_for_token(self, token: str) -> Optional[Obligation]:
        """Minimal reconciliation entry: lookup by opaque token, never by name."""
        return self._by_token.get(token)

    def request_for_subject(self, subject_id: str) -> Optional[ErasureRequest]:
        rid = self._by_subject.get(subject_id)
        return self.requests.get(rid) if rid is not None else None

    # --------------------------------------------------------------- submit
    def submit(
        self,
        borrower_id: str,
        kind: RequestKind = RequestKind.ERASURE,
        players: Optional[List] = None,
    ) -> ErasureRequest:
        """Open a cancellation application for one borrower.

        `players` optionally lists the borrower's devices reachable right now;
        any lease held on them is sealed and personal data purged as part of the
        application (the trusted-recovery path). Unreachable devices simply keep
        an awaiting stub, so a lost device never blocks the erasure itself.
        """
        existing = self.request_for_subject(borrower_id)
        if existing is not None:
            return existing

        req = ErasureRequest(
            request_id=self._next_request_id(),
            kind=kind,
            subject_id=borrower_id,
            at=self.clock.now(),
            identity_retained=(kind == RequestKind.GUARDIAN_WITHDRAWAL),
        )
        self.requests[req.request_id] = req
        self._by_subject[borrower_id] = req.request_id
        # The desk may never again issue under this identity.
        self.desk.block_borrower(borrower_id, kind.value)

        records = self.desk.search_by_borrower(borrower_id)
        self._log(
            f"OPEN {req.request_id} kind={kind.value} subject={borrower_id} "
            f"leases={len(records)}"
        )

        reachable = {}
        for player in players or []:
            for lid in list(player.states.keys()):
                reachable[lid] = player

        for rec in records:
            lease = rec.lease
            player = reachable.get(lease.lease_id)
            if player is not None:
                # Trusted recovery now: seal, keep only proof-bearing records,
                # wipe the listening history before the identity goes away.
                player.purge_personal_data(lease.lease_id, seal_first=True)

            self._detach_identity(req, rec)
            stub = self._build_obligation(req, rec)
            req.obligations[stub.token] = stub
            self._by_token[stub.token] = stub
            self._log(
                f"STUB {stub.token} lease={stub.lease_id} ch={stub.chapter_id} "
                f"dev={stub.device_id} state={stub.state.value} "
                f"expected={stub.expected.value}"
            )

        # Nothing outstanding (e.g. every lease was already settled): the
        # personal identity can be finished straight away.
        if req.complete:
            self._finish_identity(req)
        return req

    def _detach_identity(self, req: ErasureRequest, rec) -> None:
        lease = rec.lease
        if req.kind == RequestKind.ERASURE:
            # Rewrite the personal link into an opaque marker and drop the
            # librarian-searchable index entry. Reservation/counters untouched.
            pseudo = f"<erased:{req.request_id}:{lease.device_id}>"
            self.desk.anonymize_lease(lease.lease_id, pseudo)
            # The name must leave the searchable audit trail at once, even while
            # anonymised obligations remain open for later reconciliation.
            self.desk.scrub_borrower_from_audit(lease.borrower_id)
        else:
            # Guardian withdrawal: no new borrowing and search is suspended via
            # the block, but the identity link is retained for lawful audit.
            self.desk.scrub_borrower_from_audit(lease.borrower_id)

    def _build_obligation(self, req: ErasureRequest, rec) -> Obligation:
        lease = rec.lease
        receipt = rec.returned_receipt
        # A LIMITED receipt means the device already displayed a sealed frozen
        # counter (the device physically cannot open again), even though its
        # signed proof has not reached the desk yet.
        limited = (
            receipt is not None and receipt.status == ReturnStatus.LIMITED
        )

        if rec.state == LeaseState.REVOKED and rec.proof_seen:
            # Already fully settled by a signed proof: no remaining obligation.
            return Obligation(
                token=self._next_token(),
                request_id=req.request_id,
                lease_id=lease.lease_id,
                chapter_id=lease.chapter_id,
                device_id=lease.device_id,
                plays_total=lease.plays_total,
                known_consumed=rec.plays_consumed,
                sealed=True,
                state=ObligationState.FULFILLED,
                expected=ReturnStatus.SETTLED,
                created_at=self.clock.now(),
            )

        if limited:
            return Obligation(
                token=self._next_token(),
                request_id=req.request_id,
                lease_id=lease.lease_id,
                chapter_id=lease.chapter_id,
                device_id=lease.device_id,
                plays_total=lease.plays_total,
                known_consumed=receipt.plays_consumed,
                sealed=True,
                state=ObligationState.AWAITING_PROOF,
                expected=ReturnStatus.LIMITED,
                created_at=self.clock.now(),
            )

        # No seal, no trustworthy counter (PENDING / still-active): the desk
        # cannot reclaim anything until the device seals.
        return Obligation(
            token=self._next_token(),
            request_id=req.request_id,
            lease_id=lease.lease_id,
            chapter_id=lease.chapter_id,
            device_id=lease.device_id,
            plays_total=lease.plays_total,
            known_consumed=rec.plays_consumed,
            sealed=False,
            state=ObligationState.AWAITING_SEAL,
            expected=ReturnStatus.PENDING,
            created_at=self.clock.now(),
        )

    # --------------------------------------------------------- reconciliation
    def reconcile(self, token: str, proof: ReturnProof) -> DeskResult:
        """Settle a late return against an anonymised obligation.

        This is the ONLY write path left after erasure. It takes an opaque
        token plus a device-signed sealed proof: the DEVICE attests the late
        receipt, the stub identifies the original return duty, and no personal
        name is needed or reintroduced. A normal legal slip settles normally.
        """
        stub = self._by_token.get(token)
        if stub is None:
            return DeskResult(False, "refused: unknown obligation token")
        if stub.state == ObligationState.FULFILLED:
            return DeskResult(False, "refused: obligation already fulfilled")
        if proof.lease_id != stub.lease_id:
            return DeskResult(
                False,
                "refused: proof is not bound to this obligation's lease",
            )

        result = self.desk.settle_return(proof)
        if not result.ok:
            self._log(f"RECONCILE-REJECT {token}: {result.message}")
            return result

        stub.state = ObligationState.FULFILLED
        stub.sealed = True
        stub.known_consumed = proof.plays_consumed
        stub.receipt = result.receipt
        self._log(
            f"RECONCILE {token} lease={stub.lease_id} consumed="
            f"{proof.plays_consumed}/{stub.plays_total} returned="
            f"{result.receipt.credits_returned}"
        )
        req = self.requests[stub.request_id]
        if req.complete:
            self._finish_identity(req)
        return result

    def receive_provisional(
        self, token: str, online: bool, sealed_report: bool, reported_consumed: Optional[int]
    ) -> DeskResult:
        """Route a still-offline device's PENDING/LIMITED slip via the stub.

        Keeps the same honest rules as Desk.provisional_return but never exposes
        a borrower name; a later signed proof is reconciled through reconcile().
        """
        stub = self._by_token.get(token)
        if stub is None:
            return DeskResult(False, "refused: unknown obligation token")
        if stub.state == ObligationState.FULFILLED:
            return DeskResult(False, "refused: obligation already fulfilled")

        result = self.desk.provisional_return(
            stub.lease_id,
            online=online,
            sealed_report=sealed_report,
            reported_consumed=reported_consumed,
        )
        if result.ok and result.receipt is not None:
            if result.receipt.status == ReturnStatus.LIMITED:
                stub.state = ObligationState.AWAITING_PROOF
                stub.sealed = True
                stub.expected = ReturnStatus.LIMITED
                stub.known_consumed = result.receipt.plays_consumed
            stub.receipt = result.receipt
            self._log(
                f"PROVISIONAL {token} status={result.receipt.status.value} "
                f"returned={result.receipt.credits_returned}"
            )
        return result

    def recover_device(self, token: str, player) -> DeskResult:
        """Trusted recovery of a reappeared/lost device.

        Seals it, retains only the proof-bearing records, purges the personal
        listening history, then settles through the stub. The erased person's
        history is not made searchable again by the device coming back.
        """
        stub = self._by_token.get(token)
        if stub is None:
            return DeskResult(False, "refused: unknown obligation token")
        st = player.states.get(stub.lease_id)
        if st is None:
            return DeskResult(False, "refused: device holds no such lease")
        if player.device_id != stub.device_id:
            return DeskResult(False, "refused: wrong device for this obligation")

        player.purge_personal_data(stub.lease_id, seal_first=True)
        proof = player.return_proof(stub.lease_id)
        return self.reconcile(token, proof)

    # ------------------------------------------------------------- lifecycle
    def _finish_identity(self, req: ErasureRequest) -> None:
        if req.completed_at is not None:
            return
        req.completed_at = self.clock.now()
        if req.kind == RequestKind.ERASURE:
            # All obligations closed: nothing still needs the person's name.
            req.identity_retained = False
            self._by_subject.pop(req.subject_id, None)
            self.desk.scrub_borrower_from_audit(req.subject_id)
            self._log(
                f"CLOSE {req.request_id}: personal identity fully erased; "
                f"{len(req.obligations)} anonymised stub(s) retained"
            )
        else:
            self._log(
                f"CLOSE {req.request_id}: withdrawal obligations fulfilled; "
                f"identity retained for lawful audit"
            )

    def daily_inventory(self) -> Dict[str, object]:
        """Today's stock-take. Runs to completion even with devices out of touch.

        Reports chapter conservation (the chapter-level usable count), every
        already-completed clean-up, and every obligation still waiting -- which
        is precisely what a late return receipt can later be matched against.
        """
        waiting = [o for o in self._by_token.values() if o.pending]
        chapters: Dict[str, Dict[str, int]] = {}
        for ch in self.desk.total:
            chapters[ch] = {
                "total": self.desk.total[ch],
                "available": self.desk.pool[ch],
                "reserved_or_spent": self.desk.total[ch] - self.desk.pool[ch],
            }
        report = {
            "at": self.clock.now(),
            "chapters": chapters,
            "conservation_ok": all(
                v["available"] + v["reserved_or_spent"] == v["total"]
                for v in chapters.values()
            ),
            "requests_open": [
                rid for rid, r in self.requests.items() if not r.complete
            ],
            "obligations_waiting": [
                {
                    "token": o.token,
                    "lease_id": o.lease_id,
                    "chapter_id": o.chapter_id,
                    "device_id": o.device_id,
                    "state": o.state.value,
                    "expected": o.expected.value,
                }
                for o in waiting
            ],
            "obligations_fulfilled": sum(
                1 for o in self._by_token.values() if not o.pending
            ),
        }
        self._log(
            f"INVENTORY at={report['at']} conservation_ok={report['conservation_ok']} "
            f"waiting={len(waiting)}"
        )
        return report
