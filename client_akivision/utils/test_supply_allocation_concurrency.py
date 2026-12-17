"""Use separate MariaDB sessions to exercise contention under the Bench isolation level."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import frappe
from frappe.utils import today

from client_akivision.utils import supply_stock


class TestSupplyAllocationConcurrency(unittest.TestCase):
	def test_comparison_retry_returns_the_completed_purchase_draft(self):
		from client_akivision.utils.purchase_comparison import create_po_drafts

		site, sites_path = frappe.local.site, frappe.local.sites_path
		comparison = "SUPPLY-QA-COMP-" + frappe.generate_hash(length=12)
		purchase_order = comparison + "-PO"
		read_snapshot, winner_committed = Event(), Event()

		def connect():
			frappe.init(site=site, sites_path=sites_path, force=True)
			frappe.connect()
			frappe.set_user("Administrator")

		def fixture(action):
			connect()
			try:
				if action == "create":
					frappe.get_doc(dict(
						doctype="Purchase Comparison", name=comparison,
						company=frappe.db.get_value("Company", {}, "name"), status="Compared",
					)).db_insert()
				elif action == "confirm":
					frappe.db.set_value(
						"Purchase Comparison", comparison, {"status": "PO Created", "purchase_orders": purchase_order}
					)
				else:
					frappe.db.delete("Purchase Comparison", {"name": comparison})
				frappe.db.commit()
			finally:
				frappe.destroy()

		def retry():
			connect()
			try:
				self.assertEqual(frappe.get_doc("Purchase Comparison", comparison).status, "Compared")
				read_snapshot.set()
				self.assertTrue(winner_committed.wait(15))
				return create_po_drafts(comparison)
			finally:
				frappe.db.rollback()
				frappe.destroy()

		with ThreadPoolExecutor(max_workers=2) as pool:
			try:
				pool.submit(fixture, "create").result(timeout=15)
				result = pool.submit(retry)
				self.assertTrue(read_snapshot.wait(15))
				pool.submit(fixture, "confirm").result(timeout=15)
				winner_committed.set()
				self.assertEqual(result.result(timeout=15), [purchase_order])
			finally:
				winner_committed.set()
				pool.submit(fixture, "delete").result(timeout=15)

	def test_incoming_batch_can_only_be_claimed_once(self):
		site, sites_path = frappe.local.site, frappe.local.sites_path
		key = "SUPPLY-QA-" + frappe.generate_hash(length=12)
		names = (key + "-A", key + "-B")
		ready = Barrier(2, timeout=15)

		def connect():
			frappe.init(site=site, sites_path=sites_path, force=True)
			frappe.connect()
			frappe.set_user("Administrator")

		def fixture(remove=False):
			# This connection commits only uniquely named test rows. Never commit the suite's transaction.
			connect()
			try:
				if remove:
					frappe.db.delete("AKI Supply Allocation", {"parent": ["in", names]})
					frappe.db.delete("AKI Supply Demand", {"name": ["in", names]})
					frappe.db.delete("Purchase Order Item", {"name": key})
					frappe.db.delete("Purchase Order", {"name": key})
				else:
					company = frappe.get_all("Company", pluck="name", limit=1)[0]
					frappe.get_doc(
						dict(
							doctype="Purchase Order",
							name=key,
							company=company,
							docstatus=1,
							status="To Receive and Bill",
						)
					).db_insert()
					frappe.get_doc(
						dict(
							doctype="Purchase Order Item",
							name=key,
							parent=key,
							parenttype="Purchase Order",
							parentfield="items",
							item_code=key,
							warehouse=key,
							qty=3,
							stock_qty=3,
							conversion_factor=1,
							schedule_date=today(),
							docstatus=1,
						)
					).db_insert()
					for name in names:
						frappe.get_doc(
							dict(
								doctype="AKI Supply Demand",
								name=name,
								company=company,
								item_code=key,
								warehouse=key,
								sales_order=name,
								sales_order_item=name,
								need_date=today(),
								status="Open",
							)
						).db_insert()
				frappe.db.commit()
			finally:
				frappe.destroy()

		def claim(name):
			connect()
			try:
				# Both repeatable-read snapshots must predate either claimant's write.
				frappe.get_doc("AKI Supply Demand", name)
				ready.wait()
				# RQ restarts the entire planning transaction on MariaDB write conflicts.
				# A retry must reacquire the company lock and read the winner's claim.
				for attempt in range(2):
					try:
						d = frappe.get_doc("AKI Supply Demand", name)
						supply_stock.lock_company(d.company)
						refs = supply_stock.purchase_coverage(d, 3)
						for ref in refs:
							d.append("supplies", ref).db_insert()
						frappe.db.commit()
						return sum(r.qty for r in refs)
					except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
						frappe.db.rollback()
						if attempt:
							raise
			finally:
				frappe.destroy()

		with ThreadPoolExecutor(max_workers=2) as pool:
			try:
				pool.submit(fixture).result(timeout=30)
				results = list(pool.map(claim, names, timeout=45))
				self.assertEqual(sorted(results), [0, 3])
			finally:
				pool.submit(fixture, True).result(timeout=30)
