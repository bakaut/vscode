const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const vscode = require('vscode');

module.exports = async function checkHelm(context) {
  const chart = fs.mkdtempSync(path.join(os.tmpdir(), 'code-offline-chart-'));
  const line = '  sample: {{ .Values.offline }}';
  const file = path.join(chart, 'templates', 'example.yaml');
  const uri = vscode.Uri.file(file);
  const position = new vscode.Position(5, line.indexOf('offline') + 'offline'.length);
  const report = result => fs.writeFileSync(
    path.join(context.extensionPath, 'helm-diagnostic.json'), JSON.stringify(result, null, 2)
  );
  try {
    fs.mkdirSync(path.dirname(file));
    fs.writeFileSync(path.join(chart, 'Chart.yaml'), 'apiVersion: v2\nname: offline-test\nversion: 0.1.0\n');
    fs.writeFileSync(path.join(chart, 'values.yaml'), 'offlineSentinel: sample\n');
    fs.writeFileSync(file, 'apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: offline-test\ndata:\n' + line + '\n');

    const extension = vscode.extensions.getExtension('helm-ls.helm-ls');
    if (!extension) throw Error('Bundled Helm extension missing');
    const config = vscode.workspace.getConfiguration('helm-ls');
    if (config.get('path')) throw Error('Smoke test must use the bundled binary, not a configured path');
    const defaultYAML = config.inspect('yamlls')?.defaultValue?.config;
    if (defaultYAML?.schemaStore?.enable !== false || Object.keys(defaultYAML.schemas ?? {}).length) {
      throw Error('Helm defaults permit remote schema lookups');
    }
    await vscode.languages.setTextDocumentLanguage(await vscode.workspace.openTextDocument(uri), 'helm');
    await extension.activate();
    const deadline = Date.now() + 35000;
    let labels = [];
    do {
      const result = await vscode.commands.executeCommand('vscode.executeCompletionItemProvider', uri, position);
      labels = (result?.items ?? []).map(item => typeof item.label === 'string' ? item.label : item.label.label);
      if (labels.includes('offlineSentinel')) {
        report({ label: 'offlineSentinel' });
        return;
      }
      await new Promise(resolve => setTimeout(resolve, 500));
    } while (Date.now() < deadline);
    throw Error('Helm did not complete the key from values.yaml. Observed: ' + labels.slice(0, 25).join(', '));
  } catch (error) {
    report({ error: String(error), stack: error.stack });
    throw error;
  } finally {
    fs.rmSync(chart, { recursive: true, force: true });
  }
};
