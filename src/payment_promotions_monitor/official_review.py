"""Public-page evidence boundaries for editorial review, without date guesses."""
from __future__ import annotations
import html
import json
import re
import calendar
from .adapters import Document
from .html_extract import parse_html
from .dates import DateRange, parse_date_range, _single_date
from .public_fragments import render_jko


def jko_public_document(result):
    parsed_source = parse_html(result.text, result.final_url)
    rendered = render_jko(result.text, result.final_url)
    texts, links = (list(rendered["texts"]), list(parsed_source.links) + rendered["links"]) if rendered else ([], list(parsed_source.links))
    def add(value):
        if not isinstance(value, str) or not value.strip() or value.startswith("$"):
            return
        p = parse_html(value, result.final_url)
        if p.text.strip() and p.text not in texts:
            texts.append(p.text)
        links.extend(p.links)
    def walk(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key in {"content", "text", "desc", "title"}:
                    add(child)
                elif key == "__html" and isinstance(child, str) and child.lstrip().startswith("<"):
                    add(child)
                elif key == "children" and isinstance(child, str):
                    add(child)
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)
    if rendered is None:
        for m in re.finditer(r'self\.__next_f\.push\(\[1,("(?:\\.|[^"\\])*")\]\)', result.text):
            try:
                chunk = json.loads(m[1])
            except ValueError:
                continue
            if chunk.lstrip().startswith("<"):
                add(chunk)
                continue
            for record in re.finditer(r"(?:^|\n)[0-9a-f]+:", chunk):
                try:
                    value, _ = json.JSONDecoder().raw_decode(chunk[record.end():])
                    walk(value)
                except ValueError:
                    continue
    match = re.search(r'<meta\s+name=["\']description["\']\s+content=["\']([^"\']*)["\']', result.text, re.I)
    description = html.unescape(match[1]).strip() if match else ""
    # Metadata periods qualify only when the public description begins with a
    # real date range; dates in legal terms or internal editor names do not.
    primary = parse_date_range(description)
    period = None
    if re.match(r"^20\d{2}[/.-]\d{1,2}[/.-]\d{1,2}\s*[-–~～]", description) and primary.start and primary.end:
        period = [primary.start.isoformat(), primary.end.isoformat()]
    months = re.match(r"^(20\d{2})\s+(\d{1,2})\s*[-–~～]\s*(\d{1,2})\s*月", description)
    if not period and months:
        year, first, last = map(int, months.groups())
        if 1 <= first <= last <= 12:
            period = [f"{year:04d}-{first:02d}-01",f"{year:04d}-{last:02d}-{calendar.monthrange(year,last)[1]:02d}"]
    if not period and rendered:
        main_period = parse_date_range("\n".join(texts))
        if main_period.confidence == "high" and main_period.start and main_period.end:
            period = [main_period.start.isoformat(), main_period.end.isoformat()]
    if rendered and rendered["unresolved_refs"]:
        texts.append("monitor_review_required: true")
    text = "\n".join(x for x in [description, *texts, parsed_source.text] if x)
    return Document(result.final_url, parsed_source.title or parsed_source.heading or "街口支付", text, list(dict.fromkeys(links)), result.content_hash, {"official_primary_period": period, "public_render_complete": bool(rendered) and not rendered["unresolved_refs"],
        "public_assets": rendered.get("assets", []) if rendered else [], "public_cards": rendered.get("cards", []) if rendered else []})


def title_deadline(title):
    # An official title explicitly saying YYYY/MM/DD 前 is a cutoff. URL years,
    # publication dates and undated MM/DD titles are never promoted to evidence.
    match = re.search(r"(20\d{2}[/.-]\d{1,2}[/.-]\d{1,2})\s*前", title)
    if match:
        end = _single_date(match[1])
        if end:
            return DateRange(None, end, "high", match[0])
    return None


def review_reason(provider, url, text, dates):
    directories = ((provider == "icashpay" and ("memberbenefits" in url or "/id/2481" in url))
        or (provider == "ipassmoney" and any(x in url for x in ("GMYTGNAYHGIFI64RxCIu", "GI2TSNQHW7ZKA64RZbVj")))
        or (provider == "pluspay" and "PayPay.html" in url)
        or (provider == "jkopay" and url.rstrip("/").endswith("/finance")))
    if directories:
        return "本頁彙整多項銀行、通路或會員優惠，各有不同期間與資格；頁面單一日期不能代表全部子優惠有效，須逐項核對主辦辦法及名額。"
    if provider == "piwallet" and "pi-tickets-event202510-1" in url:
        return "官方文章明載2025百貨周年慶，但未提供可驗證的完整起訖；不以網址月份推定截止，亦不當作2026年已驗證優惠。"
    if "長期活動" in text:
        return "官方僅標示長期活動，未提供固定優惠期間及完整回饋條件；長期服務不等於目前有可領優惠。"
    if not dates.start or not dates.end:
        return "公開文字未提供可驗證的完整活動起訖；圖片與外連辦法尚未完成證據核對，不推定沒有活動或已過期。"
    return "活動期間只出現在一般文字，尚未確認是否為本活動或個別子優惠期間；保留待複核，未當作已驗證推薦。"
