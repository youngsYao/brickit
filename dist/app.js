import { CATALOG, getCatalog, registerProjectParts, COLOR_OPTIONS, UNIT, findPart, loadExampleProject, BUILTIN_EXAMPLES, cloneProject, createPiece, inventoryFor, orderPieces, canPlace, resolveOriginalPieces } from './data.js';
import { library } from './works.js';
import { cameraIllustration, colorSwatch, rotationChoices } from './ui-art.js';
import { icon, updateIcon } from './icons.js';
import { generationApi } from './generation.js';
import { createPartsCatalog, fetchLDrawPart } from './parts-catalog.js';
import { initializeAiSettings } from './ai-settings.js?v=auth-1';
import { getStudioAccount, fetchStudioSession, logoutStudioAccount } from './account-state.js';

const $ = selector => document.querySelector(selector);
const $$ = selector => [...document.querySelectorAll(selector)];
const esc = value => String(value ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
const uid = () => `project-${globalThis.crypto?.randomUUID?.() || Date.now().toString(36) + Math.random().toString(36).slice(2)}`;
const categoryName = value => ({brick:'标准砖',plate:'薄板',tile:'光面板',slope:'斜坡与弧面',round:'圆形零件',technic:'科技零件',beam:'科技梁',connector:'连接件',decorative:'装饰零件',arch:'拱形零件'}[value] || value);
const state = {page:'create',exampleId:'songen-example',project:null,mode:'build',progress:0,playing:false,speed:300,selectedId:null,placementPart:null,placementColor:'#b91620',placementRotation:0,rotating:false,exploded:false,miniSearch:'',catalogSearch:'',catalogCategory:'all',catalogColor:'all',worksSearch:'',worksFilter:'all',projects:[],undo:[],redo:[],referenceImage:null,referenceName:'',camera:null,placementValid:true,initialized:false,busy:false};
let partsCatalog;
let engine,enginePromise,playTimer,toastTimer,draftTimer,writeQueue=Promise.resolve();
let previewVersion=0,projectOpenVersion=0,progressPreviewVersion=0;
const progressPreviewCache=new Map();
const generation={capabilities:null,job:null,starting:false,controller:null,disconnected:false,importing:false,pollFailures:0};
const activeJobKey='brickit-generation-job';
const activeStatuses=new Set(['queued','referencing','generating','validating','rendering']);
const generationStages=[['queued','等待开始'],['referencing','生成多视角参考图'],['generating','识别参考图与装配模型'],['validating','检查碰撞、悬空与连接'],['rendering','对照参考图并调整外观'],['completed','导入积木工作台']];
function generationActive(){return generation.starting||activeStatuses.has(generation.job?.status)}
function referenceImagesEnabled(){return generation.capabilities?.referenceImages?.enabled!==false}
function hasGenerationInput(){return !!state.referenceImage||(referenceImagesEnabled()&&!!$('#generation-prompt')?.value.trim())}
function modelSignature(pieces){return JSON.stringify([...pieces].sort((a,b)=>String(a.id).localeCompare(String(b.id))))}
function generationIsCurrent(){return !!state.project?.generation&&modelSignature(state.project.pieces)===modelSignature(state.project.originalPieces||[])}

function toast(message,type='success') {const t=$('#toast');if(!t)return;clearTimeout(toastTimer);t.innerHTML=icon(type==='error'?'warning-circle':'check-circle')+`<span>${esc(message)}</span>`;t.classList.add('show');t.dataset.type=type;t.hidden=false;toastTimer=setTimeout(()=>{t.classList.remove('show')},3500)}
function setBusy(value){state.busy=value;$$('[data-action="save"],[data-action="favorite"],[data-action="export-image"]').forEach(b=>b.disabled=value||!state.project||(b.dataset.action==='save'&&state.page!=='studio'));renderRestoreButtons();renderHistoryButtons()}
function colorName(hex){return COLOR_OPTIONS.find(c=>c.hex.toLowerCase()===String(hex).toLowerCase())?.name || hex}
function tint(hex,amount){let c=String(hex).replace('#','');if(c.length!==6)c='ba342b';const n=parseInt(c,16);const vals=[n>>16,(n>>8)&255,n&255].map(v=>Math.round(Math.min(255,Math.max(0,v+amount))));return '#'+vals.map(v=>v.toString(16).padStart(2,'0')).join('')}
function partSvg(part,color='#b91620') {
  const w=Number(part?.w)||2,d=Number(part?.d)||2,shape=part?.shape||'brick';
  const scale=Math.min(13,63/(w+d)),height=['plate','tile'].includes(shape)?5:shape==='connector'?8:12;
  const p=(x,z)=>[52+(x-z)*scale,30+(x+z)*scale*.46];
  const a=p(-w/2,-d/2),b=p(w/2,-d/2),c=p(w/2,d/2),e=p(-w/2,d/2);const low=v=>[v[0],v[1]+height];
  const poly=(points,fill)=>`<polygon points="${points.map(q=>q.join(',')).join(' ')}" fill="${fill}"/>`;
  let body='';
  if(shape==='round'||shape==='connector'){body=`<path d="M${52-w*scale*.67},30v${height}a${w*scale*.67} ${d*scale*.34} 0 0 0 ${w*scale*1.34},0V30" fill="${tint(color,-16)}"/><ellipse cx="52" cy="30" rx="${w*scale*.67}" ry="${d*scale*.34}" fill="${tint(color,25)}"/>`}
  else {body=poly([e,c,low(c),low(e)],color)+poly([c,b,low(b),low(c)],tint(color,-23))+poly([a,b,c,e],tint(color,24));if(shape==='slope')body+=poly([e,c,low(b),low(a)],tint(color,8))}
  if(part?.studs!==false&&shape!=='tile'&&shape!=='slope')for(let x=0;x<w;x++)for(let z=0;z<d;z++){const [sx,sy]=p(x-(w-1)/2,z-(d-1)/2);body+=`<ellipse cx="${sx}" cy="${sy-.5}" rx="${scale*.29}" ry="${scale*.16}" fill="${tint(color,-8)}"/><ellipse cx="${sx}" cy="${sy-2.2}" rx="${scale*.29}" ry="${scale*.16}" fill="${tint(color,30)}"/>`}
  return `<svg viewBox="0 0 104 76" role="img" aria-label="${esc(part?.name || w+' × '+d+' 积木')}">${body}</svg>`;
}
function validImage(src){return typeof src==='string'&&/^data:image\/(png|jpeg|webp|gif);base64,/.test(src)}
function thumbSrc(project){if(validImage(project?.thumbnail))return project.thumbnail;const example=BUILTIN_EXAMPLES.find(item=>item.id===(project?.exampleId||project?.rootId||project?.id));return example?.thumbnail||'./assets/brick-cube.svg'}
function setProgressPreview(src){const image=$('#progress-model-preview');if(!image)return;image.src=src||'./assets/brand-mark.svg';image.dataset.projectId=state.project?.id||'';image.dataset.preview=src?'model':'placeholder'}
async function refreshProgressPreview(){
 if(!state.project||!engine)return;
 const request=++progressPreviewVersion,id=state.project.id,key=JSON.stringify(state.project.pieces);
 try{
  let src=progressPreviewCache.get(key);
  if(src===undefined){src=await engine.progressThumbnail();progressPreviewCache.set(key,src);if(progressPreviewCache.size>12)progressPreviewCache.delete(progressPreviewCache.keys().next().value)}
  if(request===progressPreviewVersion&&state.project?.id===id)setProgressPreview(src);
 }catch{if(request===progressPreviewVersion&&state.project?.id===id)setProgressPreview(null)}
}
function renderProgressScrubber(){
 const range=$('#progress-range'),scrubber=$('#progress-scrubber');if(!range||!scrubber||!state.project)return;
 const total=state.project.pieces.length,ratio=total?Math.max(0,Math.min(1,state.progress/total)):0;
 range.disabled=total===0;range.setAttribute('aria-valuetext',total?`第 ${state.progress} 块，共 ${total} 块`:'模型中还没有积木');
 scrubber.style.setProperty('--progress',ratio);scrubber.style.setProperty('--progress-percent',`${ratio*100}%`);scrubber.dataset.empty=String(total===0);
}
function projectOrigin(p){return p?.generation?(generationIsCurrent()?'AI 生成模型':'AI 模型修改稿'):p?.source==='example'?'示例模型':p?.draft?'我的修改稿':'我的作品'}
function selectedPiece(){return state.project?.pieces.find(p=>String(p.id)===String(state.selectedId)) || null}
function activePiece(){return state.project?.pieces[Math.max(0,state.progress-1)] || null}
function inventoryName(item){if(item.sampleHeight&&item.partId==='brick-1x1'&&item.color==='#76502f')return `枝干示例 · ${item.h<.4?'短':item.h<.45?'中':'长'}`;return item.name}
function rememberActive(){try{if(state.project)localStorage.setItem('brickit-active-id',state.project.id);localStorage.setItem('brickit-current-page',state.page)}catch{}}
async function refreshProjects(){try{state.projects=await library.list();state.projects.sort((a,b)=>String(b.updatedAt).localeCompare(String(a.updatedAt)));renderWorks();renderRecent()}catch(e){toast(e.message||'暂时无法读取本地作品。','error')}}
function syncProjectParts(project){const parts=new Map((project.parts||[]).map(part=>[part.id,part]));for(const piece of [...(project.pieces||[]),...(project.originalParts?[]:project.originalPieces||[])]){const part=findPart(piece.partId);if(part?.mesh&&!parts.has(part.id))parts.set(part.id,cloneProject(part))}if(parts.size)project.parts=[...parts.values()];return project}
function queueStore(project){const copy=cloneProject(syncProjectParts(project));writeQueue=writeQueue.catch(()=>{}).then(()=>library.put(copy));return writeQueue}
function ensureWritable(){if(!state.project)return;if(!state.project.draft){const base=state.project;queueStore(base).catch(e=>toast(e.message||'原版本暂时无法保存。','error'));state.project={...cloneProject(base),id:uid(),parentId:base.id,rootId:base.rootId||base.id,source:'user',draft:true,version:(base.version||1)+1,favorite:false,createdAt:new Date().toISOString(),updatedAt:new Date().toISOString()};state.undo=[];state.redo=[]}}
function canRestoreOriginal(){
 const project=state.project;if(!Array.isArray(project?.originalPieces))return false;
 if(JSON.stringify(orderPieces(project.originalPieces))!==JSON.stringify(orderPieces(project.pieces)))return true;
 const parts=new Map((project.parts||[]).map(part=>[part.id,part]));
 return project.originalParts?.some(part=>JSON.stringify(part)!==JSON.stringify(parts.get(part.id)))??false;
}
function renderRestoreButtons(){$$('[data-action="restore-original"]').forEach(b=>b.disabled=state.busy||!canRestoreOriginal())}
function renderHistoryButtons(){$$('[data-action="undo"]').forEach(b=>b.disabled=state.busy||state.undo.length===0);$$('[data-action="redo"]').forEach(b=>b.disabled=state.busy||state.redo.length===0)}
function recordUndo(){state.undo.push(cloneProject(state.project));if(state.undo.length>60)state.undo.shift();state.redo=[]}
function markChanged(){
  state.project.updatedAt=new Date().toISOString();state.project.draft=true;
  const snapshot=cloneProject(state.project),id=snapshot.id,stamp=snapshot.updatedAt;
  renderProjectHeader();renderGenerationValidation();rememberActive();
  queueStore(snapshot).then(()=>{if(state.project?.id===id&&state.project.updatedAt===stamp)$('#project-version').textContent=`版本 ${state.project.version} · 草稿已自动保存`;return refreshProjects()}).catch(e=>toast(e.message||'草稿暂时无法保存。','error'));
  clearTimeout(draftTimer);draftTimer=setTimeout(async()=>{if(state.project?.id!==id||state.project.updatedAt!==stamp||!engine||state.busy)return;try{const thumb=await engine.thumbnail();if(state.project?.id===id&&state.project.updatedAt===stamp){state.project.thumbnail=thumb;await queueStore(state.project);await refreshProjects()}}catch{}},650);
}
function applyPieces(pieces,selectedId=state.selectedId){state.project.pieces=orderPieces(pieces);syncProjectParts(state.project);state.progress=state.project.pieces.length;state.selectedId=selectedId;engine?.loadPieces(state.project.pieces);engine?.setProgress(state.progress,{animate:false});engine?.setMode(state.mode);engine?.selectPiece(state.selectedId);renderPanels();renderPlayer();refreshProgressPreview();markChanged()}

function setPage(page){if(!['create','studio','catalog','works'].includes(page))return;pause();closeMobilePanel();if(page==='studio'&&!state.project){setPage('create');return}state.page=page;$$('[id^="page-"]').forEach(s=>s.hidden=s.id!==`page-${page}`);$$('button[data-page]').forEach(b=>{const active=b.dataset.page===page||(page==='create'&&b.dataset.page==='studio');b.classList.toggle('active',active);active?b.setAttribute('aria-current','page'):b.removeAttribute('aria-current')});$('.primary-nav')?.style.setProperty('--nav-index',page==='catalog'?'1':page==='works'?'2':'0');document.body.dataset.page=page;if(page==='catalog')renderCatalog();if(page==='works')renderWorks();if(page==='create'){renderRecent();stopCamera()}if(page==='studio'){requestAnimationFrame(()=>window.dispatchEvent(new Event('resize')));updateSceneLabels()}if(state.project)renderProjectHeader();rememberActive()}
let drawerFocus=null;
function closeMobilePanel(){const section=$('#page-studio');if(section)section.dataset.panel='canvas';$$('button[data-panel]').forEach(b=>{const yes=b.dataset.panel==='canvas';b.setAttribute('aria-pressed',yes);b.classList.toggle('active',yes)});for(const id of ['app-header','stage','build-controls','mobile-panel-tabs','left-drawer','right-drawer']){const el=$('#'+id);if(el)el.inert=false}$$('.app-footer,.project-bar').forEach(el=>el.inert=false);for(const id of ['left-drawer','right-drawer']){const el=$('#'+id);el?.removeAttribute('aria-modal');el?.removeAttribute('role')}if(drawerFocus?.isConnected)drawerFocus.focus({preventScroll:true});drawerFocus=null}
function openMobilePanel(panel){if(panel==='canvas'){closeMobilePanel();return}const section=$('#page-studio');section.dataset.panel=panel;$$('button[data-panel]').forEach(b=>{const yes=b.dataset.panel===panel;b.setAttribute('aria-pressed',yes);b.classList.toggle('active',yes)});if(innerWidth<=760){drawerFocus=document.activeElement;for(const id of ['app-header','stage','build-controls','mobile-panel-tabs',panel==='left'?'right-drawer':'left-drawer']){const el=$('#'+id);if(el)el.inert=true}$$('.app-footer,.project-bar').forEach(el=>el.inert=true);const drawer=$('#'+panel+'-drawer');drawer.inert=false;drawer.setAttribute('role','dialog');drawer.setAttribute('aria-modal','true');drawer.querySelector('button')?.focus({preventScroll:true})}}
function renderProjectHeader(){if(!state.project)return;$('#project-title').value=state.project.title;$('#project-origin').textContent=projectOrigin(state.project);$('#project-version').textContent=`版本 ${state.project.version||1}${state.project.draft?' · 本地草稿':''}`;$$('button[data-action="favorite"]').forEach(f=>{f.setAttribute('aria-pressed',!!state.project.favorite);f.innerHTML=icon(state.project.favorite?'heart-filled':'heart')+`<span>${state.project.favorite?'已收藏':'收藏模型'}</span>`});$$('[data-action="save"],[data-action="export-image"]').forEach(b=>b.disabled=!state.project||state.busy||(b.dataset.action==='save'&&state.page!=='studio'))}
async function ensureEngine(){if(engine)return engine;if(enginePromise)return enginePromise;const loading=$('#scene-loading');loading.hidden=false;loading.setAttribute('aria-hidden','false');loading.innerHTML=`<span class="loading-mark">${icon('cube')}</span><span>正在准备积木工作台…</span>`;enginePromise=(async()=>{try{const mod=await import('./model.js');engine=await mod.createModel($('#scene'),{onSelect:id=>{if(state.mode!=='edit')return;state.selectedId=id;engine.selectPiece(id);renderRight();renderPlayer()},onPlace:position=>placePart(position),validatePlacement:candidate=>state.project?canPlace(state.project.pieces,candidate).ok:true,onReady:()=>{loading.hidden=true;loading.setAttribute('aria-hidden','true');$('#scene').setAttribute('aria-busy','false')},onError:error=>toast(error?.message||'3D 工作台暂时不可用。','error')});loading.hidden=true;loading.setAttribute('aria-hidden','true');$('#scene').setAttribute('aria-busy','false');$('#stage').dataset.ready='true';return engine}catch(e){enginePromise=null;$('#stage').dataset.ready='error';loading.hidden=false;loading.innerHTML=icon('warning-circle')+`<span>3D 工作台暂时无法加载</span><span class="panel-note">请使用支持 WebGL 的浏览器。</span><button class="button button-secondary" data-action="retry-model">重新加载</button>`;throw e}})();return enginePromise}
async function openProject(project){
 const request=++projectOpenVersion;
 try{
  const copy=cloneProject(project);registerProjectParts(copy);copy.originalPieces=await resolveOriginalPieces(copy);configureCatalog();
  if(request!==projectOpenVersion)return;
  pause();cancelPlacement();++progressPreviewVersion;state.project=copy;setProgressPreview(null);state.project.pieces=orderPieces(state.project.pieces);state.progress=state.project.pieces.length;state.mode='build';state.selectedId=null;state.undo=[];state.redo=[];state.exploded=false;state.rotating=false;renderProjectHeader();state.page='studio';setPage('studio');renderPanels();renderPlayer();renderMode();
  const model=await ensureEngine();if(request!==projectOpenVersion)return;
  model.loadPieces(state.project.pieces);model.setProgress(state.progress,{animate:false});model.setMode('build');model.setExploded(false);model.setAutoRotate(false);model.resetView();model.selectPiece(null);rememberActive();updateSceneLabels();refreshProgressPreview();
  const version=++previewVersion;requestAnimationFrame(async()=>{try{const image=await model.thumbnail();if(version===previewVersion&&state.project&&!state.project.thumbnail){state.project.thumbnail=image}}catch{}})
 }catch(e){if(request===projectOpenVersion)toast(e.message||'暂时无法打开模型。','error')}
}
let exampleOpenVersion=0;
async function openExample(exampleId='songen-example'){
 const version=++exampleOpenVersion,previousProject=projectOpenVersion;
 const project=await loadExampleProject(exampleId);
 if(version===exampleOpenVersion&&previousProject===projectOpenVersion)return openProject(project);
}
function renderExamplePreview(){
 const example=BUILTIN_EXAMPLES.find(item=>item.id===state.exampleId)||BUILTIN_EXAMPLES[0];
 const section=$('#builtin-example-preview');
 if(!section)return;
 section.dataset.exampleId=example.id;section.setAttribute('aria-label',`${example.title}示例模型`);
 const selector=section.querySelector('.example-selector');
 if(selector.childElementCount!==BUILTIN_EXAMPLES.length)selector.innerHTML=BUILTIN_EXAMPLES.map(item=>`<button type="button" data-action="select-example" data-example-id="${esc(item.id)}" aria-pressed="false">${esc(item.selectorLabel||item.title)}<span>${esc(item.selectorHint||'示例')}</span></button>`).join('');
 $('#example-kicker').textContent='THE CAMPUS COLLECTION';
 section.querySelector('.example-top .badge').textContent=example.projectUrl?'AI 生成示例':'内置示例';
 $('#example-word').textContent='Xiamen.';
 const image=$('#create-example-image');image.src=example.thumbnail;image.alt=`${example.title}积木模型`;
 $('#example-name').textContent=example.title;$('#example-number').textContent='/ '+String(BUILTIN_EXAMPLES.indexOf(example)+1).padStart(3,'0');
 $('#example-description').textContent=example.description||'红瓦飞檐，湖畔的一座厦大地标。';
 $('#open-builtin-example').dataset.exampleId=example.id;
 $('#open-builtin-example').setAttribute('aria-label',`打开${example.title}示例`);
 $$('[data-action="select-example"]').forEach(button=>{const active=button.dataset.exampleId===example.id;button.setAttribute('aria-pressed',active);button.classList.toggle('active',active)});
}
function renderMode(){$$('button[data-mode]').forEach(b=>{const active=b.dataset.mode===state.mode;b.setAttribute('aria-pressed',active);b.classList.toggle('active',active)});$('#build-controls').hidden=state.mode!=='build';$('#canvas-history').hidden=state.mode!=='edit';$('#editor-recovery').hidden=state.mode!=='edit';$('#page-studio').dataset.mode=state.mode;updateSceneLabels()}
function changeMode(mode){if(!state.project)return;pause();cancelPlacement();state.mode=mode==='edit'?'edit':'build';state.selectedId=null;if(state.mode==='edit'){state.exploded=false;state.rotating=false;engine?.setExploded(false);engine?.setAutoRotate(false)}state.project.pieces=orderPieces(state.project.pieces);state.progress=state.project.pieces.length;engine?.loadPieces(state.project.pieces);engine?.setProgress(state.progress,{animate:false});engine?.setMode(state.mode);engine?.selectPiece(null);renderMode();renderPanels();renderPlayer();closeMobilePanel()}
function updateSceneLabels(){if(!state.project)return;$('#scene-top-label').textContent=state.placementPart?'点击积木顶面或底板放置':state.mode==='edit'?'自由编辑 · 点击模型选择积木':'逐块搭建 · 拖动旋转';$('#scene-count').textContent=state.mode==='edit'?`${state.project.pieces.length} 颗积木`:`${state.progress} / ${state.project.pieces.length} 颗`;$('#stage').dataset.mode=state.mode;$('#stage').dataset.progress=state.progress;$('#stage').dataset.pieces=state.project.pieces.length;$('#stage').dataset.selected=state.selectedId??'';$('#stage').dataset.placement=state.placementPart?.id||'';$$('[data-action="rotate"]').forEach(b=>b.setAttribute('aria-pressed',state.rotating));$$('[data-action="explode"]').forEach(b=>b.setAttribute('aria-pressed',state.exploded))}

function renderPanels(){renderLeft();renderRight();renderGenerationValidation()}
function renderLeft(){const panel=$('#left-panel');if(!state.project)return;if(state.mode==='build'){const p=activePiece(),part=findPart(p?.partId)||p;panel.innerHTML=`<div class="panel-heading"><h2>当前积木</h2><span class="panel-kicker">BUILDING GUIDE</span></div><div class="current-piece-preview">${part?partSvg(part,p.color):icon('cube')}</div><div class="selection-info"><strong>${esc(part?.name||'准备开始')}</strong><span>${esc(colorName(p?.color||'#b91620'))}${p?` · ${p.w} × ${p.d} 凸点`:''}</span></div><p class="panel-note">${state.progress===0?'点击播放，让第一块积木落下。':state.progress===state.project.pieces.length?'全部积木已就位。可以再次播放，或进入自由编辑。':`第 ${state.progress} 颗积木已就位，继续拼接下一块。`}</p><div class="panel-section"><div class="panel-kicker">模型信息</div><div class="inventory-row"><span>总零件</span><strong class="inventory-count">${state.project.pieces.length} 颗</strong></div><div class="inventory-row"><span>零件种类</span><strong class="inventory-count">${inventoryFor(state.project.pieces,state.project.parts).length} 类</strong></div><div class="inventory-row"><span>保存位置</span><span>此浏览器</span></div></div><button class="button button-secondary" data-mode="edit">${icon('cursor-click')}自己改一改</button><button class="button button-ghost" data-action="restore-original">${icon('restore')}还原原始模型</button>`;renderRestoreButtons();return}
 panel.innerHTML=`<div class="panel-heading"><h2>挑选零件</h2><span class="badge-subtle">示例库</span></div><label class="field-label" for="mini-search">名称或尺寸</label><input class="field-input" id="mini-search" value="${esc(state.miniSearch)}" placeholder="例如 2 × 4"><div class="swatch-row" role="group" aria-label="新零件颜色">${COLOR_OPTIONS.map(c=>colorSwatch(c,'placement-color',state.placementColor===c.hex,'picker')).join('')}</div><div class="part-grid" id="mini-parts"></div><button class="button button-ghost" data-page="catalog">浏览完整零件仓库 ${icon('arrow-right')}</button><p class="panel-note">选择零件，再点击模型顶面或底板放置。</p>`;renderMiniParts()}
function normalized(str){return String(str).toLowerCase().replace(/[\s×x*]/g,'')}
function renderMiniParts(){if(!$('#mini-parts'))return;const q=normalized(state.miniSearch);const parts=getCatalog().filter(p=>!q||normalized(p.name+' '+p.id+' '+p.w+'x'+p.d).includes(q)).slice(0,12);$('#mini-parts').innerHTML=parts.length?parts.map(p=>`<button class="part-card ${state.placementPart?.id===p.id?'selected':''}" data-action="use-part" data-part-id="${esc(p.id)}" aria-label="选择 ${esc(p.name)}" aria-pressed="${state.placementPart?.id===p.id}"><span class="part-thumb">${partSvg(p,state.placementColor)}</span><span class="part-name">${esc(p.name)}</span><span class="part-meta">${p.w} × ${p.d}</span></button>`).join(''):'<div class="empty-state">没有匹配的示例零件。</div>'}
function renderRight(){if(!state.project)return;const panel=$('#right-panel');if(state.mode==='build'){const items=inventoryFor(state.project.pieces,state.project.parts);panel.innerHTML=`<div class="panel-heading"><h2>零件清单</h2><span class="badge-subtle">${items.length} 类</span></div><p class="panel-note">按零件和颜色统计，随模型修改同步更新。</p><div class="inventory-list">${items.map(item=>`<div class="inventory-row"><span class="inventory-thumb">${partSvg(item,item.color)}</span><span class="inventory-info"><strong>${esc(inventoryName(item))}</strong><span><i class="color-dot" style="background:${item.color}"></i>${esc(colorName(item.color))} · ${item.w} × ${item.d}</span></span><strong class="inventory-count">${item.count}</strong></div>`).join('')}</div><div class="panel-section inline-actions"><button class="button button-secondary" data-action="export-parts">${icon('download-simple')}下载清单</button></div>`;return}
 if(state.placementPart){const part=state.placementPart;panel.innerHTML=`<div class="panel-heading"><h2>待放置积木</h2><span class="badge-subtle">放置工具</span></div><div class="current-piece-preview">${partSvg(part,state.placementColor)}</div><div class="selection-info"><strong>${esc(part.name)}</strong><span>${esc(colorName(state.placementColor))} · 当前方向 ${Math.round(state.placementRotation*180/Math.PI)}°</span></div><div class="panel-section"><span class="field-label property-heading">颜色<span>${esc(colorName(state.placementColor))}</span></span><div class="swatch-row" role="group" aria-label="待放置积木颜色">${COLOR_OPTIONS.map(c=>colorSwatch(c,'placement-color',state.placementColor===c.hex,'placement')).join('')}</div></div><div class="panel-section"><span class="field-label property-heading">方向<span>${Math.round(state.placementRotation*180/Math.PI)}°</span></span>${rotationChoices(state.placementRotation,'set-placement-direction')}<p class="panel-note">选择朝向，也可按 R 旋转 90°。连续放置会保留方向。</p></div><button class="button button-ghost" data-action="cancel-placement">取消放置</button>`;return}
 const p=selectedPiece();if(!p){panel.innerHTML=`<div class="panel-heading"><h2>积木属性</h2><span class="badge-subtle">自由编辑</span></div><div class="empty-state">${icon('cursor-click')}<strong>${state.placementPart?'准备放置零件':'选择一颗积木'}</strong><p>${state.placementPart?esc(state.placementPart.name)+'已选中。在模型顶面或底板点击放置。':'点击模型中的积木，可以换色、调整位置、旋转或替换。'}</p></div><div class="notice">提供网格吸附与基本重叠检查。完整连接规则将随零件数据库接入。</div><div class="history-state">${state.project.pieces.length} 颗积木 · ${state.undo.length} 次可撤销</div>`;return}
 const part=findPart(p.partId)||p;panel.innerHTML=`<div class="panel-heading"><h2>积木属性</h2><button class="button button-icon button-ghost" data-action="deselect" aria-label="取消选择">${icon('x')}</button></div><div class="current-piece-preview">${partSvg(part,p.color)}</div><div class="selection-info"><strong>${esc(part.name||`${p.w} × ${p.d} 积木`)}</strong><span>${esc(p.partId)}</span></div><div class="panel-section"><span class="field-label property-heading">颜色<span>${esc(colorName(p.color))}</span></span><div class="swatch-row" role="group" aria-label="积木颜色">${COLOR_OPTIONS.map(c=>colorSwatch(c,'piece-color',String(p.color).toLowerCase()===c.hex.toLowerCase(),'piece')).join('')}</div></div><div class="panel-section"><span class="field-label property-heading">方向<span>${((Math.round((p.ry||0)*180/Math.PI)%360)+360)%360}°</span></span>${rotationChoices(p.ry||0,'set-piece-direction')}</div><div class="panel-section"><label class="field-label">位置（凸点单位）</label><div class="field-grid">${['x','y','z'].map(axis=>`<label class="field-label">${axis.toUpperCase()}<input class="field-input" type="number" step="0.5" data-coordinate="${axis}" value="${Number((p[axis]/UNIT).toFixed(3))}" aria-label="${axis.toUpperCase()} 位置"></label>`).join('')}</div></div><div class="panel-section"><label class="field-label" for="replacement-part">替换为</label><select class="field-select" id="replacement-part">${getCatalog().map(a=>`<option value="${esc(a.id)}" ${p.partId===a.id?'selected':''}>${esc(a.name)}</option>`).join('')}</select><button class="button button-secondary" data-action="replace-piece">替换选中积木</button></div><button class="button button-danger" data-action="delete">${icon('trash')}删除积木</button><p class="panel-note">修改会自动保存为本地草稿，原始模型会保留。</p>`;
 updateSceneLabels()}
function renderPlayer(){if(!state.project)return;const total=state.project.pieces.length;$('#progress-range').max=total;$('#progress-range').value=state.progress;$('#built-count').textContent=`第 ${state.progress} / ${total} 块`;$('#play-label').textContent=state.playing?'暂停':state.progress>=total?'重新播放':'播放搭建';renderPlaybackIcon();$$('[data-action="previous"]').forEach(b=>b.disabled=state.progress===0);$$('[data-action="next"]').forEach(b=>b.disabled=state.progress>=total);renderHistoryButtons();$$('[data-action="delete"]').forEach(b=>b.disabled=!selectedPiece());const stage=state.progress===0?'准备开始':state.progress===total?'完整模型已拼装完成':`当前：${findPart(activePiece()?.partId)?.name || '积木'} · 一块一块，慢慢成形`;$('#build-description').textContent=stage;const n=Math.max(total,1),sceneExample=[state.project.exampleId,state.project.rootId,state.project.id].includes('songen-example'),labels=sceneExample?['起步','半程','收尾','全景']:['基座','主体','顶部','完成'];$('#stage-jumps').innerHTML=[[labels[0],Math.max(1,Math.round(n*.1))],[labels[1],Math.round(n*.5)],[labels[2],Math.round(n*.85)],[labels[3],n]].map(([name,count])=>`<button class="stage-jump" data-action="jump" data-count="${count}">${name}</button>`).join('');renderRestoreButtons();renderProgressScrubber();updateSceneLabels()}
function renderPlaybackIcon(){const button=$('#build-controls [data-action="play"]');updateIcon(button,state.playing?'pause':'play');button?.setAttribute('aria-pressed',String(state.playing))}
function pause(){clearTimeout(playTimer);state.playing=false;renderPlaybackIcon();if(state.project&&$('#play-label'))$('#play-label').textContent=state.progress>=state.project.pieces.length?'重新播放':'播放搭建'}
function progressTo(value,animate=true){if(!state.project||state.mode!=='build')return;state.progress=Math.max(0,Math.min(state.project.pieces.length,value));engine?.setProgress(state.progress,{animate});renderLeft();renderPlayer();if(state.progress===state.project.pieces.length&&state.playing){pause();toast('每一块都已就位。你的模型完成了！')}}
function tick(){if(!state.playing)return;progressTo(state.progress+1,true);if(state.playing)playTimer=setTimeout(tick,state.speed)}
function togglePlay(){if(!state.project)return;if(state.playing){pause();renderPlayer();return}if(!state.project.pieces.length){toast('模型为空，先添加一些积木吧。');return}if(state.progress>=state.project.pieces.length)progressTo(0,false);state.playing=true;renderPlayer();playTimer=setTimeout(tick,150)}

async function usePart(id){const part=findPart(id);if(!part)return;if(!state.project)await openExample();if(!engine)return;setPage('studio');if(state.mode!=='edit')changeMode('edit');state.selectedId=null;engine.selectPiece(null);state.exploded=false;state.rotating=false;engine.setExploded(false);engine.setAutoRotate(false);state.placementPart=part;state.placementRotation=0;engine.setPlacement(part,state.placementColor,0);renderLeft();renderRight();renderPlayer();closeMobilePanel();toast(`已选择${part.name}，点击模型顶面或底板放置。`)}
function setPlacementDirection(degrees){if(state.busy||state.mode!=='edit'||!state.placementPart||![0,90,180,270].includes(degrees))return;state.placementRotation=degrees*Math.PI/180;engine?.setPlacement(state.placementPart,state.placementColor,state.placementRotation);renderRight();renderPlayer()}
function rotatePlacement(){setPlacementDirection((Math.round(state.placementRotation*180/Math.PI)+90)%360)}
function cancelPlacement(){state.placementPart=null;engine?.setPlacement(null,state.placementColor);if(state.project){renderPlayer();updateSceneLabels()}}
function placePart(position){if(state.busy)return;if(!state.project||!state.placementPart||state.mode!=='edit')return;const candidate=createPiece(state.placementPart,state.placementColor,position);const check=canPlace(state.project.pieces,candidate);if(!check.ok){toast(check.reason||'这个位置与已有积木重叠，请换一个位置。','error');return}ensureWritable();recordUndo();applyPieces([...state.project.pieces,candidate],candidate.id);engine?.setPlacement(state.placementPart,state.placementColor,state.placementRotation);toast('积木已放置，可继续添加，或按 Esc 退出。')}
function editSelected(patch){if(state.busy)return;const old=selectedPiece();if(!old)return;const candidate={...old,...patch};const check=canPlace(state.project.pieces,candidate,old.id);if(!check.ok){toast(check.reason||'该位置与其他积木重叠。','error');renderRight();return}ensureWritable();recordUndo();applyPieces(state.project.pieces.map(p=>String(p.id)===String(old.id)?candidate:p),old.id)}
function requestRestoreOriginal(){
 if(!state.project||state.busy||!canRestoreOriginal())return;
 let dialog=$('#restore-dialog');if(!dialog){dialog=document.createElement('dialog');dialog.id='restore-dialog';dialog.className='studio-dialog';document.body.appendChild(dialog)}
 dialog.dataset.projectId=state.project.id;dialog.innerHTML=`<div class="dialog-heading"><h2>还原原始模型？</h2><button class="button button-icon button-ghost" data-action="close-dialog" aria-label="取消还原">${icon('x')}</button></div><p class="dialog-description">将当前模型恢复为最初的 ${state.project.originalPieces.length} 颗积木，包括原始颜色、位置和方向。已保存的版本与收藏会保留；本次还原也可以撤销。</p><div class="dialog-actions"><button class="button button-secondary" data-action="close-dialog">继续编辑</button><button class="button button-primary" data-action="confirm-restore-original" data-project-id="${esc(state.project.id)}">还原原始模型</button></div>`;dialog.showModal()
}
function restoreOriginal(projectId){
 if(state.busy||state.project?.id!==projectId||!canRestoreOriginal())return;
 pause();cancelPlacement();ensureWritable();recordUndo();state.exploded=false;state.rotating=false;engine?.setExploded(false);engine?.setAutoRotate(false);
 if(state.project.originalParts){state.project.parts=cloneProject(state.project.originalParts);registerProjectParts({parts:state.project.parts})}
 applyPieces(cloneProject(state.project.originalPieces),null);toast('已还原原始模型，本次还原可撤销。')
}
function removeSelected(){if(state.busy)return;const selected=selectedPiece();if(!selected){toast('先点击模型中的一颗积木。');return}ensureWritable();recordUndo();applyPieces(state.project.pieces.filter(p=>String(p.id)!==String(selected.id)),null);toast('已删除积木，可使用撤销恢复。')}
function undo(){if(state.busy)return;if(!state.undo.length)return;state.redo.push(cloneProject(state.project));state.project=state.undo.pop();state.project.draft=true;state.selectedId=null;registerProjectParts(state.project);engine?.loadPieces(state.project.pieces);engine?.selectPiece(null);state.progress=state.project.pieces.length;engine?.setProgress(state.progress,{animate:false});renderProjectHeader();renderPanels();renderPlayer();refreshProgressPreview();markChanged()}
function redo(){if(state.busy)return;if(!state.redo.length)return;state.undo.push(cloneProject(state.project));state.project=state.redo.pop();state.project.draft=true;state.selectedId=null;registerProjectParts(state.project);engine?.loadPieces(state.project.pieces);engine?.selectPiece(null);state.progress=state.project.pieces.length;engine?.setProgress(state.progress,{animate:false});renderProjectHeader();renderPanels();renderPlayer();refreshProgressPreview();markChanged()}
async function saveVersion(){
  if(!state.project||state.busy)return;pause();clearTimeout(draftTimer);setBusy(true);
  const id=state.project.id,snapshot=cloneProject(state.project);
  try{if(engine)snapshot.thumbnail=await engine.thumbnail();snapshot.draft=false;snapshot.updatedAt=new Date().toISOString();await queueStore(snapshot);if(state.project?.id===id){state.project=snapshot;state.undo=[];state.redo=[];renderProjectHeader();renderPanels();renderPlayer();rememberActive()}await refreshProjects();toast('版本已保存到“我的作品”，可在此浏览器继续编辑。')}
  catch(e){toast(e.message||'保存失败，请稍后再试。','error')}finally{setBusy(false)}
}
async function toggleFavorite(){
  if(!state.project||state.busy)return;clearTimeout(draftTimer);setBusy(true);const id=state.project.id,before=state.project.favorite;state.project.favorite=!before;const snapshot=cloneProject(state.project);renderProjectHeader();
  try{if(!snapshot.thumbnail&&engine)snapshot.thumbnail=await engine.thumbnail();snapshot.updatedAt=new Date().toISOString();await queueStore(snapshot);if(state.project?.id===id){state.project.favorite=snapshot.favorite;state.project.thumbnail=snapshot.thumbnail;renderProjectHeader()}await refreshProjects();toast(snapshot.favorite?'已收藏模型，可在“我的作品”中打开。':'已取消收藏。')}
  catch(e){if(state.project?.id===id){state.project.favorite=before;renderProjectHeader()}toast(e.message||'暂时无法保存收藏。','error')}finally{setBusy(false)}
}
function requestDelete(id){const project=state.projects.find(p=>p.id===id);if(!project)return;let dialog=$('#delete-dialog');if(!dialog){dialog=document.createElement('dialog');dialog.id='delete-dialog';dialog.className='studio-dialog';document.body.appendChild(dialog)}dialog.innerHTML=`<div class="dialog-heading"><h2>删除本地作品？</h2><button class="button button-icon button-ghost" data-action="close-dialog" aria-label="取消删除">${icon('x')}</button></div><p class="dialog-description">“${esc(project.title)}”将从此浏览器移除，已保存的其他版本会保留。</p><div class="dialog-actions"><button class="button button-secondary" data-action="close-dialog">保留作品</button><button class="button button-danger" data-action="confirm-delete-work" data-project-id="${esc(id)}">删除作品</button></div>`;dialog.showModal()}
async function deleteWork(id){clearTimeout(draftTimer);await writeQueue.catch(()=>{});await library.remove(id);if(state.project?.id===id){cancelPlacement();state.project=null;state.selectedId=null;engine?.loadPieces([]);state.undo=[];state.redo=[];try{localStorage.removeItem('brickit-active-id')}catch{}setPage('works');$$('[data-action="save"],[data-action="export-image"]').forEach(b=>b.disabled=true)}await refreshProjects();toast('已移除本地作品。')}
function download(blob,name){const url=URL.createObjectURL(blob),link=document.createElement('a');link.href=url;link.download=name;document.body.appendChild(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),10000)}
async function exportImage(){if(!engine||!state.project)return;pause();setBusy(true);try{await document.fonts.ready;const blob=await engine.snapshot({title:state.project.title,colorName:'brick.it 创作'});if(!blob)throw new Error('图片暂时无法导出。');download(blob,`brick.it-${state.project.title.replace(/[^\p{L}\p{N}_-]/gu,'-')}.png`);toast('模型图片已导出。')}catch(e){toast(e.message||'图片暂时无法导出。','error')}finally{setBusy(false)}}
function exportParts(){if(!state.project)return;const inv=inventoryFor(state.project.pieces,state.project.parts);const rows=[['brick.it 零件清单'],['模型名称',state.project.title],['零件编号','名称','颜色','尺寸（凸点）','数量'],...inv.map(p=>[p.ldrawId||p.partId,inventoryName(p),colorName(p.color),`${p.w} × ${p.d}`,p.count]),['总计','','','',state.project.pieces.length]];const csv='\uFEFF'+rows.map(row=>row.map(v=>`"${String(v).replaceAll('"','""')}"`).join(',')).join('\r\n');download(new Blob([csv],{type:'text/csv;charset=utf-8'}),'brick.it-parts.csv');toast('零件清单已下载。')}

function renderCatalog(){if(!$('#catalog-grid'))return;if(partsCatalog){partsCatalog.load({query:state.catalogSearch,category:state.catalogCategory,color:state.catalogColor==='all'?state.placementColor:state.catalogColor});return}renderLocalCatalog()}
function renderLocalCatalog(){if(!$('#catalog-grid'))return;const q=normalized(state.catalogSearch);const parts=getCatalog().filter(p=>(state.catalogCategory==='all'||p.category===state.catalogCategory)&&(state.catalogColor==='all'||!p.colors?.length||p.colors.some(c=>String(c).toLowerCase()===state.catalogColor.toLowerCase()))&&(!q||normalized(p.name+' '+p.id+' '+categoryName(p.category)+' '+p.w+'x'+p.d).includes(q)));$('#catalog-count').textContent=`${parts.length} / ${getCatalog().length} 种零件`;$('#catalog-grid').innerHTML=parts.length?parts.map(p=>{const color=state.catalogColor==='all'?state.placementColor:state.catalogColor;return `<article class="part-card"><div class="part-thumb">${partSvg(p,color)}</div><div class="part-meta">${esc(categoryName(p.category))}</div><h3 class="part-name">${esc(p.name)}</h3><div class="part-meta">${esc(p.id)} · ${p.w} × ${p.d} 凸点</div><p class="panel-note">${esc(p.description||'常见零件，支持在工作台放置和编辑。')}</p><button class="button button-secondary" data-action="use-part" data-part-id="${esc(p.id)}">${icon('plus')}在工作台使用</button></article>`}).join(''):`<div class="empty-state">${icon('magnifying-glass')}<strong>没有找到匹配的零件</strong><p>试试其他名称、尺寸或分类。</p><button class="button button-secondary" data-action="clear-catalog">清除筛选</button></div>`}
function configureCatalog(){const categories=[...new Set(getCatalog().map(p=>p.category))];$('#catalog-category').innerHTML='<option value="all">全部分类</option>'+categories.map(c=>`<option value="${esc(c)}">${esc(categoryName(c))}</option>`).join('');$('#catalog-color').innerHTML='<option value="all">默认颜色</option>'+COLOR_OPTIONS.map(c=>`<option value="${c.hex}">${esc(c.name)}</option>`).join('')}
function workCard(p,compact=false){return `<article class="work-card"><button class="work-thumb" data-action="open-work" data-project-id="${esc(p.id)}" aria-label="打开 ${esc(p.title)}"><img src="${thumbSrc(p)}" alt="${esc(p.title)}积木模型" loading="lazy"></button><div class="work-card-body"><div class="inline-actions"><span class="badge-subtle">${p.draft?'本地草稿':p.source==='example'?'示例模型':p.generation||p.source==='ai'?'AI 创作':'我的修改稿'}</span>${p.favorite?`<span class="badge">${icon('heart-filled')}已收藏</span>`:''}</div><h3 class="work-title">${esc(p.title)}</h3><p class="work-meta">${p.pieces?.length??p.pieceCount??0} 颗积木 · 版本 ${p.version||1}${compact?'':` · ${new Date(p.updatedAt).toLocaleDateString('zh-CN',{timeZone:'Asia/Shanghai'})}`}</p><div class="work-actions"><button class="button button-secondary button-small" data-action="open-work" data-project-id="${esc(p.id)}">继续创作 ${icon('arrow-right')}</button>${compact?'':`<button class="button button-icon button-ghost" data-action="favorite-work" data-project-id="${esc(p.id)}" aria-label="${p.favorite?'取消收藏':'收藏'} ${esc(p.title)}" aria-pressed="${!!p.favorite}">${icon(p.favorite?'heart-filled':'heart')}</button><button class="button button-icon button-ghost" data-action="delete-work" data-project-id="${esc(p.id)}" aria-label="删除 ${esc(p.title)}">${icon('trash')}</button>`}</div></div></article>`}
function renderRecent(){const node=$('#recent-works');if(!node)return;node.innerHTML=state.projects.length?state.projects.slice(0,3).map(p=>workCard(p,true)).join(''):`<button class="recent-example" data-action="open-example"><span class="part-thumb">${icon('cube')}</span><span><strong>从颂恩楼开始搭建</strong><span>打开示例，体验逐块搭建与自由编辑</span></span>${icon('arrow-up-right')}</button>`}
function renderWorks(){if(!$('#works-grid'))return;const q=state.worksSearch.trim().toLowerCase();const projects=state.projects.filter(p=>(state.worksFilter!=='favorites'||p.favorite)&&(state.worksFilter!=='edited'||p.source==='user')&&(!q||p.title.toLowerCase().includes(q)));$('#works-grid').innerHTML=projects.map(p=>workCard(p)).join('');$('#works-empty').hidden=projects.length>0;$('#works-empty').innerHTML=`${icon(state.worksFilter==='favorites'?'heart':'folder-open')}<h3>${state.worksFilter==='favorites'?'还没有收藏的模型':q?'没有匹配的作品':'你的第一件作品，从这里开始'}</h3><p>${q?'换个名称试试。':'打开示例，搭建、修改，然后将模型保存到这里。'}</p><button class="button button-primary" data-action="open-example">打开颂恩楼示例 ${icon('arrow-right')}</button>`}

async function imageFromFile(file){if(!file||generationActive())return;try{if(!/^image\/(jpeg|png|webp|gif|heic|heif)$/.test(file.type))throw new Error('请选择 JPG、PNG 或 WebP 图片。');if(file.size>15*1024*1024)throw new Error('图片较大，请选择 15 MB 以内的图片。');const data=await new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(reader.result);reader.onerror=()=>reject(new Error('图片无法读取，请重试。'));reader.readAsDataURL(file)});const img=await new Promise((resolve,reject)=>{const im=new Image();im.onload=()=>resolve(im);im.onerror=()=>reject(new Error('浏览器无法预览这张图片，请换成 JPG 或 PNG。'));im.src=data});const size=Math.min(1,1200/Math.max(img.width,img.height)),canvas=document.createElement('canvas');canvas.width=Math.max(1,Math.round(img.width*size));canvas.height=Math.max(1,Math.round(img.height*size));canvas.getContext('2d').drawImage(img,0,0,canvas.width,canvas.height);state.referenceImage=canvas.toDataURL('image/jpeg',.86);state.referenceName=file.name||'相机照片';renderSource();toast('图片已上传，可在下方补充修改想法。')}catch(e){toast(e.message,'error')}finally{$('#image-input').value='';$('#capture-input').value=''}}
function renderSource(){const node=$('#source-preview');if(!node)return;const refEnabled=referenceImagesEnabled();if(state.referenceImage){node.innerHTML=`<img class="source-image" src="${state.referenceImage}" alt="上传的参考图片"><div class="source-preview-caption"><strong>${esc(state.referenceName)}</strong><span>可在下方补充修改想法</span></div>`;node.classList.add('has-image')}else{node.innerHTML=`<div class="upload-prompt">${cameraIllustration}<strong>用图片作为创作参考。</strong><span>${refEnabled?'拖入图片，或选择上传 / 拍照<br>也可以直接在下方输入文字创作':'拖入或上传一张参考图片<br>可在下方补充修改想法后直接搭建积木'}</span><small>JPG、PNG、WebP · 最大 15 MB</small></div>`;node.classList.remove('has-image')}const prompt=$('#generation-prompt');if(prompt)prompt.placeholder=state.referenceImage||!refEnabled?'例如：保留图片中的建筑轮廓，把屋顶改成红色，并增加一个展示底座。':'例如：一座红瓦白墙的厦大校门，带有三个拱形入口。';const hint=$('#generation-prompt-hint');if(hint)hint.textContent=state.referenceImage||!refEnabled?'选填，补充希望保留或修改的细节':'直接描述，或补充图片修改要求';
 const active=generationActive(),cap=generation.capabilities;$('#generate-button').disabled=!hasGenerationInput()||active||!cap?.available;$('#generate-button span').textContent=active?'正在搭建你的模型…':'生成我的积木模型';
 $$('[data-action="clear-image"]').forEach(b=>{b.hidden=!state.referenceImage;b.disabled=active});
 $$('[data-action="upload"],[data-action="camera"],#generation-prompt').forEach(el=>el.disabled=active);
 let message=active?(generation.disconnected?'连接中断，任务仍可能继续。':generation.job?.message||'正在提交创作…'):cap?.available?(hasGenerationInput()?(state.referenceImage?($('#generation-prompt').value.trim()?'将结合参考图片与修改想法生成积木模型。':'图片已就绪，可补充修改想法，也可直接生成。'):'将根据文字描述生成积木模型。'):(refEnabled?'直接输入文字开始创作，也可以上传图片并补充修改想法。':'请先上传参考图片，再开始生成积木模型。')):cap?.reason||'正在检查生成服务…';
 $('#generation-status').innerHTML=icon('info')+`<span>${esc(message)}</span>${active?'<button type="button" class="generation-status-link" data-action="show-generation">查看进度</button>':cap?.available?'':cap?.requiresAuth?'<a class="generation-status-link" href="./login.html">去登录</a>':'<button type="button" class="generation-status-link" data-action="check-generation">重新检查</button>'}`;
}

async function checkGenerationService(){
 try{generation.capabilities=await generationApi.getCapabilities()}catch{generation.capabilities={available:false,reason:'生成服务尚未连接，请启动本地生成服务。'}}
 aiSettingsController?.setCapabilities?.(generation.capabilities);
 renderSource();return generation.capabilities;
}
function rememberGeneration(id){try{if(id)localStorage.setItem(activeJobKey,id);else localStorage.removeItem(activeJobKey)}catch{}}
function renderReferenceImages(){
 const node=$('#generation-references'),job=generation.job,ready=job?.referenceImages?.ready===true&&!!job.id;
 node.hidden=!ready;
 if(!ready){node.replaceChildren();delete node.dataset.jobId;return}
 // Keep the same image element while polling so the preview does not reload.
 if(node.dataset.jobId===job.id)return;
 const sheet=generationApi.artifactUrl(job.id,'reference.png');
 node.innerHTML=`<div class="generation-reference-heading"><strong>AI 多视角参考图</strong><a href="${esc(sheet)}" download="brick.it-reference.png">保存参考图</a></div><img src="${esc(sheet)}" alt="AI 生成的正面、侧面、背面与透视参考图"><figcaption>正面 · 侧面 · 背面 · 透视<br>未见部分为 AI 推测，用于后续搭建参考。</figcaption>`;
 node.dataset.jobId=job.id;
}
function renderGeneration(){
 const job=generation.job,active=generationActive(),failed=job?.status==='failed',cancelled=job?.status==='cancelled';
 $('#generation-title').textContent=failed?'这次搭建还未完成':cancelled?'本次生成已取消':generation.disconnected?'任务连接暂时中断':job?.status==='completed'?'积木模型已生成':'正在搭出你的灵感';
 $('#generation-message').textContent=generation.disconnected?'可以重新连接并继续查看，无需重复提交。':job?.error?.message||job?.message||(generation.starting?'正在提交创作，请稍候…':'生成多视角参考图、装配零件，并检查模型。');
 $('#generation-progress').hidden=!active||generation.disconnected;
 const stages=generationStages.filter(([stage])=>stage!=='referencing'||generation.capabilities?.referenceImages?.enabled!==false||job?.referenceImages?.ready||job?.stage==='referencing');
 $('#generation-steps').innerHTML=stages.map(([stage,label],index)=>{
  const current=stages.findIndex(([key])=>key===(job?.stage||job?.status));
  const reached=job?.status==='completed'||index<current;
  return `<li class="${reached?'done':stage===(job?.stage||job?.status)?'current':''}"><span>${reached?'✓':index+1}</span>${label}</li>`;
 }).join('');
 const cancel=$('[data-action="cancel-generation"]');cancel.hidden=!active;cancel.disabled=generation.starting;
 const resume=$('[data-action="resume-generation"]');resume.hidden=!generation.disconnected;
 const retry=$('[data-action="retry-generation"]');retry.hidden=!(failed||cancelled)||!hasGenerationInput();
 const reopen=$('[data-action="import-generation"]');reopen.hidden=job?.status!=='completed'||generation.importing;
 $('#generation-events').textContent=(job?.events||[]).slice(-3).map(event=>event.message).filter(Boolean).join(' · ');
 renderReferenceImages();
 renderSource();
}
function showGeneration(){renderGeneration();const dialog=$('#generation-dialog');if(!dialog.open)dialog.showModal()}
async function startGeneration(){
 if(generationActive()){showGeneration();return}if(!hasGenerationInput())return;
 generation.starting=true;generation.job=null;generation.disconnected=false;renderSource();
 const cap=await checkGenerationService();
 if(!cap.available){generation.starting=false;renderSource();toast(cap.reason||'生成服务尚未准备好。','error');return}
 showGeneration();
 try{
  const input={...(state.referenceImage?{image:state.referenceImage}:{}),prompt:$('#generation-prompt').value.trim()};
  const job=await generationApi.start(input);
  if(!job?.id||!activeStatuses.has(job.status))throw new Error('生成服务返回的任务无法识别，请检查服务状态。');
  generation.job=job;rememberGeneration(job.id);generation.starting=false;renderGeneration();
  await watchGeneration(job.id);
 }catch(error){generation.job={status:'failed',error:{message:error.message||'暂时无法提交创作，请稍后重试。'}};generation.starting=false;renderGeneration()}
}
async function importGeneration(){
 if(generation.importing||generation.job?.status!=='completed')return;
 const result=generation.job.result;
 if(!result?.pieces?.length||!Array.isArray(result.parts)||!result.generation?.validation?.ok)throw new Error('生成结果缺少通过校验的模型，未导入工作台。');
 generation.importing=true;renderGeneration();
 try{
  const project=cloneProject(result);registerProjectParts(project);
  project.originalPieces=cloneProject(project.pieces);project.source='ai';
  project.sourceImage=project.sourceImage||state.referenceImage;
  project.createdAt=project.createdAt||new Date().toISOString();project.updatedAt=new Date().toISOString();
  await queueStore(project);await refreshProjects();rememberGeneration(null);
  $('#generation-dialog').close();await openProject(project);
  toast('模型已生成并保存为本地草稿，可以开始查看和编辑。');
 }finally{generation.importing=false;renderGeneration()}
}
function pollDelay(signal){return new Promise((resolve,reject)=>{const abort=()=>{clearTimeout(timer);reject(new DOMException('Aborted','AbortError'))};const timer=setTimeout(()=>{signal.removeEventListener('abort',abort);resolve()},1400);signal.addEventListener('abort',abort,{once:true});if(signal.aborted)abort()})}
async function watchGeneration(id){
 generation.controller?.abort();const controller=new AbortController();generation.controller=controller;generation.disconnected=false;generation.pollFailures=0;
 while(!controller.signal.aborted){
  try{
   const job=await generationApi.get(id,{signal:controller.signal});
   if(job.id!==id||!['queued','referencing','generating','validating','rendering','completed','failed','cancelled'].includes(job.status))throw new Error('任务状态无法识别。');
   generation.job=job;generation.pollFailures=0;renderGeneration();
   if(job.status==='completed'){try{await importGeneration()}catch(error){$('#generation-message').textContent=error.message;toast(error.message,'error')}return}
   if(job.status==='failed'||job.status==='cancelled'){rememberGeneration(null);return}
  }catch(error){
   if(controller.signal.aborted)return;
   if(error.status===401){generation.job={id,status:'failed',error:{message:'请先登录工作室通行证后再查看生成任务。'}};renderGeneration();return}
   if(error.status===404){generation.job={id,status:'failed',error:{message:'未找到上次的生成任务，可以重新提交创作。'}};rememberGeneration(null);renderGeneration();return}
   if(++generation.pollFailures>=3){generation.disconnected=true;renderGeneration();return}
  }
  try{await pollDelay(controller.signal)}catch{return}
 }
}
async function cancelGeneration(){
 const id=generation.job?.id;if(!id||generation.starting)return;
 const button=$('[data-action="cancel-generation"]');button.disabled=true;
 try{
  const response=await generationApi.cancel(id);
  // A job may have completed while the cancellation request was in flight.
  if(response.status==='completed'){generation.job=response;await watchGeneration(id);return}
  if(response.status!=='cancelled')throw new Error('任务尚未取消，请稍后重试。');
  generation.controller?.abort();generation.job={...generation.job,...response};generation.disconnected=false;rememberGeneration(null);renderGeneration();
 }catch(error){toast(error.message,'error');button.disabled=false}
}
async function exportGeneratedArtifact(name){
 const metadata=state.project?.generation;if(!metadata)return;
 if(!generationIsCurrent()){toast('模型已修改。原始生成文件与当前版本不同，请还原原始模型后下载。','error');return}
 const filenames={ldraw:'build.ldr',source:'build.py',report:'report.json'};
 const filename=filenames[name];if(!filename)return;
 try{const response=await fetch(metadata.artifacts?.[name]||generationApi.artifactUrl(metadata.jobId,filename));if(!response.ok)throw new Error('模型文件暂时无法下载，请刷新页面后重试。');download(await response.blob(),`brick.it-${filename}`)}catch(error){toast(error.message||'生成文件无法下载。','error')}
}
function renderGenerationValidation(){
 const node=$('#model-validation');if(!node)return;
 const metadata=state.project?.generation;node.hidden=!metadata;if(!metadata)return;
 const current=generationIsCurrent();
 $('#model-validation-label').textContent=current?'已通过碰撞、悬空与连接检查':'模型已修改，当前版本尚未重新校验';
 $('#model-validation-detail').textContent=current?'搭建播放为层序示意；尚未验证实物承重和装配顺序。':'下载对应原始生成版本；还原原始模型后可再次下载。';
 node.dataset.valid=String(current);
 $$('[data-action="export-ldraw"],[data-action="export-report"]').forEach(button=>button.disabled=!current);
}
async function openCamera(){if(innerWidth<700&&/Android|iPhone|iPad|iPod/i.test(navigator.userAgent)){$('#capture-input').click();return}if(!navigator.mediaDevices?.getUserMedia){$('#capture-input').click();return}const dialog=$('#camera-dialog');$('#camera-status').textContent='请允许相机访问，准备好后可以拍摄或重拍。';dialog.showModal();try{const stream=await navigator.mediaDevices.getUserMedia({video:{facingMode:{ideal:'environment'}},audio:false});if(!dialog.open){stream.getTracks().forEach(t=>t.stop());return}state.camera=stream;$('#camera-video').srcObject=stream;await $('#camera-video').play();$('#camera-status').textContent='调整构图，点击下方按钮拍照。'}catch(e){$('#camera-status').textContent=e.name==='NotAllowedError'?'相机权限未开启。你也可以上传已有照片。':'相机暂时不可用，请上传已有照片。';toast('相机暂时无法打开，可以改用上传图片。','error')}}
function stopCamera(){if(state.camera){state.camera.getTracks().forEach(t=>t.stop());state.camera=null}const video=$('#camera-video');if(video)video.srcObject=null}
function closeCamera(){stopCamera();$('#camera-dialog')?.close()}
function captureCamera(){const video=$('#camera-video');if(!video.videoWidth){toast('相机还未准备好，可以先上传图片。','error');return}const canvas=$('#camera-canvas');const scale=Math.min(1,1200/video.videoWidth);canvas.width=Math.round(video.videoWidth*scale);canvas.height=Math.round(video.videoHeight*scale);canvas.getContext('2d').drawImage(video,0,0,canvas.width,canvas.height);state.referenceImage=canvas.toDataURL('image/jpeg',.86);state.referenceName='相机照片';closeCamera();renderSource();toast('照片已拍好，可在下方补充修改想法。')}
function openSource(){if(state.project?.sourceImage){$('#source-dialog-image').src=state.project.sourceImage;$('#source-dialog').showModal()}else toast('这个模型没有来源照片。新建创作可上传自己的图片。')}

async function handleAction(action,button){if(state.busy&&['use-part','use-ldraw-part','piece-color','rotate-piece','rotate-placement','set-placement-direction','set-piece-direction','restore-original','confirm-restore-original','replace-piece','delete','undo','redo','favorite-work','delete-work','confirm-delete-work'].includes(action)){toast('正在保存，请稍等一下。');return}try{switch(action){case 'return-create':setPage('create');window.scrollTo({top:0,left:0,behavior:'auto'});$('#page-create [data-action="upload"]')?.focus({preventScroll:true});break;case 'new':setPage('create');break;case 'upload':$('#image-input').click();break;case 'camera':await openCamera();break;case 'capture':captureCamera();break;case 'close-camera':closeCamera();break;case 'clear-image':if(generationActive())break;state.referenceImage=null;state.referenceName='';renderSource();break;case 'generate':await startGeneration();break;case 'show-generation':showGeneration();break;case 'check-generation':await checkGenerationService();break;case 'cancel-generation':await cancelGeneration();break;case 'retry-generation':await startGeneration();break;case 'resume-generation':if(generation.job?.id)await watchGeneration(generation.job.id);break;case 'import-generation':await importGeneration();break;case 'export-ldraw':await exportGeneratedArtifact('ldraw');break;case 'export-report':await exportGeneratedArtifact('report');break;case 'select-example':state.exampleId=button.dataset.exampleId;renderExamplePreview();break;case 'open-builtin':case 'open-example':$$('dialog[open]').forEach(d=>d.close());await openExample(button.dataset.exampleId||'songen-example');break;case 'retry-model':enginePromise=null;await openProject(state.project);break;case 'close-dialog':button.closest('dialog')?.close();break;case 'source':openSource();break;case 'favorite':await toggleFavorite();break;case 'save':await saveVersion();break;case 'export-image':await exportImage();break;case 'export-parts':exportParts();break;case 'previous':pause();progressTo(state.progress-1,false);break;case 'next':pause();progressTo(state.progress+1);break;case 'play':togglePlay();break;case 'restart':pause();progressTo(0,false);break;case 'jump':pause();progressTo(+button.dataset.count,false);break;case 'rotate':if(state.placementPart){cancelPlacement();renderPanels()}state.rotating=!state.rotating;engine?.setAutoRotate(state.rotating);updateSceneLabels();break;case 'explode':if(state.placementPart){cancelPlacement();renderPanels()}state.exploded=!state.exploded;engine?.setExploded(state.exploded);updateSceneLabels();break;case 'zoom-in':engine?.zoomBy(1.12);break;case 'zoom-out':engine?.zoomBy(1/1.12);break;case 'reset-view':engine?.resetView();break;case 'use-ldraw-part':{button.disabled=true;try{const part=await fetchLDrawPart(button.dataset.ldrawId);registerProjectParts({parts:[part]});if(state.catalogColor!=='all')state.placementColor=state.catalogColor;await usePart(part.id)}finally{button.disabled=false}break}case 'use-part':if(state.catalogColor!=='all')state.placementColor=state.catalogColor;await usePart(button.dataset.partId);break;case 'placement-color':state.placementColor=button.dataset.color;if(state.placementPart)engine?.setPlacement(state.placementPart,state.placementColor,state.placementRotation);renderPanels();break;case 'rotate-placement':rotatePlacement();break;case 'set-placement-direction':setPlacementDirection(Number(button.dataset.angle));break;case 'set-piece-direction':{const p=selectedPiece(),degrees=Number(button.dataset.angle);if(p&&[0,90,180,270].includes(degrees)&&((Math.round((p.ry||0)*180/Math.PI)%360)+360)%360!==degrees)editSelected({ry:degrees*Math.PI/180});break}case 'restore-original':requestRestoreOriginal();break;case 'confirm-restore-original':button.closest('dialog')?.close();restoreOriginal(button.dataset.projectId);break;case 'piece-color':editSelected({color:button.dataset.color});break;case 'rotate-piece':{const p=selectedPiece();if(p)editSelected({ry:((p.ry||0)+Math.PI/2)%(Math.PI*2)});break}case 'replace-piece':{const old=selectedPiece(),part=findPart($('#replacement-part')?.value);if(old&&part){const candidate=createPiece(part,old.color,{x:old.x,y:old.y-old.h/2+part.h/2,z:old.z,ry:old.ry||0,rz:0});editSelected({...candidate,id:old.id})}break}case 'deselect':state.selectedId=null;engine?.selectPiece(null);renderRight();renderPlayer();break;case 'add':if(!state.placementPart){openMobilePanel('left');toast('先从零件库选择一颗积木，再点击模型或底板放置。')}else toast('点击模型顶面或底板上的空位即可放置。');break;case 'cancel-placement':cancelPlacement();renderPanels();break;case 'delete':removeSelected();break;case 'undo':undo();break;case 'redo':redo();break;case 'clear-catalog':state.catalogSearch='';state.catalogCategory='all';state.catalogColor='all';$('#catalog-search').value='';$('#catalog-category').value='all';$('#catalog-color').value='all';renderCatalog();break;case 'open-work':{const p=await library.get(button.dataset.projectId);if(p)await openProject(p);else toast('没有找到这件本地作品。','error');break}case 'favorite-work':{const id=button.dataset.projectId;if(state.project?.id===id){await toggleFavorite();break}await writeQueue.catch(()=>{});const p=await library.get(id);if(p){p.favorite=!p.favorite;p.updatedAt=new Date().toISOString();await queueStore(p);await refreshProjects()}break}case 'delete-work':requestDelete(button.dataset.projectId);break;case 'confirm-delete-work':button.closest('dialog')?.close();await deleteWork(button.dataset.projectId);break;case 'close-panel':closeMobilePanel();break;case 'signout-pass':await logoutStudioAccount();aiSettingsController?.reset();renderStudioAccount();await checkGenerationService();toast('已退出当前工作室通行证。');break;default:break}}catch(e){console.error(e);toast(e.message||'这一步暂时未能完成，请重试。','error')}}

document.addEventListener('click',e=>{const button=e.target.closest('button');if(!button||button.disabled)return;if(button.dataset.action){handleAction(button.dataset.action,button);return}if(button.dataset.page){setPage(button.dataset.page);return}if(button.dataset.mode){changeMode(button.dataset.mode);return}if(button.dataset.panel)openMobilePanel(button.dataset.panel)});
document.addEventListener('input',e=>{const t=e.target;if(t.id==='project-title'&&state.project&&!state.busy&&t.value.trim()&&t.value!==state.project.title){const start=t.selectionStart,end=t.selectionEnd;ensureWritable();recordUndo();state.project.title=t.value.slice(0,80);markChanged();t.setSelectionRange(start,end)}else if(t.id==='generation-prompt'){renderSource()}else if(t.id==='progress-range'){pause();progressTo(+t.value,false)}else if(t.id==='catalog-search'){state.catalogSearch=t.value;renderCatalog()}else if(t.id==='mini-search'){state.miniSearch=t.value;renderMiniParts()}else if(t.id==='works-search'){state.worksSearch=t.value;renderWorks()}});
document.addEventListener('change',e=>{const t=e.target;if(state.busy&&(t.dataset.coordinate||t.id==='project-title')){renderProjectHeader();if(state.project)renderRight();return;}if(t.id==='image-input'||t.id==='capture-input')imageFromFile(t.files?.[0]);else if(t.id==='play-speed'){state.speed=+t.value}else if(t.id==='catalog-category'){state.catalogCategory=t.value;renderCatalog()}else if(t.id==='catalog-color'){state.catalogColor=t.value;renderCatalog()}else if(t.id==='works-filter'){state.worksFilter=t.value;renderWorks()}else if(t.id==='project-title'&&state.project){const value=t.value.trim().slice(0,80)||'未命名作品';if(value!==state.project.title){ensureWritable();recordUndo();state.project.title=value;markChanged()}}else if(t.dataset.coordinate){const p=selectedPiece(),v=Number(t.value);if(p&&Number.isFinite(v))editSelected({[t.dataset.coordinate]:v*UNIT})}});
const uploadTarget=$('.source-input-wrap');
uploadTarget.addEventListener('dragover',e=>{e.preventDefault();e.currentTarget.classList.add('drag-over')});uploadTarget.addEventListener('dragleave',e=>{if(!e.currentTarget.contains(e.relatedTarget))e.currentTarget.classList.remove('drag-over')});uploadTarget.addEventListener('drop',e=>{e.preventDefault();e.currentTarget.classList.remove('drag-over');imageFromFile(e.dataTransfer.files?.[0])});
$$('dialog').forEach(dialog=>{dialog.addEventListener('click',e=>{if(e.target===dialog){const r=dialog.getBoundingClientRect();if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom){if(dialog.id==='camera-dialog')stopCamera();dialog.close()}}});dialog.addEventListener('close',()=>{if(dialog.id==='camera-dialog')stopCamera()})});
window.addEventListener('resize',()=>{if(innerWidth>760&&$('#page-studio')?.dataset.panel!=='canvas')closeMobilePanel()});
window.addEventListener('keydown',e=>{if(document.querySelector('dialog[open]')||e.target.matches('input,select,textarea'))return;if(e.code==='Space'&&e.target.closest('button[data-action="return-create"]'))return;if(e.key==='Escape'){cancelPlacement();closeMobilePanel();if(state.project)renderPanels();return}if(state.page!=='studio'||!state.project)return;if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='z'){e.preventDefault();e.shiftKey?redo():undo();return}if(state.mode==='build'&&(e.key==='ArrowLeft'||e.key==='ArrowRight')){e.preventDefault();pause();progressTo(state.progress+(e.key==='ArrowRight'?1:-1),e.key==='ArrowRight')}if(e.code==='Space'&&state.mode==='build'){e.preventDefault();togglePlay()}if((e.key==='Delete'||e.key==='Backspace')&&state.mode==='edit'){e.preventDefault();removeSelected()}if(e.key.toLowerCase()==='r'&&state.placementPart){e.preventDefault();rotatePlacement()}});
document.addEventListener('visibilitychange',()=>{if(document.hidden){pause();stopCamera()}});window.addEventListener('pagehide',e=>{pause();stopCamera();clearTimeout(draftTimer);if(!e.persisted)engine?.dispose()});
if (navigator.serviceWorker) navigator.serviceWorker.register(new URL('./service-worker.js', import.meta.url)).catch(() => {});
function renderStudioAccount(){
 const account=getStudioAccount(),headerLink=$('#header-pass-link'),strip=$('#studio-pass-strip');
 if(headerLink){headerLink.innerHTML=`<span>${esc(account?account.name:'登录')}</span>`;headerLink.title=account?`当前通行证：${account.name}`:'登录积木工作室'}
 if(strip){strip.innerHTML=account?`<div class="studio-pass-info"><strong>${esc(account.name)}</strong><span>${esc(account.email||'工作室通行证 · 已检录')}</span></div><div class="studio-pass-links"><a class="studio-pass-action" href="./login.html">通行证</a><button type="button" class="studio-pass-action" data-action="signout-pass">退出</button></div>`:'<div class="studio-pass-info"><strong>访客工作台</strong><span>登录通行证以留存你的创作档案</span></div><a class="studio-pass-action" href="./login.html">去登录</a>'}
}
partsCatalog=createPartsCatalog({fallback:renderLocalCatalog});
const aiSettingsController=initializeAiSettings({onSaved:()=>checkGenerationService()});
renderStudioAccount();
fetchStudioSession().then(renderStudioAccount);
configureCatalog();renderSource();renderExamplePreview();renderWorks();renderRecent();$$('[data-action="save"],[data-action="export-image"]').forEach(b=>b.disabled=true);state.initialized=true;document.body.dataset.ready='true';
await refreshProjects();
try{const showcaseJump=localStorage.getItem('brickit-showcase-jump');if(showcaseJump){localStorage.removeItem('brickit-showcase-jump');await openExample(showcaseJump)}else{const lastPage=localStorage.getItem('brickit-current-page'),activeId=localStorage.getItem('brickit-active-id');if(lastPage==='studio'&&activeId){const p=await library.get(activeId);if(p)await openProject(p)}else if(lastPage==='works'||lastPage==='catalog')setPage(lastPage)}}catch{}
window.brickit={get state(){return {generation:generation.job?{id:generation.job.id,status:generation.job.status,stage:generation.job.stage}:null,generationAvailable:!!generation.capabilities?.available,page:state.page,mode:state.mode,progress:state.progress,total:state.project?.pieces.length||0,playing:state.playing,selectedId:state.selectedId,placement:state.placementPart?.id,placementRotation:state.placementRotation,canRestoreOriginal:canRestoreOriginal(),undo:state.undo.length,redo:state.redo.length,projectId:state.project?.id,version:state.project?.version,draft:!!state.project?.draft,works:state.projects.length,engine:engine?.state}},get project(){return state.project?cloneProject(state.project):null}};

checkGenerationService();
try{
 const url=new URL(location.href),linked=url.searchParams.get('generation');
 const validLink=linked&&/^[a-f0-9]{32}$/.test(linked);
 const pending=validLink?linked:localStorage.getItem(activeJobKey);
 if(validLink){rememberGeneration(linked);url.searchParams.delete('generation');history.replaceState(null,'',url)}
 if(pending){generation.job={id:pending,status:'queued',message:'正在加载积木模型…'};renderGeneration();watchGeneration(pending)}
}catch{}
