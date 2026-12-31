import os
import time
import csv
import json
import logging
import hashlib
import requests
import concurrent.futures
from datetime import datetime
from scraper import WebScraper
from pdf_parser import parse_kpsc_pdf, parse_ugc_net_pdf, download_pdf
from telegram_bot import TelegramBot

# Setup Logging
logger = logging.getLogger("website_tracker")
logger.setLevel(logging.INFO)

# Formatter
formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(name)s - %(message)s')

# Console Handler
ch = logging.StreamHandler()
ch.setFormatter(formatter)
logger.addHandler(ch)

# Log file handler
log_file = "tracker.log"
fh = logging.FileHandler(log_file, encoding='utf-8')
fh.setFormatter(formatter)
logger.addHandler(fh)


def load_state_from_db(db_url, db_secret=None):
    """
    Loads state from Firebase Realtime Database.
    """
    try:
        url = f"{db_url.rstrip('/')}/state.json"
        params = {}
        if db_secret:
            params["auth"] = db_secret
        logger.info(f"Loading state from Firebase Realtime Database...")
        r = requests.get(url, params=params, timeout=15)
        if r.status_code == 200:
            state = r.json()
            if state is not None:
                return state
        else:
            logger.error(f"Failed to load state from Firebase DB. Status: {r.status_code}")
    except Exception as e:
        logger.error(f"Error loading state from Firebase DB: {e}")
    return None

def save_state_to_db(db_url, state, db_secret=None):
    """
    Saves state to Firebase Realtime Database.
    """
    try:
        url = f"{db_url.rstrip('/')}/state.json"
        params = {}
        if db_secret:
            params["auth"] = db_secret
        logger.info(f"Saving state to Firebase Realtime Database...")
        r = requests.put(url, json=state, params=params, timeout=15)
        if r.status_code == 200:
            logger.info("state.json uploaded to Firebase DB successfully.")
            return True
        else:
            logger.error(f"Failed to save state to Firebase DB. Status: {r.status_code}, Response: {r.text}")
    except Exception as e:
        logger.error(f"Error saving state to Firebase DB: {e}")
    return False

def append_to_csv_in_db(db_url, timestamp, site_id, title, link, details_dict, db_secret=None):
    """
    Appends a notification record to the list in Firebase Realtime Database.
    """
    try:
        url = f"{db_url.rstrip('/')}/notifications.json"
        params = {}
        if db_secret:
            params["auth"] = db_secret
        
        details_str = "; ".join([f"{k}: {v}" for k, v in details_dict.items() if v and v != "N/A"])
        record = {
            "timestamp": timestamp,
            "site_id": site_id,
            "title": title,
            "link": link,
            "details": details_str
        }
        logger.info(f"Appending notification to Firebase Realtime Database list...")
        r = requests.post(url, json=record, params=params, timeout=15)
        if r.status_code == 200:
            logger.info("Notification appended to Firebase DB list.")
            return True
        else:
            logger.error(f"Failed to append notification to Firebase DB. Status: {r.status_code}")
    except Exception as e:
        logger.error(f"Error appending notification to Firebase DB: {e}")
    return False


def load_config():
    """
    Loads configuration from config.json.
    """
    config_path = "config.json"
    if not os.path.exists(config_path):
        logger.error(f"Configuration file {config_path} not found!")
        return {}
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.error(f"Error reading config.json: {e}")
        return {}


def load_state():
    """
    Loads state from database or state.json fallback.
    """
    db_url = os.getenv("DATABASE_URL")
    db_secret = os.getenv("DATABASE_SECRET")
    
    state = None
    if db_url:
        state = load_state_from_db(db_url, db_secret)
        
    default_state = {
        "last_run": None,
        "daily_summary_sent_date": None,
        "seen_notifications": {},
        "pending_summary_notifications": [],
        "processed_subpages": {},
        "scraper_health": {}
    }
    
    if state is None:
        state_path = "state.json"
        if not os.path.exists(state_path):
            logger.info(f"State file {state_path} not found. Creating default state.")
            return default_state
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                state = json.load(f)
        except Exception as e:
            logger.error(f"Error reading state.json: {e}. Reverting to default state.")
            return default_state

    # Ensure required keys exist
    for key, val in default_state.items():
        if key not in state:
            state[key] = val
        
    # Migrate existing unsent notifications to the pending list if empty
    if not state.get("pending_summary_notifications"):
        pending = []
        for notif_hash, notif in state.get("seen_notifications", {}).items():
            if not notif.get("sent_in_summary", False):
                pending.append(notif_hash)
        state["pending_summary_notifications"] = pending

    return state


def save_state(state, config=None):
    """
    Saves state to database or state.json fallback, performing TTL/inactive-site pruning.
    """
    # Perform pruning if config is provided
    if config and "seen_notifications" in state:
        active_site_ids = {site["id"] for site in config.get("websites", [])}
        seen_notifs = state["seen_notifications"]
        purged_notifs = {}
        purged_site_count = 0
        
        for h, notif in seen_notifs.items():
            site_id = notif.get("site_id")
            # Only purge notifications belonging to websites that were explicitly removed from config
            if site_id and site_id not in active_site_ids:
                purged_site_count += 1
                continue
            purged_notifs[h] = notif
        
        if purged_site_count > 0:
            logger.info(f"State pruning: removed {purged_site_count} inactive site entries.")
            state["seen_notifications"] = purged_notifs
            
            # Cleanup pending list for purged entries
            if "pending_summary_notifications" in state:
                state["pending_summary_notifications"] = [
                    h for h in state["pending_summary_notifications"] if h in purged_notifs
                ]

    db_url = os.getenv("DATABASE_URL")
    db_secret = os.getenv("DATABASE_SECRET")
    
    if db_url:
        saved = save_state_to_db(db_url, state, db_secret)
        if saved:
            return

    # Fallback to local file
    state_path = "state.json"
    try:
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
        logger.info("state.json updated successfully.")
    except Exception as e:
        logger.error(f"Error writing state.json: {e}")


def append_to_csv(csv_path, timestamp, site_id, title, link, details_dict):
    """
    Appends a new notification record to database or CSV fallback.
    """
    db_url = os.getenv("DATABASE_URL")
    db_secret = os.getenv("DATABASE_SECRET")
    
    if db_url:
        appended = append_to_csv_in_db(db_url, timestamp, site_id, title, link, details_dict, db_secret)
        if appended:
            return

    # Fallback to local CSV
    file_exists = os.path.exists(csv_path)
    # Flatten details dict into a readable string
    details_str = "; ".join([f"{k}: {v}" for k, v in details_dict.items() if v and v != "N/A"])
    
    try:
        with open(csv_path, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            if not file_exists:
                # Write header
                writer.writerow(["Timestamp", "Site ID", "Title", "Link", "Details"])
            writer.writerow([timestamp, site_id, title, link, details_str])
        logger.info(f"Notification appended to CSV: {csv_path}")
    except Exception as e:
        logger.error(f"Error appending to CSV: {e}")


def passes_keyword_filter(title, text_content, config_keywords):
    """
    Checks if a notification title and text match the include/exclude keyword filters.
    """
    if not config_keywords:
        return True
        
    include_kws = [k.lower() for k in config_keywords.get("include", []) if k.strip()]
    exclude_kws = [k.lower() for k in config_keywords.get("exclude", []) if k.strip()]
    
    combined_text = (title + " " + (text_content or "")).lower()
    
    # 1. Exclude check: reject if any exclude keyword is present
    for kw in exclude_kws:
        if kw in combined_text:
            logger.info(f"Skipping notification due to exclude keyword '{kw}': {title}")
            return False
            
    # 2. Include check: if include list is not empty, at least one must match
    if include_kws:
        matched = False
        for kw in include_kws:
            if kw in combined_text:
                matched = True
                break
        if not matched:
            logger.info(f"Skipping notification because it doesn't match any include keywords: {title}")
            return False
            
    return True


def get_notification_hash(title, link):
    """
    Generates a unique SHA256 hash for duplicate detection.
    """
    raw_str = f"{title}_{link or ''}"
    h = hashlib.sha256(raw_str.encode("utf-8")).hexdigest()
    if len(h) != 64:
        logger.warning(f"Unexpected hash length {len(h)} for: {raw_str[:80]}")
    return h


def run_daily_summary(state, config, bot):
    """
    Compiles and sends a daily summary of all notifications found since the last summary.
    """
    daily_summary_time_str = config.get("daily_summary_time", "18:00")
    try:
        summary_hour, summary_minute = map(int, daily_summary_time_str.split(":"))
    except Exception:
        summary_hour, summary_minute = 18, 0

    now = datetime.now()
    current_date_str = now.strftime("%Y-%m-%d")
    
    # Check if we already sent summary today
    if state.get("daily_summary_sent_date") == current_date_str:
        return

    # Check if current time is >= daily_summary_time
    if now.hour < summary_hour or (now.hour == summary_hour and now.minute < summary_minute):
        return

    logger.info("Executing Daily Summary checks...")
    
    # Collect notifications not yet summarized
    unsent_notifications = []
    seen_notifications = state.get("seen_notifications", {})
    pending_hashes = state.get("pending_summary_notifications", [])
    
    for notif_hash in pending_hashes:
        if notif_hash in seen_notifications:
            unsent_notifications.append(seen_notifications[notif_hash])

    if not unsent_notifications:
        logger.info("No new notifications to summarize today.")
        state["daily_summary_sent_date"] = current_date_str
        return

    # Group by site
    grouped = {}
    for notif in unsent_notifications:
        site_id = notif.get("site_id", "Other")
        if site_id not in grouped:
            grouped[site_id] = []
        grouped[site_id].append(notif)

    from telegram_bot import escape_html
    
    iso_date = now.strftime("%Y-%m-%d")
    date_display = now.strftime("%d %B %Y")
    summary_msg = (
        "<h3>📋 DAILY DIGEST</h3>\n"
        "<hr/>\n"
        f'📅 <b>Date:</b> <tg-datetime datetime="{iso_date}">{date_display}</tg-datetime>\n\n'
    )
    
    for site_id, items in grouped.items():
        site_name = escape_html(site_id.upper().replace("_", " "))
        summary_msg += f"<h4>🔸 {site_name} ({len(items)})</h4>\n"
        
        site_digest = "<ol>\n"
        for item in items[:10]:
            title_esc = escape_html(item.get("title", "N/A"))
            link_esc = item.get("link", "")
            if link_esc:
                site_digest += f'<li><a href="{link_esc}">{title_esc}</a></li>\n'
            else:
                site_digest += f"<li>{title_esc}</li>\n"
        site_digest += "</ol>\n"
        
        if len(items) > 10:
            site_digest += f"<p>+ {len(items) - 10} more notifications</p>\n"
            
        summary_msg += site_digest + "\n"

    summary_msg += "<hr/>"

    # Send message
    success = bot.send_message(summary_msg)
    if success:
        logger.info("Daily summary sent successfully.")
        # Mark all as sent and clear pending list
        for notif in unsent_notifications:
            notif["sent_in_summary"] = True
        state["pending_summary_notifications"] = []
        state["daily_summary_sent_date"] = current_date_str
    else:
        logger.error("Failed to send daily summary. Will retry in next execution.")


def scrape_site_task(scraper, site, state):
    site_id = site["id"]
    site_type = site["type"]
    logger.info(f"Processing site: {site['name']} ({site_id})")
    try:
        items = []
        if site_type == "kpsc_notifications":
            items = scraper.scrape_kpsc_notifications(site, state.get("processed_subpages"))
        elif site_type == "ugc_net":
            items = scraper.scrape_ugc_net(site)
        elif site_type == "hse_kerala":
            items = scraper.scrape_hse_kerala(site, state.get("processed_subpages"))
        elif site_type == "rss":
            items = scraper.scrape_rss_feed(site)
        else:
            items = scraper.scrape_generic_site(site)
        return site, items, None
    except Exception as e:
        logger.error(f"Error scraping website {site_id}: {e}")
        return site, [], e


def main():
    logger.info("--- Starting Website Tracker Execution ---")
    
    config = load_config()
    if not config:
        logger.error("Configuration empty or missing. Terminating.")
        return
        
    state = load_state()
    bot = TelegramBot()
    scraper = WebScraper(config)
    
    is_first_run = (not state["seen_notifications"])
    if is_first_run:
        logger.info("First run detected. State will be seeded without sending Telegram alerts.")
    elif not bot.is_configured():
        logger.warning("Telegram Bot credentials missing in environment variables.")

    # Track how many new notifications were processed in this run
    new_notifs_found = 0
    csv_path = config.get("csv_export_path", "notifications.csv")

    active_sites = [site for site in config.get("websites", []) if site.get("enabled", True)]
    
    # Run scraping concurrently
    scraped_results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(active_sites) or 1) as executor:
        futures = {executor.submit(scrape_site_task, scraper, site, state): site for site in active_sites}
        for future in concurrent.futures.as_completed(futures):
            site, items, error = future.result()
            scraped_results.append((site, items, error))
            
    # Process scraped results sequentially
    for site, items, error in scraped_results:
        site_id = site["id"]
        site_type = site["type"]
        site_url = site["url"]
        
        # Scraper Health Check & Alert
        if "scraper_health" not in state:
            state["scraper_health"] = {}
        if site_id not in state["scraper_health"]:
            state["scraper_health"][site_id] = {"fail_count": 0, "last_fail_reason": None}
            
        if error:
            state["scraper_health"][site_id]["fail_count"] += 1
            state["scraper_health"][site_id]["last_fail_reason"] = str(error)
            
            fail_count = state["scraper_health"][site_id]["fail_count"]
            if fail_count == 5:
                from telegram_bot import escape_html
                alert_text = (
                    f"⚠️ <b>SCRAPER FAILURE WARNING</b>\n\n"
                    f"Site: <code>{escape_html(site['name'])}</code> (<code>{escape_html(site_id)}</code>)\n"
                    f"Consecutive Failures: <code>{fail_count}</code>\n"
                    f"Last Error: <code>{escape_html(str(error)[:200])}</code>\n\n"
                    f"Please check the selectors or portal status."
                )
                bot.send_message(alert_text)
            continue
        else:
            previous_fail_count = state["scraper_health"][site_id]["fail_count"]
            if previous_fail_count >= 5:
                from telegram_bot import escape_html
                recovery_text = (
                    f"✅ <b>SCRAPER RECOVERED</b>\n\n"
                    f"Site: <code>{escape_html(site['name'])}</code> (<code>{escape_html(site_id)}</code>)\n\n"
                    f"The scraper has successfully connected and resumed normal operation."
                )
                bot.send_message(recovery_text)
            state["scraper_health"][site_id]["fail_count"] = 0
            state["scraper_health"][site_id]["last_fail_reason"] = None

        try:
            site_alerts_sent = 0
            for item in items:
                # Standardize title and link for duplicate detection
                title = item.get("result_title") or item.get("title") or "N/A"
                link = item.get("result_link") or item.get("pdf_url") or item.get("link") or ""
                
                notif_hash = get_notification_hash(title, link)
                
                # Check if already processed
                if notif_hash in state["seen_notifications"]:
                    continue
                    
                # Generate timestamp
                timestamp = datetime.now().isoformat()
                
                # Setup seen state entry
                state["seen_notifications"][notif_hash] = {
                    "title": title,
                    "link": link,
                    "timestamp": timestamp,
                    "site_id": site_id,
                    "sent_in_summary": False
                }
                
                # Seeding logic: don't alert or parse PDFs on first run
                if is_first_run:
                    # Mark as already sent in summary so first-run items don't flood the daily summary either
                    state["seen_notifications"][notif_hash]["sent_in_summary"] = True
                    continue

                # Add hash to pending summary notifications (will be deferred until after keyword filtering passes)
                pass

                # Run PDF downloading and parsing if configured
                parsed_details = {}
                pdf_download_configured = site.get("pdf_download", False)
                pdf_url = item.get("pdf_url") or (link if link.lower().endswith(".pdf") else None)
                
                temp_pdf_path = None
                try:
                    if pdf_download_configured and pdf_url:
                        temp_pdf_path = download_pdf(pdf_url, scraper.headers, scraper.timeout)
                    
                    # Extract text for keyword filters if PDF is available
                    pdf_text = ""
                    if temp_pdf_path:
                        # Import dynamically inside method call or helper
                        from pdf_parser import extract_text_from_pdf
                        pdf_text = extract_text_from_pdf(temp_pdf_path) or ""

                    # Keyword filtering
                    if not passes_keyword_filter(title, pdf_text, config.get("keywords")):
                        continue

                    # Add hash to pending summary notifications since it passed the filter
                    if "pending_summary_notifications" not in state:
                        state["pending_summary_notifications"] = []
                    if notif_hash not in state["pending_summary_notifications"]:
                        state["pending_summary_notifications"].append(notif_hash)

                    # Proceed with detailed PDF parsing
                    if temp_pdf_path:
                        try:
                            if site_type == "kpsc_notifications":
                                parsed_details = parse_kpsc_pdf(temp_pdf_path, pdf_url, item.get("notification_url"))
                            elif site_type == "ugc_net":
                                parsed_details = parse_ugc_net_pdf(temp_pdf_path, title, pdf_url, item.get("notice_url"))
                        except Exception as e:
                            logger.error(f"Error parsing PDF fields: {e}")

                    # Date-based safeguard: ignore any notice explicitly dated > 60 days in the past
                    notice_date_str = parsed_details.get("date") or item.get("ref_date")
                    if notice_date_str and notice_date_str != "N/A":
                        try:
                            # Try parsing YYYY-MM-DD
                            p_parts = [int(p) for p in re.findall(r'\d+', notice_date_str)]
                            if len(p_parts) >= 3:
                                # Could be YYYY-MM-DD or DD-MM-YYYY
                                if p_parts[0] > 1900:
                                    n_dt = datetime(p_parts[0], p_parts[1], p_parts[2])
                                else:
                                    n_dt = datetime(p_parts[2], p_parts[1], p_parts[0])
                                if (datetime.now() - n_dt).days > 60:
                                    logger.info(f"Skipping notice '{title}' dated {notice_date_str} (> 60 days old)")
                                    # Still record as seen, but don't alert or queue for summary
                                    if "pending_summary_notifications" in state and notif_hash in state["pending_summary_notifications"]:
                                        state["pending_summary_notifications"].remove(notif_hash)
                                    state["seen_notifications"][notif_hash]["sent_in_summary"] = True
                                    continue
                        except Exception as e:
                            logger.debug(f"Could not validate notice date '{notice_date_str}': {e}")
                finally:
                    # Clean up temp file regardless of outcomes, errors, or loop continues
                    if temp_pdf_path and os.path.exists(temp_pdf_path):
                        try:
                            os.remove(temp_pdf_path)
                            logger.debug(f"Removed temporary PDF file: {temp_pdf_path}")
                        except Exception as err:
                            logger.error(f"Failed to remove temp PDF file {temp_pdf_path}: {err}")
                
                # Format Telegram Notification
                message_text = ""
                if site_type == "kpsc_notifications":
                    # Merge item details, keeping fallback title/last_date when PDF parsing returns N/A
                    kpsc_data = {
                        "post_name": title,
                        "pdf_url": pdf_url,
                        "notification_url": item.get("notification_url"),
                        "last_date": item.get("last_date") or "N/A",
                    }
                    for k, v in parsed_details.items():
                        if v and v != "N/A":
                            kpsc_data[k] = v
                    message_text = bot.format_kpsc_message(kpsc_data)
                elif site_type == "ugc_net":
                    ugc_data = {
                        "title": title,
                        "pdf_url": pdf_url,
                        "notice_url": item.get("notice_url")
                    }
                    ugc_data.update(parsed_details)
                    message_text = bot.format_ugc_net_message(ugc_data)
                elif site_type == "hse_kerala":
                    # Merge item details
                    hse_data = {
                        "title": title,
                        "pdf_url": pdf_url,
                        "notice_url": site_url
                    }
                    hse_data.update(item) # Includes notice_type, ref_date, ref_number
                    message_text = bot.format_hse_message(hse_data)
                else:
                    # Generic format
                    from telegram_bot import escape_html
                    escaped_title = escape_html(title)
                    escaped_link = link
                    escaped_site_name = escape_html(site["name"])
                    
                    message_text = (
                        f"<h3>📢 New Update from {escaped_site_name}</h3>\n"
                        "<hr/>\n"
                        f"<blockquote>{escaped_title}</blockquote>\n\n"
                    )
                    if escaped_link:
                        message_text += f'<h4>🔗 Link</h4>\n📥 <a href="{escaped_link}">View Link</a>'

                # Safety Breaker: avoid flooding Telegram if an abnormal number of notifications appear at once
                max_site_alerts = 75
                if site_alerts_sent >= max_site_alerts:
                    if site_alerts_sent == max_site_alerts:
                        from telegram_bot import escape_html
                        warning_msg = (
                            f"⚠️ <b>NOTIFICATION FLOOD SAFETY ACTIVATED</b>\n\n"
                            f"Site: <code>{escape_html(site['name'])}</code>\n"
                            f"Detected over {max_site_alerts} new notifications in a single run. Individual messaging paused to protect your inbox from spam. "
                            f"Remaining items have been marked as seen and recorded to CSV."
                        )
                        bot.send_message(warning_msg)
                    site_alerts_sent += 1
                else:
                    # Send Alert
                    logger.info(f"Sending Telegram Alert for notification: {title}")
                    bot.send_message(message_text)
                    site_alerts_sent += 1
                    # Sleep to prevent Telegram rate limit issues
                    time.sleep(0.5)
                
                # Compile details for CSV export
                csv_details = {}
                if site_type in ("kpsc_notifications", "ugc_net"):
                    csv_details = parsed_details
                elif site_type == "hse_kerala":
                    csv_details = {
                        "notice_type": item.get("notice_type", "N/A"),
                        "ref_date": item.get("ref_date", "N/A"),
                        "ref_number": item.get("ref_number", "N/A")
                    }

                # Export to CSV
                append_to_csv(csv_path, timestamp, site_id, title, link, csv_details)
                new_notifs_found += 1
                
        except Exception as e:
            logger.error(f"Error processing website {site_id}: {e}", exc_info=True)
            # Proceed to next website
            continue

    # Save state
    state["last_run"] = datetime.now().isoformat()
    
    # Process Daily Summary
    if not is_first_run:
        run_daily_summary(state, config, bot)
        
    save_state(state, config)
    logger.info(f"--- Finished Execution. New notifications processed: {new_notifs_found} ---")


if __name__ == "__main__":
    main()
