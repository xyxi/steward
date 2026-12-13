import assert from 'node:assert/strict'
import { once } from 'node:events'
import { createServer } from 'node:http'
import { createRequire } from 'node:module'
import { after, test } from 'node:test'
import { apply } from './safety.mjs'
import { apply as installNativeSafety } from '@steward/dsh-robot-safety'

const requireDSH = createRequire(new URL('../../../dsh/package.json', import.meta.url))
const { Context } = await import(requireDSH.resolve('@deepseek-ai/cordis'))
const { EgoRuntimeClient } = await import(requireDSH.resolve('@steward/dsh-ego-runtime-client'))

async function server() {
  const calls = []
  const http = createServer((req, res) => {
    calls.push([req.method,req.url])
    res.setHeader('content-type','application/json')
    const id = new URL(req.url,'http://localhost').searchParams.get('id')
    if (req.url.startsWith('/ego/receipt')) {
      res.end(JSON.stringify({ id, feasible: true, expired: id === 'old', risk: 0.1, used: false }))
    } else if (req.url === '/skill/stop') {
      res.end(JSON.stringify({ stopped: 'this-server-job' }))
    } else {
      res.writeHead(404).end()
    }
  })
  http.listen(0,'127.0.0.1')
  await once(http,'listening')
  after(() => { http.closeAllConnections(); return new Promise(done => http.close(done)) })
  return { url: 'http://127.0.0.1:' + http.address().port, calls }
}

test('MCP preflight and human estop use only the selected Ego', async () => {
  const first = await server()
  const selected = await server()
  const root = new Context()
  const ego = new EgoRuntimeClient(root,{endpoint:selected.url, timeoutMs:1000})
  const handlers = [], guards = [], commands = new Map()
  const ctx = { ego, tools:{ guard: fn => guards.push(fn) }, on: (_, fn) => handlers.push(fn),
    inject: (_, cb) => cb({commands:{register: cmd => commands.set(cmd.name,cmd)}}) }
  installNativeSafety(ctx,{maxRisk:0.35})
  apply(ctx,{maxRisk:0.35})
  const review = handlers.at(-1)
  const exec = prediction => ({name:'mcp__rs__ego_execute', arguments:{prediction}})
  assert.equal((await review(exec('old'), () => 'allowed')).kind, 'deny')
  assert.equal(await review(exec('fresh'), () => 'allowed'),'allowed')
  assert.ok(guards.some(fn => fn(exec(''))))
  const before = selected.calls.length
  assert.equal(await review({name:'get_robot_state'}, () => 'read'),'read')
  assert.equal(selected.calls.length,before)
  assert.equal((await commands.get('estop').handler()).kind,'success')
  assert.deepEqual(selected.calls, [['GET','/ego/receipt?id=old'],['GET','/ego/receipt?id=fresh'],['POST','/skill/stop']])
  assert.deepEqual(first.calls,[])
})
