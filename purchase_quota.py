"""Global two-server KS-LE-6 quota: identical or different disks, Europe/Canada.

No live checkout transport exists in this application. A future single-host
purchaser must atomically reserve one of TWO global slots before any billable
request. The slots cannot be reset automatically. A timeout/uncertain order
blocks the second attempt until manually reconciled. Any legacy ledger must
be manually reconciled; never silently migrate or discard it.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import fcntl
import json
import os
import re
from pathlib import Path
import stat
import tempfile

from purchase_guard import (
    APPROVED_FQNS, DATACENTERS, EXPECTED_FQN, PLAN_CODE,
    PurchaseSafetyError, parse_eur,
)

GLOBAL_LIMIT = 2
SCHEMA = 2
DEFAULT_PATH = "/var/lib/ovh-ksle-purchase/purchases-v2.json"
OPEN_STATES = frozenset(("reserved", "submitted", "unknown"))
STATES = OPEN_STATES | {"confirmed"}


def _valid_fqn(fqn: str) -> bool:
    return isinstance(fqn, str) and fqn in APPROVED_FQNS


class PurchaseQuota:
    """Atomic, persistent global quota, allowing repeated FQN and plan.

    Multiple purchasing hosts must NOT use this local filesystem lock.
    The caller receives an integer slot 1 or 2 (not a plan identifier).
    All four 128 GB disk layouts are approved by the owner. No live
    checkout method is provided here.
    """
    def __init__(self, path: Path, approved_fqns: tuple[str, ...] = APPROVED_FQNS,
                 max_servers: int = GLOBAL_LIMIT, *, dynamic: bool = False):
        if type(max_servers) is not int or max_servers not in (1, 2):
            raise PurchaseSafetyError("Global max server count must be 1 or 2")
        if (not isinstance(approved_fqns, tuple) or not approved_fqns
                or approved_fqns[0] != EXPECTED_FQN
                or len(set(approved_fqns)) != len(approved_fqns)
                or any(not _valid_fqn(f) for f in approved_fqns)):
            raise PurchaseSafetyError(
                "Only explicitly approved KS-LE-6 128GB disk FQNs permitted"
            )
        self.path = Path(path)
        self.approved = frozenset(approved_fqns)
        self.max_servers = max_servers
        self.dynamic = dynamic

    def _allowed(self, fqn):
        if self.dynamic:
            from family_policy import family_fqn
            return family_fqn(fqn)
        return _valid_fqn(fqn) and fqn in self.approved

    def _check_legacy(self) -> None:
        """Never ignore existing entries from an older ledger."""
        for legacy_name in ("intent.json", "purchases-v1.json"):
            path = self.path.with_name(legacy_name)
            if path != self.path and (path.exists() or path.is_symlink()):
                raise PurchaseSafetyError(
                    f"Existing {legacy_name} requires reconciliation before new reservations"
                )

    def read(self) -> list[dict]:
        if self.path.is_symlink():
            raise PurchaseSafetyError("Purchase quota journal symlink forbidden")
        try:
            info = self.path.stat()
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise PurchaseSafetyError("Cannot inspect purchase quota journal") from exc
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise PurchaseSafetyError("Purchase quota journal must be a 0600 regular file")
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PurchaseSafetyError("Corrupted purchase quota journal; further orders blocked") from exc
        if (not isinstance(payload, dict) or payload.get("schema") != SCHEMA
                or not isinstance(payload.get("attempts"), list)
                or len(payload["attempts"]) > GLOBAL_LIMIT):
            raise PurchaseSafetyError("Unrecognized purchase quota schema or record count")
        attempts = payload["attempts"]
        slots: set[int] = set()
        order_ids: set[int] = set()
        for item in attempts:
            if not isinstance(item, dict):
                raise PurchaseSafetyError("Invalid purchase quota entry")
            slot = item.get("slot")
            amount = item.get("totalEur")
            if (type(slot) is not int or slot not in (1, 2) or slot in slots
                    or not self._allowed(item.get("fqn"))
                    or item.get("planCode") != item["fqn"].split(".")[0]
                    or item.get("datacenter") not in DATACENTERS
                    or item.get("status") not in STATES):
                raise PurchaseSafetyError("Invalid or duplicated purchase slot")
            try:
                parse_eur(amount, label="recorded initial charge")
            except PurchaseSafetyError as exc:
                raise PurchaseSafetyError("Invalid purchase quota initial charge") from exc
            if item["status"] in ("submitted", "confirmed"):
                if type(item.get("orderId")) is not int or not 0 < item["orderId"] < 10**15:
                    raise PurchaseSafetyError("Submitted record requires known order ID")
                if item["orderId"] in order_ids:
                    raise PurchaseSafetyError("Repeated order ID in purchase quota")
                order_ids.add(item["orderId"])
            elif "orderId" in item:
                raise PurchaseSafetyError("Unsubmitted or uncertain record has unexpected order ID")
            if "cartId" in item and (not isinstance(item["cartId"], str)
                    or not re.fullmatch(r"[A-Za-z0-9-]{1,128}", item["cartId"])):
                raise PurchaseSafetyError("Invalid recorded cart identity")
            if "cartId" in item and any(other is not item and isinstance(other, dict)
                    and other.get("cartId") == item["cartId"] for other in attempts):
                raise PurchaseSafetyError("Repeated cart identity in purchase quota")
            slots.add(slot)
        if sorted(slots) != list(range(1, len(attempts) + 1)):
            raise PurchaseSafetyError("Nonconsecutive purchase slots; refusing further purchases")
        for key, expected in self.counts(attempts).items():
            if key in payload and (type(payload[key]) is not int or payload[key] != expected):
                raise PurchaseSafetyError("Purchase counter inconsistent with durable ledger")
        return attempts

    @staticmethod
    def counts(attempts):
        return {"reservedCount": len(attempts),
                "submittedCount": sum(r["status"] in ("submitted", "confirmed") for r in attempts),
                "confirmedCount": sum(r["status"] == "confirmed" for r in attempts)}

    def _write(self, attempts: list[dict]) -> None:
        tmp = None
        try:
            with tempfile.NamedTemporaryFile("w", dir=self.path.parent,
                                             encoding="utf-8", prefix=".quota-",
                                             delete=False) as file:
                tmp = Path(file.name)
                os.fchmod(file.fileno(), 0o600)
                json.dump({"schema": SCHEMA, "attempts": attempts, **self.counts(attempts)}, file, sort_keys=True)
                file.flush()
                os.fsync(file.fileno())
            os.replace(tmp, self.path)
            tmp = None
            dirfd = os.open(str(self.path.parent), os.O_RDONLY)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
        finally:
            if tmp is not None:
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def _locked(self, callback):
        directory = self.path.parent
        if directory.is_symlink():
            raise PurchaseSafetyError("Purchase quota directory symlink forbidden")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.stat().st_mode & 0o022:
            raise PurchaseSafetyError("Purchase quota directory permissions unsafe")
        fd = os.open(str(directory / ".purchases-v2.lock"),
                     os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise PurchaseSafetyError("Unsafe purchase quota lock file")
            fcntl.flock(fd, fcntl.LOCK_EX)
            self._check_legacy()
            return callback(self.read())
        finally:
            os.close(fd)

    def reserve(self, *, fqn: str, datacenter: str, total: Decimal,
                cart_id: str | None = None) -> int | None:
        """Reserve one of two global slots; return slot number or None if full.

        A second identical KS-LE-6 configuration is allowed after the
        first order is confirmed. NEVER release a reserved slot on timeouts.
        """
        if not self._allowed(fqn):
            raise PurchaseSafetyError("KS-LE-6 128GB disk FQN is not approved")
        if datacenter not in DATACENTERS:
            raise PurchaseSafetyError("Only allowed Europe/Canada datacenters may be ordered")
        if not isinstance(total, Decimal) or not total.is_finite() or total <= 0 or (self.dynamic and total > Decimal("96.00")):
            raise PurchaseSafetyError("Initial EUR total must be a positive Decimal")
        total = parse_eur(total, label="initial EUR total")
        if cart_id is not None and (not isinstance(cart_id, str)
                or not re.fullmatch(r"[A-Za-z0-9-]{1,128}", cart_id)):
            raise PurchaseSafetyError("Invalid checkout cart identity")

        def apply(attempts: list[dict]) -> int | None:
            if len(attempts) >= self.max_servers:
                return None
            if any(item["status"] in OPEN_STATES for item in attempts):
                raise PurchaseSafetyError(
                    "Previous purchase is unresolved; cannot reserve another server"
                )
            if cart_id is not None and any(row.get("cartId") == cart_id for row in attempts):
                raise PurchaseSafetyError("Cart already used for an earlier checkout")
            slot = len(attempts) + 1
            attempts.append({
                "slot": slot,
                "planCode": fqn.split(".")[0],
                "fqn": fqn,
                "datacenter": datacenter,
                "totalEur": str(total),
                "status": "reserved",
                "createdAt": datetime.now(timezone.utc).isoformat(),
                **({"cartId": cart_id} if cart_id is not None else {}),
            })
            self._write(attempts)
            return slot

        return self._locked(apply)

    def reserve_batch(self, candidates, *, expected_entries):
        """Atomically reserve all validated carts before parallel checkout.

        Existing acknowledged submissions may occupy a slot. Unknown or
        reserved entries always block a NEW batch. Snapshot must still match.
        """
        if not isinstance(candidates, list) or not 1 <= len(candidates) <= 2:
            raise PurchaseSafetyError("Invalid checkout batch size")
        def apply(attempts):
            if attempts != expected_entries:
                raise PurchaseSafetyError("Purchase ledger changed during verification")
            if any(r["status"] in ("reserved", "unknown") for r in attempts):
                raise PurchaseSafetyError("Previous purchase is unresolved")
            if len(attempts) + len(candidates) > self.max_servers:
                raise PurchaseSafetyError("Global purchase quota exceeded")
            ids = {r.get("cartId") for r in attempts}
            slots = []
            for item in candidates:
                fqn, dc, total, cid = (item[k] for k in ("fqn", "datacenter", "total", "cart_id"))
                if (not self._allowed(fqn) or dc not in DATACENTERS or
                        not isinstance(total, Decimal) or not total.is_finite() or
                        not Decimal("0") < total <= Decimal("96.00" if self.dynamic else "90.00") or
                        not isinstance(cid, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,128}", cid) or cid in ids):
                    raise PurchaseSafetyError("Invalid or duplicate batch cart")
                ids.add(cid)
                slot = len(attempts) + 1
                slots.append(slot)
                attempts.append({"slot": slot, "planCode": fqn.split(".")[0], "fqn": fqn,
                                 "datacenter": dc, "totalEur": str(parse_eur(total, label="initial EUR total")),
                                 "cartId": cid, "status": "reserved",
                                 "createdAt": datetime.now(timezone.utc).isoformat()})
            self._write(attempts)
            return slots
        return self._locked(apply)

    def update_outcome(self, *, slot: int, status: str,
                       order_id: int | None = None) -> None:
        """Only reserved->submitted/unknown, submitted->confirmed.

        'confirmed' requires external human verification: an order ID by
        itself is not evidence of payment or provisioning.
        """
        if type(slot) is not int or slot not in (1, 2):
            raise PurchaseSafetyError("Invalid purchase slot")
        if status not in ("submitted", "unknown", "confirmed"):
            raise PurchaseSafetyError("Invalid purchase outcome")
        if status in ("submitted", "confirmed"):
            if type(order_id) is not int or not 0 < order_id < 10**15:
                raise PurchaseSafetyError("Verified numeric order ID required")
        elif order_id is not None:
            raise PurchaseSafetyError("Unknown outcome cannot include an order ID")

        def apply(attempts: list[dict]) -> None:
            match = [record for record in attempts if record["slot"] == slot]
            if len(match) != 1:
                raise PurchaseSafetyError("Purchase slot not found")
            record = match[0]
            previous = record["status"]
            if (previous == "reserved" and status not in ("submitted", "unknown")) or (
                previous == "submitted" and status != "confirmed"
            ) or previous in ("unknown", "confirmed"):
                raise PurchaseSafetyError("Unsafe purchase outcome transition")
            if status == "confirmed" and record.get("orderId") != order_id:
                raise PurchaseSafetyError("Order ID differs from existing submitted order")
            if order_id is not None and any(r is not record and r.get("orderId") == order_id for r in attempts):
                raise PurchaseSafetyError("Repeated order ID in purchase quota")
            record["status"] = status
            record["updatedAt"] = datetime.now(timezone.utc).isoformat()
            if order_id is not None:
                record["orderId"] = order_id
            self._write(attempts)

        self._locked(apply)


def run_quota_status() -> int:
    """Show local reservation count; does not create orders or query account."""
    try:
        configured = os.getenv("OVH_AUTO_BUY_MAX_SERVERS", "2")
        if configured not in ("1", "2"):
            raise PurchaseSafetyError("OVH_AUTO_BUY_MAX_SERVERS must be 1 or 2")
        path = Path(os.getenv("OVH_AUTO_BUY_QUOTA_JOURNAL", DEFAULT_PATH))
        quota = PurchaseQuota(path, max_servers=int(configured), dynamic=os.getenv("OVH_KSLE_DYNAMIC_ENABLED", "").lower() == "true")
        quota._check_legacy()
        attempts = quota.read()
        print(f"KS-LE-6 purchase quota: {len(attempts)}/{quota.max_servers} "
              "reserved slots (local monitor ledger, not account-wide).")
        counts = quota.counts(attempts)
        print(f"Submitted: {counts['submittedCount']}/{quota.max_servers}; confirmed delivery: {counts['confirmedCount']}/{quota.max_servers}")
        for item in attempts:
            print(
                f"  Slot {item['slot']}: {item['fqn']} / "
                f"{item['datacenter'].upper()} / {item['status']}"
            )
        print("Approved future disk choices (highest priority first): " + ", ".join(
            fqn.split(".")[2] for fqn in APPROVED_FQNS
        ))
        print("Dynamic family mode: any 128GB disk configuration within caps." if quota.dynamic else "All four 128GB disk layouts are approved as purchase preferences.")
        print("Same or different disks can fill both slots, with global max two.")
        print("Only Europe or Canada; status command is read-only. No reservation created.")
        return 0
    except (PurchaseSafetyError, OSError, ValueError) as exc:
        print(f"Quota status unavailable; purchases blocked: {exc}")
        return 1

