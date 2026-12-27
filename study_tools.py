"""Учебный центр Яши: калькулятор посещаемости, дедлайны и полезная аналитика.

Модуль не требует внешних зависимостей и работает на тех же данных, что и
расписание с домашками: schedules/schedule_weeks, replacements, cancelled_lessons,
homeworks, hw_done, session_exams и таблице attendance_marks.
"""
import csv
import hashlib
import io
import math
import re
from datetime import datetime, timedelta
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

import core
from core import (
    DAYS_RUS,
    LOCAL_TZ,
    bot,
    build_faculty_keyboard,
    build_ics_calendar,
    build_progress_bar,
    db_connection,
    esc,
    find_course_by_group,
    get_faculty_short,
    get_pair_num,
    get_user_data,
    infer_faculty_by_group,
    is_group_valid,
    log_stat_event,
    normalize_hhmm_time,
    normalize_search_text,
    now_local,
    send_mascot_art,
    short_text,
    sync_username,
    update_html_view,
)

# ==============================================================================
# ОБЩИЕ ХЕЛПЕРЫ
# ==============================================================================
_SLOT_TIMES_RE = re.compile(r'(\d{1,2})\s*[:.]\s*(\d{2})')
_RE_ATT_SUBJ = re.compile(r'^study_att_subj_([0-9a-f]{8})$')
_RE_ATT_LIST = re.compile(r'^study_att_list_([0-9a-f]{8})_(\d+)$')
_RE_ATT_CLS = re.compile(r'^study_att_cls_([0-9a-f]{8})_(\d{6})_(\d{4})_(\d+)$')
_RE_ATT_SET = re.compile(r'^study_att_set_([0-9a-f]{8})_(\d{6})_(\d{4})_([123])_(\d+)$')
_RE_ATT_PAGE = re.compile(r'^study_att_p(\d+)$')
_RE_ATT_GOAL_SET = re.compile(r'^study_att_goal_(\d{1,3})$')

ATT_STATUS_LABELS = {
    'present': '✅ Посещено',
    'absent': '❌ Пропуск',
    'excused': '📄 Уважительная причина',
}
ATT_STATUS_CODES = {'1': 'present', '2': 'absent', '3': 'excused'}
ATT_STATUS_ICONS = {'present': '✅', 'absent': '❌', 'excused': '📄'}
SUBJECTS_PER_PAGE = 8
CLASSES_PER_PAGE = 8


def _plural(n, one, few, many):
    n = abs(int(n))
    n10 = n % 10
    n100 = n % 100
    if n10 == 1 and n100 != 11:
        return one
    if 2 <= n10 <= 4 and not (12 <= n100 <= 14):
        return few
    return many


def _pairs_word(n):
    return _plural(n, 'пара', 'пары', 'пар')


def _days_word(n):
    return _plural(n, 'день', 'дня', 'дней')


def _subject_hash(name):
    return hashlib.md5(normalize_search_text(name).encode('utf-8')).hexdigest()[:8]


def _slot_norm(slot):
    return re.sub(r'\s+', '', str(slot or ''))


def _parse_slot_minutes(time_slot):
    """Возвращает (start_minutes, end_minutes) для слота вида '08:00 - 09:20'."""
    matches = _SLOT_TIMES_RE.findall(str(time_slot or ''))
    if len(matches) < 2:
        return None
    try:
        h1, m1 = int(matches[0][0]), int(matches[0][1])
        h2, m2 = int(matches[1][0]), int(matches[1][1])
    except (TypeError, ValueError):
        return None
    if not (0 <= h1 <= 23 and 0 <= m1 <= 59 and 0 <= h2 <= 23 and 0 <= m2 <= 59):
        return None
    st_m = h1 * 60 + m1
    en_m = h2 * 60 + m2
    if en_m <= st_m:
        return None
    return st_m, en_m


def _pair_num_for(time_slot, start_min):
    pn = get_pair_num(time_slot)
    if pn:
        return pn
    for num, slot in core.NUM_TO_TIME_SLOT.items():
        tm = _parse_slot_minutes(slot)
        if tm and tm[0] == start_min:
            return num
    return None


def _fmt_hhmm(minutes):
    return f'{int(minutes) // 60:02d}:{int(minutes) % 60:02d}'


def _clean_replacement_subject(raw_info):
    s = str(raw_info or '').strip()
    if not s:
        return 'Замена'
    if ',' in s:
        s = s.split(',', 1)[0].strip()
    s = re.split(r'\s+ауд\.?\s*', s, maxsplit=1, flags=re.IGNORECASE)[0].strip()
    s = re.sub(r'\s+', ' ', s)
    return s or 'Замена'


def _answer_cb(call, text=None, show_alert=False):
    try:
        bot.answer_callback_query(call.id, text=text or None, show_alert=show_alert)
    except Exception:
        pass


# ==============================================================================
# ДАННЫЕ ПОСЕЩАЕМОСТИ
# ==============================================================================
def _get_user_goal(user_id):
    try:
        with db_connection() as conn:
            row = conn.execute(
                'SELECT COALESCE(attendance_goal, 70) FROM users WHERE user_id = ?',
                (int(user_id),),
            ).fetchone()
        if row and row[0]:
            return max(30, min(100, int(row[0])))
    except Exception:
        pass
    return 70


def _set_user_goal(user_id, goal):
    goal = max(30, min(100, int(goal)))
    with db_connection() as conn:
        conn.execute(
            'UPDATE users SET attendance_goal = ? WHERE user_id = ?',
            (goal, int(user_id)),
        )
    return goal


def _calc_subject_stats(held_items):
    held_cnt = len(held_items)
    absent = sum(1 for it in held_items if it.get('status') == 'absent')
    excused = sum(1 for it in held_items if it.get('status') == 'excused')
    marked = sum(1 for it in held_items if it.get('marked'))
    counted_total = max(0, held_cnt - excused)
    attended = max(0, counted_total - absent)
    pct = int(round(attended / counted_total * 100)) if counted_total > 0 else None
    return {
        'held': held_cnt,
        'counted_total': counted_total,
        'attended': attended,
        'absent': absent,
        'excused': excused,
        'marked': marked,
        'pct': pct,
    }


def _calc_goal_advice(stats, future, goal_pct):
    attended = stats['attended']
    counted_total = stats['counted_total']
    future = max(0, int(future or 0))
    final_total = counted_total + future
    goal_pct = max(1, min(100, int(goal_pct or 70)))
    if final_total <= 0:
        return {
            'kind': 'all_excused' if stats.get('held', 0) > 0 else 'no_classes',
            'max_skips': 0,
            'must_attend': 0,
            'pct_now': stats['pct'],
            'pct_if_all': stats['pct'],
        }
    g = goal_pct / 100.0
    raw = (attended + future) - g * final_total
    max_skips = int(math.floor(raw + 1e-9))
    if future == 0:
        if stats['pct'] is not None and stats['pct'] >= goal_pct:
            kind = 'finished_ok'
        else:
            kind = 'finished_low'
    elif max_skips >= future:
        kind = 'safe_all'
    elif max_skips > 0:
        kind = 'can_skip'
    elif max_skips == 0:
        kind = 'must_attend_all'
    else:
        kind = 'unreachable'
    pct_if_all = int(round((attended + future) / final_total * 100))
    return {
        'kind': kind,
        'max_skips': max(0, min(future, max_skips)) if max_skips >= 0 else max_skips,
        'must_attend': max(0, future - max_skips) if max_skips >= 0 else future,
        'pct_now': stats['pct'],
        'pct_if_all': pct_if_all,
    }


def build_attendance_dataset(course, group_name, faculty_code=None, user_id=None, now_dt=None):
    """Собирает все пары группы за учебный год: прошедшие (для отметок) и будущие (для расчёта цели)."""
    now_dt = now_dt or now_local()
    eff_fac = faculty_code or infer_faculty_by_group(group_name)
    empty = {
        'subjects': [],
        'total_held': 0,
        'total_future': 0,
        'total_counted': 0,
        'total_attended': 0,
        'total_absent': 0,
        'total_excused': 0,
        'total_marked': 0,
        'pct': None,
        'goal': _get_user_goal(user_id) if user_id else 70,
        'has_schedule': False,
    }
    try:
        course_num = int(course or 0)
    except (TypeError, ValueError):
        course_num = 0
    if not group_name or course_num <= 0:
        return empty

    with db_connection() as conn:
        c = conn.cursor()
        c.execute(
            'SELECT sw.week_number, s.day_of_week, s.time_slot, s.subject_name, s.lesson_type, s.teacher, s.room '
            'FROM schedules s JOIN schedule_weeks sw ON s.id = sw.schedule_id '
            'WHERE s.faculty = ? AND s.course_number = ? AND s.group_name = ? '
            'ORDER BY sw.week_number ASC, s.time_slot ASC, s.id ASC',
            (eff_fac, course_num, group_name),
        )
        sched_rows = c.fetchall()
        c.execute(
            'SELECT target_date, time_slot, subject_info FROM replacements '
            'WHERE (faculty = ? OR faculty = "") AND group_name = ? ORDER BY id ASC',
            (eff_fac, group_name),
        )
        repl_rows = c.fetchall()
        c.execute(
            'SELECT target_date, time_slot FROM cancelled_lessons '
            'WHERE (faculty = ? OR faculty = "") AND group_name = ?',
            (eff_fac, group_name),
        )
        canc_rows = c.fetchall()

        raw_marks = []
        if user_id:
            c.execute(
                'SELECT subject_name, class_date, time_slot, status FROM attendance_marks '
                'WHERE user_id = ? AND (faculty = ? OR faculty = "") AND group_name = ?',
                (int(user_id), eff_fac, group_name),
            )
            raw_marks = c.fetchall()

    registry = {}

    def _register_subject(name, allow_fuzzy=True):
        clean = re.sub(r'\s+', ' ', str(name or '').strip())
        if not clean:
            return None
        norm = normalize_search_text(clean)
        if norm in registry:
            return registry[norm]
        if allow_fuzzy:
            # Замены и старые отметки могут быть записаны короче/длиннее названия из расписания
            for reg_norm, reg_disp in registry.items():
                if len(norm) >= 5 and len(reg_norm) >= 5 and (norm in reg_norm or reg_norm in norm):
                    return reg_disp
        registry[norm] = clean
        return clean

    for s_nm in sorted({str(r[3]).strip() for r in sched_rows if r[3]}):
        _register_subject(s_nm, allow_fuzzy=False)
    for s_nm, _, _, _ in raw_marks:
        _register_subject(s_nm)

    repl_by_date = {}
    for t_date, t_slot, s_info in repl_rows:
        raw_subj = _clean_replacement_subject(s_info)
        canon_subj = _register_subject(raw_subj) or raw_subj
        repl_by_date.setdefault(str(t_date or '').strip(), []).append((str(t_slot or '').strip(), canon_subj, raw_subj))

    marks_map = {}
    for s_nm, c_d, t_sl, status in raw_marks:
        norm = normalize_search_text(s_nm)
        canon = registry.get(norm, str(s_nm or '').strip())
        st = status if status in ('present', 'absent', 'excused') else 'present'
        marks_map[(normalize_search_text(canon), str(c_d), str(t_sl))] = st

    if not sched_rows:
        empty['goal'] = _get_user_goal(user_id) if user_id else 70
        return empty

    weeks_present = [int(r[0]) for r in sched_rows if r[0] is not None and 0 < int(r[0]) <= 52]
    if not weeks_present:
        empty['goal'] = _get_user_goal(user_id) if user_id else 70
        return empty
    max_week = min(52, max(weeks_present))

    sched_map = {}
    for wk, day, slot, subj, ltype, teacher, room in sched_rows:
        canon = registry.get(normalize_search_text(subj), str(subj or '').strip())
        sched_map.setdefault((int(wk), day), []).append(
            (str(slot or '').strip(), canon, ltype or '', teacher or '', room or '')
        )

    canc_by_date = {}
    for d_str, slot in canc_rows:
        canc_by_date.setdefault(str(d_str or '').strip(), set()).add(_slot_norm(slot))

    start_date = core.ACADEMIC_YEAR_START_DATE.date()
    end_date = start_date + timedelta(days=(max_week + 2) * 7)
    today_d = now_dt.date()
    now_min = now_dt.hour * 60 + now_dt.minute
    practice = core.PRACTICE_WEEKS.get(group_name, set())
    if not isinstance(practice, (set, list, tuple)):
        practice = set()

    held_by_subj = {}
    future_by_subj = {}
    seen_keys = set()

    d = start_date
    while d <= end_date:
        dt_aware = datetime(d.year, d.month, d.day, tzinfo=LOCAL_TZ)
        wk, day_name = core.get_current_week_and_day(dt_aware, faculty_code=eff_fac)
        if 0 < wk <= max_week and day_name != 'Воскресенье' and wk not in practice:
            d_str = d.strftime('%d.%m.%Y')
            canc_slots = canc_by_date.get(d_str, set())
            repls = repl_by_date.get(d_str, [])
            repl_norms = {_slot_norm(sl) for sl, _, _ in repls}
            entries = []
            for slot, canon, ltype, teacher, room in sched_map.get((wk, day_name), []):
                if _slot_norm(slot) in canc_slots or _slot_norm(slot) in repl_norms:
                    continue
                entries.append((slot, canon, ltype, teacher, room, False))
            for slot, canon, _raw in repls:
                entries.append((slot, canon, '', '', '', True))
            for slot, subj, ltype, teacher, room, is_repl in entries:
                tm = _parse_slot_minutes(slot)
                if not tm:
                    continue
                st_m, en_m = tm
                uniq = (d, _slot_norm(slot), normalize_search_text(subj))
                if uniq in seen_keys:
                    continue
                seen_keys.add(uniq)
                date_key = d.strftime('%d%m%y')
                slot_key = f'{st_m // 60:02d}{st_m % 60:02d}'
                item = {
                    'date': d,
                    'date_str': d_str,
                    'date_key': date_key,
                    'time_slot': slot,
                    'slot_key': slot_key,
                    'start_min': st_m,
                    'end_min': en_m,
                    'pair_num': _pair_num_for(slot, st_m),
                    'subject': subj,
                    'lesson_type': ltype,
                    'teacher': teacher,
                    'room': room,
                    'is_repl': is_repl,
                }
                if d < today_d or (d == today_d and en_m <= now_min):
                    mkey = (normalize_search_text(subj), d_str, slot)
                    mark_status = marks_map.get(mkey)
                    item['status'] = mark_status or 'present'
                    item['marked'] = mark_status is not None
                    held_by_subj.setdefault(subj, []).append(item)
                else:
                    future_by_subj.setdefault(subj, []).append(item)
        d += timedelta(days=1)

    subjects_out = []
    total_held = total_future = total_counted = total_attended = total_absent = total_excused = total_marked = 0
    for norm_name, disp_name in sorted(registry.items(), key=lambda kv: kv[0]):
        held = held_by_subj.get(disp_name, [])
        future = future_by_subj.get(disp_name, [])
        held.sort(key=lambda x: (x['date'], x['start_min']), reverse=True)
        future.sort(key=lambda x: (x['date'], x['start_min']))
        stats = _calc_subject_stats(held)
        if stats['held'] == 0 and not future:
            continue
        stats['future'] = len(future)
        subjects_out.append({
            'name': disp_name,
            'norm': norm_name,
            'hash': _subject_hash(disp_name),
            'held': held,
            'future': future,
            'stats': stats,
        })
        total_held += stats['held']
        total_future += len(future)
        total_counted += stats['counted_total']
        total_attended += stats['attended']
        total_absent += stats['absent']
        total_excused += stats['excused']
        total_marked += stats['marked']

    total_pct = int(round(total_attended / total_counted * 100)) if total_counted > 0 else None
    return {
        'subjects': subjects_out,
        'total_held': total_held,
        'total_future': total_future,
        'total_counted': total_counted,
        'total_attended': total_attended,
        'total_absent': total_absent,
        'total_excused': total_excused,
        'total_marked': total_marked,
        'pct': total_pct,
        'goal': _get_user_goal(user_id) if user_id else 70,
        'has_schedule': True,
    }


def _find_subject(dataset, subj_hash):
    for item in dataset.get('subjects', []):
        if item['hash'] == subj_hash:
            return item
    return None


def _subject_status_icon(pct, goal):
    if pct is None:
        return '⚪'
    if pct >= goal:
        return '🟢'
    if pct >= max(0, goal - 10):
        return '🟡'
    return '🔴'


# ==============================================================================
# ЭКРАНЫ ПОСЕЩАЕМОСТИ
# ==============================================================================
def build_study_hub(user_obj):
    user = get_user_data(user_obj.id)
    if not user or not is_group_valid(user[7], user[0], user[1]):
        return None, None
    group_name = user[1]
    fac_code = user[7]
    today = now_local()
    text = (
        '📊 <b>УЧЕБНЫЙ ЦЕНТР</b>\n'
        f'<blockquote>🎓 <b>Группа:</b> {esc(group_name)} • {esc(get_faculty_short(fac_code))}\n'
        f'📅 <b>Сегодня:</b> {DAYS_RUS[today.weekday()]}, {today.strftime("%d.%m.%Y")}</blockquote>\n\n'
        'Яша поможет держать учёбу под контролем:\n\n'
        '🎯 <b>Посещаемость</b> — калькулятор: процент по каждому предмету и сколько пар ещё можно пропустить до цели.\n'
        '⏳ <b>Дедлайны</b> — все ДЗ и экзамены на одном экране: сколько дней осталось и где уже горит.\n'
        '🗄 <b>Архив ДЗ</b> — прошедшие и сданные задания с поиском по предмету и вложениям.\n\n'
        '<i>Выбери раздел ниже 👇</i>'
    )
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(
        InlineKeyboardButton('🎯 Калькулятор посещаемости', callback_data='study_att'),
        InlineKeyboardButton('⏳ Калькулятор дедлайнов', callback_data='study_deadlines'),
        InlineKeyboardButton('🗄 Архив ДЗ', callback_data='hw_view_archive'),
    )
    webapp_url = core.get_webapp_url()
    if webapp_url and webapp_url.startswith('https://'):
        markup.add(InlineKeyboardButton('📱 Открыть Mini App (визуальная неделя)', web_app=WebAppInfo(url=webapp_url)))
    markup.add(InlineKeyboardButton('🔄 Обновить', callback_data='study_home'))
    return text, markup


def open_study_hub(chat_id, user_obj, message=None):
    log_stat_event('study')
    text, markup = build_study_hub(user_obj)
    if not text:
        if message is not None:
            from core import start_onboarding
            start_onboarding(message)
        else:
            bot.send_message(
                chat_id,
                '👇 Сначала выбери свой <b>факультет</b> и группу:',
                reply_markup=build_faculty_keyboard(),
                parse_mode='HTML',
            )
        return
    send_mascot_art(chat_id, 'marten_classes', text, reply_markup=markup)


def build_attendance_overview(user_obj, page=0):
    user = get_user_data(user_obj.id)
    if not user or not is_group_valid(user[7], user[0], user[1]):
        return None, None
    course, group_name, fac_code = user[0], user[1], user[7]
    dataset = build_attendance_dataset(course, group_name, fac_code, user_id=user_obj.id)
    goal = dataset['goal']
    subjects = dataset['subjects']
    total_pages = max(1, (len(subjects) + SUBJECTS_PER_PAGE - 1) // SUBJECTS_PER_PAGE)
    try:
        page = max(0, min(int(page), total_pages - 1))
    except (TypeError, ValueError):
        page = 0
    page_items = subjects[page * SUBJECTS_PER_PAGE:(page + 1) * SUBJECTS_PER_PAGE]

    text = (
        '🎯 <b>КАЛЬКУЛЯТОР ПОСЕЩАЕМОСТИ</b>\n'
        f'<blockquote>📚 <b>Группа:</b> {esc(group_name)} • {esc(get_faculty_short(fac_code))}\n'
        f'🎯 <b>Цель:</b> {goal}%</blockquote>\n\n'
    )
    if not dataset['has_schedule'] and not subjects:
        text += (
            '📭 <i>Расписание группы пока не загружено — как только появятся пары, '
            'Яша начнёт считать посещаемость.</i>'
        )
        markup = InlineKeyboardMarkup(row_width=1)
        markup.add(
            InlineKeyboardButton('🎯 Изменить цель', callback_data='study_att_goal'),
            InlineKeyboardButton('🔙 В учебный центр', callback_data='study_home'),
        )
        return text, markup

    if dataset['total_held'] > 0:
        bar = build_progress_bar(dataset['total_attended'], dataset['total_counted'], width=10)
        text += (
            f'📊 <b>Общая посещаемость:</b> <code>{bar}</code>\n'
            f'✅ Посещено: <b>{dataset["total_attended"]}</b> • '
            f'❌ Пропущено: <b>{dataset["total_absent"]}</b> • '
            f'📄 Уваж.: <b>{dataset["total_excused"]}</b>\n'
        )
        if dataset['total_future']:
            text += f'📅 Прошло пар: {dataset["total_held"]} • впереди: <b>{dataset["total_future"]}</b>\n'
        text += (
            '\n<i>Все прошедшие пары считаются посещёнными по умолчанию — '
            'отмечай только пропуски.</i>\n'
        )
    else:
        text += (
            '📊 <i>Проведённых пар пока нет — как только начнутся занятия, '
            'статистика появится здесь.</i>\n'
        )
        if dataset['total_future']:
            text += f'📅 Впереди пар: <b>{dataset["total_future"]}</b>\n'

    if subjects:
        page_note = f' • стр. {page + 1}/{total_pages}' if total_pages > 1 else ''
        text += f'\n📚 <b>Предметы</b> <i>({len(subjects)}{page_note})</i> — выбери предмет:'

    markup = InlineKeyboardMarkup(row_width=1)
    for subj in page_items:
        stats = subj['stats']
        if stats['held'] > 0:
            icon = _subject_status_icon(stats['pct'], goal)
            if stats['pct'] is None:
                label = f'{icon} {short_text(subj["name"], 26)} — все уваж.'
            else:
                label = (
                    f'{icon} {short_text(subj["name"], 24)} — '
                    f'{stats["pct"]}% ({stats["attended"]}/{stats["counted_total"]})'
                )
        else:
            label = f'⚪ {short_text(subj["name"], 26)} — впереди {stats["future"]} {_pairs_word(stats["future"])}'
        markup.add(InlineKeyboardButton(label, callback_data=f'study_att_subj_{subj["hash"]}'))

    if total_pages > 1:
        nav_row = []
        if page > 0:
            nav_row.append(InlineKeyboardButton('⬅️ Назад', callback_data=f'study_att_p{page - 1}'))
        nav_row.append(InlineKeyboardButton(f'{page + 1}/{total_pages}', callback_data='study_noop'))
        if page < total_pages - 1:
            nav_row.append(InlineKeyboardButton('Ещё ➡️', callback_data=f'study_att_p{page + 1}'))
        markup.row(*nav_row)

    markup.row(
        InlineKeyboardButton('🎯 Изменить цель', callback_data='study_att_goal'),
        InlineKeyboardButton('🔄 Обновить', callback_data=f'study_att_p{page}'),
    )
    markup.row(
        InlineKeyboardButton('📥 Экспорт посещаемости в CSV', callback_data='study_att_export'),
        InlineKeyboardButton('🔙 В учебный центр', callback_data='study_home'),
    )
    return text, markup


def build_goal_view(user_obj):
    goal = _get_user_goal(user_obj.id)
    text = (
        '🎯 <b>ЦЕЛЬ ПО ПОСЕЩАЕМОСТИ</b>\n'
        f'<blockquote>Текущая цель: <b>{goal}%</b></blockquote>\n\n'
        'Выбери, какой процент посещения тебе нужен. Калькулятор подскажет, '
        'сколько пар ещё можно пропустить без потери цели.\n\n'
        '<i>Обычно для допуска к экзамену требуется 60–75% — уточняй у преподавателя.</i>'
    )
    markup = InlineKeyboardMarkup(row_width=4)
    goals = [50, 60, 70, 75, 80, 85, 90, 95]
    btns = []
    for g in goals:
        lbl = f'• {g}% •' if g == goal else f'{g}%'
        btns.append(InlineKeyboardButton(lbl, callback_data=f'study_att_goal_{g}'))
    for i in range(0, len(btns), 4):
        markup.row(*btns[i:i + 4])
    markup.row(InlineKeyboardButton('🔙 К посещаемости', callback_data='study_att'))
    return text, markup


def _goal_advice_line(kind, goal_pct, future, advice, stats):
    pct = stats['pct']
    if kind == 'no_classes':
        return '✨ <i>Проведённых пар пока нет — статистика появится после первых занятий.</i>'
    if kind == 'all_excused':
        return '📄 Все прошедшие пары отмечены уважительными — пропусков нет, посещаемость не страдает.'
    if kind == 'finished_ok':
        return f'✅ Осталось 0 пар: итог <b>{pct}%</b> — цель <b>{goal_pct}%</b> достигнута!'
    if kind == 'finished_low':
        return f'⚠️ Осталось 0 пар: итог <b>{pct}%</b> — цель <b>{goal_pct}%</b> не достигнута.'
    if kind == 'safe_all':
        return (
            f'🎯 Цель <b>{goal_pct}%</b> в безопасности: можно пропустить все оставшиеся '
            f'<b>{future}</b> {_pairs_word(future)}.'
        )
    if kind == 'can_skip':
        return (
            f'🎯 До цели <b>{goal_pct}%</b> можно пропустить ещё <b>{advice["max_skips"]}</b> '
            f'{_pairs_word(advice["max_skips"])} из {future}; нужно посетить минимум '
            f'<b>{advice["must_attend"]}</b>.'
        )
    if kind == 'must_attend_all':
        return (
            f'🎯 До цели <b>{goal_pct}%</b> нужно посетить все оставшиеся '
            f'<b>{future}</b> {_pairs_word(future)}.'
        )
    if kind == 'unreachable':
        return (
            f'⚠️ Даже если посетить все оставшиеся <b>{future}</b> {_pairs_word(future)}, '
            f'итог будет <b>{advice["pct_if_all"]}%</b> — это ниже цели <b>{goal_pct}%</b>.'
        )
    return ''


def build_subject_detail(user_obj, subj_hash):
    user = get_user_data(user_obj.id)
    if not user or not is_group_valid(user[7], user[0], user[1]):
        return None, None
    course, group_name, fac_code = user[0], user[1], user[7]
    dataset = build_attendance_dataset(course, group_name, fac_code, user_id=user_obj.id)
    subj = _find_subject(dataset, subj_hash)
    if not subj:
        return None, None
    stats = subj['stats']
    goal = dataset['goal']
    future = stats['future']
    advice = _calc_goal_advice(stats, future, goal)
    name = subj['name']
    text = (
        '🎯 <b>ПОСЕЩАЕМОСТЬ ПО ПРЕДМЕТУ</b>\n'
        f'<blockquote>📘 <b>{esc(name)}</b>\n'
        f'🏛 {esc(get_faculty_short(fac_code))} • {esc(group_name)}</blockquote>\n\n'
    )
    if stats['held'] > 0:
        if stats['counted_total'] > 0:
            bar = build_progress_bar(stats['attended'], stats['counted_total'], width=10)
            text += f'📊 <code>{bar}</code> <i>({stats["pct"]}% / цель {goal}%)</i>\n'
        text += (
            f'✅ Посещено: <b>{stats["attended"]}</b> из <b>{stats["counted_total"]}</b> • '
            f'❌ Пропущено: <b>{stats["absent"]}</b> • 📄 Уваж.: <b>{stats["excused"]}</b>\n'
        )
    else:
        text += '📊 <i>Прошедших пар по предмету пока нет.</i>\n'
    text += f'\n{_goal_advice_line(advice["kind"], goal, future, advice, stats)}\n'
    if future:
        text += f'📅 Впереди: <b>{future}</b> {_pairs_word(future)}'
        next_cls = subj['future'][0]
        next_d = next_cls['date']
        today_d = now_local().date()
        if next_d == today_d:
            when_lbl = f'сегодня в {_fmt_hhmm(next_cls["start_min"])}'
        elif next_d == today_d + timedelta(days=1):
            when_lbl = f'завтра в {_fmt_hhmm(next_cls["start_min"])}'
        else:
            when_lbl = f'{next_cls["date_str"]} в {_fmt_hhmm(next_cls["start_min"])}'
        text += f'\n⏭ Ближайшая пара: <b>{esc(when_lbl)}</b>'
        text += '\n'
    elif stats['held'] > 0:
        text += '📅 Будущих пар в расписании больше нет.\n'
    if stats['marked']:
        text += f'✍️ Отмечено вручную: <b>{stats["marked"]}</b>\n'
    text += (
        '\n<i>Отмечай только пропуски — остальные прошедшие пары автоматически '
        'считаются посещёнными.</i>'
    )

    markup = InlineKeyboardMarkup(row_width=1)
    if stats['held'] > 0:
        markup.add(
            InlineKeyboardButton(
                f'🗂 Отметить пары ({stats["held"]})',
                callback_data=f'study_att_list_{subj["hash"]}_0',
            )
        )
    markup.row(
        InlineKeyboardButton('🎯 Изменить цель', callback_data='study_att_goal'),
        InlineKeyboardButton('🔄 Обновить', callback_data=f'study_att_subj_{subj["hash"]}'),
    )
    markup.add(InlineKeyboardButton('🔙 К предметам', callback_data='study_att'))
    return text, markup


def _class_item_label(item, short=True):
    icon = ATT_STATUS_ICONS.get(item.get('status'), '✅')
    date_short = item['date_str'][:5]
    time_lbl = _fmt_hhmm(item['start_min'])
    pn = item.get('pair_num')
    if short:
        if pn:
            return f'{icon} {date_short} • {time_lbl} • {pn} пара'
        return f'{icon} {date_short} • {time_lbl}'
    return f'{icon} {item["date_str"]} • {time_lbl}–{_fmt_hhmm(item["end_min"])}'


def build_subject_classes_view(user_obj, subj_hash, page=0, notice=None):
    user = get_user_data(user_obj.id)
    if not user or not is_group_valid(user[7], user[0], user[1]):
        return None, None
    dataset = build_attendance_dataset(user[0], user[1], user[7], user_id=user_obj.id)
    subj = _find_subject(dataset, subj_hash)
    if not subj:
        return None, None
    stats = subj['stats']
    held = subj['held']
    total_pages = max(1, (len(held) + CLASSES_PER_PAGE - 1) // CLASSES_PER_PAGE)
    try:
        page = max(0, min(int(page), total_pages - 1))
    except (TypeError, ValueError):
        page = 0
    page_items = held[page * CLASSES_PER_PAGE:(page + 1) * CLASSES_PER_PAGE]
    pct_lbl = f'{stats["pct"]}%' if stats['pct'] is not None else '—'
    text = (
        f'🗂 <b>ОТМЕТКА ПАР</b> • <i>{esc(short_text(subj["name"], 36))}</i>\n'
        f'<blockquote>📊 {pct_lbl} • ✅ {stats["attended"]} • ❌ {stats["absent"]} • 📄 {stats["excused"]}\n'
        f'Страница {page + 1}/{total_pages}</blockquote>\n'
    )
    if notice:
        text += f'\n{notice}\n'
    if not held:
        text += '\n✨ <i>Прошедших пар по этому предмету пока нет — отмечать нечего.</i>'
        markup = InlineKeyboardMarkup(row_width=1)
        markup.add(InlineKeyboardButton('🔙 К предмету', callback_data=f'study_att_subj_{subj_hash}'))
        return text, markup
    text += (
        '\nВыбери пару, чтобы отметить статус.\n'
        '<i>✅ — посещено (по умолчанию), ❌ — пропуск, 📄 — уважительная причина.</i>'
    )
    markup = InlineKeyboardMarkup(row_width=1)
    for item in page_items:
        markup.add(
            InlineKeyboardButton(
                _class_item_label(item),
                callback_data=(
                    f'study_att_cls_{subj_hash}_{item["date_key"]}_{item["slot_key"]}_{page}'
                ),
            )
        )
    if total_pages > 1:
        nav_row = []
        if page > 0:
            nav_row.append(
                InlineKeyboardButton('⬅️ Назад', callback_data=f'study_att_list_{subj_hash}_{page - 1}')
            )
        nav_row.append(InlineKeyboardButton(f'{page + 1}/{total_pages}', callback_data='study_noop'))
        if page < total_pages - 1:
            nav_row.append(
                InlineKeyboardButton('Ещё ➡️', callback_data=f'study_att_list_{subj_hash}_{page + 1}')
            )
        markup.row(*nav_row)
    markup.add(InlineKeyboardButton('🔙 К предмету', callback_data=f'study_att_subj_{subj_hash}'))
    return text, markup


def _find_class_item(subj, date_key, slot_key):
    for item in subj.get('held', []):
        if item['date_key'] == date_key and item['slot_key'] == slot_key:
            return item
    return None


def build_class_mark_view(user_obj, subj_hash, date_key, slot_key, page=0):
    user = get_user_data(user_obj.id)
    if not user or not is_group_valid(user[7], user[0], user[1]):
        return None, None
    dataset = build_attendance_dataset(user[0], user[1], user[7], user_id=user_obj.id)
    subj = _find_subject(dataset, subj_hash)
    if not subj:
        return None, None
    item = _find_class_item(subj, date_key, slot_key)
    if not item:
        return None, None
    status = item.get('status', 'present')
    status_lbl = ATT_STATUS_LABELS.get(status, '✅ Посещено')
    if status == 'present' and not item.get('marked'):
        status_lbl += ' <i>(по умолчанию)</i>'
    pn = item.get('pair_num')
    pair_lbl = f'{pn} пара' if pn else 'пара'
    text = (
        f'🗓 <b>{item["date_str"]}</b> • <code>{esc(item["time_slot"])}</code>\n'
        f'<blockquote>📘 <b>{esc(subj["name"])}</b>\n'
        f'⏰ {pair_lbl} • {_fmt_hhmm(item["start_min"])}–{_fmt_hhmm(item["end_min"])}\n'
        f'Текущий статус: <b>{status_lbl}</b></blockquote>\n\n'
        'Отметь статус этой пары:'
    )
    markup = InlineKeyboardMarkup(row_width=3)
    active = {s: ('• ' if s == status else '') for s in ('present', 'absent', 'excused')}
    markup.row(
        InlineKeyboardButton(f'{active["present"]}✅ Был', callback_data=f'study_att_set_{subj_hash}_{date_key}_{slot_key}_1_{page}'),
        InlineKeyboardButton(f'{active["absent"]}❌ Пропустил', callback_data=f'study_att_set_{subj_hash}_{date_key}_{slot_key}_2_{page}'),
        InlineKeyboardButton(f'{active["excused"]}📄 Уваж.', callback_data=f'study_att_set_{subj_hash}_{date_key}_{slot_key}_3_{page}'),
    )
    markup.add(InlineKeyboardButton('🔙 К списку пар', callback_data=f'study_att_list_{subj_hash}_{page}'))
    return text, markup


def _save_attendance_mark(user_id, fac_code, group_name, subject_name, date_str, time_slot, status):
    if status not in ('present', 'absent', 'excused'):
        return False
    with db_connection() as conn:
        conn.execute(
            'INSERT INTO attendance_marks '
            '(user_id, faculty, group_name, subject_name, class_date, time_slot, status, marked_at) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?) '
            'ON CONFLICT(user_id, class_date, time_slot, subject_name) DO UPDATE SET '
            'status = excluded.status, faculty = excluded.faculty, group_name = excluded.group_name, '
            'marked_at = excluded.marked_at',
            (
                int(user_id),
                fac_code or '',
                group_name or '',
                subject_name,
                date_str,
                time_slot,
                status,
                now_local().strftime('%d.%m.%Y %H:%M'),
            ),
        )
    return True


# ==============================================================================
# ДЕДЛАЙНЫ
# ==============================================================================
def _deadline_when_label(days_left):
    if days_left < 0:
        d = abs(days_left)
        return f'⚠️ просрочено {d} {_days_word(d)}'
    if days_left == 0:
        return '🔴 СЕГОДНЯ'
    if days_left == 1:
        return '🟠 ЗАВТРА'
    if days_left <= 3:
        return f'🟡 через {days_left} {_days_word(days_left)}'
    return f'через {days_left} {_days_word(days_left)}'


def _build_deadlines_data(group_name, fac_code, viewer_user_id=None):
    today_dt = now_local()
    today = today_dt.date()
    with db_connection() as conn:
        c = conn.cursor()
        c.execute(
            'SELECT id, target_date, subject_name, hw_text, photo_file_id, doc_file_id, doc_file_name, queue_id, annot_queue_id '
            'FROM homeworks WHERE (faculty = ? OR faculty = "") AND group_name = ? ORDER BY id ASC',
            (fac_code, group_name),
        )
        hw_rows = c.fetchall()
        done_ids = set()
        if viewer_user_id:
            done_ids = {
                int(r[0])
                for r in c.execute('SELECT hw_id FROM hw_done WHERE user_id = ?', (int(viewer_user_id),)).fetchall()
            }
        c.execute(
            'SELECT id, exam_date, exam_time, subject_name, exam_type, teacher, room '
            'FROM session_exams WHERE (faculty = ? OR faculty = "") AND group_name = ?',
            (fac_code, group_name),
        )
        exam_rows = c.fetchall()

    upcoming_hw = []
    overdue_hw = []
    for row in hw_rows:
        hw_id, hw_date, hw_subj, hw_text, hw_photo, hw_doc, _hw_doc_name, q1, q2 = row
        try:
            d_obj = datetime.strptime(str(hw_date), '%d.%m.%Y').date()
        except ValueError:
            continue
        days = (d_obj - today).days
        entry = {
            'id': hw_id,
            'date': d_obj,
            'date_str': hw_date,
            'days': days,
            'subject': hw_subj or 'Без предмета',
            'text': hw_text or '',
            'done': hw_id in done_ids,
            'has_attach': bool(hw_photo or hw_doc),
            'has_queue': bool(q1 or q2),
        }
        if days >= 0:
            upcoming_hw.append(entry)
        elif not entry['done'] and days >= -30:
            overdue_hw.append(entry)
    upcoming_hw.sort(key=lambda e: (e['date'], e['id']))
    overdue_hw.sort(key=lambda e: (e['date'], e['id']), reverse=True)

    upcoming_exams = []
    for ex_id, ex_date, ex_time, ex_subj, ex_type, ex_teacher, ex_room in exam_rows:
        try:
            d_obj = datetime.strptime(str(ex_date), '%d.%m.%Y').date()
        except ValueError:
            continue
        if d_obj < today:
            continue
        upcoming_exams.append({
            'id': ex_id,
            'date': d_obj,
            'date_str': ex_date,
            'time': normalize_hhmm_time(ex_time) or '',
            'subject': ex_subj or 'Без предмета',
            'type': ex_type or 'Экзамен',
            'room': ex_room or '',
            'teacher': ex_teacher or '',
            'days': (d_obj - today).days,
        })
    upcoming_exams.sort(key=lambda e: (e['date'], e['time'] or '99:99', e['id']))
    return {
        'today_dt': today_dt,
        'today': today,
        'upcoming_hw': upcoming_hw,
        'overdue_hw': overdue_hw,
        'upcoming_exams': upcoming_exams,
    }


def _format_deadlines_text(group_name, fac_code, data, for_group=False):
    today_dt = data['today_dt']
    upcoming_hw = data['upcoming_hw']
    overdue_hw = data['overdue_hw']
    upcoming_exams = data['upcoming_exams']

    hw_week = sum(1 for e in upcoming_hw if 0 <= e['days'] <= 7 and not e['done'])
    ex_week = sum(1 for e in upcoming_exams if 0 <= e['days'] <= 7)
    load_score = hw_week + ex_week * 2
    if load_score == 0:
        load_lbl = '😌 Спокойно — дедлайнов на неделе нет'
    elif load_score <= 2:
        load_lbl = '🙂 Умеренно — пара дедлайнов, можно не паниковать'
    elif load_score <= 5:
        load_lbl = '😬 Напряжённо — лучше начать готовиться заранее'
    else:
        load_lbl = '🔥 Горячая пора — дедлайны идут плотно'

    text = (
        '⏳ <b>КАЛЬКУЛЯТОР ДЕДЛАЙНОВ</b>\n'
        f'<blockquote>📚 <b>Группа:</b> {esc(group_name)} • {esc(get_faculty_short(fac_code))}\n'
        f'📅 <b>Сегодня:</b> {DAYS_RUS[today_dt.weekday()]}, {today_dt.strftime("%d.%m.%Y")}</blockquote>\n\n'
        f'🔥 <b>Нагрузка на неделю:</b> {load_lbl}\n'
        f'<i>На ближайшие 7 дней: ДЗ — {hw_week}, экзаменов/зачётов — {ex_week}</i>\n'
    )

    nearest = None
    for e in upcoming_hw:
        if not e['done']:
            cand = (e['date'], 'ДЗ', e['subject'], e['days'])
            if nearest is None or cand[0] < nearest[0]:
                nearest = cand
            break
    if upcoming_exams:
        ex0 = upcoming_exams[0]
        cand = (ex0['date'], ex0['type'], ex0['subject'], ex0['days'])
        if nearest is None or cand[0] < nearest[0]:
            nearest = cand
    if nearest:
        when_lbl = 'сегодня' if nearest[3] == 0 else ('завтра' if nearest[3] == 1 else f'через {nearest[3]} {_days_word(nearest[3])}')
        text += f'⏰ <b>Ближайший дедлайн:</b> {when_lbl} — {esc(nearest[1])}: <b>{esc(short_text(nearest[2], 34))}</b>\n'
    else:
        text += '✨ <b>Ближайших дедлайнов нет — можно выдохнуть!</b>\n'

    undone_upcoming = sum(1 for e in upcoming_hw if not e['done'])
    text += f'\n📚 <b>ДОМАШКА</b> <i>(впереди: {len(upcoming_hw)}, не отмечено: {undone_upcoming})</i>\n'
    if upcoming_hw:
        for e in upcoming_hw[:8]:
            marks = ''
            if e['done']:
                marks += ' ✅'
            if e['has_attach']:
                marks += ' 📎'
            if e['has_queue']:
                marks += ' 📋'
            text += (
                f'• {_deadline_when_label(e["days"])} — <b>{esc(short_text(e["subject"], 32))}</b> '
                f'<i>({e["date_str"][:5]})</i>{marks}\n'
            )
        if len(upcoming_hw) > 8:
            text += f'<i>…и ещё {len(upcoming_hw) - 8} заданий</i>\n'
    else:
        text += '✨ <i>Дедлайнов по домашке нет.</i>\n'

    text += f'\n🎓 <b>СЕССИЯ</b> <i>(впереди: {len(upcoming_exams)})</i>\n'
    if upcoming_exams:
        for e in upcoming_exams[:6]:
            tp_low = str(e['type']).lower()
            ex_icon = '💬' if ('консульт' in tp_low or 'конс.' in tp_low) else ('📝' if 'зач' in tp_low else '🎯')
            t_part = f' <code>{esc(e["time"])}</code>' if e['time'] else ''
            room_part = f' • 📍 {esc(e["room"])}' if e['room'] else ''
            text += (
                f'• {_deadline_when_label(e["days"])} — {ex_icon} <b>{esc(short_text(e["subject"], 30))}</b> '
                f'<i>({esc(e["type"])})</i>\n'
                f'   📅 {e["date_str"][:5]}{t_part}{room_part}\n'
            )
        if len(upcoming_exams) > 6:
            text += f'<i>…и ещё {len(upcoming_exams) - 6} экзаменов/зачётов</i>\n'
    else:
        text += '✨ <i>Экзаменов и зачётов пока нет.</i>\n'

    if overdue_hw:
        text += f'\n⚠️ <b>ПРОСРОЧЕНО, НО НЕ ОТМЕЧЕНО</b> <i>({len(overdue_hw)})</i>\n'
        for e in overdue_hw[:4]:
            marks = ' 📎' if e['has_attach'] else ''
            text += (
                f'• <b>{esc(short_text(e["subject"], 32))}</b> <i>({e["date_str"]})</i> — '
                f'просрочено {abs(e["days"])} {_days_word(abs(e["days"]))}{marks}\n'
            )
        if len(overdue_hw) > 4:
            text += f'<i>…и ещё {len(overdue_hw) - 4}</i>\n'
        text += '<i>Если уже сдал — отметь «✅ Сделал» в карточке ДЗ.</i>\n'

    if for_group:
        text += (
            '\n<i>Личные отметки «сделал» и календарь дедлайнов доступны в личке с ботом: '
            '📊 Учёба → Дедлайны.</i>'
        )
    else:
        text += (
            '\n<i>Нажми «📚 Домашка», чтобы открыть задания, или «🗄 Архив ДЗ», '
            'чтобы посмотреть прошедшие.</i>'
        )
    return text


def build_deadlines_view(user_obj):
    user = get_user_data(user_obj.id)
    if not user or not is_group_valid(user[7], user[0], user[1]):
        return None, None
    group_name, fac_code = user[1], user[7]
    data = _build_deadlines_data(group_name, fac_code, viewer_user_id=user_obj.id)
    text = _format_deadlines_text(group_name, fac_code, data)
    markup = InlineKeyboardMarkup(row_width=2)
    markup.row(
        InlineKeyboardButton('📚 Домашка', callback_data='hw_menu_back'),
        InlineKeyboardButton('🗄 Архив ДЗ', callback_data='hw_view_archive'),
    )
    markup.row(
        InlineKeyboardButton('📲 Все дедлайны в календарь (.ics)', callback_data='study_deadlines_ics'),
    )
    markup.row(
        InlineKeyboardButton('🔄 Обновить', callback_data='study_deadlines'),
        InlineKeyboardButton('🔙 В учебный центр', callback_data='study_home'),
    )
    return text, markup


def build_group_deadlines_text(course, group_name, faculty_code=None):
    eff_fac = faculty_code or infer_faculty_by_group(group_name)
    data = _build_deadlines_data(group_name, eff_fac, viewer_user_id=None)
    return _format_deadlines_text(group_name, eff_fac, data, for_group=True)


def build_deadlines_ics_bytes(group_name, faculty_code=None, viewer_user_id=None):
    """Календарь .ics со всеми ближайшими дедлайнами ДЗ и событиями сессии."""
    eff_fac = faculty_code or infer_faculty_by_group(group_name)
    data = _build_deadlines_data(group_name, eff_fac, viewer_user_id=viewer_user_id)
    events = []
    for e in data['upcoming_hw']:
        d = e['date']
        st_dt = datetime(d.year, d.month, d.day, 9, 0, tzinfo=LOCAL_TZ)
        en_dt = st_dt + timedelta(minutes=30)
        desc_lines = [f'Дедлайн ДЗ: {e["subject"]}']
        if e['text']:
            desc_lines.append(e['text'])
        if viewer_user_id:
            desc_lines.append('Статус: ' + ('выполнено' if e['done'] else 'не отмечено'))
        events.append({
            'uid': f'hwdeadline-{e["id"]}-{d.strftime("%Y%m%d")}',
            'start_dt': st_dt,
            'end_dt': en_dt,
            'summary': ('✅ ' if e['done'] else '📚 ') + f'ДЗ: {e["subject"]}',
            'location': '',
            'description': '\n'.join(desc_lines),
            'alarm_minutes': 1440,
        })
    for e in data['upcoming_exams']:
        d = e['date']
        t_str = e['time'] or '09:00'
        try:
            hh, mm = int(t_str[:2]), int(t_str[3:])
        except (ValueError, TypeError):
            hh, mm = 9, 0
        st_dt = datetime(d.year, d.month, d.day, hh, mm, tzinfo=LOCAL_TZ)
        en_dt = st_dt + timedelta(hours=2)
        desc_lines = [f'{e["type"]}: {e["subject"]}']
        if e['teacher']:
            desc_lines.append(f'Преподаватель: {e["teacher"]}')
        events.append({
            'uid': f'sessdeadline-{e["id"]}-{d.strftime("%Y%m%d")}',
            'start_dt': st_dt,
            'end_dt': en_dt,
            'summary': f'{e["type"]}: {e["subject"]}',
            'location': e['room'] or '',
            'description': '\n'.join(desc_lines),
            'alarm_minutes': 1440,
        })
    if not events:
        return None
    return build_ics_calendar(f'Дедлайны — {group_name}', events)


def build_attendance_csv_bytes(course, group_name, faculty_code, user_id):
    dataset = build_attendance_dataset(course, group_name, faculty_code, user_id=user_id)
    goal = dataset['goal']
    out = io.StringIO()
    writer = csv.writer(out, delimiter=';')
    writer.writerow([
        'Предмет', 'Проведено пар', 'Зачтено (без уваж.)', 'Посещено', 'Пропущено',
        'Уважительных', 'Посещаемость %', 'Впереди пар', 'Цель %',
        'Можно пропустить ещё', 'Нужно посетить минимум',
    ])
    for subj in dataset['subjects']:
        stats = subj['stats']
        future = stats.get('future', 0)
        adv = _calc_goal_advice(stats, future, goal)
        can_skip = adv['max_skips'] if adv['kind'] in ('can_skip', 'safe_all') else 0
        must_attend = adv['must_attend'] if adv['kind'] in ('can_skip', 'safe_all', 'must_attend_all', 'unreachable') else 0
        if adv['kind'] == 'safe_all':
            can_skip = future
            must_attend = 0
        writer.writerow([
            subj['name'],
            stats['held'],
            stats['counted_total'],
            stats['attended'],
            stats['absent'],
            stats['excused'],
            stats['pct'] if stats['pct'] is not None else '',
            future,
            goal,
            can_skip,
            must_attend,
        ])
    return ('\ufeff' + out.getvalue()).encode('utf-8')


def build_group_attendance_summary(course, group_name, faculty_code=None):
    eff_fac = faculty_code or infer_faculty_by_group(group_name)
    dataset = build_attendance_dataset(course, group_name, eff_fac, user_id=None)
    if not dataset['has_schedule'] or not dataset['subjects']:
        return (
            '🎯 <b>ПОСЕЩАЕМОСТЬ ГРУППЫ</b>\n\n'
            '📭 <i>Расписание группы пока не загружено — статистика появится позже.</i>'
        )
    with db_connection() as conn:
        mark_rows = conn.execute(
            'SELECT user_id, subject_name, class_date, time_slot, status FROM attendance_marks '
            'WHERE (faculty = ? OR faculty = "") AND group_name = ? AND user_id > 0',
            (eff_fac, group_name),
        ).fetchall()
    marks_by_subj = {}
    for uid, s_nm, c_d, t_sl, st in mark_rows:
        marks_by_subj.setdefault(normalize_search_text(s_nm), []).append((int(uid), str(c_d), str(t_sl), st))

    lines_out = []
    total_students_with_marks = set()
    for subj in dataset['subjects']:
        stats = subj['stats']
        held = stats['held']
        if held <= 0:
            continue
        held_keys = {(it['date_str'], it['time_slot']) for it in subj['held']}
        abs_by_student = {}
        exc_by_student = {}
        for uid, c_d, t_sl, st in marks_by_subj.get(subj['norm'], []):
            if (c_d, t_sl) not in held_keys:
                continue
            if st == 'absent':
                abs_by_student[uid] = abs_by_student.get(uid, 0) + 1
                total_students_with_marks.add(uid)
            elif st == 'excused':
                exc_by_student[uid] = exc_by_student.get(uid, 0) + 1
                total_students_with_marks.add(uid)
        participants = set(abs_by_student) | set(exc_by_student)
        if not participants:
            lines_out.append(
                f'• ⚪ <b>{esc(short_text(subj["name"], 30))}</b> — нет отметок (по умолчанию 100%)'
            )
            continue
        total_att = 0
        total_cnt = 0
        for uid in participants:
            exc = exc_by_student.get(uid, 0)
            ab = abs_by_student.get(uid, 0)
            cnt = max(0, held - exc)
            total_cnt += cnt
            total_att += max(0, cnt - ab)
        pct = int(round(total_att / total_cnt * 100)) if total_cnt > 0 else None
        pct_lbl = f'{pct}%' if pct is not None else '—'
        icon = '🟢' if (pct is not None and pct >= 70) else ('🟡' if (pct is not None and pct >= 60) else '🔴')
        absent_total = sum(abs_by_student.values())
        lines_out.append(
            f'• {icon} <b>{esc(short_text(subj["name"], 30))}</b> — {pct_lbl} '
            f'<i>(пропусков: {absent_total}, отметки у {len(participants)} чел.)</i>'
        )
    if not lines_out:
        lines_out.append('✨ <i>Проведённых пар пока нет.</i>')
    active_note = (
        f'👥 <b>Участников с отметками:</b> {len(total_students_with_marks)}\n\n'
        if total_students_with_marks else
        '✨ <i>Пока никто не отмечал пропуски — по умолчанию все пары считаются посещёнными.</i>\n\n'
    )
    return (
        '🎯 <b>ПОСЕЩАЕМОСТЬ ГРУППЫ</b>\n'
        f'<blockquote>📚 {esc(group_name)} • {esc(get_faculty_short(eff_fac))}</blockquote>\n\n'
        f'{active_note}'
        + '\n'.join(lines_out)
        + '\n\n<i>Личную посещаемость и отметки можно вести в личке с ботом: 📊 Учёба → Посещаемость.</i>'
    )


# ==============================================================================
# CALLBACK-ОБРАБОТЧИК УЧЕБНОГО ЦЕНТРА
# ==============================================================================
def _valid_user_or_alert(call):
    user = get_user_data(call.from_user.id)
    if not user or not is_group_valid(user[7], user[0], user[1]):
        _answer_cb(call, '⚠️ Сначала выбери факультет и группу в боте (/start)', show_alert=True)
        return None
    return user


@bot.callback_query_handler(func=lambda call: call.data in ('study_home', 'study_noop') or call.data.startswith('study_'))
def handle_study_callbacks(call):
    sync_username(call.from_user)
    user_id = call.from_user.id
    data = call.data

    if data == 'study_noop':
        _answer_cb(call)
        return

    if data == 'study_home':
        user = _valid_user_or_alert(call)
        if not user:
            return
        _answer_cb(call)
        log_stat_event('study')
        text, markup = build_study_hub(call.from_user)
        if text:
            update_html_view(call.message, text, markup)
        return

    if data == 'study_att' or _RE_ATT_PAGE.match(data):
        user = _valid_user_or_alert(call)
        if not user:
            return
        m_page = _RE_ATT_PAGE.match(data)
        page = int(m_page.group(1)) if m_page else 0
        _answer_cb(call)
        if data == 'study_att':
            log_stat_event('attendance')
        text, markup = build_attendance_overview(call.from_user, page=page)
        if text:
            update_html_view(call.message, text, markup)
        return

    if data == 'study_att_goal':
        user = _valid_user_or_alert(call)
        if not user:
            return
        _answer_cb(call)
        text, markup = build_goal_view(call.from_user)
        update_html_view(call.message, text, markup)
        return

    m_goal = _RE_ATT_GOAL_SET.match(data)
    if m_goal:
        user = _valid_user_or_alert(call)
        if not user:
            return
        new_goal = _set_user_goal(user_id, int(m_goal.group(1)))
        _answer_cb(call, f'🎯 Цель: {new_goal}%')
        text, markup = build_attendance_overview(call.from_user, page=0)
        if text:
            update_html_view(call.message, text, markup)
        return

    m_subj = _RE_ATT_SUBJ.match(data)
    if m_subj:
        user = _valid_user_or_alert(call)
        if not user:
            return
        text, markup = build_subject_detail(call.from_user, m_subj.group(1))
        if text:
            _answer_cb(call)
            update_html_view(call.message, text, markup)
        else:
            _answer_cb(call, '⚠️ Предмет не найден — обнови список', show_alert=True)
        return

    m_list = _RE_ATT_LIST.match(data)
    if m_list:
        user = _valid_user_or_alert(call)
        if not user:
            return
        _answer_cb(call)
        text, markup = build_subject_classes_view(call.from_user, m_list.group(1), page=int(m_list.group(2)))
        if text:
            update_html_view(call.message, text, markup)
        return

    m_cls = _RE_ATT_CLS.match(data)
    if m_cls:
        user = _valid_user_or_alert(call)
        if not user:
            return
        text, markup = build_class_mark_view(
            call.from_user, m_cls.group(1), m_cls.group(2), m_cls.group(3), page=int(m_cls.group(4))
        )
        if text:
            _answer_cb(call)
            update_html_view(call.message, text, markup)
        else:
            _answer_cb(call, '⚠️ Пара не найдена — обнови список', show_alert=True)
        return

    m_set = _RE_ATT_SET.match(data)
    if m_set:
        user = _valid_user_or_alert(call)
        if not user:
            return
        subj_hash, date_key, slot_key, status_code, page_raw = m_set.groups()
        page = int(page_raw)
        status = ATT_STATUS_CODES[status_code]
        dataset = build_attendance_dataset(user[0], user[1], user[7], user_id=user_id)
        subj = _find_subject(dataset, subj_hash)
        item = _find_class_item(subj, date_key, slot_key) if subj else None
        if not subj or not item:
            _answer_cb(call, '⚠️ Пара не найдена — обнови список', show_alert=True)
            return
        _save_attendance_mark(
            user_id, user[7], user[1], item['subject'], item['date_str'], item['time_slot'], status
        )
        status_alerts = {
            'present': '✅ Отмечено: был на паре',
            'absent': '❌ Пропуск записан',
            'excused': '📄 Уважительная причина записана',
        }
        _answer_cb(call, status_alerts.get(status, 'Статус обновлён'))
        notice = f'✏️ Статус пары от <b>{item["date_str"][:5]}</b> обновлён: <b>{ATT_STATUS_LABELS[status]}</b>'
        text, markup = build_subject_classes_view(call.from_user, subj_hash, page=page, notice=notice)
        if text:
            update_html_view(call.message, text, markup)
        return

    if data == 'study_att_export':
        user = _valid_user_or_alert(call)
        if not user:
            return
        try:
            csv_bytes = build_attendance_csv_bytes(user[0], user[1], user[7], user_id)
            bio = io.BytesIO(csv_bytes)
            bio.name = 'attendance_export.csv'
            bot.send_document(
                call.message.chat.id,
                bio,
                caption=(
                    '📊 <b>Посещаемость в CSV</b>\n'
                    f'<i>Группа: {esc(user[1])} • файл можно открыть в Excel / Google Таблицах.</i>'
                ),
                parse_mode='HTML',
            )
            _answer_cb(call, '📥 CSV-файл отправлен')
        except Exception as e_csv:
            _answer_cb(call, f'⚠️ Не удалось отправить CSV: {e_csv}', show_alert=True)
        return

    if data == 'study_deadlines_ics':
        user = _valid_user_or_alert(call)
        if not user:
            return
        try:
            ics_bytes = build_deadlines_ics_bytes(user[1], user[7], viewer_user_id=user_id)
        except Exception as e_ics:
            ics_bytes = None
            print(f'Ошибка генерации .ics дедлайнов: {e_ics}')
        if not ics_bytes:
            _answer_cb(call, 'ℹ️ Ближайших дедлайнов нет — экспортировать нечего', show_alert=True)
            return
        try:
            bio = io.BytesIO(ics_bytes)
            bio.name = 'deadlines_si_uunit.ics'
            bot.send_document(
                call.message.chat.id,
                bio,
                caption=(
                    '📲 <b>Дедлайны в календарь (.ics)</b>\n'
                    '<i>ДЗ и события сессии с напоминанием за сутки. Открой файл на телефоне, '
                    'чтобы добавить всё в Google/Apple Календарь.</i>'
                ),
                parse_mode='HTML',
            )
            _answer_cb(call, '📲 Календарь дедлайнов отправлен')
        except Exception as e_send:
            _answer_cb(call, f'⚠️ Не удалось отправить .ics: {e_send}', show_alert=True)
        return

    if data == 'study_deadlines':
        user = _valid_user_or_alert(call)
        if not user:
            return
        _answer_cb(call)
        log_stat_event('deadlines')
        text, markup = build_deadlines_view(call.from_user)
        if text:
            update_html_view(call.message, text, markup)
        return

    _answer_cb(call)
