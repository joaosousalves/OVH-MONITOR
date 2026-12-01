"""No-network tests for the independent KS-6 watcher and fixed purchase policy."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import ks6_monitor as ks6
import test_live_ks5 as single
from ksle_monitor import Stock, APITransientError
from order_probe import addon_hardware_code
from purchase_guard import PurchaseSafetyError
from test_catalog_checkout_evidence import fixture, money


class KS6MonitorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.stock = Stock(ks6.FQN, ks6.FQN.split(".")[2], "rbx", "1H-high")
        env = patch.dict(os.environ, {"OVH_KS6_LIVE_CHECKOUT_ENABLED":"true",
                                     "OVH_LIVE_CHECKOUT_ENABLED":"true"})
        env.start()
        self.addCleanup(env.stop)

    def test_exact_fqn_and_location_only(self):
        wrong = [
            Stock(ks6.FQN.replace("128g","256g"), self.stock.storage,"rbx","1H-high"),
            Stock(ks6.FQN.replace("2x4000sa","2x500nvme"),"softraid-2x500nvme","rbx","1H-high"),
            Stock(ks6.FQN,self.stock.storage,"hil","1H-high"),
            Stock(ks6.FQN,"wrong","rbx","1H-high"),
        ]
        self.assertEqual(ks6.eligible([self.stock,*wrong]),[self.stock])
        self.assertEqual(addon_hardware_code("softraid-2x4000sa-24sk60","24sk602"),self.stock.storage)

    def test_live_one_purchase_then_no_more_api_calls(self):
        def checkout(client,directory,**kwargs):
            self.assertEqual(kwargs,{"execute":True,"target":"ks6","datacenter":"rbx"})
            (directory/"purchase.json").write_text(json.dumps({"status":"submitted","orderId":123}))
            return "CHECKOUT SUBMITTED"
        with patch.object(ks6,"retrieve_stock",return_value=[self.stock]) as stock, \
             patch.object(ks6,"checkout_one",side_effect=checkout) as buy, \
             patch.object(ks6,"make_api_client"),patch.object(ks6,"mail_config"),patch.object(ks6,"send_mail"):
            self.assertEqual(ks6.once(self.directory),0)
            self.assertEqual(ks6.once(self.directory),0)
            buy.assert_called_once()
            stock.assert_called_once()

    def test_api_cooldown(self):
        with patch.object(ks6,"retrieve_stock",side_effect=APITransientError("HTTP 429")) as stock, \
             patch.object(ks6,"checkout_one") as buy:
            ks6.once(self.directory)
            ks6.once(self.directory)
            stock.assert_called_once()
            buy.assert_not_called()

    def test_alert_only_never_buys_and_deduplicates(self):
        with patch.dict(os.environ,{"OVH_KS6_LIVE_CHECKOUT_ENABLED":"false"}), \
             patch.object(ks6,"retrieve_stock",return_value=[self.stock]), \
             patch.object(ks6,"checkout_one") as buy,patch.object(ks6,"mail_config"), \
             patch.object(ks6,"send_mail") as mail:
            ks6.once(self.directory)
            ks6.once(self.directory)
            buy.assert_not_called()
            mail.assert_called_once()

    def test_precheckout_failure_cooldown(self):
        with patch.object(ks6,"retrieve_stock",return_value=[self.stock]), \
             patch.object(ks6,"checkout_one",side_effect=PurchaseSafetyError("price")) as buy, \
             patch.object(ks6,"make_api_client"),patch.object(ks6,"mail_config"),patch.object(ks6,"send_mail"):
            ks6.once(self.directory)
            ks6.once(self.directory)
            buy.assert_called_once()

    def test_campaign_detection_read_only(self):
        catalog={"plans":[{"planCode":"24sk602"},{"planCode":"28skle06-v2"}]}
        with patch.object(ks6,"fetch_catalog",return_value=catalog), \
             patch.object(ks6,"mail_config"),patch.object(ks6,"send_mail") as mail, \
             patch.object(ks6,"checkout_one") as buy:
            ks6.campaign_check(self.directory)
            ks6.campaign_check(self.directory)
            mail.assert_called_once()
            buy.assert_not_called()

    def test_ks6_single_checkout_realistic_fixture(self):
        catalog, quote, record, items, configs, rows, codes = fixture()
        plan,ram,storage=ks6.FQN.split(".")
        new_codes=[plan,"bandwidth-500-25sk",ram+"-24sk60",storage+"-24sk60"]
        for entry,code in zip([catalog["plans"][0],*catalog["addons"]],new_codes):
            entry["planCode"]=code
        base=catalog["plans"][0]
        for row in base["pricings"]:
            row["price"]=3899000000*(12 if row["mode"]=="upfront12" else 1)
            row["tax"]=row["price"]*23//100
        configs={"dedicated_datacenter":"rbx","region":"europe","dedicated_os":"none_64.en"}
        base["configurations"]=[{"name":k,"values":[v]} for k,v in configs.items()]
        for family,code in zip(base["addonFamilies"],new_codes[1:]):
            family.update(addons=[code],default=code)
        quote["prices"]={"withoutTax":money(77.98),"tax":money(17.94),"withTax":money(95.92)}
        for row in quote["details"]:
            if row["totalPrice"]["value"]:
                row["unitPrice"]=row["totalPrice"]=money(38.99)
        client=Mock()
        def request(method,path,payload=None,query=None):
            prefix="/order/cart/test-cart"
            if path=="/order/catalog/public/eco": return catalog
            if path=="/order/cart": return {"cartId":"test-cart"}
            if path==prefix+"/eco" and method=="GET":
                return [{"planCode":plan,"duration":"P1M","pricingMode":"default"}]
            if path in (prefix+"/eco",prefix+"/eco/options") and method=="POST":
                return items[new_codes.index(payload["planCode"])]
            if path==prefix+"/item" and method=="GET": return items
            if path==prefix+"/item/1/configuration" and method=="GET":
                return [{"label":k,"value":v} for k,v in configs.items()]
            if path==prefix+"/checkout" and method=="GET": return quote
            if path=="/me/order/123/status": return "checking"
            return {}
        client.request.side_effect=request
        def submit(cid):
            self.assertEqual(json.loads((self.directory/"purchase.json").read_text())["status"],"reserved")
            return {"orderId":123}
        client._submit_live_checkout.side_effect=submit
        with patch.object(single,"inspect_payment_evidence",return_value=Mock(saved_default_valid=True)), \
             patch.dict(os.environ,{"OVH_LIVE_APPROVED_CONTRACT_SHA256":""}):
            result=single.run(client,self.directory,execute=True,target="ks6",datacenter="rbx",stock_check=Mock())
            self.assertIn("CHECKOUT SUBMITTED",result)
            with self.assertRaises(PurchaseSafetyError):
                single.run(client,self.directory,execute=True,target="ks6",datacenter="rbx",stock_check=Mock())
        client._submit_live_checkout.assert_called_once()
        data=json.loads((self.directory/"purchase.json").read_text())
        self.assertEqual(data["initialEUR"],"95.92")
        self.assertEqual(data["monthlyEUR"],"47.96")


if __name__=="__main__":
    unittest.main()
