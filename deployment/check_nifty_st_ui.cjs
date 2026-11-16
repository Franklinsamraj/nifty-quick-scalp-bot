const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
for(const file of ['quick_scalp_live/dashboard.html','dashboard_ui.html']){
 const html=fs.readFileSync(file,'utf8');
 const script=[...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m=>m[1]).find(s=>s.includes('function niftyStCheckValues'));
 const context=vm.createContext({render(){},num:value=>value==null?"—":Number(value).toFixed(2)});vm.runInContext(script,context);
 // Current workers: Nifty 5m/3m plus two option checks; Sensex/Bank Nifty 5m/3m/1m.
 const matrix={values:{NIFTY_5M:{fresh:true},NIFTY_3M:{fresh:true}},checks:{CALL:{NIFTY_5M:true,NIFTY_3M:true},PUT:{NIFTY_5M:false,NIFTY_3M:false}},option_signals:{CALL:{fresh:true,trend:'UP'},PUT:{fresh:true,trend:'DOWN'}}};
 context.matrix=matrix;
 assert.equal(vm.runInContext("niftyStCheckValues(matrix,'CALL').filter(Boolean).length",context),4);
 assert.equal(vm.runInContext("niftyStCheckValues(matrix,'PUT').filter(Boolean).length",context),0);
 matrix.values.NIFTY_3M.fresh=false;
 assert.equal(vm.runInContext("niftyStCheckValues(matrix,'CALL')[1]",context),null);
 const table=vm.runInContext('niftyStConditionsMatrix(matrix)',context);
 for(const label of ['5m direction','3m arm','Selected ST','Opposite ST','Call','Put'])assert(table.includes(label));
 assert(!table.includes('Index MA'));
 const sensexScript=[...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m=>m[1]).find(s=>s.includes('function sensexStCheckValues'));
 vm.runInContext(sensexScript,context);
 const six=Object.fromEntries(['SENSEX','BANKNIFTY'].flatMap(n=>[5,3,1].map(m=>[n+'_'+m+'M',true])));
 context.sixMatrix={values:Object.fromEntries(Object.keys(six).map(k=>[k,{fresh:true}])),checks:{CALL:six,PUT:{}},option_signals:matrix.option_signals};
 assert.equal(vm.runInContext("sensexStCheckValues(sixMatrix,'CALL').filter(Boolean).length",context),6);
 assert.equal(vm.runInContext("sensexStCheckValues(sixMatrix,'PUT').filter(Boolean).length",context),0);
 assert(vm.runInContext('sensexStConditionsMatrix(sixMatrix)',context).includes('Bank Nifty'));
 const exitScript=[...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m=>m[1]).find(s=>s.includes('function consensusExitChoices'));
 const exitContext=vm.createContext({definitions:[],document:{querySelector(){return null}}});vm.runInContext(exitScript,exitContext);
 exitContext.d={index:'NIFTY'};
 assert.deepEqual(Object.keys(vm.runInContext('consensusExitChoices(d)',exitContext)),['INDEX_ST_1M','INDEX_ST_3M','INDEX_ST_5M','HELD_ST_1M','HELD_ST_3M','HELD_ST_5M','OPPOSITE_ST_1M','OPPOSITE_ST_3M','OPPOSITE_ST_5M']);
 assert(html.includes("plan.exit_rule||'INDEX_ST_3M'"));
}
console.log('Nifty/Sensex tables and nine ST (21,1) exit choices with index 3m default passed');
