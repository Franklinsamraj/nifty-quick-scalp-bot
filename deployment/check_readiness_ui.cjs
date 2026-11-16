const fs=require('node:fs');
const vm=require('node:vm');
const assert=require('node:assert/strict');
for(const path of ['quick_scalp_live/dashboard.html','dashboard_ui.html']){
 const html=fs.readFileSync(path,'utf8');
 const script=html.match(/<script>\s*(const renderBeforeReadiness=render;[\s\S]*?)<\/script>/)[1];
 const nodes=new Map();
 function element(){return {textContent:'',hidden:false,setAttribute(){},remove(){nodes.delete('pause')},querySelector(){return nodes.get('pause')},prepend(child){nodes.set(child.id||'pause',child)}}}
 const card=element(),main=element();
 nodes.set('n2',card);
 const context=vm.createContext({Date,Math,Number,render(){},money:n=>'Rs.'+n,
  definitions:[{id:'n2',key:'n2'}],document:{getElementById:id=>nodes.get(id),createElement:element,querySelector:()=>main}});
 vm.runInContext(script,context);
 context.s={timestamp:'2026-11-11T18:00:00+05:30',credentials:{token_expires_at:'2026-11-12T09:15:00+05:30'},n2:{restart_paused:true},execution_budget:{reservations:1,reserved:19000,oldest_reservation_seconds:70},recovery:{backfill_error:'TypeError <unsafe>'}};
 vm.runInContext('render(s)',context);
 assert.match(nodes.get('readiness-notice').textContent,/Renew before the next session/);
 assert.match(nodes.get('readiness-notice').textContent,/Rs.19000/);
 assert.match(nodes.get('readiness-notice').textContent,/TypeError <unsafe>/);
 assert.match(nodes.get('pause').textContent,/Paused after service restart/);
 context.s={timestamp:'2026-11-12T09:16:00+05:30',credentials:{token_expires_at:'2026-11-12T09:15:00+05:30'},n2:{restart_paused:false}};
 vm.runInContext('render(s)',context);
 assert.match(nodes.get('readiness-notice').textContent,/Dhan token expired/);
 assert(!nodes.has('pause'));
}
console.log('Readiness notices: token expiry, reservation, recovery error, and restart pause passed in both dashboards.');
