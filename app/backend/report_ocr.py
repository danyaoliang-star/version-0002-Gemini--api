"""Image preparation and date candidates for report recognition."""
import re
import unicodedata
from datetime import date, timedelta

from PIL import ImageOps


DATE_PATTERN = re.compile(
    r"(?<!\d)(20\d{2}|19\d{2})\s*(?:年|[-/.])\s*(\d{1,2})\s*(?:月|[-/.])\s*(\d{1,2})(?:\s*日)?"
    r"(?:\s*[0-2]\d[:：][0-5]\d(?::[0-5]\d)?)?(?!\d)"
    r"|(?<!\d)(20\d{2})([01]\d)([0-3]\d)(?:\s*[0-2]\d[:：][0-5]\d)?(?!\d)"
)
TRAILING_YEAR = re.compile(r"(?<![\d/.\-])(\d{1,2})\s*([/.-])\s*(\d{1,2})\s*\2\s*((?:19|20)\d{2})(?!\d)")
MONTHS = 'January February March April May June July August September October November December'.split()
MONTH_NUMBER = {alias.lower(): number for number, name in enumerate(MONTHS, 1) for alias in (name, name[:3])}
MONTH = '|'.join(MONTH_NUMBER)
NAMED_DATE = re.compile(
    rf'\b(?:(?P<month_first>{MONTH})\.?\s+(?P<day_after>\d{{1,2}})'
    rf'|(?P<day_first>\d{{1,2}})\s+(?P<month_after>{MONTH})\.?)'
    r',?\s+(?P<year>(?:19|20)\d{2})\b', re.I)
DATE_LABELS = {
    "报告日期": 100, "报告时间": 100, "审核时间": 95, "审核日期": 95,
    "检查日期": 90, "检查时间": 90, "检验日期": 90, "检验时间": 90,
    "就诊日期": 85, "就诊时间": 85, "采样时间": 80, "采样日期": 80,
    "采集时间": 80, "采集日期": 80, "申请日期": 70, "申请时间": 70, "打印时间": 60, "打印日期": 60,
    "出生日期": -1, "出生时间": -1, "生日": -1, "上传日期": -1, "上传时间": -1,
}
ENGLISH_DATE_LABELS = {
    'Report Date': 100, 'Report Time': 100, 'Date of Report': 100, 'Reported On': 100,
    'Verification Date': 95, 'Test Date': 90, 'Test Time': 90, 'Examination Date': 90,
    'Collection Date': 80, 'Collection Time': 80, 'Sample Date': 80, 'Sampling Date': 80,
    'Specimen Collection Date': 80, 'Specimen Collected': 80, 'Collected On': 80,
    'Print Date': 60, 'Date of Birth': -1, 'Birth Date': -1, 'DOB': -1, 'Upload Date': -1,
}
LABEL_SCORES = {**DATE_LABELS, **{key.casefold(): score for key, score in ENGLISH_DATE_LABELS.items()}}
LABEL_PATTERN = re.compile('|'.join([
    *sorted(DATE_LABELS, key=len, reverse=True),
    r'(?<![A-Za-z])(?:' + '|'.join(re.escape(key) for key in sorted(ENGLISH_DATE_LABELS, key=len, reverse=True))
    + r')(?![A-Za-z])',
]), re.I)


def date_match_parts(text):
    for match in DATE_PATTERN.finditer(text):
        yield match, match.groups()[:3] if match.group(1) else match.groups()[3:]
    for match in TRAILING_YEAR.finditer(text):
        first, _, second, year = match.groups()
        first, second = int(first), int(second)
        # A trailing year alone cannot resolve two plausible month/day orders.
        parts = None
        if first > 12:
            parts = year, second, first
        elif second > 12 or first == second:
            parts = year, first, second
        yield match, parts
    for match in NAMED_DATE.finditer(text):
        month = match['month_first'] or match['month_after']
        yield match, (match['year'], MONTH_NUMBER[month.lower()], match['day_first'] or match['day_after'])


def report_date_lines(entries):
    for item in entries:
        value = ' '.join(item.replace('|', ' ').split())[:100]
        label = LABEL_PATTERN.match(value)
        if label and LABEL_SCORES[label.group().casefold()] >= 0:
            yield value


def extract_dates(pages, *, labeled_only=False):
    candidates = {}
    unresolved_score = -1
    for page_no, text in pages:
        normalized = unicodedata.normalize('NFKC', text)
        if labeled_only:
            entries = [(line, LABEL_PATTERN.match(line)) for line in normalized.splitlines()]
            unresolved_score = max(unresolved_score, max(
                (LABEL_SCORES[label.group().casefold()] for line, label in entries
                 if label and not any(date_match_parts(line))), default=-1))
        for match, parts in date_match_parts(normalized):
            start = normalized.rfind('\n', 0, match.start()) + 1 if labeled_only else max(0, match.start() - 48)
            prefix = normalized[start:match.start()]
            labels = list(LABEL_PATTERN.finditer(prefix))
            label = labels[-1].group() if labels else "日期"
            score = LABEL_SCORES.get(label.casefold(), -1 if labeled_only else 20)
            if score < 0:
                continue
            value = None
            if parts and not (labeled_only and re.match(r'[?？xX…]', normalized[match.end():])):
                try:
                    value = date(*map(int, parts))
                except ValueError:
                    pass
            if value is None or value > date.today() + timedelta(days=1):
                unresolved_score = max(unresolved_score, score)
                continue
            candidate = {
                "date": str(value), "label": label, "page": page_no, "score": score,
                "snippet": normalized[max(0, match.start() - 18):match.end() + 8].strip(),
            }
            previous = candidates.get(str(value))
            if not previous or score > previous["score"]:
                candidates[str(value)] = candidate
    ordered = sorted(candidates.values(), key=lambda item: (-item["score"], item["date"]))
    selected = None
    if (ordered and (not labeled_only or ordered[0]['score'] > unresolved_score)
            and (len(ordered) == 1 or ordered[0]["score"] > ordered[1]["score"])):
        selected = ordered[0]["date"]
    return selected, ordered


def prepare_image(image):
    image = ImageOps.exif_transpose(image).convert("RGB")
    image.thumbnail((2400, 3200))
    return image
