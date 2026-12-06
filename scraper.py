import re
import time
import logging
from datetime import datetime
import requests
from urllib.parse import urljoin
from bs4 import BeautifulSoup
import xml.etree.ElementTree as ET

from urllib3.exceptions import InsecureRequestWarning

# Disable SSL verification warnings for insecure university/government portals
requests.packages.urllib3.disable_warnings(category=InsecureRequestWarning)

logger = logging.getLogger("website_tracker")

def fetch_url_with_retries(url, headers, timeout=30, max_retries=3, backoff_factor=2, verify=True):
    """
    Fetches a URL using requests with backoff retries for transient errors.
    Supports single timeout number or (connect_timeout, read_timeout) tuple.
    """
    last_exception = None
    # For single number timeouts, allow connect window and read window
    if isinstance(timeout, (int, float)):
        req_timeout = (max(timeout, 35), max(timeout + 20, 50))
    else:
        req_timeout = timeout

    for attempt in range(1, max_retries + 1):
        try:
            logger.info(f"Fetching URL: {url} (Attempt {attempt}/{max_retries})")
            # verify parameter controls SSL verification
            response = requests.get(url, headers=headers, timeout=req_timeout, verify=verify)
            
            # Treat 5xx server errors as transient and retry
            if response.status_code >= 500:
                logger.warning(f"Server error {response.status_code} on {url}. Retrying...")
                time.sleep(attempt * 3)
                continue
                
            return response
        except (requests.exceptions.RequestException, requests.exceptions.Timeout) as e:
            logger.warning(f"Network error on {url}: {e}. Retrying...")
            last_exception = e
            # Linear wait (3s, 6s, 9s, 12s) to avoid long delays on scheduled runs
            time.sleep(attempt * 3)
            
    logger.error(f"Failed to fetch {url} after {max_retries} attempts.")
    if last_exception:
        raise last_exception
    else:
        raise requests.exceptions.RequestException(f"HTTP requests failed with code >= 500")


class WebScraper:
    def __init__(self, config):
        self.config = config
        self.headers = {
            "User-Agent": config.get("user_agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36")
        }
        self.timeout = config.get("request_timeout_seconds", 30)
        self.max_retries = config.get("max_retries", 3)
        self.backoff_factor = config.get("retry_backoff_factor", 2)

    def _get_site_params(self, site_config):
        """Extracts timeout and max_retries for a site, falling back to global defaults."""
        timeout = site_config.get("request_timeout_seconds", self.timeout)
        max_retries = site_config.get("max_retries", self.max_retries)
        return timeout, max_retries


    def scrape_kpsc_notifications(self, site_config, processed_subpages=None):
        """
        Scrapes Kerala Public Service Commission notifications.
        First parses the main table, follows links to gazette pages, and extracts PDF links.
        """
        url = site_config["url"]
        timeout, max_retries = self._get_site_params(site_config)
        logger.info(f"Starting scraping for Kerala PSC notifications from {url}")
        
        response = fetch_url_with_retries(
            url, self.headers, timeout, max_retries, self.backoff_factor, verify=False
        )
        soup = BeautifulSoup(response.text, "html.parser")
        
        # Kerala PSC notifications are listed in a table
        tables = soup.find_all("table")
        if not tables:
            logger.error("No tables found on Kerala PSC notifications page.")
            return []
            
        main_table = tables[0]
        rows = main_table.find_all("tr")
        
        notifications = []
        # Skip header row (index 0)
        for idx, row in enumerate(rows[1:], 1):
            cols = row.find_all(["td", "th"])
            if not cols:
                continue
                
            # Columns: [Title, Category Number, Last Date]
            title_col = cols[0]
            
            # Find the link to follow (the subpage)
            subpage_link = title_col.find("a")
            if not subpage_link:
                continue
                
            subpage_href = subpage_link.get("href")
            if not subpage_href:
                continue
                
            subpage_url = urljoin(url, subpage_href)
            # Skip cache check for the first 2 subpages to ensure we fetch updates/late additions
            if idx > 2 and processed_subpages is not None and subpage_url in processed_subpages:
                logger.info(f"Skipping already processed KPSC subpage: {subpage_url}")
                continue

            # Check last date or gazette date to avoid scraping old gazettes
            last_date_str = ""
            last_date_parsed = False
            if len(cols) >= 3:
                last_date_str = cols[2].text.strip()
                try:
                    # Parse dd-mm-yyyy or dd/mm/yyyy
                    cleaned_date = re.sub(r'[^\d]', '-', last_date_str)
                    parts = [int(p) for p in cleaned_date.split('-') if p]
                    if len(parts) == 3:
                        # parts: day, month, year
                        last_dt = datetime(parts[2], parts[1], parts[0])
                        last_date_parsed = True
                        # If application deadline passed more than 7 days ago, skip it
                        if (datetime.now() - last_dt).days > 7:
                            logger.info(f"Skipping expired KPSC gazette '{title_col.text.strip()}' (Deadline was {last_date_str})")
                            continue
                except Exception as e:
                    logger.debug(f"Could not parse last date '{last_date_str}': {e}")

            # Check gazette title year ONLY if last date was missing/unparseable
            if not last_date_parsed:
                current_year = datetime.now().year
                year_matches = re.findall(r'\b(20\d{2})\b', title_col.text)
                if year_matches:
                    gazette_year = max(int(y) for y in year_matches)
                    if gazette_year < current_year:
                        logger.info(f"Skipping prior-year KPSC gazette '{title_col.text.strip()}'")
                        continue

            gazette_title = title_col.text.strip().replace('\n', ' ')
            gazette_title = re.sub(r'\s+', ' ', gazette_title)
            
            logger.info(f"Following Gazette subpage: {subpage_url} ({gazette_title})")
            
            # Visit the subpage to find individual PDF attachments
            try:
                sub_response = fetch_url_with_retries(
                    subpage_url, self.headers, timeout, max_retries, self.backoff_factor, verify=False
                )
                
                # Mark as processed immediately since fetch succeeded
                if processed_subpages is not None:
                    processed_subpages[subpage_url] = datetime.now().isoformat()

                sub_soup = BeautifulSoup(sub_response.text, "html.parser")
                
                # Find all PDF links in subpage
                for a in sub_soup.find_all("a"):
                    href = a.get("href", "")
                    text = a.text.strip().replace('\n', ' ')
                    text = re.sub(r'\s+', ' ', text)
                    
                    if "pdf" in href.lower() and text:
                        # Skip general non-notification links like authorized signatory
                        if "authorised-signatory" in href.lower() or "instruction" in text.lower():
                            continue
                            
                        pdf_url = urljoin(subpage_url, href)
                        notifications.append({
                            "title": text,
                            "pdf_url": pdf_url,
                            "notification_url": subpage_url,
                            "gazette_title": gazette_title,
                            "last_date": last_date_str
                        })
            except Exception as e:
                logger.error(f"Error scraping KPSC subpage {subpage_url}: {e}")
                # Continue processing other rows
                continue
                
        logger.info(f"Found {len(notifications)} notifications from Kerala PSC subpages.")
        return notifications

    def scrape_ugc_net(self, site_config):
        """
        Scrapes UGC NET public notices section.
        """
        url = site_config["url"]
        timeout, max_retries = self._get_site_params(site_config)
        logger.info(f"Starting scraping for UGC NET notices from {url}")
        
        response = fetch_url_with_retries(
            url, self.headers, timeout, max_retries, self.backoff_factor
        )
        soup = BeautifulSoup(response.text, "html.parser")
        
        # Look for container div with id 'whats-new' or class containing 'whats-new'
        container = soup.find(id="whats-new")
        if not container:
            container = soup.find(class_=re.compile("whats-new|whatsnew", re.I))
            
        if not container:
            logger.warning("UGC NET 'whats-new' container not found. Fallback to all pdf links.")
            container = soup # Fallback to whole page if container not found
            
        notices = []
        links = container.find_all("a")
        for a in links:
            href = a.get("href", "").strip()
            text = a.text.strip().replace('\n', ' ')
            text = re.sub(r'\s+', ' ', text)
            
            # Check if it's a PDF link
            if "pdf" in href.lower() and text:
                # Filter out utility links like information bulletins or archive pages
                if "bulletin" in text.lower() or "archive" in text.lower() or "sitemap" in href.lower():
                    continue
                    
                # Check upload date from URL path if present (e.g. /uploads/YYYY/MM/)
                # Ignore notices published more than 60 days ago
                m_date = re.search(r'/uploads/(\d{4})/(\d{2})/', href)
                if m_date:
                    try:
                        upload_year = int(m_date.group(1))
                        upload_month = int(m_date.group(2))
                        # First day of upload month
                        upload_dt = datetime(upload_year, upload_month, 1)
                        # If upload month is more than 60 days in the past, skip it
                        if (datetime.now() - upload_dt).days > 60:
                            logger.info(f"Skipping old UGC NET notice '{text}' (Uploaded {upload_year}-{upload_month:02d})")
                            continue
                    except Exception as e:
                        logger.debug(f"Error checking upload date for {href}: {e}")

                absolute_url = urljoin(url, href)
                notices.append({
                    "title": text,
                    "pdf_url": absolute_url,
                    "notice_url": url
                })
                
        logger.info(f"Found {len(notices)} notices on UGC NET site.")
        return notices

    def scrape_rss_feed(self, site_config):
        """
        Scrapes a standard RSS feed.
        """
        url = site_config["url"]
        timeout, max_retries = self._get_site_params(site_config)
        logger.info(f"Scraping RSS feed: {url}")
        
        response = fetch_url_with_retries(
            url, self.headers, timeout, max_retries, self.backoff_factor
        )
        
        items = []
        try:
            # Parse XML
            root = ET.fromstring(response.content)
            for item in root.findall(".//item"):
                title = item.find("title")
                link = item.find("link")
                description = item.find("description")
                pub_date = item.find("pubDate")
                
                title_text = title.text.strip() if title is not None else "N/A"
                link_text = link.text.strip() if link is not None else ""
                desc_text = description.text.strip() if description is not None else ""
                date_text = pub_date.text.strip() if pub_date is not None else "N/A"
                
                # Check for PDF links in link or description
                pdf_url = ""
                if link_text.lower().endswith(".pdf"):
                    pdf_url = link_text
                
                items.append({
                    "title": title_text,
                    "link": link_text,
                    "description": desc_text,
                    "pub_date": date_text,
                    "pdf_url": pdf_url
                })
        except Exception as e:
            logger.error(f"Error parsing RSS feed {url}: {e}")
            
        return items

    def scrape_generic_site(self, site_config):
        """
        Scrapes a generic website based on link extraction.
        """
        url = site_config["url"]
        timeout, max_retries = self._get_site_params(site_config)
        logger.info(f"Scraping generic website: {url}")
        
        response = fetch_url_with_retries(
            url, self.headers, timeout, max_retries, self.backoff_factor
        )
        soup = BeautifulSoup(response.text, "html.parser")
        
        links = soup.find_all("a")
        items = []
        for a in links:
            href = a.get("href", "").strip()
            text = a.text.strip().replace('\n', ' ')
            text = re.sub(r'\s+', ' ', text)
            
            if not href or not text or len(text) < 5:
                continue
                
            absolute_url = urljoin(url, href)
            # Simple deduplication
            if not any(item["link"] == absolute_url for item in items):
                items.append({
                    "title": text,
                    "link": absolute_url,
                    "pdf_url": absolute_url if absolute_url.lower().endswith(".pdf") else ""
                })
        return items

    def scrape_hse_kerala(self, site_config, processed_subpages=None):
        """
        Scrapes Directorate of Higher Secondary Education, Kerala (HSE) Portal.
        Parses table rows and views their JSON AJAX endpoint to extract attachments.
        """
        url = site_config["url"]
        timeout, max_retries = self._get_site_params(site_config)
        logger.info(f"Starting scraping for HSE Kerala portal from {url}")
        
        response = fetch_url_with_retries(
            url, self.headers, timeout, max_retries, self.backoff_factor, verify=False
        )
        soup = BeautifulSoup(response.text, "html.parser")
        
        notices = []
        tables = soup.find_all("table")
        if not tables:
            logger.error("No tables found on HSE Kerala portal page.")
            return []
            
        main_table = tables[0]
        rows = main_table.find_all("tr")
        
        # Row 0 is header. Rows 1+ are notices
        for idx, row in enumerate(rows[1:], 1):
            cols = row.find_all(["td", "th"])
            if len(cols) < 6:
                continue
                
            notice_type = cols[1].text.strip()
            ref_date = cols[2].text.strip()
            ref_number = cols[3].text.strip()
            title = cols[4].text.strip().replace('\n', ' ')
            title = re.sub(r'\s+', ' ', title)
            
            # Get the data-action-path attribute from the tr element
            action_path = row.get("data-action-path", "")
            if not action_path:
                continue
                
            view_url = urljoin(url, action_path)
            # Skip cache check for the first 3 notices to allow for late circular updates/attachments
            if idx > 3 and processed_subpages is not None and view_url in processed_subpages:
                logger.info(f"Skipping already processed HSE view URL: {view_url}")
                continue

            logger.info(f"Following HSE view path: {view_url} ({title[:50]}...)")
            
            # Visit the JSON view URL to get the attachments
            try:
                sub_response = fetch_url_with_retries(
                    view_url, self.headers, timeout, max_retries, self.backoff_factor, verify=False
                )
                
                # Mark as processed immediately since fetch succeeded
                if processed_subpages is not None:
                    processed_subpages[view_url] = datetime.now().isoformat()

                sub_data = sub_response.json()
                modal_html = sub_data.get("form", "")
                if modal_html:
                    modal_soup = BeautifulSoup(modal_html, "html.parser")
                    
                    # Find all attachment download links
                    pdf_links = []
                    for a in modal_soup.find_all("a"):
                        href = a.get("href", "")
                        if "/icp/dow/" in href:
                            pdf_links.append(urljoin(url, href))
                            
                    if pdf_links:
                        notices.append({
                            "title": title,
                            "pdf_url": pdf_links[0], # Primary attachment
                            "pdf_links": pdf_links,  # All attachments
                            "notice_url": url,
                            "view_url": view_url,
                            "notice_type": notice_type,
                            "ref_date": ref_date,
                            "ref_number": ref_number
                        })
            except Exception as e:
                logger.error(f"Error scraping HSE subpage {view_url}: {e}")
                continue
                
        logger.info(f"Found {len(notices)} notices with attachments on HSE Kerala portal.")
        return notices

