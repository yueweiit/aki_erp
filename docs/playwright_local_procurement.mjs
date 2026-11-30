// Read-only form and dialog previews. No document is saved or submitted.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
const {chromium}=await import(process.env.PLAYWRIGHT_MODULE || 'playwright');
assert(process.env.ERP_SITE_URL && process.env.ERP_USER && process.env.ERP_PASSWORD);
const browser=await chromium.launch({headless:true,...(process.env.CHROMIUM_EXECUTABLE_PATH?{executablePath:process.env.CHROMIUM_EXECUTABLE_PATH}:{}),args:['--no-sandbox']});
const page=await browser.newPage({viewport:{width:1440,height:1000}});
const result={errors:[],checks:[],legacyRequests:[]};
page.on('pageerror',e=>result.errors.push(e.message));
page.on('request',request=>{if(/lemos-case\.com|\/assets\/mes_integration\/|\/api\/method\/mes_integration\./.test(request.url()))result.legacyRequests.push(request.url());});
try{
 await page.goto(`${process.env.ERP_SITE_URL}/login`);
 await page.fill('#login_email',process.env.ERP_USER);await page.fill('#login_password',process.env.ERP_PASSWORD);await page.click('.btn-login');await page.waitForURL('**/desk**');await page.waitForLoadState('networkidle');
 assert.equal(await page.evaluate(()=>Boolean(frappe.boot.versions.mes_integration)),false);result.checks.push('MES absent from boot');
 for(const dt of ['Purchase Order','Material Request','Stock Entry','Delivery Note']){
  await page.evaluate(value=>frappe.new_doc(value),dt);await page.waitForFunction(value=>cur_frm?.doctype===value,dt);await page.waitForLoadState('networkidle');
  assert.equal(await page.locator('.page-container:visible').getByText(/推送至\s*DLM|MES集成/).count(),0);result.checks.push(dt+' form loads without MES actions');
 }
 await page.evaluate(()=>frappe.new_doc('Material Request'));await page.waitForLoadState('networkidle');
 assert.equal(await page.evaluate(()=>cur_frm.fields_dict.custom_item_details?.df.options),'AKI Material Request Item Detail');result.checks.push('neutral detail schema loaded');
 await page.evaluate(()=>{
  const helpers=client_akivision.material_issue;
  const fields=helpers.get_local_issue_dialog_fields(cur_frm,false);
  const dialog=new frappe.ui.Dialog({title:__('Issue Materials'),fields:[{fieldtype:'Table',fieldname:'items',label:__('Items'),fields,data:[],in_place_edit:true}]});
  dialog.show();window.__local_issue_preview=dialog;
 });
 await page.locator('.modal.show').last().waitFor({state:'visible'});
 assert(await page.locator('.modal.show').last().isVisible());result.checks.push('local issue detail dialog renders');
 await page.evaluate(()=>window.__local_issue_preview.hide());
 await page.evaluate(()=>frappe.set_route('List','Material Request'));await page.waitForLoadState('networkidle');
 assert(await page.evaluate(()=>Boolean(frappe.listview_settings['Material Request'])));result.checks.push('material request list extensions load');
 await page.evaluate(()=>frappe.new_doc('User'));await page.waitForLoadState('networkidle');
 await page.waitForFunction(()=>Array.isArray(cur_frm?.doc.__onload?.all_modules));
 assert.equal(await page.evaluate(()=>cur_frm.doc.__onload?.all_modules?.includes('Mes Integration')),false);result.checks.push('MES absent from allowed modules');
 assert.deepEqual(result.errors,[]);assert.deepEqual(result.legacyRequests,[]);result.passed=true;
 console.log(JSON.stringify({passed:true,checks:result.checks.length,errors:result.errors,legacyRequests:result.legacyRequests}));
}finally{
 if(process.env.ERP_LOCAL_PROCUREMENT_RESULT_PATH)await fs.writeFile(process.env.ERP_LOCAL_PROCUREMENT_RESULT_PATH,JSON.stringify(result,null,2));
 await browser.close();
}
