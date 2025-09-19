from fastapi import FastAPI, Query, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from typing import Optional, Literal, List, Dict, Any, Tuple
from urllib.parse import urlparse
from datetime import date, datetime
import httpx, re, statistics

app = FastAPI(title="Minted API", docs_url="/docs", redoc_url=None)

# -------------------- CONFIG --------------------
AUCTION_URLS = [
    "https://raw.githubusercontent.com/LonelyFrenchieOwner/AuctionSiteData/main/auction.vintageauctions.co.za_lots.json",
    "https://raw.githubusercontent.com/LonelyFrenchieOwner/AuctionSiteData/main/auctions.bassanis.co.za_lots.json",
    "https://raw.githubusercontent.com/LonelyFrenchieOwner/AuctionSiteData/main/bid.ewaan.co.za_lots.json"
]
NGC_URL = "https://raw.githubusercontent.com/LonelyFrenchieOwner/NGCcoindata/main/ngc_population.json"

# API keys (CLI/scripts still need these; website gets a bypass)
API_KEYS = {
    "APIKEY_AUCTION_123": {"datasets": ["auction"], "ips": ["*"]},
    "APIKEY_NGC_456": {"datasets": ["auction", "ngc"], "ips": ["*"]},
    "GARY": {"datasets": ["auction", "ngc"], "ips": ["*"]},
}

# Global caches
auctions_cache: List[Dict[str, Any]] = []
ngc_cache: List[Dict[str, Any]] = []

# CORS: allow your website origins (so browser apps can call without a key)
ALLOWED_WEB_ORIGINS = {
    "https://minted.co.za",
    "https://www.minted.co.za",
}

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(ALLOWED_WEB_ORIGINS),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# -------------------- HELPERS --------------------
def parse_number(v):
    try:
        return float(str(v).replace(",", "").replace("$", ""))
    except:
        return None

def _parse_date_yyyy_mm_dd(s: Optional[str]) -> Optional[date]:
    if not s:
        return None
    try:
        return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
    except Exception:
        return None

def text_contains(haystack: str, query: Optional[str]) -> bool:
    if not query:
        return True
    if not haystack:
        return False
    tokens = [t for t in query.lower().split() if t]
    s = haystack.lower()
    return all(t in s for t in tokens)

# denom/year parsing used both in data and query
_year_re = re.compile(r"\b(18|19|20)\d{2}\b")
_grade_re = re.compile(r"\b(PF|PR|MS|XF|AU|PL)\s*([0-9]{1,2})\b", re.IGNORECASE)

def first_year(text: str) -> Optional[str]:
    m = _year_re.search(text or "")
    return m.group(0) if m else None

def denom_token(text: str) -> Optional[str]:
    if not text: return None
    t = text.upper()
    # cents
    if re.search(r"\b1\s?CENT(S)?\b|\b1C\b", t): return "1C"
    if re.search(r"\b2\s?CENT(S)?\b|\b2C\b", t): return "2C"
    if re.search(r"\b5\s?CENT(S)?\b|\b5C\b", t): return "5C"
    if re.search(r"\b10\s?CENT(S)?\b|\b10C\b", t): return "10C"
    if re.search(r"\b20\s?CENT(S)?\b|\b20C\b", t): return "20C"
    if re.search(r"\b50\s?CENT(S)?\b|\b50C\b", t): return "50C"
    # rand
    if re.search(r"\bR1\b|\b1\s*RAND\b", t): return "1R"
    if re.search(r"\bR2\b|\b2\s*RAND\b", t): return "2R"
    if re.search(r"\bR5\b|\b5\s*RAND\b", t): return "5R"
    # shillings / pence
    if re.search(r"\b5\s*SHILLING(S)?\b", t): return "5SH"
    if re.search(r"\b2\s*SHILLING(S)?\b|\bFLORIN\b", t): return "2SH"
    if re.search(r"\b6\s*PENCE\b|\bSIXPENCE\b", t): return "6D"
    if re.search(r"\bPENNY\b|\b1\s*PENNY\b", t): return "1D"
    # Krugerrand
    if "KRUGERRAND" in t: return "KRUG"
    return None

def extract_grades(text: str) -> Tuple[List[str], List[str]]:
    if not text:
        return [], []
    out: List[str] = []
    for m in _grade_re.finditer(text or ""):
        out.append((m.group(1) + m.group(2)).upper())
    colors = []
    T = (text or "").upper()
    if " BN" in T or T.endswith("BN") or "(BN)" in T: colors.append("BN")
    if " RB" in T or T.endswith("RB") or "(RB)" in T: colors.append("RB")
    if " RD" in T or T.endswith("RD") or "(RD)" in T: colors.append("RD")
    if "CAMEO" in T or " CAM " in f" {T} ":
        if "CA" not in colors: colors.append("CA")
    return out, colors

def designation_from_grades(tokens: List[str]) -> Optional[str]:
    if not tokens: return None
    for t in tokens:
        if t.startswith("PF") or t.startswith("PR"): return "PF"
    for t in tokens:
        if t.startswith("MS"): return "MS"
    return None

def pattern_info(text: str) -> Tuple[bool, Optional[str]]:
    s = (text or "").upper()
    is_pattern = "PATTERN" in s
    m = re.search(r"\bHERN-?A?(\d+)\b", s)
    hern = m.group(1) if m else None
    return is_pattern, hern

def color_from_text(text: str) -> Optional[str]:
    s = (text or "").upper()
    if " BN" in s: return "BN"
    if " RB" in s: return "RB"
    if " RD" in s: return "RD"
    return None

def build_key(year: Optional[str] = None,
              lang: Optional[str] = None,
              pattern: bool = False,
              hern: Optional[str] = None,
              denom: Optional[str] = None,
              desig: Optional[str] = None,
              color: Optional[str] = None) -> str:
    parts: List[str] = []
    if year: parts.append(year)
    if lang: parts.append(lang)
    if pattern: parts.append("PATTERN")
    if hern: parts.append(f"HERN-{hern}")
    if denom: parts.append(denom)
    if desig: parts.append(desig)
    if color: parts.append(color)
    return "|".join(parts)

def first_grade(tokens: List[str]) -> Optional[str]:
    return tokens[0] if tokens else None

# Detect "SET" titles (kept in /search, excluded in /match)
_SET_RE = re.compile(r"\b(PROOF\s+SET|MINT\s+SET|UNC(?:IR)?CULATED\s+SET|SET(S)?)\b", re.IGNORECASE)

def is_set_title(text: Optional[str]) -> bool:
    return bool(text and _SET_RE.search(text))

def aggregate_group(lots: List[Dict[str, Any]]) -> Dict[str, Any]:
    sold_prices = [l["sold_price"] for l in lots if isinstance(l.get("sold_price"), (int, float))]
    agg: Dict[str, Any] = {
        "sales_count": len(sold_prices),
        "avg_price": (sum(sold_prices) / len(sold_prices)) if sold_prices else None,
        "median_price": (statistics.median(sold_prices) if sold_prices else None),
        "min_price": (min(sold_prices) if sold_prices else None),
        "max_price": (max(sold_prices) if sold_prices else None),
    }
    per_grade: Dict[str, List[float]] = {}
    for l in lots:
        if l.get("status") != "sold":
            continue
        p = l.get("sold_price")
        g = first_grade(l.get("grade_tokens") or [])
        if g and isinstance(p, (int, float)):
            per_grade.setdefault(g, []).append(p)
    grade_rows = []
    for g, plist in per_grade.items():
        grade_rows.append({
            "grade": g,
            "count": len(plist),
            "avg": sum(plist) / len(plist),
            "median": statistics.median(plist),
            "min": min(plist),
            "max": max(plist),
        })
    def _gkey(row: Dict[str, Any]) -> Tuple[int, str]:
        m = re.search(r"(\d{1,2})$", row["grade"])
        return (int(m.group(1)) if m else -1, row["grade"])
    grade_rows.sort(key=_gkey, reverse=True)
    agg["grades"] = grade_rows
    return agg

def normalize_lot(lot: Dict[str, Any]) -> Dict[str, Any]:
    title = str(lot.get("title") or "")
    grade_tokens, color_tokens = extract_grades(title)
    year = first_year(title)
    lang = ("AFRIKAANS" if "AFRIKAANS" in (title.upper()) else "ENGLISH" if "ENGLISH" in (title.upper()) else None)
    denom = denom_token(title)
    is_pattern, hern = pattern_info(title)
    color = color_from_text(title) or (color_tokens[0] if color_tokens else None)
    desig = designation_from_grades(grade_tokens)
    k = build_key(year, lang, is_pattern, hern, denom, desig, color)
    status_norm = (str(lot.get("status") or "").strip().lower().split()[0] or "")
    return {
        "_type": "auction",
        "row_id": lot.get("row_id"),
        "title": title,
        "status": status_norm,
        "sold_price": parse_number(lot.get("sold_price")),
        "sold_date": lot.get("sold_date"),
        "url": lot.get("url"),
        "grade_tokens": grade_tokens,
        "year": year,
        "lang": lang,
        "denom": denom,
        "is_pattern": is_pattern,
        "hern": hern,
        "color": color,
        "desig": desig,
        "key": k,
        "search": " ".join(str(x) for x in [lot.get("row_id"), title, lot.get("status"), lot.get("sold_price"), lot.get("url") or ""]).lower()
    }

# -------------------- AUTH (strict for everything except /search) --------------------
async def _origin_ok(request: Request) -> bool:
    origin = request.headers.get("origin") or ""
    referer = request.headers.get("referer") or ""
    if any(origin.startswith(o) for o in ALLOWED_WEB_ORIGINS if origin):
        return True
    try:
        r = urlparse(referer)
        ref_root = f"{r.scheme}://{r.netloc}" if r.scheme and r.netloc else ""
    except Exception:
        ref_root = ""
    if any(ref_root.startswith(o) for o in ALLOWED_WEB_ORIGINS if ref_root):
        return True
    return False

async def check_auth(request: Request):
    client_ip = request.client.host
    api_key = request.headers.get("X-API-Key") or request.query_params.get("api_key")
    if api_key and api_key in API_KEYS:
        allowed = API_KEYS[api_key]
        if "*" not in allowed["ips"] and client_ip not in allowed["ips"]:
            raise HTTPException(status_code=403, detail=f"IP {client_ip} not allowed")
        return {"datasets": allowed["datasets"], "ip": client_ip, "admin": False, "via": "key"}
    if await _origin_ok(request):
        return {"datasets": ["auction", "ngc"], "ip": client_ip, "admin": False, "via": "web-origin"}
    raise HTTPException(status_code=403, detail="Invalid or missing API key")

# -------------------- STARTUP --------------------
@app.on_event("startup")
async def startup_event():
    global auctions_cache, ngc_cache
    print("🚀 Starting up... loading data from GitHub")
    async with httpx.AsyncClient() as client:
        auctions_cache = []
        for url in AUCTION_URLS:
            print(f"📥 Fetching auction data: {url}")
            r = await client.get(url, timeout=20.0)
            r.raise_for_status()
            data = r.json()
            print(f"✅ Loaded {len(data)} lots from {url}")
            auctions_cache.extend(data)
        print(f"📥 Fetching NGC data: {NGC_URL}")
        r = await client.get(NGC_URL, timeout=30.0)
        r.raise_for_status()
        ngc_cache = r.json()
        print(f"✅ Loaded {len(ngc_cache)} NGC coins")
    print("🎉 Data loading complete!")

# -------------------- ROOT -----------------------
@app.get("/")
async def root(auth=Depends(check_auth)):
    return JSONResponse(content={
        "status": "ok",
        "auctions": len(auctions_cache),
        "ngc": len(ngc_cache),
        "allowed": auth["datasets"],
        "ip": auth["ip"],
        "admin": auth["admin"]
    })

# -------------------- SEARCH (PUBLIC) ---------------------
def _query_info(q: str) -> Dict[str, Optional[str]]:
    return {
        "year": first_year(q),
        "denom": denom_token(q),
    }

@app.get("/search")
async def search(
    request: Request,
    q: str = Query(..., description="Search text (required)"),
    dataset: Literal["all", "auction", "ngc"] = Query("all"),
    status: Literal["any", "sold", "unsold"] = Query("any"),
    minPrice: Optional[float] = None,
    maxPrice: Optional[float] = None,
    grade: Optional[str] = None,
    limit: int = Query(100, description="Max results (default 100)"),
):
    if not q.strip():
        return JSONResponse(content={"error": "Query 'q' is required"}, status_code=400)

    # PUBLIC: always allow both datasets
    auctions, ngc = auctions_cache, ngc_cache
    qi = _query_info(q)

    # --- Auctions filter ---
    auction_results = []
    if dataset in ["all", "auction"]:
        for lot in auctions:
            title = lot.get("title") or ""
            # basic token contains
            if not text_contains(title, q):
                continue
            # stricter: if year/denom present in query, require exact match on those
            if qi["year"] and first_year(title) != qi["year"]:
                continue
            if qi["denom"] and denom_token(title) != qi["denom"]:
                continue
            if status != "any" and (lot.get("status") or "").lower() != status:
                continue
            price = parse_number(lot.get("sold_price"))
            if minPrice is not None and (price is None or price < minPrice):
                continue
            if maxPrice is not None and (price is None or price > maxPrice):
                continue
            if grade and grade.upper() not in title.upper():
                continue
            auction_results.append(lot)
        auction_results = auction_results[:limit]

    # --- NGC filter ---
    ngc_results = []
    if dataset in ["all", "ngc"]:
        for coin in ngc:
            name = f"{coin.get('Coin Name') or ''} {coin.get('Designation') or ''} {coin.get('Grades') or ''}"
            if not text_contains(name, q):
                continue
            if qi["year"] and first_year(coin.get("Coin Name","")) != qi["year"]:
                continue
            if qi["denom"] and denom_token(coin.get("Coin Name","")) != qi["denom"]:
                continue
            if grade and grade.upper() not in name.upper():
                continue
            ngc_results.append(coin)
        ngc_results = ngc_results[:limit]

    # --- Matches (year-based, only when both sides present) ---
    matches = []
    if dataset in ["all"] and auction_results and ngc_results:
        year_pattern = _year_re
        year_to_coins: Dict[str, List[Dict[str, Any]]] = {}
        for coin in ngc_results:
            years = year_pattern.findall(coin.get("Coin Name", ""))
            for y in [f"{a}{b}{c}{d}" for a,b,c,d in years]:  # flatten tuples to yyyy
                year_to_coins.setdefault(y, []).append(coin)
        for lot in auction_results:
            for m in year_pattern.finditer(lot.get("title","")):
                y = m.group(0)
                if y in year_to_coins:
                    matches.append({"auction": lot, "ngc": year_to_coins[y]})
                    break
        matches = matches[:limit]

    return JSONResponse(content={
        "matches": matches,
        "auctions": auction_results,
        "ngc": ngc_results
    })

# -------------------- MATCH (auction-only, excludes SET) ---------------------
@app.get("/match")
async def match_endpoint(
    request: Request,
    q: Optional[str] = Query(None, description="Free text filter on lot title before grouping"),
    status: Literal["sold", "unsold", "any"] = Query("sold"),
    min_price: Optional[float] = Query(None),
    max_price: Optional[float] = Query(None),
    grade_contains: Optional[str] = Query(None),
    months_back: Optional[int] = Query(None, ge=1, le=120),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    limit: int = Query(200, ge=1, le=5000),
    sort_by: Literal["avg_price", "median_price", "sales_count", "max_price", "min_price"] = Query("avg_price"),
    sort_dir: Literal["asc", "desc"] = Query("desc"),
    auth=Depends(check_auth)
):
    if "auction" not in auth["datasets"]:
        raise HTTPException(status_code=403, detail="API key not permitted for auction dataset")

    # ---- date window (same as you had) ----
    def _parse_date_yyyy_mm_dd(s: Optional[str]) -> Optional[date]:
        if not s: return None
        try: return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
        except: return None

    start_d = end_d = None
    if months_back is not None:
        today = date.today()
        m = today.month - months_back
        y = today.year + (m - 1) // 12
        m = (m - 1) % 12 + 1
        start_d = date(y, m, 1)
        end_d = today
    else:
        start_d = _parse_date_yyyy_mm_dd(date_from)
        end_d = _parse_date_yyyy_mm_dd(date_to)

    def _within_range(sold_date_str: Optional[str]) -> bool:
        if start_d is None and end_d is None: return True
        if not sold_date_str: return False
        d = _parse_date_yyyy_mm_dd(sold_date_str)
        if not d: return False
        if start_d and d < start_d: return False
        if end_d and d > end_d: return False
        return True

    # ---- derive constraints from the query itself ----
    q_year  = first_year(q or "")
    q_denom = denom_token(q or "")

    # Normalize auctions
    norm_rows = [normalize_lot(l) for l in auctions_cache]

    gc = (grade_contains or "").upper().replace(" ", "")

    def keep(l: Dict[str, Any]) -> bool:
        # exclude sets for MATCHED only
        if "SET" in (l.get("title") or "").upper():
            return False

        # must have year + denom for grouping
        if not l.get("year") or not l.get("denom"):
            return False

        # free-text contains (still helpful), but…
        if not text_contains(l.get("title", ""), q):
            return False

        # …hard constraints from the query
        if q_year  and l.get("year")  != q_year:
            return False
        if q_denom and l.get("denom") != q_denom:
            return False

        st = (l.get("status") or "").lower()
        if status != "any" and st != status:
            return False

        p = l.get("sold_price")
        if min_price is not None and (p is None or p < min_price):
            return False
        if max_price is not None and (p is None or p > max_price):
            return False

        if gc:
            tokens = [t.upper() for t in (l.get("grade_tokens") or [])]
            if not any(gc in t for t in tokens):
                return False

        if not _within_range(l.get("sold_date")):
            return False

        return True

    filtered = [l for l in norm_rows if keep(l)]

    # ---- group/aggregate/sort/limit (unchanged) ----
    groups: Dict[str, List[Dict[str, Any]]] = {}
    meta: Dict[str, Dict[str, Any]] = {}
    for lot in filtered:
        k = lot.get("key")
        if not k: continue
        groups.setdefault(k, []).append(lot)
        if k not in meta:
            meta[k] = {
                "key": k, "year": lot.get("year"), "lang": lot.get("lang"),
                "pattern": lot.get("is_pattern", False), "hern": lot.get("hern"),
                "denom": lot.get("denom"), "desig": lot.get("desig"), "color": lot.get("color"),
            }

    out_rows: List[Dict[str, Any]] = []
    for k, lots in groups.items():
        sold_lots = [l for l in lots if l.get("status") == "sold" and isinstance(l.get("sold_price"), (int, float))]
        agg = aggregate_group(sold_lots)
        sample = sorted(lots, key=lambda x: (x.get("sold_price") or 0), reverse=True)[:3]
        out_rows.append({
            **meta[k],
            **agg,
            "sample_lots": [{
                "sold_date": s.get("sold_date"),
                "title": s.get("title"),
                "sold_price": s.get("sold_price"),
                "grade": first_grade(s.get("grade_tokens") or []),
                "url": s.get("url"),
            } for s in sample],
        })

    reverse = (sort_dir == "desc")
    out_rows.sort(key=lambda r: (r.get(sort_by) is None, r.get(sort_by)), reverse=reverse)

    return JSONResponse(content={"count": len(out_rows), "items": out_rows[:limit]})

# -------------------- MATCH DETAILS / LOTS (inherit SET exclusion & date window) ---------------------
@app.get("/match/{key}")
async def match_details(
    key: str,
    months_back: Optional[int] = Query(None, ge=1, le=120),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    auth=Depends(check_auth)
):
    if "auction" not in auth["datasets"]:
        raise HTTPException(status_code=403, detail="API key not permitted for auction dataset")

    start_d = end_d = None
    if months_back is not None:
        today = date.today()
        m = today.month - months_back
        y = today.year + (m - 1) // 12
        m = (m - 1) % 12 + 1
        start_d = date(y, m, 1); end_d = today
    else:
        start_d = _parse_date_yyyy_mm_dd(date_from)
        end_d = _parse_date_yyyy_mm_dd(date_to)

    def _within_range(sold_date_str: Optional[str]) -> bool:
        if start_d is None and end_d is None:
            return True
        if not sold_date_str:
            return False
        d = _parse_date_yyyy_mm_dd(sold_date_str)
        if not d:
            return False
        if start_d and d < start_d:
            return False
        if end_d and d > end_d:
            return False
        return True

    norm_rows = [normalize_lot(l) for l in auctions_cache]
    lots_all = [r for r in norm_rows if r.get("key") == key and not is_set_title(r.get("title"))]
    lots = [l for l in lots_all if _within_range(l.get("sold_date"))]
    if not lots:
        raise HTTPException(status_code=404, detail="Key not found or no matching lots in date window")

    sold_lots = [l for l in lots if l.get("status") == "sold" and isinstance(l.get("sold_price"), (int, float))]
    agg = aggregate_group(sold_lots)
    top_lots = sorted(sold_lots, key=lambda x: (x.get("sold_price") or 0), reverse=True)[:10]

    return JSONResponse(content={
        "key": key,
        "meta": {
            "year": lots[0].get("year"),
            "lang": lots[0].get("lang"),
            "pattern": lots[0].get("is_pattern", False),
            "hern": lots[0].get("hern"),
            "denom": lots[0].get("denom"),
            "desig": lots[0].get("desig"),
            "color": lots[0].get("color"),
        },
        "sales_count": agg["sales_count"],
        "avg_price": agg["avg_price"],
        "median_price": agg["median_price"],
        "min_price": agg["min_price"],
        "max_price": agg["max_price"],
        "grades": agg["grades"],
        "top_lots": [
            {
                "sold_date": s.get("sold_date"),
                "title": s.get("title"),
                "sold_price": s.get("sold_price"),
                "grade": first_grade(s.get("grade_tokens") or []),
                "url": s.get("url"),
            } for s in top_lots
        ],
        "lots_total": len(lots)
    })

@app.get("/match/{key}/lots")
async def match_lots(
    key: str,
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=500),
    status: Literal["any", "sold", "unsold"] = Query("any"),
    months_back: Optional[int] = Query(None, ge=1, le=120),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    auth=Depends(check_auth)
):
    if "auction" not in auth["datasets"]:
        raise HTTPException(status_code=403, detail="API key not permitted for auction dataset")

    start_d = end_d = None
    if months_back is not None:
        today = date.today()
        m = today.month - months_back
        y = today.year + (m - 1) // 12
        m = (m - 1) % 12 + 1
        start_d = date(y, m, 1); end_d = today
    else:
        start_d = _parse_date_yyyy_mm_dd(date_from)
        end_d = _parse_date_yyyy_mm_dd(date_to)

    def _within_range(sold_date_str: Optional[str]) -> bool:
        if start_d is None and end_d is None:
            return True
        if not sold_date_str:
            return False
        d = _parse_date_yyyy_mm_dd(sold_date_str)
        if not d:
            return False
        if start_d and d < start_d:
            return False
        if end_d and d > end_d:
            return False
        return True

    norm_rows = [normalize_lot(l) for l in auctions_cache]
    lots = [r for r in norm_rows if r.get("key") == key and not is_set_title(r.get("title"))]
    lots = [l for l in lots if _within_range(l.get("sold_date"))]
    if status != "any":
        lots = [l for l in lots if (l.get("status") or "") == status]

    total = len(lots)
    start = (page - 1) * per_page
    end = start + per_page
    slice_ = lots[start:end]

    return JSONResponse(content={
        "key": key,
        "page": page,
        "per_page": per_page,
        "total": total,
        "items": [
            {
                "sold_date": s.get("sold_date"),
                "title": s.get("title"),
                "status": s.get("status"),
                "sold_price": s.get("sold_price"),
                "grade": first_grade(s.get("grade_tokens") or []),
                "url": s.get("url"),
            } for s in slice_
        ]
    })
