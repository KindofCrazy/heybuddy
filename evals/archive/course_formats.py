"""Real OCR and offline DOCX smoke for the additional course formats."""

import argparse
import asyncio
from pathlib import Path
from zipfile import ZipFile

from live_provider import MODEL, open_live
from PIL import Image, ImageDraw, ImageFont

from personal_agent.archive.catalog import Catalog
from personal_agent.archive.retrieval import search
from personal_agent.archive.service import Archive
from personal_agent.evaluation.heybuddy_bench.experiment import write_json


async def run(args) -> int:
    async with open_live(args.root, args.config_dir) as (model, budget):
        output = args.root / "format-check"
        await asyncio.to_thread(output.mkdir)
        catalog = Catalog(output / "catalog")
        catalog.initialize()
        scan = output / "scanned-note.pdf"
        img = Image.new("RGB", (880, 480), "#ffffff")
        draw = ImageDraw.Draw(img)
        font = ImageFont.load_default(size=38)
        draw.text((64, 82), "FERN LANTERN EXHIBITION", font=font, fill="#293033")
        draw.text(
            (64, 172), "The object on display is a silver compass.", font=font, fill="#111111"
        )
        img.save(scan, "PDF")
        imported, _ = await Archive(catalog, model).ingest(scan)
        matches = search(catalog, "silver compass")
        segment = matches[0].evidence[0].segment if matches else None
        ocr_ok = (
            segment is not None
            and segment.source == "ocr_text"
            and segment.page == 1
            and "silver compass" in segment.text.casefold()
            and matches[0].evidence[0].asset.id == imported.id
        )

        docx = output / "anouncement.docx"
        with ZipFile(docx, "w") as archive:
            archive.writestr(
                "word/document.xml",
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                "<w:body><w:p><w:r><w:t>The pocket sundial goes into the blue drawer.</w:t>"
                "</w:r></w:p></w:body></w:document>",
            )
        word, _ = await Archive(catalog).ingest(docx)
        hits = search(catalog, "pocket sundial")
        docx_ok = bool(hits and hits[0].evidence[0].asset.id == word.id)

        report = {
            "model": MODEL,
            "live_ocr_pdf_page": 1 if ocr_ok else None,
            "ocr_ok": ocr_ok,
            "offline_docx_ok": docx_ok,
            "usage": budget.state(),
        }
        write_json(output / "report.json", report)
        print(
            f"format_check ocr_pdf_page={report['live_ocr_pdf_page']} docx={docx_ok} "
            f"requests={budget.requests}",
            flush=True,
        )
        return 0 if ocr_ok and docx_ok else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--config-dir", type=Path, required=True)
    parser.add_argument("--live", action="store_true", required=True)
    raise SystemExit(asyncio.run(run(parser.parse_args())))


if __name__ == "__main__":
    main()
