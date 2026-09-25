// Generate an offline UI preview with synthetic prices and no trading endpoints.
const fs = require('node:fs');
const path = require('node:path');
const root = path.join(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'quick_scalp_live/dashboard.html'), 'utf8');
const mock = `<script>
let previewTick=0;
const position={trade_id:'PREVIEW',security_id:'123',side:'CALL',symbol:'NIFTY CALL 25000',strike:25000,
 lots:2,quantity:130,remaining_quantity:130,entry_price:120,last_price:124,hard_stop_price:110,
 target_price:130,opened_at:'2026-09-15T10:05:00+05:30'};
window.fetch=async(url,opts={})=>{
 if(opts.method&&opts.method!=='GET')return {ok:false,json:async()=>({detail:'Preview only: trading controls are disabled'})};
 const price=124+Math.sin(previewTick++/3)*2;
 const s={timestamp:new Date().toISOString(),feed_safe_for_entries:true,market_feed_connected:true,nifty_spot:25010+Math.sin(previewTick/4)*8,
 existing_strategy:{mode:'paper',state:'MONITORING',realized_pnl:650},
 vwma_strategy:{mode:'paper',state:'MONITORING',realized_pnl:-320,conditions:{}},
 ma_crossover_strategy:{mode:'paper',state:'POSITION_OPEN',realized_pnl:1300,
 position:{...position,last_price:price},conditions:{blocking_reason:'POSITION_OPEN'},
 parameters:{entry_lots:2,exit_lots:2,target_points:10}},trades:[],events:[],global_risk:{}};
 return {ok:true,json:async()=>String(url).includes('/api/status')?s:{orders:[]}};
};
</script>`;
const destination = path.join(root, 'review_artifacts', 'dashboard-preview.html');
fs.mkdirSync(path.dirname(destination), {recursive:true});
fs.writeFileSync(destination, html.replace('</head>', mock+'</head>')
 .replace('<h1>NIFTY Three-Strategy Trading Service</h1>', '<h1>Dashboard Preview / Synthetic Data</h1>'));
console.log(destination);
