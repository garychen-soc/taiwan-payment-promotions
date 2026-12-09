"""Apply human-read public-media evidence only while its official bytes match."""
from __future__ import annotations
import re
import json
import hashlib
from .adapters import Document
from .fetch import canonical_url
from .html_extract import parse_html


def matching_record(provider, key, url):
    return next((r for r in provider.get(key, []) if canonical_url(r['url']) == canonical_url(url)), None)


def public_content_hash(document):
    metadata = document.raw_json if isinstance(document.raw_json, dict) else {}
    # Deployment IDs and script bytes are not published service terms. Bind the
    # reviewed text, actions and image URLs instead, only after complete render.
    text = re.sub(r'\nv\d+\.\d+\.\d+\s*$', '', document.text)
    content = {'text': re.sub(r'\s+', ' ', text).strip(),
               'links': sorted(set(document.links)), 'assets': metadata.get('public_assets', [])}
    return hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def verified_reference(provider, url, source_hash, document=None):
    record = matching_record(provider, 'verified_references', url)
    if not record:
        return None
    if record.get('source_sha256') == source_hash:
        return record
    metadata = document.raw_json if document and isinstance(document.raw_json, dict) else {}
    if (metadata.get('public_render_complete') is True and record.get('public_content_sha256')
            and public_content_hash(document) == record['public_content_sha256']):
        return record
    return None


def media_is_linked(raw, record):
    # URL percent encoding is permitted, but no external or data URI is fetched
    # without an explicitly configured official asset URL.
    from urllib.parse import unquote, urljoin
    import html
    expected = unquote(canonical_url(record['asset_url']))
    return any(unquote(canonical_url(urljoin(record['url'], html.unescape(value)))) == expected
        for value in re.findall(r'<img\b[^>]*\bsrc=["\']([^"\']+)', raw, re.I))


def attach_evidence(document, key, value, text=''):
    data = dict(document.raw_json) if isinstance(document.raw_json, dict) else {}
    data[key] = value
    return Document(document.url, document.title, document.text + ('\n' + text if text else ''),
                    document.links, document.content_hash, data)


def parking_terms_document(result, task):
    parsed = parse_html(result.text, result.final_url)
    match = re.search(r'Q9[：:].*?(?=Q10[：:]|$)', parsed.text, re.S)
    section = match[0] if match else ''
    if not all(x in section for x in ('無紙化', '自動代扣款', '6折', '114年9月8日', '115年12月31日')):
        raise ValueError('Official AVI discount period or eligibility is missing')
    if '橘子支' not in parsed.text:
        raise ValueError('Official AVI participating payment provider is missing')
    text = '\n'.join([task.title_hint, '活動期間：2025/9/8 - 2026/12/31', section,
        '限臺中智慧停車無紙化AVI車格，完成橘子支付綁定並自動代扣成功；代扣生效日前停車費不適用。一般停車代扣8折不等同本項最高6折。'])
    return Document(result.final_url, task.title_hint, text, parsed.links, result.content_hash,
                    {'linked_terms_verified': True, 'linked_terms_excerpt': section})


def twqr_terms_document(result, task):
    parsed = parse_html(result.text, result.final_url)
    if not all(x in parsed.text for x in ('活動時間', '活動對象', '橘子支付', '10%')):
        raise ValueError('Official TWQR activity or Gama Pay eligibility is missing')
    # A deleted activity can return the website catalogue with HTTP200. A real
    # participation page must include its own activity-time/object sections.
    start = parsed.text.find("| 活動時間 |")
    body = task.title_hint + "\n" + (parsed.text[start:] if start >= 0 else parsed.text)
    if task.external_id == 'twqr-41':
        from .dates import parse_date_range
        dates = parse_date_range(body)
        base = re.search(r'優惠一[：:].*?(?=優惠二[：:]|$)', body, re.S)
        limits = re.search(r'\(一\)【優惠一】限制說明[：:].*?(?=\(二\)【優惠二】|$)', body, re.S)
        if not base or not dates.start or not dates.end:
            raise ValueError('TWQR base offer scope or period is missing')
        body = '\n'.join([task.title_hint,
            f'活動期間：{dates.start.isoformat()} - {dates.end.isoformat()}',
            '限高雄六合夜市與瑞豐夜市指定店家，使用橘子支付掃描一卡通TWQR立牌。',
            base[0], limits[0] if limits else '',
            '本付款工具僅適用優惠一10%；iPASS MONEY專屬加碼及其額滿公告不可套用至橘子支付。'])
    return Document(result.final_url, task.title_hint, body, parsed.links, result.content_hash,
                    {'linked_terms_verified': True, 'linked_terms_excerpt': body[:1200]})


def apply_twqr_component_scope(target, reference, observed_at):
    from .models import Evidence
    applicable = [c for c in reference.components if c.get('status') == 'sold_out'
        and re.search(r'優惠一|^[一1][：:、]', str(c.get('component', '')))]
    if applicable:
        target.components = [dict(c) for c in applicable]
        target.quota_status = 'partial_sold_out'
        target.quota_evidence_complete = all(c.get('period') for c in applicable)
        if not target.quota_evidence_complete:
            target.review_required = True
            target.review_reasons = ['優惠一額滿公告缺少可驗證月份；不以額滿時間推定本月或全期已滿。']
    elif reference.quota_status == 'sold_out' and not reference.components:
        target.review_required = True
        target.quota_evidence_complete = False
        target.review_reasons = ['共同活動額滿公告未區分優惠一與iPASS專屬加碼，尚不能套用至橘子支付。']
    if reference.evidence:
        latest = max(reference.evidence, key=lambda e:e.observed_at)
        target.evidence.append(Evidence(reference.url, latest.excerpt, observed_at,
            kind='official_partner_component_scope', content_hash=reference.content_hash))
