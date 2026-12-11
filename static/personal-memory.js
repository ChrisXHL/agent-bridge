/* Per-person memory with one assistant: view, correct, add, delete (local patch). */
(() => {
 const when=t=>{const d=new Date(t*1000);return `${d.getMonth()+1}/${d.getDate()} ${String(d.getHours()).padStart(2,'0')}:${String(d.getMinutes()).padStart(2,'0')}`;};
 const origin={history:'历史整理',auto:'自动整理',person:'本人修改',panel:'面板修改'};
 window.renderPersonalMemories=async function(host,ref){
  if(!host)return;
  const open=new Set();let editing=null,busy=false;
  const call=async body=>{busy=true;try{return await api('/api/feishu/apps/memories',{method:'POST',body:JSON.stringify({ref,...body})});}finally{busy=false;}};
  const draw=(data,error='')=>{
   const people=data?.people||[];
   host.innerHTML=`<div class="wx-group pm-box"><span class="wx-group-title">个人记忆</span>
    <p class="wx-note">每个人找这位助手干活时，助手会自动整理关于这个人的偏好和习惯，只在这个人的任务里带上。记错的可以在这里改或删，本人也可以在飞书里说「我的记忆」修改。说「记住」的内容是全员共用的规则，不在这里。</p>
    ${error?`<p class="inline-feedback error pm-msg">${esc(error)}</p>`:''}
    ${data&&!people.length?'<p class="wx-note">还没有人的个人记忆。有人找这位助手干完活后会自动出现。</p>':''}
    ${!data&&!error?'<p class="wx-note">正在读取…</p>':''}
    ${people.map(p=>`<details class="pm-person" data-user="${esc(p.user_open_id)}" ${open.has(p.user_open_id)?'open':''}>
     <summary><span>${esc(p.name)}</span><span class="pm-meta">${p.memories.length} 条 · ${when(p.updated_at)}</span></summary>
     <ul class="pm-list">${p.memories.map(m=>editing&&editing.id===m.id?`<li class="pm-item editing"><textarea class="pm-edit" rows="2">${esc(m.text)}</textarea><div class="pm-actions"><button class="btn primary pm-save" data-id="${m.id}">保存</button><button class="btn pm-cancel">取消</button></div></li>`
      :`<li class="pm-item"><div class="pm-text">${esc(m.text)}<span class="pm-meta">${origin[m.origin]||''} · ${when(m.updated_at)}</span></div><div class="pm-actions"><button class="wx-link pm-change" data-id="${m.id}">修改</button><button class="wx-link pm-remove" data-id="${m.id}">删除</button></div></li>`).join('')}
      ${editing&&editing.id==='new'&&editing.user===p.user_open_id?`<li class="pm-item editing"><textarea class="pm-edit" rows="2" placeholder="例如：喜欢先看结论，再看细节"></textarea><div class="pm-actions"><button class="btn primary pm-save" data-id="new">添加</button><button class="btn pm-cancel">取消</button></div></li>`
      :`<li class="pm-item pm-add-row"><button class="wx-link pm-add">＋ 添加一条</button></li>`}</ul></details>`).join('')}</div>`;
   host.querySelectorAll('.pm-person').forEach(el=>el.ontoggle=()=>{el.open?open.add(el.dataset.user):open.delete(el.dataset.user);});
   const user=el=>el.closest('.pm-person').dataset.user;
   const act=async(body,el)=>{if(busy)return;try{editing=null;draw(await call(body));}catch(e){draw(data,e.message);}};
   host.querySelectorAll('.pm-change').forEach(b=>b.onclick=()=>{editing={id:+b.dataset.id};draw(data);host.querySelector('.pm-edit')?.focus();});
   host.querySelectorAll('.pm-add').forEach(b=>b.onclick=()=>{editing={id:'new',user:user(b)};draw(data);host.querySelector('.pm-edit')?.focus();});
   host.querySelectorAll('.pm-cancel').forEach(b=>b.onclick=()=>{editing=null;draw(data);});
   host.querySelectorAll('.pm-remove').forEach(b=>b.onclick=()=>{if(confirm('删除这条记忆？之后这个人的任务不再带上它。'))act({action:'remove',user_open_id:user(b),id:+b.dataset.id});});
   host.querySelectorAll('.pm-save').forEach(b=>b.onclick=()=>{const text=b.closest('.pm-item').querySelector('.pm-edit').value.trim();if(!text)return;
    act(b.dataset.id==='new'?{action:'add',user_open_id:user(b),text}:{action:'replace',user_open_id:user(b),id:+b.dataset.id,text});});
  };
  draw(null);
  try{draw(await call({action:'list'}));}catch(e){draw(null,e.message);}
 };
})();
