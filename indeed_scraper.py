#!/usr/bin/env python3
"""
Production-Grade Indeed UK Job Scraper
Bypasses Cloudflare Bot Manager, Akamai, and Indeed rate limits
Uses TLS fingerprinting and proxy rotation - NO browser automation
"""

import random
import re
import sys
import time
from datetime import datetime
from typing import List, Dict, Optional, Set
from urllib.parse import urlencode, quote_plus
from pathlib import Path

import orjson
from selectolax.parser import HTMLParser
from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception_type
)

try:
    import tls_client
except ImportError:
    print("ERROR: tls-client not installed. Install with: pip install tls-client")
    sys.exit(1)


# ==================== CONFIGURATION ====================
MAX_CONCURRENT_REQUESTS = 12  # Optimal for anti-detection
PROXY_ROTATION_INTERVAL = 7  # Rotate proxy every 7 requests
JITTER_MIN = 0.7  # Minimum delay in seconds
JITTER_MAX = 3.0  # Maximum delay in seconds
REQUEST_TIMEOUT = 30  # Request timeout in seconds
JOBS_PER_PAGE = 15  # Indeed shows 15 jobs per page
# =======================================================


class ProxyManager:
    """Manages proxy rotation and loading"""
    
    def __init__(self, proxy_file: str = "proxies.txt"):
        self.proxy_file = proxy_file
        self.proxies: List[str] = []
        self.current_proxy_index = 0
        self.request_count = 0
        self.load_proxies()
    
    def load_proxies(self):
        """Load proxies from file"""
        proxy_path = Path(self.proxy_file)
        if proxy_path.exists():
            with open(proxy_path, 'r') as f:
                self.proxies = [line.strip() for line in f if line.strip() and not line.startswith('#')]
            print(f"✅ Loaded {len(self.proxies)} proxies from {self.proxy_file}")
        else:
            print(f"⚠️  No proxy file found at {self.proxy_file}, running without proxies")
            self.proxies = []
    
    def get_proxy(self) -> Optional[str]:
        """Get next proxy with rotation"""
        if not self.proxies:
            return None
        
        self.request_count += 1
        
        # Rotate proxy every N requests
        if self.request_count >= PROXY_ROTATION_INTERVAL:
            self.current_proxy_index = (self.current_proxy_index + 1) % len(self.proxies)
            self.request_count = 0
        
        return self.proxies[self.current_proxy_index]
    
    def get_proxy_dict(self) -> Optional[Dict[str, str]]:
        """Get proxy as dict for httpx"""
        proxy = self.get_proxy()
        if not proxy:
            return None
        
        # Support both http:// and https:// proxies
        if proxy.startswith('http://') or proxy.startswith('https://'):
            return {"http://": proxy, "https://": proxy}
        else:
            # Assume format: host:port or user:pass@host:port
            return {"http://": f"http://{proxy}", "https://": f"http://{proxy}"}


class TLSClientManager:
    """Manages TLS client sessions with fingerprint rotation"""
    
    # Chrome 120+ TLS fingerprints
    TLS_FINGERPRINTS = [
        "chrome_120",
        "chrome_121",
        "chrome_122",
    ]
    
    def __init__(self, proxy_manager: ProxyManager):
        self.proxy_manager = proxy_manager
        self.session = None
        self.create_session()
    
    def create_session(self):
        """Create new TLS client session with random fingerprint"""
        fingerprint = random.choice(self.TLS_FINGERPRINTS)
        
        # Create session with TLS fingerprint
        # Use chrome_120 for best compatibility with Indeed
        try:
            self.session = tls_client.Session(
                client_identifier=fingerprint,
                random_tls_extension_order=True
            )
        except (TypeError, AttributeError):
            # Fallback if random_tls_extension_order not supported
            self.session = tls_client.Session(
                client_identifier=fingerprint
            )
        
        # Set realistic Chrome headers - more complete set for anti-detection
        user_agent = self._get_chrome_user_agent()
        chrome_version = user_agent.split('Chrome/')[1].split(' ')[0]
        
        self.session.headers = {
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7',
            'Accept-Language': 'en-GB,en-US;q=0.9,en;q=0.8',
            'Accept-Encoding': 'gzip, deflate, br',
            'Connection': 'keep-alive',
            'Upgrade-Insecure-Requests': '1',
            'Sec-Fetch-Dest': 'document',
            'Sec-Fetch-Mode': 'navigate',
            'Sec-Fetch-Site': 'none',
            'Sec-Fetch-User': '?1',
            'Sec-Ch-Ua': f'"Not_A Brand";v="8", "Chromium";v="{chrome_version}", "Google Chrome";v="{chrome_version}"',
            'Sec-Ch-Ua-Mobile': '?0',
            'Sec-Ch-Ua-Platform': '"Windows"',
            'Cache-Control': 'max-age=0',
            'DNT': '1',
            'User-Agent': user_agent,
        }
        
        # Set proxy if available
        proxy = self.proxy_manager.get_proxy()
        if proxy:
            self.session.proxies = {
                "http": proxy,
                "https": proxy
            }
    
    def _get_chrome_user_agent(self) -> str:
        """Get realistic Chrome user agent"""
        chrome_versions = [
            ('120.0.0.0', '537.36'),
            ('121.0.0.0', '537.36'),
            ('122.0.0.0', '537.36'),
        ]
        version, webkit = random.choice(chrome_versions)
        return f'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/{webkit} (KHTML, like Gecko) Chrome/{version} Safari/{webkit}'
    
    def get(self, url: str, **kwargs):
        """Make GET request with TLS client"""
        try:
            # tls-client timeout is set at session creation, not in get()
            response = self.session.get(url, **kwargs)
            return response
        except Exception as e:
            # If request fails, recreate session
            self.create_session()
            raise


class IndeedScraper:
    """Production-grade Indeed UK scraper with anti-bot measures"""
    
    def __init__(self, proxy_manager: ProxyManager):
        self.proxy_manager = proxy_manager
        self.tls_client = TLSClientManager(proxy_manager)
        self.base_url = "https://uk.indeed.com"
        self.seen_job_ids: Set[str] = set()
        self.request_count = 0
    
    def _human_delay(self):
        """Add human-like jitter delay"""
        delay = random.uniform(JITTER_MIN, JITTER_MAX)
        time.sleep(delay)
    
    def build_search_url(self, query: str, location: str, start: int = 0) -> str:
        """Build Indeed search URL"""
        params = {
            'q': query,
            'l': location,
            'start': start
        }
        return f"{self.base_url}/jobs?{urlencode(params, quote_via=quote_plus)}"
    
    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        retry=retry_if_exception_type((Exception,))
    )
    def fetch_page(self, url: str) -> Optional[object]:
        """Fetch page with retry logic"""
        self._human_delay()
        self.request_count += 1
        
        # Rotate TLS session every 10 requests
        if self.request_count % 10 == 0:
            self.tls_client.create_session()
        
        try:
            # Add referer for search pages
            if '/jobs?' in url:
                self.tls_client.session.headers['Referer'] = 'https://uk.indeed.com/'
            elif '/viewjob?' in url:
                self.tls_client.session.headers['Referer'] = 'https://uk.indeed.com/jobs'
            
            response = self.tls_client.get(url)
            
            # Handle rate limiting
            if response.status_code == 429:
                wait_time = int(response.headers.get('Retry-After', 5) or 5)
                print(f"⚠️  Rate limited, waiting {wait_time}s...")
                time.sleep(wait_time)
                raise Exception("Rate limited")
            
            if response.status_code == 403:
                print(f"⚠️  403 Forbidden - rotating session and retrying...")
                # Force new session with different fingerprint
                self.tls_client.create_session()
                # Add longer delay
                time.sleep(random.uniform(3, 6))
                raise Exception("403 Forbidden")
            
            # tls-client Response doesn't have raise_for_status(), check manually
            if response.status_code >= 400:
                error_preview = response.text[:200] if hasattr(response, 'text') else str(response)[:200]
                raise Exception(f"HTTP {response.status_code}: {error_preview}")
            
            return response
            
        except Exception as e:
            print(f"❌ Error fetching {url}: {str(e)}")
            raise
    
    def extract_job_ids_from_search(self, html: str) -> List[str]:
        """Extract job IDs (jk) from search results page"""
        job_ids = []
        tree = HTMLParser(html)
        
        # Multiple selectors to find job IDs
        selectors = [
            '[data-jk]',
            'a[data-jk]',
            'div[data-jk]',
            'h2[data-jk]',
        ]
        
        for selector in selectors:
            elements = tree.css(selector)
            for elem in elements:
                jk = elem.attributes.get('data-jk')
                if jk and jk not in job_ids:
                    job_ids.append(jk)
        
        # Also extract from href URLs
        links = tree.css('a[href*="viewjob?jk="]')
        for link in links:
            href = link.attributes.get('href', '')
            match = re.search(r'[?&]jk=([a-zA-Z0-9]+)', href)
            if match:
                jk = match.group(1)
                if jk and jk not in job_ids:
                    job_ids.append(jk)
        
        return job_ids
    
    def parse_job_detail(self, html: str, job_id: str) -> Optional[Dict]:
        """Parse full job details from job page"""
        tree = HTMLParser(html)
        
        job_data = {
            "job_id": job_id,
            "url": f"{self.base_url}/viewjob?jk={job_id}",
            "scraped_at": datetime.now().isoformat(),
            "title": None,
            "company": None,
            "location": None,
            "salary": None,
            "salary_amount": None,
            "job_type": None,
            "description": None,
            "requirements": None,
            "benefits": None,
            "start_date": None,
            "employment_type": None,
            "detailed_location": None,
            "shift_pattern": None,
            "company_rating": None,
        }
        
        # Extract title
        title_elem = (
            tree.css_first('h2.jobsearch-JobInfoHeader-title') or
            tree.css_first('h2[class*="title"]') or
            tree.css_first('h1')
        )
        if title_elem:
            job_data["title"] = title_elem.text(strip=True)
        
        # Extract company
        company_elem = (
            tree.css_first('div[data-testid="inlineHeader-companyName"] a') or
            tree.css_first('a[data-testid="inlineHeader-companyName"]') or
            tree.css_first('div[data-testid="inlineHeader-companyName"]')
        )
        if company_elem:
            job_data["company"] = company_elem.text(strip=True)
        
        # Extract location
        location_elem = (
            tree.css_first('div[data-testid="job-location"]') or
            tree.css_first('div.jobsearch-JobInfoHeader-subtitle')
        )
        if location_elem:
            job_data["location"] = location_elem.text(strip=True)
        
        # Extract salary
        salary_elem = tree.css_first('div[data-testid="job-salary"]')
        if salary_elem:
            salary_text = salary_elem.text(strip=True)
            if '£' in salary_text:
                job_data["salary"] = salary_text
                match = re.search(r'£(\d+(?:,\d{3})*(?:\.\d{2})?)', salary_text)
                if match:
                    job_data["salary_amount"] = match.group(1).replace(',', '')
        
        # Extract job type
        job_type_elem = tree.css_first('div[data-testid="attribute_snippet_testid"]')
        if job_type_elem:
            job_data["job_type"] = job_type_elem.text(strip=True)
        
        # Extract description
        desc_elem = tree.css_first('div#jobDescriptionText')
        if desc_elem:
            description_text = desc_elem.text(separator='\n', strip=True)
            job_data["description"] = description_text
            
            # Extract salary from description if not found
            if not job_data["salary"]:
                salary_patterns = [
                    r'Pay[:\s]+£\s*(\d+(?:,\d{3})*(?:\.\d{2})?)\s*(?:an?\s+hour|per\s+hour|a\s+year|per\s+annum|per\s+year|p\.?h\.?|p\.?a\.?)',
                    r'Salary[:\s]+£\s*(\d+(?:,\d{3})*(?:\.\d{2})?)\s*(?:an?\s+hour|per\s+hour|a\s+year|per\s+annum|per\s+year)',
                    r'£\s*(\d+(?:,\d{3})*(?:\.\d{2})?)\s*(?:an?\s+hour|per\s+hour|a\s+year|per\s+annum|per\s+year|p\.?h\.?|p\.?a\.?)',
                ]
                for pattern in salary_patterns:
                    match = re.search(pattern, description_text, re.IGNORECASE)
                    if match:
                        amount = match.group(1).replace(',', '')
                        job_data["salary"] = f"£{amount}"
                        job_data["salary_amount"] = amount
                        break
            
            # Extract job type from description
            if not job_data["job_type"]:
                if re.search(r'\b(?:full-time|full time|fulltime)\b', description_text, re.IGNORECASE):
                    job_data["job_type"] = "Full-time"
                elif re.search(r'\b(?:part-time|part time|parttime)\b', description_text, re.IGNORECASE):
                    job_data["job_type"] = "Part-time"
                elif re.search(r'\bcontract\b', description_text, re.IGNORECASE):
                    job_data["job_type"] = "Contract"
            
            # Extract requirements
            requirements_match = re.search(
                r'Requirements?\s*:?\s*\n(.*?)(?:\n\n|\n(?:Benefits|What We Offer|Responsibilities):|$)',
                description_text, re.DOTALL | re.IGNORECASE
            )
            if requirements_match:
                req_text = requirements_match.group(1).strip()
                job_data["requirements"] = re.sub(r'\s+', ' ', req_text) if len(req_text) > 10 else None
            
            # Extract benefits
            benefits_match = re.search(
                r'Benefits?\s*\n(.*?)(?:\n\n|\n[A-Z][a-z]+:|$)',
                description_text, re.DOTALL | re.IGNORECASE
            )
            if benefits_match:
                job_data["benefits"] = benefits_match.group(1).strip()
            
            # Extract start date
            start_date_match = re.search(
                r'(?:Start Date|Start|Available)\s*:?\s*([^\n]+)',
                description_text, re.IGNORECASE
            )
            if start_date_match:
                job_data["start_date"] = start_date_match.group(1).strip()
            elif "immediate" in description_text.lower():
                job_data["start_date"] = "Immediate"
        
        # Extract company rating
        rating_elem = (
            tree.css_first('span[data-testid="rating-star"]') or
            tree.css_first('span[aria-label*="star"]')
        )
        if rating_elem:
            rating_text = rating_elem.text(strip=True) or rating_elem.attributes.get('aria-label', '')
            rating_match = re.search(r'(\d+\.?\d*)', rating_text)
            if rating_match:
                job_data["company_rating"] = float(rating_match.group(1))
        
        # Set defaults
        job_data["employment_type"] = job_data["job_type"]
        job_data["detailed_location"] = job_data["location"]
        
        # Validate we have at least title
        if not job_data["title"]:
            return None
        
        return job_data
    
    def scrape_jobs(self, query: str, location: str, max_jobs: int) -> List[Dict]:
        """Main scraping method"""
        print(f"\n{'='*60}")
        print(f"🚀 Starting Indeed UK Scraper")
        print(f"{'='*60}")
        print(f"Query: {query}")
        print(f"Location: {location}")
        print(f"Max jobs: {max_jobs}")
        print(f"{'='*60}\n")
        
        start_time = time.time()
        all_jobs = []
        
        # Step 1: Fetch search pages to get job IDs
        print("📡 Step 1: Fetching search pages...")
        all_job_ids = []
        start = 0
        consecutive_empty_pages = 0  # Track consecutive pages with no jobs
        max_empty_pages = 2  # Stop after 2 consecutive empty pages
        
        while len(all_job_ids) < max_jobs:
            search_url = self.build_search_url(query, location, start=start)
            print(f"  Fetching page {start//JOBS_PER_PAGE + 1} (start={start}): {search_url}")
            
            try:
                response = self.fetch_page(search_url)
                if not response:
                    consecutive_empty_pages += 1
                    if consecutive_empty_pages >= max_empty_pages:
                        print(f"  ⚠️  {consecutive_empty_pages} consecutive pages failed, stopping...")
                        break
                    start += JOBS_PER_PAGE
                    continue
                
                job_ids = self.extract_job_ids_from_search(response.text)
                print(f"  ✅ Found {len(job_ids)} job IDs on this page")
                
                if len(job_ids) == 0:
                    consecutive_empty_pages += 1
                    print(f"  ⚠️  Empty page ({consecutive_empty_pages}/{max_empty_pages} consecutive empty)")
                    if consecutive_empty_pages >= max_empty_pages:
                        print(f"  ⚠️  {consecutive_empty_pages} consecutive empty pages, stopping...")
                        break
                else:
                    consecutive_empty_pages = 0  # Reset counter if we found jobs
                
                # Filter out duplicates
                new_job_ids = [jid for jid in job_ids if jid not in self.seen_job_ids]
                all_job_ids.extend(new_job_ids)
                self.seen_job_ids.update(new_job_ids)
                
                print(f"  📊 Total unique jobs so far: {len(all_job_ids)}/{max_jobs}")
                
                # Move to next page
                start += JOBS_PER_PAGE
                
                # Limit to max_jobs
                if len(all_job_ids) >= max_jobs:
                    all_job_ids = all_job_ids[:max_jobs]
                    print(f"  ✅ Reached target of {max_jobs} jobs!")
                    break
                    
            except Exception as e:
                print(f"  ❌ Error: {str(e)}")
                consecutive_empty_pages += 1
                if consecutive_empty_pages >= max_empty_pages:
                    print(f"  ⚠️  {consecutive_empty_pages} consecutive errors, stopping...")
                    break
                start += JOBS_PER_PAGE
                continue
        
        print(f"\n✅ Total job IDs collected: {len(all_job_ids)}\n")
        
        # Step 2: Fetch job detail pages
        print(f"📄 Step 2: Fetching {len(all_job_ids)} job detail pages...")
        
        for idx, job_id in enumerate(all_job_ids, 1):
            job_url = f"{self.base_url}/viewjob?jk={job_id}"
            print(f"  [{idx}/{len(all_job_ids)}] Fetching: {job_id}")
            
            try:
                response = self.fetch_page(job_url)
                if not response:
                    continue
                
                job_data = self.parse_job_detail(response.text, job_id)
                if job_data:
                    all_jobs.append(job_data)
                    print(f"    ✅ Scraped: {job_data.get('title', 'N/A')[:50]}")
                else:
                    print(f"    ⚠️  Failed to parse job data")
                    
            except Exception as e:
                print(f"    ❌ Error: {str(e)}")
                continue
        
        elapsed_time = time.time() - start_time
        print(f"\n{'='*60}")
        print(f"✅ Scraping completed!")
        print(f"{'='*60}")
        print(f"📊 Total jobs scraped: {len(all_jobs)}")
        print(f"⏱️  Time taken: {elapsed_time:.2f} seconds")
        print(f"🚀 Speed: {len(all_jobs)/elapsed_time:.2f} jobs/second")
        print(f"{'='*60}\n")
        
        return all_jobs


def main():
    """Main entry point"""
    if len(sys.argv) < 4:
        print("Usage: python indeed_scraper.py <query> <location> <max_jobs>")
        print("Example: python indeed_scraper.py 'warehouse cleaner' 'United Kingdom' 200")
        sys.exit(1)
    
    query = sys.argv[1]
    location = sys.argv[2]
    try:
        max_jobs = int(sys.argv[3])
    except ValueError:
        print("❌ Error: max_jobs must be a number")
        sys.exit(1)
    
    # Initialize proxy manager
    proxy_manager = ProxyManager()
    
    # Initialize scraper
    scraper = IndeedScraper(proxy_manager)
    
    # Scrape jobs
    jobs = scraper.scrape_jobs(query, location, max_jobs)
    
    # Save to JSON
    output = {
        "scraped_at": datetime.now().isoformat(),
        "total_jobs": len(jobs),
        "jobs": jobs
    }
    
    output_file = "indeed_jobs.json"
    with open(output_file, 'wb') as f:
        f.write(orjson.dumps(output, option=orjson.OPT_INDENT_2))
    
    print(f"💾 Data saved to {output_file}")


if __name__ == "__main__":
    main()

