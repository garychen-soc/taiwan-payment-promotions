"""Public offer cards and modal terms, read as data without running scripts."""
from __future__ import annotations

import hashlib
import json
import re
from html.parser import HTMLParser
from urllib.parse import urljoin

from .adapters import Document
from .dates import parse_date_range
from .html_extract import parse_html


class CardBlocks(HTMLParser):
    def __init__(self, class_name):
        super().__init__(convert_charrefs=True)
        self.class_name = class_name
        self.stack = []
        self.parts = None
        self.depth = 0
        self.blocks = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if self.parts is None and self.class_name in attributes.get('class', '').split():
            self.parts = []
            self.depth = len(self.stack)
        if self.parts is not None:
            self.parts.append(self.get_starttag_text())
        if tag not in {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        if self.parts is not None:
            self.parts.append(self.get_starttag_text())

    def handle_endtag(self, tag):
        if tag not in self.stack:
            return
        while self.stack:
            if self.stack.pop() == tag:
                break
        if self.parts is not None:
            self.parts.append(f'</{tag}>')
            if len(self.stack) == self.depth:
                self.blocks.append(''.join(self.parts))
                self.parts = None

    def handle_data(self, data):
        if self.parts is not None:
            # Escaped data remains text when the captured block is parsed again.
            import html
            self.parts.append(html.escape(data))


def blocks(raw, class_name):
    parser = CardBlocks(class_name)
    parser.feed(raw)
    if parser.parts is not None:
        raise ValueError('Unclosed official offer card')
    return parser.blocks


def scope(text, title, url, terms_url='', *, trusted_period=False):
    dates = parse_date_range(text)
    return {'title': title, 'source_url': url, 'terms_url': terms_url,
            'start_date': dates.start.isoformat() if dates.start else None,
            'end_date': dates.end.isoformat() if dates.end else None,
            'conditions': text, 'verification': 'official_card_terms_pending',
            'period_verified': trusted_period and dates.confidence == 'high'}


def directory_scopes(raw, document, provider):
    """Keep each advertised period and linked terms apart on directory pages."""
    url = document.url
    scopes = []
    clean = re.sub(r'<!--.*?-->', '', raw, flags=re.S)
    if provider == 'icashpay' and ('/id/2481' in url or document.title == 'icash Pay 最新優惠'):
        for block in blocks(clean, 'icash-offer-card'):
            parsed = parse_html(block, url)
            heading = re.search(r'<h3\b[^>]*>(.*?)</h3>', block, re.S | re.I)
            title = parse_html(heading[1], url).text if heading else ''
            targets = [u for u, t in parsed.links if '活動詳情' in t]
            scopes.append(scope(parsed.text, title, url, targets[0] if targets else '', trusted_period=True))
    elif provider == 'ipassmoney' and any(key in url for key in ('GMYTGNAYHGIFI64RxCIu', 'GI2TSNQHW7ZKA64RZbVj')):
        # Each visible H3 introduces one bank; empty layout headings are ignored.
        headings = list(re.finditer(r'<h3\b[^>]*>(.*?)</h3>', clean, re.S | re.I))
        for i, heading in enumerate(headings):
            title = parse_html(heading[1], url).text
            if not title:
                continue
            end = headings[i + 1].start() if i + 1 < len(headings) else clean.find('回到一覽表', heading.end())
            fragment = clean[heading.start():end if end >= 0 else heading.end()]
            parsed = parse_html(fragment, url)
            targets = [u for u, t in parsed.links if '優惠活動詳情' in t]
            scopes.append(scope(parsed.text, title, url, targets[0] if targets else '', trusted_period=True))
    elif provider == 'jkopay' and url.rstrip('/').endswith('/finance'):
        for card in (document.raw_json or {}).get('public_cards', []):
            dates = parse_date_range(card['text'])
            if dates.start and dates.end:
                lines = card['text'].splitlines()
                scopes.append(scope(card['text'], lines[1] if len(lines) > 1 else lines[0], url, card['url'], trusted_period=True))
    if scopes:
        data = dict(document.raw_json or {})
        data['offer_scopes'] = scopes
        return Document(url, document.title, document.text, document.links, document.content_hash, data)
    return document


def member_terms_url(raw, url):
    matches = re.findall(r'\bfetch\s*\(\s*["\'](\./memberbenefits-data\.json(?:\?[^"\']*)?)["\']\s*\)', raw)
    if len(set(matches)) != 1:
        raise ValueError('Official member modal data link is missing')
    # fetch() in an external classic script resolves against the HTML document.
    return urljoin(url, matches[0])


def member_script_url(raw, url):
    class Scripts(HTMLParser):
        def __init__(self):
            super().__init__()
            self.urls = []

        def handle_starttag(self, tag, attrs):
            source = dict(attrs).get('src', '')
            if tag == 'script' and re.fullmatch(r'(?:\./)?js/memberbenefits-modal\.js(?:\?[^#]*)?', source):
                self.urls.append(urljoin(url, source))

    parser = Scripts()
    parser.feed(raw)
    if len(set(parser.urls)) != 1:
        raise ValueError('Official member modal script link is missing or ambiguous')
    return parser.urls[0]


def member_document(page, terms):
    data = json.loads(terms.text)
    if not isinstance(data, list):
        raise ValueError('Official member modal data is not a list')
    by_id = {}
    for entry in data:
        if not isinstance(entry, dict) or not entry.get('id') or entry['id'] in by_id:
            raise ValueError('Invalid or duplicate member modal ID')
        by_id[entry['id']] = entry
    page_doc = parse_html(page.text, page.final_url)
    period = parse_date_range('活動期間：' + page_doc.text)
    if not period.start or not period.end:
        raise ValueError('Member campaign public period is missing')
    scopes = []
    seen = set()
    for block in blocks(page.text, 'card'):
        match = re.search(r'data-id=["\']([^"\']+)', block)
        if not match or match[1] in seen or match[1] not in by_id:
            raise ValueError('Unaccounted visible member card')
        seen.add(match[1])
        entry = by_id[match[1]]
        content = []
        for item in entry.get('content', []):
            if item.get('type') in {'text', 'heading'}:
                content.append(item.get('value', ''))
            elif item.get('type') == 'list':
                content.extend(item.get('items', []))
            elif item.get('type') not in {'image', 'link'}:
                raise ValueError('Unknown member modal content type')
        if not content or '取消' in entry['title']:
            raise ValueError('Visible member offer is cancelled or lacks text terms')
        parsed = parse_html(block, page.final_url)
        text = parsed.text + '\n' + '\n'.join(content)
        child_dates = parse_date_range('\n'.join(content))
        if child_dates.end and child_dates.end < period.start:
            raise ValueError('Visible member card conflicts with current modal period')
        row = scope('活動期間：' + period.start.isoformat() + ' - ' + period.end.isoformat() + '\n' + text,
                    entry['title'], page.final_url, terms.final_url, trusted_period=True)
        row.update(id=entry['id'], verification='official_public_terms_verified',
                   quota_status='unknown_app_only' if any(w in text for w in ('票夾', '優惠碼', '本券', '限量')) else 'not_marked_full')
        scopes.append(row)
    if not scopes:
        raise ValueError('Official member catalogue has no visible cards')
    digest = hashlib.sha256((page.content_hash + terms.content_hash).encode()).hexdigest()
    metadata = {'offer_scopes': scopes, 'member_terms_complete': True,
                'official_period': [period.start.isoformat(), period.end.isoformat()],
                'member_terms_source': terms.final_url, 'member_terms_sha256': terms.content_hash,
                'visible_count': len(scopes), 'unused_modal_ids': sorted(set(by_id) - seen)}
    return Document(page.final_url, 'icash Pay會員優惠（依通路分列）',
                    '\n\n'.join(x['conditions'] for x in scopes), [], digest, metadata)


def paypay_document(page, script):
    """Only named public Vue data literals; never evaluate the script."""
    parsed = parse_html(page.text, page.final_url)
    scopes = []
    for name in ('promoList', 'newCustomer'):
        array = re.search(r'const\s+' + name + r'\s*=\s*ref\(\[(.*?)\]\)', script.text, re.S)
        if not array:
            raise ValueError('Missing official PayPay public benefit data')
        pattern = r"title:\s*\{\s*prefix:\s*'([^']*)',\s*highlight:\s*(?:'([^']*)'|null),\s*suffix:\s*(?:'([^']*)'|null),?\s*\},\s*desc:\s*'([^']*)'"
        found = list(re.finditer(pattern, array[1], re.S))
        if not found or len(found) != len(re.findall(r'\bdesc\s*:', array[1])):
            raise ValueError('Unaccounted official PayPay benefit expression')
        for m in found:
            title = ''.join(x or '' for x in m.groups()[:3])
            row = scope(m[4], title, page.final_url, page.final_url)
            row['verification'] = 'official_script_summary_terms_pending'
            scopes.append(row)
    data = {'offer_scopes': scopes, 'public_script_sha256': script.content_hash, 'public_script_source': script.final_url,
            'monitor_review_reason': f'已讀取官方公開資料中的{len(scopes)}項回饋摘要與個人／總預算限制；銀行追加、店家券及各子活動完整期間另有辦法，尚未全部核對，不把頁首最高回饋當作人人可得。'}
    return Document(page.final_url, parsed.heading or parsed.title, parsed.text + '\n' + '\n'.join(x['title'] + '\n' + x['conditions'] for x in scopes),
                    parsed.links, hashlib.sha256((page.content_hash + script.content_hash).encode()).hexdigest(), data)
