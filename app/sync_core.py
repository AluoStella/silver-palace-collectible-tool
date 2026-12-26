# -*- coding: utf-8 -*-
"""白银之城 · 收集状态工具 —— 核心逻辑（无界面）：
本地静态服务 / 浏览器启动 / CDP 自动写入 / 只读同步控制器。
被两个前端共用：
  · gui.pyw       图形界面（推荐，无黑窗）
  · 自动同步.py    命令行版
"""
import base64
import contextlib
import ctypes
import io
import json
import math
import os
import random
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
import http.client
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import paths as P  # noqa: E402

MAP_DIR = P.MAP_DIR  # 默认本地地图目录（可在界面里另选）
CACHE_DIR = P.CACHE
EXPORTS_DIR = P.EXPORTS
EXPORT_JSON = os.path.join(EXPORTS_DIR, "gucia_progress_latest.json")
PROFILE_DIR = os.path.join(CACHE_DIR, "browser_profile")
ONLINE_URL = os.environ.get("GUCIA_ONLINE_URL", "https://gucia-library.pages.dev/")

import rediscover as R  # noqa: E402
import quick_export as Q  # noqa: E402
import version as V  # noqa: E402
import state_probe as SP  # noqa: E402
import map_overlay as MO  # noqa: E402
import player_track as PT  # noqa: E402
import map_patch as MP  # noqa: E402


def ts():
    return time.strftime("%H:%M:%S")


# 固定方案（事件驱动同步）参数：
# 视觉位置进入未收集点位附近时触发一次增量读取（约 2ms）；停留期间 1 秒重试、离开时补一次；
# 另外只在随机 30~60 秒兜底核对一次（没有视觉位置时 4~8 秒）；不再做固定节律高频轮询。
NEAR_ENTER = 10.0
NEAR_EXIT = 14.0
NEAR_RETRY_DELAY = 1.0
NEAR_MAX_READS = 4
RECONCILE_MIN, RECONCILE_MAX = 30.0, 60.0
RECONCILE_NO_POS_MIN, RECONCILE_NO_POS_MAX = 4.0, 8.0
AUTO_HUNT_BACKOFF = (20.0, 60.0, 180.0, 300.0)  # 自动同步开启时全内存定位失败后的自动重试退避（秒）
BG_IDLE_TICK = 0.4
FG_IDLE_TICK = 0.1

_MARKER_POS_CACHE = None
_MARKER_POS_KEY = None


def _marker_positions():
    """Gucia 点位坐标表：mid -> (lng, lat)（与 player_track 输出的 lng/lat 同一坐标系）；data.js 的 pos=[lat, lng]。
    优先读取当前本地地图站点的 data.js（Gucia 上游新增/更新区域后自动跟随），没有时用内置 docs/data.js 快照；
    本地文件 mtime/size 变化时自动重载。"""
    global _MARKER_POS_CACHE, _MARKER_POS_KEY
    cands = []
    try:
        p_local = os.path.join(MAP_DIR, "data.js")
        if os.path.isfile(p_local):
            cands.append(p_local)
    except Exception:
        pass
    try:
        cands.append(P.resource("docs", "data.js"))
    except Exception:
        pass
    for path in cands:
        try:
            st = os.stat(path)
            key = (os.path.abspath(path), int(st.st_mtime_ns), int(st.st_size))
        except Exception:
            continue
        if _MARKER_POS_CACHE is not None and _MARKER_POS_KEY == key:
            return _MARKER_POS_CACHE
        out = {}
        try:
            raw = open(path, encoding="utf-8").read()
            mm = re.search(r"const markersData = (\[.*?\]);", raw, re.S)
            if mm:
                for it in json.loads(mm.group(1)):
                    mid = str(it.get("id") or "")
                    pos = it.get("pos")
                    if mid and isinstance(pos, (list, tuple)) and len(pos) >= 2:
                        try:
                            out[mid] = (float(pos[1]), float(pos[0]))
                        except Exception:
                            pass
        except Exception:
            out = {}
        if out:
            _MARKER_POS_CACHE = out
            _MARKER_POS_KEY = key
            return out
    return {}


POLL_FAST = 2.5     # 未找到/等待场景时的基础等待间隔
POLL_SLOW = 5.0     # 长时间无游戏/等待时的上限间隔

# 悬浮小地图：三档大小（96dpi 逻辑像素）与三档不透明度（高 / 中 / 低）
# 三档小窗大小：与地图 3:2 比例一致（6144×4096），地图正好铺满不留黑边
OVERLAY_SIZES = (("small", "小", 330, 220), ("mid", "中", 480, 320), ("large", "大", 660, 440))
OVERLAY_ALPHAS = (242, 205, 170)
OVERLAY_ALPHA_LABELS = ("高", "中", "低")

# 悬浮地图页面注入的样式：隐藏与地图无关的浮层（音乐、社交栏、版权角标、首次提示），并给玩家位置标记加样式
_OVERLAY_CSS = (
    ".first-hint{display:none!important}"
    "#musicPlayer,.site-credit,.chan-rail{display:none!important}"
    # 注意：不能用 margin:0!important 清 Leaflet 的图标居中偏移（iconAnchor 靠内联 margin-left/-top:-18px 实现，
    # 清掉后图标锚点变成左上角，玩家蓝点会整体偏右下 18 CSS px）
    ".gucia-ov-player{background:transparent!important;border:0!important;width:36px!important;height:36px!important;pointer-events:none!important}"
    ".gucia-ov-player svg{display:block;width:36px;height:36px;overflow:visible;"
    "filter:drop-shadow(0 0 4px rgba(79,209,255,.95)) drop-shadow(0 1px 2px rgba(0,0,0,.85));"
    "transform:rotate(var(--gucia-h,0deg));transform-origin:50% 50%;transition:transform .12s linear}"
    # 纯净模式（gucia-ov-clean）：隐藏 Gucia 地图自带界面（侧栏、区域选择、路线、设置/主题/支持按钮、缩放条、坐标条、边框装饰、音乐/社交/版权），
    # 只保留地图、点位标记、点位详情/攻略弹层；由控制条「显示界面 / 隐藏界面」切换。
    "html.gucia-ov-clean .sidebar,html.gucia-ov-clean .sidebar-expand-btn,"
    "html.gucia-ov-clean .region-dd,html.gucia-ov-clean #regionDdPanel,html.gucia-ov-clean #routeMenu,"
    "html.gucia-ov-clean .map-frame-overlay,html.gucia-ov-clean #themeToggleBtn,"
    "html.gucia-ov-clean #settingsBtn,html.gucia-ov-clean #supportBtn,html.gucia-ov-clean #zoomBar,"
    "html.gucia-ov-clean #mapCoordReadout,html.gucia-ov-clean .site-credit,html.gucia-ov-clean #firstHint,"
    "html.gucia-ov-clean #musicPlayer,html.gucia-ov-clean .chan-rail,html.gucia-ov-clean .app-ver,"
    "html.gucia-ov-clean [class*=\"gl-credit\"]{display:none!important}"
    # 悬浮小窗常驻：隐藏页面滚动条（避免占位与视觉噪点；也不影响窗口边框测量）
    "html.gucia-ov-clean{scrollbar-width:none!important}"
    "html.gucia-ov-clean ::-webkit-scrollbar{width:0!important;height:0!important;display:none!important}"
    # 纯净模式常驻小窗时暂停 20 个思维图钉的无限脉冲光环（pinHaloPulse）：保留静态光环，避免页面每帧重绘白耗 CPU
    "html.gucia-ov-clean .pin-halo-ring{animation:none!important;opacity:.68!important}"
)
_OVERLAY_CLEAN_DEFAULT = True
_OVERLAY_MARKER_HTML = (
    '<svg viewBox="0 0 36 36" width="36" height="36">'
    '<circle cx="18" cy="18" r="13" fill="rgba(8,18,34,.50)" stroke="rgba(79,209,255,.55)" stroke-width="1.5"/>'
    '<circle cx="18" cy="18" r="7.5" fill="rgba(8,18,34,.88)" stroke="#4fd1ff" stroke-width="2"/>'
    '<path d="M18 4.5 L24.2 22 L18 18.6 L11.8 22 Z" fill="#eaf9ff" stroke="#0a1628" stroke-width="1"/>'
    '</svg>'
)
_OVERLAY_SETUP_JS = (""" (function(){try{
  var sb=document.getElementById('sidebar');
  var was=(sb&&sb.classList.contains('collapsed'))?'1':'0';
  var big=document.documentElement.classList.contains('gucia-ov-big');
  var clean=!!window.__guciaOvClean;
  document.documentElement.classList.toggle('gucia-ov-clean', clean);
  if(sb){
    if(big){ sb.classList.remove('collapsed'); window.__guciaOvManualSidebar=false; }
    else if(!window.__guciaOvManualSidebar){ sb.classList.add('collapsed'); }
  }
  var style=document.getElementById('__gucia_ov_css');
  if(!style){ style=document.createElement('style'); style.id='__gucia_ov_css'; document.head.appendChild(style); }
  style.textContent=__CSS__;
  var h=document.getElementById('firstHint'); if(h) h.classList.remove('show');
  window.__guciaOv=window.__guciaOv||{};
  var api=window.__guciaOv;
  if(typeof api.follow!=='boolean') api.follow=true;
  if(typeof api.centered!=='boolean') api.centered=false;
  if(typeof api._zoomKeep!=='boolean') api._zoomKeep=false;
  if(typeof api._zoomTs!=='number') api._zoomTs=0;
  api._lock=false;
  // 行走轨迹（借鉴 SilverRing：默认关闭，在控制条「更多 ▾」里开关，设置会记住）
  if(typeof api.trailOn!=='boolean') api.trailOn=false;
  api.trailPts=api.trailPts||[];
  if(typeof api._trailReset!=='boolean') api._trailReset=false;
  try{ if(typeof map!=='undefined'&&map){
    if(map.scrollWheelZoom) map.scrollWheelZoom.enable();
    if(map.doubleClickZoom) map.doubleClickZoom.enable();
  } }catch(e){}
  // 跟随平滑：追踪器以 8~11Hz 推送离散位置，瞬时平移地图会呈现 4~10px 的台阶跳动。
  // 逐个 rAF 手动平移实测会让 Chromium 每帧重绘 1000+ 点位（渲染 CPU 从 ~8% 涨到 ~28% 并掉帧），
  // 所以这里用 mapPane 的 CSS transition（transform 140ms linear）交给合成器做 60fps 插值：
  // 每次推送只更新一次目标位置（逻辑位置立即到位，latLngToContainerPoint / 居中误差仍精确），
  // 视觉上由浏览器平滑追上；任何非跟随的视角操作（定位重置 / 缩放 / 拖动 / 页面跳转）都先 _clearPan() 清掉过渡。
  try{ if(api._clearPan) api._clearPan(); }catch(e){}
  api._panT=0;
  api._mapPaneEl=null;
  var _markerIcon=function(){ try{ return (api.marker&&api.marker.getElement)?api.marker.getElement():null; }catch(e){ return null; } };
  var _clearPan=function(){
    try{ if(api._panT){ clearTimeout(api._panT); api._panT=0; } }catch(e){}
    try{
      if(!api._mapPaneEl && typeof map!=='undefined' && map){ api._mapPaneEl=map._mapPane || document.querySelector('.leaflet-map-pane'); }
      if(api._mapPaneEl && api._mapPaneEl.style && api._mapPaneEl.style.transition){ api._mapPaneEl.style.transition=''; }
      var _me=_markerIcon();
      if(_me && _me.style && _me.style.transition){ _me.style.transition=''; }
    }catch(e){}
  };
  api._clearPan=_clearPan;
  var _smoothPan=function(dx,dy,durMs){
    try{
      if(!api._mapPaneEl && typeof map!=='undefined' && map){ api._mapPaneEl=map._mapPane || document.querySelector('.leaflet-map-pane'); }
      var el=api._mapPaneEl;
      var ms=Math.max(40, Math.min(240, Math.round(durMs||60)));
      if(el && el.style){
        var tr='transform '+ms+'ms linear';
        if(el.style.transition!==tr) el.style.transition=tr;
        api._lock=true;
        try{ map.panBy([dx,dy], {animate:false, duration:0}); } finally{ api._lock=false; }
        if(api._panT){ clearTimeout(api._panT); }
        api._panT=setTimeout(function(){ api._panT=0; try{ if(api._mapPaneEl && api._mapPaneEl.style) api._mapPaneEl.style.transition=''; var _me=_markerIcon(); if(_me && _me.style) _me.style.transition=''; }catch(e){} }, ms+60);
      }else{
        api._lock=true;
        try{ map.panBy([dx,dy], {animate:false, duration:0}); } finally{ api._lock=false; }
      }
    }catch(e){ api._lock=false; }
  };
  // 用户手动操作地图（拖动 / 打开点位详情）时暂停跟随，避免和查看点位冲突；
  // 跟随状态下缩放（滚轮 / 页面缩放按钮 / 双击）不暂停跟随：缩放结束后自动把玩家重新放回窗口中心。
  // 点控制条「定位 / 跟随中」立即重新居中并恢复跟随。程序自己调用 setView / panBy 期间用 api._lock 屏蔽。
  try{ if(typeof map!=='undefined'&&map&&!map.__guciaFollowHooked){ map.__guciaFollowHooked=true;
    var pause=function(){ try{ if(!api._lock && api.follow){ api.follow=false; api.centered=false; } _clearPan(); }catch(e){} };
    api._pauseFollow=pause;
    // 用户拖动 / 打开点位详情 / 路线规划或搜索等任何非跟随引起的视图移动 → 暂停跟随，避免互相抢视角
    map.on('dragstart', pause);
    map.on('popupopen', pause);
    // 缩放保持跟随：记录「跟随中发生的缩放」，zoomend 后以当前缩放级别重新把玩家居中（不改变缩放级别）
    api._zoomKeep=false;
    api._zoomTs=0;
    map.on('zoomstart', function(){ try{ if(!api._lock && api.follow){ api._zoomKeep=true; api._zoomTs=Date.now(); } _clearPan(); }catch(e){} });
    map.on('zoomend', function(){ try{
      if(api._zoomKeep && api.follow && api.last && api.marker){
        api._lock=true;
        try{ map.setView(api.marker.getLatLng(), map.getZoom(), {animate:false}); } finally { api._lock=false; }
        api.centered=true;
      }
      api._zoomKeep=false;
      api._zoomTs=0;
    }catch(e){ api._lock=false; api._zoomKeep=false; api._zoomTs=0; } });
    // 容器尺寸变化（放大/还原、侧栏展开/收起、切换大小、窗口拉伸）：Leaflet 默认只保持「旧地图中心」，
    // 跟随中的玩家光标会先偏离中心再被后面的定时重居中拉回（实测可偏出上百像素）。跟随中每次 resize 立即把玩家平移回中心。
    map.on('resize', function(){
      try{
        if(api._lock || api._zoomKeep || !api.follow || !api.centered || !api.marker || !api.last) return;
        var p=map.latLngToContainerPoint(api.marker.getLatLng());
        var sz=map.getSize();
        var dx=p.x-sz.x/2, dy=p.y-sz.y/2;
        if(Math.abs(dx)>0.5 || Math.abs(dy)>0.5){
          api._lock=true;
          try{ map.panBy([dx,dy], {animate:false, duration:0}); } finally{ api._lock=false; }
        }
      }catch(e){ api._lock=false; }
    });
    // 跟随中放行 maxBounds 的中心夹紧（Leaflet 的 _panInsideMaxBounds 在每次 moveend 后调用 _limitCenter 把中心夹回边界内）：
    // 放大/还原/切换大小时窗口尺寸先变、缩放级别随后才抬到能容下视野的值，这段时间夹紧会把玩家从窗口中心挤开（实测可偏上百像素）。
    // 跟随中由 centerPlayer 自己把缩放抬到刚好够用的级别（zFit），这里直接返回原中心；暂停跟随后恢复 Leaflet 原生夹紧。
    try{
      if(typeof map._limitCenter==='function' && !map._limitCenter.__guciaWrapped){
        var _origLimitCenter=map._limitCenter;
        var _lc=function(center, zoom, maxBounds){
          try{ if(api.follow && api.centered && api.marker && api.last) return center; }catch(e){}
          return _origLimitCenter.call(this, center, zoom, maxBounds);
        };
        _lc.__guciaWrapped=true;
        map._limitCenter=_lc;
      }
    }catch(e){}
    // 页面自己的 fitBounds / flyTo / setView / panTo（切换区域、搜索、规划路线、点击引导步骤等）
    // 会直接跳转视角：包一层检测，非跟随程序调用时自动暂停跟随（跟随自己的调用都带 api._lock）。
    // 注意：setZoom 不在其中——缩放属于「跟随中缩放」，由上面的 zoomstart/zoomend 保持跟随并重新居中。
    try{
      ['fitBounds','flyTo','setView','panTo'].forEach(function(fn){
        if(typeof map[fn]!=='function' || map[fn].__guciaWrapped) return;
        var orig=map[fn];
        var wrapped=function(){
          try{
            if(!api._lock){
              // 跳过 Leaflet 内部（例如 maxBounds 回弹调用的 panTo / setView），只对页面脚本主动跳转视角暂停跟随
              var st=''; try{ st=(new Error()).stack||''; }catch(e){}
              var ls=st.split('\\n');
              var caller=ls[2]||ls[1]||'';
              if(caller.indexOf('leaflet')<0) pause();
            }
          }catch(e){}
          return orig.apply(this, arguments);
        };
        wrapped.__guciaWrapped=true;
        map[fn]=wrapped;
      });
    }catch(e){}
    try{
      var cont=map.getContainer();
      if(cont && !cont.__guciaPauseClick){
        cont.__guciaPauseClick=true;
        cont.addEventListener('click', function(ev){
          try{ var t=ev.target; if(t&&t.closest&&t.closest('.custom-marker,.leaflet-marker-icon,.leaflet-popup')) pause(); }catch(e){}
        }, true);
      }
      // 跟随中滚轮缩放：不按鼠标指向缩放，而是始终以玩家指针为缩放中心（指针保持在窗口中心）；
      // 暂停跟随后仍交给 Leaflet 原生滚轮缩放（按鼠标位置缩放）。
      if(cont && !cont.__guciaWheelHook){
        cont.__guciaWheelHook=true;
        api._wheelAcc=0; api._wheelT=0;
        cont.addEventListener('wheel', function(ev){
          try{
            if(ev.ctrlKey) return;
            if(!api.follow || !api.marker || !api.last) return;
            var mel=api.marker.getElement();
            if(!mel || mel.style.display==='none') return;
            ev.preventDefault();
            if(ev.stopImmediatePropagation) ev.stopImmediatePropagation();
            ev.stopPropagation();
            var dy=Number(ev.deltaY)||0;
            if(!dy) return;
            if(ev.deltaMode===1) dy*=32; else if(ev.deltaMode===2) dy*=400;
            api._wheelAcc=(Number(api._wheelAcc)||0)+dy;
            if(!api._wheelT){
              api._wheelT=setTimeout(function(){
                api._wheelT=0;
                try{
                  var acc=Number(api._wheelAcc)||0; api._wheelAcc=0;
                  if(!acc || !api.follow || !api.marker || !api.last) return;
                  var dz=Math.max(-2.5, Math.min(2.5, -acc/380));
                  if(Math.abs(dz)<0.01) return;
                  var z0=map.getZoom(), nz=z0+dz;
                  try{ if(typeof map._limitZoom==='function') nz=map._limitZoom(nz); }catch(e){}
                  try{ var zmin=map.getMinZoom&&map.getMinZoom(); if(typeof zmin==='number'&&isFinite(zmin)&&nz<zmin) nz=zmin; }catch(e){}
                  try{ var zmax=map.getMaxZoom&&map.getMaxZoom(); if(typeof zmax==='number'&&isFinite(zmax)&&nz>zmax) nz=zmax; }catch(e){}
                  if(Math.abs(nz-z0)<1e-4) return;
                  _clearPan();
                  api._zoomKeep=false; api._zoomTs=0;
                  api.centered=true;
                  api._lock=true;
                  try{ map.setView(api.marker.getLatLng(), nz, {animate:false}); } finally { api._lock=false; }
                }catch(e){ api._lock=false; }
              }, 40);
            }
          }catch(e){ api._lock=false; }
        }, {passive:false, capture:true});
      }
      var dp=document.getElementById('detailPanel');
      if(dp && !dp.__guciaPauseObs){
        dp.__guciaPauseObs=true;
        if(window.MutationObserver) new MutationObserver(function(){
          try{ if(dp.classList.contains('active')) pause(); }catch(e){}
        }).observe(dp,{attributes:true,attributeFilter:['class']});
      }
    }catch(e){}
  } }catch(e){}
  api.centerPlayer=function(animate, _final, keepZoom){
    try{
      if(!api.marker||!api.last) return false;
      _clearPan();
      var ll=api.marker.getLatLng();
      api._lock=true;
      api._zoomKeep=false; api._zoomTs=0;
      try{
        // 先刷新地图容器尺寸：窗口刚调整 / 侧栏展开时用旧尺寸算居中会偏几像素甚至缩放级别不对
        try{ if(map.invalidateSize) map.invalidateSize({animate:false}); }catch(e){}
        var b=(typeof bounds!=='undefined')?bounds:L.latLngBounds([[0,0],[4096,6144]]);
        var base=map.getBoundsZoom(b,false);
        var z=map.getZoom();
        if(keepZoom){
          // 窗口尺寸变化后的重居中（放大/还原等）：尽量保持用户当前缩放级别，只在会露出图外空白时抬到最低可接受级别
          if(!isFinite(z)) z=base+0.65; else if(z<base+0.35) z=base+0.35;
        }else if(!isFinite(z) || z<base+0.35) z=base+0.65;
        // 防止被 maxBounds 夹紧中心：以玩家为中心时视野必须完全落在 maxBounds 内，否则 Leaflet 会把中心推回去（玩家偏离窗口中心）。
        // 放大到规划模式时窗口变大，靠近地图边缘的玩家会需要比原来更高的缩放级别才能保持居中，这里自动抬到刚好够用的级别。
        try{
          var mb=map.options&&map.options.maxBounds;
          if(mb && mb.getSouthWest && mb.getNorthEast){
            var sw=mb.getSouthWest(), ne=mb.getNorthEast(), szv=map.getSize();
            var ddx=Math.min(ll.lng-sw.lng, ne.lng-ll.lng), ddy=Math.min(ll.lat-sw.lat, ne.lat-ll.lat);
            if(ddx>1e-6 && ddy>1e-6){
              var zFit=Math.max(Math.log(szv.x/(2*ddx))/Math.LN2, Math.log(szv.y/(2*ddy))/Math.LN2);
              if(isFinite(zFit)){ zFit+=0.002; if(z<zFit) z=zFit; }
            }
          }
        }catch(e){}
        try{ var zmax=map.getMaxZoom&&map.getMaxZoom(); if(typeof zmax==='number' && isFinite(zmax) && z>zmax) z=zmax; }catch(e){}
        map.setView(ll,z,{animate:!!animate});
      } finally { api._lock=false; }
      api.centered=true;
      // 窗口刚切悬浮 / 页面布局尚未稳定时，容器尺寸可能在一两百毫秒后才定下来：
      // 做一次延迟自检，若玩家又偏离中心就按最终尺寸重新居中（只补一次，不循环；用户拖动/缩放中跳过）
      if(!_final && !api._settlePending){
        api._settlePending=true;
        setTimeout(function(){
          api._settlePending=false;
          try{
            if(!api.follow || !api.centered || api._zoomKeep || api._lock || !api.marker || !api.last) return;
            var sz=map.getSize();
            var p=map.latLngToContainerPoint(api.marker.getLatLng());
            if(Math.abs(p.x-sz.x/2)>1.2 || Math.abs(p.y-sz.y/2)>1.2){
              api.centerPlayer(false, true);
            }
          }catch(e){}
        }, 280);
      }
      return true;
    }catch(e){ api._lock=false; return false; }
  };
  api.setFollow=function(on){
    try{
      api.follow=!!on;
      if(!api.follow){ api._zoomKeep=false; api._zoomTs=0; _clearPan(); }
      if(api.follow){
        // 只有真的把视角移到玩家身上才置 centered=true；没有 marker 时保持 false，
        // 否则首次 setPlayer 会跳过 centerPlayer，地图停在整图缩放（zoom 到最小）并产生居中偏移。
        api.centered = false;
        if(api.last&&api.marker) api.centered = !!api.centerPlayer(false);
      }
      return api.follow?'1':'0';
    }catch(e){ return 'err'; }
  };
  api.isFollow=function(){ try{ return !!api.follow; }catch(e){ return false; } };
  api.setPlayer=function(lat,lng,rot,valid){
    try{
      lat=Number(lat); lng=Number(lng); rot=Number(rot)||0;
      if(!api.marker){
        var html=__HTML__;
        var icon=L.divIcon({className:'gucia-ov-player',html:html,iconSize:[36,36],iconAnchor:[18,18]});
        api.marker=L.marker([lat,lng],{icon:icon,interactive:false,keyboard:false,zIndexOffset:2600}).addTo(map);
      }
      var prev=api.last;
      var moved=!prev || Math.abs(prev[0]-lat)>1e-6 || Math.abs(prev[1]-lng)>1e-6;
      // 跟随中的平滑滚动：同时给 mapPane 与玩家光标设置相同 transform 过渡，两者位移互相抵消
      // （光标始终钉在窗口中心，只有地图背景平滑滑动）。只给 mapPane 加过渡时，光标局部位置会先跳一步再被拉回，加速/放大时明显抖动。
      var _pre=null;
      if(moved && valid && api.follow && api.centered && !api._zoomKeep && typeof map!=='undefined' && map && !document.hidden){
        try{
          var p0=map.latLngToContainerPoint([lat,lng]);
          var sz0=map.getSize();
          var dx0=p0.x-sz0.x/2, dy0=p0.y-sz0.y/2;
          if(Math.abs(dx0)<=sz0.x*0.45 && Math.abs(dy0)<=sz0.y*0.45 && (Math.abs(dx0)>0.05 || Math.abs(dy0)>0.05)){
            var np0=performance.now();
            var gap0=np0-(api._lastPosTs||np0);
            var ms0=Math.max(40, Math.min(220, Math.round(gap0*0.95)));
            _pre={dx:dx0,dy:dy0,np:np0,ms:ms0};
          }
        }catch(e){ _pre=null; }
      }
      if(moved && _pre){
        var _me0=_markerIcon();
        if(_me0 && _me0.style) _me0.style.transition='transform '+_pre.ms+'ms linear';
      }
      if(moved) api.marker.setLatLng([lat,lng]);
      var prevRot=prev?(Number(prev[2])||0):null;
      api.last=[lat,lng,rot];
      var el=api.marker.getElement();
      if(el){
        var hdeg=((rot%360)+360)%360;
        // 指针角度用「连续累计角」（__guciaAcc）：每次只累加最短转角的增量（±180° 内）。
        // 直接写归一化角度 [0,360) 时，跨过 0°/360° 边界（例如 359°→1°）CSS transition 会从 359deg 线性插值到 1deg，
        // 看起来就是每次换方向突然反向转一整圈；累计角不会回绕，transition 始终沿最短方向平滑过渡。
        if(el.__guciaH===undefined){
          el.__guciaH=hdeg;
          el.__guciaAcc=hdeg;
          el.style.setProperty('--gucia-h',(Math.round(hdeg*100)/100)+'deg');
        }else{
          var dh=((hdeg-el.__guciaH+540)%360)-180;
          if(Math.abs(dh)>0.05){
            el.__guciaH=hdeg;
            el.__guciaAcc=(Number(el.__guciaAcc)||0)+dh;
            el.style.setProperty('--gucia-h',(Math.round(el.__guciaAcc*100)/100)+'deg');
          }
        }
        var disp=valid?'':'none';
        if(el.style.display!==disp){ el.style.display=disp; el.style.opacity=valid?'1':'0'; }
      }
      // 行走轨迹：只记录地图坐标点（画成细蓝线，随地图一起平移/缩放）；离开主城地图（室内/下水道等）或瞬移（单次跳变 >120）后断开，下次回到地图重新起笔
      try{
        if(!valid){
          api._trailReset=true;
        }else{
          var backFromOff=(api._lastValid===false);
          if(backFromOff) api._trailReset=true;
          if(prev && (Math.abs(prev[0]-lat)+Math.abs(prev[1]-lng))>120) api._trailReset=true;
          if(api.trailOn && (moved || backFromOff)){
            if(api._trailReset){ api.trailPts=[]; api._trailReset=false; }
            var tp=api.trailPts||(api.trailPts=[]);
            var lp=tp.length?tp[tp.length-1]:null;
            if(!lp || Math.abs(lp[0]-lat)+Math.abs(lp[1]-lng)>=1.5){
              tp.push([lat,lng]);
              if(tp.length>900) tp.splice(0, tp.length-900);
              if(api.trailLine) api.trailLine.setLatLngs(tp);
            }
          }
        }
        api._lastValid=!!valid;
      }catch(e){}
      // 缩放中断（zoomstart 后没收到 zoomend）时不能永远卡在 _zoomKeep=true 导致跟随失效；
      // 同时把 centered 清掉，下一次推送会重新把玩家放回窗口中心
      if(api._zoomKeep && (!api._zoomTs || Date.now()-api._zoomTs>1400)){ api._zoomKeep=false; api._zoomTs=0; api.centered=false; }
      if(!valid || !api.follow || api._zoomKeep){ _clearPan(); }
      if(valid && api.follow && !api._zoomKeep && typeof map!=='undefined' && map){
        if(!api.centered){ api.centerPlayer(false); }
        else if(moved){
          // 平滑跟随：这里只更新目标位置（逻辑位置立即居中），由 mapPane 的 CSS transition 让视觉在 60fps 合成器上平滑追上
          var p=map.latLngToContainerPoint([lat,lng]);
          var sz=map.getSize();
          var dx=p.x-sz.x/2, dy=p.y-sz.y/2;
          if(Math.abs(dx)>sz.x*0.45 || Math.abs(dy)>sz.y*0.45){
            // 瞬移 / 复活等大跳变：直接切视角，不做过渡
            _clearPan();
            api._lock=true;
            try{ map.setView([lat,lng], map.getZoom(), {animate:false}); } finally { api._lock=false; }
          }else if(Math.abs(dx)>0.05 || Math.abs(dy)>0.05){
            if(document.hidden){
              // 页面不可见时不做过渡（避免恢复显示时还在半路），直接到位
              _clearPan();
              api._lock=true;
              try{ map.panBy([dx,dy], {animate:false, duration:0}); } finally { api._lock=false; }
            }else if(_pre){
              // 过渡时长随两次位置推送的间隔自适应：视觉位置离散跳变时（小地图按像素更新）用较长过渡补成连续移动；
              // 高频连续推送时缩短过渡，避免拖尾/延迟。玩家光标同步做等时长反向过渡，保证视觉上始终在中心。
              api._lastPosTs=_pre.np;
              _smoothPan(_pre.dx,_pre.dy,_pre.ms);
            }else{
              var _np=performance.now();
              var _gap=_np-(api._lastPosTs||_np);
              var _ms=Math.max(40, Math.min(220, Math.round(_gap*0.95)));
              var _me1=_markerIcon();
              if(_me1 && _me1.style) _me1.style.transition='transform '+_ms+'ms linear';
              api._lastPosTs=_np;
              _smoothPan(dx,dy,_ms);
            }
          }else{
            var _me2=_markerIcon();
            if(_me2 && _me2.style && _me2.style.transition) _me2.style.transition='';
          }
        }
      }
      return api.follow?'1':'0';
    }catch(e){ api._lock=false; return api.follow?'1':'0'; }
  };
  api.setTrail=function(on){
    try{
      on=!!on;
      api.trailOn=on;
      if(!on){
        api.trailPts=[];
        if(api.trailLine){ try{ map.removeLayer(api.trailLine); }catch(e){} api.trailLine=null; }
        return '0';
      }
      if(!api.trailLine && typeof map!=='undefined' && map){
        api.trailPts=api.trailPts||[];
        api.trailLine=L.polyline(api.trailPts,{color:'#4fd1ff',weight:2.5,opacity:0.72,interactive:false,smoothFactor:1.6,lineJoin:'round',lineCap:'round'}).addTo(map);
      }
      // 开启时从当前位置起笔（没有点位时等第一次 setPlayer）
      if(api.marker && api.last && api._lastValid!==false && (!api.trailPts || !api.trailPts.length)){
        api.trailPts=[[api.last[0],api.last[1]]];
        if(api.trailLine) api.trailLine.setLatLngs(api.trailPts);
      }
      api._trailReset=false;
      return '1';
    }catch(e){ return 'x'; }
  };
  api.clearTrail=function(){
    try{ api.trailPts=[]; if(api.trailLine) api.trailLine.setLatLngs([]); api._trailReset=false; return 'ok'; }catch(e){ return 'e'; }
  };
  api.setSidebar=function(collapsed){
    try{
      var s=document.getElementById('sidebar');
      if(!s) return 'none';
      window.__guciaOvManualSidebar=true;
      if(collapsed) s.classList.add('collapsed'); else s.classList.remove('collapsed');
      return s.classList.contains('collapsed')?'1':'0';
    }catch(e){ return 'err'; }
  };
  api.setClean=function(clean){
    try{
      window.__guciaOvClean=!!clean;
      document.documentElement.classList.toggle('gucia-ov-clean', !!clean);
      return window.__guciaOvClean?'1':'0';
    }catch(e){ return 'err'; }
  };
  api.reflow=function(center){
    try{
      if(typeof map==='undefined'||!map) return 'x';
      _clearPan();
      var inv=function(){ api._lock=true; try{ map.invalidateSize({animate:false}); } finally { api._lock=false; } };
      inv();
      if(center && api.follow && api.last && api.marker){ try{ api.centerPlayer(false, false, true); }catch(e){} }
      var fix=function(){
        try{
          inv();
          if(center && api.follow && api.last && api.marker) api.centerPlayer(false, false, true);
        }catch(e){}
      };
      setTimeout(fix, 120); setTimeout(fix, 400); setTimeout(fix, 680);
      // 过渡期居中守护：窗口尺寸 / 侧栏动画 / 页面自带 ResizeObserver 的 invalidateSize 会各自平移地图（保持旧地图中心），
      // 可能让跟随中的玩家在一两帧里偏离中心。这里在约 1 秒内逐帧（绘制前）把偏移吃掉，保证每一帧玩家都在窗口中心。
      if(center && api.follow && api.last && api.marker && window.requestAnimationFrame){
        var tEnd=Date.now()+950;
        var guard=function(){
          try{
            if(Date.now()>tEnd || !api.follow || !api.centered || !api.marker || !api.last || api._zoomKeep) return;
            if(!api._lock){
              var sz=map.getSize();
              var p=map.latLngToContainerPoint(api.marker.getLatLng());
              var dx=p.x-sz.x/2, dy=p.y-sz.y/2;
              if(Math.abs(dx)>0.5 || Math.abs(dy)>0.5){
                api._lock=true;
                try{ map.panBy([dx,dy], {animate:false, duration:0}); } finally{ api._lock=false; }
              }
            }
            requestAnimationFrame(guard);
          }catch(e){ api._lock=false; }
        };
        requestAnimationFrame(guard);
      }
      return 'ok';
    }catch(e){ api._lock=false; return 'e'; }
  };
  api.hasPlayer=function(){
    try{
      var api=window.__guciaOv;
      return !!(api.marker && api.marker.getElement() && api.marker.getElement().style.display!=='none');
    }catch(e){ return false; }
  };
  api.panToPlayer=function(){
    try{
      var api=window.__guciaOv;
      if(!api.marker||!api.last) return false;
      api.follow=true; api._zoomKeep=false; api._zoomTs=0; api.centered=false;
      api.centered = !!api.centerPlayer(false);
      return api.centered;
    }catch(e){ return false; }
  };
  api.remove=function(){
    try{
      var api=window.__guciaOv;
      _clearPan();
      if(api.trailLine){ try{ map.removeLayer(api.trailLine); }catch(e){} api.trailLine=null; }
      api.trailPts=[]; api.trailOn=false; api._trailReset=false; api._lastValid=undefined;
      if(api.marker){ map.removeLayer(api.marker); api.marker=null; }
      api.last=null; api.centered=false; api._zoomKeep=false; api._zoomTs=0; api._lastPosTs=0;
    }catch(e){}
  };
  // 按保存的设置恢复行走轨迹开关（重复执行幂等：已开启时保留现有轨迹）
  try{ if(typeof api.setTrail==='function') api.setTrail(!!window.__guciaOvTrail); }catch(e){}
  // 页面整理收尾：尺寸刷新 + 跟随中立即把玩家放回中心（含 maxBounds 下的最低缩放抬升），随后 120 / 680ms 再各校准一次。
  // 必须先居中再让站点 ResizeObserver / Leaflet 的 resize 处理触发——否则视图超出 maxBounds 时 Leaflet 会把中心夹回去，玩家短暂偏离窗口中心。
  try{
    if(typeof map!=='undefined'&&map&&map.invalidateSize){
      var _settle=function(){
        try{
          if(api.follow&&api.centered&&api.marker&&api.last&&api.centerPlayer){ api.centerPlayer(false,false,true); }
          else { api._lock=true; try{ map.invalidateSize({animate:false}); } finally { api._lock=false; } }
        }catch(e){ api._lock=false; }
      };
      _settle();
      setTimeout(_settle, 120);
      setTimeout(_settle, 680);
    }
  }catch(e){}
  var now=(sb&&sb.classList.contains('collapsed'))?'1':'0';
  return was+'|'+now;
}catch(e){ return 'err'; }})() """).strip()
_OVERLAY_SETUP_JS = (_OVERLAY_SETUP_JS.replace("__CSS__", json.dumps(_OVERLAY_CSS, ensure_ascii=False))
                     .replace("__HTML__", json.dumps(_OVERLAY_MARKER_HTML, ensure_ascii=False)))


def _foreground_pid():
    """返回当前前台窗口所属进程 PID；拿不到时返回 None。"""
    try:
        u = ctypes.windll.user32
        u.GetForegroundWindow.restype = ctypes.c_void_p
        hwnd = u.GetForegroundWindow()
        if not hwnd:
            return 0
        pid = ctypes.c_ulong(0)
        u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        u.GetWindowThreadProcessId.restype = ctypes.c_ulong
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return None


def _game_foreground(pid):
    """游戏窗口是否在前台（无法判断时按“在前台”处理，保证响应速度）。"""
    fg = _foreground_pid()
    if fg is None:
        return True
    try:
        return fg == int(pid)
    except Exception:
        return True


# ------------------------------------------------------------------ static server
def make_server(port, directory=None):
    import http.server
    directory = os.path.abspath(directory or MAP_DIR)

    class Handler(http.server.SimpleHTTPRequestHandler):
        extensions_map = dict(http.server.SimpleHTTPRequestHandler.extensions_map)
        extensions_map.update({
            ".webp": "image/webp", ".svg": "image/svg+xml", ".js": "application/javascript",
            ".css": "text/css", ".json": "application/json", ".mp4": "video/mp4",
            ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".woff2": "font/woff2", ".wasm": "application/wasm",
        })

        def __init__(self, *a, **kw):
            super().__init__(*a, directory=directory, **kw)

        def log_message(self, fmt, *args):
            pass

        def end_headers(self):
            self.send_header("Cache-Control", "no-cache")
            super().end_headers()

        def _send_bytes(self, ctype, body):
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                try:
                    self.wfile.write(body)
                except Exception:
                    pass

        def _serve_patched_index(self):
            """index.html 运行时注入本工具补丁（不修改磁盘上的站点文件，重新自动部署后依然生效）。"""
            try:
                with open(os.path.join(directory, "index.html"), "rb") as f:
                    raw = f.read()
                body = MP.inject_html(raw)
                self._send_bytes("text/html; charset=utf-8", body)
                return True
            except Exception:
                return False

        def _serve_route_js(self):
            """route.js 运行时注入路线状态持久化（仅本地站点；不修改磁盘文件）。"""
            try:
                rp = os.path.join(directory, "route.js")
                with open(rp, "rb") as f:
                    raw = f.read()
                body = MP.inject_route_js(raw)
                self._send_bytes("application/javascript; charset=utf-8", body)
                return True
            except Exception:
                return False

        def do_GET(self):
            p = urllib.parse.urlsplit(self.path).path
            if p == MP.PATCH_PATH:
                self._send_bytes("application/javascript; charset=utf-8", MP.PATCH_JS.encode("utf-8"))
                return
            if p in ("/", "/index.html") and self._serve_patched_index():
                return
            if p == "/route.js" and self._serve_route_js():
                return
            return super().do_GET()

        def do_HEAD(self):
            p = urllib.parse.urlsplit(self.path).path
            if p == MP.PATCH_PATH:
                body = MP.PATCH_JS.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return
            if p in ("/", "/index.html") and self._serve_patched_index():
                return
            if p == "/route.js" and self._serve_route_js():
                return
            return super().do_HEAD()

    class Server(http.server.ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

        def handle_error(self, request, client_address):
            import sys as _sys
            et = _sys.exc_info()[0]
            if et is not None and issubclass(et, (ConnectionError, TimeoutError, BrokenPipeError)):
                return
            super().handle_error(request, client_address)

    return Server(("127.0.0.1", port), Handler)


# ------------------------------------------------------------------ minimal websocket client (RFC6455)
class WS(object):
    def __init__(self, url, timeout=10.0):
        u = urllib.parse.urlparse(url)
        host = u.hostname
        port = u.port or 80
        path = u.path + ("?" + u.query if u.query else "")
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = ("GET %s HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n") % (path, host, port, key)
        self.sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("websocket handshake closed")
            buf += chunk
        head, rest = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise RuntimeError("websocket handshake failed: %r" % head[:100])
        self.buf = rest

    def _recvn(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self.buf)))
            if not chunk:
                raise RuntimeError("websocket closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send_text(self, text):
        data = text.encode("utf-8")
        n = len(data)
        hdr = bytearray([0x81])
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr += struct.pack(">H", n)
        else:
            hdr.append(0x80 | 127)
            hdr += struct.pack(">Q", n)
        mk = os.urandom(4)
        hdr += mk
        if n:
            body = bytearray(n)
            for i, b in enumerate(data):
                body[i] = b ^ mk[i & 3]
            self.sock.sendall(bytes(hdr) + bytes(body))
        else:
            self.sock.sendall(bytes(hdr))

    def _send_pong(self, pl):
        hdr = bytearray([0x8A])
        n = len(pl)
        if n < 126:
            hdr.append(0x80 | n)
        else:
            hdr.append(0x80 | 126)
            hdr += struct.pack(">H", n)
        mk = os.urandom(4)
        hdr += mk
        body = bytes(pl[i] ^ mk[i & 3] for i in range(n))
        try:
            self.sock.sendall(bytes(hdr) + body)
        except OSError:
            pass

    def recv_message(self):
        parts = []
        while True:
            b1, b2 = self._recvn(2)
            op = b1 & 0x0F
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._recvn(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._recvn(8))[0]
            masked = b2 & 0x80
            mk = self._recvn(4) if masked else None
            pl = self._recvn(ln) if ln else b""
            if masked:
                pl = bytes(pl[i] ^ mk[i & 3] for i in range(ln))
            if op == 9:
                self._send_pong(pl)
                continue
            if op == 8:
                raise RuntimeError("websocket closed by browser")
            if op in (1, 0):
                parts.append(pl)
                if b1 & 0x80:
                    return b"".join(parts)
            elif op == 2:
                continue

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class CdpRemoteError(RuntimeError):
    """浏览器页面返回的协议错误 / JS 异常（连接本身仍然可用，不重试）。"""


_CDP_POOL = {}
_CDP_POOL_LOCK = threading.Lock()


def _cdp_pool_drop(key, conn=None):
    with _CDP_POOL_LOCK:
        cur = _CDP_POOL.get(key)
        if cur is not None and (conn is None or cur is conn):
            _CDP_POOL.pop(key, None)
            try:
                cur["ws"].close()
            except Exception:
                pass


def _cdp_eval_once(port, target, expr, timeout):
    key = (int(port), target["webSocketDebuggerUrl"])
    with _CDP_POOL_LOCK:
        conn = _CDP_POOL.get(key)
    if conn is None:
        ws = WS(target["webSocketDebuggerUrl"], timeout=timeout)
        conn = {"ws": ws, "lock": threading.Lock(), "id": 0, "bad": False}
        with _CDP_POOL_LOCK:
            old = _CDP_POOL.get(key)
            if old is None:
                if len(_CDP_POOL) >= 12:
                    # 丢弃最旧的连接（换端口/换页面后遗留的旧连接）
                    for k2 in list(_CDP_POOL.keys()):
                        if k2[0] != int(port):
                            c2 = _CDP_POOL.pop(k2, None)
                            try:
                                c2["ws"].close()
                            except Exception:
                                pass
                _CDP_POOL[key] = conn
            else:
                try:
                    ws.close()
                except Exception:
                    pass
                conn = old
    with conn["lock"]:
        if conn.get("bad"):
            raise RuntimeError("cdp connection closed")
        ws = conn["ws"]
        conn["id"] = (conn["id"] % 1000000) + 1
        mid = conn["id"]
        try:
            ws.sock.settimeout(timeout)
            ws.send_text(json.dumps({"id": mid, "method": "Runtime.evaluate",
                                     "params": {"expression": expr, "returnByValue": True, "awaitPromise": False}}))
            nid = 1000000
            while True:
                msg = json.loads(ws.recv_message().decode("utf-8", "replace"))
                if msg.get("id") == mid:
                    if "error" in msg:
                        raise CdpRemoteError("cdp error: %s" % (str(msg["error"])[:200],))
                    res = msg.get("result", {})
                    if res.get("exceptionDetails"):
                        ed = res["exceptionDetails"]
                        raise CdpRemoteError("js exception: %s" % (str(ed.get("exception", {}).get("description") or ed.get("text"))[:300],))
                    return res.get("result", {}).get("value")
                if msg.get("id") is not None:
                    continue
                if msg.get("method") == "Page.javascriptDialogOpening":
                    nid += 1
                    ws.send_text(json.dumps({"id": nid, "method": "Page.handleJavaScriptDialog", "params": {"accept": True}}))
        except CdpRemoteError:
            raise
        except Exception:
            conn["bad"] = True
            _cdp_pool_drop(key, conn)
            raise


_CDP_TARGET_CACHE = {}
_CDP_TARGET_LOCK = threading.Lock()


def _cdp_drop_target(port=None):
    with _CDP_TARGET_LOCK:
        if port is None:
            _CDP_TARGET_CACHE.clear()
        else:
            for k in [k for k in _CDP_TARGET_CACHE if k[0] == int(port)]:
                _CDP_TARGET_CACHE.pop(k, None)


def _cdp_find_target(port, url_prefix, strict, timeout):
    """查找页面调试目标并缓存 15 秒：避免每次 cdp_eval 都发一次 HTTP /json（高频推送玩家位置时差别明显）。"""
    key = (int(port), url_prefix or "", bool(strict))
    now = time.time()
    with _CDP_TARGET_LOCK:
        ent = _CDP_TARGET_CACHE.get(key)
    if ent is not None and now - ent[1] < 15.0:
        return ent[0]
    targets = cdp_json(port, "/json", timeout=min(3.0, max(0.8, timeout)))
    target = None
    for x in targets:
        if x.get("type") == "page" and str(x.get("url", "")).startswith(url_prefix or "") and x.get("webSocketDebuggerUrl"):
            target = x
            break
    if target is None and not strict:
        for x in targets:
            if x.get("type") == "page" and x.get("webSocketDebuggerUrl"):
                target = x
                break
    if target is None:
        raise RuntimeError("no page target")
    with _CDP_TARGET_LOCK:
        if len(_CDP_TARGET_CACHE) >= 24:
            _CDP_TARGET_CACHE.clear()
        _CDP_TARGET_CACHE[key] = (target, now)
    return target


def cdp_eval(port, expr, url_prefix, timeout=8.0, strict=False):
    """在页面里执行 JS 并返回值。复用长连接与目标缓存（减少每次 HTTP /json 与 WebSocket 握手开销）。"""
    target = _cdp_find_target(port, url_prefix, strict, timeout)
    try:
        return _cdp_eval_once(port, target, expr, timeout)
    except CdpRemoteError:
        raise
    except Exception:
        # 连接可能被页面刷新/关闭断开：清掉目标缓存，重新查找并换一条新连接重试一次
        _cdp_drop_target(port)
        target = _cdp_find_target(port, url_prefix, strict, timeout)
        try:
            return _cdp_eval_once(port, target, expr, timeout)
        except Exception:
            _cdp_drop_target(port)
            raise


# ------------------------------------------------------------------ CDP helpers
def cdp_json(port, path, timeout=1.5):
    # 直连本机调试端口（http.client 不走系统代理，浏览器关闭时连接被拒绝几乎瞬时返回）
    conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
    try:
        conn.request("GET", path)
        r = conn.getresponse()
        data = r.read()
        return json.loads(data.decode("utf-8", "replace"))
    finally:
        try:
            conn.close()
        except Exception:
            pass


def cdp_browser_ok(port):
    try:
        return bool(cdp_json(port, "/json/version", timeout=0.5).get("webSocketDebuggerUrl"))
    except Exception:
        return False


def cdp_page_exists(port, url_prefix, timeout=0.45):
    try:
        targets = cdp_json(port, "/json", timeout=timeout)
    except Exception:
        return False
    for x in targets:
        if (x.get("type") == "page" and str(x.get("url", "")).startswith(url_prefix or "")
                and x.get("webSocketDebuggerUrl")):
            return True
    return False


def cdp_browser_close(port):
    try:
        ver = cdp_json(port, "/json/version", timeout=1.0)
        ws_url = ver.get("webSocketDebuggerUrl")
        if not ws_url:
            return
        ws = WS(ws_url, timeout=2.0)
        try:
            ws.send_text(json.dumps({"id": 1, "method": "Browser.close"}))
            try:
                ws.sock.settimeout(1.0)
                ws.recv_message()
            except Exception:
                pass
        finally:
            ws.close()
    except Exception:
        pass


PAGE_READY_JS = ("(function(){return JSON.stringify({ready:document.readyState!=='loading',"
                 "app:(typeof validateProgressFile==='function'&&typeof applySavedState==='function'&&typeof markerArchive!=='undefined'),"
                 "overlay:!!document.querySelector('.lang-layer,.tour-layer,.intro-layer')});})()")

# 首次打开（新浏览器配置）会弹语言选择/导览/开场视频：写入已确认标记并刷新一次，直接进入 Gucia Library 地图。
# 已有用户选择的语言（sp_lang）时不覆盖。
PREPARE_JS = ("(function(){try{var ls=localStorage,ss=sessionStorage,ch=[];"
              "var overlay=!!document.querySelector('.lang-layer,.tour-layer,.intro-layer');"
              "if(!ls.getItem('sp_lang')){ls.setItem('sp_lang','zh');ch.push('lang');}"
              "if(ls.getItem('sp_player_language_confirmed')!=='1'){ls.setItem('sp_player_language_confirmed','1');ch.push('confirm');}"
              "if(ls.getItem('sp_intro_seen_ver')!=='v1'){ls.setItem('sp_intro_seen_ver','v1');ch.push('tour');}"
              "if(ls.getItem('sp_free_notice_seen')!=='1'){ls.setItem('sp_free_notice_seen','1');ch.push('free');}"
              "if(ss.getItem('sp_intro_seen')!=='1'){ss.setItem('sp_intro_seen','1');ch.push('intro');}"
              "if(ls.getItem('sp_music')!=='0'){ls.setItem('sp_music','0');ch.push('music');}"
              "if(ch.length||overlay){location.reload();return 'reload:'+(ch.join(',')||(overlay?'overlay':''));}"
              "return 'ok';}catch(e){return 'err:'+e;}})()")


# ------------------------------------------------------------------ browser
def find_browser():
    env = os.environ.get("GUCIA_BROWSER")
    cands = [env] if env else []
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"), os.environ.get("LOCALAPPDATA")):
        if not base:
            continue
        cands.append(os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"))
        cands.append(os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"))
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def kill_browsers_using_profile(profile_dir):
    """关闭仍占用本工具独立配置的遗留 Edge/Chrome 进程（避免重复打开时复用到旧进程，调试端口不生效）。"""
    if os.name != "nt":
        return
    try:
        p = os.path.abspath(profile_dir).replace("'", "''")
        ps = ("Get-CimInstance Win32_Process -Filter \"Name='msedge.exe' OR Name='chrome.exe'\" | "
              "Where-Object { $_.CommandLine -and $_.CommandLine.Contains('%s') -and $_.CommandLine -notmatch '--type=' } | "
              "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }") % p
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=12, creationflags=0x08000000)
    except Exception:
        pass


def profile_browser_pids(profile_dir):
    """只返回使用本工具独立浏览器配置（--user-data-dir=<cache/browser_profile>）的 Edge/Chrome 进程 PID 集合。
    用于窗口绑定：绝不按标题匹配用户自己的浏览器窗口，防止把其他页面/窗口当成地图窗口劫持。"""
    if os.name != "nt" or not profile_dir:
        return set()
    try:
        p = os.path.abspath(profile_dir).replace("'", "''")
        ps = ("Get-CimInstance Win32_Process -Filter \"Name='msedge.exe' OR Name='chrome.exe'\" | "
              "Where-Object { $_.CommandLine -and $_.CommandLine.Contains('%s') } | "
              "ForEach-Object { $_.ProcessId }") % p
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                           timeout=8, creationflags=0x08000000)
        out = set()
        for ln in (r.stdout or "").splitlines():
            ln = ln.strip()
            if ln.isdigit():
                out.add(int(ln))
        return out
    except Exception:
        return set()


def debug_port_pid(port):
    """快速查出监听指定远程调试端口（--remote-debugging-port）的进程 PID。
    刚启动的 Edge/Chrome 主进程可能由 Popen 的引导进程再派生，单靠 proc.pid 找不到窗口；
    旧实现用 PowerShell CIM 查询 profile 进程要 4 秒以上，是悬浮地图冷启动慢的主要原因。
    这里直接读系统 TCP 监听表（GetExtendedTcpTable，<1ms；失败回退 netstat），端口是本工具随机选的专属端口，PID 可靠。"""
    if os.name != "nt" or not port:
        return 0
    try:
        import struct as _struct
        import ctypes as _ct
        import ctypes.wintypes as _wt
        iphlp = _ct.windll.iphlpapi
        AF_INET = 2
        TCP_TABLE_OWNER_PID_LISTENER = 3
        size = _wt.DWORD(0)
        iphlp.GetExtendedTcpTable(None, _ct.byref(size), False, AF_INET, TCP_TABLE_OWNER_PID_LISTENER, 0)
        if 0 < size.value <= 8 * 1024 * 1024:
            buf = _ct.create_string_buffer(size.value)
            rc = iphlp.GetExtendedTcpTable(buf, _ct.byref(size), False, AF_INET, TCP_TABLE_OWNER_PID_LISTENER, 0)
            if rc == 0:
                raw = buf.raw
                n = _struct.unpack_from("<I", raw, 0)[0]
                want = int(port)
                for i in range(n):
                    off = 4 + i * 24
                    if off + 24 > len(raw):
                        break
                    lport = _struct.unpack_from("<I", raw, off + 8)[0]
                    lp = ((lport & 0xFF) << 8) | ((lport >> 8) & 0xFF)
                    if lp == want:
                        return int(struct.unpack_from("<I", raw, off + 20)[0])
    except Exception:
        pass
    try:
        r = subprocess.run(["netstat", "-ano", "-p", "tcp"], capture_output=True, text=True,
                           encoding="gbk", errors="replace", timeout=2.5, creationflags=0x08000000)
        want = ":%d" % int(port)
        for ln in (r.stdout or "").splitlines():
            parts = ln.split()
            if len(parts) >= 5 and parts[0].upper() == "TCP" and parts[1].endswith(want) and "LISTEN" in parts[3].upper():
                if parts[-1].isdigit():
                    return int(parts[-1])
    except Exception:
        pass
    return 0


def cleanup_profile_cache(profile_dir):
    """清理独立浏览器配置里的可再生缓存（HTTP/代码/GPU/组件更新/指标等），保留进度数据（Local Storage / IndexedDB）。"""
    targets = [
        "Default/Cache", "Default/Code Cache", "Default/GPUCache", "Default/DawnCache",
        "Default/DawnGraphiteCache", "Default/DawnWebGPUCache", "Default/GraphiteDawnCache",
        "Default/Service Worker/CacheStorage", "Default/EntityExtraction",
        "GPUCache", "ShaderCache", "GrShaderCache", "GraphiteDawnCache", "DawnCache",
        "component_crx_cache", "BrowserMetrics", "Crashpad", "Edge Entity Extraction",
        "Safe Browsing", "SmartScreen",
    ]
    freed = 0
    for rel in targets:
        p = os.path.join(profile_dir, *rel.split("/"))
        try:
            if os.path.isdir(p):
                for r, ds, fs in os.walk(p):
                    for f in fs:
                        try:
                            freed += os.path.getsize(os.path.join(r, f))
                        except OSError:
                            pass
                shutil.rmtree(p, ignore_errors=True)
            elif os.path.isfile(p):
                freed += os.path.getsize(p)
                os.remove(p)
        except Exception:
            pass
    for rel in ("Default/settings_diagnostic.log",):
        p = os.path.join(profile_dir, *rel.split("/"))
        if os.path.isfile(p):
            try:
                os.remove(p)
            except OSError:
                pass
    return freed


def launch_browser(exe, dbg_port, url, window=None):
    os.makedirs(PROFILE_DIR, exist_ok=True)
    args = [
        exe,
        "--remote-debugging-port=%d" % dbg_port,
        "--remote-allow-origins=*",
        "--user-data-dir=" + PROFILE_DIR,
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-mode",
        "--disable-session-crashed-bubble",
        "--disable-sync",
        "--disable-component-update",
        "--disable-background-networking",
        "--disable-breakpad",
        "--metrics-recording-only",
        "--disable-features=msEdgeSync,msEdgeFRE,msFirstRunExperience,msEdgeOnRamp",
        "--app=" + url,
    ]
    wx = wy = None
    if window:
        try:
            wx, wy, ww, wh = [int(round(float(v))) for v in window]
            args += ["--window-position=%d,%d" % (wx, wy), "--window-size=%d,%d" % (ww, wh)]
        except Exception:
            wx = None
    if wx is None:
        args.append("--window-size=1440,940")
    return subprocess.Popen(args, close_fds=True)


# ------------------------------------------------------------------ sync helpers
def hash_state(st):
    import hashlib
    raw = json.dumps({k: bool(st[k]) for k in sorted(st)}, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha1(raw.encode("ascii")).hexdigest()[:16]


def existing_state():
    try:
        d = json.load(open(EXPORT_JSON, encoding="utf-8"))
        return {k: bool(v) for k, v in d.items() if not k.startswith("__") and isinstance(v, bool)}
    except Exception:
        return None


def prune_history(keep=None):
    try:
        Q.prune_exports(keep or Q.KEEP_EXPORTS)
    except Exception:
        pass


def push_progress(port, payload_obj, hash_, url_prefix, timeout=6.0):
    js_json = json.dumps(json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":")))
    expr = (
        "(function(json, hash){try{"
        "var saved=JSON.parse(json);"
        "var st=validateProgressFile(saved);"
        "var a=window.alert,c=window.confirm;"
        "window.alert=function(){};window.confirm=function(){return true;};"
        "try{applySavedState(st,'import');}finally{window.alert=a;window.confirm=c;}"
        "window.__guciaSyncHash=hash;"
        "return JSON.stringify({ok:true,skipped:st.skipped||0,collected:progressMarkers().filter(function(m){return m.collected;}).length});"
        "}catch(e){return JSON.stringify({ok:false,error:String(e&&e.message||e)});}})(%s,%s)"
    ) % (js_json, json.dumps(hash_))
    val = cdp_eval(port, expr, url_prefix, strict=True, timeout=timeout)
    try:
        return json.loads(val) if isinstance(val, str) else {"ok": False, "error": "bad result %r" % (val,)}
    except Exception:
        return {"ok": False, "error": "bad json %r" % (val,)}


def _make_kill_on_close_job(proc):
    """把子进程放进 Job Object（关闭句柄即杀掉整个进程树）。
    PyInstaller 单文件 exe 会由引导进程再启动真正的应用子进程，只 terminate 引导进程会留下孤儿进程；
    用 Job Object 可以保证停止 / 关闭工具 / 主进程异常退出时，追踪子进程和它的子进程都被清理。"""
    if os.name != "nt":
        return None
    try:
        k = ctypes.windll.kernel32
        k.CreateJobObjectW.restype = ctypes.c_void_p
        k.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        job = k.CreateJobObjectW(None, None)
        if not job:
            return None
        try:
            class _IO(ctypes.Structure):
                _fields_ = [("ReadOperationCount", ctypes.c_ulonglong), ("WriteOperationCount", ctypes.c_ulonglong),
                            ("OtherOperationCount", ctypes.c_ulonglong), ("ReadTransferCount", ctypes.c_ulonglong),
                            ("WriteTransferCount", ctypes.c_ulonglong), ("OtherTransferCount", ctypes.c_ulonglong)]
            class _BASIC(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                            ("LimitFlags", ctypes.c_uint32), ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", ctypes.c_uint32),
                            ("Affinity", ctypes.c_size_t), ("PriorityClass", ctypes.c_uint32),
                            ("SchedulingClass", ctypes.c_uint32)]
            class _EXT(ctypes.Structure):
                _fields_ = [("BasicLimitInformation", _BASIC), ("IoInfo", _IO),
                            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]
            info = _EXT()
            info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            k.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
            k.SetInformationJobObject.restype = ctypes.c_int
            ok = k.SetInformationJobObject(ctypes.c_void_p(job), 9, ctypes.byref(info), ctypes.sizeof(info))
            if not ok:
                raise RuntimeError("SetInformationJobObject failed")
            k.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            k.AssignProcessToJobObject.restype = ctypes.c_int
            ok = k.AssignProcessToJobObject(ctypes.c_void_p(job), ctypes.c_void_p(int(proc._handle)))
            if not ok:
                raise RuntimeError("AssignProcessToJobObject failed")
            return job
        except Exception:
            try:
                k.CloseHandle.argtypes = [ctypes.c_void_p]
                k.CloseHandle.restype = ctypes.c_int
                k.CloseHandle(ctypes.c_void_p(job))
            except Exception:
                pass
            return None
    except Exception:
        return None


# ------------------------------------------------------------------ controller
class Controller(object):
    """自动同步控制器：start/stop/pause/resume/run_once/relaunch_browser。

    回调（都在后台线程里调用，GUI 端需自行转回主线程）：
      log(msg)        一行日志文本（已带时间前缀）
      state(dict)     状态快照：
        status: idle|starting|wait_game|wait_world|syncing|synced|wait_page|no_page|paused|error
        msg/detail: 主要状态文字/补充
        collected/total/last_sync
        mode: local|online   mode_desc/url/page
    """

    def __init__(self, log=None, state=None):
        self._log_cb = log or (lambda m: None)
        self._state_cb = state or (lambda s: None)
        self.mode_pref = "online"        # online（默认，免部署）| local（使用所选本地地图目录）
        self.map_dir = MAP_DIR           # 本地地图站点目录（仅本地模式用；可在界面里选择）
        self.last_export = None          # 最近一次导出的时间命名文件名
        self.port = 8765
        self.auto_scan = False          # True=后台持续扫描（自动扫描）；False=只做启动时的一次扫描
        self.open_browser = True
        self.auto_open_browser = True   # GUI 设为 False：启动/自动同步重启时都不自动弹地图窗口，点按钮才打开（CLI 保持 True）
        self.exit_on_browser_close = False
        self.master = json.load(open(P.resource("master_map.json"), encoding="utf-8"))
        self._stop = threading.Event()
        self._pause = threading.Event()
        self._thread = None
        self._watch_mode = False        # 当前工作线程是否是自动同步 watch 循环
        self._manual_needed = False     # 兼容旧标记（自动同步现在会自动定位，不再要求手动点击）
        self._auto_hunt_next = 0.0      # 自动同步自动全内存定位的冷却截止时间
        self._auto_hunt_fail = 0        # 连续自动定位失败次数（指数退避）
        self._server_dir = None         # 当前本地服务指向的目录（用于判断切换自动同步时能否复用服务/窗口）
        self._scan_lock = threading.Lock()
        self._browser_lock = threading.RLock()
        self.srv = None
        self.browser_proc = None
        self.browser_ok = False
        self.browser_pids = set()       # 本工具独立浏览器配置的进程 PID（窗口只认这些进程的窗口）
        self.browser_hwnd = None        # 地图浏览器窗口句柄（悬浮模式用）
        self.overlay_mode = False       # 悬浮小地图模式：无边框、置顶、半透明
        self.overlay_click_through = False   # 默认鼠标可操作（能直接点地图：缩放、看攻略、路线规划）；可随时切回穿透
        self.overlay_alpha = 242        # 悬浮窗不透明度（0~255）
        self.overlay_size = "mid"       # 悬浮窗大小档位：small / mid / large
        self.overlay_big = False        # 规划模式（放大到接近全屏，展开侧栏，给路线规划/攻略详情留空间）
        self._overlay_small_rect = None  # 进入规划模式前的小窗位置（物理像素 [x,y,w,h]）
        self.overlay_clean = _OVERLAY_CLEAN_DEFAULT  # 纯净模式：隐藏 Gucia 自带界面（侧栏/顶部工具/缩放条等），只留地图与点位
        self._overlay_clean_small = _OVERLAY_CLEAN_DEFAULT  # 进入规划模式前的纯净状态（退出时恢复）
        self.overlay_trail = False      # 行走轨迹（默认关闭，控制条「更多」里开关，随悬浮设置保存）
        self._overlay_metrics_cache = None  # (hwnd, dpr, insets) 避免每次开启悬浮都走 CDP 测量
        self._overlay_sidebar_collapsed = True
        self._player_thread = None
        self._player_stop = threading.Event()
        self._player_tracker = None
        self._player_proc = None
        self._player_job = None            # {"h": Job 句柄, "closed": bool}；每次启动独立，避免旧线程误杀新子进程
        self._player_job_lock = threading.Lock()
        self._player_stopfile = None
        self._player_source_thread = None
        self._player_last = None
        self._player_last_ts = 0.0
        self._player_sent = None
        self._player_sent_ts = 0.0
        self._player_push_fail = 0
        self._player_logged_ok = False
        self._player_state = {"ok": False, "state": "idle", "scanning": False}
        self._overlay_follow = True     # 悬浮窗是否跟随玩家居中（拖动地图后自动暂停，点「定位/跟随中」恢复）
        self._overlay_force_follow_once = True  # 每次进入悬浮模式时，强制把页面的跟随状态恢复为开启
        self._overlay_refreshing = False
        self.overlay_cfg = {"size": "mid", "alpha": 242, "rect": None}  # 位置/大小的持久化配置（rect 为 DIP 相对工作区）
        self._overlay_saved = None      # 悬浮前的窗口样式/位置，关闭悬浮时恢复
        self._overlay_layout = None     # 悬浮窗当前布局：x/y/w/h（屏幕物理像素）、insets、dpr
        self._overlay_sidebar_was_collapsed = None
        self._overlay_prev_fg = None    # 切到可操作前的前台窗口，恢复穿透时还原焦点
        self.dbg_port = None
        self.url = None
        self.url_prefix = None
        self.mode = None
        self.mode_desc = ""
        self.last_st = None
        self.last_hash = None
        self._note_key = None
        self._page_up = False
        self._prep_lock = threading.Lock()
        self._prep_running = False
        self._overlay_apply_lock = threading.RLock()  # 悬浮套用 / 收尾 / 关闭互斥（准备线程与打开窗口线程可能同时触发）
        self._active = False
        self._push_lock = threading.Lock()
        self._run_id = 0
        self._browser_started = False
        self._probe = None            # 轻量变更探测（StateProbe）；None 表示下次完整读取
        self._live_cache = None       # 上次读取的实时进度快照（供探测增量更新，免整表重读）
        self._probe_warned = False
        self._probe_false_n = 0       # 探测说「有变化」但完整读取后进度没变 的连续次数
        self._probe_fallback = False  # 探测对当前数据不稳定 → 改为定时完整读取（不再用探测）
        self._probe_fallback_warned = False
        self._last_pid = None
        self._game_ver_pid = None
        self._game_ver_last_check = 0.0
        self.game_update_notice = None   # 游戏版本变化/与适配版本不一致时的提醒（供界面 toast 一次）
        self._fail_n = 0
        self._final_lock = threading.Lock()
        self._last_final_ts = 0.0
        self._last_final_hash = None
        self._exit_export_name = None
        self.state = {"status": "idle", "msg": "未启动", "detail": "", "collected": None, "total": V.COVERED_MARKERS,
                      "last_sync": None, "mode": None, "mode_desc": "", "url": None, "page": False,
                      "export_file": None}

    # ---------- callbacks ----------
    def log(self, msg):
        try:
            self._log_cb("[%s] %s" % (ts(), msg))
        except Exception:
            pass

    def _emit(self, **kw):
        if "scan" not in kw:
            kw["scan"] = None  # 非扫描阶段的事件清掉扫描进度，界面进度条恢复为收集进度
        self.state.update(kw)
        try:
            self._state_cb(dict(self.state))
        except Exception:
            pass

    # ---------- mode ----------
    def has_local(self):
        try:
            return os.path.isfile(os.path.join(self.map_dir, "index.html"))
        except Exception:
            return False

    def resolved_mode(self):
        # 默认官方在线；只有用户明确选择「本地离线」才用本地目录（不因为旁边碰巧有 gucia_map 就擅自切换）
        return "local" if self.mode_pref == "local" else "online"

    # ---------- lifecycle ----------
    def start(self):
        with self._browser_lock:
            if self._active:
                return True
            self._stop.clear()
            self._pause.clear()
            self._note_key = None
            self._probe = None
            self._live_cache = None
            self._manual_needed = False
            self._auto_hunt_next = 0.0
            self._auto_hunt_fail = 0
            self._probe_false_n = 0
            self._probe_fallback = False
            self._probe_fallback_warned = False
            self.dbg_port = free_port()
            if not self._launch_stack():
                return False
            self._active = True
            self._run_id += 1
            run_id = self._run_id
            self._watch_mode = bool(self.auto_scan)
            target = self._watch_loop if self.auto_scan else self._single_scan
            self._thread = threading.Thread(target=target, args=(run_id,), daemon=True)
            self._thread.start()
            return True

    def is_alive(self):
        t = self._thread
        return bool(t is not None and t.is_alive())

    def is_started(self):
        return bool(self._active)

    def stop(self, final=False):
        if final and self.auto_scan:
            try:
                self._final_export("关闭工具")
            except Exception:
                pass
        self._stop.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=4.0)
        self._thread = None
        self._active = False
        self._watch_mode = False
        self._manual_needed = False
        self._server_dir = None
        self._run_id += 1
        self._probe = None
        self._live_cache = None
        self._last_pid = None
        try:
            self._stop_player_tracking()
        except Exception:
            pass
        with self._browser_lock:
            self._terminate_browser_locked()
        try:
            # 浏览器已退出：趁关闭时清一次可再生的浏览器缓存（不影响下次启动速度）
            freed = cleanup_profile_cache(PROFILE_DIR)
            if freed > 2 * 1024 * 1024:
                self.log("已清理 Gucia Library 地图窗口缓存 %.0f MB" % (freed / 1048576.0))
        except Exception:
            pass
        self._close_server()
        self._emit(status="idle", msg="已停止", detail="", page=False)

    def _push_guarded(self, sync, st, timeout=3.0):
        if not self._push_lock.acquire(timeout=timeout):
            return False, "busy"
        try:
            return self._try_push(sync, st)
        finally:
            self._push_lock.release()

    def _final_export(self, reason):
        """游戏退出 / 关闭工具时：按最后一次读取到的进度导出一次，并尽量写入已打开的地图。"""
        st = self.last_st
        if not st:
            return None
        h = self.last_hash or hash_state(st)
        now = time.time()
        if h == self._last_final_hash and now - self._last_final_ts < 8:
            return None
        sync = None
        with self._final_lock:
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    res = Q.write_outputs(st, master=self.master)
                prune_history()
                if isinstance(res, tuple) and len(res) >= 3 and res[2]:
                    self.last_export = os.path.basename(res[2])
                    sync = res[0]
            except Exception as e:
                self.log("最终导出失败：%r" % (e,))
                return None
            self._last_final_hash = h
            self._last_final_ts = time.time()
            self._emit(export_file=self.last_export, last_sync=time.strftime("%H:%M:%S"),
                       collected=sum(1 for v in st.values() if v), total=len(st))
            self.log("%s：已按最后一次进度导出 %s" % (reason, self.last_export))
        if sync is not None and self._page_alive():
            ok, r = self._push_guarded(sync, st, timeout=2.0)
            if ok:
                self.log("%s：已同步到 Gucia Library 地图（已收集 %s / %d 个点位）" % (reason, r.get("collected"), len(st)))
            else:
                self.log("%s：地图窗口暂未就绪，仅保留导出文件（%s）" % (reason, str(r)[:60]))
        return self.last_export

    def restart(self, pref=None):
        if pref is not None:
            self.mode_pref = pref
        self.stop()
        return self.start()

    def set_auto_scan(self, on):
        """切换自动同步：服务/页面/目录都没变时**软切换**（只启动/停止后台 watch 线程，不关服务器、不关地图窗口），
        避免先开窗口再开同步时重启浏览器导致的页面资源加载失败/白屏/闪烁；模式或本地目录变化时才重启整套。"""
        on = bool(on)
        if not self._active:
            self.auto_scan = on
            return self.start() if on else True
        mode_mismatch = (self.resolved_mode() != getattr(self, "mode", None))
        dir_mismatch = False
        if self.resolved_mode() == "local":
            cur = getattr(self, "_server_dir", None)
            if cur is not None:
                try:
                    dir_mismatch = (os.path.normcase(os.path.abspath(cur)) != os.path.normcase(os.path.abspath(self.map_dir)))
                except Exception:
                    dir_mismatch = True
        if mode_mismatch or dir_mismatch:
            self.auto_scan = on
            return self.restart()
        self.auto_scan = on
        if on:
            t = self._thread
            if t is not None and t.is_alive() and self._watch_mode:
                return True
            if t is not None and t is not threading.current_thread():
                try:
                    t.join(timeout=3.0)
                except Exception:
                    pass
            self._run_id += 1
            run_id = self._run_id
            self._stop.clear()
            self._pause.clear()
            self._probe = None
            self._live_cache = None
            self._manual_needed = False
            self._auto_hunt_next = 0.0
            self._auto_hunt_fail = 0
            self._probe_false_n = 0
            self._probe_fallback = False
            self._watch_mode = True
            self._thread = threading.Thread(target=self._watch_loop, args=(run_id,), daemon=True)
            self._thread.start()
            if self.is_page_open():
                try:
                    self._apply_tool_patch()
                except Exception:
                    pass
            return True
        # 关闭自动同步：只让 watch 线程退出，保留本地服务与地图窗口
        self._run_id += 1
        self._watch_mode = False
        t = self._thread
        if t is not None and t is not threading.current_thread():
            try:
                t.join(timeout=5.0)
            except Exception:
                pass
        self._thread = None
        self._probe = None
        self._live_cache = None
        try:
            self._emit(status=("synced" if self._page_up else "no_page"),
                       msg=("已同步到 Gucia Library 地图" if self._page_up else "已导出进度文件"),
                       detail="")
        except Exception:
            pass
        return True

    def pause(self):
        self._pause.set()
        self._note_key = None
        self.log("已暂停自动同步")
        self._emit(status="paused", msg="已暂停自动同步", detail="")

    def resume(self):
        self._pause.clear()
        self._note_key = None
        self.log("继续自动同步")

    def is_paused(self):
        return self._pause.is_set()

    def _close_server(self):
        s = self.srv
        self.srv = None
        if s is not None:
            try:
                s.shutdown()
            except Exception:
                pass
            try:
                s.server_close()
            except Exception:
                pass

    def _terminate_browser_locked(self):
        was_started = self._browser_started
        was_page_up = self._page_up
        self._browser_started = False
        p = self.browser_proc
        self.browser_proc = None
        self.browser_ok = False
        self.browser_pids = set()
        self.browser_hwnd = None
        self._overlay_saved = None
        self._overlay_layout = None
        self._overlay_metrics_cache = None
        self.overlay_big = False
        self._overlay_small_rect = None
        self.overlay_clean = _OVERLAY_CLEAN_DEFAULT
        self._overlay_clean_small = _OVERLAY_CLEAN_DEFAULT
        self._overlay_prev_fg = None
        self._overlay_sidebar_was_collapsed = None
        try:
            self._stop_player_tracking()
        except Exception:
            pass
        port = self.dbg_port
        alive_proc = p is not None and p.poll() is None
        if port and (was_started or was_page_up or alive_proc):
            try:
                cdp_browser_close(port)
            except Exception:
                pass
        if alive_proc:
            # 先等浏览器自己退出（Browser.close 通常 0.2~0.6 秒），超时再 terminate / kill
            t0 = time.time()
            while time.time() - t0 < 1.2 and p.poll() is None:
                time.sleep(0.05)
            if p.poll() is None:
                try:
                    p.terminate()
                    try:
                        p.wait(timeout=1.2)
                    except Exception:
                        p.kill()
                        try:
                            p.wait(timeout=0.6)
                        except Exception:
                            pass
                except Exception:
                    pass

    def _page_alive(self):
        try:
            if not (self._browser_started and self.dbg_port and self.url_prefix):
                return False
            return bool(cdp_page_exists(self.dbg_port, self.url_prefix))
        except Exception:
            return False

    def _browser_window_present(self):
        """地图浏览器窗口是否还在（区分「窗口被关掉」与「页面正在刷新 / 调试端口暂时不可用」）。"""
        hwnd = self.browser_hwnd
        try:
            if hwnd and MO.is_window(hwnd):
                return True
            # 只有本工具确实启动过浏览器（或记录过句柄）才按标题兜底找窗口：
            # 否则用户自己用浏览器打开的 Gucia 网页（或另一个工具实例的窗口）会被误当成我们的地图窗口
            if self._browser_started or self.browser_proc is not None or hwnd is not None:
                pids = set(self.browser_pids or ())
                if self.browser_proc is not None:
                    try:
                        pids.add(int(self.browser_proc.pid))
                    except Exception:
                        pass
                if not pids and self.browser_proc is not None:
                    pids |= profile_browser_pids(PROFILE_DIR)
                h = MO.find_gucia_window(pids=pids) if pids else None
                if h and MO.is_window(h):
                    self.browser_hwnd = h
                    return True
        except Exception:
            pass
        # 只有从未拿到窗口句柄时才用进程存活兜底；已有句柄后优先看窗口本身（窗口关了进程可能还没退干净）
        if hwnd is None:
            p = self.browser_proc
            if p is not None and p.poll() is None:
                return True
            if self._browser_started and self.dbg_port and self.url_prefix:
                try:
                    if cdp_page_exists(self.dbg_port, self.url_prefix):
                        return True
                except Exception:
                    pass
        return False

    def _browser_window_gone(self):
        """已记录过地图窗口句柄、且该窗口现在已经不存在（用户点了关闭 / 窗口被销毁）。"""
        hwnd = self.browser_hwnd
        return bool(hwnd and not MO.is_window(hwnd))

    def _handle_browser_closed(self):
        """地图窗口真正关闭后的统一清理（watch 循环与 GUI 巡检共用；可重复调用）。"""
        self._page_up = False
        self.browser_ok = False
        self._browser_started = False
        self.browser_hwnd = None
        p = self.browser_proc
        self.browser_proc = None
        if p is not None and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass
        if self.overlay_mode:
            self.overlay_mode = False
            self._overlay_saved = None
            self._overlay_layout = None
            self._overlay_metrics_cache = None
            self.overlay_big = False
            self._overlay_small_rect = None
            self._overlay_prev_fg = None
            self._overlay_sidebar_was_collapsed = None
            try:
                self._stop_player_tracking()
            except Exception:
                pass
            self.log("悬浮地图窗口已关闭")
        self.log("Gucia Library 地图窗口已关闭")
        self._emit(page=False, status=("paused" if self._pause.is_set() else "no_page"),
                   msg="Gucia Library 地图窗口已关闭",
                   detail=("自动同步继续运行；点击「打开 Gucia 地图」可重新打开并继续写入"
                           if self.auto_scan else "点「打开 Gucia 地图」可重新打开"))
        if self.exit_on_browser_close:
            self._stop.set()

    def _launch_browser_wait(self, exe, timeout=24.0):
        """启动独立浏览器窗口并等调试端口出现。
        正常路径不做 PowerShell 清理、不清缓存（每次省 2~4 秒）；只有启动失败（可能被遗留进程占用了同一配置）才清理后重试一次。
        首次等待放宽到 12 秒（机器繁忙时 Edge 启动 + 页面加载可能超过 5 秒，过早就清理重试会把正在打开的窗口杀掉再开一次 →
        用户看到「连续开了两次」）；若新窗口已经出现只是调试端口还没起来，再额外多等一会儿，尽量不重启。"""
        def _attempt(wait_s):
            try:
                before_wins = MO.chrome_windows()
            except Exception:
                before_wins = set()
            if self.overlay_mode and self._overlay_saved is not None and not MO.is_window(self.browser_hwnd or 0):
                # 上一次尝试的窗口已经没了：清掉提前套用留下的状态，本次重新来
                self._overlay_saved = None
                self._overlay_layout = None
                self._overlay_pending_init = False
                self._overlay_metrics_refined = False
            # 悬浮模式冷启动：直接按悬浮目标区域开窗（不先闪 1440×940 大窗）
            proc = launch_browser(exe, self.dbg_port, self.url, window=self._overlay_launch_geometry())
            self.browser_proc = proc
            self._browser_started = True
            allowed = set()
            try:
                allowed.add(int(proc.pid))
            except Exception:
                pass
            self.browser_pids = set(allowed)
            pids_checked_at = 0.0
            pids_fallback_done = False
            t0 = time.time()
            ok = False
            exited_at = None
            win_seen_at = None
            early_done = False
            while time.time() - t0 < wait_s:
                if self._stop.is_set():
                    break
                if cdp_page_exists(self.dbg_port, self.url_prefix):
                    ok = True
                    break
                if proc.poll() is not None:
                    if exited_at is None:
                        exited_at = time.time()
                    elif time.time() - exited_at > 0.6:
                        break
                # 快速从调试端口反查浏览器主进程 PID（<1ms），让新窗口一出现就能被认领并提前套悬浮；
                # 仅当端口迟迟没人监听（异常启动）才回退慢速 PowerShell 查询。
                if (win_seen_at is None or not early_done) and (time.time() - t0) > 0.35 and (time.time() - pids_checked_at) > 0.35:
                    pids_checked_at = time.time()
                    dp = debug_port_pid(self.dbg_port)
                    if dp and int(dp) not in allowed:
                        allowed.add(int(dp))
                        self.browser_pids = set(allowed)
                    elif not dp and not pids_fallback_done and (time.time() - t0) > 2.8:
                        pids_fallback_done = True
                        got = profile_browser_pids(PROFILE_DIR)
                        if got:
                            allowed |= set(got)
                            self.browser_pids = set(allowed)
                if win_seen_at is None and (time.time() - t0) > 2.0:
                    try:
                        cur = MO.chrome_windows()
                    except Exception:
                        cur = set()
                    if any(h not in (before_wins or set()) and MO.window_process_id(h) in allowed for h in cur):
                        win_seen_at = time.time()
                # 悬浮模式：窗口一出现就先套上悬浮样式（不等调试端口 / 页面就绪），消除「先大窗后小窗」的跳动；
                # 只认本工具独立配置进程（allowed PIDs）的窗口，避免误套到用户自己的浏览器窗口
                if self.overlay_mode and not early_done:
                    try:
                        cur = MO.chrome_windows()
                        new = [h for h in cur if h not in (before_wins or set()) and MO.is_window(h)
                               and MO.window_process_id(h) in allowed]
                        titled = [h for h in new if ("Gucia" in (MO.window_title(h) or "") or "白银之城" in (MO.window_title(h) or ""))]
                        cand = None
                        if titled:
                            cand = titled[0]
                        elif len(new) == 1:
                            cand = new[0]
                        if cand and self._early_apply_overlay(cand):
                            early_done = True
                            if win_seen_at is None:
                                win_seen_at = time.time()
                    except Exception:
                        pass
                time.sleep(0.12)
            # 新窗口已出现但调试端口还没就绪（加载慢）：再多给 6 秒，不轻易判定失败
            if not ok and win_seen_at is not None and not self._stop.is_set():
                t1 = time.time()
                while time.time() - t1 < 6.0:
                    if cdp_page_exists(self.dbg_port, self.url_prefix):
                        ok = True
                        break
                    time.sleep(0.15)
            return ok, before_wins

        ok, before_wins = _attempt(min(12.0, timeout))
        if not ok and not self._stop.is_set():
            try:
                kill_browsers_using_profile(PROFILE_DIR)
            except Exception:
                pass
            try:
                if self.browser_proc is not None and self.browser_proc.poll() is None:
                    self.browser_proc.terminate()
            except Exception:
                pass
            ok, before_wins = _attempt(max(4.0, timeout - 12.0))
        self.browser_ok = ok
        self._page_up = ok
        if ok:
            # 记录本次新开的地图窗口：只认本工具独立配置进程（调试端口 PID / profile PIDs）的窗口，不按标题抓用户自己的浏览器
            try:
                if self.browser_proc is not None:
                    self.browser_pids.add(int(self.browser_proc.pid))
            except Exception:
                pass
            try:
                dp = debug_port_pid(self.dbg_port)
                if dp:
                    self.browser_pids.add(int(dp))
            except Exception:
                pass
            nb = self._find_browser_window(before_wins, timeout=3.0, pids=self.browser_pids)
            if nb is None:
                got = profile_browser_pids(PROFILE_DIR)
                if got:
                    self.browser_pids |= set(got)
                nb = self._find_browser_window(before_wins, timeout=2.0, pids=self.browser_pids)
                if nb is None and self.browser_pids:
                    nb = MO.find_gucia_window(pids=self.browser_pids)
            if nb is not None and (self._overlay_saved is None or nb == self.browser_hwnd
                                   or not MO.is_window(self.browser_hwnd)):
                self.browser_hwnd = nb
            self._overlay_metrics_cache = None
            if self.overlay_mode and self.browser_hwnd:
                self._apply_overlay_now()
        return ok

    # ---------- 悬浮小地图 ----------
    def _find_browser_window(self, before_wins, timeout=2.0, pids=None):
        t0 = time.time()
        last_new = None
        while time.time() - t0 < timeout:
            try:
                cur = MO.chrome_windows()
            except Exception:
                cur = set()
            new = [h for h in cur if h not in (before_wins or set()) and MO.is_window(h)
                   and (pids is None or MO.window_process_id(h) in pids)]
            if new:
                last_new = new
                titled = [h for h in new if "Gucia" in (MO.window_title(h) or "") or "白银之城" in (MO.window_title(h) or "")]
                if titled:
                    return titled[0]
                t2 = [h for h in new if MO.window_title(h)]
                if t2:
                    t2.sort(key=lambda h: -(MO._get_rect(h)[2] - MO._get_rect(h)[0]))
                    return t2[0]
            time.sleep(0.1)
        if last_new:
            last_new.sort(key=lambda h: 0 if MO.window_title(h) else 1)
            return last_new[0]
        return None

    # --- 悬浮配置与几何 ---
    def set_overlay_config(self, cfg):
        """应用保存的悬浮设置（大小 / 不透明度 / 位置；位置为 DIP 相对工作区左上角）。"""
        if not isinstance(cfg, dict):
            return
        if cfg.get("size") in ("small", "mid", "large"):
            self.overlay_size = cfg["size"]
        try:
            a = int(cfg.get("alpha"))
            if 120 <= a <= 255:
                self.overlay_alpha = a
        except Exception:
            pass
        r = cfg.get("rect")
        if isinstance(r, (list, tuple)) and len(r) == 4:
            try:
                vals = [float(v) for v in r]
                if vals[2] >= 120 and vals[3] >= 90:
                    self.overlay_cfg["rect"] = vals
            except Exception:
                pass
        self.overlay_cfg["size"] = self.overlay_size
        self.overlay_cfg["alpha"] = self.overlay_alpha
        if "trail" in cfg:
            self.overlay_trail = bool(cfg.get("trail"))

    def _sync_overlay_cfg(self):
        self.overlay_cfg["size"] = self.overlay_size
        self.overlay_cfg["alpha"] = self.overlay_alpha
        self.overlay_cfg["trail"] = bool(self.overlay_trail)
        lay = self._overlay_layout
        if lay:
            try:
                wa = MO.work_area()
                dpr = float(lay.get("dpr") or 1.0)
                if self.overlay_big and self._overlay_small_rect:
                    rr = self._overlay_small_rect
                else:
                    rr = [lay["x"], lay["y"], lay["w"], lay["h"]]
                self.overlay_cfg["rect"] = [
                    round((rr[0] - wa[0]) / dpr, 1),
                    round((rr[1] - wa[1]) / dpr, 1),
                    round(rr[2] / dpr, 1),
                    round(rr[3] / dpr, 1),
                ]
            except Exception:
                pass

    def get_overlay_config(self):
        self._sync_overlay_cfg()
        rect = self.overlay_cfg.get("rect")
        return {"size": self.overlay_size, "alpha": self.overlay_alpha,
                "rect": list(rect) if rect else None, "trail": bool(self.overlay_trail)}

    def overlay_size_label(self):
        for k, lab, w, h in OVERLAY_SIZES:
            if k == self.overlay_size:
                return lab
        return "中"

    def overlay_alpha_label(self):
        try:
            return OVERLAY_ALPHA_LABELS[list(OVERLAY_ALPHAS).index(int(self.overlay_alpha))]
        except Exception:
            return "高"

    def _overlay_dpi_metrics(self, hwnd=None):
        """返回 (dpr, (左, 上, 右, 下))：浏览器窗口缩放，以及自绘标题栏/边框占用的像素。
        同一窗口只测量一次（走 CDP 测 outer/inner 差），之后直接复用，避免每次切换悬浮都多花一次往返。
        注意：outer−inner 差里除了窗口边框，还可能混进页面滚动条（约 13 CSS px 宽）或浏览器提示条（约 36 CSS px 高，
        新窗口加载时偶尔出现）——这些不是边框，套进裁剪区会让可见区域错位、玩家蓝点偏到一边。
        所以差值先按合理范围校验（Chromium 边框 CSS 尺寸与 DPI 无关：侧边 ~6.5~7.5，顶部 ~29~30），超出范围就按默认值估算。"""
        h = int(hwnd or self.browser_hwnd or 0)
        c = self._overlay_metrics_cache
        if h and c and c[0] == h:
            return c[1], c[2]
        dpr = None
        side = top = None
        try:
            js = ("JSON.stringify({ow:outerWidth,oh:outerHeight,iw:innerWidth,ih:innerHeight,"
                  "dpr:devicePixelRatio})")
            m = json.loads(cdp_eval(self.dbg_port, js, self.url_prefix, timeout=2.5))
            dpr = float(m.get("dpr") or 1.0)
            ow, oh = float(m.get("ow") or 0), float(m.get("oh") or 0)
            iw, ih = float(m.get("iw") or 0), float(m.get("ih") or 0)
            if ow > iw > 0 and oh > ih > 0:
                side = max(0.0, (ow - iw) / 2.0)
                top = max(0.0, (oh - ih) - side)
                if not (4.0 <= side <= 10.0 and 22.0 <= top <= 34.0):
                    side = top = None   # 被滚动条 / 提示条污染：丢弃，按默认边框估算
        except Exception:
            pass
        if dpr is None or dpr <= 0:
            try:
                dpr = float(ctypes.windll.user32.GetDpiForWindow(ctypes.c_void_p(h))) / 96.0
            except Exception:
                dpr = 1.0
        if dpr <= 0:
            dpr = 1.0
        if side is None:
            side = 7.0
        if top is None:
            top = 30.0
        l = int(round(side * dpr))
        t = int(round(top * dpr))
        b = int(round(side * dpr))
        if h:
            self._overlay_metrics_cache = (h, dpr, (l, t, l, b))
        return dpr, (l, t, l, b)

    def _overlay_size_dip(self):
        w_dip, h_dip = 480, 320
        for k, lab, ww, hh in OVERLAY_SIZES:
            if k == self.overlay_size:
                w_dip, h_dip = ww, hh
                break
        return w_dip, h_dip

    def _overlay_target_rect(self, dpr):
        """按保存的位置（右上角锚点）与当前档位尺寸计算可见区域的屏幕物理像素 (x, y, w, h)，夹在工作区内。"""
        wa = MO.work_area()
        waw, wah = wa[2] - wa[0], wa[3] - wa[1]
        margin = int(round(16 * dpr))
        w_dip, h_dip = self._overlay_size_dip()
        w = max(200, min(int(round(w_dip * dpr)), max(200, waw - 2 * margin)))
        h = max(150, min(int(round(h_dip * dpr)), max(150, wah - 2 * margin)))
        x = wa[2] - margin - w
        y = wa[1] + margin
        saved = self.overlay_cfg.get("rect")
        if saved and len(saved) == 4:
            try:
                # 只沿用保存的位置（右上角保持不动，尺寸始终按档位，避免旧尺寸残留）
                rx = wa[0] + int(round((float(saved[0]) + float(saved[2])) * dpr)) - w
                y = wa[1] + int(round(float(saved[1]) * dpr))
                x = max(wa[0], min(rx, wa[2] - w))
                y = max(wa[1], min(y, wa[3] - h))
            except Exception:
                pass
        return [x, y, w, h]

    def _find_overlay_hwnd(self):
        hwnd = self.browser_hwnd
        if hwnd and MO.is_window(hwnd):
            return hwnd
        pids = set(self.browser_pids or ())
        if self.browser_proc is not None:
            try:
                pids.add(int(self.browser_proc.pid))
            except Exception:
                pass
        if not pids and self.browser_proc is not None:
            pids |= profile_browser_pids(PROFILE_DIR)
        hwnd = MO.find_gucia_window(pids=pids) if pids else None
        if hwnd and MO.is_window(hwnd):
            self.browser_hwnd = hwnd
            return hwnd
        return None

    def _overlay_page_setup(self, initial=False, clean=None):
        """悬浮模式下的页面整理：按纯净模式隐藏 Gucia 自带界面、收起侧栏（规划模式展开）、
        隐藏无关浮层、启用滚轮缩放、定义玩家标记 API。"""
        if not self._page_alive():
            return False
        if clean is None:
            clean = self.overlay_clean
        js = ("document.documentElement.classList.toggle('gucia-ov-big', %s);window.__guciaOvClean=%s;window.__guciaOvTrail=%s;" % (
            "true" if self.overlay_big else "false", "true" if clean else "false",
            "true" if self.overlay_trail else "false")) + _OVERLAY_SETUP_JS
        try:
            r = cdp_eval(self.dbg_port, js, self.url_prefix, timeout=2.5)
        except Exception:
            return False
        ok = False
        if isinstance(r, str) and "|" in r:
            was, now = r.split("|", 1)
            if initial and was in ("0", "1") and self._overlay_sidebar_was_collapsed is None:
                self._overlay_sidebar_was_collapsed = (was == "1")
            if now in ("0", "1"):
                self._overlay_sidebar_collapsed = (now == "1")
            ok = True
        elif r in ("0", "1"):
            self._overlay_sidebar_collapsed = (r == "1")
            ok = True
        if ok:
            self._apply_tool_patch()
            # 页面刚整理好：把悬浮窗重新显示并置顶（加载完成时窗口可能被 Chromium 重新显示而丢掉 TOPMOST）
            try:
                lay = self._overlay_layout
                hw = self.browser_hwnd
                if lay and hw:
                    MO.show_overlay(hw, (lay["x"], lay["y"], lay["w"], lay["h"]), lay.get("insets"))
                    MO.reassert_topmost(hw)
            except Exception:
                pass
            if self._overlay_force_follow_once:
                self._overlay_force_follow_once = False
                self._overlay_follow = True
                try:
                    cdp_eval(self.dbg_port,
                             "(function(){try{if(window.__guciaOv&&window.__guciaOv.setFollow)window.__guciaOv.setFollow(true);return 1;}catch(e){return 0;}})()",
                             self.url_prefix, timeout=1.2)
                except Exception:
                    pass
        if ok and self._player_last is not None:
            try:
                self._push_player_to_page(self._player_last)
            except Exception:
                pass
        return ok

    def _overlay_page_restore(self):
        if self._page_alive():
            js = ("(function(){try{"
                  "var api=window.__guciaOv; if(api&&api.remove){ try{api.remove();}catch(e){} }"
                  "document.documentElement.classList.remove('gucia-ov-big');"
                  "document.documentElement.classList.remove('gucia-ov-clean');"
                  "window.__guciaOvManualSidebar=false;"
                  "var s=document.getElementById('__gucia_ov_css');if(s)s.remove();"
                  "return 'ok';}catch(e){return 'err';}})()")
            try:
                cdp_eval(self.dbg_port, js, self.url_prefix, timeout=2.0)
            except Exception:
                pass
            if self._overlay_sidebar_was_collapsed is not True:
                try:
                    cdp_eval(self.dbg_port,
                             "(function(){var sb=document.getElementById('sidebar');if(sb)sb.classList.remove('collapsed');return 'ok';})()",
                             self.url_prefix, timeout=2.0)
                except Exception:
                    pass
        self._overlay_sidebar_was_collapsed = None

    # --- 玩家位置 / 朝向同步 ---
    def _push_player_to_page(self, res=None):
        r = res if res is not None else self._player_last
        if not r or not (self.dbg_port and self.url_prefix):
            return False
        js = ("(function(){try{if(!window.__guciaOv||!window.__guciaOv.setPlayer)return false;"
              "var f=window.__guciaOv.setPlayer(%s,%s,%s,%s);return (f==='0')?'0':'1';}catch(e){return false;}})()") % (
            round(float(r.get("lat", 0)), 3), round(float(r.get("lng", 0)), 3),
            round(float(r.get("rot", 0.0)), 2), "true" if r.get("in_map", True) else "false")
        try:
            v = cdp_eval(self.dbg_port, js, self.url_prefix, timeout=1.2)
        except Exception:
            return False
        if v in ("0", "1"):
            self._overlay_follow = (v == "1")
            return True
        return bool(v)

    def _player_proc_cmd(self, stopfile=None):
        """玩家追踪子进程命令：打包后直接运行同一个 exe 的隐藏模式；源码运行时用 python 执行 exe_entry.py。"""
        base = ([sys.executable, "--player-track", str(os.getpid())]
                if getattr(sys, "frozen", False)
                else [sys.executable, os.path.join(HERE, "exe_entry.py"), "--player-track", str(os.getpid())])
        if stopfile:
            base.append(stopfile)
        return base

    def _spawn_player_proc(self):
        flags = 0
        if os.name == "nt":
            flags = 0x08000000 | 0x00004000  # CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS（不抢游戏与界面资源）
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        # 停止标记文件：PyInstaller 单文件 exe 由引导进程再启动应用子进程，只 terminate 引导进程可能留下孤儿；
        # 子进程每隔 0.1 秒检查自己的停止文件（以及父进程是否还在），收到就主动退出。
        stopfile = os.path.join(CACHE_DIR, "player_stop_%d_%d.txt" % (
            os.getpid(), int(time.time() * 1000) % 1000000))
        try:
            os.makedirs(CACHE_DIR, exist_ok=True)
            if os.path.exists(stopfile):
                os.remove(stopfile)
            # 清理前几次留下的停止标记（至少保留 3 秒，确保旧子进程已经读到）
            for fn in os.listdir(CACHE_DIR):
                if fn.startswith("player_stop_") and fn.endswith(".txt"):
                    fp = os.path.join(CACHE_DIR, fn)
                    try:
                        if time.time() - os.path.getmtime(fp) > 3.0:
                            os.remove(fp)
                    except Exception:
                        pass
        except Exception:
            pass
        self._player_stopfile = stopfile
        proc = subprocess.Popen(
            self._player_proc_cmd(stopfile), cwd=P.ROOT,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            creationflags=flags, env=env)
        job = _make_kill_on_close_job(proc)
        if job:
            self._player_job = {"h": int(job), "closed": False}
        return proc

    def _kill_player_proc_tree(self, proc=None, stopfile=None, job=None):
        """结束追踪子进程及其子进程：先写停止标记让应用子进程主动退出，再终止 Job Object / 进程树。
        stopfile / job 必须按「启动该 proc 时捕获的那一份」传入：旧追踪线程的 finally 可能在新子进程
        启动之后才运行，如果去读 self._player_job / self._player_stopfile 会把刚启动的新子进程一起杀掉。
        Job 用带 closed 标记的小字典包一层，避免同一句柄被重复 Terminate/Close（句柄值可能已被系统复用）。"""
        if stopfile is None and job is None and proc is not None and self._player_proc is proc:
            stopfile = self._player_stopfile
            job = self._player_job
        if stopfile is not None and self._player_stopfile == stopfile:
            self._player_stopfile = None
        if job is not None and self._player_job is job:
            self._player_job = None
        if stopfile:
            try:
                with open(stopfile, "w", encoding="utf-8") as f:
                    f.write("stop")
            except Exception:
                pass
        if job:
            with self._player_job_lock:
                need = bool(job.get("h")) and not job.get("closed")
                if need:
                    job["closed"] = True
                h = job.get("h") if need else None
            if h:
                try:
                    k = ctypes.windll.kernel32
                    k.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
                    k.TerminateJobObject.restype = ctypes.c_int
                    k.TerminateJobObject(ctypes.c_void_p(h), 1)
                except Exception:
                    pass
                try:
                    k = ctypes.windll.kernel32
                    k.CloseHandle.argtypes = [ctypes.c_void_p]
                    k.CloseHandle.restype = ctypes.c_int
                    k.CloseHandle(ctypes.c_void_p(h))
                except Exception:
                    pass
        if proc is not None:
            if os.name == "nt" and proc.poll() is None:
                # PyInstaller 单文件引导进程 + 应用子进程：taskkill /T 能按进程树一起结束
                try:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=3, creationflags=0x08000000)
                except Exception:
                    pass
            if proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=0.45)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        # 停止标记保留给子进程轮询读取（0.08 秒内生效），下次启动时再清理旧文件

    def _player_proc_loop(self, ev, run_id):
        """读取追踪子进程的 JSON 行（状态 / 位置 / 日志）；子进程异常退出时自动重启。"""
        while not ev.is_set():
            if run_id != self._run_id or not self.overlay_mode:
                break
            try:
                proc = self._spawn_player_proc()
            except Exception as e:
                self.log("玩家位置追踪子进程启动失败：%r" % (e,))
                ev.wait(2.0)
                continue
            self._player_proc = proc
            my_stopfile = self._player_stopfile
            my_job = self._player_job
            try:
                while not ev.is_set():
                    line = proc.stdout.readline()
                    if not line:
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except Exception:
                        continue
                    t = msg.get("t")
                    if t == "log":
                        self.log(str(msg.get("m") or "")[:900])
                    elif t == "st":
                        d = msg.get("d") or {}
                        self._player_state = {
                            "state": str(d.get("state") or "idle"),
                            "ok": bool(d.get("ok")),
                            "watching": bool(d.get("watching")),
                            "scanning": bool(d.get("scanning")),
                            "has_hint": bool(d.get("has_hint")),
                        }
                    elif t == "pos":
                        d = msg.get("d") or {}
                        if d.get("ok"):
                            self._player_last = d
                            self._player_last_ts = time.time()
                            self._player_state = {"state": "ok", "ok": True, "watching": False,
                                                  "scanning": False, "has_hint": True}
                    if ev.is_set():
                        break
            except Exception as e:
                if not ev.is_set():
                    self.log("玩家位置追踪子进程读取异常：%r" % (e,))
            finally:
                if self._player_proc is proc:
                    self._player_proc = None
                self._kill_player_proc_tree(proc, stopfile=my_stopfile, job=my_job)
            if ev.is_set() or run_id != self._run_id or not self.overlay_mode:
                break
            ev.wait(1.0)

    def _player_vision_loop(self, ev, run_id):
        """主进程内纯视觉定位线程：小地图区域屏幕快截（~10ms）+ SIFT/局部跟踪 + 平滑滤波。
        视觉不可用时回退到内存追踪子进程（_player_proc_loop）。"""
        try:
            import numpy as np
            import vision_track as VT
            cv2, _np = VT._cv()
            # 小模板匹配（ttl 4 块 + 箭头）用 OpenCV 默认 12 线程会大量自旋空耗（实测单帧 CPU 14ms→1 线程仅 1.2ms、wall 不变）；
            # 这里把局部跟踪限为 1 线程，仅 SIFT 重定位时临时恢复多线程以保持首定位速度。
            vis_threads = max(1, int(cv2.getNumThreads() or 1))
            cv2.setNumThreads(1)
            gray, idx = VT.get_shared_index(os.path.join(CACHE_DIR, "vision_sift.npz"))
            vis = VT.HybridVisionTracker(gray, index=idx)
        except Exception as e:
            self.log("视觉定位不可用（%s），回退内存坐标定位" % str(e)[:80])
            try:
                self._player_proc_loop(ev, run_id)
            except Exception:
                pass
            return
        self.log("已启用纯视觉定位：只截图跟踪位置与朝向（不读游戏内存坐标）")
        # 降低追踪线程调度优先级：游戏前台时优先让游戏渲染线程拿到 CPU
        try:
            import ctypes as _ct
            _ct.windll.kernel32.SetThreadPriority(_ct.windll.kernel32.GetCurrentThread(), -1)
        except Exception:
            pass

        def _relocalize(frame, **kw):
            if cv2 is not None and vis_threads > 1:
                try:
                    cv2.setNumThreads(vis_threads)
                except Exception:
                    pass
            try:
                return vis.relocalize(frame, **kw)
            finally:
                if cv2 is not None and vis_threads > 1:
                    try:
                        cv2.setNumThreads(1)
                    except Exception:
                        pass
        cfg = VT.DEFAULT_MINIMAP_CFG
        hwnd = None
        canvas = None
        region = None
        next_reloc = 0.0
        last_heading = None
        last_pos = None
        raw_hist = []   # 最近原始视觉位置 (t, lng, lat)，仅在方向完全丢失时用于判断是否稳定直线移动（安全重建箭头模板）
        last_good_ts = 0.0
        vis_lost_logged = 0.0
        filt = None   # [lng, lat, rot]
        last_move_ts = 0.0   # 最近一次检测到可见移动/转向的时间（静止时降频截图，降低 BitBlt/更新占用）
        while not ev.is_set():
            if run_id != self._run_id or not self.overlay_mode:
                break
            if not PT._foreground_active():
                ev.wait(0.25)
                continue
            try:
                now = time.time()
                if not (hwnd and VT.is_window(hwnd)):
                    hwnd = VT.find_game_window()
                    canvas = None
                    region = None
                    if not hwnd:
                        ev.wait(0.15)
                        continue
                wr = VT.window_rect(hwnd)
                if not wr:
                    hwnd = None
                    ev.wait(0.12)
                    continue
                wl, wtop, ww, wh = wr
                if canvas is None or canvas.shape[:2] != (wh, ww):
                    canvas = np.zeros((wh, ww, 3), dtype=np.uint8)
                    k = ww / float(cfg["base_size"][0])
                    cx = float(cfg["center"][0]) * k
                    cy = float(cfg["center"][1]) * k
                    H = int(round(max(96.0, 108.0 * k)))
                    x0 = max(0, int(round(cx)) - H)
                    y0 = max(0, int(round(cy)) - H)
                    x1 = min(ww, int(round(cx)) + H + 1)
                    y1 = min(wh, int(round(cy)) + H + 1)
                    region = (x0, y0, x1 - x0, y1 - y0)
                frame = None
                if region is not None:
                    try:
                        crop = VT.capture_window_region_fast(hwnd, region[0], region[1], region[2], region[3])
                    except Exception:
                        crop = None
                    if crop is not None and crop.shape[:2] == (region[3], region[2]):
                        canvas[region[1]:region[1] + region[3], region[0]:region[0] + region[2]] = crop
                        frame = canvas
                if frame is None:
                    try:
                        frame = VT.capture_client_bgr(hwnd)
                    except Exception:
                        frame = None
                    if frame is not None and frame.shape[:2] != (wh, ww):
                        canvas = None
                        region = None
                        ev.wait(0.05)
                        continue
                if frame is None:
                    ev.wait(0.12)
                    continue
                r = None
                if (not vis.anchor_ok) or now >= next_reloc:
                    rr = None
                    try:
                        rr = _relocalize(frame, use_prior=bool(vis.anchor_ok))
                    except Exception:
                        rr = None
                    if rr and rr.get("ok"):
                        next_reloc = time.time() + random.uniform(20.0, 40.0)
                        last_pos = None
                        raw_hist = []
                        if last_good_ts > 0.0 and (time.time() - last_good_ts) > 2.0:
                            # 长时间失锁后恢复（例如从战斗 / 室内场景回到大世界）：丢弃运行时运动校准过的箭头模板，
                            # 回到内置标准模板并重置平滑状态，避免把失锁前的旧朝向或错误模板带回来
                            try:
                                vis.reset_heading_template()
                            except Exception:
                                pass
                            filt = None
                            last_heading = None
                            self.log("视觉定位恢复：已重置朝向模板并重新锁定位置与朝向")
                    else:
                        if not vis.anchor_ok:
                            if time.time() - vis_lost_logged > 8.0:
                                vis_lost_logged = time.time()
                                self.log("等待小地图可见以完成视觉定位…")
                            ev.wait(0.12)
                            continue
                        next_reloc = time.time() + 0.35
                        ev.wait(0.05)
                        continue
                try:
                    r = vis.update(frame)
                except Exception:
                    r = None
                if r and r.get("ok"):
                    lg, lt = float(r["lng"]), float(r["lat"])
                    hd = r.get("heading")
                    raw_hist.append((now, lg, lt))
                    if len(raw_hist) > 12:
                        raw_hist = raw_hist[-12:]
                    if hd is None and len(raw_hist) >= 3:
                        # 仅在持续约 0.2~0.4s 的稳定直线移动时，才把移动方向当作临时朝向并尝试安全重建模板
                        # （战斗横移/击退/闪避时移动方向 ≠ 面向，不能用它改朝向）
                        t_ref, rx0, ry0 = raw_hist[0]
                        for ht, hx, hy in raw_hist:
                            if now - ht <= 0.4:
                                t_ref, rx0, ry0 = ht, hx, hy
                                break
                        ndx, ndy = lg - rx0, lt - ry0
                        net = math.hypot(ndx, ndy)
                        path = 0.0
                        px0, py0 = rx0, ry0
                        for ht, hx, hy in raw_hist:
                            if ht >= t_ref:
                                path += math.hypot(hx - px0, hy - py0)
                                px0, py0 = hx, hy
                        if net >= 3.0 and path >= net and (net / max(path, 1e-6)) >= 0.72:
                            mh = (math.degrees(math.atan2(ndx, -ndy)) % 360.0)
                            if vis.calibrate_heading_from_motion_safe(frame, mh):
                                try:
                                    r2 = vis.update(frame)
                                except Exception:
                                    r2 = None
                                if r2 and r2.get("ok") and r2.get("heading") is not None:
                                    r, hd = r2, r2.get("heading")
                                    lg, lt = float(r["lng"]), float(r["lat"])
                    if hd is None:
                        hd = last_heading
                    # 连续自适应平滑（替代分档 alpha，避免速度变化时在档位边界出现一顿一顿的加速度突变）：
                    # 静止/小抖动强抑制，明显移动/转身时平滑加快跟随
                    if filt is None:
                        filt = [lg, lt, (float(hd) % 360.0) if hd is not None else 0.0]
                        last_move_ts = time.time()
                    else:
                        old_fx, old_fy, old_fh = filt[0], filt[1], filt[2]
                        d = math.hypot(lg - filt[0], lt - filt[1])
                        a = 0.10 + 0.87 * (1.0 - math.exp(-((d / 0.90) ** 1.6)))
                        filt[0] += (lg - filt[0]) * a
                        filt[1] += (lt - filt[1]) * a
                        if hd is not None:
                            dh = ((float(hd) - filt[2] + 180.0) % 360.0) - 180.0
                            adh = abs(dh)
                            ah = 0.12 + 0.85 * (1.0 - math.exp(-((adh / 1.5) ** 1.5)))
                            filt[2] = (filt[2] + dh * ah) % 360.0
                        fmv = math.hypot(filt[0] - old_fx, filt[1] - old_fy)
                        fhd = abs(((filt[2] - old_fh + 180.0) % 360.0) - 180.0)
                        if fmv >= 0.02 or fhd >= 0.08:
                            last_move_ts = time.time()
                    last_heading = filt[2]
                    d = {"ok": True, "X": 0.0, "Y": 0.0, "lng": filt[0], "lat": filt[1], "rot": float(filt[2]),
                         "in_map": bool(PT.in_map(filt[0], filt[1], 120)), "yaw": True, "moved": True,
                         "src": "vision"}
                    self._player_last = d
                    self._player_last_ts = time.time()
                    self._player_state = {"state": "ok", "ok": True, "watching": False,
                                          "scanning": False, "has_hint": True}
                    last_pos = (lg, lt)
                    last_good_ts = time.time()
                    if float(r.get("score") or 0.0) < 0.92 or int(r.get("patches") or 0) < 2:
                        next_reloc = 0.0
                    # 移动/转身时 ~35-40Hz 快跟；静止 0.8s 后降到 ~22Hz 空闲截图（仍保证起步/转向一拍内发现），降低后台占用
                    if time.time() - last_move_ts < 0.8:
                        ev.wait(0.006)
                    else:
                        ev.wait(0.026)
                    continue
                next_reloc = 0.0
                if time.time() - vis_lost_logged > 8.0:
                    vis_lost_logged = time.time()
                    self.log("视觉定位暂时失锁（小地图被遮挡或不在画面），等待画面恢复…")
                ev.wait(0.05)
            except Exception as e:
                self.log("视觉定位异常：%r" % (e,))
                ev.wait(0.3)

    def _player_inline_loop(self, tracker, ev, run_id):
        """源码 / 测试模式下在主进程线程内运行追踪器（只更新最新位置，由推送线程节流写入页面）。"""
        while not ev.is_set():
            try:
                if run_id != self._run_id or not self.overlay_mode:
                    break
                res = tracker.update()
                self._player_state = tracker.status()
                if res is not None:
                    self._player_last = res
                    self._player_last_ts = time.time()
                ev.wait(0.08)
            except Exception:
                ev.wait(0.4)

    def _player_push_loop(self, ev, run_id):
        """把最新玩家位置 / 朝向推到地图页面：只推最新值，最快约 28Hz，位置变化 0.03px / 朝向 0.08 度以上才推。
        与页面交互解耦：页面刷新 / 短暂不可用时静默等待，连续失败才补注入。"""
        last_push = 0.0
        last_sent = None
        fail = 0
        logged_ok = False
        logged_off = False
        last_alive = 0.0
        last_follow_poll = 0.0
        last_top_check = 0.0
        was_skipped = False
        while not ev.is_set():
            try:
                if run_id != self._run_id or not self.overlay_mode:
                    break
                # 置顶看门狗：不依赖 Tk 主线程。Chromium 窗口在页面加载完成/首次显示后可能自行清掉 TOPMOST，
                # 这里每秒确认一次（不可见/最小化时不动，避免把用户主动隐藏的窗口又弹出来）
                nt = time.time()
                if nt - last_top_check >= 1.0:
                    last_top_check = nt
                    try:
                        thw = self.browser_hwnd
                        if thw and MO.is_window(thw) and MO.is_visible(thw) and not MO.is_iconic(thw):
                            if not MO.is_topmost_front(thw):
                                MO.reassert_topmost(thw)
                    except Exception:
                        pass
                info = self.overlay_info()
                if not info.get("active") or info.get("hidden") or getattr(self, "_overlay_refreshing", False):
                    was_skipped = True
                    ev.wait(0.15)
                    continue
                now = time.time()
                if now - last_alive >= 1.5:
                    last_alive = now
                    if not self._page_alive():
                        ev.wait(0.3)
                        continue
                if now - last_follow_poll >= 0.35:
                    # 与页面同步「跟随」开关：用户拖动 / 缩放 / 打开点位详情后页面会自动暂停跟随，
                    # 这里及时读回来更新控制条「跟随中 / 定位」文字（单次 CDP 调用约 1ms）
                    last_follow_poll = now
                    try:
                        fv = cdp_eval(self.dbg_port,
                                      "(function(){try{return (window.__guciaOv&&window.__guciaOv.isFollow&&window.__guciaOv.isFollow())?'1':'0';}catch(e){return 'x';}})()",
                                      self.url_prefix, timeout=0.8)
                        if fv in ("0", "1"):
                            self._overlay_follow = (fv == "1")
                    except Exception:
                        pass
                res = self._player_last
                if res is None:
                    ev.wait(0.06)
                    continue
                if was_skipped:
                    # 从隐藏 / 刷新恢复后立即补推一次并恢复跟随
                    was_skipped = False
                    last_sent = None
                    last_push = 0.0
                in_map = bool(res.get("in_map", True))
                cur = (round(float(res.get("lng", 0.0)), 3), round(float(res.get("lat", 0.0)), 3),
                       round(float(res.get("rot", 0.0)), 2))
                if in_map:
                    changed = (last_sent is None or last_sent == ("off",)
                               or abs(cur[0] - last_sent[0]) > 0.03 or abs(cur[1] - last_sent[1]) > 0.03
                               or abs(((cur[2] - last_sent[2] + 180.0) % 360.0) - 180.0) > 0.08)
                    due = now - last_push >= 2.5
                else:
                    changed = last_sent != ("off",)
                    due = False
                if changed or due:
                    if now - last_push >= 0.035:
                        if not in_map and not logged_off:
                            logged_off = True
                            self.log("玩家位置同步：当前位置不在主城地图范围内（室内/下水道等）")
                        elif in_map:
                            logged_off = False
                        ok = self._push_player_to_page(res)
                        last_push = now
                        if ok:
                            fail = 0
                            last_sent = cur if in_map else ("off",)
                            if in_map and not logged_ok:
                                logged_ok = True
                                self.log("玩家位置同步已启用：已在地图上显示当前位置与朝向")
                        else:
                            fail += 1
                            if fail in (3, 12, 30):
                                try:
                                    self._overlay_page_setup(initial=False)
                                except Exception:
                                    pass
                ev.wait(0.025)
            except Exception:
                ev.wait(0.3)

    def _start_player_tracking(self):
        if not self.overlay_mode:
            return
        if self._player_thread is not None and self._player_thread.is_alive():
            return
        ev = threading.Event()
        self._player_stop = ev
        run_id = self._run_id
        self._player_last = None
        self._player_last_ts = 0.0
        self._player_sent = None
        self._player_state = {"ok": False, "state": "starting", "scanning": False}
        self._player_track_started = time.time()
        # 固定方案：纯视觉定位直接在主进程内线程运行（共享预热好的 SIFT 索引 + 屏幕区域快截），
        # 不再每次打开悬浮地图都启动 60MB 单文件子进程（解包就要 4~5 秒）；只有视觉不可用时才回退内存追踪子进程。
        use_proc = os.environ.get("GUCIA_PLAYER_PROC") == "1"
        if use_proc:
            self._player_tracker = None
            self._player_proc = None
            src = threading.Thread(target=self._player_proc_loop, args=(ev, run_id), daemon=True)
        else:
            self._player_tracker = None
            self._player_proc = None
            src = threading.Thread(target=self._player_vision_loop, args=(ev, run_id), daemon=True)
        self._player_source_thread = src
        src.start()
        self._player_thread = threading.Thread(target=self._player_push_loop, args=(ev, run_id), daemon=True)
        self._player_thread.start()

    def _stop_player_tracking(self):
        try:
            self._player_stop.set()
        except Exception:
            pass
        proc = self._player_proc
        my_stopfile = self._player_stopfile
        my_job = self._player_job
        self._player_proc = None
        self._kill_player_proc_tree(proc, stopfile=my_stopfile, job=my_job)
        self._player_thread = None
        self._player_source_thread = None
        self._player_tracker = None
        self._player_last = None
        self._player_last_ts = 0.0
        self._player_sent = None
        self._player_state = {"ok": False, "state": "idle", "scanning": False}

    def _restart_player_tracking(self):
        """重新开始玩家位置定位（重置追踪器 / 重启子进程，保留已保存的 hint 由追踪器自行验证）。"""
        self._stop_player_tracking()
        if self.overlay_mode:
            self._start_player_tracking()

    def _page_has_player(self):
        try:
            return bool(cdp_eval(self.dbg_port,
                                 "(function(){try{return !!(window.__guciaOv&&window.__guciaOv.hasPlayer&&window.__guciaOv.hasPlayer());}catch(e){return false;}})()",
                                 self.url_prefix, timeout=1.5))
        except Exception:
            return False

    def refresh_overlay_page(self):
        """刷新悬浮地图页面：重新加载地图，并完整恢复跟随 / 分类栏 / 纯净模式 / 规划模式 / 玩家标记状态。"""
        if not (self.overlay_mode and self._page_alive()):
            return False
        self._overlay_refreshing = True
        try:
            was_follow = bool(getattr(self, "_overlay_follow", True))
            was_sidebar_collapsed = bool(getattr(self, "_overlay_sidebar_collapsed", True))
            # 以页面当前真实状态为准（避免刚拖动暂停/展开分类栏后 0.3s 内点刷新读到旧缓存）
            try:
                sjs = cdp_eval(self.dbg_port,
                               "(function(){try{var a=window.__guciaOv;var sb=document.getElementById('sidebar');"
                               "return JSON.stringify({f:(a&&a.isFollow)?!!a.isFollow():null,c:sb?!!sb.classList.contains('collapsed'):null});}catch(e){return '';}})()",
                               self.url_prefix, timeout=1.0)
                if isinstance(sjs, str) and sjs:
                    o = json.loads(sjs)
                    if isinstance(o.get("f"), bool):
                        was_follow = o["f"]
                    if isinstance(o.get("c"), bool):
                        was_sidebar_collapsed = o["c"]
            except Exception:
                pass
            was_clean = bool(self.overlay_clean)
            was_big = bool(self.overlay_big)
            try:
                cdp_eval(self.dbg_port,
                         "(function(){window.__guciaRefreshTok=1;setTimeout(function(){try{location.reload();}catch(e){}},10);return 'ok';})()",
                         self.url_prefix, timeout=1.5)
            except Exception:
                pass
            time.sleep(0.06)
            t0 = time.time()
            ok_ready = False
            while time.time() - t0 < 25 and not self._stop.is_set():
                if not self._page_alive():
                    time.sleep(0.08)
                    continue
                try:
                    tok = cdp_eval(self.dbg_port, "(typeof window.__guciaRefreshTok === 'undefined')",
                                   self.url_prefix, timeout=1.2, strict=True)
                except Exception:
                    tok = False
                if tok is not True:
                    time.sleep(0.08)
                    continue
                try:
                    js = cdp_eval(self.dbg_port, PAGE_READY_JS, self.url_prefix, timeout=2.0, strict=True)
                    info = json.loads(js) if isinstance(js, str) else {}
                except Exception:
                    info = {}
                if info.get("ready") and info.get("app"):
                    try:
                        r = cdp_eval(self.dbg_port, PREPARE_JS, self.url_prefix, timeout=2.5, strict=True)
                    except Exception:
                        r = None
                    if r == "ok" or (isinstance(r, str) and r.startswith("err")):
                        ok_ready = True
                        break
                    if isinstance(r, str) and r.startswith("reload"):
                        time.sleep(0.25)
                        continue
                time.sleep(0.1)
            if not ok_ready:
                return False
            try:
                cdp_eval(self.dbg_port,
                         "window.__guciaOvClean=%s;document.documentElement.classList.toggle('gucia-ov-big', %s);" % (
                             "true" if was_clean else "false", "true" if was_big else "false"),
                         self.url_prefix, timeout=1.5)
            except Exception:
                pass
            self._overlay_page_setup(initial=False, clean=was_clean)
            # 恢复分类栏展开/收起状态（纯净化/规划模式下由布局规则决定）
            if (not was_clean) and (not was_big):
                try:
                    cdp_eval(self.dbg_port,
                             "(function(){try{var a=window.__guciaOv;if(a&&a.setSidebar)a.setSidebar(%s);return 1;}catch(e){return 0;}})()" % (
                                 "true" if was_sidebar_collapsed else "false"),
                             self.url_prefix, timeout=1.0)
                except Exception:
                    pass
            try:
                cdp_eval(self.dbg_port,
                         "(function(){try{if(window.__guciaOv&&window.__guciaOv.setFollow)window.__guciaOv.setFollow(%s);return 1;}catch(e){return 0;}})()" % (
                             "true" if was_follow else "false"),
                         self.url_prefix, timeout=1.5)
            except Exception:
                pass
            self._overlay_follow = was_follow
            self._overlay_sidebar_collapsed = was_sidebar_collapsed
            if self._player_last is not None:
                self._push_player_to_page(self._player_last)
            try:
                cdp_eval(self.dbg_port,
                         "(function(){try{if(window.__guciaOv&&window.__guciaOv.reflow)return window.__guciaOv.reflow(true);return 'ok';}catch(e){return 'e';}})()",
                         self.url_prefix, timeout=1.0)
            except Exception:
                pass
            return True
        finally:
            self._overlay_refreshing = False

    def recalibrate_player(self):
        """校准玩家位置/朝向：重启追踪（保留 v9 提示，重新走模块树直达读取当前坐标与朝向）；用于位置/朝向疑似不准或切场景后手动校准。"""
        if not self.overlay_mode:
            return False
        self._restart_player_tracking()
        self._overlay_force_follow_once = True
        return True

    def locate_player(self):
        """把地图视角移到玩家位置；没有可用位置时触发重新定位并返回 False。"""
        if self._player_last and self._player_last.get("in_map", True):
            self._push_player_to_page(self._player_last)
            ok = self._page_has_player()
            if not ok:
                # 页面刷新过 / 标记尚未注入：补一次注入并重推
                try:
                    if self._overlay_page_setup(initial=False):
                        self._push_player_to_page(self._player_last)
                        ok = self._page_has_player()
                except Exception:
                    ok = False
            if ok:
                try:
                    cdp_eval(self.dbg_port,
                             "(function(){try{if(window.__guciaOv&&window.__guciaOv.panToPlayer)window.__guciaOv.panToPlayer();return true;}catch(e){return false;}})()",
                             self.url_prefix, timeout=1.5)
                except Exception:
                    pass
                self._overlay_follow = True
                return True
        # 还没有读到位置：如果后台定位已经在跑（刚开始 / 正在遍历 / 已有候选等角色移动确认），
        # 重复点「定位」不能把已经跑了一二十秒的扫描清零重来，否则首次定位反而更慢。
        st = self._player_state or {}
        src = self._player_source_thread
        if (str(st.get("state") or "") in ("starting", "scanning", "watching") and src is not None and src.is_alive()
                and time.time() - getattr(self, "_player_track_started", 0.0) < 90.0):
            self._player_locating = True
            return False
        self._player_locating = False
        self._restart_player_tracking()
        return False

    def toggle_overlay_sidebar(self):
        """展开 / 收起分类栏。纯净模式下点它会退出纯净模式并展开分类栏；
        分类栏展开状态下再点一次（收起）会一并回到纯净模式（隐藏 Gucia 界面，恢复「全都隐藏」的干净小窗）。"""
        js = ("(function(){try{var api=window.__guciaOv;if(!api||!api.setSidebar)return 'x';"
              "var s=document.getElementById('sidebar');var c=!!(s&&s.classList.contains('collapsed'));"
              "var isClean=document.documentElement.classList.contains('gucia-ov-clean')||!!window.__guciaOvClean;"
              "if(isClean){if(api.setClean)api.setClean(false);api.setSidebar(false);return '0e';}"
              "if(!c){api.setSidebar(true);if(api.setClean)api.setClean(true);return '1c';}"
              "return api.setSidebar(false);}catch(e){return 'x';}})()")
        try:
            r = cdp_eval(self.dbg_port, js, self.url_prefix, timeout=2.0)
        except Exception:
            r = None
        if r not in ("0", "1", "0e", "1c"):
            # 页面可能刚初始化完成并自动刷新过一次：补一次注入后再试
            try:
                if self._overlay_page_setup(initial=False):
                    r = cdp_eval(self.dbg_port, js, self.url_prefix, timeout=2.0)
            except Exception:
                r = None
        if r in ("0", "1", "0e", "1c"):
            if r == "0e":
                self.overlay_clean = False
            elif r == "1c":
                self.overlay_clean = True
            self._overlay_sidebar_collapsed = (r in ("1", "1c"))
            # 侧栏展开/收起有 0.34s 宽度动画：等布局稳定后让地图重新计算尺寸，并在跟随时重新居中
            try:
                cdp_eval(self.dbg_port,
                         "(function(){try{if(window.__guciaOv&&window.__guciaOv.reflow)return window.__guciaOv.reflow(true);return 'x';}catch(e){return 'e';}})()",
                         self.url_prefix, timeout=1.2)
            except Exception:
                pass
            return self._overlay_sidebar_collapsed
        return None

    def toggle_overlay_clean(self):
        """切换纯净模式：隐藏 / 显示 Gucia 地图自带界面。返回切换后是否纯净模式（None 表示失败）。"""
        want = not self.overlay_clean
        w = "true" if want else "false"
        js = ("(function(){try{var api=window.__guciaOv;if(api&&api.setClean)return api.setClean(%s);"
              "window.__guciaOvClean=%s;document.documentElement.classList.toggle('gucia-ov-clean',%s);"
              "return %s?'1':'0';}catch(e){return 'x';}})()") % (w, w, w, w)
        try:
            r = cdp_eval(self.dbg_port, js, self.url_prefix, timeout=2.0)
        except Exception:
            r = None
        if r not in ("0", "1"):
            try:
                if self._overlay_page_setup(initial=False, clean=want):
                    self.overlay_clean = want
                    return want
            except Exception:
                pass
            return None
        self.overlay_clean = (r == "1")
        return self.overlay_clean

    def toggle_overlay_trail(self):
        """切换行走轨迹（默认关闭）：开启后在地图上把角色走过的路线画成细蓝线。返回切换后是否开启。"""
        want = not bool(self.overlay_trail)
        self.overlay_trail = want
        w = "true" if want else "false"
        js = ("(function(){try{var api=window.__guciaOv;if(api&&api.setTrail)return api.setTrail(%s);"
              "return 'x';}catch(e){return 'x';}})()") % w
        try:
            r = cdp_eval(self.dbg_port, js, self.url_prefix, timeout=2.0)
        except Exception:
            r = None
        if r in ("0", "1"):
            self.overlay_trail = (r == "1")
        self._sync_overlay_cfg()
        return self.overlay_trail

    def set_overlay_big(self, on):
        """规划模式：放大到接近工作区大小并展开侧栏，给小地图路线规划 / 点位详情 / 攻略留空间。"""
        on = bool(on)
        if on == self.overlay_big:
            return True
        lay = self._overlay_layout
        hwnd = self.browser_hwnd
        if not self.overlay_mode or not lay or not (hwnd and MO.is_window(hwnd)):
            self.overlay_big = on
            return False
        wa = MO.work_area()
        dpr = float(lay.get("dpr") or 1.0)
        if on:
            self._overlay_small_rect = [lay["x"], lay["y"], lay["w"], lay["h"]]
            waw, wah = wa[2] - wa[0], wa[3] - wa[1]
            mx = max(int(12 * dpr), int(waw * 0.03))
            top = max(int(12 * dpr), int(wah * 0.035))
            bar_reserve = int(58 * dpr)
            w = max(420, waw - 2 * mx)
            h = max(300, wah - top - bar_reserve - int(10 * dpr))
            x = wa[0] + mx
            y = wa[1] + top
            rect = [x, y, w, h]
            if not MO.resize_overlay(hwnd, rect, lay["insets"]):
                self._overlay_small_rect = None
                return False
            lay.update({"x": x, "y": y, "w": w, "h": h})
            self.overlay_big = True
            self._overlay_clean_small = self.overlay_clean
            self.overlay_clean = False
            try:
                cdp_eval(self.dbg_port,
                         "document.documentElement.classList.add('gucia-ov-big');window.__guciaOvManualSidebar=false;",
                         self.url_prefix, timeout=1.5)
            except Exception:
                pass
            self._overlay_page_setup(initial=False, clean=False)
            # 容器变大 / 侧栏动画结束后：刷新地图尺寸，并保持以玩家为中心（跟随时）
            try:
                cdp_eval(self.dbg_port,
                         "(function(){try{if(window.__guciaOv&&window.__guciaOv.reflow)return window.__guciaOv.reflow(true);"
                         "if(typeof map!=='undefined'&&map.invalidateSize){map.invalidateSize({animate:false});}return 'ok';}catch(e){return 'e';}})()",
                         self.url_prefix, timeout=1.5)
            except Exception:
                pass
            self.log("悬浮地图：已放大（规划模式），侧栏已展开")
        else:
            rr = self._overlay_small_rect or self._overlay_target_rect(dpr)
            rect = [int(v) for v in rr]
            if not MO.resize_overlay(hwnd, rect, lay["insets"]):
                return False
            lay.update({"x": rect[0], "y": rect[1], "w": rect[2], "h": rect[3]})
            self.overlay_big = False
            self._overlay_small_rect = None
            self.overlay_clean = bool(self._overlay_clean_small)
            try:
                cdp_eval(self.dbg_port,
                         "document.documentElement.classList.remove('gucia-ov-big');window.__guciaOvManualSidebar=false;",
                         self.url_prefix, timeout=1.5)
            except Exception:
                pass
            self._overlay_page_setup(initial=False, clean=self.overlay_clean)
            # 容器变小后重新计算地图尺寸并在跟随时把玩家放回中心（页面 ResizeObserver 不保证每次都触发）
            try:
                cdp_eval(self.dbg_port,
                         "(function(){try{if(window.__guciaOv&&window.__guciaOv.reflow)return window.__guciaOv.reflow(true);"
                         "if(typeof map!=='undefined'&&map.invalidateSize){map.invalidateSize({animate:false});}return 'ok';}catch(e){return 'e';}})()",
                         self.url_prefix, timeout=1.5)
            except Exception:
                pass
            self.log("悬浮地图：已还原为小窗")
        self._sync_overlay_cfg()
        return True

    def toggle_overlay_big(self):
        return self.set_overlay_big(not self.overlay_big)

    def _overlay_dpr_fast(self):
        """窗口还没出现 / CDP 还连不上时估算浏览器缩放：上次测量 → 布局缓存 → 系统 DPI（不依赖窗口句柄）。"""
        try:
            c = self._overlay_metrics_cache
            if c:
                return float(c[1])
        except Exception:
            pass
        try:
            lay = self._overlay_layout
            if lay and lay.get("dpr"):
                return float(lay["dpr"])
        except Exception:
            pass
        try:
            d = ctypes.windll.user32.GetDpiForSystem()
            if d:
                return max(1.0, float(d) / 96.0)
        except Exception:
            pass
        try:
            hdc = ctypes.windll.user32.GetDC(0)
            d = ctypes.windll.gdi32.GetDeviceCaps(hdc, 88)
            ctypes.windll.user32.ReleaseDC(0, hdc)
            if d:
                return max(1.0, float(d) / 96.0)
        except Exception:
            pass
        return 1.0

    def _overlay_launch_geometry(self):
        """悬浮模式冷启动 Edge 时直接按悬浮目标区域开窗，避免先闪出一个 1440×940 的大窗再跳成小窗。
        Chromium 在 Windows 上按 DIP（逻辑像素）解释 --window-position / --window-size，这里换算成 DIP 返回；
        非悬浮模式返回 None（按默认 1440×940 开窗）。"""
        if not self.overlay_mode:
            return None
        try:
            dpr = self._overlay_dpr_fast()
            rect = self._overlay_target_rect(dpr)
            return (int(round(rect[0] / dpr)), int(round(rect[1] / dpr)),
                    int(round(rect[2] / dpr)), int(round(rect[3] / dpr)))
        except Exception:
            return None

    def _early_apply_overlay(self, hwnd):
        with self._overlay_apply_lock:
            return self._early_apply_overlay_locked(hwnd)

    def _early_apply_overlay_locked(self, hwnd):
        """悬浮模式冷启动：新窗口刚出现（调试端口 / 页面还没就绪）就先套上悬浮样式。
        用系统 DPI 与默认标题栏尺寸估计 dpr / insets，页面就绪后 _overlay_finish_pending 会用 CDP 实测值校正。
        用户看到的是「小窗直接出现在右上角」，而不是先弹大窗再跳成小窗。"""
        if self._overlay_saved is not None or not self.overlay_mode:
            return False
        try:
            if not hwnd or not MO.is_window(hwnd):
                return False
            dpr = self._overlay_dpr_fast()
            rect = self._overlay_target_rect(dpr)
            insets = (int(round(7 * dpr)), int(round(30 * dpr)), int(round(7 * dpr)), int(round(7 * dpr)))
            saved = MO.enter_overlay(hwnd, rect, insets, alpha=self.overlay_alpha,
                                     click_through=self.overlay_click_through)
            if not saved:
                return False
            # 关掉悬浮时恢复成普通地图窗口的样子（1440×940 居中），而不是冷启动时那个悬浮尺寸的窗口
            try:
                wa = MO.work_area()
                ww = min(1440, max(600, wa[2] - wa[0] - 40))
                wh = min(940, max(400, wa[3] - wa[1] - 60))
                x0 = wa[0] + (wa[2] - wa[0] - ww) // 2
                y0 = wa[1] + (wa[3] - wa[1] - wh) // 2
                saved["rect"] = (x0, y0, x0 + ww, y0 + wh)
            except Exception:
                pass
            self.browser_hwnd = hwnd
            self._overlay_saved = saved
            self._overlay_layout = {"x": rect[0], "y": rect[1], "w": rect[2], "h": rect[3],
                                    "insets": [int(v) for v in insets], "dpr": dpr}
            self.overlay_big = False
            self._overlay_small_rect = None
            self._overlay_sidebar_was_collapsed = None
            self.overlay_clean = _OVERLAY_CLEAN_DEFAULT
            self._overlay_clean_small = _OVERLAY_CLEAN_DEFAULT
            self._overlay_follow = True
            self._overlay_force_follow_once = True
            self._overlay_refreshing = False
            self._overlay_pending_init = True
            self._overlay_metrics_refined = False
            return True
        except Exception:
            return False

    def _overlay_finish_pending(self, hwnd):
        with self._overlay_apply_lock:
            return self._overlay_finish_pending_locked(hwnd)

    def _overlay_finish_pending_locked(self, hwnd):
        """完成「窗口出现时提前套用」之后的初始化：用 CDP 实测的 dpr / insets 校正裁剪区，再整理页面 / 启动追踪。"""
        lay = self._overlay_layout or {}
        if not getattr(self, "_overlay_metrics_refined", False):
            try:
                dpr2, insets2 = self._overlay_dpi_metrics(hwnd)
                ins2 = [int(v) for v in insets2]
                if lay and abs(float(dpr2) - float(lay.get("dpr") or dpr2)) > 0.01:
                    # 冷启动时按系统 DPI 估的缩放不准（例如进程尚未 DPI 感知）：按 CDP 实测 dpr 重算目标区域
                    rect2 = self._overlay_target_rect(dpr2)
                    lay.update({"x": rect2[0], "y": rect2[1], "w": rect2[2], "h": rect2[3],
                                "dpr": float(dpr2), "insets": ins2})
                    MO.resize_overlay(hwnd, rect2, ins2)
                elif lay and ins2 != [int(v) for v in (lay.get("insets") or [])]:
                    lay["insets"] = ins2
                    MO.resize_overlay(hwnd, [lay["x"], lay["y"], lay["w"], lay["h"]], ins2)
                self._overlay_metrics_refined = True
            except Exception:
                pass
        try:
            MO.set_click_through(hwnd, self.overlay_click_through, alpha=self.overlay_alpha, activate=False)
        except Exception:
            pass
        self._overlay_force_follow_once = True
        ok = self._overlay_page_setup(initial=True)
        if not ok:
            return False
        self._overlay_pending_init = False
        self._sync_overlay_cfg()
        self.log("悬浮地图已开启（%d×%d，%s）：可直接点击地图" % (
            lay.get("w", 0), lay.get("h", 0), "鼠标穿透" if self.overlay_click_through else "鼠标可操作"))
        self._start_player_tracking()
        return True

    def _apply_overlay_now(self):
        with self._overlay_apply_lock:
            return self._apply_overlay_now_locked()

    def _apply_overlay_now_locked(self):
        hwnd = self._find_overlay_hwnd()
        if not hwnd:
            return False
        if self._overlay_saved is None:
            # 统一走「先按估算边框套上悬浮样式 → 再用 CDP 在悬浮窗口上实测边框来校正」。
            # 不直接在普通窗口上量 outer−inner：普通窗口可能带页面滚动条 / 浏览器提示条，差值是真实边框的 2 倍，
            # 裁剪区会套错（可见区域与页面错位、蓝点偏心）。_overlay_dpi_metrics 另有合理范围校验兜底。
            if not self._early_apply_overlay(hwnd):
                return False
            return self._overlay_finish_pending(hwnd)
        elif getattr(self, "_overlay_pending_init", False):
            return self._overlay_finish_pending(hwnd)
        else:
            MO.set_click_through(hwnd, self.overlay_click_through, alpha=self.overlay_alpha, activate=False)
            self._overlay_force_follow_once = True
            self._overlay_page_setup(initial=False)
            if self._player_last is not None:
                self._push_player_to_page(self._player_last)
            self._start_player_tracking()
        return True

    def set_overlay(self, on):
        """开启/关闭悬浮小地图（对已打开的地图窗口立即生效；窗口未打开时会在下次打开时套用）。"""
        with self._overlay_apply_lock:
            return self._set_overlay_locked(on)

    def _set_overlay_locked(self, on):
        self.overlay_mode = bool(on)
        hwnd = self._find_overlay_hwnd()
        if self.overlay_mode:
            return self._apply_overlay_now()
        self._stop_player_tracking()
        if hwnd and self._overlay_saved is not None:
            self._overlay_page_restore()
            MO.restore_window(hwnd, self._overlay_saved)
        self._overlay_saved = None
        self._overlay_layout = None
        self._overlay_metrics_cache = None
        self._overlay_pending_init = False
        self._overlay_metrics_refined = False
        self.overlay_big = False
        self._overlay_small_rect = None
        self.overlay_clean = _OVERLAY_CLEAN_DEFAULT
        self._overlay_clean_small = _OVERLAY_CLEAN_DEFAULT
        self._overlay_prev_fg = None
        self._overlay_sidebar_was_collapsed = None
        return True

    def _restore_game_focus(self, overlay_hwnd=None):
        """把前台焦点还给游戏窗口（找不到游戏时还给进入可操作前的前台窗口）。"""
        target = None
        try:
            pid = R.find_pid()
            if pid:
                target = MO.game_window_for_pid(pid)
        except Exception:
            target = None
        if not target:
            fg = self._overlay_prev_fg
            if fg and MO.is_window(fg) and int(fg) != int(overlay_hwnd or 0):
                try:
                    if MO.window_process_id(fg) != os.getpid():
                        target = fg
                except Exception:
                    target = fg
        self._overlay_prev_fg = None
        if target:
            MO.set_foreground(target)

    def set_overlay_click_through(self, on):
        prev = bool(self.overlay_click_through)
        # 切换穿透只改窗口鼠标属性，不改变「是否跟随玩家」：先读取页面真实跟随状态，切换后原样保持
        was_follow = bool(getattr(self, "_overlay_follow", True))
        if self._page_alive():
            try:
                fv = cdp_eval(self.dbg_port,
                              "(function(){try{return (window.__guciaOv&&window.__guciaOv.isFollow&&window.__guciaOv.isFollow())?'1':'0';}catch(e){return 'x';}})()",
                              self.url_prefix, timeout=1.0)
                if fv in ("0", "1"):
                    was_follow = (fv == "1")
            except Exception:
                was_follow = None
        if was_follow is not None:
            self._overlay_follow = was_follow
        self.overlay_click_through = bool(on)
        hwnd = self.browser_hwnd
        if self.overlay_mode and hwnd and MO.is_window(hwnd):
            if prev and not self.overlay_click_through:
                fg = MO.get_foreground()
                try:
                    if fg and MO.window_process_id(fg) != os.getpid():
                        self._overlay_prev_fg = fg
                    else:
                        self._overlay_prev_fg = None
                except Exception:
                    self._overlay_prev_fg = fg
            MO.set_click_through(hwnd, self.overlay_click_through, alpha=self.overlay_alpha,
                                 activate=(not self.overlay_click_through))
            if (not prev) and self.overlay_click_through:
                self._restore_game_focus(hwnd)
            try:
                js = ("(function(){try{var a=window.__guciaOv;if(!a)return 0;var want=%s;"
                      "a._lock=true;"
                      "if(!!a.follow!==want&&typeof a.setFollow==='function')a.setFollow(want);"
                      "setTimeout(function(){try{a._lock=false;if(!!a.follow!==want&&typeof a.setFollow==='function')a.setFollow(want);}catch(e){}},340);"
                      "return 1;}catch(e){return 0;}})()") % ("true" if was_follow else "false")
                cdp_eval(self.dbg_port, js, self.url_prefix, timeout=1.0)
            except Exception:
                pass
            self._overlay_follow = was_follow
        return self.overlay_click_through

    def set_overlay_alpha_index(self, idx):
        idx = int(idx) % len(OVERLAY_ALPHAS)
        self.overlay_alpha = OVERLAY_ALPHAS[idx]
        self.overlay_cfg["alpha"] = self.overlay_alpha
        hwnd = self.browser_hwnd
        if self.overlay_mode and hwnd and MO.is_window(hwnd):
            MO.set_alpha(hwnd, self.overlay_alpha)
        return self.overlay_alpha

    def cycle_overlay_alpha(self):
        try:
            i = list(OVERLAY_ALPHAS).index(int(self.overlay_alpha))
        except Exception:
            i = 0
        return self.set_overlay_alpha_index(i + 1)

    def set_overlay_size(self, key):
        keys = [k for k, _, _, _ in OVERLAY_SIZES]
        if key not in keys:
            key = "mid"
        if self.overlay_big:
            self.set_overlay_big(False)
        self.overlay_size = key
        self._overlay_small_rect = None
        lay = self._overlay_layout
        hwnd = self.browser_hwnd
        if self.overlay_mode and lay and hwnd and MO.is_window(hwnd):
            dpr = float(lay.get("dpr") or 1.0)
            wa = MO.work_area()
            w_dip = h_dip = None
            for k, lab, ww, hh in OVERLAY_SIZES:
                if k == key:
                    w_dip, h_dip = ww, hh
                    break
            margin = int(round(16 * dpr))
            w = max(200, min(int(round(w_dip * dpr)), wa[2] - wa[0] - 2 * margin))
            h = max(150, min(int(round(h_dip * dpr)), wa[3] - wa[1] - 2 * margin))
            x = max(wa[0], min(lay["x"] + lay["w"] - w, wa[2] - w))
            y = max(wa[1], min(lay["y"], wa[3] - h))
            rect = [x, y, w, h]
            if MO.resize_overlay(hwnd, rect, lay["insets"]):
                lay.update({"x": x, "y": y, "w": w, "h": h})
                # 切大小后：刷新地图尺寸并让跟随中的玩家保持居中（reflow 里的逐帧居中守护会吃掉过渡期的偏移）
                try:
                    cdp_eval(self.dbg_port,
                             "(function(){try{if(window.__guciaOv&&window.__guciaOv.reflow)return window.__guciaOv.reflow(true);return 'x';}catch(e){return 'e';}})()",
                             self.url_prefix, timeout=1.2)
                except Exception:
                    pass
        self._sync_overlay_cfg()
        return key

    def cycle_overlay_size(self):
        keys = [k for k, _, _, _ in OVERLAY_SIZES]
        try:
            i = keys.index(self.overlay_size)
        except Exception:
            i = 1
        return self.set_overlay_size(keys[(i + 1) % len(keys)])

    def move_overlay(self, x, y):
        lay = self._overlay_layout
        hwnd = self.browser_hwnd
        if not lay:
            return False
        wa = MO.work_area()
        x = max(wa[0], min(int(x), wa[2] - lay["w"]))
        y = max(wa[1], min(int(y), wa[3] - lay["h"]))
        if x == lay["x"] and y == lay["y"]:
            return True
        if self.overlay_mode and hwnd and MO.is_window(hwnd):
            if not MO.move_overlay(hwnd, [x, y], lay["insets"]):
                return False
        lay["x"], lay["y"] = x, y
        if not self.overlay_big:
            self._sync_overlay_cfg()
        return True

    def toggle_overlay_visible(self):
        hwnd = self.browser_hwnd
        lay = self._overlay_layout
        if not (self.overlay_mode and hwnd and MO.is_window(hwnd)):
            return None
        try:
            if MO.is_visible(hwnd) and not MO.is_iconic(hwnd):
                r = MO.toggle_visible(hwnd)
                return False if r is False else None
        except Exception:
            pass
        # 显示：普通隐藏、被最小化、图标化都走统一恢复（恢复位置 / 裁剪区域 / 置顶）
        if lay:
            MO.show_overlay(hwnd, [lay["x"], lay["y"], lay["w"], lay["h"]], lay["insets"])
        else:
            MO.show_overlay(hwnd)
        if self.overlay_click_through:
            try:
                MO.set_click_through(hwnd, True, alpha=self.overlay_alpha, activate=False)
                self._restore_game_focus(hwnd)
            except Exception:
                pass
        return True

    def overlay_info(self):
        lay = self._overlay_layout
        hwnd = self.browser_hwnd
        active = bool(self.overlay_mode and hwnd and MO.is_window(hwnd) and lay)
        hidden = False
        if active:
            try:
                hidden = (not MO.is_visible(hwnd)) or MO.is_iconic(hwnd)
            except Exception:
                hidden = False
        pst = self._player_state or {}
        p_ok = bool(self._player_last and self._player_last.get("in_map", True) and str(pst.get("state")) == "ok")
        return {
            "on": bool(self.overlay_mode),
            "active": active,
            "hidden": hidden,
            "click_through": bool(self.overlay_click_through),
            "rect": [lay["x"], lay["y"], lay["w"], lay["h"]] if lay else None,
            "dpr": float(lay.get("dpr") or 1.0) if lay else 1.0,
            "size": self.overlay_size,
            "size_label": self.overlay_size_label(),
            "alpha": self.overlay_alpha,
            "alpha_label": self.overlay_alpha_label(),
            "big": bool(self.overlay_big),
            "clean": bool(self.overlay_clean),
            "trail": bool(self.overlay_trail),
            "sidebar_collapsed": bool(self._overlay_sidebar_collapsed),
            "player_ok": p_ok,
            "follow": bool(getattr(self, "_overlay_follow", True)),
            "refreshing": bool(getattr(self, "_overlay_refreshing", False)),
            "player_scanning": bool(pst.get("scanning") or pst.get("watching")),
            "player_state": str(pst.get("state") or "idle"),
        }

    def _apply_tool_patch(self):
        """在已加载的地图页面上执行本工具补丁（不自动播放音乐、「全部显示」不含采集物）。
        本地站点由 make_server 直接注入；官方在线模式或页面重载后靠这里补上。返回是否成功。"""
        if not self._page_alive():
            return False
        try:
            r = cdp_eval(self.dbg_port, MP.PATCH_JS, self.url_prefix, timeout=2.0, strict=True)
            return bool(r)
        except Exception:
            return False

    def _start_prepare(self):
        with self._prep_lock:
            if self._prep_running:
                return
            self._prep_running = True
        threading.Thread(target=self._prepare_page_loop, daemon=True).start()

    def _prepare_page_loop(self):
        """等待 Gucia Library 地图加载完成；跳过新配置的语言/导览/开场弹层（写入标记并刷新一次）。"""
        try:
            deadline = time.time() + 60
            t_prep = time.time()
            raw_checked = False
            while time.time() < deadline and not self._stop.is_set():
                if not self._page_alive():
                    return
                try:
                    js = cdp_eval(self.dbg_port, PAGE_READY_JS, self.url_prefix, timeout=3.0, strict=True)
                    info = json.loads(js) if isinstance(js, str) else {}
                except Exception:
                    info = {}
                if info.get("ready") and info.get("app"):
                    try:
                        r = cdp_eval(self.dbg_port, PREPARE_JS, self.url_prefix, timeout=3.0, strict=True)
                    except Exception:
                        r = None
                    if isinstance(r, str) and (r == "ok" or r.startswith("err")):
                        if r == "ok":
                            self.log("Gucia Library 地图已就绪")
                        else:
                            self.log("Gucia Library 地图初始化提示：%s" % r[:80])
                        self._apply_tool_patch()
                        if self.overlay_mode:
                            if self._overlay_saved is None or getattr(self, "_overlay_pending_init", False):
                                # 悬浮开启时窗口还在加载（未能立刻套用 / 提前套用后待完成）：页面就绪后补一次
                                try:
                                    self._apply_overlay_now()
                                except Exception:
                                    pass
                            else:
                                try:
                                    self._overlay_page_setup(initial=False)
                                except Exception:
                                    pass
                        return
                    time.sleep(0.8)
                    continue
                # 页面长时间只有裸 HTML（样式表/脚本没加载成功，常见于重启浏览器时的资源竞态）→ 自动刷新一次重试
                if not raw_checked and time.time() - t_prep > 4.0:
                    raw_checked = True
                    try:
                        hjs = cdp_eval(self.dbg_port,
                                       "JSON.stringify({rs:document.readyState,sheets:document.styleSheets.length,lib:(typeof L!=='undefined')})",
                                       self.url_prefix, timeout=2.0, strict=True)
                        hinfo = json.loads(hjs) if isinstance(hjs, str) else {}
                        if hinfo.get("rs") == "complete" and (int(hinfo.get("sheets") or 0) == 0 or not hinfo.get("lib")):
                            self.log("地图页面资源加载不完整，自动刷新重试一次…")
                            cdp_eval(self.dbg_port, "location.reload(); 1", self.url_prefix, timeout=2.0, strict=True)
                            raw_checked = True
                            time.sleep(1.0)
                            continue
                    except Exception:
                        pass
                time.sleep(0.4)
        finally:
            with self._prep_lock:
                self._prep_running = False

    def _launch_stack(self):
        mode = self.resolved_mode()
        if mode == "local" and not self.has_local():
            self.log("找不到本地离线站点：%s" % self.map_dir)
            self._emit(status="error", msg="找不到本地离线站点", detail="所选目录里没有 index.html，请重新选择目录或切回在线/自动模式")
            return False
        self.mode = mode
        self._close_server()
        self._server_dir = None
        if mode == "local":
            # 本地站点完整性检查：缺关键静态资源时不再硬开窗（否则页面会显示成无样式/未翻译的原始 HTML）
            missing = []
            for rel in ("index.html", "style.css", "main.js", "data.js", "i18n-data.js", os.path.join("assets", "map.webp")):
                if not os.path.isfile(os.path.join(self.map_dir, rel)):
                    missing.append(rel.replace("\\", "/"))
            if missing:
                self.log("本地离线站点文件不完整（缺少 %s）：请重新「从 GitHub 自动部署」或选择完整的本地站点目录" % "、".join(missing[:4]))
                self._emit(status="error", msg="本地地图站点文件不完整",
                           detail="缺少 %s；请重新从 GitHub 自动部署或选择完整目录" % "、".join(missing[:4]))
                return False
            try:
                self.srv = make_server(self.port, self.map_dir)
            except OSError as e:
                self.log("无法监听 127.0.0.1:%d：%s" % (self.port, e))
                self._emit(status="error", msg="本地端口被占用", detail=str(e))
                return False
            self._server_dir = self.map_dir
            threading.Thread(target=self.srv.serve_forever, daemon=True).start()
            self.url = "http://127.0.0.1:%d/" % self.port
            self.mode_desc = "本地离线站点（%s）" % self.map_dir
        else:
            self.url = ONLINE_URL
            self.mode_desc = "Gucia Library 官方在线（https://gucia-library.pages.dev/）"
        u = urllib.parse.urlparse(self.url)
        self.url_prefix = "%s://%s" % (u.scheme, u.netloc)
        self.log("Gucia Library 地图：%s  [%s]" % (self.url, "本地离线" if mode == "local" else "官方在线"))
        self._emit(mode=mode, mode_desc=self.mode_desc, url=self.url, status="starting", msg="正在启动…", detail="正在准备读取游戏进度…")
        # 只有 open_browser 与 auto_open_browser 同时为真才自动开窗（CLI 默认如此）；
        # GUI 把 auto_open_browser 设为 False：无论是否开启自动同步，都不会随启动/重启弹出地图窗口，只能由用户点按钮打开。
        auto_browser = self.open_browser and self.auto_open_browser
        exe = find_browser() if auto_browser else None
        if not self.open_browser:
            self.log("已禁用 Gucia Library 地图窗口（--no-browser）：只后台导出文件")
            self.browser_proc = None
            self.browser_ok = False
            self._emit(page=False)
        elif not auto_browser:
            self.log("不自动打开 Gucia Library 地图窗口：只读取并导出文件，需要时点「打开 Gucia 地图」")
            self.browser_proc = None
            self.browser_ok = False
            self._page_up = False
            self._emit(page=False)
        elif not exe:
            self.log("未找到 Edge / Chrome：只后台导出文件，不会自动写入 Gucia Library 地图")
            self.browser_proc = None
            self.browser_ok = False
            self._emit(page=False)
        else:
            try:
                self._emit(status="starting", msg="正在打开 Gucia Library 地图窗口…", detail=self.url)
                ok = self._launch_browser_wait(exe)
                if ok:
                    self.log("已打开独立 Gucia Library 地图窗口（%s）" % os.path.basename(exe))
                    self._emit(page=True)
                    self._start_prepare()
                else:
                    if not self._stop.is_set():
                        self.log("Gucia Library 地图窗口正在加载…")
                    self._emit(page=False)
            except Exception as e:
                self.browser_proc = None
                self.browser_ok = False
                self._page_up = False
                self.log("启动浏览器失败：%r" % (e,))
                self._emit(page=False)
        return True

    def is_page_open(self):
        return self._page_alive()

    def _push_current_after_open(self, run_id=None):
        """地图窗口打开后把当前进度补写一次（单次扫描模式 / 页面就绪晚于扫描时）。"""
        t0 = time.time()
        while time.time() - t0 < 75 and not self._stop.is_set():
            if run_id is not None and run_id != self._run_id:
                return
            if time.time() - t0 > 6 and not self._page_alive():
                return
            try:
                with open(EXPORT_JSON, encoding="utf-8") as f:
                    sync = json.load(f)
            except Exception:
                sync = None
            if sync is not None:
                st = self.last_st or existing_state() or {}
                if self.last_hash is None and st:
                    self.last_hash = hash_state(st)
                ok, r = self._push_guarded(sync, st, timeout=0.3)
                if ok:
                    self._note_key = "synced:" + str(self.last_hash)
                    self.log("已同步到 Gucia Library 地图（页面就绪后写入）：已收集 %s / %d 个点位" % (r.get("collected"), len(st)))
                    self._emit(status="synced", msg="已同步到 Gucia Library 地图",
                               detail="已收集 %s / %d 个点位" % (r.get("collected"), len(st)))
                    return
            time.sleep(1.0)

    def relaunch_browser(self, force=False):
        """打开 / 复用 Gucia Library 地图窗口（单飞：整个流程持有 _browser_lock，重复点击只会有一次真正启动）。
        · 已有地图窗口（页面已就绪或仍在加载）→ 直接复用并置前，绝不重新启动 / 再开第二个窗口；
        · 仅当窗口确实不存在（或 force=True）时才结束旧浏览器并重新打开。"""
        with self._browser_lock:
            if not self.url:
                return False
            if not force:
                try:
                    present = self._browser_window_present()
                except Exception:
                    present = False
                if present:
                    hwnd = self._find_overlay_hwnd()
                    if hwnd:
                        try:
                            MO.set_foreground(hwnd)
                        except Exception:
                            pass
                    if not getattr(self, "_reuse_logged", False):
                        self._reuse_logged = True
                        self.log("Gucia Library 地图窗口已在运行，直接复用")
                    self._emit(page=True)
                    if self.overlay_mode:
                        if self._overlay_saved is None:
                            try:
                                ok_ov = self._apply_overlay_now()
                            except Exception:
                                ok_ov = False
                            if not ok_ov:
                                # 窗口还在加载（句柄/页面尚未就绪）：保持 overlay_mode，等页面就绪后由 prepare 套用
                                pass
                        else:
                            try:
                                self._apply_overlay_now()
                            except Exception:
                                pass
                    if not self._page_up:
                        if hwnd:
                            self._start_prepare()
                        threading.Thread(target=self._push_current_after_open, args=(self._run_id,), daemon=True).start()
                    return True
            self._reuse_logged = False
            self._terminate_browser_locked()
            self._page_up = False
            exe = find_browser()
            if not exe:
                self.log("未找到 Edge / Chrome，无法打开 Gucia Library 地图窗口")
                self._emit(page=False)
                return False
            if not self.dbg_port:
                self.dbg_port = free_port()
            try:
                ok = self._launch_browser_wait(exe)
                if ok:
                    self.log("已打开 Gucia Library 地图窗口：%s" % self.url)
                    self._emit(page=True)
                    self._start_prepare()
                    threading.Thread(target=self._push_current_after_open, args=(self._run_id,), daemon=True).start()
                    return True
                # 两次启动尝试后仍未就绪：明确按失败处理并清理残留进程（旧逻辑返回 True 当成「正在加载」，
                # 结果悬浮模式/按钮停在开启状态但永远没有窗口，也没有任何失败提示）。
                self.log("启动 Gucia Library 地图窗口失败：浏览器未能在预期时间内就绪（请确认 Edge/Chrome 可正常打开）")
                try:
                    self._terminate_browser_locked()
                except Exception:
                    pass
                self._emit(page=False)
                return False
            except Exception as e:
                self.browser_ok = False
                self._page_up = False
                self.log("启动浏览器失败：%r" % (e,))
                self._emit(page=False)
                return False

    # ---------- core sync ----------
    def _apply_live(self, live):
        """调用方需持有 _scan_lock。返回 (changed, st, sync_or_None)。"""
        st = Q.evaluate(live, self.master)
        if st == self.last_st:
            return False, st, None
        prev = self.last_st
        sync = {"__idScheme": "region-blocks-v1"}
        sync.update({k: bool(st[k]) for k in sorted(st)})
        if st != existing_state():
            with contextlib.redirect_stdout(io.StringIO()):
                res = Q.write_outputs(st, master=self.master)
            prune_history()
            if isinstance(res, tuple) and len(res) >= 3 and res[2]:
                self.last_export = os.path.basename(res[2])
                self.log("已导出进度文件：%s" % self.last_export)
        self.last_st = st
        self.last_hash = hash_state(st)
        if prev is None:
            self.log("已读取游戏进度：%d 个点位，已收集 %d（不含游戏内会定时刷新的采集物）" % (len(st), sum(1 for v in st.values() if v)))
        else:
            nt = sorted(k for k in st if st[k] and not prev.get(k))
            nf = sorted(k for k in st if not st[k] and prev.get(k))
            if nt or nf:
                self.log("进度变化：新增 %d 个 %s；变为未收集 %d 个 %s（已收集 %d）" % (
                    len(nt), ",".join(nt[:10]) or "-", len(nf), ",".join(nf[:10]) or "-",
                    sum(1 for v in st.values() if v)))
        if self.last_export is None:
            try:
                fl = Q.export_files()
                if fl:
                    self.last_export = fl[0][1]
            except Exception:
                pass
        self._emit(collected=sum(1 for v in st.values() if v), total=len(st), last_sync=time.strftime("%H:%M:%S"),
                   export_file=self.last_export)
        return True, st, sync

    def _try_push(self, sync, st, timeout=5.0):
        """尝试写入页面；返回 (ok, result_or_error_str)。调用方需持有 _push_lock。"""
        if not self._page_alive():
            return False, "no_browser"
        try:
            r = push_progress(self.dbg_port, sync, self.last_hash, self.url_prefix, timeout=timeout)
        except Exception as e:
            return False, str(e)[:120]
        if r.get("ok"):
            return True, r
        return False, r.get("error") or "unknown"

    def _world_ok(self, live):
        sm_total = live.get("sitemap_total")
        if sm_total is None:
            sm_total = len(live.get("sitemap") or ())
        return (int(sm_total) >= 1000 and len(live["fin2"]) >= 20
                and len(live["observe"]) >= 100 and len(live["unlocked_tp"]) >= 10)

    def _read_live_ui(self, allow_hunt=True):
        """读取实时状态并把定位/扫描阶段进度上报到界面（节流发送）。
        allow_hunt=False：禁用全内存猎取（自动同步退避冷却 / 未开启自动同步的单次读取；需要时提示用户点「立即读取并同步」手动定位）。
        进度条（scan 0~1）按阶段映射并保证单调不回退：
          0.03~0.12 验证地址/扫描模块数据 → 0.12~0.55 遍历 Lua 对象链 / 全内存分批检索（命中即停）→
          0.60~0.88 解析目标表 → 0.90+ 读取/同步。"""
        last = [0.0, None]
        stage = {"frac": 0.0}

        def _scanned_mb(detail):
            try:
                if detail and "已扫描" in detail and "MB" in detail:
                    part = detail.split("已扫描", 1)[1].split("MB", 1)[0]
                    a, b = part.split("/", 1)
                    return float(a.strip()), float(b.strip())
            except Exception:
                pass
            return None

        def _norm(msg, detail, frac):
            m = msg or ""
            sub = None
            if isinstance(frac, (int, float)):
                sub = max(0.0, min(1.0, float(frac)))
            if "定位游戏内存地址" in m or "使用上次定位信息" in m:
                base, span = 0.03, 0.08
                if sub is None:
                    sub = 0.0
            elif "全内存检索" in m:
                base, span = 0.12, 0.43
                mb = _scanned_mb(detail)
                if mb:
                    done_mb, tot_mb = mb
                    if done_mb <= 1228.0:
                        # 状态机通常位于低地址堆区：前 1.2GB 映射到该阶段的 0~70%
                        sub = 0.7 * (done_mb / 1228.0)
                    else:
                        rest = max(1.0, tot_mb - 1228.0)
                        sub = 0.7 + 0.3 * min(1.0, (done_mb - 1228.0) / rest)
                elif sub is not None:
                    sub = min(1.0, sub * 8.0)   # 没有 MB 明细时按总量比例放大，避免进度几乎不动
            elif "扫描模块数据" in m or (detail and "已扫描" in detail and "MB" in detail):
                base, span = 0.03, 0.09
                if sub is None:
                    sub = 0.0
            elif "遍历 Lua 对象" in m or "查找新的" in m or "扫描" in m:
                if stage["frac"] >= 0.60:
                    base, span = 0.60, 0.28   # 已进入「解析数据」后的 GC 链遍历：从 60% 平滑走到 88%
                else:
                    base, span = 0.12, 0.43
                if sub is None:
                    sub = 0.0
            elif "解析" in m:
                if sub is None and "正在查找目标数据表" in (detail or ""):
                    # 模块扫描阶段验证到一个候选状态机、尝试解析但还没确认：只算探索阶段（10~15%）。
                    # 若这个状态机最终没有目标表，后面会回退到全内存分批检索；不能先把进度冲到 60% 卡住。
                    base, span = 0.10, 0.05
                else:
                    base, span = 0.60, 0.28
                if sub is None:
                    sub = 0.0
            elif "读取" in m or "同步" in m or "导出" in m:
                base, span = 0.90, 0.06
                if sub is None:
                    sub = 0.0
            else:
                base, span = 0.05, 0.80
                if sub is None:
                    sub = 0.0
            val = base + span * max(0.0, min(1.0, sub))
            if val > stage["frac"]:
                stage["frac"] = val
            return round(stage["frac"], 4)

        def prog(msg, detail="", frac=None):
            key = (msg, detail)
            now = time.time()
            if key != last[1] and now - last[0] >= 0.15:
                last[0] = now
                last[1] = key
                self._emit(status="syncing", msg=msg, detail=detail, scan=_norm(msg, detail or "", frac))

        return Q.read_live(log=self.log, progress=prog, allow_hunt=allow_hunt)

    def _rescan(self):
        """完整重扫内存（兜底，约 2~3 分钟）：进度持续上报到界面，异常写入日志。"""
        self.log("游戏会话地址失效，开始完整重扫内存（约 2～3 分钟，请保持游戏处于城中）…")
        self._emit(status="syncing", msg="正在完整重扫游戏内存", detail="约需 2～3 分钟，请保持游戏处于城中，进度会持续更新")
        prog_file = os.path.join(CACHE_DIR, "rescan_progress.txt")
        try:
            if os.path.exists(prog_file):
                os.remove(prog_file)
        except OSError:
            pass
        done = threading.Event()

        def monitor():
            last_txt = None
            while not done.wait(1.0) and not self._stop.is_set():
                try:
                    lines = open(prog_file, encoding="utf-8", errors="replace").read().strip().splitlines()
                    txt = lines[-1] if lines else ""
                except Exception:
                    txt = ""
                if txt and txt != last_txt:
                    last_txt = txt
                    self._emit(status="syncing", msg="正在完整重扫游戏内存", detail="当前进度：%s（约 2～3 分钟）" % txt)

        mt = threading.Thread(target=monitor, daemon=True)
        mt.start()
        ok = False
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                Q._run_rescan()
            ok = True
            self.log("完整重扫结束")
        except Exception as e:
            self.log("完整重扫异常：%r" % (e,))
        finally:
            done.set()
        if not self._stop.is_set():
            self._emit(status="syncing", msg="正在读取游戏进度…", detail="")
        return ok

    def _scan_once(self, manual=False):
        """单次扫描：读取 → 导出（manual 时即使无变化也生成新文件）→ 地图已打开则写入。返回是否读到世界数据。"""
        if manual and self._scan_lock.locked():
            self._emit(status="syncing", msg="正在读取游戏进度…", detail="等待当前扫描任务完成…")
        with self._scan_lock:
            if self._stop.is_set():
                return False
            pid = R.find_pid()
            if not pid:
                if manual:
                    self.log("立即扫描：未找到游戏进程")
                self._emit(status="wait_game", msg="等待游戏运行" if not manual else "未找到游戏进程",
                           detail="启动游戏并进入城内后，点「立即读取并同步」")
                return False
            self._emit(status="syncing", msg="正在读取游戏进度…", detail="")
            try:
                live = self._read_live_ui(allow_hunt=bool(manual))
            except Exception as e:
                emsg = str(e)
                if "需要手动定位" in emsg:
                    self.log(emsg)
                    self._emit(status="wait_world", msg="需要手动定位一次",
                               detail="后台不自动扫描全内存，请点击「立即读取并同步」完成定位")
                elif "未能定位" in emsg or "游戏已重启" in emsg or "世界数据未加载" in emsg:
                    self.log("未定位到游戏数据表：%s" % emsg)
                    self._emit(status="wait_world", msg="暂未定位到游戏数据",
                               detail="若角色已在城内，请点击「立即读取并同步」重试；若仍在标题界面或加载中，进入游戏世界后会自动读取")
                else:
                    self.log("读取失败：%s" % emsg)
                    self._emit(status="error", msg="读取失败", detail=emsg[:160])
                return False
            if not self._world_ok(live):
                self.log("游戏未进入世界（静态收集物=%d）" % int(live.get("sitemap_total") or len(live.get("sitemap") or ())))
                self._emit(status="wait_world", msg="游戏未进入世界",
                           detail="角色能在城内活动后，点「立即读取并同步」")
                return False
            before_export = self.last_export
            changed, st, sync = self._apply_live(live)
            self._live_cache = live
            self._manual_needed = False
            # 手动扫描已经导出/同步了最新状态：清掉旧的轻量探测，让后台自动同步下轮重建基线，
            # 避免旧探测把这次手动同步当成「变化」、完整读取后发现进度没变而误降级探测
            self._probe = None
            self._probe_false_n = 0
            if manual and self.last_export == before_export:
                with contextlib.redirect_stdout(io.StringIO()):
                    res = Q.write_outputs(st, master=self.master)
                prune_history()
                if isinstance(res, tuple) and len(res) >= 3 and res[2]:
                    self.last_export = os.path.basename(res[2])
                    self.log("已导出进度文件：%s" % self.last_export)
                    sync = res[0]
                self.last_st = st
                self.last_hash = hash_state(st)
                self._emit(export_file=self.last_export)
            if sync is None:
                try:
                    with open(EXPORT_JSON, encoding="utf-8") as f:
                        sync = json.load(f)
                except Exception:
                    sync = None
            if sync is None:
                self._emit(status="no_page", msg="已导出进度文件", detail="点「打开 Gucia 地图」可将进度写入地图")
                return True
            ok, r = self._push_guarded(sync, st)
            if ok:
                self.log("已同步到 Gucia Library 地图：已收集 %s / %d 个点位" % (r.get("collected"), len(st)))
                self._emit(status="synced", msg="已同步到 Gucia Library 地图",
                           detail="已收集 %s / %d 个点位%s" % (r.get("collected"), len(st), " · 手动扫描" if manual else ""))
            elif r == "no_browser":
                if manual:
                    self.log("已导出进度文件（Gucia Library 地图未打开）")
                self._emit(status="no_page", msg="已导出进度文件", detail="点「打开 Gucia 地图」可将进度写入地图")
            else:
                self.log("已导出进度文件，但 Gucia Library 地图暂未就绪：%s" % str(r)[:80])
                self._emit(status="wait_page", msg="已导出进度文件", detail="等待 Gucia Library 地图就绪：" + str(r)[:80])
            return True

    def _single_scan(self, run_id=None):
        """启动时的单次扫描：完成即退出工作线程，不常驻、不自动重复扫描。"""
        try:
            if self._pause.is_set() or (run_id is not None and run_id != self._run_id):
                return
            self._scan_once(manual=False)
        except Exception:
            self.log("单次扫描异常：\n" + traceback.format_exc())
            self._emit(status="error", msg="读取失败", detail="内部错误（详见运行日志）")

    def _check_game_version(self, pid):
        """感知游戏更新（只提醒、不改行为）：把当前游戏可执行文件的大小 / 修改时间 / 文件版本记到 cache/game_version.json。
        首次记录为基线；之后指纹变化、或与工具适配版本（version.GAME_VERSION）不一致时写一条日志并置 game_update_notice 供界面提示一次。
        每 30 秒或换进程才真正查一次（os.stat + 读 PE 版本信息，开销可忽略）。"""
        try:
            now = time.time()
            if self._game_ver_pid == pid and now - self._game_ver_last_check < 30.0:
                return
            self._game_ver_pid = pid
            self._game_ver_last_check = now
            info = R.game_exe_info(pid)
            path = str(info.get("path") or "")
            if not path:
                return
            cur = {"exe": os.path.basename(path), "size": int(info.get("size") or 0),
                   "mtime": int(info.get("mtime") or 0), "file_version": str(info.get("version") or "")}
            if not (cur["size"] or cur["file_version"]):
                return
            cache_path = os.path.join(CACHE_DIR, "game_version.json")
            prev = None
            try:
                with open(cache_path, encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict):
                    prev = d
            except Exception:
                prev = None
            expected = str(V.GAME_VERSION or "")
            base_size = int(getattr(V, "GAME_EXE_SIZE", 0) or 0)
            base_ver = str(getattr(V, "GAME_EXE_VERSION", "") or "")
            cur_ver = cur["file_version"]
            notice = None
            if prev is None and base_size and (cur["size"] != base_size or (base_ver and cur_ver and cur_ver != base_ver)):
                # 首次运行：本机游戏主程序与工具适配时记录的大小 / 程序版本（PE 固定版本，不是 GAME_VERSION）不同
                notice = {"id": "base:%s:%s:%s" % (cur["size"], cur_ver or "-", base_size),
                          "msg": "当前游戏主程序与工具适配时不同（工具按 %s 测试：主程序 %s / %d 字节，本机 %s / %d 字节）：若读取失败或点位不准，请点首页「立即读取并同步」重试；仍异常请反馈作者" % (
                              expected or "当前版本", base_ver or "未知", base_size, cur_ver or "未知", cur["size"])}
            elif prev is not None and (prev.get("size") != cur["size"] or prev.get("mtime") != cur["mtime"]
                                       or (prev.get("file_version") and cur_ver and prev.get("file_version") != cur_ver)):
                old_v = str(prev.get("file_version") or "未知")
                old_sz = int(prev.get("size") or 0)
                if cur_ver and old_v == cur_ver:
                    what = "主程序文件已变化（程序版本仍为 %s，%d → %d 字节）" % (cur_ver, old_sz, cur["size"])
                else:
                    what = "程序版本 %s → %s" % (old_v, cur_ver or "未知")
                mismatch = bool((base_size and cur["size"] != base_size)
                                or (base_ver and cur_ver and cur_ver != base_ver))
                extra = ("；与工具适配的主程序（%s / %d 字节）不同" % (base_ver or "未知", base_size)) if mismatch else ""
                notice = {"id": "chg:%s:%s:%s" % (cur["size"], cur["mtime"], cur_ver or old_v),
                          "msg": "检测到游戏主程序已更新（%s%s）：若读取失败或点位不准，请点首页「立即读取并同步」重试；仍异常请反馈作者" % (what, extra)}
            fp_changed = (prev is None or prev.get("size") != cur["size"] or prev.get("mtime") != cur["mtime"]
                          or prev.get("file_version") != cur["file_version"])
            if fp_changed or (notice and prev.get("notified_id") != notice["id"]):
                rec = dict(cur)
                rec["checked_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                if prev and prev.get("notified_id"):
                    rec["notified_id"] = prev.get("notified_id")
                if notice:
                    rec["notified_id"] = notice["id"]
                try:
                    os.makedirs(CACHE_DIR, exist_ok=True)
                    tmp = cache_path + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(rec, f, ensure_ascii=False, indent=1)
                    os.replace(tmp, cache_path)
                except Exception:
                    pass
            if notice and (prev or {}).get("notified_id") != notice["id"]:
                self.log("提示：" + notice["msg"])
                self.game_update_notice = notice
        except Exception:
            pass

    def _watch_loop(self, run_id=None):
        self._note_key = None
        self._manual_needed = False
        cdp_err_last = 0.0
        last_page_check = 0.0
        last_page_probe = 0.0
        idle_n = 0          # 连续未检测到变化的探测次数（自适应降频）
        no_game_n = 0       # 连续未找到游戏进程的轮数

        def note(key, status, msg, detail=""):
            if key != self._note_key:
                self._note_key = key
                if detail:
                    self.log("%s（%s）" % (msg, detail) if len(detail) < 120 else msg)
                else:
                    self.log(msg)
                self._emit(status=status, msg=msg, detail=detail)

        def check_page(err_ts):
            # 页面在但进度不一致（刷新/重开过）→ 补写当前进度
            if not self.last_hash:
                return err_ts
            try:
                in_sync = cdp_eval(self.dbg_port, "window.__guciaSyncHash === %s" % json.dumps(self.last_hash),
                                   self.url_prefix, strict=True, timeout=2.5) is True
            except Exception as e:
                if time.time() - err_ts > 15:
                    err_ts = time.time()
                    note("cdp_err:" + str(e)[:30], "wait_page", "等待 Gucia Library 地图就绪…", str(e)[:80])
                return err_ts
            if in_sync:
                return err_ts
            try:
                with open(EXPORT_JSON, encoding="utf-8") as f:
                    sync = json.load(f)
            except Exception:
                sync = None
            if sync is None:
                return err_ts
            st = self.last_st or existing_state() or {}
            ok, r = self._push_guarded(sync, st, timeout=2.0)
            if ok:
                self._note_key = None
                note("synced:" + self.last_hash, "synced", "已同步到 Gucia Library 地图",
                     "已收集 %s / %d 个点位" % (r.get("collected"), len(st)))
            elif r != "busy" and time.time() - err_ts > 15:
                err_ts = time.time()
                note("push_err:" + str(r)[:30], "wait_page", "等待 Gucia Library 地图就绪…", str(r)[:80])
            return err_ts

        def hot(pid_now):
            """热探测条件：游戏窗口或悬浮地图窗口在前台（拿不到前台信息时按在前台处理，保证响应）。"""
            fg = _foreground_pid()
            if fg is None:
                return True
            try:
                if fg == int(pid_now):
                    return True
            except Exception:
                return True
            try:
                hw = self.browser_hwnd
                if self.overlay_mode and hw and MO.is_window(hw):
                    return fg == MO.window_process_id(hw)
            except Exception:
                pass
            return False

        mpos = _marker_positions()
        near = {"mid": None, "reads": 0, "last_read": 0.0}
        next_reconcile = 0.0
        was_hot = True

        def _fresh_pos(now):
            pos = self._player_last
            if not (isinstance(pos, dict) and pos.get("ok") and pos.get("in_map", True)):
                return None
            if now - float(getattr(self, "_player_last_ts", 0.0) or 0.0) > 2.5:
                return None
            try:
                return float(pos["lng"]), float(pos["lat"])
            except Exception:
                return None

        def _schedule_reconcile(now):
            nonlocal next_reconcile
            if _fresh_pos(now) is not None and mpos:
                next_reconcile = now + random.uniform(RECONCILE_MIN, RECONCILE_MAX)
            else:
                next_reconcile = now + random.uniform(RECONCILE_NO_POS_MIN, RECONCILE_NO_POS_MAX)

        def _nearest_uncollected(px, py):
            st = self.last_st or {}
            best_mid, best_d = None, 1e9
            for mid, mp in mpos.items():
                if st.get(mid) is not False:
                    continue
                d = math.hypot(mp[0] - px, mp[1] - py)
                if d < best_d:
                    best_mid, best_d = mid, d
            return best_mid, best_d

        def progress_trigger(pid_now):
            """固定方案：只在需要时读进度内存（到点附近/停留重试/离开补读/低频兜底/初始/回到前台），不再固定节律轮询。"""
            nonlocal was_hot
            now = time.time()
            if getattr(self, "_manual_needed", False):
                # 自动同步模式不再因旧的手动定位标记而停摆（保留标记仅做兼容）
                self._manual_needed = False
            if self.last_st is None or self._probe is None or self._live_cache is None:
                _schedule_reconcile(now)
                return "init"
            if not hot(pid_now):
                was_hot = False
                return None
            if not was_hot:
                was_hot = True
                _schedule_reconcile(now)
                return "reconcile"
            p = _fresh_pos(now)
            if p is not None and mpos:
                px, py = p
                st = self.last_st or {}
                if near["mid"] is not None and st.get(near["mid"]) is not False:
                    near["mid"] = None
                    near["reads"] = 0
                best_mid, best_d = _nearest_uncollected(px, py)
                trig = None
                if near["mid"] is None:
                    if best_mid is not None and best_d <= NEAR_ENTER:
                        near.update({"mid": best_mid, "reads": 1, "last_read": now})
                        trig = "near_enter"
                else:
                    mp = mpos.get(near["mid"])
                    dcur = math.hypot(mp[0] - px, mp[1] - py) if mp else 999.0
                    if dcur > NEAR_EXIT:
                        need_leave = near["reads"] > 0
                        near["mid"] = None
                        near["reads"] = 0
                        if need_leave:
                            near["last_read"] = now
                            trig = "near_leave"
                    elif near["reads"] < NEAR_MAX_READS and now - near["last_read"] >= NEAR_RETRY_DELAY:
                        near["reads"] += 1
                        near["last_read"] = now
                        trig = "near_retry"
                    elif best_mid is not None and best_mid != near["mid"] and best_d <= NEAR_ENTER:
                        near.update({"mid": best_mid, "reads": 1, "last_read": now})
                        trig = "near_enter"
                if trig is not None:
                    _schedule_reconcile(now)
                    return trig
            if now >= next_reconcile:
                _schedule_reconcile(now)
                return "reconcile"
            return None

        while not self._stop.is_set():
            if run_id is not None and run_id != self._run_id:
                break
            # 页面存活状态每 5 秒确认一次即可（避免空闲时反复唤醒调试端口）
            now = time.time()
            if now - last_page_probe >= 5.0:
                last_page_probe = now
                # 页面正在准备（首次加载/刷新）或悬浮刷新中：跳过这一轮，等稳定后再判断
                if self._prep_running or self._overlay_refreshing:
                    page_up = None
                else:
                    page_up = self._page_alive()
                if page_up and not self._page_up:
                    self._page_up = True
                    self.browser_ok = True
                    self.log("Gucia Library 地图窗口已就绪")
                    self._emit(page=True)
                    self._start_prepare()
                elif page_up is False and self._page_up:
                    # 页面刷新 / 首次加载的瞬间 cdp_page_exists 会短暂为假；必须确认「浏览器窗口真的不在了」
                    # 才按关闭处理，否则悬浮小窗和下方控制条会在打开后 1 秒被误判关闭（老问题）。
                    page_back = False
                    for _i in range(4):
                        time.sleep(0.25)
                        if self._stop.is_set():
                            break
                        if self._page_alive():
                            page_back = True
                            break
                        if not self._browser_window_present():
                            break
                    if page_back:
                        pass
                    elif self._browser_window_present() or self._prep_running or self._overlay_refreshing:
                        # 窗口还在（页面在刷新 / 加载）：只把页面标为暂不可用，保持悬浮与玩家追踪继续运行
                        self._page_up = False
                        self.browser_ok = False
                        self._emit(page=False, msg="地图页面正在加载或刷新…", detail="")
                        cdp_err_last = time.time()
                    else:
                        self._handle_browser_closed()
                        if self.exit_on_browser_close:
                            break
            if self._pause.is_set():
                note("paused", "paused", "已暂停自动同步", "")
                self._stop.wait(1.0)
                continue
            if self._stop.is_set():
                break
            pid = R.find_pid()
            if not pid:
                if self._last_pid is not None:
                    fn = self._final_export("游戏已退出")
                    self._exit_export_name = os.path.basename(fn) if fn else None
                    self._last_pid = None
                    self._probe = None
                    self.last_st = None
                    self.last_hash = None
                    self._note_key = None
                    if self._exit_export_name:
                        note("no_game_exit", "wait_game", "等待游戏运行…",
                             "游戏已退出：已按最后一次进度导出 %s；再次进入世界后会继续自动同步" % self._exit_export_name)
                    else:
                        note("no_game_exit", "wait_game", "等待游戏运行…", "游戏已退出；再次进入游戏世界后会继续自动同步")
                elif self._exit_export_name:
                    note("no_game", "wait_game", "等待游戏运行…",
                         "已按最后一次进度导出 %s；进入城内后会自动同步" % self._exit_export_name)
                else:
                    note("no_game", "wait_game", "等待游戏运行…", "打开游戏并进入城内后会自动同步")
                no_game_n += 1
                self._stop.wait(3.0 if no_game_n <= 3 else POLL_SLOW)
                continue
            no_game_n = 0
            self._exit_export_name = None
            self._check_game_version(pid)
            if pid != self._last_pid:
                if self._last_pid is not None:
                    self._final_export("游戏已退出")
                self._last_pid = pid
                self._probe = None
                self._live_cache = None
                self._probe_false_n = 0
                self._probe_fallback = False
                self._probe_fallback_warned = False
                self._fail_n = 0
                idle_n = 0
                self.last_st = None
                self.last_hash = None
                self._note_key = None
                near["mid"] = None
                near["reads"] = 0
                near["last_read"] = 0.0
                next_reconcile = 0.0
                was_hot = True
                self._manual_needed = False
                self._auto_hunt_next = 0.0
                self._auto_hunt_fail = 0
            trig = progress_trigger(pid)
            if not trig:
                if self._page_up and time.time() - last_page_check >= 8.0:
                    last_page_check = time.time()
                    cdp_err_last = check_page(cdp_err_last)
                self._stop.wait(FG_IDLE_TICK if hot(pid) else BG_IDLE_TICK)
                continue
            self._emit(status="syncing",
                       msg=("检测到进度变化，正在读取…" if trig.startswith("near") else "正在读取游戏进度…"),
                       detail="")
            with self._scan_lock:
                if self._stop.is_set() or (run_id is not None and run_id != self._run_id):
                    break
                # 增量更新优先：只重读变化的槽位/表，免整表重读；结构变化才回退完整读取
                live = None
                inc_live = False
                if self._probe is not None and not self._probe_fallback and self._live_cache is not None:
                    try:
                        live = self._probe.refresh_live(self._live_cache)
                    except Exception:
                        live = None
                    if live is not None:
                        inc_live = True
                if live is None:
                    # 自动同步开启时，首次定位 / 游戏重启 / 开关重开后若必须全内存检索，直接自动执行，不再等用户点按钮；
                    # 失败后按 AUTO_HUNT_BACKOFF 退避，期间只用非猎取方式快速探测（世界加载/缓存有效时可直接恢复）。
                    nowt = time.time()
                    allow_hunt = bool(self.auto_scan and nowt >= float(getattr(self, "_auto_hunt_next", 0.0) or 0.0))
                    try:
                        live = self._read_live_ui(allow_hunt=allow_hunt)
                    except Exception as e:
                        emsg = str(e)
                        self._probe = None
                        self._live_cache = None
                        if run_id is not None and run_id != self._run_id:
                            break
                        if "需要手动定位" in emsg:
                            if self.auto_scan:
                                # 处于自动定位退避冷却中：不要求用户手动点击，稍后自动重试
                                self._manual_needed = False
                                rem = max(0.0, float(getattr(self, "_auto_hunt_next", 0.0) or 0.0) - time.time())
                                note("wait_auto_locate", "wait_world", "正在自动定位游戏数据…",
                                     "无需手动点击：自动同步会在 %d 秒内自动重新扫描定位" % max(1, int(rem + 0.999)))
                                self._stop.wait(max(1.5, min(10.0, rem if rem > 0 else 2.0)))
                                continue
                            self._manual_needed = True
                            note("wait_manual_locate", "wait_world", "需要手动定位一次",
                                 "后台自动同步未开启，请点击「立即读取并同步」完成定位")
                            self._stop.wait(1.0)
                            continue
                        if "世界数据尚未就绪" in emsg:
                            # 世界表为空（标题界面 / 加载中 / 切场景）：不重复全内存猎取，2.5 秒后快速再探；
                            # 世界表一有数据就会立刻继续解析，进入城内自动同步。
                            if self.auto_scan:
                                self._auto_hunt_next = max(float(getattr(self, "_auto_hunt_next", 0.0) or 0.0), time.time() + 15.0)
                            note("wait_world_loading", "wait_world", "暂未读到世界数据…",
                                 "若停在标题界面或加载中，进入游戏世界后会自动继续同步")
                            self._stop.wait(2.5)
                            continue
                        self._fail_n += 1
                        if self.auto_scan:
                            if allow_hunt:
                                n = int(getattr(self, "_auto_hunt_fail", 0) or 0) + 1
                                self._auto_hunt_fail = n
                                bo = AUTO_HUNT_BACKOFF[min(n - 1, len(AUTO_HUNT_BACKOFF) - 1)]
                                self._auto_hunt_next = time.time() + bo
                                self.log("自动定位暂未成功（第 %d 次），%d 秒后自动重试（无需手动点击）" % (n, int(bo)))
                            if "未能定位" in emsg or "游戏已重启" in emsg:
                                note("wait_locate", "wait_world", "暂未定位到游戏数据…",
                                     "自动同步会自动重试定位；若停在标题界面/加载中，进入世界后会自动继续")
                            else:
                                note("err:" + emsg[:40], "error", "读取失败", emsg[:160])
                            _rem = max(0.0, float(getattr(self, "_auto_hunt_next", 0.0) or 0.0) - time.time())
                            self._stop.wait(min(2.5, _rem) if _rem > 0 else 0.2)
                            continue
                        if "未能定位" in emsg or "游戏已重启" in emsg:
                            note("wait_locate", "wait_world", "暂未定位到游戏数据…",
                                 "若角色已在城内，请点击「立即读取并同步」重试；若仍在标题界面或加载中，进入游戏世界后会自动同步")
                        else:
                            note("err:" + emsg[:40], "error", "读取失败", emsg[:160])
                        self._stop.wait(min(30.0, 3.0 + 3.0 * self._fail_n))
                        continue
                if run_id is not None and run_id != self._run_id:
                    break
                if not self._world_ok(live):
                    self._probe = None
                    self._live_cache = None
                    self._fail_n += 1
                    note("wait_world", "wait_world", "暂未读到世界数据…", "角色能在城内活动后会自动同步")
                    self._stop.wait(min(20.0, 2.5 + 2.5 * self._fail_n))
                    continue
                self._fail_n = 0
                idle_n = 0
                self._auto_hunt_fail = 0
                self._auto_hunt_next = 0.0
                self._manual_needed = False
                # 先建轻量探测并核对它与这份完整读取 live 一致，再导出 / 推送：
                # StateProbe.build 会重新读一遍内存；若在「完整读取 → 建探测」之间进度又变了（例如快速连开两个宝箱），
                # 探测基线会比导出的进度新，这个变化以后就永远探测不到（假阴性）。不一致就立刻重读（通常一次就一致）。
                probe_obj = None
                if inc_live:
                    probe_obj = self._probe
                    self._stale_snap_n = 0
                elif not self._probe_fallback:
                    try:
                        probe_obj = SP.StateProbe.build(live.get("resolved") or {}, live, self.master)
                        mm = probe_obj.state_mismatch(live)
                        if mm:
                            self._stale_snap_n = getattr(self, "_stale_snap_n", 0) + 1
                            if self._stale_snap_n <= 3:
                                self.log("读取期间进度又发生变化（%s），立即重读…" % ",".join(mm[:3]))
                            if self._stale_snap_n <= 8:
                                self._probe = None
                                self._live_cache = None
                                self._stop.wait(0.03)
                                continue
                            probe_obj = None   # 连续快速变化：本轮先按这份读取导出，下轮再重建探测
                        else:
                            self._stale_snap_n = 0
                    except Exception as e:
                        probe_obj = None
                        if not self._probe_warned:
                            self._probe_warned = True
                            self.log("轻量变更探测不可用，改为普通读取：%r" % (e,))
                self._probe = probe_obj
                try:
                    changed, st, sync = self._apply_live(live)
                except Exception as e:
                    # 处理/写导出异常（磁盘只读、文件被占用等）不能把自动同步线程带崩：记一次日志，清掉探测，稍后整轮重试
                    ek = repr(e)[:120]
                    if ek != getattr(self, "_apply_err_key", None):
                        self._apply_err_key = ek
                        self.log("处理进度变化异常（稍后重试）：%s" % ek)
                    self._probe = None
                    self._live_cache = None
                    self._stop.wait(1.0)
                    continue
                self._apply_err_key = None
                self._live_cache = live
                _schedule_reconcile(time.time())
                if changed:
                    self._note_key = None
                    ok, r = self._push_guarded(sync, st)
                    if ok:
                        note("synced:" + self.last_hash, "synced", "已同步到 Gucia Library 地图",
                             "已收集 %s / %d 个点位" % (r.get("collected"), len(st)))
                    elif r == "no_browser":
                        note("no_page:" + self.last_hash, "no_page", "已导出进度文件（Gucia Library 地图未打开）", "点「打开 Gucia 地图」")
                    else:
                        cdp_err_last = time.time()
                        note("push_err:" + str(r)[:30], "wait_page", "已导出进度文件，等待 Gucia Library 地图就绪…", str(r)[:80])
                else:
                    # 事件触发了核对但进度没变（例如只是走到点位旁还没开箱）：恢复「已同步」状态，不重复写日志
                    st_now = self.last_st or st or {}
                    col = sum(1 for v in st_now.values() if v)
                    if self._page_up:
                        self._note_key = "synced:" + str(self.last_hash)
                        self._emit(status="synced", msg="已同步到 Gucia Library 地图",
                                   detail="已收集 %s / %d 个点位" % (col, len(st_now)))
                    else:
                        # 即使进度没变化、探测已建立，也要把状态从「正在读取进度…」恢复为已导出/未打开地图，
                        # 否则开关自动同步后界面会一直停在“正在读取进度…”看起来像卡住
                        self._note_key = "no_page:" + str(self.last_hash)
                        self._emit(status="no_page", msg="已导出进度文件（Gucia Library 地图未打开）",
                                   detail="点「打开 Gucia 地图」")
                if self._page_up and time.time() - last_page_check >= 8.0:
                    last_page_check = time.time()
                    cdp_err_last = check_page(cdp_err_last)

    def run_once(self):
        """手动立即扫描并导入（阻塞，供 GUI 在后台线程调用）。返回是否成功读到进度。"""
        try:
            return self._scan_once(manual=True)
        except Exception:
            self.log("立即读取并同步异常：\n" + traceback.format_exc())
            self._emit(status="error", msg="读取失败", detail="内部错误（详见运行日志）")
            return False
