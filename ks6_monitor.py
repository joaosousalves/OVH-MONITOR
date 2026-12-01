"""Permanent KS-6 monitor with a single additional-server purchase budget.

No changes to KS-LE-6 or KS-5 journals. Default is alert-only; explicit
OVH_KS6_LIVE_CHECKOUT_ENABLED=true plus the global live gate enable checkout.
"""
from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path
import time

from ksle_monitor import (
    ALLOWED_DATACENTERS, APITransientError, MonitorError,
    api_cooldown_active, apply_api_failure, read_cooldown, write_cooldown,
    retrieve_stock, load_alerted, save_alerted, transition, mail_config, send_mail,
)
from purchase_guard import make_api_client, PurchaseSafetyError
from test_live_ks5 import run as checkout_one
from pricing import fetch_catalog

PLAN = "24sk602"
FQN = PLAN + ".ram-128g-ecc-2400.softraid-2x4000sa"
DIRECTORY = Path("/var/lib/ovh-ks6-monitor")
LOG = logging.getLogger("ks6-monitor")
RETRY_SECONDS = 900


def eligible(stocks):
    return [s for s in stocks if s.fqn == FQN and s.storage == FQN.split(".")[2]
            and s.datacenter in ALLOWED_DATACENTERS]


def once(directory=DIRECTORY, *, supplied_stocks=None):
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise PurchaseSafetyError("KS-6 state directory must be private")
    purchase = directory / "purchase.json"
    if purchase.exists() or purchase.is_symlink():
        LOG.info("KS-6 purchase slot occupied (1/1); no additional checkout; inspect purchase.json")
        return 0
    cooldown = directory / "api-backoff.json"
    if api_cooldown_active(cooldown):
        return 0
    try:
        stocks = eligible(retrieve_stock(plan_code=PLAN) if supplied_stocks is None else supplied_stocks)
    except APITransientError as exc:
        apply_api_failure(cooldown, exc)
        return 0
    until, failures = read_cooldown(cooldown)
    if until or failures:
        write_cooldown(cooldown, 0, 0)
    available = [s for s in stocks if s.available]
    LOG.info("%s: %d eligible datacenters, %d available, local purchase slots 0/1",
             PLAN, len(stocks), len(available))
    if not stocks:
        raise MonitorError("No exact approved KS-6 stock rows; no checkout")
    live = os.getenv("OVH_KS6_LIVE_CHECKOUT_ENABLED", "").lower() == "true"
    history = directory / "alerted.json"
    if not live:
        new, retained = transition(stocks, load_alerted(history))
        if new:
            send_mail(mail_config(), "[OVH] KS-6 HDD available (alert only)",
                      "\n".join(f"{s.fqn} {s.datacenter.upper()} {s.status}" for s in new))
        save_alerted(history, retained | {s.key for s in new})
        return 0
    if not available:
        return 0
    if os.getenv("OVH_LIVE_CHECKOUT_ENABLED", "").lower() != "true":
        raise PurchaseSafetyError("Global live checkout gate disabled")
    attempt_cooldown = directory / "checkout-backoff.json"
    if api_cooldown_active(attempt_cooldown):
        return 0
    # Prefer strong availability; then deterministic existing DC ordering.
    candidate = min(available, key=lambda s: (
        0 if s.status.endswith("-high") else 1,
        ALLOWED_DATACENTERS.index(s.datacenter)))
    # Durable cooldown BEFORE cart creation; a crash before checkout cannot
    # cause a five-second cart loop. The independent purchase journal is
    # written before the only potentially billable request.
    write_cooldown(attempt_cooldown, time.time() + RETRY_SECONDS, 1)
    smtp = mail_config()
    try:
        result = checkout_one(make_api_client(), directory, execute=True,
                              target="ks6", datacenter=candidate.datacenter)
    except PurchaseSafetyError as exc:
        LOG.warning("KS-6 blocked: %s", exc)
        send_mail(smtp, "[OVH] KS-6 purchase blocked", str(exc))
        return 0
    LOG.info(result)
    send_mail(smtp, "[OVH] KS-6 HDD checkout result", result)
    return 0


def campaign_check(directory=DIRECTORY):
    """Daily public catalog discovery only. Never activate KS-LE checkout."""
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise PurchaseSafetyError("Unsafe campaign discovery state directory")
    catalog = fetch_catalog()
    plans = catalog.get("plans")
    if not isinstance(plans, list) or not plans:
        raise MonitorError("Missing or empty Eco catalog")
    current = {p["planCode"] for p in plans if isinstance(p, dict)
               and isinstance(p.get("planCode"), str) and "skle" in p["planCode"].lower()}
    history = directory / "campaign-plans.json"
    previous = load_alerted(history)
    new = current - previous
    if new:
        send_mail(mail_config(), "[OVH] KS-LE catalog offers detected (review required)",
                  "New KS-LE plan codes: " + ", ".join(sorted(new)) +
                  "\nReview hardware, prices and commitment before reactivating checkout.")
    save_alerted(history, current)
    LOG.info("KS-LE catalog discovery: %d matching plans, %d new; no checkout", len(current), len(new))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign-check", action="store_true", help="Read-only daily KS-LE catalog discovery")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        return campaign_check() if args.campaign_check else once()
    except Exception as exc:
        LOG.error("KS-6 watcher stopped safely: %s", type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
