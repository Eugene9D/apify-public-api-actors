// Executes a generated n8n Code node snippet the way n8n does ("Run Once for Each Item"):
// the snippet body runs inside a function with $json bound to the item. Reads cases JSON
// [{id, text}] from argv[3], prints [{id, heal_status, json}] to stdout.
const fs = require('fs');
const snippet = fs.readFileSync(process.argv[2], 'utf8');
const cases = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const node = new Function('$json', snippet);
const out = cases.map(c => {
  try {
    const r = node({ output: c.text });
    return { id: c.id, ok: true, json: r.json };
  } catch (e) {
    return { id: c.id, ok: false, error: String(e && e.message || e) };
  }
});
process.stdout.write(JSON.stringify(out));
