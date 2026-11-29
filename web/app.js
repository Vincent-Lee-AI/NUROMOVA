const $ = id => document.getElementById(id);
const defaults = [
  {label:'frown',name:'皱眉',instruction:'皱眉并保持，结束后放松',prepare:3,duration:4,rest:5,repeats:5},
  {label:'nod',name:'点头',instruction:'自然点头一次，然后回到正中位置',prepare:3,duration:3,rest:5,repeats:5},
  {label:'clench',name:'咬牙',instruction:'轻轻咬紧牙齿并保持，结束后放松',prepare:3,duration:3,rest:5,repeats:5},
  {label:'turn_left',name:'向左转头',instruction:'向左转头并保持，结束后回正',prepare:3,duration:4,rest:5,repeats:5}
];
let actions = structuredClone(defaults), stream, recorder, session, sync={offset:0,rtt:0}, sourceStatus;
let schedule=[], pos=0, trial='', phase='', deadline=0, paused=false, running=false, finishing=false;
let chunks=[], eventQueue=[], frameQueue=[], frameNo=0, frameCallback, videoMeta={}, chunkCount=0;
let flushTask=null, uploadTask=Promise.resolve(), heartbeatAt=0, syncAt=0, lastTick=0, pollBusy=false;
let trialCounter=0, recordStart=0, cameraReady=false;

export async function api(path, data, method='POST') {
  const response=await fetch(path,{method:data===undefined?'GET':method,
    headers:data===undefined?{}:{'Content-Type':'application/json'},body:data===undefined?undefined:JSON.stringify(data)});
  if(!response.ok){const e=await response.json().catch(()=>({detail:response.statusText}));throw Error(typeof e.detail==='string'?e.detail:JSON.stringify(e.detail));}
  return response.json();
}
function notice(message,error=false){$('notice').textContent=message;$('notice').classList.toggle('error',error);}
function guard(fn){return (...args)=>Promise.resolve().then(()=>fn(...args)).catch(e=>notice(e.message,true));}
function uid(){return crypto.randomUUID();}
function log(message){const li=document.createElement('li');li.textContent=new Date().toLocaleTimeString()+' · '+message;$('eventLog').prepend(li);while($('eventLog').children.length>60)$('eventLog').lastChild.remove();}
function event(type,detail={},at=performance.now()){
  if(!session)return;
  eventQueue.push({id:uid(),browser_ms:at,offset_ms:sync.offset,rtt_ms:sync.rtt,type,trial,action:current()?.label||'',phase,detail});
}
function current(){return actions.find(a=>a.label===schedule[pos]);}
function download(name,body,type='application/json'){
  const url=URL.createObjectURL(new Blob([body],{type}));const a=document.createElement('a');a.href=url;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
}
function snapshot(){return {actions,mode:$('mode').value,order:$('order').value};}
function persist(){localStorage.setItem('nuromova-config-v1',JSON.stringify(snapshot()));estimate();}
function validate(cfg){
  if(!Array.isArray(cfg.actions)||!cfg.actions.length||cfg.actions.length>50)throw Error('请配置 1–50 个动作');
  const labels=new Set();
  for(const a of cfg.actions){
    if(!a.name?.trim()||!a.label?.trim()||a.name.length>80||a.label.length>80||labels.has(a.label))throw Error('动作名称和标签不能为空，标签不可重复且长度不超过 80');
    labels.add(a.label);
    for(const k of ['prepare','duration','rest'])if(!Number.isFinite(a[k])||a[k]<.1||a[k]>3600)throw Error('阶段时长须为 0.1–3600 秒');
    if(!Number.isInteger(a.repeats)||a.repeats<1||a.repeats>100)throw Error('重复次数须为 1–100 的整数');
    if(typeof a.instruction!=='string'||a.instruction.length>500)throw Error('动作说明长度不能超过 500');
  }
  if(!['auto','manual'].includes(cfg.mode)||!['fixed','random'].includes(cfg.order))throw Error('配置模式不正确');
}
function estimate(){const total=actions.reduce((s,a)=>s+(a.prepare+a.duration+a.rest)*a.repeats,0);$('estimate').textContent=`共 ${actions.reduce((s,a)=>s+a.repeats,0)} 次 · 自动流程预计 ${(total/60).toFixed(1)} 分钟`;}
function renderActions(){
  $('actions').replaceChildren();$('manualAction').replaceChildren();
  actions.forEach((a,i)=>{
    const d=document.createElement('details');d.className='action';d.open=i===0;
    const summary=document.createElement('summary'),name=document.createElement('strong'),meta=document.createElement('small'),del=document.createElement('button');
    name.textContent=a.name;meta.textContent=`${a.repeats} 次`;del.textContent='×';del.title='删除动作';del.className='text';
    del.onclick=e=>{e.preventDefault();actions.splice(i,1);renderActions();persist();};summary.append(name,meta,del);d.append(summary);
    function field(key,title,type='text',parent=d){const l=document.createElement('label');l.textContent=title;const input=document.createElement(key==='instruction'?'textarea':'input');if(input.tagName==='INPUT')input.type=type;input.value=a[key];if(type==='number'){input.min=key==='repeats'?1:.1;input.max=key==='repeats'?100:3600;input.step=key==='repeats'?1:.1;}input.oninput=()=>{a[key]=type==='number'?Number(input.value):input.value;if(key==='name')name.textContent=a.name;if(key==='repeats')meta.textContent=`${a.repeats} 次`;persist();};l.append(input);parent.append(l);}
    const two=document.createElement('div');two.className='two';d.append(two);field('name','动作名称','text',two);field('label','数据标签','text',two);field('instruction','动作说明');
    const three=document.createElement('div');three.className='three';d.append(three);field('prepare','准备 / 秒','number',three);field('duration','动作 / 秒','number',three);field('rest','休息 / 秒','number',three);field('repeats','重复次数','number');$('actions').append(d);
    const option=document.createElement('option');option.value=a.label;option.textContent=a.name;$('manualAction').append(option);
  });estimate();
}
async function synchronize(){
  const measures=[];
  for(let i=0;i<7;i++){const start=performance.now(),r=await api('/api/clock'),end=performance.now();measures.push({offset:r.host_ms-(start+end)/2,rtt:end-start,browser_ms:(start+end)/2,host_ms:r.host_ms});}
  const best=measures.reduce((a,b)=>a.rtt<b.rtt?a:b);
  if(!session)sync=best;
  else event('clock_check',{best,measures,note:'会话映射保持固定；测量用于离线核查漂移'});
  $('syncRtt').textContent=best.rtt.toFixed(1)+' ms';return {best,measures};
}
async function flush(){
  if(flushTask)return flushTask;
  if(!session)return;
  const id=session.id;
  flushTask=(async()=>{
    while(eventQueue.length){const batch=eventQueue.slice(0,200);await api(`/api/sessions/${id}/events`,batch);eventQueue.splice(0,batch.length);}
    while(frameQueue.length){const batch=frameQueue.slice(0,500);await api(`/api/sessions/${id}/frames`,{offset_ms:sync.offset,frames:batch});frameQueue.splice(0,batch.length);}
  })();
  try{await flushTask;}finally{flushTask=null;}
}
async function uploadPending(){
  for(let i=0;i<chunks.length;i++)if(chunks[i]){
    const res=await fetch(`/api/sessions/${session.id}/video/${i}`,{method:'PUT',body:chunks[i]});
    if(!res.ok)throw Error('视频上传失败；保留本页，点击“重试保存”');chunks[i]=null;
  }
}
function trackFrame(now,m){
  if(session&&running){
    const capture=Number.isFinite(m.captureTime)?m.captureTime:null;
    frameQueue.push({id:frameNo++,browser_ms:capture??now,media_time_s:m.mediaTime,presented_frames:m.presentedFrames,capture_ms:capture,clock_source:capture===null?'preview_presentation':'capture'});
    if(frameQueue.length>10000){pause('时间索引积压，请检查服务连接');notice('时间索引积压；请结束采样并保存',true);}
  }
  frameCallback=$('preview').requestVideoFrameCallback(trackFrame);
}
async function camera(){
  if(session)return;
  if(stream)stream.getTracks().forEach(t=>t.stop());
  stream=await navigator.mediaDevices.getUserMedia({video:{width:{ideal:1280},height:{ideal:720},frameRate:{ideal:30}},audio:false});
  $('preview').srcObject=stream;await $('preview').play();cameraReady=true;
  const settings=stream.getVideoTracks()[0].getSettings();$('cameraStatus').textContent=`已开启 · ${settings.width} × ${settings.height} · ${settings.frameRate?.toFixed(0)||'—'} fps`;
  $('camera').textContent='重新开启摄像头';
  stream.getVideoTracks()[0].onended=()=>{cameraReady=false;if(session){event('camera_lost');pause('摄像头已断开');notice('摄像头已断开，请结束并保存已有记录',true);}};
  if(frameCallback)$('preview').cancelVideoFrameCallback(frameCallback);
  if('requestVideoFrameCallback' in $('preview'))frameCallback=$('preview').requestVideoFrameCallback(trackFrame);
  else throw Error('请使用新版 Chrome / Edge，当前浏览器不支持视频帧时间索引');
  notice('摄像头已开启，预览镜像显示，保存视频保持原始方向。');
}
function setLocked(value){$('settings').disabled=value;$('deviceSettings').disabled=value;$('camera').disabled=value;$('start').disabled=value;$('pause').disabled=!value;$('redo').disabled=!value;$('stop').disabled=!value;}
function scheduleActions(){let s=actions.flatMap(a=>Array(a.repeats).fill(a.label));if($('order').value==='random')for(let i=s.length-1;i>0;i--){const j=crypto.getRandomValues(new Uint32Array(1))[0]%(i+1);[s[i],s[j]]=[s[j],s[i]];}return s;}
async function start(){
  if(session)return;
  validate(snapshot());
  if(!$('participant').value.trim())throw Error('请填写受试者编号');
  if(!cameraReady||stream.getVideoTracks()[0].readyState!=='live')throw Error('请先开启摄像头');
  if(!sourceStatus?.connected)throw Error('请先连接设备并确认收到数据');
  if(!window.MediaRecorder)throw Error('浏览器不支持录像，请使用新版 Chrome / Edge');
  setLocked(true);
  try{
    const clocks=await synchronize();schedule=scheduleActions();
    session=await api('/api/sessions',{...snapshot(),participant:$('participant').value.trim(),schedule});
    chunks=[];chunkCount=0;eventQueue=[];frameQueue=[];frameNo=0;pos=0;trialCounter=0;phase='';trial='';paused=false;finishing=false;videoMeta={};
    $('stop').textContent='结束并保存';event('clock_sync',clocks);renderManualOptions();
    const mime=['video/webm;codecs=vp8','video/webm','video/mp4'].find(m=>MediaRecorder.isTypeSupported(m));
    if(!mime)throw Error('没有可用的视频编码格式');
    recorder=new MediaRecorder(stream,{mimeType:mime,videoBitsPerSecond:2500000});
    recorder.ondataavailable=e=>{if(!e.data.size)return;chunks.push(e.data);chunkCount++;uploadTask=uploadTask.catch(()=>{}).then(uploadPending).catch(e=>notice(e.message,true));};
    recorder.onerror=e=>{event('video_error',{message:String(e.error)});pause('录像错误');notice('录像发生错误，请结束并保存',true);};
    await new Promise((resolve,reject)=>{recorder.onstart=()=>{recordStart=performance.now();resolve();};recorder.addEventListener('error',reject,{once:true});recorder.start(1000);});
    running=true;lastTick=performance.now();heartbeatAt=0;syncAt=performance.now();
    videoMeta={mime:recorder.mimeType,start_browser_ms:recordStart,start_session_ms:recordStart+sync.offset-session.start_host_ms,
      timing_method:'MediaRecorder start event estimate; preview frame index is separate from encoded video PTS',camera:stream.getVideoTracks()[0].getSettings()};
    event('video_start',videoMeta,recordStart);log('开始采样 · '+session.id);
    $('manualControls').hidden=$('mode').value!=='manual';
    $('manualStart').disabled=false;$('manualEnd').disabled=true;$('manualAction').disabled=false;
    if($('mode').value==='auto')beginTrial();else{phase='idle';cue('等待动作','选择动作后，点击“开始动作”或按空格','手动模式');}
    notice(sourceStatus.source==='demo'?'正在录制演示会话：信号是合成数据。':'正在采样：信号、视频和动作事件持续保存。');
  }catch(e){if(session){await api(`/api/sessions/${session.id}/finish`,{chunks:0,status:'interrupted',video:{reason:e.message}}).catch(()=>{});session=null;}running=false;setLocked(false);throw e;}
}
function renderManualOptions(){const selected=$('manualAction').value;$('manualAction').replaceChildren();for(const a of actions){const o=document.createElement('option');o.value=a.label;o.textContent=a.name;$('manualAction').append(o);}if(actions.some(a=>a.label===selected))$('manualAction').value=selected;}
function cue(title,description,badge){$('cue').textContent=title;$('instruction').textContent=description;$('phaseBadge').textContent=badge;const id=trial,p=phase;requestAnimationFrame(()=>{if(session&&running&&trial===id&&phase===p)event('cue_display_callback',{note:'动画帧回调，非实际屏幕发光时间'});});}
function beginTrial(){trial=String(++trialCounter);event('trial_start',{position:pos});enter('prepare');}
function enter(next){phase=next;const a=current(),seconds=next==='prepare'?a.prepare:next==='action'?a.duration:a.rest;deadline=performance.now()+seconds*1000;
  const title=next==='prepare'?`准备：${a.name}`:next==='action'?a.name:'放松 / 回正';
  cue(title,next==='action'?a.instruction:next==='prepare'?'调整姿势，等待动作开始提示':'放松面部，头部回到正中位置',{prepare:'准备阶段',action:'动作阶段',rest:'休息阶段'}[next]);
  event('phase_start',{duration_s:seconds});log(`${a.name} · ${next}`);$('progressText').textContent=`第 ${pos+1} / ${schedule.length} 次 · 试次 ${trial}`;$('progressFill').style.width=`${pos/schedule.length*100}%`;
}
function pause(reason='手动暂停'){
  if(!running||paused||finishing)return;
  event('pause',{reason});if(trial){event('trial_invalid',{reason});if(phase)event('phase_end',{interrupted:true});}
  paused=true;$('pause').textContent='继续导引';$('countdown').textContent='Ⅱ';cue('已暂停',reason+'；恢复时重新开始当前试次','持续录制');$('manualStart').disabled=true;$('manualEnd').disabled=true;
}
function resume(){
  if(!sourceStatus?.connected)throw Error('设备未恢复数据，暂时不能继续');
  if(!cameraReady)throw Error('摄像头未恢复，暂时不能继续');
  event('resume');paused=false;$('pause').textContent='暂停导引';lastTick=performance.now();
  if($('mode').value==='auto')beginTrial();else{phase='idle';trial='';cue('等待动作','选择动作并开始新试次','手动模式');$('manualStart').disabled=false;$('manualEnd').disabled=true;$('manualAction').disabled=false;}
}
function redo(){if(!running||finishing)return;event('trial_invalid',{reason:'operator_redo'});event('phase_end',{interrupted:true});paused=false;$('pause').textContent='暂停导引';if($('mode').value==='auto')beginTrial();else{phase='idle';manualStart();}}
function manualStart(){if(!running||paused||finishing||phase==='action')return;const label=$('manualAction').value;pos=schedule.indexOf(label);trial=String(++trialCounter);phase='action';event('trial_start');event('phase_start');cue(current().name,current().instruction,'手动动作');$('manualStart').disabled=true;$('manualEnd').disabled=false;$('manualAction').disabled=true;deadline=performance.now();$('progressText').textContent=`手动试次 ${trial}`;log('手动开始 · '+current().name);}
function manualEnd(){if(!running||phase!=='action'||paused)return;event('phase_end');event('trial_end');phase='idle';trial='';cue('放松 / 回正','选择下一个动作，或结束采样','等待下一次');$('manualStart').disabled=false;$('manualEnd').disabled=true;$('manualAction').disabled=false;}
async function stop(){
  if(!session)return;
  if(!finishing){
    finishing=true;running=false;event('phase_end',{interrupted:phase!=='idle'});if(trial&&phase!=='idle')event('trial_invalid',{reason:'session_stopped_mid_trial'});event('capture_stop');
    $('pause').disabled=true;$('redo').disabled=true;$('manualStart').disabled=true;$('manualEnd').disabled=true;
    if(recorder&&recorder.state!=='inactive')await new Promise(resolve=>{recorder.addEventListener('stop',resolve,{once:true});recorder.stop();});
    videoMeta.stop_browser_ms=performance.now();event('video_stop',videoMeta);
  }
  $('stop').disabled=true;notice('正在保存视频与时间标签，请保留此页面…');
  try{await uploadTask;await uploadPending();await flush();const result=await api(`/api/sessions/${session.id}/finish`,{chunks:chunkCount,status:'complete',video:videoMeta});
    log('已保存 · '+result.id);notice(`采样已保存：${result.id}。可在“采样记录”下载。`);session=null;finishing=false;setLocked(false);$('manualControls').hidden=true;$('pause').textContent='暂停导引';$('countdown').textContent='✓';cue('采样已保存','视频、原始信号与事件标签已保存到本机','采样完成');$('progressFill').style.width='100%';
  }catch(e){$('stop').disabled=false;$('stop').textContent='重试保存';notice(e.message+'；请保留本页并重试。',true);}
}
function tick(){
  const now=performance.now();
  if(session)$('elapsed').textContent=new Date(Math.max(0,now+sync.offset-session.start_host_ms)).toISOString().slice(14,19);
  if(!running||paused||finishing){lastTick=now;return;}
  if(lastTick&&now-lastTick>750){pause('页面调度延迟');lastTick=now;return;}lastTick=now;
  if($('mode').value==='manual'){$('countdown').textContent=phase==='action'?((now-deadline)/1000).toFixed(1):'—';return;}
  $('countdown').textContent=Math.max(0,(deadline-now)/1000).toFixed(1);
  if(now>=deadline){event('phase_end',{late_ms:now-deadline});if(phase==='prepare')enter('action');else if(phase==='action')enter('rest');else{event('trial_end');trial='';pos++;if(pos>=schedule.length){phase='idle';guard(stop)();}else beginTrial();}}
}
export function drawSignals(canvas,signals){
  const ctx=canvas.getContext('2d'),w=canvas.width,h=canvas.height;ctx.clearRect(0,0,w,h);
  const channels=[['eeg',1,'EEG 1'],['eeg',2,'EEG 2'],...['AX','AY','AZ','GX','GY','GZ'].map((n,i)=>['imu',i+1,n])];
  channels.forEach(([kind,index,label],row)=>{const data=(signals[kind]||[]).filter(p=>Number.isFinite(p[index]));const y=row*h/8,mid=y+h/16;ctx.strokeStyle='#edf1ee';ctx.beginPath();ctx.moveTo(0,y+h/8);ctx.lineTo(w,y+h/8);ctx.stroke();ctx.fillStyle='#789086';ctx.font='10px sans-serif';ctx.fillText(label,2,mid+3);if(data.length<2)return;
    const max=Math.max(20,...data.map(p=>Math.abs(p[index]))),end=data.at(-1)[0];ctx.strokeStyle=row<2?'#198b71':'#7a9ab1';ctx.beginPath();data.forEach(p=>{const x=45+(p[0]-end+5000)/5000*(w-45),yy=mid-p[index]/max*(h/16-4);if(x>=45){if(x===45)ctx.moveTo(x,yy);else ctx.lineTo(x,yy);}});ctx.stroke();});
}
async function poll(){
  if(pollBusy)return;pollBusy=true;
  try{sourceStatus=await api('/api/status');$('connection').classList.toggle('on',sourceStatus.connected);$('deviceName').textContent=sourceStatus.name||'设备未连接';$('deviceInfo').textContent=sourceStatus.source==='demo'?'DEMO / 合成数据':sourceStatus.connected?'BLE / 实时连接':'等待设备数据';
    const s=sourceStatus.stats;$('rates').textContent=`EEG ${Math.round(s.eeg_hz||0)} Hz · IMU ${Math.round(s.imu_hz||0)} Hz · 丢帧估计 ${s.dropped||0}`;drawSignals($('wave'),sourceStatus.signals);
    if(session){if(!sourceStatus.connected)pause('设备数据中断');if(sourceStatus.session!==session.id){running=false;notice('服务端会话已中断，已有数据保留在采样记录中。请刷新页面后重新开始。',true);return;}
      const now=performance.now();if(now-heartbeatAt>3000){await api(`/api/sessions/${session.id}/heartbeat`,{});heartbeatAt=now;}await flush();if(now-syncAt>30000){syncAt=now;await synchronize();}
    }
  }catch(e){if(running)pause('本地服务连接中断');notice(e.message,true);}finally{pollBusy=false;}
}
export async function history(){
  $('capture').hidden=true;$('history').hidden=false;$('captureTab').classList.remove('active');$('historyTab').classList.add('active');
  const sessions=await api('/api/sessions');$('sessions').replaceChildren();
  if(!sessions.length)$('sessions').textContent='还没有采样记录。';
  for(const s of sessions){const box=document.createElement('div');box.className='session';const title=document.createElement('strong');title.textContent=`${s.config.participant} · ${s.source==='demo'?'演示':'真实设备'}`;const sub=document.createElement('span');sub.className='muted';sub.textContent=`${s.id} · ${{complete:'已完成',recording:'录制中',interrupted:'已中断'}[s.status]||s.status}`;box.append(title,sub,document.createElement('br'));
    for(const f of ['session.json','eeg.csv','imu.csv','events.csv','frames.csv','anchors.csv',...(s.video_file?[s.video_file]:[])]){const a=document.createElement('a');a.href=`/api/sessions/${s.id}/files/${f}`;a.download=f;a.textContent=f;box.append(a);}
    if(s.status!=='recording'){const a=document.createElement('a');a.href=`/review.html?session=${s.id}`;a.target='_blank';a.rel='noopener';a.textContent='回放 / 标签复核 ↗';a.className='reviewLink';box.append(a);}box.dataset.session=s.id;$('sessions').append(box);
  }
}
$('addAction').onclick=()=>{actions.push({label:'action_'+Date.now(),name:'新动作',instruction:'请完成动作',prepare:3,duration:4,rest:5,repeats:3});renderActions();persist();};
$('exportConfig').onclick=guard(()=>{validate(snapshot());download('nuromova-actions.json',JSON.stringify(snapshot(),null,2));});
$('importConfig').onclick=()=>$('configFile').click();$('configFile').onchange=guard(async()=>{const f=$('configFile').files[0];if(!f)return;const cfg=JSON.parse(await f.text());validate(cfg);actions=cfg.actions;$('mode').value=cfg.mode;$('order').value=cfg.order;renderActions();persist();});
$('mode').onchange=persist;$('order').onchange=persist;
$('connect').onclick=guard(async()=>{await api('/api/connect',{source:$('source').value,serial:$('serial').value.trim()});notice($('source').value==='demo'?'已选择演示模式，正在生成合成信号。':'正在扫描并连接设备，请保持设备开启。');});
$('camera').onclick=guard(camera);$('start').onclick=guard(start);$('stop').onclick=guard(stop);$('pause').onclick=guard(()=>paused?resume():pause());$('redo').onclick=redo;$('manualStart').onclick=manualStart;$('manualEnd').onclick=manualEnd;
$('fullscreen').onclick=guard(()=>document.fullscreenElement?document.exitFullscreen():$('guide').requestFullscreen());
$('historyTab').onclick=guard(history);$('refreshHistory').onclick=guard(history);$('captureTab').onclick=()=>{$('capture').hidden=false;$('history').hidden=true;$('captureTab').classList.add('active');$('historyTab').classList.remove('active');};
document.addEventListener('keydown',e=>{if(e.code==='Space'&&!['INPUT','TEXTAREA','SELECT','BUTTON'].includes(e.target.tagName)&&running&&!paused&&$('mode').value==='manual'){e.preventDefault();phase==='action'?manualEnd():manualStart();}});
document.addEventListener('visibilitychange',()=>{if(document.hidden&&running){event('page_hidden');pause('页面进入后台');}});
window.addEventListener('beforeunload',e=>{if(session){e.preventDefault();e.returnValue='';}});
try{const cfg=JSON.parse(localStorage.getItem('nuromova-config-v1'));if(cfg){validate(cfg);actions=cfg.actions;$('mode').value=cfg.mode;$('order').value=cfg.order;}}catch{}
renderActions();setInterval(tick,50);setInterval(poll,350);poll();
