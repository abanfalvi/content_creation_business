"""Renders an SVG to a PNG, for the diagram creator to check its work and for the chat agent to see the result.

This uses resvg, not cairosvg. resvg is a self-contained wheel, while cairosvg needs the native Cairo library, which does
not load on Windows. resvg also never runs a script and fetches nothing from the network.
"""
import base64

import resvg_py

DIAGRAM_DIR = "diagrams"  # under the data store's root, one <figure id>.svg per figure
MAX_WIDTH = 1200  # wider images are scaled down to this, because more pixels cost more tokens


def svg_to_png(svg: str, background: str = "#ffffff") -> bytes:
    """The SVG as a PNG on an opaque background, at its own size and at most MAX_WIDTH wide. Raises on markup resvg cannot parse."""
    png = bytes(resvg_py.svg_to_bytes(svg_string=svg, background=background))
    if int.from_bytes(png[16:20], "big") > MAX_WIDTH:  # the width is in the PNG header's IHDR chunk
        png = bytes(resvg_py.svg_to_bytes(svg_string=svg, background=background, width=MAX_WIDTH))
    return png


def image_block(png: bytes) -> dict:
    """A PNG as a message content block. The model accepts a picture only inside a HumanMessage, in this form."""
    return {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode("ascii")}}
