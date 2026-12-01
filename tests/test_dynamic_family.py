"""Dynamic campaign integration tests. No network, payments, or real emails."""
import os
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import multi_monitor as multi
import live_purchase as live
import live_batch as batch
from family_policy import family_fqn, discover_plans
from ksle_monitor import Stock, PLAN_CODE, APITransientError, MonitorError, parse_stock
from purchase_guard import PurchasePolicy, OrderJournal, PurchaseSafetyError, choose_candidate, APPROVED_FQNS
from purchase_quota import PurchaseQuota
from pending_orders import PendingOrderInventory, _is_target_plan
from account_reconciliation import AccountInventory
from test_catalog_checkout_evidence import fixture, money

NEW = "28skle06-v2.ram-128g-ddr5-ecc-4800.softraid-2x2000nvme"


class DynamicFamilyTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        env=patch.dict(os.environ,{
            "OVH_KSLE_DYNAMIC_ENABLED":"true","OVH_LIVE_CHECKOUT_ENABLED":"true",
            "OVH_AUTO_BUY_ENABLED":"false","OVH_AUTO_BUY_MAX_TOTAL_EUR":"96.00",
            "OVH_AUTO_BUY_MAX_MONTHLY_EUR":"48.00","OVH_LIVE_APPROVED_CONTRACT_SHA256":"",
            "OVH_AUTO_BUY_MAX_SERVERS":"2","OVH_AUTO_BUY_QUOTA_JOURNAL":str(self.root/"purchases-v2.json"),
            "OVH_AUTO_BUY_JOURNAL":str(self.root/"intent.json"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.policy=multi.policy_from_config()
        self.stock=Stock(NEW,NEW.split(".")[2],"bhs","1H-high")
        self.quota=PurchaseQuota(self.root/"purchases-v2.json",dynamic=True)

    def test_exact_model_and_memory(self):
        self.assertTrue(family_fqn(NEW))
        self.assertEqual(discover_plans({"plans":[{"planCode":NEW.split(".")[0]},{"planCode":"28skle07-v2"}]}),{NEW.split(".")[0]})
        for wrong in (NEW.replace("128g","256g"),NEW.replace("128g","64g"),NEW.replace("skle06","skle07"),NEW.replace("skle06","sk06")):
            self.assertFalse(family_fqn(wrong))
        self.assertEqual(choose_candidate([self.stock],self.policy),self.stock)

    def test_legacy_and_new_revision_same_two_slots(self):
        legacy=PurchaseQuota(self.quota.path)
        slot=legacy.reserve(fqn=APPROVED_FQNS[0],datacenter="bhs",total=Decimal("66.40"),cart_id="old")
        legacy.update_outcome(slot=slot,status="submitted",order_id=123)
        entries=self.quota.read()
        slots=self.quota.reserve_batch([{"fqn":NEW,"datacenter":"bhs","total":Decimal("95.92"),"cart_id":"new"}],expected_entries=entries)
        self.assertEqual(slots,[2])
        self.assertEqual(self.quota.read()[1]["planCode"],"28skle06-v2")
        with self.assertRaises(PurchaseSafetyError):
            self.quota.reserve_batch([{"fqn":NEW,"datacenter":"bhs","total":Decimal("95.92"),"cart_id":"third"}],expected_entries=self.quota.read())

    def test_new_price_cap(self):
        for price in ("96.01","100.00"):
            with self.assertRaises(PurchaseSafetyError):
                self.quota.reserve_batch([{"fqn":NEW,"datacenter":"bhs","total":Decimal(price),"cart_id":"x"}],expected_entries=[])
        self.assertEqual(self.quota.read(),[])

    def test_pending_family_revision(self):
        self.assertTrue(_is_target_plan({"order":{"plan":{"code":"28skle06-v2"}}}))

    def test_retired_plan_still_polled_and_new_revision_discovered(self):
        with patch.object(multi,"fetch_catalog",return_value={"plans":[{"planCode":"28skle06-v2"}],"addons":[]}), \
             patch.object(multi,"retrieve_stock",side_effect=lambda **kw: [self.stock] if kw["plan_code"]=="28skle06-v2" else []) as poll, \
             patch.object(multi,"notify"),patch.object(multi,"record_heartbeat"):
            multi.stock_once(self.root)
        self.assertEqual([x.kwargs["plan_code"] for x in poll.call_args_list],[PLAN_CODE,"28skle06-v2","24sk602"])
        snap=multi.read_json(self.root/"multi-stock.json",None)
        self.assertEqual(snap["rows"][0]["fqn"],NEW)
        self.assertEqual(parse_stock([],plan_code=PLAN_CODE,allow_empty=True),[])

    def test_shared_rate_limit_stops_other_model(self):
        with patch.object(multi,"fetch_catalog",return_value={"plans":[{"planCode":"24sk602"}]}), \
             patch.object(multi,"retrieve_stock",side_effect=APITransientError("HTTP 429")) as poll, \
             patch.object(multi,"notify"):
            multi.stock_once(self.root)
            multi.stock_once(self.root)
            poll.assert_called_once()

    def test_absent_old_endpoint_does_not_prevent_regular_check(self):
        def poll(**kwargs):
            if kwargs["plan_code"]==PLAN_CODE:
                raise MonitorError("OVHcloud API HTTP 404")
            return []
        with patch.object(multi,"fetch_catalog",return_value={"plans":[{"planCode":"24sk602"}]}), \
             patch.object(multi,"retrieve_stock",side_effect=poll) as retrieve, \
             patch.object(multi,"notify"),patch.object(multi,"record_heartbeat") as heartbeat:
            self.assertEqual(multi.stock_once(self.root),0)
            self.assertEqual(retrieve.call_count,2)
            heartbeat.assert_called_once()

    def test_dynamic_quote_with_actual_new_catalog_shape(self):
        catalog,quote,record,items,configs,config_rows,codes=fixture()
        plan,ram,storage=NEW.split(".")
        new_codes=[plan,codes[1],ram+"-"+plan,storage+"-"+plan]
        for component,code in zip([catalog["plans"][0],*catalog["addons"]],new_codes):
            component["planCode"]=code
        base=catalog["plans"][0]
        for row in base["pricings"]:
            row["price"]=3899000000*(12 if row["mode"]=="upfront12" else 1)
            row["tax"]=row["price"]*23//100
        for family,code in zip(base["addonFamilies"],new_codes[1:]):
            family.update(addons=[code],default=code)
        quote["prices"]={"withoutTax":money(77.98),"tax":money(17.94),"withTax":{**money(95.92),"text":"95.92 EUR"}}
        for detail in quote["details"]:
            if detail["totalPrice"]["value"]:
                detail["unitPrice"]=detail["totalPrice"]=money(38.99)
        record["fqn"]=NEW
        record["receipts"]=[{"code":code,"id":i} for i,code in enumerate(new_codes,1)]
        client=Mock()
        def request(method,path,payload=None,**kwargs):
            prefix="/order/cart/cart-example"
            if method=="POST":
                if path=="/order/cart": return {"cartId":"cart-example","expire":"2030-01-01T00:00:00Z"}
                if path in (prefix+"/eco",prefix+"/eco/options"): return items[new_codes.index(payload["planCode"])]
                if path==prefix+"/assign" or path.endswith("/configuration"): return {}
            if path=="/order/catalog/public/eco": return catalog
            if path==prefix+"/eco": return [{"planCode":plan,"duration":"P1M","pricingMode":"default"}]
            if path.endswith("/configuration"): return config_rows
            if path.endswith("/item"): return items
            if path.endswith("/checkout"): return quote
            raise AssertionError((method,path))
        client.request.side_effect=request
        from retained_cart import read_retained
        retained=self.root/"retained-cart.json"
        live.prepare_live_cart(self.policy,client,[self.stock],OrderJournal(self.root/"intent.json"),self.quota,retained,allow_submitted=True)
        self.assertEqual(read_retained(retained)["fqn"],NEW)
        with patch.object(live,"inspect_payment_evidence",return_value=Mock(saved_default_valid=True)):
            self.assertEqual(live.verify_retained(client,self.policy,read_retained(retained),self.root/"review.json"),Decimal("95.92"))
            quote["prices"]["withTax"]=money(96.01)
            with self.assertRaises(PurchaseSafetyError):
                live.verify_retained(client,self.policy,record,self.root/"review.json")
        client._submit_live_checkout.assert_not_called()

    def test_parallel_new_family_uses_existing_batch_and_two_slots(self):
        from retained_cart import persist_retained
        import threading
        barrier=threading.Barrier(2,timeout=3)
        client=Mock()
        def prepare(policy,client,stocks,journal,quota,path,**kwargs):
            cid="new-b" if path.stem.endswith("-2") else "new-a"
            persist_retained(path,cart_id=cid,item_id=1,fqn=NEW,datacenter="bhs",expire="2030-01-01T00:00:00Z")
        def submit(cid):
            self.assertEqual(len(self.quota.read()),2)
            barrier.wait()
            return {"orderId":201 if cid=="new-a" else 202}
        client._submit_live_checkout.side_effect=submit
        remote=PendingOrderInventory(AccountInventory(0,0,2),0,0,0)
        with patch.object(batch,"prepare_live_cart",side_effect=prepare), \
             patch.object(batch,"verify_retained",return_value=Decimal("95.92")), \
             patch.object(batch,"reconcile_pending_orders",return_value=remote):
            result=batch.run_live_batch(self.policy,[self.stock],OrderJournal(self.root/"intent.json"),
                                       self.quota,self.root,lambda:client)
        self.assertEqual(result.count("LIVE CHECKOUT SUBMITTED:"),2)
        self.assertEqual(self.quota.counts(self.quota.read())["submittedCount"],2)


if __name__=="__main__":
    unittest.main()
