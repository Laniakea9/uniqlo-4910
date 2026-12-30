"""
UNIQLO 한국 + 4910 직구 가격 PC · 모바일(Termux) 공용 순수 파이썬 동기화 스크립트 (v2.0.3)
- 브라우저(Playwright/크롬)나 외부 pip 패키지 없이 파이썬 기본 라이브러리만으로 동작합니다.
- 기간한정 전체 수집(offset 페이지네이션) + 가격인하 고유 6자리 상품번호 최대 40개(성별 잔여 몫 자동 배분).
- 유니클로 옵션할인(priceGroup) 복합 키(code-priceGroup) 분리 수집, 판매 사이즈 범위 표기, 직통 URL.
- 4910 단독 장애/급감 시 기존 4910 가격·판매자·교차 상품 보존(price4910Stale) 및 당일 priceLog.p 오염 방지.
- GitHub 통신 SSL 인증서 검증 강제(unverified 폴백 금지), 업로드 실패/409 충돌 시 sys.exit(1) 반환.
- watchlist.json(items/codes/product_codes) 기준 1:1 관심 상품(favorite) 동기화.
"""

import base64
import http.client
import json
import random
import re
import ssl
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.error import URLError, HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

# ===== 사용자 저장소 설정 =====
GITHUB_OWNER = "Laniakea9"
GITHUB_REPO = "uniqlo-4910"
GITHUB_BRANCH = "main"
# ==============================

SCRIPT_VERSION = "2.0.3"
KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent
LOCAL_PRICES_PATH = ROOT / "prices.json"
TOKEN_PATH = ROOT / "github_token.txt"

DISCOUNT_UNIQUE_CODE_CAP = 40
DISCOUNT_MEN_QUOTA = 24
DISCOUNT_WOMEN_QUOTA = 16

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

TARGET_TOP_SIZES = ["XS", "S", "M", "L", "XL", "XXL", "3XL", "4XL"]
TARGET_BOTTOM_ALPHA_SIZES = ["XS", "S", "M", "L", "XL", "XXL", "3XL", "4XL"]
TARGET_BOTTOM_CM_SIZES = ["73", "76", "79", "82", "85", "88", "91", "95", "100", "105"]
TARGET_BOTTOM_INCH_SIZES = [
    "22", "23", "24", "25", "26", "27", "28", "29", "30",
    "31", "32", "33", "34", "35", "36", "37", "38", "39", "40", "41", "42",
]
TARGET_BOTTOM_SIZES = TARGET_BOTTOM_ALPHA_SIZES + TARGET_BOTTOM_CM_SIZES + TARGET_BOTTOM_INCH_SIZES


def load_github_token() -> str:
    if not TOKEN_PATH.exists():
        return ""
    for line in TOKEN_PATH.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            return s
    return ""


def normalize_price_group(pg) -> str:
    s = str(pg if pg is not None else "00").strip()
    if not s:
        return "00"
    if s.isdigit() and len(s) == 1:
        return s.zfill(2)
    return s


def make_item_key(code: str, price_group: str = "00") -> str:
    return f"{str(code).strip()}-{normalize_price_group(price_group)}"


def parse_price_int(val) -> int:
    if isinstance(val, (int, float)):
        return int(val)
    if not val:
        return 0
    digits = re.sub(r"[^\d]", "", str(val))
    return int(digits) if digits else 0


def extract_6digit_code(item: dict) -> str:
    for key in ("l1Id", "productId"):
        val = str(item.get(key, ""))
        m = re.search(r"(\d{6})", val)
        if m:
            return m.group(1)
    return ""


def _extract_official_category_text(item: dict | None) -> str:
    """UNIQLO API 응답에 공식 카테고리 정보가 있으면 텍스트로 합칩니다."""
    if not isinstance(item, dict):
        return ""
    parts: list[str] = []
    for key in ("className", "departmentName", "categoryName", "l1CategoryName"):
        v = item.get(key)
        if isinstance(v, str) and v.strip():
            parts.append(v.strip())
    cats = item.get("categories") or item.get("breadcrumbs")
    if isinstance(cats, list):
        for c in cats:
            if isinstance(c, dict):
                for subk in ("name", "title", "categoryName"):
                    sv = c.get(subk)
                    if isinstance(sv, str) and sv.strip():
                        parts.append(sv.strip())
            elif isinstance(c, str) and c.strip():
                parts.append(c.strip())
    return " ".join(parts).upper()


def infer_category(name: str, item: dict | None = None) -> str:
    n = str(name or "").upper()
    official = _extract_official_category_text(item)

    if any(k in n for k in ("히트텍", "HEATTECH")) or any(k in official for k in ("히트텍", "HEATTECH")):
        return "히트텍"
    # 명시적 하의(팬츠/바지 등)는 먼저 판별
    if any(k in n for k in ("팬츠", "바지", "치노", "슬랙스", "조거", "쇼츠", "트라우저")):
        return "팬츠"
    # 옷 종류(아우터)를 소재(데님/진)보다 먼저 판별해 '데님트러커재킷' 오분류 방지
    if any(k in n for k in ("파카", "다운", "자켓", "재킷", "코트", "블루종", "점퍼", "패딩", "PUFFTECH", "베스트", "트렌치", "아우터")):
        return "아우터"
    if any(k in n for k in ("후리스", "플리스", "니트", "스웨터", "가디건", "캐시미어", "램스울", "메리노", "폴로")):
        return "니트/후리스"
    # 셔츠/스커트/가방/잡화는 데님·진 소재여도 팬츠로 분류하지 않음
    if any(k in n for k in ("셔츠", "스커트", "원피스", "드레스", "백", "가방", "모자", "캡", "벨트")):
        return "기타"
    if any(k in n for k in ("진", "데님")):
        return "팬츠"

    # 상품명 키워드로 결정되지 않으면 공식 분류 텍스트 활용
    if official:
        if any(k in official for k in ("아우터", "OUTER", "JACKET", "COAT")):
            return "아우터"
        if any(k in official for k in ("팬츠", "하의", "BOTTOM", "PANTS", "JEANS")):
            return "팬츠"
        if any(k in official for k in ("니트", "후리스", "스웨터", "KNIT", "FLEECE", "SWEATER")):
            return "니트/후리스"
    return "기타"


def detect_flags_info(
    item: dict,
    item_key: str,
    base_val: int | None,
    promo_val: int | None,
    limited_keys: set[str],
    discount_keys: set[str],
    fallback_flag: str = "",
) -> tuple[str, bool]:
    flags = item.get("flags") or {}
    all_flags = []
    if isinstance(flags, dict):
        all_flags.extend(flags.get("priceFlags") or [])
        all_flags.extend(flags.get("productFlags") or [])
    fcodes = {str(fl.get("code", "")).strip().lower() for fl in all_flags if isinstance(fl, dict)}
    fnames = " ".join(str(fl.get("name", "")).strip() for fl in all_flags if isinstance(fl, dict))
    is_option_discount = ("옵션할인" in fnames) or any("option" in c for c in fcodes)

    if item_key in limited_keys or fallback_flag == "limitedOffer":
        return "기간한정", is_option_discount
    if item_key in discount_keys or fallback_flag == "discount":
        return ("옵션할인" if is_option_discount else "가격인하"), is_option_discount
    if "limitedoffer" in fcodes or "기간한정" in fnames:
        return "기간한정", is_option_discount
    if is_option_discount:
        return "옵션할인", True
    if any(c in fcodes for c in ("discount", "pricedown", "price_down", "markdown")) or "가격인하" in fnames:
        return "가격인하", False
    if promo_val and (not base_val or promo_val < base_val):
        return "가격인하", False
    return "정가", False


UNIQLO_COLOR_HEX = {
    # 00~09: 화이트 / 그레이 / 블랙
    "00": "#f8f7f4", "01": "#f3efe6", "02": "#e5e3de", "03": "#c9c7c2", "04": "#a8a6a1",
    "05": "#8a8884", "06": "#6e6d6a", "07": "#555452", "08": "#383735", "09": "#1c1917",
    # 10~19: 핑크 / 레드 / 와인
    "10": "#f6d8dc", "11": "#eba9b4", "12": "#df7d8f", "13": "#d65a6d", "14": "#c93b4b",
    "15": "#b91c1c", "16": "#991b1b", "17": "#7f1d24", "18": "#6b1d2b", "19": "#4a1621",
    # 20~29: 오렌지 / 테라코타
    "20": "#fbe6d4", "21": "#f6d0ab", "22": "#f2b680", "23": "#eb9b59", "24": "#e07a3c",
    "25": "#d4692f", "26": "#c65e2a", "27": "#b85626", "28": "#9a4620", "29": "#7c3718",
    # 30~39: 내추럴 / 베이지 / 카키 / 브라운
    "30": "#ede5d8", "31": "#d9ccb8", "32": "#c4b299", "33": "#b39d80", "34": "#9e8568",
    "35": "#7c5e42", "36": "#684b34", "37": "#543b29", "38": "#3f2c1f", "39": "#2e2017",
    # 40~49: 크림 / 옐로우 / 머스타드
    "40": "#fbf5d8", "41": "#f7ecba", "42": "#f2e096", "43": "#edd272", "44": "#e5c052",
    "45": "#d4a93b", "46": "#c2952e", "47": "#ad8125", "48": "#946c1d", "49": "#7a5816",
    # 50~59: 라이트그린 / 그린 / 올리브 / 다크그린
    "50": "#d8e8d4", "51": "#bdd7b8", "52": "#9ec29d", "53": "#7ba379", "54": "#5b875e",
    "55": "#48724c", "56": "#3f5e42", "57": "#4b5548", "58": "#2f4032", "59": "#1f2e24",
    # 60~69: 라이트블루 / 블루 / 데님 / 네이비
    "60": "#dce9f5", "61": "#c5d9e8", "62": "#9fc0dc", "63": "#78a2c7", "64": "#5382ad",
    "65": "#366694", "66": "#275078", "67": "#1e3e63", "68": "#1b2e4d", "69": "#162038",
    # 70~79: 라벤더 / 퍼플 / 다크퍼플
    "70": "#ebe3f2", "71": "#d8c8e6", "72": "#c5add9", "73": "#b093c9", "74": "#967bb5",
    "75": "#7e649e", "76": "#695088", "77": "#584273", "78": "#47355e", "79": "#36264a",
}


def guess_color_hex(display_code: str, name: str) -> str:
    dc = str(display_code or "").strip().zfill(2)[:2]
    if dc in UNIQLO_COLOR_HEX:
        return UNIQLO_COLOR_HEX[dc]
    n = str(name or "").upper()
    is_light = "LIGHT" in n
    is_dark = "DARK" in n
    if any(k in n for k in ("PURPLE", "LAVENDER", "VIOLET", "LILAC")):
        return "#c5add9" if is_light else ("#47355e" if is_dark else "#7e649e")
    if any(k in n for k in ("PINK", "ROSE")):
        return "#f6d8dc" if is_light else "#df7d8f"
    if any(k in n for k in ("RED", "WINE", "BURGUNDY")):
        return "#6b1d2b" if (is_dark or "WINE" in n or "BURGUNDY" in n) else "#b91c1c"
    if any(k in n for k in ("ORANGE", "CORAL", "TERRACOTTA")):
        return "#f6d0ab" if is_light else ("#9a4620" if is_dark else "#e07a3c")
    if any(k in n for k in ("YELLOW", "MUSTARD", "GOLD")):
        return "#f7ecba" if is_light else ("#ad8125" if (is_dark or "MUSTARD" in n) else "#e5c052")
    if any(k in n for k in ("OLIVE", "GREEN", "MINT")):
        return "#bdd7b8" if (is_light or "MINT" in n) else ("#2f4032" if is_dark else "#4b5548")
    if any(k in n for k in ("NAVY", "BLUE", "DENIM", "INDIGO")):
        return "#c5d9e8" if is_light else ("#162038" if (is_dark or "NAVY" in n) else "#2d5580")
    if any(k in n for k in ("BROWN", "CHOCOLATE", "CAMEL")):
        return "#9e8568" if is_light else ("#3f2c1f" if is_dark else "#684b34")
    if any(k in n for k in ("BEIGE", "KHAKI", "TAN")):
        return "#d9ccb8" if is_light else "#c4b299"
    if any(k in n for k in ("WHITE", "NATURAL", "CREAM", "IVORY")):
        return "#f3efe6"
    if any(k in n for k in ("GRAY", "GREY", "CHARCOAL")):
        return "#c9c7c2" if is_light else ("#383735" if (is_dark or "CHARCOAL" in n) else "#8a8884")
    if "BLACK" in n:
        return "#1c1917"
    return "#8c857b"


def normalize_size_name(raw: str) -> str:
    s = str(raw or "").strip().upper()
    return re.sub(r"^(MEN|WOMEN|UNISEX)\s+", "", s).strip()


def extract_size_code_map(item: dict) -> dict[str, str]:
    """상품 목록 API의 sizes 배열에서 displayCode/code -> 사이즈명(S, XL, 32 등) 매핑을 추출합니다."""
    mapping: dict[str, str] = {}
    sizes = item.get("sizes") or []
    if not isinstance(sizes, list):
        return mapping
    for sz in sizes:
        if not isinstance(sz, dict):
            continue
        name = normalize_size_name(sz.get("name", ""))
        if not name:
            continue
        dcode = str(sz.get("displayCode") or "").strip()
        scode = str(sz.get("code") or "").strip()
        if dcode:
            mapping[dcode] = name
        if scode:
            mapping[scode] = name
    return mapping


def parse_uniqlo_sizes(item: dict, category: str) -> tuple[dict[str, bool], list[str]]:
    """판매 대상 사이즈 목록(ordered_all)과 기본 재고 맵을 분리해 반환합니다."""
    target_keys = TARGET_BOTTOM_SIZES if category == "팬츠" else TARGET_TOP_SIZES
    target_set = set(target_keys)
    found: dict[str, bool] = {}
    sizes = item.get("sizes") or []
    if isinstance(sizes, list):
        for sz in sizes:
            if not isinstance(sz, dict):
                continue
            raw_name = normalize_size_name(sz.get("name", ""))
            if raw_name in target_set:
                available = bool(sz.get("displayFlag", True))
                found[raw_name] = found.get(raw_name, False) or available
    ordered_all = [k for k in target_keys if k in found]
    if ordered_all:
        return {k: found[k] for k in ordered_all}, ordered_all
    return {}, []


def format_size_range(size_list: list[str]) -> str:
    if not size_list:
        return ""
    if len(size_list) == 1:
        return size_list[0]
    return f"{size_list[0]}~{size_list[-1]}"


def parse_uniqlo_colors(item: dict, fallback_stock: dict[str, bool]) -> list[dict]:
    colors = item.get("colors") or []
    images = item.get("images") or {}
    main_imgs = images.get("main") if isinstance(images, dict) else {}
    variants: list[dict] = []
    if not isinstance(colors, list):
        return variants
    for c in colors:
        if not isinstance(c, dict):
            continue
        if c.get("displayFlag") is False:
            continue
        dcode = str(c.get("displayCode") or "").strip()
        cname = str(c.get("name") or dcode).strip()
        if not dcode and not cname:
            continue
        img_url = ""
        if isinstance(main_imgs, dict) and dcode in main_imgs:
            v = main_imgs[dcode]
            if isinstance(v, dict) and v.get("image"):
                img_url = str(v["image"])
            elif isinstance(v, str) and v.startswith("http"):
                img_url = v
        variants.append({
            "code": dcode,
            "name": cname,
            "hex": guess_color_hex(dcode, cname),
            "imageUrl": img_url,
            "uniqloStock": dict(fallback_stock),
        })
    return variants


def make_ssl_context(allow_unverified: bool = False) -> ssl.SSLContext:
    """윈도우 Python 3.13+의 엄격한 X509 검사 호환 SSL 컨텍스트. GitHub 통신에는 allow_unverified=False만 사용."""
    if allow_unverified:
        return ssl._create_unverified_context()
    ctx = ssl.create_default_context()
    if hasattr(ssl, "VERIFY_X509_STRICT"):
        ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return ctx


def is_cert_error(exc: Exception | object) -> bool:
    if exc is None:
        return False
    if isinstance(exc, ssl.SSLCertVerificationError):
        return True
    reason = getattr(exc, "reason", None)
    if reason is not None and reason is not exc and is_cert_error(reason):
        return True
    msg = str(exc)
    return "CERTIFICATE_VERIFY_FAILED" in msg


def read_error_snippet(exc: HTTPError, max_bytes: int = 180) -> str:
    """HTTP 오류 본문을 안전하게 일부만 읽습니다. 읽기 실패 시 빈 문자열을 반환해 원래 HTTP 상태를 보존합니다."""
    try:
        raw = exc.read(max_bytes)
        if isinstance(raw, bytes):
            return raw.decode("utf-8", errors="ignore").replace("\n", " ").strip()
    except Exception:
        return ""
    return ""


def fetch_raw_bytes(
    url: str,
    headers: dict,
    *,
    strict_ssl: bool = False,
    retries: int = 2,
    timeout: int = 15,
) -> tuple[bytes | None, str]:
    """GET 요청으로 원시 바이트를 가져옵니다. 인증서 검증 실패(SSLCertVerificationError)는 최우선 중단합니다."""
    req = Request(url, headers=headers)
    ssl_modes = (False,) if strict_ssl else (False, True)
    last_err = ""

    for allow_unverified in ssl_modes:
        for attempt in range(retries + 1):
            try:
                with urlopen(req, timeout=timeout, context=make_ssl_context(allow_unverified)) as resp:
                    return resp.read(), ""
            except HTTPError as exc:
                last_err = f"HTTP {exc.code}"
                if exc.code in (500, 502, 503, 504) and attempt < retries:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                _ = read_error_snippet(exc)
                print(f"[INFO] HTTP {exc.code} 건너뜀 ({url[:65]}... · 시도 {attempt + 1}/{retries + 1})")
                return None, last_err
            except ssl.SSLCertVerificationError as exc:
                if strict_ssl:
                    print(f"[SSL-ERR] 인증서 검증 실패로 요청을 중단합니다 ({url[:65]}...): {exc}")
                    return None, "SSL_CERT_ERROR"
                if not allow_unverified:
                    break
                print(f"[INFO] SSL 오류 건너뜀 ({url[:65]}...): {exc}")
                return None, "SSL_CERT_ERROR"
            except (URLError, TimeoutError, http.client.HTTPException, ConnectionError, ssl.SSLError) as exc:
                if is_cert_error(exc):
                    if strict_ssl:
                        print(f"[SSL-ERR] 인증서 검증 실패로 요청을 중단합니다 ({url[:65]}...): {exc}")
                        return None, "SSL_CERT_ERROR"
                    if not allow_unverified:
                        break
                    print(f"[INFO] SSL 오류 건너뜀 ({url[:65]}...): {exc}")
                    return None, "SSL_CERT_ERROR"
                last_err = f"{type(exc).__name__}: {exc}"
                if attempt < retries:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                print(f"[INFO] 요청 건너뜀 ({url[:65]}... · 시도 {attempt + 1}/{retries + 1}): {last_err}")
                return None, last_err
            except OSError as exc:
                if is_cert_error(exc):
                    if strict_ssl:
                        print(f"[SSL-ERR] 인증서 검증 실패로 요청을 중단합니다 ({url[:65]}...): {exc}")
                        return None, "SSL_CERT_ERROR"
                    if not allow_unverified:
                        break
                    return None, "SSL_CERT_ERROR"
                last_err = f"OS_ERROR: {exc}"
                print(f"[INFO] 비일시적 OS 오류로 중단 ({url[:65]}...): {exc}")
                return None, last_err
    return None, last_err or "UNKNOWN_ERROR"


def fetch_json(
    url: str,
    headers: dict,
    *,
    strict_ssl: bool = False,
    retries: int = 2,
    timeout: int = 15,
) -> tuple[dict | list | None, str]:
    """JSON GET 요청. 네트워크 예외와 JSON 해석 예외를 완전히 분리합니다."""
    raw_bytes, err = fetch_raw_bytes(
        url,
        headers,
        strict_ssl=strict_ssl,
        retries=retries,
        timeout=timeout,
    )
    if err or raw_bytes is None:
        return None, err or "EMPTY_RESPONSE"
    try:
        return json.loads(raw_bytes.decode("utf-8")), ""
    except (UnicodeDecodeError, ValueError) as exc:
        print(f"[INFO] JSON 파싱 건너뜀 ({url[:65]}...): {exc}")
        return None, f"JSON_ERROR: {exc}"


def fetch_uniqlo_color_stocks(
    product_id: str,
    price_group: str,
    category: str,
    size_code_map: dict[str, str] | None = None,
) -> tuple[dict[str, dict[str, bool]] | None, str, bool]:
    """UNIQLO v5 L2 상세 재고 API에서 색상별 사이즈 재고, 가격 플래그, 옵션할인 여부를 조회합니다."""
    if not product_id:
        return None, "", False
    pg = normalize_price_group(price_group)
    url = (
        f"https://www.uniqlo.com/kr/api/commerce/v5/ko/products/{quote(product_id)}"
        f"/price-groups/{quote(pg)}/l2s?withPrices=false&withStocks=true&includePreviousPrice=false"
    )
    data, _ = fetch_json(url, UNIQLO_HEADERS, strict_ssl=False, retries=1)
    if not data:
        return None, "", False
    res = data.get("result") or {}
    l2s = res.get("l2s") or []
    stocks = res.get("stocks") or {}
    if not isinstance(l2s, list) or not isinstance(stocks, dict):
        return None, "", False

    smap = size_code_map or {}
    target_keys = TARGET_BOTTOM_SIZES if category == "팬츠" else TARGET_TOP_SIZES
    target_set = set(target_keys)
    seen_sizes: set[str] = set()
    raw_by_color: dict[str, dict[str, bool]] = {}
    detected_tag = ""
    detected_opt = False

    for entry in l2s:
        if not isinstance(entry, dict):
            continue
        eflags = (entry.get("flags") or {}).get("priceFlags") or []
        for fl in eflags:
            if not isinstance(fl, dict):
                continue
            fc = str(fl.get("code") or "").strip().lower()
            fn = str(fl.get("name") or "")
            if "옵션할인" in fn or "option" in fc:
                detected_opt = True
            if not detected_tag:
                if "limitedoffer" in fc or "기간한정" in fn:
                    detected_tag = "기간한정"
                elif fc in ("discount", "pricedown", "price_down", "markdown") or "가격인하" in fn:
                    detected_tag = "가격인하"

        l2_id = str(entry.get("l2Id") or "")
        col = entry.get("color") or {}
        sz = entry.get("size") or {}
        dcode = str(col.get("displayCode") or "").strip()
        sz_name = normalize_size_name(sz.get("name", ""))
        if not sz_name:
            sz_dcode = str(sz.get("displayCode") or "").strip()
            sz_scode = str(sz.get("code") or "").strip()
            sz_name = smap.get(sz_dcode) or smap.get(sz_scode) or ""
        if not dcode or sz_name not in target_set:
            continue
        seen_sizes.add(sz_name)
        st = stocks.get(l2_id) or {}
        status_code = str(st.get("statusCode") or "").upper()
        qty = st.get("quantity")
        in_stock = status_code in ("IN_STOCK", "LOW_STOCK") or (isinstance(qty, (int, float)) and qty > 0)
        cmap = raw_by_color.setdefault(dcode, {})
        cmap[sz_name] = cmap.get(sz_name, False) or in_stock

    if detected_opt and detected_tag != "기간한정":
        detected_tag = "옵션할인"
    if not raw_by_color:
        return None, detected_tag, detected_opt
    ordered_sizes = [k for k in target_keys if k in seen_sizes]
    return (
        {
            dcode: {sk: bool(cmap.get(sk, False)) for sk in ordered_sizes}
            for dcode, cmap in raw_by_color.items()
        },
        detected_tag,
        detected_opt,
    )


def extract_image_url(item: dict) -> str:
    images = item.get("images") or {}
    main_imgs = images.get("main") if isinstance(images, dict) else None
    if isinstance(main_imgs, dict):
        for val in main_imgs.values():
            if isinstance(val, dict) and val.get("image"):
                return str(val["image"])
            if isinstance(val, str) and val.startswith("http"):
                return val
    return ""


def detect_uniqlo_gender(item: dict) -> str:
    """UNIQLO 공식 성별 분류(MEN / WOMEN / UNISEX / KIDS)를 반환합니다."""
    gender = str(item.get("genderName") or item.get("genderCategory") or "").upper()
    name = str(item.get("name") or "").upper()
    if any(k in gender for k in ("KIDS", "BABY", "키즈", "베이비")):
        return "KIDS"
    if any(k in gender for k in ("UNISEX", "남녀공용")):
        return "UNISEX"
    if any(k in gender for k in ("WOMEN", "여성")):
        return "WOMEN"
    if any(k in gender for k in ("MEN", "남성")):
        return "MEN"
    if any(k in name for k in ("KIDS", "BABY", "키즈", "베이비")):
        return "KIDS"
    if any(k in name for k in ("WOMEN", "여성")):
        return "WOMEN"
    return "UNISEX"


def build_uniqlo_url(product_id: str, price_group: str, code: str) -> str:
    pg = normalize_price_group(price_group)
    if product_id:
        return f"https://www.uniqlo.com/kr/ko/products/{quote(product_id)}/{quote(pg)}"
    return f"https://www.uniqlo.com/kr/ko/search/?q={quote(code)}"


def parse_uniqlo_item(
    it: dict,
    limited_keys: set[str],
    discount_keys: set[str],
    fallback_flag: str = "",
) -> dict | None:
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
    gender = detect_uniqlo_gender(it)
    if gender == "KIDS":
        return None
    product_id = str(it.get("productId") or "").strip()
    price_group = normalize_price_group(it.get("priceGroup"))
    item_key = make_item_key(code, price_group)
    tag, is_opt = detect_flags_info(it, item_key, base_val, promo_val, limited_keys, discount_keys, fallback_flag)
    category = infer_category(raw_name, it)
    clean_name = re.sub(r"^(MEN|WOMEN|UNISEX)\s+", "", raw_name, flags=re.I).strip()
    fallback_stock, target_sizes = parse_uniqlo_sizes(it, category)
    return {
        "code": code,
        "productId": product_id,
        "priceGroup": price_group,
        "itemKey": item_key,
        "name": clean_name or raw_name,
        "baseName": clean_name or raw_name,
        "gender": gender,
        "category": category,
        "uniqloPrice": current_price,
        "basePrice": base_val or current_price,
        "priceTag": tag,
        "isOptionDiscount": is_opt,
        "targetSizes": target_sizes,
        "sizeRangeLabel": format_size_range(target_sizes),
        "uniqloStock": fallback_stock,
        "sizeCodeMap": extract_size_code_map(it),
        "colorVariants": parse_uniqlo_colors(it, fallback_stock),
        "imageUrl": extract_image_url(it),
        "urlUniqlo": build_uniqlo_url(product_id, price_group, code),
    }


def fetch_uniqlo_by_code(
    code: str,
    limited_keys: set[str],
    discount_keys: set[str],
) -> list[dict]:
    """같은 6자리 상품번호의 모든 priceGroup 상품을 리스트로 반환합니다."""
    url = f"https://www.uniqlo.com/kr/api/commerce/v5/ko/products?q={quote(code)}&limit=12"
    data, _ = fetch_json(url, UNIQLO_HEADERS, strict_ssl=False, retries=1)
    if not data:
        return []
    results: list[dict] = []
    seen_keys: set[str] = set()
    for it in data.get("result", {}).get("items", []):
        if extract_6digit_code(it) != code:
            continue
        p = parse_uniqlo_item(it, limited_keys, discount_keys)
        if p and p["itemKey"] not in seen_keys:
            seen_keys.add(p["itemKey"])
            results.append(p)
    return results


def fetch_uniqlo_by_flag(flag_code: str, page_size: int = 80, max_pages: int = 10) -> tuple[list[dict], bool]:
    """offset 페이지네이션으로 UNIQLO 플래그 상품 전체를 수집합니다(반복 페이지·상한 도달·아동 전용 중간 페이지 처리)."""
    parsed: list[dict] = []
    seen_keys: set[str] = set()
    prev_page_sig: tuple[str, ...] | None = None
    partial_err = False

    for page_idx in range(max_pages):
        offset = page_idx * page_size
        url = (
            f"https://www.uniqlo.com/kr/api/commerce/v5/ko/products"
            f"?flagCodes={quote(flag_code)}&limit={page_size}&offset={offset}"
        )
        data, err = fetch_json(url, UNIQLO_HEADERS, strict_ssl=False, retries=2, timeout=15)
        if not isinstance(data, dict):
            if page_idx > 0 or err:
                partial_err = True
                print(f"[WARN] UNIQLO {flag_code} offset={offset} 조회 실패({err}); 수집된 {len(parsed)}건까지 사용")
            break
        raw_items = (data.get("result") or {}).get("items") or []
        if not raw_items:
            break
        page_sig = tuple(
            make_item_key(extract_6digit_code(x), x.get("priceGroup"))
            for x in raw_items
            if isinstance(x, dict)
        )
        if prev_page_sig is not None and page_sig == prev_page_sig:
            partial_err = True
            print(f"[WARN] UNIQLO {flag_code} offset={offset} 반복 페이지 감지; 불완전 응답으로 중단")
            break
        prev_page_sig = page_sig

        for it in raw_items:
            if detect_uniqlo_gender(it) == "KIDS":
                continue
            p = parse_uniqlo_item(it, set(), set(), fallback_flag=flag_code)
            if p and p["itemKey"] not in seen_keys:
                seen_keys.add(p["itemKey"])
                parsed.append(p)

        # 원본 페이지가 page_size 미만이면 마지막 페이지. 중간 페이지가 모두 아동 상품이어도 원본이 가득 찼으면 다음 페이지 확인
        if len(raw_items) < page_size:
            break
        if page_idx == max_pages - 1:
            partial_err = True
            print(f"[WARN] UNIQLO {flag_code} max_pages={max_pages} 상한 도달(원본 {len(raw_items)}건); 추가 페이지 누락 가능")
            break
        time.sleep(random.uniform(0.35, 0.7))

    return parsed, partial_err


def select_discount_items(
    discount_list: list[dict],
    already_codes: set[str],
    max_unique_codes: int = DISCOUNT_UNIQUE_CODE_CAP,
    men_quota: int = DISCOUNT_MEN_QUOTA,
    women_quota: int = DISCOUNT_WOMEN_QUOTA,
) -> list[dict]:
    """신규 고유 6자리 상품번호 최대 40개를 성별 배분하고, 이미 수집된 상품번호의 추가 priceGroup도 한도와 별도로 합칩니다."""
    by_code: dict[str, list[dict]] = {}
    men_codes: list[str] = []
    women_codes: list[str] = []
    extra_existing_groups: list[dict] = []
    for it in discount_list:
        c = it["code"]
        by_code.setdefault(c, []).append(it)
        if c in already_codes:
            extra_existing_groups.append(it)
            continue
        if it["gender"] in ("MEN", "UNISEX") and c not in men_codes and c not in women_codes:
            men_codes.append(c)
        elif it["gender"] == "WOMEN" and c not in women_codes and c not in men_codes:
            women_codes.append(c)

    pick_men = men_codes[:men_quota]
    pick_women = women_codes[:women_quota]
    rem_men = men_quota - len(pick_men)
    rem_women = women_quota - len(pick_women)
    if rem_men > 0:
        pick_women.extend(women_codes[len(pick_women):len(pick_women) + rem_men])
    if rem_women > 0:
        pick_men.extend(men_codes[len(pick_men):len(pick_men) + rem_women])

    selected_codes = (pick_men + pick_women)[:max_unique_codes]
    out: list[dict] = list(extra_existing_groups)
    for c in selected_codes:
        out.extend(by_code.get(c) or [])
    return out


def parse_4910_goods_entry(entry: dict) -> dict | None:
    item = entry.get("item") or {}
    analytics = (entry.get("logging") or {}).get("analytics") or {}
    render_data = (entry.get("render") or {}).get("data") or {}
    sno = item.get("sno") or analytics.get("GOODS_SNO")
    name = str(item.get("name") or analytics.get("GOODS_NAME") or render_data.get("name") or "").strip()
    if not sno or not name:
        return None
    if any(k in name.upper() for k in ("키즈", "KIDS", "베이비", "BABY")):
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
    return {
        "sno": str(sno),
        "name": name,
        "codes": codes,
        "price4910": best_price,
        "salesPrice": sales_price or best_price,
        "ship4910": 0,
        "freeShipping": free_shipping,
        "sellerName": str(analytics.get("MARKET_NAME") or "4910 판매자").strip(),
        "reviewCount": int(analytics.get("REVIEW_COUNT") or 0),
        "reviewRating": int(analytics.get("REVIEW_RATING") or 0),
        "likeCount": int(analytics.get("LIKE_COUNT") or 0),
        "url4910": f"https://www.4910.kr/goods/{sno}",
    }


class Client4910:
    TOKEN_URL = "https://api.a-bly.com/api/v2/anonymous/token/"

    def __init__(self) -> None:
        self._headers: dict[str, str] = {
            "User-Agent": UNIQLO_HEADERS["User-Agent"],
            **ABLY_BASE_HEADERS,
        }
        self.ready = False

    def _refresh_token(self) -> bool:
        for attempt in range(2):
            try:
                req = Request(self.TOKEN_URL, headers=self._headers)
                with urlopen(req, timeout=15, context=make_ssl_context(False)) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                tok = (
                    data.get("token")
                    or data.get("anonymous_token")
                    or (data.get("data") or {}).get("token")
                    or ""
                )
                if tok:
                    self._headers["x-anonymous-token"] = str(tok)
                    return True
            except Exception as exc:
                if is_cert_error(exc):
                    print(f"[4910-SSL-ERR] 비회원 토큰 인증서 오류: {exc}")
                    return False
                if attempt == 0:
                    time.sleep(1.0)
                    continue
                print(f"[4910-ERR] 비회원 토큰 발급 실패: {exc}")
        return False

    def start(self) -> bool:
        if self._refresh_token():
            print("[4910-SESSION] 한국 IP 순수 파이썬 비회원 토큰 발급 완료 (브라우저 불필요)")
            self.ready = True
            return True
        self.ready = False
        return False

    def search_goods(self, query: str, limit: int = 12) -> tuple[list[dict], bool]:
        """(검색 결과 리스트, 통신 성공 여부)를 반환해 정상 미등록(0건)과 장애를 구분합니다."""
        if not self.ready:
            return [], False
        url = (
            "https://api.a-bly.com/aglo/api/search/goods/"
            f"?sorting_type=RECOMMEND&query={quote(query)}&search_type=DIRECT&member_gender=ALL&limit={limit}"
        )
        for attempt in range(2):
            try:
                req = Request(url, headers=self._headers)
                with urlopen(req, timeout=15, context=make_ssl_context(False)) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                        if not isinstance(data, dict) or "goods_list" not in data:
                            return [], False
                        goods = [p for e in (data.get("goods_list") or []) if (p := parse_4910_goods_entry(e))]
                        return goods, True
            except HTTPError as exc:
                if exc.code == 401 and attempt == 0 and self._refresh_token():
                    continue
                if exc.code in (500, 502, 503, 504) and attempt == 0:
                    time.sleep(1.0)
                    continue
                snippet = read_error_snippet(exc, 120)
                print(f"[4910-INFO] HTTP {exc.code} ({query}){': ' + snippet if snippet else ''}")
                return [], False
            except ssl.SSLCertVerificationError as exc:
                print(f"[4910-SSL-ERR] 인증서 오류 ({query}): {exc}")
                return [], False
            except (URLError, TimeoutError, http.client.HTTPException, ConnectionError, ssl.SSLError) as exc:
                if is_cert_error(exc):
                    print(f"[4910-SSL-ERR] 인증서 오류 ({query}): {exc}")
                    return [], False
                if attempt == 0:
                    time.sleep(1.0)
                    continue
                print(f"[4910-INFO] 검색 실패 ({query}): {exc}")
                return [], False
            except (ValueError, UnicodeDecodeError) as exc:
                print(f"[4910-INFO] 응답 해석 실패 ({query}): {exc}")
                return [], False
            except OSError as exc:
                if is_cert_error(exc):
                    print(f"[4910-SSL-ERR] 인증서 오류 ({query}): {exc}")
                else:
                    print(f"[4910-INFO] OS 오류 ({query}): {exc}")
                return [], False
        return [], False

    def close(self) -> None:
        pass


def is_offer_shipping_confirmed(offer: dict) -> bool:
    """무료배송이거나 확정 배송비가 확인된 판매자인지 반환합니다."""
    return bool(offer.get("freeShipping")) or int(offer.get("ship4910") or 0) > 0


def collect_4910_offers(offers: list[dict], target_code: str, max_sellers: int = 6) -> list[dict]:
    exact = [o for o in offers if target_code in o["codes"]]
    if not exact:
        return []
    exact.sort(
        key=lambda o: (
            0 if is_offer_shipping_confirmed(o) else 1,
            int(o["price4910"]) + int(o.get("ship4910") or 0),
            -int(o.get("reviewCount") or 0),
        )
    )
    seen_sellers: set[str] = set()
    deduped: list[dict] = []
    for o in exact:
        sname = o["sellerName"]
        if sname in seen_sellers:
            continue
        seen_sellers.add(sname)
        deduped.append(o)
        if len(deduped) >= max_sellers:
            break
    return deduped


def update_price_log(
    existing_log: list | None,
    today_str: str,
    uq_observed: int | None,
    p4910_observed: int | None,
) -> list[dict]:
    """날짜별 UNIQLO·4910 당일 실측 최저가만 최대 90일 보관합니다. 양쪽 모두 미관측이면 오늘 행을 추가하지 않습니다."""
    log: list[dict] = []
    if isinstance(existing_log, list):
        for entry in existing_log:
            if isinstance(entry, dict) and entry.get("d"):
                d_val = str(entry["d"])[:10]
                u_val = entry.get("u")
                p_val = entry.get("p")
                log.append({
                    "d": d_val,
                    "u": int(u_val) if isinstance(u_val, (int, float)) and u_val > 0 else None,
                    "p": int(p_val) if isinstance(p_val, (int, float)) and p_val > 0 else None,
                })
    u_obs = int(uq_observed) if (uq_observed is not None and uq_observed > 0) else None
    p_obs = int(p4910_observed) if (p4910_observed is not None and p4910_observed > 0) else None
    if u_obs is None and p_obs is None:
        return log[-90:]
    if log and log[-1]["d"] == today_str:
        cur = log[-1]
        if u_obs is not None:
            cur["u"] = min(cur["u"], u_obs) if cur["u"] else u_obs
        if p_obs is not None:
            cur["p"] = min(cur["p"], p_obs) if cur["p"] else p_obs
    else:
        log.append({
            "d": today_str,
            "u": u_obs,
            "p": p_obs,
        })
    return log[-90:]


def merge_item(
    existing: dict | None,
    fresh_uq: dict,
    offers_4910: list[dict] | None,
    *,
    status_4910: str = "ok",  # "ok" | "error"
    is_favorite: bool = False,
    has_multi_price_group: bool = False,
    legacy_log_note: bool = False,
    source: str = "",
    now_kst: str = "",
    today_str: str = "",
) -> dict:
    base = dict(existing) if existing else {}
    offer_4910 = offers_4910[0] if offers_4910 else None
    new_price = fresh_uq["uniqloPrice"]
    pg = normalize_price_group(fresh_uq.get("priceGroup"))
    item_key = make_item_key(fresh_uq["code"], pg)

    price_4910_stale = False
    price_4910_last_ok = str(base.get("price4910LastOkAt") or "")
    p4910_for_log: int | None = None

    if status_4910 == "ok" and offer_4910:
        price_4910: int | None = int(offer_4910["price4910"])
        sales_price_4910: int | None = int(offer_4910.get("salesPrice") or price_4910)
        ship_4910 = int(offer_4910.get("ship4910", 0))
        free_shipping_4910 = bool(offer_4910.get("freeShipping", True))
        seller = {
            "name": offer_4910["sellerName"],
            "avgDays": base.get("seller", {}).get("avgDays", 0) if isinstance(base.get("seller"), dict) else 0,
            "salesCount": offer_4910["reviewCount"],
        }
        ship_txt = "무료배송" if free_shipping_4910 else "배송비 확인"
        note = (
            f"4910 표시가 {price_4910:,}원 ({ship_txt}) · "
            f"리뷰 {offer_4910['reviewCount']}개({offer_4910['reviewRating']}%)"
        )
        url_4910 = offer_4910["url4910"]
        offers_payload = [
            {
                "sellerName": o["sellerName"],
                "price4910": int(o["price4910"]),
                "salesPrice": int(o.get("salesPrice") or o["price4910"]),
                "ship4910": int(o.get("ship4910", 0)),
                "freeShipping": bool(o.get("freeShipping", True)),
                "reviewCount": int(o.get("reviewCount", 0)),
                "url4910": o["url4910"],
            }
            for o in (offers_4910 or [])
        ]
        price_4910_last_ok = now_kst
        p4910_for_log = price_4910
    elif status_4910 == "error" and base.get("price4910"):
        # 4910 통신 장애 시 직전 정상 4910 정보 보존 (당일 priceLog.p에는 넣지 않음)
        price_4910 = int(base["price4910"])
        sales_price_4910 = int(base.get("salesPrice4910") or price_4910)
        ship_4910 = int(base.get("ship4910", 0))
        free_shipping_4910 = bool(base.get("freeShipping4910", True))
        seller = base.get("seller")
        offers_payload = list(base.get("offers4910") or [])
        url_4910 = str(base.get("url4910") or "")
        price_4910_stale = True
        if not price_4910_last_ok:
            price_4910_last_ok = str(base.get("lastSeenAt") or "이전")
        note = f"4910 일시 조회 실패 · 이전 가격({price_4910_last_ok}) 유지"
        p4910_for_log = None
    else:
        price_4910 = None
        sales_price_4910 = None
        ship_4910 = 0
        free_shipping_4910 = True
        seller = None
        note = "UNIQLO 자동 수집 · 4910 일시 조회 실패" if status_4910 == "error" else "UNIQLO 자동 수집 · 4910 동일 상품번호 미등록"
        url_4910 = ""
        offers_payload = []
        p4910_for_log = None

    existing_log = None if legacy_log_note else base.get("priceLog")
    price_log = update_price_log(existing_log, today_str, new_price, p4910_for_log)
    hist_u = [e["u"] for e in price_log[-14:] if e.get("u")] or [new_price]
    first_seen = str(base.get("firstSeenAt") or today_str) if not legacy_log_note else today_str

    return {
        "id": f"uq-{item_key}",
        "itemKey": item_key,
        "priceGroup": pg,
        "name": fresh_uq["name"],
        "baseName": fresh_uq.get("baseName") or fresh_uq["name"],
        "sizeRangeLabel": fresh_uq.get("sizeRangeLabel") or "",
        "targetSizes": fresh_uq.get("targetSizes") or [],
        "isOptionDiscount": bool(fresh_uq.get("isOptionDiscount", False)),
        "hasMultiPriceGroup": bool(has_multi_price_group),
        "is4910ReferencePrice": bool(has_multi_price_group),
        "gender": fresh_uq.get("gender", "UNISEX"),
        "code": fresh_uq["code"],
        "category": fresh_uq["category"],
        "favorite": bool(is_favorite),
        "uniqloPrice": new_price,
        "priceTag": fresh_uq["priceTag"],
        "price4910": price_4910,
        "price4910Stale": price_4910_stale,
        "priceUniqloStale": False,
        "price4910LastOkAt": price_4910_last_ok,
        "salesPrice4910": sales_price_4910,
        "ship4910": ship_4910,
        "freeShipping4910": free_shipping_4910,
        "priceHistory": hist_u,
        "priceLog": price_log,
        "firstSeenAt": first_seen,
        "lastSeenAt": now_kst,
        "uniqloStock": fresh_uq["uniqloStock"],
        "colorVariants": fresh_uq.get("colorVariants") or base.get("colorVariants") or [],
        "stock4910": None,
        "seller": seller,
        "offers4910": offers_payload,
        "imageUrl": fresh_uq.get("imageUrl") or base.get("imageUrl", ""),
        "urlUniqlo": fresh_uq.get("urlUniqlo") or build_uniqlo_url("", pg, fresh_uq["code"]),
        "url4910": url_4910,
        "note": note,
        **({"source": source} if source else {}),
    }


def _validate_strict_6digit(val) -> str | None:
    """정확한 6자리 숫자 상품번호만 허용합니다(7자리 절단·문자 혼입 금지)."""
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        if 100000 <= val <= 999999:
            return str(val)
        return None
    if isinstance(val, str):
        s = val.strip()
        if len(s) == 6 and s.isascii() and s.isdigit():
            return s
    return None


def parse_watchlist_codes(wl_data) -> tuple[list[str], bool]:
    """watchlist.json에서 6자리 상품번호를 엄격히 추출합니다.
    키 우선순위: items -> codes -> product_codes -> 최상위 배열.
    상위 키가 잘못되었거나 비정상 원소가 있으면 (codes=[], recognized=False)를 반환합니다.
    """
    raw_list = None
    if isinstance(wl_data, list):
        raw_list = wl_data
    elif isinstance(wl_data, dict):
        first_key = None
        for key in ("items", "codes", "product_codes"):
            if key in wl_data:
                first_key = key
                break
        if first_key is None:
            return [], False
        candidate = wl_data[first_key]
        if not isinstance(candidate, list):
            return [], False
        raw_list = candidate
    else:
        return [], False

    seen: set[str] = set()
    out: list[str] = []
    for entry in raw_list:
        if isinstance(entry, dict):
            code = _validate_strict_6digit(entry.get("code"))
        else:
            code = _validate_strict_6digit(entry)
        if not code:
            return [], False
        if code not in seen:
            seen.add(code)
            out.append(code)
    return out, True


def fetch_github_file(
    path: str,
    token: str = "",
    *,
    return_raw_bytes: bool = False,
) -> tuple[dict | list | bytes | None, str, str]:
    """GitHub 저장소에서 파일 JSON(또는 원시 바이트)과 최신 sha를 불러옵니다(SSL 검증 항상 강제, 30초·최대 3회)."""
    url = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/contents/{path}?ref={GITHUB_BRANCH}"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": f"uniqlo-4910-sync-{SCRIPT_VERSION}"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data, err = fetch_json(url, headers, strict_ssl=True, retries=2, timeout=30)
    if err:
        return None, "", err
    if not isinstance(data, dict):
        return None, "", "INVALID_GITHUB_RESPONSE"
    sha = str(data.get("sha", ""))
    raw_bytes: bytes | None = None
    content_b64 = data.get("content")
    if isinstance(content_b64, str) and content_b64.strip():
        try:
            raw_bytes = base64.b64decode(content_b64)
        except Exception as exc:
            return None, sha, f"DECODE_ERROR: {exc}"
    else:
        # 1MB 초과 파일 등 content가 비어 있는 경우 동일 경로의 raw 응답을 안전하게 조회 (빈 목록 오인 금지)
        raw_headers = {
            "Accept": "application/vnd.github.raw+json",
            "User-Agent": f"uniqlo-4910-sync-{SCRIPT_VERSION}",
        }
        if token:
            raw_headers["Authorization"] = f"Bearer {token}"
        raw_bytes, raw_err = fetch_raw_bytes(url, raw_headers, strict_ssl=True, retries=2, timeout=30)
        if raw_err or not raw_bytes:
            return None, sha, raw_err or "EMPTY_CONTENT"

    if return_raw_bytes:
        return raw_bytes, sha, ""
    try:
        return json.loads(raw_bytes.decode("utf-8")), sha, ""
    except (UnicodeDecodeError, ValueError) as exc:
        return None, sha, f"DECODE_ERROR: {exc}"


def upload_prices_to_github(store: dict, sha: str, token: str, now_kst: str) -> bool:
    """Git 설치 없이 GitHub REST API로 prices.json을 압축 업로드합니다(SSL 검증 강제, 45초, 바이트 일치 판정)."""
    url = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/contents/prices.json"
    # 직렬화 1회 고정 + 공백 축소로 파일 크기 약 50% 절감
    content_str = json.dumps(store, ensure_ascii=False, separators=(",", ":"))
    content_bytes = content_str.encode("utf-8")
    payload = {
        "message": f"chore: Sync Uniqlo+4910 v{SCRIPT_VERSION} ({now_kst} KST)",
        "content": base64.b64encode(content_bytes).decode("ascii"),
        "branch": GITHUB_BRANCH,
    }
    if sha:
        payload["sha"] = sha
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "User-Agent": f"uniqlo-4910-sync-{SCRIPT_VERSION}",
    }

    max_puts = 2  # 최초 포함 최대 2회
    had_unclear_put = False
    for put_attempt in range(1, max_puts + 1):
        req = Request(url, data=body, method="PUT", headers=headers)
        try:
            with urlopen(req, timeout=45, context=make_ssl_context(False)) as resp:
                if resp.status in (200, 201):
                    print(f"[GITHUB-OK] prices.json 업로드 성공! ({len(content_bytes):,}B · PUT {put_attempt}회)")
                    return True
                print(f"[GITHUB-ERR] 예상치 못한 응답 상태 HTTP {resp.status} (PUT {put_attempt}회)")
                return False
        except HTTPError as exc:
            snippet = read_error_snippet(exc, 180)
            if exc.code == 409:
                if had_unclear_put:
                    remote_bytes, _, r_err = fetch_github_file("prices.json", token, return_raw_bytes=True)
                    if not r_err and remote_bytes == content_bytes:
                        print("[GITHUB-OK] 직전 업로드 본문이 원격 prices.json에 이미 반영됨을 확인했습니다.")
                        return True
                print("[GITHUB-CONFLICT] 다른 기기가 방금 먼저 prices.json을 갱신했습니다. 덮어쓰기를 중단합니다.")
                return False
            print(f"[GITHUB-ERR] HTTP {exc.code}{': ' + snippet if snippet else ''} (PUT {put_attempt}회)")
            return False
        except ssl.SSLCertVerificationError as exc:
            print(f"[GITHUB-SSL-ERR] 인증서 검증 실패로 업로드를 중단합니다: {exc}")
            return False
        except (URLError, TimeoutError, http.client.HTTPException, ConnectionError, ssl.SSLError) as exc:
            if is_cert_error(exc):
                print(f"[GITHUB-SSL-ERR] 인증서 검증 실패로 업로드를 중단합니다: {exc}")
                return False
            had_unclear_put = True
            print(f"[GITHUB-ERR] 업로드 응답 불명확({type(exc).__name__} · PUT {put_attempt}/{max_puts}) — 원격 바이트 일치 여부를 확인합니다...")
            remote_bytes, remote_sha, r_err = fetch_github_file("prices.json", token, return_raw_bytes=True)
            if r_err or remote_bytes is None:
                print(f"[GITHUB-ERR] 확인 GET 실패({r_err}) — 반영 여부 미확인이므로 추가 PUT 없이 중단합니다.")
                return False
            if remote_bytes == content_bytes:
                print(f"[GITHUB-OK] 응답은 유실되었으나 원격 prices.json 바이트 일치가 확인되었습니다(추가 PUT 0회).")
                return True
            if remote_sha != sha:
                print("[GITHUB-CONFLICT] 응답 유실 사이 다른 변경과 충돌해 새 SHA 덮어쓰기를 중단합니다.")
                return False
            if put_attempt < max_puts:
                print("[GITHUB-RETRY] 원본 SHA 유지 확인 — 동일 본문으로 1회만 재전송합니다...")
                time.sleep(1.5)
                continue
            print("[GITHUB-ERR] 재전송 후에도 원격 반영이 확인되지 않아 중단합니다.")
            return False
        except OSError as exc:
            if is_cert_error(exc):
                print(f"[GITHUB-SSL-ERR] 인증서 검증 실패로 업로드를 중단합니다: {exc}")
            else:
                print(f"[GITHUB-ERR] 비일시적 OS 오류로 업로드를 중단합니다: {exc}")
            return False
    return False


def main() -> int:
    now_dt = datetime.now(KST)
    now_kst = now_dt.strftime("%Y-%m-%d %H:%M")
    today_str = now_dt.strftime("%Y-%m-%d")
    print(f"=== U·49 한국 IP 순수 파이썬 동기화 시작 ({now_kst} KST, v{SCRIPT_VERSION}) ===")

    token = load_github_token()
    old_store, prices_sha, gh_err = fetch_github_file("prices.json", token)
    if gh_err == "SSL_CERT_ERROR":
        print("[중단] GitHub 인증서 검증 실패로 동기화를 중단합니다.")
        return 1
    if token and gh_err and gh_err != "HTTP 404":
        print(f"[중단] 기존 prices.json 조회 실패({gh_err})로 덮어쓰기를 중단합니다.")
        return 1

    existing_by_key: dict[str, dict] = {}
    legacy_by_code: dict[str, dict] = {}
    prev_items: list[dict] = []
    if isinstance(old_store, dict):
        prev_items = old_store.get("items") or []
        for it in prev_items:
            c = str(it.get("code", "")).strip()
            if len(c) != 6 or not c.isdigit():
                continue
            raw_pg = it.get("priceGroup")
            if raw_pg is not None and str(raw_pg).strip() != "":
                existing_by_key[make_item_key(c, raw_pg)] = it
            else:
                legacy_by_code[c] = it
    prev_total = len(prev_items)

    wl_data, _, wl_err = fetch_github_file("watchlist.json", token)
    if wl_err == "SSL_CERT_ERROR":
        print("[중단] watchlist.json 인증서 검증 실패로 동기화를 중단합니다.")
        return 1
    if wl_err:
        print(f"[중단] watchlist.json 조회 실패({wl_err})로 prices.json 게시를 보류합니다.")
        return 1
    watch_codes, wl_recognized = parse_watchlist_codes(wl_data)
    if not wl_recognized:
        print("[중단] watchlist.json 형식을 인식할 수 없어 prices.json 게시를 보류합니다.")
        return 1
    watch_code_set = set(watch_codes)

    # 1) UNIQLO 성인 전체 기간한정 / 가격인하 (offset 페이지네이션)
    limited_list, lim_partial = fetch_uniqlo_by_flag("limitedOffer", page_size=80)
    limited_keys = {it["itemKey"] for it in limited_list}
    print(f"[유니클로-기간한정] 성인 전체(MEN/WOMEN/UNISEX) {len(limited_list)}개 수집")
    time.sleep(random.uniform(0.6, 1.1))

    discount_list, disc_partial = fetch_uniqlo_by_flag("discount", page_size=80)
    discount_keys = {it["itemKey"] for it in discount_list}
    print(f"[유니클로-가격인하] 성인 전체(MEN/WOMEN/UNISEX) {len(discount_list)}개 수집")
    time.sleep(random.uniform(0.6, 1.1))

    # 2) 4910 한국 IP 순수 파이썬 토큰 발급 + 인기 상품 인덱싱
    client_4910 = Client4910()
    catalog_4910: dict[str, list[dict]] = {}
    preserved_watch_items: list[dict] = []
    init_4910_ok = False
    popular_4910_ok = False
    partial_reasons: list[str] = []
    if lim_partial or disc_partial:
        partial_reasons.append("유니클로 일부 페이지 조회 실패")

    try:
        init_4910_ok = client_4910.start()
        if init_4910_ok:
            popular_4910, popular_4910_ok = client_4910.search_goods("유니클로", limit=24)
            print(f"[4910-인기] 유니클로 성인 전체 {len(popular_4910)}개 수집 (정상={popular_4910_ok})")
            for offer in popular_4910:
                for c in offer["codes"]:
                    catalog_4910.setdefault(c, []).append(offer)
        else:
            partial_reasons.append("4910 비회원 토큰 발급 실패")

        uq_map: dict[str, tuple[dict, bool]] = {}

        # 위시리스트 상품번호: 모든 priceGroup 수집
        for code in watch_codes:
            time.sleep(random.uniform(0.4, 0.8))
            fresh_list = fetch_uniqlo_by_code(code, limited_keys, discount_keys)
            if fresh_list:
                for fresh in fresh_list:
                    uq_map[fresh["itemKey"]] = (fresh, True)
            else:
                prev_matches = [v for v in existing_by_key.values() if v.get("code") == code]
                if not prev_matches and code in legacy_by_code:
                    prev_matches = [legacy_by_code[code]]
                for pm in prev_matches:
                    prev_wl = dict(pm)
                    prev_wl["favorite"] = True
                    prev_wl["priceUniqloStale"] = True
                    prev_wl["note"] = f"UNIQLO 일시 미조회 · 마지막 확인({prev_wl.get('lastSeenAt') or '이전'}) 유지"
                    preserved_watch_items.append(prev_wl)
                    print(f"[위시리스트-보존] {prev_wl.get('name', code)} ({code}) 마지막 정상 데이터 유지")

        # 기간한정: 성인 전체 무제한 수집
        for fresh in limited_list:
            k = fresh["itemKey"]
            is_fav = fresh["code"] in watch_code_set
            if k not in uq_map:
                uq_map[k] = (fresh, is_fav)

        # 가격인하: 고유 6자리 상품번호 최대 40개 (성별 잔여 몫 자동 배분) + 해당 상품번호의 모든 priceGroup
        already_codes = {v[0]["code"] for v in uq_map.values()}
        selected_discounts = select_discount_items(
            discount_list,
            already_codes,
            max_unique_codes=DISCOUNT_UNIQUE_CODE_CAP,
            men_quota=DISCOUNT_MEN_QUOTA,
            women_quota=DISCOUNT_WOMEN_QUOTA,
        )
        for fresh in selected_discounts:
            k = fresh["itemKey"]
            is_fav = fresh["code"] in watch_code_set
            if k not in uq_map:
                uq_map[k] = (fresh, is_fav)

        # 같은 6자리 상품번호에 다른 priceGroup이 UNIQLO에 더 있는지 확인(할인 목록에 하나만 잡힌 경우 보완)
        # 예: 486086이 가격인하(XXL~4XL)만 잡혔을 때 S~XL 정가 그룹도 함께 조회
        option_check_codes = {
            v[0]["code"]
            for v in uq_map.values()
            if v[0].get("isOptionDiscount") or v[0].get("priceTag") == "옵션할인"
        }
        for c in option_check_codes:
            time.sleep(random.uniform(0.3, 0.6))
            for fresh in fetch_uniqlo_by_code(c, limited_keys, discount_keys):
                if fresh["itemKey"] not in uq_map:
                    uq_map[fresh["itemKey"]] = (fresh, c in watch_code_set)

        # 4910 인기 교차 추가 (최대 12개 고유 상품번호)
        cross_added = 0
        cross_added_keys: set[str] = set()
        present_uq_codes = {v[0]["code"] for v in uq_map.values()}
        for c in list(catalog_4910.keys()):
            if cross_added >= 12:
                break
            if c in present_uq_codes:
                continue
            time.sleep(random.uniform(0.4, 0.8))
            fresh_list = fetch_uniqlo_by_code(c, limited_keys, discount_keys)
            if fresh_list:
                for fresh in fresh_list:
                    uq_map[fresh["itemKey"]] = (fresh, c in watch_code_set)
                    cross_added_keys.add(fresh["itemKey"])
                present_uq_codes.add(c)
                cross_added += 1

        # 동일 6자리 상품번호에 2개 이상 priceGroup이 존재하는지 판별 & 사이즈 범위/옵션할인 정리
        groups_by_code: dict[str, list[dict]] = {}
        for fresh_uq, _ in uq_map.values():
            groups_by_code.setdefault(fresh_uq["code"], []).append(fresh_uq)

        multi_group_codes = {c for c, grp in groups_by_code.items() if len(grp) >= 2}
        for c in multi_group_codes:
            grp = groups_by_code[c]
            max_uprice = max(x["uniqloPrice"] for x in grp)
            min_uprice = min(x["uniqloPrice"] for x in grp)
            for x in grp:
                if x.get("sizeRangeLabel"):
                    suffix = f"({x['sizeRangeLabel']})"
                    if suffix not in x["name"]:
                        x["name"] = f"{x['baseName']} {suffix}"
                if max_uprice > min_uprice and x["uniqloPrice"] < max_uprice:
                    x["isOptionDiscount"] = True
                    if x.get("priceTag") != "기간한정":
                        x["priceTag"] = "옵션할인"

        # 4910 검색은 6자리 상품번호당 1회만 수행해 캐시 재사용
        search_cache_4910: dict[str, tuple[list[dict], bool]] = {}

        final_items: list[dict] = []
        fresh_4910_codes: set[str] = set()
        stale_4910_cards = 0
        failed_4910_codes: set[str] = set()

        for item_key, (fresh_uq, is_fav) in uq_map.items():
            code = fresh_uq["code"]
            if fresh_uq.get("productId") and fresh_uq.get("colorVariants"):
                time.sleep(random.uniform(0.12, 0.3))
                l2_stocks, l2_tag, l2_opt = fetch_uniqlo_color_stocks(
                    fresh_uq["productId"],
                    fresh_uq.get("priceGroup", "00"),
                    fresh_uq["category"],
                    fresh_uq.get("sizeCodeMap"),
                )
                if l2_opt:
                    fresh_uq["isOptionDiscount"] = True
                if l2_tag and fresh_uq.get("priceTag") == "정가":
                    fresh_uq["priceTag"] = l2_tag
                if l2_stocks:
                    all_size_keys: list[str] = []
                    for c_stock in l2_stocks.values():
                        for sk in c_stock.keys():
                            if sk not in all_size_keys:
                                all_size_keys.append(sk)
                    agg_stock = {k: False for k in all_size_keys}
                    for cv in fresh_uq["colorVariants"]:
                        c_stock = l2_stocks.get(cv["code"])
                        if c_stock:
                            cv["uniqloStock"] = c_stock
                            for sk, sv in c_stock.items():
                                if sv and sk in agg_stock:
                                    agg_stock[sk] = True
                    if agg_stock:
                        fresh_uq["uniqloStock"] = agg_stock

            if code not in search_cache_4910:
                offers = list(catalog_4910.get(code) or [])
                if not init_4910_ok:
                    search_cache_4910[code] = ([], False)
                elif len(offers) >= 3:
                    search_cache_4910[code] = (offers, True)
                else:
                    time.sleep(random.uniform(0.3, 0.6))
                    fetched, ok = client_4910.search_goods(code, limit=12)
                    if ok:
                        offers.extend(fetched)
                        search_cache_4910[code] = (offers, True)
                    elif offers:
                        search_cache_4910[code] = (offers, True)
                    else:
                        search_cache_4910[code] = ([], False)

            raw_offers, ok_4910 = search_cache_4910[code]
            matched_offers = collect_4910_offers(raw_offers, code, max_sellers=6) if ok_4910 and raw_offers else []
            status_4910 = "ok" if ok_4910 else "error"
            if not ok_4910:
                failed_4910_codes.add(code)

            is_multi = code in multi_group_codes
            existing_rec = existing_by_key.get(item_key)
            legacy_split = False
            if existing_rec is None and code in legacy_by_code:
                if is_multi:
                    # 그룹 미지정 구형 이력은 2개 카드에 임의 복제하지 않음
                    existing_rec = legacy_by_code[code]
                    legacy_split = True
                else:
                    existing_rec = legacy_by_code[code]

            merged = merge_item(
                existing_rec,
                fresh_uq,
                matched_offers,
                status_4910=status_4910,
                is_favorite=is_fav,
                has_multi_price_group=is_multi,
                legacy_log_note=legacy_split,
                source=("cross4910" if item_key in cross_added_keys else ""),
                now_kst=now_kst,
                today_str=today_str,
            )
            if status_4910 == "ok" and merged.get("price4910"):
                fresh_4910_codes.add(code)
                best_offer = matched_offers[0]
                diff = fresh_uq["uniqloPrice"] - best_offer["price4910"]
                extra_cnt = f" 외 {len(matched_offers)-1}곳" if len(matched_offers) > 1 else ""
                ref_txt = " [참고가]" if is_multi else ""
                print(
                    f"[4910-MATCH] [{fresh_uq['gender']}] {fresh_uq['name']} ({code}/{fresh_uq['priceGroup']}) | "
                    f"UNIQLO {fresh_uq['uniqloPrice']:,}원({fresh_uq['priceTag']}) vs "
                    f"4910 {best_offer['price4910']:,}원({best_offer['sellerName']}{extra_cnt}){ref_txt} | 차이 {diff:+,}원"
                )
            elif merged.get("price4910Stale"):
                stale_4910_cards += 1
            final_items.append(merged)
    finally:
        client_4910.close()

    # 보존된 위시리스트 상품 합치기
    present_keys = {it.get("itemKey") or make_item_key(it["code"], it.get("priceGroup")) for it in final_items}
    preserved_watch_keys: set[str] = set()
    for p_item in preserved_watch_items:
        pk = p_item.get("itemKey") or make_item_key(p_item["code"], p_item.get("priceGroup"))
        if pk not in present_keys:
            p_item["priceUniqloStale"] = True
            if p_item.get("price4910") is not None:
                p_item["price4910Stale"] = True
                if not p_item.get("price4910LastOkAt"):
                    p_item["price4910LastOkAt"] = str(p_item.get("lastSeenAt") or "이전")
            p_item["priceLog"] = update_price_log(p_item.get("priceLog"), today_str, None, None)
            final_items.append(p_item)
            present_keys.add(pk)
            preserved_watch_keys.add(pk)
    if preserved_watch_keys:
        partial_reasons.append(f"위시리스트 일부({len(preserved_watch_keys)}건) UNIQLO 미조회 · 이전 가격 유지")

    # 마지막 정상 4910 매칭 상품번호 집합 B (연속 장애 2일차에도 유지)
    baseline_4910_codes: set[str] = set()
    if isinstance(old_store, dict) and isinstance(old_store.get("lastGood4910Codes"), list):
        for raw_c in old_store.get("lastGood4910Codes") or []:
            vc = _validate_strict_6digit(raw_c)
            if vc:
                baseline_4910_codes.add(vc)
    if not baseline_4910_codes:
        baseline_4910_codes = {
            str(it.get("code", "")).strip()
            for it in prev_items
            if it.get("price4910") and not it.get("price4910Stale") and len(str(it.get("code", "")).strip()) == 6
        }

    # 이번에 실제로 비교한 상품번호 집합 Q vs 정상 매칭 집합 F (이전 가격 복구분 제외)
    compared_codes_q = {it["code"] for it in final_items if not it.get("priceUniqloStale")}
    common_c = baseline_4910_codes & compared_codes_q
    common_fresh = common_c & fresh_4910_codes

    drop_by_ratio = len(common_c) >= 5 and (2 * len(common_fresh) < len(common_c))
    drop_by_total_zero = len(baseline_4910_codes) > 0 and len(fresh_4910_codes) == 0
    is_4910_drop = drop_by_ratio or drop_by_total_zero

    # 구버전(v1.x, source 미기록) -> v2 첫 실행 판별 (1회 한정 보호용)
    is_legacy_upgrade = (
        isinstance(old_store, dict)
        and not str(old_store.get("version") or "").startswith("2.")
        and bool(prev_items)
        and not any(it.get("source") for it in prev_items)
    )

    # 인기 0건이지만 개별 조회가 정상인 경우에도 기존 교차 전용 상품(또는 구버전 첫 실행 누락 매칭) 소실 여부 확인
    popular_zero_cross_loss = (
        init_4910_ok
        and popular_4910_ok
        and len(popular_4910) == 0
        and any(
            (
                prev_it.get("source") == "cross4910"
                or (is_legacy_upgrade and bool(prev_it.get("price4910")) and not prev_it.get("price4910Stale"))
            )
            and make_item_key(str(prev_it.get("code", "")).strip(), prev_it.get("priceGroup")) not in present_keys
            for prev_it in prev_items
        )
    )

    if init_4910_ok and not popular_4910_ok:
        partial_reasons.append("4910 인기 검색 일시 실패 · 기존 교차 상품 보존")
    if drop_by_ratio:
        partial_reasons.append(f"4910 공통 상품번호 매칭 급감({len(common_fresh)}/{len(common_c)})")
    elif drop_by_total_zero and init_4910_ok:
        partial_reasons.append(f"4910 신규 매칭 전멸(0/{len(baseline_4910_codes)})")
    if popular_zero_cross_loss:
        partial_reasons.append("4910 인기 결과 0건 · 기존 교차 상품 보존")

    need_4910_guard = (not init_4910_ok) or (not popular_4910_ok) or is_4910_drop or popular_zero_cross_loss
    if need_4910_guard:
        # 1) 누락된 4910 교차 추가 상품(또는 장애·급감·구버전 첫 실행 시 직전 4910 보유 카드)을 itemKey 기준으로 복구
        preserved_cross = 0
        for prev_it in prev_items:
            pc = str(prev_it.get("code", "")).strip()
            if len(pc) != 6 or not (pc.isascii() and pc.isdigit()):
                continue
            ppg = normalize_price_group(prev_it.get("priceGroup"))
            pk = make_item_key(pc, ppg)
            if pk in present_keys:
                continue
            is_cross = prev_it.get("source") == "cross4910"
            is_legacy_4910 = (not prev_it.get("source")) and bool(prev_it.get("price4910"))
            if is_cross or (is_legacy_4910 and (not init_4910_ok or not popular_4910_ok or is_4910_drop or (is_legacy_upgrade and popular_zero_cross_loss))):
                kept = dict(prev_it)
                kept["itemKey"] = pk
                kept["priceGroup"] = ppg
                kept["favorite"] = pc in watch_code_set
                kept["price4910Stale"] = True
                kept["priceUniqloStale"] = True
                if not kept.get("price4910LastOkAt"):
                    kept["price4910LastOkAt"] = str(kept.get("lastSeenAt") or "이전")
                kept["note"] = f"4910 일시 장애 · 이전 가격({kept['price4910LastOkAt']}) 유지"
                # 당일 UNIQLO/4910 모두 미관측이므로 오늘 날짜 행을 새로 찍지 않음
                kept["priceLog"] = update_price_log(kept.get("priceLog"), today_str, None, None)
                final_items.append(kept)
                present_keys.add(pk)
                preserved_cross += 1
        if preserved_cross:
            print(f"[4910-FALLBACK] 4910 장애/급감으로 기존 교차 상품 {preserved_cross}건 보존")

        # 2) 현재 목록에 있으나 4910 미매칭(또는 보존 위시리스트 카드)에 이전 4910 가격·stale 일괄 후처리
        prev_by_key_all = {
            make_item_key(it.get("code", ""), it.get("priceGroup")): it
            for it in prev_items
            if it.get("price4910")
        }
        prev_by_code_any = {
            str(it.get("code", "")).strip(): it
            for it in prev_items
            if it.get("price4910")
        }
        restored = 0
        for item in final_items:
            ik = item.get("itemKey") or make_item_key(item.get("code", ""), item.get("priceGroup"))
            if ik in preserved_watch_keys and item.get("price4910") is not None:
                item["price4910Stale"] = True
                if not item.get("price4910LastOkAt"):
                    item["price4910LastOkAt"] = str(item.get("lastSeenAt") or "이전")
                continue
            if item.get("price4910") is not None:
                continue
            prev_src = prev_by_key_all.get(ik) or prev_by_code_any.get(item["code"])
            if prev_src and prev_src.get("price4910"):
                item["price4910"] = int(prev_src["price4910"])
                item["salesPrice4910"] = int(prev_src.get("salesPrice4910") or prev_src["price4910"])
                item["ship4910"] = int(prev_src.get("ship4910", 0))
                item["freeShipping4910"] = bool(prev_src.get("freeShipping4910", True))
                item["seller"] = prev_src.get("seller")
                item["offers4910"] = list(prev_src.get("offers4910") or [])
                item["url4910"] = str(prev_src.get("url4910") or "")
                item["price4910Stale"] = True
                item["price4910LastOkAt"] = str(prev_src.get("price4910LastOkAt") or prev_src.get("lastSeenAt") or "이전")
                item["note"] = f"4910 매칭 급감 보호 · 이전 가격({item['price4910LastOkAt']}) 유지"
                restored += 1
        if restored:
            print(f"[4910-GUARD] 공통 상품번호 매칭 급감 감지 — 기존 4910 가격 {restored}건 보존")

    if failed_4910_codes and not partial_reasons:
        partial_reasons.append(f"4910 일부 상품번호({len(failed_4910_codes)}개) 조회 실패")

    stale_4910_cards = sum(1 for it in final_items if it.get("price4910Stale"))

    def sort_key(x: dict) -> tuple:
        p4 = x.get("price4910")
        has_fresh_4910 = (
            p4 is not None
            and p4 > 0
            and not x.get("price4910Stale")
            and not x.get("priceUniqloStale")
        )
        diff = (x.get("uniqloPrice", 0) - p4) if has_fresh_4910 else -999999
        return (
            0 if has_fresh_4910 else 1,
            0 if x.get("favorite") else 1,
            -diff,
        )

    final_items.sort(key=sort_key)

    if not final_items:
        print("[경고] 수집된 상품이 없어 종료합니다.")
        return 1

    # 안전 가드: 직전 정상 데이터 대비 전체 건수 50% 미만 급감 시 업로드 보류
    if prev_total >= 10 and len(final_items) < prev_total * 0.5:
        print(
            f"[안전가드] 수집 건수({len(final_items)}개)가 직전({prev_total}개)의 50% 미만이라 "
            "GitHub 업로드를 보류합니다. 잠시 후 다시 시도해 주세요."
        )
        return 1

    is_partial_sync = bool(partial_reasons)
    is_4910_healthy = (
        init_4910_ok
        and popular_4910_ok
        and not is_4910_drop
        and not popular_zero_cross_loss
        and not failed_4910_codes
        and bool(fresh_4910_codes)
    )
    last_4910_ok_at = (
        now_kst
        if is_4910_healthy
        else str((old_store or {}).get("last4910OkAt") or (old_store or {}).get("updatedAt") or "")
    )
    last_good_4910_codes = (
        sorted(fresh_4910_codes)
        if is_4910_healthy
        else sorted(baseline_4910_codes)
    )
    unique_codes_cnt = len({it["code"] for it in final_items})
    store = {
        "version": SCRIPT_VERSION,
        "updatedAt": now_kst,
        "partialSync": is_partial_sync,
        "partialSyncReason": " · ".join(partial_reasons),
        "last4910OkAt": last_4910_ok_at,
        "lastGood4910Codes": last_good_4910_codes,
        "stats": {
            "totalCards": len(final_items),
            "uniqueCodes": unique_codes_cnt,
            "fresh4910Codes": len(fresh_4910_codes),
            "stale4910Cards": stale_4910_cards,
        },
        "items": final_items,
    }
    LOCAL_PRICES_PATH.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"=== 수집 완료: 총 {len(final_items)}장 (고유 상품번호 {unique_codes_cnt}개 · "
        f"4910 실매칭 {len(fresh_4910_codes)}개 · 이전 가격 유지 {stale_4910_cards}장) ==="
    )
    if is_partial_sync:
        print(f"[부분갱신 안내] {store['partialSyncReason']}")

    if token:
        ok = upload_prices_to_github(store, prices_sha, token, now_kst)
        return 0 if ok else 1
    print("[안내] github_token.txt에 토큰을 넣으면 GitHub에 자동 업로드되어 모바일 앱에 바로 반영됩니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
