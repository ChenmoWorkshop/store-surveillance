const xianyuProduct = t => t.platform==="xianyu" && t.kind==="product";
const collectorConfigured = env => /^[a-f0-9]{64}$/.test(env.LINKWATCH_XIANYU_COLLECTOR_TOKEN??"");
const xianyuLeaseMs = 90000;
const expiredMessage = "本机采集器未在时限内完成";

async function expireXianyuTasks(db,now) {
  await db.prepare(`UPDATE xianyu_tasks SET state='failed',error=?
    WHERE deadline<=? AND (state IN ('queued','leased') OR (state='saving' AND lease_until<=?))`)
    .bind(expiredMessage,now,now).run();
}

async function queueXianyuRefresh(db,t) {
  if(!enabled(t))fail("请先启用该商品的监控",409);
  const now=Date.now();
  await expireXianyuTasks(db,now);
  await db.prepare("INSERT OR IGNORE INTO xianyu_tasks(target_id,active_since,deadline) VALUES (?,?,?)")
    .bind(t.id,t.active_since,now+180000).run();
  const task=await db.prepare(`SELECT id FROM xianyu_tasks WHERE target_id=? AND slot IS NULL
    ORDER BY id DESC LIMIT 1`).bind(t.id).first();
  return json({task_id:task.id},202);
}

async function claimXianyuTask(db,schedule) {
  const now=Date.now();
  await expireXianyuTasks(db,now);
  const slot=currentSlot(),deadline=slot.valueOf()+45*60000;
  if(schedule && now<deadline){
    await db.prepare(`INSERT OR IGNORE INTO xianyu_tasks(target_id,slot,active_since,deadline)
      SELECT target_id,?,json_extract(data,'$.active_since'),? FROM monitor_rows
      WHERE table_name='targets' AND json_extract(data,'$.platform')='xianyu'
        AND json_extract(data,'$.kind')='product' AND json_extract(data,'$.enabled')=1
        AND json_extract(data,'$.deleted_at') IS NULL AND json_extract(data,'$.active_since')<=?`)
      .bind(stamp(slot),deadline,stamp(slot)).run();
  }
  const lease=random(16);
  const task=await db.prepare(`UPDATE xianyu_tasks SET state='leased',lease=?,lease_until=?
    WHERE id=(SELECT id FROM xianyu_tasks WHERE deadline>? AND
      (state='queued' OR (state IN ('leased','saving') AND lease_until<=?))
      ORDER BY slot IS NOT NULL,id LIMIT 1) RETURNING id,target_id,active_since`)
    .bind(lease,now+xianyuLeaseMs,now,now).first();
  if(!task)return null;
  const t=await get(db,"targets",task.target_id);
  if(!t||!enabled(t)||!xianyuProduct(t)||t.active_since!==task.active_since){
    await db.prepare("UPDATE xianyu_tasks SET state='failed',error='监控状态已变化' WHERE id=? AND lease=?")
      .bind(task.id,lease).run();
    return null;
  }
  return {id:task.id,lease,item_id:t.external_id};
}

function validateXianyuLease(body) {
  if(!Number.isSafeInteger(body.id)||!/^[a-f0-9]{32}$/.test(body.lease??""))fail("采样任务标识无效");
}

async function renewXianyuTask(db,body) {
  validateXianyuLease(body);
  const now=Date.now();
  const task=await db.prepare(`UPDATE xianyu_tasks SET lease_until=? WHERE id=? AND lease=?
    AND state='leased' AND lease_until>? AND deadline>? RETURNING lease_until`)
    .bind(now+xianyuLeaseMs,body.id,body.lease,now,now).first();
  if(!task)fail("任务已到期或已被领取",410);
  return task;
}

async function completeXianyuTask(db,body) {
  validateXianyuLease(body);
  const errors={login:"闲鱼登录已失效，请在本机专用浏览器中重新登录", unavailable:"商品未返回可核对的想要数",
    browser:"本机专用浏览器未就绪",failed:"本机采集失败"};
  const error=Object.hasOwn(errors,body.error)?errors[body.error]:null;
  if(!error&&(!Number.isSafeInteger(body.want_count)||body.want_count<0||body.want_count>10**12))
    fail("想要数必须是可核对的非负整数");
  const now=Date.now();
  const observed=body.observed_at_ms;
  if(!error&&(!Number.isSafeInteger(observed)||observed<0||observed>now+30000))
    fail("采样时间无效");
  const saved=await db.prepare("SELECT * FROM xianyu_tasks WHERE id=? AND lease=?").bind(body.id,body.lease).first();
  if(!saved)fail("任务已被重新领取或不存在",410);
  const expired=saved.state==="failed"&&saved.error===expiredMessage;
  if(saved.state==="success"||(saved.state==="failed"&&!expired))return {state:saved.state};
  if(!error&&(observed>=saved.deadline||observed<Date.parse(saved.slot??saved.active_since)))
    fail("采样时间超出任务时段",422);
  const task=await db.prepare(`UPDATE xianyu_tasks SET state='saving',lease_until=?
    WHERE id=? AND lease=? AND (state='leased' OR (state='failed' AND error=?)
      OR (state='saving' AND lease_until<=?))
    RETURNING id,target_id,slot,active_since,lease,lease_until`)
    .bind(now+xianyuLeaseMs,body.id,body.lease,expiredMessage,now).first();
  if(!task){
    fail("采样任务已过期或正在处理",409);
  }
  try {
    const t=await get(db,"targets",task.target_id);
    const failure=!t||!enabled(t)||t.active_since!==task.active_since||!xianyuProduct(t)
      ? "监控状态已变化" : error;
    const state=failure?"failed":"success";
    const finish=db.prepare(`UPDATE xianyu_tasks SET state=?,error=?
      WHERE id=? AND lease=? AND lease_until=? AND state='saving'`)
      .bind(state,failure,task.id,body.lease,task.lease_until);
    const commands=[];
    if(task.slot && t && enabled(t) && t.active_since===task.active_since)commands.push(put(db,"jobs",{
      id:await nextId(db,"jobs"),target_id:task.target_id,slot:task.slot,state,attempts:1,next_at:stamp(),error:failure
    },task));
    commands.push(finish);
    if(failure)await db.batch(commands);
    else await record(db,t,{want_count:body.want_count},task.slot?"scheduled":"refresh",task.slot,commands,
      stamp(new Date(observed)),task);
    const committed=await db.prepare("SELECT state FROM xianyu_tasks WHERE id=? AND lease=?")
      .bind(task.id,body.lease).first();
    if(!committed||!["success","failed"].includes(committed.state))fail("采样任务已过期或正在处理",409);
    return committed;
  } catch (error) {
    await db.prepare("UPDATE xianyu_tasks SET state='leased' WHERE id=? AND lease=? AND lease_until=? AND state='saving'")
      .bind(task.id,body.lease,task.lease_until).run();
    throw error;
  }
}

async function xianyuCollector(req,env) {
  if(!collectorConfigured(env)||!constantEqual(req.headers.get("authorization"),"Bearer "+env.LINKWATCH_XIANYU_COLLECTOR_TOKEN))
    return json({detail:"本机采集器未通过认证"},401);
  if(!env.DB)fail("数据库尚不可用",503);
  if(req.method!=="POST")fail("请求方法不受支持",405);
  const body=await req.json();
  if(body?.action==="claim")return json({task:await claimXianyuTask(env.DB,body.schedule===true)});
  if(body?.action==="renew")return json(await renewXianyuTask(env.DB,body));
  if(body?.action==="complete")return json(await completeXianyuTask(env.DB,body));
  fail("采样操作无效");
}
