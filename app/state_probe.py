# -*- coding: utf-8 -*-
"""轻量变更探测（state_probe.py）：

自动同步时不必每次都完整解析全部 Lua 表：缓存上次读取时的表结构摘要与状态字段槽位，
每隔一小段时间只读取少量内存（各表节点数组摘要 + 少量 status 值），判断相关数据
是否发生变化；只有检测到变化时，才由调用方做完整读取、导出与写入地图。

  · 只读内存，不写、不注入；
  · 任何读取失败 / 结构异常都按「有变化」处理，由完整读取给出权威结果；
  · 只探测会影响 1218 个判定点位（不含采集物）的字段：StaticServerItemMap 中 master_map 用到的物品、
    AllFinishedTask[1]/[2]、ObserveCollectionData、UnlockedTeleportPointList。
"""
import struct

import rediscover as R

_LIMIT = 0x7FFFFFFF0000


def _valid(p):
    return isinstance(p, int) and 0x10000 < p < _LIMIT and (p & 7) == 0


def _u32(b, o):
    return struct.unpack_from("<I", b, o)[0]


def _u64(b, o):
    return struct.unpack_from("<Q", b, o)[0]


def _table_sig(addr):
    """读 Lua 表头并返回 (lsizenode, alimit, array, node)；不是合法表返回 None。"""
    if not _valid(addr):
        return None
    h = R.read_mem(addr, 56)
    if len(h) < 56 or h[8] != 5:
        return None
    ls = h[11]
    if ls > 24:
        return None
    return ls, _u32(h, 12), _u64(h, 16), _u64(h, 24)


class _TableSnap(object):
    """整表快照：表头签名（哈希槽数/数组大小/指针）+ hash 节点数组与数组部分原始字节。
    直接比较原始字节（C 层 memcmp，遇到差异立即返回），不再每轮做 SHA1。"""
    __slots__ = ("addr", "sig", "digest", "name")

    def __init__(self, addr, name=""):
        self.addr = int(addr) if addr else 0
        self.name = name
        self.sig, self.digest = self._read()

    def _read(self):
        sig = _table_sig(self.addr)
        if sig is None:
            return None, None
        ls, alimit, array, node = sig
        parts = [struct.pack("<BIQQ", ls, alimit & 0xFFFFFFFF, array, node)]
        n = 1 << ls
        if _valid(node) and n <= 500000:
            nb = R.read_mem(node, n * 24)
            if len(nb) != n * 24:
                return sig, None
            parts.append(nb)
        if alimit and _valid(array) and alimit <= 20000:
            ab = R.read_mem(array, alimit * 16)
            if len(ab) != alimit * 16:
                return sig, None
            parts.append(ab)
        return sig, b"".join(parts)

    def changed(self):
        if self.sig is None or self.digest is None:
            return True
        try:
            sig, raw = self._read()
        except Exception:
            return True
        return sig != self.sig or raw != self.digest

    def _node_bytes(self):
        """取 digest 中的 hash 节点原文（digest 布局：`<BIQQ` 21 字节头 + n*24 节点 + 可选 alimit*16 数组）。"""
        if self.sig is None or self.digest is None:
            return None
        n = 1 << int(self.sig[0])
        nb = self.digest[21:21 + n * 24]
        if len(nb) != n * 24:
            return None
        return nb, n

    def int_keys(self):
        """从快照原文解析整数键集合（与 quick_export.keyset 语义一致：ktt==3 的整数键 + 数组部分非空下标）。
        出现字符串键或快照无效时返回 None（表示无法核对，跳过校验）。"""
        got = self._node_bytes()
        if got is None:
            return None
        nb, n = got
        s = set()
        for i in range(n):
            o = i * 24
            ktt = nb[o + 9]
            if ktt == 0x00 or ktt == 0x0B:
                continue
            if ktt in (0x44, 0x54):
                return None
            if ktt == 0x03:
                s.add(struct.unpack_from("<q", nb, o + 16)[0])
        alimit = self.sig[1]
        if alimit and alimit <= 20000:
            base = 21 + n * 24
            ab = self.digest[base:base + alimit * 16]
            if len(ab) != alimit * 16:
                return None
            for j in range(alimit):
                if ab[j * 16 + 8] != 0:
                    s.add(j + 1)
        return s

    def int_int_map(self):
        """从快照原文解析 int→int 映射（与 quick_export.int_to_int 语义一致）；异常/含非整数键时返回 None。"""
        got = self._node_bytes()
        if got is None:
            return None
        nb, n = got
        d = {}
        for i in range(n):
            o = i * 24
            ktt = nb[o + 9]
            if ktt == 0x00 or ktt == 0x0B:
                continue
            if ktt != 0x03:
                return None
            if nb[o + 8] == 0x03:
                d[struct.unpack_from("<q", nb, o + 16)[0]] = struct.unpack_from("<q", nb, o)[0]
        return d


class _FieldSlotSnap(object):
    """字段槽位快照：只盯住大表里的一个关键字段（表头签名 + 该字段 hash 节点槽位 24 字节）。
    同一张表里其他随时间/位置变化的动态字段不再触发误报；字段缺失或读取失败按「有变化」处理。"""
    __slots__ = ("addr", "sig", "slot", "raw", "name")

    def __init__(self, addr, key, name=""):
        self.addr = int(addr) if addr else 0
        self.name = name or key.decode("utf-8", "replace")
        self.sig = None
        self.slot = 0
        self.raw = None
        sig = _table_sig(self.addr) if _valid(self.addr) else None
        if sig is None:
            return
        self.sig = sig
        ls, alimit, array, node = sig
        n = 1 << ls
        if not (_valid(node) and n <= 500000):
            return
        nb = R.read_mem(node, n * 24)
        if len(nb) != n * 24:
            return
        kptr = None
        for i in range(n):
            o = i * 24
            ktt = nb[o + 9]
            if ktt != 0x44 and ktt != 0x54:      # 只关心字符串键（短/长）
                continue
            kval = _u64(nb, o + 16)
            if not _valid(kval):
                continue
            if kptr is None:
                if _tstring_is(kval, key):
                    kptr = kval
                else:
                    continue
            elif kval != kptr:
                continue
            if nb[o + 8] == 0:                   # 空值槽（已删除）：继续找
                continue
            self.slot = node + o
            self.raw = nb[o:o + 24]
            return

    def changed(self):
        if self.sig is None or not self.slot or self.raw is None:
            return True
        try:
            if _table_sig(self.addr) != self.sig:
                return True
            raw = R.read_mem(self.slot, 24)
            return len(raw) != 24 or raw != self.raw
        except Exception:
            return True


def _group_slots(slots):
    """把同一 4KB 页内的 status 槽位合并成一次区间读取，减少 ReadProcessMemory 调用次数。
    slots: [(addr, expect9)] -> [(start, span, [(offset, slot_index), ...])]"""
    if not slots:
        return []
    groups = []
    cur_page = None
    cur_start = cur_end = 0
    cur_items = []
    for idx in sorted(range(len(slots)), key=lambda i: slots[i][0]):
        addr = slots[idx][0]
        off = addr & 0xFFF
        if off + 9 > 4096:          # 槽位本身跨页：单独读
            groups.append((addr, 16, [(0, idx)]))
            continue
        pg = addr >> 12
        if pg == cur_page:
            cur_end = addr + 16
            cur_items.append((addr - cur_start, idx))
        else:
            if cur_items:
                groups.append((cur_start, cur_end - cur_start, cur_items))
            cur_page = pg
            cur_start = addr
            cur_end = addr + 16
            cur_items = [(0, idx)]
    if cur_items:
        groups.append((cur_start, cur_end - cur_start, cur_items))
    return groups


def _tstring_is(tptr, want):
    if not _valid(tptr):
        return False
    h = R.read_mem(tptr, 24)
    if len(h) < 24:
        return False
    tt = h[8]
    if tt == 0x04:
        ln = h[11]
    elif tt == 0x14:
        ln = _u64(h, 16)
    else:
        return False
    if ln != len(want):
        return False
    return R.read_mem(tptr + 24, ln) == want


class _SitemapProbe(object):
    """StaticServerItemMap 的轻量探测：
    父表节点数组摘要（发现条目增删/结构变化）+ 每个相关物品子表 status 值槽位直接比对。
    子表里还没有 status 字段的条目，改为对该子表做整表快照。
    同时在 expected 里记下本次快照中每个相关 gameId 的 status（校验「完整读取」与「探测基线」是否一致）。
    """
    __slots__ = ("parent", "slots", "slot_gids", "groups", "raws", "name", "expected", "unknown", "needed")

    def __init__(self, sm_addr, needed_gids, name="sitemap"):
        self.name = name
        self.expected = {}    # gid -> status(int) 或 None（无 status/空值/非表）
        self.unknown = set()  # 结构异常或走整表快照的 gid：无法核对，跳过校验
        self.needed = set(int(g) for g in needed_gids)
        self.parent = _TableSnap(sm_addr, name + ".parent")
        self.slots = []   # [(slot_addr, value_qword+tt 9 字节)]
        self.slot_gids = []   # 与 slots 一一对应的 gameId（增量刷新时回写 live）
        self.groups = []
        self.raws = []    # [_TableSnap]
        sig = self.parent.sig
        if sig is None or self.parent.digest is None:
            return
        ls, alimit, array, node = sig
        n = 1 << ls
        if not (_valid(node) and n <= 500000):
            return
        nb = R.read_mem(node, n * 24)
        if len(nb) != n * 24:
            return
        status_ptr = [None]
        for i in range(n):
            o = i * 24
            if nb[o + 9] != 0x03:          # 只关心整型键
                continue
            iid = struct.unpack_from("<q", nb, o + 16)[0]
            if iid not in needed_gids:
                continue
            if nb[o + 8] != 0x45:          # 非表值：父表节点摘要变化时会触发完整读取
                self.expected[iid] = None
                continue
            vval = _u64(nb, o)
            if not _valid(vval):
                self.unknown.add(iid)
                continue
            ch = R.read_mem(vval, 56)
            if len(ch) < 56 or ch[8] != 5:
                self.unknown.add(iid)
                continue
            cls = ch[11]
            if cls > 24:
                self.unknown.add(iid)
                continue
            cn = 1 << cls
            cnodes = _u64(ch, 24)
            if not (_valid(cnodes) and cn <= 500000):
                self.raws.append(_TableSnap(vval, self.name + '.raw'))
                self.unknown.add(iid)
                continue
            cb = R.read_mem(cnodes, cn * 24)
            if len(cb) != cn * 24:
                self.raws.append(_TableSnap(vval, self.name + '.raw'))
                self.unknown.add(iid)
                continue
            found = -1
            for j in range(cn):
                co = j * 24
                cktt = cb[co + 9]
                if cktt != 0x44 and cktt != 0x54:
                    continue
                kval = _u64(cb, co + 16)
                if not _valid(kval):
                    continue
                if status_ptr[0] is None:
                    if _tstring_is(kval, b"status"):
                        status_ptr[0] = kval
                    else:
                        continue
                elif kval != status_ptr[0]:
                    continue
                found = co
                break
            if found >= 0:
                self.slots.append((cnodes + found, cb[found:found + 9]))
                self.slot_gids.append(iid)
                self.expected[iid] = struct.unpack_from("<q", cb, found)[0] if cb[found + 8] == 0x03 else None
            else:
                self.raws.append(_TableSnap(vval, self.name + '.raw'))
                self.unknown.add(iid)
        self.groups = _group_slots(self.slots)

    def changed(self):
        # 先查最常变化的物品状态槽位（少数字节、页内合并读取）；命中即返回，不必再读整表
        for start, span, items in self.groups:
            b = R.read_mem(start, span)
            if len(b) < span:
                return True
            for off, sidx in items:
                if b[off:off + 9] != self.slots[sidx][1]:
                    return True
        for snap in self.raws:
            if snap.changed():
                return True
        if self.parent.changed():
            return True
        return False

    def refresh(self, live_sm):
        """增量刷新：结构（父表/整表快照）未变时只读取状态槽位，把变化同步进 live_sm 并更新基线；
        结构有变化（条目增删/子表替换/未知结构）返回 False，由调用方改走完整读取。"""
        if self.parent.changed():
            return False
        for snap in self.raws:
            if snap.changed():
                return False
        for start, span, items in self.groups:
            b = R.read_mem(start, span)
            if len(b) < span:
                return False
            for off, sidx in items:
                raw9 = b[off:off + 9]
                addr, old9 = self.slots[sidx]
                if raw9 == old9:
                    continue
                gid = self.slot_gids[sidx]
                st = struct.unpack_from("<q", raw9, 0)[0] if raw9[8] == 0x03 else None
                live_sm[gid] = st
                self.expected[gid] = st
                self.slots[sidx] = (addr, raw9)
        return True


class StateProbe(object):
    """构建一次后反复调用 changed()：False 表示相关数据与构建时一致。"""

    def __init__(self, snaps=None, sitemap=None):
        self.snaps = snaps or []
        self.sitemap = sitemap

    def changed_detail(self):
        """返回第一个「有变化」的探测项名称；都没变化返回 None。用于定位误报来源 / 自愈降级。"""
        try:
            if self.sitemap is not None and self.sitemap.changed():
                return getattr(self.sitemap, "name", "sitemap")
            for s in self.snaps:
                if s.changed():
                    return getattr(s, "name", "") or ("table@0x%X" % (getattr(s, "addr", 0) or 0))
            return None
        except Exception:
            return "probe-error"

    def changed(self):
        return self.changed_detail() is not None

    def refresh_live(self, live):
        """增量更新：探测发现变化后，只重读发生变化的那张表/那些状态槽位，直接产出新的 live（免整表重读）；
        结构变化、未知/异常结构或无法解析时返回 None，由调用方回退完整读取。"""
        try:
            if not isinstance(live, dict):
                return None
            new = dict(live)
            smp = self.sitemap
            if smp is not None:
                sm = dict(live.get("sitemap") or {})
                if not smp.refresh(sm):
                    return None
                new["sitemap"] = sm
            key_kind = {"fin1": ("fin1", "set"), "fin2": ("fin2", "set"),
                        "observe_data": ("observe", "map"), "unlocked_tp": ("unlocked_tp", "set")}
            new_snaps = []
            for s in self.snaps:
                if isinstance(s, _FieldSlotSnap):
                    if s.changed():
                        return None
                    new_snaps.append(s)
                    continue
                name = getattr(s, "name", "")
                if name not in key_kind:
                    # aft 等辅助结构快照：变化则不能局部推断，回退完整读取
                    if s.changed():
                        return None
                    new_snaps.append(s)
                    continue
                key, kind = key_kind[name]
                fresh = _TableSnap(s.addr, name)
                if fresh.sig is None or fresh.digest is None:
                    return None
                if fresh.sig == s.sig and fresh.digest == s.digest:
                    new_snaps.append(s)
                    continue
                if kind == "set":
                    got = fresh.int_keys()
                    if got is None:
                        return None
                    new[key] = got
                else:
                    got = fresh.int_int_map()
                    if got is None:
                        return None
                    new[key] = got
                new_snaps.append(fresh)
            self.snaps = new_snaps
            return new
        except Exception:
            return None

    def state_mismatch(self, live):
        """核对探测基线（build 时重新读到的内存快照）与刚完成的完整读取 live 是否一致，返回不一致项列表。
        build 在完整读取之后执行：若两次读取之间进度又变了（例如快速连开两个宝箱），
        探测基线会比已导出的进度新，这个变化以后就永远探测不到（假阴性）。
        调用方应在导出/推送前调用本方法，发现不一致就立即重读直到一致。"""
        try:
            out = []
            live = live or {}
            smp = self.sitemap
            live_sm = live.get("sitemap") or {}
            if smp is not None:
                unknown = getattr(smp, "unknown", ())
                for gid in getattr(smp, "needed", ()):
                    if gid in unknown:
                        continue
                    exp = smp.expected.get(gid)
                    lv = live_sm.get(gid)
                    if exp is None:
                        if lv is not None:
                            out.append("sitemap:%d" % gid)
                    elif lv is None or int(lv) != int(exp):
                        out.append("sitemap:%d" % gid)
                    if len(out) >= 4:
                        break
            by = {}
            for s in self.snaps:
                by[getattr(s, "name", "")] = s
            for name, key, kind in (("fin1", "fin1", "set"), ("fin2", "fin2", "set"),
                                    ("observe_data", "observe", "map"), ("unlocked_tp", "unlocked_tp", "set")):
                snap = by.get(name)
                if snap is None:
                    continue
                if kind == "set":
                    got = snap.int_keys()
                    if got is not None and got != set(live.get(key) or ()):
                        out.append(name)
                else:
                    got = snap.int_int_map()
                    if got is not None and got != dict(live.get(key) or {}):
                        out.append(name)
            return out
        except Exception:
            return ["verify-error"]

    @classmethod
    def build(cls, addrs, live, master):
        """根据一次完整读取得到的地址与结果构建探测对象；地址不完整时抛异常由调用方降级。"""
        addrs = dict(addrs or {})

        def table_at(addr):
            if _valid(addr) and _table_sig(addr) is not None:
                return addr
            return None

        def field_table(addr, name):
            if not _valid(addr):
                return None
            try:
                fm = R.field_map(addr)
            except Exception:
                return None
            it = fm.get(name)
            if it and it[0] == 0x45 and _valid(it[1]) and _table_sig(it[1]) is not None:
                return it[1]
            return None

        needed = set()
        try:
            for rule in (master or {}).values():
                if isinstance(rule, dict) and rule.get("rule") == "loot":
                    needed.add(int(rule["gameId"]))
        except Exception:
            pass

        snaps = []
        # --- WorldCollectionSystem / StaticServerItemMap
        wcs = table_at(addrs.get("wcs"))
        if wcs is None:
            raise RuntimeError("wcs 地址无效")
        snaps.append(_FieldSlotSnap(wcs, b"StaticServerItemMap", "wcs.StaticServerItemMap"))
        sm = table_at(addrs.get("sitemap")) or field_table(wcs, "StaticServerItemMap")
        if sm is None:
            raise RuntimeError("StaticServerItemMap 地址无效")
        smp = _SitemapProbe(sm, needed, "sitemap")
        if smp.parent.sig is None or smp.parent.digest is None:
            raise RuntimeError("StaticServerItemMap 表头无效")
        # --- TaskInfoSystem / AllFinishedTask[1],[2]
        tis = table_at(addrs.get("tis"))
        if tis is None:
            raise RuntimeError("tis 地址无效")
        snaps.append(_FieldSlotSnap(tis, b"AllFinishedTask", "tis.AllFinishedTask"))
        aft = field_table(tis, "AllFinishedTask")
        if aft is None:
            raise RuntimeError("AllFinishedTask 地址无效")
        snaps.append(_TableSnap(aft, "aft"))
        asig = _table_sig(aft)
        for idx0 in (0, 1):
            fin = None
            if asig is not None and asig[1] and _valid(asig[2]) and idx0 < asig[1]:
                ab = R.read_mem(asig[2] + idx0 * 16, 16)
                if len(ab) == 16 and ab[8] == 0x45:
                    fin = table_at(_u64(ab, 0))
            if fin is None:
                raise RuntimeError("AllFinishedTask[%d] 地址无效" % (idx0 + 1))
            snaps.append(_TableSnap(fin, "fin%d" % (idx0 + 1)))
        # --- UrbanMemory.ObserveCollection
        obs = table_at(addrs.get("obs"))
        if obs is None:
            raise RuntimeError("obs 地址无效")
        snaps.append(_FieldSlotSnap(obs, b"ObserveCollectionData", "obs.ObserveCollectionData"))
        od = table_at(addrs.get("observe_data")) or field_table(obs, "ObserveCollectionData")
        if od is None:
            raise RuntimeError("ObserveCollectionData 地址无效")
        snaps.append(_TableSnap(od, "observe_data"))
        # --- TeleportPoint.UnlockedTeleportPointList
        tps = table_at(addrs.get("tps"))
        if tps is None:
            raise RuntimeError("tps 地址无效")
        snaps.append(_FieldSlotSnap(tps, b"UnlockedTeleportPointList", "tps.UnlockedTeleportPointList"))
        utp = table_at(addrs.get("unlocked_tp")) or field_table(tps, "UnlockedTeleportPointList")
        if utp is None:
            raise RuntimeError("UnlockedTeleportPointList 地址无效")
        snaps.append(_TableSnap(utp, "unlocked_tp"))
        return cls(snaps, smp)
