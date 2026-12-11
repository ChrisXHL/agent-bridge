// Shared 「技能」 dialog: Feishu, WeChat and platform-plugin assistants bind skills
// to the assistant itself (not to a CLI). Usage:
//   SkillPicker.open({name, selected:[library names], save: async items => resultNames})
(function(){
 const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
 let dlg,state={items:[],checked:new Set(),save:null};
 function ensure(){
  if(dlg)return dlg;
  document.body.insertAdjacentHTML('beforeend',`<dialog id="skillsDialog" class="export-config-dialog skills-dialog" aria-labelledby="skillsTitle"><h3 id="skillsTitle">助手技能</h3><p id="skillsName"></p><p class="config-help">助手在任务里用过的技能会自动绑定，已勾选的就是绑定的技能。绑定后切换 Codex、Claude Code 或 agy 照样可用，导出配置时一起带走。也可以在这里手动勾选或取消。插件里的技能也在这里，按来源分组。</p><input class="input" id="skillsSearch" placeholder="搜索技能名称或说明" aria-label="搜索技能"><div id="skillsList" class="skills-list"></div><div id="skillsFeedback" class="inline-feedback hidden" role="status"></div><div class="account-name-actions"><button class="btn" id="cancelSkills" type="button">取消</button><button class="btn primary" id="saveSkills" type="button">保存</button></div></dialog>`);
  dlg=document.getElementById('skillsDialog');
  const $=id=>document.getElementById(id);
  $('skillsSearch').oninput=render;
  $('skillsList').addEventListener('change',e=>{const c=e.target.closest('input[data-skill-id]');if(!c)return;const id=c.dataset.skillId;if(c.checked)state.checked.add(id);else state.checked.delete(id);});
  $('cancelSkills').onclick=()=>dlg.close();
  $('saveSkills').onclick=async()=>{if(state.busy)return;state.busy=true;report('正在保存…');
   try{await state.save([...state.checked]);dlg.close();}catch(e){report(e.message||String(e),true);}finally{state.busy=false;}};
  return dlg;
 }
 function report(msg='',error=false){const n=document.getElementById('skillsFeedback');n.textContent=msg;n.className='inline-feedback'+(msg?(error?' error':' success'):' hidden');}
 function render(){
  const q=(document.getElementById('skillsSearch').value||'').trim().toLowerCase(),groups={};
  for(const s of state.items){if(q&&!(s.name+' '+s.description+' '+s.origin).toLowerCase().includes(q))continue;
   const key=s.in_library?'Bridge 助手技能库':s.origin;(groups[key]=groups[key]||[]).push(s);}
  const order=Object.keys(groups).sort((a,b)=>(b==='Bridge 助手技能库')-(a==='Bridge 助手技能库')||a.localeCompare(b,'zh'));
  document.getElementById('skillsList').innerHTML=order.map(g=>`<fieldset class="skills-group"><legend>${esc(g)}</legend>${groups[g].map(s=>{const id=s.in_library?s.name:s.path;return `<label class="check-label skill-choice"><input type="checkbox" data-skill-id="${esc(id)}" ${state.checked.has(id)?'checked':''}> <span><strong>${esc(s.name)}</strong><small>${esc(s.description||'')}</small></span></label>`;}).join('')}</fieldset>`).join('')||'<p class="config-help">本机没有找到技能。</p>';
 }
 async function open({name,selected,save}){
  ensure();state={items:[],checked:new Set(selected||[]),save};
  document.getElementById('skillsName').textContent=`${name}：勾选它要用的技能`;document.getElementById('skillsSearch').value='';
  document.getElementById('skillsList').innerHTML='';report('正在读取本机技能…');dlg.showModal();
  try{const r=await fetch('/api/skills',{headers:{'Accept':'application/json'}});const d=await r.json();
   if(!r.ok)throw new Error((d.error&&d.error.message)||d.message||'读取技能失败');state.items=d.skills||[];report();render();}
  catch(e){report(e.message||String(e),true);}
 }
 window.SkillPicker={open};
})();
