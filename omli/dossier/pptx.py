"""A tiny, dependency-free PowerPoint (.pptx) writer.

python-pptx is not a dependency of OMLi (local-first, stdlib-only), so this module
writes a valid Office Open XML presentation directly with :mod:`zipfile`. It supports
exactly what a project dossier deck needs: a title slide and any number of
title + bullet-list content slides, on a 16:9 canvas with a neutral theme.

The output opens natively in PowerPoint, Google Slides, and LibreOffice Impress. Every
part is well-formed XML; shape geometry is written explicitly on each slide so rendering
does not depend on the layout resolving placeholder positions.

Public API::

    from omli.dossier.pptx import Slide, write_pptx
    write_pptx(path, "Deck title", [Slide("Title", ["bullet a", "bullet b"])])
"""

from __future__ import annotations

import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

# 16:9 canvas, in English Metric Units (914400 EMU = 1 inch => 13.333in x 7.5in).
_CX = 12192000
_CY = 6858000

# Shared box geometry (EMU).
_MARGIN_X = 685800          # 0.75"
_TITLE_Y = 365760           # 0.40"
_TITLE_CY = 1143000         # 1.25"
_BODY_Y = 1737360           # 1.90"
_BODY_CY = 4572000          # 5.00"
_BOX_CX = _CX - 2 * _MARGIN_X


@dataclass
class Slide:
    """One slide: a title, optional subtitle (title slide), and bullet lines."""

    title: str
    bullets: List[str] = field(default_factory=list)
    subtitle: str = ""


def _esc(text: str) -> str:
    """Escape a string for XML character data / attribute values."""
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _run(text: str, *, size: int, bold: bool = False, color: str = "1A1A1A") -> str:
    """A single styled text run (size in points)."""
    b = ' b="1"' if bold else ""
    return (
        f'<a:r><a:rPr lang="en-US" sz="{size * 100}"{b} dirty="0">'
        f'<a:solidFill><a:srgbClr val="{color}"/></a:solidFill></a:rPr>'
        f"<a:t>{_esc(text)}</a:t></a:r>"
    )


def _para(text: str, *, size: int, bold: bool = False, bullet: bool = False,
          color: str = "1A1A1A", align: str = "l") -> str:
    """A paragraph, optionally bulleted. Empty text yields an empty spacer line."""
    if bullet:
        ppr = (
            f'<a:pPr marL="285750" indent="-285750" algn="{align}">'
            '<a:buFont typeface="Arial" pitchFamily="34" charset="0"/>'
            '<a:buChar char="•"/></a:pPr>'
        )
    else:
        ppr = f'<a:pPr algn="{align}"/>'
    body = _run(text, size=size, bold=bold, color=color) if text else ""
    return f"<a:p>{ppr}{body}</a:p>"


def _txbox(shape_id: int, name: str, x: int, y: int, cx: int, cy: int,
           paras: str, *, anchor: str = "t") -> str:
    """A text-box shape (sp) with explicit geometry so rendering is layout-independent."""
    return (
        f"<p:sp><p:nvSpPr>"
        f'<p:cNvPr id="{shape_id}" name="{_esc(name)}"/>'
        f'<p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr><p:nvPr/></p:nvSpPr>'
        f"<p:spPr><a:xfrm>"
        f'<a:off x="{x}" y="{y}"/><a:ext cx="{cx}" cy="{cy}"/>'
        f'</a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr>'
        f'<p:txBody><a:bodyPr wrap="square" anchor="{anchor}"><a:normAutofit/></a:bodyPr>'
        f"<a:lstStyle/>{paras}</p:txBody></p:sp>"
    )


def _accent_bar() -> str:
    """A thin accent rectangle under the title band — pure decoration."""
    return (
        f"<p:sp><p:nvSpPr><p:cNvPr id=\"9\" name=\"Accent\"/>"
        f"<p:cNvSpPr/><p:nvPr/></p:nvSpPr>"
        f'<p:spPr><a:xfrm><a:off x="{_MARGIN_X}" y="1550160"/>'
        f'<a:ext cx="2743200" cy="45720"/></a:xfrm>'
        f'<a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
        f'<a:solidFill><a:srgbClr val="2F6FE0"/></a:solidFill></p:spPr>'
        f"<p:txBody><a:bodyPr/><a:lstStyle/><a:p/></p:txBody></p:sp>"
    )


def _slide_xml(slide: Slide, *, is_title: bool) -> str:
    """Render one slide part."""
    if is_title:
        title_paras = _para(slide.title, size=44, bold=True, color="14213D", align="ctr")
        shapes = _txbox(2, "Title", _MARGIN_X, 2286000, _BOX_CX, 1371600,
                        title_paras, anchor="b")
        if slide.subtitle:
            sub = _para(slide.subtitle, size=22, color="4A4A4A", align="ctr")
            shapes += _txbox(3, "Subtitle", _MARGIN_X, 3886200, _BOX_CX, 1143000,
                             sub, anchor="t")
    else:
        title_paras = _para(slide.title, size=30, bold=True, color="14213D")
        shapes = _txbox(2, "Title", _MARGIN_X, _TITLE_Y, _BOX_CX, _TITLE_CY, title_paras,
                        anchor="b")
        shapes += _accent_bar()
        if slide.bullets:
            body = "".join(_para(b, size=20, bullet=True) for b in slide.bullets)
        else:
            body = _para("", size=20)
        shapes += _txbox(4, "Body", _MARGIN_X, _BODY_Y, _BOX_CX, _BODY_CY, body)

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree>"
        "<p:nvGrpSpPr><p:cNvPr id=\"1\" name=\"\"/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>"
        "<p:grpSpPr><a:xfrm><a:off x=\"0\" y=\"0\"/><a:ext cx=\"0\" cy=\"0\"/>"
        "<a:chOff x=\"0\" y=\"0\"/><a:chExt cx=\"0\" cy=\"0\"/></a:xfrm></p:grpSpPr>"
        f"{shapes}"
        "</p:spTree></p:cSld><p:clrMapOvr><a:overrideClrMapping "
        'bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" '
        'accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" '
        'hlink="hlink" folHlink="folHlink"/></p:clrMapOvr></p:sld>'
    )


_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>'
    '<Override PartName="/ppt/slideMasters/slideMaster1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"/>'
    '<Override PartName="/ppt/slideLayouts/slideLayout1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"/>'
    '<Override PartName="/ppt/theme/theme1.xml" ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>'
    "{slide_overrides}"
    "</Types>"
)

_ROOT_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="ppt/presentation.xml"/>'
    "</Relationships>"
)

_THEME = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="OMLi">'
    "<a:themeElements><a:clrScheme name=\"OMLi\">"
    '<a:dk1><a:sysClr val="windowText" lastClr="000000"/></a:dk1>'
    '<a:lt1><a:sysClr val="window" lastClr="FFFFFF"/></a:lt1>'
    '<a:dk2><a:srgbClr val="14213D"/></a:dk2><a:lt2><a:srgbClr val="EEF2F8"/></a:lt2>'
    '<a:accent1><a:srgbClr val="2F6FE0"/></a:accent1><a:accent2><a:srgbClr val="12B5A6"/></a:accent2>'
    '<a:accent3><a:srgbClr val="F4A925"/></a:accent3><a:accent4><a:srgbClr val="E4572E"/></a:accent4>'
    '<a:accent5><a:srgbClr val="7A4FE0"/></a:accent5><a:accent6><a:srgbClr val="6B7280"/></a:accent6>'
    '<a:hlink><a:srgbClr val="2F6FE0"/></a:hlink><a:folHlink><a:srgbClr val="7A4FE0"/></a:folHlink>'
    "</a:clrScheme><a:fontScheme name=\"OMLi\">"
    '<a:majorFont><a:latin typeface="Calibri Light"/><a:ea typeface=""/><a:cs typeface=""/></a:majorFont>'
    '<a:minorFont><a:latin typeface="Calibri"/><a:ea typeface=""/><a:cs typeface=""/></a:minorFont>'
    "</a:fontScheme><a:fmtScheme name=\"OMLi\">"
    "<a:fillStyleLst>"
    '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    "</a:fillStyleLst><a:lnStyleLst>"
    '<a:ln w="6350"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>'
    '<a:ln w="12700"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>'
    '<a:ln w="19050"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>'
    "</a:lnStyleLst><a:effectStyleLst>"
    "<a:effectStyle><a:effectLst/></a:effectStyle>"
    "<a:effectStyle><a:effectLst/></a:effectStyle>"
    "<a:effectStyle><a:effectLst/></a:effectStyle>"
    "</a:effectStyleLst><a:bgFillStyleLst>"
    '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    "</a:bgFillStyleLst></a:fmtScheme></a:themeElements></a:theme>"
)

_SLIDE_MASTER = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<p:sldMaster xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
    "<p:cSld><p:bg><p:bgRef idx=\"1001\"><a:schemeClr val=\"lt1\"/></p:bgRef></p:bg>"
    "<p:spTree><p:nvGrpSpPr><p:cNvPr id=\"1\" name=\"\"/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>"
    "<p:grpSpPr><a:xfrm><a:off x=\"0\" y=\"0\"/><a:ext cx=\"0\" cy=\"0\"/>"
    "<a:chOff x=\"0\" y=\"0\"/><a:chExt cx=\"0\" cy=\"0\"/></a:xfrm></p:grpSpPr>"
    "</p:spTree></p:cSld>"
    '<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" '
    'accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" '
    'hlink="hlink" folHlink="folHlink"/>'
    '<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst>'
    "</p:sldMaster>"
)

_SLIDE_MASTER_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>'
    '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="../theme/theme1.xml"/>'
    "</Relationships>"
)

_SLIDE_LAYOUT = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<p:sldLayout xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
    'type="blank" preserve="1"><p:cSld name="Blank"><p:spTree>'
    "<p:nvGrpSpPr><p:cNvPr id=\"1\" name=\"\"/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>"
    "<p:grpSpPr><a:xfrm><a:off x=\"0\" y=\"0\"/><a:ext cx=\"0\" cy=\"0\"/>"
    "<a:chOff x=\"0\" y=\"0\"/><a:chExt cx=\"0\" cy=\"0\"/></a:xfrm></p:grpSpPr>"
    "</p:spTree></p:cSld><p:clrMapOvr><a:overrideClrMapping "
    'bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" '
    'accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" '
    'hlink="hlink" folHlink="folHlink"/></p:clrMapOvr></p:sldLayout>'
)

_SLIDE_LAYOUT_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="../slideMasters/slideMaster1.xml"/>'
    "</Relationships>"
)


def _presentation_xml(n_slides: int) -> str:
    ids = "".join(
        f'<p:sldId id="{256 + i}" r:id="rId{i + 2}"/>' for i in range(n_slides)
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:presentation xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        '<p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>'
        f"<p:sldIdLst>{ids}</p:sldIdLst>"
        f'<p:sldSz cx="{_CX}" cy="{_CY}" type="screen16x9"/>'
        '<p:notesSz cx="6858000" cy="9144000"/></p:presentation>'
    )


def _presentation_rels(n_slides: int) -> str:
    rels = [
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="slideMasters/slideMaster1.xml"/>'
    ]
    for i in range(n_slides):
        rels.append(
            f'<Relationship Id="rId{i + 2}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" '
            f'Target="slides/slide{i + 1}.xml"/>'
        )
    theme_id = n_slides + 2
    rels.append(
        f'<Relationship Id="rId{theme_id}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" '
        'Target="theme/theme1.xml"/>'
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(rels)
        + "</Relationships>"
    )


_SLIDE_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>'
    "</Relationships>"
)


def build_pptx_parts(title: str, slides: List[Slide]) -> dict[str, str]:
    """Return the full {archive path: xml string} map for a deck (title slide first).

    Pure — no I/O. Exposed so tests can assert on well-formedness without touching disk.
    """
    all_slides: List[tuple[Slide, bool]] = [(Slide(title=title, subtitle=_subtitle(slides)), True)]
    all_slides += [(s, False) for s in slides]
    n = len(all_slides)

    parts: dict[str, str] = {
        "[Content_Types].xml": _CONTENT_TYPES.format(
            slide_overrides="".join(
                f'<Override PartName="/ppt/slides/slide{i + 1}.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
                for i in range(n)
            )
        ),
        "_rels/.rels": _ROOT_RELS,
        "ppt/presentation.xml": _presentation_xml(n),
        "ppt/_rels/presentation.xml.rels": _presentation_rels(n),
        "ppt/theme/theme1.xml": _THEME,
        "ppt/slideMasters/slideMaster1.xml": _SLIDE_MASTER,
        "ppt/slideMasters/_rels/slideMaster1.xml.rels": _SLIDE_MASTER_RELS,
        "ppt/slideLayouts/slideLayout1.xml": _SLIDE_LAYOUT,
        "ppt/slideLayouts/_rels/slideLayout1.xml.rels": _SLIDE_LAYOUT_RELS,
    }
    for i, (slide, is_title) in enumerate(all_slides):
        parts[f"ppt/slides/slide{i + 1}.xml"] = _slide_xml(slide, is_title=is_title)
        parts[f"ppt/slides/_rels/slide{i + 1}.xml.rels"] = _SLIDE_RELS
    return parts


def _subtitle(slides: List[Slide]) -> str:
    """Use the first content slide's subtitle as the deck subtitle if provided."""
    for s in slides:
        if s.subtitle:
            return s.subtitle
    return ""


def write_pptx(path: str | Path, title: str, slides: List[Slide]) -> Path:
    """Write a .pptx to ``path`` (a title slide plus each content ``Slide``)."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    parts = build_pptx_parts(title, slides)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        # [Content_Types].xml must be the first entry for maximal reader compatibility.
        zf.writestr("[Content_Types].xml", parts.pop("[Content_Types].xml"))
        for name, data in parts.items():
            zf.writestr(name, data)
    return out
