const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const origin = 'http://qa.localhost';
let writes = 0, observe;
const image = {_src: origin + '/old.svg', get src(){return this._src;}, set src(value){writes++;this._src=new URL(value, origin).href;}};
const context = {URL, location:{href:origin}, frappe:{utils:{akivision_desktop_icons:{'/old.svg':'/new.svg', '/new.svg':'/new.svg'}}}, document:{documentElement:{}, querySelectorAll:selector=>selector==='img[src]'?[image]:[]}, MutationObserver:class{constructor(callback){observe=callback;}observe(){}}};
vm.runInNewContext(fs.readFileSync(require('node:path').join(__dirname,'../client_akivision/public/js/desktop_icon_logo.js'),'utf8'),context);
assert.equal(writes,1);observe();observe();assert.equal(writes,1);
console.log('PASS icon replacement does not repeat attribute writes for identity mappings');

// The stock sidebar contains Item Attribute with the native list icon.
let renders = 0, decorated;
const node = {getAttribute:()=> 'list', closest:()=>({getAttribute:()=> 'Item Attribute'}), setAttribute:()=>{}, set innerHTML(value){renders++;}};
const sidebar = {window:{frappe:{utils:{icon:()=>'<svg></svg>'}}, setTimeout:()=>{},setInterval:()=>1,clearInterval:()=>{}},document:{documentElement:{},querySelectorAll:()=>[node]}, MutationObserver:class{constructor(fn){decorated=fn;}observe(){}}};
sidebar.frappe=sidebar.window.frappe;
const source=fs.readFileSync(require('node:path').join(__dirname,'../client_akivision/public/js/sidebar_icons.js'),'utf8').split('// Keep the saved Workspace Sidebar')[0];
vm.runInNewContext(source,sidebar);decorated();decorated();assert.equal(renders,0);
console.log('PASS native list sidebar icon does not recursively rewrite its children');
