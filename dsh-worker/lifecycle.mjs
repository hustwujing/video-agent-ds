// Application extension pinned to deepseek-harness-sdk/runtime 0.2.1rc2.
// All transport remains private to the owning Python worker.
import net from 'node:net';
import {readFile} from 'node:fs/promises';
import {AsyncLocalStorage} from 'node:async_hooks';
import {createHash} from 'node:crypto';
import {HarnessSdkJsonRpcServer} from 'file:///snapshot/node/node_modules/@deepseek-ai/dsh-sdk-jsonrpc-server/lib/index.js';

export const name = 'xiaobai-session-lifecycle';
export const inject = ['agents', 'tools'];
const patched = Symbol.for('xiaobai.lifecycle.v1');
const requestSession = new AsyncLocalStorage();

function rpc(socketPath, request, signal, timeoutMs) {
  return new Promise((resolve, reject) => {
    let body = '', done = false;
    const socket = net.createConnection(socketPath);
    const finish = (error, value) => {
      if (done) return;
      done = true;
      signal?.removeEventListener('abort', abort);
      socket.destroy();
      error ? reject(error) : resolve(value);
    };
    const abort = () => finish(new Error('Session tool cancelled'));
    socket.setTimeout(timeoutMs, () => finish(new Error('Tool bridge timeout')));
    socket.on('connect', () => socket.write(JSON.stringify(request) + '\n'));
    socket.on('error', error => finish(error));
    socket.on('data', chunk => {
      body += chunk;
      if (body.length > 2 * 1024 * 1024) return finish(new Error('Tool response too large'));
      if (!body.includes('\n')) return;
      try {
        const reply = JSON.parse(body.split('\n')[0]);
        if (reply.error) throw new Error(reply.error.message);
        finish(null, reply.result);
      } catch (error) { finish(error); }
    });
    socket.on('end', () => { if (!done) finish(new Error('Tool bridge closed')); });
    signal?.addEventListener('abort', abort, {once:true});
    if (signal?.aborted) abort();
  });
}

export async function apply(ctx, config) {
  const prototype = HarnessSdkJsonRpcServer.prototype;
  if (!prototype[patched]) {
    const originalFetch = globalThis.fetch;
    globalThis.fetch = (input, init) => {
      const route = requestSession.getStore();
      const url = typeof input === 'string' ? input : input.url || String(input);
      if (!route || !url.startsWith('http://127.0.0.1:')) return originalFetch(input, init);
      const headers = new Headers(init?.headers || (typeof input === 'object' ? input.headers : undefined));
      headers.set('X-Xiaobai-Session', route.sid);
      headers.set('X-Xiaobai-Lease', route.lease || '');
      if (route.inputId) headers.set('X-Xiaobai-Input', route.inputId);
      return originalFetch(input, {...init, headers});
    };
    const create = prototype.createSession;
    if (typeof create !== 'function' || typeof prototype.handleRequest !== 'function') throw new Error('Unsupported SDK lifecycle ABI');
    prototype.createSession = async function(...args) {
      const record = await create.apply(this, args);
      const agent = record.handle.agent, step = agent.step, preStep = agent.preStep;
      agent.xiaobaiInputs = new Map();
      agent.preStep = async function(...stepArgs) {
        const decision = await preStep.apply(this, stepArgs);
        if (decision.kind !== 'reject') {
          for (const message of decision.messages) {
            if (message.role === 'user' && this.xiaobaiInputs.has(message.id)) this.xiaobaiInputId = message.id;
          }
        }
        return decision;
      };
      const append = agent.session.append;
      agent.session.append = function(type, data, ...rest) {
        if ((type === 'step/start' || type === 'assistant/message') && agent.xiaobaiInputId) {
          data = {...data, inputTurnId:agent.xiaobaiInputId};
        }
        return append.call(this, type, data, ...rest);
      };
      agent.step = function(...stepArgs) {
        return requestSession.run({sid:String(this.session.id),lease:this.xiaobaiLease,inputId:this.xiaobaiInputId}, () => step.apply(this, stepArgs));
      };
      return record;
    };
    const original = prototype.handleRequest;
    prototype.handleRequest = async function(method, params) {
      if (method === 'xiaobai/capabilities') {
        if (!(this.sessions instanceof Map) || !(this.sessionCreations instanceof Map)) throw new Error('Unsupported SDK lifecycle layout');
        return {version:1, close:true, cancel:true, append:true, seal:true,
          toolTimeoutSeconds:config?.toolTimeoutSeconds ?? null, sessions:[...this.sessions.keys()]};
      }
      if (method === 'xiaobai/session/bind') {
        const record = await this.getOrCreateSession(params.sessionId);
        if (typeof params.lease !== 'string' || !params.lease) throw new Error('Session lease required');
        record.handle.agent.xiaobaiLease = params.lease;
        if (params.inputId != null) {
          if (!/^[a-f0-9]{32}$/.test(params.inputId)) throw new Error('Invalid input identity');
          record.handle.agent.xiaobaiInputId = params.inputId;
        }
        return {status:'bound'};
      }
      if (method === 'xiaobai/session/append' || method === 'xiaobai/session/seal') {
        const record = this.sessions.get(params?.sessionId);
        if (!record) return {status:'closed'};
        const agent = record.handle.agent;
        if (!params.lease || agent.xiaobaiLease !== params.lease) return {status:'stale'};
        if (method.endsWith('/seal')) {
          if (agent.phase.kind !== 'idle' || agent.inbox.hasPending) return {status:'busy'};
          agent.xiaobaiSealed = true;
          return {status:'sealed'};
        }
        const {messageId, text} = params;
        if (!/^[a-f0-9]{32}$/.test(messageId) || typeof text !== 'string' || !text
            || Buffer.byteLength(text, 'utf8') > config.inboxMaxBytes) throw new Error('Invalid inbox message');
        const digest = createHash('sha256').update(text).digest('hex');
        const previous = agent.xiaobaiInputs.get(messageId);
        if (previous) {
          if (previous !== digest) throw new Error('Inbox message identity conflict');
          return {status:'accepted', messageId};
        }
        if (agent.xiaobaiSealed || this.xiaobaiClosures?.has(params.sessionId)) return {status:'closed'};
        if (agent.xiaobaiInputs.size >= config.inboxLimit) throw new Error('Inbox capacity exceeded');
        agent.xiaobaiInputs.set(messageId, digest);
        agent.steer({id:messageId,role:'user',source:{kind:'user'},content:[{type:'text',text}]});
        return {status:'accepted', messageId};
      }
      if (method === 'xiaobai/session/cancel' || method === 'xiaobai/session/close') {
        const sid = params?.sessionId;
        if (typeof sid !== 'string' || !sid) throw new Error('sessionId required');
        this.xiaobaiClosures ??= new Map();
        if (this.xiaobaiClosures.has(sid)) {
          await this.xiaobaiClosures.get(sid);
          if (!this.sessions.has(sid)) return {status:'closed'};
          if (method.endsWith('/cancel')) return {status:'cancelled'};
        }
        const operation = (async () => {
          await this.sessionCreations.get(sid);
          const record = this.sessions.get(sid);
          if (!record) return {status:'closed'};
          const agent = record.handle.agent;
          if (params.lease && agent.xiaobaiLease !== params.lease) return {status:'stale'};
          agent.xiaobaiSealed = true;
          if (typeof agent.cancel !== 'function' || typeof record.handle.dispose !== 'function') throw new Error('Unsupported SDK session handle');
          agent.cancel({kind:'user'});
          await agent.whenIdle();
          if (method.endsWith('/close')) {
            await record.handle.dispose();
            this.sessions.delete(sid);
            return {status:'closed'};
          }
          return {status:'cancelled'};
        })();
        this.xiaobaiClosures.set(sid, operation);
        try { return await operation; } finally {
          if (this.xiaobaiClosures.get(sid) === operation) this.xiaobaiClosures.delete(sid);
        }
      }
      if (params?.sessionId && this.xiaobaiClosures?.has(params.sessionId)) await this.xiaobaiClosures.get(params.sessionId);
      return original.call(this, method, params);
    };
    Object.defineProperty(prototype, patched, {value:true});
  }
  if (!config?.schemas || !config?.socket) return;
  const schemas = JSON.parse(await readFile(config.schemas, 'utf8'));
  const timeoutMs=config.toolTimeoutSeconds*1000;
  if (!Number.isFinite(timeoutMs) || timeoutMs<=0) throw new Error('Tool timeout must be configured');
  for (const schema of schemas) {
    ctx.tools.register({
      name:'mcp__xiaobai__' + schema.name,
      description:schema.description,
      parameters:schema.inputSchema,
      timeoutMs,
      output:{schema:{}, render:(_args, value) => [{type:'text',text:JSON.stringify(value)}]},
      async execute(args, exec) {
        const reply = await rpc(config.socket, {jsonrpc:'2.0',id:exec.id || 'tool',session_id:String(exec.agent.session.id),lease:exec.agent.xiaobaiLease,
          input_id:requestSession.getStore()?.inputId || exec.agent.xiaobaiInputId,
          method:'tools/call',params:{name:schema.name,arguments:args}}, exec.signal, timeoutMs);
        if (reply.isError) throw new Error(reply.content?.[0]?.text || 'Tool failed');
        return JSON.parse(reply.content[0].text);
      },
    });
  }
}
