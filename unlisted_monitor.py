"""Non-billable unlisted KS-LE-6 probes and persistent stock observations."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging
from pathlib import Path
import re
from urllib.error import HTTPError

from family_policy import family_fqn
from ksle_monitor import ALLOWED_DATACENTERS
from order_probe import (OrderProbeError, find_monthly_offer, addon_hardware_code,
                         expand_cart_readback)
from cart_receipts import creation_receipt, verify_creation_receipts
from commercial_audit import validate_initial_price
from commitment_guard import inspect_commitment
from live_purchase import contract_digest
from purchase_guard import PurchaseSafetyError
from test_live_ks5 import save_state

LOG = logging.getLogger("ovh-unlisted")
PROBE_INTERVAL = 1800
LOSS_GRACE = 300
RETENTION_DAYS = 30


def utc_day(now):
    return datetime.fromtimestamp(now, timezone.utc).date().isoformat()


def stamp(now):
    return datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds")


def daily_path(root, kind, now):
    return Path(root) / f"multi-{kind}-{utc_day(now)}.json"


def prune(root, kind, now):
    cutoff = utc_day(now - RETENTION_DAYS * 86400)
    for path in Path(root).glob(f"multi-{kind}-*.json"):
        day = path.stem.removeprefix(f"multi-{kind}-")
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day) and day < cutoff:
            path.unlink(missing_ok=True)


def observe_unlisted(root, stocks, now, read_json):
    """Aggregate observed snapshots, not physical server quantities."""
    path = daily_path(root, "unlisted-stock", now)
    data = read_json(path, {})
    if not stocks:
        return
    for stock in stocks:
        row = data.setdefault(stock.key, {"first":now, "last":now, "observations":0, "statuses":[]})
        row["last"] = now
        row["observations"] += 1
        row["statuses"] = sorted(set(row["statuses"]) | {stock.status})
    save_state(path, data)
    prune(root, "unlisted-stock", now)


def stock_condition(rows):
    if not rows:
        return "EMPTY"
    if any(s.available for s in rows):
        return "AVAILABLE"
    if all(s.status == "unknown" for s in rows):
        return "ALL_UNKNOWN"
    if all(s.status == "unavailable" for s in rows):
        return "NO_STOCK"
    return "NO_KNOWN_STOCK"


def observe_health(root, plan, condition, now, read_json, notify):
    """One alert per sustained loss and one recovery; normal no-stock baseline is silent."""
    path = Path(root) / "multi-plan-health.json"
    states = read_json(path, {})
    old = states.get(plan, {})
    row = dict(old)
    if row.get("condition") != condition:
        row.update(condition=condition, since=now)
    row["lastObserved"] = now
    if condition == "AVAILABLE":
        row["everAvailable"] = True
    bad = condition in ("EMPTY", "HTTP_404", "ALL_UNKNOWN", "API_ERROR")
    # Once availability is observed, distinguish its disappearance from an API outage.
    no_stock = condition in ("NO_STOCK", "NO_KNOWN_STOCK") and row.get("everAvailable",False)
    incident = "DATA_LOSS" if bad else "STOCK_LOST" if no_stock else None
    if row.get("pending") != incident:
        row.update(pending=incident, pendingSince=now)
    active = row.get("active")
    if incident != active and (incident is None or now-row.get("pendingSince",now) >= LOSS_GRACE):
        if incident:
            subject = f"[OVH STOCK] {plan} {'API data lost' if incident == 'DATA_LOSS' else 'availability lost'}"
            body = f"{plan}: {condition} since {stamp(row['since'])}. Monitoring continues. No purchase action."
        else:
            subject = f"[OVH STOCK] {plan} recovered"
            body = f"{plan}: current condition {condition}. This is not a guarantee of available stock."
        # Persist only a delivered/accepted notification; retry on later polls, at most every 5min.
        if now >= row.get("nextNotify",0):
            row["nextNotify"] = now + LOSS_GRACE
            if notify(subject,body):
                row["active"] = incident
                row["nextNotify"] = 0
    states[plan] = row
    save_state(path, states)


def select_addons(options, plan, fqn):
    if not isinstance(options,list) or not options or len(options)>128:
        raise OrderProbeError("Unexpected Eco option list")
    families = {}
    for row in options:
        if not isinstance(row,dict) or type(row.get("mandatory")) is not bool:
            raise OrderProbeError("Unverified mandatory option metadata")
        if row["mandatory"]:
            if row.get("exclusive") is not True:
                raise OrderProbeError("Unsupported mandatory option family")
            families.setdefault(row.get("family"),[]).append(row)
    if set(families) != {"memory","storage","bandwidth"}:
        raise OrderProbeError("Unexpected mandatory option families")
    _, ram, disk = fqn.split(".")
    selected = []
    for family, wanted in (("bandwidth",None),("memory",ram),("storage",disk)):
        matches = [r for r in families[family] if isinstance(r.get("planCode"),str)
                   and (re.fullmatch(r"bandwidth-500-[a-z0-9-]+",r["planCode"]) if wanted is None
                        else addon_hardware_code(r["planCode"],plan)==wanted)]
        if len(matches)!=1:
            raise OrderProbeError("Exact mandatory hardware option not unique")
        selected.append(matches[0]["planCode"])
    return selected


def probe_cart(client, stock, max_initial):
    """Build/delete an isolated cart; never call checkout POST or payment."""
    if not family_fqn(stock.fqn) or not stock.available or stock.datacenter not in ALLOWED_DATACENTERS:
        raise OrderProbeError("Ineligible probe configuration")
    plan = stock.fqn.split(".")[0]
    configs = {"dedicated_datacenter":stock.datacenter,"dedicated_os":"none_64.en",
               "region":"canada" if stock.datacenter=="bhs" else "europe"}
    path = None
    stage = "cart"
    try:
        cart = client.request("POST","/order/cart",{"ovhSubsidiary":"PT"})
        cid = cart.get("cartId")
        if not isinstance(cid,str) or not re.fullmatch(r"[A-Za-z0-9-]{1,128}",cid):
            raise OrderProbeError("Invalid probe cart identifier")
        path = "/order/cart/"+cid
        client.request("POST",path+"/assign",{})
        stage = "offer"
        offer = find_monthly_offer(client.request("GET",path+"/eco"),plan)
        stage = "options"
        options = client.request("GET",path+"/eco/options",query={"planCode":plan})
        addons = select_addons(options,plan,stock.fqn)
        stage = "base"
        item = client.request("POST",path+"/eco",{**offer,"quantity":1})
        receipts = [creation_receipt(plan,item)]
        iid = item["itemId"]
        stage = "required configuration"
        required = client.request("GET",path+f"/item/{iid}/requiredConfiguration")
        if not isinstance(required,list) or any(not isinstance(r,dict) or type(r.get("required")) is not bool for r in required):
            raise OrderProbeError("Invalid required configuration metadata")
        if {r.get("label") for r in required if r["required"]} != set(configs):
            raise OrderProbeError("Unexpected required configurations")
        for label,value in configs.items():
            matches = [r for r in required if r.get("label")==label]
            if len(matches)!=1 or not isinstance(matches[0].get("allowedValues"),list) or value not in matches[0]["allowedValues"]:
                raise OrderProbeError("Required configuration not offered")
        stage = "addons"
        for code in addons:
            response = client.request("POST",path+"/eco/options",
                {"itemId":iid,"planCode":code,"duration":"P1M","pricingMode":"default","quantity":1})
            receipts.append(creation_receipt(code,response))
        stage = "configuration"
        for label,value in configs.items():
            client.request("POST",path+f"/item/{iid}/configuration",{"label":label,"value":value})
        stage = "quote"
        quote = client.request("GET",path+"/checkout")
        # A successful quote is only diagnostic, never permission to buy.
        stage = "validation"
        total = validate_initial_price(quote,max_initial)
        ipath = path+"/item"
        items = expand_cart_readback(client,ipath,client.request("GET",ipath),"itemId")
        cpath = ipath+f"/{iid}/configuration"
        actual = expand_cart_readback(client,cpath,client.request("GET",cpath),"configurationId")
        verify_creation_receipts({"fqn":stock.fqn,"cart_id":cid,"item_id":iid,"receipts":receipts},
                                 addons,items,actual,configs)
        zero = inspect_commitment(quote,*items)
        contract_digest(quote.get("contracts"))
        return {"result":"QUOTE_OK","detail":f"Initial {total.with_tax:.2f} EUR incl VAT; exact cart verified; explicit zero commitment={zero}; recurring and legal terms require review. No purchase."}
    except Exception as exc:
        cause = exc.__cause__
        if isinstance(cause,HTTPError):
            if cause.code==400 and stage=="quote" and "not found in the catalog" in str(exc).lower():
                detail="HTTP 400: plan absent from checkout catalog"
            else:
                detail=f"HTTP {cause.code} at {stage}"
        else:
            detail=f"{type(exc).__name__} at {stage}"
        return {"result":"QUOTE_UNVERIFIED" if stage=="validation" else "BLOCKED","detail":detail}
    finally:
        if path:
            try:
                client.request("DELETE",path)
            except Exception:
                LOG.warning("Temporary diagnostic cart cleanup failed; no order submitted")


def run_probe(root, stocks, policy, now, read_json, notify, client_factory):
    """Global 30min limit; least recently probed candidate, one cart per interval."""
    root=Path(root)
    state_path=root/"multi-unlisted-probe.json"
    state=read_json(state_path,{"nextAt":0,"last":{}})
    if not stocks or now<state["nextAt"]:
        return
    stock=min(stocks,key=lambda s:(state["last"].get(s.key,{}).get("at",0),s.key))
    previous=state["last"].get(stock.key,{})
    # Reserve interval before any network operation; durable after reboot.
    state["nextAt"]=now+PROBE_INTERVAL
    state["last"][stock.key]={"at":now,"result":"STARTED"}
    save_state(state_path,state)
    try:
        result=probe_cart(client_factory(),stock,policy.max_total_eur)
    except Exception as exc:
        result={"result":"BLOCKED","detail":type(exc).__name__+" before cart"}
    state["last"][stock.key]={"at":now,**result}
    save_state(state_path,state)
    path=daily_path(root,"unlisted-probes",now)
    day=read_json(path,{})
    row=day.setdefault(stock.key,{"attempts":0,"results":{},"last":{}})
    row["attempts"]+=1
    row["results"][result["result"]]=row["results"].get(result["result"],0)+1
    row["last"]={"at":now,**result}
    save_state(path,day)
    prune(root,"unlisted-probes",now)
    LOG.info("Unlisted probe %s: %s %s",stock.key,result["result"],result["detail"])
    if result["result"] in ("QUOTE_OK","QUOTE_UNVERIFIED") and previous.get("result")!=result["result"]:
        notify("[OVH] Unlisted KS-LE-6 checkout quotation available",
               f"{stock.key}: {result['detail']}\nDiagnostic only. No order or payment.")


def report_body(root, day, read_json):
    stocks=read_json(Path(root)/f"multi-unlisted-stock-{day}.json",{})
    probes=read_json(Path(root)/f"multi-unlisted-probes-{day}.json",{})
    health=read_json(Path(root)/"multi-plan-health.json",{})
    lines=[f"Completed UTC day: {day}",
           f"Distinct unlisted FQN/datacenter combinations observed: {len(stocks)}",
           "Observations are API snapshots, not server quantities."]
    for key,row in sorted(stocks.items()):
        lines.append(f"{key}: first {stamp(row['first'])}; last {stamp(row['last'])}; "
                     f"{row['observations']} observations; statuses {', '.join(row['statuses'])}")
    if not stocks:
        lines.append("No confirmed unlisted availability recorded; this is not proof of no stock.")
    lines.append("\nNon-billable commercial probes:")
    for key,row in sorted(probes.items()):
        lines.append(f"{key}: {row['attempts']} attempts; {row['results']}; last {row['last']['detail']}")
    if not probes:
        lines.append("No probes recorded.")
    lines.append("\nLatest stock API condition (at report time):")
    for plan,row in sorted(health.items()):
        lines.append(f"{plan}: {row['condition']}; observed {stamp(row['lastObserved'])}; incident {row.get('active') or 'none'}")
    lines.append("No purchase is performed by these diagnostic probes.")
    return "\n".join(lines)
