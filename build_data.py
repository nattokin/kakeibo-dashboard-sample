#!/usr/bin/env python3
"""元データ（source/）を集計して、ダッシュボードの表示用データ（data/*.csv）を作る。

    python3 build_data.py            # source/ と rules.json から data/ を作る
    python3 build_data.py --check    # 書き込まずに今の data/ と比べ、違えば終了コード1

元データ（列は README を参照）:
  source/meisai/*.csv   家計簿の明細（必須）
  source/balances.csv   口座ごとの残高
  source/salary.csv     給与
  source/trades.csv     投資の買付と売却の記録
  source/invest.csv     投資の口座ごとの評価額
  source/holdings.csv   保有している銘柄の評価額
  source/texts.csv      ページの説明文・凡例の名前
どの取引・口座を何として数えるかは rules.json に書く。明細のほかはなくてもよく、その場合は関係する表やグラフが空になる。

「今日」は実行した日ではなく、明細のいちばん新しい日付とする（同じ元データなら、いつ実行しても同じ結果になる）。
標準ライブラリだけで動く（Python 3.9 以降）。
"""
import argparse
import csv
import datetime as dt
import io
import json
import math
import re
import sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
ORDINARY, LARGE, REST = "普段の生活費", "大きな支出", "その他"
MEISAI_COLS = ["計算対象", "日付", "内容", "金額（円）", "保有金融機関", "大項目", "中項目", "振替"]
ROLES = ["生活資金", "目的別資金", "電子マネーなど", "生活防衛資金", "ポイント", "カード未払", "借入残高"]
# 表示用データのファイルと列（ダッシュボードのページが読む形）
COLS = {
    "salary": ["年", "額面年収", "手取り", "社会保険料", "所得税", "住民税"],
    "monthly": ["年月", "月給"],
    "kakeibo": ["年", "収入", "支出", "目的別資金からの戻し", "投資積立", "生活防衛資金", "目的別資金への積立"],
    "purpose": ["年", "資金", "積立額"],
    "expense": None,  # 年 と rules.json の expense_categories
    "assets": ["日付", "生活資金", "目的別資金", "電子マネーなど", "生活防衛資金", "投資", "投資_NISA", "iDeCo", "ポイント", "カード未払", "借入残高"],
    "minimum": ["区分", "項目", "年額"],
    "pace": ["項目", "今月", "いつも同じ日まで", "前年同じ日まで", "月末見込み", "ひと月の平均"],
    "outlook": ["項目", "値"],
    "loans": ["借入", "残高", "毎月の返済額", "残りの返済回数", "完済の見込み"],
    "large": ["年", "区分", "金額"],
    "fixvar": ["年", "区分", "項目", "金額"],
    "change": ["区分", "項目", "前の12か月", "直近12か月"],
    "invest": ["日付", "元本", "値上がり"],
    "investyear": ["年", "年初の評価額", "積み立てた額", "値上がり", "利回り"],
    "funds": ["分類", "銘柄", "評価額", "取得額"],
    "fundhist": ["日付", "銘柄", "価格"],
    "reserve": ["目的", "年", "金額"],
    "reservesum": ["資金", "対象の支出", "1年の目安", "今年の支出", "今年の積立", "今年の戻し", "残高"],
    "texts": ["キー", "本文"],
}


# ---- 読み込み ----

def read_csv(path, need):
    """CSVを読む。文字コードは UTF-8 か Shift_JIS。need の列がなければ止める"""
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp932")
    reader = csv.DictReader(io.StringIO(text, newline=""))
    lack = [c for c in need if c not in (reader.fieldnames or [])]
    if lack:
        raise SystemExit(f"{path}: 列がありません: {'、'.join(lack)}")
    return list(reader)


def read_optional(path, need):
    return read_csv(path, need) if path.exists() else []


def num(v):
    return int(float(str(v).replace(",", ""))) if v not in ("", None) else 0


def iso(s):
    """2026/12/1 や 2026-12-01 を 2026-12-01 にそろえる"""
    y, m, d = re.split(r"[/-]", s.strip())
    return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"


def ym_add(ym, n):
    k = int(ym[:4]) * 12 + int(ym[5:7]) - 1 + n
    return f"{k // 12:04d}-{k % 12 + 1:02d}"


def load_meisai(folder):
    paths = sorted(folder.glob("**/*.csv"))
    if not paths:
        raise SystemExit(f"{folder} に明細のCSVがありません")
    rows, seen = [], set()
    for p in paths:
        for r in read_csv(p, MEISAI_COLS):
            if r.get("ID"):  # 期間が重なるCSVを置いても二重に数えない
                if r["ID"] in seen:
                    continue
                seen.add(r["ID"])
            day = iso(r["日付"])
            rows.append({"日付": day, "年月": day[:7], "日": day[8:], "年": int(day[:4]), "額": num(r["金額（円）"]), "振替": r["振替"] == "1",
                         "計算対象": r["計算対象"] == "1", "内容": r["内容"], "口座": r["保有金融機関"], "大項目": r["大項目"], "中項目": r["中項目"]})
    return sorted(rows, key=lambda r: r["日付"])


# ---- ルールに沿った分類 ----

def hit(r, conds):
    """最初に当てはまった条件（1つの条件の中は、書いてあるものをすべて満たす）。なければ None"""
    return next((c for c in conds if re.search(c.get("account", ""), r["口座"]) and re.search(c.get("content", ""), r["内容"], re.I)
                 and ("categories" not in c or r["大項目"] in c["categories"])
                 and ("subcategories" not in c or r["中項目"] in c["subcategories"])
                 and abs(r["額"]) >= c.get("min", 0)), None)


def first(r, items):
    return next((it["name"] for it in items if hit(r, it.get("match", [])) is not None), None)


def large_group(r, rules):
    """大きな支出の区分。普段の生活費なら None"""
    if r["大項目"] in rules["large"].get("exclude_categories", []):
        return None
    return first(r, rules["large"]["groups"])


def transfer(r, rules):
    """振替の明細を (種類, 資金の名前, 額) にする。集計に使わない振替なら None"""
    t = rules["transfers"]
    groups = [(kind, "", t.get(kind, [])) for kind in ("投資積立", "ローン返済", "生活防衛資金")]
    groups += [("目的別資金", fund, conds) for fund, conds in t.get("目的別資金", {}).items()]
    for kind, fund, conds in groups:
        c = hit(r, conds)
        if c is not None:  # 積み立てた分がプラスになるように、払った側の口座の明細なら符号を変える
            return kind, fund, -r["額"] if c.get("side") == "出金" else r["額"]
    return None


def split(rows, rules):
    """明細を 収入・支出（ローン返済を含む）・振替 に分ける"""
    income, spend, moves = [], [], []
    for r in rows:
        if r["振替"]:
            t = transfer(r, rules)
            if t is None:
                continue
            r = {**r, "種類": t[0], "資金": t[1], "額": t[2]}
            if t[0] == "ローン返済":
                if r["額"] > 0:
                    spend.append({**r, "ローン": True, "項目": "ローン返済", "大きな支出": None})
            else:
                moves.append(r)
        elif r["計算対象"] and r["額"] > 0:
            income.append(r)
        elif r["計算対象"]:
            r = {**r, "額": -r["額"]}
            spend.append({**r, "ローン": False, "項目": r["大項目"] if r["大項目"] in rules["expense_categories"] else REST, "大きな支出": large_group(r, rules)})
    return income, spend, moves


# ---- 家計の集計 ----

def total(rows, **cond):
    return sum(r["額"] for r in rows if all(r[k] == v for k, v in cond.items()))


def yearly(income, spend, moves, rules, years):
    kakeibo, purpose, expense, large = [], [], [], []
    funds = list(rules["transfers"].get("目的別資金", {}))
    for y in years:
        put = {f: sum(r["額"] for r in moves if r["年"] == y and r["資金"] == f and r["額"] > 0) for f in funds}
        back = -sum(r["額"] for r in moves if r["年"] == y and r["資金"] in put and r["額"] < 0)
        kakeibo.append({"年": y, "収入": total(income, 年=y), "支出": total(spend, 年=y) - back, "目的別資金からの戻し": back,
                        **{k: total(moves, 年=y, 種類=k) for k in ("投資積立", "生活防衛資金")}, "目的別資金への積立": sum(put.values())})
        purpose += [{"年": y, "資金": f, "積立額": v} for f, v in put.items()]
        expense.append({"年": y, **{c: total(spend, 年=y, 項目=c) for c in rules["expense_categories"] + ["ローン返済", REST]}})
        for g in [None] + [g["name"] for g in rules["large"]["groups"]]:
            large.append({"年": y, "区分": g or ORDINARY, "金額": total(spend, 年=y, 大きな支出=g)})
    return {"kakeibo": kakeibo, "purpose": purpose, "expense": expense, "large": large}


def latest_loan_pays(spend):
    """ローンごと（返済を受けた口座ごと）のいちばん新しい返済 {口座: 明細}"""
    last = {}
    for r in spend:
        if r["ローン"]:
            last[r["口座"]] = r
    return last


def minimum(spend, rules, year):
    sums, loans = defaultdict(int), [sum(r["額"] for r in latest_loan_pays(spend).values())]
    loans = [v for v in loans if v]
    for r in spend:
        if r["年"] == year and not r["ローン"]:
            sums[first(r, rules["minimum"]) or REST] += r["額"]
    rows = []
    for it in rules["minimum"]:
        name, v = it["name"], sums[it["name"]]
        if it.get("loan"):
            if not loans:
                continue
            name, v = f"{name}（月{loans[-1]:,}円×12）", loans[-1] * 12
        rows.append({"区分": it["kind"], "項目": name, "年額": v})
    if sums[REST]:
        rows.append({"区分": "必需", "項目": REST, "年額": sums[REST]})
    return sorted(rows, key=lambda r: r["区分"] != "必需")


def outlook(income, spend, moves, rules, today):
    """今月のペースと年間の見込み。
    支出 … 今日までの実績 ＋ 直近12か月（今月を除く）の「同じ日より後」の平均 ＋ 残りの月 × 直近12か月の平均
    収入 … 今日までの実績 ＋ 前年の同じ日より後（賞与の月を反映するため）"""
    cur, day, year = today[:7], today[8:], int(today[:4])
    prev12 = [ym_add(cur, -i) for i in range(1, 13)]
    remain = 12 - int(cur[5:])
    by = defaultdict(int)  # (年月, 項目, 同じ日までか) → 額
    for r in spend:
        by[r["年月"], LARGE if r["大きな支出"] else r["項目"], r["日"] <= day] += r["額"]
    pace = []
    for it in rules["expense_categories"] + ["ローン返済", REST, LARGE]:
        now = by[cur, it, True]
        upto, after = (sum(by[m, it, b] for m in prev12) / 12 for b in (True, False))
        pace.append({"項目": it, "今月": now, "いつも同じ日まで": round(upto), "前年同じ日まで": by[ym_add(cur, -12), it, True],
                     "月末見込み": round(now + after), "ひと月の平均": round(upto + after)})
    pace = [p for p in pace if any(v for k, v in p.items() if k != "項目")]
    tot = lambda k: sum(p[k] for p in pace)

    inc = total(income, 年=year) + sum(r["額"] for r in income if r["年"] == year - 1 and r["日付"][5:] > today[5:])
    exp = total(spend, 年=year) + tot("月末見込み") - tot("今月") + remain * tot("ひと月の平均")
    inv12 = [r for r in moves if r["種類"] == "投資積立" and r["年月"] in prev12]
    inv = total(moves, 年=year, 種類="投資積立") + sum(r["額"] for r in inv12 if r["日"] > day) / 12 + remain * sum(r["額"] for r in inv12) / 12

    big = defaultdict(list)
    for r in spend:
        if r["大きな支出"] and r["年月"] == cur:
            big[r["大きな支出"]].append(r)
    text = "、".join(f"{g} {total(v):,}円（" + (f"{int(v[0]['日付'][5:7])}/{int(v[0]['日'])}" if len(v) == 1 else f"{len(v)}件") + "）"
                    for g, v in sorted(big.items(), key=lambda x: -total(x[1])))
    return pace, {"基準日": today, "今月の大きな支出": text or "なし", "年の黒字見込み": inc - exp, "年の黒字見込み_投資込み": round(inc - exp - inv)}


def payoff(spend, raw_balances, rules):
    """ローンの完済の見込み。ローンごとに 今の残高 ÷ いちばん新しい返済額 を出し、いちばん遅く終わる月をすべての完済とする。
    残高は source/balances.csv の role が「借入残高」の口座のいちばん新しい日の金額で、返済を受けた口座と同じ名前のものを使う。
    戻り値は（outlook に足す値, ローンごとの表）"""
    rows = [r for r in raw_balances if next((a["role"] for a in rules["accounts"] if re.search(a.get("name", ""), r["金融機関"])
                                             and re.search(a.get("type", ""), r["種類"])), None) == "借入残高"]
    if not rows:
        return {}, []
    d = max(iso(r["日付"]) for r in rows)
    left = defaultdict(int)
    for r in rows:
        if iso(r["日付"]) == d:
            left[r["金融機関"]] += -num(r["金額"])
    plans = []
    for name, p in latest_loan_pays(spend).items():
        if left.get(name, 0) > 0:
            n = math.ceil(left[name] / p["額"])
            plans.append((ym_add(p["年月"], n), n, p["額"], name, left[name]))
    if not plans:
        return {}, []
    end, n = max(plans)[:2]
    loans = [{"借入": x[3], "残高": x[4], "毎月の返済額": x[2], "残りの返済回数": x[1], "完済の見込み": x[0]} for x in sorted(plans, key=lambda x: -x[4])]
    return {"毎月の返済額": sum(x[2] for x in plans), "残りの返済回数": n, "完済の見込み": end}, loans


def fixed_costs(spend, rules, years, today):
    """固定費・変動費・特別な支出の年額と、直近12か月・その前の12か月（途中の今月は含めない）"""
    fx, cur = rules["fixed"], today[:7]
    last, prev = ([ym_add(cur, -i) for i in rng] for rng in (range(12, 0, -1), range(24, 12, -1)))

    def key(r):
        if r["ローン"]:
            return "固定費", fx["loan"]
        name = first(r, fx["fixed_items"])
        if name:
            return "固定費", name
        if r["大きな支出"]:
            return "特別な支出", r["大きな支出"]
        return "変動費", first(r, fx["variable_items"]) or REST

    year, a, b = defaultdict(int), defaultdict(int), defaultdict(int)
    for r in spend:
        k = key(r)
        year[r["年"], k] += r["額"]
        if r["年月"] in last:
            a[k] += r["額"]
        elif r["年月"] in prev:
            b[k] += r["額"]
    keys = [("固定費", i["name"]) for i in fx["fixed_items"]] + [("固定費", fx["loan"])] + [("変動費", i["name"]) for i in fx["variable_items"]] \
        + [("変動費", REST)] + [("特別な支出", g["name"]) for g in rules["large"]["groups"]]
    fixvar = [{"年": y, "区分": k[0], "項目": k[1], "金額": year[y, k]} for y in years for k in keys if any(year[z, k] for z in years)]
    change = [{"区分": k[0], "項目": k[1], "前の12か月": b[k], "直近12か月": a[k]} for k in keys if a[k] or b[k]]
    span = lambda s: "〜".join(f"{int(m[:4])}年{int(m[5:])}月" for m in (s[0], s[-1]))
    return fixvar, change, {"直近12か月の期間": span(last), "前の12か月の期間": span(prev)}


def reserves(spend, moves, rules, this, fund_balance):
    """年に数回の支出と、それに備える積立資金"""
    rv = rules.get("reserve")
    if not rv:
        return [], []
    years = range(this - rv["years"] + 1, this + 1)
    cost = defaultdict(int)
    for r in spend:
        if not r["ローン"]:
            cost[first(r, rv["groups"]), r["年"]] += r["額"]
    detail = [{"目的": g["name"], "年": y, "金額": cost[g["name"], y]} for g in rv["groups"] for y in years]
    rows = []
    for f in rv["funds"]:
        s = [sum(cost[g, y] for g in f["groups"]) for y in years]
        flow = [r["額"] for r in moves if r["年"] == this and r["資金"] == f["name"]]
        rows.append({"資金": f["name"], "対象の支出": "、".join(f["groups"]) or "なし", "1年の目安": round(sum(s) / len(s)), "今年の支出": s[-1],
                     "今年の積立": sum(v for v in flow if v > 0), "今年の戻し": -sum(v for v in flow if v < 0), "残高": fund_balance.get(f["name"], "")})
    return detail, rows


# ---- 資産・投資・給与 ----

def balances(rows, invest, rules):
    """残高の日付ごとに、口座を役割にまとめる。資金ごとの最新の残高も返す"""
    by, funds = defaultdict(lambda: defaultdict(int)), defaultdict(lambda: defaultdict(int))
    for r in rows:
        rule = next((a for a in rules["accounts"] if re.search(a.get("name", ""), r["金融機関"]) and re.search(a.get("type", ""), r["種類"])), None)
        if rule is None:
            raise SystemExit(f"rules.json の accounts に当てはまらない口座があります: {r['金融機関']}（{r['種類']}）")
        if rule["role"] not in ROLES + ["集計しない"]:
            raise SystemExit(f"rules.json の accounts の role が正しくありません: {rule['role']}")
        d = iso(r["日付"])
        by[d][rule["role"]] += num(r["金額"])
        if "fund" in rule:
            funds[d][rule["fund"]] += num(r["金額"])
    value = defaultdict(dict)  # (分け方, 年月) → {日付: 評価額}。分け方は iDeCo・投資（iDeCo以外）・NISA（投資のうち）
    for r in invest:
        ideco = r["口座"] in rules.get("ideco_accounts", [])
        kinds = ["iDeCo"] if ideco else ["投資"] + (["NISA"] if r["口座"] in rules.get("nisa_accounts", []) else [])
        for kind in kinds:
            v = value[kind, r["日付"][:7]]
            v[r["日付"]] = v.get(r["日付"], 0) + num(r["評価額"])

    def latest(kind, d):
        v = {k: x for k, x in value[kind, d[:7]].items() if k <= d}
        return v[max(v)] if v else ""
    out = [{"日付": d, **{k: by[d][k] for k in ROLES}, "投資": latest("投資", d), "投資_NISA": latest("NISA", d) if latest("投資", d) != "" else "",
            "iDeCo": latest("iDeCo", d)} for d in sorted(by)]
    return out, funds[max(funds)] if funds else {}


def annual_rate(flows, end, value):
    """入れた時期を考えた1年あたりの利回り（内部収益率、%）。flows: [(日付, 額)]"""
    day = lambda s: dt.date(*map(int, s.split("-")))
    lo, hi = 0.01, 10.0
    for _ in range(100):
        mid = (lo + hi) / 2
        got = sum(a * mid ** ((day(end) - day(d)).days / 365) for d, a in flows)
        lo, hi = (mid, hi) if got < value else (lo, mid)
    return round((lo - 1) * 100, 1)


class Ledger:
    """買付と売却の記録から、銘柄ごとの取得額を出す。売った分は、それまでの平均の取得額で差し引く"""

    def __init__(self, trades):
        self.left = sorted(trades, key=lambda t: (t["日付"], t["取引"] == "売却"))
        self.cost, self.units = defaultdict(float), defaultdict(float)

    def until(self, day):
        """day までの取引を反映して、取得額の合計を返す"""
        while self.left and self.left[0]["日付"] <= day:
            t = self.left.pop(0)
            k, n = (t["口座"], t["銘柄"]), float(t["数量"].replace(",", ""))
            if t["取引"] == "買付":
                self.cost[k] += num(t["金額"])
                self.units[k] += n
            else:
                if n <= 0 or n > self.units[k] + 1e-6:
                    raise SystemExit(f"trades.csv: {t['日付']} の {t['銘柄']} の売却の数量が、持っている数量（{round(self.units[k], 4):,}）と合いません")
                self.cost[k] *= 1 - n / self.units[k]
                self.units[k] -= n
        return round(sum(self.cost.values()))


def load_trades(path):
    rows = [{**t, "日付": iso(t["日付"])} for t in read_optional(path, ["日付", "口座", "銘柄", "取引", "数量", "金額"])]
    for t in rows:
        if t["取引"] not in ("買付", "売却"):
            raise SystemExit(f"{path}: 取引は「買付」か「売却」で書いてください: {t['取引']}")
    return rows


def fund_prices(trades, prices):
    """銘柄ごとの月末の価格（値動きの折れ線に使う）。source/prices.csv があればその月のいちばん新しい値、
    なければ trades.csv の単価（買付の日の基準価額）のその月のいちばん新しい値"""
    src = [(iso(r["日付"]), r["銘柄"], r["価格"]) for r in prices] or [(t["日付"], t["銘柄"], t.get("単価", "")) for t in trades]
    last = {}
    for d, name, v in sorted(src):
        if v not in ("", None):
            last[d[:7], name] = (d, v)
    return [{"日付": d, "銘柄": name, "価格": v} for (_, name), (d, v) in sorted(last.items(), key=lambda x: (x[1][0], x[0][1]))]


def performance(rows, trades):
    """投資の元本（取得額）と値上がり、年ごとの成績、年率"""
    value = defaultdict(int)
    for r in rows:
        value[r["日付"]] += num(r["評価額"])
    if not value or not trades:
        return [], [], {}
    ledger = Ledger(trades)
    cost = {d: ledger.until(d) for d in sorted(value)}
    months = [{"日付": d, "元本": cost[d], "値上がり": value[d] - cost[d]} for d in cost]
    start, end = months[0]["日付"], months[-1]["日付"]
    flows = [(t["日付"], num(t["金額"]) * (1 if t["取引"] == "買付" else -1)) for t in trades if t["日付"] <= end]
    years, prev = [], start
    for y in sorted({d[:4] for d in cost if d > start}):
        e = max(d for d in cost if d[:4] == y)
        put = [(d, a) for d, a in flows if prev < d <= e]
        gain = value[e] - value[prev] - sum(a for _, a in put)
        # 積み立てた額には、その年に入っていた期間の割合で重みを付ける（途中の年は1年あたりに直さない）
        n = int(e[5:7])
        base = value[prev] + sum(a * (n + 1 - int(d[5:7])) / n for d, a in put)
        years.append({"年": y, "年初の評価額": value[prev], "積み立てた額": sum(a for _, a in put), "値上がり": gain, "利回り": round(gain / base * 100, 1) if base else ""})
        prev = e
    info = {"投資の最初の買付": min(t["日付"] for t in trades), "投資の始めてからの年率": annual_rate(flows, end, value[end])}
    if start < end:
        info["投資の年率の始まり"] = start
        info["投資の年率"] = annual_rate([(start, value[start])] + [(d, a) for d, a in flows if d > start], end, value[end])
    return months, years, info


def fund_costs(holdings, trades):
    """保有銘柄の表に、買付の記録から出した取得額を足す"""
    if not holdings or not trades:
        return []
    ledger = Ledger(trades)
    ledger.until("9999-12-31")
    for h in holdings:
        if (h["口座"], h["銘柄"]) not in ledger.cost:
            raise SystemExit(f"holdings.csv の {h['口座']}・{h['銘柄']} の買付が trades.csv にありません（口座と銘柄の名前をそろえてください）")
    return [{**h, "取得額": round(ledger.cost[h["口座"], h["銘柄"]])} for h in holdings]


def salaries(rows):
    by = defaultdict(lambda: defaultdict(int))
    for r in rows:
        y = by[int(r["年月"][:4])]
        for src, dst in (("総支給額", "額面年収"), ("差引支給額", "手取り"), ("社会保険料", "社会保険料"), ("所得税", "所得税"), ("住民税", "住民税")):
            y[dst] += num(r[src])
    monthly = defaultdict(int)
    for r in rows:
        if r["種別"] == "給与":
            monthly[r["年月"]] += num(r["総支給額"])
    return [{"年": y, **by[y]} for y in sorted(by)], [{"年月": m, "月給": monthly[m]} for m in sorted(monthly)]


# ---- まとめ ----

def build(source, rules):
    rows = load_meisai(source / "meisai")
    income, spend, moves = split(rows, rules)
    today = rows[-1]["日付"]
    this = int(today[:4])
    years = [y for y in sorted({r["年"] for r in rows}) if y >= rules["years_from"]]

    invest = [{**r, "日付": iso(r["日付"])} for r in read_optional(source / "invest.csv", ["日付", "口座", "評価額"])]
    trades = load_trades(source / "trades.csv")
    raw_balances = read_optional(source / "balances.csv", ["日付", "金融機関", "種類", "金額"])
    assets, fund_balance = balances(raw_balances, invest, rules)
    salary = read_optional(source / "salary.csv", ["年月", "種別", "総支給額", "差引支給額", "社会保険料", "所得税", "住民税"])

    out = yearly(income, spend, moves, rules, years)
    out["minimum"] = minimum(spend, rules, this)
    out["pace"], look = outlook(income, spend, moves, rules, today)
    more, out["loans"] = payoff(spend, raw_balances, rules)
    look.update(more)
    out["fixvar"], out["change"], more = fixed_costs(spend, rules, years, today)
    look.update(more)
    out["reserve"], out["reservesum"] = reserves(spend, moves, rules, this, fund_balance)
    out["assets"] = assets
    out["invest"], out["investyear"], more = performance(invest, trades)
    look.update(more)
    out["funds"] = fund_costs(read_optional(source / "holdings.csv", ["口座", "分類", "銘柄", "評価額"]), trades)
    out["fundhist"] = fund_prices(trades, read_optional(source / "prices.csv", ["日付", "銘柄", "価格"]))
    out["salary"], out["monthly"] = salaries(salary)
    out["outlook"] = [{"項目": k, "値": v} for k, v in look.items()]
    words = {"今年": str(this), "最初の年": str(years[0]), "基準日": f"{int(today[5:7])}/{int(today[8:])}"}  # 文章の中の {今年} などを置き換える
    out["texts"] = [{"キー": r["キー"], "本文": re.sub(r"\{(.+?)\}", lambda m: words.get(m[1], m[0]), r["本文"])}
                    for r in read_optional(source / "texts.csv", COLS["texts"])]
    return out


def to_csv(cols, rows):
    buf = io.StringIO()
    w = csv.DictWriter(buf, cols, lineterminator="\n", extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue()


def main():
    ap = argparse.ArgumentParser(description="元データを集計して、ダッシュボードの表示用データを作る")
    ap.add_argument("--source", type=Path, default=HERE / "source", help="元データのフォルダ")
    ap.add_argument("--rules", type=Path, default=HERE / "rules.json", help="分け方のルール")
    ap.add_argument("--out", type=Path, default=HERE / "data", help="表示用データの出力先")
    ap.add_argument("--check", action="store_true", help="書き込まずに今の出力と比べ、違えば終了コード1")
    args = ap.parse_args()
    tables = build(args.source, json.loads(args.rules.read_text(encoding="utf-8")))
    changed = []
    for name, cols in COLS.items():
        rows, path = tables[name], args.out / f"{name}.csv"
        want = to_csv(cols or list(rows[0]), rows) if rows else None  # 元データがない表はファイルを作らない
        have = path.read_text(encoding="utf-8") if path.exists() else None
        if want == have:
            continue
        changed.append(name)
        if args.check:
            continue
        if want is None:
            path.unlink()
        else:
            args.out.mkdir(parents=True, exist_ok=True)
            path.write_bytes(want.encode("utf-8"))
    print(("違いあり: " if args.check else "更新: ") + "、".join(changed) if changed else "変更なし")
    return 1 if args.check and changed else 0


if __name__ == "__main__":
    sys.exit(main())
