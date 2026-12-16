"""Rumble upload pipeline stage.

Rumble has no public upload API, so this drives a real Chrome window with
Playwright. Two realities shape the design:

1. **Cloudflare + bot detection.** The bundled Chromium gets flagged; the
   machine's real Chrome (`channel="chrome"`) does not. A saved session
   (`secrets/rumble_cookies.json`, written after the first successful login)
   skips the auth redirect entirely, but a challenge can still appear — so the
   upload page is *polled* instead of awaited, which gives a human time to
   clear whatever Rumble/Cloudflare shows.
2. **Selectors from the live page** (inspected 2026-10-18): `#Filedata` (video
   file), `#customThumb` (thumbnail), `#title`, `#description`, `#tags`,
   `#submitForm` (the "Upload" button). If Rumble redesigns the upload page,
   these are what stop working — re-dump the page and update here.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional

from ..config import get_settings, media_dir
from ..db import Database, get_db, iso
from ..logging_setup import get_logger
from ..policy import check_assets
from .upload import _credits, _description

log = get_logger("pipeline.upload_rumble")

COOKIES_PATH = Path("secrets/rumble_cookies.json")
POLL_SECONDS = 60          # per attempt, enough for one challenge clear
POLL_ATTEMPTS = 3          # headed browsers: a human may need a minute
UPLOAD_TIMEOUT_S = 2400    # hard cap on single-video upload wait (40 min)
STALL_TIMEOUT_S = 180      # fail fast if progress bar does not move for 3 min
MAX_UPLOAD_ATTEMPTS = 2    # retry once in a fresh browser on transient stall
RETRY_DELAY_S = 15


def _format_tags(raw: object) -> str:
    """Normalise stored tags (JSON list or comma string) into a Rumble input string."""
    if not raw:
        return ""
    if isinstance(raw, (list, tuple)):
        return ", ".join(str(t).strip() for t in raw if str(t).strip())
    text = str(raw).strip()
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return ", ".join(str(t).strip() for t in parsed if str(t).strip())
        except Exception:  # noqa: BLE001
            pass
    return text


def _dismiss_overlays(page) -> None:
    """Hide floating third-party widgets (e.g. GrooveHQ chat) that sit over buttons."""
    try:
        page.evaluate(
            """() => {
                for (const el of document.querySelectorAll(
                    '[id^="groove-container"], #groove-iframe-element, iframe[src*="groovehq"]'
                )) {
                    el.style.setProperty('display', 'none', 'important');
                    el.style.setProperty('pointer-events', 'none', 'important');
                }
            }"""
        )
    except Exception:  # noqa: BLE001 - best-effort DOM cleanup
        pass


def _click_resilient(page, selector: str, *, timeout: int = 10000) -> None:
    """Click a button cleanly even if a floating overlay tries to intercept it."""
    _dismiss_overlays(page)
    loc = page.locator(selector).first
    try:
        loc.scroll_into_view_if_needed(timeout=timeout)
    except Exception:  # noqa: BLE001
        pass
    try:
        loc.click(timeout=timeout)
        return
    except Exception as exc:  # noqa: BLE001
        log.warning("standard click on %s failed (%s); retrying with force/JS", selector, exc)
        _dismiss_overlays(page)
    try:
        loc.click(timeout=timeout, force=True)
    except Exception:  # noqa: BLE001
        page.evaluate(
            """sel => {
                const el = document.querySelector(sel);
                if (!el) throw new Error('missing element: ' + sel);
                el.click();
            }""",
            selector,
        )


class RumbleUploader:
    """Upload rendered videos to rumble.com via Playwright + real Chrome."""

    def __init__(self, db: Optional[Database] = None, headless: bool = False):
        self.db = db or get_db()
        self.headless = headless

    def _open_upload_page(self, page):
        """Navigate to the upload page and wait until its file input exists.

        Returns True when the page is usable. Handles login redirects and
        Cloudflare challenges by polling — in a headed browser a human can
        clear them (login once, save cookies, never again).
        """
        get_settings()
        page.goto("https://rumble.com/upload.php", timeout=60000)
        for attempt in range(POLL_ATTEMPTS):
            for _ in range(POLL_SECONDS // 5):
                page.wait_for_timeout(5000)
                try:
                    if page.locator("#Filedata").count() > 0 and "auth." not in page.url \
                            and "moment" not in page.title().lower():
                        return True
                except Exception:  # noqa: BLE001 - mid-navigation DOM access
                    pass
            if self.headless:
                log.warning(
                    "upload page did not appear (%s | %s) — cookies may be "
                    "stale or Cloudflare is blocking headless Chrome; "
                    "re-run with --headed",
                    page.url[:60], page.title()[:40],
                )
                return False
            log.warning(
                "waiting for the upload page… clear the Cloudflare challenge "
                "or log in in the open browser window (attempt %d/%d)",
                attempt + 1, POLL_ATTEMPTS,
            )
        return False

    def upload(self, video_id: str) -> bool:
        """Upload a rendered video to Rumble, retrying once on transient stalls."""
        v = self.db.get_video(video_id)
        if v is None:
            raise ValueError(f"unknown video {video_id}")
        if v["status"] != "rendered":
            raise ValueError(f"video {video_id} not rendered (status={v['status']})")

        if not v["video_path"]:
            raise FileNotFoundError(f"media missing for {video_id}")
        media_path = Path(v["video_path"])
        if not media_path.exists():
            raise FileNotFoundError(f"media missing: {media_path}")

        assets = check_assets(
            image_credits=_credits(v),
            has_thumbnail=bool(v["thumb_path"]),
            has_caption_file=(media_dir() / f"{video_id}.srt").exists(),
        )
        if not assets.ok:
            reason = assets.reason()
            self.db.update_video(video_id, policy_error=reason[:2000])
            raise ValueError(f"policy blocked {video_id}: {reason}")
        for w in assets.warnings:
            log.warning("policy warning for %s: %s", video_id, w)
        self.db.update_video(video_id, policy_error=None)

        last_exc: Optional[Exception] = None
        for attempt in range(1, MAX_UPLOAD_ATTEMPTS + 1):
            try:
                return self._upload_once(video_id, v, media_path)
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt < MAX_UPLOAD_ATTEMPTS:
                    log.warning(
                        "Rumble upload attempt %d/%d failed for %s (%s); retrying in %ds",
                        attempt, MAX_UPLOAD_ATTEMPTS, video_id, exc, RETRY_DELAY_S,
                    )
                    time.sleep(RETRY_DELAY_S)
        assert last_exc is not None
        self.db.set_status(video_id, "rendered", error=str(last_exc)[:300])
        raise last_exc

    def _upload_once(self, video_id: str, v, media_path: Path) -> bool:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(
                    headless=self.headless,
                    channel="chrome",
                    args=["--disable-blink-features=AutomationControlled"],
                )
            except Exception:
                browser = p.chromium.launch(headless=self.headless)
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            if COOKIES_PATH.exists():
                context.add_cookies(json.loads(COOKIES_PATH.read_text()))
            page = context.new_page()

            if not self._open_upload_page(page):
                browser.close()
                raise RuntimeError(
                    f"upload page never became ready (last URL: {page.url})"
                )

            _dismiss_overlays(page)
            log.info("attaching video via the dropzone (real file chooser)…")
            with page.expect_file_chooser() as fc_info:
                page.locator(".upload-video-placeholder").click()
            fc_info.value.set_files(str(media_path))

            # The upload starts on selection; the progress bar hits 100% when
            # Rumble has the whole file. Only after that is step 1 accepted.
            last_width = None
            last_change_at = 0
            for waited in range(0, UPLOAD_TIMEOUT_S, 5):
                try:
                    width = page.eval_on_selector(
                        ".green_percent",
                        "e => e.style.width", strict=False,
                    )
                except Exception:  # noqa: BLE001 - bar may not exist yet
                    width = None
                if width != last_width:
                    last_width = width
                    last_change_at = waited
                if width and str(width).replace("%", "").strip():
                    try:
                        if float(str(width).replace("%", "")) >= 99:
                            log.info("upload 100%% after %ds", waited)
                            break
                    except ValueError:  # noqa: PERF203
                        pass
                if waited - last_change_at >= STALL_TIMEOUT_S:
                    browser.close()
                    raise RuntimeError(
                        f"upload stalled at {width} for {STALL_TIMEOUT_S}s"
                    )
                page.wait_for_timeout(5000)
                if waited and waited % 300 == 0:
                    log.info("still uploading… (%ds, bar=%s)", waited, width)
            else:  # never completed
                browser.close()
                raise RuntimeError("video never finished uploading to Rumble")

            description = _description(v, db=self.db, settings=get_settings())
            if page.locator("#title").count():
                page.fill("#title", v["title"] or "Untitled")
            try:
                if description and page.locator("#description").count():
                    page.fill("#description", description)
            except Exception:  # noqa: BLE001 - description is optional
                log.warning("could not fill description")
            tags_str = _format_tags(v["tags"])
            try:
                if tags_str and page.locator("#tags").count():
                    page.fill("#tags", tags_str)
            except Exception:  # noqa: BLE001 - tags are optional
                log.warning("could not fill tags")

            # Attach the rendered custom thumbnail so Rumble does not fall back
            # to a random auto-extracted frame.
            thumb_raw = v["thumb_path"]
            if thumb_raw:
                thumb_path = Path(thumb_raw)
                if thumb_path.exists() and page.locator("#customThumb").count():
                    try:
                        page.set_input_files("#customThumb", str(thumb_path))
                        log.info("custom thumbnail attached: %s", thumb_path.name)
                    except Exception:  # noqa: BLE001 - thumb is optional
                        log.warning("could not attach custom thumbnail %s", thumb_path)

            # Primary + secondary category — Rumble refuses the form without
            # at least the primary one ("Please select at least one category").
            # The widget is a search-as-you-type dropdown, not a native select,
            # and "Education" only exists under secondary-category (primary uses
            # e.g. "News", "Health & Science", "Entertainment").
            primary = os.getenv("RUMBLE_PRIMARY_CATEGORY", "News")
            secondary = os.getenv("RUMBLE_SECONDARY_CATEGORY", "Documentary")
            for name, label in (("primary-category", primary),
                                ("secondary-category", secondary)):
                if not label:
                    continue
                try:
                    container = page.locator(f'.select-container:has(input[name="{name}"])')
                    box = container.locator(f'input[name="{name}"]')
                    box.click()
                    # this widget filters as the user TYPES — fill() sets the
                    # value without firing the key events, so type it out
                    box.press_sequentially(label, delay=40)
                    container.locator(
                        f'.select-option[data-label="{label}"]').first.click(
                        timeout=5000)
                    log.info("category %s: %s", name.split("-")[0], label)
                except Exception:  # noqa: BLE001 - not fatal; errors surface later
                    log.warning("could not set %s category '%s'", name, label)

            # visibility; Rumble defaults to Public
            vis = (os.getenv("RUMBLE_VISIBILITY") or "public").lower()
            radios = {"public": 0, "unlisted": 1, "private": 2, "scheduled": 3}
            if vis in radios:
                try:
                    page.locator("input[type=radio][name=visibility]").nth(
                        radios[vis]
                    ).check(timeout=5000)
                    log.info("visibility: %s", vis)
                except Exception:  # noqa: BLE001 - keep Rumble's default
                    log.warning("could not set visibility %s — leaving default", vis)

            if os.getenv("RUMBLE_SEND_PUSH", "1") == "1" and page.locator("#sendPush").count():
                try:
                    page.eval_on_selector("#sendPush", "e => { if (!e.checked) e.click(); }")
                    log.info("follower push notification enabled")
                except Exception:  # noqa: BLE001
                    log.warning("could not tick #sendPush")

            auto = os.getenv("RUMBLE_AUTO_PUBLISH", "1") == "1"

            log.info("clicking Upload (step 1)…")
            _click_resilient(page, "#submitForm", timeout=10000)

            # step 2 (categories/licence) appears after a valid step 1
            step2_ok = False
            for _ in range(24):  # 2 min
                page.wait_for_timeout(5000)
                try:
                    if page.locator(".upload-form-step2").is_visible():
                        step2_ok = True
                        break
                except Exception:  # noqa: BLE001
                    pass
            errs = page.eval_on_selector_all(
                ".error",
                "els => els.filter(e => (e.innerText||'').trim()).map(e =>"
                " (e.id||'?') + ': ' + e.innerText.trim())",
            )
            page.screenshot(path="/tmp/rumble_after_submit.png", full_page=True)
            if errs:
                log.warning("step-1 errors: %s", errs)
            if not step2_ok:
                # bail with page dump; video stays on Rumble's servers but
                # unsubmitted, and the video keeps its rendered status here
                Path("/tmp/rumble_stuck.html").write_text(page.content())
                browser.close()
                raise RuntimeError(f"step 1 failed validation: {errs}")

            log.info("step 2 visible — completing form…")
            if auto:
                try:
                    page.screenshot(path="/tmp/rumble_step2.png", full_page=True)
                    Path("/tmp/rumble_step2.html").write_text(page.content())

                    # The step-2 view collapses the details into an accordion;
                    # title/description/tags/categories/channel all live there.
                    try:
                        page.locator(
                            ".video-more.form-wrap.additional-info .togle-acordion,"
                            " .video-more.form-wrap.additional-info h2",
                        ).first.click(timeout=5000)
                        page.wait_for_timeout(1000)
                        log.info("details accordion expanded")
                    except Exception:  # noqa: BLE001 - maybe already open
                        pass

                    # the step-2 view may have reset the fields; refill
                    try:
                        if page.locator("#title").count() \
                                and not page.input_value("#title"):
                            page.fill("#title", v["title"] or "Untitled")
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        if description and page.locator("#description").count() \
                                and not page.input_value("#description"):
                            page.fill("#description", description)
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        if tags_str and page.locator("#tags").count() \
                                and not page.input_value("#tags"):
                            page.fill("#tags", tags_str)
                    except Exception:  # noqa: BLE001
                        pass

                    # upload target: pick the labelled channel, not the
                    # "User Profile" that Rumble ticks by default — via JS
                    # because Playwright's actionability checks flake here
                    # (the form re-renders while the video is processed)
                    want = os.getenv("RUMBLE_CHANNEL") or "Indian History Facts"
                    picked = page.evaluate(
                        """label => {
                            const labels = [...document.querySelectorAll('#channelId label, fieldset#channelId label')];
                            const hit = labels.find(l => l.innerText.trim().toLowerCase().includes(label.toLowerCase()));
                            if (!hit) return null;
                            const input = document.getElementById(hit.getAttribute('for'));
                            if (!input || input.disabled) return null;
                            if (!input.checked) input.click();
                            return input.id + '=' + input.value;
                        }""", want)
                    if picked:
                        log.info("upload target: %s (%s)", want, picked)
                    else:
                        log.warning(
                            "channel '%s' not found — video goes to the "
                            "user profile", want)

                    # consent checkboxes — via JS as well; Playwright's check()
                    # times out when the page re-renders mid-action
                    for box_id in ("#crights", "#cterms"):
                        try:
                            page.eval_on_selector(
                                box_id,
                                "e => { if (!e.checked) e.click(); return e.checked }")
                        except Exception:  # noqa: BLE001
                            log.warning("could not tick %s", box_id)

                    _click_resilient(page, "#submitForm2", timeout=10000)
                    page.wait_for_timeout(20000)
                    errs2 = page.eval_on_selector_all(
                        ".error",
                        "els => els.filter(e => (e.innerText||'').trim()).map(e =>"
                        " (e.id||'?') + ': ' + e.innerText.trim())",
                    )
                    page.screenshot(path="/tmp/rumble_final.png", full_page=True)
                    if errs2:
                        msg = "rumble step-2: " + "; ".join(errs2)
                        log.warning("submit errors: %s", errs2)
                        self.db.set_status(video_id, "rendered", error=msg)
                        raise RuntimeError(msg)
                    log.info("final submit done — video is going live")
                    # Stamp the live moment: the catch-up guard counts
                    # shipped-by-Rumble runs through published_at.
                    self.db.set_status(
                        video_id, "published", error=None,
                        published_at=iso(),
                    )
                except Exception as exc:  # noqa: BLE001
                    log.warning("auto-publish failed: %s", exc)
                    COOKIES_PATH.parent.mkdir(parents=True, exist_ok=True)
                    COOKIES_PATH.write_text(json.dumps(context.cookies(), indent=2))
                    browser.close()
                    raise
            else:
                log.info("auto-publish off — finishing the second form manually")

            # persist the session so future uploads skip login + challenge
            COOKIES_PATH.parent.mkdir(parents=True, exist_ok=True)
            COOKIES_PATH.write_text(json.dumps(context.cookies(), indent=2))

            browser.close()
            return True
