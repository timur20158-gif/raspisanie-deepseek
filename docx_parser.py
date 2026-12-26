from datetime import datetime
import os
import re
import shutil
import subprocess
import tempfile

import docx

from core import detect_faculty_from_text, esc, normalize_hhmm_time


W_NS = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'

_WEEKS_EXPR = r'\d+(?:\s*[-–—]\s*\d+)?(?:\s*,\s*\d+(?:\s*[-–—]\s*\d+)?)*'
_TYPE_TOKEN = r'(?:(?:\d+|[IІVХX]+)\s*(?:п/г|подгр(?:уппа)?\.?)|ЛК|лек\.?(?![а-яёa-z])|ПЗ|практ\.?(?![а-яёa-z])|ЛАБ|Лаб\.?|Лвб|ЛР|ПР|Сем\.?(?![а-яёa-z])|конс\.?(?![а-яёa-z])|поток)'

# Блок недель и типа занятия — поддерживает ВСЕ 3 формата факультетов СИ УУНиТ:
# 1) ЕМФ / ПФ / ФЭП: (2-6, 8-15 – пз), (1-9 ЛК поток ПФ+ТФ+ФЭП), (1-9 ЛК 423 ауд., 10-16 ПР 422 ауд.)
# 2) ТФ (тип ПЕРЕД неделями): (ЛАБ 3-6), (ЛК 3-6, 8-13), (ЛАБ, ПЗ 8-17), (ЛК 1-9, ПЗ 11-13)
# 3) ПФ (только недели без типа): (1-7), (9-16)
WEEK_BLOCK_RE = re.compile(
    r'\(\s*(?:'
    r'(?P<w1>' + _WEEKS_EXPR + r')\s*(?P<t1>[-–—]?\s*' + _TYPE_TOKEN + r'[^)]*)'
    r'|'
    r'(?P<t2>(?:' + _TYPE_TOKEN + r')(?:[\s.,/]+' + _TYPE_TOKEN + r')*)\s*[-–—]?\s*(?P<w2>' + _WEEKS_EXPR + r')(?P<rest2>[^)]*)'
    r'|'
    r'(?P<w3>' + _WEEKS_EXPR + r')'
    r')\s*\)',
    re.IGNORECASE,
)

# Аудитория:
# - "ауд. 206", "ауд. 206а", "ауд. 301-б", "ауд. 421, 423", "ауд. конф-зал" (НЕ захватывает "с" из "ст.пр."!)
# - "215 ауд.", "417а ауд", "365 ауд."
# - "(спортивный зал)", "спортивный зал"
# - ТФ формат через одиночный слэш: "/ 251", "/251", "/ Спортзал"
ROOM_RE = re.compile(
    r'(?:'
    r'ауд\.?\s*(?:конф[-\s]*[зэ]ал|спорт[-\s]*зал|акт(?:овый)?[-\s]*зал|[№#]?\s*\d+(?:[-/]?[а-яёa-z])?(?![а-яёa-z])(?:\s*,\s*\d+(?:[-/]?[а-яёa-z])?(?![а-яёa-z]))*)'
    r'|\b\d{1,4}(?:[-/]?[а-яёa-z])?\s*ауд\.?(?![а-яёa-z])'
    r'|\(\s*(?:спортивный\s+зал|спорт[-\s]*зал)\s*\)'
    r'|(?<![/\d])/(?!/)\s*(?:спортивный\s+зал|спорт[-\s]*зал|акт(?:овый)?[-\s]*зал|конф[-\s]*[зэ]ал|\d{1,4}(?:[-/]?[а-яёa-z])?(?![а-яёa-z]))'
    r')',
    re.IGNORECASE,
)

# Полное упоминание преподавателя: [Степень/должность] Фамилия И.О.
TEACHER_FULL_RE = re.compile(
    r'(?:'
    r'(?:(?:канд\.|к\.|д-р\.?|д\.)\s*(?:[а-яё\-]+\.?\s*)*н\.?,?\s*|доц\.?,?\s*|проф\.?,?\s*|ст\.?\s*преп\.?,?\s*|ст\.?\s*пр\.?,?\s*|преп\.?,?\s*|асс\.?,?\s*)+'
    r')?'
    r'[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?\s+[А-ЯЁ]\.\s*[А-ЯЁ]\.',
    re.IGNORECASE,
)

# Поддержка времени как с разделителем ('08:00 - 09:20', '08.00-09.20'), так и слитно ('0800 – 0920')
TIME_NORM_RE = re.compile(
    r'(\d{1,2})\s*[:.\-]?\s*(\d{2})\s*[-–—]\s*(\d{1,2})\s*[:.\-]?\s*(\d{2})'
)

DAY_MAP = {
    'понедельник': 'Понедельник',
    'вторник': 'Вторник',
    'среда': 'Среда',
    'четверг': 'Четверг',
    'пятница': 'Пятница',
    'суббота': 'Суббота',
    'воскресенье': 'Воскресенье',
    # Сокращения Техфака (ТФ)
    'пн': 'Понедельник',
    'вт': 'Вторник',
    'ср': 'Среда',
    'чт': 'Четверг',
    'пт': 'Пятница',
    'сб': 'Суббота',
    'вс': 'Воскресенье',
}


def normalize_room_str(raw_room):
    s = str(raw_room or '').strip()
    if not s:
        return ''
    s = s.replace('конф-эал', 'конф-зал')
    low = s.lower()
    if 'спорт' in low:
        return 'Спортзал'
    if s.startswith('/'):
        inner = s.lstrip('/').strip()
        if not inner:
            return ''
        if inner[0].isdigit():
            return f'ауд. {inner}'
        return inner
    m_rev = re.match(r'^(\d{1,4}(?:[-/]?[а-яёa-z])?)\s*ауд\.?$', s, re.IGNORECASE)
    if m_rev:
        return f'ауд. {m_rev.group(1)}'
    s = re.sub(r'^ауд\.?\s*', 'ауд. ', s, flags=re.IGNORECASE)
    s = re.sub(r'\s*,\s*', ', ', s).strip()
    return s


def clean_teacher_str(raw_teacher):
    s = re.sub(r'\s+', ' ', str(raw_teacher or '')).strip(' ,;-/\\').lstrip('.')
    s = re.sub(r'^\d+\s*', '', s).strip(' ,;-/\\').lstrip('. ')
    # Убираем висячую точку в конце, только если это не инициал вида "И."
    if s.endswith('.') and not re.search(r'[А-ЯЁа-яё]\.$', s):
        s = s.rstrip('.')
    if not s or len(s) < 3 or s.isdigit():
        return ''
    return s


def get_tc_clean_text(tc):
    if tc is None:
        return ''
    paras = []
    t_tag = f'{W_NS}t'
    br_tag = f'{W_NS}br'
    cr_tag = f'{W_NS}cr'
    for p in tc.findall(f'{W_NS}p'):
        parts = []
        for elem in p.iter():
            if elem.tag == t_tag and elem.text:
                parts.append(elem.text)
            elif elem.tag in (br_tag, cr_tag):
                parts.append('\n')
        line = ''.join(parts).strip()
        if line:
            paras.append(line)
    return '\n'.join(paras)


def build_logical_grid(table):
    """Строит корректную 2D-сетку ячеек таблицы Word с учётом gridSpan и vMerge."""
    grid = []
    for tr in table.rows:
        row_tcs = []
        col_cursor = 0
        trPr = tr._tr.find(f'{W_NS}trPr')
        if trPr is not None:
            gb = trPr.find(f'{W_NS}gridBefore')
            if gb is not None:
                raw_gb = str(gb.get(f'{W_NS}val', '0') or '0')
                gb_val = int(raw_gb) if raw_gb.isdigit() else 0
                for _ in range(gb_val):
                    row_tcs.append(None)
                    col_cursor += 1

        for tc in tr._tr.findall(f'{W_NS}tc'):
            tcPr = tc.find(f'{W_NS}tcPr')
            grid_span = 1
            v_merge = None
            if tcPr is not None:
                gs = tcPr.find(f'{W_NS}gridSpan')
                if gs is not None:
                    raw_gs = str(gs.get(f'{W_NS}val', '1') or '1')
                    grid_span = max(1, int(raw_gs)) if raw_gs.isdigit() else 1
                vm = tcPr.find(f'{W_NS}vMerge')
                if vm is not None:
                    v_merge = vm.get(f'{W_NS}val', 'continue')

            for _ in range(grid_span):
                if v_merge == 'continue' and grid and col_cursor < len(grid[-1]):
                    row_tcs.append(grid[-1][col_cursor])
                else:
                    row_tcs.append(tc)
                col_cursor += 1
        grid.append(row_tcs)
    return grid


def normalize_time_slot(raw_time):
    m = TIME_NORM_RE.search(str(raw_time or ''))
    if not m:
        return None
    h1, m1, h2, m2 = m.groups()
    h1_i, m1_i, h2_i, m2_i = int(h1), int(m1), int(h2), int(m2)
    if not (0 <= h1_i <= 23 and 0 <= h2_i <= 23 and 0 <= m1_i <= 59 and 0 <= m2_i <= 59):
        return None
    return f'{h1_i:02d}:{m1} - {h2_i:02d}:{m2}'


def normalize_day_name(raw_day):
    cleaned = re.sub(r'[^а-яА-ЯёЁ]', '', str(raw_day or '')).lower()
    return DAY_MAP.get(cleaned)


def parse_column_header(header_text):
    """
    Универсально распознаёт курс, название направления/профиля и недели практики
    из заголовка столбца таблицы Word для любого факультета (ЕМФ, ПФ, ФЭП, ТФ).
    """
    flat = re.sub(r'\s+', ' ', str(header_text or '')).strip()
    if not flat:
        return None, None, None

    crs_m = re.search(r'(\d)\s*курс', flat, re.IGNORECASE)
    if not crs_m:
        return None, None, None
    course = int(crs_m.group(1))

    prac_m = re.search(r'практика\s*\((\d+)\s*[-–—]\s*(\d+)\)', flat, re.IGNORECASE)
    if not prac_m:
        prac_m = re.search(r'\((\d+)\s*[-–—]\s*(\d+)\s*нед\.?\s*[-–—]\s*практика\)', flat, re.IGNORECASE)
    practice_range = (int(prac_m.group(1)), int(prac_m.group(2))) if prac_m else None

    name = re.sub(r'\d\s*курс', '', flat, flags=re.IGNORECASE)
    name = re.sub(r'практика\s*\([^)]*\)', '', name, flags=re.IGNORECASE)
    name = re.sub(r'\(\d+\s*[-–—]\s*\d+\s*нед\.?\s*[-–—]\s*практика\)', '', name, flags=re.IGNORECASE)
    name = re.sub(r'Направление\s*(?:подготовки)?\s*', '', name, flags=re.IGNORECASE)
    name = re.sub(r'\d{2}\.\d{2}\.\d{2}\s*', '', name)
    name = re.sub(r'\(с\s+двумя\s+профилями(?:\s+подготовки)?\)', '', name, flags=re.IGNORECASE)
    name = re.sub(r'\b\d+\s*[-–—]\s*\d+\s*нед\.?\s*', '', name, flags=re.IGNORECASE)
    name = re.sub(r'(?:ауд\.?\s*\d+|\d+\s*ауд\.?)', '', name, flags=re.IGNORECASE)
    # Убираем шифр группы Техфака вида "ТХОМ-102БС"
    name = re.sub(r'\b[А-ЯЁA-Z]{2,8}-\d{2,4}[А-ЯЁA-Z]*\b', '', name)
    name = re.sub(r'\s+', ' ', name).strip(' ,;.')

    # Сначала проверяем формат ПФ: "направленность (профиль) «...»"
    prof_m = re.search(r'направленность\s*\(профиль\)\s*(.+)$', name, re.IGNORECASE)
    if not prof_m:
        prof_m = re.search(r'\((?:направленность\s*)?(?:профиль\s+)?([^)]+)\)', name, re.IGNORECASE)
    profile_raw = prof_m.group(1).strip(' «»"') if prof_m else ''
    profile_raw = re.sub(r'^(?:направленность|профиль)\s+', '', profile_raw, flags=re.IGNORECASE).strip(' «»"')

    # Отделяем базовое направление до "направленность" / "(профиль" / "(общий профиль"
    base_dir = re.sub(r'(?:,?\s*направленность|\(\s*(?:направленность|профиль|общий\s+профиль)).*$', '', name, flags=re.IGNORECASE).strip(' ,;.')
    base_dir = re.sub(r'[«»"]', '', base_dir).strip()

    if not base_dir and not profile_raw:
        return None, None, None

    low_base = base_dir.lower()
    low_prof = profile_raw.lower()

    if 'прикладная математика' in low_base:
        group_title = f'Прикладная математика и информатика ({course} курс)'
    elif 'экология' in low_base:
        group_title = f'Экология и природопользование ({course} курс)'
    elif 'биология' in low_base and 'педагогическое' not in low_base:
        group_title = f'Биология ({course} курс)'
    elif 'экономика' in low_base:
        group_title = f'Экономика ({course} курс)'
    elif 'юриспруденция' in low_base:
        group_title = f'Юриспруденция ({course} курс)'
    elif 'технология художественной обработки' in low_base:
        group_title = f'Технология худ. обработки материалов ({course} курс)'
    elif 'психолого-педагогическое' in low_base:
        if 'психология и социальная' in low_prof:
            group_title = f'Психология и социальная педагогика ({course} курс)'
        elif profile_raw:
            clean_p = re.sub(r'[«»"]', '', profile_raw).strip()
            group_title = f'{clean_p} ({course} курс)'
        else:
            group_title = f'Психолого-педагогическое образование ({course} курс)'
    elif 'педагогическое' in low_base:
        if 'иностранный' in low_prof and 'родного языка' in low_prof:
            group_title = f'Иностранный язык и Родной язык и литература ({course} курс)'
        elif 'дошкольное' in low_prof and 'начальное' in low_prof:
            group_title = f'Дошкольное образование и Начальное образование ({course} курс)'
        elif 'физ' in low_prof and 'спорт' in low_prof:
            group_title = f'Пед. образование: Физ. культура и спорт ({course} курс)'
        elif 'физ' in low_prof:
            group_title = f'Педагогическое образование: Физ. культура ({course} курс)'
        elif 'биология' in low_prof and 'химия' in low_prof:
            group_title = f'Пед. образование: Биология и Химия ({course} курс)'
        elif profile_raw:
            clean_p = re.sub(r'[«»"]', '', profile_raw)
            clean_p = re.sub(r'\s*,\s*', ' и ', clean_p).strip()
            group_title = f'{clean_p} ({course} курс)'
        else:
            group_title = f'Педагогическое образование ({course} курс)'
    else:
        clean_label = (
            f'{base_dir}: {profile_raw}'
            if profile_raw and profile_raw.lower() not in low_base and 'общий профиль' not in low_prof
            else base_dir
        )
        clean_label = re.sub(r'[«»"]', '', clean_label).strip()
        group_title = f'{clean_label} ({course} курс)'

    return course, group_title, practice_range


def _clean_lesson_type(type_raw):
    t = re.sub(r'Лвб', 'Лаб', str(type_raw or ''), flags=re.IGNORECASE)
    t = re.sub(r'\bпоток(?:\s+(?:с\s+)?[А-Яа-яЁёA-Za-z0-9+]+(?:\s+[а-яё]+)?)?', '', t, flags=re.IGNORECASE)
    t = re.sub(r'^[\s\-–—.,;]+', '', t)
    t = re.sub(r'\s*\.\s*', ', ', t)
    t = re.sub(r'\s+', ' ', t).strip(' ,;-–—.')
    return t or 'ЛК, ПЗ'


def split_sub_segments(weeks_str, type_raw, default_room=''):
    """Разбивает сложную скобку на список кортежей (weeks_str, lesson_type, sub_room)."""
    type_fixed = re.sub(r'Лвб', 'Лаб', str(type_raw or ''), flags=re.IGNORECASE)
    cleaned = re.sub(r'\bпоток(?:\s+(?:с\s+)?[А-Яа-яЁёA-Za-z0-9+]+(?:\s+[а-яё]+)?)?', '', type_fixed, flags=re.IGNORECASE)
    cleaned = re.sub(r'^[\s\-–—]+', '', cleaned)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip(' ,;-–—')

    # Вариант 1 (ФЭП / ЕМФ / ПФ): "(1-9 ЛК 423 ауд., 10-16 ПР 422 ауд.)" или "(1-8 1 п/г ЛК, 9-16 2 п/г ПЗ)"
    sub_m = re.search(
        r'^(.*?),\s*(\d+(?:\s*[-–—]\s*\d+)?(?:\s*,\s*\d+(?:\s*[-–—]\s*\d+)?)*)\s*([-–—]?\s*(?:(?:\d+|[IІVХX]+)\s*(?:п/г|подгр(?:уппа)?\.?)|ЛК|ПЗ|Лаб|ЛАБ|ЛР|ПР|Сем).*)$',
        cleaned,
        re.IGNORECASE,
    )
    if sub_m:
        t1_raw = sub_m.group(1)
        w2 = re.sub(r'\s+', '', sub_m.group(2)).replace('–', '-').replace('—', '-')
        t2_raw = sub_m.group(3)
        w1 = re.sub(r'\s+', '', weeks_str).replace('–', '-').replace('—', '-')

        r1, r2 = default_room, default_room
        rm1 = ROOM_RE.search(t1_raw)
        if rm1:
            r1 = normalize_room_str(rm1.group(0))
            t1_raw = (t1_raw[:rm1.start()] + ' ' + t1_raw[rm1.end():]).strip()
        rm2 = ROOM_RE.search(t2_raw)
        if rm2:
            r2 = normalize_room_str(rm2.group(0))
            t2_raw = (t2_raw[:rm2.start()] + ' ' + t2_raw[rm2.end():]).strip()
        return [(w1, _clean_lesson_type(t1_raw), r1), (w2, _clean_lesson_type(t2_raw), r2)]

    # Вариант 2 (ЕМФ без запятой): "(2-4,9 ЛК поток 5-6,8,10-15 ПЗ)"
    sub_m2 = re.search(
        r'^(ЛК|ПЗ|Лаб|ЛАБ|ЛР|ПР|Сем)\s+(\d+(?:\s*[-–—]\s*\d+)?(?:\s*,\s*\d+(?:\s*[-–—]\s*\d+)?)*)\s*([-–—]?\s*(?:ЛК|ПЗ|Лаб|ЛАБ|ЛР|ПР|Сем).*)$',
        cleaned,
        re.IGNORECASE,
    )
    if sub_m2:
        t1 = _clean_lesson_type(sub_m2.group(1))
        w2 = re.sub(r'\s+', '', sub_m2.group(2)).replace('–', '-').replace('—', '-')
        t2 = _clean_lesson_type(sub_m2.group(3))
        w1 = re.sub(r'\s+', '', weeks_str).replace('–', '-').replace('—', '-')
        return [(w1, t1, default_room), (w2, t2, default_room)]

    # Одиночный блок (проверяем, не осталась ли аудитория внутри скобки)
    sub_room = default_room
    rm = ROOM_RE.search(cleaned)
    if rm:
        sub_room = normalize_room_str(rm.group(0))
        cleaned = (cleaned[:rm.start()] + ' ' + cleaned[rm.end():]).strip()

    w_norm = re.sub(r'\s+', '', weeks_str).replace('–', '-').replace('—', '-')
    return [(w_norm, _clean_lesson_type(cleaned), sub_room)]


def _extract_subject_teacher_room(pre_text):
    """
    Разбирает фрагмент текста ДО скобки с неделями на (subject, teacher, room, trailing_type).
    Поддерживает все стили: ЕМФ, ПФ, ФЭП, ТФ.
    """
    txt = re.sub(r'\s+', ' ', str(pre_text or '')).strip(' ,;-–—/')
    # Убираем случайное время в начале ячейки (например "15.05 ОБЩАЯ ФИЗИЧЕСКАЯ ПОДГОТОВКА" в ПФ)
    txt = re.sub(r'^\d{1,2}\.\d{2}\s+', '', txt).strip()

    room_clean = ''
    teacher_clean = ''
    trailing_type = ''

    # Проверяем, не стоит ли тип занятия прямо перед скобкой с неделями (ТФ: "ПЗ (9-16)")
    m_trail_t = re.search(r'(?:^|\s)(ЛК|ПЗ|ЛАБ|Лаб|ЛР|ПР|Сем)\.?$', txt, re.IGNORECASE)
    if m_trail_t:
        trailing_type = m_trail_t.group(1)
        txt = txt[:m_trail_t.start()].strip(' ,;-–—/')

    room_m = ROOM_RE.search(txt)
    if room_m:
        room_clean = normalize_room_str(room_m.group(0))
        txt = (txt[: room_m.start()] + ' ' + txt[room_m.end() :]).strip(' ,;-–—/')
        txt = re.sub(r'\s+', ' ', txt).strip()

    t_matches = list(TEACHER_FULL_RE.finditer(txt))
    if t_matches:
        last_t = t_matches[-1]
        if last_t.end() >= len(txt) - 2 and last_t.start() > 0:
            candidate_subj = txt[: last_t.start()].strip(' ,;-–—/')
            if len(candidate_subj) >= 2:
                teacher_clean = clean_teacher_str(last_t.group(0))
                txt = candidate_subj

    txt = re.sub(r'\bк\s+анд\.', 'канд.', txt, flags=re.IGNORECASE)
    t_matches_retry = list(TEACHER_FULL_RE.finditer(txt))
    if not teacher_clean and t_matches_retry:
        last_t = t_matches_retry[-1]
        if last_t.end() >= len(txt) - 2 and last_t.start() > 0:
            candidate_subj = txt[: last_t.start()].strip(' ,;-–—/')
            if len(candidate_subj) >= 2:
                teacher_clean = clean_teacher_str(last_t.group(0))
                txt = candidate_subj

    if txt.isupper() and len(txt) > 5:
        words = txt.split(' ')
        formatted_words = []
        for idx_w, w in enumerate(words):
            if re.match(r'^(?:[IVX]+|Ч\.\d+|ВНД|ГТО|РФ|РБ|СССР|ОТКД)$', w):
                formatted_words.append(w)
            elif idx_w == 0:
                formatted_words.append(w.capitalize())
            else:
                formatted_words.append(w.lower())
        txt = ' '.join(formatted_words)

    return txt.strip(' ,;-–—/'), teacher_clean, room_clean, trailing_type


def _extract_week_block_parts(match_obj):
    """Извлекает список пар (weeks_str, type_raw) из одного совпадения WEEK_BLOCK_RE."""
    if match_obj.group('w1'):
        return [(match_obj.group('w1'), match_obj.group('t1') or '')]
    if match_obj.group('w2'):
        pairs = [(match_obj.group('w2'), match_obj.group('t2') or '')]
        rest2 = (match_obj.group('rest2') or '').strip(' ,;-–—')
        # Поддержка ТФ вида "(ЛК 1-9, ПЗ 11-13)"
        if rest2:
            for m_sub in re.finditer(
                r'(' + _TYPE_TOKEN + r'(?:[\s.,/]+' + _TYPE_TOKEN + r')*)\s*[-–—]?\s*(' + _WEEKS_EXPR + r')',
                rest2,
                re.IGNORECASE,
            ):
                pairs.append((m_sub.group(2), m_sub.group(1)))
        return pairs
    if match_obj.group('w3'):
        return [(match_obj.group('w3'), '')]
    return []


def parse_cell_lessons(cell_text):
    """
    Универсальный парсер ячейки таблицы расписания:
    поддерживает форматы ЕМФ, ПФ, ФЭП и ТФ (включая (ЛАБ 3-6), / 251, (спортивный зал),
    несколько скобок на один предмет, несколько пар через перенос строки или '//').
    """
    flat = re.sub(r'\s+', ' ', str(cell_text or '')).strip()
    if not flat or flat in ('-', '—', '–'):
        return []

    matches = list(WEEK_BLOCK_RE.finditer(flat))
    if not matches:
        # Фолбэк для редкого формата ТФ без скобок: "15-17 Машиноведение ЛАБ. Асылов А.Ф. / 250"
        m_plain = re.match(
            r'^(' + _WEEKS_EXPR + r')\s+(.+?)\s+(' + _TYPE_TOKEN + r'(?:[\s.,/]+' + _TYPE_TOKEN + r')*)\.?\s+(.+)$',
            flat,
            re.IGNORECASE,
        )
        if m_plain:
            w_raw, subj_raw, type_raw, tail_raw = m_plain.groups()
            room_clean = ''
            rm = ROOM_RE.search(tail_raw)
            if rm:
                room_clean = normalize_room_str(rm.group(0))
                tail_raw = (tail_raw[:rm.start()] + ' ' + tail_raw[rm.end():]).strip()
            teacher_clean = clean_teacher_str(tail_raw) or 'Не указан'
            w_norm = re.sub(r'\s+', '', w_raw).replace('–', '-').replace('—', '-')
            return [(subj_raw.strip(), _clean_lesson_type(type_raw), teacher_clean, room_clean or 'Не указана', w_norm)]
        return []

    segments = []
    for i, m in enumerate(matches):
        tail_start = m.end()
        tail_end = matches[i + 1].start() if i + 1 < len(matches) else len(flat)
        between = flat[tail_start:tail_end].strip()

        if i == len(matches) - 1:
            tail_text = between
            next_subj_prefix = ''
        else:
            if '//' in between:
                left_p, right_p = between.split('//', 1)
                tail_text = left_p.strip()
                next_subj_prefix = right_p.strip()
            else:
                teacher_m = list(TEACHER_FULL_RE.finditer(between))
                room_m = list(ROOM_RE.finditer(between))

                if teacher_m:
                    first_t = teacher_m[0]
                    before_t = between[: first_t.start()].strip(' ,;-–—')
                    before_t_no_room = ROOM_RE.sub('', before_t).strip(' ,;-–—')
                    if not before_t_no_room:
                        split_pos = first_t.end()
                        after_t = between[split_pos:]
                        imm_room = re.match(r'^\s*' + ROOM_RE.pattern, after_t, re.IGNORECASE)
                        if imm_room:
                            split_pos += imm_room.end()
                        tail_text = between[:split_pos].strip()
                        next_subj_prefix = between[split_pos:].strip()
                    else:
                        imm_room_start = re.match(r'^\s*' + ROOM_RE.pattern, between, re.IGNORECASE)
                        if imm_room_start:
                            tail_text = between[: imm_room_start.end()].strip()
                            next_subj_prefix = between[imm_room_start.end() :].strip()
                        else:
                            tail_text = ''
                            next_subj_prefix = between
                elif room_m:
                    imm_room_start = re.match(r'^\s*' + ROOM_RE.pattern, between, re.IGNORECASE)
                    if imm_room_start:
                        tail_text = between[: imm_room_start.end()].strip()
                        next_subj_prefix = between[imm_room_start.end() :].strip()
                    else:
                        split_pos = room_m[0].end()
                        tail_text = between[:split_pos].strip()
                        next_subj_prefix = between[split_pos:].strip()
                else:
                    tail_text = ''
                    next_subj_prefix = between

        segments.append({'match': m, 'tail': tail_text, 'next_subj': next_subj_prefix})

    raw_entries = []
    for i, seg in enumerate(segments):
        m = seg['match']
        pre_raw = flat[: m.start()] if i == 0 else segments[i - 1]['next_subj']
        subj, teacher_from_pre, room_from_pre, trailing_type = _extract_subject_teacher_room(pre_raw)

        tail = seg['tail']
        room_clean = room_from_pre
        room_m = ROOM_RE.search(tail)
        if room_m:
            room_clean = normalize_room_str(room_m.group(0))
            tail_no_room = (tail[: room_m.start()] + ' ' + tail[room_m.end() :]).strip(' ,;-–—/')
        else:
            tail_no_room = tail.strip(' ,;-–—/')

        teacher_from_tail = clean_teacher_str(tail_no_room)
        teacher_clean = teacher_from_tail or teacher_from_pre

        wb_parts = _extract_week_block_parts(m)
        for w_raw, t_raw in wb_parts:
            eff_type = t_raw or trailing_type
            raw_entries.append({
                'subject': subj,
                'weeks_raw': w_raw,
                'type_raw': eff_type,
                'teacher': teacher_clean,
                'room': room_clean,
            })

    # Наследование предмета вперёд (если у того же предмета 2 скобки подряд: "Философия (2-6 ЛК) 421 ауд. (12-17 ПР) 365 ауд." или "(ЛК 2-6) (ПЗ 9)")
    for i in range(1, len(raw_entries)):
        if not raw_entries[i]['subject'] and raw_entries[i - 1]['subject']:
            raw_entries[i]['subject'] = raw_entries[i - 1]['subject']

    # Наследование аудитории и преподавателя назад (если указаны только у последней пары в ячейке)
    for i in range(len(raw_entries) - 2, -1, -1):
        if not raw_entries[i]['room'] and raw_entries[i + 1]['room']:
            raw_entries[i]['room'] = raw_entries[i + 1]['room']
        if not raw_entries[i]['teacher'] and raw_entries[i + 1]['teacher']:
            raw_entries[i]['teacher'] = raw_entries[i + 1]['teacher']

    # Наследование аудитории вперёд (если у 2-й пары в той же ячейке кабинет не дублируется)
    for i in range(1, len(raw_entries)):
        if not raw_entries[i]['room'] and raw_entries[i - 1]['room']:
            raw_entries[i]['room'] = raw_entries[i - 1]['room']

    result = []
    for ent in raw_entries:
        if not ent['subject']:
            continue
        for w_str, l_type, sub_room in split_sub_segments(ent['weeks_raw'], ent['type_raw'], default_room=ent['room']):
            result.append((
                ent['subject'],
                l_type,
                ent['teacher'] or 'Не указан',
                sub_room or ent['room'] or 'Не указана',
                w_str,
            ))
    return result


def convert_doc_to_docx_if_needed(file_path):
    """Если передан старый .doc, пытается конвертировать его в .docx через LibreOffice/soffice."""
    if not file_path.lower().endswith('.doc') or file_path.lower().endswith('.docx'):
        return file_path, None

    office_bin = shutil.which('libreoffice') or shutil.which('soffice')
    if not office_bin:
        return None, (
            '⚠️ <b>Файл в старом формате .doc, а на сервере не установлен LibreOffice для автоконвертации.</b>\n\n'
            'Открой файл в Word / Google Документах, нажми <b>«Сохранить как → Документ Word (*.docx)»</b> '
            'и отправь полученный файл <code>.docx</code> сюда.'
        )

    out_dir = tempfile.mkdtemp()
    try:
        subprocess.run(
            [office_bin, '--headless', '--convert-to', 'docx', '--outdir', out_dir, file_path],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
        base_name = os.path.splitext(os.path.basename(file_path))[0] + '.docx'
        converted_path = os.path.join(out_dir, base_name)
        if os.path.exists(converted_path):
            return converted_path, None
        shutil.rmtree(out_dir, ignore_errors=True)
        return None, '❌ Не удалось сконвертировать .doc в .docx.'
    except Exception as e:
        shutil.rmtree(out_dir, ignore_errors=True)
        return None, f'❌ Ошибка конвертации .doc: <code>{esc(e)}</code>'


def parse_schedule_docx_file(docx_path, default_faculty='ЕМФ'):
    """
    Читает .docx файл расписания СИ УУНиТ (ЕМФ, ПФ, ФЭП, ТФ) и возвращает:
    (records_list, practice_dict, semester_title, detected_faculty)
    """
    doc = docx.Document(docx_path)

    semester_title = ''
    detected_faculty = None
    for p in doc.paragraphs:
        t = re.sub(r'\s+', ' ', p.text or '').strip()
        if not detected_faculty:
            detected_faculty = detect_faculty_from_text(t)
        if 'полугодие' in t.lower() or 'учебного года' in t.lower():
            if not semester_title:
                semester_title = t

    faculty_code = detected_faculty or default_faculty or 'ЕМФ'
    records = []
    practice_dict = {}

    for table in doc.tables:
        grid = build_logical_grid(table)
        if len(grid) < 2:
            continue

        header_row_idx = None
        col_groups = {}
        col_default_rooms = {}
        for r_idx in range(min(4, len(grid))):
            row_tcs = grid[r_idx]
            found_any = False
            temp_cols = {}
            for c_idx, tc in enumerate(row_tcs):
                txt = get_tc_clean_text(tc)
                crs, grp_title, prac_range = parse_column_header(txt)
                if crs and grp_title:
                    temp_cols[c_idx] = (crs, grp_title)
                    found_any = True
                    if prac_range:
                        practice_dict[grp_title] = list(range(prac_range[0], prac_range[1] + 1))
            if found_any:
                header_row_idx = r_idx
                col_groups = temp_cols
                if r_idx + 1 < len(grid):
                    next_row = grid[r_idx + 1]
                    for c_idx in col_groups:
                        if c_idx < len(next_row):
                            sub_txt = get_tc_clean_text(next_row[c_idx]).strip()
                            rm_m = re.search(r'(?:ауд\.?\s*(\d+)|(\d+)\s*ауд)', sub_txt, re.IGNORECASE)
                            if rm_m:
                                col_default_rooms[c_idx] = f'ауд. {rm_m.group(1) or rm_m.group(2)}'
                break

            # Поддержка двухстрочной шапки (как на ФЭП: 1-я строка — "2 курс", 2-я строка — "Направление ... 365 ауд.")
            if r_idx + 1 < len(grid):
                next_row_tcs = grid[r_idx + 1]
                found_two_row = False
                temp_cols_2 = {}
                temp_rooms_2 = {}
                for c_idx, tc in enumerate(row_tcs):
                    top_txt = get_tc_clean_text(tc)
                    bot_txt = get_tc_clean_text(next_row_tcs[c_idx]) if c_idx < len(next_row_tcs) else ''
                    combined_txt = f'{top_txt} {bot_txt}'.strip()
                    crs, grp_title, prac_range = parse_column_header(combined_txt)
                    if crs and grp_title:
                        temp_cols_2[c_idx] = (crs, grp_title)
                        found_two_row = True
                        if prac_range:
                            practice_dict[grp_title] = list(range(prac_range[0], prac_range[1] + 1))
                        rm_m = re.search(r'(?:ауд\.?\s*(\d+)|(\d+)\s*ауд)', bot_txt, re.IGNORECASE)
                        if rm_m:
                            room_num = rm_m.group(1) or rm_m.group(2)
                            temp_rooms_2[c_idx] = f'ауд. {room_num}'
                if found_two_row:
                    header_row_idx = r_idx + 1
                    col_groups = temp_cols_2
                    col_default_rooms = temp_rooms_2
                    break

        if header_row_idx is None or not col_groups:
            continue

        header_data_start_col = min(col_groups.keys())
        current_day = None
        current_time_slot = None
        last_col_offset = 0

        for r_idx in range(header_row_idx + 1, len(grid)):
            row_tcs = grid[r_idx]
            if len(row_tcs) < 3:
                continue

            # Проверяем столбцы метаданных (0..min(3, header_data_start_col)) на день недели и время пары
            meta_scan_limit = min(len(row_tcs), max(3, header_data_start_col))
            day_candidate = None
            for m_c in range(min(2, len(row_tcs))):
                cand = normalize_day_name(get_tc_clean_text(row_tcs[m_c]))
                if cand:
                    day_candidate = cand
                    break

            if day_candidate and day_candidate != current_day:
                current_day = day_candidate
                current_time_slot = None

            found_time_slot = None
            time_end_col = None
            for m_c in range(meta_scan_limit):
                ts = normalize_time_slot(get_tc_clean_text(row_tcs[m_c]))
                if ts:
                    found_time_slot = ts
                    tc_time = row_tcs[m_c]
                    end_c = m_c
                    while end_c + 1 < len(row_tcs) and row_tcs[end_c + 1] is tc_time:
                        end_c += 1
                    time_end_col = end_c
                    break

            if found_time_slot:
                current_time_slot = found_time_slot
                # Компенсация сдвига столбцов, если в строке данных ячейка времени имеет лишний gridSpan (как в ЕМФ Пед. обр.)
                col_offset = (time_end_col + 1) - header_data_start_col
                if col_offset < 0:
                    col_offset = 0
                last_col_offset = col_offset
            else:
                col_offset = last_col_offset

            if not current_day or not current_time_slot:
                continue

            seen_tcs = set()
            for c_idx, (crs, grp_title) in col_groups.items():
                actual_c_idx = c_idx + col_offset
                if actual_c_idx >= len(row_tcs):
                    continue
                tc = row_tcs[actual_c_idx]
                tc_key = (grp_title, id(tc))
                if tc is None or tc_key in seen_tcs:
                    continue
                seen_tcs.add(tc_key)

                cell_txt = get_tc_clean_text(tc)
                lessons = parse_cell_lessons(cell_txt)
                default_room = col_default_rooms.get(c_idx, 'Не указана')
                for subj, l_type, teacher, room, weeks_str in lessons:
                    final_room = room if room != 'Не указана' else default_room
                    records.append({
                        'faculty': faculty_code,
                        'course': crs,
                        'group': grp_title,
                        'day': current_day,
                        'time': current_time_slot,
                        'subject': subj,
                        'type': l_type,
                        'teacher': teacher,
                        'room': final_room,
                        'weeks': weeks_str,
                    })

    return records, practice_dict, semester_title, faculty_code


# ==============================================================================
# ПАРСЕР РАСПИСАНИЯ ЭКЗАМЕНАЦИОННОЙ СЕССИИ (.DOCX / .DOC)
# ==============================================================================
SESSION_DATE_RE = re.compile(r'(\d{1,2}\.\d{1,2}\.(?:\d{4}|\d{2}))')
# Типы событий сессии: экзамен, зачёт, диф. зачёт, консультация (включая сокращение «конс.» и любые падежи)
SESSION_TYPE_RE = re.compile(
    r'(?<![а-яёa-z])(?:'
    r'консультаци(?:я|и|ю|ей|й|ям|ями|ях)?'
    r'|конс\.?(?![а-яёa-z])'
    r'|экзамен(?:а|у|ом|е|ы|ов|ам|ами|ах)?'
    r'|диф\.?\s*зач[её]т(?:а|у|ом|е|ы|ов|ам|ами|ах)?'
    r'|зач[её]т(?:а|у|ом|е|ы|ов|ам|ами|ах)?'
    r')(?![а-яёa-z])',
    re.IGNORECASE,
)
SESSION_TIME_RE = re.compile(r'\b(\d{1,2}[:.]\d{2})\b')
# Время ищем так, чтобы не принять дату «12.01.2027» за время «12:01»
SESSION_TIME_SEARCH_RE = re.compile(r'(?<![\d.])(\d{1,2})\s*[:.]\s*(\d{2})(?![\d.])')


def _find_time_in_text(text):
    """Ищет первое корректное время ЧЧ:ММ в строке. Возвращает (HH:MM, match) или ('', None)."""
    for m in SESSION_TIME_SEARCH_RE.finditer(str(text or '')):
        h, mi = int(m.group(1)), int(m.group(2))
        if 0 <= h <= 23 and 0 <= mi <= 59:
            return f'{h:02d}:{mi:02d}', m
    return '', None


def _classify_session_type(raw_type):
    """Приводит тип события сессии из ячейки/подписи к единому виду."""
    low = re.sub(r'\s+', ' ', str(raw_type or '')).strip().lower()
    if not low:
        return 'Экзамен'
    if 'консульт' in low or re.search(r'(?<![а-яёa-z])конс\.?(?![а-яёa-z])', low):
        return 'Консультация'
    if 'диф' in low and 'зач' in low:
        return 'Диф. зачёт'
    if 'зач' in low:
        if 'оценк' in low:
            return 'Зачёт с оценкой'
        return 'Зачёт'
    if 'экзам' in low:
        return 'Экзамен'
    return _normalize_attestation_type(raw_type)


def _parse_labeled_date_entries(text, default_type='Экзамен'):
    """Разбирает строку с одной или несколькими датами и подписями типов:
    «Консультация 10.01.2027 14:00, Экзамен 12.01.2027 08:00» -> список записей."""
    raw = str(text or '')
    date_matches = list(SESSION_DATE_RE.finditer(raw))
    if not date_matches:
        return []
    type_matches = list(SESSION_TYPE_RE.finditer(raw))
    results = []
    for idx, dm in enumerate(date_matches):
        ds = _normalize_session_date(dm.group(1))
        if not ds:
            continue
        ex_type = default_type
        if type_matches:
            def _dist(tm):
                return min(abs(tm.start() - dm.end()), abs(dm.start() - tm.end()))
            best_t = min(type_matches, key=_dist)
            ex_type = _classify_session_type(best_t.group(0))
        seg_end = date_matches[idx + 1].start() if idx + 1 < len(date_matches) else len(raw)
        seg = raw[dm.end():seg_end]
        tm_val, _ = _find_time_in_text(seg)
        if not tm_val:
            prev_end = date_matches[idx - 1].end() if idx > 0 else 0
            pre_seg = raw[max(prev_end, dm.start() - 14):dm.start()]
            tm_val, _ = _find_time_in_text(pre_seg)
        results.append({'date': ds, 'type': ex_type, 'time': tm_val})
    return results


def _normalize_session_date(raw_date_str):
    parts = str(raw_date_str or '').strip().split('.')
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return None
    d, m, y = parts[0].zfill(2), parts[1].zfill(2), parts[2]
    if len(y) == 2:
        y = '20' + y
    normalized = f'{d}.{m}.{y}'
    try:
        datetime.strptime(normalized, '%d.%m.%Y')
    except ValueError:
        return None
    return normalized


def is_session_docx_file(docx_path):
    """Определяет, является ли .docx файл расписанием экзаменационной сессии или графиком зачётов/экзаменов."""
    doc = docx.Document(docx_path)
    for p in doc.paragraphs[:25]:
        low = (p.text or '').lower()
        if any(k in low for k in (
            'сесси', 'экзаменацион', 'график зачет', 'график зачёт', 'перечень зачет', 'перечень зачёт',
            'график консультац', 'расписание консультац', 'консультации к экзамен',
        )):
            return True
    for tbl in doc.tables[:3]:
        for row in tbl.rows[:3]:
            row_txt = ' '.join((c.text or '').lower() for c in row.cells)
            if (
                'дата проведения' in row_txt
                or 'форма аттестации' in row_txt
                or ('консультац' in row_txt and ('экзамен' in row_txt or 'дата' in row_txt or 'время' in row_txt))
                or ('конс.' in row_txt and ('экзамен' in row_txt or 'дата' in row_txt))
            ):
                return True
    return False


def _extract_session_default_times(doc):
    """Извлекает время по умолчанию из подвала документа (например: 14:00 консультация, суббота - 10:00, 08:00 экзамен)."""
    cons_weekday = '14:00'
    cons_saturday = '10:00'
    exam_default = '08:00'

    full_lines = [p.text for p in doc.paragraphs if (p.text or '').strip()]
    joined = ' '.join(full_lines)

    m_cons = re.search(r'(\d{1,2}[:.]\d{2})\s*[-–—]?\s*консультац', joined, re.IGNORECASE)
    if m_cons:
        cons_weekday = normalize_hhmm_time(m_cons.group(1)) or cons_weekday
    m_sat = re.search(r'суббот[аеу]?\s*[-–—]?\s*(\d{1,2}[:.]\d{2})', joined, re.IGNORECASE)
    if m_sat:
        cons_saturday = normalize_hhmm_time(m_sat.group(1)) or cons_saturday
    m_ex = re.search(r'(\d{1,2}[:.]\d{2})\s*[-–—]?\s*экзамен', joined, re.IGNORECASE)
    if m_ex:
        exam_default = normalize_hhmm_time(m_ex.group(1)) or exam_default

    return cons_weekday, cons_saturday, exam_default


def _clean_session_subject_prefix(raw_prefix):
    """Извлекает название предмета из текста перед типом события («Математика (консультация) ...»)."""
    s = str(raw_prefix or '')
    s = re.sub(r'^\s*\d+[.)]\s*', '', s)
    s = SESSION_TYPE_RE.sub(' ', s)
    s = s.strip(' \t\r\n,.;:-–—(/\\')
    s = re.sub(r'\s+', ' ', s)
    if not s or not re.search(r'[А-Яа-яЁёA-Za-z]', s):
        return ''
    # Отбрасываем «префиксы», состоящие только из времени/кабинетов/групп
    if re.search(r'\bауд\.?\b', s, re.IGNORECASE) or re.fullmatch(r'[\d\s.:/,\-–—]+', s):
        return ''
    return s


def _parse_session_cell_entries(cell_text):
    """Разбирает ячейку таблицы сессии на список кортежей (exam_type, subject_name, teacher, room, explicit_time).
    Поддерживает как одиночные записи, так и несколько записей в одной ячейке:
      «Консультация 14:00 ауд. 206 Иванов И.И. Экзамен 08:00 ауд. 301 Иванов И.И.»
      «Математика (консультация) 14:00 ауд. 206 Иванов И.И.»
      «Математика конс. 14:00 ... экзамен 08:00 ...»
    """
    raw = str(cell_text or '').replace('\r', '\n').strip()
    if not raw or raw in ('-', '—', '–'):
        return []

    type_matches = list(SESSION_TYPE_RE.finditer(raw))
    if not type_matches:
        return []

    prefix_subject = _clean_session_subject_prefix(raw[:type_matches[0].start()])
    last_subject = ''
    results = []

    for idx, m_type in enumerate(type_matches):
        seg_start = m_type.start()
        seg_end = type_matches[idx + 1].start() if idx + 1 < len(type_matches) else len(raw)
        chunk = raw[seg_start:seg_end].strip()

        exam_type = _classify_session_type(m_type.group(0))
        cleaned = SESSION_TYPE_RE.sub('', chunk, count=1).strip()
        cleaned = re.sub(r'\bауд\.?\s+ауд\.?\s*', 'ауд. ', cleaned, flags=re.IGNORECASE)

        explicit_time, m_t = _find_time_in_text(cleaned)
        if m_t is not None:
            cleaned = (cleaned[:m_t.start()] + ' ' + cleaned[m_t.end():]).strip()

        room = ''
        m_r = ROOM_RE.search(cleaned)
        if m_r:
            room = normalize_room_str(m_r.group(0))
            cleaned = (cleaned[:m_r.start()] + ' ' + cleaned[m_r.end():]).strip()

        flat = re.sub(r'\s+', ' ', cleaned).strip(' ,;-–—/')
        teacher = ''
        t_matches = list(TEACHER_FULL_RE.finditer(flat))
        if t_matches:
            last_t = t_matches[-1]
            teacher = clean_teacher_str(last_t.group(0))
            subj = flat[:last_t.start()].strip(' ,;-–—/')
            tail = flat[last_t.end():].strip(' ,;-–—/')
            if not subj and tail:
                subj = tail
        else:
            subj = flat

        subj = re.sub(r'^[(\[]\s*', '', subj).strip(' )]')
        subj = re.sub(r'^[\s.,;:/\-–—]+', '', subj).strip()
        if not subj:
            if idx == 0 and prefix_subject:
                subj = prefix_subject
            elif last_subject:
                subj = last_subject
        subj = re.sub(r'^[\s.,;:/\-–—]+', '', subj).strip()

        if subj:
            last_subject = subj
            results.append((exam_type, subj, teacher, room, explicit_time))

    return results


def _normalize_attestation_type(raw_type):
    low = re.sub(r'\s+', ' ', str(raw_type or '')).strip().lower()
    if 'экзамен' in low:
        return 'Экзамен'
    if 'зач' in low or 'зачёт' in low:
        if 'оценк' in low or 'диф' in low:
            return 'Зачёт с оценкой'
        return 'Зачёт'
    if 'курсов' in low:
        return 'Курсовая работа'
    if 'консульт' in low:
        return 'Консультация'
    cleaned = re.sub(r'\s+', ' ', str(raw_type or '')).strip()
    return cleaned.capitalize() if cleaned else 'Экзамен'


def _extract_academic_year_pair(doc):
    for p in doc.paragraphs[:25]:
        txt = p.text or ''
        m = re.search(r'(20\d{2})\s*[-–—/]\s*(20\d{2})', txt)
        if m:
            y1, y2 = int(m.group(1)), int(m.group(2))
            if y2 == y1 + 1:
                return y1, y2
    return None


def _fix_session_date_year(date_str, acad_years):
    if not acad_years or not date_str:
        return date_str
    parts = date_str.split('.')
    if len(parts) != 3 or not parts[1].isdigit():
        return date_str
    y1, y2 = acad_years
    month = int(parts[1])
    expected_year = str(y1 if month >= 9 else y2)
    return f'{parts[0]}.{parts[1]}.{expected_year}'


def _logical_row_unique_cells(row_tcs):
    """Возвращает уникальные ячейки строки слева направо с учётом vMerge (gridSpan не дублируется)."""
    seen = set()
    vals = []
    for tc in row_tcs:
        if tc is None:
            vals.append('')
            continue
        if id(tc) not in seen:
            seen.add(id(tc))
            vals.append(re.sub(r'\s+', ' ', get_tc_clean_text(tc)).strip())
    return vals


def _parse_session_attestation_tables(doc, faculty_code):
    """
    Парсит формат «График зачетов и экзаменов» (и похожие таблицы сессии):
    - Перед таблицей в параграфах указаны «Направление ...» и «Направленность (профиль) ...».
    - Внутри таблицы столбцы: Наименование дисциплины | Форма аттестации | ... | Дата проведения | ФИО преподавателя.
    - Поддерживает дополнительные столбцы «Дата консультации» / «Время консультации» / «Консультация»,
      а также даты консультаций и экзаменов, записанные в одной ячейке с подписями.
    - Внутри таблицы встречаются строки-разделители курсов («1 курс», «3 курс», ...).
    """
    acad_years = _extract_academic_year_pair(doc)
    exams = []
    dir_lines = []
    dir_used_for_table = False
    recent_paras = []

    p_tag = f'{W_NS}p'
    tbl_tag = f'{W_NS}tbl'
    t_tag = f'{W_NS}t'

    for child in doc.element.body:
        if child.tag == p_tag:
            txt = re.sub(r'\s+', ' ', ''.join(el.text or '' for el in child.iter(t_tag))).strip()
            if not txt:
                continue
            recent_paras.append(txt)
            recent_paras = recent_paras[-3:]
            low = txt.lower()
            is_dir = ('направлени' in low) or bool(re.match(r'^\d{2}\.\d{2}\.\d{2}\b', txt))
            is_prof = ('направленност' in low) or ('профил' in low)
            if is_dir:
                if dir_used_for_table or any('направлени' in d.lower() for d in dir_lines):
                    dir_lines = [txt]
                    dir_used_for_table = False
                else:
                    dir_lines.append(txt)
            elif is_prof:
                if dir_used_for_table:
                    dir_lines = [txt]
                    dir_used_for_table = False
                else:
                    dir_lines.append(txt)
        elif child.tag == tbl_tag:
            tbl = docx.table.Table(child, doc)
            grid = build_logical_grid(tbl)
            if len(grid) < 2:
                recent_paras = []
                continue

            table_context_low = ' '.join(recent_paras + dir_lines).lower()

            # --- Шапка таблицы: склеиваем 1–2 строки заголовка по столбцам сетки ---
            header_labels = {}
            header_end = -1
            header_keywords = (
                'консульт', 'конс.', 'экзамен', 'зач', 'дата', 'время',
                'ауд', 'кабинет', 'преподавател', 'фио', 'дисциплин', 'предмет', 'форма',
            )
            for r_idx in range(min(4, len(grid))):
                row = grid[r_idx]
                uniq_texts = []
                seen_txt = set()
                for tc in row:
                    if tc is None:
                        continue
                    t = re.sub(r'\s+', ' ', get_tc_clean_text(tc)).strip()
                    if t and t not in seen_txt:
                        seen_txt.add(t)
                        uniq_texts.append(t)
                if r_idx > 0:
                    row_joined = ' '.join(uniq_texts)
                    if len(uniq_texts) <= 1 and uniq_texts and re.match(r'^\d\s*курс\b', uniq_texts[0], re.IGNORECASE):
                        break
                    if SESSION_DATE_RE.search(row_joined):
                        break
                    if any(re.fullmatch(r'\d{1,2}', t) for t in uniq_texts):
                        break
                    if not any(k in row_joined.lower() for k in header_keywords):
                        break
                for c_idx, tc in enumerate(row):
                    if tc is None:
                        continue
                    t = re.sub(r'\s+', ' ', get_tc_clean_text(tc)).strip()
                    if not t:
                        continue
                    prev = header_labels.get(c_idx, '')
                    if t not in prev:
                        header_labels[c_idx] = (prev + ' ' + t).strip()
                header_end = r_idx

            if header_end < 0 or not header_labels:
                recent_paras = []
                continue

            # --- Определяем назначение столбцов (с учётом нескольких колонок дат/консультаций) ---
            subj_cols, type_cols, teacher_cols, room_cols, room_cons_cols = [], [], [], [], []
            main_date_cols, cons_date_cols, main_time_cols, cons_time_cols = [], [], [], []
            for c_idx in sorted(header_labels):
                low = header_labels[c_idx].lower().strip()
                if not low:
                    continue
                is_cons = ('консульт' in low) or bool(re.search(r'(?<![а-яёa-z])конс\.?(?![а-яёa-z])', low))
                if 'дисциплин' in low or 'предмет' in low:
                    if not is_cons:
                        subj_cols.append(c_idx)
                elif ('форма' in low or 'аттестац' in low) and not is_cons:
                    type_cols.append(c_idx)
                elif 'преподавател' in low or 'фио' in low or 'педагог' in low:
                    teacher_cols.append(c_idx)
                elif 'дата' in low:
                    if is_cons:
                        cons_date_cols.append(c_idx)
                    else:
                        main_date_cols.append(c_idx)
                elif 'время' in low:
                    if is_cons:
                        cons_time_cols.append(c_idx)
                    else:
                        main_time_cols.append(c_idx)
                elif 'ауд' in low or 'кабинет' in low or 'зал' in low:
                    if is_cons:
                        room_cons_cols.append(c_idx)
                    else:
                        room_cols.append(c_idx)
                elif is_cons:
                    cons_date_cols.append(c_idx)

            if not subj_cols or (not main_date_cols and not cons_date_cols):
                recent_paras = []
                continue

            dir_used_for_table = True
            dir_context = ' '.join(dir_lines).strip()
            current_course = None
            current_group = None
            # Если курс указан в заголовке перед таблицей (а не строкой-разделителем внутри)
            m_ctx_crs = re.search(r'(\d)\s*курс', ' '.join(recent_paras + dir_lines), re.IGNORECASE)
            if m_ctx_crs:
                current_course = int(m_ctx_crs.group(1))
                _, grp_title, _ = parse_column_header(f'{current_course} курс {dir_context}')
                current_group = grp_title or f'{dir_context} ({current_course} курс)'

            for r_idx in range(header_end + 1, len(grid)):
                row = grid[r_idx]
                row_vals = _logical_row_unique_cells(row)
                non_empty = [v for v in row_vals if v]
                if not non_empty:
                    continue

                unique_row_vals = list(dict.fromkeys(non_empty))
                if len(unique_row_vals) == 1:
                    m_crs = re.match(r'^(\d)\s*курс\b', unique_row_vals[0], re.IGNORECASE)
                    if m_crs:
                        current_course = int(m_crs.group(1))
                        _, grp_title, _ = parse_column_header(f'{current_course} курс {dir_context}')
                        current_group = grp_title or f'{dir_context} ({current_course} курс)'
                        continue

                if current_course is None or not current_group:
                    continue

                def _cell(c_idx):
                    if c_idx is None or c_idx < 0 or c_idx >= len(row) or row[c_idx] is None:
                        return ''
                    return get_tc_clean_text(row[c_idx]).strip()

                def _first_nonempty(cols, prefer_date=False):
                    vals = []
                    seen_v = set()
                    for ci in cols:
                        t = _cell(ci)
                        if t and t not in seen_v:
                            seen_v.add(t)
                            vals.append(t)
                    if prefer_date:
                        for v in vals:
                            if SESSION_DATE_RE.search(v):
                                return v
                        return ''
                    return vals[0] if vals else ''

                subj = ''
                for ci in subj_cols:
                    cand = re.sub(r'\s+', ' ', _cell(ci)).strip(' ,;')
                    if cand and re.search(r'[А-Яа-яЁёA-Za-z]{2,}', cand) and not SESSION_DATE_RE.fullmatch(cand):
                        subj = cand
                        break
                if not subj:
                    continue

                raw_type_cell = ' '.join(dict.fromkeys(t for t in (_cell(ci) for ci in type_cols) if t)).strip()
                teacher = ''
                for ci in teacher_cols:
                    cand = clean_teacher_str(_cell(ci))
                    if cand and not SESSION_DATE_RE.search(cand) and re.search(r'[А-Яа-яЁёA-Za-z]{2,}', cand):
                        teacher = cand
                        break

                def _pick_room(cols):
                    for ci in cols:
                        cand = _cell(ci)
                        if not cand:
                            continue
                        norm_r = normalize_room_str(cand)
                        if norm_r and (
                            ROOM_RE.search(cand)
                            or re.search(r'(ауд|зал|каб)', cand, re.IGNORECASE)
                            or not re.search(r'[А-Яа-яЁё]{3,}', cand)
                        ):
                            return norm_r
                    return ''

                room_main = _pick_room(room_cols) if room_cols else ''
                room_cons = _pick_room(room_cons_cols) if room_cons_cols else room_main
                main_time_str = ''
                if main_time_cols:
                    main_time_str, _ = _find_time_in_text(_first_nonempty(main_time_cols))
                cons_time_str = ''
                if cons_time_cols:
                    cons_time_str, _ = _find_time_in_text(_first_nonempty(cons_time_cols))

                types_from_cell = [
                    _classify_session_type(m.group(0)) for m in SESSION_TYPE_RE.finditer(raw_type_cell)
                ]
                distinct_types = list(dict.fromkeys(types_from_cell))
                row_type_default = ''
                if not type_cols:
                    row_type_default = 'Консультация' if (
                        'консультац' in table_context_low or (cons_date_cols and not main_date_cols)
                    ) else 'Экзамен'

                if len(distinct_types) > 1:
                    main_type = distinct_types[0]
                elif raw_type_cell:
                    main_type = _normalize_attestation_type(raw_type_cell)
                elif row_type_default:
                    main_type = row_type_default
                else:
                    main_type = 'Консультация' if (cons_date_cols and not main_date_cols) else 'Экзамен'

                emitted = []

                # Даты основного события (экзамен / зачёт) — могут содержать и подписи консультаций
                main_date_texts = []
                for ci in main_date_cols:
                    t = _cell(ci)
                    if t and t not in main_date_texts:
                        main_date_texts.append(t)
                for txt in main_date_texts:
                    if SESSION_TYPE_RE.search(txt):
                        for ent in _parse_labeled_date_entries(txt, default_type=main_type):
                            if not ent.get('date'):
                                continue
                            ent_room = room_cons if (ent['type'] == 'Консультация' and room_cons_cols) else room_main
                            emitted.append({**ent, 'room': ent_room})
                    else:
                        for dm in SESSION_DATE_RE.finditer(txt):
                            ds = _normalize_session_date(dm.group(1))
                            if not ds:
                                continue
                            tm_val, _ = _find_time_in_text(txt[dm.end():dm.end() + 16])
                            emitted.append({'date': ds, 'type': main_type, 'time': tm_val, 'room': room_main})

                # Отдельные столбцы дат консультаций
                cons_date_texts = []
                for ci in cons_date_cols:
                    t = _cell(ci)
                    if t and t not in cons_date_texts:
                        cons_date_texts.append(t)
                for txt in cons_date_texts:
                    for ent in _parse_labeled_date_entries(txt, default_type='Консультация'):
                        if not ent.get('date'):
                            continue
                        emitted.append({**ent, 'room': room_cons})

                # Время из отдельных столбцов, если в ячейке с датой его не было
                for ent in emitted:
                    if not ent.get('time'):
                        if ent['type'] == 'Консультация':
                            ent['time'] = cons_time_str or (main_time_str if not main_date_cols else '')
                        else:
                            ent['time'] = main_time_str or (cons_time_str if not cons_date_cols else '')

                seen_emit = set()
                for ent in emitted:
                    date_str = _fix_session_date_year(ent['date'], acad_years)
                    emit_key = (date_str, ent['type'], ent.get('time') or '')
                    if emit_key in seen_emit:
                        continue
                    seen_emit.add(emit_key)
                    exams.append({
                        'faculty': faculty_code,
                        'course': current_course,
                        'group': current_group,
                        'exam_date': date_str,
                        'exam_time': ent.get('time') or '',
                        'subject': subj,
                        'exam_type': ent['type'],
                        'teacher': teacher,
                        'room': ent.get('room') or '',
                    })

            recent_paras = []

    return exams


def parse_session_docx_file(docx_path, default_faculty='ЕМФ'):
    """
    Читает .docx файл расписания экзаменационной сессии СИ УУНиТ (поддерживает как шахматку по датам,
    так и формат «График зачетов и экзаменов») и возвращает:
    (exams_list, session_title, detected_faculty)
    """
    doc = docx.Document(docx_path)
    session_title = ''
    detected_faculty = None
    title_parts = []
    for p in doc.paragraphs[:25]:
        t = re.sub(r'\s+', ' ', p.text or '').strip()
        if not t:
            continue
        if not detected_faculty:
            detected_faculty = detect_faculty_from_text(t)
        low = t.lower()
        if any(k in low for k in ('сесси', 'экзаменацион', 'график зачет', 'график зачёт', 'перечень зачет', 'перечень зачёт', 'учебный год')):
            title_parts.append(t)
    session_title = ' '.join(title_parts[:3]).strip()

    faculty_code = detected_faculty or default_faculty or 'ЕМФ'

    # 1. Пробуем формат «График зачетов и экзаменов» (таблицы с дисциплинами, формой аттестации и датой)
    attestation_exams = _parse_session_attestation_tables(doc, faculty_code)
    if attestation_exams:
        return attestation_exams, session_title, faculty_code

    # 2. Классический формат (шахматка: столбцы = группы, строки = даты)
    cons_wd_time, cons_sat_time, exam_def_time = _extract_session_default_times(doc)

    exams = []
    year_counts = {}

    for table in doc.tables:
        grid = build_logical_grid(table)
        if len(grid) < 2:
            continue

        header_row_idx = None
        col_groups = {}
        for r_idx in range(min(3, len(grid))):
            row_tcs = grid[r_idx]
            temp_cols = {}
            for c_idx, tc in enumerate(row_tcs):
                txt = get_tc_clean_text(tc)
                crs, grp_title, _ = parse_column_header(txt)
                if crs and grp_title:
                    temp_cols[c_idx] = (crs, grp_title)
            if temp_cols:
                header_row_idx = r_idx
                col_groups = temp_cols
                break
            if r_idx + 1 < len(grid):
                next_tcs = grid[r_idx + 1]
                temp_cols_2 = {}
                for c_idx, tc in enumerate(row_tcs):
                    top = get_tc_clean_text(tc)
                    bot = get_tc_clean_text(next_tcs[c_idx]) if c_idx < len(next_tcs) else ''
                    crs, grp_title, _ = parse_column_header(f'{top} {bot}'.strip())
                    if crs and grp_title:
                        temp_cols_2[c_idx] = (crs, grp_title)
                if temp_cols_2:
                    header_row_idx = r_idx + 1
                    col_groups = temp_cols_2
                    break

        if header_row_idx is None or not col_groups:
            continue

        for r_idx in range(header_row_idx + 1, len(grid)):
            row_tcs = grid[r_idx]
            if not row_tcs:
                continue
            date_cell_txt = ''
            m_date = None
            for d_c in range(min(2, len(row_tcs))):
                cand_txt = get_tc_clean_text(row_tcs[d_c])
                m_cand = SESSION_DATE_RE.search(cand_txt)
                if m_cand:
                    date_cell_txt = cand_txt
                    m_date = m_cand
                    break
            if not m_date:
                continue

            date_str = _normalize_session_date(m_date.group(1))
            if not date_str:
                continue
            yr_part = date_str[-4:]
            year_counts[yr_part] = year_counts.get(yr_part, 0) + 1
            is_saturday = 'суббот' in date_cell_txt.lower()

            seen_tcs = set()
            for c_idx, (crs, grp_title) in col_groups.items():
                if c_idx >= len(row_tcs):
                    continue
                tc = row_tcs[c_idx]
                if tc is None or (grp_title, id(tc)) in seen_tcs:
                    continue
                seen_tcs.add((grp_title, id(tc)))
                entries = _parse_session_cell_entries(get_tc_clean_text(tc))
                for ex_type, subj, teacher, room, exp_time in entries:
                    if exp_time:
                        ex_time = exp_time
                    elif ex_type == 'Консультация':
                        ex_time = cons_sat_time if is_saturday else cons_wd_time
                    else:
                        ex_time = exam_def_time

                    exams.append({
                        'faculty': faculty_code,
                        'course': crs,
                        'group': grp_title,
                        'exam_date': date_str,
                        'exam_time': ex_time,
                        'subject': subj,
                        'exam_type': ex_type,
                        'teacher': teacher,
                        'room': room,
                    })

    # Автоисправление опечаток года в файле деканата (НЕ ломая зимнюю сессию на стыке дек/янв!)
    acad_years = _extract_academic_year_pair(doc)
    if acad_years:
        for ex in exams:
            ex['exam_date'] = _fix_session_date_year(ex['exam_date'], acad_years)
    elif len(year_counts) > 1:
        main_year = max(year_counts.items(), key=lambda kv: kv[1])[0]
        main_y_int = int(main_year)
        months_by_year = {}
        for ex in exams:
            _, mo_s, yr_s = ex['exam_date'].split('.')
            months_by_year.setdefault(yr_s, set()).add(int(mo_s))
        main_months = months_by_year.get(main_year, set())
        for ex in exams:
            _, mo_s, yr_s = ex['exam_date'].split('.')
            if yr_s == main_year:
                continue
            yr_int = int(yr_s)
            mo_int = int(mo_s)
            # Сохраняем реальный переход года у зимней сессии (ноя/дек <-> янв/фев)
            is_winter_pair = (
                (yr_int == main_y_int - 1 and mo_int in (11, 12) and any(m in (1, 2) for m in main_months))
                or (yr_int == main_y_int + 1 and mo_int in (1, 2) and any(m in (11, 12) for m in main_months))
            )
            if not is_winter_pair:
                ex['exam_date'] = ex['exam_date'][:-4] + main_year

    return exams, session_title, faculty_code