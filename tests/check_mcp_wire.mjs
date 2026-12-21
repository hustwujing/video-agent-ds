// Load the pinned extension with only its SDK import replaced. Exercise real local sockets.
import assert from 'node:assert/strict';
import {readFile, mkdtemp, rm} from 'node:fs/promises';
import net from 'node:net';
import {tmpdir} from 'node:os';
import {once} from 'node:events';
const source = await readFile(new URL('../dsh-worker/lifecycle.mjs', import.meta.url), 'utf8');
const fixture = source.replace(/^import .*HarnessSdkJsonRpcServer.*$/m, 'class HarnessSdkJsonRpcServer {}');
const {rpc} = await import('data:text/javascript;base64,' + Buffer.from(fixture+'\nexport {rpc};').toString('base64'));
const dir = await mkdtemp(tmpdir()+'/mcp-wire-');
const path = dir+'/s';
const request = {jsonrpc:'2.0', id:'one',method:'tools/call'};
const envelope = {jsonrpc:'2.0', id:'one', result:{isError:false,content:[{type:'text',text:'"中文"'}]}};
let respond, calls = 0;
const server = net.createServer(socket => {
  socket.on('error',()=>{});
  socket.once('data',()=>{calls++; respond(socket);});
});
try {
  server.listen(path);
  await once(server,'listening');
  const invoke = () => rpc(path, request, undefined, 500);
  respond = socket => {
    const raw = Buffer.from(JSON.stringify(envelope)+'\n');
    const split = raw.indexOf('中')+1;
    socket.write(raw.subarray(0,split));
    setTimeout(()=>socket.end(raw.subarray(split)),15);
  };
  assert.deepEqual(await invoke(), envelope.result);
  for (const [body, code] of [
    [{...envelope,id:'other'},'tool_reply_mismatch'],
    [{...envelope,result:{}},'tool_reply_invalid'],
    [{...envelope,result:{isError:false,content:[{type:'text',text:'bad'}]}},'tool_reply_invalid'],
    [null,'tool_reply_invalid'],
    ['','tool_bridge_closed'],
    [undefined,'tool_bridge_timeout'],
  ]) {
    respond = socket => { if (body !== undefined) socket.end(body === '' ? '' : JSON.stringify(body)+'\n'); };
    await assert.rejects(invoke(), error => {
      const failure = JSON.parse(error.message);
      return failure.code === code && failure.retryable === false && failure.side_effect_state === 'unknown';
    });
  }
  assert.equal(calls,7);
} finally {
  server.close();
  await rm(dir,{recursive:true,force:true});
}
