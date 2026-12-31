/**
 * dsh-aegis-lifecycle — DSH 随启随停生命周期插件（零第三方依赖、跨平台、fail-open）。
 *
 * 行为约定：
 *   1. DSH 启动时探测 127.0.0.1:<port>/health；
 *   2. 若端口已有外部网关在跑，绝不重复拉起，DSH 退出时也绝不误杀；
 *   3. 若未运行，则拉起受控子进程（默认带 14ms SSE 平滑器），并在 ctx dispose 时优雅 SIGTERM 回收。
 *
 * @module dsh-aegis-lifecycle
 */
import http from 'node:http'
import { spawn } from 'node:child_process'
import { existsSync } from 'node:fs'
import { join } from 'node:path'

export const name = 'dsh-aegis-lifecycle'

export function checkHealth(host = '127.0.0.1', port = 8778, timeoutMs = 1000) {
  return new Promise((resolve) => {
    const req = http.get({ host, port, path: '/health', timeout: timeoutMs }, (res) => {
      res.resume()
      resolve(res.statusCode === 200)
    })
    req.on('error', () => resolve(false))
    req.on('timeout', () => {
      req.destroy()
      resolve(false)
    })
  })
}

export function resolvePythonBin(repoDir, explicitPython = '') {
  if (explicitPython && existsSync(explicitPython)) return explicitPython
  const candidates = process.platform === 'win32'
    ? [join(repoDir, '.venv-easy', 'Scripts', 'python.exe'), 'python']
    : [join(repoDir, '.venv-easy', 'bin', 'python'), 'python3', 'python']
  for (const c of candidates) {
    if (c.includes('/') || c.includes('\\')) {
      if (existsSync(c)) return c
    } else {
      return c
    }
  }
  return 'python3'
}

export function apply(ctx, config = {}) {
  if (config.enabled === false) return
  const host = String(config.host || '127.0.0.1')
  const port = Number(config.port || 8778)
  const repoDir = String(config.repoDir || '')
  const ssePaceMs = config.ssePaceMs !== undefined ? String(config.ssePaceMs) : '14'

  let ownedChild = null
  let disposed = false

  const stopOwned = () => {
    disposed = true
    if (!ownedChild || ownedChild.killed) return
    const child = ownedChild
    ownedChild = null
    try {
      child.kill('SIGTERM')
      const killTimer = setTimeout(() => {
        try {
          if (!child.killed) child.kill('SIGKILL')
        } catch {
          /* ignore */
        }
      }, 2000)
      if (typeof killTimer.unref === 'function') killTimer.unref()
    } catch {
      /* fail-open */
    }
  }

  if (ctx && typeof ctx.on === 'function') {
    ctx.on('dispose', stopOwned)
  }

  const ready = (async () => {
    try {
      if (await checkHealth(host, port)) {
        ctx?.logger?.info?.(`dsh-aegis-lifecycle: ${host}:${port} already running externally (non-owned)`)
        return { started: false, reason: 'already_running' }
      }
      if (!repoDir || !existsSync(repoDir)) {
        ctx?.logger?.warn?.(`dsh-aegis-lifecycle: repoDir missing (${repoDir}), fail-open`)
        return { started: false, reason: 'missing_repo' }
      }
      if (disposed) return { started: false, reason: 'disposed' }

      const py = resolvePythonBin(repoDir, String(config.pythonBin || ''))
      const args = Array.isArray(config.spawnArgs)
        ? config.spawnArgs
        : ['-m', 'uvicorn', 'aegis_fastapi.app:app', '--host', host, '--port', String(port)]
      const env = {
        ...process.env,
        PYTHONPATH: repoDir,
        AEGIS_HOST: host,
        AEGIS_PORT: String(port),
        AEGIS_SSE_PACE_MS: ssePaceMs,
      }
      const child = spawn(py, args, {
        cwd: repoDir,
        env,
        stdio: 'ignore',
        windowsHide: true,
      })
      ownedChild = child
      child.on('exit', () => {
        if (ownedChild === child) ownedChild = null
      })
      child.on('error', () => {
        if (ownedChild === child) ownedChild = null
      })
      ctx?.logger?.info?.(`dsh-aegis-lifecycle: spawned Aegis gateway on ${host}:${port} (pid=${child.pid})`)
      return { started: true, pid: child.pid }
    } catch (err) {
      ctx?.logger?.warn?.(`dsh-aegis-lifecycle: fail-open: ${String(err)}`)
      return { started: false, reason: 'error' }
    }
  })()

  return { ready, stopOwned, getOwnedPid: () => ownedChild?.pid ?? null }
}
