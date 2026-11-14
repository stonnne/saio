"""Optional DeepSeek OCR adapter: PDF -> Markdown, page evidence and figures.

Official contract: https://api-docs.deepseek.com/guides/ocr/
Cloud calls are explicit opt-in. No Files API storage or chat inference is used.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import tempfile
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

import requests

from scholaraio.core.fileio import atomic_write_text, replace_files_with_rollback

if TYPE_CHECKING:
    from scholaraio.core.config import Config

ENDPOINT = "https://api.deepseek.com/v1/tools/ocr"
MAX_BYTES = 100 * 1024 * 1024
_SLOTS = threading.BoundedSemaphore(15)
_REGION = re.compile(r"<｜ref｜>(.*?)<｜/ref｜>\s*<｜box｜>(.*?)<｜/box｜>(.*?)(?=<｜ref｜>|\Z)", re.S)


class DeepSeekOCRError(RuntimeError):
    """An OCR result cannot safely be published as a complete document."""


def recognize_pdf(pdf_path: Path, *, api_key: str, purpose: str, timeout: int = 210) -> dict:
    """Perform one bounded request; do not blindly retry potentially billed work."""
    from scholaraio.services.metrics import get_store

    if not api_key:
        raise DeepSeekOCRError("Set ingest.deepseek_ocr_api_key or DEEPSEEK_API_KEY for deepseek-ocr.")
    if purpose not in {"text_recognition", "rich_layout_recognition"}:
        raise DeepSeekOCRError("Invalid DeepSeek OCR purpose.")
    if pdf_path.stat().st_size > MAX_BYTES:
        raise DeepSeekOCRError("DeepSeek OCR input exceeds 100 MiB; split the PDF first.")
    started = time.monotonic()
    status = "error"
    body: dict = {}
    try:
        with _SLOTS, pdf_path.open("rb") as stream:
            response = requests.post(
                ENDPOINT,
                headers={"Authorization": f"Bearer {api_key}"},
                data={"purpose": purpose},
                files={"file": ("document.pdf", stream, "application/pdf")},
                timeout=(15, timeout),
            )
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict):
            body = {}
            raise DeepSeekOCRError("DeepSeek OCR returned a non-object response.")
        if body.get("error"):
            error = body["error"]
            code = error.get("code", "unknown") if isinstance(error, dict) else "unknown"
            raise DeepSeekOCRError(f"DeepSeek OCR failed ({code}); no Markdown was published.")
        status = "ok"
        return body
    except requests.Timeout as exc:
        raise DeepSeekOCRError(
            "OCR timed out; the remote job may still be billable. Retry explicitly with smaller chunks."
        ) from exc
    finally:
        store = get_store()
        if store:
            store.record(
                "api",
                "deepseek.ocr",
                duration_s=time.monotonic() - started,
                status=status,
                detail={
                    "purpose": purpose,
                    "pages": body.get("page_count", 0),
                    "usage": body.get("usage", {}),
                    "billing_unit": "page",
                },
            )


def validate_pages(body: dict, expected: int) -> list[dict]:
    pages = body.get("pages")
    if not isinstance(pages, list) or body.get("page_count") != expected or len(pages) != expected:
        raise DeepSeekOCRError("OCR page count mismatch; no Markdown was published.")
    for index, page in enumerate(pages):
        if not isinstance(page, dict) or page.get("index") != index or not isinstance(page.get("text"), str):
            raise DeepSeekOCRError("OCR returned missing, duplicate or invalid pages.")
        if page.get("finish_reason") != "stop":
            raise DeepSeekOCRError(
                f"OCR page {index + 1} is incomplete ({page.get('finish_reason')}); use smaller inputs."
            )
    return pages


def parse_regions(text: str) -> list[dict]:
    """Decode normalized boxes; retain all unknown region types as text."""
    regions = []
    for match in _REGION.finditer(text):
        try:
            boxes = json.loads(match[2])
            if not isinstance(boxes, list) or not boxes:
                raise ValueError("missing boxes")
            for box in boxes:
                if len(box) != 4 or not all(
                    isinstance(v, (int, float)) and math.isfinite(v) and 0 <= v <= 1000 for v in box
                ):
                    raise ValueError("invalid box")
                if box[0] >= box[2] or box[1] >= box[3]:
                    raise ValueError("empty box")
        except (ValueError, TypeError) as exc:
            raise DeepSeekOCRError("Invalid OCR region coordinates; inspect the saved raw result.") from exc
        regions.append({"type": match[1].strip(), "boxes": boxes, "text": match[3].strip()})
    if "<｜ref｜>" in text:
        # A partial marker must never silently disappear during conversion.
        remainder = _REGION.sub("", text)
        if remainder.strip() or not regions or any("<｜" in r["text"] for r in regions):
            raise DeepSeekOCRError("Malformed OCR layout markers; inspect the saved raw result.")
    return regions


def _chunks(doc, directory: Path, limit: int):
    """Split on page and size bounds before sending any chunk."""
    start = 0
    while start < len(doc):
        end = min(start + min(max(1, limit), 1000), len(doc))
        while True:
            path = directory / f"pages-{start + 1}-{end}.pdf"
            part = type(doc)()
            try:
                part.insert_pdf(doc, from_page=start, to_page=end - 1)
                part.save(path, garbage=4, deflate=True)
            finally:
                part.close()
            if path.stat().st_size <= MAX_BYTES:
                break
            path.unlink()
            if end - start == 1:
                raise DeepSeekOCRError(f"PDF page {start + 1} exceeds 100 MiB even after compression.")
            end = start + max(1, (end - start) // 2)
        yield start, end, path
        start = end


def convert_pdf(pdf_path: Path, md_path: Path, cfg: Config) -> tuple[bool, str | None]:
    """Convert with local figure crops. Publish Markdown only after full success."""
    try:
        import fitz
    except ImportError:
        return False, "deepseek-ocr needs PyMuPDF for page checks and figures; install scholaraio[pdf]."

    from scholaraio.providers.mineru import _safe_pdf_artifact_stem

    key = cfg.resolved_deepseek_ocr_api_key()
    if not key:
        return False, "Set ingest.deepseek_ocr_api_key or DEEPSEEK_API_KEY for deepseek-ocr."
    # Ingest asset discovery hashes a PDF filename, including its extension.
    stem = _safe_pdf_artifact_stem(md_path.with_suffix(".pdf"))
    image_name = "images" if md_path.name == "paper.md" else f"{stem}_images"
    raw_path = md_path.parent / f"{stem}_deepseek_ocr.json"
    failure_path = md_path.parent / f"{stem}_deepseek_ocr.failed.json" if md_path.exists() else raw_path
    evidence: dict = {"provider": "deepseek-ocr", "purpose": cfg.ingest.deepseek_ocr_purpose, "chunks": []}
    try:
        md_path.parent.mkdir(parents=True, exist_ok=True)
        with fitz.open(pdf_path) as doc, tempfile.TemporaryDirectory(prefix="saio-ocr-", dir=md_path.parent) as tmp:
            if doc.needs_pass or not len(doc):
                raise DeepSeekOCRError("PDF is encrypted or empty; no OCR request was made.")
            with pdf_path.open("rb") as source:
                digest = hashlib.sha256()
                for block in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(block)
            evidence["source_sha256"] = digest.hexdigest()
            evidence["page_count"] = len(doc)
            staging = Path(tmp)
            images = staging / image_name
            images.mkdir()
            parts = []
            for start, end, chunk in _chunks(doc, staging, cfg.ingest.deepseek_ocr_chunk_pages):
                body = recognize_pdf(
                    chunk, api_key=key, purpose=cfg.ingest.deepseek_ocr_purpose, timeout=cfg.ingest.deepseek_ocr_timeout
                )
                evidence["chunks"].append({"start_page": start + 1, "end_page": end, "response": body})
                pages = validate_pages(body, end - start)
                for local, page in enumerate(pages):
                    number = start + local
                    parts.append(f"<!-- page: {number + 1} -->")
                    regions = parse_regions(page["text"])
                    if not regions:
                        parts.append(page["text"].strip())
                        continue
                    for region_index, region in enumerate(regions):
                        text = region["text"]
                        if region["type"] in {"image", "figure"}:
                            for box_index, box in enumerate(region["boxes"]):
                                rect = doc[number].rect
                                clip = fitz.Rect(
                                    rect.x0 + box[0] * rect.width / 1000,
                                    rect.y0 + box[1] * rect.height / 1000,
                                    rect.x0 + box[2] * rect.width / 1000,
                                    rect.y0 + box[3] * rect.height / 1000,
                                )
                                name = (
                                    f"deepseek-{digest.hexdigest()[:12]}-p{number + 1}-{region_index}-{box_index}.png"
                                )
                                doc[number].get_pixmap(clip=clip, matrix=fitz.Matrix(2, 2)).save(images / name)
                                parts.append(f"![Page {number + 1}, region {region_index + 1}]({image_name}/{name})")
                        if text:
                            prefix = {"title": "# ", "sub_title": "## "}.get(region["type"], "")
                            if prefix:
                                text = re.sub(r"^#{1,6}\s+", "", text)
                            parts.append(prefix + text)
            if not any(p.strip() and not p.startswith("<!-- page:") for p in parts):
                raise DeepSeekOCRError("OCR produced no document content.")
            # Stage all writes before replacing any published file. Markdown is
            # promoted last; publication errors restore prior evidence and crops.
            staged_raw = staging / raw_path.name
            staged_md = staging / md_path.name
            atomic_write_text(staged_raw, json.dumps(evidence, ensure_ascii=False, indent=2) + "\n")
            atomic_write_text(staged_md, "\n\n".join(parts).rstrip() + "\n")
            target = md_path.parent / image_name
            replacements = [(asset, target / asset.name) for asset in sorted(images.iterdir())]
            if replacements:
                target.mkdir(exist_ok=True)
            replacements.extend([(staged_raw, raw_path), (staged_md, md_path)])
            replace_files_with_rollback(replacements, backup_dir=staging / "previous")
        return True, None
    except (DeepSeekOCRError, requests.RequestException, ValueError, OSError) as exc:
        # Failed replacements must not overwrite evidence for an existing paper.
        if evidence["chunks"]:
            with suppress(OSError):
                atomic_write_text(failure_path, json.dumps(evidence, ensure_ascii=False, indent=2) + "\n")
        return False, str(exc).replace(key, "[REDACTED]")
