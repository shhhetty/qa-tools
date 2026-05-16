"""
Redirect / URL health check.

Two modes:

1. SF mode (default, recommended) — drops URLs into the screamingfrog-automation
   input folder and polls for the response_codes_all.csv that the watcher's
   run_crawl.sh produces. Uses the real Screaming Frog crawler with browser
   emulation, so bot-blocked sites (Akamai "Access Denied" pages, JS redirects,
   soft 404s with meta refresh) get flagged correctly.

2. Quick mode — in-process urllib GETs with redirect-following.
   Fast but misses anything behind bot detection.

A URL is flagged as "redirecting" if:
- SF reports a non-empty "Redirect URL", OR
- HTTP status is in {301, 302, 303, 307, 308}, OR
- final_url differs from the input URL.
"""
from __future__ import annotations

import csv
import os
import random
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

# Quick-mode politeness defaults. Chosen to keep per-host request rate
# low enough that most retailers won't throttle or block us.
QUICK_BATCH_SIZE = 25
QUICK_CONCURRENCY = 20
QUICK_INTER_BATCH_SLEEP_MIN = 2.0
QUICK_INTER_BATCH_SLEEP_MAX = 4.0
QUICK_PER_REQUEST_JITTER_MAX = 0.3

SF_BASE = Path("/Users/satvikshetty/screamingfrog-automation")
SF_INPUT_DIR = SF_BASE / "input"
SF_OUTPUT_DIR = SF_BASE / "output"
SF_ARCHIVE_DIR = SF_BASE / "archive"

_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_QUICK_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


# --------------------------------------------------------------------------
# Quick urllib-based mode (fallback)
# --------------------------------------------------------------------------

def _check_one_quick(url: str, timeout_secs: int = 12, jitter_max: float = QUICK_PER_REQUEST_JITTER_MAX) -> dict:
    # Small per-request jitter so N concurrent workers don't hit in lockstep.
    if jitter_max > 0:
        time.sleep(random.uniform(0, jitter_max))
    req = Request(
        url,
        headers={
            "User-Agent": _QUICK_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    start = time.time()

    status = 0
    final_url = url
    error = ""
    try:
        with urlopen(req, timeout=timeout_secs) as response:
            status = int(response.getcode() or 0)
            final_url = response.geturl() or url
            if status >= 400:
                error = f"HTTP {status}"
    except HTTPError as e:
        status = int(e.code or 0)
        final_url = e.geturl() or url
        error = f"HTTPError: {status}"
    except URLError as e:
        reason = getattr(e, "reason", e)
        error = f"URLError: {reason}"
    except Exception as e:
        error = f"{type(e).__name__}: {e}"

    response_time_ms = int((time.time() - start) * 1000)
    redirected = (final_url and final_url != url) or status in _REDIRECT_STATUSES
    is_ok = (200 <= status < 300) and not redirected and not error
    return {
        "url": url,
        "http_status": status,
        "final_url": final_url,
        "response_time_ms": response_time_ms,
        "redirected": bool(redirected),
        "error_message": error,
        "is_ok": bool(is_ok),
        "mode": "quick",
    }


def check_urls_quick(
    urls: list[str],
    timeout_secs: int = 12,
    concurrency: int = QUICK_CONCURRENCY,
    batch_size: int = QUICK_BATCH_SIZE,
    inter_batch_sleep: tuple[float, float] = (QUICK_INTER_BATCH_SLEEP_MIN, QUICK_INTER_BATCH_SLEEP_MAX),
    per_request_jitter: float = QUICK_PER_REQUEST_JITTER_MAX,
    progress_cb: Callable[[int, int], None] | None = None,
) -> list[dict]:
    """
    Polite urllib-based parallel check.

    URLs are processed in fixed-size batches with a short random sleep between
    batches so we don't flood the origin. Within a batch, `concurrency` workers
    fire in parallel with small per-request jitter.

    Defaults (batch=25, concurrency=5, sleep=2-4s, jitter<=0.3s) give roughly
    ~8 requests/sec sustained — low enough to not trigger most rate limits.
    """
    if not urls:
        return []

    total = len(urls)
    results: list[dict | None] = [None] * total
    done = 0
    concurrency = max(1, concurrency)
    batch_size = max(1, batch_size)
    sleep_lo, sleep_hi = inter_batch_sleep
    sleep_lo = max(0.0, sleep_lo)
    sleep_hi = max(sleep_lo, sleep_hi)

    def _record_exception(idx: int, exc: Exception) -> None:
        results[idx] = {
            "url": urls[idx],
            "http_status": 0,
            "final_url": urls[idx],
            "response_time_ms": 0,
            "redirected": False,
            "error_message": f"{type(exc).__name__}: {exc}",
            "is_ok": False,
            "mode": "quick",
        }

    for batch_start in range(0, total, batch_size):
        batch_end = min(batch_start + batch_size, total)
        batch_indices = list(range(batch_start, batch_end))
        with ThreadPoolExecutor(max_workers=min(concurrency, len(batch_indices))) as ex:
            futures = {
                ex.submit(_check_one_quick, urls[i], timeout_secs, per_request_jitter): i
                for i in batch_indices
            }
            for fut in as_completed(futures):
                idx = futures[fut]
                try:
                    results[idx] = fut.result()
                except Exception as e:
                    _record_exception(idx, e)
                done += 1
                if progress_cb is not None:
                    try:
                        progress_cb(done, total)
                    except Exception:
                        pass
        if batch_end < total and sleep_hi > 0:
            time.sleep(random.uniform(sleep_lo, sleep_hi))

    return [r for r in results if r is not None]


# --------------------------------------------------------------------------
# Screaming Frog mode (via the watcher drop/output poll)
# --------------------------------------------------------------------------

def sf_pipeline_available() -> tuple[bool, str]:
    """Check the screamingfrog-automation folder exists and the watcher is running."""
    if not SF_INPUT_DIR.exists():
        return False, f"Input folder missing: {SF_INPUT_DIR}"
    if not SF_OUTPUT_DIR.exists():
        return False, f"Output folder missing: {SF_OUTPUT_DIR}"
    try:
        import subprocess
        out = subprocess.check_output(["pgrep", "-fl", "watcher.sh"], text=True, stderr=subprocess.DEVNULL)
        if not out.strip():
            return False, "watcher.sh process not found — start it with: bash scripts/watcher.sh"
    except subprocess.CalledProcessError:
        return False, "watcher.sh process not found — start it with: bash scripts/watcher.sh"
    except Exception:
        pass  # pgrep missing — assume watcher is fine
    return True, ""


def _find_sf_output(batch_basename: str) -> Path | None:
    """Return output dir matching <basename>_<timestamp> that contains response_codes_all.csv."""
    for p in SF_OUTPUT_DIR.glob(f"{batch_basename}_*"):
        if p.is_dir() and (p / "response_codes_all.csv").exists():
            if (p / "response_codes_all.csv").stat().st_size > 0:
                return p
    return None


def _parse_sf_response_csv(csv_path: Path, urls_in_order: list[str]) -> list[dict]:
    """Parse SF response_codes_all.csv and return one result per input URL (preserves order)."""
    by_url: dict[str, dict] = {}
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            addr = (row.get("Address") or "").strip()
            if not addr:
                continue
            try:
                status = int(float(row.get("Status Code") or 0))
            except (TypeError, ValueError):
                status = 0
            redirect_url = (row.get("Redirect URL") or "").strip()
            redirect_type = (row.get("Redirect Type") or "").strip()
            status_label = (row.get("Status") or "").strip()
            try:
                resp_ms = int(float(row.get("Response Time") or 0) * 1000)
            except (TypeError, ValueError):
                resp_ms = 0

            redirected = bool(redirect_url) or status in _REDIRECT_STATUSES
            final_url = redirect_url if redirect_url else addr
            error_msg = "" if 200 <= status < 400 else status_label
            is_ok = (200 <= status < 300) and not redirected
            by_url[addr] = {
                "url": addr,
                "http_status": status,
                "final_url": final_url,
                "response_time_ms": resp_ms,
                "redirected": redirected,
                "error_message": error_msg,
                "is_ok": is_ok,
                "redirect_type": redirect_type,
                "mode": "sf",
            }

    results: list[dict] = []
    for u in urls_in_order:
        if u in by_url:
            results.append(by_url[u])
        else:
            results.append({
                "url": u,
                "http_status": 0,
                "final_url": u,
                "response_time_ms": 0,
                "redirected": False,
                "error_message": "URL not present in SF output (possibly filtered or failed)",
                "is_ok": False,
                "mode": "sf",
            })
    return results


def check_urls_sf(
    urls: list[str],
    timeout_secs: int = 600,
    poll_interval_secs: float = 3.0,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> list[dict]:
    """
    Submit URLs to the screamingfrog-automation watcher and poll for results.

    Requires: scripts/watcher.sh running (uses fswatch on input/).
    Returns one result dict per input URL in the same order.
    """
    if not urls:
        return []

    available, reason = sf_pipeline_available()
    if not available:
        raise RuntimeError(f"Screaming Frog pipeline unavailable: {reason}")

    batch_id = f"fsv_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{os.getpid()}"
    input_file = SF_INPUT_DIR / f"{batch_id}.txt"
    SF_INPUT_DIR.mkdir(parents=True, exist_ok=True)
    input_file.write_text("\n".join(urls) + "\n", encoding="utf-8")

    if progress_cb is not None:
        progress_cb(0, len(urls), f"Submitted {len(urls)} URLs to Screaming Frog. Waiting for crawl...")

    deadline = time.time() + timeout_secs
    output_dir: Path | None = None
    last_status = ""
    while time.time() < deadline:
        output_dir = _find_sf_output(batch_id)
        if output_dir is not None:
            break
        elapsed = int(time.time() - (deadline - timeout_secs))
        archived = not input_file.exists()
        status = (
            f"Crawling... ({elapsed}s elapsed)"
            if not archived
            else f"Crawl running... ({elapsed}s elapsed, input archived)"
        )
        if status != last_status and progress_cb is not None:
            progress_cb(0, len(urls), status)
            last_status = status
        time.sleep(poll_interval_secs)

    if output_dir is None:
        raise TimeoutError(
            f"Screaming Frog did not produce output for batch '{batch_id}' within {timeout_secs}s. "
            "Check screamingfrog-automation/logs/ for the latest run log."
        )

    if progress_cb is not None:
        progress_cb(len(urls), len(urls), f"Parsing SF output from {output_dir.name}...")

    return _parse_sf_response_csv(output_dir / "response_codes_all.csv", urls)


# --------------------------------------------------------------------------
# Unified entrypoint
# --------------------------------------------------------------------------

def check_urls(
    urls: list[str],
    mode: str = "sf",
    timeout_secs: int | None = None,
    concurrency: int = QUICK_CONCURRENCY,
    progress_cb: Callable | None = None,
) -> list[dict]:
    """
    Dispatch to SF or quick mode.

    mode="sf":    use Screaming Frog pipeline (accurate, slow, needs watcher running).
    mode="quick": use urllib (fast, can miss bot-blocked URLs).
    """
    if mode == "sf":
        return check_urls_sf(
            urls,
            timeout_secs=timeout_secs if timeout_secs is not None else 600,
            progress_cb=progress_cb,
        )
    if mode == "quick":
        return check_urls_quick(
            urls,
            timeout_secs=timeout_secs if timeout_secs is not None else 12,
            concurrency=concurrency,
            progress_cb=progress_cb,
        )
    raise ValueError(f"Unknown redirect-check mode: {mode!r}. Use 'sf' or 'quick'.")
