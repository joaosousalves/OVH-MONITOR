"""Regression tests for repeated checkout warning emails and occupied KS-6."""
from dataclasses import asdict
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import live_batch as batch
import multi_monitor as multi
from ksle_monitor import Stock
from ks6_monitor import FQN
from purchase_guard import PurchaseSafetyError


class CheckoutWarningTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_same_warning_persistently_throttled(self):
        with patch.object(multi, "notify", return_value=True) as send:
            self.assertTrue(multi.notify_blocked(self.root,"KS-LE-6","blocked",now=100))
            self.assertFalse(multi.notify_blocked(self.root,"KS-LE-6","blocked",now=400))
            self.assertTrue(multi.notify_blocked(self.root,"KS-LE-6","different reason",now=400))
            self.assertTrue(multi.notify_blocked(self.root,"KS-LE-6","blocked",now=100+21600))
            self.assertEqual(send.call_count,3)

    def test_failed_smtp_retries_after_fifteen_minutes(self):
        with patch.object(multi,"notify",side_effect=[False,True]) as send:
            self.assertFalse(multi.notify_blocked(self.root,"KS-LE-6","blocked",now=100))
            self.assertFalse(multi.notify_blocked(self.root,"KS-LE-6","blocked",now=400))
            self.assertTrue(multi.notify_blocked(self.root,"KS-LE-6","blocked",now=1000))
            self.assertEqual(send.call_count,2)

    def test_occupied_ks6_stock_does_not_invoke_checkout(self):
        directory = self.root/"ks6"
        directory.mkdir(mode=0o700)
        multi.save_state(directory/"purchase.json",{"status":"confirmed"})
        stock = Stock(FQN,FQN.split(".")[2],"bhs","1H-high")
        multi.save_state(self.root/"multi-stock.json",{"checkedAt":time.time(),"rows":[asdict(stock)]})
        policy = Mock(max_servers=2,datacenters=("bhs",))
        quota = Mock()
        quota.read.return_value=[]
        with patch.object(multi,"policy_from_config",return_value=policy), \
             patch.object(multi,"PurchaseQuota",return_value=quota), \
             patch.object(multi,"OrderJournal"), \
             patch.object(multi,"run_live_batch") as le, \
             patch.object(multi.ks6_monitor,"once") as regular, \
             patch.object(multi,"reconcile_ks6") as reconcile, \
             patch.object(multi,"record_heartbeat"):
            self.assertEqual(multi.buy_once(self.root,directory),0)
            regular.assert_not_called()
            le.assert_not_called()
            reconcile.assert_called_once_with(directory)

    def test_expired_retained_cart_and_no_stock_is_waiting(self):
        policy = Mock(max_servers=2)
        quota = Mock()
        quota.read.return_value=[]
        journal=Mock()
        journal.read.return_value=None
        (self.root/"retained-cart.json").touch()
        with patch.object(batch,"enabled",return_value=True), \
             patch.object(batch,"choose_candidate",return_value=None), \
             patch.object(batch,"_active_record",return_value=None), \
             patch.object(batch,"prepare_live_cart") as prepare, \
             patch.object(batch,"_submit_one") as submit:
            result=batch.run_live_batch(policy,[],journal,quota,self.root,Mock())
        self.assertTrue(result.startswith("WAITING:"))
        prepare.assert_not_called()
        submit.assert_not_called()

    def test_safe_failure_reason(self):
        self.assertEqual(batch._failure_reason(PurchaseSafetyError("price exceeds cap")), "price or quotation validation")
        self.assertEqual(batch._failure_reason(PurchaseSafetyError("private secret payload")), "PurchaseSafetyError")


if __name__ == "__main__":
    unittest.main()
