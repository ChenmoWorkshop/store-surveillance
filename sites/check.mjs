import assert from "node:assert/strict";
import {DatabaseSync} from "node:sqlite";
import {readFileSync} from "node:fs";
import worker from "./dist/server/index.js";
const native=new DatabaseSync(":memory:");
native.exec(readFileSync("drizzle/0000_monitor.sql","utf8"));
native.exec(readFileSync("drizzle/0001_admin_auth.sql","utf8"));
native.exec(readFileSync("drizzle/0002_xianyu_tasks.sql","utf8"));
class D1Statement {
  constructor(sql,args=[]){this.sql=sql;this.args=args;}
  bind(...args){return new D1Statement(this.sql,args);}
  first(){return native.prepare(this.sql).get(...this.args);}
  all(){return {results:native.prepare(this.sql).all(...this.args)};}
  run(){return {meta:native.prepare(this.sql).run(...this.args)};}
}
const DB={prepare:s=>new D1Statement(s),batch:statements=>statements.map(s=>s.run())};
const environment={DB,LINKWATCH_OWNER_EMAIL:"owner@example.invalid"};
const origin="https://local.invalid";
const owner={"oai-authenticated-user-id":"owner123","oai-authenticated-user-email":environment.LINKWATCH_OWNER_EMAIL};
const form=new URLSearchParams({username:"alan",password:"sample-only-pass-123"});
const visit=(path,options)=>worker.fetch(new Request(origin+path,options),environment);
assert.equal((await visit("/api/v1/targets")).status,401);
assert.equal((await visit("/setup",{headers:{...owner,"oai-authenticated-user-email":"other@example.invalid"}})).status,403);
const setup=await visit("/setup",{method:"POST",headers:{...owner,origin},body:form});
assert.equal(setup.status,303);
assert.match(setup.headers.get("set-cookie"),/Secure; HttpOnly; SameSite=Strict/);
const session=setup.headers.get("set-cookie").split(";")[0];
assert.equal((await visit("/api/v1/targets",{headers:{cookie:session+"0"}})).status,401);
assert.equal((await visit("/api/v1/targets/batch",{method:"POST",headers:{cookie:session,origin:"https://other.invalid"}})).status,403);
assert.equal((await visit("/mcp",{method:"POST"})).status,403);
assert.equal((await visit("/mcp",{method:"POST",headers:owner,body:JSON.stringify({jsonrpc:"2.0",id:1,method:"tools/list"})})).status,200);
assert.equal((await visit("/login",{method:"POST",headers:{origin},body:form})).status,303);
async function call(path,method="GET",body){
  const res=await visit(path,{method,headers:{cookie:session,origin},body:body&&JSON.stringify(body)});
  assert.ok(res.ok,path+" "+res.status+" "+(res.ok?"":await res.text()));
  return res.json();
}
if(!process.argv[2]){
  const url="https://www.goofish.com/item?id=942990450126";
  const sample={id:1,platform:"xianyu",kind:"product",external_id:"942990450126",url,
    title:"样本商品",enabled:1,active_since:"2026-01-01T00:00:00+00:00"};
  native.prepare("INSERT INTO monitor_rows(table_name,id,target_id,data) VALUES ('targets','1',1,?)")
    .run(JSON.stringify(sample));
  const path="/api/v1/targets/1",collectorPath="/api/v1/collector/xianyu";
  const collectorToken="a".repeat(64);
  assert.equal((await visit(path+"/refresh",{method:"POST",headers:{cookie:session,origin}})).status,409);
  environment.LINKWATCH_XIANYU_COLLECTOR_TOKEN=collectorToken;
  const collect=(body,authenticated=true)=>visit(collectorPath,{method:"POST",
    headers:authenticated?{Authorization:"Bearer "+collectorToken}:{cookie:session},
    body:JSON.stringify(body)});
  async function collectorCall(body) {
    const response=await collect(body);
    assert.ok(response.ok,body.action+" "+response.status+" "+(response.ok?"":await response.text()));
    return response.json();
  }
  assert.equal((await collect({action:"claim"},false)).status,401);
  assert.deepEqual((await call("/api/v1/health")).source_kinds.xianyu,["product"]);
  const {task_id}=await call(path+"/refresh","POST");
  assert.equal((await call(path+"/refresh","POST")).task_id,task_id);
  assert.equal((await call(path+"/refresh-status?task_id="+task_id)).state,"queued");
  const {task}=await collectorCall({action:"claim",schedule:false});
  assert.equal(task.item_id,sample.external_id);
  const sampledAt=Date.now();
  const sent={action:"complete",id:task.id,lease:task.lease,want_count:802,observed_at_ms:sampledAt};
  const systemClock=Date.now;
  try{
    Date.now=()=>sampledAt+40000;
    await collectorCall({action:"renew",id:task.id,lease:task.lease});
    Date.now=()=>sampledAt+100000;
    assert.equal((await collectorCall({action:"claim",schedule:false})).task,null);
    Date.now=()=>sampledAt+200000;
    await collectorCall({action:"claim",schedule:false});
    assert.equal((await collectorCall(sent)).state,"success");
    assert.equal((await collectorCall(sent)).state,"success");
  } finally { Date.now=systemClock; }
  assert.equal((await call(path+"/refresh-status?task_id="+task_id)).state,"success");
  const {task_id:missing}=await call(path+"/refresh","POST");
  const second=(await collectorCall({action:"claim",schedule:false})).task;
  assert.equal(second.id,missing);
  assert.equal((await collect({action:"complete",id:missing,lease:second.lease})).status,422);
  assert.equal((await collectorCall({action:"complete",id:missing,lease:second.lease,error:"unavailable"})).state,"failed");
  const ownClock=Date.now;
  const hourStart=Math.floor(ownClock()/3600000)*3600000;
  Date.now=()=>hourStart+1000;
  try{
    const scheduled=(await collectorCall({action:"claim",schedule:true})).task;
    assert.equal(scheduled.item_id,sample.external_id);
    assert.equal((await collectorCall({action:"claim",schedule:true})).task,null);
    assert.equal((await collectorCall({action:"complete",id:scheduled.id,lease:scheduled.lease,want_count:0,observed_at_ms:Date.now()})).state,"success");
    assert.equal((await collectorCall({action:"claim",schedule:true})).task,null);
    assert.equal((await call(path+"/series")).items.find(row=>row.source==="scheduled").want_count,0);
  } finally { Date.now=ownClock; }
  const result=await call(path+"/series");
  const refresh=result.items.filter(row=>row.source==="refresh");
  assert.equal(refresh.length,1);
  assert.equal(refresh[0].want_count,802);
  assert.equal(Date.parse(refresh[0].observed_at),Math.floor(sampledAt/1000)*1000);
  console.log("Xianyu collector routes passed");
  process.exit(0);
}
const data=JSON.parse(readFileSync(process.argv[2],"utf8").replace(/^\uFEFF/,""));
for(const [table, rows] of Object.entries(data.tables))
  for(let i=0;i<rows.length;i+=30)await call("/api/v1/admin/restore-batch","POST",{table,rows:rows.slice(i,i+30)});
assert.deepEqual(await call("/api/v1/admin/counts"),data.counts);
assert.ok((await call("/api/v1/targets")).total>0);
assert.ok((await call("/api/v1/targets?q="+encodeURIComponent("真题"))).total>0);
assert.ok((await call("/api/v1/targets/13/products")).products.length>0);
assert.ok((await call("/api/v1/targets/49/series")).items.length>0);
await call("/api/v1/ops/runs");
await call("/api/v1/rules");
console.log("Migration and dashboard routes passed",data.counts);
