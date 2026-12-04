// Render the strategy dashboard against a mock DOM and mocked HTTP responses.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const html = fs.readFileSync(path.join(__dirname, '../quick_scalp_live/dashboard.html'), 'utf8');
assert(html.includes('<button type="button" class="danger" onclick="event.preventDefault();event.stopPropagation();'));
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
  eight_conditions:{valid:true,required_count:10,counts:{CALL:10,PUT:0},checks:{CALL:{INDEX_MA_1M:true},PUT:{INDEX_MA_1M:false}}},
  position:{trade_id:'TEST',side:'CALL',symbol:'<unsafe>',lots:1,quantity:65,remaining_quantity:65,
   entry_price:100,last_price:105,target_price:110,exit_plan:{trailing_mode:'ST_REVERSAL_1M'}}},
 recent:{trades:[{strategy_id:'TEST',symbol:'<script>',status:'CLOSED',profit_loss:650}]}};
const context=vm.createContext({document,console,setTimeout(){},clearTimeout(){},
 fetch:async(url,opts)=>{requests.push({url,opts});return {ok:true,json:async()=>url==='/api/status'?snapshot:{ok:true,message:'Done'}}}});
const run=code=>vm.runInContext(code,context);
run(script.slice(0,script.lastIndexOf('buildCards();')));
run('buildCards()');
const cards=node('nifty-strategies').innerHTML+node('sensex-strategies').innerHTML;
assert.equal((cards.match(/<article /g)||[]).length,7);
assert.equal((cards.match(/name="sl_points"/g)||[]).length,7);
assert.equal((cards.match(/Fixed SL \/ re-entry VWAP gap points/g)||[]).length,2);
assert.equal((cards.match(/name="target_points"/g)||[]).length,7);
assert.equal((cards.match(/name="entry_lots"/g)||[]).length,7);
assert.equal((cards.match(/name="exit_confirmation_timeframe"/g)||[]).length,0);
assert(html.includes('<option value="50">50</option>'));
assert(html.includes("downloadTrades('csv')") && html.includes("downloadTrades('excel')"));
assert(html.includes('Trade stage') && html.includes('Duration'));
assert(html.includes('Retrace now') && html.includes('retrace_points'));
assert(html.includes('function strategyTrailingEditor'));
assert(html.includes('id="overall-live-funds"') && html.includes('function overallLiveFunds(status)'));
assert(html.includes('function compactPartialSummary(p,plan)'));
assert(html.includes('<span>Partial exit</span>'));
assert(html.includes('min-width:min(480px,100%);flex:2 1 480px'));
const fundsFunction = html.match(/function overallLiveFunds\(status\)\{[\s\S]*?\nrender=/);
assert(fundsFunction, 'overall live funds function must be present');
run(fundsFunction[0].replace(/\nrender=$/, ''));
const funds = run(`overallLiveFunds({
 existing_strategy:{mode:'live',manual_paused:false,trade_controls:{entry_lots:2},entry_lot_sizes:{CALL:10,PUT:10},contracts:{CALL:{last_price:100},PUT:{last_price:120}}},
 vwma_strategy:{mode:'live',manual_paused:false,trade_controls:{entry_lots:1},entry_lot_sizes:{CALL:20,PUT:20},contracts:{CALL:{last_price:50},PUT:{last_price:40}}},
 ma_crossover_strategy:{mode:'paper',manual_paused:false,trade_controls:{entry_lots:9},entry_lot_sizes:{CALL:100,PUT:100},contracts:{CALL:{last_price:999},PUT:{last_price:999}}},
 supertrend_strategy:{mode:'live',manual_paused:true,trade_controls:{entry_lots:9},entry_lot_sizes:{CALL:100,PUT:100},contracts:{CALL:{last_price:999},PUT:{last_price:999}}}
})`);
assert.equal(funds.required, 2400);
assert.equal(funds.included, 1);
assert.equal(funds.unavailable, 0);
const occupiedFunds = run(`overallLiveFunds({existing_strategy:{mode:'live',manual_paused:false,
 position:{trade_id:'OPEN'},trade_controls:{entry_lots:2},entry_lot_sizes:{CALL:10,PUT:10},
 contracts:{CALL:{last_price:100},PUT:{last_price:120}}}})`);
assert.equal(occupiedFunds.required, 0);
assert.equal(occupiedFunds.included, 0);
assert(!cards.includes('Replay') && !cards.includes('S4') && !cards.includes('S5'));
node('page-size').value='10';
context.snapshot=snapshot;run('render(snapshot)');
assert(node('paper-positions').innerHTML.includes('REVERSAL'));
assert(node('paper-positions').innerHTML.includes('&lt;unsafe&gt;'));
assert(node('trades').innerHTML.includes('650.00'));
assert(node('trades').innerHTML.includes('&lt;script&gt;'));
assert(node('n3 .signal').innerHTML.includes('CALL 10/10'));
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
 await run("command('n3','start')");
 assert(requests.some(r=>r.url==='/strategies/ma-crossover/start'));
assert(cards.includes('Nifty MA + Supertrend') && cards.includes('Sensex MA + Supertrend'));
assert(!cards.includes('Nifty VWMA') && !cards.includes('Nifty Supertrend</h3>'));
assert(!cards.includes('Sensex VWMA') && !cards.includes('Sensex Supertrend</h3>'));
assert(html.includes('Emergency Halt') && html.includes('Clear bot state'));
assert(html.includes("prompt('First clear every Dhan open position"));
console.log('Dashboard rendering, seven strategy controls, escaping and routing OK');
})().catch(error=>{console.error(error);process.exitCode=1});
