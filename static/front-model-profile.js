/* 本福丸前台：型號 × 殼款預覽／打印資料契約。缺少正式設定時一律 fail closed。 */
(function () {
  'use strict';
  if (window.__benfuwanModelProfileInstalled) return;
  window.__benfuwanModelProfileInstalled = true;

  const LEGACY_CRYSTAL_STYLE_ID = 'style_1789287807818';
  const text = value => String(value || '').trim();
  const filmFrames = new Map();
  const filmLoads = new Map();
  const products = window.BenfuwanProducts;
  const isFilm = model => products.type(model) === 'camera_film';

  function editorGeometry(model, profile, sourceFrame) {
    const width = Math.max(1, Math.round(profile.printW * 3));
    if (!isFilm(model)) return { width, height: Math.max(1, Math.round(profile.printH * 3)) };
    if(profile.filmFrame && profile.filmFrame.version!=='physical-film-edge-v1')return {width,height:width*profile.printH/profile.printW};
    const frame = sourceFrame || filmFrames.get(profile.printUrl);
    if (!frame) throw new Error('背膜刀模尚未載入，請稍後再試。');
    // Fabric logical dimensions may be fractional: do not round each axis
    // independently and distort the source frame. Raster backing rounds later.
    return { width, height: width * frame.height / frame.width };
  }

  async function prepareEditorGeometry(model, styleId) {
    const profile = profileFor(model, styleId);
    if (!isFilm(model)||(profile.filmFrame && profile.filmFrame.version!=='physical-film-edge-v1')) return editorGeometry(model, profile);
    if (!filmFrames.has(profile.printUrl)) {
      if (!filmLoads.has(profile.printUrl)) {
        filmLoads.set(profile.printUrl, new Promise((resolve, reject) => {
          const img = new Image();
          const timer = setTimeout(() => finish(new Error('背膜刀模載入失敗，請稍後再試。')), 15000);
          function finish(error) {
            clearTimeout(timer); img.onload = img.onerror = null;
            if (error) reject(error);
            else { filmFrames.set(profile.printUrl, { width: img.naturalWidth, height: img.naturalHeight }); resolve(); }
          }
          img.onload = () => finish(img.naturalWidth && img.naturalHeight ? null : new Error('背膜刀模無效。'));
          img.onerror = () => finish(new Error('背膜刀模載入失敗，請稍後再試。'));
          img.src = /^(data:|blob:|\/)/.test(profile.printUrl) ? profile.printUrl : '/api/public/asset_proxy?url=' + encodeURIComponent(profile.printUrl);
        }).finally(() => filmLoads.delete(profile.printUrl)));
      }
      await filmLoads.get(profile.printUrl);
    }
    return editorGeometry(model, profile);
  }

  function rawProfileFor(model, styleId) {
    if (!model || !styleId) return null;
    if (isFilm(model) && String(model.direct_style_id || '') !== String(styleId)) return null;
    const profiles = model.case_profiles && typeof model.case_profiles === 'object' ? model.case_profiles : {};
    if (Object.prototype.hasOwnProperty.call(profiles, styleId)) return profiles[styleId] || {};
    return !isFilm(model) && styleId === LEGACY_CRYSTAL_STYLE_ID ? model : null;
  }

  function profileFor(model, styleId) {
    const raw = rawProfileFor(model, String(styleId || ''));
    const previewUrl = text(raw && raw.preview_mask_img);
    const printUrl = text(raw && raw.print_line_img);
    const printW = Number(raw && raw.print_w);
    const printH = Number(raw && raw.print_h);
    const printX = Number(raw && raw.print_x) || 0;
    const printY = Number(raw && raw.print_y) || 0;
    const printAngle = Number(raw && raw.print_angle) || 0;
    const filmBleed = Number(raw?.film_bleed_mm);
    const edge=raw?.film_bleed_source==='physical-film-edge-v1';
    const filmFrame=isFilm(model)&&raw?.film_bleed_mm!=null
      ?Object.freeze({version:edge?'physical-film-edge-v1':'physical-film-v1',width:printW,height:printH,left:printX,top:printY,
        angle:printAngle,bleed:filmBleed,...(!edge?{sources:raw.film_pages}:{}),
        ...(filmBleed>0&&printAngle%360?{rotatedXY:raw.film_rotated_xy}:{})})
      :null;
    const missing = [];
    if (!previewUrl) missing.push('preview_mask_img');
    if (!printUrl) missing.push('print_line_img');
    if (!Number.isFinite(printW) || printW <= 0) missing.push('print_w');
    if (!Number.isFinite(printH) || printH <= 0) missing.push('print_h');
    if (filmFrame && !edge && (!filmFrame.sources?.preview || !filmFrame.sources?.production)) missing.push('film_pages');
    return Object.freeze({
      ready: missing.length === 0, missing, previewUrl, printUrl, printW, printH,
      printX, printY, filmFrame,
      printAngle,
      legacy: Boolean(raw && raw === model),
    });
  }

  function audit(models, styles) {
    const activeModels = (Array.isArray(models) ? models : []).filter(model => model && model.status !== false);
    const activeStyles = (Array.isArray(styles) ? styles : []).filter(caseStyle => caseStyle && caseStyle.status !== false);
    const configured = [], incomplete = [];
    activeModels.forEach(model => activeStyles.forEach(caseStyle => {
      const key = `${String(model.id || '')}:${String(caseStyle.id || '')}`;
      (profileFor(model, caseStyle.id).ready ? configured : incomplete).push(key);
    }));
    return Object.freeze({ activeModels: activeModels.length, activeStyles: activeStyles.length, configured, incomplete });
  }

  function currentModel() {
    return (shopData.models || []).find(model => String(model.id) === String(ctx.modelId)) || null;
  }

  function currentStyle() {
    return (shopData.styles || []).find(caseStyle => String(caseStyle.id) === String(ctx.styleId)) || null;
  }

  function available(model, caseStyle) {
    return Boolean(model && caseStyle && model.status !== false && caseStyle.status !== false
      && products.ready(model, caseStyle) && profileFor(model, caseStyle.id).ready);
  }

  function availableStyles(model, styles = shopData.styles || []) {
    return styles.filter(caseStyle => available(model, caseStyle));
  }

  function blockUnconfigured(model, caseStyle) {
    if (available(model, caseStyle)) return false;
    const name = model && model.name ? `「${model.name}」` : '這個型號';
    const styleName = caseStyle && caseStyle.name ? `的「${caseStyle.name}」` : '的這個殼款';
    toast(`${name}${styleName}尚未完成生產設定，請選擇其他殼款或聯絡店家。`);
    return true;
  }

  const originalSelectModel = window.selectModel;
  window.selectModel = function (model) {
    if (!availableStyles(model).length) {
      toast('此型號尚未完成生產設定，請選擇其他型號。');
      return false;
    }
    originalSelectModel.apply(this, arguments);
    const next = document.getElementById('model-next');
    if (next) {
      next.textContent = isFilm(model) ? '開始設計' : '下一步';
      next.onclick = () => {
        const selected = currentModel();
        if (!availableStyles(selected).length) return;
        return isFilm(selected) ? startFilm() : navigate('page-style');
      };
    }
    return true;
  };

  function startFilm() {
    const model = currentModel();
    const style = (shopData.styles || []).find(s => String(s.id) === String(model?.direct_style_id) && s.status !== false);
    if (!style || !products.ready(model, style) || blockUnconfigured(model, style)) {
      toast('此鏡頭底膜尚未完成獨立商品與生產設定，請聯絡店家。');
      return false;
    }
    if (window.selectStyle(style) === false) return false;
    ctx.colorName = ''; selectedTpl = null;
    return window.startEditor(false);
  }

  // Back/history navigation and the in-editor template button cannot expose
  // phone-case choices for a film. A future film-template route can be explicit.
  const originalShowPage = window.showPage;
  window.showPage = function (id) {
    const film = isFilm(currentModel());
    if (film && ['page-style','page-template'].includes(id)) id = 'page-model';
    const templatesButton = document.querySelector('[onclick="openTemplatesInEditor()"]');
    if (templatesButton) templatesButton.style.display = film ? 'none' : '';
    const result = originalShowPage.call(this, id);
    if (id === 'page-model') renderModels();
    return result;
  };
  const originalOpenTemplates = window.openTemplatesInEditor;
  window.openTemplatesInEditor = function () {
    if (isFilm(currentModel())) return false;
    return originalOpenTemplates.apply(this, arguments);
  };

  const originalSelectStyle = window.selectStyle;
  window.selectStyle = function (caseStyle) {
    const model = currentModel();
    if (blockUnconfigured(model, caseStyle)) return false;
    originalSelectStyle.apply(this, arguments);
    const profile = profileFor(model, caseStyle.id);
    ctx.maskUrl = profile.previewUrl;
    ctx.printLineUrl = profile.printUrl;
    ctx.printX = profile.printX;
    ctx.printY = profile.printY;
    ctx.printW = profile.printW;
    ctx.printH = profile.printH;
    ctx.printAngle = profile.printAngle;
    ctx.filmFrame = profile.filmFrame;
    return true;
  };

  for (const name of ['openTemplatesFromStyle', 'startEditor']) {
    const original = window[name];
    window[name] = function () {
      if (name === 'openTemplatesFromStyle' && isFilm(currentModel())) return startFilm();
      if (blockUnconfigured(currentModel(), currentStyle())) return false;
      if (name === 'startEditor' && isFilm(currentModel()) && !editorHasSession) {
        const model = currentModel(), styleId = ctx.styleId, context = ctx, args = arguments;
        setBusy(true, '正在載入背膜刀模…');
        return prepareEditorGeometry(model, styleId).then(() => {
          if (ctx !== context || ctx.modelId !== model.id || ctx.styleId !== styleId) return false;
          return original.apply(this, args);
        }).catch(error => { console.warn('[FILM]', error); toast('背膜刀模載入失敗，請稍後再試。'); return false; })
          .finally(() => setBusy(false));
      }
      return original.apply(this, arguments);
    };
  }

  window.BenfuwanModelProfile = Object.freeze({ LEGACY_CRYSTAL_STYLE_ID, profileFor, audit, availableStyles, isFilm, editorGeometry, prepareEditorGeometry });
  if (catalogState === 'ready') {
    renderModels();
    renderStyles();
  }
})();
