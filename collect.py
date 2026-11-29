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
    og = soup.find("meta", attrs={"property": "og:image"})
    image = og.get("content") if og else None
    if image and re.search(r"logo|noimage|no_image|default|blank", image, re.I):
        image = None  # 언론사 로고·기본 이미지는 버림
    if image:  # 썸네일(_v150) 대신 원본 해상도 주소로
        image = re.sub(r"/news/thumbnail/(\d+/[\d_]+?)_v\d+\.(\w+)$", r"/news/photo/\1.\2", image)
    for tag in soup(["script", "style", "nav", "footer", "header", "aside"]):
        tag.decompose()
    node = soup.find("article") or soup.find(id=re.compile("article|news|content", re.I)) or soup.body
    text = node.get_text(" ", strip=True) if node else ""
    return re.sub(r"\s+", " ", text)[:6000], image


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


def normalize_benefit(benefit):
    """표기를 숫자로 통일: 반값→50% 할인, 1+1→50% 할인(1+1), 2+1→33% 할인(2+1)."""
    b = re.sub(r"\s+", " ", benefit).strip()
    if re.fullmatch(r"반값", b):
        return "50% 할인"
    if re.fullmatch(r"1 ?\+ ?1", b):
        return "50% 할인 (1+1)"
    if re.fullmatch(r"2 ?\+ ?1", b):
        return "33% 할인 (2+1)"
    b = re.sub(r"(\d)\s+%", r"\1%", b)              # "30 %" → "30%"
    b = re.sub(r"(\d{4,})원", lambda m: f"{int(m.group(1)):,}원", b)  # 3000원 → 3,000원
    return b


def extract_cap(text):
    """'최대 500원', '최대 5천원' 같은 할인 한도를 원 단위로."""
    m = re.search(r"최대\s*([\d,]+)\s*(천|만)?\s*원", text)
    if not m:
        return None
    won = int(m.group(1).replace(",", "") or 0) * {"천": 1000, "만": 10000}.get(m.group(2), 1)
    return won if 0 < won <= 100000 else None


def apply_cap(benefit, text):
    """% 할인인데 금액 한도가 있으면 표기에 붙이고 (점수는 한도 기준)."""
    if "%" not in benefit or "원" in benefit:
        return benefit
    cap = extract_cap(text)
    return f"{benefit} (최대 {cap:,}원)" if cap else benefit


def benefit_score(benefit):
    """배너 정렬용 할인 강도 점수 (클수록 큰 할인). %는 그대로, 원은 대략 환산."""
    m = re.search(r"(\d{1,3})\s*%", benefit)
    if m:
        pct = int(m.group(1))
        cap = re.search(r"최대 ([\d,]+)원\)", benefit)
        if cap:   # 한도가 있으면 한도 금액 기준 점수와 비교해 작은 쪽
            return min(pct, round(int(cap.group(1).replace(",", "")) / 250))
        return pct
    if re.search(r"1\s*\+\s*1|반값", benefit):
        return 50
    if re.search(r"2\s*\+\s*1", benefit):
        return 33
    if "무료" in benefit or re.search(r"(?<![\d,])0\s*원", benefit):
        return 30
    m = re.search(r"([\d,]+)\s*원", benefit)
    if m:
        won = int(m.group(1).replace(",", "") or 0)
        return min(60, round(won / 250))   # 5,000원 ≈ 20점, 1만원 ≈ 40점
    return 5


def extract_how(text):
    if re.search(r"앱|애플리케이션|모바일 주문", text):
        return "앱에서 주문"
    if re.search(r"매장", text):
        return "매장 방문"
    if re.search(r"배달", text):
        return "배달 주문"
    return "조건 확인"


# ---------- 필터 ----------
def load_excludes():
    p = ROOT / "excludes.txt"
    words, urls = [], []
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("img:"):      # img:주소 → 그 사진만 빼고 이벤트는 유지
                IMG_BLOCK.add(line[4:].strip())
                continue
            (urls if line.startswith("http") else words).append(line)
    return words, urls


IMG_BLOCK = set()


def clean_title(title):
    # 언론사 꼬리표, [단독]·[포토] 같은 머리말 제거
    t = re.sub(r"^\s*(\[[^\]]{1,10}\]|【[^】]{1,10}】)\s*", "", title)
    return re.sub(r"\s+[-|]\s+[^-|]{1,20}$", "", t).strip()


def brand_is_subject(title, names):
    """제목의 첫 덩어리(쉼표·가운뎃점·말줄임표·공백 전)에 브랜드가 있어야 주인공으로 인정."""
    head = re.split(r"[,，·…:\s]", clean_title(title), maxsplit=1)[0].lower()
    return any(n.lower() in head for n in names)


def focus_text(body, names, limit=2500):
    """본문 앞부분에서 브랜드가 언급된 문장만 남김 (관련기사·광고 문구 배제)."""
    body = body[:limit]
    sents = re.split(r"(?<=[.!?다])\s+", body)
    keep = [s for s in sents if any(n.lower() in s.lower() for n in names)]
    return " ".join(keep)


def sane_benefit(benefit):
    m = re.search(r"(\d{1,3})\s*%", benefit)
    if m and int(m.group(1)) > 70:      # 85%, 99% 같은 비현실적 수치는 대개 오탐
        return False
    m = re.search(r"([\d,]+)\s*원", benefit)
    if m:
        won = int(m.group(1).replace(",", "") or 0)
        if 0 < won < 300 or won > 100000:   # 너무 작거나 큰 금액 (0원=무료는 허용)
            return False
    return True


COND_PATS = [
    (r"(\d[\d,]*\s*원)\s*이상\s*(결제|구매|주문)", lambda m: f"{m.group(1).replace(' ', '')} 이상 {m.group(2)} 시"),
    (r"([가-힣A-Za-z]{2,8}(?:카드|페이))\s*(?:로|으로)?\s*결제", lambda m: f"{m.group(1)} 결제 시"),
    (r"(?:앱|애플리케이션)[^.]{0,30}?주문", lambda m: "앱 주문 시"),
    (r"매주\s*([월화수목금토일])요일", lambda m: f"매주 {m.group(1)}요일만"),
    (r"매일\s*(?:오전|오후)?\s*\d{1,2}시", lambda m: re.sub(r"\s+", " ", m.group(0))),
    (r"선착순\s*(\d[\d,]*\s*명)", lambda m: f"선착순 {m.group(1).replace(' ', '')}"),
    (r"추첨(?:을\s*통해)?\s*(\d[\d,]*\s*명)", lambda m: f"추첨 {m.group(1).replace(' ', '')}"),
    (r"1인\s*(?:당\s*)?(\d+)\s*회", lambda m: f"1인 {m.group(1)}회"),
    (r"(?:기간\s*(?:내|중)\s*)?(?:최초\s*)?1회\s*(?:한정|만|에\s*한해)", lambda m: "기간 중 1회"),
    (r"중복\s*(?:사용|적용|할인)\s*(?:이\s*)?(?:불가|안\s*돼|되지\s*않)", lambda m: "다른 할인과 중복 불가"),
    (r"([가-힣]{2,4})\s*지역\s*(?:한정|매장|에서만)", lambda m: f"{m.group(1)} 지역 한정"),
    (r"(?:일부|참여)\s*매장\s*(?:제외|한정|에서만)", lambda m: "일부 매장 제외·참여 매장만"),
    (r"신규\s*(?:회원|가입|고객)", lambda m: "신규 회원 대상"),
    (r"재고\s*소진\s*시", lambda m: "재고 소진 시 조기 종료"),
]


def extract_conditions(text, start, end, max_items=4):
    """기사에서 조건을 개조식 짧은 문장으로 뽑음. 첫 줄은 항상 기간."""
    period = f"{start.month}.{start.day}~{end.month}.{end.day}" if start != end else f"{end.month}.{end.day} 하루"
    out = [period]
    for pat, fmt in COND_PATS:
        m = re.search(pat, text)
        if m:
            c = fmt(m)
            if c not in out and len(c) <= 24:
                out.append(c)
        if len(out) >= max_items:
            break
    return out


def extract_partner(title):
    m = re.search(r"([가-힣A-Za-z]{1,6}(?:카드|페이|은행))", title)
    return m.group(1) if m else None


# ---------- 메인 ----------
def collect():
    events, log = [], []
    ex_words, ex_urls = load_excludes()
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
            title = it["title"]
            if not brand_is_subject(title, b["names"]):
                if any(n.lower() in title.lower() for n in b["names"]):
                    log.append(f"[제외: 주인공 아님] {title}")
                continue
            if not any(w in title + it["desc"] for w in EVENT_WORDS):
                continue
            if it["url"] in ex_urls:
                continue
            hit = next((w for w in ex_words if w in title + " " + it["desc"]), None)
            if hit:
                log.append(f"[제외: 키워드 '{hit}'] {title}")
                continue
            n += 1
            try:
                body, image = fetch_text(it["url"])
            except Exception as ex:
                log.append(f"[본문 실패] {it['url']}: {ex}")
                body, image = "", None
            body = focus_text(body, b["names"])
            # 제목 → 요약 → 브랜드 언급 문장 순으로 우선 탐색
            period = None
            for src in (title, it["desc"], body):
                period = extract_period(src, it["pub"])
                if period:
                    break
            benefit = extract_benefit(title) or extract_benefit(it["desc"]) or extract_benefit(body)
            if not period or not benefit:
                log.append(f"[제외: {'기간' if not period else '혜택'} 없음] {title}")
                continue
            benefit = apply_cap(normalize_benefit(benefit), title + " " + it["desc"] + " " + body)
            if not sane_benefit(benefit):
                log.append(f"[제외: 수치 이상 '{benefit}'] {title}")
                continue
            start, end = period
            if end < TODAY:
                log.append(f"[제외: 종료됨 {end}] {title}")
                continue
            if (start - it["pub"]).days > 45:
                log.append(f"[제외: 시작일이 너무 멂 {start}] {title}")
                continue
            text = title + " " + it["desc"] + " " + body
            conditions = extract_conditions(text, start, end)
            # 결제수단은 본문 조건에서 찾은 것을 우선 (제목만 보면 엉뚱한 제휴사를 잡음)
            pay = next((c[:-5] for c in conditions if re.search(r"(카드|페이) 결제 시$", c)), None)
            partner = pay or extract_partner(clean_title(title))
            events.append({
                "brand": b["brand"],
                "category": b["category"],
                "title": clean_title(title)[:60],
                "benefit": benefit,
                "how": f"{partner} 결제" if partner else extract_how(text),
                "conditions": conditions,
                "score": benefit_score(benefit),
                "start": start.isoformat(),
                "end": end.isoformat(),
                "url": it["url"],
                "image": None if (image in IMG_BLOCK or b["brand"] in IMG_BLOCK) else image,
                "checked": TODAY.isoformat(),
                "source": "auto",
            })
            time.sleep(0.5)
    return events, log


MAX_EVENTS_PER_BRAND = 2


def _similar(a, b):
    a, b = set(re.findall(r"[가-힣A-Za-z0-9]{2,}", a)), set(re.findall(r"[가-힣A-Za-z0-9]{2,}", b))
    return len(a & b) / max(1, min(len(a), len(b))) >= 0.5


def dedupe(events):
    """같은 브랜드에서 비슷한 제목·같은 혜택은 하나만, 브랜드당 최대 2건."""
    out = []
    for e in sorted(events, key=lambda x: x["end"]):
        same = [o for o in out if o["brand"] == e["brand"]]
        if len(same) >= MAX_EVENTS_PER_BRAND:
            continue
        if any(o["benefit"] == e["benefit"] or _similar(o["title"], e["title"])
               or (o["start"], o["end"]) == (e["start"], e["end"]) for o in same):
            continue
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
    # 무엇이 왜 빠졌는지 저장소에서 바로 볼 수 있게 기록
    (ROOT / "run_log.txt").write_text(
        f"{out['updated']} · 저장 {len(events)}건\n\n" + "\n".join(log) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
