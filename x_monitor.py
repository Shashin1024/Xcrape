
import asyncio
import os
import logging
from datetime import datetime
import pandas as pd
from playwright.async_api import async_playwright
from telegram import Bot
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

# Configuration
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
TELEGRAM_TOPIC_ID = os.getenv("TELEGRAM_TOPIC_ID")
X_USERS_RAW = os.getenv("X_USERS", "SpaceX")
X_USERS = [u.strip() for u in X_USERS_RAW.split(",") if u.strip()]

# Browser session directory (persists login between runs)
SESSION_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "browser_session")

# Setup Logging
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# State tracking file
STATE_FILE = "last_tweets.csv"

def load_state():
    if os.path.exists(STATE_FILE):
        try:
            return pd.read_csv(STATE_FILE, index_col="user").to_dict(orient="index")
        except Exception as e:
            logger.error(f"Failed to load state: {e}")
    return {}

def save_state(state):
    df = pd.DataFrame.from_dict(state, orient="index")
    df.to_csv(STATE_FILE, index_label="user")

async def send_telegram_message(bot, text):
    try:
        if TELEGRAM_TOPIC_ID:
            await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=text, message_thread_id=TELEGRAM_TOPIC_ID)
        else:
            await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=text)
        logger.info(f"Sent message to Telegram: {text[:50]}...")
    except Exception as e:
        logger.error(f"Failed to send Telegram message: {e}")

async def get_latest_tweets(page, user, count=5):
    """Scrape latest tweets from a user's X/Twitter profile using Playwright."""
    try:
        await page.goto(f"https://x.com/{user}", wait_until="domcontentloaded")
        # Wait for tweet articles to appear
        await page.wait_for_selector('article[data-testid="tweet"]', timeout=15000)
        # Small extra wait for more tweets to render
        await asyncio.sleep(2)

        articles = await page.query_selector_all('article[data-testid="tweet"]')
        tweets = []

        for article in articles[:count]:
            # Extract tweet text
            text_el = await article.query_selector('div[data-testid="tweetText"]')
            text = await text_el.inner_text() if text_el else ""

            # Extract tweet link from the timestamp <a> tag
            time_el = await article.query_selector("time")
            link = ""
            tweet_id = None
            if time_el:
                parent_a = await time_el.evaluate_handle("el => el.closest('a')")
                href = await parent_a.get_attribute("href")
                if href:
                    link = f"https://x.com{href}"
                    # Tweet ID is the last segment: /username/status/123456
                    parts = href.strip("/").split("/")
                    if len(parts) >= 3:
                        tweet_id = parts[-1]

            if tweet_id:
                tweets.append({"text": text, "link": link, "id": tweet_id})

        return tweets
    except Exception as e:
        logger.error(f"Error scraping {user}: {e}")
        return []

async def check_logged_in(page):
    """Check if we're logged in to X by navigating to home."""
    await page.goto("https://x.com/home", wait_until="domcontentloaded")
    await asyncio.sleep(3)
    url = page.url
    return "login" not in url and "i/flow" not in url

async def wait_for_login(page):
    """Wait for user to log in manually in the visible browser window."""
    logger.info("Not logged in to X. Please log in manually in the browser window...")
    print("\n" + "=" * 60)
    print("  BROWSER WINDOW OPENED - Please log in to X/Twitter")
    print("  The monitor will start automatically after you log in.")
    print("=" * 60 + "\n")

    while True:
        await asyncio.sleep(3)
        url = page.url
        if "login" not in url and "i/flow" not in url:
            logger.info("Login detected! Continuing...")
            await asyncio.sleep(2)
            return

async def launch_browser(p, headless):
    """Launch browser with persistent context."""
    browser = await p.chromium.launch_persistent_context(
        SESSION_DIR,
        channel="chrome",
        headless=headless,
        viewport={"width": 1280, "height": 900},
        args=["--disable-blink-features=AutomationControlled"],
    )
    page = browser.pages[0] if browser.pages else await browser.new_page()
    return browser, page

async def main():
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.error("Missing Telegram Bot Token or Chat ID in .env")
        return

    bot = Bot(token=TELEGRAM_BOT_TOKEN)

    async with async_playwright() as p:
        # Try headless first; if not logged in, relaunch visible for login
        browser, page = await launch_browser(p, headless=True)

        if not await check_logged_in(page):
            await browser.close()
            browser, page = await launch_browser(p, headless=False)
            await page.goto("https://x.com/login", wait_until="domcontentloaded")
            await wait_for_login(page)
        else:
            logger.info("Already logged in to X.")

        # Initialize state
        state = load_state()
        for user in X_USERS:
            if user not in state:
                state[user] = {"last_tweet_id": None}

        logger.info(f"Starting X Monitor for users: {X_USERS}")
        await send_telegram_message(bot, f"X Monitor started. Tracking: {', '.join(X_USERS)}")

        while True:
            for user in X_USERS:
                logger.info(f"Checking updates for {user}...")
                tweets = await get_latest_tweets(page, user)

                if not tweets:
                    logger.warning(f"No tweets found for {user} or scrape failed.")
                    continue

                new_tweets = []
                last_id = state[user].get("last_tweet_id")

                # First run: mark latest as seen without spamming
                if last_id is None:
                    if tweets:
                        state[user]["last_tweet_id"] = tweets[0]["id"]
                        logger.info(f"Initialized {user} with latest tweet ID: {tweets[0]['id']}")
                        save_state(state)
                    continue

                # Collect new tweets (newest first from page)
                for tweet in tweets:
                    if tweet["id"] == str(last_id):
                        break
                    new_tweets.append(tweet)

                # Send in chronological order (oldest first)
                for tweet in reversed(new_tweets):
                    text = f"New Tweet from @{user}:\n\n{tweet['text']}\n\n{tweet['link']}"
                    await send_telegram_message(bot, text)

                    state[user]["last_tweet_id"] = tweet["id"]
                    save_state(state)

                    await asyncio.sleep(2)

                await asyncio.sleep(2)

            logger.info("Cycle complete. Sleeping for 60 seconds...")
            await asyncio.sleep(60)

if __name__ == "__main__":
    asyncio.run(main())
