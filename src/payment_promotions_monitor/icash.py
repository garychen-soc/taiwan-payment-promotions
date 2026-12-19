"""Read the redesigned public icash catalogues without guessing legacy IDs."""
from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlsplit

from .fetch import canonical_url
from .html_extract import parse_html
from .offer_scopes import blocks


def title_key(title):
    title = re.sub(r'\s*-\s*icash愛金卡$', '', title, flags=re.I)
    return re.sub(r'[^0-9a-z\u4e00-\u9fff]', '', title.lower())


def catalogue_page(result):
    """Account for visible cards and only follow pagination of this filter."""
    base = urlsplit(result.final_url)
    if base.path.lower() not in {'/activity', '/news'}:
        raise ValueError('Unexpected icash catalogue route')
    activity = base.path.lower() == '/activity'
    css = 'newsCard__item' if activity else 'messageCard__item'
    cards = blocks(result.text, css)
    if not cards:
        raise ValueError('icash catalogue has no visible cards')
    rows = []
    for card in cards:
        parsed = parse_html(card, result.final_url)
        if len(parsed.links) != 1:
            raise ValueError('Unaccounted icash catalogue card')
        url, text = parsed.links[0]
        heading = re.search(r'<p\b[^>]*class=["\']infoBox__name["\'][^>]*>(.*?)</p>', card, re.S | re.I)
        title = parse_html(heading[1], result.final_url).text if heading else text
        if not title:
            raise ValueError('icash catalogue card title is missing')
        path = urlsplit(url).path
        detail = bool(re.fullmatch(r'/Activity/Detail/\d+' if activity else r'/News/Detail/\d+', path, re.I))
        rows.append({'url': canonical_url(url), 'title': title, 'detail': detail})
    filters = sorted((k, v) for k, v in parse_qsl(base.query) if k != 'page')
    pages = {1}
    for url, _ in parse_html(result.text, result.final_url).links:
        target = urlsplit(url)
        query = parse_qsl(target.query)
        if (target.netloc != base.netloc or target.path.lower() != base.path.lower()
                or sorted((k, v) for k, v in query if k != 'page') != filters):
            continue
        values = [v for k, v in query if k == 'page']
        if values:
            if len(values) != 1 or not values[0].isdigit() or not 1 <= int(values[0]) <= 40:
                raise ValueError('Invalid icash catalogue pagination')
            pages.add(int(values[0]))
    return rows, pages
