const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
function setup(read, visible, status=0) {
 const calls=[];
 const context=vm.createContext({frappe:{ui:{form:{on(){}}}, model:{can_read:()=>read},
  db:{get_list:async()=>visible?[{name:'P'}]:[]},call:args=>calls.push(args)}});
 vm.runInContext(fs.readFileSync(path.join(__dirname,'../project_progress_reference.js'),'utf8'),context);
 const frm={doctype:'Work Order',doc:{name:'WO',project:'P',docstatus:status},fields_dict:{},toggle_enable(){},toggle_display(){},set_df_property(){}};
 return {context, calls, frm};
}
for (const [label, read, visible, status, expected] of [
 ['without project role',false,false,0,0], ['outside project scope',true,false,0,0],
 ['submitted operational document',true,true,1,0], ['accessible draft project',true,true,0,1],
]) test(label+' only requests permitted project steps',async()=>{
 const {context,calls,frm}=setup(read,visible,status);
 await context.setup_progress_selection(frm);
 assert.equal(calls.length,expected);
});

test('a saved work order opens without a project dashboard request for a production operator', () => {
 const {context, calls, frm}=setup(false,false);
 Object.assign(context, {setTimeout() {}, setup_progress_selection() {}, apply_pending_progress_binding() {}, add_bind_progress_button() {}});
 frm.is_new=()=>false;
 vm.runInContext('project_progress_reference_handler',context).refresh(frm);
 assert.equal(calls.length,0);
});
