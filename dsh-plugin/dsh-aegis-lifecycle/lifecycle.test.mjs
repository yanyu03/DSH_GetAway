import assert from 'node:assert/strict'
import http from 'node:http'
import test from 'node:test'
import { tmpdir } from 'node:os'

import { apply, checkHealth } from './index.js'

test('does not spawn or kill when external gateway already listens on port', async () => {
  const srv = http.createServer((req, res) => {
    res.writeHead(200, { 'Content-Type': 'application/json' })
    res.end('{"status":"ok"}')
  })
  await new Promise((r) => srv.listen(0, '127.0.0.1', r))
  const { port } = srv.address()

  let disposeFn = null
  const ctrl = apply({ on: (ev, fn) => { if (ev === 'dispose') disposeFn = fn } }, {
    host: '127.0.0.1',
    port,
    repoDir: tmpdir(),
  })
  const res = await ctrl.ready
  assert.equal(res.started, false)
  assert.equal(res.reason, 'already_running')
  assert.equal(ctrl.getOwnedPid(), null)

  // Calling dispose must NOT kill external server
  disposeFn()
  assert.equal(await checkHealth('127.0.0.1', port), true)
  await new Promise((r) => srv.close(r))
})

test('spawns owned child when port free and cleanly kills it on dispose', async () => {
  // Find an unused port
  const probe = http.createServer()
  await new Promise((r) => probe.listen(0, '127.0.0.1', r))
  const { port } = probe.address()
  await new Promise((r) => probe.close(r))

  let disposeFn = null
  const ctrl = apply({ on: (ev, fn) => { if (ev === 'dispose') disposeFn = fn } }, {
    host: '127.0.0.1',
    port,
    repoDir: tmpdir(),
    pythonBin: process.execPath, // use node to spawn a tiny /health server for fast unit test
    spawnArgs: ['-e', `require('http').createServer((q,s)=>{s.writeHead(200);s.end('ok')}).listen(${port},'127.0.0.1')`],
  })
  const res = await ctrl.ready
  assert.equal(res.started, true)
  assert.ok(res.pid > 0)

  // Wait up to 2s for child server to listen
  let up = false
  for (let i = 0; i < 20; i += 1) {
    if (await checkHealth('127.0.0.1', port)) {
      up = true
      break
    }
    await new Promise((r) => setTimeout(r, 100))
  }
  assert.equal(up, true)

  // Dispose kills owned child cleanly
  disposeFn()
  await new Promise((r) => setTimeout(r, 300))
  assert.equal(await checkHealth('127.0.0.1', port), false)
})

test('fail-open when repoDir does not exist', async () => {
  const ctrl = apply({ on: () => {} }, {
    host: '127.0.0.1',
    port: 19999,
    repoDir: '/nonexistent/aegis-path-xyz',
  })
  const res = await ctrl.ready
  assert.equal(res.started, false)
  assert.equal(res.reason, 'missing_repo')
})
