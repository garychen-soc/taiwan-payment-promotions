"""Read public HTML fragments as data; never execute embedded JavaScript."""
from __future__ import annotations
import json
import re
from .adapters import Document, parse_document
from .html_extract import parse_html


def static_shadow_document(result):
    document = parse_document(result)
    fragments = re.findall(r'\b[A-Za-z_$][\w$]*\.innerHTML\s*=\s*`((?:\\.|[^`])*)`', result.text, re.S)
    texts, links = [document.text], list(document.links)
    for fragment in fragments:
        if re.search(r'(?<!\\)\$\{', fragment):
            continue
        # These static templates contain literal HTML, not an expression to run.
        fragment = fragment.replace(r'\`', '`').replace(r'\n', '\n').replace(r'\t', '\t')
        parsed = parse_html(fragment, result.final_url)
        if parsed.text:
            texts.append(parsed.text)
            links.extend(parsed.links)
    return Document(document.url, document.title, '\n'.join(texts), list(dict.fromkeys(links)),
                    document.content_hash, {'static_shadow_fragments': len(texts) - 1})


def flight_records(raw):
    chunks = []
    for match in re.finditer(r'self\.__next_f\.push\(\[1,("(?:\\.|[^"\\])*")\]\)', raw):
        value = json.loads(match[1])
        if isinstance(value, str):
            chunks.append(value)
    stream = ''.join(chunks).encode('utf-8')
    if len(stream) > 8_000_000:
        raise ValueError('Public content stream exceeds evidence bound')
    records, refs = [], {}
    cursor = count = 0
    while cursor < len(stream):
        if stream[cursor:cursor + 1] == b'\n':
            cursor += 1
            continue
        header = re.match(rb'([0-9a-f]+):', stream[cursor:])
        if not header:
            end = stream.find(b'\n', cursor)
            cursor = len(stream) if end < 0 else end + 1
            continue
        key = header[1].decode()
        cursor += header.end()
        count += 1
        if count > 5000:
            raise ValueError('Too many public content records')
        text_header = re.match(rb'T([0-9a-f]+),', stream[cursor:])
        if text_header:
            cursor += text_header.end()
            size = int(text_header[1], 16)
            if cursor + size > len(stream):
                raise ValueError('Truncated public text record')
            refs[key] = stream[cursor:cursor + size].decode('utf-8')
            cursor += size
            continue
        end = stream.find(b'\n', cursor)
        end = len(stream) if end < 0 else end
        payload = stream[cursor:end]
        cursor = end + 1
        try:
            value = json.loads(payload)
        except (ValueError, UnicodeDecodeError):
            continue  # Import/resource records are not public copy.
        records.append(value)
        if isinstance(value, str):
            refs[key] = value
    return records, refs


def render_jko(raw, url):
    records, refs = flight_records(raw)
    frames = []
    def find(value):
        if isinstance(value, dict):
            if isinstance(value.get('schema'), list) and isinstance(value.get('values'), dict):
                frames.append(value)
            else:
                for child in value.values():
                    find(child)
        elif isinstance(value, list):
            for child in value:
                find(child)
    for value in records:
        find(value)
    if not frames:
        return None
    frame = frames[0]
    values = frame['values'].get(frame.get('locale', 'zh-TW'), {})
    if not isinstance(values, dict):
        raise ValueError('Public component values are missing')
    texts, links, unresolved, assets, cards = [], [], [], [], []
    def add(value):
        if not isinstance(value, str) or not value.strip():
            return
        if re.fullmatch(r'\$[0-9a-f]+', value):
            key = value[1:]
            if key not in refs:
                unresolved.append(key)
                return
            value = refs[key]
        parsed = parse_html(value, url)
        if parsed.text and parsed.text not in texts:
            texts.append(parsed.text)
        links.extend(parsed.links)
    def fields(value):
        if not isinstance(value, dict):
            return
        for key in ('content', 'text', 'label', 'btnLabel', 'html'):
            add(value.get(key))
        action = value.get('urlOpenType')
        if isinstance(action, dict) and isinstance(action.get('value'), str):
            target = action['value'].strip()
            if target.startswith(('https://', 'http://')):
                label = parse_html(str(value.get('content', value.get('text', ''))), url).text
                links.append((target, label))
                if label:
                    cards.append({'text': label, 'url': target})
        for key in ('src', 'backgroundImage'):
            asset = value.get(key)
            if isinstance(asset, str) and asset.startswith(('https://', 'http://')):
                assets.append(asset)
        for child in value.get('items', []):
            fields(child)
    def visit(node, ancestors=()):
        if not isinstance(node, dict):
            return
        key = node.get('id', '')
        if key in ancestors:
            return
        value = {**node, **values.get(key, {})}
        if value.get('hidden') is True or value.get('visible') is False:
            return
        fields(value)
        # The published schema determines layout. Stale designer "children"
        # copies inside values may point to removed nodes and are not rendered.
        for child in node.get('children', []):
            visit(child, ancestors + (key,))
    for node in frame['schema']:
        visit(node)
    return {'texts': texts, 'links': list(dict.fromkeys(links)), 'unresolved_refs': sorted(set(unresolved)),
            'assets': sorted(set(assets)), 'cards': cards}
