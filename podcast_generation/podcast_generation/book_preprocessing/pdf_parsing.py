import json
import os
from pathlib import Path
from typing import Literal

from datalab_sdk import AsyncDatalabClient, ConvertOptions


async def parse_pdf(book_path: str, output_path: str, parse_mode: Literal["fast", "balanced"] = "fast", *, with_bookmark: bool = False, disable_img_extraction: bool = True):
    api_key = os.environ.get("DATALAB_API_KEY", "")
    async with AsyncDatalabClient(api_key=api_key) as client:
        options = ConvertOptions(
            output_format="markdown",
            mode=parse_mode,
            paginate=True,
            extras="extract_bookmarks" if with_bookmark else None,
            disable_image_extraction=disable_img_extraction
        )
        result = await client.convert(book_path, options=options)
        meta = result.metadata or {}
        toc: list = meta.get("pdf_bookmarks", [])
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(result.markdown)
    if result.metadata:
        Path(output_path).with_suffix(".metadata.json").write_text(
            json.dumps(toc, indent=2), encoding="utf-8"
        )
