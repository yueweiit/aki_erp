# Run only in an explicitly selected disposable QA site; all business writes roll back.
import frappe,json,hashlib,os
from unittest.mock import patch
from pathlib import Path
from frappe.utils import nowdate,add_days
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from client_akivision.utils import material_request_workflow as workflow
site=os.environ.get('ERP_QA_SITE')
assert site and 'qa' in site and os.environ.get('ERP_QA_WRITE_TEST')=='1', 'Explicit isolated QA site is required'
frappe.init(site,sites_path='.')
frappe.connect();frappe.set_user('Administrator')
checks=[]
try:
 assert 'mes_integration' not in frappe.get_installed_apps()
 company=frappe.get_all('Company',filters={'name':'测试'},pluck='name')[0]
 warehouse=frappe.get_all('Warehouse',filters={'company':company,'is_group':0,'disabled':0},pluck='name')[0]
 items=frappe.get_all('Item',filters={'is_stock_item':1,'disabled':0,'has_batch_no':0,'has_serial_no':0},fields=['name','stock_uom'],limit=1)
 assert items
 item=items[0]
 with patch('requests.sessions.Session.request',side_effect=AssertionError('Unexpected external request')) as external_requests:
  receipt=make_stock_entry(item_code=item.name,qty=20,to_warehouse=warehouse,company=company,purpose='Material Receipt',basic_rate=10)
  mr=frappe.get_doc({'doctype':'Material Request','company':company,'material_request_type':'Material Issue','schedule_date':nowdate(),'items':[{'item_code':item.name,'qty':5,'warehouse':warehouse,'schedule_date':nowdate(),'uom':item.stock_uom}]})
  mr.insert();mr.submit()
  row=mr.items[0]
  issue={'material_request_item':row.name,'item_code':row.item_code,'qty':3,'s_warehouse':warehouse,'uom':row.uom}
  result=workflow.issue_from_dialog(mr.name,[issue])
  se=frappe.get_doc('Stock Entry',result['stock_entry'])
  assert se.docstatus==1 and se.purpose=='Material Issue'
  mr.reload();assert mr.items[0].custom_transferred_qty==3 and mr.items[0].ordered_qty==3
  checks.append('local issue submits and updates issued quantity')
  frappe.db.savepoint('overissue')
  try:workflow.issue_from_dialog(mr.name,[issue])
  except frappe.ValidationError:frappe.db.rollback(save_point='overissue')
  else:raise AssertionError('overissue accepted')
  checks.append('overissue is rejected')
  se.cancel();mr.reload();assert mr.items[0].custom_transferred_qty==0
  checks.append('cancel restores request quantities')
  issue['qty']=5
  result=workflow.issue_from_dialog(mr.name,[issue]);mr.reload()
  assert mr.items[0].custom_transferred_qty==5 and mr.per_ordered==100
  checks.append('complete issue updates request progress')
  mr.append('custom_item_details',{'material_request_item_idx':1,'item_code':item.name,'issue_qty':5,'uom':item.stock_uom})
  mr.run_method('validate')
  checks.append('neutral material detail validation works')
  injected=frappe.get_doc({'doctype':'Material Request','company':company,'material_request_type':'Injection Molding Issuance','schedule_date':nowdate(),'items':[{'item_code':item.name,'qty':2,'warehouse':warehouse,'schedule_date':nowdate(),'uom':item.stock_uom}]})
  injected.insert();injected.submit();injection_row=injected.items[0]
  injection_result=workflow.issue_from_dialog(injected.name,[{'material_request_item':injection_row.name,'qty':2,'s_warehouse':warehouse,'uom':injection_row.uom}])
  assert frappe.db.get_value('Stock Entry',injection_result['stock_entry'],'purpose')=='Material Issue'
  checks.append('local injection molding issue preserves native stock purpose')
  requests=[]
  for qty in [2,4]:
   purchase=frappe.get_doc({'doctype':'Material Request','company':company,'material_request_type':'Purchase','schedule_date':nowdate(),'items':[{'item_code':item.name,'qty':qty,'warehouse':warehouse,'schedule_date':nowdate(),'uom':item.stock_uom}]})
   purchase.insert();purchase.submit();requests.append(purchase)
  supplier=frappe.get_all('Supplier',pluck='name',limit=1)[0]
  merged=workflow.make_merged_purchase_order([r.name for r in requests],supplier)
  assert len(merged.items)==2 and sum(r.qty for r in merged.items)==6 and merged.supplier==supplier
  checks.append('multiple purchase requests map to one native purchase order')
  batch_requests=[]
  for _index in range(2):
   request=frappe.get_doc({'doctype':'Material Request','company':company,'material_request_type':'Material Issue','schedule_date':nowdate(),'items':[{'item_code':item.name,'qty':1,'warehouse':warehouse,'schedule_date':nowdate(),'uom':item.stock_uom}]})
   request.insert();request.submit();batch_requests.append(request.name)
  batch=workflow.batch_issue_material_requests(batch_requests)
  assert batch['status']=='success' and len(batch['results'])==2
  checks.append('batch local issues use native submission without external push')
  duplicate=workflow.batch_issue_material_requests(batch_requests)
  assert duplicate['status']=='partial' and all(row['status']=='failed' for row in duplicate['results'])
  checks.append('completed batch requests cannot be issued twice')
  frappe.set_user('Guest')
  try:workflow.issue_from_dialog(mr.name,[issue])
  except frappe.PermissionError:checks.append('unauthorized issue denied')
  else:raise AssertionError('guest issue accepted')
  from client_akivision.utils.purchase_order_pricing import preview_aggregate_item_pricing
  try:preview_aggregate_item_pricing({'doctype':'Purchase Order','company':company})
  except frappe.PermissionError:checks.append('unauthorized pricing preview denied')
  else:raise AssertionError('guest pricing accepted')
  frappe.set_user('Administrator')
  from erpnext.stock.doctype.material_request.material_request import make_stock_entry as map_stock_entry
  target_warehouses=frappe.get_all('Warehouse',filters={'company':company,'is_group':0,'disabled':0,'name':['!=',warehouse]},pluck='name',limit=1)
  assert target_warehouses, 'The QA company needs two leaf warehouses for the native transfer regression'
  transfer_request=frappe.get_doc({'doctype':'Material Request','company':company,'material_request_type':'Material Transfer','schedule_date':nowdate(),'set_from_warehouse':warehouse,'set_warehouse':target_warehouses[0],'items':[{'item_code':item.name,'qty':2,'warehouse':target_warehouses[0],'from_warehouse':warehouse,'schedule_date':nowdate(),'uom':item.stock_uom}]})
  transfer_request.insert();transfer_request.submit()
  transfer=map_stock_entry(transfer_request.name)
  transfer.insert();transfer.submit();transfer_request.reload()
  assert transfer_request.status=='Transferred' and transfer_request.per_ordered==100
  assert transfer_request.items[0].ordered_qty==2 and transfer_request.items[0].custom_transferred_qty==0
  checks.append('native material transfer keeps its status and native quantities')
  transfer.cancel();transfer_request.reload()
  assert transfer_request.status=='Pending' and transfer_request.items[0].ordered_qty==0
  checks.append('native transfer cancellation restores native progress')
  currency=frappe.get_cached_value('Company',company,'default_currency')
  pricing_rule=frappe.get_doc({'doctype':'Pricing Rule','title':'AKI local procurement rollback QA','apply_on':'Item Code','items':[{'item_code':item.name,'uom':item.stock_uom}],'buying':1,'company':company,'currency':currency,'price_or_product_discount':'Price','rate_or_discount':'Discount Percentage','discount_percentage':10,'min_qty':10,'valid_from':nowdate()})
  pricing_rule.insert()
  tax_account=frappe.get_all('Account',filters={'company':company,'is_group':0,'account_type':'Tax'},pluck='name',limit=1)[0]
  order=frappe.get_doc({'doctype':'Purchase Order','company':company,'supplier':supplier,'transaction_date':nowdate(),'schedule_date':nowdate(),'currency':currency,'conversion_rate':1,'price_list_currency':currency,'plc_conversion_rate':1,'items':[{'item_code':item.name,'qty':5,'uom':item.stock_uom,'stock_uom':item.stock_uom,'conversion_factor':1,'schedule_date':nowdate(),'warehouse':warehouse,'rate':100,'price_list_rate':100} for _index in range(2)],'taxes':[{'charge_type':'On Net Total','account_head':tax_account,'description':'QA tax','category':'Total','add_deduct_tax':'Add','rate':10}]})
  def assert_order_amounts():
   order.reload()
   assert all(row.rate==90 and row.amount==450 for row in order.items)
   assert order.total==900 and order.net_total==900 and order.grand_total==990 and order.base_grand_total==990
   assert sum(row.payment_amount for row in order.payment_schedule)==990
   assert sum(row.base_payment_amount for row in order.payment_schedule)==990
  order.insert();assert_order_amounts()
  checks.append('API-style purchase order save applies one discount and recalculates tax and payment schedule')
  order.save();assert_order_amounts()
  checks.append('repeated purchase order saves keep aggregate discount and totals stable')
  order.submit();assert_order_amounts()
  checks.append('purchase order submission preserves discounted totals and payment schedule')
  customer=frappe.get_all('Customer',pluck='name',limit=1)[0]
  delivery=frappe.get_doc({'doctype':'Delivery Note','company':company,'customer':customer,'posting_date':nowdate(),'items':[{'item_code':item.name,'qty':1,'warehouse':warehouse,'rate':10}]})
  delivery.insert()
  checks.append('native delivery note saves without CRM or MES')
 external_requests.assert_not_called()
 result={'passed':True,'checks':checks,'network_calls':0,'scope':'rollback-only QA business validation'}
 print(json.dumps(result,ensure_ascii=False))
 if os.environ.get('ERP_QA_RESULT_PATH'):
  Path(os.environ['ERP_QA_RESULT_PATH']).write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
finally:
 frappe.db.rollback();frappe.destroy()
