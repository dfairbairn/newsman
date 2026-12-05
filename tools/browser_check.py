"""Headless-browser checks of the web UI (dev only; needs `pip install playwright` in a
separate venv). Start tools/ui_stub_server.py on DB copies first, then:
    python tools/browser_check.py SCREENSHOT_DIR
"""
import re, sys, time
from urllib.parse import urlparse, parse_qs
from playwright.sync_api import sync_playwright, expect

OUT = sys.argv[1]
BASE, OFF = 'http://127.0.0.1:5091', 'http://127.0.0.1:5092'
results, errors = [], []


def check(name, cond, detail=''):
    results.append((name, bool(cond), detail))
    print(('PASS ' if cond else 'FAIL ') + name + (f'  [{detail}]' if detail and not cond else ''))


def qs(page):
    return {k: v[0] for k, v in parse_qs(urlparse(page.url).query).items()}


with sync_playwright() as p:
    browser = p.chromium.launch()
    ctx = browser.new_context(http_credentials={'username': 'guest', 'password': 'mellon'},
                              viewport={'width': 1280, 'height': 900})
    page = ctx.new_page()
    page.on('console', lambda m: m.type == 'error' and errors.append(f'{page.url}: {m.text}'))
    page.on('pageerror', lambda e: errors.append(f'{page.url}: PAGEERROR {e}'))
    page.on('dialog', lambda d: (errors.append(f'DIALOG {d.message}'), d.dismiss()))

    # --- auth: no credentials -> 401
    anon = browser.new_context()
    r = anon.new_page().goto(BASE + '/')
    check('no credentials -> 401', r.status == 401)
    anon.close()

    # --- home
    page.goto(BASE + '/')
    expect(page.locator('#latest article.card').first).to_be_visible(timeout=10000)
    check('home: hero', 'Your newsletters, distilled.' in page.inner_text('h1'))
    check('home: statline filled', 'stories from' in page.inner_text('#statline'), page.inner_text('#statline'))
    n_topics, n_regions = page.locator('#topics .pill').count(), page.locator('#regions .pill').count()
    check('home: topic pills', n_topics >= 5, n_topics)
    check('home: region pills', n_regions >= 5, n_regions)
    check('home: 6 latest cards', page.locator('#latest article.card').count() == 6)
    check('home: newsletter tiles', page.locator('#newsletters .tile').count() >= 10)
    check('home: nav Home active', page.locator('.nav a.active').inner_text() == 'Home')
    page.screenshot(path=f'{OUT}/01_home.png', full_page=True)

    # --- topic pill -> browse with filter
    first_topic = page.locator('#topics .pill').first
    topic = parse_qs(urlparse(first_topic.get_attribute('href')).query)['topic'][0]
    first_topic.click()
    page.wait_for_url(re.compile(r'/browse\?topic='))
    expect(page.locator('#stories article.card').first).to_be_visible(timeout=10000)
    check('topic pill -> /browse?topic', qs(page).get('topic') == topic)
    check('active filter chip shown', f'topic: {topic}' in page.inner_text('#s-active'))
    check('topic select reflects URL', page.input_value('#s-form [name=topic]') == topic)
    cards = page.locator('#stories article.card')
    every = all(topic.lower() in cards.nth(i).locator('.meta').inner_text().lower() for i in range(min(cards.count(), 10)))
    check('every card carries that topic', every)
    check('count line', re.search(r'\d[\d,]* stor', page.inner_text('#stories-count')) is not None, page.inner_text('#stories-count'))

    # --- source panel
    page.evaluate('window.__marker = 42')            # survives in-page navigation, not reloads
    card = cards.first
    card.locator('details.source summary').click()
    expect(card.locator('.passage').first).to_be_visible(timeout=10000)
    ptxt = card.locator('.passage').first.inner_text()
    check('source passage loads', len(ptxt) > 40, ptxt[:80])
    page.screenshot(path=f'{OUT}/02_browse_source.png', full_page=False)
    before = len(card.locator('.src-body').inner_text())
    btn = card.locator('button', has_text='Show the whole email')
    if btn.count():
        btn.click()
        page.wait_for_timeout(800)
        check('whole email expands', len(card.locator('.src-body').inner_text()) >= before)
    else:
        check('whole email button present', False)

    # --- tag link: in-page navigation, then back button
    url_before = page.url
    tag = card.locator('.tags a').first
    tag_text = tag.inner_text().lstrip('#')
    tag.click()
    page.wait_for_url(re.compile(r'keyword='))
    expect(page.locator('#stories article.card').first).to_be_visible(timeout=10000)
    check('tag link -> keyword filter', qs(page).get('keyword') == tag_text, f'{qs(page)} vs {tag_text}')
    check('tag navigation is in-page (no reload)', page.evaluate('window.__marker') == 42)
    page.go_back()
    page.wait_for_url(url_before)
    page.wait_for_timeout(600)
    check('back button restores topic view', qs(page).get('topic') == topic and page.input_value('#s-form [name=topic]') == topic)

    # --- region dropdown
    page.select_option('#s-form [name=region]', 'asia')
    page.wait_for_url(re.compile(r'region=asia'))
    expect(page.locator('#stories article.card').first).to_be_visible(timeout=10000)
    check('region select -> URL', qs(page).get('region') == 'asia')
    check('region cards show Asia', 'Asia' in page.locator('#stories article.card').first.inner_text())

    # --- full text search from top bar (full page load)
    page.fill('.topbar input[name=text]', 'ransomware')
    page.press('.topbar input[name=text]', 'Enter')
    page.wait_for_url(re.compile(r'text=ransomware'))
    expect(page.locator('#stories article.card').first).to_be_visible(timeout=10000)
    check('top-bar search works', page.locator('#stories article.card').count() > 0)
    more = page.locator('#s-more a')
    if more.count():
        n0 = page.locator('#stories article.card').count()
        more.click()
        page.wait_for_timeout(1200)
        check('show more loads more', page.locator('#stories article.card').count() > n0)

    # --- emails tab
    page.click('.tabs a[data-tab=emails]')
    page.wait_for_url(re.compile(r'tab=emails'))
    page.fill('#e-form [name=text]', 'Taiwan')
    page.press('#e-form [name=text]', 'Enter')
    page.wait_for_url(re.compile(r'text=Taiwan'))
    expect(page.locator('#emails tr.click').first).to_be_visible(timeout=10000)
    check('emails search rows', page.locator('#emails tr.click').count() > 0)
    page.locator('#emails tr.click').first.click()
    expect(page.locator('#emailBody')).to_be_visible(timeout=5000)
    check('email body opens', len(page.inner_text('#emailBody')) > 100)

    # --- newsletters tab
    page.click('.tabs a[data-tab=overview]')
    page.wait_for_url(re.compile(r'tab=overview'))
    expect(page.locator('#ov-table tbody tr').first).to_be_visible(timeout=5000)
    check('newsletters table', page.locator('#ov-table tbody tr').count() >= 10)
    page.screenshot(path=f'{OUT}/03_newsletters.png', full_page=True)

    # --- XSS probe story
    page.goto(BASE + '/browse?label=Zz-Test')
    expect(page.locator('#stories article.card').first).to_be_visible(timeout=10000)
    page.wait_for_timeout(300)
    xcard = page.locator('#stories article.card').first
    check('xss: title rendered as text', '<img src=x' in xcard.locator('h3').inner_text())
    check('xss: no script ran', page.evaluate('window.__xss') is None, page.evaluate('window.__xss'))
    hrefs = [xcard.locator('.links a').nth(i).get_attribute('href') for i in range(xcard.locator('.links a').count())]
    check('xss: javascript: url dropped', all(not h.lower().startswith('javascript') for h in hrefs) and 'https://example.com/ok' in hrefs, hrefs)
    xcard.locator('.tags a', has_text="o'neil").click()
    page.wait_for_url(re.compile(r'keyword=o'))
    check("quote in tag survives URL round-trip", qs(page).get('keyword') == "o'neil", qs(page))

    # --- ask page
    page.goto(BASE + '/ask')
    check('ask: nav active', page.locator('.nav a.active').inner_text() == 'Ask the AI')
    check('ask: not disabled', page.locator('#ask-btn').is_enabled())
    page.locator('.examples a').first.click()
    check('ask: example fills box + URL', page.input_value('#q') != '' and 'q' in qs(page))
    page.fill('#q', 'Which ransomware incidents mattered most?')
    page.click('#ask-btn')
    expect(page.locator('#answer a').first).to_be_visible(timeout=10000)
    ans = page.locator('#answer')
    check('ask: URL holds question', qs(page).get('q') == 'Which ransomware incidents mattered most?')
    check('ask: markdown heading/list/bold', ans.locator('h3').count() == 1 and ans.locator('ul li').count() == 2 and ans.locator('b').count() >= 1)
    links = [ans.locator('a').nth(i).get_attribute('href') for i in range(ans.locator('a').count())]
    check('ask: links clickable', 'https://example.com/report' in links and any(h.startswith('https://mail.google.com') for h in links), links)
    check('ask: no javascript: link', not any(h.lower().startswith('javascript') for h in links), links)
    check('ask: script text not executed', page.evaluate('window.__xss') is None and '<script>' in ans.inner_text())
    check('ask: history entry', page.locator('#history a').count() >= 1)
    page.screenshot(path=f'{OUT}/04_ask.png', full_page=True)
    page.goto(BASE + '/')
    page.go_back()
    page.wait_for_url(re.compile(r'/ask\?q='))
    expect(page.locator('#answer')).to_be_visible(timeout=5000)
    check('ask: back shows saved answer (no re-run)', 'Saved answer' in page.inner_text('#answer'))
    page.locator('#history a').first.click()
    check('ask: history link shows saved answer', 'Saved answer' in page.inner_text('#answer'))

    # --- ask disabled server
    page.goto(OFF + '/ask')
    check('ask off: banner', 'switched off' in page.inner_text('.disabled'))
    check('ask off: button disabled', page.locator('#ask-btn').is_disabled())

    # --- mobile + dark mode screenshots
    m = browser.new_context(http_credentials={'username': 'guest', 'password': 'mellon'},
                            viewport={'width': 390, 'height': 844}, color_scheme='dark')
    mp = m.new_page()
    mp.on('pageerror', lambda e: errors.append(f'mobile: {e}'))
    mp.goto(BASE + '/')
    expect(mp.locator('#latest article.card').first).to_be_visible(timeout=10000)
    sw = mp.evaluate('document.documentElement.scrollWidth')
    check('mobile: no horizontal overflow', sw <= 392, sw)
    mp.screenshot(path=f'{OUT}/05_home_mobile_dark.png', full_page=False)
    m.close()

    check('no console/page errors', not errors, errors[:5])
    browser.close()

failed = [r for r in results if not r[1]]
print(f'\n{len(results) - len(failed)}/{len(results)} checks passed')
sys.exit(1 if failed else 0)
