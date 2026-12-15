// Acceptance-only original browser requests. No cookies or response bodies in stdout.
const fs=require('node:fs');
const path=require('node:path');
const crypto=require('node:crypto');
const MAX_BYTES=1024*1024,MAX_BODY=256*1024,ID=/^[0-9a-f]{32}$/;
const hash=bytes=>crypto.createHash('sha256').update(bytes).digest('hex');
function syncDir(directory){const fd=fs.openSync(directory,fs.constants.O_RDONLY|fs.constants.O_DIRECTORY|fs.constants.O_NOFOLLOW);try{fs.fsyncSync(fd)}finally{fs.closeSync(fd)}}
function readPrivate(filename,limit=MAX_BYTES){
 const fd=fs.openSync(filename,fs.constants.O_RDONLY|fs.constants.O_NOFOLLOW);
 try{const info=fs.fstatSync(fd);if(!info.isFile()||info.uid!==process.getuid()||(info.mode&0o077)||info.size>limit)throw Error('Invalid private browser evidence');
  return fs.readFileSync(fd);
 }finally{fs.closeSync(fd)}
}
class BrowserJournal{
 constructor(directory,nonce){
  if(!ID.test(nonce)||!path.isAbsolute(directory)||fs.realpathSync(directory)!==directory)throw Error('Invalid owned browser directory');
  const info=fs.lstatSync(directory);if(!info.isDirectory()||info.uid!==process.getuid()||(info.mode&0o077))throw Error('Browser directory must be owned and private');
  this.directory=directory;this.filename=path.join(directory,'requests.json');this.blocked=false;
  const initial=JSON.parse(readPrivate(path.join(directory,'intent.json'),16384));
  if(initial.schema_version!==1||initial.nonce!==nonce||initial.directory!==directory||!/^real-browser-[0-9a-f]{32}$/.test(initial.username)||typeof initial.password!=='string'||initial.password.length>128)throw Error('Original browser intent mismatch');
  const base=new URL(initial.base);if(base.username||base.password||base.search||base.hash||!base.pathname.endsWith('/')||!(base.protocol==='https:'||(base.protocol==='http:'&&['127.0.0.1','localhost','[::1]'].includes(base.hostname))))throw Error('Unsafe browser API origin');
  this.initial=initial;this.api=new URL('./api/',base).href;
  this.state={schema_version:1,nonce,intent_sha256:hash(readPrivate(path.join(directory,'intent.json'),16384)),username:initial.username,conversation_id:null,turn_id:null,stage:0,blocked:false,requests:[],business_passed:false,session_revoked:false};
  this.save(true);
 }
 save(first=false){
  const bytes=Buffer.from(JSON.stringify(this.state)+'\n');if(bytes.length>MAX_BYTES){this.blocked=true;throw Error('Browser journal byte limit')}
  const temporary=first?this.filename:path.join(this.directory,'.requests-'+crypto.randomUUID()+'.tmp');
  let fd;
  try{fd=fs.openSync(temporary,fs.constants.O_WRONLY|fs.constants.O_CREAT|fs.constants.O_EXCL|fs.constants.O_NOFOLLOW,0o600);fs.writeFileSync(fd,bytes);fs.fsyncSync(fd);fs.closeSync(fd);fd=undefined;
   if(!first)fs.renameSync(temporary,this.filename);syncDir(this.directory);
  }catch(error){this.blocked=true;this.state.blocked=true;throw error}
  finally{if(fd!==undefined)fs.closeSync(fd);if(!first&&fs.existsSync(temporary))fs.unlinkSync(temporary)}
 }
 operation(method,url){
  if(!url.startsWith(this.api))throw Error('Mutation outside original browser API');
  const target=new URL(url);if(target.search||target.hash||target.username||target.password)throw Error('Invalid original mutation URL');
  const endpoint=url.slice(this.api.length),cid=this.state.conversation_id;
  if(method==='POST'&&endpoint==='register')return 'register';
  if(method==='POST'&&endpoint==='conversations')return 'create';
  if(cid&&method==='POST'&&endpoint===`conversations/${cid}/messages`)return 'message';
  if(cid&&method==='DELETE'&&endpoint===`conversations/${cid}`)return 'delete';
  if(method==='POST'&&endpoint==='logout')return 'logout';
  throw Error('Unexpected browser mutation');
 }
 begin(method,url,body){
  if(this.blocked||this.state.blocked)throw Error('Unknown original request; no replay');
  if(typeof body!=='string'||Buffer.byteLength(body)>MAX_BODY||this.state.requests.length>=30)throw Error('Browser mutation bound');
  const operation=this.operation(method,url),expected=['register','create','message','delete','logout'][this.state.stage];
  if(operation!==expected)throw Error('Original browser operation order mismatch');
  const previous=this.state.requests.at(-1),attempt=previous?.operation===operation?previous.attempt+1:1;
  if(attempt>6)throw Error('Original admission attempt limit');
  if(attempt>1&&(previous.state!=='admission_rejected'||previous.body!==body||previous.method!==method||previous.url!==url))throw Error('Original request cannot be replayed');
  let value={};if(body){value=JSON.parse(body);if(!value||Array.isArray(value)||typeof value!=='object')throw Error('Browser request must be an object')}
  if(operation==='register'&&(value.username!==this.initial.username||value.password!==this.initial.password))throw Error('Original registration identity changed');
  if(operation==='message'&&(!(typeof value.request_id==='string'&&/^[A-Za-z0-9_-]{8,80}$/.test(value.request_id))||typeof value.text!=='string'||!value.text||!Array.isArray(value.asset_ids)||value.asset_ids.length))throw Error('Missing original UI message identity');
  const record={sequence:this.state.requests.length+1,operation,method,url,body,body_sha256:hash(Buffer.from(body)),request_id:value.request_id||null,attempt,state:'intent'};
  this.state.requests.push(record);this.state.blocked=true;this.save();return record;
 }
 registrationHeaders(record,status,headers){
  if(record!==this.state.requests.at(-1)||record.state!=='intent'||record.operation!=='register'||status!==201)throw Error('Unconfirmed original registration');
  record.status=status;record.receipt_kind='headers_only';record.response_headers=headers;
  record.header_projection_sha256=hash(Buffer.from(JSON.stringify(headers)));
  record.state='completed';this.state.stage++;this.state.blocked=false;this.save();
 }
 resolve(record,status,body){
  if(record!==this.state.requests.at(-1)||record.state!=='intent')throw Error('Original response identity mismatch');
  if(!body||Array.isArray(body)||typeof body!=='object')throw Error('Invalid original response');
  record.status=status;
  if(status===503&&body.waiting===true){record.state='admission_rejected';record.waiting=true;this.state.blocked=false;this.save();return}
  const expected={register:201,create:201,message:202,delete:200,logout:200}[record.operation];
  if(status!==expected)throw Error('Original browser mutation rejected or unconfirmed');
  if(record.operation==='register'&&body.username!==this.state.username)throw Error('Registration receipt identity mismatch');
  if(record.operation==='create'){
   if(!ID.test(body.id))throw Error('Missing original conversation receipt');this.state.conversation_id=body.id;record.conversation_id=body.id;
  }
  if(record.operation==='message'){
   if(!ID.test(body.turn_id))throw Error('Missing original turn receipt');this.state.turn_id=body.turn_id;record.turn_id=body.turn_id;
  }
  if(record.operation==='logout')this.state.session_revoked=true;
  record.state='completed';this.state.stage++;this.state.blocked=false;this.save();
 }
 fail(record,error){
  this.blocked=true;this.state.blocked=true;this.state.last_error={error_type:String(error?.name||'Error').slice(0,80),message:String(error?.message||'Original browser case failed').slice(0,512)};
  if(record&&record.state==='intent'){record.state='unknown';record.error_type=String(error?.name||'Error').slice(0,80);record.error_message=String(error?.message||'Original browser request unknown').slice(0,512)}
  try{this.save()}catch{} // Keep the prior durable intent; never send again.
 }
 complete(visibleChars){
  if(this.blocked||this.state.blocked||this.state.stage!==5||!this.state.session_revoked||!Number.isSafeInteger(visibleChars)||visibleChars<1||visibleChars>1024*1024)throw Error('Incomplete original browser evidence');
  this.state.business_passed=true;this.state.visible_chars=visibleChars;this.save();
 }
}
module.exports={BrowserJournal,readPrivate,syncDir,MAX_BYTES,MAX_BODY};
