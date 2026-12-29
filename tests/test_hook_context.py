"""Tests for stateless hook_context entrypoint and OpenCode plugin integration."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from sisyphus.server.hook_context import compute_hook_context, main
from sisyphus.memory.store import MemoryStore


def test_compute_hook_context_caches_same_query(tmp_path):
    store = MemoryStore(base_path=tmp_path)
    store.create(title="Electron 43 packaging", type="lesson", content="Electron 43.0.0 works on macOS 12", importance=6)
    store.clear_dirty()

    r1 = compute_hook_context("s1", "Electron 43 打包问题", cwd=str(tmp_path), store_dir=tmp_path)
    assert r1["turn"] == 1
    assert r1["cached"] is False
    assert "<sisyphus_context>" in r1["context"]
    assert "Electron 43" in r1["context"]

    # Same user message (tool continuation) -> cached, turn does not advance
    r2 = compute_hook_context("s1", "Electron 43 打包问题", cwd=str(tmp_path), store_dir=tmp_path)
    assert r2["cached"] is True
    assert r2["turn"] == 1
    assert r2["context"] == r1["context"]


def test_compute_hook_context_isolates_sessions(tmp_path):
    store = MemoryStore(base_path=tmp_path)
    store.create(title="Electron 43 packaging", type="lesson", content="Electron 43.0.0 works", importance=6)
    store.clear_dirty()

    a1 = compute_hook_context("sess-a", "Electron 43", store_dir=tmp_path)
    b1 = compute_hook_context("sess-b", "Electron 43", store_dir=tmp_path)
    assert a1["turn"] == 1 and b1["turn"] == 1
    a2 = compute_hook_context("sess-a", "Electron 43 继续", store_dir=tmp_path)
    assert a2["turn"] == 2


def test_main_cli_subprocess_json_stdin(tmp_path):
    store = MemoryStore(base_path=tmp_path)
    store.create(title="Electron 43 packaging", type="lesson", content="Electron 43.0.0 verified", importance=6)
    store.clear_dirty()

    env = dict(os.environ)
    env["SISYPHUS_MEMORY_DIR"] = str(tmp_path)
    src = str(Path(__file__).resolve().parent.parent / "src")
    env["PYTHONPATH"] = src

    proc = subprocess.run(
        [sys.executable, "-m", "sisyphus.server.hook_context"],
        input=json.dumps({"session_id": "cli-s", "query": "Electron 43", "cwd": str(tmp_path)}),
        capture_output=True, text=True, env=env, timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert "context" in out and out["turn"] == 1
    assert "<sisyphus_context>" in out["context"]


def _node_bin():
    import shutil
    for cand in [shutil.which("node"), str(Path.home() / ".local/node24/bin/node")]:
        if cand and Path(cand).exists():
            return cand
    return None


@pytest.mark.skipif(not _node_bin(), reason="node not available")
def test_opencode_plugin_hook_injects_system_block(tmp_path):
    store = MemoryStore(base_path=tmp_path)
    store.create(title="Electron 43 packaging", type="lesson", content="Electron 43.0.0 verified on macOS 12.7.6", importance=6)
    store.clear_dirty()

    repo = Path(__file__).resolve().parent.parent
    plugin_dir = repo / "integrations" / "opencode-plugin"
    src = str(repo / "src")

    script = r"""
import { pathToFileURL } from 'node:url';
const pluginPath = process.argv[1];
const mod = await import(pathToFileURL(pluginPath).href);
const def = mod.default;
if (!def || typeof def.setup !== 'function' || !def.id) {
  throw new Error('invalid plugin default export');
}
let contextHook = null;
const ctx = {
  options: {
    pythonBin: process.argv[2],
    pythonPath: process.argv[3],
    memoryDir: process.argv[4],
    timeoutMs: 8000,
  },
  location: { directory: '/tmp' },
  session: {
    async hook(name, cb) {
      if (name === 'context') contextHook = cb;
      return { dispose() {} };
    },
  },
};
await def.setup(ctx);
if (!contextHook) throw new Error('context hook not registered');

const ev1 = {
  sessionID: 'ses_plugin_test',
  system: [{ type: 'text', text: 'base instructions' }],
  messages: [{ id: 'msg1', role: 'user', content: [{ type: 'text', text: 'Electron 43 打包怎么弄' }] }],
  tools: {},
  options: {},
};
await contextHook(ev1);
const sys1 = ev1.system.map(p => p.text).join('\n');
if (!sys1.includes('<sisyphus_context>') || !sys1.includes('Electron 43')) {
  throw new Error('expected sisyphus_context injected on first user message, got: ' + sys1.slice(0, 500));
}

// Tool continuation: same user message id -> must still include context (cached in JS, no new spawn)
const ev2 = {
  sessionID: 'ses_plugin_test',
  system: [{ type: 'text', text: 'base instructions' }],
  messages: [
    { id: 'msg1', role: 'user', content: [{ type: 'text', text: 'Electron 43 打包怎么弄' }] },
    { id: 'a1', role: 'assistant', content: [{ type: 'text', text: 'thinking...' }] },
  ],
  tools: {},
  options: {},
};
await contextHook(ev2);
const sys2 = ev2.system.map(p => p.text).join('\n');
if (!sys2.includes('<sisyphus_context>')) {
  throw new Error('expected cached context on tool continuation');
}

// Irrelevant / non-user messages only -> must not throw or push junk
const ev3 = {
  sessionID: 'ses_plugin_test2',
  system: [{ type: 'text', text: 'base' }],
  messages: [{ id: 'x', type: 'synthetic', text: 'internal' }],
  tools: {},
  options: {},
};
await contextHook(ev3);
if (ev3.system.length !== 1) throw new Error('should not push block without user message');

const evLegacy = {
  sessionID: 'ses_plugin_legacy',
  system: [],
  messages: [{ id: 'm9', type: 'user', text: 'Electron 43' }],
};
await contextHook(evLegacy);
if (!evLegacy.system.some(p => p.text && p.text.includes('Electron 43'))) {
  throw new Error('expected legacy {type:user, text} shape to also inject');
}
const fs = await import('node:fs');
const st = JSON.parse(fs.readFileSync(process.argv[4] + '/cache/turn_state.json', 'utf8'));
if (!st.sessions.ses_plugin_test || st.sessions.ses_plugin_test.turn !== 1) {
  throw new Error('tool continuation must not advance turn: ' + JSON.stringify(st.sessions.ses_plugin_test));
}
console.log(JSON.stringify({ ok: true, blockLen: sys1.length }));
"""
    node = _node_bin()
    py = sys.executable
    proc = subprocess.run(
        [node, "--input-type=module", "-e", script, str(plugin_dir / "index.mjs"), py, src, str(tmp_path)],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert '"ok":true' in proc.stdout


def _node_bin():
    import shutil
    for cand in [shutil.which("node"), str(Path.home() / ".local/node24/bin/node")]:
        if cand and Path(cand).exists():
            return cand
    return None
