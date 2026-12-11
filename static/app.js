const $ = id => document.getElementById(id);
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const savedPage=window.initialBridgePage=sessionStorage.getItem('bridgePage');
const state = {page:['tasks','feishu','weixin'].includes(savedPage)?savedPage:'tasks', projects:[], connections:[], deletedConnections:[], connectionToRemove:null, connectionChangeBusy:false, feishuConnectionIds:new Set(), feishuConnectionNames:new Set(), feishuCatalogReady:false, feishuCatalogError:'', tasks:[], feishu:null, feishuDirty:false, promptDirty:false, quickDirty:false, newConnection:null, history:false, drawer:null, pending:{setup:false,check:false,pair:false,advanced:false,connection:false,approval:false}};
const statusClass = s => ({'等待 Codex':'wait','执行中':'run','流程进行中':'run','等待审核':'need','流程受阻':'need','需要你处理':'need','已完成':'done','失败':'fail','已停止':'fail','待验证':'wait','可用':'done','已停用':'fail'})[s] || 'wait';
const badge = (s,label=s) => `<span class="status ${statusClass(s)}" title="${esc(s)}"><span class="s-dot"></span>${esc(label)}</span>`;
const backendName = t => t.execution_backend==='claude'?'Claude':t.execution_backend==='gemini'?'agy':'Codex';
const taskBadge = t => { const s=taskStatus(t); return badge(s, statusClass(s)==='run'?backendName(t):s); };
const timeText = ts => new Date(ts*1000).toLocaleString('zh-CN',{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit'});
async function api(path, options={}) {
 let response;
 try{response=await fetch(path,{...options,headers:{'Content-Type':'application/json',...(options.headers||{})}});}
 catch{throw new Error('无法连接本机 Bridge 服务');}
 let result;
 try{result=await response.json();}catch{throw new Error('Bridge 返回了无效响应');}
 if(!response.ok)throw new Error(result.error?.message||'操作失败');
 return result;
}
function toast(message) { $('toast').textContent=message; $('toast').classList.add('show'); clearTimeout(window.toastTimer); window.toastTimer=setTimeout(()=>$('toast').classList.remove('show'),2500); }
function feedback(id, message='', tone='info') { const element=$(id); if(element.dataset)delete element.dataset.pollTask; element.textContent=message; element.className='inline-feedback'+(message?' '+tone:' hidden'); }
function stepState(id, label, tone='') { const element=$(id); element.textContent=label; element.className='step-state'+(tone?' '+tone:''); }
function switchPage(page) { const extra=window.platformPages||{}; if(!['tasks','connections','feishu','weixin'].includes(page)&&!extra[page]) page='tasks'; state.page=page; sessionStorage.setItem('bridgePage',page); for(const name of ['tasks','connections','feishu','weixin',...Object.keys(extra)]) { $(name+'Page').classList.toggle('hidden',page!==name); $('nav'+name[0].toUpperCase()+name.slice(1)).classList.toggle('active',page===name); } $('pageTitle').textContent=({tasks:'任务',connections:'连接',feishu:'飞书',weixin:'微信'})[page]||extra[page].title; $('pageSubtitle').textContent=({tasks:'查看机器人接到的任务与结果。',connections:'管理外部任务来源和工作目录。',feishu:'按账号管理机器人、群和执行工具。',weixin:'接入微信 ClawBot，在微信里给助手派任务。'})[page]||extra[page].subtitle; $('primaryAction').classList.toggle('hidden',page!=='connections'); $('concurrencyAction').classList.toggle('hidden',page!=='tasks'); $('claudeAuthAction').classList.toggle('hidden',page!=='tasks'); if(page==='feishu') renderFeishu(); if(page==='weixin'&&window.renderWeixin) window.renderWeixin(); if(extra[page]) extra[page].render();  }
function taskStatus(t){return t.error_code==='assistant_authorization_required'?'等待协作确认':t.error_code==='group_question_pending'?'等待委托助手答复':t.execution_backend==='claude'&&t.status==='等待 Codex'?'等待 Claude Code':t.execution_backend==='gemini'&&t.status==='等待 Codex'?'等待 agy CLI':t.display_status||t.status;}
function stopAction(t,detail=false){
 if(t.archived||['已完成','失败','已停止'].includes(t.status))return '';
 const armed=state.stopConfirm===t.id;
 return `<button class="${detail?'btn danger':'task-stop-link'}${armed?' armed':''}" type="button" data-stop-task="${esc(t.id)}" title="${armed?'再点一次立即停止':'停止这个任务'}">${armed?'确认停止':detail?'停止任务':'停止'}</button>`;
}
function conversationAction(t,detail=false){
 const label=detail?(t.execution_backend==='claude'?'在终端打开 Claude 对话':t.execution_backend==='gemini'?'在终端打开 agy 对话':'在终端打开 Codex 对话'):'打开对话';
 const style=detail?'btn ghost':'task-conversation-link';
 if(!t.thread_id)return `<button class="${style}" type="button" disabled title="任务尚未建立对话">${label}</button>`;
 const busy=t.status==='等待 Codex'||t.status==='执行中';
 return `<button class="${style}" type="button" data-open-conversation="${esc(t.id)}" ${busy?'disabled title="正在执行，完成后可打开"':''}>${label}</button>`;
}
const hm = ts => new Date(ts*1000).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit'});
const sameDay = (a,b) => new Date(a*1000).toDateString()===new Date(b*1000).toDateString();
function duration(sec){sec=Math.max(0,Math.round(sec));if(sec<60)return sec+' 秒';const m=Math.round(sec/60);if(m<60)return m+' 分钟';const h=Math.floor(m/60),r=m%60;if(h<24)return h+' 小时'+(r?' '+r+' 分':'');return Math.floor(h/24)+' 天 '+(h%24)+' 小时';}
const wrapperText = s => /^(本轮完整请求较长|你是|这条是同一)/.test(String(s||'').trim());
function taskWhat(t){ if(t.request_text)return t.request_text; const title=t.archive_name||t.title||''; return wrapperText(title)?'（未记录原话，点开查看详情）':title; }
function taskWho(t){
 const who=t.requester, to=t.assistant_name||t.collaborator_name||t.source;
 const where=t.group_name?`在「${esc(t.group_name)}」`:t.chat_type==='p2p'?'私聊':'';
 if(!who)return `<span class="who-line"><b>${esc(t.source_label||t.collaborator_name||t.source)}</b></span>`;
 const verb={collab:'委托',schedule:'触发'}[t.request_kind]||'找';
 const tag=t.request_kind==='collab'?'<span class="who-tag">助手协作</span>':t.request_kind==='bot'?'<span class="who-tag">机器人消息</span>':t.topic_followup?'<span class="who-tag">话题追问</span>':'';
 return `<span class="who-line"><b class="who ${esc(t.request_kind||'')}">${esc(who)}</b> ${verb} <b>${esc(to)}</b>${where?` <span class="where">· ${where}</span>`:''}${tag}</span>`;
}
function taskWhen(t){
 const s=taskStatus(t), c=statusClass(s), start=t.created_at, end=t.updated_at;
 const begin=`${timeText(start)} 发起`;
 if(c==='done'||c==='fail')return `${begin} · ${esc(s)}于 ${sameDay(start,end)?hm(end):timeText(end)}，用时 ${duration(end-start)}`;
 if(c==='run')return `${begin} · 已进行 ${duration(Date.now()/1000-start)}`;
 return `${begin} · ${esc(s)}，已等 ${duration(Date.now()/1000-start)}`;
}
function taskRow(t) { return `<div class="task" data-task="${esc(t.id)}"><div class="task-main"><div class="meta-row">${taskWho(t)}</div><div class="task-title" title="${esc(taskWhat(t))}">${esc(taskWhat(t))}</div><div class="task-sub">${taskWhen(t)}</div></div>${taskBadge(t)}<div class="task-tail">${conversationAction(t)}${stopAction(t)}</div></div>`; }
function stuckRow(m) {
 const first=m.submit_first_failed?new Date(m.submit_first_failed*1000).toLocaleString('zh-CN',{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit'}):'';
 const sub=[`已重试 ${m.submit_failures} 次`,m.submit_error?`原因：${m.submit_error}`:'',first?`首次失败 ${first}`:'',m.notified?'已在聊天里提醒':'尚未提醒'].filter(Boolean).join(' · ');
 return `<div class="task stuck"><div class="task-main"><div class="meta-row">${esc(m.assistant)} · ${m.chat_type==='group'?'群聊':'私聊'}</div><div class="task-title" title="${esc(m.text)}">${esc(m.text)}</div><div class="task-sub">${esc(sub)}</div></div><div class="task-tail"><button type="button" class="task-stop-link" data-stuck-app="${esc(m.app)}" data-stuck-message="${esc(m.message_id)}">取消</button></div></div>`;
}
function renderStuck() {
 const items=state.stuck||[];
 $('stuckSection').classList.toggle('hidden',items.length===0); $('stuckCount').textContent=items.length;
 setHtmlIfChanged('stuckList',items.map(stuckRow).join(''));
}
function renderTasks() {
 const cli=state.cliFilter||''; const view=state.taskView||'all';
 const tasks=state.tasks; const shown=tasks.filter(t=>!cli||(t.execution_backend||'codex')===cli);
 const attention=shown.filter(t=>['需要你处理','流程受阻','等待审核'].includes(taskStatus(t))); const rest=shown.filter(t=>!attention.includes(t));
 const running=rest.filter(t=>t.status==='执行中'), queued=rest.filter(t=>t.status==='等待 Codex'), done=rest.filter(t=>t.status==='已完成'), failed=rest.filter(t=>['失败','已停止'].includes(t.status));
 const others=view==='running'?running:view==='queued'?queued:view==='done'?done:view==='failed'?failed:rest;
 $('countAll').textContent=rest.length; $('countRunning').textContent=running.length; $('countQueued').textContent=queued.length; $('countDone').textContent=done.length; $('countFailed').textContent=failed.length;
 document.querySelectorAll('#taskTabs button').forEach(b=>{const on=b.dataset.view===view;b.classList.toggle('active',on);b.setAttribute('aria-selected',on);});
 const paired=(state.feishu?.allowed_open_ids||[]).length>0||(state.feishu?.allowed_chat_ids||[]).length>0;
 $('firstUseTitle').textContent=paired?'等待第一条飞书任务':state.feishu?.has_secret?'完成飞书配对':'还没有外部任务';
 $('firstUseDescription').textContent=paired?'向已配对的飞书机器人发送一条普通消息，任务会显示在这里。':state.feishu?.has_secret?'应用已连接；完成机器人设置和身份配对后即可发送任务。':state.connections.length?'连接已创建；从任务来源发送一条消息，验证它能否进入 Codex。':'连接飞书机器人后，可以直接在飞书里给 Codex 派任务。';
 $('firstConnect').textContent=paired||state.feishu?.has_secret?'查看飞书接入':'连接飞书机器人';
 $('firstUseEmpty').classList.toggle('hidden',tasks.length>0); $('taskContent').classList.toggle('hidden',tasks.length===0);
 $('attentionSection').classList.toggle('hidden',attention.length===0); $('attentionCount').textContent=attention.length; setHtmlIfChanged('attentionList',attention.map(taskRow).join(''));
 setHtmlIfChanged('recentList',others.length?others.slice(0,8).map(taskRow).join(''):`<div class="task-empty">${view==='running'?'没有进行中的任务':view==='queued'?'没有排队中的任务':view==='done'?'没有已完成的任务':view==='failed'?'没有失败或已停止的任务':'没有任务'}${cli?'（当前 CLI 筛选）':''}</div>`);
 $('historyToggle').classList.toggle('hidden',others.length<=8); $('historyList').classList.toggle('hidden',!state.history); setHtmlIfChanged('historyItems',others.slice(8).map(taskRow).join('')); $('historyChevron').textContent=state.history?'⌄':'›';
}
function renderConnections() {
 if(!state.feishuCatalogReady){setHtmlIfChanged('connectionsGrid',`<div class="empty-card">${state.feishuCatalogError?'飞书连接暂时无法读取，请刷新页面后重试。':'正在整理连接…'}</div>`);return;}
 const other=state.connections.filter(c=>!state.feishuConnectionIds.has(c.id)&&!state.feishuConnectionNames.has(c.source.trim()));
 const cards=other.map(c=>`<div class="conn-card"><div class="conn-head"><div><div class="conn-title">${esc(c.source)} → ${esc(c.project_name)}</div><div class="config-help">${c.execution_backend==='claude'?'Claude Code CLI':c.execution_backend==='gemini'?'agy CLI':'Codex CLI · GPT'}</div></div>${badge(c.status)}</div><div class="conn-actions"><button class="btn" data-copy="${esc(c.id)}">复制连接信息</button><button class="btn ghost" data-settings="${esc(c.id)}">设置</button><button class="btn ghost" data-remove-connection="${esc(c.id)}">删除</button></div>${state.connectionToRemove===c.id?`<div class="conn-remove-confirm"><p>删除后将停止接收新任务，历史任务保留。可从「已删除连接」恢复。</p><button class="btn" data-cancel-remove-connection="${esc(c.id)}">取消</button> <button class="btn primary" data-confirm-remove-connection="${esc(c.id)}" ${state.connectionChangeBusy?'disabled':''}>确认删除</button></div>`:''}</div>`).join('');
 const removed=state.deletedConnections;
 const archive=removed.length?`<details class="removed-connections"><summary>已删除连接 · ${removed.length}</summary>${removed.map(c=>`<div class="removed-connection"><span>${esc(c.source)} → ${esc(c.project_name)}</span><button class="btn ghost" data-restore-connection="${esc(c.id)}" ${state.connectionChangeBusy?'disabled':''}>恢复</button></div>`).join('')}</details>`:'';
 setHtmlIfChanged('connectionsGrid',(cards||'<div class="empty-card">没有其他连接。飞书机器人和群请在「飞书」页管理。</div>')+archive);
}
window.addEventListener('bridge:feishu-connections',e=>{
 if(e.detail?.error){state.feishuCatalogError=e.detail.error;renderConnections();return;}
 state.feishuConnectionIds=new Set(e.detail?.ids||[]);
 state.feishuConnectionNames=new Set(e.detail?.names||[]);
 state.feishuCatalogReady=true;state.feishuCatalogError='';renderConnections();
});
let refreshPromise=null;
let refreshFailure=null;
function panelRefreshNotice(error=null,paused=false){
 const stamp=()=>new Date().toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit',second:'2-digit'});
 if(error){refreshFailure={message:error.message,time:stamp(),count:(refreshFailure?.count||0)+1};}
 else refreshFailure=null;
 // One missed poll is noise; only surface the notice after repeated failures, and clear it once refresh recovers.
 const showFailure=!!error&&refreshFailure.count>=3;
 $('serviceNotice').classList.toggle('hidden',!paused&&!showFailure);
 $('serviceNotice').classList.toggle('paused',paused);
 $('retryRefresh').classList.toggle('hidden',paused||!error);
 if(paused){$('serviceNoticeText').textContent='Bridge 已暂停。这里仅供查看，列表中的任务状态是暂停前的记录；飞书消息、定时任务和待处理任务都不会继续执行。';}
 else if(showFailure){$('serviceNoticeText').textContent=`面板数据暂时无法更新（${refreshFailure.time}）：${refreshFailure.message}。已保留上次成功的数据，正在自动重试；这不代表任务执行失败。`;}
}
async function refresh(force=false) {
 if(refreshPromise){ if(!force)return refreshPromise; await refreshPromise; }
 const request=(async()=>{
  try {
   const read=async(path,label)=>{try{return await api(path);}catch(e){await new Promise(r=>setTimeout(r,800));try{return await api(path);}catch(e2){throw new Error(label+'：'+e2.message);}}};
   const [runtime,projects,connections,deletedConnections,tasks,feishu]=await Promise.all([read('/healthz','服务状态'),read('/api/projects','工作目录'),read('/api/connections','连接列表'),read('/api/connections/deleted','已删除连接'),read('/api/tasks?compact=1','任务列表'),read('/api/feishu','飞书设置')]);
   state.projects=projects; state.connections=connections; state.deletedConnections=deletedConnections; state.tasks=tasks; state.feishu=feishu;
   state.stuck=await api('/api/stuck-messages').catch(()=>state.stuck||[]);
   renderTasks(); renderStuck(); renderConnections(); if(state.page==='feishu')renderFeishu(); 
   panelRefreshNotice(null,runtime.status==='paused');
   if(state.drawer?.kind==='task')await showTask(state.drawer.id,false);
   return true;
  } catch(e) {
   panelRefreshNotice(e);
   return false;
  }
 })();
 refreshPromise=request;
 try{return await request;}finally{if(refreshPromise===request)refreshPromise=null;}
}
const renderedHtml=new WeakMap();
function setHtmlIfChanged(id, html) {
 const element=$(id);
 if(renderedHtml.get(element)!==html){ element.innerHTML=html; renderedHtml.set(element,html); }
}
function renderQuickFeishu() {
 const f=state.feishu; if(!f)return;
 const existing=state.connections.find(c=>c.id===f.connection_id);
 const pending=state.pending;
 const busy=pending.setup||pending.check||pending.pair;
 const active=Boolean(f.pairing_code&&Date.now()/1000<f.pairing_expires_at);
 const expired=Boolean(f.pairing_code&&!active);
 const candidate=f.pairing_candidate;
 if(!state.quickDirty){
  if($('quickAppId').value!==(f.app_id||''))$('quickAppId').value=f.app_id||'';
  $('quickSecret').value='';
  setHtmlIfChanged('quickProject','<option value="">'+(state.projects.length?'请选择 Codex 项目':'未找到 Codex 项目')+'</option>'+state.projects.map(p=>`<option value="${esc(p.id)}">${esc(p.name)}</option>`).join(''));
  $('quickProject').value=existing?.project_id||'';
 }
 $('quickSecret').placeholder=f.has_secret?'已验证并保存，留空即可':'从飞书开发者后台复制';
 $('quickAppId').disabled=pending.setup;
 $('quickSecret').disabled=pending.setup;
 $('quickProject').disabled=pending.setup;
 $('quickSetup').disabled=busy;
 $('quickSetup').textContent=pending.setup?'正在验证…':'验证并保存';
 const appState=pending.setup?'验证中':state.quickDirty?'待验证':f.has_secret&&existing?'已验证':'待配置';
 stepState('appStepState',appState,appState==='已验证'?'done':pending.setup||state.quickDirty?'active':'');
 const status=state.quickDirty?'当前输入尚未验证或保存。':!state.projects.length?'未找到 Codex 项目，请先在 Codex 创建或添加一个项目。':f.has_secret?`✓ 已验证应用 ${esc(f.app_id)}；${existing?'已连接 Codex 项目 '+esc(existing.project_name):'请选择项目'}`:'等待填写应用凭据并选择项目。';
 setHtmlIfChanged('quickStatus',status);
 $('quickCheck').disabled=!f.has_secret||state.quickDirty||busy;
 $('quickCheck').textContent=pending.check?'检查中…':'检查机器人状态';
 $('quickBotStatus').textContent=state.quickDirty?'先验证并保存当前输入，再检查机器人状态。':f.bot_ready?`✓ 机器人 ${f.bot_name||f.bot_open_id} 已识别；接收事件仍需通过实际配对消息验证。`:f.has_secret?'尚未确认机器人已启用。完成飞书后台设置后点击“检查机器人状态”。':'先验证并保存应用凭据。';
 stepState('botStepState',pending.check?'检查中':state.quickDirty?'等待保存':f.bot_ready?'已识别机器人':'待检查',!state.quickDirty&&f.bot_ready?'done':pending.check?'active':'');
 $('quickPair').disabled=!f.bot_ready||!f.bot_open_id||!f.connection_id||state.quickDirty||busy;
 $('quickPair').textContent=pending.pair?'处理中…':active||expired?'重新生成配对码':'生成配对码并启动接收';
 const pairState=pending.pair?'处理中':state.quickDirty?'等待保存':candidate&&active?'待确认':active?'等待消息':expired?'已过期':((f.allowed_open_ids||[]).length||(f.allowed_chat_ids||[]).length)?'已绑定':'待配对';
 stepState('pairStepState',pairState,pairState==='已绑定'?'done':pairState==='已过期'?'error':active||pending.pair?'active':'');
 if(candidate&&active){
  setHtmlIfChanged('quickPairStatus',`✓ 收到配对消息：用户 <code>${esc(candidate.sender_id)}</code>${candidate.chat_type==='group'?`，群 <code>${esc(candidate.chat_id)}</code>（确认后全群成员可用，同时允许此用户私聊）`:'，私聊'}。<br><button class="btn primary" id="quickConfirmPair" type="button" style="margin-top:8px" ${pending.pair?'disabled':''}>${pending.pair?'绑定中…':'确认授权'}</button>`);
 }else if(active){
  const minutes=Math.max(1,Math.ceil((f.pairing_expires_at-Date.now()/1000)/60));
  setHtmlIfChanged('quickPairStatus',`向机器人发送：<strong style="font-size:17px;letter-spacing:.08em;color:var(--text)">${esc(f.pairing_code)}</strong><br>等待配对消息，约 ${minutes} 分钟后过期。${f.runtime?'当前状态：'+esc(f.runtime):''}`);
 }else if(expired){
  setHtmlIfChanged('quickPairStatus','配对码已过期。点击“重新生成配对码”后，再向机器人发送新码。');
 }else if((f.allowed_open_ids||[]).length||(f.allowed_chat_ids||[]).length){
  setHtmlIfChanged('quickPairStatus',`✓ 已授权 ${(f.allowed_chat_ids||[]).length} 个群，群内所有成员均可 @机器人创建任务；私聊允许 ${(f.allowed_open_ids||[]).length} 位用户。已有任务仅发起人可继续。`);
 }else{
  setHtmlIfChanged('quickPairStatus','等待机器人就绪后生成配对码。');
 }
}
function renderFeishu() {
 const f=state.feishu; if(!f)return;
 const runtime=$('feishuRuntime');
 runtime.textContent=(f.runtime||'').startsWith('进程运行中')?'接收进程运行中':f.runtime||'未启动';
 runtime.title=f.runtime||'未启动';
 renderFeishuOverview();
 runtime.className='status '+(f.runtime==='已停用'||f.runtime==='配置错误'?'fail':'wait');
 renderQuickFeishu();
 $('advancedSave').textContent=state.pending.advanced?'保存中…':'保存飞书设置';
 if(!state.promptDirty)$('feishuPrompt').value=f.prompt_template||'';
 if(state.feishuDirty){validateFeishuPrompt();return;}
 if($('feishuAppId').value!==(f.app_id||''))$('feishuAppId').value=f.app_id||'';
 $('feishuSecret').value='';
 $('feishuSecretHint').textContent=f.has_secret?'已有密钥，留空则保留。':'尚未保存密钥。';
 setHtmlIfChanged('feishuConnection','<option value="">选择连接</option>'+state.connections.map(c=>`<option value="${esc(c.id)}">${esc(c.source)} → ${esc(c.project_name)}</option>`).join(''));
 $('feishuConnection').value=f.connection_id||'';
 $('feishuUsers').value=(f.allowed_open_ids||[]).join('\n');
 $('feishuChats').value=(f.allowed_chat_ids||[]).join('\n');
 $('feishuBotId').value=f.bot_open_id||'';
 if(!state.promptDirty)$('feishuPrompt').value=f.prompt_template||'';
 $('feishuEnabled').checked=!!f.enabled;
 validateFeishuPrompt();
}
async function quickSetup(){
 if(state.pending.setup)return;
 const body={app_id:$('quickAppId').value.trim(),app_secret:$('quickSecret').value.trim(),project_id:$('quickProject').value};
 const sameApp=body.app_id===state.feishu?.app_id;
 if(!body.app_id){feedback('quickSetupFeedback','请填写 App ID。','error');$('quickAppId').focus();return;}
 if(!body.app_secret&&!(sameApp&&state.feishu?.has_secret)){feedback('quickSetupFeedback','请填写这个应用的 App Secret。','error');$('quickSecret').focus();return;}
 if(!body.project_id){feedback('quickSetupFeedback',state.projects.length?'请选择 Codex 项目。':'先在 Codex 创建或添加一个项目。','error');$('quickProject').focus();return;}
 state.pending.setup=true;feedback('quickSetupFeedback','正在向飞书验证应用，并创建 Codex 连接…');renderQuickFeishu();
 try{
  state.feishu=await api('/api/feishu/setup',{method:'POST',body:JSON.stringify(body)});
  state.quickDirty=false;state.feishuDirty=false;
  const refreshed=await refresh(true);
  feedback('quickSetupFeedback',refreshed?'应用已验证，Codex 连接已创建。':'应用已保存，但面板数据暂时无法刷新，请点击顶部重试。',refreshed?'success':'error');
 }catch(e){feedback('quickSetupFeedback',e.message,'error');}
 finally{state.pending.setup=false;renderQuickFeishu();}
}
async function quickCheck(){
 if(state.pending.check||state.quickDirty)return;
 state.pending.check=true;feedback('quickCheckFeedback','正在查询飞书机器人状态…');renderQuickFeishu();
 try{
  state.feishu=await api('/api/feishu/check',{method:'POST',body:'{}'});
  renderFeishu();
  feedback('quickCheckFeedback',state.feishu.bot_ready?'已识别机器人。继续配对，以验证消息事件是否能到达本机。':'凭据有效，但机器人尚未启用或发布。完成飞书后台设置后再检查。',state.feishu.bot_ready?'success':'info');
 }catch(e){feedback('quickCheckFeedback',e.message,'error');}
 finally{state.pending.check=false;renderQuickFeishu();}
}
async function quickPair(action){
 if(state.pending.pair||state.quickDirty)return;
 state.pending.pair=true;feedback('quickPairFeedback',action==='start'?'正在生成配对码并启动接收…':'正在绑定此飞书身份…');renderQuickFeishu();
 try{
  state.feishu=await api('/api/feishu/pairing',{method:'POST',body:JSON.stringify({action})});
  renderFeishu();
  feedback('quickPairFeedback',action==='start'?'配对码已生成。请在飞书里发送上方新码。':'飞书身份已绑定。发送一条普通消息来验证任务投递。','success');
 }catch(e){feedback('quickPairFeedback',e.message,'error');}
 finally{state.pending.pair=false;renderQuickFeishu();}
}
function validateFeishuPrompt() {
 const template=$('feishuPrompt').value;
 let error='';
 if(template.split('{{message}}').length!==2)error='模板需恰好包含一次 {{message}}';
 else if(!template.trim())error='模板不能为空';
 const result=error?'':template.replace('{{message}}','请检查今天的项目进度');
 if(!error){
  const bytes=new TextEncoder().encode(JSON.stringify({message:result,request_id:'fs_'+'x'.repeat(48),task_id:'x'.repeat(100)})).length;
 }
 feedback('promptValidation',error,'error');
 $('feishuPrompt').setAttribute('aria-invalid',error?'true':'false');
 $('advancedSave').disabled=state.pending.advanced;
 $('savePrompt').disabled=!!error||!!state.pending.prompt;
 return !error;
}
const idLines = value => [...new Set(value.split(/\r?\n|,/).map(x=>x.trim()).filter(Boolean))];
async function saveFeishu(e) {
 e.preventDefault();
 if(state.pending.advanced)return;
 const body={app_id:$('feishuAppId').value.trim(),connection_id:$('feishuConnection').value,allowed_open_ids:idLines($('feishuUsers').value),allowed_chat_ids:idLines($('feishuChats').value),bot_open_id:$('feishuBotId').value.trim(),enabled:$('feishuEnabled').checked};
 if($('feishuSecret').value)body.app_secret=$('feishuSecret').value;
 state.pending.advanced=true;feedback('advancedFeedback','正在保存飞书设置…');renderFeishu();
 try{
  state.feishu=await api('/api/feishu',{method:'PATCH',body:JSON.stringify(body)});
  state.feishuDirty=false;renderFeishu();
  feedback('advancedFeedback','飞书设置已保存。','success');
 }catch(err){feedback('advancedFeedback',err.message,'error');}
 finally{state.pending.advanced=false;validateFeishuPrompt();$('advancedSave').textContent='保存飞书设置';}
}
function openOverlay(kind, heading, html) { if(state.drawer?.kind!==kind)feedback('drawerFeedback'); state.drawer={kind,id:state.drawer?.id}; $('drawerHeading').textContent=heading; setHtmlIfChanged('drawerBody',html); $('overlay').classList.add('show'); $('drawer').classList.add('show'); }
function closeDrawer(){ $('drawer').classList.remove('show'); state.drawer=null; if(!$('modal').classList.contains('show')) $('overlay').classList.remove('show'); }
const taskDetailFailures=new Map();
async function showTask(id,focus=true) {
 if(focus)feedback('drawerFeedback');
 try {
  const t=await api('/api/tasks/'+encodeURIComponent(id));
  if(!focus && state.drawer?.id!==id)return;
  const messages=t.messages.map(m=>`<div class="result-box" style="white-space:pre-wrap;margin:10px 0"><small>${timeText(m.created_at)}</small><p>${esc(m.content)}</p></div>`).join('');
  let action=conversationAction(t,true)+' '+stopAction(t,true);
  if(!t.archived && t.error_code==='project_unavailable')action+=` <button class="btn primary" data-repath="${esc(t.connection_id)}">重新选择项目</button>`;
  if(!t.archived && t.approval)action+=`<div class="cred"><p>${esc(t.approval.detail)}</p><button class="btn primary" data-approval="${esc(t.approval.id)}" data-decision="accept" ${state.pending.approval?'disabled':''}>允许此操作</button> <button class="btn" data-approval="${esc(t.approval.id)}" data-decision="decline" ${state.pending.approval?'disabled':''}>拒绝</button></div>`;
  const collaboration=(t.collaboration?`<section class="detail-section"><h3>协作任务 · ${esc(t.collaboration.name)}</h3><button class="mini-link" data-task="${esc(t.collaboration.parent_task_id)}">查看委托任务</button><p class="config-help">结果交回委托助手，由最初接待你的助手统一回复。</p></section>`:'')+(t.children?.length?`<section class="detail-section"><h3>分配给其他助手的任务</h3>${t.children.map(c=>`<p><button class="mini-link" data-task="${esc(c.id)}">${esc(c.name)}</button> · ${esc(taskStatus(c))}</p>`).join('')}</section>`:'');
  const html=`<div class="meta-row">${taskWho(t)}</div><h2 class="detail-title detail-request">${esc(taskWhat(t))}</h2><div class="detail-grid"><div class="detail-item"><label>谁发起</label><strong>${esc(t.requester||'未记录')}</strong></div><div class="detail-item"><label>交给</label><strong>${esc(t.source_label||t.assistant_name||t.source)}</strong></div><div class="detail-item"><label>状态</label><strong>${esc(taskStatus(t))}</strong></div><div class="detail-item"><label>执行工具</label><strong>${t.execution_backend==='claude'?'Claude Code CLI':t.execution_backend==='gemini'?'agy CLI':'Codex CLI · GPT'}</strong></div><div class="detail-item" style="grid-column:1/-1"><label>时间</label><strong>${taskWhen(t)}</strong></div></div>${t.archived?'<p class="config-help">这是改版前的历史记录，仅供查看。新任务请从飞书发送一条新消息，将按当前 Prompt 执行。</p>':''}${collaboration}<section class="detail-section"><h3>任务回复</h3><div class="result-box" style="white-space:pre-wrap">${esc(t.result||'尚无回复。')}</div><div style="margin-top:12px">${action}</div></section><details class="detail-section"><summary>任务消息记录</summary>${messages}</details>`;
  openOverlay('task','任务详情',html);state.drawer={kind:'task',id};
  const prior=taskDetailFailures.get(id);
  if(prior&&$('drawerFeedback').dataset.pollTask===id){
   feedback('drawerFeedback','任务详情更新已恢复。上次刷新失败：'+prior,'info');
  }
 }catch(e){
  if(!focus&&state.drawer?.id!==id)return;
  taskDetailFailures.set(id,e.message);
  if(focus){openOverlay('task','任务详情','<p class="config-help">任务详情暂不可读，正在自动重试。任务本身不会因此停止。</p>');state.drawer={kind:'task',id};}
  feedback('drawerFeedback','任务详情暂时无法更新：'+e.message+'。已保留原内容，正在自动重试。','error');
  $('drawerFeedback').dataset.pollTask=id;
 }
}
function connectionText(c) { return `请通过这个连接发送任务：\n连接：${c.source} → ${c.project_name}\n执行工具：${c.execution_backend==='claude'?'Claude Code CLI':c.execution_backend==='gemini'?'agy CLI':'Codex CLI · GPT'}\n接口：${c.endpoint}\n密钥：${c.api_key}\n\n新任务：POST 接口，Authorization: Bearer <密钥>，Content-Type: application/json，JSON: {"message":"任务内容","request_id":"唯一请求编号"}。\n继续同一个任务：在 JSON 中加上返回的 task_id；每条新消息使用新的 request_id。\n查询状态：GET ${c.endpoint}/<task_id>，使用同一密钥。`; }
function legacyCopy(text) {
 const field=document.createElement('textarea');
 field.value=text;
 field.setAttribute('readonly','');
 field.style.cssText='position:fixed;left:-9999px;top:0;opacity:0';
 document.body.appendChild(field);
 field.focus(); field.select();
 try { return typeof document.execCommand==='function' && document.execCommand('copy'); }
 catch { return false; }
 finally { field.remove(); }
}
async function writeText(text) {
 if(navigator.clipboard?.writeText) {
  try { await navigator.clipboard.writeText(text); return true; }
  catch { /* Some browsers expose the API but deny this origin. */ }
 }
 return legacyCopy(text);
}
function showManualCopy(text) {
 openOverlay('copy','复制连接信息','<p style="font-size:13px;line-height:1.6;margin:0 0 12px">浏览器阻止了自动复制。下方内容已选中，请按 ⌘C（或 Ctrl+C）复制。</p><textarea id="manualCopyText" class="input" readonly aria-label="连接信息" style="height:280px;resize:vertical;line-height:1.5"></textarea>');
 const field=$('manualCopyText');
 field.value=text;
 if($('modal').classList.contains('show')) closeModal();
 field.focus(); field.select();
}
async function copyConnection(id) {
 try {
  const c=await api('/api/connections/'+encodeURIComponent(id));
  const text=connectionText(c);
  if(await writeText(text)) toast('连接信息已复制');
  else showManualCopy(text);
 } catch(e) { toast(e.message); }
}
async function showSettings(id, revealRepair=false) { feedback('drawerFeedback'); try { const c=await api('/api/connections/'+encodeURIComponent(id)); if(c.deleted_at){openOverlay('settings','连接设置',`<h2 class="detail-title">${esc(c.source)} → ${esc(c.project_name)}</h2><p class="config-help">这个连接已删除，历史任务仍可查看。</p><button class="btn" data-restore-connection="${esc(id)}">恢复连接</button>`);state.drawer={kind:'settings',id};return;} const project=state.projects.find(p=>p.id===c.project_id); const html=`<div class="meta-row" style="margin-bottom:12px">连接设置</div><h2 class="detail-title">${esc(c.source)} → ${esc(c.project_name)}</h2><div class="detail-grid"><div class="detail-item"><label>状态</label><strong>${esc(taskStatus(c))}</strong></div><div class="detail-item"><label>创建时间</label><strong>${timeText(c.created_at)}</strong></div></div><button class="btn" data-copy="${esc(id)}">复制连接信息</button> <button class="btn ghost" data-toggle="${esc(id)}">${c.status==='已停用'?'重新启用':'停用连接'}</button><div class="detail-section hidden" id="projectRepair"><h3>重新选择项目位置</h3><p style="font-size:12px;color:var(--muted)">项目文件夹移动后，在这里填入它的新位置。</p><input class="input" id="projectPath" value="${esc(project?.path||'')}" aria-label="项目文件夹位置"><button class="btn" style="margin-top:10px" data-save-path="${esc(c.project_id)}">保存项目位置</button></div><div class="detail-section"><button class="mini-link" id="showTechnical">查看技术信息</button><div class="cred hidden" id="technicalDetails"><div class="cred-label">接口地址</div><div class="cred-value" style="white-space:normal;word-break:break-all">${esc(c.endpoint)}</div><div class="cred-label" style="margin-top:12px">密钥</div><div class="cred-value" style="white-space:normal;word-break:break-all">${esc(c.api_key)}</div><div class="cred-label" style="margin-top:12px">Codex 项目标识</div><div class="cred-value">${esc(c.project_id)}</div></div></div>`; openOverlay('settings','连接设置',html); state.drawer={kind:'settings',id}; if(revealRepair) $('projectRepair').classList.remove('hidden'); } catch(e){toast(e.message);} }
function updateRoute() { const source=$('sourceName').value.trim()||'任务来源'; const project=state.projects.find(p=>p.id===$('projectSelect').value); $('routePreview').textContent=`${source} → ${project?.name||'Codex 项目'}`; }
async function openNewConnection() {
 try{state.projects=await api('/api/projects');}catch(e){toast(e.message);return;}
 state.newConnection=null;
 $('sourceName').value='';
 setHtmlIfChanged('projectSelect',state.projects.length?state.projects.map(p=>`<option value="${esc(p.id)}">${esc(p.name)}</option>`).join(''):'<option value="">未找到 Codex 项目</option>');
 $('step1').classList.remove('hidden');$('step2').classList.add('hidden');$('stepBar2').classList.remove('active');
 $('backBtn').style.visibility='hidden';$('nextBtn').textContent='创建连接';$('nextBtn').disabled=false;$('cancelBtn').textContent='取消';
 $('newTechnical').classList.add('hidden');feedback('connectionFeedback');updateRoute();
 $('overlay').classList.add('show');$('modal').classList.add('show');$('sourceName').focus();
}
function closeModal(){ if(state.pending.connection)return; $('modal').classList.remove('show'); if(!$('drawer').classList.contains('show')) $('overlay').classList.remove('show'); }
async function nextStep(){
 if(state.pending.connection)return;
 if(state.newConnection){closeModal();switchPage('connections');return;}
 const source=$('sourceName').value.trim(), projectId=$('projectSelect').value;
 if(!source||source.length>60){feedback('connectionFeedback','任务来源需为 1 到 60 个字。','error');$('sourceName').focus();return;}
 if(!projectId){feedback('connectionFeedback','先选择一个 Codex 项目。','error');$('projectSelect').focus();return;}
 state.pending.connection=true;$('nextBtn').disabled=true;$('nextBtn').textContent='创建中…';$('cancelBtn').disabled=true;
 feedback('connectionFeedback','正在创建连接…');
 try{
  const c=await api('/api/connections',{method:'POST',body:JSON.stringify({source,project_id:projectId})});
  state.newConnection=c;
  $('step1').classList.add('hidden');$('step2').classList.remove('hidden');$('stepBar2').classList.add('active');
  $('finalRoute').textContent=`${c.source} → ${c.project_name}`;
  $('backBtn').style.visibility='hidden';$('nextBtn').textContent='稍后设置';$('cancelBtn').textContent='关闭';
  await refresh(true);
 }catch(e){feedback('connectionFeedback',e.message,'error');}
 finally{state.pending.connection=false;$('nextBtn').disabled=false;$('cancelBtn').disabled=false;if(!state.newConnection)$('nextBtn').textContent='创建连接';}
}
document.addEventListener('click',async e=>{ const target=e.target.closest('button,[data-task],a'); if(!target)return; if(target.id==='quickConfirmPair')return quickPair('confirm'); if(target.dataset.page) return switchPage(target.dataset.page); if(target.dataset.openConversation){target.disabled=true;const label=target.textContent;target.textContent='正在打开…';try{await api('/api/tasks/'+encodeURIComponent(target.dataset.openConversation)+'/open-conversation',{method:'POST',body:'{}'});toast('对话已在终端打开');}catch(err){toast(err.message);}finally{target.disabled=false;target.textContent=label;}return;} if(target.dataset.stopTask){const sid=target.dataset.stopTask;if(state.stopConfirm!==sid){state.stopConfirm=sid;clearTimeout(state.stopConfirmTimer);state.stopConfirmTimer=setTimeout(()=>{if(state.stopConfirm===sid){state.stopConfirm=null;renderTasks();if(state.drawer?.kind==='task')showTask(state.drawer.id,false);}},5000);renderTasks();if(state.drawer?.kind==='task')await showTask(state.drawer.id,false);return;}state.stopConfirm=null;target.disabled=true;target.textContent='正在停止…';try{await api('/api/tasks/'+encodeURIComponent(target.dataset.stopTask)+'/stop',{method:'POST',body:'{}'});toast('任务已停止');await refresh(true);}catch(err){toast(err.message);target.disabled=false;target.textContent='停止';}return;} if(target.dataset.task) return showTask(target.dataset.task); if(target.dataset.approval){ if(state.pending.approval)return; const taskId=state.drawer?.id; state.pending.approval=true; document.querySelectorAll('#drawerBody [data-approval]').forEach(button=>button.disabled=true); feedback('drawerFeedback','正在提交决定…'); try{await api('/api/approvals/'+encodeURIComponent(target.dataset.approval),{method:'POST',body:JSON.stringify({decision:target.dataset.decision})}); state.pending.approval=false; await showTask(taskId,false); feedback('drawerFeedback','决定已提交，任务状态已更新。','success');}catch(err){state.pending.approval=false; document.querySelectorAll('#drawerBody [data-approval]').forEach(button=>button.disabled=false); feedback('drawerFeedback',err.message,'error');} return; } if(target.dataset.copy) return copyConnection(target.dataset.copy); if(target.dataset.repath) return showSettings(target.dataset.repath,true); if(target.dataset.settings) return showSettings(target.dataset.settings); if(target.dataset.toggle){ try{const c=state.connections.find(x=>x.id===target.dataset.toggle); await api('/api/connections/'+encodeURIComponent(c.id),{method:'PATCH',body:JSON.stringify({status:c.status==='已停用'?'待验证':'已停用'})}); await refresh(); await showSettings(c.id); toast('连接设置已更新');}catch(err){toast(err.message);} return;} if(target.dataset.savePath){try{await api('/api/projects/'+encodeURIComponent(target.dataset.savePath),{method:'PATCH',body:JSON.stringify({path:$('projectPath').value})}); await refresh(); toast('项目位置已更新');}catch(err){toast(err.message);}return;} if(target.id==='showTechnical'){ $('technicalDetails').classList.toggle('hidden'); return $('projectRepair').classList.toggle('hidden'); } });
document.addEventListener('click',async e=>{
 const button=e.target.closest('[data-remove-connection],[data-cancel-remove-connection],[data-confirm-remove-connection],[data-restore-connection]');
 if(!button||state.connectionChangeBusy)return;
 if(button.dataset.removeConnection){state.connectionToRemove=button.dataset.removeConnection;renderConnections();return;}
 if(button.dataset.cancelRemoveConnection){state.connectionToRemove=null;renderConnections();return;}
 const id=button.dataset.confirmRemoveConnection||button.dataset.restoreConnection;
 const restoring=!!button.dataset.restoreConnection;
 state.connectionChangeBusy=true;button.disabled=true;
 try{
  await api('/api/connections/'+encodeURIComponent(id)+(restoring?'/restore':'/remove'),{method:'POST',body:'{}'});
  state.connectionToRemove=null;
  await refresh(true);
  if(restoring&&state.drawer?.kind==='settings'&&state.drawer.id===id)closeDrawer();
  toast(restoring?'连接已恢复':'连接已删除，历史任务已保留');
 }catch(err){toast(err.message);}
 finally{state.connectionChangeBusy=false;renderConnections();}
});
$('primaryAction').onclick=openNewConnection; $('firstConnect').onclick=()=>switchPage('feishu'); $('firstOtherConnect').onclick=()=>{switchPage('connections');openNewConnection();}; $('closeDrawer').onclick=closeDrawer; $('closeModal').onclick=closeModal; $('cancelBtn').onclick=closeModal; $('overlay').onclick=()=>{closeDrawer();closeModal();}; $('nextBtn').onclick=nextStep; $('backBtn').onclick=()=>{}; $('sourceName').oninput=()=>{updateRoute();feedback('connectionFeedback');}; $('projectSelect').onchange=()=>{updateRoute();feedback('connectionFeedback');}; $('copyNew').onclick=()=>copyConnection(state.newConnection.id); $('showNewTechnical').onclick=async()=>{const c=await api('/api/connections/'+encodeURIComponent(state.newConnection.id)); $('newTechnical').innerHTML=`<div class="cred-label">接口地址</div><div class="cred-value" style="white-space:normal">${esc(c.endpoint)}</div><div class="cred-label" style="margin-top:12px">密钥</div><div class="cred-value" style="white-space:normal;word-break:break-all">${esc(c.api_key)}</div>`; $('newTechnical').classList.toggle('hidden');}; $('historyToggle').onclick=()=>{state.history=!state.history;renderTasks();}; $('taskTabs').onclick=e=>{const b=e.target.closest('button[data-view]');if(!b)return;state.taskView=b.dataset.view;renderTasks();}; $('cliFilter').onchange=e=>{state.cliFilter=e.target.value;renderTasks();}; document.addEventListener('keydown',e=>{if(e.key==='Escape'){closeDrawer();closeModal();}});
$('feishuForm').addEventListener('submit',saveFeishu);
$('feishuForm').addEventListener('input',e=>{state.feishuDirty=true;feedback('advancedFeedback');validateFeishuPrompt();});
const markQuickDirty=()=>{state.quickDirty=true;feedback('quickSetupFeedback');feedback('quickCheckFeedback');feedback('quickPairFeedback');renderQuickFeishu();};
$('quickAppId').addEventListener('input',markQuickDirty);
$('quickSecret').addEventListener('input',markQuickDirty);
$('quickProject').addEventListener('change',markQuickDirty);
$('quickSetup').onclick=quickSetup;
$('quickCheck').onclick=quickCheck;
$('quickPair').onclick=()=>quickPair('start');
$('retryRefresh').onclick=async()=>{const button=$('retryRefresh');if(button.disabled)return;button.disabled=true;button.textContent='重试中…';try{await refresh(true);}finally{button.disabled=false;button.textContent='重试';}};
switchPage(state.page);refresh();setInterval(refresh,3000);
$('startupNotice').hidden=true;
$('panelRoot').hidden=false;

$('promptForm').addEventListener('input',e=>{state.promptDirty=true;feedback('promptFeedback');validateFeishuPrompt();});
$('promptForm').addEventListener('submit',async e=>{
 e.preventDefault();if(state.pending.prompt||!validateFeishuPrompt())return;
 state.pending.prompt=true;$('savePrompt').disabled=true;$('savePrompt').textContent='保存中…';
 try{await api('/api/feishu',{method:'PATCH',body:JSON.stringify({prompt_template:$('feishuPrompt').value})});state.promptDirty=false;await refresh(true);feedback('promptFeedback','已保存。之后收到的新消息使用这个 Prompt。','success');}
 catch(err){feedback('promptFeedback',err.message,'error');}
 finally{state.pending.prompt=false;$('savePrompt').disabled=false;$('savePrompt').textContent='保存 Prompt';}
});

// Presentation only: disclosure state never writes connection settings.
function renderFeishuOverview() {
 const f=state.feishu;if(!f)return;
 const connection=state.connections.find(c=>c.id===f.connection_id);
 const configured=!!(f.has_secret && f.bot_ready && connection && (f.allowed_open_ids?.length || f.allowed_chat_ids?.length));
 const pairing=!!(f.pairing_code && f.pairing_expires_at>Date.now()/1000);
 $('feishuOverviewTitle').textContent=configured?(f.bot_name||'飞书机器人')+' → '+connection.project_name:'完成飞书接入';
 $('feishuOverviewSummary').textContent=configured?
  `已配置 · ${f.allowed_chat_ids?.length||0} 个群（全员可用） · ${f.allowed_open_ids?.length||0} 位私聊用户。${f.enabled?'在飞书发送消息，在任务页查看结果。':'接收已停用，可在高级设置中启用。'}`:
  '展开连接与配对设置，完成应用接入后即可接收任务。';
 $('feishuPage').classList.toggle('needs-setup',!configured);
 $('connectionDetailsHint').textContent=pairing?'正在配对':configured?'已配置，按需展开':'需要配置';
 const disclosureKey=[configured,pairing,!!f.pairing_candidate].join(':');
 if(state.feishuDisclosureKey!==disclosureKey){
  $('connectionDetails').open=!configured||pairing;
  state.feishuDisclosureKey=disclosureKey;
 }
}

function concurrencyHtml(c){
 const rows=c.backends.map(b=>`<div class="concurrency-row"><div class="project-info"><strong>${esc(b.name)}</strong><span>正在执行 ${b.active} 个</span></div><div class="concurrency-stepper"><button class="btn" type="button" data-conc-step="-1" data-backend="${esc(b.id)}" aria-label="减少 ${esc(b.name)} 并发">−</button><input class="input" type="number" min="1" max="${c.max}" step="1" id="conc_${esc(b.id)}" value="${b.limit}" aria-label="${esc(b.name)} 最多同时执行"><button class="btn" type="button" data-conc-step="1" data-backend="${esc(b.id)}" aria-label="增加 ${esc(b.name)} 并发">+</button></div></div>`).join('');
 return `<h2 class="detail-title">并发设置</h2><p class="config-help">分别设置每个执行工具能同时跑几个主任务。群聊等主任务有空位再开始。私聊不占用名额。${c.child_tasks_unlimited ? '助手之间的协作子任务不限并发，也不占这里的名额。' : '助手之间的协作子任务另有名额，不占用这里的数量。'}</p><div class="concurrency-list">${rows}</div><p class="config-help">范围 1–${c.max}。调小不会中断正在执行的任务，只影响之后开始的任务。</p><button class="btn primary" type="button" id="saveConcurrency">保存</button>`;
}
async function showConcurrency(){
 feedback('drawerFeedback');
 try{const c=await api('/api/concurrency');state.concurrency=c;openOverlay('concurrency','并发设置',concurrencyHtml(c));}catch(e){toast(e.message);}
}
async function saveConcurrency(){
 const c=state.concurrency;if(!c)return;const limits={};
 for(const b of c.backends){const v=Number($('conc_'+b.id).value);if(!Number.isInteger(v)||v<1||v>c.max)return feedback('drawerFeedback',`${b.name} 的并发数需为 1 到 ${c.max} 之间的整数`,'error');limits[b.id]=v;}
 const button=$('saveConcurrency');button.disabled=true;feedback('drawerFeedback','正在保存…');
 try{state.concurrency=await api('/api/concurrency',{method:'POST',body:JSON.stringify({limits})});openOverlay('concurrency','并发设置',concurrencyHtml(state.concurrency));feedback('drawerFeedback','已保存，新的并发数立即生效。','success');}
 catch(e){feedback('drawerFeedback',e.message,'error');}finally{const b=$('saveConcurrency');if(b)b.disabled=false;}
}
$('concurrencyAction').onclick=showConcurrency;
// Local patch: backup Claude token (claude setup-token) used when the browser login expires or fails.
function fmtDate(ts){if(!ts)return '未知';const d=new Date(ts*1000);return d.toLocaleDateString('zh-CN',{year:'numeric',month:'2-digit',day:'2-digit'})+' '+d.toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit'});}
function claudeAuthHtml(a){
 const l=a.login,t=a.token,now=Date.now()/1000;
 const loginText=!l.checked?'暂时无法读取登录状态':(!l.logged_in?'未登录':(l.usable?`已登录，到期 ${fmtDate(l.expires_at)}`:`已过期或刚刚登录失败（到期 ${fmtDate(l.expires_at)}）`));
 const tokenDays=t.expires_at?Math.floor((t.expires_at-now)/86400):null;
 const tokenText=!t.configured?'未设置':(tokenDays!==null&&tokenDays<0?`已设置，按保存时间估算已过期（${fmtDate(t.expires_at)}）`:`已设置，预计 ${fmtDate(t.expires_at)} 到期${tokenDays!==null&&tokenDays<30?`（还剩 ${tokenDays} 天，请尽快更新）`:''}`);
 const using=a.using_token?'<p class="inline-feedback error">现在正在使用备用 Token 运行。终端执行 <code>claude auth login</code> 重新登录后会自动切回。</p>':'<p class="config-help">现在使用浏览器登录运行。</p>';
 return `<h2 class="detail-title">Claude 登录</h2><p class="config-help">平时使用浏览器登录（<code>claude auth login</code>）。登录到期、未登录或执行时认证失败，Claude 任务会自动改用这里的备用 Token，并把认证失败的那次任务用 Token 重跑一次。备用 Token 不支持 Claude.ai 连接器（如 Claude Docs），其他功能不受影响。</p>
 <div class="concurrency-list"><div class="concurrency-row"><div class="project-info"><strong>浏览器登录</strong><span>${esc(loginText)}</span></div></div><div class="concurrency-row"><div class="project-info"><strong>备用 Token</strong><span>${esc(tokenText)}</span></div></div></div>${using}
 <label for="claudeTokenInput">${t.configured?'更换备用 Token':'设置备用 Token'}</label><input class="input" id="claudeTokenInput" type="password" autocomplete="off" spellcheck="false" placeholder="粘贴 claude setup-token 输出的 sk-ant-… Token">
 <p class="config-help">在终端运行 <code>claude setup-token</code>，按提示授权后复制输出的 Token 粘贴到这里。Token 只保存在本机（仅你的账户可读），不会显示、导出或写进配置包。有效期约 1 年。</p>
 <button class="btn primary" type="button" id="saveClaudeToken">保存</button>${t.configured?' <button class="btn" type="button" id="clearClaudeToken">删除备用 Token</button>':''}`;
}
async function showClaudeAuth(){
 feedback('drawerFeedback');
 try{const a=await api('/api/claude-auth');openOverlay('claudeAuth','Claude 登录',claudeAuthHtml(a));}catch(e){toast(e.message);}
}
async function saveClaudeAuth(body,okText){
 feedback('drawerFeedback','正在保存…');
 try{const a=await api('/api/claude-auth',{method:'POST',body:JSON.stringify(body)});openOverlay('claudeAuth','Claude 登录',claudeAuthHtml(a));feedback('drawerFeedback',okText,'success');}
 catch(e){feedback('drawerFeedback',e.message,'error');}
}
$('claudeAuthAction').onclick=showClaudeAuth;
document.addEventListener('click',e=>{const t=e.target.closest('button');if(!t)return;
 if(t.id==='saveClaudeToken'){const v=$('claudeTokenInput').value.trim();if(!v)return feedback('drawerFeedback','请先粘贴 Token','error');$('claudeTokenInput').value='';return saveClaudeAuth({token:v},'已保存。登录失效时会自动使用这个 Token。');}
 if(t.id==='clearClaudeToken'){if(!confirm('删除备用 Token？之后登录失效时 Claude 任务会直接失败。'))return;return saveClaudeAuth({clear:true},'已删除备用 Token。');}
});
document.addEventListener('click',e=>{const t=e.target.closest('button');if(!t)return;if(t.id==='saveConcurrency')return saveConcurrency();if(t.dataset.concStep){const input=$('conc_'+t.dataset.backend);const max=state.concurrency?.max||20;input.value=Math.min(max,Math.max(1,(Number(input.value)||1)+Number(t.dataset.concStep)));}});

$('stuckList')?.addEventListener('click',async e=>{
 const button=e.target.closest('[data-stuck-message]'); if(!button)return;
 if(!confirm('取消后这条消息不再处理，确定吗？'))return;
 button.disabled=true;
 try{await api('/api/stuck-messages/cancel',{method:'POST',body:JSON.stringify({app:button.dataset.stuckApp,message_id:button.dataset.stuckMessage})});toast('已取消这条消息');await refresh(true);}
 catch(err){toast(err.message);button.disabled=false;}
});
