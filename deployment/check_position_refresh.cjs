// Regression: ticks must not detach editing controls or retain closed trades.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync('quick_scalp_live/dashboard.html', 'utf8');
const start = html.indexOf('function positionRowIsEditing');
const source = html.slice(start, html.indexOf('render=function(status)', start));
const document = {activeElement:null};
const context = vm.createContext({document,positionFormIdentity:()=> 'test'});
vm.runInContext(source, context);
function row(key, price, mode) {
 const stat={innerHTML:String(price),className:'position-stat'}, field={disabled:false};
 const form={dataset:{},value:'123.',contains:()=>false,querySelectorAll:()=>[]};
 if(mode==='dirty'||mode==='saving')form.dataset[mode]='1';
 const result={dataset:{positionKey:key},stat,field,form,
  matches:()=>mode==='hover',contains:element=>element===form,querySelector:()=>null,
  querySelectorAll:selector=>selector==='form'?[form]:selector==='.position-stat'?[stat]:selector==='fieldset'?[field]:[],
  remove(){const i=this.parent.children.indexOf(this);this.parent.children.splice(i,1);this.parent=null},
  get nextElementSibling(){return this.parent.children[this.parent.children.indexOf(this)+1]||null}};
 return result;
}
function body(rows){const result={children:rows,get firstElementChild(){return this.children[0]||null},
 insertBefore(node,cursor){if(node.parent)node.remove();const i=cursor?this.children.indexOf(cursor):this.children.length;this.children.splice(i,0,node);node.parent=this}};
 rows.forEach(r=>r.parent=result);return result;
}
for(const mode of ['focus','dirty','saving','hover']){
 const editing=row('trade-1',100,mode),other=row('trade-2',200),live=body([editing,other]);
 document.activeElement=mode==='focus'?editing.form:null;
 for(let tick=0;tick<20;tick++){
  const fresh=row('trade-1',101+tick),next=row('trade-2',201+tick);
  fresh.field.disabled=tick===19;
  context.reconcilePositionRows(live,body([fresh,next]));
  assert.equal(live.children[0],editing,mode+' preserves original DOM');
  assert.equal(editing.form.value,'123.');
  assert.equal(editing.stat.innerHTML,String(101+tick));
  assert.equal(live.children[1],next,'other positions continue refreshing');
 }
 assert.equal(editing.field.disabled,true,'reconciliation blocking still applies');
 const replacement=row('new-trade',300);
 context.reconcilePositionRows(live,body([replacement]));
 assert.deepEqual(live.children,[replacement],'closed trade and its draft are removed');
}
document.activeElement=null;
const saved=row('saved',100),live=body([saved]),fresh=row('saved',110);
context.reconcilePositionRows(live,body([fresh]));
assert.equal(live.children[0],fresh,'idle controls receive server values');
console.log('Position refresh: focus, drafts, pending saves, hover, quotes, blocking and closed trades OK');
