#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
netkeirin_site.py — 個人閲覧用の「期待値ボード」のデータを作る（私的利用のみ・暗号化して置く）

netkeirin_snapshot.py から呼ばれる。締切15分前・10分前・5分前・2分前に記録したオッズで、
全券種・全組の「当たる確率（v105 融合）・今のオッズ・期待値（EV）・買い基準オッズ」を計算し、
レースごとの JSON を **AES-256-GCM で暗号化**して、このリポジトリの site-data ブランチに置く。
閲覧ページ（live/index.html）は、入力したパスワードでブラウザの中だけで復号して表示する。

  * パスワード: 環境変数 SITE_PASSWORD（GitHub の Secrets）。未設定なら何もしない
  * 鍵: PBKDF2-HMAC-SHA256（20万回）でパスワードから作る。塩は日ごとに作り直す（meta.json に平文で置く）
  * 各ファイル: 先頭12バイトが IV、残りが「zlib 圧縮した JSON」の暗号文＋認証タグ
  * ブランチは毎回1コミットだけに作り直して強制 push する（履歴をためない）
  * ログには件数だけを出す
"""
import base64
import json
import os
import secrets
import subprocess
import zlib
from datetime import datetime
from pathlib import Path

import keirin_collector as KC

ITER = 200_000
SITE_SNAPS = ('C-15', 'C-10', 'C-5', 'C-2')  # 締切の15・10・5・2分前
REC_EV_MIN = 1.00  # 推奨の基準: 確定予想の期待値（1.0を超える見込みがあれば推奨）
LIVE = 'LIVE'  # 締切直前の数分は60秒ごとに更新（記録・台帳には使わず、期待値ボードの表示だけ）


def drift_snap_for(deadline, now):
    """LIVE の下落の学習は、締切までの残りに近い時点のものを使う"""
    m = (deadline - now).total_seconds() / 60
    return 'C-2' if m < 3.5 else 'C-5' if m < 7.5 else 'C-10' if m < 12.5 else 'C-15'
TYPES = ['2車複', 'ワイド', '3連複', '2車単', '3連単']
WIDE_ODDS_MAX = 30.0  # ワイドの推奨は30倍まで（30倍超は確率を高く見積もりすぎ: 25日で予想63回・実際39回）
VALIDATED = {'2車複', 'ワイド'}  # 過去の検証で EV 買いがプラスだった券種（他は参考）


def derive_key(password: str, salt: bytes) -> bytes:
    import hashlib
    return hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, ITER, dklen=32)


def encrypt(key: bytes, obj) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    iv = secrets.token_bytes(12)
    data = zlib.compress(json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8'), 9)
    return iv + AESGCM(key).encrypt(iv, data, None)


def decrypt(key: bytes, blob: bytes):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    return json.loads(zlib.decompress(AESGCM(key).decrypt(blob[:12], blob[12:], None)).decode('utf-8'))


def buy_line(p, ev_min=1.10, drift=None, bt='', snap=''):
    """「今のオッズが何倍以上なら買いか」。確定予想（今のオッズ × 下落の見込み）× 確率 が ev_min になる今のオッズ。
    下落の学習が無ければ ev_min ÷ 確率。今のオッズをどれだけ上げても届かない時は None"""
    import math
    if not p or p <= 0:
        return None
    if not drift:
        return math.ceil(ev_min / p * 10 - 1e-9) / 10

    def ev_d(o):
        e = p * round(o * drift_ratio(drift, bt, snap, o, p * o), 1)
        return e * prob_cal(drift, bt, o, e)
    lo, hi = 1.0, 10000.0
    if ev_d(hi) < ev_min:
        return None
    if ev_d(lo) >= ev_min:
        return lo
    for _ in range(40):  # 今のオッズが上がるほど確定予想の期待値も上がる（学習から）ので二分探索
        mid = math.sqrt(lo * hi)
        lo, hi = (mid, hi) if ev_d(mid) < ev_min else (lo, mid)
    return math.ceil(hi * 10 - 1e-9) / 10


def _more(x):
    return f'{abs(x) * 100:.0f}%{"多い" if x > 0 else "少ない"}'


def nuance_text(p):
    """選手のクセ（analysis/rider_nuance.py の値）→ 選手メモの1行。目立つものだけ"""
    if not p:
        return ''
    out = []
    if 'jr' in p:
        out.append(f'自力宣言で実際に動いた率 {p["jr"][0] * 100:.0f}%（{p["jr"][1]}回）')
    if 'bt' in p and abs(p['bt'][0]) >= 0.02:
        out.append(f'番手で前とワンツー 市場の見込みより{_more(p["bt"][0])}（{p["bt"][1]}回）')
    if 'sg' in p and abs(p['sg'][0]) >= 0.02:
        out.append(f'単騎の3着以内 市場の見込みより{_more(p["sg"][0])}（{p["sg"][1]}回）')
    if 'al' in p and abs(p['al'][0]) >= 0.02:
        out.append(f'3着以内 市場の見込みより{_more(p["al"][0])}（{p["al"][1]}走）')
    if 'fm' in p and abs(p['fm']) >= 0.1:
        out.append(f'最近5走の上がり {abs(p["fm"]):.1f}秒{"速い" if p["fm"] > 0 else "遅い"}（それまでと比べて）')
    return '📊 クセ（参考・期待値には未使用）: ' + '・'.join(out) if out else ''


def lines_of(cards):
    """出走表 → 並び予想 [[車番, ...], ...]（前から順・欠車は除く）と ○分戦"""
    rows = [r for r in cards if str(r.get('absent', 0)) not in ('1', 'True', 'true')]

    def num(x, d=99):
        try:
            return int(float(x))
        except (TypeError, ValueError):
            return d
    groups = {}
    for r in rows:
        li = num(r.get('line'))
        key = li if li != 99 else 100 + num(r.get('car_number'))
        groups.setdefault(key, []).append((num(r.get('line_position'), 1), num(r.get('car_number'))))
    lines = [[c for _, c in sorted(v)] for _, v in sorted(groups.items())]
    if not any(num(r.get('line')) != 99 for r in rows):
        return [], ''
    ltype = next((r.get('line_type') for r in rows if r.get('line_type')), '')
    return lines, ltype


class SiteBuilder:
    def __init__(self, model, password, out_dir, date, cards_cache=None, cards_fn=None, push_fn=None, strategies=None, drift=None, report=None):
        self.drift = drift or {}
        self.birthdays = None  # 選手の生年月日（rider_profile.Birthdays）。占いの表示だけに使い、期待値には使わない
        self.nuance = {}  # 選手ごとのクセ（analysis/rider_nuance.py）。選手メモの参考表示だけ（期待値には効果がなかった）
        self.model = model
        self.out = Path(out_dir)
        self.date = date
        self.cards = cards_cache if cards_cache is not None else {}
        self.cards_fn = cards_fn
        self.push_fn = push_fn
        self.strategies = strategies or []
        self.out.mkdir(parents=True, exist_ok=True)
        meta_p = self.out / 'meta.json'
        meta = None
        if meta_p.exists():
            try:
                meta = json.loads(meta_p.read_text(encoding='utf-8'))
            except ValueError:
                meta = None
        if not meta or meta.get('date') != date:  # 日が変わったら作り直す
            for p in self.out.glob('*'):
                if p.is_file():
                    p.unlink()
            meta = dict(date=date, salt=base64.b64encode(secrets.token_bytes(16)).decode(), iter=ITER, v=1)
            meta_p.write_text(json.dumps(meta), encoding='utf-8')
        self.key = derive_key(password, base64.b64decode(meta['salt']))
        self.index = self._load('index.enc') or dict(date=date, races={})
        self.dirty = False
        self.set_report(report)

    def rec_picks(self, wt, ev_min=REC_EV_MIN, odds_max=100.0, ev_max=2.0, fav_min=0.45, wide_max=WIDE_ODDS_MAX):
        """そのレースの今の推奨（REC4 と同じ条件）: [(券種, 組, 確率, 今のオッズ, 確定予想オッズ, 確定予想の期待値)]"""
        ent = self.index['races'].get(wt) or {}
        fav = str(ent['fav'][0]) if ent.get('fav') and ent['fav'][1] >= fav_min else None
        out = []
        for row in (ent.get('recs') or {}).get('rows', []):
            bt, k, p, od, of, ev = row[:6]
            if ev >= ev_min and od <= (wide_max if bt == 'ワイド' else odds_max) and ev <= ev_max and (not fav or fav in k.split('-')):
                out.append((bt, k, p, od, of, ev))
        return out

    def set_today(self, summary):
        """今日の推奨の成績（締切2分前に推奨した組を、結果が出しだい精算）"""
        if summary and self.index.get('today_recs') != summary:
            self.index['today_recs'] = summary
            self.dirty = True

    def set_report(self, report):
        """毎朝の検証レポート（analysis/daily_report.py）。一覧には要約だけ、全体は report.enc"""
        if report:
            self._save('report.enc', report)
            y = (report.get('yesterday') or {}).get('sum') or {}
            summ = dict(generated=report.get('generated'), last=report.get('last'), n=y.get('n', 0), hits=y.get('hits', 0),
                        roi=y.get('roi'), alerts=len(report.get('alerts') or []))
            if self.index.get('report') != summ:
                self.index['report'] = summ
                self.dirty = True
        self.stats = dict(updates=0, pushes=0, push_failed=0)

    def _load(self, name):
        p = self.out / name
        if not p.exists():
            return None
        try:
            return decrypt(self.key, p.read_bytes())
        except Exception:  # noqa: BLE001  鍵が変わった等
            return None

    def _save(self, name, obj):
        (self.out / name).write_bytes(encrypt(self.key, obj))

    def set_races(self, races):
        """今日のレース一覧 [(nk, 'HH:MM')]"""
        changed = False
        for nk, hhmm in races:
            wt = KC_wt(nk)
            r = self.index['races'].get(wt)
            if r is None:
                import netkeirin_collector as N
                dl = N.deadline_dt(self.date, nk, hhmm)
                self.index['races'][wt] = dict(venue=KC.VENUE_NAMES.get(nk[8:10], nk[8:10]), rn=int(nk[10:12]), start=hhmm,
                                               deadline=f'{dl:%H:%M}' if dl else '', snaps=[], best=None)
                changed = True
            elif hhmm and r.get('start') != hhmm:
                r['start'] = hhmm
                changed = True
        if changed:
            self.dirty = True

    def _cards(self, nk):
        if nk not in self.cards:
            try:
                self.cards[nk] = self.cards_fn(nk) if self.cards_fn else None
            except Exception as e:  # noqa: BLE001
                if type(e).__name__ == 'Blocked':
                    raise
                self.cards[nk] = None
        return self.cards[nk]

    def _luck(self, cards):
        """選手の運気（六星占術・四柱推命）。{車番: [短い表示, 説明, 運気点]}。期待値の計算には入れない"""
        if self.birthdays is None:
            return {}
        try:
            import fortune as F
            from datetime import date as _d
            on = _d(int(self.date[:4]), int(self.date[4:6]), int(self.date[6:8]))
            out = {}
            for r in cards:
                b = F.parse_date(self.birthdays.get(r.get('player_id', '')))
                if b and str(r.get('absent', 0)) not in ('1', 'True', 'true'):
                    f = F.fortune(b, on)
                    out[str(int(r['car_number']))] = [F.short(f), F.text(f), F.score(f)]
            return out
        except Exception:  # noqa: BLE001  占いが作れなくても数値は出す
            return {}

    def on_snapshot(self, nk, snap, start, odds_rows, now, deadline=None):
        import keirin_engine as E
        from datetime import timedelta
        deadline = deadline or (start - timedelta(minutes=5))
        if snap not in SITE_SNAPS and snap != LIVE:
            return None
        dsnap = drift_snap_for(deadline, now) if snap == LIVE else snap
        cards = self._cards(nk)
        if not cards:
            return None
        venue = KC.VENUE_NAMES.get(nk[8:10], '')
        res = E.analyze(self.model, cards, odds_rows, venue, {})
        if not res.get('ok'):
            return None
        wt = KC_wt(nk)
        types = {}
        # ワイドは、3着に誰が入るかで払戻が変わるため、最低〜最高の倍率の幅がある。最高倍率も持っておく
        wmax = {}
        for o in odds_rows:
            if o.get('bet_type') == 'ワイド':
                try:
                    hi = float(o.get('odds_max') or 0)
                except (TypeError, ValueError):
                    hi = 0
                if hi >= 1.0:
                    wmax['-'.join(sorted(str(o['combination']).split('-'), key=int))] = hi
        for t in res.get('tickets', []):
            # 締切後の下落を見込んだ「確定時の予想オッズ」と、それで計算した期待値（下落の学習データが無ければ今のオッズと同じ）
            of = round(t['odds'] * drift_ratio(self.drift, t['type'], dsnap, t['odds'], t['ev']), 1)
            # 確率の補正（過去の実績で、ワイドの人気薄・推奨の候補は確率を高く見積もりがち）。表示も判定も補正後の確率で
            pc = t['prob'] * prob_cal(self.drift, t['type'], t['odds'], t['prob'] * of)
            row = [t['key'], round(pc, 5), t['odds'], round(pc * t['odds'], 3), buy_line(t['prob'], REC_EV_MIN, self.drift, t['type'], dsnap), of, round(pc * of, 3)]
            if t['type'] == 'ワイド' and wmax.get(t['key'], 0) > t['odds']:
                hi = wmax[t['key']]
                hf = round(hi * drift_ratio(self.drift, t['type'], dsnap, hi, t['prob'] * hi), 1)
                row += [hi, hf, round(pc * hf, 3)]  # 最高倍率・その確定予想・その期待値（期待値は「最低〜最高」の幅）
            types.setdefault(t['type'], []).append(row)
        for bt in types:
            types[bt].sort(key=lambda x: -x[6])
        hits = {}
        for bt, rows in (res.get('hit_picks') or {}).items():
            hits[bt] = [[h['key'], round(h['prob'], 4), h['odds']] for h in rows]
        strat = []
        if res.get('market_ok') and self.strategies:
            import snapshot_ledger as L
            for s in self.strategies:
                for t in L.select(s, res['tickets'], res):
                    strat.append([s['id'], s['label'], t['type'], t['key'], t['odds'], round(t['ev'], 3), buy_line(t['prob'], s.get('min', 1.10), self.drift, t['type'], dsnap)])
        groups = self._groups(res, cards, dsnap) if res.get('market_ok') else {}
        riders = []
        for r in sorted(cards, key=lambda x: int(x['car_number'])):
            if str(r.get('absent', 0)) in ('1', 'True', 'true'):
                continue
            riders.append([int(r['car_number']), r.get('player_name', ''), r.get('prefecture', ''), r.get('race_point', ''),
                           r.get('style', ''), r.get('line', '') or r.get('line_order', '')])
        win = {x['num']: round(x['win'], 4) for x in res.get('riders', [])}
        race = self._load(f'{wt}.enc') or dict(id=wt, venue=venue, rn=int(nk[10:12]), start=f'{start:%H:%M}', snaps={})
        race['deadline'] = f'{deadline:%H:%M}'
        race['riders'] = riders
        luck = self._luck(cards)
        if luck:
            race['luck'] = luck
        lines, ltype = lines_of(cards)
        if lines:
            race['lines'] = lines
            race['line_type'] = ltype
        try:
            import reasons
            why = reasons.build(cards, res)
        except Exception:  # noqa: BLE001  説明が作れなくても数値は出す
            why = {}
        for r in cards:
            if str(r.get('absent', 0)) in ('1', 'True', 'true'):
                continue
            t = nuance_text(self.nuance.get(str(r.get('player_id', '')).zfill(6)))
            if t and isinstance(why, dict):
                why.setdefault('riders', {}).setdefault(str(int(r['car_number'])), []).append(t)
        race['snaps'][snap] = dict(at=f'{now:%H:%M:%S}', market_ok=bool(res.get('market_ok')), win=win, types=types,
                                   hits=hits, strat=strat, groups=groups, why=why)
        self._save(f'{wt}.enc', race)
        ent = self.index['races'].setdefault(wt, dict(venue=venue, rn=int(nk[10:12]), start=f'{start:%H:%M}', snaps=[], best=None))
        ent['deadline'] = f'{deadline:%H:%M}'
        if snap not in ent['snaps']:
            ent['snaps'].append(snap)
        best = []
        for bt in TYPES:
            rows = [x for x in types.get(bt, []) if x[1] >= 0.005 and x[2] <= 300]
            if rows:
                best.append([bt, rows[0][0], rows[0][2], rows[0][6], rows[0][5]])
        grp = sum(1 for bt, v in groups.items() for g in v.get('ev', []) if max(g[4], g[11] if len(g) > 11 else 0) >= 1.10)
        evf = {(bt, x[0]): x[6] for bt, rows in types.items() for x in rows}
        # 一覧の「おすすめあり」は、事前登録の該当でも確定予想（下落を見込んだ）期待値1.10以上のものだけ数える
        strat_ok = sum(1 for x in strat if evf.get((x[2], x[3]), 0) >= 1.10)
        ent['best'] = dict(snap=snap, rows=best, strat=strat_ok, grp=grp)
        # 1点買いの推奨候補（メイン掲示板用）: 2車複・ワイドで確定予想の期待値 1.0 以上（表示の基準は画面で決める）
        recs = []
        for bt in sorted(VALIDATED):
            for x in types.get(bt, []):
                if x[6] >= 1.0 and x[1] >= 0.005 and x[2] <= 300:
                    recs.append([bt, x[0], x[1], x[2], x[5], x[6], x[4]] + ([x[7]] if len(x) > 7 else []))
        recs.sort(key=lambda r: -r[5])
        ent['recs'] = dict(snap=snap, at=f'{now:%H:%M:%S}', rows=recs[:12])
        if win:  # 1番人気（融合した1着の確率が最も高い選手）と、その確率（推奨の条件に使う）
            fc = max(win, key=win.get)
            ent['fav'] = [fc, win[fc]]
        self.index['updated'] = f'{now:%Y-%m-%d %H:%M:%S}'
        self.dirty = True
        self.stats['updates'] += 1
        return race

    @staticmethod
    def _lines(cards):
        lines = {}
        for r in cards:
            if str(r.get('absent', 0)) in ('1', 'True', 'true'):
                continue
            single = str(r.get('is_single', '')) in ('1', '1.0', 'True', 'true')
            lid = f's{r["car_number"]}' if single or not r.get('line_order') else str(r.get('line_order'))
            try:
                pos = int(float(r.get('line_position') or 1))
            except ValueError:
                pos = 1
            lines.setdefault(lid, []).append((pos, int(r['car_number'])))
        return [[c for _, c in sorted(v)] for v in lines.values()]

    def _groups(self, res, cards, snap=''):
        """券種ごとの買い目群（流し・フォーメーション・BOX・ライン決着）: 期待値重視（的中率10%以上）と的中率重視（30%以上）"""
        import formations as F
        probs, odds = {}, {}
        for t in res.get('tickets', []):
            probs.setdefault(t['type'], {})[t['key']] = t['prob']
            # 確定時の予想オッズで評価する（締切後の下落を見込む。学習データが無ければ今のオッズ）
            odds.setdefault(t['type'], {})[t['key']] = round(t['odds'] * drift_ratio(self.drift, t['type'], snap, t['odds'], t['ev']), 1)
        if '3連単' not in probs:
            return {}
        dist3 = {tuple(int(x) for x in k.split('-')): p for k, p in probs['3連単'].items()}
        gs = F.build_groups(probs, odds, self._lines(cards), dist3)
        gs = gs + F.combine(gs, probs, odds, dist3)  # 違う形の買い目群の組み合わせ（例: 1→2→345 ＋ 4→5→136）
        out = {}
        for bt in TYPES:
            gb = [g for g in gs if g['type'] == bt]
            if not gb:
                continue

            def core(g):
                ev_r, st = F.realized_ev(g, probs, odds)
                # 展開した各点: [組, 賭け金, 確定予想オッズ, 確率, その点だけの期待値]
                return [g['n'], round(g['p'], 4), round(g['odds'], 2) if g['odds'] else None, round(g['ev'], 3),
                        round(ev_r, 3), [[k, s, odds[bt][k], round(probs[bt].get(k, 0.0), 4), round(probs[bt].get(k, 0.0) * odds[bt][k], 3)]
                                         for k, s in zip(g['keys'], st)]]

            def ranked(p_floor, top):
                """的中率の下限を満たす群を、「切った後」も含めた期待値の高い順に。切り案があれば添える"""
                items = []
                for g in gb:
                    if g['p'] < p_floor:
                        continue
                    pr = F.prune(g, probs, odds, p_floor, dist3)
                    if pr and pr['ev'] <= g['ev'] + 0.005:
                        pr = None
                    items.append((max(g['ev'], pr['ev'] if pr else 0), g, pr))
                items.sort(key=lambda x: (-x[0], x[1]['n']))
                out_rows, seen = [], set()
                for _, g, pr in items:
                    sig = frozenset(pr['keys'] if pr else g['keys'])
                    if sig in seen:  # 切った結果が同じ買い目になる群は1つだけ
                        continue
                    seen.add(sig)
                    out_rows.append([g['label']] + core(g) + ([pr['cut']] + core(pr) if pr else []))
                    if len(out_rows) >= top:
                        break
                return out_rows
            out[bt] = dict(ev=ranked(0.10, 6), hit=ranked(0.30, 4))
        return out

    def flush(self, force=False):
        """index を書き出して push（変更がある時だけ）"""
        if not (self.dirty or force):
            return False
        self._save('index.enc', self.index)
        self.dirty = False
        if self.push_fn:
            try:
                self.push_fn(self.out)
                self.stats['pushes'] += 1
            except Exception as e:  # noqa: BLE001
                self.stats['push_failed'] += 1
                print(f'  ! 期待値ボードの更新に失敗 {type(e).__name__}')
        return True

    def summary(self):
        s = self.stats
        return f'期待値ボード: 更新 {s["updates"]}件 / 公開 {s["pushes"]}回（失敗 {s["push_failed"]}）'


def prob_cal(table, bt, odds, ev_d):
    """確率に掛ける補正（analysis/odds_drift.py の _pcal）。学習が無ければ 1.0"""
    if not table or '_pcal' not in table:
        return 1.0
    import os
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'analysis'))
    import odds_drift as D
    return D.pcal(table, bt, odds, ev_d)


def drift_ratio(table, bt, snap, odds, ev=None):
    if not table:
        return 1.0
    import os
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'analysis'))
    import odds_drift as D
    return D.ratio(table, bt, snap, odds, ev)


def KC_wt(nk):
    """netkeirin 形式 YYYYMMDDVVRR → WINTICKET 形式 RRVVYYYYMMDD"""
    return nk[10:12] + nk[8:10] + nk[:8]


def git_push_fn(branch='site-data', remote='origin'):
    """out_dir の中身だけを1コミットにして branch に強制 push する関数を返す（GitHub Actions 用）"""
    def push(out_dir):
        d = str(out_dir)
        run = lambda *a: subprocess.run(['git', *a], cwd=d, check=True, capture_output=True, text=True)
        if not os.path.isdir(os.path.join(d, '.git')):
            run('init', '-q')
            url = subprocess.run(['git', 'remote', 'get-url', remote], check=True, capture_output=True, text=True).stdout.strip()
            run('remote', 'add', remote, url)
            hdr = subprocess.run(['git', 'config', '--get-all', 'http.https://github.com/.extraheader'],
                                 capture_output=True, text=True).stdout.strip()
            if hdr:
                run('config', 'http.https://github.com/.extraheader', hdr)
            run('config', 'user.name', 'github-actions[bot]')
            run('config', 'user.email', '41898282+github-actions[bot]@users.noreply.github.com')
        run('checkout', '-q', '--orphan', f'tmp{datetime.now():%H%M%S%f}')
        run('add', '-A')
        run('commit', '-q', '-m', 'site data', '--allow-empty')
        run('push', '-q', '-f', remote, f'HEAD:refs/heads/{branch}')
    return push


def restore_from_branch(out_dir, branch='site-data', remote='origin'):
    """前の時間帯のデータを site-data ブランチから復元する（同じ日の続き）"""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(['git', 'fetch', '-q', '--depth=1', remote, branch], capture_output=True, text=True)
    if r.returncode != 0:
        return False
    files = subprocess.run(['git', 'ls-tree', '--name-only', 'FETCH_HEAD'], capture_output=True, text=True).stdout.split()
    for name in files:
        blob = subprocess.run(['git', 'show', f'FETCH_HEAD:{name}'], capture_output=True).stdout
        (out / name).write_bytes(blob)
    return True
