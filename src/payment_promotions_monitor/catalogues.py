"""Read official public catalogues without confusing UI shells with records."""
from __future__ import annotations

import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .html_extract import parse_html


def is_award_notice(title: str) -> bool:
    return bool(re.search(r"得獎(?:名單|公告)|中獎(?:名單|公告)|抽獎結果|贈獎公告|贈獎派發|派發公告", title))


def query_page(url: str, key: str, page: int) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query))
    query[key] = str(page)
    return urlunsplit(parts._replace(query=urlencode(query)))



def next_data(raw: str) -> dict:
    match = re.search(r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', raw, re.S)
    if not match:
        raise ValueError("Official announcement page is missing embedded data")
    value = json.loads(match[1])
    return value["props"]["pageProps"]["editorData"]


def jko_announcements(raw: str) -> list[dict]:
    data = next_data(raw)
    indexes = sorted({int(k.split("-")[1]) for k in data if re.fullmatch(r"announce-\d+-name", k)})
    records = []
    for index in indexes:
        prefix = f"announce-{index}-"
        if str(data.get(prefix + "visible", "")).upper() != "TRUE":
            continue
        title = str(data.get(prefix + "name", "")).strip()
        content = str(data.get(prefix + "content", "")).strip()
        if title and content:
            records.append({"id": str(index), "title": title, "content": content,
                            "date": str(data.get(prefix + "date", ""))})
    return records


def openwallet_rows(raw: str, url: str) -> list[dict]:
    # The official table publishes the bank's conditions and quota notice in
    # each row. Keep that context instead of fetching unrelated bank pages.
    raw = re.sub(r"<!--.*?-->", "", raw, flags=re.S)
    section = re.search(r"<h3\b[^>]*>\s*OPEN錢包\s*</h3>\s*(<table\b.*?</table>)", raw, re.S)
    if not section:
        raise ValueError("OPEN wallet payment table is missing")
    records = []
    for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", section[1], re.S):
        cells = re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.S)
        if len(cells) != 4:
            continue
        values = [parse_html(c, url).text for c in cells]
        if "OPEN錢包" not in values[0]:
            continue
        records.append({"title": values[0], "period": values[1], "content": values[2],
                        "links": parse_html(cells[3], url).links})
    return records
