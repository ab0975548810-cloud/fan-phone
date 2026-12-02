/* 本福丸後台訂單中心 v3：生產流程、狀態篩選、列印準備檢查 */
(function(){
  'use strict';
  if(window.__benfuwanOrdersV3Installed)return;
  window.__benfuwanOrdersV3Installed=true;

  const STATUSES=['待處理','製作中','待列印','列印中','已完成','作廢'];
  const PRINT_REQUIRED=new Set(['待列印','列印中','已完成']);
  let rows=[],pinnedOrder=null,returnedOrderId='';
  let loading=false,hasMore=false,nextOffset=0,before=0,requestVersion=0,exactOrderId='',activeRequest=null;
  let dateMode='today';
  let exactDate='';
  let query='';
  let statusFilter='全部';
  let printSummaries=new Map(),printVendorReady=false,printVendorConnected=false;
  const printActionsBusy=new Set();
  const printMessages=new Map();

  const e=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const fmtParts=(ts)=>{
    const d=new Date((Number(ts)||0)*1000);
    const parts=new Intl.DateTimeFormat('zh-TW',{timeZone:'Asia/Taipei',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hourCycle:'h23',weekday:'short'}).formatToParts(d);
    const get=t=>parts.find(p=>p.type===t)?.value||'';
    const y=get('year'),m=get('month'),day=get('day'),hour=Number(get('hour')||0),minute=get('minute');
    return {key:`${y}-${m}-${day}`,label:`${y}/${m}/${day} ${get('weekday')}`,time:`${String(hour).padStart(2,'0')}:${minute}`,hour};
  };
  const todayKey=(offset=0)=>{
    const now=new Date(Date.now()+offset*86400000);
    const p=new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Taipei',year:'numeric',month:'2-digit',day:'2-digit'}).formatToParts(now);
    const get=t=>p.find(x=>x.type===t)?.value||'';
    return `${get('year')}-${get('month')}-${get('day')}`;
  };
  const period=h=>h<12?'上午':(h<18?'下午':'晚上');
  const printTimeFormat=new Intl.DateTimeFormat('zh-TW',{timeZone:'Asia/Taipei',dateStyle:'short',timeStyle:'medium',hourCycle:'h23'});
  function printTime(value){
    const stamp=new Date(value||'');
    return Number.isNaN(stamp.getTime())?'':printTimeFormat.format(stamp);
  }
  const statusClass=s=>({待處理:'pending',製作中:'making',待列印:'ready',列印中:'printing',已完成:'done',作廢:'void'}[s]||'pending');

  function installCss(){
    if(document.getElementById('bf-orders-v3-css'))return;
    const s=document.createElement('style');s.id='bf-orders-v3-css';s.textContent=`
      #bf-order-manager{display:flex;flex-direction:column;gap:12px}
      .bf-order-tools{display:flex;gap:8px;flex-wrap:wrap;align-items:center;background:#fff;border:1px solid var(--line);border-radius:16px;padding:10px;position:sticky;top:0;z-index:5}
      .bf-order-tools input[type=search]{flex:1;min-width:180px;border:1px solid #eadce1;border-radius:999px;padding:9px 13px}.bf-order-tools input[type=date],.bf-order-tools select{border:1px solid #eadce1;border-radius:12px;padding:8px 10px;background:#fff;color:#5f5358}
      .bf-order-chip{border:1px solid #efd5de;background:#fff;color:#74676d;border-radius:999px;padding:7px 11px;font-size:12px;font-weight:850;cursor:pointer}.bf-order-chip.active{background:var(--pink);color:#fff;border-color:var(--pink)}
      .bf-order-summary{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:8px}.bf-order-kpi{background:#fff;border:1px solid var(--line);border-radius:14px;padding:9px 10px;min-width:0}.bf-order-kpi b{display:block;font-size:17px}.bf-order-kpi small{font-size:10px;color:#897b81;white-space:nowrap}
      .bf-order-day{background:#fff;border:1px solid var(--line);border-radius:18px;overflow:hidden;box-shadow:var(--shadow)}.bf-order-day-head{padding:12px 14px;background:#fff2f6;color:#d95580;font-weight:950;display:flex;justify-content:space-between;align-items:center}.bf-order-period{padding:10px 12px 4px;font-size:12px;font-weight:900;color:#8e7d84}
      .bf-order-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(310px,1fr));gap:10px;padding:8px 12px 14px}.bf-order-card{border:1px solid #f0e3e7;border-radius:16px;padding:11px;background:#fffafb;display:grid;grid-template-columns:94px minmax(0,1fr);gap:11px}.bf-order-card.void{opacity:.64;background:#f6f3f4}.bf-order-thumb{width:94px;height:122px;object-fit:contain;border:1px solid #efe1e6;border-radius:12px;background:#f8f6f7}.bf-order-thumb.empty{display:grid;place-items:center;color:#aaa;font-size:11px}.bf-order-id{font-size:11px;font-weight:950;word-break:break-all}.bf-order-time{font-size:11px;color:#9a8e93;margin-top:2px}.bf-order-meta{font-size:12px;line-height:1.55;color:#51484c;margin-top:5px}.bf-order-price{font-size:14px;font-weight:950;color:#332c30}.bf-order-ready{display:flex;gap:5px;flex-wrap:wrap;margin-top:7px}.bf-ready-badge{font-size:10px;font-weight:900;padding:3px 7px;border-radius:999px;border:1px solid #e8dce0;background:#fff}.bf-ready-badge.ok{color:#22845a;border-color:#bfe4d1;background:#f3fff8}.bf-ready-badge.bad{color:#c24f62;border-color:#f0c5cd;background:#fff7f8}
      .bf-order-status-row{display:flex;gap:6px;align-items:center;margin-top:7px}.bf-order-status-row select{min-width:112px;max-width:150px;border:1px solid #eadce1;border-radius:10px;padding:6px 8px;background:#fff;font-size:11px;font-weight:850}.bf-order-status{display:inline-flex;border-radius:999px;padding:3px 7px;font-weight:900;font-size:10px}.bf-order-status.pending{background:#fff0f4;color:#d95580}.bf-order-status.making{background:#fff7e8;color:#a66a12}.bf-order-status.ready{background:#eef8ff;color:#337aa5}.bf-order-status.printing{background:#f0efff;color:#6458b6}.bf-order-status.done{background:#edf9f2;color:#278158}.bf-order-status.void{background:#f1eeee;color:#85797e}
      .bf-order-actions{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}.bf-order-actions a,.bf-order-actions button{border:1px solid #edc4d0;background:#fff;color:#d95580;border-radius:999px;padding:6px 9px;font-size:11px;font-weight:850;text-decoration:none;cursor:pointer}.bf-order-actions button:disabled,.bf-order-status-row select:disabled{opacity:.5;cursor:not-allowed}.bf-order-actions .danger{color:#d94d61;border-color:#efc0c9}.bf-order-actions .voidbtn{color:#8a6c35;border-color:#ead8b7}.bf-order-empty{padding:50px 20px;text-align:center;color:#aaa;background:#fff;border:1px solid var(--line);border-radius:18px}
      .bf-order-printstate{font-size:10px;color:#796b72;margin-top:6px;line-height:1.5}
      .bf-order-printstate.warn{color:#bd4b60;font-weight:850}
      .bf-order-revisions{font-size:12px;line-height:1.55;margin-top:8px;color:#51484c;overflow-wrap:anywhere}
      .bf-order-revisions a{color:#a5365e}.bf-order-history{margin-top:8px;font-size:12px;overflow-wrap:anywhere}
      .bf-order-history summary{cursor:pointer;color:#a5365e;min-height:32px;align-content:center}
      .bf-order-history h4{font-size:12px;margin:8px 0 4px}
      .bf-order-history ul{margin:0 0 8px;padding-inline-start:17px}.bf-order-history li{margin-bottom:4px}
      .bf-print-message{flex-basis:100%;font-size:12px;line-height:1.5;overflow-wrap:anywhere}.bf-order-actions .print-primary{min-height:44px;background:#fff1f6;border-color:#eaa4bd;color:#ad3f67}
      .bf-order-actions .print-blocked{font-size:11px;color:#bf4d62;font-weight:850}
      .bf-order-page{position:relative;z-index:1;display:flex;justify-content:center;align-items:center;gap:10px;padding:12px;color:#82757a;font-size:12px}.bf-order-page button{min-height:44px;border:1px solid #edc4d0;background:#fff;color:#d95580;border-radius:999px;padding:8px 18px;font-weight:850}
      @media(max-width:800px){.bf-order-summary{grid-template-columns:repeat(3,minmax(0,1fr))}}
      @media(max-width:700px){.bf-order-tools{position:static}.bf-order-grid{grid-template-columns:1fr}.bf-order-card{grid-template-columns:82px minmax(0,1fr)}.bf-order-thumb{width:82px;height:108px}.bf-order-summary{grid-template-columns:repeat(2,minmax(0,1fr))}}
      /* Interactive order actions must be hit-testable after scrolling in Safari.
         Generic card content-visibility deferral can swallow a real click while
         WebKit replaces its estimated offscreen layout with the actual card. */
      #bf-order-manager .bf-order-card{content-visibility:visible}
    `;document.head.appendChild(s);
  }

  function ensureUi(){
    installCss();
    const view=document.getElementById('view-orders');if(!view)return null;
    const panel=view.querySelector('.panel');if(!panel)return null;
    if(document.getElementById('bf-order-manager'))return document.getElementById('bf-order-manager');
    panel.innerHTML=`<div id="bf-order-manager">
      <div class="bf-order-tools">
        <input id="bf-order-search" type="search" placeholder="搜尋訂單編號、客人、型號、殼款…">
        <button class="bf-order-chip active" data-range="today">今天</button><button class="bf-order-chip" data-range="yesterday">昨天</button><button class="bf-order-chip" data-range="7d">近 7 天</button><button class="bf-order-chip" data-range="all">全部日期</button>
        <input id="bf-order-date" type="date" title="指定日期">
        <select id="bf-order-status-filter"><option value="全部">全部狀態</option>${STATUSES.map(x=>`<option value="${e(x)}">${e(x)}</option>`).join('')}</select>
        <button class="btn alt mini" id="bf-order-reload"><i class="fa-solid fa-rotate"></i> 重新整理</button>
      </div>
      <div class="bf-order-summary" id="bf-order-summary"></div>
      <div id="bf-order-list"><div class="bf-order-empty">讀取訂單中…</div></div><div id="bf-order-page" class="bf-order-page" aria-live="polite"><span data-order-page-label></span><button type="button" data-order-more hidden>顯示更多</button></div>
    </div>`;
    let searchTimer;document.getElementById('bf-order-search').addEventListener('input',ev=>{query=ev.target.value.trim();exactOrderId='';clearTimeout(searchTimer);searchTimer=setTimeout(()=>refreshOrders(true),300)});
    document.querySelectorAll('[data-range]').forEach(b=>b.onclick=()=>{dateMode=b.dataset.range;exactDate='';exactOrderId='';document.getElementById('bf-order-date').value='';document.querySelectorAll('[data-range]').forEach(x=>x.classList.toggle('active',x===b));refreshOrders(true)});
    document.getElementById('bf-order-date').onchange=ev=>{exactDate=ev.target.value||'';exactOrderId='';if(exactDate){dateMode='exact';document.querySelectorAll('[data-range]').forEach(x=>x.classList.remove('active'));}refreshOrders(true)};
    document.getElementById('bf-order-status-filter').onchange=ev=>{statusFilter=ev.target.value||'全部';exactOrderId='';refreshOrders(true)};
    document.getElementById('bf-order-reload').onclick=()=>refreshOrders(true);
    document.querySelector('[data-order-more]').addEventListener('click',loadMoreOrders);
    document.getElementById('bf-order-manager').addEventListener('change',ev=>{
      const sel=ev.target.closest('[data-order-status]');if(!sel)return;
      const orderId=sel.dataset.orderStatus,newStatus=sel.value,oldStatus=sel.dataset.currentStatus||'待處理';
      sel.disabled=true;window.bfSetOrderStatus(orderId,newStatus).catch(()=>{sel.value=oldStatus}).finally(()=>{sel.disabled=false});
    });
    document.getElementById('bf-order-manager').addEventListener('click',ev=>{
      const btn=ev.target.closest('[data-order-action]');if(!btn)return;
      if(btn.dataset.orderAction==='print')return window.BenfuwanPrintCenter?.openOrder(btn.dataset.orderId);
      if(btn.dataset.orderAction==='source-order')return window.BenfuwanOrdersV3.openOrder(btn.dataset.orderId);
      if(btn.dataset.orderAction==='print-resend'&&ev.detail>1)return;
      if(btn.dataset.orderAction.startsWith('print-'))return runPrintAction(btn.dataset.orderId,btn.dataset.orderAction);
      window.bfOrderAction(btn.dataset.orderId,btn.dataset.orderAction);
    });
    document.getElementById('bf-order-manager').addEventListener('toggle',ev=>{
      const details=ev.target;
      if(details.matches('[data-order-history]')&&details.open)loadOrderHistory(details);
    },true);
    return document.getElementById('bf-order-manager');
  }

  function filters(){
    const p=new URLSearchParams({limit:'200',offset:String(nextOffset),before:String(before||Math.floor(Date.now()/1000))});
    if(query)p.set('q',query);
    if(statusFilter!=='全部')p.set('status',statusFilter);
    if(exactOrderId)p.set('order_id',exactOrderId);
    const day=dateMode==='today'?todayKey():dateMode==='yesterday'?todayKey(-1):dateMode==='exact'?exactDate:'';
    if(day){p.set('date_from',day);p.set('date_to',day)}
    if(dateMode==='7d')p.set('date_from',todayKey(-6));
    return p;
  }

  function renderSummary(data){
    const sum=document.getElementById('bf-order-summary');if(!sum)return;
    const live=data.filter(x=>(x.status||'待處理')!=='作廢');
    const count=s=>data.filter(x=>(x.status||'待處理')===s).length;
    const ready=live.filter(x=>x.has_print).length;
    sum.innerHTML=`
      <div class="bf-order-kpi"><b>${data.length}</b><small>目前顯示</small></div>
      <div class="bf-order-kpi"><b>${count('待處理')}</b><small>待處理</small></div>
      <div class="bf-order-kpi"><b>${count('製作中')}</b><small>製作中</small></div>
      <div class="bf-order-kpi"><b>${count('待列印')+count('列印中')}</b><small>列印流程</small></div>
      <div class="bf-order-kpi"><b>${count('已完成')}</b><small>已完成</small></div>
      <div class="bf-order-kpi"><b>${ready}/${live.length}</b><small>已有生產圖</small></div>`;
  }

  function render(){
    ensureUi();const list=document.getElementById('bf-order-list');if(!list)return;
    const ordinary=pinnedOrder?rows.filter(row=>row.order_id!==pinnedOrder.order_id):rows;
    const data=pinnedOrder?[pinnedOrder,...ordinary]:ordinary;renderSummary(data);
    const pager=document.getElementById('bf-order-page');if(pager){
      const label=pager.querySelector('[data-order-page-label]'),more=pager.querySelector('[data-order-more]');
      if(label)label.textContent=`目前顯示 ${data.length} 筆${hasMore?'・還有更多':''}`;
      if(more)more.hidden=!hasMore;
    }
    if(!data.length){list.innerHTML='<div class="bf-order-empty">這個條件目前沒有訂單</div>';return}
    const pin=pinnedOrder?`<section class="bf-order-day"><div class="bf-order-day-head">最近送印的修改訂單</div><div class="bf-order-grid">${cardHtml(pinnedOrder)}</div></section>`:'';
    const days=new Map();ordinary.forEach(r=>{const f=fmtParts(r.time);if(!days.has(f.key))days.set(f.key,{label:f.label,rows:[]});days.get(f.key).rows.push({...r,_fmt:f})});
    list.innerHTML=pin+[...days.entries()].sort((a,b)=>b[0].localeCompare(a[0])).map(([key,g])=>{
      const groups={上午:[],下午:[],晚上:[]};g.rows.sort((a,b)=>Number(b.time||0)-Number(a.time||0)).forEach(r=>groups[period(r._fmt.hour)].push(r));
      const sections=Object.entries(groups).filter(([,arr])=>arr.length).map(([p,arr])=>`<div class="bf-order-period">${p}・${arr.length} 筆</div><div class="bf-order-grid">${arr.map(cardHtml).join('')}</div>`).join('');
      return `<section class="bf-order-day"><div class="bf-order-day-head"><span>${e(g.label)}</span><small>${g.rows.length} 筆</small></div>${sections}</section>`;
    }).join('');
  }

  function statusOptions(o){
    const current=o.status||'待處理';
    return STATUSES.filter(x=>x!=='作廢').map(s=>{
      const disabled=PRINT_REQUIRED.has(s)&&!o.has_print?' disabled':'';
      return `<option value="${e(s)}"${s===current?' selected':''}${disabled}>${e(s)}${disabled?'（需生產圖）':''}</option>`;
    }).join('');
  }

  function versionLabel(job){
    if(job.version)return `V${Number(job.version)}`;
    return job.manual_independent?'獨立重印':'原訂單';
  }

  function printRecordTime(job){
    if(job.sent_at)return `傳送 ${printTime(job.sent_at)}`;
    if(job.vendor_taskid&&job.last_reconciled_at)return `查核確認 ${printTime(job.last_reconciled_at)}`;
    return `建立 ${printTime(job.created_at)}`;
  }

  async function loadOrderHistory(details){
    if(details.dataset.loaded)return;
    const body=details.querySelector('[data-history-body]');
    details.dataset.loaded='loading';
    body.textContent='讀取紀錄中…';
    try{
      const orderId=encodeURIComponent(details.dataset.orderHistory);
      const {versions,attempts}=await printApi('/api/admin/print/order-history/'+orderId);
      const versionRows=versions.map(row=>`<li>V${Number(row.version)}${row.version===1?'（原始設計）':''} · ${e(printTime(row.saved_at))}
        ${row.production_url?` · <a href="${e(row.production_url)}" target="_blank" rel="noopener">生產圖</a>`:row.version>1?' · 尚無生產圖':''}</li>`);
      const attemptRows=attempts.map(job=>`<li>第 ${Number(job.attempt_no)} 次 · ${e(versionLabel(job))} · ${e(job.state_label)}
        ${job.vendor_taskid?` · 瑞印 ${e(job.vendor_taskid)}`:''}
        <br>${e(printRecordTime(job))}</li>`);
      body.innerHTML=`<h4>設計版本</h4>${versionRows.length?`<ul>${versionRows.join('')}</ul>`:'<p>無設計版本紀錄</p>'}
        <h4>送印紀錄</h4>${attemptRows.length?`<ul>${attemptRows.join('')}</ul>`:'<p>尚未建立列印任務</p>'}`;
      details.dataset.loaded='ready';
    }catch(err){
      delete details.dataset.loaded;
      body.textContent='暫時無法讀取紀錄，請收合後再開啟。';
    }
  }

  function cardHtml(o){
    const total=Number(o.total||((o.price||0)*(o.quantity||1)))||0;
    const remake=Boolean(o.remake_source_id);
    const current=o.status||'待處理',isVoid=current==='作廢';
    const summary=printSummaries.get(o.order_id);
    const job=summary?.job||null,printState=job?.state||'';
    const revision=summary?.latest_revision,production=summary?.latest_production,lastSent=summary?.last_sent;
    const physical=Boolean(summary?.physical_activity||job?.started_at||job?.completed_at||job?.ambiguous_operation==='prior_attempt_activity');
    const printBusy=printActionsBusy.has(o.order_id);
    const disabled=printBusy?' disabled':'';
    const printAction=`<button class="print-primary" data-order-action="print-resend" data-order-id="${e(o.order_id)}"${disabled}>${printBusy?'正在傳送…':'↻ 重新送任務'}</button>`;
    const printMessage=printMessages.get(o.order_id)||'';
    const printLabel=!summary?'列印狀態暫時無法確認，請前往列印中心查核':job?`最新送印狀態 · ${e(versionLabel(job))} · ${e(job.state_label||printState)} · 第 ${Number(job.attempt_no||1)} 次${job.vendor_taskid?` · 瑞印 ${e(job.vendor_taskid)}`:''}`:'尚未建立列印任務';
    const previewUrl=production?.preview_url||o.mockup_url;
    const preview=`<a href="${e(production?.production_url||previewUrl)}" target="_blank" rel="noopener"><img class="bf-order-thumb" loading="lazy" decoding="async" src="${e(previewUrl)}" alt="${production?`V${Number(production.version)} 生產圖`:'原訂單預覽'}" onerror="this.style.opacity=.15"></a>`;
    return `<article class="bf-order-card${isVoid?' void':''}">
      <div>${previewUrl?preview:'<div class="bf-order-thumb empty">無預覽</div>'}</div>
      <div>
        <div class="bf-order-id">${e(o.order_id)} ${remake?'<span class="bf-order-status making">重製訂單</span>':''} <span class="bf-order-status ${statusClass(current)}">${e(current)}</span></div>
        <div class="bf-order-time">${o._fmt?e(o._fmt.time):`成立 ${e(printTime(Number(o.time)*1000))}`}</div>
        <div class="bf-order-meta"><b>${e(o.model||'')}</b>・${e(o.style||'')}<br>${e(o.customer_name||'')}｜${e(o.payment_method||'')}｜${Number(o.quantity||1)} 件<br>${remake?`來源訂單 ${e(o.remake_source_id)}`:`<span class="bf-order-price">NT$ ${total.toLocaleString()}</span>`}</div>
        <div class="bf-order-ready"><span class="bf-ready-badge ${o.has_mockup?'ok':'bad'}">${o.has_mockup?'✓ 預覽圖':'✕ 缺預覽圖'}</span><span class="bf-ready-badge ${o.has_print?'ok':'bad'}">${o.has_print?'✓ 高清生產圖':'✕ 缺生產圖'}</span></div>
        <div class="bf-order-printstate${(!summary||physical)?' warn':''}">${printLabel}</div>
        ${remake&&job?.last_error?`<div class="bf-order-printstate warn">${e(job.last_error)}</div>`:''}
        ${revision||lastSent?`<div class="bf-order-revisions">
          ${revision?`<div>最近修改 · V${Number(revision.version)} · ${e(printTime(revision.saved_at))}${revision.production_url?'':' · 尚無生產圖'}</div>`:''}
          ${production?`<div><a href="${e(production.production_url)}" target="_blank" rel="noopener">最新生產圖 V${Number(production.version)}</a></div>`:''}
          ${lastSent?`<div>最近${e(printRecordTime(lastSent))} · ${e(versionLabel(lastSent))}
            ${lastSent.id!==job?.id?` · ${e(lastSent.state_label)}`:''}<br>瑞印任務編號 <strong>${e(lastSent.vendor_taskid)}</strong></div>`:''}
        </div>`:''}
        ${summary?`<details class="bf-order-history" data-order-history="${e(o.order_id)}"><summary>版本與送印紀錄</summary><div data-history-body aria-live="polite"></div></details>`:''}
        ${isVoid?'':`<div class="bf-order-status-row"><span style="font-size:10px;color:#887a80">生產狀態</span><select data-order-status="${e(o.order_id)}" data-current-status="${e(current)}">${statusOptions(o)}</select></div>`}
        <div class="bf-order-actions">
          <a href="/admin/order-design/${encodeURIComponent(o.order_id)}" target="_self">重新編輯設計</a>
          ${o.print_url?`<a href="${e(o.print_url)}" target="_blank" rel="noopener"><i class="fa-solid fa-file-arrow-down"></i> ${production?'原始生產圖':'生產圖'}</a>`:''}
          ${!isVoid&&o.has_print?`<button data-order-action="print" data-order-id="${e(o.order_id)}">前往列印中心</button>`:''}
          ${remake?`<button data-order-action="source-order" data-order-id="${e(o.remake_source_id)}">查看來源訂單</button>`:printAction}
          <div class="bf-print-message" role="status" aria-live="polite">${e(printMessage)}</div>
          ${isVoid?`<button data-order-action="restore" data-order-id="${e(o.order_id)}">恢復</button>`:`<button class="voidbtn" data-order-action="void" data-order-id="${e(o.order_id)}">作廢</button>`}
          ${remake?'':`<button class="danger" data-order-action="delete" data-order-id="${e(o.order_id)}">刪除</button>`}
        </div>
      </div>
    </article>`;
  }

  async function printApi(url,payload=null,operation='',identity='',newClick=false){
    const slot=operation?`bf-print:${operation}:${identity}`:'';
    let key='';
    if(slot){
      key=(!newClick&&sessionStorage.getItem(slot))||crypto.randomUUID();
      sessionStorage.setItem(slot,key);
    }
    const opts=payload?{method:'POST',headers:{'Content-Type':'application/json','Idempotency-Key':key},body:JSON.stringify({...payload,idempotency_key:key})}:{cache:'no-store'};
    const response=await fetch(url,opts);
    let result={};
    try{result=await response.json()}catch(ignore){}
    if(!response.ok||result.status!=='success'){
      const error=new Error(result.msg||('HTTP '+response.status));
      error.code=result.code||'';
      // Definitive backend rejections finish their idempotency request as
      // FAILED. Reusing that key would only replay the stale result, never
      // re-contact the vendor. Transport/unknown errors must retain the key.
      const definite=new Set([
        'VENDOR_REJECTED','RECONCILE_FAILED','BAD_PRINT_STATE',
        'PROFILE_MISSING','VENDOR_NOT_READY','PRODUCTION_STYLE_NOT_CONFIGURED',
        'REPRINT_REQUIRED','RECONCILE_REQUIRED_CONFIRMED','STALE_PRINT_ATTEMPT',
        'CONCURRENT_OPERATION','JOB_NOT_FOUND','VOID_ORDER','PRINT_FILE_REQUIRED',
        'SKU_BINDING_REQUIRED','BAD_REQUEST','IDEMPOTENCY_CONFLICT',
        'BAD_CONFIRMATION','VENDOR_TASK_STILL_EXISTS','PRODUCTION_REBUILD_FAILED',
        'ACTIVE_PRINT_JOB','MANUAL_REPRINT_AUTH_REQUIRED',
      ]);
      if(slot&&definite.has(error.code))sessionStorage.removeItem(slot);
      throw error;
    }
    if(slot)sessionStorage.removeItem(slot);
    return result;
  }

  async function latestPrintSummary(orderId){
    const url='/api/admin/print/order-summaries?'+new URLSearchParams({order_ids:orderId});
    const result=await printApi(url);
    const summary=result.jobs?.[orderId];
    if(!summary||typeof summary!=='object')throw new Error('無法確認這筆訂單最新列印任務，請到列印中心查核');
    return summary;
  }

  async function runPrintAction(orderId,action){
    if(printActionsBusy.has(orderId))return;
    const prompts={
      'print-prepare':'確定將原訂單已儲存的生產圖推送到銳印？不會重新建立訂單或啟動實體打印。',
      'print-send':'確定把這筆已準備的任務送到銳印？仍須在銳印軟體人工確認。',
      'print-retry':'確定重新推送？會沿用客人的原始排版與生產資料，不需重新設計；僅在前次任務明確失敗或取消後才允許。',
      'print-manual-retry':'這筆任務的銳印接收結果尚不明確。只有你親自確認銳印待列印、歷史、完成及實體輸出都沒有原任務，才能繼續；仍存在重複列印風險。要核對嗎？',
      'print-reconcile':'查核銳印目前的任務狀態？查核不會建立新任務或開始打印。',
      'print-resend':null,
    };
    if(!Object.hasOwn(prompts,action))return;
    if(prompts[action]&&!confirm(prompts[action]))return;
    printActionsBusy.add(orderId);render();
    try{
      if(action==='print-resend'){
        printMessages.set(orderId,'正在把原生產圖重新送到銳印，請勿重複操作…');render();
        const sent=(await printApi('/api/admin/print/manual-reprint',{
          order_id:orderId
        },'manual-reprint',orderId,true)).job;
        if(!sent?.vendor_taskid&&!['SENDING','QUEUED','PRINTING','COMPLETED','UNKNOWN'].includes(sent?.state))
          throw new Error('重印任務狀態未確認，請前往列印中心查核');
        printMessages.set(orderId,sent?.state==='UNKNOWN'
          ?'UNKNOWN：本次傳送結果不明，不會自動重試。再次點擊會新增獨立重印任務，請留意銳印可能已有原任務。'
          :sent?.state==='SENDING'?'本次任務仍在傳送中，不會自動重複送出。再次點擊會建立新的獨立任務。'
          :'任務已送到銳印 ✓；仍須在銳印軟體人工確認打印。');
        await refreshOrders(true);
        return;
      }
      let summary=await latestPrintSummary(orderId),job=summary.job;
      if(summary.physical_activity&&action!=='print-reconcile')
        throw new Error('歷史任務已出現實體列印紀錄，禁止重推，請人工確認');
      if(action==='print-reconcile'){
        if(!job||!['UNKNOWN','SENDING','QUEUED','STARTING','CANCELING'].includes(job.state))
          throw new Error('最新列印任務目前不需要雲端查核，請重新整理');
        await printApi('/api/admin/print/reconcile',{job_id:job.id},'reconcile',job.id);
      }else{
        let sendJob=job;
        if(action==='print-prepare'){
          if(job)throw new Error('列印任務已被建立，請重新整理狀態後操作');
          sendJob=(await printApi('/api/admin/print/prepare',{order_id:orderId},'prepare',orderId)).job;
        }else if(action==='print-retry'){
          if(!job||!['FAILED','CANCELED'].includes(job.state))
            throw new Error('最新列印任務已變更，只有明確失敗／取消的任務可重新推送');
          sendJob=(await printApi('/api/admin/print/retry',{job_id:job.id},'retry',job.id)).job;
        }else if(action==='print-manual-retry'){
          if(!job||job.state!=='UNKNOWN'||summary.physical_activity||job.ambiguous_operation||!job.vendor_taskid||!job.sent_at||!job.last_reconciled_at)
            throw new Error('原任務狀態已更新，或未完成銳印查核；請重新整理');
          const taskId=String(job.vendor_taskid);
          const typed=prompt('請到銳印核對待列印、歷史、完成紀錄及實體輸出。確認全部沒有原任務後，請輸入舊 Task ID：'+taskId);
          if(typed===null)return;
          if(typed.trim()!==taskId)throw new Error('Task ID 不符合，已取消重推');
          if(!confirm('最後確認：銳印確實找不到 Task ID '+taskId+'，也沒有實際印出。系統將保留舊任務、建立新 attempt 並重新推送；可能仍有重複列印風險。確定？'))return;
          sendJob=(await printApi('/api/admin/print/manual-missing-retry',{
            job_id:job.id,vendor_taskid:taskId,
            operator_confirmation:'VERIFIED_RUIYIN_HISTORY_AND_NO_PHYSICAL_OUTPUT'
          },'manual-missing-retry',job.id)).job;
        }else if(action==='print-send'){
          if(!job||job.state!=='PREPARED'||!job.profile_complete)
            throw new Error('最新任務不是可送出的待送狀態');
        }
        if(sendJob?.state==='PREPARED'){
          const sent=(await printApi('/api/admin/print/send',{job_id:sendJob.id},'send',sendJob.id)).job;
          if(!sent?.vendor_taskid)
            throw new Error('已提交列印任務，但尚未確認銳印 Task ID，請查核最新狀態');
        }else if(!['SENDING','QUEUED','PRINTING','COMPLETED'].includes(sendJob?.state)){
          throw new Error('新任務狀態未確認，請查核列印中心');
        }
      }
      printMessages.set(orderId,'任務已送到銳印 ✓；仍須在銳印軟體人工確認打印。');
      await refreshOrders(true);
    }catch(err){
      printMessages.set(orderId,action==='print-resend'&&(!err.code||err.code==='RECONCILE_REQUIRED'||err.code==='PRINT_UNAVAILABLE')
        ?'本次傳送未確認（UNKNOWN）；不會自動重試。再次點擊會新增獨立任務，可能重複，請在銳印核對。 '+(err.message||'')
        :'操作未完成：'+(err.message||'請到列印中心查核'));
      try{await refreshOrders(true)}catch(ignore){}
      alert((err.code==='REPRINT_REQUIRED'?'禁止重複列印：':'列印操作未完成：')+(err.message||'請前往列印中心查核最新狀態，勿連續重送'));
    }finally{
      printActionsBusy.delete(orderId);
      render();
    }
  }

  async function requestAction(orderId,action,newStatus=''){
    const slot='bf-action:'+orderId+':'+action+':'+newStatus;
    const key=sessionStorage.getItem(slot)||crypto.randomUUID();sessionStorage.setItem(slot,key);
    const payload={order_id:orderId,action,idempotency_key:key};if(newStatus)payload.new_status=newStatus;
    const r=await fetch('/api/admin/order_action',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});let j={};try{j=await r.json()}catch(e){}
    if(!r.ok||j.status!=='success')throw new Error(j.msg||('HTTP '+r.status));
    sessionStorage.removeItem(slot);
    return j;
  }

  window.bfSetOrderStatus=async function(orderId,newStatus){
    try{await requestAction(orderId,'set_status',newStatus);await refreshOrders(true)}catch(err){alert(err.message||'更新訂單狀態失敗');throw err}
  };

  window.bfOrderAction=async function(orderId,action){
    if(action==='void'&&!confirm('確定將這筆訂單標記為「作廢」？資料與生產圖會保留。'))return;
    if(action==='restore'&&!confirm('確定恢復這筆訂單為「待處理」？'))return;
    if(action==='delete'){
      if(!confirm('請先作廢。刪除後訂單不再顯示，財務與庫存異動仍保留，確定刪除？'))return;
      if(!confirm('最後確認：永久刪除後無法復原。'))return;
    }
    try{await requestAction(orderId,action);await refreshOrders(true)}catch(err){alert(err.message||'訂單操作失敗')}
  };

  async function loadRecentRevisionOrder(){
    try{
      const orderId=returnedOrderId||(await printApi('/api/admin/print/recent-revision-order')).order_id;
      if(!orderId)return null;
      const response=await printApi('/api/admin/get_orders?'+new URLSearchParams({order_id:orderId,limit:'1'}));
      return response.data?.[0]||null;
    }catch(err){
      console.warn('[ORDERS] recent revision unavailable',err);
      return null;
    }
  }

  async function runOrdersFetch(append,version){
    loading=true;ensureUi();const list=document.getElementById('bf-order-list');
    const showRecent=!exactOrderId&&!query&&statusFilter==='全部'&&['today','all'].includes(dateMode);
    if(!append){
      rows=[];pinnedOrder=null;nextOffset=0;before=Math.floor(Date.now()/1000);hasMore=false;
      if(list)list.innerHTML='<div class="bf-order-empty">重新整理中…</div>';
    }
    const recent=!append&&showRecent?loadRecentRevisionOrder():null;
    try{
      const r=await fetch('/api/admin/get_orders?'+filters(),{cache:'no-store'});let j={};try{j=await r.json()}catch(e){}
      if(!r.ok||j.status!=='success')throw new Error(j.msg||('HTTP '+r.status));if(version!==requestVersion)return;
      const incoming=Array.isArray(j.data)?j.data:[];
      rows=append?rows.concat(incoming):incoming;before=Number(j.before)||before;nextOffset=Number(j.next_offset)||rows.length;hasMore=!!j.has_more;
      if(!append)printSummaries=new Map();
      if(recent){
        const order=await recent;
        if(version!==requestVersion)return;
        pinnedOrder=order;
        returnedOrderId='';
      }
      render();
      try{
        const ids=[...new Set([...incoming.map(o=>String(o.order_id||'')),pinnedOrder?.order_id].filter(Boolean))];
        const pending=ids.filter(id=>!printSummaries.has(id));
        for(let start=0;start<pending.length;start+=200){
          const ids=pending.slice(start,start+200);
          const endpoint='/api/admin/print/order-summaries?'+new URLSearchParams({order_ids:ids.join(',')});
          const response=await printApi(endpoint);
          if(version!==requestVersion)return;
          printVendorReady=!!response.vendor_ready;
          printVendorConnected=!!response.vendor_connected;
          for(const id of ids){
            if(!response.jobs?.[id])throw new Error('部分列印任務狀態缺失');
            printSummaries.set(id,response.jobs[id]);
          }
        }
      }catch(err){
        if(version!==requestVersion)return;
        console.warn('[ORDERS] print summary unavailable',err);
      }
      render();
    }catch(err){if(version===requestVersion&&list)list.innerHTML=`<div class="bf-order-empty" style="color:#d94d61">${e(err.message||'讀取失敗')}</div>`}
    finally{if(version===requestVersion)loading=false}
  }
  function fetchOrdersPage(append=false,force=false){
    if(loading&&!force)return activeRequest||Promise.resolve();
    const version=++requestVersion;
    const promise=runOrdersFetch(append,version);
    activeRequest=promise;
    return promise.finally(()=>{if(version===requestVersion&&activeRequest===promise)activeRequest=null});
  }
  function filterIntentKey(){
    return JSON.stringify([query,statusFilter,dateMode,exactDate,exactOrderId]);
  }
  function loadMoreOrders(){
    const intent=filterIntentKey();
    // A refresh with the same filters must not eat a real user click. Wait for
    // the active refresh, then append the current next page. Only discard the
    // click when the actual search/filter/exact-order intent changed.
    const append=()=>{
      if(intent!==filterIntentKey()||!hasMore)return Promise.resolve();
      return fetchOrdersPage(true,false);
    };
    if(loading)return (activeRequest||Promise.resolve()).then(append);
    return append();
  }
  window.refreshOrders=function(force=false){
    return fetchOrdersPage(false,!!force);
  };
  window.BenfuwanOrdersV3={openOrder(orderId){
    exactOrderId=String(orderId||'');dateMode='all';query='';statusFilter='全部';exactDate='';
    const search=document.getElementById('bf-order-search');if(search)search.value='';
    const status=document.getElementById('bf-order-status-filter');if(status)status.value='全部';
    document.querySelectorAll('[data-range]').forEach(x=>x.classList.toggle('active',x.dataset.range==='all'));
    document.querySelector('.nav button[data-view="orders"]')?.click();refreshOrders(true);
  }};

  function boot(){
    const manager=ensureUi();let sent=null;
    try{
      sent=JSON.parse(sessionStorage.getItem('bf-revision-sent')||'null');
      sessionStorage.removeItem('bf-revision-sent');
    }catch(_){}
    if(manager&&sent&&/^[A-Za-z0-9-]{1,100}$/.test(sent.orderId)&&Number.isInteger(sent.version)&&typeof sent.task==='string'&&sent.task){
      const notice=document.createElement('p');notice.id='bf-order-revision-sent';notice.className='bf-order-kpi';
      notice.setAttribute('role','status');
      notice.textContent=`${sent.remake?'重製訂單 '+sent.orderId:'V'+sent.version} 傳送成功 · 瑞印任務編號 ${sent.task}`;
      manager.prepend(notice);
      returnedOrderId=sent.orderId;
      if(!document.getElementById('view-orders')?.classList.contains('active')){
        document.querySelector('.nav button[data-view="orders"]')?.click();
      }
      window.scrollTo(0,0);
    }
    refreshOrders();
    console.info('[ADMIN] order center v3 enabled: production workflow + print readiness');
  }
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',boot,{once:true});else boot();
})();
