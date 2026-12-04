// Regression: keep both Quick Scalp rows together; only move condition counts.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
for (const path of ['quick_scalp_live/dashboard.html', 'dashboard_ui.html']) {
 const html = fs.readFileSync(path, 'utf8');
 assert(html.includes('grid-template-columns:repeat(4,minmax(0,1fr))'));
 assert(html.includes('.grid>.card{min-width:0}'));
 assert(html.includes('@media(max-width:1050px)'));
 const definitions = [1,2,3,4].map(number=>({id:'n'+number,number})).concat([
  {id:'s1',number:1},{id:'s3',number:5}
 ]);
 const cards = new Map(definitions.map(d=>[d.id,{moved:[],paragraph:{side:'CALL'}}]));
 const document = {getElementById(id){
  const card = cards.get(id);
  return {querySelector(selector){
   return selector === '.signal > p' ? card.paragraph : {
    replaceChildren(){card.moved=[]}, append(value){card.moved.push(value)}
   };
  }};
 }};
 const source = html.slice(html.indexOf('const renderWithStrikeControls=render;')).split('</script>')[0];
 vm.runInNewContext(source, {document,definitions,render(){},statusData:{}});
 for(const d of definitions) assert.equal(cards.get(d.id).moved.length,d.number===1?0:1);
}
console.log('Strategy-card layout and aligned Quick Scalp details OK in both dashboards.');
