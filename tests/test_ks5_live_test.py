"""Offline tests for manually authorized one-time KS-5 checkout."""
from copy import deepcopy
from decimal import Decimal
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_catalog_checkout_evidence import fixture, money
import test_live_ks5 as ks5
from purchase_guard import PurchaseSafetyError


class KS5LiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        catalog, quote, record, items, configs, rows, codes = fixture()
        plan, ram, storage = ks5.FQN.split(".")
        new_codes = [plan, codes[1], ram+"-"+plan, storage+"-"+plan]
        for entry, code in zip([catalog["plans"][0], *catalog["addons"]], new_codes):
            entry["planCode"] = code
        base = catalog["plans"][0]
        for row in base["pricings"]:
            row["price"] = 1599000000 * (12 if row["mode"]=="upfront12" else 1)
            row["tax"] = row["price"]*23//100
        configs = {"dedicated_datacenter":"rbx","region":"europe","dedicated_os":"none_64.en"}
        base["configurations"] = [{"name":k,"values":[v]} for k,v in configs.items()]
        for family, code in zip(base["addonFamilies"], new_codes[1:]):
            family.update(addons=[code],default=code)
        quote["prices"] = {"withoutTax":money(31.98),"tax":money(7.36),"withTax":money(39.34)}
        for row in quote["details"]:
            if row["totalPrice"]["value"]:
                row["unitPrice"] = row["totalPrice"] = money(15.99)
        self.quote = quote
        self.catalog = catalog
        self.items = items
        self.configs = [{"label":k,"value":v} for k,v in configs.items()]
        self.codes = new_codes
        self.client = Mock()
        self.client.request.side_effect = self.request
        self.client._submit_live_checkout.return_value = {"orderId":12345}
        self.env = patch.dict(os.environ,{"OVH_LIVE_CHECKOUT_ENABLED":"true","OVH_LIVE_APPROVED_CONTRACT_SHA256":""})
        self.env.start()
        self.addCleanup(self.env.stop)

    def request(self, method, path, payload=None, query=None):
        base = "/order/cart/test-cart"
        if path == "/order/catalog/public/eco":
            return self.catalog
        if path == "/order/cart":
            return {"cartId":"test-cart"}
        if path == base+"/eco" and method=="GET":
            return [{"planCode":ks5.PLAN,"duration":"P1M","pricingMode":"default"}]
        if path in (base+"/eco",base+"/eco/options") and method=="POST":
            return self.items[self.codes.index(payload["planCode"])]
        if path == base+"/item" and method=="GET":
            return self.items
        if path == base+"/item/1/configuration" and method=="GET":
            return self.configs
        if path == base+"/checkout" and method=="GET":
            return self.quote
        if path == "/me/order/12345/status":
            return "checking"
        return {}

    def run_test(self, execute):
        with patch.object(ks5,"inspect_payment_evidence",return_value=Mock(saved_default_valid=True)):
            return ks5.run(self.client,self.directory,execute=execute,stock_check=Mock())

    def test_dry_run_no_order_and_cleanup(self):
        self.assertIn("DRY RUN",self.run_test(False))
        self.client._submit_live_checkout.assert_not_called()
        self.assertFalse((self.directory/"purchase.json").exists())
        self.client.request.assert_any_call("DELETE","/order/cart/test-cart")

    def test_real_simulation_durable_reservation_then_no_second(self):
        def submit(cid):
            self.assertEqual(json.loads((self.directory/"purchase.json").read_text())["status"],"reserved")
            return {"orderId":12345}
        self.client._submit_live_checkout.side_effect=submit
        self.assertIn("CHECKOUT SUBMITTED",self.run_test(True))
        self.assertEqual(json.loads((self.directory/"purchase.json").read_text())["orderId"],12345)
        with self.assertRaises(PurchaseSafetyError):
            self.run_test(True)
        self.client._submit_live_checkout.assert_called_once_with("test-cart")

    def test_timeout_blocks_retry(self):
        self.client._submit_live_checkout.side_effect=TimeoutError()
        self.assertIn("UNKNOWN",self.run_test(True))
        self.assertEqual(json.loads((self.directory/"purchase.json").read_text())["status"],"unknown")
        with self.assertRaises(PurchaseSafetyError):
            self.run_test(True)
        self.client._submit_live_checkout.assert_called_once()

    def test_over_cap_never_submits(self):
        self.quote["prices"]={"withoutTax":money(60),"tax":money(13.8),"withTax":money(73.8)}
        with self.assertRaises(PurchaseSafetyError):
            self.run_test(True)
        self.client._submit_live_checkout.assert_not_called()

    def test_wrong_hardware_graph_never_submits(self):
        self.items[0]["options"]=[2,3,5]
        with self.assertRaises(PurchaseSafetyError):
            self.run_test(True)
        self.client._submit_live_checkout.assert_not_called()


if __name__=="__main__":
    unittest.main()
