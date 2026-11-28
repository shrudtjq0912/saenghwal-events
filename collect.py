"""브랜드 이벤트 자동 수집 (API 키 없음).

흐름: Bing 뉴스 RSS 검색 → 기사 본문 가져오기 → 정규식으로 기간·혜택 추출
      → 검증(최근 기사, 종료일 명시, 오늘 이후 종료) → events.json 저장
manual.json 에 직접 적은 이벤트는 그대로 합쳐짐.
"""
import json
import re
import sys
import html
import time
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, urlparse, parse_qs
import xml.etree.ElementTree as ET

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).parent
KST = timezone(timedelta(hours=9))
TODAY = datetime.now(KST).date()
MAX_ARTICLE_AGE_DAYS = 21
MAX_PER_BRAND_ARTICLES = 6
UA = {"User-Agent": "Mozilla/5.0 (saenghwal-events bot; +https://github.com/shrudtjq0912/saenghwal-events)"}

EVENT_WORDS = ["이벤트", "할인", "프로모션", "쿠폰", "1+1", "반값", "특가", "블랙프라이데이"]


# ---------- 브랜드 목록 ----------
def load_brands():
    brands = []
    for line in (ROOT / "brands.txt").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        cat, name, aliases = (line.split("|") + ["", ""])[:3]
        names = [name.strip()] + [a.strip() for a in aliases.split(",") if a.strip()]
        brands.append({"category": cat.strip(), "brand": name.strip(), "names": names})
    return brands


# ---------- 검색 ----------
def search_news(brand):
    q = f'{brand["brand"]} 할인 이벤트'
    url = f"https://www.bing.com/news/search?q={quote(q)}&format=rss&setlang=ko-KR&cc=KR"
    r = requests.get(url, headers=UA, timeout=15)
    r.raise_for_status()
    items = []
    for it in ET.fromstring(r.content).iter("item"):
        title = html.unescape(it.findtext("title") or "")
        link = it.findtext("link") or ""
        # Bing 은 apiclick 리다이렉트 링크를 줌 → 실제 기사 주소 꺼내기
        qs = parse_qs(urlparse(link).query)
        if "url" in qs:
            link = qs["url"][0]
        try:
            pub = parsedate_to_datetime(it.findtext("pubDate")).astimezone(KST).date()
        except Exception:
            continue
        desc = html.unescape(it.findtext("description") or "")
        items.append({"title": title, "url": link, "pub": pub, "desc": desc})
    return items


def fetch_text(url):
    r = requests.get(url, headers=UA, timeout=15)
    r.encoding = r.apparent_encoding or r.encoding
    soup = BeautifulSoup(r.text, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header", "aside"]):
        tag.decompose()
    node = soup.find("article") or soup.find(id=re.compile("article|news|content", re.I)) or soup.body
    text = node.get_text(" ", strip=True) if node else ""
    return re.sub(r"\s+", " ", text)[:6000]


# ---------- 추출 ----------
def _d(y, m, d):
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _year_for(month, pub):
    # 기사 발행월 기준으로 연도 추정 (12월 기사에 1월 날짜 → 다음 해)
    y = pub.year
    if month < pub.month - 6:
        y += 1
    elif month > pub.month + 6:
        y -= 1
    return y


def _month_end(y, m):
    nxt = date(y + (m == 12), m % 12 + 1, 1)
    return nxt - timedelta(days=1)


def extract_period(text, pub):
    """(start, end) 또는 None. 기사 발행일(pub)을 기준 연·월로 사용."""
    t = text
    pats = [
        # 11월 20일부터 12월 3일까지 / 11월 20일~12월 3일
        (r"(\d{1,2})월\s*(\d{1,2})일\s*(?:부터|~|-|∼)\s*(\d{1,2})월\s*(\d{1,2})일", "mdmd"),
        # 11월 20일부터 30일까지 / 11월 20~30일
        (r"(\d{1,2})월\s*(\d{1,2})일?\s*(?:부터|~|-|∼)\s*(\d{1,2})일", "mdd"),
        # 11.20~12.3 / 11/20~11/30
        (r"(\d{1,2})[./](\d{1,2})\s*(?:\([^)]{1,3}\))?\s*[~∼-]\s*(\d{1,2})[./](\d{1,2})", "mdmd"),
        # (오는) 30일까지  → 발행월 기준
        (r"(?:오는\s*)?(\d{1,2})월\s*(\d{1,2})일까지", "end_md"),
        (r"(?:오는\s*)?(\d{1,2})일까지", "end_d"),
        # 11월 한 달간
        (r"(\d{1,2})월\s*한\s*달\s*(?:간|동안)", "month"),
        # 28일 하루 / 오늘 하루
        (r"(\d{1,2})일\s*(?:단\s*)?하루", "day"),
    ]
    for pat, kind in pats:
        m = re.search(pat, t)
        if not m:
            continue
        g = [int(x) for x in m.groups()]
        if kind == "mdmd":
            s = _d(_year_for(g[0], pub), g[0], g[1])
            e = _d(_year_for(g[2], pub), g[2], g[3])
        elif kind == "mdd":
            y = _year_for(g[0], pub)
            s, e = _d(y, g[0], g[1]), _d(y, g[0], g[2])
        elif kind == "end_md":
            s, e = pub, _d(_year_for(g[0], pub), g[0], g[1])
        elif kind == "end_d":
            m_ = pub.month if g[0] >= pub.day else pub.month % 12 + 1
            s, e = pub, _d(_year_for(m_, pub), m_, g[0])
        elif kind == "month":
            y = _year_for(g[0], pub)
            s, e = date(y, g[0], 1), _month_end(y, g[0])
        elif kind == "day":
            m_ = pub.month if g[0] >= pub.day else pub.month % 12 + 1
            s = e = _d(_year_for(m_, pub), m_, g[0])
        if s and e and s <= e and (e - s).days <= 92:
            return s, e
    return None


BENEFIT_PATS = [
    r"\d[\d,]*\s*원\s*(?:할인|쿠폰|적립|페이백)",
    r"(?:최대\s*)?\d{1,2}\s*%\s*(?:할인|적립|페이백)",
    r"[12]\s*\+\s*1",
    r"반값",
    r"\d[\d,]*\s*원(?:에|으로)\s*(?:판매|제공)",
    r"(?:배달비|배송비)\s*(?:무료|0원)",
    r"무료\s*(?:증정|제공)",
]


def extract_benefit(text):
    for pat in BENEFIT_PATS:
        m = re.search(pat, text)
        if m:
            return re.sub(r"\s+", " ", m.group(0)).strip()
    return None


def extract_how(text):
    if re.search(r"앱|애플리케이션|모바일 주문", text):
        return "앱에서 주문"
    if re.search(r"매장", text):
        return "매장 방문"
    if re.search(r"배달", text):
        return "배달 주문"
    return "조건 확인"


# ---------- 메인 ----------
def collect():
    events, log = [], []
    for b in load_brands():
        try:
            items = search_news(b)
        except Exception as ex:
            log.append(f"[검색 실패] {b['brand']}: {ex}")
            continue
        n = 0
        for it in items:
            if n >= MAX_PER_BRAND_ARTICLES:
                break
            if (TODAY - it["pub"]).days > MAX_ARTICLE_AGE_DAYS:
                continue
            if not any(name.lower() in it["title"].lower() for name in b["names"]):
                continue
            if not any(w in it["title"] for w in EVENT_WORDS):
                continue
            n += 1
            try:
                body = fetch_text(it["url"])
            except Exception as ex:
                log.append(f"[본문 실패] {it['url']}: {ex}")
                body = ""
            text = it["title"] + " " + it["desc"] + " " + body
            period = extract_period(text, it["pub"])
            benefit = extract_benefit(it["title"]) or extract_benefit(it["desc"]) or extract_benefit(body)
            if not period or not benefit:
                log.append(f"[제외: {'기간' if not period else '혜택'} 없음] {it['title']}")
                continue
            start, end = period
            if end < TODAY:
                log.append(f"[제외: 종료됨 {end}] {it['title']}")
                continue
            events.append({
                "brand": b["brand"],
                "category": b["category"],
                "title": re.sub(r"\s*[-|]\s*[^-|]+$", "", it["title"]).strip()[:60],
                "benefit": benefit,
                "how": extract_how(text),
                "start": start.isoformat(),
                "end": end.isoformat(),
                "url": it["url"],
                "checked": TODAY.isoformat(),
                "source": "auto",
            })
            time.sleep(0.5)
    return events, log


def dedupe(events):
    seen, out = set(), []
    for e in sorted(events, key=lambda x: (x["brand"], x["end"], x["benefit"])):
        key = (e["brand"], e["end"])
        if key in seen:
            continue
        seen.add(key)
        out.append(e)
    return out


def load_manual():
    p = ROOT / "manual.json"
    if not p.exists():
        return []
    items = json.loads(p.read_text(encoding="utf-8"))
    for e in items:
        e.setdefault("source", "manual")
    return [e for e in items if e.get("end", "") >= TODAY.isoformat()]


def main():
    auto, log = collect()
    events = load_manual() + dedupe(auto)
    events.sort(key=lambda e: e["end"])
    out = {"updated": datetime.now(KST).isoformat(timespec="minutes"), "count": len(events), "events": events}
    (ROOT / "events.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"저장: {len(events)}건")
    print("\n".join(log), file=sys.stderr)


if __name__ == "__main__":
    main()
