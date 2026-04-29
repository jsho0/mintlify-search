#!/usr/bin/env python3
"""
Combined static file server + log endpoint.
Serves the app on localhost:8080 and accepts log POSTs at /log (same origin,
zero CORS issues). Writes all logs to /tmp/mintlify-logs.jsonl.

Usage:
  python3 server.py

Stop the old http.server first:
  pkill -f "http.server 8080"
"""
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
import json, os
from datetime import datetime
from urllib.parse import urlparse, parse_qs
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
import re
import socket
import ssl
import html.parser
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed

LOG_FILE = '/tmp/mintlify-logs.jsonl'
FETCH_TIMEOUT = 8
MAX_BODY_BYTES = 1_500_000
MINT_SCORE_TIMEOUT = 180

class LinkParser(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.title = ''
        self.meta = {}
        self.links = []
        self.headings = []
        self.code_blocks = 0
        self.nav_links = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'meta':
            name = (attrs.get('name') or attrs.get('property') or '').lower()
            if name:
                self.meta[name] = attrs.get('content', '')
        if tag == 'link':
            self.links.append(attrs)
        if tag in ('h1', 'h2', 'h3'):
            self.headings.append(tag)
        if tag in ('code', 'pre'):
            self.code_blocks += 1
        if tag == 'a' and attrs.get('href'):
            self.nav_links += 1

    def handle_data(self, data):
        if self.lasttag == 'title':
            self.title += data

def normalize_url(raw):
    raw = (raw or '').strip()
    if not raw:
        raise ValueError('Missing URL')
    if not re.match(r'^https?://', raw, re.I):
        raw = 'https://' + raw
    parsed = urlparse(raw)
    if not parsed.netloc:
        raise ValueError('Invalid URL')
    return parsed._replace(fragment='', query='').geturl().rstrip('/')

def root_url(url):
    p = urlparse(url)
    return f'{p.scheme}://{p.netloc}'

def join_root(url, path):
    return root_url(url) + path

def docs_base_url(url):
    parsed = urlparse(url)
    path = parsed.path.rstrip('/')
    if not path:
        return root_url(url)
    return f'{parsed.scheme}://{parsed.netloc}{path}'

def join_docs_base(url, path):
    return docs_base_url(url) + path

def markdown_variant(url):
    parsed = urlparse(url)
    path = parsed.path.rstrip('/')
    if not path:
        return root_url(url) + '/index.md'
    if '.' in path.rsplit('/', 1)[-1]:
        return f'{parsed.scheme}://{parsed.netloc}{path}.md'
    return f'{parsed.scheme}://{parsed.netloc}{path}/index.md'

def fetch_url(url, method='GET', max_bytes=MAX_BODY_BYTES):
    req = Request(url, method=method, headers={
        'User-Agent': 'MintlifyOutboundEngine-AgentScore/1.0 (+https://www.mintlify.com/score)',
        'Accept': 'text/html,text/plain,application/xml,application/json,*/*'
    })
    try:
        with urlopen(req, timeout=FETCH_TIMEOUT, context=ssl.create_default_context()) as res:
            body = b'' if method == 'HEAD' else res.read(max_bytes + 1)
            truncated = len(body) > max_bytes
            if truncated:
                body = body[:max_bytes]
            content_type = res.headers.get('Content-Type', '')
            return {
                'ok': 200 <= res.status < 400,
                'status': res.status,
                'url': res.geturl(),
                'content_type': content_type,
                'headers': dict(res.headers),
                'text': body.decode('utf-8', errors='replace'),
                'bytes': len(body),
                'truncated': truncated
            }
    except HTTPError as e:
        return {'ok': False, 'status': e.code, 'url': url, 'text': '', 'content_type': e.headers.get('Content-Type', ''), 'headers': dict(e.headers), 'bytes': 0, 'truncated': False}
    except (URLError, socket.timeout, TimeoutError, ssl.SSLError) as e:
        return {'ok': False, 'status': 0, 'url': url, 'text': '', 'content_type': '', 'headers': {}, 'bytes': 0, 'truncated': False, 'error': str(e)}

def markdown_links(text):
    return re.findall(r'\[[^\]]+\]\((https?://[^)\s]+|/[^)\s]+)\)', text or '')

def absolute_link(base, href):
    if href.startswith('http'):
        return href
    return root_url(base) + href

def check_link(url):
    res = fetch_url(url, method='HEAD', max_bytes=0)
    if not res.get('ok') and res.get('status') in (403, 405, 0):
        res = fetch_url(url, method='GET', max_bytes=512)
    return res

def add_check(checks, key, label, passed, weight, evidence='', status=None):
    checks.append({
        'key': key,
        'label': label,
        'status': status or ('pass' if passed else 'fail'),
        'passed': bool(passed),
        'weight': weight,
        'evidence': evidence
    })

def grade_for(score):
    if score >= 90: return 'A'
    if score >= 80: return 'B'
    if score >= 70: return 'C'
    if score >= 60: return 'D'
    return 'F'

def extract_json_object(text):
    text = (text or '').strip()
    if not text:
        raise ValueError('Empty CLI output')
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start = min([i for i in (text.find('{'), text.find('[')) if i >= 0], default=-1)
    if start < 0:
        raise ValueError('No JSON object in CLI output')
    for end in range(len(text), start, -1):
        try:
            return json.loads(text[start:end])
        except json.JSONDecodeError:
            continue
    raise ValueError('Could not parse CLI JSON output')

def first_number(data, keys):
    if not isinstance(data, dict):
        return None
    for key in keys:
        value = data.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
        if isinstance(value, str) and re.fullmatch(r'\d+(?:\.\d+)?', value.strip()):
            return float(value)
    return None

def collect_official_checks(node):
    checks = []
    if isinstance(node, dict):
        key = node.get('key') or node.get('id') or node.get('name') or node.get('label') or node.get('title')
        status = node.get('status') or node.get('result')
        if key and status and str(status).lower() in ('pass', 'passed', 'fail', 'failed', 'warn', 'warning', 'partial', 'skip', 'skipped'):
            checks.append({
                'key': str(key),
                'label': str(node.get('label') or node.get('title') or key),
                'status': str(status).lower(),
                'passed': str(status).lower() in ('pass', 'passed'),
                'weight': node.get('weight', 0),
                'evidence': str(node.get('description') or node.get('summary') or node.get('message') or node.get('rationale') or '')
            })
        for value in node.values():
            checks.extend(collect_official_checks(value))
    elif isinstance(node, list):
        for item in node:
            checks.extend(collect_official_checks(item))
    seen = set()
    unique = []
    for check in checks:
        sig = (check['key'], check['label'], check['status'])
        if sig not in seen:
            seen.add(sig)
            unique.append(check)
    return unique

def normalize_official_score(raw_url, data):
    score = first_number(data, ('overallScore', 'overall_score', 'score', 'totalScore', 'total_score'))
    if score is None and isinstance(data, dict):
        nested = data.get('summary') or data.get('result') or data.get('score')
        if isinstance(nested, dict):
            score = first_number(nested, ('overallScore', 'overall_score', 'score', 'totalScore', 'total_score'))
    if score is None:
        raise ValueError('Mint CLI JSON did not include an overall score')
    score = round(float(score))
    checks = collect_official_checks(data)
    failed = [c for c in checks if not c.get('passed') and c.get('status') not in ('skip', 'skipped')]
    passed = [c for c in checks if c.get('passed')]
    total_checks = first_number(data, ('totalChecks', 'total_checks')) or len(checks)
    passed_checks = first_number(data, ('passedChecks', 'passed_checks')) or len(passed)
    failed_checks = first_number(data, ('failedChecks', 'failed_checks')) or len(failed)
    canonical = data.get('canonicalUrl') or data.get('canonical_url') or data.get('url') or raw_url
    grade = data.get('overallGrade') or data.get('overall_grade') or data.get('grade') or grade_for(score)
    critical = [
        c.get('label') or c.get('key')
        for c in failed
        if c.get('status') in ('fail', 'failed')
    ][:8]
    return {
        'input_url': raw_url,
        'canonical_url': canonical,
        'overall_score': score,
        'overall_grade': grade,
        'passed_checks': int(passed_checks),
        'total_checks': int(total_checks),
        'failed_checks': int(failed_checks),
        'critical_failures': critical,
        'checks': checks,
        'summary': f"Official Agent Score {score}/100 (Grade {grade}), passing {int(passed_checks)} of {int(total_checks)} checks.",
        'source': 'mint-cli',
        'official_raw': data
    }

def run_mint_score(raw_url):
    mint_path = shutil.which('mint')
    if not mint_path:
        candidate = os.path.expanduser('~/.npm-global/bin/mint')
        if os.path.exists(candidate):
            mint_path = candidate
    if not mint_path:
        raise RuntimeError('Mintlify CLI not installed. Install with `npm install -g mint` and run `mint login`.')
    url = normalize_url(raw_url)
    proc = subprocess.run(
        [mint_path, 'score', url, '--format', 'json'],
        capture_output=True,
        text=True,
        timeout=MINT_SCORE_TIMEOUT,
        cwd=os.path.dirname(os.path.abspath(__file__))
    )
    output = (proc.stdout or '').strip()
    error = (proc.stderr or '').strip()
    if proc.returncode != 0:
        detail = error or output or f'mint score exited with {proc.returncode}'
        raise RuntimeError(detail)
    data = extract_json_object(output)
    return normalize_official_score(raw_url, data)

def score_docs(raw_url):
    url = normalize_url(raw_url)
    base = root_url(url)
    docs_base = docs_base_url(url)
    checks = []
    pages = {}
    targets = {
        'home': url,
        'llms': join_docs_base(url, '/llms.txt'),
        'llms_full': join_docs_base(url, '/llms-full.txt'),
        'sitemap': join_docs_base(url, '/sitemap.xml'),
        'robots': join_root(url, '/robots.txt'),
        'skill_root': join_docs_base(url, '/skill.md'),
        'skill_well_known': join_docs_base(url, '/.well-known/skill.md'),
        'mcp': join_docs_base(url, '/mcp'),
        'markdown_page': markdown_variant(url)
    }
    with ThreadPoolExecutor(max_workers=8) as pool:
        future_map = {pool.submit(fetch_url, target): name for name, target in targets.items()}
        for fut in as_completed(future_map):
            pages[future_map[fut]] = fut.result()

    home = pages['home']
    parser = LinkParser()
    if home.get('text'):
        try:
            parser.feed(home['text'])
        except Exception:
            pass

    add_check(checks, 'docs-home-accessible', 'Docs homepage accessible', home.get('ok'), 8, f"HTTP {home.get('status')}")
    add_check(checks, 'public-access', 'Public agent access', home.get('ok') and home.get('status') not in (401, 403), 7, f"HTTP {home.get('status')}")
    add_check(checks, 'html-readable', 'Readable HTML content', bool(home.get('ok') and len(home.get('text', '')) > 1200), 5, f"{home.get('bytes', 0)} bytes")
    add_check(checks, 'content-type-readable', 'Readable content type', bool(re.search(r'(text/html|text/plain|markdown)', home.get('content_type', ''), re.I)), 2, home.get('content_type', ''))
    add_check(checks, 'cache-header', 'Cache header hygiene', bool(home.get('headers', {}).get('Cache-Control') or home.get('headers', {}).get('ETag')), 2, home.get('headers', {}).get('Cache-Control') or home.get('headers', {}).get('ETag', ''))
    add_check(checks, 'no-agent-challenge', 'No bot challenge for agent fetch', not bool(home.get('headers', {}).get('cf-mitigated') or home.get('status') in (401, 403)), 5, home.get('headers', {}).get('cf-mitigated', 'No challenge detected'))
    add_check(checks, 'title', 'Page title present', bool(parser.title.strip()), 3, parser.title.strip()[:120])
    add_check(checks, 'meta-description', 'Meta description present', bool(parser.meta.get('description')), 3, parser.meta.get('description', '')[:160])
    canonical = next((l.get('href') for l in parser.links if l.get('rel') and 'canonical' in str(l.get('rel')).lower()), '')
    add_check(checks, 'canonical', 'Canonical URL present', bool(canonical), 2, canonical)
    add_check(checks, 'headings', 'Structured headings', len(parser.headings) >= 2 and 'h1' in parser.headings, 5, f"{len(parser.headings)} headings")
    add_check(checks, 'navigation-links', 'Navigable link graph', parser.nav_links >= 8, 5, f"{parser.nav_links} links")
    add_check(checks, 'code-examples', 'Code/example blocks visible', parser.code_blocks > 0, 3, f"{parser.code_blocks} code/pre tags")

    llms = pages['llms']
    llms_text = llms.get('text', '')
    llms_links = markdown_links(llms_text)
    add_check(checks, 'llms-txt-exists', 'llms.txt exists', llms.get('ok'), 12, f"HTTP {llms.get('status')}")
    add_check(checks, 'llms-txt-valid', 'llms.txt is structured markdown', bool(llms.get('ok') and re.search(r'^#\s+\S+', llms_text, re.M) and len(llms_links) >= 2), 8, f"{len(llms_links)} markdown links")
    add_check(checks, 'llms-txt-size', 'llms.txt agent-sized', bool(llms.get('ok') and 200 <= llms.get('bytes', 0) <= 250_000), 5, f"{llms.get('bytes', 0)} bytes")
    add_check(checks, 'llms-txt-directive', 'llms.txt usage directive', bool(re.search(r'(agent|llm|use|crawl|instruction|directive)', llms_text, re.I)), 4, 'Directive language found' if llms_text else '')
    add_check(checks, 'llms-txt-markdown-links', 'llms.txt uses markdown links', bool(len(llms_links) >= 2), 4, f"{len(llms_links)} links")
    sample_links = [absolute_link(base, l) for l in llms_links[:5]]
    resolved = 0
    for link in sample_links:
        if check_link(link).get('ok'):
            resolved += 1
    add_check(checks, 'llms-txt-links-resolve', 'llms.txt links resolve', bool(sample_links and resolved == len(sample_links)), 6, f"{resolved}/{len(sample_links)} sampled links resolved")

    full = pages['llms_full']
    full_text = full.get('text', '')
    full_links = markdown_links(full_text)
    add_check(checks, 'llms-full-exists', 'llms-full.txt exists', full.get('ok'), 8, f"HTTP {full.get('status')}")
    add_check(checks, 'llms-full-valid', 'llms-full.txt readable markdown', bool(full.get('ok') and re.search(r'^#\s+\S+', full_text, re.M)), 5, f"{full.get('bytes', 0)} bytes")
    add_check(checks, 'llms-full-size', 'llms-full.txt usable size', bool(full.get('ok') and 1_000 <= full.get('bytes', 0) <= 1_200_000), 4, f"{full.get('bytes', 0)} bytes")
    add_check(checks, 'llms-full-links', 'llms-full.txt includes links/content', bool(full_links or len(full_text) > 10_000), 3, f"{len(full_links)} markdown links")

    sitemap = pages['sitemap']
    add_check(checks, 'sitemap-exists', 'Sitemap exists', sitemap.get('ok'), 6, f"HTTP {sitemap.get('status')}")
    add_check(checks, 'sitemap-has-urls', 'Sitemap lists URLs', bool(sitemap.get('ok') and '<url' in sitemap.get('text', '').lower()), 4, 'URL entries found' if sitemap.get('text') else '')
    robots = pages['robots']
    add_check(checks, 'robots-accessible', 'robots.txt accessible', robots.get('ok'), 2, f"HTTP {robots.get('status')}")
    add_check(checks, 'robots-allows-docs', 'robots does not block all agents', not re.search(r'user-agent:\s*\*\s*disallow:\s*/\s*(?:\n|$)', robots.get('text', ''), re.I), 4, 'No global Disallow: / found')

    skill = pages['skill_root'] if pages['skill_root'].get('ok') else pages['skill_well_known']
    add_check(checks, 'skill-md', 'Agent skill definition', skill.get('ok'), 5, skill.get('url', ''))
    mcp = pages['mcp']
    add_check(checks, 'mcp-discoverable', 'MCP endpoint discoverable', mcp.get('ok'), 5, f"HTTP {mcp.get('status')}")
    markdown_page = pages['markdown_page']
    add_check(checks, 'page-markdown', 'Markdown page variant', markdown_page.get('ok') and len(markdown_page.get('text', '')) > 200, 5, f"HTTP {markdown_page.get('status')}")

    total_weight = sum(c['weight'] for c in checks)
    earned = sum(c['weight'] for c in checks if c['passed'])
    score = round((earned / total_weight) * 100) if total_weight else 0
    failed = [c for c in checks if not c['passed']]
    critical = [c for c in failed if c['weight'] >= 6]
    return {
        'input_url': raw_url,
        'canonical_url': home.get('url') or url,
        'root_url': base,
        'docs_base_url': docs_base,
        'overall_score': score,
        'overall_grade': grade_for(score),
        'passed_checks': len([c for c in checks if c['passed']]),
        'total_checks': len(checks),
        'failed_checks': len(failed),
        'critical_failures': [c['label'] for c in critical[:6]],
        'checks': checks,
        'summary': f"Agent Score {score}/100 (Grade {grade_for(score)}), passing {len(checks) - len(failed)} of {len(checks)} local AFDocs-style checks.",
        'source': 'local-agent-score'
    }

class Handler(SimpleHTTPRequestHandler):
    def do_POST(self):
        if self.path == '/log':
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length).decode('utf-8')
            try:
                entry = json.loads(body)
            except Exception:
                entry = {'raw': body}
            self._write(entry)
            self.send_response(200)
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()

    def do_GET(self):
        if self.path == '/health':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(json.dumps({'ok': True}).encode('utf-8'))
        elif self.path == '/config':
            key = os.environ.get('OPENROUTER_API_KEY') or os.environ.get('PPLX_API_KEY') or ''
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(json.dumps({'openrouter_api_key': key}).encode('utf-8'))
        elif self.path.startswith('/agent-score'):
            qs = parse_qs(urlparse(self.path).query)
            raw_url = qs.get('url', [''])[0]
            mode = qs.get('mode', ['official'])[0]
            try:
                if mode == 'local':
                    result = score_docs(raw_url)
                else:
                    try:
                        result = run_mint_score(raw_url)
                    except Exception as official_error:
                        result = score_docs(raw_url)
                        result['fallback_reason'] = str(official_error)
                status = 200
            except Exception as e:
                result = {'error': str(e), 'source': 'agent-score'}
                status = 400
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(json.dumps(result).encode('utf-8'))
        elif self.path.startswith('/log'):
            qs = parse_qs(urlparse(self.path).query)
            raw = qs.get('d', ['{}'])[0]
            try:
                entry = json.loads(raw)
            except Exception:
                entry = {'raw': raw}
            self._write(entry)
            self.send_response(200)
            self.send_header('Content-Type', 'image/gif')
            self.end_headers()
            self.wfile.write(b'GIF89a\x01\x00\x01\x00\x00\xff\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x00;')
        else:
            super().do_GET()

    def _write(self, entry):
        label = entry.get('label', '')
        data  = entry.get('data', '')
        ts    = entry.get('ts', datetime.utcnow().isoformat())
        data_str = json.dumps(data, indent=2) if isinstance(data, (dict, list)) else (str(data) if data else '')
        line = f"[{ts}] {label}"
        if data_str:
            line += f"\n{data_str}"
        print(line, flush=True)
        with open(LOG_FILE, 'a') as f:
            f.write(json.dumps({'ts': ts, 'label': label, 'data': data}) + '\n')

    def log_message(self, fmt, *args):
        # only print non-asset requests so the log stays readable
        if not any(self.path.endswith(ext) for ext in ('.css', '.js', '.ico', '.png', '.gif', '.woff2')):
            super().log_message(fmt, *args)

if __name__ == '__main__':
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    print(f'Serving on http://localhost:8080')
    print(f'Logs → {LOG_FILE}')
    ThreadingHTTPServer(('localhost', 8080), Handler).serve_forever()
