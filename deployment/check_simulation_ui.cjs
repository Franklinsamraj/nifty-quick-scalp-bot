// Deterministic UI test: timeline isolation, event pausing and independent cards.
const fs=require('node:fs'), vm=require('node:vm'), assert=require('node:assert/strict');
const nodes=new Map();
function node(id){if(!nodes.has(id))nodes.set(id,{id,value:id==='market'?'NIFTY':'',checked:true,disabled:false,innerHTML:'',textContent:'',classList:{toggle(){}},addEventListener(){},replaceChildren(){this.innerHTML=''}});return nodes.get(id)}
const context=vm.createContext({document:{getElementById:node,querySelectorAll:()=>[]},Intl,Date,console,setTimeout,clearTimeout,URL,Blob});
const html=fs.readFileSync('quick_scalp_live/simulation.html','utf8');
const script=html.match(/<script>([\s\S]*?)<\/script>/)[1];
vm.runInContext(script,context);
vm.runInContext(`
result={date:'2026-10-26',results:[{name:'Test',config:{strategy:'N4'},events:[
{time:'2026-10-26T09:18:00+05:30',type:'ENTRY',side:'CALL',strike:22500,price:100,lots:2,pnl:0,reason:'Entry'},
{time:'2026-10-26T09:19:00+05:30',type:'PARTIAL',side:'CALL',strike:22500,price:110,lots:1,pnl:650,reason:'Partial'}],
frames:[{time:'2026-10-26T09:18:00+05:30',event_count:1,pnl:0},{time:'2026-10-26T09:19:00+05:30',event_count:2,pnl:650}]}]};
cursor=-1;renderPlayback();
`,context);
assert(!node('outputs').innerHTML.includes('Partial</td>'));
assert.equal(vm.runInContext('advance()',context),false,'Must pause immediately after entry');
assert.equal(vm.runInContext('cursor',context),0);
assert(!node('outputs').innerHTML.includes('Partial</td>'),'Future exit must not appear');
assert.equal(vm.runInContext('advance()',context),false,'Must pause after partial');
assert(node('outputs').innerHTML.includes('Partial</td>'));
vm.runInContext('invalidate()',context);
assert.equal(node('play').disabled,true);
assert.equal(node('outputs').innerHTML,'');
assert(!script.includes('/api/control'));
console.log('Simulation timeline, event pauses and result invalidation passed');
