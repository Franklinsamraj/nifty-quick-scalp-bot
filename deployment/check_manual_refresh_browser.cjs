const assert = require('node:assert/strict');
const fs = require('node:fs');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
(async()=>{
 const browser=await chromium.launch({channel:'msedge',headless:true});
 try{
  for(const path of ['quick_scalp_live/dashboard.html','dashboard_ui.html']){
  const page=await browser.newPage({viewport:{width:1900,height:1000}});
  await page.route('**/*',route=>route.abort());
  page.on('pageerror',error=>console.error('Page error:',error.message));
   const snapshot={timestamp:new Date().toISOString(),global_risk:{},recent:{trades:[]},manual_positions:{available:true,positions:[{key:'TEST',trade_id:'TEST-1',symbol:'NIFTY TEST PE',product_type:'INTRADAY',lots:4,remaining_quantity:260,entry_price:125.5,last_price:119.6,highest_price:131.5,armed:true,exit_plan:{},trailing_modes:{OFF:'Off'}}]}};
   const mock=`<script>Object.defineProperty(window,'localStorage',{value:{getItem:()=>null,setItem(){}}});window.testStatus=${JSON.stringify(snapshot)};window.setInterval=()=>0;window.fetch=async()=>({ok:true,json:async()=>window.testStatus});</script>`;
   await page.setContent(fs.readFileSync(path,'utf8').replace('<head>','<head>'+mock));
   await page.evaluate(()=>render(testStatus));
   await page.waitForSelector('#manual-positions .position-actions-popup');
   await page.locator('#manual-positions .position-actions-popup summary').click();
   const input=page.locator('#manual-positions .manual-plan input[name="target_price"]');
   await input.fill('150');
   const result=await page.evaluate(async()=>{
    const row=document.querySelector('#manual-positions tr'),form=row.querySelector('.manual-plan'),input=form.elements.target_price,popup=row.querySelector('.position-actions-popup');
    for(let i=0;i<30;i++){
     testStatus.manual_positions.positions[0].last_price=120+i/10;
     render(testStatus);
     await new Promise(resolve=>requestAnimationFrame(resolve));
     if(document.querySelector('#manual-positions .manual-plan')!==form||document.activeElement!==input||input.value!=='150')throw Error('Edit lost during tick '+i);
     if(row.querySelectorAll('.manual-plan').length!==1||row.querySelector('.position-lot-actions .manual-plan'))throw Error('Exit form duplicated or moved into lot controls');
     if(!popup.open||!row.querySelector('.position-actions-popover'))throw Error('Settings panel lost');
    }
    return {forms:row.querySelectorAll('form').length,ltp:row.querySelectorAll('.position-stat')[1].textContent};
   });
   assert.equal(result.forms,3);
   assert.match(result.ltp,/122.90/);
   await page.evaluate(()=>{testStatus.manual_positions.positions=[];render(testStatus)});
   assert.equal(await page.locator('#manual-positions tr').count(),0);
   await page.close();
   console.log(path+': 30 ticks preserve one open settings form, focus, draft, lot controls and live quotes; closed trade removed');
  }
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
