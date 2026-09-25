// Parses the embedded script without opening the dashboard or executing trades.
const fs = require('fs');
const path = require('path');
const source = fs.readFileSync(path.join(__dirname, '../quick_scalp_live/dashboard.html'), 'utf8');
const script = source.split('</main><script>')[1].split('</script>')[0];
new Function(script);
console.log('Dashboard JavaScript syntax OK');
const standalone = fs.readFileSync(path.join(__dirname, '../dashboard_ui.html'), 'utf8');
new Function(standalone.split('</main><script>')[1].split('</script>')[0]);
console.log('Standalone dashboard JavaScript syntax OK');
