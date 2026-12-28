"""VyatSU group schedule -> subscribable Apple Calendar (.ics)."""
from __future__ import annotations
import hashlib, io, re
from datetime import datetime, date, timedelta
from pathlib import Path
from urllib.parse import urljoin
from zoneinfo import ZoneInfo
import requests
from bs4 import BeautifulSoup
import pdfplumber
from icalendar import Calendar, Event

SOURCE = 'https://old.vyatsu.ru/studentu-1/spravochnaya-informatsiya/raspisanie-zanyatiy-dlya-studentov.html'
SESSION_SOURCE = 'https://old.vyatsu.ru/internet-gazeta/raspisanie-sessiy-obuchayuschihsya-na-2016-2017-uc.html'
GROUP = 'МНб-3601-02-00'
SESSION_TYPES = ('Консультация', 'Экзамен', 'Зачет', 'Зачёт')
SLOTS = ('08:20-09:50', '10:00-11:30', '11:45-13:15', '14:00-15:30', '15:45-17:15', '17:20-18:50', '18:55-20:25')
TZ = ZoneInfo('Europe/Moscow')
TIME_RE = re.compile(r'(\d{2}:\d{2})\s*[-–]\s*(\d{2}:\d{2})')
ROOM_RE = re.compile(r'\b\d{1,2}-\d{2,4}[_/]?\b')
TYPES = ('Лабораторная работа', 'Практическое занятие', 'Лекция', 'Семинар')


def discover_pdfs(session):
    resp = session.get(SOURCE, timeout=40); resp.raise_for_status()
    soup = BeautifulSoup(resp.content, 'html.parser')
    found = {}
    for label in soup.select('.grpPeriod[data-grp_period_id]'):
        if label.get_text(' ', strip=True) != GROUP:
            continue
        periods = label.find_next_sibling('div', class_='listPeriod')
        if periods is None or periods.get('id') != f"listPeriod_{label['data-grp_period_id']}":
            raise ValueError(f'No matching period list for {GROUP}')
        for a in periods.find_all('a', href=True):
            url = urljoin(SOURCE, a['href'])
            if '/reports/schedule/Group/' not in url or not url.lower().endswith('.pdf'):
                continue
            m = re.search(r'_(\d{8})_(\d{8})\.pdf', url)
            if m:
                start = datetime.strptime(m.group(1), '%d%m%Y').date()
                found[start] = url
    if not found:
        raise ValueError('No PDF links found for group; university page layout may have changed')
    return dict(sorted(found.items()))


def select_cell(raw):
    raw = re.sub(r'\s+', ' ', raw).strip()
    if not raw:
        return None
    if 'Элективные дисциплины' in raw or 'физической культуре' in raw:
        # Several parallel options appear inside the same time slot.
        parts = re.split(r'(?='+re.escape(GROUP)+r',\s*0[12]\s*подгруппа)', raw)
        selected = [p for p in parts if '01 подгруппа' in p and re.search(r'Боков\s+А\.?\s*В\.?', p, re.I)]
        if not selected:
            return None
        raw = selected[0]
        raw = re.sub(r'^.*?01\s*подгруппа\s*', '', raw, count=1)
    elif '02 подгруппа' in raw and '01 подгруппа' not in raw:
        return None
    kind = next((k for k in TYPES if k in raw), 'Занятие')
    room = ROOM_RE.findall(raw)
    teacher = re.search(r'([А-ЯЁ][а-яё-]+\s+[А-ЯЁ]\.\s*[А-ЯЁ]\.)', raw)
    title = raw.split(kind, 1)[0].strip(' ,.-') if kind != 'Занятие' else raw
    if 'Элективные дисциплины' in title:
        title = 'Физическая культура'
    if not title or len(title) > 180:
        return None
    return {'title':title, 'kind':kind, 'teacher':teacher.group(1) if teacher else '', 'room':room[-1].rstrip('_') if room else '', 'raw':raw}


def header_rows(table):
    """Recognize only actual table headers, not text in a merged page cell."""
    return [[re.sub(r'\s+', ' ', c or '').strip() for c in r[:3]]
            for r in table if len(r) >= 3 and
            (r[0] or '').strip() == 'День' and (r[1] or '').strip() == 'Интервал']


def discover_session_pdfs(session):
    response = session.get(SESSION_SOURCE, timeout=40)
    response.raise_for_status()
    soup = BeautifulSoup(response.content, 'html.parser')
    found = {}
    for label in soup.select('.grpPeriod[data-grp_period_id]'):
        if label.get_text(' ', strip=True) != GROUP:
            continue
        anchors = label.find_all('a', href=True)
        periods = label.find_next_sibling('div', class_='listPeriod')
        if periods is not None and periods.get('id') == f"listPeriod_{label['data-grp_period_id']}":
            anchors += periods.find_all('a', href=True)
        for anchor in anchors:
            url = urljoin(SESSION_SOURCE, anchor['href'])
            m = re.search(r'/reports/schedule/Ses/[^/]+_(\d{8})_(\d{8})\.pdf$', url)
            if m:
                bounds = tuple(datetime.strptime(d, '%d%m%Y').date() for d in m.groups())
                found[bounds] = url
    if not found:
        raise ValueError(f'No session PDF links found for {GROUP}; refusing to discard session events')
    return dict(sorted(found.items()))


def session_cell(raw):
    raw = re.sub(r'\s+', ' ', raw).strip()
    if not raw:
        return None
    if 'Элективные дисциплины' in raw or 'физической культуре' in raw:
        parts = re.split(r'(?=Элективные дисциплины)', raw)
        selected = [p for p in parts if re.search(r'Боков\s+А\.?\s*В\.?', p, re.I)
                    and not re.search(r'02\s*подгруппа', p)]
        if len(selected) != 1:
            raise ValueError('Could not uniquely select Bokov PE session')
        raw = selected[0].strip()
    elif '02 подгруппа' in raw and '01 подгруппа' not in raw:
        return None
    kind = next((k for k in SESSION_TYPES if k in raw), None)
    if kind is None:
        raise ValueError(f'Unrecognized session cell: {raw!r}')
    title = raw.split(kind, 1)[0].strip(' ,.-')
    if 'Элективные дисциплины' in title:
        title = 'Физическая культура'
    teacher = re.search(r'([А-ЯЁ][а-яё-]+\s+[А-ЯЁ]\.\s*[А-ЯЁ]\.)', raw)
    rooms = ROOM_RE.findall(raw)
    if not title or len(title) > 180 or not teacher or not rooms:
        raise ValueError(f'Incomplete session cell: {raw!r}')
    return {'title': title, 'kind': kind.replace('Зачет', 'Зачёт'),
            'teacher': teacher.group(1), 'room': rooms[-1].rstrip('_'), 'raw': raw}


def extract_session_pdf(data, bounds):
    """Session PDFs omit free dates; use explicit rotated date labels, not offsets."""
    start, end = bounds
    events, seen_days = [], set()
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for page in pdf.pages:
            # pdfplumber can return a large merged rectangle plus separate
            # nested tables. Order only real slot rows by their physical position.
            tables = page.find_tables()
            headers = [h for t in tables for h in header_rows(t.extract())]
            if ((page.page_number == 1 and headers != [['День','Интервал',GROUP]])
                    or any(h != ['День','Интервал',GROUP] for h in headers)):
                raise ValueError(f'Unexpected group in session PDF for {start}')
            rows = []
            for t in tables:
                slots = []
                for box, row in zip(t.rows, t.extract()):
                    if len(row) < 3:
                        continue
                    interval = (row[1] or '').replace('–', '-').strip()
                    if interval in SLOTS:
                        slots.append([box.bbox[1], interval, row[2] or ''])
                    elif slots and row[2] and not row[1]:
                        slots[-1][2] += '\n' + row[2]
                rows.extend(slots)
            rows.sort(key=lambda r:r[0])
            # Date labels are printed vertically and extracted in reverse.
            labels = re.findall(r'(?m)^\s*(\d{2}\.\d{2}\.\d{2})\s*$', page.extract_text() or '')
            dates = [datetime.strptime(label[::-1], '%d.%m.%y').date() for label in labels]
            if not dates or dates != sorted(set(dates)) or len(rows) != len(dates)*7:
                raise ValueError(f'Unexpected session grid on page {page.page_number}: {len(rows)} slots, {len(dates)} dates')
            for i, day in enumerate(dates):
                if day in seen_days or not start <= day <= end:
                    raise ValueError(f'Unexpected session date {day}')
                seen_days.add(day)
                day_rows = rows[i*7:(i+1)*7]
                if tuple(r[1] for r in day_rows) != SLOTS:
                    raise ValueError(f'Unexpected session intervals on {day}')
                for _, interval, raw in day_rows:
                    lesson = session_cell(raw)
                    if lesson:
                        begin, finish = interval.split('-')
                        event = {**lesson, 'date':day, 'begin':begin, 'end':finish,
                                 'source':SESSION_SOURCE}
                        # Merge consecutive identical examination slots only.
                        if (events and events[-1]['date'] == day and
                                all(events[-1][k] == event[k] for k in ('title','kind','teacher','room')) and
                                (datetime.strptime(begin, '%H:%M') - datetime.strptime(events[-1]['end'], '%H:%M')).total_seconds() in (0,300,900)):
                            events[-1]['end'] = finish
                        else:
                            events.append(event)
    if not events:
        raise ValueError(f'No session events parsed for {start}')
    return events


def extract_pdf(data, start):
    """Read one PDF. University uses seven table rows per day."""
    events = []
    # A period can begin mid-week (for example 1 September on a Tuesday), while
    # the generated PDF still starts with Monday of that week.
    first_day = start - timedelta(days=start.weekday())
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        day_offset = 0
        for page in pdf.pages:
            table = page.extract_table()
            if page.page_number == 1 and header_rows(table or []) != [['День', 'Интервал', GROUP]]:
                raise ValueError(f'Unexpected group in timetable PDF for {start}')
            rows = []
            for row in table or []:
                interval = (row[1] or '').replace('–', '-').strip() if len(row) > 1 else ''
                if TIME_RE.fullmatch(interval):
                    rows.append([row[0], interval, row[2] or ''])
                elif rows and len(row) > 2 and row[2]:
                    # A tall elective cell is sometimes returned as several
                    # table rows without a repeated lesson interval.
                    rows[-1][2] += '\n' + row[2]
            if not rows or len(rows) % 7:
                raise ValueError(f'Unexpected timetable grid: {len(rows) if rows else 0} rows on page')
            for index, row in enumerate(rows):
                if not row or len(row) < 3:
                    raise ValueError('Unexpected timetable row')
                match = TIME_RE.fullmatch((row[1] or '').replace('–', '-').strip())
                if not match:
                    raise ValueError(f'Unexpected lesson interval: {row[1]!r}')
                begin, end = match.group(1), match.group(2)
                cell = row[2] or ''
                lesson = select_cell(cell)
                if not lesson:
                    continue
                lesson_date = first_day + timedelta(days=day_offset + index//7)
                events.append({**lesson, 'date':lesson_date, 'begin':begin, 'end':end})
            day_offset += len(rows)//7
        if day_offset != 14:
            raise ValueError(f'Expected 14 days, got {day_offset}')
    return events


def make_ics(lessons):
    cal = Calendar(); cal.add('prodid','-//VyatSU Calendar Sync//RU'); cal.add('version','2.0')
    cal.add('calscale', 'GREGORIAN')
    cal.add('method', 'PUBLISH')
    cal.add('x-wr-calname',f'ВятГУ · {GROUP} · 1 подгруппа')
    cal.add('x-wr-timezone','Europe/Moscow')
    cal.add('refresh-interval;value=duration', 'P1D')
    cal.add('x-published-ttl', 'P1D')
    now = datetime.now(TZ)
    for x in lessons:
        event = Event()
        event.add('summary', x['title'])
        event.add('dtstart',datetime.combine(x['date'],datetime.strptime(x['begin'],'%H:%M').time(),TZ))
        event.add('dtend',datetime.combine(x['date'],datetime.strptime(x['end'],'%H:%M').time(),TZ))
        event.add('dtstamp',now)
        key = f"{GROUP}|{x['date']}|{x['begin']}|{x['title']}|{x['kind']}"
        event.add('uid',hashlib.sha256(key.encode()).hexdigest()[:24]+'@vyatsu-calendar.local')
        event.add('description',f"{x['kind']}\nПреподаватель: {x['teacher']}\nАудитория: {x['room']}\nГруппа: {GROUP}, 01 подгруппа\nИсточник: {x.get('source', SOURCE)}")
        if x['room']:
            event.add('location',x['room'])
        cal.add_component(event)
    return cal.to_ical()


def main():
    session = requests.Session(); session.headers['User-Agent'] = 'VyatSU-CalendarSync/0.1 (personal academic calendar)'
    pdfs = discover_pdfs(session)
    today = date.today()
    # Keep already published periods, including recent history, to avoid disappearing past events.
    lessons = []
    for start, url in pdfs.items():
        if start < today-timedelta(days=120):
            continue
        response = session.get(url,timeout=50); response.raise_for_status()
        extracted = extract_pdf(response.content,start)
        if not extracted:
            raise ValueError(f'No lessons parsed: {url}; refusing to overwrite calendar')
        lessons.extend(extracted)
        print(start, len(extracted), url)
    for bounds, url in discover_session_pdfs(session).items():
        if bounds[1] < today-timedelta(days=120):
            continue
        response = session.get(url, timeout=50)
        response.raise_for_status()
        extracted = extract_session_pdf(response.content, bounds)
        lessons.extend(extracted)
        print(bounds, len(extracted), url)
    if not lessons:
        raise ValueError('No current periods found; refusing to overwrite calendar')
    unique = {(e['date'],e['begin'],e['title'],e['kind']):e for e in lessons}
    Path('calendar.ics').write_bytes(make_ics(sorted(unique.values(),key=lambda x:(x['date'],x['begin']))))
    print('Wrote',len(unique),'lessons')

if __name__ == '__main__':
    main()
