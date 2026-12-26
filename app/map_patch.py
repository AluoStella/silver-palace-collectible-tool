# -*- coding: utf-8 -*-
"""Gucia Library 地图页面的“本工具增强补丁”（不修改站点文件，运行时注入）。

本工具自带的地图功能分为两类：
  1. 窗口 / 悬浮 / 进度写入：由 map_overlay.py、sync_core.py 通过 Win32 与 CDP 实现；
  2. 页面内的行为调整：由本模块提供，在打开地图窗口时自动生效。
      · 启动不自动播放音乐（把音乐开关默认置为关闭后再加载页面脚本）；
      · 左侧「全部显示 / 清空显示」按钮：「全部显示」= 除「采集物」分类外全部显示，「清空显示」= 全部隐藏；
      · 路线规划辅助：打开「路线指引」菜单时自动选中「AI计算路线」，并按悬浮地图上人物的当前位置
        预选最近的区域与起点（思维图钉），点「从此图钉出发」即可（仍可手动更改）。

注入方式（两条路都走同一份 PATCH_JS，页面升级后仍然生效）：
  · 本地离线 / 自定义站点目录 / 从 GitHub 自动部署的站点：本工具自己的本地 HTTP 服务
    （sync_core.make_server）在返回 index.html 时动态插入脚本，不落盘、不改动站点文件，
    所以重新自动部署 / 覆盖更新后，本工具的功能和修改依然保留；
  · 官方在线地图：打开页面后通过 CDP 执行同一份脚本（并在准备脚本里先把音乐开关置 0）。
"""

# <head> 最早执行的脚本：启动不自动播放音乐；同时提前写入 Gucia 的语言 / 导览 / 开场标记，
# 避免首次打开（新配置）时页面弹层再触发一次整页刷新（省 3~8 秒，也避免悬浮窗口在刷新期间被误判为已关闭）。
MUSIC_HEAD_JS = (
    "<script>try{var ls=localStorage,ss=sessionStorage;"
    "ls.setItem('sp_music','0');"
    "if(!ls.getItem('sp_lang'))ls.setItem('sp_lang','zh');"
    "ls.setItem('sp_player_language_confirmed','1');"
    "ls.setItem('sp_intro_seen_ver','v1');"
    "ls.setItem('sp_free_notice_seen','1');"
    "ss.setItem('sp_intro_seen','1');"
    "}catch(e){}</script>")
PATCH_PATH = "/__gucia_tool_patch.js"
PATCH_TAG = '<script src="%s"></script>' % PATCH_PATH

PATCH_JS = r"""(function(){
  if (window.__guciaToolPatch) return 'patched';
  window.__guciaToolPatch = true;
  function isGather(c){ return c && (c.id === 'gather' || c.name === '采集物'); }
  function anyNonGatherVisible(){
    try{
      return categories.some(function(c){ return !isGather(c) && c.items && c.items.some(function(i){ return i.visible; }); });
    }catch(e){ return false; }
  }
  function syncQuickLabel(){
    try{
      var lbl = document.getElementById('quickClearLabel'), btn = document.getElementById('btnQuickClearAll');
      if (!lbl || !btn) return;
      var on = anyNonGatherVisible();
      var txt;
      if (on) txt = (typeof uiExtra === 'function' && uiExtra('clearAll')) || '清空显示';
      else txt = (typeof uiExtra === 'function' && uiExtra('showAll')) || '全部显示';
      if (lbl.textContent !== txt) lbl.textContent = txt;
      btn.classList.toggle('has-active', on);
    }catch(e){}
  }
  function applyAllExceptGather(){
    try{
      var on = anyNonGatherVisible();
      categories.forEach(function(c){
        var g = isGather(c);
        (c.items || []).forEach(function(i){ i.visible = on ? false : !g; });
      });
      if (typeof saveItemVisibility === 'function') saveItemVisibility();
      if (typeof syncSidebarVisibility === 'function') syncSidebarVisibility();
      if (typeof renderFilterMarkers === 'function') renderFilterMarkers();
    }catch(e){}
    syncQuickLabel();
  }
  // 路线规划辅助：打开「路线指引」菜单时——
  //  1) 站点每次打开菜单都会清空模式（两个标签都没选中）→ 自动选中「AI计算路线」（「创作者路径」上游暂未发布）；
  //  2) 悬浮地图读到人物位置时 → 按地图上的当前位置预选最近的区域和起点（思维图钉），直接点「从此图钉出发」即可，仍可手动改。
  function hookRoutePreselect(){
    try{
      var menu = document.getElementById('routeMenu');
      if (!menu || menu.__guciaRouteHook) return;
      menu.__guciaRouteHook = true;
      var preselect = function(){
        try{
          if (!menu.open) return;
          if (!menu.querySelector('[data-mode].on')) {
            var sim = menu.querySelector('[data-mode="simulated"]');
            if (sim) sim.click();
          }
          if (typeof SURFACE_ROUTES === 'undefined' || typeof markerRecords === 'undefined') return;
          var api = window.__guciaOv;
          if (!api || !api.last || !api.marker || !api.marker.getElement) return;
          var mel = api.marker.getElement();
          if (!mel || mel.style.display === 'none') return;   // 室内 / 主城地图外不预选
          var py = Number(api.last[0]), px = Number(api.last[1]);
          if (!isFinite(py) || !isFinite(px)) return;
          var regSel = document.getElementById('routeRegion'), pinSel = document.getElementById('routePin');
          if (!regSel || !pinSel) return;
          var d2 = function(pos){ var dx = pos[1] - px, dy = pos[0] - py; return dx*dx + dy*dy; };
          var rdist = function(r){
            var d = Infinity, pr = markerRecords.get(r.pin);
            if (pr && pr.data && pr.data.pos) d = d2(pr.data.pos);
            (r.stops || []).forEach(function(s){
              var rec = markerRecords.get(s[0]);
              if (rec && rec.data && rec.data.pos) { var dd = d2(rec.data.pos); if (dd < d) d = dd; }
            });
            return d;
          };
          var bestReg = null, bestPin = null, best = Infinity;
          Object.keys(SURFACE_ROUTES).forEach(function(reg){
            (SURFACE_ROUTES[reg] || []).forEach(function(r){
              var d = rdist(r);
              if (d < best) { best = d; bestReg = reg; bestPin = r.pin; }
            });
          });
          if (!bestReg || !isFinite(best)) return;
          if (regSel.value !== bestReg) {
            regSel.value = bestReg;
            regSel.dispatchEvent(new Event('change', {bubbles:true}));
          }
          var has = false;
          for (var i = 0; i < pinSel.options.length; i++) if (pinSel.options[i].value === bestPin) { has = true; break; }
          if (has) pinSel.value = bestPin;
        }catch(e){}
      };
      menu.addEventListener('toggle', preselect);
    }catch(e){}
  }
  // 捕获阶段拦截「全部显示 / 清空显示」按钮，先于页面自带的点击处理执行
  document.addEventListener('click', function(ev){
    var t = ev.target;
    var btn = t && t.closest ? t.closest('#btnQuickClearAll') : null;
    if (!btn) return;
    ev.preventDefault();
    ev.stopPropagation();
    if (ev.stopImmediatePropagation) ev.stopImmediatePropagation();
    applyAllExceptGather();
  }, true);
  function hook(){
    // 接管页面自己的同步函数：按钮文案按“除采集物外是否还有可见点位”判断
    try{
      if (typeof window.syncQuickActions === 'function' && !window.syncQuickActions.__guciaPatched){
        var orig = window.syncQuickActions;
        var wrapped = function(){ var r; try{ r = orig.apply(this, arguments); }catch(e){} syncQuickLabel(); return r; };
        wrapped.__guciaPatched = true;
        window.syncQuickActions = wrapped;
      }
    }catch(e){}
    syncQuickLabel();
    hookRoutePreselect();
    try{
      var lbl = document.getElementById('quickClearLabel');
      if (lbl && window.MutationObserver){
        new MutationObserver(function(){ syncQuickLabel(); }).observe(lbl, {childList:true, characterData:true, subtree:true});
      }
      var hide = document.getElementById('hideCollectedSwitch');
      if (hide) hide.addEventListener('change', function(){ setTimeout(syncQuickLabel, 0); });
      document.addEventListener('sp:langchange', function(){ setTimeout(syncQuickLabel, 0); });
    }catch(e){}
    // 首次打开（没有保存过分类可见性）时：跳过新手引导后默认一个点位都不显示，这里设为「除采集物外全部显示」并落盘
    try{
      if (typeof categories !== 'undefined' && categories && categories.length){
        var VISKEY = 'game_map_item_visibility';
        var savedVis = null;
        try{ savedVis = localStorage.getItem(VISKEY); }catch(e){}
        if (!savedVis){
          var items = {}, expanded = {};
          categories.forEach(function(c){
            expanded[c.id] = !!c.expanded;
            (c.items || []).forEach(function(i){
              i.visible = (c.id !== 'gather');
              items[i.id] = i.visible;
            });
          });
          try{ localStorage.setItem(VISKEY, JSON.stringify({items: items, expanded: expanded})); }catch(e){}
          try{ if (typeof saveItemVisibility === 'function') saveItemVisibility(); }catch(e){}
          try{ if (typeof syncSidebarVisibility === 'function') syncSidebarVisibility(); }catch(e){}
          try{ if (typeof renderCategories === 'function') renderCategories(); }catch(e){}
          try{ if (typeof renderMarkers === 'function') renderMarkers(); else if (typeof renderFilterMarkers === 'function') renderFilterMarkers(); }catch(e){}
        }
      }
    }catch(e){}
    // 音乐：确保页面启动时不自动播放（<head> 已把 sp_music 置 0，这里再兜底暂停一次）
    try{
      var m = document.getElementById('mapMusic');
      if (m && !m.paused) m.pause();
    }catch(e){}
    if (!window.__guciaQuickTick){
      var n = 0;
      window.__guciaQuickTick = setInterval(function(){ syncQuickLabel(); if (++n > 24) { clearInterval(window.__guciaQuickTick); window.__guciaQuickTick = null; } }, 500);
    }
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', hook, {once:true});
  else hook();
  return 'patched';
})();"""



# 路线指引状态跨刷新保留：本地服务返回 route.js 时在 IIFE 末尾注入（不修改磁盘上的站点文件）。
# 原版 route.js 的 route/visited/plan/anchor 全在闭包里，页面刷新即丢；注入代码可访问闭包变量，
# 页面卸载时把当前引导状态存 sessionStorage，重载后自动恢复（同标签页刷新；结束引导/无路线不保留）。
ROUTE_PERSIST_JS = r"""
  /* __GUCIA_ROUTE_PERSIST__ */
  try{
    (function(){
      var KEY='__guciaRoutePersist_v1';
      function snap(){
        try{
          if(!route) return null;
          return {v:1, mode:activeMode, region:activeRegion, pin:route.pin,
                  onlyNew:!!filterCollected,
                  anchor:(anchor && anchor.length>=2 && anchor[0])?[anchor[0],anchor[1]]:null,
                  visited:Array.from(visited||[]),
                  plan:(plan||[]).map(function(s){return [s[0],s[1]];}), ts:Date.now()};
        }catch(e){ return null; }
      }
      function save(){
        try{
          var s=snap();
          if(s) sessionStorage.setItem(KEY, JSON.stringify(s));
          else sessionStorage.removeItem(KEY);
        }catch(e){}
      }
      var _origDraw=draw;
      draw=function(){ var r=_origDraw.apply(this, arguments); try{ save(); }catch(e){} return r; };
      var _origStop=stop;
      stop=function(){ try{ sessionStorage.removeItem(KEY); }catch(e){} return _origStop.apply(this, arguments); };
      window.addEventListener('pagehide', save);
      window.addEventListener('beforeunload', save);
      function restore(){
        try{
          var raw=sessionStorage.getItem(KEY);
          if(!raw) return 'none';
          var st=JSON.parse(raw);
          if(!st || st.v!==1) return 'bad';
          var selected=(catalog[st.mode] && catalog[st.mode][st.region])?catalog[st.mode][st.region].find(function(r){return r.pin===st.pin;}):null;
          if(!selected){ sessionStorage.removeItem(KEY); return 'no-route'; }
          mode=st.mode||'simulated';
          chooseMode(mode);
          if(regionSelect){ regionSelect.value=st.region; try{ labelOrigins(); }catch(e){} }
          if(select){ select.value=st.pin; }
          if(onlyNew) onlyNew.checked=!!st.onlyNew;
          route=selected; activeMode=st.mode||'simulated'; activeRegion=st.region;
          var valid={}; (route.stops||[]).forEach(function(s){ valid[s[0]]=s; });
          if(st.anchor && st.anchor.length>=2 && valid[st.anchor[0]]) anchor=[st.anchor[0], st.anchor[1]];
          else anchor=[route.pin, route.z];
          visited.clear();
          (st.visited||[]).forEach(function(id){ if(valid[id]) visited.add(id); });
          filterCollected=!!st.onlyNew;
          var pp=[], seen={};
          (st.plan||[]).forEach(function(s){
            if(s && s.length>=2 && valid[s[0]] && !seen[s[0]]){ seen[s[0]]=1; pp.push([s[0], s[1]]); }
          });
          plan=pp; // 保留「已走完」(空) 状态
          if(firstHint && firstHint.classList.contains('show')){ try{ firstHintClose.click(); }catch(e){} }
          try{ if(indoorOpen) IndoorMap.close(); }catch(e){}
          try{ if(provisionalView) setProvisionalView(false); }catch(e){}
          menu.open=false;
          draw(true);
          return 'ok';
        }catch(e){ return 'err:'+(e&&e.message||e); }
      }
      window.__guciaRoutePersist={save:save, snap:snap, restore:restore};
      try{ if(sessionStorage.getItem(KEY)) setTimeout(function(){ try{ restore(); }catch(e){} }, 0); }catch(e){}
    })();
  }catch(e){}
  /* __GUCIA_ROUTE_PERSIST_END__ */
"""
def inject_route_js(data):
    """给本地 route.js 末尾注入状态持久化代码（幂等；找不到 IIFE 结尾则原样返回）。"""
    if not data:
        return data
    try:
        text = data.decode("utf-8")
    except Exception:
        return data
    if "__GUCIA_ROUTE_PERSIST__" in text:
        return data
    idx = text.rfind("})();")
    if idx < 0:
        return data
    text = text[:idx] + ROUTE_PERSIST_JS + "\n" + text[idx:]
    return text.encode("utf-8")


def inject_html(data):
    """给 index.html 字节注入音乐默认关闭脚本与补丁脚本（幂等）。"""
    if not data:
        return data
    try:
        text = data.decode("utf-8")
    except Exception:
        return data
    if "__gucia_tool_patch" in text:
        return data
    low = text.lower()
    head_at = low.find("<head")
    if head_at >= 0:
        gt = text.find(">", head_at)
        if gt >= 0:
            text = text[:gt + 1] + "\n" + MUSIC_HEAD_JS + text[gt + 1:]
    else:
        text = MUSIC_HEAD_JS + "\n" + text
    body_end = text.lower().rfind("</body>")
    if body_end >= 0:
        text = text[:body_end] + PATCH_TAG + "\n" + text[body_end:]
    else:
        text = text + "\n" + PATCH_TAG + "\n"
    return text.encode("utf-8")
