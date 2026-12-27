"""Встроенный веб-сервер для Telegram Mini App (WebApp) «Яша».

Запускается в фоновом потоке, если задан WEBAPP_URL или WEBAPP_PORT.
Отдаёт статическую страницу webapp/index.html и JSON API /api/webapp,
авторизация — по Telegram WebApp initData (HMAC-SHA256 с токеном бота).
"""
from datetime import datetime, timedelta
import hashlib
import hmac
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, parse_qsl, urlparse

import core
import schedule_search
import study_tools

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WEBAPP_INDEX_PATH = os.path.join(BASE_DIR, 'webapp', 'index.html')


def verify_telegram_init_data(init_data, bot_token=None, max_age_sec=86400 * 2):
    """Проверяет подпись Telegram WebApp initData. Возвращает dict пользователя или None."""
    if not init_data:
        return None
    token = bot_token or core.TOKEN
    if not token:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    except Exception:
        return None
    received_hash = pairs.pop('hash', '')
    if not received_hash:
        return None
    data_check_string = '\n'.join(f'{k}={pairs[k]}' for k in sorted(pairs))
    secret_key = hmac.new(b'WebAppData', token.encode('utf-8'), hashlib.sha256).digest()
    calc_hash = hmac.new(secret_key, data_check_string.encode('utf-8'), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc_hash, received_hash):
        return None
    try:
        auth_date = int(pairs.get('auth_date', '0') or 0)
    except ValueError:
        return None
    if max_age_sec and auth_date and (time.time() - auth_date) > max_age_sec:
        return None
    try:
        user = json.loads(pairs.get('user', '{}'))
    except Exception:
        return None
    if not isinstance(user, dict) or not user.get('id'):
        return None
    return user


def _start_minutes(time_slot):
    m = re.search(r'(\d{1,2})[:.](\d{2})', str(time_slot or ''))
    if not m:
        return 9999
    try:
        return int(m.group(1)) * 60 + int(m.group(2))
    except ValueError:
        return 9999


def _webapp_day_lessons(eff_fac, course_num, group_name, dt_date):
    dt_aware = datetime(dt_date.year, dt_date.month, dt_date.day, tzinfo=core.LOCAL_TZ)
    w_num, day_name = core.get_current_week_and_day(dt_aware, faculty_code=eff_fac)
    if w_num <= 0 or w_num > 52 or day_name == 'Воскресенье':
        return []
    if w_num in core.PRACTICE_WEEKS.get(group_name, set()):
        return []
    date_str = dt_date.strftime('%d.%m.%Y')
    with core.db_connection() as conn:
        c = conn.cursor()
        c.execute(
            'SELECT s.time_slot, s.subject_name, s.lesson_type, s.teacher, s.room '
            'FROM schedules s JOIN schedule_weeks sw ON s.id = sw.schedule_id '
            'WHERE s.faculty = ? AND s.course_number = ? AND s.group_name = ? '
            'AND s.day_of_week = ? AND sw.week_number = ? '
            'ORDER BY s.time_slot ASC, s.id ASC',
            (eff_fac, int(course_num or 0), group_name, day_name, w_num),
        )
        base = c.fetchall()
        cancelled = {
            r[0] for r in c.execute(
                'SELECT time_slot FROM cancelled_lessons '
                'WHERE (faculty = ? OR faculty = "") AND group_name = ? AND target_date = ?',
                (eff_fac, group_name, date_str),
            ).fetchall()
        }
        repls = c.execute(
            'SELECT time_slot, subject_info FROM replacements '
            'WHERE (faculty = ? OR faculty = "") AND group_name = ? AND target_date = ? '
            'ORDER BY time_slot ASC, id ASC',
            (eff_fac, group_name, date_str),
        ).fetchall()
    repl_slots = {r[0] for r in repls}
    items = []
    for ts, subj, ltype, teacher, room in base:
        if ts in cancelled or ts in repl_slots:
            continue
        items.append({
            'time_slot': ts, 'subject': subj, 'type': ltype or '',
            'teacher': teacher or '', 'room': room or '', 'is_replacement': False,
        })
    for ts, subj in repls:
        items.append({
            'time_slot': ts, 'subject': subj, 'type': 'Замена',
            'teacher': '', 'room': '', 'is_replacement': True,
        })
    items.sort(key=lambda it: _start_minutes(it['time_slot']))
    for it in items:
        it['pair_num'] = core.get_pair_num(it['time_slot'])
        it['time_label'] = re.sub(r'\s*-\s*', '–', str(it['time_slot'] or ''))
    return items


def build_webapp_payload(user_id, week_offset=0, archive_query=''):
    user = core.get_user_data(int(user_id))
    if not user or not core.is_group_valid(user[7], user[0], user[1]):
        return {'ok': False, 'error': 'no_group', 'message': 'Сначала выбери факультет и группу в боте (/start).'}
    course, group_name, _sub, _st, _hw, _notify, _managed, fac_code = user
    eff_fac = fac_code or core.infer_faculty_by_group(group_name)
    try:
        week_offset = max(-4, min(4, int(week_offset or 0)))
    except (TypeError, ValueError):
        week_offset = 0
    now_dt = core.now_local()
    today = now_dt.date()

    with core.db_connection() as conn:
        u_row = conn.execute('SELECT COALESCE(username, "") FROM users WHERE user_id = ?', (int(user_id),)).fetchone()
        session_rows = conn.execute(
            'SELECT id, exam_date, exam_time, subject_name, exam_type, teacher, room '
            'FROM session_exams WHERE (faculty = ? OR faculty = "") AND group_name = ?',
            (eff_fac, group_name),
        ).fetchall()
        hw_rows = conn.execute(
            'SELECT id, target_date, subject_name, hw_text, photo_file_id, doc_file_id, doc_file_name, queue_id, annot_queue_id '
            'FROM homeworks WHERE (faculty = ? OR faculty = "") AND group_name = ? ORDER BY id DESC',
            (eff_fac, group_name),
        ).fetchall()
        done_ids = {
            int(r[0]) for r in conn.execute(
                'SELECT hw_id FROM hw_done WHERE user_id = ?', (int(user_id),)
            ).fetchall()
        }

    # --- Неделя ---
    monday = today - timedelta(days=today.weekday()) + timedelta(days=week_offset * 7)
    week_days = []
    for i in range(6):
        d_obj = monday + timedelta(days=i)
        w_num, day_name = core.get_current_week_and_day(
            datetime(d_obj.year, d_obj.month, d_obj.day, tzinfo=core.LOCAL_TZ), faculty_code=eff_fac
        )
        week_days.append({
            'date': d_obj.strftime('%d.%m'),
            'date_full': d_obj.strftime('%d.%m.%Y'),
            'day': day_name,
            'is_today': d_obj == today,
            'lessons': _webapp_day_lessons(eff_fac, course, group_name, d_obj),
        })
    cur_week_num, _ = core.get_current_week_and_day(now_dt, faculty_code=eff_fac)

    # --- Сессия ---
    session_upcoming = []
    session_passed = []
    for ex_id, ex_date, ex_time, ex_subj, ex_type, ex_teacher, ex_room in session_rows:
        try:
            d_obj = datetime.strptime(str(ex_date), '%d.%m.%Y').date()
        except ValueError:
            continue
        time_norm = core.normalize_hhmm_time(ex_time) or ''
        entry = {
            'id': ex_id, 'date': ex_date, 'time': time_norm,
            'subject': ex_subj or '', 'type': ex_type or 'Экзамен',
            'teacher': ex_teacher or '', 'room': ex_room or '',
            'days_left': (d_obj - today).days,
        }
        if d_obj >= today:
            session_upcoming.append(entry)
        else:
            session_passed.append(entry)
    session_upcoming.sort(key=lambda e: (datetime.strptime(e['date'], '%d.%m.%Y').date(), e['time'] or '99:99'))
    session_passed.sort(key=lambda e: datetime.strptime(e['date'], '%d.%m.%Y').date(), reverse=True)

    # --- Дедлайны ---
    dl_data = study_tools._build_deadlines_data(group_name, eff_fac, viewer_user_id=int(user_id))
    deadlines = {
        'homeworks': [
            {
                'id': e['id'], 'date': e['date_str'], 'days_left': e['days'],
                'subject': e['subject'], 'text': e['text'], 'done': e['done'],
                'has_attach': e['has_attach'], 'has_queue': e['has_queue'],
            }
            for e in dl_data['upcoming_hw']
        ],
        'overdue': [
            {
                'id': e['id'], 'date': e['date_str'], 'days_left': e['days'],
                'subject': e['subject'], 'has_attach': e['has_attach'],
            }
            for e in dl_data['overdue_hw']
        ],
        'exams': [
            {
                'date': e['date_str'], 'days_left': e['days'], 'time': e['time'],
                'subject': e['subject'], 'type': e['type'], 'room': e['room'],
                'teacher': e['teacher'],
            }
            for e in dl_data['upcoming_exams']
        ],
    }

    # --- Архив ---
    nq = core.normalize_search_text(archive_query)
    archive = []
    past_total = 0
    done_past = 0
    for row in hw_rows:
        hw_id, hw_date, hw_subj, hw_text, hw_photo, hw_doc, hw_doc_name, q1, q2 = row
        try:
            d_obj = datetime.strptime(str(hw_date), '%d.%m.%Y').date()
        except ValueError:
            continue
        if d_obj >= today:
            continue
        past_total += 1
        is_done = int(hw_id) in done_ids
        if is_done:
            done_past += 1
        if nq:
            hay = ' '.join(str(x or '') for x in (hw_subj, hw_text, hw_doc_name, hw_date))
            if nq not in core.normalize_search_text(hay):
                continue
        archive.append({
            'id': hw_id, 'date': hw_date, 'subject': hw_subj or '',
            'text': hw_text or '', 'done': is_done,
            'has_attach': bool(hw_photo or hw_doc),
            'doc_name': hw_doc_name or '',
            'has_queue': bool(q1 or q2),
        })
    archive.sort(key=lambda e: (datetime.strptime(e['date'], '%d.%m.%Y').date(), e['id']), reverse=True)
    archive = archive[:60]

    # --- Посещаемость ---
    att_ds = study_tools.build_attendance_dataset(course, group_name, eff_fac, user_id=int(user_id))
    goal = att_ds['goal']
    is_admin_tg = False
    try:
        uname_low = str(u_row[0] if u_row and u_row[0] else '').lower()
        is_admin_tg = (uname_low == core.ADMIN_USERNAME.lower())
    except Exception:
        pass
    can_edit_hw = bool(is_admin_tg or (_st == 1 and ((_managed or group_name) == group_name)))
    attendance_subjects = []
    for subj in att_ds['subjects']:
        st = subj['stats']
        future = st.get('future', 0)
        adv = study_tools._calc_goal_advice(st, future, goal)
        attendance_subjects.append({
            'name': subj['name'],
            'hash': subj['hash'],
            'held': st['held'],
            'counted_total': st['counted_total'],
            'attended': st['attended'],
            'absent': st['absent'],
            'excused': st['excused'],
            'pct': st['pct'],
            'future': future,
            'advice_kind': adv['kind'],
            'max_skips': adv['max_skips'],
            'must_attend': adv['must_attend'],
            'pct_if_all': adv['pct_if_all'],
            'classes': [
                {
                    'date': it['date_str'], 'date_key': it['date_key'], 'slot_key': it['slot_key'],
                    'time': study_tools._fmt_hhmm(it['start_min']),
                    'pair_num': it.get('pair_num') or 0,
                    'status': it.get('status', 'present'),
                    'marked': bool(it.get('marked')),
                }
                for it in subj['held']
            ],
        })
    attendance = {
        'goal': goal,
        'total_held': att_ds['total_held'],
        'total_future': att_ds['total_future'],
        'total_attended': att_ds['total_attended'],
        'total_counted': att_ds['total_counted'],
        'total_absent': att_ds['total_absent'],
        'total_excused': att_ds['total_excused'],
        'pct': att_ds['pct'],
        'subjects': attendance_subjects,
    }

    return {
        'ok': True,
        'user': {
            'id': int(user_id),
            'name': (u_row[0] if u_row and u_row[0] else f'ID {user_id}'),
            'group': group_name,
            'course': course,
            'faculty': core.get_faculty_short(eff_fac),
            'faculty_full': core.get_faculty_full(eff_fac),
            'can_edit_hw': can_edit_hw,
        },
        'week': {
            'offset': week_offset,
            'current_week': cur_week_num,
            'monday': monday.strftime('%d.%m'),
            'saturday': (monday + timedelta(days=5)).strftime('%d.%m'),
            'days': week_days,
        },
        'session': {'upcoming': session_upcoming, 'passed': session_passed[:10]},
        'deadlines': deadlines,
        'archive': {
            'items': archive,
            'total_past': past_total,
            'done_past': done_past,
            'query': str(archive_query or ''),
        },
        'attendance': attendance,
        'generated_at': now_dt.strftime('%d.%m.%Y %H:%M'),
    }


def build_webapp_rooms_payload(user_id, day_offset=0, pair_num=1):
    user = core.get_user_data(int(user_id))
    if not user or not core.is_group_valid(user[7], user[0], user[1]):
        return {'ok': False, 'error': 'no_group', 'message': 'Сначала выбери группу в боте (/start).'}
    eff_fac = user[7] or core.infer_faculty_by_group(user[1])
    try:
        day_offset = max(0, min(2, int(day_offset or 0)))
    except (TypeError, ValueError):
        day_offset = 0
    try:
        pair_num = max(1, min(6, int(pair_num or 1)))
    except (TypeError, ValueError):
        pair_num = 1
    target_dt = core.now_local() + timedelta(days=day_offset)
    week_num, day_name = core.get_current_week_and_day(target_dt, faculty_code=eff_fac)
    date_str = target_dt.strftime('%d.%m.%Y')
    time_slot = core.NUM_TO_TIME_SLOT.get(pair_num, '')
    with core.db_connection() as conn:
        c = conn.cursor()
        all_raw = [r[0] for r in c.execute('SELECT DISTINCT room FROM schedules WHERE faculty = ?', (eff_fac,)).fetchall()]
        all_rooms = set()
        for r_str in all_raw:
            for single in schedule_search.extract_rooms_from_text(r_str):
                low = single.lower()
                if 'конф-зал' not in low and 'не указана' not in low:
                    all_rooms.add(single)
        busy_rows = c.execute(
            'SELECT s.room, s.group_name, s.faculty FROM schedules s '
            'JOIN schedule_weeks sw ON s.id = sw.schedule_id '
            'WHERE s.day_of_week = ? AND sw.week_number = ? AND s.time_slot = ?',
            (day_name, week_num, time_slot),
        ).fetchall()
        canc_raw = c.execute(
            'SELECT COALESCE(NULLIF(faculty, ""), ""), group_name FROM cancelled_lessons '
            'WHERE target_date = ? AND time_slot = ?',
            (date_str, time_slot),
        ).fetchall()
        repl_rows = c.execute(
            'SELECT COALESCE(NULLIF(faculty, ""), ""), group_name, subject_info FROM replacements '
            'WHERE target_date = ? AND time_slot = ?',
            (date_str, time_slot),
        ).fetchall()
    cancelled_keys = {(r[0], r[1]) for r in canc_raw}
    cancelled_unscoped = {r[1] for r in canc_raw if not r[0]}
    replaced_keys = {(r[0], r[1]) for r in repl_rows}
    replaced_unscoped = {r[1] for r in repl_rows if not r[0]}
    busy_rooms = set()
    for r_str, grp, r_fac in busy_rows:
        g_fac = r_fac or core.infer_faculty_by_group(grp)
        if (g_fac, grp) in cancelled_keys or grp in cancelled_unscoped:
            continue
        if (g_fac, grp) in replaced_keys or grp in replaced_unscoped:
            continue
        if week_num in core.PRACTICE_WEEKS.get(grp, set()):
            continue
        for single in schedule_search.extract_rooms_from_text(r_str):
            busy_rooms.add(single)
    for _rf, _rg, r_txt in repl_rows:
        for room in all_rooms:
            num_part = room.replace('ауд.', '').strip()
            if not num_part:
                continue
            if num_part[0].isdigit():
                pattern = rf'(?<![\dа-яёa-z]){re.escape(num_part)}(?![\dа-яёa-z])'
            else:
                pattern = rf'(?<![а-яёa-z]){re.escape(num_part)}(?![а-яёa-z])'
            if re.search(pattern, str(r_txt or ''), re.IGNORECASE):
                busy_rooms.add(room)
    free_rooms = sorted(all_rooms - busy_rooms)
    busy_sorted = sorted(busy_rooms & all_rooms)
    day_labels = {0: 'Сегодня', 1: 'Завтра', 2: 'Послезавтра'}
    week_disp = f'{week_num}-я неделя' if 0 < week_num <= 52 else 'вне учебного графика'
    return {
        'ok': True,
        'day_offset': day_offset,
        'day_label': day_labels.get(day_offset, ''),
        'day_name': day_name,
        'date': date_str,
        'week_label': week_disp,
        'pair_num': pair_num,
        'time_label': re.sub(r'\s*-\s*', '–', time_slot),
        'free': free_rooms,
        'busy': busy_sorted,
        'faculty': core.get_faculty_short(eff_fac),
    }


def process_webapp_action(tg_user, data):
    try:
        uid = int(tg_user.get('id'))
    except (TypeError, ValueError):
        return {'ok': False, 'error': 'auth', 'message': 'Некорректный пользователь'}
    user = core.get_user_data(uid)
    if not user or not core.is_group_valid(user[7], user[0], user[1]):
        return {'ok': False, 'error': 'no_group', 'message': 'Сначала выбери группу в боте (/start).'}
    course, group_name, _sub, is_st, _hw, _notify, managed_group, fac_code = user
    eff_fac = fac_code or core.infer_faculty_by_group(group_name)
    is_admin = str(tg_user.get('username') or '').lower() == core.ADMIN_USERNAME.lower()
    action = str((data or {}).get('action') or '')
    try:
        if action == 'mark_hw':
            hw_id = int(data.get('hw_id') or 0)
            done = bool(data.get('done'))
            with core.db_connection() as conn:
                row = conn.execute('SELECT group_name, faculty FROM homeworks WHERE id = ?', (hw_id,)).fetchone()
            if not row:
                return {'ok': False, 'message': 'Задание не найдено'}
            if not is_admin and (row[0] != group_name or (row[1] and row[1] != eff_fac)):
                return {'ok': False, 'message': 'Это задание другой группы'}
            with core.db_connection() as conn:
                if done:
                    conn.execute(
                        'INSERT OR REPLACE INTO hw_done (user_id, hw_id, done_at) VALUES (?, ?, ?)',
                        (uid, hw_id, core.now_local().strftime('%d.%m.%Y %H:%M')),
                    )
                else:
                    conn.execute('DELETE FROM hw_done WHERE user_id = ? AND hw_id = ?', (uid, hw_id))
            return {'ok': True, 'message': '✅ Отмечено как выполненное' if done else '↩️ Отметка снята'}

        if action == 'edit_hw':
            hw_id = int(data.get('hw_id') or 0)
            new_text = str(data.get('text') or '').strip()
            new_date = str(data.get('date') or '').strip()
            with core.db_connection() as conn:
                row = conn.execute(
                    'SELECT group_name, faculty, added_by, target_date, subject_name FROM homeworks WHERE id = ?',
                    (hw_id,),
                ).fetchone()
            if not row:
                return {'ok': False, 'message': 'Задание не найдено'}
            h_grp, h_fac, h_added_by, old_date, h_subj = row
            allowed = bool(
                is_admin
                or (h_added_by is not None and int(h_added_by) == uid)
                or (is_st == 1 and (managed_group or group_name) == h_grp and (not h_fac or h_fac == eff_fac))
            )
            if not allowed:
                return {'ok': False, 'message': 'Редактировать ДЗ может только автор, староста или админ'}
            if new_date:
                try:
                    datetime.strptime(new_date, '%d.%m.%Y')
                except ValueError:
                    return {'ok': False, 'message': 'Дата должна быть в формате ДД.ММ.ГГГГ'}
            else:
                new_date = old_date
            if len(new_text) > 2000:
                return {'ok': False, 'message': 'Текст задания слишком длинный (до 2000 символов)'}
            with core.db_connection() as conn:
                conn.execute(
                    'UPDATE homeworks SET hw_text = ?, target_date = ? WHERE id = ?',
                    (new_text, new_date, hw_id),
                )
            return {'ok': True, 'message': '✏️ Домашнее задание обновлено'}

        if action == 'att_set':
            subj_hash = str(data.get('hash') or '')
            date_key = str(data.get('d') or '')
            slot_key = str(data.get('s') or '')
            st_code = str(data.get('st') or '1')
            status = study_tools.ATT_STATUS_CODES.get(st_code, st_code)
            if status not in ('present', 'absent', 'excused'):
                return {'ok': False, 'message': 'Некорректный статус'}
            ds = study_tools.build_attendance_dataset(course, group_name, eff_fac, user_id=uid)
            subj = study_tools._find_subject(ds, subj_hash)
            item = study_tools._find_class_item(subj, date_key, slot_key) if subj else None
            if not subj or not item:
                return {'ok': False, 'message': 'Пара не найдена — обнови данные'}
            study_tools._save_attendance_mark(
                uid, eff_fac, group_name, item['subject'], item['date_str'], item['time_slot'], status
            )
            labels = {'present': '✅ Посещено', 'absent': '❌ Пропуск', 'excused': '📄 Уважительная'}
            return {'ok': True, 'message': labels[status]}
    except Exception as e:
        core.log_error_event('webapp_action', e, f'action={action} user={uid}')
        return {'ok': False, 'message': 'Внутренняя ошибка. Попробуй ещё раз.'}
    return {'ok': False, 'message': 'Неизвестное действие'}


class WebAppHandler(BaseHTTPRequestHandler):
    server_version = 'YashaWebApp/1.0'

    def log_message(self, fmt, *args):
        return

    def _send(self, code, body, content_type):
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path in ('/', '/index.html') or parsed.path.endswith('/index.html'):
            try:
                with open(WEBAPP_INDEX_PATH, 'rb') as f:
                    html_bytes = f.read()
                self._send(200, html_bytes, 'text/html; charset=utf-8')
            except Exception as e:
                self._send(500, f'WebApp не найден: {e}', 'text/plain; charset=utf-8')
            return
        if parsed.path == '/health':
            self._send(200, json.dumps({'ok': True}), 'application/json; charset=utf-8')
            return
        if parsed.path == '/api/webapp' or parsed.path.endswith('/api/webapp'):
            qs = parse_qs(parsed.query)
            init_data = (qs.get('initData') or [''])[0]
            tg_user = verify_telegram_init_data(init_data)
            if not tg_user:
                self._send(403, json.dumps({'ok': False, 'error': 'auth', 'message': 'Недействительные данные Telegram WebApp'}, ensure_ascii=False), 'application/json; charset=utf-8')
                return
            week_offset = (qs.get('week_offset') or ['0'])[0]
            archive_query = (qs.get('archive_query') or [''])[0]
            try:
                payload = build_webapp_payload(int(tg_user['id']), week_offset=week_offset, archive_query=archive_query)
            except Exception as e:
                payload = {'ok': False, 'error': 'internal', 'message': str(e)}
            self._send(200, json.dumps(payload, ensure_ascii=False), 'application/json; charset=utf-8')
            return
        if parsed.path == '/api/webapp/rooms' or parsed.path.endswith('/api/webapp/rooms'):
            qs = parse_qs(parsed.query)
            init_data = (qs.get('initData') or [''])[0]
            tg_user = verify_telegram_init_data(init_data)
            if not tg_user:
                self._send(403, json.dumps({'ok': False, 'error': 'auth', 'message': 'Недействительные данные Telegram WebApp'}, ensure_ascii=False), 'application/json; charset=utf-8')
                return
            day_offset = (qs.get('day') or ['0'])[0]
            pair_num = (qs.get('pair') or ['1'])[0]
            try:
                payload = build_webapp_rooms_payload(int(tg_user['id']), day_offset=day_offset, pair_num=pair_num)
            except Exception as e:
                payload = {'ok': False, 'error': 'internal', 'message': str(e)}
            self._send(200, json.dumps(payload, ensure_ascii=False), 'application/json; charset=utf-8')
            return
        self._send(404, 'Not found', 'text/plain; charset=utf-8')

    def do_POST(self):
        parsed = urlparse(self.path)
        if not (parsed.path == '/api/webapp/action' or parsed.path.endswith('/api/webapp/action')):
            self._send(404, 'Not found', 'text/plain; charset=utf-8')
            return
        try:
            length = int(self.headers.get('Content-Length', '0') or 0)
            raw = self.rfile.read(min(length, 200000))
            body = json.loads(raw.decode('utf-8'))
        except Exception:
            self._send(400, json.dumps({'ok': False, 'message': 'Некорректный запрос'}, ensure_ascii=False), 'application/json; charset=utf-8')
            return
        tg_user = verify_telegram_init_data(str(body.get('initData') or ''))
        if not tg_user:
            self._send(403, json.dumps({'ok': False, 'error': 'auth', 'message': 'Недействительные данные Telegram WebApp'}, ensure_ascii=False), 'application/json; charset=utf-8')
            return
        result = process_webapp_action(tg_user, body)
        self._send(200, json.dumps(result, ensure_ascii=False), 'application/json; charset=utf-8')


def start_webapp_server_in_thread(host=None, port=None):
    host = host or os.getenv('WEBAPP_HOST', '0.0.0.0')
    try:
        port = int(port if port is not None else (os.getenv('WEBAPP_PORT', '8080') or '8080'))
    except ValueError:
        port = 8080
    server = ThreadingHTTPServer((host, port), WebAppHandler)
    t = threading.Thread(target=server.serve_forever, name='WebAppServer', daemon=True)
    t.start()
    print(f'Telegram Mini App сервер запущен: http://{host}:{port}/')
    return server
