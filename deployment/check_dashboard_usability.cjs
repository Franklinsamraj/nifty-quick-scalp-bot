const assert=require('node:assert/strict');
const fs=require('node:fs');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const browser=await chromium.launch({channel:'msedge',headless:true});
 const output='review_artifacts/ui-review';fs.mkdirSync(output,{recursive:true});
 try{for(const path of ['quick_scalp_live/dashboard.html','dashboard_ui.html']){
  const page=await browser.newPage({viewport:{width:1440,height:1050}}),errors=[];
  page.on('pageerror',error=>errors.push(error.message));
  await page.route('**/*',route=>route.abort());
  const position={trade_id:'MANUAL-1',key:'TEST',symbol:'NIFTY NOV 23350 PE',product_type:'INTRADAY',side:'PUT',lots:4,remaining_quantity:260,quantity:260,entry_price:125.5,last_price:119.6,highest_price:131.5,hard_stop_price:110,target_price:150,pnl:-1534,armed:true,exit_plan:{trailing_lots:4},trailing_modes:{OFF:'Off',INDEX_ST_3M:'Index Supertrend 3m'}};
  const status={timestamp:new Date().toISOString(),market_feed_connected:true,global_risk:{},recent:{trades:[]},dhan_account:{available:125000,overall_pnl:-884,estimated_charges:87,approx_pnl_after_charges:-971},manual_positions:{available:true,positions:[position]},existing_strategy:{strategy_id:'EXISTING',mode:'live',position:{...position,trade_id:'ALGO-1',symbol:'NIFTY NOV 23400 CE',side:'CALL'},legs:{CALL:{vwap:122}},parameters:{}},pnl_by_mode:{live:{total_pnl:650},paper:{total_pnl:0}}};
  status.index_consensus_strategy={strategy_id:'INDEX_CONSENSUS',mode:'live',position:{...position,trade_id:'ALGO-2',symbol:'NIFTY NOV 23450 CE',side:'CALL'},index_signals:{},parameters:{}};
  const mock=`<script>window.testStatus=${JSON.stringify(status)};window.testCalls=[];Object.defineProperty(window,'localStorage',{value:{getItem:()=>'{broken',setItem(){throw Error('Storage disabled')}}});window.setInterval=()=>0;window.fetch=async(url,options={})=>{testCalls.push({url,options});return {ok:true,json:async()=>url==='/api/status'?testStatus:{ok:true,orders:[]}}};</script>`;
  await page.setContent(fs.readFileSync(path,'utf8').replace('<head>','<head>'+mock));
  await page.waitForSelector('#manual-positions tr');
  assert.deepEqual(errors,[],'invalid or unavailable storage must not break startup');
  await page.evaluate(()=>{testStatus.index_consensus_strategy.manual_paused=true;render(testStatus)});
  const pausedColor=await page.locator('#n7').evaluate(node=>getComputedStyle(node).backgroundColor);
  assert.equal(pausedColor,'rgb(66, 75, 88)','paused strategy must be grey');
  const totals=await page.evaluate(()=>overallLiveFunds({index_consensus_strategy:{mode:'live',manual_paused:false,trade_controls:{entry_lots:2},contracts:{CALL:{last_price:100,lot_size:65},PUT:{last_price:80,lot_size:65}}}}));
  assert.equal(totals.bySide.CALL,13000);assert.equal(totals.bySide.PUT,10400);
  assert.match(await page.locator('#overall-live-funds').innerText(),/CALL[\s\S]*PUT/);
  const headerBounds=await page.locator('header').boundingBox(),accountBounds=await page.locator('.header-account').boundingBox();
  assert(accountBounds.y<headerBounds.y+45,'funds must occupy the top centre row');
  assert(headerBounds.height<210,'header must remain compact');
  await page.evaluate(()=>{
   const form=document.querySelector('#n7 .settings');
   form.elements.funds_percent.value='50';
   form.elements.funds_percent.dispatchEvent(new Event('change',{bubbles:true}));
   if(!form.elements.entry_lots.disabled)throw Error('Fixed lots must be disabled in percentage mode');
   if(fundsLotEstimate(100000,25,100,65)!==3||fundsLotEstimate(100000,25,50,65)!==7)throw Error('Side-specific sizing mismatch');
   if(fundsLotEstimate(100,100,100,65)!==0)throw Error('Insufficient budget forced a lot');
   testStatus.index_consensus_strategy={...testStatus.index_consensus_strategy,trade_controls:{entry_lots:4,funds_percent:50,strike_offset:1},contracts:{CALL:{ltp:100,lot_size:65},PUT:{ltp:50,lot_size:65}}};
   delete form.dataset.dirty;render(testStatus);
   if(!document.querySelector('#n7 .entry-funds').textContent.includes('CALL: 9 lots'))throw Error('Dynamic CALL preview missing');
   if(!document.querySelector('#n7 .entry-funds').textContent.includes('PUT: 19 lots'))throw Error('Dynamic PUT preview missing');
  });
  await page.locator('#manual-positions summary').click();
  const target=page.locator('#manual-positions input[name="target_price"]');
  await target.fill('155');
  await page.locator('#manual-positions .manual-plan button').click();
  assert.equal(await page.evaluate(()=>JSON.parse(testCalls.find(c=>c.url==='/api/manual-positions/control').options.body).settings.target_price),155);
  await page.evaluate(()=>{testStatus.manual_positions.positions[0].target_price=155;render(testStatus)});
  assert.equal(await target.inputValue(),'155');
  // Broker reconciliation updates limits while the same settings panel stays open.
  await page.evaluate(()=>{testStatus.manual_positions.positions[0].lots=2;render(testStatus)});
  assert.equal(await page.locator('#manual-positions form[onsubmit="manualPartial(event)"] input').getAttribute('max'),'2');
  await page.locator('#live-positions summary').first().click();
  const algo=page.locator('#live-positions tr').first().locator('input[aria-label="Target price"]');
  await algo.fill('160');
  await page.evaluate(async()=>{for(let i=0;i<10;i++){render(testStatus);await new Promise(resolve=>requestAnimationFrame(resolve))}});
  assert.equal(await algo.inputValue(),'160');
  assert.equal(await algo.evaluate(node=>node===document.activeElement),true);
  await page.locator('#manual-positions summary').click();
  for(const width of [1900,1440,1024,768,390]){
   await page.setViewportSize({width,height:1050});
   const overflow=await page.evaluate(()=>({document:document.documentElement.scrollWidth,viewport:innerWidth,main:document.querySelector('main').getBoundingClientRect().width}));
   assert(overflow.document<=width+1,`page overflow at ${width}: ${JSON.stringify(overflow)}`);
   const overlap=await page.evaluate(()=>{const group=document.querySelector('.position-row-actions'),add=group.querySelector('.position-lot-actions').getBoundingClientRect(),exit=group.querySelector(':scope > .danger').getBoundingClientRect();return add.right>exit.left+1&&add.top<exit.bottom&&add.bottom>exit.top});
   assert(!overlap,'Add lots and full exit overlap at '+width);
   await target.scrollIntoViewIfNeeded();
   assert(await target.isVisible());
   if(path.startsWith('quick_')&&(width===1440||width===390)){
    await page.evaluate(()=>window.scrollTo(0,0));
    await page.screenshot({path:output+`/dashboard-${width}.png`,fullPage:true});
    await page.screenshot({path:output+`/viewport-${width}.png`});
   }
  }
  await page.evaluate(()=>setTheme('light'));
  assert.equal(await page.locator('html').getAttribute('data-theme'),'light');
  if(path.startsWith('quick_')){await page.setViewportSize({width:1440,height:1050});await page.screenshot({path:output+'/dashboard-light.png',fullPage:true});await page.screenshot({path:output+'/viewport-light.png'})}
  // A late response must never replace a newer snapshot.
  await page.evaluate(async()=>{
   const oldFetch=fetch,oldRender=render,pending=[],seen=[];
   window.fetch=()=>new Promise(resolve=>pending.push(resolve));window.render=value=>seen.push(value.sequence);
   try{const first=refresh(),second=refresh();pending[1]({ok:true,json:async()=>({sequence:2})});await second;pending[0]({ok:true,json:async()=>({sequence:1})});await first;if(seen.join()!=='2')throw Error('Stale response rendered')}
   finally{window.fetch=oldFetch;window.render=oldRender}
  });
  // The second submit never reaches the form handler while saving.
  await page.evaluate(()=>{const form=document.querySelector('#manual-positions .manual-plan');form.dataset.saving='1';const count=testCalls.length;form.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));if(testCalls.length!==count)throw Error('Duplicate submit reached server');delete form.dataset.saving});
  assert.deepEqual(errors,[]);
  console.log(path+': responsive layouts, theme/storage recovery, manual save, algo drafts, lot limits, stale-response and duplicate-submit checks passed');
  await page.close();
 }}finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
