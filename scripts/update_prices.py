"""
유니클로 한국 공홈(MEN) + 4910 직구 가격 자동 갱신 스크립트 (v1.2.1)
- 유니클로 한국 공홈:
  1) MEN 기간한정(limitedOffer) 및 가격인하(discount) 목록을 넉넉하게 수집(limit=80)해 태그 정확도 확보
  2) watchlist.json 즐겨찾기 6자리 품번 우선 추적 (실제 상품명·카테고리·XL~4XL/95~105 재고 동기화)
- 4910 직구 실연동 (Playwright 비로그인 게스트 세션 + api.a-bly.com/aglo/api/search/goods/):
  1) 가상 크롬으로 4910.kr에 비로그인 접속해 비회원 임시 인증 헤더/쿠키를 자동 획득
  2) 확보한 세션으로 4910 검색 API를 호출해 최저 쿠폰가·판매자명·리뷰 수/평점·무료배송·상품 링크 매칭
"""

import json
import random
import re
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.error import URLError, HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
PRICES_PATH = ROOT / "prices.json"
WATCHLIST_PATH = ROOT / "watchlist.json"

UNIQLO_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ko-KR,ko;q=0.9",
}

ABLY_BASE_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Origin": "https://www.4910.kr",
    "Referer": "https://www.4910.kr/",
    "x-app-type": "AGLO",
    "x-app-version": "0.1.0",
    "x-device-type": "PCWeb",
}

TARGET_TOP_SIZES = ["XL", "XXL", "3XL", "4XL"]
TARGET_BOTTOM_SIZES = ["95", "100", "105", "XL", "XXL", "3XL", "4XL"]


def parse_price_int(val) -> int:
    """'33,200' 또는 33200 같은 가격 값을 정수로 변환합니다."""
    if isinstance(val, (int, float)):
        return int(val)
    if not val:
        return 0
    digits = re.sub(r"[^\d]", "", str(val))
    return int(digits) if digits else 0


def extract_6digit_code(item: dict) -> str:
    """유니클로 API 응답에서 6자리 품번(예: 470549)을 추출합니다."""
    for key in ("l1Id", "productId"):
        val = str(item.get(key, ""))
        m = re.search(r"(\d{6})", val)
        if m:
            return m.group(1)
    return ""


def infer_category(name: str) -> str:
    """상품명 키워드로 앱 카테고리(아우터/팬츠/히트텍/니트·후리스/기타)를 분류합니다."""
    n = name.upper()
    if any(k in n for k in ("히트텍", "HEATTECH")):
        return "히트텍"
    if any(k in n for k in ("팬츠", "바지", "치노", "진", "데님", "슬랙스", "조거", "쇼츠", "트라우저")):
        return "팬츠"
    if any(k in n for k in ("파카", "다운", "자켓", "재킷", "코트", "블루종", "점퍼", "패딩", "PUFFTECH", "베스트")):
        return "아우터"
    if any(k in n for k in ("후리스", "플리스", "니트", "스웨터", "가디건", "캐시미어", "램스울", "메리노", "폴로")):
        return "니트/후리스"
    return "기타"


def detect_price_tag(
    item: dict,
    code: str,
    base_val: int | None,
    promo_val: int | None,
    limited_codes: set[str],
    discount_codes: set[str],
    fallback_flag: str = "",
) -> str:
    """
    목록 필터 교집합(limited_codes / discount_codes) + API flags를 함께 검사해
    '기간한정' vs '가격인하' vs '정가'를 정확히 판별합니다.
    """
    if code in limited_codes or fallback_flag == "limitedOffer":
        return "기간한정"
    if code in discount_codes or fallback_flag == "discount":
        return "가격인하"

    flags = item.get("flags") or {}
    all_flags = []
    if isinstance(flags, dict):
        all_flags.extend(flags.get("priceFlags") or [])
        all_flags.extend(flags.get("productFlags") or [])

    codes = {str(fl.get("code", "")).strip().lower() for fl in all_flags if isinstance(fl, dict)}
    names = " ".join(str(fl.get("name", "")).strip() for fl in all_flags if isinstance(fl, dict))

    if "limitedoffer" in codes or "기간한정" in names:
        return "기간한정"
    if any(c in codes for c in ("discount", "pricedown", "price_down", "markdown")) or "가격인하" in names:
        return "가격인하"
    # 기간한정 목록(limit=80)에 없는데 할인가가 존재하면 가격인하로 판정
    if promo_val and (not base_val or promo_val < base_val):
        return "가격인하"
    return "정가"


def parse_uniqlo_sizes(item: dict, category: str) -> dict[str, bool]:
    """API의 sizes 배열에서 내 관심 사이즈(XL~4XL, 95~105) 보유 여부를 추출합니다."""
    target_keys = TARGET_BOTTOM_SIZES if category == "팬츠" else TARGET_TOP_SIZES
    stock_map = {sz: False for sz in target_keys}

    sizes = item.get("sizes") or []
    if not isinstance(sizes, list) or not sizes:
        return stock_map

    for sz in sizes:
        if not isinstance(sz, dict):
            continue
        raw_name = str(sz.get("name", "")).strip().upper()
        available = bool(sz.get("displayFlag", True))
        if raw_name in stock_map and available:
            stock_map[raw_name] = True
    return stock_map


def extract_image_url(item: dict) -> str:
    """유니클로 API에서 대표 상품 이미지 URL을 추출합니다."""
    images = item.get("images") or {}
    main_imgs = images.get("main") if isinstance(images, dict) else None
    if isinstance(main_imgs, dict):
        for val in main_imgs.values():
            if isinstance(val, dict) and val.get("image"):
                return str(val["image"])
            if isinstance(val, str) and val.startswith("http"):
                return val
    return ""


def is_men_or_unisex_uniqlo(item: dict) -> bool:
    """유니클로 MEN 또는 남녀공용(UNISEX) 상품인지 판별합니다."""
    gender = str(item.get("genderName") or item.get("genderCategory") or "").upper()
    name = str(item.get("name") or "").upper()
    if any(k in gender for k in ("WOMEN", "KIDS", "BABY", "여성", "키즈", "베이비")):
        return False
    if any(k in gender for k in ("MEN", "UNISEX", "남성", "남녀공용")):
        return True
    if any(k in name for k in ("WOMEN", "여성", "키즈", "KIDS", "BABY", "베이비")):
        return False
    return True


def parse_uniqlo_item(
    it: dict,
    limited_codes: set[str],
    discount_codes: set[str],
    fallback_flag: str = "",
) -> dict | None:
    """유니클로 API 상품 객체 1건을 표준 딕셔너리로 변환합니다."""
    code = extract_6digit_code(it)
    raw_name = str(it.get("name", "")).strip()
    if not code or not raw_name:
        return None

    prices_obj = it.get("prices") or {}
    base_obj = prices_obj.get("base") or {}
    promo_obj = prices_obj.get("promo") or {}
    base_val = int(base_obj.get("value")) if isinstance(base_obj, dict) and base_obj.get("value") else None
    promo_val = int(promo_obj.get("value")) if isinstance(promo_obj, dict) and promo_obj.get("value") else None

    current_price = promo_val or base_val or 0
    if current_price <= 0:
        return None

    tag = detect_price_tag(
        it,
        code,
        base_val,
        promo_val,
        limited_codes=limited_codes,
        discount_codes=discount_codes,
        fallback_flag=fallback_flag,
    )
    category = infer_category(raw_name)
    display_name = raw_name if raw_name.upper().startswith("MEN") else f"MEN {raw_name}"

    return {
        "code": code,
        "name": display_name,
        "category": category,
        "uniqloPrice": current_price,
        "basePrice": base_val or current_price,
        "priceTag": tag,
        "uniqloStock": parse_uniqlo_sizes(it, category),
        "imageUrl": extract_image_url(it),
    }


def fetch_json(url: str, headers: dict) -> dict | None:
    """유니클로 공홈용 공통 GET JSON 호출 헬퍼."""
    req = Request(url, headers=headers)
    try:
        with urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        print(f"[INFO] HTTP {exc.code} 건너뜀 ({url[:65]}...)")
        return None
    except (URLError, ValueError) as exc:
        print(f"[INFO] 요청 건너뜀 ({url[:65]}...): {exc}")
        return None


def fetch_uniqlo_by_code(
    code: str,
    limited_codes: set[str],
    discount_codes: set[str],
) -> dict | None:
    """6자리 품번으로 유니클로 한국 공홈 단일 상품을 조회합니다."""
    url = f"https://www.uniqlo.com/kr/api/commerce/v5/ko/products?q={code}&limit=5"
    data = fetch_json(url, UNIQLO_HEADERS)
    if not data:
        return None
    for it in data.get("result", {}).get("items", []):
        if extract_6digit_code(it) == code:
            return parse_uniqlo_item(it, limited_codes, discount_codes)
    return None


def fetch_uniqlo_by_flag(flag_code: str, limit: int = 80) -> list[dict]:
    """유니클로 한국 공홈에서 기간한정(limitedOffer) 또는 가격인하(discount) MEN 목록을 조회합니다."""
    url = (
        f"https://www.uniqlo.com/kr/api/commerce/v5/ko/products"
        f"?flagCodes={flag_code}&limit={limit}&offset=0"
    )
    data = fetch_json(url, UNIQLO_HEADERS)
    if not data:
        return []
    parsed = []
    for it in data.get("result", {}).get("items", []):
        if not is_men_or_unisex_uniqlo(it):
            continue
        p = parse_uniqlo_item(it, set(), set(), fallback_flag=flag_code)
        if p:
            parsed.append(p)
    return parsed


def parse_4910_goods_entry(entry: dict) -> dict | None:
    """4910 검색 API(goods_list 항목 1건)를 표준 딕셔너리로 파싱합니다."""
    item = entry.get("item") or {}
    analytics = (entry.get("logging") or {}).get("analytics") or {}
    render_data = (entry.get("render") or {}).get("data") or {}

    sno = item.get("sno") or analytics.get("GOODS_SNO")
    name = str(item.get("name") or analytics.get("GOODS_NAME") or render_data.get("name") or "").strip()
    if not sno or not name:
        return None

    if any(k in name.upper() for k in ("여성", "WOMEN", "키즈", "KIDS", "베이비", "BABY")):
        return None

    brand = str(analytics.get("BRAND_NAME") or "").upper()
    if "유니클로" not in name and "UNIQLO" not in name.upper() and "유니클로" not in brand:
        return None

    codes = re.findall(r"(?<!\d)(\d{6})(?!\d)", name)
    display_price = parse_price_int(analytics.get("DISPLAY_PRICE") or render_data.get("price"))
    sales_price = parse_price_int(analytics.get("SALES_PRICE") or render_data.get("extra_discount"))
    best_price = display_price or sales_price
    if best_price <= 0:
        return None

    chips_str = str(analytics.get("CHIPS") or "")
    chips_list = render_data.get("chips") or []
    free_shipping = ("FREE_SHIPPING" in chips_str) or ("FREE_SHIPPING" in chips_list)

    seller_name = str(analytics.get("MARKET_NAME") or "4910 판매자").strip()
    review_count = int(analytics.get("REVIEW_COUNT") or 0)
    review_rating = int(analytics.get("REVIEW_RATING") or 0)
    like_count = int(analytics.get("LIKE_COUNT") or 0)

    return {
        "sno": str(sno),
        "name": name,
        "codes": codes,
        "price4910": best_price,
        "salesPrice": sales_price or best_price,
        "ship4910": 0,
        "freeShipping": free_shipping,
        "sellerName": seller_name,
        "reviewCount": review_count,
        "reviewRating": review_rating,
        "likeCount": like_count,
        "url4910": f"https://www.4910.kr/goods/{sno}",
    }


class Client4910:
    """
    Playwright 가상 크롬으로 4910 비회원(게스트) 세션을 자동 초기화하고,
    확보된 쿠키·익명 인증 헤더로 4910 검색 API를 안전하게 호출하는 클라이언트.
    """

    def __init__(self) -> None:
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self._headers: dict[str, str] = dict(ABLY_BASE_HEADERS)
        self._initial_goods: list[dict] = []
        self.ready = False

    def start(self) -> bool:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            print("[4910-SKIP] playwright 미설치 환경이라 4910 조회를 건너뜁니다.")
            return False

        try:
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(headless=True)
            self._context = self._browser.new_context(
                user_agent=UNIQLO_HEADERS["User-Agent"],
                locale="ko-KR",
                timezone_id="Asia/Seoul",
                viewport={"width": 1280, "height": 800},
            )
            page = self._context.new_page()

            captured_headers: dict[str, str] = {}
            captured_payloads: list[dict] = []

            def on_request(req) -> None:
                if "api.a-bly.com/aglo/api/" in req.url:
                    for k, v in req.headers.items():
                        kl = k.lower()
                        if kl.startswith(":") or kl in ("host", "content-length", "connection"):
                            continue
                        if kl.startswith("x-") or kl in ("authorization", "accept", "origin", "referer"):
                            captured_headers[k] = v

            def on_response(resp) -> None:
                if "api.a-bly.com/aglo/api/search/goods/" in resp.url and resp.status == 200:
                    try:
                        captured_payloads.append(resp.json())
                    except Exception:
                        pass

            page.on("request", on_request)
            page.on("response", on_response)

            # 비로그인 상태로 4910 유니클로 검색 페이지 접속 → 비회원 임시 토큰 자동 발급 유도
            search_url = f"https://www.4910.kr/search?keyword={quote('유니클로')}"
            page.goto(search_url, wait_until="domcontentloaded", timeout=30000)
            try:
                page.wait_for_load_state("networkidle", timeout=12000)
            except Exception:
                pass
            page.wait_for_timeout(2000)

            self._headers.update(captured_headers)
            for payload in captured_payloads:
                for entry in payload.get("goods_list") or []:
                    parsed = parse_4910_goods_entry(entry)
                    if parsed:
                        self._initial_goods.append(parsed)

            header_keys = sorted(k for k in self._headers.keys() if k.lower().startswith("x-") or k.lower() == "authorization")
            print(
                f"[4910-SESSION] 비회원 세션 초기화 완료 "
                f"(캡처된 인증 헤더 키={header_keys}, 초기 캡처 상품={len(self._initial_goods)}개)"
            )
            self._page = page
            self.ready = True
            return True
        except Exception as exc:
            print(f"[4910-ERR] Playwright 세션 초기화 실패: {exc}")
            self.close()
            return False

    def search_goods(self, query: str, limit: int = 12) -> list[dict]:
        """실제 Chromium 브라우저 내부 fetch()로 4910 상품 검색 API를 호출합니다."""
        if not self.ready or not self._page:
            return []
        url = (
            "https://api.a-bly.com/aglo/api/search/goods/"
            f"?sorting_type=RECOMMEND&query={quote(query)}&search_type=DIRECT&member_gender=ALL&limit={limit}"
        )
        fetch_headers = {
            k: v for k, v in self._headers.items()
            if k.lower() not in ("origin", "referer", "user-agent", "host")
        }
        try:
            res = self._page.evaluate(
                """async ({ url, headers }) => {
                    const r = await fetch(url, {
                        method: "GET",
                        headers,
                        credentials: "include",
                    });
                    const text = await r.text();
                    return { status: r.status, text };
                }""",
                {"url": url, "headers": fetch_headers},
            )
            status = res.get("status", 0)
            text = res.get("text", "")
            if status != 200:
                snippet = text[:120].replace("\n", " ")
                print(f"[4910-INFO] HTTP {status} ({query}): {snippet}")
                return []
            data = json.loads(text)
            results = []
            for entry in data.get("goods_list") or []:
                parsed = parse_4910_goods_entry(entry)
                if parsed:
                    results.append(parsed)
            return results
        except Exception as exc:
            print(f"[4910-INFO] 검색 건너뜀 ({query}): {exc}")
            return []

    def get_initial_goods(self) -> list[dict]:
        return list(self._initial_goods)

    def close(self) -> None:
        for obj in (self._page, self._context, self._browser, self._pw):
            if obj is not None:
                try:
                    obj.close() if hasattr(obj, "close") else obj.stop()
                except Exception:
                    pass
        self._context = None
        self._browser = None
        self._pw = None
        self.ready = False


def pick_best_4910_offer(offers: list[dict], target_code: str) -> dict | None:
    """동일 6자리 품번을 파는 4910 판매자 중 최저가 상품을 고릅니다."""
    exact = [o for o in offers if target_code in o["codes"]]
    if not exact:
        return None
    exact.sort(key=lambda o: (o["price4910"], -o["reviewCount"]))
    return exact[0]


def merge_item(
    existing: dict | None,
    fresh_uq: dict,
    offer_4910: dict | None,
    is_favorite: bool = False,
) -> dict:
    """유니클로 최신 공홈 데이터 + 4910 매칭 결과 + 기존 이력을 병합합니다."""
    base = dict(existing) if existing else {}
    new_price = fresh_uq["uniqloPrice"]

    hist = base.get("priceHistory", [])
    if not isinstance(hist, list):
        hist = []
    if not hist or hist[-1] != new_price:
        hist.append(new_price)

    if offer_4910:
        price_4910 = offer_4910["price4910"]
        ship_4910 = offer_4910["ship4910"]
        seller = {
            "name": offer_4910["sellerName"],
            "avgDays": base.get("seller", {}).get("avgDays", 0),
            "salesCount": offer_4910["reviewCount"],
        }
        stock_4910 = base.get("stock4910") or {k: True for k in fresh_uq["uniqloStock"].keys()}
        ship_txt = "무료배송" if offer_4910["freeShipping"] else "배송비 확인"
        note = (
            f"4910 쿠폰가 {price_4910:,}원 ({ship_txt}) · "
            f"리뷰 {offer_4910['reviewCount']}개({offer_4910['reviewRating']}%)"
        )
        url_4910 = offer_4910["url4910"]
    else:
        prev_seller = base.get("seller", {}).get("name", "")
        has_prev_4910 = (
            existing is not None
            and int(base.get("price4910", 0)) > 0
            and prev_seller not in ("", "4910 확인 필요", "4910 미등록")
        )
        price_4910 = int(base["price4910"]) if has_prev_4910 else new_price
        ship_4910 = int(base.get("ship4910", 0)) if has_prev_4910 else 0
        seller = base.get("seller") if has_prev_4910 else {
            "name": "4910 미등록",
            "avgDays": 0,
            "salesCount": 0,
        }
        stock_4910 = base.get("stock4910") or {k: False for k in fresh_uq["uniqloStock"].keys()}
        note = base.get("note") if has_prev_4910 else "공홈 자동 수집 · 4910 동일 품번 미검색"
        url_4910 = base.get("url4910", "")

    return {
        "id": base.get("id") or f"uq-{fresh_uq['code']}",
        "name": fresh_uq["name"],
        "code": fresh_uq["code"],
        "category": fresh_uq["category"],
        "favorite": bool(base.get("favorite", False) or is_favorite),
        "uniqloPrice": new_price,
        "priceTag": fresh_uq["priceTag"],
        "price4910": price_4910,
        "ship4910": ship_4910,
        "priceHistory": hist[-14:],
        "uniqloStock": fresh_uq["uniqloStock"],
        "stock4910": stock_4910,
        "seller": seller,
        "imageUrl": fresh_uq.get("imageUrl") or base.get("imageUrl", ""),
        "url4910": url_4910,
        "note": note,
    }


def main() -> None:
    now_kst = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    print(f"=== U·49 가격 갱신 시작 ({now_kst} KST, v1.2.1) ===")

    # 1) 기존 prices.json 로드
    existing_by_code: dict[str, dict] = {}
    if PRICES_PATH.exists():
        with open(PRICES_PATH, "r", encoding="utf-8") as f:
            old_store = json.load(f)
        for it in old_store.get("items", []):
            c = str(it.get("code", "")).strip()
            if len(c) == 6 and c.isdigit():
                existing_by_code[c] = it

    # 2) watchlist.json 로드
    watch_codes: list[str] = []
    if WATCHLIST_PATH.exists():
        with open(WATCHLIST_PATH, "r", encoding="utf-8") as f:
            wl = json.load(f)
        watch_codes = [
            str(c).strip()
            for c in wl.get("product_codes", [])
            if str(c).strip().isdigit() and len(str(c).strip()) == 6
        ]

    # 3) 유니클로 공홈 MEN 기간한정 / 가격인하 목록 수집 (limit=80으로 태그 정확도 확보)
    limited_list = fetch_uniqlo_by_flag("limitedOffer", limit=80)
    limited_codes = {it["code"] for it in limited_list}
    print(f"[AUTO-기간한정] 유니클로 MEN/공용 {len(limited_list)}개 수집")
    time.sleep(random.uniform(1.0, 1.8))

    discount_list = fetch_uniqlo_by_flag("discount", limit=80)
    discount_codes = {it["code"] for it in discount_list}
    print(f"[AUTO-가격인하] 유니클로 MEN/공용 {len(discount_list)}개 수집")
    time.sleep(random.uniform(1.0, 1.8))

    # 4) 4910 비회원 세션 초기화 + 유니클로 인기 상품 1차 인덱싱
    client_4910 = Client4910()
    catalog_4910: dict[str, list[dict]] = {}
    try:
        if client_4910.start():
            popular_4910 = client_4910.search_goods("유니클로", limit=24)
            if not popular_4910:
                popular_4910 = client_4910.get_initial_goods()
            print(f"[4910-인기] 남성/공용 유니클로 {len(popular_4910)}개 수집")
            for offer in popular_4910:
                for c in offer["codes"]:
                    catalog_4910.setdefault(c, []).append(offer)

        # 5) 유니클로 수집 대상 통합 (즐겨찾기 + 기간한정 상위 10 + 가격인하 상위 10 + 4910 인기 교차 8)
        uq_map: dict[str, tuple[dict, bool]] = {}

        for code in watch_codes:
            time.sleep(random.uniform(0.7, 1.3))
            fresh = fetch_uniqlo_by_code(code, limited_codes, discount_codes)
            if fresh:
                uq_map[code] = (fresh, True)
                print(f"[WATCH-OK] {fresh['name']} ({code}) -> {fresh['uniqloPrice']:,}원 ({fresh['priceTag']})")

        for fresh in limited_list[:10]:
            uq_map.setdefault(fresh["code"], (fresh, False))

        for fresh in discount_list[:10]:
            uq_map.setdefault(fresh["code"], (fresh, False))

        # 4910 인기 상품 중 유니클로 공홈에서도 판매 중인 품목 최대 8개 교차 추가
        cross_added = 0
        for c in list(catalog_4910.keys()):
            if cross_added >= 8:
                break
            if c in uq_map:
                continue
            time.sleep(random.uniform(0.7, 1.3))
            fresh = fetch_uniqlo_by_code(c, limited_codes, discount_codes)
            if fresh:
                uq_map[c] = (fresh, False)
                cross_added += 1

        # 6) 각 유니클로 상품에 대해 4910 동일 품번 최저가 매칭
        final_items: list[dict] = []
        matched_4910 = 0

        for code, (fresh_uq, is_fav) in uq_map.items():
            offers = catalog_4910.get(code)
            if not offers and client_4910.ready:
                time.sleep(random.uniform(0.5, 1.0))
                offers = client_4910.search_goods(code, limit=6)
            best_offer = pick_best_4910_offer(offers, code) if offers else None
            if best_offer:
                matched_4910 += 1
                diff = fresh_uq["uniqloPrice"] - best_offer["price4910"]
                print(
                    f"[4910-MATCH] {fresh_uq['name']} ({code}) | "
                    f"공홈 {fresh_uq['uniqloPrice']:,}원({fresh_uq['priceTag']}) vs "
                    f"4910 {best_offer['price4910']:,}원({best_offer['sellerName']}) | 차이 {diff:+,}원"
                )
            final_items.append(merge_item(existing_by_code.get(code), fresh_uq, best_offer, is_favorite=is_fav))
    finally:
        client_4910.close()

    # 7) 4910 실매칭 완료 상품을 상단에 배치
    final_items.sort(
        key=lambda x: (
            0 if x.get("url4910") else 1,
            0 if x.get("favorite") else 1,
            -(x.get("uniqloPrice", 0) - x.get("price4910", 0)),
        )
    )

    if final_items:
        store = {
            "version": "1.2.0",
            "updatedAt": now_kst,
            "items": final_items,
        }
        with open(PRICES_PATH, "w", encoding="utf-8") as f:
            json.dump(store, f, ensure_ascii=False, indent=2)
        print(
            f"=== 완료: 총 {len(final_items)}개 저장 "
            f"(4910 실매칭 {matched_4910}건, {now_kst}) ==="
        )
    else:
        print("=== 경고: 수집된 상품이 없어 기존 prices.json을 유지합니다 ===")


if __name__ == "__main__":
    main()
