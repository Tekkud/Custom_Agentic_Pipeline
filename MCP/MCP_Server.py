# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "mcp",
#     "fastmcp",
#     "ddgs",
#     "trafilatura",
#     "requests",
# ]
# ///

"""Fast MCP web search server.

Same public surface as the original (web_search, can_fetch, main), but:
  - all page fetches run concurrently instead of one at a time
  - one pooled requests.Session (DNS + TLS handshake reused, gzip enabled)
  - browser User-Agent so bot-tarpitting sites don't stall for 10s
  - robots.txt cached per-domain with its own short timeout
  - hard timeouts + a response size cap so one dead host can't eat the budget
  - a single trafilatura parse instead of extract() + extract_metadata()
"""

import functools
import json
from concurrent.futures import ThreadPoolExecutor

import requests
import trafilatura
from urllib.robotparser import RobotFileParser
from urllib.parse import urlparse

# MCP Import
from fastmcp import FastMCP
# Web Search Import
from ddgs import DDGS

mcp = FastMCP(name="Server")

# --- tuning knobs -----------------------------------------------------------
CONNECT_TIMEOUT = 3.0      # seconds to establish the connection
READ_TIMEOUT = 7.0         # seconds to receive the body
ROBOTS_TIMEOUT = 3.0       # robots.txt gets its own, tighter budget
MAX_WORKERS = 10           # concurrent page fetches
MAX_BYTES = 2_000_000      # skip anything bigger; huge pages are slow to parse
MAX_TEXT_CHARS = 8_000     # don't carry around megabytes of article text
SNIPPET_CHARS = 1_000      # how much of each page goes into the reply

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

_session = requests.Session()
_session.headers.update({
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Encoding": "gzip, deflate",
    "Accept-Language": "en-US,en;q=0.9",
})
_adapter = requests.adapters.HTTPAdapter(
    pool_connections=MAX_WORKERS,
    pool_maxsize=MAX_WORKERS,
    max_retries=0,          # retries are the single biggest hidden latency cost
)
_session.mount("http://", _adapter)
_session.mount("https://", _adapter)


# --- robots.txt -------------------------------------------------------------
@functools.lru_cache(maxsize=512)
def _robots_for(scheme, netloc):
    """Fetch + parse robots.txt once per domain. None means 'unknown, allow'."""
    try:
        resp = _session.get(
            f"{scheme}://{netloc}/robots.txt",
            timeout=(CONNECT_TIMEOUT, ROBOTS_TIMEOUT),
            allow_redirects=True,
        )
        if resp.status_code != 200:
            return None
        rp = RobotFileParser()
        rp.parse(resp.text.splitlines())
        return rp
    except Exception:
        return None


def can_fetch(url, user_agent='*'):
    """Check robots.txt"""
    try:
        parsed = urlparse(url)
        rp = _robots_for(parsed.scheme, parsed.netloc)
        if rp is None:
            return True
        return rp.can_fetch(user_agent, url)
    except Exception:
        return True


# --- page fetching ----------------------------------------------------------
def _download(url):
    """GET a page, bailing out early on non-HTML or oversized responses."""
    try:
        resp = _session.get(
            url,
            timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
            allow_redirects=True,
            stream=True,
        )
        if resp.status_code != 200:
            return None
        ctype = resp.headers.get("Content-Type", "")
        if ctype and "html" not in ctype.lower() and "xml" not in ctype.lower():
            return None
        length = resp.headers.get("Content-Length")
        if length and int(length) > MAX_BYTES:
            return None

        chunks, total = [], 0
        for chunk in resp.iter_content(65_536):
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_BYTES:
                return None
        raw = b"".join(chunks)
        encoding = resp.encoding or resp.apparent_encoding or "utf-8"
        return raw.decode(encoding, errors="replace")
    except Exception:
        return None
    finally:
        try:
            resp.close()
        except Exception:
            pass


def _parse(html):
    """One trafilatura pass that yields text and metadata together."""
    try:
        payload = trafilatura.extract(
            html,
            output_format="json",
            with_metadata=True,
            include_comments=False,
            include_tables=True,
            include_links=False,
        )
        if payload:
            data = json.loads(payload)
            text = data.get("text") or data.get("raw_text")
            if text:
                return text, data.get("author"), data.get("date")
    except Exception:
        pass

    # Fallback for trafilatura versions that don't like the json path.
    try:
        text = trafilatura.extract(
            html,
            include_comments=False,
            include_tables=True,
            include_links=False,
        )
        if text:
            return text, None, None
    except Exception:
        pass
    return None, None, None


def _process(result, respect_robots):
    url = result.get("href")
    if not url:
        return None
    if respect_robots and not can_fetch(url):
        return None

    html = _download(url)
    if not html:
        return None

    text, author, date = _parse(html)
    if not text:
        return None

    return {
        "title": result.get("title"),
        "url": url,
        "snippet": result.get("body"),
        "full_text": text[:MAX_TEXT_CHARS],
        "word_count": len(text.split()),
        "author": author,
        "date": date,
        "bot_friendly": True,
    }


# --- tool -------------------------------------------------------------------
@mcp.tool()
def web_search(query, max_results, respect_robots=True):
    """Search and extract with robots.txt checking"""
    max_results = max(1, int(max_results))

    try:
        with DDGS() as ddgs:
            candidates = list(ddgs.text(query, max_results=max_results * 2))
    except Exception:
        return "Search Results:\nEnd of results."

    results = []
    if candidates:
        workers = min(MAX_WORKERS, len(candidates))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            # Everything is in flight at once; ordering of the search results
            # is preserved because map() yields in submission order.
            for item in pool.map(lambda r: _process(r, respect_robots), candidates):
                if item:
                    results.append(item)
                    if len(results) >= max_results:
                        break

    parts = ["Search Results:"]
    for result in results:
        parts.append(
            f"TITLE:{result['title']}\n"
            f"CONTEXT:{result['full_text'][:SNIPPET_CHARS]}"
        )
    parts.append("End of results.")
    return "\n".join(parts)


def main():
    # Initialize and run the server
    mcp.run(transport="stdio", show_banner=False, log_level="error")


if __name__ == "__main__":
    main()
    
    '''
    ORIGINAL:
    #MCP Import
from fastmcp import FastMCP
#Web Search Import
from ddgs import DDGS
import trafilatura
from urllib.robotparser import RobotFileParser
from urllib.parse import urlparse
mcp = FastMCP(name = "Server")
@mcp.tool()
def web_search(query, max_results, respect_robots=True):
    """Search and extract with robots.txt checking"""
    results = []
    
    with DDGS() as ddgs:
        search_results = ddgs.text(query, max_results=max_results * 2)  # Get extra in case some are filtered
        
        for result in search_results:
            if len(results) >= max_results:
                break
                
            url = result['href']
            
            # Check robots.txt if requested
            if respect_robots and not can_fetch(url):
                # print(f"Skipping {url} - disallowed by robots.txt")
                continue
            
            # Download and extract
            downloaded = trafilatura.fetch_url(url)
            
            if downloaded:
                # Extract with metadata
                text = trafilatura.extract(
                    downloaded,
                    include_comments=False,
                    include_tables=True,
                    include_links=False
                )
                
                # Get metadata
                metadata = trafilatura.extract_metadata(downloaded)
                
                if text:
                    results.append({
                        'title': result['title'],
                        'url': url,
                        'snippet': result['body'],
                        'full_text': text,
                        'word_count': len(text.split()),
                        'author': metadata.author if metadata else None,
                        'date': metadata.date if metadata else None,
                        'bot_friendly': True
                    })
    results_str = "Search Results:"
    for result in results:    
        results_str += f"TITLE:{result['title']}\nCONTEXT:{result['full_text'][:1000]}"
    results_str += "End of results."
    return results_str
def can_fetch(url, user_agent='*'):
    """Check robots.txt"""
    try:
        parsed = urlparse(url)
        robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
        
        rp = RobotFileParser()
        rp.set_url(robots_url)
        rp.read()
        return rp.can_fetch(user_agent, url)
    except:
        return True
def main():
    # Initialize and run the server
    mcp.run(transport="stdio", show_banner = False, log_level = "error")
if __name__ == "__main__":
    main()

    '''
