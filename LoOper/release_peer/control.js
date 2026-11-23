// Control channel for the background updater.
//
// The app must not host the swarm. A window that closes takes the seeder with
// it, only one process may own the corestore, and every rebuild of the 1.2 GB
// app would otherwise be the only way to change the network layer. So the
// updater is a DAEMON and everything else - the app, its update dialog, the
// build CLI, the phone - is a CLIENT of it.
//
// Wire: newline-delimited JSON over loopback TCP. It is the same vocabulary
// main.js already answers on stdin, so there is exactly one dispatcher:
//
//   client -> {"id":1,"cmd":"status"}
//   daemon -> {"id":1,"ok":true,...}
//   daemon -> {"event":"log","level":"info","message":"..."}     (unsolicited)
//
// The port and a token are written to control.json so a client can find the
// daemon and prove it is allowed to drive it: another local user must not be
// able to make this machine publish.

const b4a = require('b4a')
const tcp = require('bare-tcp')

const HOST = '127.0.0.1'

class Control {
  constructor ({ token = null, handle, log = null }) {
    this.token = token
    this.handle = handle
    this.log = log
    this.clients = new Set()
    this.server = null
    this.port = null
  }

  /**
   * Bind on 127.0.0.1. `port` may be 0 to let the OS choose.
   *
   * Resolves with the port actually bound, which is what the caller writes to
   * control.json - a daemon that loses the race for a fixed port must exit and
   * leave the winner's file alone, not overwrite it.
   */
  listen (port = 0) {
    return new Promise((resolve, reject) => {
      const server = tcp.createServer({ host: HOST }, (socket) => this._accept(socket))
      this.server = server
      server.on('error', (err) => {
        this.server = null
        reject(err)
      })
      server.listen(port, HOST, 511, {}, () => {
        const address = server.address()
        this.port = address ? address.port : port
        if (this.log) this.log('info', `control: listening on ${HOST}:${this.port}`)
        resolve(this.port)
      })
    })
  }

  _accept (socket) {
    const client = { socket }
    client.send = (payload) => {
      try {
        socket.write(JSON.stringify(payload) + '\n')
      } catch (err) {
        // A client that vanished mid-write is not an error here.
      }
    }
    this.clients.add(client)

    let buffer = ''
    socket.on('data', (chunk) => {
      buffer += b4a.toString(chunk, 'utf8')
      let index
      while ((index = buffer.indexOf('\n')) !== -1) {
        const line = buffer.slice(0, index).trim()
        buffer = buffer.slice(index + 1)
        if (!line) continue
        this._dispatch(client, line)
      }
    })
    socket.on('error', () => {})
    socket.on('close', () => this.clients.delete(client))

    client.send({
      event: 'hello',
      ok: true,
      version: 1,
      // The token is not echoed back: holding it is the whole credential.
      needsToken: !!this.token
    })
  }

  _dispatch (client, line) {
    let command
    try {
      command = JSON.parse(line)
    } catch (err) {
      client.send({ ok: false, error: 'command is not JSON' })
      return
    }
    if (this.token && command.token !== this.token) {
      client.send({ id: command.id, ok: false, error: 'bad control token' })
      return
    }
    Promise.resolve()
      .then(() => this.handle(command))
      .then((answer) => {
        if (answer !== undefined) client.send(answer)
      })
      .catch((err) => {
        client.send({
          id: command.id,
          ok: false,
          error: err && err.message ? err.message : String(err)
        })
      })
  }

  /** Every unsolicited line (logs, heartbeats) also goes to the clients. */
  broadcast (payload) {
    for (const client of this.clients) client.send(payload)
  }

  close () {
    for (const client of this.clients) {
      try {
        client.socket.destroy()
      } catch (err) {}
    }
    this.clients.clear()
    if (this.server) {
      try {
        this.server.close()
      } catch (err) {}
      this.server = null
    }
  }
}

module.exports = { Control, CONTROL_HOST: HOST }
