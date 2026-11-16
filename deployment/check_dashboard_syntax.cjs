// Parses the embedded script without opening the dashboard or executing trades.
const fs = require('fs');
const path = require('path');
const source = fs.readFileSync(path.join(__dirname, '../quick_scalp_live/dashboard.html'), 'utf8');
const scripts = [...source.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(match => match[1]);
if (!scripts.length) throw new Error('No dashboard scripts found');
scripts.forEach(script => new Function(script));
console.log('Dashboard JavaScript syntax OK');
const standalone = fs.readFileSync(path.join(__dirname, '../dashboard_ui.html'), 'utf8');
if (standalone !== source) throw new Error('Standalone dashboard drifted: copy quick_scalp_live/dashboard.html to dashboard_ui.html');
if (!source.includes("cursor?.parentNode===body?cursor:null")) {
 throw new Error('Position-row reconciliation must reject stale insertBefore references');
}
const standaloneScripts = [...standalone.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(match => match[1]);
if (!standaloneScripts.length) throw new Error('No standalone dashboard scripts found');
standaloneScripts.forEach(script => new Function(script));
console.log('Standalone dashboard JavaScript syntax OK');
