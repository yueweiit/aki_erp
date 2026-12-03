import assert from 'node:assert/strict';
const {chromium} = await import(process.env.PLAYWRIGHT_MODULE || '/tmp/mx-preview-qa/node_modules/playwright/index.mjs');
const url = process.env.AKI_QA_URL;
assert.ok(url && process.env.AKI_QA_SID, 'An explicit QA URL and short-lived session are required');
const browser = await chromium.launch({headless:true, executablePath:process.env.CHROMIUM_EXECUTABLE_PATH || '/home/erpnext/.cache/ms-playwright/chromium-1243/chrome-linux64/chrome',args:['--no-sandbox'],env:{...process.env,LD_LIBRARY_PATH:process.env.LD_LIBRARY_PATH || '/tmp/mx-browser-libs/extracted/usr/lib/x86_64-linux-gnu',FONTCONFIG_FILE:process.env.FONTCONFIG_FILE || '/tmp/cn-books-qa-fonts.conf'}});
const errors=[], checks=[];
const check=(label,ok)=>{assert.ok(ok,label);checks.push(label);console.log('PASS '+label);};
let page;
try {
 const context=await browser.newContext({viewport:{width:1440,height:1000}});
 await context.addCookies([{name:'sid',value:process.env.AKI_QA_SID,url,httpOnly:true,sameSite:'Lax'}]);
 page=await context.newPage(); page.on('pageerror',e=>{errors.push(e.message);console.log('Script error: '+e.message);});
 const response=await page.goto(url+'/desk/project/PROJ-0001',{waitUntil:'domcontentloaded'});check('Desk HTTP',response.status()===200);
 await page.waitForFunction(()=>window.frappe?.boot?.user);
 assert.equal(await page.evaluate(()=>frappe.boot.sitename), 'aki-access-qa.localhost', 'Refuse mutations outside the isolated QA site');
 const settle=()=>page.evaluate(()=>new Promise(resolve=>frappe.after_ajax(resolve)));
 const route=async(dt,name)=>{console.log('Open '+dt);await page.goto(url+'/desk/'+dt.toLowerCase().replaceAll(' ','-')+'/'+encodeURIComponent(name),{waitUntil:'domcontentloaded'});await page.waitForFunction(([dt,name])=>window.cur_frm?.doc?.doctype===dt&&cur_frm.doc.name===name,[dt,name]);await settle();};
 const click=async(label)=>{await page.waitForFunction(label=>!!cur_frm.custom_buttons[__(label)],label);await page.evaluate(label=>cur_frm.custom_buttons[__(label)].trigger('click'),label);await settle();await page.waitForFunction(()=>window.cur_dialog?.display);};
 const primary=async()=>{await page.locator('.modal:visible .modal-footer .btn-primary').last().click();await settle();};
 await route('Project','PROJ-0001');
 check('Project purchase and sales entrypoints',await page.evaluate(()=>!!cur_frm.custom_buttons[__('Purchase Commitments')]&&!!cur_frm.custom_buttons[__('Sales Orders')]));
 if (!(await page.evaluate(()=>cur_frm.doc.custom_purchase_links?.length))) {
  await click('Associate Historical Purchases');
  const input=page.locator('.modal:visible [data-fieldname="purchase_order"] input');await input.fill('PUR-ORD-2026-00001');await input.press('Tab');
  await page.waitForFunction(()=>window.cur_dialog?.fields_dict.items?.df.data?.length===1);
  await primary();await page.waitForFunction(()=>cur_frm.doc.custom_purchase_links?.length===1);
 }
 check('Historical association saved through dialog',await page.evaluate(()=>cur_frm.doc.custom_purchase_links.length===1));
 await click('Purchase Commitments');
 check('Purchase amount visible with source',await page.locator('.modal:visible').last().innerText().then(t=>t.includes('200')&&t.includes('PUR-ORD-2026-00001')));
 await page.evaluate(()=>cur_dialog.hide());
 if (!(await page.evaluate(()=>cur_frm.doc.custom_project_progress_items?.length))) {
  await click('应用进度模板');
  await page.evaluate(()=>cur_dialog.set_value('template','项目全流程（8阶段38事项）'));
  await page.waitForFunction(()=>window.cur_dialog?.fields_dict.tasks?.df.data?.length===38);
  await page.evaluate(()=>{for(const r of cur_dialog.fields_dict.tasks.df.data)r.selected=['LIFE-02-01','LIFE-02-02'].includes(r.milestone_code)?1:0;cur_dialog.fields_dict.tasks.grid.refresh();});
  await primary();await page.waitForFunction(()=>cur_frm.doc.custom_project_progress_items?.length===2);
 }
 check('Selected tasks saved with normalized weights',await page.evaluate(()=>cur_frm.doc.custom_project_progress_items.length===2&&Math.abs(cur_frm.doc.custom_project_progress_items.reduce((n,r)=>n+r.weight,0)-100)<0.00001));
 await click('Configure Task Predecessors');
 await page.evaluate(async()=>{const rows=cur_frm.doc.custom_project_progress_items;await cur_dialog.set_value('node',rows[1].name);await cur_dialog.set_value('predecessors',[rows[0].milestone_code]);});
 await primary();
 check('Predecessor selection saved',await page.evaluate(()=>cur_frm.doc.custom_project_progress_items[1].predecessor_codes==='LIFE-02-01'));
 await route('Sales Order','SAL-ORD-2026-00001');await click('Fulfilment Progress');
 check('Delivery and physical dispatch separated',await page.locator('.modal:visible').last().innerText().then(t=>t.includes('6')&&(t.includes('Dispatched')||t.includes('发运'))));
 await page.evaluate(()=>cur_dialog.hide());
 await route('Quality Inspection','MAT-QA-2026-00001');await click('Release Inspected Stock');
 await page.evaluate(async()=>{await cur_dialog.set_value('accepted_qty',1);await cur_dialog.set_value('accepted_warehouse','Rollout Available - ARQ');});
 await primary();await page.waitForFunction(()=>cur_frm?.doc?.doctype==='Stock Entry'&&cur_frm.doc.__islocal);await settle();
 check('Quality release opens native transfer with provenance',await page.evaluate(()=>cur_frm.doc.purpose==='Material Transfer'&&cur_frm.doc.items[0].custom_aki_source_row&&cur_frm.doc.items[0].custom_aki_release_kind==='Accepted'));
 await page.evaluate(()=>{cur_frm.doc.__unsaved=0;});
 await route('Delivery Note','MAT-DN-2026-00001');
 if (await page.evaluate(()=>cur_frm.doc.custom_aki_dispatch_status!=='Dispatched')) {
  await click('Confirm Physical Dispatch');await primary();
 }
 await page.waitForFunction(()=>cur_frm.doc.custom_aki_dispatch_status==='Dispatched');
 check('Warehouse dispatch confirmation persisted',await page.evaluate(()=>cur_frm.doc.custom_aki_dispatch_status==='Dispatched'));
 await page.evaluate(()=>frappe.new_doc('Supplier'));await settle();
 await page.waitForFunction(()=>window.cur_dialog?.fields_dict.custom_supplier_code);
 check('Quick entry shows automatic read-only code',await page.evaluate(()=>cur_dialog.fields_dict.custom_supplier_code.df.read_only===1&&!cur_dialog.fields_dict.custom_supplier_code.df.reqd));
 const supplierName='Rollout Browser Supplier '+Date.now();
 await page.locator('.modal:visible [data-fieldname="supplier_name"] input').fill(supplierName);
 await page.evaluate(()=>{if(cur_dialog.fields_dict.supplier_group)return cur_dialog.set_value('supplier_group','Rollout Suppliers');});
 await primary();
 const created=await page.evaluate(async name=>(await frappe.db.get_list('Supplier',{filters:{supplier_name:name},fields:['name','custom_supplier_code']}))[0],supplierName);
 check('Keyboard-entered supplier saved with automatic AKS code',created&&/^AKS\d{3,}$/.test(created.name)&&created.name===created.custom_supplier_code);
 check('No browser script exceptions',errors.length===0);
 console.log(JSON.stringify({passed:checks.length,errors}));
} catch(error) {
 console.log('Browser failure: '+error.message);
 if(page){try {await page.screenshot({path:'/tmp/aki-rollout-browser-error.png',fullPage:true,timeout:5000});console.log((await page.locator('body').innerText({timeout:3000})).slice(-1800));}catch(capture){console.log('Capture unavailable: '+capture.message);}}
 throw error;
} finally {await browser.close();}
