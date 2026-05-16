"""
Streamlit-free core for fetching product counts from the search API.

`product_counter.py` (the Streamlit tool) and any other caller (e.g. the Final
Sheet Validator) should import from here to share one implementation.
"""
from __future__ import annotations

import asyncio
import json
import random
import time
from typing import Callable, Iterable

import aiohttp
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_random_exponential,
)

HEADERS = {"Content-Type": "application/json"}
REQUEST_TIMEOUT_SECS = 30
MAX_RETRIES = 5
BATCH_SIZE_STANDARD = 1000
BATCH_SIZE_ON_SALE = 500


@retry(
    wait=wait_random_exponential(min=2, max=60),
    stop=stop_after_attempt(MAX_RETRIES),
    retry=retry_if_exception_type((aiohttp.ClientError, asyncio.TimeoutError)),
)
async def _search_query_async(
    keyword: str,
    session: aiohttp.ClientSession,
    base_url: str,
    on_sale_mode: bool,
    remove_unnecessary_fields: bool = True,
) -> int:
    data: dict = {"query": keyword, "size": 300}
    if remove_unnecessary_fields:
        data["include_fields"] = ["ON_SALE"] if on_sale_mode else ["product_id"]

    timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECS)
    async with session.post(base_url, headers=HEADERS, data=json.dumps(data), timeout=timeout) as response:
        response.raise_for_status()
        response_json = await response.json()
        products = response_json.get("products", [])
        count = (
            sum(1 for p in products if p.get("ON_SALE") == ["TRUE"])
            if on_sale_mode
            else len(products)
        )
        if count > 0:
            return count
        if "timed_out_services" in response_json:
            raise asyncio.TimeoutError("API service timed out.")
        if remove_unnecessary_fields:
            return await _search_query_async(keyword, session, base_url, on_sale_mode, False)
        return 0


async def _fetch_one(
    keyword: str,
    session: aiohttp.ClientSession,
    base_url: str,
    on_sale_mode: bool,
    on_error: Callable[[str, Exception], None] | None,
) -> int:
    try:
        return await _search_query_async(keyword, session, base_url, on_sale_mode)
    except Exception as e:
        if on_error is not None:
            try:
                on_error(keyword, e)
            except Exception:
                pass
        return -1


async def fetch_counts_async(
    keywords: list[str],
    base_url: str,
    on_sale_mode: bool = False,
    progress_cb: Callable[[int, int, str], None] | None = None,
    on_error: Callable[[str, Exception], None] | None = None,
    inter_chunk_sleep: bool = True,
) -> list[int]:
    """
    Fetch product counts for a list of keywords. Returns -1 for failed lookups.

    progress_cb(done, total, status_text) is invoked at batch boundaries.
    on_error(keyword, exception) is invoked for each failed keyword.
    """
    if not keywords:
        return []

    chunk_size = BATCH_SIZE_ON_SALE if on_sale_mode else BATCH_SIZE_STANDARD
    total = len(keywords)
    results: list[int] = []

    async with aiohttp.ClientSession() as session:
        for i, start in enumerate(range(0, total, chunk_size)):
            end = min(start + chunk_size, total)
            chunk = keywords[start:end]
            chunk_num = i + 1
            total_chunks = -(total // -chunk_size)

            if progress_cb is not None:
                progress_cb(start, total, f"Processing chunk {chunk_num}/{total_chunks} (rows {start+1}-{end})...")

            tasks = [_fetch_one(kw, session, base_url, on_sale_mode, on_error) for kw in chunk]
            chunk_results = await asyncio.gather(*tasks)
            results.extend(chunk_results)

            if progress_cb is not None:
                progress_cb(end, total, f"Processed chunk {chunk_num}/{total_chunks}")

            if inter_chunk_sleep and end < total:
                time.sleep(random.randint(5, 15))

    return results


def fetch_counts(
    keywords: Iterable[str],
    base_url: str,
    on_sale_mode: bool = False,
    progress_cb: Callable[[int, int, str], None] | None = None,
    on_error: Callable[[str, Exception], None] | None = None,
    inter_chunk_sleep: bool = True,
) -> list[int]:
    """Synchronous wrapper around fetch_counts_async for non-async callers."""
    return asyncio.run(
        fetch_counts_async(
            list(keywords),
            base_url,
            on_sale_mode=on_sale_mode,
            progress_cb=progress_cb,
            on_error=on_error,
            inter_chunk_sleep=inter_chunk_sleep,
        )
    )
