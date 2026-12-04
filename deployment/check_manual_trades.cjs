const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
for (const file of ['quick_scalp_live/dashboard.html', 'dashboard_ui.html']) {
  const html = fs.readFileSync(file, 'utf8');
  const filter = {dataset:{col:'execution_mode'}, value:'manual'};
  const node = () => ({append(){}, addEventListener(){}, dataset:{}});
  const filters = {...node(), previousElementSibling:node()};
  const context = vm.createContext({
    names:{}, tradePage:1, renderTrades(){}, exportTradeRows(){return [[]]},
    positionRow(){return '<tr></tr>'},
    statusData:{recent:{trades:[{execution_mode:'live',entry_time:'2026-10-21T09:00:00+05:30'}]},
      manual_positions:{trades:[{execution_mode:'manual',entry_time:'2026-10-21T09:20:00+05:30',
        quantity:65,entry_order_ids:['BUY-1'],exit_order_id:'SELL-1'}]}},
    document:{createElement:node, querySelector:()=>filters,
      querySelectorAll:()=>[filter], getElementById:()=>null},
    tradeStage(){return 'Manual exit'}, tradeDuration(){return '1m'}, tradePoints(){return 2}
  });
  vm.runInContext(html.match(/function sortedTrades\(applyFilters=true\)[^\r\n]+/)[0], context);
  assert.equal(vm.runInContext('sortedTrades(true).length',context),1);
  assert.equal(vm.runInContext('sortedTrades(false).length',context),2);
  const extra=html.slice(html.indexOf("names.MANUAL='Manual';")).split('</script>')[0];
  vm.runInContext(extra,context);
  assert.equal(vm.runInContext("tradeExtraValue(statusData.manual_positions.trades[0],'entry_order_ids')",context),'BUY-1');
  assert(!html.includes('id="manual-exits"'));
  assert(html.includes('<option>manual</option>'));
  assert(html.includes('>Dhan P&amp;L<strong'));
}
console.log('Manual trade filtering, broker order details and summary labels OK');
