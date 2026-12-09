"""Offline regression tests for diagnostics, reporting and stock loss."""
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import multi_monitor as multi
import unlisted_monitor as u
from ksle_monitor import Stock, PLAN_CODE
from order_probe import OrderProbeError

FQN=PLAN_CODE+".ram-128g-ddr4-ecc-2400.softraid-3x1000nvme"


class UnlistedMonitorTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.stock=Stock(FQN,FQN.split(".")[2],"bhs","1H-low")
        self.now=1760000000

    def test_daily_aggregation_keeps_disappeared_stock(self):
        u.observe_unlisted(self.root,[self.stock],self.now,multi.read_json)
        u.observe_unlisted(self.root,[self.stock],self.now+5,multi.read_json)
        u.observe_unlisted(self.root,[],self.now+10,multi.read_json)
        report=u.report_body(self.root,u.utc_day(self.now),multi.read_json)
        self.assertIn(self.stock.key,report)
        self.assertIn("2 observations",report)
        self.assertIn("not server quantities",report)

    def test_loss_and_recovery_only_once(self):
        send=Mock(return_value=True)
        for t,condition in [(0,"AVAILABLE"),(5,"ALL_UNKNOWN"),(304,"ALL_UNKNOWN"),(305,"ALL_UNKNOWN"),
                            (310,"EMPTY"),(600,"HTTP_404"),(605,"AVAILABLE"),(610,"AVAILABLE")]:
            u.observe_health(self.root,PLAN_CODE,condition,self.now+t,multi.read_json,send)
        self.assertEqual(send.call_count,2)
        self.assertIn("API data lost",send.call_args_list[0].args[0])
        self.assertIn("recovered",send.call_args_list[1].args[0])

    def test_normal_unavailable_then_availability_loss(self):
        send=Mock(return_value=True)
        for t,condition in [(0,"NO_STOCK"),(600,"NO_STOCK"),(610,"AVAILABLE"),
                            (620,"NO_STOCK"),(920,"NO_STOCK"),(925,"NO_STOCK")]:
            u.observe_health(self.root,PLAN_CODE,condition,self.now+t,multi.read_json,send)
        self.assertEqual(send.call_count,1)
        self.assertIn("availability lost",send.call_args.args[0])

    def test_probe_cooldown_durable_and_rotates(self):
        other=Stock(FQN,FQN.split(".")[2],"gra","1H-low")
        policy=Mock(max_total_eur=Decimal("96"))
        with patch.object(u,"probe_cart",return_value={"result":"BLOCKED","detail":"HTTP 400"}) as probe:
            for t in (0,5,1799,1800):
                u.run_probe(self.root,[self.stock,other],policy,self.now+t,multi.read_json,Mock(),Mock())
            self.assertEqual(probe.call_count,2)
            self.assertNotEqual(probe.call_args_list[0].args[1],probe.call_args_list[1].args[1])

    def test_probe_rejects_checkout_400_and_deletes_cart(self):
        addon_codes=["bandwidth-500-ks-gen0",FQN.split(".")[1]+"-"+PLAN_CODE,FQN.split(".")[2]+"-"+PLAN_CODE]
        options=[{"family":family,"mandatory":True,"exclusive":True,"planCode":code}
                 for family,code in zip(("bandwidth","memory","storage"),addon_codes)]
        path="/order/cart/test-cart"
        seen=[]
        def req(method,route,payload=None,**kwargs):
            seen.append((method,route))
            if method=="POST" and route=="/order/cart": return {"cartId":"test-cart"}
            if method=="POST" and route==path+"/assign": return {}
            if method=="GET" and route==path+"/eco":
                return [{"planCode":PLAN_CODE,"prices":[{"duration":"P1M","pricingMode":"default"}]}]
            if method=="GET" and route==path+"/eco/options": return options
            if method=="GET" and route.endswith("/requiredConfiguration"):
                return [{"label":label,"required":True,"allowedValues":[value]} for label,value in
                        {"dedicated_datacenter":"bhs","dedicated_os":"none_64.en","region":"canada"}.items()]
            if method=="POST" and route in (path+"/eco",path+"/eco/options"):
                return {"itemId":len(seen),"productId":"eco","duration":"P1M"}
            if method=="POST" and route.endswith("/configuration"): return {}
            if method=="GET" and route==path+"/checkout":
                try:
                    raise HTTPError("https://example.invalid",400,"Bad Request",{},None)
                except HTTPError as exc:
                    raise OrderProbeError("plan not found in the catalog") from exc
            if method=="DELETE" and route==path: return {}
            raise AssertionError((method,route))
        client=Mock()
        client.request.side_effect=req
        result=u.probe_cart(client,self.stock,Decimal("96"))
        self.assertEqual(result,{"result":"BLOCKED","detail":"HTTP 400: plan absent from checkout catalog"})
        self.assertEqual(seen[-1],("DELETE",path))
        self.assertNotIn(("POST",path+"/checkout"),seen)
        client._submit_live_checkout.assert_not_called()

    def test_unknown_and_no_stock_distinct(self):
        self.assertEqual(u.stock_condition([]),"EMPTY")
        self.assertEqual(u.stock_condition([Stock(FQN,self.stock.storage,"bhs","unknown")]),"ALL_UNKNOWN")
        self.assertEqual(u.stock_condition([Stock(FQN,self.stock.storage,"bhs","unavailable")]),"NO_STOCK")
        self.assertEqual(u.stock_condition([self.stock]),"AVAILABLE")


if __name__=="__main__":
    unittest.main()
