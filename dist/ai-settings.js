/** Local connection settings. Saved credentials never travel back to the browser. */
export async function aiSettingsRequest(path, input, {signal, method} = {}) {
  let response;
  const resolvedMethod = method || (input === undefined ? 'GET' : 'POST');
  const hasBody = input !== undefined && resolvedMethod !== 'GET' && resolvedMethod !== 'DELETE';
  try {
    response = await fetch('/api/ai/'+path, {
      method: resolvedMethod,
      headers: {Accept:'application/json', ...(hasBody ? {'Content-Type':'application/json'} : {})},
      credentials:'same-origin', cache:'no-store', signal,
      ...(hasBody ? {body:JSON.stringify(input)} : {}),
    });
  } catch(error) {
    if(error.name === 'AbortError') throw error;
    throw new Error('暂时无法连接本地服务，请稍后重试。');
  }
  const body = await response.json().catch(()=>null);
  if(!response.ok) {
    const err = new Error(body?.error?.message || '设置暂时无法完成，请稍后重试。');
    err.code = body?.error?.code || `HTTP_${response.status}`;
    err.status = response.status;
    throw err;
  }
  if(!body || typeof body !== 'object') throw new Error('服务返回的数据无法识别。');
  return body;
}

export function initializeAiSettings({onSaved = ()=>{}} = {}) {
  const root=document.querySelector('#ai-settings'), trigger=root?.querySelector('#user-settings-button');
  if(!trigger) return;
  const panel=root.querySelector('#ai-settings-panel'), badge=panel.querySelector('#ai-settings-badge');
  const description=panel.querySelector('#ai-settings-description'), tabs=[...panel.querySelectorAll('[role=tab]')];
  let active=0, hoverTimer, leaveTimer, pointerInside=false;
  const builderProfile=createProfile('ai', '', '#ai-settings-form', {kind:'model'});
  const visionProfile=createProfile('ai-vision', 'vision/', '#ai-vision-settings-form', {
    kind:'vision', optional:true, clearable:true,
    getBuilderUrl:()=>builderProfile.getUrl(),
    builderHasKey:()=>builderProfile.hasKey(),
  });
  const imageProfile=createProfile('ai-image', 'image/', '#ai-image-settings-form', {kind:'image'});
  const profiles=[builderProfile, visionProfile, imageProfile];

  function visibleTabIndices() {
    return tabs.map((tab,index)=>tab.hidden?-1:index).filter(index=>index>=0);
  }
  function positionPanel() {
    if(panel.hidden) return;
    const rect=trigger.getBoundingClientRect(), viewport=window.visualViewport;
    const height=viewport?.height||innerHeight, offset=viewport?.offsetTop||0;
    const top=Math.min(Math.max(offset+12,rect.bottom+10),Math.max(offset+12,offset+height-180));
    // CSS also clamps during resize, before the next resize event is delivered.
    panel.style.left='auto';
    panel.style.right='clamp(12px, '+Math.max(12,innerWidth-rect.right)+'px, max(12px, calc(100vw - 412px)))';
    panel.style.top=top+'px';
    panel.style.maxHeight='min('+Math.max(120,offset+height-top-12)+'px, calc(100svh - '+top+'px - 12px))';
  }
  function updateBadge() {
    const current=profiles[active];
    if(current.authRequired) {badge.textContent='需登录';badge.dataset.ready='false';return;}
    if(current.optional) {
      badge.textContent=current.ready?'双模型':'单模型';
      badge.dataset.ready=String(current.ready);
      return;
    }
    badge.textContent=current.ready?'已配置':'待配置';
    badge.dataset.ready=String(current.ready);
  }
  function selectTab(index, {focus=false}={}) {
    if(tabs[index]?.hidden) index=visibleTabIndices()[0]??0;
    active=index;
    tabs.forEach((tab,i)=>{tab.setAttribute('aria-selected',String(i===index));tab.tabIndex=i===index?0:-1;});
    profiles.forEach((profile,i)=>profile.form.hidden=i!==index);
    description.textContent=index===0
      ?'根据参考图设计积木结构并检查模型。'
      :index===1
        ?'配置独立多模态视觉模型（路线 B），看图并评审积木渲染效果。'
        :'根据文字描述，或图片与修改想法，生成四视角参考图。';
    panel.scrollTop=0;updateBadge();positionPanel();profiles[index].load();
    if(focus) tabs[index].focus({preventScroll:true});
  }
  function createProfile(stem, apiPrefix, selector, {kind, optional=false, clearable=false, getBuilderUrl=null, builderHasKey=null}) {
    const form=panel.querySelector(selector), url=form.elements.baseUrl, key=form.elements.apiKey, model=form.elements.model;
    const customModel=form.querySelector('#'+stem+'-model-custom');
    const refresh=form.querySelector('#'+stem+'-models-refresh'), manualToggle=form.querySelector('#'+stem+'-models-manual');
    const save=form.querySelector('#'+stem+'-settings-save'), clearBtn=form.querySelector('#'+stem+'-clear');
    const footerHint=form.querySelector('#'+stem+'-footer-hint'), copyBuilderBtn=form.querySelector('#'+stem+'-copy-builder');
    const status=form.querySelector('#'+stem+'-settings-status');
    let loaded=false, loading=false, fetching=false, saving=false, hasApiKey=false, savedModel='', listValid=false, authRequired=false, manualMode=false;
    let modelsController=null;

    function message(text, type='') {status.textContent=text;status.dataset.type=type;}
    function activeModelValue() {
      return manualMode && customModel ? customModel.value.trim() : model.value;
    }
    function canReuseBuilderKey() {
      if(!getBuilderUrl || !builderHasKey) return false;
      const bUrl=(getBuilderUrl()||'').trim().replace(/\/+$/,'');
      const curUrl=url.value.trim().replace(/\/+$/,'');
      return !!bUrl && !!curUrl && bUrl===curUrl && builderHasKey();
    }
    function hasUsableKey() {
      return !!key.value.trim() || hasApiKey || canReuseBuilderKey();
    }
    function syncManualUi() {
      if(!customModel || !manualToggle) return;
      model.hidden=manualMode;
      model.required=!manualMode;
      customModel.hidden=!manualMode;
      customModel.required=manualMode;
      manualToggle.textContent=manualMode?'列表选择':'手动输入';
    }
    function controls() {
      const busy=loading||saving||authRequired;
      url.disabled=busy;key.disabled=busy;
      if(customModel) customModel.disabled=busy||fetching;
      model.disabled=busy||fetching||!listValid||manualMode;
      refresh.disabled=busy||fetching||!url.value.trim()||!hasUsableKey();
      if(manualToggle) manualToggle.disabled=busy||fetching;
      if(copyBuilderBtn) copyBuilderBtn.disabled=busy||!getBuilderUrl?.()?.trim();
      for(const btn of form.querySelectorAll('[data-preset-url]')) btn.disabled=busy;
      const currentVal=activeModelValue();
      const modelReady=manualMode ? (!!currentVal && hasUsableKey()) : (listValid && !!currentVal);
      save.disabled=busy||fetching||!url.value.trim()||!modelReady;
      if(clearBtn) {
        clearBtn.hidden=!savedModel;
        clearBtn.disabled=busy||fetching;
      }
      if(footerHint) footerHint.hidden=Boolean(clearBtn && !clearBtn.hidden);
      form.setAttribute('aria-busy',String(loading||saving||fetching));
    }
    function reset() {
      modelsController?.abort();modelsController=null;
      loaded=false;loading=false;fetching=false;saving=false;hasApiKey=false;savedModel='';listValid=false;authRequired=false;manualMode=false;
      url.value='';key.value='';
      if(customModel) customModel.value='';
      key.placeholder=kind==='image'?'输入生图 API Key':kind==='vision'?'同建模地址可留空复用':'输入 API Key';
      model.replaceChildren(new Option('先获取可用模型',''));
      refresh.textContent='获取模型';
      syncManualUi();
      message(
        kind==='image'
          ?'填写生图地址和密钥，获取可用模型。'
          :kind==='vision'
            ?'可选配置：留空则由建模模型直接识图。'
            :'填写服务地址和密钥，获取可用模型。'
      );
      controls();
    }
    function clearModels() {
      modelsController?.abort();modelsController=null;fetching=false;listValid=false;
      model.replaceChildren(new Option('先获取可用模型',''));refresh.textContent='获取模型';controls();
    }
    async function loadModels() {
      if(fetching||saving||!url.reportValidity()||!hasUsableKey()) return;
      const selected=activeModelValue()||savedModel;
      const controller=new AbortController();modelsController=controller;fetching=true;
      const timeout=setTimeout(()=>controller.abort('timeout'),35000);
      refresh.textContent='正在获取…';controls();message('正在从服务地址获取模型…');
      try {
        const result=await aiSettingsRequest(apiPrefix+'models',{baseUrl:url.value.trim(),apiKey:key.value.trim()},{signal:controller.signal});
        if(controller.signal.aborted) return;
        const ids=[...new Set((result.models||[]).map(item=>item.id).filter(id=>typeof id==='string'&&id))];
        if(!ids.length) throw new Error('此服务没有返回可用模型，可切换“手动输入”填写模型名称。');
        model.replaceChildren(new Option('请选择模型',''),...ids.map(id=>new Option(id,id)));
        if(ids.includes(selected)) model.value=selected;
        else if(ids.length===1) model.value=ids[0];
        listValid=true;
        if(manualMode) {manualMode=false;syncManualUi();}
        message('已获取 '+ids.length+' 个模型'+(model.value?'':'，请选择后保存')+'。','success');
      } catch(error) {
        if(!controller.signal.aborted) message(error.message,'error');
        else if(controller.signal.reason==='timeout') message('获取模型超时，请检查网络或切换“手动输入”。','error');
      } finally {
        clearTimeout(timeout);
        if(modelsController===controller) {modelsController=null;fetching=false;refresh.textContent='获取模型';controls();}
      }
    }
    async function load() {
      if(loaded||loading) return;
      loading=true;authRequired=false;controls();message('正在读取设置…');
      try {
        const current=await aiSettingsRequest(apiPrefix+'settings');
        url.value=current.baseUrl||'';hasApiKey=!!current.hasApiKey;savedModel=current.model||'';
        key.placeholder=hasApiKey
          ?(kind==='vision'?'已配置 · 留空复用密钥':'已保存 · 留空继续使用')
          :(kind==='image'?'输入生图 API Key':kind==='vision'?'同建模地址可留空复用':'输入 API Key');
        // Preserve the current model if the provider cannot list models right now.
        model.replaceChildren(new Option(savedModel||'先获取可用模型',savedModel));listValid=!!savedModel;
        if(customModel) customModel.value=savedModel;
        loaded=true;updateBadge();
      } catch(error) {
        if(error.status===401||error.code==='AUTH_REQUIRED') {
          authRequired=true;updateBadge();
          message('请先登录工作室通行证，再配置个人专属 AI 模型。');
        } else {
          message(error.message,'error');
        }
      }
      finally {loading=false;syncManualUi();controls();positionPanel();}
      if(loaded) {
        if(url.value && hasUsableKey() && (kind!=='vision' || savedModel)) await loadModels();
        else message(
          kind==='image'
            ?'填写独立的生图服务地址和密钥，获取模型。'
            :kind==='vision'
              ?'可选配置：填好地址和密钥后获取模型，或点“手动输入”直接填视觉模型名。'
              :'填写服务地址和密钥，获取可用模型。'
        );
      }
    }
    for(const field of [url,key]) field.addEventListener('input',()=>{
      if(manualMode) {
        controls();
        message('已开启手动输入，填好模型名称后可直接保存。');
        return;
      }
      clearModels();message('地址或密钥已更改，请重新获取模型或切换手动输入。');
    });
    for(const btn of form.querySelectorAll('[data-preset-url]')) {
      btn.addEventListener('click',()=>{
        url.value=btn.dataset.presetUrl||'';
        url.dispatchEvent(new Event('input',{bubbles:true}));
        message('已填入华为云 MaaS 地址，请填写 API Key 后获取模型或手动输入模型名。');
        key.focus();
      });
    }
    if(copyBuilderBtn && getBuilderUrl) {
      copyBuilderBtn.addEventListener('click',()=>{
        const bUrl=getBuilderUrl().trim();
        if(!bUrl) return;
        url.value=bUrl;
        url.dispatchEvent(new Event('input',{bubbles:true}));
        message('已复用建模服务地址，同地址可直接留空密钥。');
      });
    }
    if(manualToggle && customModel) {
      manualToggle.addEventListener('click',()=>{
        manualMode=!manualMode;
        if(manualMode && !customModel.value.trim()) customModel.value=model.value||savedModel||'';
        syncManualUi();
        controls();
        if(manualMode) {
          message('手动输入模式：直接填写模型名称或华为云推理服务 ID 即可保存。');
          customModel.focus();
        } else {
          message(listValid?'已切回列表选择。':'请点击“获取模型”拉取可用列表。');
        }
      });
      customModel.addEventListener('input',controls);
    }
    if(clearBtn && clearable) {
      clearBtn.addEventListener('click',async()=>{
        if(saving||fetching||loading) return;
        saving=true;controls();message('正在恢复单模型模式…');
        try {
          const result=await aiSettingsRequest(apiPrefix+'settings',undefined,{method:'DELETE'});
          url.value=result.baseUrl||'';savedModel=result.model||'';hasApiKey=!!result.hasApiKey;key.value='';
          if(customModel) customModel.value='';
          model.replaceChildren(new Option('先获取可用模型',''));listValid=false;manualMode=false;
          syncManualUi();updateBadge();
          message('已清空视觉模型，下次生成将使用单模型模式。','success');
          await onSaved({...result,kind});
        } catch(error) {message(error.message,'error');}
        finally {saving=false;controls();}
      });
    }
    model.addEventListener('change',controls);refresh.addEventListener('click',loadModels);
    form.addEventListener('submit',async event=>{
      event.preventDefault();
      const chosenModel=activeModelValue();
      const canSubmit=manualMode ? (!!chosenModel && hasUsableKey()) : (listValid && !!chosenModel);
      if(!canSubmit||saving||fetching||!form.reportValidity()) return;
      saving=true;controls();save.textContent='正在保存…';message('正在保存设置…');
      try {
        const result=await aiSettingsRequest(apiPrefix+'settings',{baseUrl:url.value.trim(),apiKey:key.value.trim(),model:chosenModel});
        url.value=result.baseUrl;savedModel=result.model;hasApiKey=!!result.hasApiKey;key.value='';
        if(customModel) customModel.value=savedModel;
        if(manualMode) {
          model.replaceChildren(new Option(savedModel,savedModel));
          model.value=savedModel;
          listValid=true;
        }
        key.placeholder=kind==='vision'?'已配置 · 留空复用密钥':'已保存 · 留空继续使用';
        updateBadge();
        message(
          kind==='image'
            ?'生图设置已保存，下次生成将先创建四视角参考图。'
            :kind==='vision'
              ?'视觉模型已保存，下次生成将启用路线 B 双模型协同。'
              :'设置已保存，下次生成将使用所选建模模型。',
          'success'
        );
        await onSaved({...result,kind});
      } catch(error) {message(error.message,'error');}
      finally {saving=false;save.textContent='保存设置';controls();}
    });
    syncManualUi();
    controls();
    return {
      form,load,reset,optional,
      getUrl:()=>url.value,
      hasKey:()=>!!key.value.trim()||hasApiKey,
      get ready(){return !!savedModel&&hasApiKey},
      get authRequired(){return authRequired},
      get saving(){return saving},
    };
  }
  function open() {
    clearTimeout(leaveTimer);clearTimeout(hoverTimer);
    panel.hidden=false;trigger.setAttribute('aria-expanded','true');positionPanel();profiles[active].load();
  }
  function close({restoreFocus=false}={}) {
    clearTimeout(hoverTimer);clearTimeout(leaveTimer);
    panel.hidden=true;trigger.setAttribute('aria-expanded','false');
    if(restoreFocus) trigger.focus({preventScroll:true});
  }
  tabs.forEach((tab,index)=>{
    tab.addEventListener('click',()=>selectTab(index));
    tab.addEventListener('keydown',event=>{
      if(!['ArrowLeft','ArrowRight','Home','End'].includes(event.key)) return;
      event.preventDefault();
      const visible=visibleTabIndices();
      if(!visible.length) return;
      const pos=visible.indexOf(index);
      const next=event.key==='Home'
        ?visible[0]
        :event.key==='End'
          ?visible[visible.length-1]
          :visible[(pos+(event.key==='ArrowRight'?1:-1)+visible.length)%visible.length];
      selectTab(next,{focus:true});
    });
  });
  root.addEventListener('pointerenter',event=>{
    if(event.pointerType==='touch') return;
    pointerInside=true;clearTimeout(leaveTimer);hoverTimer=setTimeout(open,120);
  });
  root.addEventListener('pointerleave',()=>{
    pointerInside=false;clearTimeout(hoverTimer);
    leaveTimer=setTimeout(()=>{if(!root.contains(document.activeElement)&&!profiles.some(p=>p.saving))close();},250);
  });
  trigger.addEventListener('click',()=>{if(panel.hidden)open();else close();});
  trigger.addEventListener('keydown',event=>{
    if(event.key==='ArrowDown'){event.preventDefault();open();tabs[active].focus();}
  });
  root.addEventListener('focusout',()=>{
    setTimeout(()=>{if(!pointerInside&&!root.contains(document.activeElement)&&!profiles.some(p=>p.saving))close();},0);
  });
  root.addEventListener('keydown',event=>event.stopPropagation());
  panel.querySelector('#ai-settings-close').addEventListener('click',()=>close({restoreFocus:true}));
  document.addEventListener('pointerdown',event=>{if(!root.contains(event.target))close();});
  document.addEventListener('keydown',event=>{
    if(!panel.hidden&&event.key==='Escape') {
      event.preventDefault();event.stopPropagation();close({restoreFocus:root.contains(document.activeElement)});
    }
  },true);
  window.addEventListener('resize',positionPanel);
  window.visualViewport?.addEventListener('resize',positionPanel);
  return {
    reset() {
      profiles.forEach(profile=>profile.reset());
      updateBadge();
    },
    setCapabilities(cap) {
      const imageTab=tabs[2];
      if(!imageTab) return;
      const hideImage=cap?.referenceImages?.featureDisabled===true;
      imageTab.hidden=hideImage;
      if(hideImage && active===2) selectTab(0);
    },
  };
}
