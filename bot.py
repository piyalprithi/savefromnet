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
    """OCR-solve the savefrom captcha if it appears."""
    try:
        import io
        import pytesseract
        from PIL import Image, ImageFilter

        # Find captcha image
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

        # Find captcha input
        cap_input = None
        for sel in ["input[type='text']:not(#sf_url)", "#sf_indicator_box input",
                    ".downloader-2 input[type='text']"]:
            el = page.locator(sel).first
            if await el.is_visible():
                cap_input = el
                break

        if not cap_input:
            return False

        await cap_input.fill(text)
        await page.wait_for_timeout(300)

        # Submit
        for sel in ["button[type='submit']", "button.submit", "button"]:
            el = page.locator(sel).first
            if await el.is_visible():
                await el.click()
                break
        else:
            await cap_input.press("Enter")

        await page.wait_for_timeout(2000)
        log.info("Captcha submitted")
        return True

    except Exception as e:
        log.error(f"Captcha error: {e}")
        return False


async def download_with_savefrom(video_url: str, status_msg: Message) -> Path | None:
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=BROWSER_ARGS)
        context = await browser.new_context(**CTX_KWARGS)
        page    = await context.new_page()

        try:
            await status_msg.edit_text(f"🌐 Opening savefrom.net…\n🔗 `{video_url}`")
            await page.goto(SAVEFROM_URL, wait_until="domcontentloaded", timeout=30_000)
            await page.wait_for_timeout(2000)

            # Check US block
            body = await page.inner_text("body")
            if "Discontinuation of Service" in body:
                await status_msg.edit_text("❌ savefrom.net blocked this server's IP.")
                return None

            # Fill URL
            inp = page.locator("input#sf_url")
            await inp.wait_for(state="visible", timeout=10_000)
            await inp.fill(video_url)
            await page.click("button#sf_submit")
            await status_msg.edit_text(f"⏳ Processing…\n🔗 `{video_url}`")
            await page.wait_for_timeout(3000)

            # Handle captcha loop
            for cap_try in range(3):
                dl_visible = await page.locator("a.link.link-download").first.is_visible()
                if dl_visible:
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
                        ss = DOWNLOAD_DIR / "captcha.png"
                        await page.screenshot(path=str(ss))
                        await status_msg.reply_photo(
                            photo=str(ss),
                            caption="⚠️ Could not solve captcha automatically."
                        )
                        ss.unlink(missing_ok=True)
                        return None
                    await page.wait_for_timeout(3000)
                else:
                    await page.wait_for_timeout(2000)

            # Wait for download button
            dl_btn = page.locator("a.link.link-download").first
            await dl_btn.wait_for(state="visible", timeout=60_000)
            await status_msg.edit_text("⬇️ Downloading file…")

            async with page.expect_download(timeout=120_000) as dl_info:
                await dl_btn.click()

            dl = await dl_info.value
            name = dl.suggested_filename or "video.mp4"
            save_path = DOWNLOAD_DIR / name
            await dl.save_as(str(save_path))
            log.info(f"Saved: {save_path}")
            return save_path

        except Exception as e:
            log.error(f"Download error: {e}")
            try:
                ss = DOWNLOAD_DIR / "error.png"
                await page.screenshot(path=str(ss))
                await status_msg.reply_photo(photo=str(ss), caption=f"❌ `{e}`")
                ss.unlink(missing_ok=True)
            except Exception:
                pass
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
            log.error(e)
            await status.edit_text(f"❌ `{e}`")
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
    await m.reply("📋\n" + "\n".join(f"{i+1}. `{u}`" for i,(_, u) in enumerate(queue)))

@app.on_message(filters.command("cancel"))
async def cmd_cancel(_, m: Message):
    for item in list(queue):
        if item[0].from_user.id == m.from_user.id:
            queue.remove(item); return await m.reply("🗑 Removed.")
    await m.reply("Nothing to cancel.")

@app.on_message(filters.text & ~filters.command(["start", "queue", "cancel"]))
async def handle_url(_, m: Message):
    if not is_allowed(m.from_user.id): return await m.reply("⛔")
    url = m.text.strip()
    if not url.startswith("http"): return await m.reply("⚠️ Send a valid URL.")
    queue.append((m, url))
    await m.reply(f"✅ Queued #{len(queue)}\n🔗 `{url}`")
    asyncio.create_task(process_queue())


if __name__ == "__main__":
    log.info("Bot starting…")
    app.run()
