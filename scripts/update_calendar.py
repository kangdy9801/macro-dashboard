"""경제 일정(data/calendar.json)의 '결과'와 '이전' 값을 자동으로 채웁니다. (GitHub Actions에서 실행)

- 공식 발표 일정은 scripts/update_schedule.py가 우선 추가하며 미지원 일정은 수동 관리합니다.
- 이 스크립트는 발표 시간이 지난 일정 중 '결과'가 비어 있는 칸만 채웁니다.
  손으로 넣은 값은 절대 덮어쓰지 않습니다.
- 결과가 채워지면, 같은 지표의 다음 일정 '이전' 칸도 비어 있을 때 채웁니다.

데이터 출처
- 미국: FRED (세인트루이스 연은) — 인증키 없이 사용
    CPI  : 전년비 = 계절조정 전 CPIAUCNS(전체)·CPILFENS(근원)·CPIENGNS(에너지)
           전월비 = 계절조정 CPIAUCSL(전체)·CPILFESL(근원)·CPIENGSL(에너지)  (BLS 발표 방식과 같음)
    PCE  : PCEPI(전체), PCEPILFE(근원) → 전년비·전월비
    PCE  : (소득·지출) PI(개인소득), PCE(개인지출, 명목) → 전월비
    고용 : PAYEMS(비농업 일자리, 전월 대비 증감), UNRATE(실업률), CES0500000003(평균 시급 → 전월비·전년비)
    소매 : RSAFS(전체)에서 RSMVPD(자동차·부품)·RSGASS(주유소)·RSBMGESD(건축자재)·RSFSDP(외식)를 빼서
           '자동차·주유소 제외'와 '통제그룹'을 계산 → 전월비. 항목별 기여도(drivers)도 함께 저장
    GDP  : A191RL1Q225SBEA(실질 GDP), DPCERL1Q225SBEA(실질 개인소비) — 전기비 연율 %, 기간은 '2026-Q3' 형식
    금리 : DFEDTARU(연방기금금리 목표 상단)
- 수정치(revisions): 발표 뒤 10일 안에, 지난 1~2개월 값이 처음 기록과 달라졌으면 {기간, 항목, 전, 후}로 남김
  (고용·소매는 2개월, PCE는 1개월). 화면의 '이전 수치와 수정치' 점검에 쓰입니다.
- 한국: 한국은행 ECOS Open API — 환경변수 ECOS_API_KEY 필요 (없으면 건너뜀)
    기준금리 : 722Y001 / 0101000
    CPI      : 901Y009 (총지수) · 901Y010 (식료품 및 에너지 제외, 에너지) → 전년동월비·전월비 %
    고용     : '경제활동인구' 통계표의 취업자(전년 같은 달 대비 증감)·실업률
- 미국 예상치: Forex Factory 주간 JSON으로 자동 수집한 예상치만 발표 전 갱신, 변경 이력 저장. 수동 예상치는 보호합니다.
"""
import csv
import datetime as dt
import html as htmllib
import io
import json
import os
import re
import time

import requests

HERE = os.path.dirname(__file__)
CAL = os.path.join(HERE, "..", "data", "calendar.json")
KST = dt.timezone(dt.timedelta(hours=9))
HEADERS = {"User-Agent": "Mozilla/5.0 (macro-dashboard; GitHub Actions)"}
FRED_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}&cosd={start}"
ECOS_URL = "https://ecos.bok.or.kr/api"
FF_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
WAIT_AFTER_RELEASE = dt.timedelta(minutes=30)  # 발표 직후 데이터가 올라올 시간
REVISION_WINDOW = dt.timedelta(days=10)  # 이 기간 안에서만 수정치를 계산 (FRED는 늘 최신 수정본이라)


# ── 공통 ──────────────────────────────────────────────
def get(url, tries=3, timeout=40, **kw):
    last = None
    for i in range(tries):
        try:
            r = requests.get(url, timeout=timeout, headers=HEADERS, **kw)
            r.raise_for_status()
            return r
        except Exception as e:  # 네트워크가 잠깐 끊겨도 다시 시도
            last = e
            time.sleep(3 * (i + 1))
    raise last


def release_time(ev):
    return dt.datetime.fromisoformat(ev["release_kst"]).replace(tzinfo=KST)


def month_add(period, n):
    """'2026-09' 에 n달을 더합니다."""
    y, m = map(int, period.split("-"))
    m += n
    y += (m - 1) // 12
    m = (m - 1) % 12 + 1
    return f"{y:04d}-{m:02d}"


def period_add(period, n):
    """'2026-09' 은 달, '2026-Q3' 은 분기 단위로 n 만큼 옮깁니다."""
    if "-Q" in period:
        y, q = period.split("-Q")
        q = int(q) + n
        y = int(y) + (q - 1) // 4
        q = (q - 1) % 4 + 1
        return f"{y:04d}-Q{q}"
    return month_add(period, n)


def yoy(series, period):
    """월별 지수 → 전년 같은 달 대비 % (소수 첫째 자리)."""
    now, before = series.get(period), series.get(month_add(period, -12))
    if now is None or not before:
        return None
    return round((now / before - 1) * 100, 1)


def mom(series, period):
    """월별 지수 → 전월 대비 % (소수 첫째 자리)."""
    now, before = series.get(period), series.get(month_add(period, -1))
    if now is None or not before:
        return None
    return round((now / before - 1) * 100, 1)


def rates(nsa, sa, period, prefix=""):
    """전년비(nsa)·전월비(sa) 두 값을 {prefix+'yoy', prefix+'mom'} 으로."""
    return {prefix + "yoy": yoy(nsa, period), prefix + "mom": mom(sa, period)}


def first_on_or_after(daily, iso_date):
    """날짜별 값에서 iso_date 이후 첫 값."""
    for d in sorted(daily):
        if d >= iso_date:
            return daily[d]
    return None


# ── 미국: FRED ────────────────────────────────────────
_fred_cache = {}


def fred(sid, start="2024-01-01"):
    """FRED CSV → {날짜: 값}. 월별 지표는 '2026-09-01' 같은 날짜를 '2026-09'로 줄여서 돌려줍니다."""
    if sid in _fred_cache:
        return _fred_cache[sid]
    out = {}
    try:
        text = get(FRED_URL.format(sid=sid, start=start)).text
        rows = list(csv.reader(io.StringIO(text)))
        for row in rows[1:]:
            if len(row) < 2:
                continue
            try:
                out[row[0]] = float(row[1])
            except ValueError:
                pass  # '.' 같은 빈 값
        print(f"[fred] {sid}: {len(out)}개")
    except Exception as e:
        print(f"[fred] {sid}: 실패 {e}")
    _fred_cache[sid] = out
    return out


def monthly(daily):
    return {d[:7]: v for d, v in daily.items()}


def quarterly(daily):
    """'2026-07-01' → '2026-Q3'"""
    return {f"{d[:4]}-Q{(int(d[5:7]) - 1) // 3 + 1}": v for d, v in daily.items()}


# 소매판매 세부 항목 (FRED 코드). 전체에서 이 네 가지를 빼면 '통제그룹'
RETAIL_PARTS = [("자동차·부품", "RSMVPD"), ("주유소", "RSGASS"), ("건축자재", "RSBMGESD"), ("외식", "RSFSDP")]


def retail_levels():
    return monthly(fred("RSAFS")), {name: monthly(fred(sid)) for name, sid in RETAIL_PARTS}


def retail_values(p):
    total, parts = retail_levels()

    def level(per, drop):
        if per not in total:
            return None
        v = total[per]
        for name in drop:
            x = parts[name].get(per)
            if x is None:
                return None
            v -= x
        return v

    def change(drop):
        a, b = level(p, drop), level(month_add(p, -1), drop)
        return round((a / b - 1) * 100, 1) if a is not None and b else None

    return {"mom": change([]), "exautogas_mom": change(["자동차·부품", "주유소"]),
            "control_mom": change([name for name, _ in RETAIL_PARTS])}


def retail_drivers(p):
    """전체 증감을 항목별 기여도(%p)로 나눔. 크게 움직인 순서."""
    total, parts = retail_levels()
    prev = month_add(p, -1)
    if p not in total or prev not in total or not total[prev]:
        return None
    out, rest_now, rest_prev = [], total[p], total[prev]
    for name, _ in RETAIL_PARTS:
        a, b = parts[name].get(p), parts[name].get(prev)
        if a is None or b is None:
            return None
        out.append({"label": name, "pp": round((a - b) / total[prev] * 100, 2)})
        rest_now, rest_prev = rest_now - a, rest_prev - b
    out.append({"label": "그 밖의 소매(통제그룹)", "pp": round((rest_now - rest_prev) / total[prev] * 100, 2)})
    return sorted(out, key=lambda d: -abs(d["pp"]))


def us_values(series_id, ev):
    """미국 지표 결과값 {metric_key: 값}. 아직 없으면 빈 dict."""
    p = ev.get("period")
    if series_id == "us_cpi":
        m = lambda sid: monthly(fred(sid))
        return {**rates(m("CPIAUCNS"), m("CPIAUCSL"), p),
                **rates(m("CPILFENS"), m("CPILFESL"), p, "core_"),
                **rates(m("CPIENGNS"), m("CPIENGSL"), p, "energy_")}
    if series_id == "us_pce":
        pce, core = monthly(fred("PCEPI")), monthly(fred("PCEPILFE"))  # PCE는 계절조정 지수 하나로 둘 다 계산
        income, spending = monthly(fred("PI")), monthly(fred("PCE"))
        return {**rates(pce, pce, p), **rates(core, core, p, "core_"),
                "income_mom": mom(income, p), "spending_mom": mom(spending, p)}
    if series_id == "us_jobs":
        pay, ur, ahe = monthly(fred("PAYEMS")), monthly(fred("UNRATE")), monthly(fred("CES0500000003"))
        prev = pay.get(month_add(p, -1))
        nfp = round((pay[p] - prev) / 10, 1) if p in pay and prev is not None else None  # 천 명 → 만 명
        return {"nfp": nfp, "ur": ur.get(p), "ahe_mom": mom(ahe, p), "ahe_yoy": yoy(ahe, p)}
    if series_id == "us_retail":
        return retail_values(p)
    if series_id == "us_gdp":
        gdp, cons = quarterly(fred("A191RL1Q225SBEA")), quarterly(fred("DPCERL1Q225SBEA"))
        return {"gdp": gdp.get(p), "consumption": cons.get(p)}
    if series_id == "us_rate":
        # 한국 시간 발표일 = 미국 결정일 다음 날 = 새 금리가 적용되는 날
        effective = release_time(ev).date().isoformat()
        rate = first_on_or_after(fred("DFEDTARU", start="2025-01-01"), effective)
        if rate is None:
            # FRED는 하루쯤 늦게 올라오므로, 그 전에는 연준 보도자료에서 바로 읽음
            rate = fed_statement_rate(ev)
        return {"rate": rate}
    return {}


FED_STATEMENT_URL = "https://www.federalreserve.gov/newsevents/pressreleases/monetary{day}a.htm"
_FED_RANGE = re.compile(
    # '... rate at 4 to 4-1/4 percent', '... rate by 1/4 percentage point to 4 to 4-1/4 percent' 등
    # 중간 표현이 조금 달라도 '숫자 to 숫자 percent'만 찾으면 되도록 넉넉하게
    r"target range for the federal funds rate\b.{0,120}?(?<![\d/])([\d][\d/\-]*)\s+to\s+([\d][\d/\-]*)\s+percent(?!age)", re.I)


def fed_fraction(text):
    """연준 표기 '4-1/4' → 4.25, '4' → 4.0, '1/4' → 0.25"""
    whole, frac = text, ""
    if "/" in text:
        whole, _, frac = text.rpartition("-") if "-" in text else ("", "", text)
    val = float(whole) if whole else 0.0
    if frac:
        a, b = frac.split("/")
        val += int(a) / int(b)
    return round(val, 4)


FED_HEADERS = {  # 연준 사이트는 봇처럼 보이는 요청을 막을 때가 있어 브라우저처럼 요청
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
_UNICODE_FRACTIONS = {"\u00bc": "-1/4", "\u00bd": "-1/2", "\u00be": "-3/4", "\u215b": "-1/8", "\u215c": "-3/8", "\u215d": "-5/8", "\u215e": "-7/8"}


def fed_rate_from_text(html):
    """보도자료 HTML에서 목표 범위 상단 금리를 찾음. 못 찾으면 None."""
    text = htmllib.unescape(re.sub(r"<[^>]+>", " ", html))  # &nbsp; &#8209; 같은 문자 코드도 풀기
    text = re.sub(r"[\u2010-\u2015\u2212]", "-", text)  # 여러 종류의 하이픈·대시 → '-'
    for ch, rep in _UNICODE_FRACTIONS.items():  # '4¼' → '4-1/4'
        text = text.replace(ch, rep)
    text = re.sub(r"\s+", " ", text.replace("\u00a0", " "))
    m = _FED_RANGE.search(text)
    if not m:
        return None
    try:
        return fed_fraction(m.group(2).lstrip("-") or "0")
    except (ValueError, ZeroDivisionError):
        return None


def fed_statement_rate(ev):
    """FOMC 성명서(미국 결정일 오후 2시 발표)에서 금리 상단을 바로 읽음."""
    us_day = (release_time(ev) - dt.timedelta(hours=14)).date()  # 한국 03~04시 → 미국 전날 오후 2시
    url = FED_STATEMENT_URL.format(day=us_day.strftime("%Y%m%d"))
    try:
        r = requests.get(url, timeout=40, headers=FED_HEADERS)
    except Exception as e:
        print(f"::warning::[fed] {ev['id']}: 보도자료 접속 실패 {e}")
        return None
    if r.status_code != 200:
        print(f"::warning::[fed] {ev['id']}: 보도자료 응답 {r.status_code} ({url})")
        return None
    rate = fed_rate_from_text(r.text)
    if rate is None:
        i = r.text.find("target range")
        print(f"::warning::[fed] {ev['id']}: 보도자료에서 금리 문장을 못 찾음 ({len(r.text)}자, 주변: {r.text[max(i, 0):max(i, 0) + 200]!r})")
    else:
        print(f"[fed] {ev['id']}: 보도자료에서 금리 상단 {rate}")
    return rate


# ── 한국: ECOS ────────────────────────────────────────
def ecos_key():
    return os.environ.get("ECOS_API_KEY", "").strip()


_ecos_cache = {}


def ecos_rows(path):
    """ECOS API 한 번 부르기. path 예: 'StatisticSearch/{key}/json/kr/1/100/722Y001/D/20260101/20261231/0101000'"""
    if path in _ecos_cache:
        return _ecos_cache[path]
    rows = []
    try:
        j = get(f"{ECOS_URL}/{path}").json()
        block = next((v for v in j.values() if isinstance(v, dict) and "row" in v), None)
        if block:
            rows = block["row"]
        else:
            res = j.get("RESULT") or {}
            print(f"[ecos] {path.split('/')[0]} 응답 없음: {res.get('MESSAGE', j)}")
    except Exception as e:
        print(f"[ecos] 실패 {e}")
    _ecos_cache[path] = rows
    return rows


def ecos_series(stat, cycle, item, start, end):
    """{기간: 값}. 월별은 '2026-09', 일별은 '2026-09-01'."""
    key = ecos_key()
    rows = ecos_rows(f"StatisticSearch/{key}/json/kr/1/1000/{stat}/{cycle}/{start}/{end}/{item}")
    out = {}
    for r in rows:
        t, v = str(r.get("TIME", "")), r.get("DATA_VALUE")
        try:
            v = float(str(v).replace(",", ""))
        except (TypeError, ValueError):
            continue
        if cycle == "M" and len(t) == 6:
            out[f"{t[:4]}-{t[4:]}"] = v
        elif cycle == "D" and len(t) == 8:
            out[f"{t[:4]}-{t[4:6]}-{t[6:]}"] = v
    return out


def norm(s):
    return re.sub(r"[\s·ㆍ()]", "", str(s or ""))


def ecos_find_item(stat, want, exact=False):
    """통계표 안에서 이름으로 항목 코드를 찾습니다. 찾은 이름은 로그에 남겨 확인할 수 있게 합니다."""
    rows = ecos_rows(f"StatisticItemList/{ecos_key()}/json/kr/1/500/{stat}")
    w = norm(want)
    for r in rows:
        name = norm(r.get("ITEM_NAME"))
        if (name == w) if exact else (w in name):
            if r.get("CYCLE") in (None, "", "M"):
                print(f"[ecos] {stat} '{want}' → {r.get('ITEM_CODE')} ({r.get('ITEM_NAME')})")
                return r.get("ITEM_CODE")
    return None


def ecos_find_table(want):
    rows = ecos_rows(f"StatisticTableList/{ecos_key()}/json/kr/1/2000")
    w = norm(want)
    for r in rows:
        if w in norm(r.get("STAT_NAME")) and r.get("CYCLE") == "M":
            print(f"[ecos] 통계표 '{want}' → {r.get('STAT_CODE')} ({r.get('STAT_NAME')})")
            return r.get("STAT_CODE")
    return None


_kr_energy = None


def kr_energy_code():
    """CPI '에너지' 항목 (통계표, 코드). 특수분류 901Y010 에서 먼저 찾고, 없으면 다른 소비자물가 통계표를 뒤집니다."""
    global _kr_energy
    if _kr_energy is None:
        _kr_energy = (None, None)
        code = ecos_find_item("901Y010", "에너지", exact=True)
        if code:
            _kr_energy = ("901Y010", code)
        else:
            for r in ecos_rows(f"StatisticTableList/{ecos_key()}/json/kr/1/2000"):
                stat = r.get("STAT_CODE")
                if r.get("CYCLE") == "M" and "소비자물가지수" in norm(r.get("STAT_NAME")) and stat != "901Y010":
                    code = ecos_find_item(stat, "에너지", exact=True)
                    if code:
                        _kr_energy = (stat, code)
                        break
        if not _kr_energy[0]:
            print("[ecos] CPI '에너지' 항목을 못 찾았어요 (에너지 칸은 손으로 넣어 주세요)")
    return _kr_energy


_kr_jobs_codes = None


def kr_jobs_codes():
    """경제활동인구 통계표에서 취업자·실업률 항목 코드를 찾습니다. (처음 한 번만)"""
    global _kr_jobs_codes
    if _kr_jobs_codes is None:
        stat = "901Y027"
        emp = ecos_find_item(stat, "취업자", exact=True)
        if not emp:
            stat = ecos_find_table("경제활동인구") or stat
            emp = ecos_find_item(stat, "취업자", exact=True)
        ur = ecos_find_item(stat, "실업률", exact=True)
        _kr_jobs_codes = (stat, emp, ur)
    return _kr_jobs_codes


def kr_values(series_id, ev):
    if not ecos_key():
        return {}
    p = ev.get("period")
    if series_id == "kr_rate":
        day = release_time(ev).date()
        daily = ecos_series("722Y001", "D", "0101000", (day - dt.timedelta(days=40)).strftime("%Y%m%d"),
                            (day + dt.timedelta(days=10)).strftime("%Y%m%d"))
        return {"rate": first_on_or_after(daily, day.isoformat())}
    start, end = month_add(p, -13).replace("-", ""), p.replace("-", "")
    if series_id == "kr_cpi":
        total = ecos_series("901Y009", "M", "0", start, end)
        core_code = ecos_find_item("901Y010", "식료품 및 에너지제외")
        core = ecos_series("901Y010", "M", core_code, start, end) if core_code else {}
        e_stat, e_code = kr_energy_code()
        energy = ecos_series(e_stat, "M", e_code, start, end) if e_code else {}
        # 한국 발표는 전월비도 계절조정 전 지수로 계산
        return {**rates(total, total, p), **rates(core, core, p, "core_"), **rates(energy, energy, p, "energy_")}
    if series_id == "kr_jobs":
        stat, emp_code, ur_code = kr_jobs_codes()
        out = {}
        if emp_code:
            emp = ecos_series(stat, "M", emp_code, start, end)  # 천 명
            if p in emp and month_add(p, -12) in emp:
                out["emp"] = round((emp[p] - emp[month_add(p, -12)]) / 10, 1)  # 만 명
        if ur_code:
            out["ur"] = ecos_series(stat, "M", ur_code, start, end).get(p)
        return out
    return {}


# ── 미국 예상치: Forex Factory 이번 주 일정 ─────────────
FF_MAP = [  # (제목 정규식, series, metric)
    (r"^CPI y/y$", "us_cpi", "yoy"),
    (r"^CPI m/m$", "us_cpi", "mom"),
    (r"^Core CPI y/y$", "us_cpi", "core_yoy"),
    (r"^Core CPI m/m$", "us_cpi", "core_mom"),
    (r"^PCE Price Index y/y$", "us_pce", "yoy"),
    (r"^PCE Price Index m/m$", "us_pce", "mom"),
    (r"^Core PCE Price Index y/y$", "us_pce", "core_yoy"),
    (r"^Core PCE Price Index m/m$", "us_pce", "core_mom"),
    (r"^Non-Farm Employment Change$", "us_jobs", "nfp"),
    (r"^Unemployment Rate$", "us_jobs", "ur"),
    (r"^Federal Funds Rate$", "us_rate", "rate"),
    (r"^Average Hourly Earnings m/m$", "us_jobs", "ahe_mom"),
    (r"^Retail Sales m/m$", "us_retail", "mom"),
    (r"^Personal Income m/m$", "us_pce", "income_mom"),
    (r"^Personal Spending m/m$", "us_pce", "spending_mom"),
    (r"^(Advance|Prelim|Final) GDP q/q$", "us_gdp", "gdp"),
]


def ff_number(text, metric):
    s = str(text or "").strip().replace(",", "")
    m = re.match(r"^(-?\d+(?:\.\d+)?)\s*([KkMm%]?)", s)
    if not m:
        return None
    v, unit = float(m.group(1)), m.group(2).upper()
    if metric == "nfp":  # '56K' → 5.6만 명
        v = v * 1000 if unit == "M" else v
        return round(v / 10, 1)
    return v


def fill_ff_forecasts(events, now=None, history_path=None):
    """Refresh only automatically sourced, pre-release forecasts.

    Pre-existing manually entered forecasts are left untouched. An append-only
    snapshot history records initial automatic values and any subsequent changes.
    """
    now = now or dt.datetime.now(KST)
    history_path = history_path or os.path.join(HERE, "..", "data", "forecast_history.json")
    try:
        items = get(FF_URL, tries=2).json()
        if not isinstance(items, list):
            raise ValueError("unexpected Forex Factory response")
    except Exception as e:
        print(f"::warning::[ff] 예상치를 못 받았어요: {e}")
        return 0
    snapshots = []
    n = 0
    for it in items:
        if it.get("country") != "USD" or not it.get("forecast"):
            continue
        for pat, sid, key in FF_MAP:
            if not re.match(pat, str(it.get("title", "")).strip(), re.I):
                continue
            try:
                when = dt.datetime.fromisoformat(it["date"])
                if when.tzinfo is None:
                    continue  # unzoned dates cannot be safely matched
                when = when.astimezone(KST)
            except (ValueError, TypeError):
                continue
            if when <= now:  # never update forecasts after the release
                continue
            for ev in events:
                if ev["series"] != sid or abs(release_time(ev) - when) > dt.timedelta(hours=3):
                    continue
                for v in ev["values"]:
                    if v["key"] != key:
                        continue
                    if v.get("forecast") is not None and v.get("forecast_source") != "Forex Factory":
                        continue  # preserve manually curated data
                    val = ff_number(it["forecast"], key)
                    if val is None or not (-10000 <= val <= 10000):
                        continue
                    if v.get("forecast") == val:
                        continue
                    old = v.get("forecast")
                    v["forecast"] = val
                    v["forecast_source"] = "Forex Factory"
                    v["forecast_as_of"] = now.isoformat(timespec="minutes")
                    snapshots.append({"observed_at": now.isoformat(timespec="minutes"),
                                      "event_id": ev["id"], "metric": key,
                                      "previous_forecast": old, "forecast": val,
                                      "source": "Forex Factory", "release_kst": ev["release_kst"]})
                    n += 1
                    print(f"[ff] {ev['id']} {key} 예상치 {old} → {val}")
    if snapshots:
        history = json.load(open(history_path, encoding="utf-8")) if os.path.exists(history_path) else []
        with open(history_path, "w", encoding="utf-8") as f:
            json.dump(history + snapshots, f, ensure_ascii=False, indent=2)
            f.write("\n")
    return n


# ── 수정치·세부 항목 ────────────────────────────────────
# (지표, 몇 달 전까지, 볼 항목)
REVISE = {
    "us_jobs": (2, ["nfp"]),
    "us_retail": (2, ["mom", "control_mom"]),
    "us_pce": (1, ["yoy", "core_yoy", "income_mom", "spending_mom"]),
}


def is_later_estimate(ev):
    """GDP 잠정치·확정치: '이전'이 같은 분기의 앞선 추정치."""
    return ev.get("estimate") not in (None, "속보치")


def known_value(evs, upto, per, key):
    """upto 일정 전까지 기록된 per 기간 key 의 마지막 값 (첫 발표 → 다음 일정의 '이전' → 수정 기록 순)."""
    val = None
    for e in evs:
        if e is upto:
            break
        v = next((x for x in e["values"] if x["key"] == key), {})
        if e.get("period") == per and v.get("actual") is not None:
            val = v["actual"]
        if e.get("period") and not is_later_estimate(e) and period_add(e["period"], -1) == per \
                and v.get("previous") is not None:
            val = v["previous"]
        for r in e.get("revisions") or []:
            if r.get("period") == per and r.get("key") == key:
                val = r["to"]
    return val


def fill_revisions(events, now):
    n = 0
    for sid, (depth, keys) in REVISE.items():
        evs = sorted((e for e in events if e["series"] == sid), key=release_time)
        for ev in evs:
            t = release_time(ev)
            if "revisions" in ev or not ev.get("period") or not (t + WAIT_AFTER_RELEASE <= now <= t + REVISION_WINDOW):
                continue
            own = us_values(sid, ev)
            if all(own.get(k) is None for k in keys):
                continue  # FRED에 아직 이번 발표가 안 올라옴 → 다음 실행에서
            revs = []
            for k in range(1, depth + 1):
                per = period_add(ev["period"], -k)
                fresh = us_values(sid, dict(ev, period=per))
                for key in keys:
                    old, new = known_value(evs, ev, per, key), fresh.get(key)
                    if old is not None and new is not None and abs(new - old) >= 0.05:
                        revs.append({"period": per, "key": key, "from": old, "to": new})
            ev["revisions"] = revs
            n += 1
            print(f"{ev['id']} 수정치 {revs or '없음'}")
    return n


def fill_retail_drivers(events, now):
    n = 0
    for ev in events:
        if ev["series"] != "us_retail" or "drivers" in ev or release_time(ev) + WAIT_AFTER_RELEASE > now:
            continue
        d = retail_drivers(ev["period"])
        if d:
            ev["drivers"] = d
            n += 1
            print(f"{ev['id']} 항목별 기여도 {d}")
    return n


# ── 실행 ──────────────────────────────────────────────
def main():
    with open(CAL, encoding="utf-8") as f:
        cal = json.load(f)
    events = cal["events"]
    now = dt.datetime.now(KST)
    changed = 0

    # 지표에 새 항목(metrics)을 추가하면 기존 일정에도 빈 칸을 만들어 둠
    for ev in events:
        have = {v["key"] for v in ev["values"]}
        for m in cal["series"].get(ev["series"], {}).get("metrics", []):
            if m["key"] not in have:
                ev["values"].append({"key": m["key"], "forecast": None, "actual": None, "previous": None})
                changed += 1

    for ev in events:
        if release_time(ev) + WAIT_AFTER_RELEASE > now:
            continue
        missing = [v for v in ev["values"] if v.get("actual") is None]
        if not missing:
            continue
        sid = ev["series"]
        try:
            got = us_values(sid, ev) if sid.startswith("us_") else kr_values(sid, ev)
        except Exception as e:  # 한 지표가 실패해도 나머지는 계속
            print(f"{ev['id']}: 실패 {e}")
            got = {}
        for v in missing:
            val = got.get(v["key"])
            if val is not None:
                v["actual"] = val
                changed += 1
                print(f"{ev['id']} {v['key']} 결과 {val}")

    # 결과가 생긴 일정 → 같은 지표 다음 일정의 '이전' 칸 (비어 있을 때만)
    by_series = {}
    for ev in sorted(events, key=release_time):
        by_series.setdefault(ev["series"], []).append(ev)
    for evs in by_series.values():
        for a, b in zip(evs, evs[1:]):
            for va in a["values"]:
                vb = next((x for x in b["values"] if x["key"] == va["key"]), None)
                if vb is not None and vb.get("previous") is None and va.get("actual") is not None:
                    vb["previous"] = va["actual"]
                    changed += 1

    # 그래도 '이전'이 빈 칸(새로 추가한 항목, 목록의 첫 일정 등)은 전달 값을 직접 받아 채움
    for ev in events:
        empty = [v for v in ev["values"] if v.get("previous") is None]
        # GDP 잠정치·확정치의 '이전'은 바로 앞 추정치 결과에서만 가져옴 (위 단계)
        if not ev.get("period") or not empty or is_later_estimate(ev):
            continue
        sid = ev["series"]
        before = dict(ev, period=period_add(ev["period"], -1))
        try:
            got = us_values(sid, before) if sid.startswith("us_") else kr_values(sid, before)
        except Exception as e:
            print(f"{ev['id']}: 이전 값 실패 {e}")
            got = {}
        for v in empty:
            val = got.get(v["key"])
            if val is not None:
                v["previous"] = val
                changed += 1
                print(f"{ev['id']} {v['key']} 이전 {val}")

    changed += fill_revisions(events, now)
    changed += fill_retail_drivers(events, now)
    changed += fill_ff_forecasts(events, now)

    if changed:
        cal["updated"] = now.isoformat(timespec="minutes")
        with open(CAL, "w", encoding="utf-8") as f:
            json.dump(cal, f, ensure_ascii=False, indent=1)
            f.write("\n")
    print(f"경제 일정: {changed}칸 채움" + ("" if ecos_key() else " (ECOS_API_KEY 가 없어 한국 결과는 건너뜀)"))


if __name__ == "__main__":
    main()
