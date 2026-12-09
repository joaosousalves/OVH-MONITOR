"""Multi-model stock scheduler, independent checkout worker and daily report.

The stock service is the single public polling source. The checkout service
uses a fresh snapshot and the existing cart/account checks and durable quota.
Never run the old KS-LE/KS-6 timers concurrently with this scheduler.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, replace
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import logging
import os
from pathlib import Path
import time
from urllib.error import HTTPError, URLError

from family_policy import discover_plans, family_fqn, family_plan
from health_monitor import record_heartbeat, check_health
from ksle_monitor import (
    PLAN_CODE, ALLOWED_DATACENTERS, Stock, MonitorError, APITransientError,
    api_cooldown_active, apply_api_failure, read_cooldown, write_cooldown,
    retry_after_seconds, retrieve_stock, load_alerted, save_alerted, transition,
    mail_config, send_mail,
)
import ks6_monitor
import unlisted_monitor as unlisted_monitor
from live_batch import run_live_batch
from pricing import fetch_catalog
from purchase_guard import PurchasePolicy, OrderJournal, make_api_client, PurchaseSafetyError, DEFAULT_JOURNAL
from purchase_quota import PurchaseQuota, DEFAULT_PATH
from test_live_ks5 import save_state

ROOT = Path("/var/lib/ovh-ksle-purchase")
CONFIG = Path(__file__).with_name("monitor-policies.json")
LOG = logging.getLogger("ovh-multi-monitor")


def policy_from_config(path=CONFIG):
    cfg = json.loads(Path(path).read_text())
    le = cfg["ksle6"]
    if (cfg["schema"] != 1 or cfg["stockIntervalSeconds"] != 5
            or cfg["catalogIntervalSeconds"] != 300 or cfg["fixedCommitment"] is not False
            or le["ramGB"] != 128 or le["storage"] != "any" or type(le["maxServers"]) is not int
            or le["maxServers"] not in (1, 2)
            or cfg["ks6"] != {"maxServers":1,"planCode":"24sk602","ramGB":128,
                              "storage":"softraid-2x4000sa","maxInitialEUR":"96.00","maxMonthlyEUR":"48.00"}
            or tuple(cfg["datacenters"]) != ALLOWED_DATACENTERS):
        raise PurchaseSafetyError("Invalid or unauthorized central monitor policy")
    total, monthly = Decimal(le["maxInitialEUR"]), Decimal(le["maxMonthlyEUR"])
    if not (total.is_finite() and monthly.is_finite()
            and Decimal(0) < total <= Decimal("96.00") and Decimal(0) < monthly <= Decimal("48.00")):
        raise PurchaseSafetyError("Central policy exceeds approved KS-LE-6 caps")
    if os.getenv("OVH_KSLE_DYNAMIC_ENABLED", "").lower() != "true":
        raise PurchaseSafetyError("Dynamic family mode must be explicitly enabled")
    original = PurchasePolicy.from_env()
    return replace(original, max_total_eur=total, max_monthly_eur=monthly,
                   max_servers=le["maxServers"], dynamic=True)


def read_json(path, default):
    path = Path(path)
    if path.is_symlink():
        raise PurchaseSafetyError("Monitor state symlink forbidden")
    if not path.exists():
        return default
    if not path.is_file() or path.stat().st_mode & 0o077:
        raise PurchaseSafetyError("Monitor state is not private")
    return json.loads(path.read_text())


def notify(subject, body):
    try:
        send_mail(mail_config(), subject, body)
        LOG.info("SMTP accepted notification: %s", subject)
        return True
    except Exception as exc:
        LOG.warning("Email unavailable: %s", type(exc).__name__)
        return False


BLOCKED_REMINDER_SECONDS = 6 * 3600
BLOCKED_RETRY_SECONDS = 15 * 60


def notify_blocked(root, subject, body, *, now=None):
    """Persist per-reason warning cooldown; never throttle purchase outcomes."""
    now = time.time() if now is None else now
    path = Path(root) / "multi-blocked-alerts.json"
    key = hashlib.sha256((subject + "\n" + body).encode()).hexdigest()
    try:
        history = read_json(path, {})
        if not isinstance(history, dict):
            raise ValueError("Invalid blocked alert journal")
        history = {k: v for k, v in history.items()
                   if isinstance(v, (int, float)) and v > now - BLOCKED_REMINDER_SECONDS}
        if history.get(key, 0) > now:
            LOG.info("Repeated checkout warning suppressed (email cooldown)")
            return False
        # Reserve cooldown before SMTP. A crash cannot cause an email loop.
        history[key] = now + BLOCKED_REMINDER_SECONDS
        save_state(path, history)
    except (OSError, ValueError, PurchaseSafetyError) as exc:
        LOG.warning("Checkout warning journal unavailable: %s; warning retained in service logs", type(exc).__name__)
        return False
    if not notify(subject, body):
        history[key] = now + BLOCKED_RETRY_SECONDS
        try:
            save_state(path, history)
        except OSError:
            LOG.warning("Could not shorten failed warning SMTP cooldown")
        return False
    return True


def refresh_catalog(root, now, cooldown):
    path = root / "family-catalog.json"
    old = read_json(path, {"checkedAt":0,"known":[PLAN_CODE],"current":[],"digest":""})
    if not isinstance(old["known"], list) or not all(family_plan(p) for p in old["known"]):
        raise PurchaseSafetyError("Invalid cached family plan list")
    if "verifiedAt" in old and now - old["checkedAt"] < 300:
        return old
    try:
        catalog = fetch_catalog()
        found = discover_plans(catalog)
        known = sorted(set(old["known"]) | found | {PLAN_CODE})
        if len(known) > 8:
            raise PurchaseSafetyError("Too many KS-LE-6 revisions; inspect catalog")
        plans = [p for p in catalog["plans"] if isinstance(p, dict) and p.get("planCode") in found]
        addon_codes = {a for p in plans for fam in p.get("addonFamilies", []) if isinstance(fam, dict)
                       for a in fam.get("addons", []) if isinstance(a, str)}
        addons = [a for a in catalog.get("addons", []) if isinstance(a, dict) and a.get("planCode") in addon_codes]
        digest = hashlib.sha256(json.dumps([plans,addons],sort_keys=True).encode()).hexdigest()
        other = sorted({p["planCode"] for p in catalog["plans"] if isinstance(p, dict)
                        and isinstance(p.get("planCode"), str) and "skle" in p["planCode"].lower()
                        and not family_plan(p["planCode"])})
        generation = old.get("generation", 0) + int(found != set(old["current"]))
        state = {"checkedAt":now,"verifiedAt":now,"generation":generation,
                 "known":known,"current":sorted(found),"digest":digest,"other":other}
        save_state(path,state)
        if found != set(old["current"]) or (found and digest != old["digest"]) or other != old.get("other",[]):
            notify("[OVH] Eco campaign catalog changed",
                   f"KS-LE-6 current: {', '.join(sorted(found)) or 'none'}\n"
                   f"Known revisions continuously monitored: {', '.join(known)}\n"
                   f"Other KS-LE codes (alert only): {', '.join(other) or 'none'}\n"
                   "Exact 128GB, prices and zero commitment must pass live checkout validation.")
        return state
    except HTTPError as exc:
        if exc.code == 429 or 500 <= exc.code < 600:
            apply_api_failure(cooldown, APITransientError(f"Catalog HTTP {exc.code}",
                retry_after_seconds(exc.headers.get("Retry-After") if exc.headers else None)))
            return None
        LOG.warning("Catalog unavailable HTTP %d; continuing known plans",exc.code)
    except (URLError, TimeoutError, OSError, ValueError) as exc:
        LOG.warning("Catalog refresh unavailable (%s); continuing known plans",type(exc).__name__)
    # Retry a failed discovery after 60s, rather than downloading every 5s.
    old["checkedAt"] = now - 240
    old.setdefault("verifiedAt",None)
    save_state(path,old)
    return old


def commercial_plans(snapshot, now):
    """Use only a recent successful catalog observation to exclude plans.

    An old/missing observation is unknown, not evidence that a plan is absent.
    In that case the existing fresh checkout catalog validation remains mandatory.
    """
    verified = snapshot.get("catalogVerifiedAt")
    current = snapshot.get("catalogCurrent")
    if (type(verified) not in (int, float) or not 0 <= now-verified <= 300
            or not isinstance(current, list) or not all(family_plan(p) for p in current)):
        return None
    return set(current)


def stock_once(root=ROOT, now=None):
    root = Path(root)
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    if root.is_symlink() or root.stat().st_mode & 0o077:
        raise PurchaseSafetyError("Shared monitor directory must be private")
    cooldown = root / "shared-stock-backoff.json"
    if api_cooldown_active(cooldown):
        return 0
    supplied_now = now
    now = time.time() if now is None else now
    discovered = refresh_catalog(root,now,cooldown)
    if discovered is None:
        return 0
    rows = []
    successful = 0
    failed = 0
    for plan in [*discovered["known"], ks6_monitor.PLAN]:
        try:
            result = retrieve_stock(plan_code=plan,allow_empty=True)
        except APITransientError as exc:
            if family_plan(plan):
                unlisted_monitor.observe_health(root,plan,"API_ERROR",now,read_json,notify)
            apply_api_failure(cooldown,exc)
            return 0
        except MonitorError as exc:
            if family_plan(plan):
                condition = "HTTP_404" if str(exc) == "OVHcloud API HTTP 404" else "API_ERROR"
                unlisted_monitor.observe_health(root,plan,condition,now,read_json,notify)
            if plan != ks6_monitor.PLAN and plan not in discovered["current"] and str(exc) == "OVHcloud API HTTP 404":
                LOG.info("%s: absent from catalog and stock endpoint (HTTP 404)",plan)
                successful += 1
                continue
            LOG.warning("%s: stock check failed (%s); continuing other models",plan,type(exc).__name__)
            failed += 1
            continue
        successful += 1
        if plan == ks6_monitor.PLAN:
            rows.extend(ks6_monitor.eligible(result))
        else:
            eligible = [s for s in result if family_fqn(s.fqn)
                        and s.storage == s.fqn.split(".")[2] and s.datacenter in ALLOWED_DATACENTERS]
            rows.extend(eligible)
            unlisted_monitor.observe_health(root,plan,unlisted_monitor.stock_condition(eligible),now,read_json,notify)
            # Persist observations immediately, even if a later model hits a shared backoff.
            catalog_now = commercial_plans({"catalogVerifiedAt":discovered.get("verifiedAt"),
                                            "catalogCurrent":discovered["current"]},now)
            if catalog_now is not None and plan not in catalog_now:
                unlisted_monitor.observe_unlisted(root,[s for s in eligible if s.available],now,read_json)
        LOG.info("%s: %d stock rows",plan,len(result))
    until, failures = read_cooldown(cooldown)
    if successful and (until or failures):
        write_cooldown(cooldown,0,0)
    snapshot = root / "multi-stock.json"
    prior = read_json(snapshot,{"polls":0,"date":"","stockEvents":0})
    day = datetime.fromtimestamp(now,timezone.utc).date().isoformat()
    available = sorted(s.key for s in rows if s.available)
    event = root / "multi-event.json"
    old_event = read_json(event,{"available":[]})
    catalog_info = {"catalogVerifiedAt":discovered.get("verifiedAt"),
                    "catalogCurrent":discovered["current"],
                    "catalogGeneration":discovered.get("generation",0)}
    current = commercial_plans(catalog_info, now)
    unlisted = [s for s in rows if s.available and family_fqn(s.fqn)
                and current is not None and s.fqn.split(".")[0] not in current]
    unlisted_keys = {s.key for s in unlisted}
    orderable_le = sorted(s.key for s in rows if s.available and family_fqn(s.fqn)
                          and s.key not in unlisted_keys)
    new_event = {"available":available,"orderableLe":orderable_le,
                 "catalogGeneration":catalog_info["catalogGeneration"] if orderable_le else 0}
    changed = old_event != new_event
    daily = prior.get("date") == day
    save_state(snapshot,{"checkedAt":time.time() if supplied_now is None else supplied_now,"date":day,
                         "rows":[asdict(s) for s in rows],
                         **catalog_info,
                         "polls":(prior["polls"] if daily else 0)+int(bool(successful) and not failed),
                         "failedChecks":(prior.get("failedChecks",0) if daily else 0)+failed,
                         "stockEvents":(prior.get("stockEvents",0) if daily else 0)+int(changed and bool(available))})
    if successful and not failed:
        record_heartbeat(root/"multi-stock-heartbeat.json")
    if changed:
        save_state(event,new_event)
    # Keep one notification per unlisted stock occurrence. A confirmed return
    # to catalog or explicit unavailable stock resets it; a missing row does not.
    absent_history = root/"multi-unlisted-alerted.json"
    previous_absent = load_alerted(absent_history)
    observed = {s.key:s for s in rows}
    retained_absent = {key for key in previous_absent
                       if not (current is not None and key.split(".",1)[0] in current)
                       and (key not in observed or observed[key].available)}
    new_absent = [s for s in unlisted if s.key not in retained_absent]
    if new_absent:
        notify("[OVH STOCK] KS-LE-6 available in API, absent from catalog",
               "\n".join(f"{s.fqn} {s.datacenter.upper()} {s.status}" for s in new_absent)
               + "\nAutomatic purchase blocked while absent from public catalog. Non-billable diagnostic probes may run separately.")
        retained_absent.update(s.key for s in new_absent)
    if retained_absent != previous_absent:
        save_alerted(absent_history,retained_absent)
    history = root/"multi-alerted.json"
    new, retained = transition([s for s in rows if s.key not in unlisted_keys],load_alerted(history))
    if new:
        notify("[OVH STOCK] KS-LE-6 / KS-6 available",
               "\n".join(f"{s.fqn} {s.datacenter.upper()} {s.status}" for s in new))
    if new or retained != load_alerted(history):
        save_alerted(history,retained | {s.key for s in new})
    LOG.info("Multi-stock poll: %d eligible, %d available, %d known LE revisions, %d failed checks",len(rows),len(available),len(discovered["known"]),failed)
    return 1 if failed else 0


def buy_once(root=ROOT, ks6_directory=ks6_monitor.DIRECTORY):
    root = Path(root)
    policy = policy_from_config()
    cooldown = root/"shared-stock-backoff.json"
    if api_cooldown_active(cooldown):
        return 0
    snap = read_json(root/"multi-stock.json",None)
    if snap is None or not 0 <= time.time()-snap["checkedAt"] <= 30:
        LOG.warning("Waiting for fresh shared stock snapshot; no checkout")
        return 0
    rows = [Stock(**s) for s in snap["rows"]]
    le = [s for s in rows if family_fqn(s.fqn) and s.storage == s.fqn.split(".")[2]
          and s.datacenter in policy.datacenters]
    current = commercial_plans(snap,time.time())
    unlisted = [s for s in le if s.available and current is not None
                and s.fqn.split(".")[0] not in current]
    if unlisted:
        LOG.info("KS-LE-6 stock reported but absent from PT catalog; no cart for %s",
                 ", ".join(sorted({s.fqn.split(".")[0] for s in unlisted})))
    le = [s for s in le if current is None or s.fqn.split(".")[0] in current]
    generation = snap.get("catalogGeneration",0)
    regular = ks6_monitor.eligible(rows)
    quota = PurchaseQuota(Path(os.getenv("OVH_AUTO_BUY_QUOTA_JOURNAL",DEFAULT_PATH)),
                          max_servers=policy.max_servers,dynamic=True)
    journal = OrderJournal(Path(os.getenv("OVH_AUTO_BUY_JOURNAL",DEFAULT_JOURNAL)))
    LOG.info("KS-LE-6 dynamic mode: %s; %d maximum; %s initial / %s monthly EUR; KS-6 max 1 additional",
             "LIVE" if os.getenv("OVH_LIVE_CHECKOUT_ENABLED","").lower()=="true" else "ALERT_ONLY",
             policy.max_servers,policy.max_total_eur,policy.max_monthly_eur)
    entries = quota.read()
    event_keys = sorted(s.key for s in le if s.available)
    attempt = root/"multi-le-attempt.json"
    prior = read_json(attempt,{"keys":[],"at":0})
    live = os.getenv("OVH_LIVE_CHECKOUT_ENABLED","").lower()=="true"
    result = ("WAITING: KS-LE-6 stock in API but absent from PT commercial catalog"
              if unlisted and not event_keys else "WAITING: no eligible KS-LE-6 stock")
    if live and (event_keys or any(e["status"]=="submitted" for e in entries)):
        if not event_keys or prior["keys"] != event_keys or prior.get("catalogGeneration") != generation or time.time()-prior["at"]>=900 or len(entries)>=policy.max_servers:
            if event_keys and len(entries)<policy.max_servers:
                save_state(attempt,{"keys":event_keys,"at":time.time(),"catalogGeneration":generation})
            try:
                result = run_live_batch(policy,le,journal,quota,root,make_api_client)
                if "SUBMITTED:" in result or "UNKNOWN:" in result:
                    notify("[OVH LIVE] KS-LE-6 checkout results",result)
                elif "BLOCKED:" in result:
                    notify_blocked(root,"[OVH LIVE] KS-LE-6 checkout blocked",result)
            except Exception as exc:
                result = "KS-LE-6 checkout blocked: " + type(exc).__name__
                notify_blocked(root,"[OVH LIVE] KS-LE-6 checkout blocked",result)
    LOG.info("%s; %s",result,quota.counts(quota.read()))
    ks6_purchase = Path(ks6_directory)/"purchase.json"
    if ks6_purchase.exists() or ks6_purchase.is_symlink():
        LOG.info("KS-6 purchase slot occupied (1/1); skipping checkout")
    elif regular and any(s.available for s in regular) and not api_cooldown_active(cooldown):
        try:
            ks6_monitor.once(ks6_directory,supplied_stocks=regular)
        except Exception as exc:
            LOG.error("KS-6 checkout blocked: %s",type(exc).__name__)
            notify_blocked(root,"[OVH] KS-6 checkout blocked",type(exc).__name__)
    if not api_cooldown_active(cooldown):
        reconcile_ks6(ks6_directory)
    record_heartbeat(root/"multi-commercial-heartbeat.json")
    return 0


def reconcile_ks6(directory):
    """Observe the one known KS-6 order; never pay again or free its slot."""
    path = Path(directory)/"purchase.json"
    state = read_json(path,None)
    if state is None or state.get("status") != "submitted":
        return
    oid = state.get("orderId")
    if type(oid) is not int or not 0 < oid < 10**15 or state.get("fqn") != ks6_monitor.FQN:
        LOG.warning("KS-6 journal identity requires manual review; no checkout")
        return
    try:
        value = make_api_client().request("GET",f"/me/order/{oid}/status")
        status = value.get("status") if isinstance(value,dict) else value
        if status not in ("notPaid","checking","delivering","delivered","documentsRequested","cancelling","cancelled"):
            LOG.warning("KS-6 order status unavailable")
            return
        if status != state.get("orderStatus"):
            state["orderStatus"] = status
            if status == "delivered":
                state["status"] = "confirmed"
            save_state(path,state)
            notify("[OVH] KS-6 order status",f"Order {oid}: {status}; purchase slot remains occupied.")
    except Exception as exc:
        LOG.warning("KS-6 status read failed: %s",type(exc).__name__)


def health_once(root=ROOT):
    root=Path(root)
    LOG.info(check_health(state_path=root/"multi-health.json",
        stock_path=root/"multi-stock-heartbeat.json",
        commercial_path=root/"multi-commercial-heartbeat.json",
        notify=lambda subject,body:send_mail(mail_config(),subject.replace("KS-LE-6","KS-LE-6 / KS-6"),body)))
    return 0


def daily_report(root=ROOT,ks6_directory=ks6_monitor.DIRECTORY):
    root=Path(root)
    snap=read_json(root/"multi-stock.json",{})
    policy=policy_from_config()
    quota=PurchaseQuota(Path(os.getenv("OVH_AUTO_BUY_QUOTA_JOURNAL",DEFAULT_PATH)),
                        max_servers=policy.max_servers,dynamic=True)
    le=quota.counts(quota.read())
    ks6=read_json(Path(ks6_directory)/"purchase.json",{})
    until,failures=read_cooldown(root/"shared-stock-backoff.json")
    summary=(f"UTC day: {snap.get('date','unknown')}\nSuccessful stock polls: {snap.get('polls',0)}\n"
             f"Failed per-model stock checks: {snap.get('failedChecks',0)}\n"
             f"New availability transitions: {snap.get('stockEvents',0)}\n"
             f"Last successful snapshot: {snap.get('checkedAt','unknown')} (Unix UTC)\n"
             f"Current shared API backoff: {max(0,int(until-time.time()))} seconds; consecutive failures: {failures}\n"
             f"KS-LE-6 slots: {le}\nKS-6 slot: {ks6.get('status','available (0/1)')}\n"
             "Submitted does not mean payment or delivery confirmed.")
    send_mail(mail_config(),"[OVH] Daily KS-LE-6 / KS-6 monitor report",summary)
    LOG.info("Daily report sent")
    return 0


def probe_once(root=ROOT):
    root=Path(root)
    if api_cooldown_active(root/"shared-stock-backoff.json"):
        return 0
    now=time.time()
    snap=read_json(root/"multi-stock.json",{})
    if not 0 <= now-snap.get("checkedAt",0) <= 30:
        LOG.info("No fresh stock snapshot for diagnostic probe")
        return 0
    current=commercial_plans(snap,now)
    if current is None:
        LOG.info("No recent successful catalog observation for diagnostic probe")
        return 0
    policy=policy_from_config()
    rows=[Stock(**s) for s in snap["rows"]]
    eligible=[s for s in rows if s.available and family_fqn(s.fqn)
              and s.storage==s.fqn.split(".")[2] and s.datacenter in policy.datacenters
              and s.fqn.split(".")[0] not in current]
    unlisted_monitor.run_probe(root,eligible,policy,now,read_json,notify,make_api_client)
    return 0


def unlisted_daily(root=ROOT):
    root=Path(root)
    day=unlisted_monitor.utc_day(time.time()-86400)
    body=unlisted_monitor.report_body(root,day,read_json)
    send_mail(mail_config(),"[OVH] Daily unlisted KS-LE-6 stock report - "+day,body)
    LOG.info("Daily unlisted stock report sent for %s",day)
    return 0


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode",choices=("stock","buy","health","daily","probe","unlisted-daily"))
    args=parser.parse_args()
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s")
    try:
        return {"stock":stock_once,"buy":buy_once,"health":health_once,"daily":daily_report,"probe":probe_once,"unlisted-daily":unlisted_daily}[args.mode]()
    except Exception as exc:
        LOG.error("Multi-monitor %s stopped safely: %s",args.mode,type(exc).__name__)
        return 1


if __name__=="__main__":
    raise SystemExit(main())
