"""Shared SDD document rules and read-only checks for local and Confluence flows."""
from copy import deepcopy
import io
import json
import re
import zipfile
from xml.etree import ElementTree as ET

MAX_DOCX_BYTES = 50 * 1024 * 1024


PRICING_NOTICE = 'Indicative pricing — Account Owner validation required'


COMMERCIAL_VALIDATION_NOTICE = (
    'The account owner must complete and verify the BOM, including product SKUs, '
    'quantities, pricing, discounts, commitment terms, and licensing, before submission '
    'to the customer. Any amounts shown are indicative estimates only, not a quotation '
    'or commercial offer, and must not be reused directly in a commercial proposal. '
    'Status: Pending completion and validation by the account owner.'
)


def document_instructions(include_pricing):
    """Populate the official template without redesigning its BOM section."""
    return {
        'template_fidelity': (
            'Use the selected SDD Builder template as the document base. Preserve its '
            'existing sections, heading hierarchy, tables, table columns, styles, '
            'headers, footers, and visual identity. Keep the existing Sizing and Bill '
            'of Materials section; do not replace or redesign it, create a separate '
            'pricing appendix, or add review forms, validation columns, or subsections.'
        ),
        'step4_consistency': (
            'The assessment is the saved Step 4 source of truth. Populate the existing '
            'template fields with its selected VM scope, selected shape, target clusters, '
            'workload and spare host counts, physical cores, storage architecture and '
            'quantities, capacity policy, commitment term, currency, and available '
            'estimates. Preserve the selected scenario; do not choose a different shape, '
            'recalculate sizing, invent SKUs, or invent missing values. Preserve supplied '
            'precision and use consistent display rounding.'
        ),
        'personalization': (
            'Replace template examples such as A Company Making Everything, ENV NAME, '
            'and LOCATION only with corresponding supplied customer, environment, and '
            'location details. When information is missing or is a test placeholder, '
            'write To be confirmed; never invent client facts. Keep the original styles, '
            'including template blue text. Do not change the selected Step 4 architecture.'
        ),
        'executive_summary': (
            'Fill the existing Executive Summary section with a concise summary grounded '
            'in the supplied business context, migration objectives, selected workload, '
            'and saved Step 4 target design. Do not leave the section empty or invent '
            'business benefits, commitments, or requirements. Mark missing context To be confirmed.'
        ),
        'dates_and_contents': (
            'Use the supplied document and assessment dates consistently in project date '
            'fields. Do not automatically change template copyright dates or legal notices; '
            'flag them for Oracle template-owner review. Refresh the existing automatic '
            'table of contents and page-reference fields after final pagination if supported. '
            'Never fabricate page numbers. If field refresh is unavailable, require the '
            'reviewer to update the entire table of contents in Word before customer delivery.'
        ),
        'bom': {
            'notice_before_existing_table': PRICING_NOTICE,
            'commercial_validation_after_existing_table': COMMERCIAL_VALIDATION_NOTICE,
            'formatting': 'Use existing template paragraph styles for these two notices. Do not alter the existing table structure or styling.',
            'pricing': (
                'Fill the existing pricing fields only with available assessment estimates. '
                'Label them indicative, never commercially validated. Zero modeled licensing '
                'cost must not be described as free licensing; coverage requires account owner validation.'
                if include_pricing else
                'Pricing is excluded by the user. Keep the existing template structure but '
                'do not insert monetary amounts; indicate that pricing is to be completed by the account owner.'
            ),
        },
    }


PLACEHOLDER = re.compile(r'(?<!\w)(?:(?-i:TEST(?:ER)?|ENV NAME|LOCATION)|A Company Making Everything)(?!\w)', re.I)


def project_review_items(configuration, additional=''):
    """Flag sample inputs without modifying the user's saved answers."""
    items = []
    def visit(value, path):
        if isinstance(value, dict):
            for key, child in value.items():
                visit(child, path + [str(key)])
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, path + [str(index + 1)])
        elif isinstance(value, str) and PLACEHOLDER.search(value):
            items.append('Confirm possible test or template text in ' + ' / '.join(path) + '.')
    for section in ('customer_document', 'business', 'network', 'security', 'operations', 'delivery'):
        visit(configuration.get(section, {}), [section.replace('_', ' ').title()])
    if PLACEHOLDER.search(additional):
        items.append('Confirm possible test or template text in additional project details.')
    return items


def document_review_items(data):
    """Read-only quality checks; never restyle or rewrite the Builder artifact."""
    items = []
    namespace = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            root = ET.fromstring(archive.read('word/document.xml'))
            paragraphs = root.findall('.//w:body//w:p', namespace)
            texts = [''.join(t.text or '' for t in p.findall('.//w:t', namespace)) for p in paragraphs]
            combined = '\n'.join(texts)
            examples = sorted({match.group(0) for match in PLACEHOLDER.finditer(combined)})
            if examples:
                items.append('Confirm remaining test or template text: ' + ', '.join(examples) + '.')
            if re.search(r'To be confirmed|Not provided', combined, re.I):
                items.append('Complete or confirm fields marked To be confirmed or Not provided.')
            summary_indices = [i for i, text in enumerate(texts) if re.fullmatch(r'(?:\d+(?:\.\d+)*\s*)?Executive Summary', text.strip(), re.I)]
            if not summary_indices:
                items.append('Verify that the existing Executive Summary section is populated.')
            for index in summary_indices:
                following = next((i for i in range(index + 1, len(texts)) if texts[i].strip()), None)
                if following is None or paragraphs[following].find('w:pPr/w:outlineLvl', namespace) is not None or (
                    (style := paragraphs[following].find('w:pPr/w:pStyle', namespace)) is not None
                    and 'heading' in str(style.get('{' + namespace['w'] + '}val', '')).lower()
                ):
                    items.append('Complete the empty Executive Summary section.')
                    break
            fields = ' '.join(t.text or '' for t in root.findall('.//w:instrText', namespace))
            if re.search(r'\bTOC\b', fields) or root.findall('.//w:fldSimple', namespace):
                items.append('In Word, update the entire table of contents and page references after final edits; pagination has not been verified locally.')
            else:
                items.append('Verify the table of contents against final Word pagination; page numbers have not been verified locally.')
            legal_text = combined
            for name in archive.namelist():
                if re.fullmatch(r'word/(?:header|footer)\d+\.xml', name):
                    part = ET.fromstring(archive.read(name))
                    legal_text += '\n' + ''.join(t.text or '' for t in part.findall('.//w:t', namespace))
            if re.search(r'copyright|©', legal_text, re.I):
                items.append('Confirm template copyright dates with the Oracle template owner; legal notices were preserved.')
            if PRICING_NOTICE not in combined:
                items.append('Add the indicative pricing notice before the existing BOM table.')
            if 'Pending completion and validation by the account owner' not in combined:
                items.append('Verify that the BOM includes the account owner commercial validation notice.')
    except (ET.ParseError, KeyError, zipfile.BadZipFile):
        items.append('The document content could not be reviewed automatically. Review it in Word before customer delivery.')
    items.append('Verify the generated sizing, quantities, and estimates against the saved Step 4 assessment before customer delivery.')
    return list(dict.fromkeys(items))


def validate_docx(data):
    if not data or len(data) > MAX_DOCX_BYTES:
        raise ValueError('The returned Word document is empty or too large.')
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            names = {entry.filename for entry in entries}
            if not {'[Content_Types].xml', 'word/document.xml'} <= names:
                raise ValueError('The returned file is not a Word document.')
            if len(entries) > 5000 or sum(entry.file_size for entry in entries) > 200 * 1024 * 1024:
                raise ValueError('The returned Word document exceeds the supported size.')
            if archive.testzip() is not None:
                raise ValueError('The returned Word document is damaged.')
    except (zipfile.BadZipFile, RuntimeError, OSError):
        raise ValueError('The returned file is not a valid Word document.') from None


def build_document_answers(assessment, details, additional='', include_pricing=True, user_answers=None):
    result = {'assessment': deepcopy(assessment), 'project_details': deepcopy(details),
              'document_instructions': document_instructions(include_pricing),
              'review_items': project_review_items(details, additional)}
    if user_answers is not None:
        result['user_answers'] = deepcopy(user_answers)
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if additional:
        text += '\n\nAdditional information supplied by the user (verbatim):\n' + additional
    if len(text.encode('utf-8')) > 2_000_000:
        raise ValueError('The project details exceed the supported size. Reduce the selected scope before generating; no information was truncated.')
    return text
