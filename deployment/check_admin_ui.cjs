const fs=require('node:fs'),assert=require('node:assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const browser=await chromium.launch({channel:'msedge',headless:true});
 try{
  for(const width of [1440,390]){
   const page=await browser.newPage({viewport:{width,height:1050}}),errors=[];
   page.on('pageerror',e=>errors.push(e.message));
   await page.route('**/*',route=>route.abort());
   const snapshot={timestamp:new Date().toISOString(),operational_halted:true,pending_market_events:0,consumer_lag_seconds:0.01,subscription_count:13,feed_safe_for_entries:false,history_service:{instruments:13,pending:0,fetches:45},data_health:{state:'HEALTHY'},governance:{settings:{diagnostic_retention_days:2,consumer_lag_limit_seconds:10,history_overlap_minutes:2,entry_retry_seconds:3,entry_retry_limit:10,reentry_index_minutes:3,retrace_after_1515:true},jobs:[{id:'TEST',action:'archive_preview',state:'complete',requested_at:'2026-11-06T16:00:00+05:30',result:{eligible_rows:1145082,applied:false}}]}};
   const mock=`<script>window.setInterval=()=>0;window.calls=[];window.fetch=async(path,options={})=>{calls.push({path,options});return {ok:true,json:async()=>path==='/api/admin/status'?${JSON.stringify(snapshot)}:{ok:true,message:'Administrative job queued'}}};</script>`;
   await page.setContent(fs.readFileSync('quick_scalp_live/admin.html','utf8').replace('<head>','<head>'+mock));
   await page.getByText('Operational halt active',{exact:false}).waitFor();
   assert.equal(await page.locator('[name=diagnostic_retention_days]').inputValue(),'2');
   await page.locator('[name=diagnostic_retention_days]').fill('3');
   await page.getByRole('button',{name:'Save settings',exact:true}).click();
   const save=await page.evaluate(()=>calls.find(c=>c.path==='/api/admin/settings'));
   assert.equal(JSON.parse(save.options.body).diagnostic_retention_days,3);
   assert.equal(JSON.parse(save.options.body).retrace_after_1515,true);
   await page.getByRole('button',{name:'Archive old diagnostics…',exact:true}).click();
   assert(await page.locator('dialog').isVisible());
   assert.equal(await page.evaluate(()=>calls.filter(c=>c.path.endsWith('archive_apply')).length),0);
   await page.getByRole('button',{name:'Cancel',exact:true}).click();
   assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
   assert.deepEqual(errors,[]);
   fs.mkdirSync('review_artifacts/governance',{recursive:true});
   await page.screenshot({path:`review_artifacts/governance/admin-${width}.png`,fullPage:true});
   await page.close();
  }
  console.log('Admin desktop/mobile, form and confirmation checks passed');
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exit(1)});
