#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
締切前のオッズ → 確定オッズの「下がり方」を学習する:  python3 analysis/odds_drift.py --data <データ用リポジトリの data>

締切後にも票が入るため、締切前に見たオッズより確定オッズ（払戻の倍率）は下がりやすい。
特に「締切前に割安に見えた組」ほど、後から票が集まって下がりやすい（だから割安に見えていた）。
そこで、記録した締切前オッズ（data/YYYY/odds_snap/snap_*.csv）と確定オッズ（data/YYYY/odds/odds_*.csv、
的中組は払戻÷100）を突き合わせ、券種 × 時点 × オッズ帯 × 割安さ（締切前のEV帯）ごとに
「確定 ÷ 締切前」の比の中央値を求め、analysis/drift.json に保存する（集計値のみ。個別のオッズは含めない）。

期待値ボード・通知・台帳は、この比で「確定時の予想オッズ」を出し、それで期待値を判定する。

v2（回帰）: 下がり方は「締切前にどれだけ割安に見えたか（EV）」で大きく変わる（割安に見えた組ほど下がる）。
区分ごとの中央値では EV の高い区分の点数が足りず、全体（安い組はむしろ上がる）の値が使われて甘くなっていたため、
時点ごとに  log(確定/締切前) = 券種の定数 + b1·log(EV) + b2·min(log(EV), 0) + c·log(オッズ)  を
重み付き最小二乗で当てはめる（EV 0.8 以上の組を重く、3連単を軽く）。データが足りない時点は従来の表を使う。
"""
import argparse
import csv
import glob
import json
import math
import os
from collections import defaultdict
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
TYPES = ['3連単', '3連複', '2車単', '2車複', 'ワイド']
BANDS = [(1, 3), (3, 5), (5, 10), (10, 20), (20, 50), (50, 100), (100, 300), (300, 100000)]
MIN_N = 30  # これ未満の区分は、上の区分（オッズ帯を無視）の値を使う
MODEL_MIN_PAIRS = 1500   # 回帰を使うのに必要な、その時点の組数
MODEL_MIN_HIGH = 60      # うち EV 0.9 以上の組数（割安に見えた組の下がり方を学ぶため）
RATIO_CLIP = (0.3, 2.0)


def _x(bt, ev, odds):
    le = math.log(min(max(ev, 0.2), 4.0))
    return [1.0 if bt == t else 0.0 for t in TYPES] + [le, min(le, 0.0), math.log(odds)]


def fit_model(rows):
    """rows: [(券種, 時点, 締切前オッズ, 締切前EV, log(確定/締切前))] → {時点: {coef, n, n_high}}"""
    import numpy as np
    by = defaultdict(list)
    for r in rows:
        by[r[1]].append(r)
    out = {}
    for snap, rs in by.items():
        n_high = sum(1 for r in rs if r[3] >= 0.9)
        if len(rs) < MODEL_MIN_PAIRS or n_high < MODEL_MIN_HIGH:
            continue
        A = np.array([_x(bt, ev, o) for bt, _, o, ev, _ in rs])
        y = np.array([r[4] for r in rs])
        w = np.sqrt(np.array([(0.2 if r[0] == '3連単' else 1.0) * (3.0 if r[3] > 0.8 else 1.0) for r in rs]))
        coef = np.linalg.lstsq(A * w[:, None], y * w, rcond=None)[0]
        out[snap] = dict(coef=[round(float(c), 5) for c in coef], n=len(rs), n_high=n_high)
    return out


def model_ratio(m, bt, odds, ev):
    c = m['coef']
    u = sum(a * b for a, b in zip(c, _x(bt, ev, odds)))
    if bt not in TYPES:  # 知らない券種は券種の定数の平均
        u += sum(c[:len(TYPES)]) / len(TYPES)
    return min(max(math.exp(u), RATIO_CLIP[0]), RATIO_CLIP[1])


def band_of(o):
    for lo, hi in BANDS:
        if lo <= o < hi:
            return f'{lo}-{hi if hi < 100000 else ""}'
    return None


def norm(bt, combo):
    parts = [int(x) for x in str(combo).split('-') if x.strip().isdigit()]
    if bt in ('3連複', '2車複', 'ワイド'):
        parts = sorted(parts)
    return '-'.join(map(str, parts))


def read(path):
    with open(path, newline='', encoding='utf-8-sig') as f:
        return list(csv.DictReader(f))


def final_odds(data: Path, date: str):
    """確定オッズ {(race_id, 券種, 組): 倍率}（的中組は払戻÷100。ワイドは最低倍率）"""
    out = {}
    p = data / date[:4] / 'odds' / f'odds_{date}.csv'
    if not p.exists():
        return out
    for r in read(p):
        if r.get('bet_type') not in TYPES or str(r.get('absent', '0')) not in ('0', ''):
            continue
        try:
            o = float(r['odds'])
        except (TypeError, ValueError):
            continue
        k = (r['race_id'], r['bet_type'], norm(r['bet_type'], r['combination']))
        pay = r.get('payoff')
        if pay not in (None, '') and r['bet_type'] != 'ワイド':
            try:
                o = float(pay) / 100.0
            except ValueError:
                pass
        if o >= 1.0:
            out[k] = o
    return out


def collect(data: Path, ev_of=None):
    """(券種, 時点, オッズ帯, 割安さ帯) → [log(確定/締切前), ...]。ev_of(race, bt, key, snap) は締切前のEV（無ければ None）
    回帰用の行 [(券種, 時点, オッズ, EV, log比)] は collect.rows に入れる"""
    logs = defaultdict(list)
    collect.rows = []
    for sp in sorted(glob.glob(str(data / '*' / 'odds_snap' / 'snap_*.csv'))):
        date = Path(sp).stem.split('_')[1]
        fin = final_odds(data, date)
        if not fin:
            continue
        for r in read(sp):
            bt = r.get('bet_type')
            if bt not in TYPES:
                continue
            try:
                o = float(r['odds'])
            except (TypeError, ValueError):
                continue
            k = (r['race_id'], bt, norm(bt, r['combination']))
            f = fin.get(k)
            if f is None or o < 1.0:
                continue
            b = band_of(o)
            evb = ''
            if ev_of:
                ev = ev_of(r['race_id'], bt, k[2], r['snap'])
                evb = '' if ev is None else ('EV1.1以上' if ev >= 1.1 else ('EV0.9-1.1' if ev >= 0.9 else 'EV0.9未満'))
                if ev is not None and ev > 0:
                    collect.rows.append((bt, r['snap'], o, ev, math.log(f / o)))
            logs[(bt, r['snap'], b, evb)].append(math.log(f / o))
    return logs


def summarize(logs):
    def med(xs):
        xs = sorted(xs)
        n = len(xs)
        return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2
    table = {}
    agg = defaultdict(list)
    for (bt, snap, b, evb), xs in logs.items():
        agg[(bt, snap, b, '')] += xs
        agg[(bt, snap, '', '')] += xs
        if evb:
            agg[(bt, snap, b, evb)] += xs
    for (bt, snap, b, evb), xs in agg.items():
        if len(xs) < MIN_N:
            continue
        table.setdefault(bt, {}).setdefault(snap, {})[f'{b}|{evb}'] = dict(ratio=round(math.exp(med(xs)), 4), n=len(xs),
                                                                          down=round(sum(x < 0 for x in xs) / len(xs), 3))
    return table


# v3（割安に見えた組の補正）: 回帰は大半を占める「割安でない組」に引っ張られるため、確定予想の期待値が 0.9 以上の組
# （＝推奨の候補）では、確定オッズを高く見込みすぎていた（11/24〜27 の締切2分前、EV1.0以上で実際は予想の約0.93倍）。
# そこで毎晩、直近 SEL_DAYS 日の候補（data/ledger/cands.csv）で「実際の確定オッズ ÷ 回帰の予想」を券種 × 時点ごとに測り、
# 確定予想の期待値 0.85〜0.95 で徐々に、0.95 以上では全部、その倍率を掛ける。点数が少ない時は 1.0 に寄せる
SEL_DAYS = 7
SEL_FROM = 0.9      # 補正を測る組（回帰での確定予想の期待値がこれ以上）
SEL_PRIOR = 50      # 点数が少ない時に 1.0 に寄せる強さ
SEL_CLIP = (0.85, 1.03)
SEL_RAMP = (0.85, 0.95)


def fit_selection(cands_path, table, days=SEL_DAYS):
    """{時点: {券種: {k, n}}}。table は補正前（_sel なし）"""
    try:
        rows = read(cands_path)
    except OSError:
        return {}
    dates = sorted({r['date'] for r in rows})[-days:]
    g = defaultdict(list)
    for r in rows:
        if r['date'] not in dates:
            continue
        try:
            p, o, f, ev = float(r['prob']), float(r['odds']), float(r['odds_final']), float(r['ev_now'])
        except (TypeError, ValueError, KeyError):
            continue
        if p <= 0 or o <= 1 or f <= 0:
            continue
        rb = _base_ratio(table, r['bet_type'], r['snap'], o, ev)
        if p * o * rb >= SEL_FROM:
            g[(r['snap'], r['bet_type'])].append(math.log(f / (o * rb)))
    out = {}
    for (snap, bt), v in g.items():
        v = sorted(v)
        cut = len(v) // 10  # 上下1割を除いた平均（極端な動きに引っ張られない）
        t = v[cut:len(v) - cut] or v
        m = sum(t) / len(t) * len(v) / (len(v) + SEL_PRIOR)
        k = min(max(math.exp(m), SEL_CLIP[0]), SEL_CLIP[1])
        out.setdefault(snap, {})[bt] = dict(k=round(k, 4), n=len(v))
    return out


# 確率の補正（_pcal）: 予想の確率は全体ではよく当たっているが（25日・6.4万組で予想 6,857回／実際 6,880回）、
#   * ワイドの30〜100倍（人気薄の2人がそろって3着以内）は高く見積もりすぎ（予想 63回／実際 39回）
#   * 推奨の候補（確定予想の期待値 0.9 以上）は、選ぶこと自体で確率の高すぎる組が混ざる（勝者の呪い。予想の約0.8倍）
# そこで毎晩、直近 PCAL_DAYS 日の候補（cands.csv・締切2分前）から
#   券種 × オッズ帯ごとの「実際 ÷ 予想」（全部の組）と、券種ごとの候補だけの「実際 ÷ 予想」を測り、確率に掛ける。
#   的中は少ないので、点数に応じて 1.0 に寄せる（全部: 予想30回分、候補: 予想20回分の重み）。0.3〜1.2 に収める
PCAL_DAYS = 28
PCAL_BANDS = [(1, 5), (5, 10), (10, 20), (20, 30), (30, 50), (50, 100), (100, 1e9)]
PCAL_M_ALL, PCAL_M_PICK = 30.0, 20.0
PCAL_CLIP = (0.3, 1.2)


def _pband(o):
    for lo, hi in PCAL_BANDS:
        if lo <= o < hi:
            return f'{lo}-{int(hi) if hi < 1e8 else ""}'
    return None


def fit_pcal(cands_path, table, days=PCAL_DAYS):
    """{'band': {券種: {帯: {c, h, e}}}, 'pick': {券種: {c, h, e}}}。table は _sel まで入ったもの（_pcal なし）"""
    try:
        rows = read(cands_path)
    except OSError:
        return {}
    dates = sorted({r['date'] for r in rows})[-days:]
    allv = defaultdict(lambda: [0.0, 0.0])
    data = []
    for r in rows:
        if r['date'] not in dates or r.get('snap') != 'C-2':
            continue
        try:
            p, o, ev = float(r['prob']), float(r['odds']), float(r['ev_now'])
        except (TypeError, ValueError, KeyError):
            continue
        if p <= 0 or o <= 1:
            continue
        hit = 1.0 if float(r.get('payoff') or 0) > 0 else 0.0
        b = _pband(o)
        evd = p * round(o * ratio(table, r['bet_type'], 'C-2', o, ev), 1)
        a = allv[(r['bet_type'], b)]
        a[0] += hit
        a[1] += p
        data.append((r['bet_type'], b, p, evd, hit))
    band = {}
    for (bt, b), (h, e) in allv.items():
        c = min(max((h + PCAL_M_ALL) / (e + PCAL_M_ALL), PCAL_CLIP[0]), PCAL_CLIP[1])
        band.setdefault(bt, {})[b] = dict(c=round(c, 4), h=int(h), e=round(e, 1))
    pk = defaultdict(lambda: [0.0, 0.0])
    for bt, b, p, evd, hit in data:
        c = band[bt][b]['c']
        if evd * c >= PICK_FROM:
            pk[bt][0] += hit
            pk[bt][1] += p * c
    pick = {bt: dict(c=round(min(max((h + PCAL_M_PICK) / (e + PCAL_M_PICK), PCAL_CLIP[0]), PCAL_CLIP[1]), 4), h=int(h), e=round(e, 1))
            for bt, (h, e) in pk.items()}
    return dict(band=band, pick=pick)


PICK_FROM = 0.9
PICK_RAMP = (0.85, 0.95)


def pcal(table, bt, odds, ev_d):
    """確率に掛ける補正。ev_d は補正前の確定予想の期待値（確率 × 確定予想オッズ）"""
    pc = (table or {}).get('_pcal') or {}
    if not pc:
        return 1.0
    c = ((pc.get('band') or {}).get(bt) or {}).get(_pband(odds) or '', {}).get('c', 1.0)
    k = ((pc.get('pick') or {}).get(bt) or {}).get('c')
    if k:
        lo, hi = PICK_RAMP
        w = min(max((ev_d * c - lo) / (hi - lo), 0.0), 1.0)
        c *= k ** w
    return c


def ratio(table, bt, snap, odds, ev=None):
    """確定 ÷ 締切前 の予想比（回帰 → 割安に見えた組の補正）"""
    rb = _base_ratio(table, bt, snap, odds, ev)
    sel = ((table or {}).get('_sel') or {}).get(snap, {}).get(bt)
    if sel and ev is not None and ev > 0:
        lo, hi = SEL_RAMP
        w = min(max((ev * rb - lo) / (hi - lo), 0.0), 1.0)
        rb *= sel['k'] ** w
    return rb


def _base_ratio(table, bt, snap, odds, ev=None):
    """確定 ÷ 締切前 の予想比（補正前）。回帰 → 細かい区分 → オッズ帯 → 券種×時点 の順に、データのあるもの。無ければ 1.0"""
    m = (table or {}).get('_model', {}).get(snap)
    if m and ev is not None and ev > 0:
        return model_ratio(m, bt, odds, ev)
    t = (table or {}).get(bt, {}).get(snap)
    if not t:
        return 1.0
    b = band_of(odds) or ''
    evb = '' if ev is None else ('EV1.1以上' if ev >= 1.1 else ('EV0.9-1.1' if ev >= 0.9 else 'EV0.9未満'))
    for key in (f'{b}|{evb}', f'{b}|', '|'):
        if key in t:
            return t[key]['ratio']
    return 1.0


def load_table(path=os.path.join(HERE, 'drift.json')):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f).get('table', {})
    except (OSError, ValueError):
        return {}


def build_ev_cache(data: Path):
    """締切前の各時点の EV（期待値ボードと同じ v105 融合）。出走表が無い日は空"""
    import sys
    sys.path.insert(0, HERE)
    sys.path.insert(0, os.path.dirname(HERE))
    import keirin_engine as E
    import snapshot_ledger as L
    model = E.load_model()
    cache = {}
    for sp in sorted(glob.glob(str(data / '*' / 'odds_snap' / 'snap_*.csv'))):
        date = Path(sp).stem.split('_')[1]
        if not (data / date[:4] / 'odds' / f'odds_{date}.csv').exists():
            continue
        snaps, cards, _, venue, _ = L.load_day(data, date)
        for rid, by_snap in snaps.items():
            if rid not in cards:
                continue
            for snap, rows in by_snap.items():
                res = E.analyze(model, cards[rid], rows, venue.get(rid, ''), {})
                if res.get('ok') and res.get('market_ok'):
                    for t in res['tickets']:
                        cache[(rid, t['type'], t['key'], snap)] = t['ev']
    return cache


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--data', required=True)
    ap.add_argument('--out', default=os.path.join(HERE, 'drift.json'))
    a = ap.parse_args()
    data = Path(a.data)
    ev_cache = build_ev_cache(data)

    def ev_of(rid, bt, key, snap):
        return ev_cache.get((rid, bt, key, snap))
    logs = collect(data, ev_of)
    table = summarize(logs)
    model = fit_model(collect.rows)
    if model:
        table['_model'] = model
    sel = fit_selection(data / 'ledger' / 'cands.csv', table)
    if sel:
        table['_sel'] = sel
    pc = fit_pcal(data / 'ledger' / 'cands.csv', table)
    if pc:
        table['_pcal'] = pc
    n = sum(len(v) for v in logs.values())
    json.dump(dict(note='締切前オッズ → 確定オッズの比。_model = 時点ごとの回帰（券種の定数・log EV・log オッズ）、_sel = 割安に見えた組の補正（直近の実績）、'
                        'それ以外 = 券種 → 時点 → "オッズ帯|割安さ帯" の中央値（回帰が無い時点用）。集計値のみ',
                   pairs=n, table=table), open(a.out, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    print(f'突き合わせた組 {n} / 区分 {sum(len(s) for t in table.values() for s in t.values())}')
    for bt, v in sorted((pc.get('pick') or {}).items()):
        bands = '・'.join(f'{b}倍×{x["c"]:.2f}' for b, x in (pc.get('band') or {}).get(bt, {}).items())
        print(f'  確率の補正 {bt}: 候補 ×{v["c"]:.3f}（的中 {v["h"]} / 予想 {v["e"]}）・オッズ帯 {bands}')
    for snap, d in sorted(sel.items()):
        print(f'  割安に見えた組の補正 {snap}: ' + '・'.join(f'{bt} ×{v["k"]:.3f}（{v["n"]}組）' for bt, v in sorted(d.items())))
    for snap, m in sorted(model.items()):
        ex = '・'.join(f'EV{e}→{model_ratio(m, "2車複", 20.0, e):.2f}' for e in (0.9, 1.1, 1.3, 1.6))
        print(f'  回帰 {snap}: {m["n"]}組（EV0.9以上 {m["n_high"]}）。2車複20倍の確定/締切前: {ex}')
    for bt in TYPES:
        for snap, t in sorted((table.get(bt) or {}).items()):
            if '|' in t:
                print(f'  {bt} {snap}: 確定/締切前 = {t["|"]["ratio"]:.3f}（下がった割合 {t["|"]["down"] * 100:.0f}%、{t["|"]["n"]}組）')


if __name__ == '__main__':
    main()
