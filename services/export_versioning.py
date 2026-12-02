"""Add release provenance to Office packages without changing sizing data.

Preserve original namespace mappings: some Office readers reject packages whose
content-type and relationship roots have been rewritten with synthetic prefixes.
"""
import io
import re
import zipfile
from lxml import etree as ET
from xml.sax.saxutils import escape

from tool_version import APP_VERSION

CUSTOM_NS = "http://schemas.openxmlformats.org/officeDocument/2006/custom-properties"
VT_NS = "http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def stamp_office_entries(entries, kind, calculation_version=""):
    """Stamp export version separately from the version used for saved calculations."""
    custom = ET.fromstring(entries["docProps/custom.xml"]) if "docProps/custom.xml" in entries else ET.Element(f"{{{CUSTOM_NS}}}Properties", nsmap={None: CUSTOM_NS, "vt": VT_NS})
    values = {"ToolVersion": APP_VERSION, "CalculationToolVersion": calculation_version or "Not recorded"}
    for name, value in values.items():
        node = next((p for p in custom if p.get("name") == name), None)
        if node is None:
            pid = max([int(p.get("pid", "1")) for p in custom] or [1]) + 1
            node = ET.SubElement(custom, f"{{{CUSTOM_NS}}}property", {"fmtid": "{D5CDD505-2E9C-101B-9397-08002B2CF9AE}", "pid": str(pid), "name": name})
        for child in list(node):
            node.remove(child)
        ET.SubElement(node, f"{{{VT_NS}}}lpwstr").text = value
    entries["docProps/custom.xml"] = ET.tostring(custom, encoding="utf-8", xml_declaration=True)
    rels = ET.fromstring(entries["_rels/.rels"])
    rel_type = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/custom-properties"
    if not any(r.get("Type") == rel_type for r in rels):
        rid = "rToolVersion"
        while any(r.get("Id") == rid for r in rels):
            rid += "x"
        ET.SubElement(rels, f"{{{REL_NS}}}Relationship", {"Id": rid, "Type": rel_type, "Target": "docProps/custom.xml"})
    entries["_rels/.rels"] = ET.tostring(rels, encoding="utf-8", xml_declaration=True)
    types = ET.fromstring(entries["[Content_Types].xml"])
    if not any(t.get("PartName") == "/docProps/custom.xml" for t in types):
        ET.SubElement(types, f"{{{CT_NS}}}Override", {"PartName": "/docProps/custom.xml", "ContentType": "application/vnd.openxmlformats-officedocument.custom-properties+xml"})
    entries["[Content_Types].xml"] = ET.tostring(types, encoding="utf-8", xml_declaration=True)
    label = f"Tool v{APP_VERSION}"
    if kind == "pptx":
        size = ET.fromstring(entries["ppt/presentation.xml"]).find("{http://schemas.openxmlformats.org/presentationml/2006/main}sldSz")
        width, height = (int(size.get("cx")), int(size.get("cy"))) if size is not None else (12192000, 6858000)
        for name in list(entries):
            if not re.fullmatch(r"ppt/slides/slide\d+\.xml", name):
                continue
            text = entries[name].decode("utf-8")
            if 'name="tool-release-version"' in text:
                continue
            shape_id = max([int(n) for n in re.findall(r'<p:cNvPr\b[^>]*\bid="(\d+)"', text)] or [1]) + 1
            shape = f'''<p:sp xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><p:nvSpPr><p:cNvPr id="{shape_id}" name="tool-release-version"/><p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr><p:spPr><a:xfrm><a:off x="{width//2-700000}" y="{height-190000}"/><a:ext cx="1400000" cy="150000"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom><a:noFill/><a:ln><a:noFill/></a:ln></p:spPr><p:txBody><a:bodyPr lIns="0" rIns="0" tIns="0" bIns="0"/><a:lstStyle/><a:p><a:pPr algn="ctr"/><a:r><a:rPr lang="en-US" sz="600"><a:solidFill><a:srgbClr val="666666"/></a:solidFill></a:rPr><a:t>{escape(label)}</a:t></a:r></a:p></p:txBody></p:sp>'''
            entries[name] = text.replace("</p:spTree>", shape + "</p:spTree>").encode("utf-8")
    elif kind == "docx":
        paragraph = f'<w:p xmlns:w="{W_NS}"><w:pPr><w:jc w:val="center"/></w:pPr><w:r><w:rPr><w:color w:val="666666"/><w:sz w:val="14"/></w:rPr><w:t>{escape(label)}</w:t></w:r></w:p>'
        for name in list(entries):
            if re.fullmatch(r"word/footer\d+\.xml", name):
                text = entries[name].decode("utf-8")
                if label not in text:
                    entries[name] = re.sub(r'(</(?:\w+:)?ftr>)', lambda m: paragraph + m[1], text, count=1).encode("utf-8")


def stamp_office_bytes(data, kind, calculation_version=""):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = {name: archive.read(name) for name in archive.namelist()}
    stamp_office_entries(entries, kind, calculation_version)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return output.getvalue()
