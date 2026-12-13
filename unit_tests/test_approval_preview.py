"""Exercise the approval preview selection in both web renderers."""
import subprocess
from pathlib import Path

import pytest

from unit_tests._node_runtime import node_bin


JS = Path(__file__).resolve().parents[1] / "static/js"


@pytest.mark.parametrize("renderer", ["approval-modal.js", "chat-ui/turn.js"])
def test_approval_preview(renderer):
    node = node_bin()
    if not node:
        pytest.skip("A working Node.js runtime is required")
    source = (JS / renderer).read_text()
    # Run the selection logic before the renderer starts building DOM elements.
    modal = renderer == "approval-modal.js"
    method = "function populateModal(" if modal else "_addApprovalCard(data) {"
    start = source.index("const toolName =", source.index(method))
    end = source.index("const filePath =" if modal else "const $card =", start)
    script = "function preview(data) {\n" + source[start:end] + r"""
    return {toolName, codeSnippet, lang: typeof codeLang === 'undefined' ? null : codeLang};
}
const assert = require('node:assert/strict');
const text = "echo '<tag> & test'\nprintf 'ok'";
for (const [tool, args, lang, expected] of [
    ['bash', {command: text}, 'bash', text],
    ['bash', {script: text, command: 'ignored'}, 'bash', text],
    ['bash', {script: '', command: text, code: 'ignored'}, 'bash', text],
    ['runpy', {code: text}, 'python', text],
    ['other', {file_path: 'demo.txt'}, null, null],
]) {
    for (const data of [{tool, args}, {tool_name: tool, tool_args: args}]) {
        const result = preview(data);
        assert.equal(result.toolName, tool);
        assert.equal(result.codeSnippet, expected, JSON.stringify(data));
        if (lang && process.argv[1] !== 'approval-modal.js') assert.equal(result.lang, lang);
    }
}
"""
    subprocess.run([node, "-e", script, renderer], check=True)
