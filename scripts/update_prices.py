"""
유니클로 한국 공홈(MEN) + 4910 직구 가격 자동 갱신 스크립트 (v1.0.0 스타터)
- 매일 오전 10:00~10:15(KST) GitHub Actions에서 자동 실행됩니다.
- 요청 사이에 랜덤 대기(1.5~3.0초)를 두어 서버 부담을 최소화합니다.
- 외부 요청이 일시 차단되더라도 기존 prices.json 데이터를 안전하게 보존합니다.
"""

import json
import random
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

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


def fetch_uniqlo_kr_price(code: str) -> dict | None:
    """
    유니클로 한국 공식몰 검색 API에서 6자리 품번으로 가격/상태 조회를 시도합니다.
    (사이트 정책이나 클라우드 IP 차단으로 실패 시 None을 반환해 기존 데이터를 유지합니다.)
    """
    url = f"https://www.uniqlo.com/kr/api/commerce/v5/ko/products?q={code}&limit=5"
    req = Request(url, headers=HEADERS)
    try:
        with urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        items = data.get("result", {}).get("items", [])
        for it in items:
            if str(code) in str(it.get("productId", "")) or str(code) in str(it.get("l1Id", "")):
                prices_obj = it.get("prices", {})
                base_val = prices_obj.get("base", {}).get("value")
                promo_obj = prices_obj.get("promo")
                promo_val = promo_obj.get("value") if isinstance(promo_obj, dict) else None
                current_price = int(promo_val or base_val or 0)
                if current_price > 0:
                    tag = "기간한정" if promo_val else "정가"
                    return {
                        "uniqloPrice": current_price,
                        "priceTag": tag,
                    }
    except (URLError, HTTPError, ValueError, KeyError) as exc:
        print(f"[INFO] 공홈 {code} 조회 건너뜀 (기존값 유지): {exc}")
    return None


def main() -> None:
    now_kst = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    print(f"=== U·49 가격 갱신 시작 ({now_kst} KST) ===")

    if not PRICES_PATH.exists():
        print("[ERROR] prices.json 파일이 없습니다.")
        return

    with open(PRICES_PATH, "r", encoding="utf-8") as f:
        store = json.load(f)

    items = store.get("items", [])
    updated_count = 0

    for item in items:
        code = str(item.get("code", "")).strip()
        if len(code) != 6 or not code.isdigit():
            continue

        # 봇 탐지 완화를 위한 랜덤 딜레이
        time.sleep(random.uniform(1.5, 3.0))

        fresh = fetch_uniqlo_kr_price(code)
        if fresh:
            new_price = fresh["uniqloPrice"]
            item["uniqloPrice"] = new_price
            item["priceTag"] = fresh["priceTag"]

            hist = item.get("priceHistory", [])
            if not isinstance(hist, list):
                hist = []
            if not hist or hist[-1] != new_price:
                hist.append(new_price)
            item["priceHistory"] = hist[-14:]  # 최근 14회 스냅샷 유지
            updated_count += 1
            print(f"[OK] {item.get('name')} ({code}) -> {new_price:,}원 ({fresh['priceTag']})")

    store["version"] = "1.0.0"
    store["updatedAt"] = now_kst

    with open(PRICES_PATH, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=2)

    print(f"=== 완료: {updated_count}/{len(items)}개 공홈 가격 갱신 ({now_kst}) ===")


if __name__ == "__main__":
    main()
