import argparse
import csv
import hashlib
import html
import io
import json
import random
import re
import shutil
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qs, quote, unquote, urlparse

import requests
from PIL import Image, ImageFile


ImageFile.LOAD_TRUNCATED_IMAGES = True


ITEM_ID_RE = re.compile(r"(?:[?&](?:id|itemId|item_id|item_num_id)=|/i|item_id_)(\d{6,})")
FILENAME_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
IMG_URL_RE = re.compile(r'(?:(?:https?:)?//)[^"\'<>\s]+?(?:\.jpg|\.jpeg|\.png|\.webp)(?:_[^"\'<>\s]*)?', re.I)
IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.I)
PUBLIC_DETAIL_TEXT = (
    "价格说明",
    "被比较价格",
    "标价",
    "销售价",
    "淘宝平台价格管理规则",
    "优惠券",
    "满减",
)
BAD_IMAGE_TOKENS = (
    "avatar",
    "icon",
    "logo",
    "sprite",
    "loading",
    "spaceball",
    "price-desc",
    "rule",
    "-tps-",
    "!!600000000",
)
MIN_DETAIL_IMAGE_HEIGHT = 500
MAX_DETAIL_IMAGE_ASPECT_RATIO = 2.2


def progress(message: str) -> None:
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {message}", flush=True)


def is_user_validate_error(value: Any) -> bool:
    text = str(value)
    return "FAIL_SYS_USER_VALIDATE" in text or "RGV587_ERROR" in text


def sleep_with_jitter(base_seconds: float, jitter_seconds: float = 0, reason: str = "") -> None:
    seconds = max(0.0, base_seconds) + random.uniform(0, max(0.0, jitter_seconds))
    if seconds <= 0:
        return
    if reason:
        progress(f"Sleep {seconds:.1f}s: {reason}")
    time.sleep(seconds)


@dataclass
class Product:
    rank: int
    product_id: str
    title: str = ""
    url: str = ""
    shop: str = ""
    price: str = ""
    sales: str = ""
    pic_url: str = ""


def sanitize_folder_name(value: str, fallback: str = "keyword") -> str:
    value = FILENAME_BAD_CHARS.sub("_", value).strip().rstrip(".")
    value = re.sub(r"\s+", " ", value)
    return value[:120] or fallback


def clean_text(value: str) -> str:
    value = re.sub(r"<[^>]+>", "", value or "")
    value = html.unescape(value)
    return re.sub(r"\s+", " ", value).strip()


def read_keywords(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8-sig")
    seen: set[str] = set()
    keywords: list[str] = []
    for line in text.splitlines():
        keyword = line.strip()
        if not keyword or keyword in seen:
            continue
        seen.add(keyword)
        keywords.append(keyword)
    return keywords


def parse_cookie_header(cookie_text: str) -> dict[str, str]:
    cookie_text = cookie_text.strip()
    if cookie_text.lower().startswith("cookie:"):
        cookie_text = cookie_text.split(":", 1)[1].strip()
    cookies: dict[str, str] = {}
    for part in cookie_text.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        if name:
            cookies[name] = value.strip()
    return cookies


def normalize_image_url(url: str) -> str:
    url = html.unescape(unquote((url or "").strip()))
    if not url:
        return ""
    if url.startswith("//"):
        url = "https:" + url
    if url.startswith("http://"):
        url = "https://" + url[7:]
    return url


def is_valid_image_url(url: str) -> bool:
    url = normalize_image_url(url)
    host = urlparse(url).netloc.lower()
    lowered = url.lower()
    if not url.startswith("https://"):
        return False
    if "alicdn.com" not in host and "taobaocdn.com" not in host:
        return False
    return not any(token in lowered for token in BAD_IMAGE_TOKENS)


def dedupe_urls(urls: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for url in urls:
        url = normalize_image_url(url)
        if not url or url in seen or not is_valid_image_url(url):
            continue
        seen.add(url)
        result.append(url)
    return result


def extract_item_id(value: str) -> str:
    value = value or ""
    match = ITEM_ID_RE.search(value)
    if match:
        return match.group(1)
    parsed = urlparse(value)
    query = parse_qs(parsed.query)
    for key in ("id", "itemId", "item_id", "item_num_id"):
        if query.get(key) and query[key][0].isdigit():
            return query[key][0]
    return value if re.fullmatch(r"\d{6,}", value) else ""


def compact_json(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def unwrap_jsonp(text: str) -> Any:
    text = text.strip()
    if not text:
        raise ValueError("empty response")
    if text.startswith("{") or text.startswith("["):
        return json.loads(text)
    start = text.find("(")
    end = text.rfind(")")
    if start >= 0 and end > start:
        return json.loads(text[start + 1 : end])
    raise ValueError(f"unknown response format: {text[:120]}")


def walk_json(value: Any) -> Iterable[Any]:
    yield value
    if isinstance(value, dict):
        for child in value.values():
            yield from walk_json(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_json(child)


def find_image_urls(value: Any) -> list[str]:
    urls: list[str] = []
    for node in walk_json(value):
        if isinstance(node, str):
            urls.extend(IMG_URL_RE.findall(node))
        elif isinstance(node, dict):
            for key in ("url", "img", "image", "pic", "picUrl", "pic_url", "src"):
                item = node.get(key)
                if isinstance(item, str):
                    urls.append(item)
    return dedupe_urls(urls)


def find_first_string(node: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = node.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (int, float)):
            return str(value)
    return ""


def is_ad_product_node(node: dict[str, Any]) -> bool:
    text = json.dumps(node, ensure_ascii=False)
    lowered = text.lower()
    return (
        "click.simba.taobao.com" in lowered
        or '"x_ad": "1"' in text
        or '"x_ad":"1"' in text
        or '"isP4p": "true"' in text
        or '"isP4p":"true"' in text
        or '"isP4p": true' in text
        or '"isP4p":true' in text
        or "sourcetypekey:2_ad" in lowered
    )


def is_public_detail_html(text: str) -> bool:
    return any(token in text for token in PUBLIC_DETAIL_TEXT)


class MTopClient:
    def __init__(self, cookie_file: Path, timeout: int = 25):
        self.session = requests.Session()
        self.timeout = timeout
        self.app_key = "12574478"
        self.session.headers.update(
            {
                "accept": "application/json,text/plain,*/*",
                "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
                "content-type": "application/x-www-form-urlencoded",
                "origin": "https://uland.taobao.com",
                "referer": "https://uland.taobao.com/",
                "user-agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/149.0.0.0 Safari/537.36 Edg/149.0.0.0"
                ),
            }
        )
        cookies = parse_cookie_header(cookie_file.read_text(encoding="utf-8"))
        if not cookies:
            raise ValueError(f"No cookies parsed from {cookie_file}")
        for name, value in cookies.items():
            self.session.cookies.set(name, value, domain=".taobao.com", path="/")
            self.session.cookies.set(name, value, domain=".m.taobao.com", path="/")

    def token(self) -> str:
        candidates: list[tuple[int, str]] = []
        for cookie in self.session.cookies:
            if cookie.name != "_m_h5_tk" or "_" not in cookie.value:
                continue
            token, expires = cookie.value.split("_", 1)
            if token:
                candidates.append((int(expires) if expires.isdigit() else 0, token))
        if not candidates:
            return ""
        candidates.sort(reverse=True)
        return candidates[0][1]

    def sign(self, t: str, data: str) -> str:
        token = self.token()
        source = f"{token}&{t}&{self.app_key}&{data}"
        return hashlib.md5(source.encode("utf-8")).hexdigest()

    def call(
        self,
        api: str,
        version: str,
        data_obj: dict[str, Any],
        *,
        method: str = "POST",
        response_type: str = "originaljson",
        data_type: str = "json",
        callback: str = "",
    ) -> Any:
        data = compact_json(data_obj)
        last_error = ""
        for _ in range(4):
            t = str(int(time.time() * 1000))
            params = {
                "jsv": "2.7.2",
                "appKey": self.app_key,
                "t": t,
                "sign": self.sign(t, data),
                "api": api,
                "v": version,
                "type": response_type,
                "dataType": data_type,
            }
            if callback:
                params["callback"] = callback
            url = f"https://h5api.m.taobao.com/h5/{api}/{version}/"
            if method.upper() == "GET":
                response = self.session.get(url, params={**params, "data": data}, timeout=self.timeout)
            else:
                response = self.session.post(url, params=params, data={"data": data}, timeout=self.timeout)
            try:
                parsed = unwrap_jsonp(response.text)
            except ValueError as exc:
                last_error = str(exc)
                time.sleep(0.6)
                continue
            ret = parsed.get("ret") if isinstance(parsed, dict) else None
            ret_text = " ".join(ret or [])
            if "TOKEN_EXOIRED" in ret_text or "TOKEN_EXPIRED" in ret_text or "TOKEN_EMPTY" in ret_text:
                last_error = ret_text
                continue
            if "FAIL_SYS_USER_VALIDATE" in ret_text or "RGV587_ERROR" in ret_text:
                raise RuntimeError(ret_text)
            return parsed
        raise RuntimeError(last_error or "mtop request failed")

    def get_text(self, url: str) -> str:
        response = self.session.get(normalize_image_url(url), timeout=self.timeout)
        response.raise_for_status()
        return response.text

    def get_bytes(self, url: str) -> bytes:
        response = self.session.get(normalize_image_url(url), timeout=self.timeout)
        response.raise_for_status()
        return response.content


def parse_search_products(payload: Any, limit: int) -> list[Product]:
    products: list[Product] = []
    seen: set[str] = set()
    for node in walk_json(payload):
        if not isinstance(node, dict):
            continue
        if is_ad_product_node(node):
            continue
        raw_id = find_first_string(
            node,
            ("itemId", "item_id", "itemNumId", "item_num_id", "auctionId", "nid", "id"),
        )
        url = find_first_string(node, ("url", "itemUrl", "item_url", "auctionURL", "detailUrl"))
        product_id = extract_item_id(raw_id) or extract_item_id(url)
        if not product_id or product_id in {"0", "1"} or product_id in seen:
            continue
        title = clean_text(find_first_string(node, ("title", "raw_title", "name", "itemTitle", "shortTitle")))
        shop = find_first_string(node, ("shop", "shopName", "nick", "sellerNick"))
        price = find_first_string(node, ("price", "view_price", "salePrice", "finalPrice"))
        sales = find_first_string(node, ("sales", "realSales", "tradeCount", "payNum"))
        pic_url = find_first_string(node, ("picUrl", "pic_url", "image", "img", "pictUrl"))
        seen.add(product_id)
        products.append(
            Product(
                rank=len(products) + 1,
                product_id=product_id,
                title=title[:180],
                url=f"https://item.taobao.com/item.htm?id={product_id}",
                shop=shop,
                price=price,
                sales=sales,
                pic_url=normalize_image_url(pic_url),
            )
        )
        if len(products) >= limit:
            break
    return products


def search_products(
    client: MTopClient,
    keyword: str,
    limit: int,
    *,
    page_delay: float = 0,
    page_delay_jitter: float = 0,
) -> list[Product]:
    products: list[Product] = []
    seen: set[str] = set()
    page_no = 1
    while len(products) < limit and page_no <= 10:
        cna = client.session.cookies.get("cna", domain=".taobao.com") or client.session.cookies.get("cna") or ""
        params = {
            "device": "HMA-AL00",
            "isBeta": "false",
            "grayHair": "false",
            "from": "nt_history",
            "brand": "HUAWEI",
            "info": "wifi",
            "index": "4",
            "rainbow": "",
            "schemaType": "auction",
            "elderHome": "false",
            "isEnterSrpSearch": "true",
            "newSearch": "false",
            "network": "wifi",
            "subtype": "",
            "hasPreposeFilter": "false",
            "prepositionVersion": "v2",
            "client_os": "Android",
            "gpsEnabled": "false",
            "searchDoorFrom": "srp",
            "debug_rerankNewOpenCard": "false",
            "homePageVersion": "v7",
            "searchElderHomeOpen": "false",
            "search_action": "initiative",
            "sugg": "_4_1",
            "sversion": "13.6",
            "style": "list",
            "ttid": "600000@taobao_pc_10.7.0",
            "needTabs": "true",
            "areaCode": "CN",
            "vm": "nw",
            "countryNum": "156",
            "m": "pc_sem",
            "page": str(page_no),
            "n": 48,
            "q": quote(keyword),
            "qSource": "url",
            "pageSource": "",
            "tab": "all",
            "pageSize": 48,
            "totalPage": 100,
            "totalResults": 4800,
            "sourceS": str((page_no - 1) * 48),
            "sort": "_coefp",
            "bcoffset": "",
            "ntoffset": "",
            "filterTag": "",
            "service": "",
            "prop": "",
            "loc": "",
            "start_price": None,
            "end_price": None,
            "startPrice": None,
            "endPrice": None,
            "itemIds": None,
            "p4pIds": None,
            "p4pS": None,
            "categoryp": "",
            "ha3Kvpairs": None,
            "myCNA": cna,
            "screenResolution": "1536x864",
            "viewResolution": "1513x1077",
            "userAgent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/149.0.0.0 Safari/537.36 Edg/149.0.0.0"
            ),
            "couponUnikey": "",
            "subTabId": "",
            "np": "",
            "clientType": "h5",
            "isNewDomainAb": "false",
            "forceOldDomain": "false",
        }
        payload = client.call(
            "mtop.relationrecommend.wirelessrecommend.recommend",
            "2.0",
            {"appId": "43356", "params": compact_json(params)},
            method="GET",
            response_type="jsonp",
            data_type="jsonp",
            callback=f"mtopjsonp{page_no}",
        )
        batch = parse_search_products(payload, limit)
        for product in batch:
            if product.product_id in seen:
                continue
            seen.add(product.product_id)
            product.rank = len(products) + 1
            products.append(product)
            if len(products) >= limit:
                break
        page_no += 1
        if len(products) < limit and page_no <= 10:
            sleep_with_jitter(page_delay, page_delay_jitter, "search next page")
    return products


def parse_detail_from_payload(payload: Any) -> tuple[dict[str, str], list[str], list[str], str]:
    info = {"title": "", "shop": "", "price": "", "sales": ""}
    main_images: list[str] = []
    detail_urls: list[str] = []
    desc_url = ""

    for node in walk_json(payload):
        if isinstance(node, str):
            if "descUrl" in node or "taobaoDescUrl" in node:
                try:
                    nested = json.loads(node)
                except Exception:
                    nested = None
                if nested is not None:
                    _, _, nested_detail, nested_desc = parse_detail_from_payload(nested)
                    detail_urls.extend(nested_detail)
                    desc_url = desc_url or nested_desc
            continue
        if not isinstance(node, dict):
            continue

        info["title"] = info["title"] or find_first_string(node, ("title", "itemTitle", "name"))
        info["shop"] = info["shop"] or find_first_string(node, ("shopName", "sellerNick", "nick"))
        info["price"] = info["price"] or find_first_string(node, ("price", "salePrice", "finalPrice"))
        info["sales"] = info["sales"] or find_first_string(node, ("sales", "sellCount", "tradeCount"))

        for key in ("images", "mainImages", "pics", "skuImages"):
            value = node.get(key)
            if isinstance(value, list):
                main_images.extend(str(x) for x in value if isinstance(x, str))
                for child in value:
                    if isinstance(child, dict):
                        main_images.extend(find_image_urls(child))

        for key in (
            "descUrl",
            "taobaoDescUrl",
            "pcDescUrl",
            "h5DescUrl",
            "h5moduleDescUrl",
            "moduleDescUrl",
            "newTaobaoH5DescUrl",
            "pcADescUrl",
            "taobaoPcDescUrl",
            "tmallDescUrl",
        ):
            value = node.get(key)
            if isinstance(value, str) and value.strip():
                desc_url = value.strip()

        for key in ("detailImages", "descImages"):
            value = node.get(key)
            if value:
                detail_urls.extend(find_image_urls(value))
        for key in ("wdescContent", "content"):
            value = node.get(key)
            if value:
                detail_urls.extend(extract_detail_images_text_aware(value))

    return info, dedupe_urls(main_images), dedupe_urls(detail_urls), normalize_image_url(desc_url)


def extract_detail_images_from_html(text: str) -> list[str]:
    text = IMG_TAG_RE.sub(lambda match: "" if is_public_detail_html(html.unescape(match.group(0))) else match.group(0), text)
    marker_positions = [text.find(token) for token in PUBLIC_DETAIL_TEXT if token in text]
    if marker_positions:
        text = text[: min(marker_positions)]
    urls = IMG_URL_RE.findall(text)
    return dedupe_urls(urls)


def extract_detail_images_text_aware(value: Any) -> list[str]:
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, ensure_ascii=False)
    return extract_detail_images_from_html(text)


def desc_params_from_url(url: str) -> dict[str, str]:
    parsed = urlparse(normalize_image_url(url))
    query = parse_qs(parsed.query)
    params: dict[str, str] = {}
    for key in ("id", "descVersion", "type", "f", "sellerType"):
        if query.get(key):
            params[key] = query[key][0]
    return params


def desc_url_score(url: str) -> tuple[int, int, int]:
    params = desc_params_from_url(url)
    return (
        1 if params.get("type") == "1" else 0,
        1 if params.get("descVersion") == "6.0" else 0,
        1 if params.get("f", "").startswith("icoss!") else 0,
    )


def find_desc_urls(value: Any) -> list[str]:
    keys = {
        "descUrl",
        "taobaoDescUrl",
        "pcDescUrl",
        "h5DescUrl",
        "h5moduleDescUrl",
        "moduleDescUrl",
        "newTaobaoH5DescUrl",
        "pcADescUrl",
        "taobaoPcDescUrl",
        "tmallDescUrl",
    }
    urls: list[str] = []
    for node in walk_json(value):
        if not isinstance(node, dict):
            continue
        for key in keys:
            item = node.get(key)
            if isinstance(item, str) and item.strip():
                urls.append(item.strip())
    seen: set[str] = set()
    result: list[str] = []
    for url in urls:
        normalized = normalize_image_url(url)
        if normalized and normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


def choose_desc_url(urls: list[str]) -> str:
    usable = [url for url in urls if desc_params_from_url(url).get("id") and desc_params_from_url(url).get("f")]
    if not usable:
        return ""
    return sorted(usable, key=desc_url_score, reverse=True)[0]


def collect_product_assets(client: MTopClient, product: Product) -> tuple[dict[str, str], list[str], list[str], str]:
    payload = client.call(
        "mtop.taobao.detail.getdetail",
        "6.0",
        {"itemNumId": product.product_id},
        method="GET",
    )
    info, main_images, detail_images, desc_url = parse_detail_from_payload(payload)

    if product.pic_url:
        main_images = dedupe_urls([product.pic_url, *main_images])

    desc_urls = find_desc_urls(payload)
    if desc_url:
        desc_urls.append(desc_url)
    desc_url = choose_desc_url(desc_urls)
    if desc_url:
        desc_params = desc_params_from_url(desc_url)
        detail_error = ""
        if desc_params.get("id") and desc_params.get("f"):
            try:
                desc_payload = client.call("mtop.taobao.detail.getdesc", "6.0", desc_params, method="GET")
                detail_images = dedupe_urls([*detail_images, *extract_detail_images_text_aware(desc_payload)])
            except Exception as exc:
                detail_error = str(exc)
        try:
            detail_images = dedupe_urls([*detail_images, *extract_detail_images_from_html(client.get_text(desc_url))])
        except Exception:
            pass
        if not detail_images and not detail_error:
            detail_error = "merchant detail images unavailable"
    else:
        detail_error = "merchant detail url unavailable"

    title = info.get("title") or product.title
    shop = info.get("shop") or product.shop
    price = info.get("price") or product.price
    sales = info.get("sales") or product.sales
    return {"title": title, "shop": shop, "price": price, "sales": sales}, main_images, detail_images, detail_error


def download_image_as_jpg(
    client: MTopClient,
    url: str,
    path: Path,
    *,
    min_height: int = 2,
    max_aspect_ratio: float | None = None,
    skip_public_explanation: bool = False,
) -> bool:
    content = client.get_bytes(url)
    with Image.open(io.BytesIO(content)) as image:
        width, height = image.size
        if width <= 1 or height < min_height:
            return False
        if max_aspect_ratio and width / max(height, 1) > max_aspect_ratio:
            return False
        if skip_public_explanation and looks_like_public_explanation_image(image, len(content)):
            return False
        image = image.convert("RGB")
        path.parent.mkdir(parents=True, exist_ok=True)
        image.save(path, format="JPEG", quality=92)
    return True


def looks_like_public_explanation_image(image: Image.Image, byte_size: int) -> bool:
    width, height = image.size
    if height < 900:
        return False
    pixels = max(width * height, 1)
    bytes_per_megapixel = byte_size / (pixels / 1_000_000)
    sample = image.convert("RGB").resize((80, max(1, int(80 * height / width))))
    data = list(sample.getdata())
    white_ratio = sum(1 for r, g, b in data if r > 235 and g > 235 and b > 235) / len(data)
    gray_ratio = sum(1 for r, g, b in data if abs(r - g) < 18 and abs(g - b) < 18) / len(data)
    dark_text_ratio = sum(1 for r, g, b in data if r < 165 and g < 180 and b < 205) / len(data)
    sparse_white_doc = white_ratio > 0.72 and dark_text_ratio < 0.22 and bytes_per_megapixel < 130_000
    gray_doc = white_ratio > 0.68 and gray_ratio > 0.82 and bytes_per_megapixel < 95_000
    return sparse_white_doc or gray_doc


def reset_asset_dirs(product_dir: Path) -> None:
    for child in (product_dir / "main", product_dir / "detail"):
        if child.exists():
            shutil.rmtree(child)
    merged = product_dir / "detail_merged.jpg"
    if merged.exists():
        merged.unlink()


def merge_jpgs(paths: list[Path], output_path: Path) -> bool:
    images: list[Image.Image] = []
    try:
        for path in paths:
            images.append(Image.open(path).convert("RGB"))
        if not images:
            return False
        width = max(image.width for image in images)
        height = sum(int(image.height * width / image.width) for image in images)
        max_jpeg_side = 65000
        if height > max_jpeg_side:
            width = max(320, int(width * max_jpeg_side / height))
            height = sum(int(image.height * width / image.width) for image in images)
        merged = Image.new("RGB", (width, height), "white")
        y = 0
        for image in images:
            if image.width != width:
                image = image.resize((width, int(image.height * width / image.width)))
            merged.paste(image, (0, y))
            y += image.height
        output_path.parent.mkdir(parents=True, exist_ok=True)
        merged.save(output_path, format="JPEG", quality=90)
        return True
    finally:
        for image in images:
            image.close()


FIELDNAMES = [
    "keyword",
    "rank",
    "product_id",
    "title",
    "shop",
    "price",
    "sales",
    "item_url",
    "main_image_count",
    "detail_image_count",
    "detail_merged_path",
    "status",
    "error",
    "crawled_at",
]


def read_metadata(path: Path) -> dict[str, dict[str, str]]:
    if not path.exists():
        return {}
    rows: dict[str, dict[str, str]] = {}
    with path.open("r", newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            product_id = row.get("product_id") or ""
            if product_id:
                rows[product_id] = row
    return rows


def write_metadata(path: Path, rows: dict[str, dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(rows.values(), key=lambda r: int(r.get("rank") or 10**9))
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
        writer.writeheader()
        for row in ordered:
            writer.writerow({key: row.get(key, "") for key in FIELDNAMES})


def crawl_product(
    client: MTopClient,
    keyword: str,
    keyword_dir: Path,
    product: Product,
    main_mode: str,
    trim_tail_detail_images: int,
) -> dict[str, Any]:
    product_dir = keyword_dir / product.product_id
    detail_merged_path = product_dir / "detail_merged.jpg"
    errors: list[str] = []
    info: dict[str, str] = {"title": product.title, "shop": product.shop, "price": product.price, "sales": product.sales}
    main_paths: list[Path] = []
    detail_paths: list[Path] = []

    try:
        info, main_urls, detail_urls, detail_error = collect_product_assets(client, product)
        if main_mode == "first":
            main_urls = main_urls[:1]
        if trim_tail_detail_images > 0 and len(detail_urls) > trim_tail_detail_images:
            detail_urls = detail_urls[:-trim_tail_detail_images]

        reset_asset_dirs(product_dir)

        for idx, url in enumerate(main_urls, start=1):
            try:
                path = product_dir / "main" / f"{idx:03d}.jpg"
                if download_image_as_jpg(client, url, path):
                    main_paths.append(path)
            except Exception as exc:
                errors.append(f"main {idx}: {exc}")

        detail_idx = 1
        for source_idx, url in enumerate(detail_urls, start=1):
            try:
                path = product_dir / "detail" / f"{detail_idx:03d}.jpg"
                if download_image_as_jpg(
                    client,
                    url,
                    path,
                    min_height=MIN_DETAIL_IMAGE_HEIGHT,
                    max_aspect_ratio=MAX_DETAIL_IMAGE_ASPECT_RATIO,
                ):
                    detail_paths.append(path)
                    detail_idx += 1
            except Exception as exc:
                errors.append(f"detail {source_idx}: {exc}")

        merged = merge_jpgs(detail_paths, detail_merged_path) if detail_paths else False
        if not main_paths:
            errors.append("no main images")
        if not detail_paths:
            errors.append("no merchant detail images")
        if detail_error:
            errors.append(detail_error)
        if detail_paths and not merged:
            errors.append("detail merge failed")
        if main_paths and detail_paths and merged:
            status = "success"
        elif "FAIL_SYS_USER_VALIDATE" in detail_error or "RGV587_ERROR" in detail_error:
            status = "blocked"
        elif main_paths or detail_paths:
            status = "partial"
        else:
            status = "failed"
    except Exception as exc:
        merged = False
        status = "failed"
        errors.append(str(exc))

    return {
        "keyword": keyword,
        "rank": product.rank,
        "product_id": product.product_id,
        "title": info.get("title") or product.title,
        "shop": info.get("shop") or product.shop,
        "price": info.get("price") or product.price,
        "sales": info.get("sales") or product.sales,
        "item_url": product.url,
        "main_image_count": len(main_paths),
        "detail_image_count": len(detail_paths),
        "detail_merged_path": str(detail_merged_path) if merged else "",
        "status": status,
        "error": "; ".join(errors),
        "crawled_at": datetime.now().isoformat(timespec="seconds"),
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Protocol Taobao product image crawler.")
    parser.add_argument("--keyword", default="", help="Single keyword to crawl. Overrides --keywords-file.")
    parser.add_argument("--keywords-file", default="keywords(1).txt")
    parser.add_argument("--cookie-file", default="cookies.txt")
    parser.add_argument("--output", default="output")
    parser.add_argument("--keyword-start", type=int, default=0)
    parser.add_argument("--keyword-limit", type=int, default=1, help="Use 0 to crawl all remaining keywords.")
    parser.add_argument("--products-per-keyword", type=int, default=100)
    parser.add_argument("--main-mode", choices=["first", "all"], default="all")
    parser.add_argument(
        "--trim-tail-detail-images",
        type=int,
        default=0,
        help="Drop this many images from the end of each merchant detail image list before downloading.",
    )
    parser.add_argument("--retry", action="store_true", help="Retry failed and partial products.")
    parser.add_argument("--delay", type=float, default=5)
    parser.add_argument(
        "--delay-jitter",
        type=float,
        default=5,
        help="Add 0..N random seconds to each product delay.",
    )
    parser.add_argument(
        "--keyword-delay",
        type=float,
        default=60,
        help="Sleep seconds between keywords.",
    )
    parser.add_argument(
        "--keyword-delay-jitter",
        type=float,
        default=60,
        help="Add 0..N random seconds to each keyword delay.",
    )
    parser.add_argument(
        "--search-page-delay",
        type=float,
        default=8,
        help="Sleep seconds between search pages for the same keyword.",
    )
    parser.add_argument(
        "--search-page-delay-jitter",
        type=float,
        default=8,
        help="Add 0..N random seconds to each search page delay.",
    )
    parser.add_argument(
        "--block-sleep",
        type=float,
        default=300,
        help="Sleep seconds after Taobao user validation/RGV block. Use 0 to disable sleep.",
    )
    parser.add_argument(
        "--max-consecutive-blocks",
        type=int,
        default=3,
        help="Stop after this many consecutive keyword search validation blocks. Use 0 to keep going.",
    )
    parser.add_argument(
        "--zero-result-sleep",
        type=float,
        default=300,
        help="Sleep seconds before retry when a product returns failed with main=0 and detail=0.",
    )
    parser.add_argument(
        "--zero-result-retries",
        type=int,
        default=1,
        help="Retry a product this many times after failed main=0 detail=0.",
    )
    parser.add_argument(
        "--max-consecutive-zero-results",
        type=int,
        default=5,
        help="Stop after this many consecutive failed main=0 detail=0 products. Use 0 to keep going.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.keyword.strip():
        keywords = [args.keyword.strip()]
    else:
        all_keywords = read_keywords(Path(args.keywords_file))
        if args.keyword_limit == 0:
            keywords = all_keywords[args.keyword_start :]
        else:
            keywords = all_keywords[args.keyword_start : args.keyword_start + args.keyword_limit]
    if not keywords:
        progress("No keywords found.")
        return 1

    client = MTopClient(Path(args.cookie_file))
    output_root = Path(args.output)

    progress(
        f"Start crawl: keywords={len(keywords)}, products_per_keyword={args.products_per_keyword}, "
        f"output={output_root}"
    )

    consecutive_search_blocks = 0
    consecutive_zero_results = 0
    for keyword_index, keyword in enumerate(keywords, start=1):
        keyword_dir = output_root / sanitize_folder_name(keyword)
        metadata_path = keyword_dir / "metadata.csv"
        rows = read_metadata(metadata_path)
        progress(f"[keyword {keyword_index}/{len(keywords)}] Collecting: {keyword}")
        try:
            products = search_products(
                client,
                keyword,
                args.products_per_keyword,
                page_delay=args.search_page_delay,
                page_delay_jitter=args.search_page_delay_jitter,
            )
        except Exception as exc:
            rows[f"__keyword_error_{int(time.time())}"] = {
                "keyword": keyword,
                "rank": "",
                "product_id": "",
                "title": "",
                "shop": "",
                "price": "",
                "sales": "",
                "item_url": "",
                "main_image_count": 0,
                "detail_image_count": 0,
                "detail_merged_path": "",
                "status": "blocked",
                "error": str(exc),
                "crawled_at": datetime.now().isoformat(timespec="seconds"),
            }
            write_metadata(metadata_path, rows)
            progress(f"[keyword {keyword_index}/{len(keywords)}] Search failed: {exc}")
            if is_user_validate_error(exc):
                consecutive_search_blocks += 1
                if args.max_consecutive_blocks > 0 and consecutive_search_blocks >= args.max_consecutive_blocks:
                    progress(
                        f"Stop: consecutive search validation blocks reached "
                        f"{consecutive_search_blocks}/{args.max_consecutive_blocks}."
                    )
                    return 2
                if args.block_sleep > 0:
                    progress(
                        f"Validation block detected. Sleep {args.block_sleep:g}s before next keyword "
                        f"(consecutive={consecutive_search_blocks})."
                    )
                    sleep_with_jitter(args.block_sleep, 0, "validation block")
            continue

        consecutive_search_blocks = 0
        progress(f"[keyword {keyword_index}/{len(keywords)}] Found {len(products)} valid products.")
        for product in products:
            old = rows.get(product.product_id)
            if old and old.get("status") == "success" and not args.retry:
                progress(f"[keyword {keyword_index}/{len(keywords)}] [skip] {product.product_id}")
                continue
            if old and old.get("status") in {"failed", "partial"} and not args.retry:
                progress(f"[keyword {keyword_index}/{len(keywords)}] [skip retry-needed] {product.product_id}")
                continue
            progress(f"[keyword {keyword_index}/{len(keywords)}] [{product.rank}/{len(products)}] {product.product_id}")
            row: dict[str, Any] = {}
            for attempt in range(max(0, args.zero_result_retries) + 1):
                row = crawl_product(
                    client,
                    keyword,
                    keyword_dir,
                    product,
                    args.main_mode,
                    max(0, args.trim_tail_detail_images),
                )
                is_zero_result = (
                    row.get("status") == "failed"
                    and str(row.get("main_image_count")) == "0"
                    and str(row.get("detail_image_count")) == "0"
                )
                if not is_zero_result or attempt >= max(0, args.zero_result_retries):
                    break
                if args.zero_result_sleep > 0:
                    progress(
                        f"[keyword {keyword_index}/{len(keywords)}] [{product.rank}/{len(products)}] "
                        f"{product.product_id} => failed main=0 detail=0, sleep "
                        f"{args.zero_result_sleep:g}s then retry ({attempt + 1}/{args.zero_result_retries})."
                    )
                    sleep_with_jitter(args.zero_result_sleep, 0, "zero-result retry")
            rows[product.product_id] = row
            write_metadata(metadata_path, rows)
            row = rows[product.product_id]
            progress(
                f"[keyword {keyword_index}/{len(keywords)}] [{product.rank}/{len(products)}] "
                f"{product.product_id} => {row.get('status')} "
                f"main={row.get('main_image_count')} detail={row.get('detail_image_count')}"
            )
            if (
                row.get("status") == "failed"
                and str(row.get("main_image_count")) == "0"
                and str(row.get("detail_image_count")) == "0"
            ):
                consecutive_zero_results += 1
                if (
                    args.max_consecutive_zero_results > 0
                    and consecutive_zero_results >= args.max_consecutive_zero_results
                ):
                    progress(
                        f"Stop: consecutive failed main=0 detail=0 products reached "
                        f"{consecutive_zero_results}/{args.max_consecutive_zero_results}."
                    )
                    return 3
            else:
                consecutive_zero_results = 0
            sleep_with_jitter(args.delay, args.delay_jitter)

        if keyword_index < len(keywords):
            sleep_with_jitter(args.keyword_delay, args.keyword_delay_jitter, "next keyword")

    progress("Crawl finished.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
