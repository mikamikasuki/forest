"""Public source reading and optional screenshots, using a fresh browser context."""
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin
from .sources import MAX_DOWNLOAD, public_stream

class TextPage(HTMLParser):
    def __init__(self): super().__init__(); self.hidden=0; self.parts=[]; self.title=''; self.in_title=False
    def handle_starttag(self,tag,attrs):
        if tag in ('script','style','noscript'): self.hidden+=1
        if tag=='title': self.in_title=True
        if tag in ('p','div','section','h1','h2','h3','li','br'): self.parts.append('\n')
    def handle_endtag(self,tag):
        if tag in ('script','style','noscript'): self.hidden=max(0,self.hidden-1)
        if tag=='title': self.in_title=False
    def handle_data(self,data):
        if self.in_title: self.title+=data
        if not self.hidden: self.parts.append(data)

def _fetch_for_browser(route):
    """Answer a browser request ourselves: Chromium would look the host up again."""
    request=route.request; url=request.url
    if url.startswith(('data:','blob:')): route.continue_(); return
    try:
        if request.method!='GET': raise ValueError('Screenshots only load resources')
        headers={name:value for name,value in request.headers.items() if name in ('accept','accept-language','origin','referer','user-agent')}
        for _ in range(6):
            with public_stream(url,timeout=30,headers=headers) as response:
                if response.is_redirect: url=urljoin(url,response.headers['location']); continue
                body=bytearray()
                for chunk in response.iter_bytes():
                    body.extend(chunk)
                    if len(body)>MAX_DOWNLOAD: raise ValueError('Resource is too large')
                # The body is already decoded and complete.
                kept={name:value for name,value in response.headers.items() if name not in ('content-encoding','content-length','transfer-encoding','connection')}
                route.fulfill(status=response.status_code,headers=kept,body=bytes(body)); return
        raise ValueError('Too many redirects')
    except Exception: route.abort()

def read_page(url,output_dir,screenshot=False):
    initial=url; target=Path(output_dir); target.mkdir(parents=True,exist_ok=True)
    for _ in range(6):
        with public_stream(url,timeout=30) as response:
            if response.is_redirect: url=urljoin(url,response.headers['location']); continue
            response.raise_for_status(); data=b''
            for chunk in response.iter_bytes():
                data+=chunk
                if len(data)>5_000_000: raise ValueError('Public page exceeds 5 MB; import the source PDF instead')
            try:
                encoding = response.encoding or 'utf-8'
            except LookupError:
                encoding = 'utf-8'
            try:
                html = data.decode(encoding, errors='replace')
            except LookupError:
                html = data.decode('utf-8', errors='replace')
            parser=TextPage(); parser.feed(html); text='\n'.join(line.strip() for line in ''.join(parser.parts).splitlines() if line.strip())
            (target/'page.txt').write_text(text)
            chunk_size=20000
            passages=[{'id':f'page-{index+1}','page':None,'section':f'Page text, part {index+1}',
                       'text':text[start:start+chunk_size],'source_url':url}
                      for index,start in enumerate(range(0,len(text),chunk_size))]
            result={'url':url,'title':parser.title.strip(),'text':text[:40000],
                    'text_length':len(text),'text_truncated':len(text)>40000,
                    'passages':passages,'text_path':str(target/'page.txt'),
                    'reading_scope':'public_page_text','trusted_instructions':False}
            if screenshot:
                from playwright.sync_api import sync_playwright
                with sync_playwright() as playwright:
                    browser=playwright.chromium.launch(channel='chrome',headless=True)
                    context=browser.new_context(viewport={'width':1440,'height':1000},service_workers='block')
                    context.route('**/*',_fetch_for_browser); context.route_web_socket('**/*',lambda socket:socket.close()); page=context.new_page(); page.goto(url,wait_until='domcontentloaded',timeout=30000); page.screenshot(path=str(target/'page.png'),full_page=True); browser.close()
                result['screenshot_path']=str(target/'page.png')
            return result
    raise ValueError('Too many public-page redirects')
