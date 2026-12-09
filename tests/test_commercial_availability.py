"""Distinguish public availability from the commercial catalog; no live calls."""
from dataclasses import asdict
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError

import multi_monitor as multi
from ksle_monitor import Stock, PLAN_CODE
from ks6_monitor import PLAN as KS6_PLAN
from purchase_guard import APPROVED_FQNS


class CommercialAvailabilityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.stock = Stock(APPROVED_FQNS[2], APPROVED_FQNS[2].split(".")[2], "bhs", "1H-low")
        self.now = time.time()
        self.catalog = {"plans":[{"planCode":KS6_PLAN}],"addons":[]}

    def poll(self, at):
        with patch.object(multi,"fetch_catalog",return_value=self.catalog), \
             patch.object(multi,"retrieve_stock",side_effect=lambda **kw:[self.stock] if kw["plan_code"]==PLAN_CODE else []), \
             patch.object(multi,"record_heartbeat"):
            return multi.stock_once(self.root,now=at)

    def test_unlisted_stock_alert_once_and_raw_stock_preserved(self):
        with patch.object(multi,"notify",return_value=True) as send:
            self.poll(self.now)
            self.poll(self.now+5)
            self.poll(self.now+301)
            alerts = [c for c in send.call_args_list if "absent from catalog" in c.args[0]]
            self.assertEqual(len(alerts),1)
            event=multi.read_json(self.root/"multi-event.json",None)
            self.assertEqual(event["available"],[self.stock.key])
            self.assertEqual(event["orderableLe"],[])
            snap=multi.read_json(self.root/"multi-stock.json",None)
            self.assertEqual(snap["rows"],[asdict(self.stock)])

    def test_catalog_return_triggers_event_even_if_stock_unchanged(self):
        with patch.object(multi,"notify",return_value=True):
            self.poll(self.now)
            before=multi.read_json(self.root/"multi-event.json",None)
            self.catalog["plans"].append({"planCode":PLAN_CODE})
            self.poll(self.now+301)
            after=multi.read_json(self.root/"multi-event.json",None)
        self.assertEqual(before["available"],after["available"])
        self.assertEqual(after["orderableLe"],[self.stock.key])
        self.assertNotEqual(before,after)

    def test_buy_skips_absent_plan_but_retries_returned_plan_immediately(self):
        policy=Mock(max_servers=2,datacenters=("bhs",))
        quota=Mock()
        quota.read.return_value=[]
        snap={"checkedAt":self.now,"catalogVerifiedAt":self.now,
              "catalogCurrent":[],"catalogGeneration":0,"rows":[asdict(self.stock)]}
        multi.save_state(self.root/"multi-stock.json",snap)
        multi.save_state(self.root/"multi-le-attempt.json",{"keys":[self.stock.key],"at":self.now,"catalogGeneration":0})
        with patch.dict(multi.os.environ,{"OVH_LIVE_CHECKOUT_ENABLED":"true"}), \
             patch.object(multi,"policy_from_config",return_value=policy), \
             patch.object(multi,"PurchaseQuota",return_value=quota), \
             patch.object(multi,"OrderJournal"),patch.object(multi,"record_heartbeat"), \
             patch.object(multi,"reconcile_ks6"), \
             patch.object(multi,"run_live_batch",return_value="WAITING: simulated") as batch:
            multi.buy_once(self.root,self.root/"ks6")
            batch.assert_not_called()
            snap.update(catalogCurrent=[PLAN_CODE],catalogGeneration=1)
            multi.save_state(self.root/"multi-stock.json",snap)
            multi.buy_once(self.root,self.root/"ks6")
            batch.assert_called_once()
            self.assertEqual(batch.call_args.args[1],[self.stock])

    def test_stale_catalog_is_unknown_and_never_treated_as_confirmed_absence(self):
        snapshot={"catalogVerifiedAt":self.now-301,"catalogCurrent":[]}
        self.assertIsNone(multi.commercial_plans(snapshot,self.now))
        self.assertIsNone(multi.commercial_plans({},self.now))
        snapshot["catalogVerifiedAt"]=self.now
        self.assertEqual(multi.commercial_plans(snapshot,self.now),set())

    def test_failed_catalog_refresh_does_not_fake_successful_timestamp(self):
        with patch.object(multi,"fetch_catalog",return_value=self.catalog):
            multi.refresh_catalog(self.root,self.now,self.root/"cooldown.json")
        with patch.object(multi,"fetch_catalog",side_effect=URLError("test")):
            state=multi.refresh_catalog(self.root,self.now+301,self.root/"cooldown.json")
        self.assertEqual(state["verifiedAt"],self.now)
        self.assertIsNone(multi.commercial_plans({"catalogVerifiedAt":state["verifiedAt"],"catalogCurrent":state["current"]},self.now+301))


if __name__=="__main__":
    unittest.main()
