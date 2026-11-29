const $=id=>document.getElementById(id),sid=new URLSearchParams(location.search).get('session');
let payload,draft,saved,selected=null,dirty=false,time=0,duration=1,signals={},windowStart=0,windowEnd=1;
let loadedStart=-1,loadedEnd=-1,loading=false,loadAgain=false,hasVideo=false,programmaticSeek=false,probingDuration=false;
const base=`/api/sessions/${encodeURIComponent(sid)}`;
const channels=[['eeg',1,'EEG 1 · µV'],['eeg',2,'EEG 2 · µV'],...['AX · mg','AY · mg','AZ · mg','GX · mdps','GY · mdps','GZ · mdps'].map((n,i)=>['imu',i+1,n])];
async function api(path,data){const r=await fetch(path,{method:data?'PUT':'GET',headers:data?{'Content-Type':'application/json'}:{},body:data?JSON.stringify(data):undefined});if(!r.ok){const e=await r.json();throw Error(typeof e.detail==='string'?e.detail:JSON.stringify(e.detail));}return r.json();}
function message(text,error=false){$('reviewNotice').textContent=text;$('reviewNotice').classList.toggle('error',error);}
function guard(fn){return (...args)=>Promise.resolve().then(()=>fn(...args)).catch(e=>message(e.message,true));}
function markDirty(){dirty=true;$('saveReview').textContent='保存修订 · 未保存';}
function actionName(label){return payload.session.config.actions.find(a=>a.label===label)?.name||label;}
function item(){return draft.intervals.find(i=>i.id===selected);}
function list(){
  $('intervals').replaceChildren();$('intervalCount').textContent=`${draft.intervals.length} 个区间`;
  for(const i of [...draft.intervals].sort((a,b)=>a.start_ms-b.start_ms)){
    const b=document.createElement('button');b.className='interval'+(i.id===selected?' active':'')+(!i.valid?' invalid':'');b.dataset.interval=i.id;
    const title=document.createElement('strong');title.textContent=actionName(i.action)+(i.valid?'':' · 作废');const sub=document.createElement('small');sub.textContent=`${(i.start_ms/1000).toFixed(3)} – ${(i.end_ms/1000).toFixed(3)} s · ${i.trial?'试次 '+i.trial:'人工新增'}`;b.append(title,sub);b.onclick=()=>{selected=i.id;list();editor();seek(i.start_ms);};$('intervals').append(b);
  }drawTimeline();
}
function editor(){const i=item();$('editInterval').disabled=!i;$('selectedTrial').textContent=i?(i.trial?'试次 '+i.trial:'人工新增'):'未选择';if(!i)return;$('editAction').value=i.action;$('editStart').value=(i.start_ms/1000).toFixed(3);$('editEnd').value=(i.end_ms/1000).toFixed(3);$('editValid').checked=i.valid;$('editNote').value=i.note;}
function update(){const i=item();if(!i)return;i.action=$('editAction').value;i.start_ms=Number($('editStart').value)*1000;i.end_ms=Number($('editEnd').value)*1000;i.valid=$('editValid').checked;i.note=$('editNote').value;markDirty();list();drawWave();}
function valid(){
  if(!draft.reviewer.trim())throw Error('请填写复核人员');
  for(const i of draft.intervals)if(!Number.isFinite(i.start_ms)||!Number.isFinite(i.end_ms)||i.start_ms<0||i.end_ms<=i.start_ms||i.end_ms>duration)throw Error('每个区间须满足：0 ≤ 开始 < 结束 ≤ 会话时长');
  if(!Number.isFinite(draft.video_offset_ms))throw Error('视频起点必须是有效数字');
}
function applyDraft(){
  $('videoOffset').value=(draft.video_offset_ms/1000).toFixed(3);$('alignmentNote').value=draft.alignment_note;$('reviewer').value=draft.reviewer;$('revision').textContent='v'+draft.revision;
  list();editor();
}
function savePayload(){const {revision,reviewer,intervals,video_offset_ms,alignment_note}=draft;return {revision,reviewer,intervals,video_offset_ms,alignment_note};}
async function save(){valid();$('saveReview').disabled=true;try{const result=await api(base+'/review',savePayload());draft=result;saved=structuredClone(result);dirty=false;$('saveReview').textContent='保存修订';$('revision').textContent='v'+result.revision;message(`修订 v${result.revision} 已保存。原始数据未覆盖。`);}finally{$('saveReview').disabled=false;}}
function seek(ms){time=Math.max(0,Math.min(duration,ms));const v=$('replayVideo');if(hasVideo&&v.readyState>=1){v.pause();const t=(time-draft.video_offset_ms)/1000;const target=Math.max(0,Math.min(Number.isFinite(v.duration)?v.duration:t,t));programmaticSeek=Math.abs(v.currentTime-target)>.00001;if(programmaticSeek)v.currentTime=target;}renderTime();loadSignals();}
function renderTime(){$('seek').value=(time/1000).toFixed(3);$('playTime').textContent=(time/1000).toFixed(3)+' s';drawTimeline();drawWave();}
function drawTimeline(){if(!draft)return;const c=$('timeline'),ctx=c.getContext('2d'),w=c.width,h=c.height;ctx.clearRect(0,0,w,h);ctx.fillStyle='#f1f5f2';ctx.fillRect(0,10,w,28);for(const i of draft.intervals){ctx.fillStyle=i.id===selected?'#075d4c':i.valid?'#71bda4':'#c3ccc7';ctx.fillRect(i.start_ms/duration*w,12,Math.max(2,(i.end_ms-i.start_ms)/duration*w),24);}ctx.strokeStyle='#173e35';ctx.beginPath();ctx.moveTo(time/duration*w,0);ctx.lineTo(time/duration*w,h-8);ctx.stroke();}
function drawWave(){
  const c=$('reviewWave'),ctx=c.getContext('2d'),w=c.width,h=c.height;ctx.clearRect(0,0,w,h);if(!draft)return;
  const left=90,x=t=>left+(t-windowStart)/(windowEnd-windowStart)*(w-left);
  const active=item();if(active){ctx.fillStyle=active.valid?'#e5f4ed':'#eeeeee';const a=Math.max(left,x(active.start_ms)),b=Math.min(w,x(active.end_ms));if(b>a)ctx.fillRect(a,0,b-a,h);}
  for(let row=0;row<channels.length;row++){const [kind,col,name]=channels[row],data=(signals[kind]||[]),mid=(row+.5)*h/8;ctx.fillStyle='#70877d';ctx.font='11px sans-serif';ctx.fillText(name,0,mid+4);ctx.strokeStyle='#e2eae5';ctx.beginPath();ctx.moveTo(left,(row+1)*h/8);ctx.lineTo(w,(row+1)*h/8);ctx.stroke();
    const vals=data.filter(p=>Number.isFinite(p[col]));const max=Math.max(kind==='eeg'?20:200,...vals.map(p=>Math.abs(p[col])));ctx.strokeStyle=kind==='eeg'?'#198b71':'#7a9ab1';ctx.beginPath();let previous=null;
    for(const p of data){if(!Number.isFinite(p[col])){previous=null;continue;}const xx=x(p[0]),yy=mid-p[col]/max*(h/16-5);if(xx<left||xx>w){previous=null;continue;}if(!previous||p.at(-1)!==previous.at(-1)||p[0]-previous[0]>300)ctx.moveTo(xx,yy);else ctx.lineTo(xx,yy);previous=p;}ctx.stroke();
  }
  if(time>=windowStart&&time<=windowEnd){ctx.strokeStyle='#b75b3a';ctx.beginPath();ctx.moveTo(x(time),0);ctx.lineTo(x(time),h);ctx.stroke();}
}
async function loadSignals(force=false){
  if(!payload)return;
  const span=Number($('windowSize').value);let start=Math.max(0,time-span/2),end=Math.min(duration,start+span);start=Math.max(0,end-span);if(end<=start)end=start+1;
  if(!force&&Math.abs(start-loadedStart)<1&&Math.abs(end-loadedEnd)<1)return;
  if(!force&&loadedStart>=0&&time>=loadedStart+Math.min(500,(loadedEnd-loadedStart)/10)&&time<=loadedEnd-Math.min(500,(loadedEnd-loadedStart)/10)){return;}
  if(loading){loadAgain=true;return;}loading=true;
  try{signals=await api(`${base}/signals?start_ms=${start}&end_ms=${end}&maximum=1600`);loadedStart=windowStart=start;loadedEnd=windowEnd=end;$('waveWindow').textContent=`${(start/1000).toFixed(3)} – ${(end/1000).toFixed(3)} 秒 · 点击波形定位 · 幅值自动缩放`;drawWave();}
  catch(e){message(e.message,true);}finally{loading=false;if(loadAgain){loadAgain=false;loadSignals(true);}}
}
function animation(){const v=$('replayVideo');if(payload&&!v.paused&&!v.ended){time=Math.min(duration,v.currentTime*1000+draft.video_offset_ms);renderTime();loadSignals();}requestAnimationFrame(animation);}
async function initialize(){
  if(!sid)throw Error('缺少会话 ID，请从采样记录进入');
  payload=await api(base+'/review');draft=structuredClone(payload.review);saved=structuredClone(draft);duration=Math.max(1,payload.session.duration_ms||Math.max(0,...payload.events.map(e=>e.session_ms)));$('seek').max=duration/1000;
  $('sessionInfo').textContent=`${payload.session.config.participant} · ${payload.session.source==='demo'?'演示数据':'真实设备'}\n${sid}`;
  for(const a of payload.session.config.actions){const o=document.createElement('option');o.value=a.label;o.textContent=a.name+' / '+a.label;$('editAction').append(o);}
  selected=draft.intervals[0]?.id||null;applyDraft();
  $('exportLabels').href=base+'/annotations.csv';$('exportReview').href=base+'/review';
  const v=$('replayVideo');if(payload.session.video_file){hasVideo=true;v.src=base+'/files/'+payload.session.video_file;$('videoWarning').textContent='软件同步估计，可在右侧调整视频起点。帧步进按标称帧率近似。';v.onloadedmetadata=()=>{if(!Number.isFinite(v.duration)){probingDuration=true;v.currentTime=1e10;}else{$('play').disabled=false;seek(time);}};}else{$('videoWarning').textContent='此会话没有已合并的视频。仍可查看信号并修订标签。';$('play').disabled=true;}
  v.ontimeupdate=()=>{if(!v.paused){time=Math.max(0,Math.min(duration,v.currentTime*1000+draft.video_offset_ms));renderTime();loadSignals();}};
  v.onseeked=()=>{if(probingDuration){probingDuration=false;seek(time);$('play').disabled=false;return;}if(programmaticSeek){programmaticSeek=false;return;}time=Math.max(0,Math.min(duration,v.currentTime*1000+draft.video_offset_ms));renderTime();loadSignals();};
  v.onerror=()=>message('视频无法解码，原始信号和标签仍可复核。',true);
  $('seek').oninput=()=>seek(Number($('seek').value)*1000);
  $('timeline').onclick=e=>{const r=$('timeline').getBoundingClientRect();seek((e.clientX-r.left)/r.width*duration);};
  $('reviewWave').onclick=e=>{const r=$('reviewWave').getBoundingClientRect(),left=90/1000*r.width;seek(windowStart+(e.clientX-r.left-left)/(r.width-left)*(windowEnd-windowStart));};
  $('play').onclick=guard(async()=>{if(v.paused){const target=Math.max(0,(time-draft.video_offset_ms)/1000);v.currentTime=target;await v.play();}else v.pause();});
  const fps=payload.session.video?.camera?.frameRate||30;$('backFrame').onclick=()=>seek(time-1000/fps);$('nextFrame').onclick=()=>seek(time+1000/fps);$('speed').onchange=()=>{v.playbackRate=Number($('speed').value);};
  $('windowSize').onchange=()=>loadSignals(true);
  for(const id of ['editAction','editStart','editEnd','editValid','editNote'])$(id).oninput=update;
  $('markStart').onclick=()=>{if(item()){item().start_ms=time;markDirty();editor();list();drawWave();}};
  $('markEnd').onclick=()=>{if(item()){item().end_ms=time;markDirty();editor();list();drawWave();}};
  $('addInterval').onclick=()=>{const start=Math.min(time,duration-1),i={id:crypto.randomUUID(),trial:'',action:payload.session.config.actions[0].label,start_ms:start,end_ms:Math.min(duration,start+1000),valid:true,note:'',origin:'manual'};draft.intervals.push(i);selected=i.id;markDirty();list();editor();drawWave();};
  $('deleteInterval').onclick=()=>{draft.intervals=draft.intervals.filter(i=>i.id!==selected);selected=draft.intervals[0]?.id||null;markDirty();list();editor();drawWave();};
  $('restoreOriginal').onclick=()=>{draft.intervals=structuredClone(payload.original);selected=draft.intervals[0]?.id||null;markDirty();list();editor();drawWave();};
  $('videoOffset').oninput=()=>{draft.video_offset_ms=Number($('videoOffset').value)*1000;markDirty();};$('alignmentNote').oninput=()=>{draft.alignment_note=$('alignmentNote').value;markDirty();};$('reviewer').oninput=()=>{draft.reviewer=$('reviewer').value;markDirty();};
  $('saveReview').onclick=guard(save);$('undoChanges').onclick=()=>{draft=structuredClone(saved);selected=draft.intervals[0]?.id||null;dirty=false;applyDraft();$('saveReview').textContent='保存修订';drawWave();message('已恢复到最近保存的修订。');};
  window.addEventListener('beforeunload',e=>{if(dirty){e.preventDefault();e.returnValue='';}});
  message('已载入会话。选择区间，结合视频与信号复核动作起止。');await loadSignals(true);animation();
}
guard(initialize)();
