"""
유니클로 한국 공홈(MEN) + 4910 직구 가격 자동 갱신 스크립트 (v1.0.1)
- 버그 수정:
  1) 공홈 API의 실제 상품명(name)·카테고리·사이즈 재고(XL~4XL, 95~105)를 그대로 동기화
  2) flags.priceFlags(limitedOffer vs discount/priceDown)를 읽어 '기간한정'과 '가격인하'를 정확히 구분
- 기능 업그레이드:
  1) 유니클로 공홈 MEN 기간한정(limitedOffer) 및 가격인하(discount) 상품 자동 수집
  2) watchlist.json에 등록된 즐겨찾기 6자리 품번 자동 추적
  3) 4910(4910.kr) 서버 접근 가능 여부 1차 진단 로그 출력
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

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ko-KR,ko;q=0.9",
}

TARGET_TOP_SIZES = ["XL", "XXL", "3XL", "4XL"]
TARGET_BOTTOM_SIZES = ["95", "100", "105", "XL", "XXL", "3XL", "4XL"]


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


def detect_price_tag(item: dict, base_val: int | None, promo_val: int | None, fallback_flag: str = "") -> str:
    """
    유니클로 API의 flags.priceFlags / productFlags를 검사해
    '기간한정' vs '가격인하' vs '정가'를 정확히 판별합니다.
    """
    flags = item.get("flags") or {}
    all_flags = []
    if isinstance(flags, dict):
        all_flags.extend(flags.get("priceFlags") or [])
        all_flags.extend(flags.get("productFlags") or [])

    codes = set()
    names = []
    for fl in all_flags:
        if isinstance(fl, dict):
            code = str(fl.get("code", "")).strip()
            name = str(fl.get("name", "")).strip()
            if code:
                codes.add(code.lower())
            if name:
                names.append(name)

    joined_names = " ".join(names)

    # 1) 기간한정 우선 판별
    if "limitedoffer" in codes or "limited_offer" in codes or "기간한정" in joined_names:
        return "기간한정"
    # 2) 가격인하 판별 (유니클로 한국 API는 보통 code='discount' 또는 name='가격인하')
    if (
        "discount" in codes
        or "pricedown" in codes
        or "price_down" in codes
        or "markdown" in codes
        or "가격인하" in joined_names
    ):
        return "가격인하"
    # 3) 목록 조회 시 사용한 필터 기준 보정
    if fallback_flag == "limitedOffer":
        return "기간한정"
    if fallback_flag == "discount":
        return "가격인하"
    # 4) 할인가가 정가보다 낮으면 기본 가격인하 처리
    if promo_val and base_val and promo_val < base_val:
        return "가격인하"
    if promo_val:
        return "기간한정"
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
        # displayFlag가 False이면 품절/미노출인 경우가 많음 (없으면 True로 간주)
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


def is_men_or_unisex(item: dict) -> bool:
    """MEN 또는 남녀공용(UNISEX) 상품인지 판별합니다."""
    gender = str(item.get("genderName") or item.get("genderCategory") or "").upper()
    name = str(item.get("name") or "").upper()
    if any(k in gender for k in ("WOMEN", "KIDS", "BABY", "여성", "키즈", "베이비")):
        return False
    if any(k in gender for k in ("MEN", "UNISEX", "남성", "남녀공용")):
        return True
    if any(k in name for k in ("WOMEN", "여성", "키즈", "KIDS", "BABY", "베이비")):
        return False
    return True


def parse_uniqlo_item(it: dict, fallback_flag: str = "") -> dict | None:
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

    tag = detect_price_tag(it, base_val, promo_val, fallback_flag=fallback_flag)
    category = infer_category(raw_name)
    display_name = raw_name if raw_name.upper().startswith("MEN") else f"MEN {raw_name}"
    uniqlo_stock = parse_uniqlo_sizes(it, category)
    image_url = extract_image_url(it)

    return {
        "code": code,
        "name": display_name,
        "category": category,
        "uniqloPrice": current_price,
        "basePrice": base_val or current_price,
        "priceTag": tag,
        "uniqloStock": uniqlo_stock,
        "imageUrl": image_url,
        "genderName": str(it.get("genderName") or ""),
        "rawFlags": [
            f"{fl.get('code')}:{fl.get('name')}"
            for fl in ((it.get("flags") or {}).get("priceFlags") or [])
            if isinstance(fl, dict)
        ],
    }


def fetch_json(url: str) -> dict | None:
    """공통 GET JSON 호출 헬퍼."""
    req = Request(url, headers=HEADERS)
    try:
        with urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (URLError, HTTPError, ValueError) as exc:
        print(f"[INFO] 요청 건너뜀 ({url[:70]}...): {exc}")
        return None


def fetch_uniqlo_by_code(code: str) -> dict | None:
    """6자리 품번으로 유니클로 한국 공홈 단일 상품을 조회합니다."""
    url = f"https://www.uniqlo.com/kr/api/commerce/v5/ko/products?q={code}&limit=5"
    data = fetch_json(url)
    if not data:
        return None
    items = data.get("result", {}).get("items", [])
    for it in items:
        if extract_6digit_code(it) == code:
            return parse_uniqlo_item(it)
    return None


def fetch_uniqlo_by_flag(flag_code: str, limit: int = 24) -> list[dict]:
    """유니클로 한국 공홈에서 기간한정(limitedOffer) 또는 가격인하(discount) MEN 목록을 조회합니다."""
    url = (
        f"https://www.uniqlo.com/kr/api/commerce/v5/ko/products"
        f"?flagCodes={flag_code}&limit={limit}&offset=0"
    )
    data = fetch_json(url)
    if not data:
        return []
    raw_items = data.get("result", {}).get("items", [])
    parsed = []
    logged_sample = False
    for it in raw_items:
        if not is_men_or_unisex(it):
            continue
        p = parse_uniqlo_item(it, fallback_flag=flag_code)
        if p:
            if not logged_sample:
                print(
                    f"[DIAG] {flag_code} 첫 상품 샘플 -> {p['code']} | {p['name']} | "
                    f"gender={p['genderName']} | flags={p['rawFlags']} -> {p['priceTag']}"
                )
                logged_sample = True
            parsed.append(p)
    return parsed


def probe_4910(sample_code: str) -> None:
    """GitHub 서버에서 4910 웹페이지가 차단 없이 열리는지 1차 진단 로그를 출력합니다."""
    test_urls = [
        ("4910 검색", f"https://www.4910.kr/search?keyword={quote('유니클로 ' + sample_code)}"),
        ("4910 홈", "https://www.4910.kr/"),
    ]
    print("--- [4910 연결 진단 테스트] ---")
    for label, url in test_urls:
        req = Request(
            url,
            headers={
                "User-Agent": HEADERS["User-Agent"],
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "ko-KR,ko;q=0.9",
            },
        )
        try:
            with urlopen(req, timeout=12) as resp:
                body = resp.read().decode("utf-8", errors="ignore")
                has_next = "__NEXT_DATA__" in body
                has_code = sample_code in body
                print(
                    f"[4910-OK] {label}: HTTP {resp.status}, 길이={len(body):,}B, "
                    f"__NEXT_DATA__={has_next}, 품번포함={has_code}"
                )
        except HTTPError as exc:
            print(f"[4910-BLOCK] {label}: HTTP {exc.code} ({exc.reason})")
        except URLError as exc:
            print(f"[4910-ERR] {label}: {exc.reason}")
        time.sleep(1.0)


def merge_item(existing: dict | None, fresh: dict, is_favorite: bool = False) -> dict:
    """기존 항목(4910 가격/판매자/이력)을 보존하면서 공홈 최신 정보로 병합합니다."""
    base = dict(existing) if existing else {}
    new_price = fresh["uniqloPrice"]

    hist = base.get("priceHistory", [])
    if not isinstance(hist, list):
        hist = []
    if not hist or hist[-1] != new_price:
        hist.append(new_price)

    # 4910 가격이 아직 없는 신규 자동 수집 상품은 공홈가와 동일하게 두어 0원 오판 방지
    has_existing_4910 = existing is not None and int(base.get("price4910", 0)) > 0
    price_4910 = int(base["price4910"]) if has_existing_4910 else new_price
    ship_4910 = int(base.get("ship4910", 0)) if has_existing_4910 else 0
    seller = base.get("seller") if has_existing_4910 else {
        "name": "4910 확인 필요",
        "avgDays": 0,
        "salesCount": 0,
    }
    stock_4910 = base.get("stock4910") if has_existing_4910 else {
        k: True for k in fresh["uniqloStock"].keys()
    }

    note = base.get("note", "")
    if not has_existing_4910:
        note = "공홈 자동 수집 · 4910 가격 미연동"

    return {
        "id": base.get("id") or f"uq-{fresh['code']}",
        "name": fresh["name"],
        "code": fresh["code"],
        "category": fresh["category"],
        "favorite": bool(base.get("favorite", False) or is_favorite),
        "uniqloPrice": new_price,
        "priceTag": fresh["priceTag"],
        "price4910": price_4910,
        "ship4910": ship_4910,
        "priceHistory": hist[-14:],
        "uniqloStock": fresh["uniqloStock"],
        "stock4910": stock_4910,
        "seller": seller,
        "imageUrl": fresh.get("imageUrl") or base.get("imageUrl", ""),
        "note": note,
    }


def main() -> None:
    now_kst = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    print(f"=== U·49 가격 갱신 시작 ({now_kst} KST, v1.0.1) ===")

    # 1) 기존 prices.json 로드 (기존 4910 가격/판매자 정보 보존용)
    existing_by_code: dict[str, dict] = {}
    if PRICES_PATH.exists():
        with open(PRICES_PATH, "r", encoding="utf-8") as f:
            old_store = json.load(f)
        for it in old_store.get("items", []):
            c = str(it.get("code", "")).strip()
            if len(c) == 6 and c.isdigit():
                existing_by_code[c] = it

    # 2) watchlist.json 즐겨찾기 품번 로드
    watch_codes: list[str] = []
    if WATCHLIST_PATH.exists():
        with open(WATCHLIST_PATH, "r", encoding="utf-8") as f:
            wl = json.load(f)
        watch_codes = [
            str(c).strip()
            for c in wl.get("product_codes", [])
            if str(c).strip().isdigit() and len(str(c).strip()) == 6
        ]

    collected: dict[str, dict] = {}
    updated_count = 0

    # 3) 즐겨찾기(watchlist) 품번 우선 조회
    for code in watch_codes:
        time.sleep(random.uniform(1.2, 2.2))
        fresh = fetch_uniqlo_by_code(code)
        if fresh:
            collected[code] = merge_item(existing_by_code.get(code), fresh, is_favorite=True)
            updated_count += 1
            print(f"[WATCH-OK] {fresh['name']} ({code}) -> {fresh['uniqloPrice']:,}원 ({fresh['priceTag']})")
        elif code in existing_by_code:
            # 공홈 미조회 시 기존 항목 보존
            collected[code] = existing_by_code[code]

    # 4) 유니클로 공홈 MEN 기간한정(limitedOffer) & 가격인하(discount) 자동 수집
    for flag_code, label in (("limitedOffer", "기간한정"), ("discount", "가격인하")):
        time.sleep(random.uniform(1.5, 2.5))
        found = fetch_uniqlo_by_flag(flag_code, limit=24)
        print(f"[AUTO-{label}] MEN/공용 {len(found)}개 수집")
        for fresh in found[:12]:  # 섹션별 상위 12개 유지 (모바일 로딩 속도 최적화)
            code = fresh["code"]
            if code in collected:
                continue
            collected[code] = merge_item(existing_by_code.get(code), fresh, is_favorite=False)
            updated_count += 1

    # 5) 4910 접근 진단 (수집된 첫 품번 또는 470549 사용)
    sample_code = next(iter(collected.keys()), "470549")
    probe_4910(sample_code)

    # 6) 안전 저장 (1건도 못 가져왔을 때는 기존 파일 보존)
    if collected:
        final_items = list(collected.values())
        store = {
            "version": "1.0.1",
            "updatedAt": now_kst,
            "items": final_items,
        }
        with open(PRICES_PATH, "w", encoding="utf-8") as f:
            json.dump(store, f, ensure_ascii=False, indent=2)
        print(f"=== 완료: 총 {len(final_items)}개 저장 (신규/갱신 {updated_count}건, {now_kst}) ===")
    else:
        print("=== 경고: 수집된 상품이 없어 기존 prices.json을 그대로 유지합니다 ===")


if __name__ == "__main__":
    main()
