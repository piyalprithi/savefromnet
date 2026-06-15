import os
import asyncio
import logging
import threading
from pathlib import Path
from collections import deque

from pyrogram import Client, filters
from pyrogram.types import Message
from playwright.async_api import async_playwright

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger(__name__)

API_ID    = int(os.environ["API_ID"])
API_HASH  = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
ALLOWED_USERS = set(
    int(x.strip()) for x in os.environ.get("ALLOWED_USERS", "").split(",") if x.strip()
)

SAVEFROM_URL = "https://en1.savefrom.net/18CX/"
DOWNLOAD_DIR = Path("/tmp/sfdownloads")
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

app = Client("savefrom_bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN)

queue         = deque()
queue_lock    = asyncio.Lock()
is_processing = False

BROWSER_ARGS = [
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    "--disable-blink-features=AutomationControlled",
    "--window-size=1280,900",
]

CTX_KWARGS = dict(
    user_agent=(
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    viewport={"width": 1280, "height": 900},
    accept_downloads=True,
)

def is_allowed(uid): return not ALLOWED_USERS or uid in ALLOWED_USERS


async def solve_captcha(page) -> bool:
    try:
        import io
        import pytesseract
        from PIL import Image, ImageFilter

        cap_img = None
        for sel in ["img[src*='captcha']", "img[src*='sfcaptcha']",
                    "#sf_indicator_box img", ".downloader-2 img"]:
            el = page.locator(sel).first
            if await el.is_visible():
                cap_img = el
                break

        if not cap_img:
            return False

        log.info("Captcha detected — solving...")
        img_bytes = await cap_img.screenshot()
        img = Image.open(io.BytesIO(img_bytes)).convert("L")
        img = img.resize((img.width * 4, img.height * 4), Image.LANCZOS)
        img = img.filter(ImageFilter.SHARPEN)
        img = img.point(lambda x: 0 if x < 140 else 255, "1")

        text = pytesseract.image_to_string(
            img,
            config="--psm 8 --oem 3 -c tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
        ).strip().replace(" ", "").replace("\n", "")

        log.info(f"OCR result: '{text}'")
        if len(text) < 2:
            return False

        cap_input = None
        for sel in ["input[type='text']:not(#sf_url)", "#sf_indicator_box input"]:
            el = page.locator(sel).first
            if await el.is_visible():
                cap_input = el
                break

        if not cap_input:
            return False

        await cap_input.fill(text)
        await page.wait_for_timeout(300)

        for sel in ["button[type='submit']", "button.submit", "button"]:
            el = page.locator(sel).first
            if await el.is_visible():
                await el.click()
                break
        else:
            await cap_input.press("Enter")

        await page.wait_for_timeout(2000)
        return True

    except Exception as e:
        log.error(f"Captcha error: {e}")
        return False


async def get_download_url(page) -> str | None:
    """
    Try to get the direct download URL from the result
    instead of relying on Playwright's download interception.
    """
    # Try getting href from download button directly
    for sel in ["a.link.link-download", "a[href*='.mp4']", "a[download]"]:
        try:
            el = page.locator(sel).first
            if await el.is_visible():
                href = await el.get_attribute("href")
                if href and href.startswith("http"):
                    log.info(f"Direct URL found ({sel}): {href[:80]}")
                    return href
        except Exception:
            pass
    return None


async def download_url_to_file(url: str, dest: Path) -> bool:
    """Download a direct URL to a file using aiohttp."""
    try:
        import aiohttp
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://en1.savefrom.net/",
        }
        async with aiohttp.ClientSession() as s:
            async with s.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=300)) as r:
                if r.status == 200:
                    with open(dest, "wb") as f:
                        async for chunk in r.content.iter_chunked(1024 * 64):
                            f.write(chunk)
                    return True
                else:
                    log.error(f"HTTP {r.status} for {url}")
                    return False
    except Exception as e:
        log.error(f"Direct download error: {e}")
        return False


async def download_with_savefrom(video_url: str, status_msg: Message) -> Path | None:
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=BROWSER_ARGS)
        context = await browser.new_context(**CTX_KWARGS)
        page    = await context.new_page()

        try:
            await status_msg.edit_text(f"🌐 Opening savefrom.net…\n🔗 `{video_url}`")
            log.info(f"Going to savefrom for: {video_url}")

            await page.goto(SAVEFROM_URL, wait_until="domcontentloaded", timeout=30_000)
            await page.wait_for_timeout(2000)

            # Check US block
            body = await page.inner_text("body")
            if "Discontinuation of Service" in body:
                log.error("savefrom.net US block detected")
                await status_msg.edit_text("❌ savefrom.net blocked this server's IP.")
                return None

            log.info("Page loaded OK — filling URL")

            # Fill URL
            inp = page.locator("input#sf_url")
            await inp.wait_for(state="visible", timeout=10_000)
            await inp.fill(video_url)
            await page.click("button#sf_submit")
            await status_msg.edit_text(f"⏳ Processing…\n🔗 `{video_url}`")
            await page.wait_for_timeout(4000)

            # Close any modal/dialog overlay that blocks clicks
            for close_sel in [
                ".a11y-dialog-close",
                ".close-modal",
                ".close-modal-icon", 
                "[data-a11y-dialog-hide]",
                ".a11y-dialog-overlay",
                "#output-dialog .a11y-dialog-close",
            ]:
                try:
                    el = page.locator(close_sel).first
                    if await el.is_visible():
                        await el.click()
                        log.info(f"Closed dialog via {close_sel}")
                        await page.wait_for_timeout(1000)
                        break
                except Exception:
                    pass

            # Also try pressing Escape to close any modal
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(500)

            # Handle captcha loop
            for cap_try in range(3):
                dl_visible = await page.locator("a.link.link-download").first.is_visible()
                if dl_visible:
                    log.info("Download button visible — no captcha needed")
                    break

                cap_visible = False
                for sel in ["img[src*='captcha']", "img[src*='sfcaptcha']",
                            "#sf_indicator_box img"]:
                    if await page.locator(sel).first.is_visible():
                        cap_visible = True
                        break

                if cap_visible:
                    await status_msg.edit_text(f"🔐 Solving captcha ({cap_try+1}/3)…")
                    solved = await solve_captcha(page)
                    if not solved:
                        log.error("Captcha solve failed")
                        return None
                    await page.wait_for_timeout(3000)
                else:
                    log.info(f"No captcha and no download button yet — waiting... (try {cap_try+1})")
                    await page.wait_for_timeout(3000)

            # Wait for download button
            log.info("Waiting for download button...")
            dl_btn = page.locator("a.link.link-download").first
            await dl_btn.wait_for(state="visible", timeout=60_000)
            log.info("Download button found!")

            # Close overlay again just before clicking download
            for close_sel in [".a11y-dialog-close", ".close-modal-icon", "[data-a11y-dialog-hide]"]:
                try:
                    el = page.locator(close_sel).first
                    if await el.is_visible():
                        await el.click(force=True)
                        await page.wait_for_timeout(500)
                        break
                except Exception:
                    pass
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(500)

            # First try: get direct URL and download with aiohttp
            direct_url = await get_download_url(page)
            if direct_url:
                # Determine filename from URL
                fname = direct_url.split("/")[-1].split("?")[0]
                if not fname.endswith((".mp4", ".webm", ".mkv", ".mov")):
                    fname = "video.mp4"
                save_path = DOWNLOAD_DIR / fname

                await status_msg.edit_text(f"⬇️ Downloading `{fname}`…")
                log.info(f"Downloading directly: {direct_url[:80]}")
                ok = await download_url_to_file(direct_url, save_path)
                if ok and save_path.exists() and save_path.stat().st_size > 1000:
                    log.info(f"Direct download OK: {save_path}")
                    return save_path
                log.warning("Direct download failed — trying Playwright intercept")

            # Fallback: Playwright download interception
            await status_msg.edit_text("⬇️ Intercepting download…")
            async with page.expect_download(timeout=120_000) as dl_info:
                await dl_btn.click()

            dl = await dl_info.value
            name = dl.suggested_filename or "video.mp4"
            save_path = DOWNLOAD_DIR / name
            await dl.save_as(str(save_path))
            log.info(f"Playwright download OK: {save_path}")
            return save_path

        except Exception as e:
            log.error(f"Download error: {e}", exc_info=True)
            try:
                ss = DOWNLOAD_DIR / "error.png"
                await page.screenshot(path=str(ss))
                await status_msg.reply_photo(photo=str(ss), caption=f"❌ Error: `{str(e)[:200]}`")
                ss.unlink(missing_ok=True)
            except Exception:
                await status_msg.edit_text(f"❌ Error: `{str(e)[:200]}`")
            return None
        finally:
            await context.close()
            await browser.close()


async def process_queue():
    global is_processing
    async with queue_lock:
        if is_processing or not queue:
            return
        is_processing = True

    while queue:
        msg, url = queue.popleft()
        status = await msg.reply(f"⏳ Starting…\n🔗 `{url}`")
        try:
            fp = await download_with_savefrom(url, status)
            if fp and fp.exists():
                mb = fp.stat().st_size / 1024 / 1024
                await status.edit_text(f"📤 Uploading `{fp.name}` ({mb:.1f} MB)…")
                await app.send_video(
                    msg.chat.id, video=str(fp),
                    caption=f"🎬 {fp.name}", supports_streaming=True)
                fp.unlink(missing_ok=True)
                await status.delete()
            else:
                await status.edit_text("❌ Download failed.")
        except Exception as e:
            log.error(f"Queue error: {e}", exc_info=True)
            await status.edit_text(f"❌ `{str(e)[:200]}`")
        await asyncio.sleep(2)

    async with queue_lock:
        is_processing = False


@app.on_message(filters.command("start"))
async def cmd_start(_, m: Message):
    await m.reply(
        "🎬 **SaveFrom.net Downloader Bot**\n\n"
        "Send a video URL — Facebook, Instagram, TikTok, YouTube…\n\n"
        "`/queue` — pending jobs\n"
        "`/cancel` — cancel your job"
    )

@app.on_message(filters.command("queue"))
async def cmd_queue(_, m: Message):
    if not queue: return await m.reply("✅ Empty.")
    await m.reply("📋\n" + "\n".join(f"{i+1}. `{u}`" for i, (_, u) in enumerate(queue)))

@app.on_message(filters.command("cancel"))
async def cmd_cancel(_, m: Message):
    for item in list(queue):
        if item[0].from_user.id == m.from_user.id:
            queue.remove(item); return await m.reply("🗑 Removed.")
    await m.reply("Nothing to cancel.")

@app.on_message(filters.text & ~filters.command(["start", "queue", "cancel", "debug", "debugurl"]))
async def handle_url(_, m: Message):
    if not is_allowed(m.from_user.id): return await m.reply("⛔")
    url = m.text.strip()
    if not url.startswith("http"): return await m.reply("⚠️ Send a valid URL.")
    queue.append((m, url))
    await m.reply(f"✅ Queued #{len(queue)}\n🔗 `{url}`")
    asyncio.create_task(process_queue())



@app.on_message(filters.command("debug"))
async def cmd_debug(_, m: Message):
    if not is_allowed(m.from_user.id): return await m.reply("⛔")
    wait = await m.reply("🔍 Opening browser and taking screenshot…")
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=BROWSER_ARGS)
        context = await browser.new_context(**CTX_KWARGS)
        page = await context.new_page()
        try:
            await page.goto(SAVEFROM_URL, wait_until="domcontentloaded", timeout=30_000)
            await page.wait_for_timeout(3000)
            ss = DOWNLOAD_DIR / "debug.png"
            await page.screenshot(path=str(ss), full_page=False)
            title = await page.title()
            url = page.url
            await wait.delete()
            await app.send_photo(
                m.chat.id, photo=str(ss),
                caption=f"🖥 **Browser screenshot**\n**Title:** `{title}`\n**URL:** `{url}`"
            )
            ss.unlink(missing_ok=True)
        except Exception as e:
            await wait.edit_text(f"❌ Debug failed: `{e}`")
        finally:
            await context.close()
            await browser.close()


@app.on_message(filters.command("debugurl"))
async def cmd_debugurl(_, m: Message):
    """Debug a specific URL — shows screenshot after submitting it to savefrom."""
    if not is_allowed(m.from_user.id): return await m.reply("⛔")
    parts = m.text.split(None, 1)
    if len(parts) < 2: return await m.reply("Usage: /debugurl <video_url>")
    video_url = parts[1].strip()
    wait = await m.reply(f"🔍 Testing `{video_url}`…")
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=BROWSER_ARGS)
        context = await browser.new_context(**CTX_KWARGS)
        page = await context.new_page()
        try:
            await page.goto(SAVEFROM_URL, wait_until="domcontentloaded", timeout=30_000)
            await page.wait_for_timeout(2000)
            inp = page.locator("input#sf_url")
            await inp.wait_for(state="visible", timeout=10_000)
            await inp.fill(video_url)
            await page.click("button#sf_submit")
            await page.wait_for_timeout(5000)
            ss = DOWNLOAD_DIR / "debugurl.png"
            await page.screenshot(path=str(ss), full_page=False)
            title = await page.title()
            await wait.delete()
            await app.send_photo(
                m.chat.id, photo=str(ss),
                caption=f"🖥 After submitting URL\n**Title:** `{title}`"
            )
            ss.unlink(missing_ok=True)
        except Exception as e:
            await wait.edit_text(f"❌ Debug failed: `{e}`")
        finally:
            await context.close()
            await browser.close()


if __name__ == "__main__":
    log.info("Bot starting…")
    app.run()
# already defined above — just need to add /debug handler
