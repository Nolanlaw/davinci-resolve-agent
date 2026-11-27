// Use the pinned DRX codec without starting another server or loading dependencies.
import { readFile, writeFile } from 'node:fs/promises';
import generator from '../upstream/resolve/resolve-advanced/vendor/drx-codec/drx-generator.js';
import parser from '../upstream/resolve/resolve-advanced/vendor/drx-codec/drx-parser.js';
import windows from '../upstream/resolve/resolve-advanced/vendor/drx-codec/extract-power-window.js';
import qualifiers from '../upstream/resolve/resolve-advanced/vendor/drx-codec/extract-qualifier.js';

const usage = 'node resolve-local-grade.mjs generate INPUT.json OUTPUT.drx | inspect INPUT.drx';
const [action, input, output] = process.argv.slice(2);
if (action === '--help') {
  console.log(usage);
} else {
  try {
    if (action === 'generate' && input && output) {
      const { grade, metadata } = JSON.parse(await readFile(input, 'utf8'));
      if (!grade || typeof grade !== 'object' || Array.isArray(grade)) {
        throw new Error('Expected an object in the grade field');
      }
      const drx = await generator.generateDRX(grade, metadata || {});
      await writeFile(output, drx, { encoding: 'utf8', flag: 'wx' });
    } else if (action === 'inspect' && input && !output) {
      const decoded = await parser.parseDRXContent(await readFile(input, 'utf8'));
      const nodes = decoded.nodes.map(node => {
        const parameters = (node.correctors || []).flatMap(corrector => corrector.parameters || []);
        return { label: node.label ?? node.name ?? null,
          window: windows.extractPowerWindow(parameters),
          qualifier: qualifiers.extractQualifier(parameters) };
      });
      console.log(JSON.stringify({ nodes }, null, 2));
    } else {
      throw new Error(usage);
    }
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
