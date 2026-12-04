const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync('quick_scalp_live/dashboard.html', 'utf8');
const source = html.slice(html.indexOf('function positionFormIdentity')).split('</script>')[0];
let currentRow, replacement, focused = 0;
const input = {focus(){focused++}, blur(){}};
const draft = {getAttribute:()=> 'editTarget(event)',dataset:{dirty:'1'}, value:'275.50', contains:x=>x===input,
 closest:()=>({open:true})};
function row(key, forms){return {dataset:{positionKey:key}, closest:()=>({id:'live-positions'}), querySelectorAll:()=>forms}}
currentRow=row('trade-1',[draft]);
const document={activeElement:input, addEventListener(){},
 querySelectorAll:()=>[currentRow], getElementById:()=>({querySelectorAll:()=>[currentRow]})};
const context=vm.createContext({document,render(status){
 const panel={open:false};
 replacement={getAttribute:()=> 'editTarget(event)',closest:()=>panel,replaceWith(form){this.restored=form},panel};
 currentRow=row(status.key,[replacement]);
}});
vm.runInContext(source,context);
vm.runInContext("render({key:'trade-1'})",context);
assert.equal(replacement.restored,draft);
assert.equal(replacement.restored.value,'275.50');
assert.equal(replacement.panel.open,true);
assert.equal(focused,1);
// A submitted form must also survive polling until its API request finishes.
draft.dataset={saving:'1'};
currentRow=row('trade-1',[draft]);
vm.runInContext("render({key:'trade-1'})",context);
assert.equal(replacement.restored,draft);
currentRow=row('trade-1',[draft]);
vm.runInContext("render({key:'new-trade'})",context);
assert.equal(replacement.restored,undefined);
console.log('Position drafts retain values/focus across refresh and do not carry into a new trade.');
