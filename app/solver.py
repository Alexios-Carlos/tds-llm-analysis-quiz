import time
import json
import tempfile
import base64
import re
from urllib.parse import urljoin

from playwright.sync_api import sync_playwright
import httpx
import pandas as pd
import pdfplumber
from bs4 import BeautifulSoup

from app.logger import get_logger
from app.config import settings

logger = get_logger("solver")

# 3-minute deadline
MAX_TIME = 180  # seconds


# ---------- Helper functions ----------

def extract_submit_url(html: str, text: str) -> str:
    """
    Find submit URL automatically from quiz page.
    Looks for .../submit in HTML/text, then in <form action>.
    """
    reg = re.search(r"https?://[^\s\"']+/submit[^\s\"']*", html)
    if reg:
        return reg.group(0)

    reg = re.search(r"https?://[^\s\"']+/submit[^\s\"']*", text)
    if reg:
        return reg.group(0)

    soup = BeautifulSoup(html, "html.parser")
    form = soup.find("form")
    if form and form.get("action") and form.get("action").startswith("http"):
        return form.get("action")

    raise ValueError("Submit URL not found")


def decode_inline_base64(html: str) -> bytes | None:
    """
    If the page contains atob(`base64...`), return the decoded bytes.
    """
    match = re.search(r"atob\(`([^`]+)`\)", html)
    if not match:
        return None
    try:
        return base64.b64decode(match.group(1))
    except Exception:
        return None


def compute_from_json_payload(json_text: str):
    """
    Parse decoded JSON from base64 payload.
    Supports: { "url": "...", "page": X, "column": "value" }
    """
    try:
        data = json.loads(json_text)
    except Exception:
        return None

    # Direct answer case
    if "answer" in data:
        return data["answer"]

    # File-based answer
    file_url = data.get("url")
    if not file_url:
        return None

    # NEW — support page num & column name (required for demo quiz)
    column_name = data.get("column", "value")
    page_num = data.get("page", 2)  # default page 2 if missing

    return handle_file(file_url, column_name=column_name, page_num=page_num)


def try_html_table(html: str):
    """
    Robust table parser:
    - works even when the table has no header
    - sums the last numeric column if no header is found
    """
    try:
        tables = pd.read_html(html)
    except Exception:
        return None

    if not tables:
        return None

    df = max(tables, key=lambda d: d.size)

    # If "value" exists — standard case
    if "value" in df.columns:
        return float(pd.to_numeric(df["value"], errors="coerce").sum())

    # If no header — promote first row to header
    if df.columns.to_list() == list(range(len(df.columns))):
        df.columns = df.iloc[0]
        df = df[1:]

    # Now use last numeric column
    numeric_cols = df.select_dtypes(include="number").columns
    if len(numeric_cols) > 0:
        return float(pd.to_numeric(df[numeric_cols[-1]], errors="coerce").sum())

    return None


def extract_file_link(html: str, text: str) -> str | None:
    """
    Try to find a PDF/CSV URL in the text or HTML links.
    """
    m = re.search(r'https?://\S+\.(pdf|csv)', text, re.I)
    if m:
        return m.group(0)

    soup = BeautifulSoup(html, "html.parser")
    for a in soup.find_all("a", href=True):
        href = a.get("href")
        if re.match(r'^https?://.*\.(pdf|csv)$', href or "", flags=re.I):
            return href
    return None


def handle_file(link: str, column_name="value", page_num=2):
    try:
        with httpx.Client(timeout=60) as client:
            r = client.get(link)
            r.raise_for_status()
            content = r.content
    except Exception:
        return None

    import io

    # CSV support
    try:
        df = pd.read_csv(io.BytesIO(content))
        if column_name in df.columns:
            return float(pd.to_numeric(df[column_name], errors="coerce").sum())
    except Exception:
        pass

    # PDF support
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as f:
            f.write(content)
            f.flush()
            with pdfplumber.open(f.name) as pdf:
                idx = max(0, min(len(pdf.pages) - 1, page_num - 1))
                page = pdf.pages[idx]
                tables = page.extract_tables()
                for t in tables:
                    df = pd.DataFrame(t[1:], columns=t[0])
                    if column_name in df.columns:
                        nums = pd.to_numeric(df[column_name], errors="coerce")
                        return float(nums.sum())
    except Exception:
        pass

    return None


def compute_answer(html: str, text: str, base_url: str):
    """
    Extracts the answer from HTML & visible text using layered heuristics.
    Smart enough to handle demo-style quizzes.
    """

    # 1) base64-encoded payloads (atob + raw Base64 block)
    decoded = decode_inline_base64(html)
    if decoded:
        try:
            decoded_text = decoded.decode("utf-8", errors="ignore")
            m = re.search(r"\{.*\}", decoded_text, re.S)
            if m:
                ans = compute_from_json_payload(m.group(0))
                if ans is not None:
                    return ans
        except Exception:
            pass

    # NEW — detect raw Base64 blobs (no atob())
    raw_b64 = re.findall(r"[A-Za-z0-9+/=]{200,}", html)  # long Base64 blocks only
    for block in raw_b64:
        try:
            text64 = base64.b64decode(block).decode("utf-8", errors="ignore")
            link = extract_file_link(text64, text64)
            if link:
                return handle_file(link)
            m2 = re.search(r"\{.*\}", text64, re.S)
            if m2:
                ans2 = compute_from_json_payload(m2.group(0))
                if ans2 is not None:
                    return ans2
        except Exception:
            continue

    # 2) HTML tables on the page
    ans = try_html_table(html)
    if ans is not None:
        return ans

    # 3) Explicit PDF/CSV link in visible text
    link_match = re.search(r'https?://\S+\.(pdf|csv)', text, re.I)
    if link_match:
        return handle_file(link_match.group(0))

    # 4) PDF/CSV link in HTML <a> tags
    file_link = extract_file_link(html, text)
    if file_link:
        return handle_file(file_link)

    # 5) Instructions like: "sum of the value column on page 2"
    m = re.search(r'sum of the ["\']?(\w+)["\']? column.*page (\d+)', text, re.I)
    if m:
        col, page = m.group(1), int(m.group(2))
        link = extract_file_link(html, text)
        if link:
            return handle_file(link, column_name=col, page_num=page)

    # ---- NEW BLOCK: extract numbers from DIV-based layout ----
    soup = BeautifulSoup(html, "html.parser")
    cells = soup.find_all(["div", "span", "td"])
    nums = []

    for c in cells:
        txt = c.get_text(strip=True).replace(",", "")
        if re.fullmatch(r"-?\d+(\.\d+)?", txt):
            nums.append(float(txt))

    if len(nums) > 0:
        # For grid-style "ID — Value" pairs: take every 2nd number (value column)
        if len(nums) % 2 == 0:
            return float(sum(nums[1::2]))
        else:
            return float(sum(nums))
    # ---- END NEW BLOCK ----

    # 6) Fallback — just number written in text
    reg = re.search(r"(-?\d+(\.\d+)?)", text.replace(",", ""))
    if reg:
        try:
            return float(reg.group(1))
        except Exception:
            pass

    return None


# ---------- Main solver entrypoint ----------

def solve_quiz_task(payload: dict):
    """
    Main background task started by /quiz endpoint.
    Visits quiz URL, computes answer, submits it, and
    follows 'next' URLs until done or timeout.
    """
    start = time.time()
    email = payload["email"]
    secret = payload["secret"]
    url = payload["url"]

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=["--no-sandbox"])
            page = browser.new_page()

            while time.time() - start < MAX_TIME:
                logger.info(f"Opening quiz page: {url}")
                page.goto(url, timeout=45000)
                page.wait_for_load_state("networkidle")
                page.wait_for_timeout(2000)   # allow JS + iframe load

                # =============  READ DOM + IFRAMES CONTENT  ============
                html = page.evaluate("document.documentElement.outerHTML")
                text = page.evaluate("document.body.innerText")

                for frame in page.frames:
                    try:
                        f_html = frame.evaluate("document.documentElement.outerHTML")
                        f_text = frame.evaluate("document.body.innerText")
                        html += "\n" + f_html
                        text += "\n" + f_text
                    except Exception:
                        pass
                # =======================================================

                try:
                    submit_url = extract_submit_url(html, text)
                except Exception as e:
                    logger.error(f"Could not find submit URL: {e}")
                    break

                answer = compute_answer(html, text, url)
                if answer is None:
                    logger.error("No answer determined — stopping")
                    break

                payload_submit = {
                    "email": email,
                    "secret": secret,
                    "url": url,
                    "answer": answer,
                }

                logger.info(f"Submitting answer {answer} to {submit_url}")
                with httpx.Client(timeout=60) as client:
                    try:
                        r = client.post(submit_url, json=payload_submit)
                        r.raise_for_status()
                        try:
                            resp = r.json()
                        except Exception:
                            resp = {"text": r.text}
                        logger.info(f"Submit response: {resp}")
                    except Exception as e:
                        logger.error(f"Submit error: {e}")
                        time.sleep(2)
                        continue

                # If correct & next URL → continue solving
                if isinstance(resp, dict) and resp.get("correct"):
                    next_url = resp.get("url")
                    if next_url:
                        url = next_url
                        logger.info(f"Next quiz found — moving to: {url}")
                        continue
                    else:
                        logger.info("Quiz completed — no next URL")
                        break
                else:
                    logger.info("Answer may be incorrect; retrying once if time permits")
                    time.sleep(1)
                    continue

            browser.close()

    except Exception as e:
        logger.exception(f"Top-level solver error: {e}")
