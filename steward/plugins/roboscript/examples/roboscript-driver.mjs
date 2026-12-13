// Keyless DSH driver. The model replies are scripted; all MCP calls go through the robot profile.
import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { mkdirSync, writeFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { dirname, join, resolve } from 'node:path'
import { pathToFileURL } from 'node:url'

export function runCalls(output, calls, prompt) {
  const directory = resolve(output)
  mkdirSync(directory, { recursive: true })
  const require = createRequire(new URL('../../../dsh/package.json', import.meta.url))
  const cliPackage = require.resolve('@deepseek-ai/dsh/package.json')
  const demoRequire = createRequire(new URL('../dsh-bundle/package.json', import.meta.url))
  const replay = pathToFileURL(demoRequire.resolve('@deepseek-ai/dsh-llm-replay')).href
  const patch = [
    { id: 'session-title-llm', disabled: true },
    { id: 'llm-deepseek', disabled: true },
    { id: 'llm-deepseek-account', disabled: true },
    { id: 'agent-default-model', config: { provider: 'replay', model: 'mock' } },
    { id: 'session-log-deepseek', config: { enabled: false } },
    { id: 'session-persistence-jsonl', config: { root: join(directory, 'sessions'), compression: 'none' } },
    { insert: [{ id: 'llm-replay', name: replay, config: { providers: [
      { id: 'replay', models: [{ id: 'mock', contextWindow: 128000, inputModalities: ['text', 'image'] }] },
    ] } }] },
  ]
  const script = calls.map(([tool, args], i) => {
    const id = 'call_' + i, name = 'mcp__rs__' + tool, payload = JSON.stringify(args)
    return { kind: 'chunks', chunks: [
      { type: 'block-start', index: 0, blockType: 'tool-call' },
      { type: 'tool-call-delta', index: 0, id, name, argumentsDelta: payload },
      { type: 'block-end', index: 0, block: { type: 'tool-call', id, name, arguments: payload } },
      { type: 'finish', reason: { kind: 'tool-calls' } },
    ] }
  })
  script.push({ kind: 'chunks', chunks: [
    { type: 'block-start', index: 0, blockType: 'text' },
    { type: 'text-delta', index: 0, text: 'Done.' },
    { type: 'block-end', index: 0, block: { type: 'text', text: 'Done.' } },
    { type: 'finish', reason: { kind: 'stop' } },
  ] })
  const sidecar = join(directory, 'replies.json'), config = join(directory, 'replay.patch.json')
  writeFileSync(sidecar, JSON.stringify(script))
  writeFileSync(config, JSON.stringify(patch))
  const env = { ...process.env, DSH_SNAPSHOT_FILE: join(directory, 'unused.session.jsonl'), DSH_SNAPSHOT_OVERRIDE: sidecar }
  delete env.DEEPSEEK_API_KEY
  delete env.DEEPSEEK_BASE_URL
  const run = spawnSync(process.execPath, [join(dirname(cliPackage), 'lib/bin.js'), '--profile', 'roboscript',
    '--patch', config, '--json', prompt], {
    cwd: directory, env, encoding: 'utf8', timeout: 120000, maxBuffer: 16 * 1024 * 1024,
  })
  writeFileSync(join(directory, 'events.jsonl'), run.stdout || '')
  if (run.stderr) process.stderr.write(run.stderr)
  if (run.error) throw run.error
  assert.equal(run.status, 0)
  const events = run.stdout.split('\n').filter(s => s.startsWith('{')).map(s => JSON.parse(s))
  assert.deepEqual(events.filter(e => e.type === 'tool_call').map(e => e.tool), calls.map(([n]) => 'mcp__rs__' + n))
  const results = events.filter(e => e.type === 'tool_result')
  assert.equal(results.length, calls.length)
  assert.ok(results.every(e => e.status === 'completed'), JSON.stringify(results))
  assert.ok(events.some(e => e.type === 'final'))
  return results.map(e => e.result)
}
