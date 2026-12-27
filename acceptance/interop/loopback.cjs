// The unmodified TS sample calls app.listen(41241, callback). Constrain
// its bind address in this process only, before any application code runs.
'use strict';
const { Server } = require('node:net');
const listen = Server.prototype.listen;
Server.prototype.listen = function (port, cb) {
  if (arguments.length !== 2 || port !== 41241 || typeof cb !== 'function') {
    throw new Error('Unexpected listener in isolated sample');
  }
  return listen.call(this, port, '127.0.0.1', cb);
};
