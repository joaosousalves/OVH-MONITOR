"""One explicitly authorized real KS-5 checkout in RBX. Never scheduled.

Uses the same cart API transport, receipt verification and strict commercial
reconciliation as production. Does not touch the KS-LE-6 quota.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from decimal import Decimal
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import stat
import tempfile
import time

from cart_receipts import creation_receipt, verify_creation_receipts
from catalog_checkout_evidence import reconcile_selected_components
from commitment_guard import inspect_commitment
from commercial_audit import _renewal_vat_gross
from ksle_monitor import mail_config, send_mail
from live_purchase import contract_digest, _write_review
from order_probe import catalog_selection, find_monthly_offer, expand_cart_readback, verify_available_test_fqn
from payment_evidence import inspect_payment_evidence
from purchase_guard import make_api_client, PurchaseSafetyError
from renewal_pricing import inspect_cart_renewals

PLAN = "24sk50-v1"
FQN = PLAN + ".ram-32g-ecc-2400.softraid-2x2000sa"
DC = "rbx"
MAX_INITIAL = Decimal("50.00")
MAX_MONTHLY = Decimal("25.00")
DIRECTORY = Path("/var/lib/ovh-ks5-live-test")
LOG = logging.getLogger("ks5-live-test")


def save_state(path, state):
    temp = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
            temp = Path(f.name)
            os.fchmod(f.fileno(), 0o600)
            json.dump(state, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def run(client, directory, *, execute=False, stock_check=verify_available_test_fqn,
        target="ks5", datacenter=None):
    """Fixed single-purchase policies; never accept an arbitrary FQN or cap."""
    if target == "ks5" and datacenter in (None, DC):
        plan, fqn, dc, max_initial, max_monthly = PLAN, FQN, DC, MAX_INITIAL, MAX_MONTHLY
    elif target == "ks6" and datacenter in {"bhs", "fra", "gra", "lon", "rbx", "sbg", "waw"}:
        plan, fqn, dc = "24sk602", "24sk602.ram-128g-ecc-2400.softraid-2x4000sa", datacenter
        max_initial, max_monthly = Decimal("96.00"), Decimal("48.00")
        if execute and os.getenv("OVH_KS6_LIVE_CHECKOUT_ENABLED", "").lower() != "true":
            raise PurchaseSafetyError("KS-6 live checkout is not enabled")
        if Path(directory) == DIRECTORY:
            raise PurchaseSafetyError("KS-6 must not use the KS-5 journal")
    else:
        raise PurchaseSafetyError("Unapproved single-purchase target")
    directory = Path(directory)
    if directory.is_symlink():
        raise PurchaseSafetyError("Unsafe test state directory")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.stat().st_mode & 0o077:
        raise PurchaseSafetyError("Test state directory must be private")
    fd = os.open(directory / "test.lock",
                 os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    state_path = directory / "purchase.json"
    cart_path = None
    attempted = False
    started = time.monotonic()
    stage = "preflight"
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_mode & 0o077:
            raise PurchaseSafetyError("Unsafe test lock")
        fcntl.flock(fd, fcntl.LOCK_EX)
        if state_path.exists() or state_path.is_symlink():
            raise PurchaseSafetyError("One-time purchase already attempted; inspect purchase.json; never retry")
        if execute and os.getenv("OVH_LIVE_CHECKOUT_ENABLED", "").strip().lower() != "true":
            raise PurchaseSafetyError("Live checkout flag is not enabled")
        stock_check(plan, fqn, dc)
        stage = "catalog"
        catalog = client.request("GET", "/order/catalog/public/eco", query={"ovhSubsidiary":"PT"})
        configs, addons = catalog_selection(catalog, "default", dc, plan, target_fqn=fqn)
        codes = [plan, *addons]
        stage = "cart creation"
        cart = client.request("POST", "/order/cart", {"ovhSubsidiary":"PT"})
        cid = cart.get("cartId") if isinstance(cart, dict) else None
        if not isinstance(cid, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,128}", cid):
            raise PurchaseSafetyError("Missing valid cart ID")
        cart_path = "/order/cart/" + cid
        client.request("POST", cart_path + "/assign", {})
        offer = find_monthly_offer(client.request("GET", cart_path + "/eco"), plan)
        fields = {"duration":offer["duration"], "pricingMode":offer["pricingMode"], "quantity":1}
        base = client.request("POST", cart_path + "/eco", {"planCode":plan, **fields})
        receipts = [creation_receipt(plan, base)]
        item_id = receipts[0]["id"]
        for addon in addons:
            item = client.request("POST", cart_path + "/eco/options",
                                  {"itemId":item_id, "planCode":addon, **fields})
            receipts.append(creation_receipt(addon, item))
        for label, value in configs.items():
            client.request("POST", cart_path + f"/item/{item_id}/configuration",
                           {"label":label, "value":value})
        stage = "cart identity"
        ipath = cart_path + "/item"
        cpath = ipath + f"/{item_id}/configuration"
        items = expand_cart_readback(client, ipath, client.request("GET", ipath), "itemId")
        config_rows = expand_cart_readback(client, cpath, client.request("GET", cpath), "configurationId")
        record = {"fqn":fqn, "datacenter":dc, "cart_id":cid, "item_id":item_id, "receipts":receipts}
        verify_creation_receipts(record, addons, items, config_rows, configs)
        stage = "commercial quote"
        quote = client.request("GET", cart_path + "/checkout")
        initial, monthly = reconcile_selected_components(
            catalog, codes, quote, max_initial=max_initial, max_monthly=max_monthly,
            expected_count=len(codes))
        inspect_commitment(quote, *items)
        has_renewal = any(isinstance(p, dict) and p.get("label") == "RENEW"
                          for item in items for p in (item["prices"] if isinstance(item.get("prices"), list) else []))
        if has_renewal:
            explicit, _ = _renewal_vat_gross(items)
            renewal = inspect_cart_renewals(items)
            if explicit != monthly or renewal.amount_eur is None or explicit < renewal.amount_eur:
                raise PurchaseSafetyError("Explicit renewal differs from catalog")
        digest, payload = contract_digest(quote.get("contracts"))
        _write_review(directory / "contract-review.json", digest, payload)
        pin = os.getenv("OVH_LIVE_APPROVED_CONTRACT_SHA256", "").strip().lower()
        if pin and pin != digest:
            raise PurchaseSafetyError("Contract fingerprint differs from configured pin")
        stage = "payment readiness"
        if not inspect_payment_evidence(client).saved_default_valid:
            raise PurchaseSafetyError("No verified default one-click payment method")
        stage = "final quote"
        final = client.request("GET", cart_path + "/checkout")
        inspect_commitment(final)
        final_initial, final_monthly = reconcile_selected_components(
            catalog, codes, final, max_initial=max_initial, max_monthly=max_monthly,
            expected_count=len(codes))
        if (final_initial, final_monthly, contract_digest(final.get("contracts"))[0]) != (initial, monthly, digest):
            raise PurchaseSafetyError("Quote or contracts changed during verification")
        description = (f"{fqn} at {dc.upper()}; initial {initial.with_tax:.2f} EUR; monthly "
                       f"{monthly:.2f} EUR incl. VAT; zero catalog commitment")
        print("VALIDATED: " + description, flush=True)
        if not execute:
            return "DRY RUN: no order or payment; cart deleted"
        stage = "durable reservation"
        state = {"status":"reserved", "fqn":fqn, "datacenter":dc,
                 "cartId":cid, "initialEUR":str(initial.with_tax), "monthlyEUR":str(monthly),
                 "contractSHA256":digest, "createdAt":datetime.now(timezone.utc).isoformat()}
        save_state(state_path, state)
        attempted = True
        stage = "checkout POST"
        try:
            response = client._submit_live_checkout(cid)
            order_id = response.get("orderId") if isinstance(response, dict) else None
            if type(order_id) is not int or not 0 < order_id < 10**15:
                raise PurchaseSafetyError("Missing valid order ID")
        except Exception:
            state["status"] = "unknown"
            save_state(state_path, state)
            return "CHECKOUT UNKNOWN: inspect OVH Manager; never retry automatically"
        state.update(status="submitted", orderId=order_id)
        save_state(state_path, state)
        result = (f"CHECKOUT SUBMITTED: order {order_id}; {description}; "
                  f"payment requested, NOT confirmed; elapsed {time.monotonic()-started:.2f}s")
        try:
            status = client.request("GET", f"/me/order/{order_id}/status")
            status = status.get("status") if isinstance(status, dict) else status
            if status in ("notPaid","checking","delivering","delivered","documentsRequested","cancelling","cancelled"):
                result += f"; order status={status}"
        except Exception:
            result += "; order status unavailable"
        return result
    except Exception as exc:
        # Never echo raw transport errors containing account or cart identifiers.
        if isinstance(exc, PurchaseSafetyError):
            raise
        raise PurchaseSafetyError(f"Test blocked during {stage}: {type(exc).__name__}") from None
    finally:
        if cart_path is not None and not attempted:
            try:
                client.request("DELETE", cart_path)
            except Exception:
                LOG.warning("Temporary cart cleanup failed; no checkout submitted")
        os.close(fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="Submit ONE real paid order after all checks")
    args = parser.parse_args()
    try:
        result = run(make_api_client(), DIRECTORY, execute=args.execute)
        print(result, flush=True)
        if args.execute and result.startswith(("CHECKOUT SUBMITTED", "CHECKOUT UNKNOWN")):
            try:
                send_mail(mail_config(), "[OVH TEST] KS-5 RBX checkout", result)
            except Exception:
                print("Email unavailable; inspect local journal; do not retry checkout", flush=True)
        return 1 if result.startswith("CHECKOUT UNKNOWN") else 0
    except (PurchaseSafetyError, OSError) as exc:
        print("BLOCKED: " + (str(exc) if isinstance(exc, PurchaseSafetyError) else "local filesystem error"))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
