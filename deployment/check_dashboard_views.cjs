// Render the strategy dashboard against a mock DOM and mocked HTTP responses.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const html = fs.readFileSync(path.join(__dirname, '../quick_scalp_live/dashboard.html'), 'utf8');
const script = html.split('</main><script>')[1].split('</script>')[0];
const nodes = new Map();
function node(id) {
 if (!nodes.has(id)) {
  const el = {id,innerHTML:'',textContent:'',value:'',hidden:false,disabled:false,
   style:{},dataset:{},classList:{toggle(){},add(){},remove(){},contains(){return false}},contains(){return false},
   querySelector(selector){return node(id+' '+selector)},
   querySelectorAll(){return []},
   elements:new Proxy({}, {get:(_, key)=>node(id+' field '+String(key))})};
  nodes.set(id,el);
 }
 return nodes.get(id);
}
const document = {getElementById:node,querySelector:s=>node(s.replace(/^#/,'')),querySelectorAll:()=>[],activeElement:null};
const requests=[];
const snapshot={timestamp:'2026-09-24T10:30:00+05:30',feed_safe_for_entries:true,
 pnl_by_mode:{live:{total_pnl:100},paper:{total_pnl:200}},global_risk:{},
 ma_crossover_strategy:{mode:'paper',phase:'POSITION_OPEN',supertrend_reversal:{active:true,fresh:true},
  eight_conditions:{valid:true,counts:{CALL:8,PUT:0},checks:{CALL:{INDEX_1M:true},PUT:{INDEX_1M:false}}},
  position:{trade_id:'TEST',side:'CALL',symbol:'<unsafe>',lots:1,quantity:65,remaining_quantity:65,
   entry_price:100,last_price:105,target_price:110,exit_plan:{trailing_mode:'ST_REVERSAL_1M'}}},
 recent:{trades:[{strategy_id:'TEST',symbol:'<script>',status:'CLOSED',profit_loss:650}]}};
const context=vm.createContext({document,console,setTimeout(){},clearTimeout(){},
 fetch:async(url,opts)=>{requests.push({url,opts});return {ok:true,json:async()=>url==='/api/status'?snapshot:{ok:true,message:'Done'}}}});
const run=code=>vm.runInContext(code,context);
run(script.slice(0,script.lastIndexOf('buildCards();')));
run('buildCards()');
const cards=node('nifty-strategies').innerHTML+node('sensex-strategies').innerHTML;
assert.equal((cards.match(/<article /g)||[]).length,6);
assert.equal((cards.match(/name="sl_points"/g)||[]).length,4);
assert.equal((cards.match(/name="target_points"/g)||[]).length,6);
assert.equal((cards.match(/name="entry_lots"/g)||[]).length,6);
assert(!cards.includes('Replay') && !cards.includes('S4') && !cards.includes('S5'));
node('page-size').value='10';
context.snapshot=snapshot;run('render(snapshot)');
assert(node('paper-positions').innerHTML.includes('REVERSAL'));
assert(node('paper-positions').innerHTML.includes('&lt;unsafe&gt;'));
assert(node('trades').innerHTML.includes('650.00'));
assert(node('trades').innerHTML.includes('&lt;script&gt;'));
assert(node('n3 .signal').innerHTML.includes('CALL 8/8'));
assert(cards.includes('Nifty Quick Scalp') && cards.includes('Sensex MA'));
assert(cards.includes('mode-btn paper') && cards.includes('mode-btn live'));
node('n1 .settings').dataset.dirty='1';
node('n1 .settings field entry_lots').value='4';
run('render(snapshot)');
assert.equal(node('n1 .settings field entry_lots').value,'4');
(async()=>{
 await run("command('s3','trail',{mode:'SMA14_3M',lots:1})");
 assert.equal(requests[0].url,'/strategies/sensex/s3/trail');
 assert.equal(JSON.parse(requests[0].opts.body).mode,'SMA14_3M');
 assert.equal(requests[0].opts.headers['X-Requested-With'],'quick-scalp-dashboard');
 console.log('Dashboard rendering, six strategy controls, escaping and Sensex routing OK');
})().catch(error=>{console.error(error);process.exitCode=1});
