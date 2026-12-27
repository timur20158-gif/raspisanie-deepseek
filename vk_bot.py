import html
import io
import json
import os
import queue
import re
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
import time
from datetime import datetime, timedelta

import vk_api
from vk_api.bot_longpoll import VkBotEventType, VkBotLongPoll
from vk_api.exceptions import ApiError
from vk_api.keyboard import VkKeyboard, VkKeyboardColor
from vk_api.upload import VkUpload
from vk_api.utils import get_random_id

import core
import study_tools
from core import (
    ADMIN_USERNAME,
    DAYS_RUS,
    FACULTIES_META,
    FACULTY_ORDER,
    LOCAL_TZ,
    NUM_TO_TIME_SLOT,
    PAIR_EMOJIS,
    PAIR_NUMBERS,
    SHORT_DAYS_RUS,
    build_progress_bar,
    db_connection,
    enqueue_hw_media,
    enqueue_message,
    esc,
    find_course_and_faculty_by_group,
    format_pair_prefix as tg_format_pair_prefix,
    get_bound_group_chats,
    get_current_week_and_day,
    get_faculty_full,
    get_faculty_short,
    get_lesson_type_badge,
    get_pair_num,
    infer_faculty_by_group,
    is_extra_hw_lists_enabled,
    is_session_mode_enabled,
    is_subject_match,
    log_stat_event,
    normalize_hhmm_time,
    normalize_search_text,
    now_local,
    parse_photo_ids,
    serialize_photo_ids,
    set_extra_hw_lists_enabled,
    short_text,
)
from homework import find_upcoming_dates_for_subject, get_author_display_by_id
from schedule_search import (
    extract_rooms_from_text,
    extract_teacher_surname_initials,
    get_all_group_subjects,
    get_all_unique_teachers,
    get_day_lessons_for_date,
    get_homeworks_for_date,
    is_homework_passed_today,
)


# --- НАСТРОЙКИ ---
VK_TOKEN = os.getenv('VK_TOKEN', 'YOUR_VK_COMMUNITY_TOKEN_HERE')
VK_GROUP_ID = int(os.getenv('VK_GROUP_ID', '0') or '0')
VK_ADMIN_ID = int(os.getenv('VK_ADMIN_ID', '0') or '0')
TG_BOT_LINK = os.getenv('TG_BOT_LINK', '')

_VK_API = None
_VK_SESSION = None
_VK_SEND_QUEUE = queue.Queue()
_VK_MASCOT_CACHE = {}
_VK_MASCOT_LOCK = threading.Lock()


def _vk_sender_worker():
    while True:
        task = _VK_SEND_QUEUE.get()
        if task is None:
            _VK_SEND_QUEUE.task_done()
            break
        broadcast_job_id = task[4] if len(task) > 4 else None
        peer_id = task[0]
        try:
            if _VK_API is not None:
                peer_id, text, attachment, keyboard = task[:4]
                chunks = [text[i : i + 3900] for i in range(0, len(text), 3900)] or ['']
                for idx, ch in enumerate(chunks):
                    params = {
                        'peer_id': peer_id,
                        'message': ch,
                        'random_id': get_random_id(),
                    }
                    if attachment and idx == len(chunks) - 1:
                        params['attachment'] = attachment
                    if keyboard and idx == len(chunks) - 1:
                        params['keyboard'] = keyboard
                    _VK_API.messages.send(**params)
                if broadcast_job_id:
                    core.update_broadcast_delivery(broadcast_job_id, 'vk', peer_id, 'ok', '')
        except ApiError as api_e:
            if getattr(api_e, 'code', None) in (901, 902):
                try:
                    with db_connection() as conn:
                        conn.execute(
                            'UPDATE vk_users SET sub_morning = 0, sub_evening = 0, notify_updates = 0, is_blocked = 1 WHERE vk_user_id = ?',
                            (int(peer_id),),
                        )
                except Exception:
                    pass
                if broadcast_job_id:
                    core.update_broadcast_delivery(broadcast_job_id, 'vk', peer_id, 'blocked', 'Пользователь заблокировал сообщения VK')
            else:
                print(f'Ошибка VK API ({getattr(api_e, "code", "")}): {api_e}')
                if broadcast_job_id:
                    core.update_broadcast_delivery(broadcast_job_id, 'vk', peer_id, 'error', f'VK API {getattr(api_e, "code", "")}')
        except Exception as e:
            print(f'Ошибка фоновой отправки VK: {e}')
            if broadcast_job_id:
                core.update_broadcast_delivery(broadcast_job_id, 'vk', peer_id, 'error', str(e)[:200])
        finally:
            _VK_SEND_QUEUE.task_done()
            time.sleep(0.06)


_vk_sender_thread = threading.Thread(target=_vk_sender_worker, name='VKSenderWorker', daemon=True)
_vk_sender_thread.start()


def enqueue_vk_msg(peer_id, text, attachment=None, keyboard=None, broadcast_job_id=None):
    _VK_SEND_QUEUE.put((int(peer_id), str(text or ''), attachment, keyboard, broadcast_job_id))


def notify_vk_group_users(faculty_code, group_name, plain_text, exclude_vk_id=None):
    eff_fac = faculty_code or infer_faculty_by_group(group_name)
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT vk_user_id FROM vk_users '
            'WHERE (faculty = ? OR faculty = "") AND group_name = ? AND notify_updates = 1 AND COALESCE(is_blocked, 0) = 0',
            (eff_fac, group_name),
        )
        rows = cursor.fetchall()
    for (uid,) in rows:
        if exclude_vk_id and int(uid) == int(exclude_vk_id):
            continue
        enqueue_vk_msg(uid, plain_text)


_VK_UPLOAD_INSTANCE = None
_VK_UPLOAD_LOCK = threading.Lock()


def _get_vk_uploader():
    global _VK_UPLOAD_INSTANCE
    if _VK_UPLOAD_INSTANCE is None and _VK_SESSION is not None:
        _VK_UPLOAD_INSTANCE = VkUpload(_VK_SESSION)
    return _VK_UPLOAD_INSTANCE


def _get_vk_mascot_attachment(art_name, peer_id):
    """Возвращает кэшированный attachment Яши (RAM + SQLite) и загружает в VK только при первом обращении."""
    if not art_name or _VK_SESSION is None:
        return None
    effective_art = core.resolve_mascot_art_name(art_name)
    with _VK_MASCOT_LOCK:
        cached = _VK_MASCOT_CACHE.get(effective_art)
    if cached:
        return cached

    db_cached = core.get_cached_mascot_media('vk', effective_art)
    if db_cached:
        with _VK_MASCOT_LOCK:
            _VK_MASCOT_CACHE[effective_art] = db_cached
        return db_cached

    fpath = core._find_mascot_file_raw(effective_art)
    if not fpath:
        return None
    with _VK_UPLOAD_LOCK:
        with _VK_MASCOT_LOCK:
            cached_again = _VK_MASCOT_CACHE.get(effective_art)
        if cached_again:
            return cached_again
        try:
            upload = _get_vk_uploader()
            res = upload.photo_messages(fpath, peer_id=peer_id)
            if res:
                p = res[0]
                att = f'photo{p["owner_id"]}_{p["id"]}'
                with _VK_MASCOT_LOCK:
                    _VK_MASCOT_CACHE[effective_art] = att
                core.set_cached_mascot_media('vk', effective_art, att)
                return att
        except Exception as e:
            print(f'Ошибка загрузки арта Яши в VK ({effective_art}): {e}')
    return None


def send_vk_mascot_art(vk, peer_id, art_name, text, keyboard=None):
    effective_art = core.resolve_mascot_art_name(art_name)
    att = _get_vk_mascot_attachment(art_name, peer_id)
    try:
        send_vk_msg(vk, peer_id, text, keyboard=keyboard, attachment=att)
    except Exception:
        if att:
            with _VK_MASCOT_LOCK:
                _VK_MASCOT_CACHE.pop(effective_art, None)
            core.delete_cached_mascot_media('vk', effective_art)
        send_vk_msg(vk, peer_id, text, keyboard=keyboard)


def _fetch_vk_full_name(vk, vk_user_id):
    try:
        info = vk.users.get(user_ids=vk_user_id)
        if info:
            first = info[0].get('first_name', '').strip()
            last = info[0].get('last_name', '').strip()
            name = f'{first} {last}'.strip()
            if name:
                return name
    except Exception:
        pass
    return f'id{vk_user_id}'


def get_vk_user(vk_user_id):
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT faculty, course, group_name, state, payload_json, '
            'COALESCE(is_starosta, 0), COALESCE(managed_group, ""), '
            'COALESCE(sub_morning, 0), COALESCE(sub_evening, 0), '
            'COALESCE(notify_updates, 0), COALESCE(full_name, "") '
            'FROM vk_users WHERE vk_user_id = ?',
            (int(vk_user_id),),
        )
        row = cursor.fetchone()
    if not row:
        return None
    try:
        payload = json.loads(row[4]) if row[4] else {}
    except Exception:
        payload = {}
    return {
        'faculty': row[0] or '',
        'course': int(row[1] or 0),
        'group_name': row[2] or '',
        'state': row[3] or '',
        'payload': payload,
        'is_starosta': int(row[5] or 0),
        'managed_group': row[6] or '',
        'sub_morning': int(row[7] or 0),
        'sub_evening': int(row[8] or 0),
        'notify_updates': int(row[9] or 0),
        'full_name': row[10] or '',
    }


def upsert_vk_user(vk_user_id, **kwargs):
    cur = get_vk_user(vk_user_id)
    now_ts = time.time()
    is_new = cur is None
    if is_new:
        cur = {
            'faculty': '',
            'course': 0,
            'group_name': '',
            'state': '',
            'payload': {},
            'is_starosta': 0,
            'managed_group': '',
            'sub_morning': 0,
            'sub_evening': 0,
            'notify_updates': 0,
            'full_name': '',
        }
    for k, v in kwargs.items():
        if k in cur and v is not None:
            cur[k] = v

    with db_connection() as conn:
        cursor = conn.cursor()
        if is_new:
            cursor.execute(
                'INSERT INTO vk_users '
                '(vk_user_id, faculty, course, group_name, state, payload_json, last_active, created_at, '
                'is_starosta, managed_group, sub_morning, sub_evening, notify_updates, full_name) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (
                    int(vk_user_id),
                    cur['faculty'],
                    int(cur['course']),
                    cur['group_name'],
                    cur['state'],
                    json.dumps(cur['payload'], ensure_ascii=False),
                    now_ts,
                    now_ts,
                    int(cur['is_starosta']),
                    cur['managed_group'],
                    int(cur['sub_morning']),
                    int(cur['sub_evening']),
                    int(cur['notify_updates']),
                    cur['full_name'],
                ),
            )
        else:
            cursor.execute(
                'UPDATE vk_users SET faculty=?, course=?, group_name=?, state=?, payload_json=?, '
                'last_active=?, is_starosta=?, managed_group=?, sub_morning=?, sub_evening=?, '
                'notify_updates=?, full_name=?, is_blocked=0 WHERE vk_user_id=?',
                (
                    cur['faculty'],
                    int(cur['course']),
                    cur['group_name'],
                    cur['state'],
                    json.dumps(cur['payload'], ensure_ascii=False),
                    now_ts,
                    int(cur['is_starosta']),
                    cur['managed_group'],
                    int(cur['sub_morning']),
                    int(cur['sub_evening']),
                    int(cur['notify_updates']),
                    cur['full_name'],
                    int(vk_user_id),
                ),
            )
    return cur


def format_pair_prefix(time_slot):
    clean = str(time_slot or '').strip()
    num = PAIR_NUMBERS.get(clean)
    if not num:
        for slot, n in PAIR_NUMBERS.items():
            if clean.startswith(slot[:5]):
                num = n
                break
    if num:
        return f'{PAIR_EMOJIS.get(num, f"{num}.")} {num} пара ({clean})'
    return f'⏰ {clean}'


def get_faculty_structure():
    struct = {f: {} for f in FACULTY_ORDER}
    with db_connection() as conn:
        cursor = conn.cursor()
        try:
            cursor.execute(
                'SELECT DISTINCT faculty, course_number, group_name FROM schedules '
                'ORDER BY faculty ASC, course_number ASC, group_name ASC'
            )
            for fac, crs, grp in cursor.fetchall():
                fac = fac or 'ЕМФ'
                struct.setdefault(fac, {}).setdefault(int(crs), []).append(grp)
        except Exception:
            pass
    return struct


# --- МЕДИА-МОСТ TG -> VK (С КЭШИРОВАНИЕМ И БЛОКИРОВКОЙ ПО hw_id) ---
_MEDIA_BRIDGE_MASTER_LOCK = threading.Lock()
_MEDIA_BRIDGE_LOCKS = {}


def _get_hw_bridge_lock(hw_id):
    with _MEDIA_BRIDGE_MASTER_LOCK:
        lock = _MEDIA_BRIDGE_LOCKS.get(int(hw_id))
        if lock is None:
            lock = threading.Lock()
            _MEDIA_BRIDGE_LOCKS[int(hw_id)] = lock
        return lock


def get_or_upload_vk_attachments(hw_id, photo_file_id, doc_file_id, doc_file_name, peer_id):
    if not (photo_file_id or doc_file_id) or _VK_SESSION is None:
        return ''
    with _get_hw_bridge_lock(hw_id):
        with db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute('SELECT COALESCE(vk_attachments, "") FROM homeworks WHERE id = ?', (int(hw_id),))
            row = cursor.fetchone()
            if row and row[0]:
                return row[0]

        attachments = []
        try:
            upload = VkUpload(_VK_SESSION)
            photo_ids = parse_photo_ids(photo_file_id)
            for pid in photo_ids[:5]:
                if str(pid).startswith(('http://', 'https://')):
                    continue
                try:
                    f_info = core.bot.get_file(pid)
                    raw_bytes = core.bot.download_file(f_info.file_path)
                    bio = io.BytesIO(raw_bytes)
                    bio.name = 'photo.jpg'
                    res = upload.photo_messages(bio, peer_id=peer_id)
                    if res:
                        p = res[0]
                        attachments.append(f'photo{p["owner_id"]}_{p["id"]}')
                except Exception as e_p:
                    print(f'VK media bridge photo err (hw {hw_id}): {e_p}')

            if doc_file_id and not str(doc_file_id).startswith(('http://', 'https://')):
                try:
                    f_info = core.bot.get_file(doc_file_id)
                    raw_bytes = core.bot.download_file(f_info.file_path)
                    bio = io.BytesIO(raw_bytes)
                    bio.name = doc_file_name or 'document.bin'
                    res = upload.document_message(bio, title=(doc_file_name or 'Документ'), peer_id=peer_id)
                    if res and 'doc' in res:
                        d = res['doc']
                        attachments.append(f'doc{d["owner_id"]}_{d["id"]}')
                except Exception as e_d:
                    print(f'VK media bridge doc err (hw {hw_id}): {e_d}')
        except Exception as e:
            print(f'VK media bridge err: {e}')

        att_str = ','.join(attachments)
        if att_str:
            with db_connection() as conn:
                cursor = conn.cursor()
                cursor.execute('UPDATE homeworks SET vk_attachments = ? WHERE id = ?', (att_str, int(hw_id)))
        return att_str


# --- ЖИВОЙ СТАТУС И ГЕНЕРАЦИЯ ТЕКСТОВ РАСПИСАНИЯ ---
def _build_today_live_status_plain(rows, replacements, now_dt):
    """Живой статус текущей пары / перемены для VK (аналог Telegram)."""
    slots_info = []
    for time_slot, subject, l_type, teacher, room, _ in rows:
        parts = str(time_slot or '').split('-')
        if len(parts) != 2:
            continue
        try:
            st_t = datetime.strptime(parts[0].strip(), '%H:%M').time()
            en_t = datetime.strptime(parts[1].strip(), '%H:%M').time()
        except ValueError:
            continue
        slots_info.append((st_t, en_t, get_pair_num(time_slot), room, subject))
    for r_time, r_subj in replacements:
        parts = str(r_time or '').split('-')
        if len(parts) != 2:
            continue
        try:
            st_t = datetime.strptime(parts[0].strip(), '%H:%M').time()
            en_t = datetime.strptime(parts[1].strip(), '%H:%M').time()
        except ValueError:
            continue
        slots_info.append((st_t, en_t, get_pair_num(r_time), '', r_subj))

    if not slots_info:
        return ''
    slots_info.sort(key=lambda x: x[0])
    now_t = now_dt.time()
    now_min = now_t.hour * 60 + now_t.minute

    for st_t, en_t, p_num, room, subj in slots_info:
        st_m = st_t.hour * 60 + st_t.minute
        en_m = en_t.hour * 60 + en_t.minute
        if st_m <= now_min < en_m:
            elapsed = now_min - st_m
            total = max(1, en_m - st_m)
            left_m = en_m - now_min
            bar = build_progress_bar(elapsed, total, width=10)
            p_lbl = f'{p_num}-я пара' if p_num else 'пара'
            return f'🐾 Идёт {p_lbl}: {bar} (осталось {left_m} мин)\n'

    for st_t, en_t, p_num, room, subj in slots_info:
        st_m = st_t.hour * 60 + st_t.minute
        if now_min < st_m:
            wait_m = st_m - now_min
            p_lbl = f'{p_num}-й пары' if p_num else 'пары'
            room_p = f' ({room})' if room else ''
            if wait_m <= 65:
                return f'🐾 Перемена • до {p_lbl}{room_p}: {wait_m} мин\n'
            hrs, mins = divmod(wait_m, 60)
            return f'🐾 До {p_lbl}{room_p}: {hrs} ч {mins} мин\n'

    return '🐾 Все пары на сегодня уже закончились — можно выдохнуть!\n'


def _format_hw_badges_plain(hw_photo, hw_doc_id, hw_doc_name):
    p_list = parse_photo_ids(hw_photo)
    badges = []
    if p_list:
        badges.append(f'📷 фото: {len(p_list)} шт.')
    if hw_doc_id:
        badges.append(f'📎 {hw_doc_name or "файл"}')
    return f' [{", ".join(badges)}]' if badges else ''


def get_day_schedule_plain(target_date, fac_code, course, group_name):
    if not fac_code:
        _, fac_code = find_course_and_faculty_by_group(group_name)
    eff_fac = fac_code or infer_faculty_by_group(group_name)
    week_num, day_name = get_current_week_and_day(target_date, faculty_code=eff_fac)
    date_str = target_date.strftime('%d.%m.%Y')
    fac_short = get_faculty_short(eff_fac or 'ЕМФ')

    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT s.time_slot, s.subject_name, s.lesson_type, s.teacher, s.room, s.weeks_raw '
            'FROM schedules s '
            'JOIN schedule_weeks sw ON s.id = sw.schedule_id '
            'WHERE s.faculty = ? AND s.course_number = ? AND s.group_name = ? '
            'AND s.day_of_week = ? AND sw.week_number = ? '
            'ORDER BY s.time_slot ASC, s.id ASC',
            (eff_fac, course, group_name, day_name, week_num),
        )
        all_rows = cursor.fetchall()

        cursor.execute(
            'SELECT time_slot FROM cancelled_lessons '
            'WHERE (faculty = ? OR faculty = "") AND group_name = ? AND target_date = ?',
            (eff_fac, group_name, date_str),
        )
        cancelled_slots = {r[0] for r in cursor.fetchall()}

        cursor.execute(
            'SELECT time_slot, subject_info FROM replacements '
            'WHERE (faculty = ? OR faculty = "") AND group_name = ? AND target_date = ? '
            'ORDER BY time_slot ASC, id ASC',
            (eff_fac, group_name, date_str),
        )
        replacements = cursor.fetchall()
        replaced_slots = {r[0] for r in replacements}

    rows = [r for r in all_rows if r[0] not in cancelled_slots and r[0] not in replaced_slots]
    hw_list = get_homeworks_for_date(group_name, date_str, faculty_code=eff_fac)
    hw_by_subj = {}
    for hw_id, hw_subj, hw_text, hw_photo, hw_doc_id, hw_doc_name in hw_list:
        hw_by_subj.setdefault(hw_subj.strip(), []).append(
            (hw_id, hw_subj, hw_text, hw_photo, hw_doc_id, hw_doc_name)
        )
    matched_hw_ids = set()

    week_disp = f'{week_num}-я' if week_num > 0 else 'ещё не началась'
    lines = [
        f'📅 {day_name.upper()}, {date_str}',
        f'🏛 {fac_short} • 🎓 {group_name} • 📆 {week_disp} нед.',
        '',
    ]

    if week_num <= 0 and not replacements:
        lines.append(f'⏳ Новый учебный год стартует с {core.ACADEMIC_YEAR_START_DATE.strftime("%d.%m.%Y")} — пока можно отдохнуть!')
    elif week_num > 52 and not replacements:
        lines.append('⏳ Расписание на новый учебный год ещё не загружено администратором.')
    elif day_name == 'Воскресенье' and not replacements:
        lines.append('🐾 Воскресенье — Яша свернулся калачиком и отдыхает! Набирайся сил перед новой учебной неделей.')
    elif week_num in core.PRACTICE_WEEKS.get(group_name, set()) and not replacements:
        lines.append('🛠 На этой неделе аудиторных пар нет — у группы проходит практика.')
    elif not rows and not replacements:
        if cancelled_slots:
            lines.append('🐾 Все пары на этот день отменены — Яша одобряет внезапный выходной!')
        else:
            lines.append('🐾 Яша проверил расписание — пар на этот день нет, можно спокойно отдохнуть!')
    else:
        now_dt = now_local()
        if target_date.date() == now_dt.date():
            live_line = _build_today_live_status_plain(rows, replacements, now_dt)
            if live_line:
                lines.append(live_line.rstrip())
                lines.append('')
        for time_slot, subj, l_type, teacher, room, weeks_raw in rows:
            lines.append(f'{format_pair_prefix(time_slot)}')
            lines.append(f'{get_lesson_type_badge(l_type)} {subj} ({l_type})')
            lines.append(f'📍 {room} • 👤 {teacher}')
            lines.append(f'🗓 Недели: {weeks_raw}')
            for k, items in hw_by_subj.items():
                if is_subject_match(k, subj):
                    for item in items:
                        if item[0] not in matched_hw_ids:
                            matched_hw_ids.add(item[0])
                            badge_str = _format_hw_badges_plain(item[3], item[4], item[5])
                            hw_disp = item[2].strip() if item[2] else '(см. вложение)'
                            lines.append(f'📝 ДЗ: {hw_disp}{badge_str}')
            lines.append('')

    if replacements:
        lines.append('⚡ ИЗМЕНЕНИЯ / ЗАМЕНЫ НА ЭТОТ ДЕНЬ:')
        for r_time, r_subj in replacements:
            lines.append(f'🔄 {format_pair_prefix(r_time)}')
            lines.append(f'👉 {r_subj}')
            for k, items in hw_by_subj.items():
                if is_subject_match(k, r_subj):
                    for item in items:
                        if item[0] not in matched_hw_ids:
                            matched_hw_ids.add(item[0])
                            badge_str = _format_hw_badges_plain(item[3], item[4], item[5])
                            hw_disp = item[2].strip() if item[2] else '(см. вложение)'
                            lines.append(f'📝 ДЗ: {hw_disp}{badge_str}')
            lines.append('')

    unmatched_hws = [h for h in hw_list if h[0] not in matched_hw_ids]
    if unmatched_hws:
        lines.append('📚 ДОМАШНИЕ ЗАДАНИЯ НА ЭТОТ ДЕНЬ:')
        for _, subj, hw_text, hw_photo, hw_doc_id, hw_doc_name in unmatched_hws:
            badge_str = _format_hw_badges_plain(hw_photo, hw_doc_id, hw_doc_name)
            body = hw_text.strip() if hw_text else '(см. вложение в «📚 Домашка»)'
            lines.append(f'• {subj}: {body}{badge_str}')

    return '\n'.join(lines).strip()


def get_week_schedule_plain(target_date, fac_code, course, group_name):
    if not fac_code:
        _, fac_code = find_course_and_faculty_by_group(group_name)
    eff_fac = fac_code or infer_faculty_by_group(group_name)
    week_num, _ = get_current_week_and_day(target_date, faculty_code=eff_fac)
    monday = target_date - timedelta(days=target_date.weekday())
    saturday = monday + timedelta(days=5)
    fac_short = get_faculty_short(eff_fac or 'ЕМФ')

    week_title = f'НА {week_num}-Ю НЕДЕЛЮ' if week_num > 0 else '(ДО СТАРТА УЧЕБНОГО ГОДА)'
    lines = [
        f'🗓 РАСПИСАНИЕ {week_title} ({monday.strftime("%d.%m")} — {saturday.strftime("%d.%m.%Y")})',
        f'🏛 {fac_short} • 🎓 {group_name}',
    ]
    if week_num <= 0:
        lines.append(f'\n⏳ Учебный год начинается с {core.ACADEMIC_YEAR_START_DATE.strftime("%d.%m.%Y")}.')
        return '\n'.join(lines)
    if week_num > 52:
        lines.append('\n⏳ Расписание на новый учебный год ещё не загружено администратором.')
        return '\n'.join(lines)
    if week_num in core.PRACTICE_WEEKS.get(group_name, set()):
        lines.append('\n🛠 Всю эту неделю у вашей группы проходит практика по учебному плану.')
        return '\n'.join(lines)

    valid_days = []
    for i in range(6):
        dt = monday + timedelta(days=i)
        if dt.date() >= core.ACADEMIC_YEAR_START_DATE.date():
            valid_days.append((dt, DAYS_RUS[i], dt.strftime('%d.%m.%Y')))
    if not valid_days:
        lines.append('\n✨ На этой неделе учебных пар в расписании не нашлось.')
        return '\n'.join(lines)

    date_strs = [d[2] for d in valid_days]
    ph = ','.join('?' * len(date_strs))

    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT s.day_of_week, s.time_slot, s.subject_name, s.lesson_type, s.teacher, s.room '
            'FROM schedules s '
            'JOIN schedule_weeks sw ON s.id = sw.schedule_id '
            'WHERE s.faculty = ? AND s.course_number = ? AND s.group_name = ? '
            'AND sw.week_number = ? ORDER BY s.time_slot ASC, s.id ASC',
            (eff_fac, course, group_name, week_num),
        )
        sched_by_day = {}
        for d_name, t_slot, subj, l_type, teacher, room in cursor.fetchall():
            sched_by_day.setdefault(d_name, []).append((t_slot, subj, l_type, teacher, room))

        cursor.execute(
            f'SELECT target_date, time_slot FROM cancelled_lessons '
            f'WHERE (faculty = ? OR faculty = "") AND group_name = ? AND target_date IN ({ph})',
            [eff_fac, group_name] + date_strs,
        )
        canc_by_date = {}
        for c_d, c_t in cursor.fetchall():
            canc_by_date.setdefault(c_d, set()).add(c_t)

        cursor.execute(
            f'SELECT target_date, time_slot, subject_info FROM replacements '
            f'WHERE (faculty = ? OR faculty = "") AND group_name = ? AND target_date IN ({ph}) '
            f'ORDER BY time_slot ASC, id ASC',
            [eff_fac, group_name] + date_strs,
        )
        repl_by_date = {}
        for r_d, r_t, r_s in cursor.fetchall():
            repl_by_date.setdefault(r_d, []).append((r_t, r_s))

        cursor.execute(
            f'SELECT target_date, COUNT(*) FROM homeworks '
            f'WHERE (faculty = ? OR faculty = "") AND group_name = ? AND target_date IN ({ph}) '
            f'GROUP BY target_date',
            [eff_fac, group_name] + date_strs,
        )
        hw_cnt_by_date = dict(cursor.fetchall())

    has_any = False
    for dt, d_name, d_str in valid_days:
        canc = canc_by_date.get(d_str, set())
        repls = repl_by_date.get(d_str, [])
        repl_slots = {r[0] for r in repls}
        rows = [r for r in sched_by_day.get(d_name, []) if r[0] not in canc and r[0] not in repl_slots]
        hw_count = hw_cnt_by_date.get(d_str, 0)
        if rows or repls or hw_count:
            has_any = True
            hw_mark = f'  📝 ДЗ: {hw_count}' if hw_count else ''
            lines.append(f'\n🔹 {d_name.upper()} ({dt.strftime("%d.%m")}){hw_mark}')
            for t_slot, subj, l_type, teacher, room in rows:
                lines.append(f'  {format_pair_prefix(t_slot)} {get_lesson_type_badge(l_type)} {subj} ({l_type})')
                lines.append(f'     📍 {room} · 👤 {teacher}')
            for r_t, r_s in repls:
                lines.append(f'  🔄 [ЗАМЕНА] {format_pair_prefix(r_t)} — {r_s}')

    if not has_any:
        lines.append('\n✨ На этой неделе учебных пар в расписании не нашлось.')
    return '\n'.join(lines)


# --- ДОМАШНИЕ ЗАДАНИЯ: МЕНЮ, ПЕРИОДЫ, КАРТОЧКА, СЛОТЫ, ДОБАВЛЕНИЕ ---
def get_active_hws(fac_code, course, group_name, days_limit=None, exact_date=None):
    eff_fac = fac_code or infer_faculty_by_group(group_name)
    now_dt = now_local()
    today = now_dt.date()
    today_slot_map = (
        get_day_lessons_for_date(now_dt, course, group_name, faculty_code=eff_fac)[0]
        if course
        else {}
    )
    with db_connection() as conn:
        cursor = conn.cursor()
        if exact_date:
            cursor.execute(
                'SELECT id, target_date, subject_name, hw_text, photo_file_id, doc_file_id, doc_file_name, queue_id, annot_queue_id '
                'FROM homeworks WHERE (faculty = ? OR faculty = "") AND group_name = ? AND target_date = ? ORDER BY id ASC',
                (eff_fac, group_name, exact_date),
            )
            return cursor.fetchall()
        cursor.execute(
            'SELECT id, target_date, subject_name, hw_text, photo_file_id, doc_file_id, doc_file_name, queue_id, annot_queue_id '
            'FROM homeworks WHERE (faculty = ? OR faculty = "") AND group_name = ?',
            (eff_fac, group_name),
        )
        rows = cursor.fetchall()

    filtered = []
    for item in rows:
        try:
            d_obj = datetime.strptime(item[1], '%d.%m.%Y').date()
        except ValueError:
            continue
        if d_obj < today:
            continue
        if d_obj == today and is_homework_passed_today(item[2], today_slot_map, now_dt=now_dt):
            continue
        if days_limit is not None and d_obj > today + timedelta(days=days_limit):
            continue
        filtered.append((d_obj, item))
    filtered.sort(key=lambda x: (x[0], x[1][0]))
    return [x[1] for x in filtered]


def get_vk_done_hw_ids(vk_user_id):
    neg_uid = -abs(int(vk_user_id))
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT hw_id FROM hw_done WHERE user_id = ?', (neg_uid,))
        return {r[0] for r in cursor.fetchall()}


def _resolve_vk_queue_title(raw_title, is_secondary=False):
    title = str(raw_title or '').strip()
    if not title or '(ДЗ на ' in title:
        return 'Аннотации' if ('Аннотации' in title or is_secondary) else 'Вопросы'
    return title


def format_queue_plain(queue_id, neg_uid, is_secondary=False):
    if not queue_id:
        return ''
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT max_slots, is_open, title FROM queues WHERE id = ?', (queue_id,))
        q_row = cursor.fetchone()
        if not q_row:
            return ''
        max_slots, _, raw_title = q_row
        cursor.execute(
            'SELECT slot_num, user_id, user_label FROM queue_slots WHERE queue_id = ? ORDER BY slot_num ASC',
            (queue_id,),
        )
        slots = cursor.fetchall()

    title = _resolve_vk_queue_title(raw_title, is_secondary=is_secondary)
    icon = '📑' if is_secondary else '📋'
    taken = {n: (u_id, lbl) for n, u_id, lbl in slots}
    free_nums = [n for n in range(1, max_slots + 1) if n not in taken]

    lines = [f'\n{icon} {title} ({len(slots)}/{max_slots}):']
    for n in sorted(taken.keys()):
        u_id, lbl = taken[n]
        me_mark = ' ★' if u_id == neg_uid else ''
        lines.append(f'  {n}. {lbl}{me_mark}')
    if free_nums:
        lines.append(f'Свободно: {", ".join(str(n) for n in free_nums)}')
    else:
        lines.append('Все вопросы разобраны!')
    return '\n'.join(lines)


def send_hw_menu(vk, peer_id, user):
    today_dt = now_local()
    today_str = today_dt.strftime('%d.%m.%Y')
    tomorrow_str = (today_dt + timedelta(days=1)).strftime('%d.%m.%Y')

    kb = VkKeyboard(inline=True)
    kb.add_button('📍 Сегодня', color=VkKeyboardColor.PRIMARY, payload={'act': 'hw_date', 'd': today_str})
    kb.add_button('⏭ Завтра', color=VkKeyboardColor.PRIMARY, payload={'act': 'hw_date', 'd': tomorrow_str})
    kb.add_line()
    kb.add_button('📆 Неделя', color=VkKeyboardColor.SECONDARY, payload={'act': 'hw_period', 'lim': 7, 'p': 0})
    kb.add_button('🗓 Все ДЗ', color=VkKeyboardColor.SECONDARY, payload={'act': 'hw_period', 'lim': 0, 'p': 0})
    kb.add_line()
    kb.add_button('🔍 По дате', color=VkKeyboardColor.SECONDARY, payload={'act': 'hw_manual_date'})
    kb.add_button('➕ Добавить ДЗ', color=VkKeyboardColor.POSITIVE, payload={'act': 'st_hw'})

    send_vk_mascot_art(
        vk,
        peer_id,
        'marten_homework',
        f'📚 ДОМАШКА • {user["group_name"]}\n\nВыбери период или добавь новое задание:',
        keyboard=kb.get_keyboard(),
    )


def send_hw_index(vk, peer_id, vk_user_id, user, page=0, days_limit=None, exact_date=None):
    items = get_active_hws(
        user['faculty'],
        user['course'],
        user['group_name'],
        days_limit=days_limit,
        exact_date=exact_date,
    )
    if exact_date:
        title = f'ДЗ на {exact_date}'
    elif days_limit == 7:
        title = 'ДЗ на ближайшую неделю'
    else:
        title = 'Все актуальные ДЗ'

    if not items:
        kb_empty = VkKeyboard(inline=True)
        kb_empty.add_button('➕ Добавить ДЗ', color=VkKeyboardColor.POSITIVE, payload={'act': 'st_hw'})
        kb_empty.add_button('🔙 Меню ДЗ', color=VkKeyboardColor.SECONDARY, payload={'act': 'hw_menu'})
        send_vk_msg(
            vk,
            peer_id,
            f'📚 {title} ({user["group_name"]})\n\n✨ Заданий на выбранный период пока нет!',
            keyboard=kb_empty.get_keyboard(),
        )
        return

    done_ids = get_vk_done_hw_ids(vk_user_id)
    per_page = 4
    total_pages = max(1, (len(items) + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    chunk = items[page * per_page : (page + 1) * per_page]

    lines = [
        f'📚 {title.upper()} ({user["group_name"]}) — {len(items)} шт. (стр. {page + 1}/{total_pages})',
        'Нажми на кнопку, чтобы открыть карточку с вложениями и вопросами:',
    ]
    kb = VkKeyboard(inline=True)
    for idx, hw in enumerate(chunk):
        hw_id, hw_date, hw_subj = hw[0], hw[1], hw[2]
        done_mark = ' ✅' if hw_id in done_ids else ''
        att_mark = ' 📎' if (hw[4] or hw[5]) else ''
        q_mark = ' 📋' if (hw[7] or hw[8]) else ''
        btn_lbl = f'📘 {short_text(hw_subj, 22)} • {hw_date[:5]}{done_mark}'
        if idx > 0:
            kb.add_line()
        kb.add_button(btn_lbl[:40], color=VkKeyboardColor.PRIMARY, payload={'act': 'hw_open', 'id': hw_id})
        lines.append(f'• {hw_date[:5]} — {hw_subj}{att_mark}{q_mark}{done_mark}')

    lim_val = 7 if days_limit == 7 else 0
    if total_pages > 1:
        kb.add_line()
        if page > 0:
            kb.add_button('⬅️ Назад', color=VkKeyboardColor.SECONDARY, payload={'act': 'hw_period', 'lim': lim_val, 'p': page - 1, 'd': exact_date or ''})
        if page < total_pages - 1:
            kb.add_button('➡️ Ещё', color=VkKeyboardColor.SECONDARY, payload={'act': 'hw_period', 'lim': lim_val, 'p': page + 1, 'd': exact_date or ''})

    kb.add_line()
    kb.add_button('➕ Добавить ДЗ', color=VkKeyboardColor.POSITIVE, payload={'act': 'st_hw'})
    kb.add_button('🔙 Меню ДЗ', color=VkKeyboardColor.SECONDARY, payload={'act': 'hw_menu'})

    send_vk_msg(vk, peer_id, '\n'.join(lines), keyboard=kb.get_keyboard())


def send_hw_card(vk, peer_id, vk_user_id, hw_id):
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT id, target_date, subject_name, hw_text, photo_file_id, doc_file_id, doc_file_name, queue_id, annot_queue_id, group_name, added_by '
            'FROM homeworks WHERE id = ?',
            (int(hw_id),),
        )
        hw = cursor.fetchone()
    if not hw:
        send_vk_msg(vk, peer_id, '⚠️ Задание не найдено или уже удалено.')
        return

    neg_uid = -abs(int(vk_user_id))
    done_ids = get_vk_done_hw_ids(vk_user_id)
    is_done = hw[0] in done_ids
    done_mark = ' ✅' if is_done else ''
    author_disp = get_author_display_by_id(hw[10])

    text = f'📘 {hw[2]} • {hw[1][:5]}{done_mark}\n'
    if hw[3]:
        text += f'\n📝 {hw[3]}\n'
    if author_disp:
        text += f'👤 {author_disp}\n'
    if hw[7]:
        text += format_queue_plain(hw[7], neg_uid, is_secondary=False)
    if hw[8]:
        text += format_queue_plain(hw[8], neg_uid, is_secondary=True)

    att_str = get_or_upload_vk_attachments(hw[0], hw[4], hw[5], hw[6], peer_id)

    u_cur = get_vk_user(vk_user_id) or {}
    can_mod = (hw[10] is not None and int(hw[10]) == neg_uid) or (
        u_cur.get('is_starosta') == 1 and (u_cur.get('managed_group') or u_cur.get('group_name')) == hw[9]
    )
    kb = VkKeyboard(inline=True)
    if is_done:
        kb.add_button('↩️ Не сделано', color=VkKeyboardColor.SECONDARY, payload={'act': 'hw_done', 'id': hw[0], 'v': 0})
    else:
        kb.add_button('✅ Сделал', color=VkKeyboardColor.POSITIVE, payload={'act': 'hw_done', 'id': hw[0], 'v': 1})
    if can_mod:
        kb.add_button('✏️ Изменить', color=VkKeyboardColor.SECONDARY, payload={'act': 'hw_edit', 'id': hw[0]})
        kb.add_line()
        kb.add_button('🗑 Удалить ДЗ', color=VkKeyboardColor.NEGATIVE, payload={'act': 'hw_del', 'id': hw[0]})
        if hw[7] or hw[8]:
            kb.add_button('🧹 Слоты', color=VkKeyboardColor.SECONDARY, payload={'act': 'hwq_modmenu', 'hwid': hw[0]})

    q1_title = ''
    q2_title = ''
    if hw[7] or hw[8]:
        with db_connection() as conn:
            c_q = conn.cursor()
            if hw[7]:
                r1 = c_q.execute('SELECT title FROM queues WHERE id = ?', (hw[7],)).fetchone()
                q1_title = _resolve_vk_queue_title(r1[0] if r1 else '', is_secondary=False)
            if hw[8]:
                r2 = c_q.execute('SELECT title FROM queues WHERE id = ?', (hw[8],)).fetchone()
                q2_title = _resolve_vk_queue_title(r2[0] if r2 else '', is_secondary=True)

    if hw[7]:
        kb.add_line()
        lbl1 = short_text(q1_title, 14)
        kb.add_button(f'✋ {lbl1}', color=VkKeyboardColor.PRIMARY, payload={'act': 'hwq_pick', 'qid': hw[7], 'hwid': hw[0]})
        kb.add_button(f'❌ Снять ({lbl1})', color=VkKeyboardColor.NEGATIVE, payload={'act': 'hwq_free', 'qid': hw[7], 'hwid': hw[0]})
    if hw[8]:
        kb.add_line()
        lbl2 = short_text(q2_title, 14)
        kb.add_button(f'✋ {lbl2}', color=VkKeyboardColor.PRIMARY, payload={'act': 'hwq_pick', 'qid': hw[8], 'hwid': hw[0]})
        kb.add_button(f'❌ Снять ({lbl2})', color=VkKeyboardColor.NEGATIVE, payload={'act': 'hwq_free', 'qid': hw[8], 'hwid': hw[0]})

    send_vk_msg(vk, peer_id, text.strip(), keyboard=kb.get_keyboard(), attachment=att_str or None)


def send_vk_slot_picker(vk, peer_id, user_id, qid, hwid, page=0):
    with db_connection() as conn:
        cursor = conn.cursor()
        q_info = cursor.execute('SELECT max_slots, is_open, title FROM queues WHERE id = ?', (qid,)).fetchone()
        if not q_info or q_info[1] != 1:
            send_vk_msg(vk, peer_id, '⚠️ Очередь закрыта или не найдена.')
            return
        taken = {r[0] for r in cursor.execute('SELECT slot_num FROM queue_slots WHERE queue_id = ?', (qid,)).fetchall()}
    free_nums = [n for n in range(1, q_info[0] + 1) if n not in taken]
    if not free_nums:
        send_vk_msg(vk, peer_id, '⚠️ Все слоты уже заняты!')
        return

    per_page = 9
    total_pages = max(1, (len(free_nums) + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    chunk = free_nums[page * per_page : (page + 1) * per_page]

    upsert_vk_user(user_id, state='awaiting_slot_pick', payload={'qid': qid, 'hwid': hwid})
    kb = VkKeyboard(inline=True)
    for idx, num in enumerate(chunk):
        if idx > 0 and idx % 3 == 0:
            kb.add_line()
        kb.add_button(f'№{num}', color=VkKeyboardColor.PRIMARY, payload={'act': 'hwq_take', 'qid': qid, 'hwid': hwid, 'n': num})
    if total_pages > 1:
        kb.add_line()
        if page > 0:
            kb.add_button('⬅️', color=VkKeyboardColor.SECONDARY, payload={'act': 'hwq_pick', 'qid': qid, 'hwid': hwid, 'p': page - 1})
        if page < total_pages - 1:
            kb.add_button('➡️', color=VkKeyboardColor.SECONDARY, payload={'act': 'hwq_pick', 'qid': qid, 'hwid': hwid, 'p': page + 1})

    q_title = _resolve_vk_queue_title(q_info[2])
    send_vk_msg(
        vk,
        peer_id,
        f'✋ {q_title} — выбери свободный номер кнопкой или напиши число в чат (или «Отмена»):',
        keyboard=kb.get_keyboard(),
    )


def send_vk_slot_mod_menu(vk, peer_id, hwid):
    with db_connection() as conn:
        cursor = conn.cursor()
        hw = cursor.execute('SELECT queue_id, annot_queue_id FROM homeworks WHERE id = ?', (hwid,)).fetchone()
        if not hw:
            return
        btns = []
        for qid in (hw[0], hw[1]):
            if not qid:
                continue
            q_row = cursor.execute('SELECT title FROM queues WHERE id = ?', (qid,)).fetchone()
            q_lbl = _resolve_vk_queue_title(q_row[0] if q_row else '')
            rows = cursor.execute(
                'SELECT slot_num, user_label FROM queue_slots WHERE queue_id = ? ORDER BY slot_num ASC',
                (qid,),
            ).fetchall()
            for s_num, u_lbl in rows:
                btns.append((qid, s_num, f'🧹 {short_text(q_lbl, 6)} №{s_num} ({short_text(u_lbl, 12)})'))
    if not btns:
        send_vk_msg(vk, peer_id, 'ℹ️ Занятых слотов пока нет.')
        return
    kb = VkKeyboard(inline=True)
    for idx, (qid, s_num, lbl) in enumerate(btns[:8]):
        if idx > 0:
            kb.add_line()
        kb.add_button(lbl[:40], color=VkKeyboardColor.NEGATIVE, payload={'act': 'hwq_modfree', 'qid': qid, 'n': s_num, 'hwid': hwid})
    send_vk_msg(vk, peer_id, '🧹 Нажми на слот, чтобы освободить его:', keyboard=kb.get_keyboard())


# --- ПОИСК ПРЕПОДАВАТЕЛЯ И СВОБОДНЫХ АУДИТОРИЙ ---
def search_teacher_plain(query, period):
    today = now_local()
    q_low = normalize_search_text(query)
    if period == 'today':
        dates = [today]
        p_title = f'Сегодня ({DAYS_RUS[today.weekday()]}, {today.strftime("%d.%m")})'
    elif period == 'tomorrow':
        tmr = today + timedelta(days=1)
        dates = [tmr]
        p_title = f'Завтра ({DAYS_RUS[tmr.weekday()]}, {tmr.strftime("%d.%m")})'
    else:
        mon = today - timedelta(days=today.weekday())
        dates = [mon + timedelta(days=i) for i in range(6)]
        w_num, _ = get_current_week_and_day(today)
        p_title = f'Вся {w_num}-я неделя ({mon.strftime("%d.%m")} — {dates[-1].strftime("%d.%m")})'

    out = [f'👨‍🏫 ПОИСК: «{query}» ({p_title})\n']
    found_any = False

    with db_connection() as conn:
        cursor = conn.cursor()
        for dt_obj in dates:
            w_num, d_name = get_current_week_and_day(dt_obj)
            d_str = dt_obj.strftime('%d.%m.%Y')
            cursor.execute(
                'SELECT s.time_slot, s.subject_name, s.lesson_type, s.teacher, s.room, s.group_name, s.faculty '
                'FROM schedules s JOIN schedule_weeks sw ON s.id = sw.schedule_id '
                'WHERE s.day_of_week = ? AND sw.week_number = ? ORDER BY s.time_slot ASC, s.group_name ASC',
                (d_name, w_num),
            )
            rows = cursor.fetchall()
            cursor.execute('SELECT COALESCE(NULLIF(faculty, ""), ""), group_name, time_slot FROM cancelled_lessons WHERE target_date = ?', (d_str,))
            canc_raw = cursor.fetchall()
            canc_set = {(r[0], r[1], r[2]) for r in canc_raw}
            canc_unscoped = {(r[1], r[2]) for r in canc_raw if not r[0]}
            cursor.execute('SELECT COALESCE(NULLIF(faculty, ""), ""), group_name, time_slot, subject_info FROM replacements WHERE target_date = ?', (d_str,))
            repl_rows = cursor.fetchall()
            repl_set = {(r[0], r[1], r[2]) for r in repl_rows}
            repl_unscoped = {(r[1], r[2]) for r in repl_rows if not r[0]}

            grouped = {}
            q_compact = re.sub(r'[.\s]+', '', q_low)
            for t_slot, subj, l_type, teacher, room, grp, fac in rows:
                eff_fac = fac or infer_faculty_by_group(grp)
                if (eff_fac, grp, t_slot) in canc_set or (grp, t_slot) in canc_unscoped:
                    continue
                if (eff_fac, grp, t_slot) in repl_set or (grp, t_slot) in repl_unscoped:
                    continue
                if w_num in core.PRACTICE_WEEKS.get(grp, set()):
                    continue
                t_norm = extract_teacher_surname_initials(teacher) or str(teacher or '')
                t_low = normalize_search_text(t_norm)
                t_compact = re.sub(r'[.\s]+', '', t_low)
                if q_low in t_low or (len(q_compact) >= 2 and q_compact in t_compact) or q_low in normalize_search_text(teacher):
                    key = (t_slot, t_norm, room, subj, l_type, False)
                    grouped.setdefault(key, []).append(f'{grp} [{get_faculty_short(eff_fac)}]')

            q_surname = q_low.split()[0] if q_low.split() else q_low
            for r_fac, grp, t_slot, s_info in repl_rows:
                s_low = normalize_search_text(s_info)
                if q_low in s_low or (len(q_surname) >= 3 and re.search(rf'(?<![а-яёa-z]){re.escape(q_surname)}(?![а-яёa-z])', s_low)):
                    eff_fac = r_fac or infer_faculty_by_group(grp)
                    key = (t_slot, 'Замена', '', s_info, 'Замена', True)
                    grouped.setdefault(key, []).append(f'{grp} [{get_faculty_short(eff_fac)}]')

            if grouped:
                found_any = True
                if len(dates) > 1:
                    out.append(f'🔹 {d_name.upper()} ({dt_obj.strftime("%d.%m")})')
                for (t_slot, t_norm, room, subj, l_type, is_repl), grps in sorted(grouped.items(), key=lambda x: x[0][0]):
                    grps_str = ', '.join(grps)
                    if is_repl:
                        out.append(f'🔄 {format_pair_prefix(t_slot)} — {subj}\n   🎓 {grps_str}')
                    else:
                        out.append(f'{format_pair_prefix(t_slot)} — {t_norm}\n   📍 {room} • 📘 {subj} ({l_type})\n   🎓 {grps_str}')
                out.append('')

    if not found_any:
        return f'🔎 По запросу «{query}» ({p_title}) пар не найдено.'
    return '\n'.join(out).strip()


def send_teacher_search_result(vk, peer_id, user_id, query, period):
    upsert_vk_user(user_id, state='', payload={'last_tq': query})
    res_text = search_teacher_plain(query, period)
    kb = VkKeyboard(inline=True)
    kb.add_button('📍 Сегодня', color=VkKeyboardColor.PRIMARY if period == 'today' else VkKeyboardColor.SECONDARY, payload={'act': 'srch_tre', 'p': 'today'})
    kb.add_button('⏭ Завтра', color=VkKeyboardColor.PRIMARY if period == 'tomorrow' else VkKeyboardColor.SECONDARY, payload={'act': 'srch_tre', 'p': 'tomorrow'})
    kb.add_button('🗓 Неделя', color=VkKeyboardColor.PRIMARY if period == 'week' else VkKeyboardColor.SECONDARY, payload={'act': 'srch_tre', 'p': 'week'})
    kb.add_line()
    kb.add_button('🔍 Новый поиск', color=VkKeyboardColor.SECONDARY, payload={'act': 'srch_menu'})
    send_vk_msg(vk, peer_id, res_text, keyboard=kb.get_keyboard())


def get_free_rooms_plain(day_offset, pair_num, user_fac, scope='fac'):
    target_dt = now_local() + timedelta(days=day_offset)
    w_num, d_name = get_current_week_and_day(target_dt)
    d_str = target_dt.strftime('%d.%m.%Y')
    time_slot = NUM_TO_TIME_SLOT.get(pair_num, '')
    use_fac = (scope == 'fac' and bool(user_fac))

    with db_connection() as conn:
        cursor = conn.cursor()
        if use_fac:
            cursor.execute('SELECT DISTINCT room FROM schedules WHERE faculty = ?', (user_fac,))
        else:
            cursor.execute('SELECT DISTINCT room FROM schedules')
        all_rooms = set()
        for (r_str,) in cursor.fetchall():
            for single in extract_rooms_from_text(r_str):
                if 'конф-зал' not in single.lower() and 'не указана' not in single.lower():
                    all_rooms.add(single)

        cursor.execute(
            'SELECT s.room, s.group_name, s.faculty FROM schedules s '
            'JOIN schedule_weeks sw ON s.id = sw.schedule_id '
            'WHERE s.day_of_week = ? AND sw.week_number = ? AND s.time_slot = ?',
            (d_name, w_num, time_slot),
        )
        busy_rows = cursor.fetchall()
        cursor.execute('SELECT COALESCE(NULLIF(faculty, ""), ""), group_name FROM cancelled_lessons WHERE target_date = ? AND time_slot = ?', (d_str, time_slot))
        canc_raw = cursor.fetchall()
        canc_keys = {(r[0], r[1]) for r in canc_raw}
        canc_unscoped = {r[1] for r in canc_raw if not r[0]}
        cursor.execute('SELECT COALESCE(NULLIF(faculty, ""), ""), group_name, subject_info FROM replacements WHERE target_date = ? AND time_slot = ?', (d_str, time_slot))
        repl_rows = cursor.fetchall()
        repl_keys = {(r[0], r[1]) for r in repl_rows}
        repl_unscoped = {r[1] for r in repl_rows if not r[0]}

    busy_rooms = set()
    for r_str, grp, r_fac in busy_rows:
        eff_fac = r_fac or infer_faculty_by_group(grp)
        if (eff_fac, grp) in canc_keys or grp in canc_unscoped:
            continue
        if (eff_fac, grp) in repl_keys or grp in repl_unscoped:
            continue
        if w_num in core.PRACTICE_WEEKS.get(grp, set()):
            continue
        for single in extract_rooms_from_text(r_str):
            busy_rooms.add(single)

    for _, _, r_txt in repl_rows:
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
    busy_sorted = sorted(busy_rooms & all_rooms) if use_fac else sorted(busy_rooms)
    scope_lbl = f'🏛 {get_faculty_short(user_fac)}' if use_fac else '🌐 Все факультеты'
    week_disp = f'{w_num}-я нед.' if 0 < w_num <= 52 else 'вне учебного графика'
    header = f'🚪 СВОБОДНЫЕ АУДИТОРИИ\n📅 {d_name}, {d_str} ({week_disp})\n{format_pair_prefix(time_slot)} • {scope_lbl}\n\n'
    if w_num <= 0 or w_num > 52:
        return header + '⏳ На эту дату расписание ещё не загружено или учебный год не начался.'
    if d_name == 'Воскресенье':
        return header + '🎉 Воскресенье — все аудитории закрыты на выходной.'
    parts = [header]
    if free_rooms:
        parts.append('✅ Свободны по расписанию:\n' + ', '.join(free_rooms))
    else:
        parts.append('⚠️ Свободных аудиторий из списка на эту пару не найдено.')
    if busy_sorted:
        parts.append('\n🔴 Заняты парами:\n' + ', '.join(busy_sorted))
    return '\n'.join(parts)


# --- КЛАВИАТУРЫ VK ---
def build_main_kb(is_starosta=0, session_mode=False):
    kb = VkKeyboard(one_time=False)
    if session_mode:
        kb.add_button('🎓 Сессия', color=VkKeyboardColor.PRIMARY)
        kb.add_button('📚 Домашка', color=VkKeyboardColor.POSITIVE)
        kb.add_button('🔍 Поиск', color=VkKeyboardColor.SECONDARY)
        kb.add_line()
        kb.add_button('📊 Учёба', color=VkKeyboardColor.SECONDARY)
    else:
        kb.add_button('📅 Сегодня', color=VkKeyboardColor.PRIMARY)
        kb.add_button('⏭ Завтра', color=VkKeyboardColor.PRIMARY)
        kb.add_button('🗓 Неделя', color=VkKeyboardColor.SECONDARY)
        kb.add_line()
        kb.add_button('📚 Домашка', color=VkKeyboardColor.POSITIVE)
        kb.add_button('📊 Учёба', color=VkKeyboardColor.SECONDARY)
        kb.add_button('🔍 Поиск', color=VkKeyboardColor.SECONDARY)
    kb.add_line()
    kb.add_button('⚙️ Настройки', color=VkKeyboardColor.SECONDARY)
    if is_starosta:
        kb.add_button('🛠 Староста', color=VkKeyboardColor.PRIMARY)
    return kb.get_keyboard()


def _user_main_kb(user):
    sess_on = is_session_mode_enabled(user.get('faculty', ''), user.get('group_name', '')) if user else False
    return build_main_kb(user.get('is_starosta', 0) if user else 0, session_mode=sess_on)


def build_day_nav_kb(offset, group_name=None, fac_code=None):
    kb = VkKeyboard(inline=True)
    kb.add_button('⬅️', color=VkKeyboardColor.SECONDARY, payload={'act': 'day', 'off': offset - 1})
    kb.add_button('📍 Сегодня', color=VkKeyboardColor.PRIMARY, payload={'act': 'day', 'off': 0})
    kb.add_button('➡️', color=VkKeyboardColor.SECONDARY, payload={'act': 'day', 'off': offset + 1})
    if group_name:
        target_str = (now_local() + timedelta(days=offset)).strftime('%d.%m.%Y')
        hws = get_homeworks_for_date(group_name, target_str, faculty_code=fac_code)
        if hws:
            has_media = any(parse_photo_ids(h[3]) or h[4] for h in hws)
            lbl = f'📎 ДЗ с вложениями ({len(hws)})' if has_media else f'📚 ДЗ на этот день ({len(hws)})'
            kb.add_line()
            kb.add_button(lbl, color=VkKeyboardColor.POSITIVE, payload={'act': 'hw_date', 'd': target_str})
    return kb.get_keyboard()


def build_week_nav_kb(w_offset):
    kb = VkKeyboard(inline=True)
    kb.add_button('⬅️ Пред. нед.', color=VkKeyboardColor.SECONDARY, payload={'act': 'week', 'off': w_offset - 1})
    kb.add_button('📍 Текущая', color=VkKeyboardColor.PRIMARY, payload={'act': 'week', 'off': 0})
    kb.add_button('След. нед. ➡️', color=VkKeyboardColor.SECONDARY, payload={'act': 'week', 'off': w_offset + 1})
    return kb.get_keyboard()


def build_faculties_kb():
    struct = get_faculty_structure()
    kb = VkKeyboard(one_time=True)
    added = 0
    for f_code in FACULTY_ORDER:
        if any(bool(g) for g in struct.get(f_code, {}).values()):
            if added > 0 and added % 2 == 0:
                kb.add_line()
            kb.add_button(f'🏛 {get_faculty_short(f_code)}', color=VkKeyboardColor.PRIMARY)
            added += 1
    if added == 0:
        kb.add_button('🔄 Обновить', color=VkKeyboardColor.SECONDARY)
    return kb.get_keyboard()


def build_courses_kb(fac_code):
    struct = get_faculty_structure()
    courses = sorted(c for c, grps in struct.get(fac_code, {}).items() if grps)
    kb = VkKeyboard(one_time=True)
    for idx, c in enumerate(courses):
        if idx > 0 and idx % 2 == 0:
            kb.add_line()
        kb.add_button(f'🎓 {c} курс', color=VkKeyboardColor.PRIMARY)
    kb.add_line()
    kb.add_button('🔙 Факультеты', color=VkKeyboardColor.SECONDARY)
    return kb.get_keyboard()


def build_groups_kb(fac_code, course, page=0):
    struct = get_faculty_structure()
    groups = struct.get(fac_code, {}).get(course, [])
    per_page = 6
    total_pages = max(1, (len(groups) + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    chunk = groups[page * per_page : (page + 1) * per_page]

    kb = VkKeyboard(one_time=True)
    for idx, g_nm in enumerate(chunk):
        if idx > 0:
            kb.add_line()
        label = g_nm if len(g_nm) <= 38 else g_nm[:37] + '…'
        kb.add_button(label, color=VkKeyboardColor.PRIMARY)
    if total_pages > 1:
        kb.add_line()
        if page > 0:
            kb.add_button('⬅️ Пред. группы', color=VkKeyboardColor.SECONDARY, payload={'act': 'grp_page', 'p': page - 1})
        if page < total_pages - 1:
            kb.add_button('➡️ Ещё группы', color=VkKeyboardColor.SECONDARY, payload={'act': 'grp_page', 'p': page + 1})
    kb.add_line()
    kb.add_button('🔙 Курсы', color=VkKeyboardColor.SECONDARY)
    return kb.get_keyboard()


def send_settings_menu(vk, peer_id, user):
    m_lbl = '☀️ Утро (07:00): ВКЛ' if user['sub_morning'] else '☀️ Утро (07:00): ВЫКЛ'
    e_lbl = '🌙 Вечер (18:00): ВКЛ' if user['sub_evening'] else '🌙 Вечер (18:00): ВЫКЛ'
    n_lbl = '🔔 Пуши (пары/ДЗ): ВКЛ' if user['notify_updates'] else '🔕 Пуши (пары/ДЗ): ВЫКЛ'

    kb = VkKeyboard(inline=True)
    kb.add_button(m_lbl, color=VkKeyboardColor.PRIMARY if user['sub_morning'] else VkKeyboardColor.SECONDARY, payload={'act': 'set_m'})
    kb.add_line()
    kb.add_button(e_lbl, color=VkKeyboardColor.PRIMARY if user['sub_evening'] else VkKeyboardColor.SECONDARY, payload={'act': 'set_e'})
    kb.add_line()
    kb.add_button(n_lbl, color=VkKeyboardColor.POSITIVE if user['notify_updates'] else VkKeyboardColor.SECONDARY, payload={'act': 'set_n'})
    kb.add_line()
    kb.add_button('🏛 Сменить группу', color=VkKeyboardColor.SECONDARY, payload={'act': 'set_grp'})
    kb.add_button('📩 Ошибка', color=VkKeyboardColor.NEGATIVE, payload={'act': 'set_bug'})
    kb.add_line()
    kb.add_button('🔄 Обновить меню', color=VkKeyboardColor.SECONDARY, payload={'act': 'set_refresh'})

    role_txt = '🌟 Староста' if user['is_starosta'] else '🎓 Студент'
    if user['sub_morning'] and user['sub_evening']:
        sub_txt = 'утро (07:00) и вечер (18:00)'
    elif user['sub_morning']:
        sub_txt = 'только утро (07:00)'
    elif user['sub_evening']:
        sub_txt = 'только вечер (18:00)'
    else:
        sub_txt = 'выключена'
    notify_txt = 'включены' if user['notify_updates'] else 'выключены'
    m_line = f'\n🛡 Управляемая группа: {user["managed_group"]}' if (user['is_starosta'] and user['managed_group']) else ''
    txt = (
        f'⚙️ НАСТРОЙКИ И ПРОФИЛЬ (VK)\n\n'
        f'🏛 Факультет: {get_faculty_short(user["faculty"])} ({get_faculty_full(user["faculty"])})\n'
        f'🎓 Курс: {user["course"]}\n'
        f'📚 Группа: {user["group_name"]}{m_line}\n'
        f'👤 Статус: {role_txt}\n'
        f'🗓 Авторассылка (с ДЗ): {sub_txt}\n'
        f'⚡ Уведомления (пары и ДЗ): {notify_txt}'
    )
    send_vk_mascot_art(vk, peer_id, 'marten_settings', txt, keyboard=kb.get_keyboard())


def send_starosta_menu(vk, peer_id, user):
    if not user['is_starosta']:
        send_vk_msg(vk, peer_id, '⛔ Раздел доступен только старостам.', keyboard=build_main_kb(0))
        return
    m_grp = user['managed_group'] or user['group_name']
    _, m_fac = find_course_and_faculty_by_group(m_grp)
    eff_fac = m_fac or infer_faculty_by_group(m_grp) or user['faculty']
    sess_on = is_session_mode_enabled(eff_fac, m_grp)
    extra_on = is_extra_hw_lists_enabled(eff_fac, m_grp)

    kb = VkKeyboard(inline=True)
    kb.add_button('➕ Замена', color=VkKeyboardColor.PRIMARY, payload={'act': 'st_repl'})
    kb.add_button('🗑 Отмена пары', color=VkKeyboardColor.NEGATIVE, payload={'act': 'st_del'})
    kb.add_line()
    kb.add_button('📋 Активные правки', color=VkKeyboardColor.SECONDARY, payload={'act': 'st_changes'})
    kb.add_button('📝 Добавить ДЗ', color=VkKeyboardColor.POSITIVE, payload={'act': 'st_hw'})
    kb.add_line()
    kb.add_button(
        '🎓 Сессия: ВКЛ' if sess_on else '🎓 Сессия: ВЫКЛ',
        color=VkKeyboardColor.POSITIVE if sess_on else VkKeyboardColor.SECONDARY,
        payload={'act': 'st_sess_mode'},
    )
    kb.add_button(
        '📑 Доп. списки: ВКЛ' if extra_on else '📑 Доп. списки: ВЫКЛ',
        color=VkKeyboardColor.POSITIVE if extra_on else VkKeyboardColor.SECONDARY,
        payload={'act': 'st_extra_lists'},
    )
    send_vk_mascot_art(vk, peer_id, 'marten_admin', f'🎓 УПРАВЛЕНИЕ ГРУППОЙ (VK)\n🛡 Группа: {m_grp}', keyboard=kb.get_keyboard())


def send_vk_msg(vk, peer_id, text, keyboard=None, attachment=None):
    chunks = [text[i : i + 3900] for i in range(0, len(text), 3900)] or ['']
    for idx, ch in enumerate(chunks):
        params = {
            'peer_id': peer_id,
            'message': ch,
            'random_id': get_random_id(),
        }
        if keyboard and idx == len(chunks) - 1:
            params['keyboard'] = keyboard
        if attachment and idx == len(chunks) - 1:
            params['attachment'] = attachment
        vk.messages.send(**params)


def _extract_vk_msg_attachments(attachments):
    vk_att_strs = []
    tg_photo_urls = []
    tg_doc_url = ''
    tg_doc_name = ''
    for att in (attachments or []):
        a_type = att.get('type')
        if a_type == 'photo':
            p = att.get('photo') or {}
            oid, pid = p.get('owner_id'), p.get('id')
            akey = p.get('access_key')
            if oid and pid:
                vk_att_strs.append(f'photo{oid}_{pid}_{akey}' if akey else f'photo{oid}_{pid}')
            sizes = p.get('sizes') or []
            if sizes:
                best = max(sizes, key=lambda s: int(s.get('width', 0)) * int(s.get('height', 0)))
                if best.get('url'):
                    tg_photo_urls.append(best['url'])
        elif a_type == 'doc' and not tg_doc_url:
            d = att.get('doc') or {}
            oid, did = d.get('owner_id'), d.get('id')
            akey = d.get('access_key')
            if oid and did:
                vk_att_strs.append(f'doc{oid}_{did}_{akey}' if akey else f'doc{oid}_{did}')
            if d.get('url'):
                tg_doc_url = d['url']
                tg_doc_name = d.get('title') or 'Документ'
    return ','.join(vk_att_strs), tg_photo_urls[:5], tg_doc_url, tg_doc_name


def send_hw_subject_picker(vk, peer_id, user_id, fac_code, course, group_name, page=0):
    subjects = get_all_group_subjects(course, group_name, faculty_code=fac_code)
    upsert_vk_user(user_id, state='st_await_hw_subj_pick', payload={'subjs': subjects})
    if not subjects:
        kb = VkKeyboard(inline=True)
        kb.add_button('📅 Выбрать дату', color=VkKeyboardColor.PRIMARY, payload={'act': 'st_hw_bydate'})
        send_vk_msg(
            vk,
            peer_id,
            '📝 Предметы группы не найдены в расписании.\nНапиши название предмета вручную или выбери дату:',
            keyboard=kb.get_keyboard(),
        )
        return
    per_page = 4
    total_pages = max(1, (len(subjects) + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    chunk = subjects[page * per_page : (page + 1) * per_page]

    kb = VkKeyboard(inline=True)
    for idx, subj in enumerate(chunk):
        if idx > 0:
            kb.add_line()
        global_idx = page * per_page + idx
        kb.add_button(f'📘 {short_text(subj, 32)}', color=VkKeyboardColor.PRIMARY, payload={'act': 'st_hw_subj', 'i': global_idx})

    if total_pages > 1:
        kb.add_line()
        if page > 0:
            kb.add_button('⬅️ Назад', color=VkKeyboardColor.SECONDARY, payload={'act': 'st_hw_spage', 'p': page - 1})
        if page < total_pages - 1:
            kb.add_button('➡️ Ещё', color=VkKeyboardColor.SECONDARY, payload={'act': 'st_hw_spage', 'p': page + 1})

    kb.add_line()
    kb.add_button('📅 Выбрать дату', color=VkKeyboardColor.SECONDARY, payload={'act': 'st_hw_bydate'})
    send_vk_msg(
        vk,
        peer_id,
        f'📚 ДОБАВЛЕНИЕ ДЗ ({group_name})\nШаг 1/3: Нажми на предмет или напиши его название сообщением — бот сам прикрепит ДЗ к ближайшей паре:',
        keyboard=kb.get_keyboard(),
    )


def _ask_vk_hw_content(vk, peer_id, user_id, group_name, date_str, subj_name, upcoming_dates=None):
    up_list = list(upcoming_dates or [])
    if date_str and date_str not in up_list:
        up_list.insert(0, date_str)
    upsert_vk_user(
        user_id,
        state='st_await_hw_text',
        payload={'d': date_str, 'subj': subj_name, 'up_dates': up_list, 'grp': group_name},
    )
    try:
        dt_obj = datetime.strptime(date_str, '%d.%m.%Y').replace(tzinfo=LOCAL_TZ)
        day_label = f' ({DAYS_RUS[dt_obj.weekday()]})'
    except Exception:
        day_label = ''

    alt_dates = [d for d in up_list if d != date_str][:3]
    kb = VkKeyboard(inline=True)
    if alt_dates:
        for d_alt in alt_dates:
            try:
                dt_a = datetime.strptime(d_alt, '%d.%m.%Y')
                lbl_a = f'📅 {SHORT_DAYS_RUS[dt_a.weekday()]} {d_alt[:5]}'
            except Exception:
                lbl_a = f'📅 {d_alt[:5]}'
            kb.add_button(lbl_a, color=VkKeyboardColor.SECONDARY, payload={'act': 'st_hw_setdate', 'd': d_alt})
        kb.add_line()
    kb.add_button('⌨️ Другая дата', color=VkKeyboardColor.SECONDARY, payload={'act': 'st_hw_manual_date'})

    send_vk_msg(
        vk,
        peer_id,
        f'📘 Предмет: {subj_name}\n📅 Дата пары (дедлайн): {date_str}{day_label}\n\n'
        f'Шаг 2/3: Отправь текст задания (можно прикрепить фото или документ).\n'
        f'Если нужна другая дата — выбери кнопку ниже:',
        keyboard=kb.get_keyboard(),
    )


def _prompt_vk_hw_slot_step(vk, peer_id, user_id, st_payload, fac_code, group_name):
    extra_on = is_extra_hw_lists_enabled(fac_code, group_name)
    st_pl = dict(st_payload)
    st_pl['extra_lists'] = extra_on
    st_pl.setdefault('slot_lists', [])
    upsert_vk_user(user_id, state='st_await_hw_slots_choice', payload=st_pl)

    kb = VkKeyboard(inline=True)
    if extra_on:
        kb.add_button('📋 Вопросы', color=VkKeyboardColor.PRIMARY, payload={'act': 'hw_lp', 'n': 'Вопросы'})
        kb.add_button('✍️ Свой список', color=VkKeyboardColor.SECONDARY, payload={'act': 'hw_lcustom'})
    else:
        kb.add_button('📋 Добавить вопросы', color=VkKeyboardColor.PRIMARY, payload={'act': 'hw_lp', 'n': 'Вопросы'})
    kb.add_line()
    kb.add_button('⏭ Без слотов', color=VkKeyboardColor.POSITIVE, payload={'act': 'hw_lpub'})

    q_txt = 'Добавить список для разбора?' if extra_on else 'Добавить разбор вопросов?'
    send_vk_msg(
        vk,
        peer_id,
        f'📋 Шаг 3/3 • Распределение\n📘 {st_pl["subj"]}\n\n{q_txt}',
        keyboard=kb.get_keyboard(),
    )


def _finalize_vk_hw(vk, peer_id, user_id, user, st_pl):
    upsert_vk_user(user_id, state='', payload={})
    d_str, subj, hw_text = st_pl['d'], st_pl['subj'], st_pl.get('text', '')
    vk_att_str = st_pl.get('vk_att', '')
    tg_photos = st_pl.get('tg_photos') or []
    tg_doc = st_pl.get('tg_doc', '')
    tg_doc_name = st_pl.get('tg_doc_name', '')
    serialized_photos = serialize_photo_ids(tg_photos)
    m_grp = user['group_name']
    fac_code = user['faculty'] or infer_faculty_by_group(m_grp)
    stamp = now_local().strftime('%d.%m.%Y %H:%M')

    slot_lists = st_pl.get('slot_lists') or []
    q1 = slot_lists[0] if len(slot_lists) >= 1 else None
    q2 = slot_lists[1] if len(slot_lists) >= 2 else None

    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            'INSERT INTO homeworks (faculty, group_name, target_date, subject_name, hw_text, photo_file_id, doc_file_id, doc_file_name, vk_attachments, added_by, created_at) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (fac_code, m_grp, d_str, subj, hw_text, serialized_photos, tg_doc, tg_doc_name, vk_att_str, -abs(int(user_id)), stamp),
        )
        hw_id = cursor.lastrowid
        if q1 and q1['count'] > 0:
            cursor.execute(
                'INSERT INTO queues (faculty, group_name, title, max_slots, is_open, homework_id, created_by, created_at) VALUES (?, ?, ?, ?, 1, ?, ?, ?)',
                (fac_code, m_grp, q1['name'], q1['count'], hw_id, -abs(int(user_id)), stamp),
            )
            cursor.execute('UPDATE homeworks SET queue_id = ? WHERE id = ?', (cursor.lastrowid, hw_id))
        if q2 and q2['count'] > 0:
            cursor.execute(
                'INSERT INTO queues (faculty, group_name, title, max_slots, is_open, homework_id, created_by, created_at) VALUES (?, ?, ?, ?, 1, ?, ?, ?)',
                (fac_code, m_grp, q2['name'], q2['count'], hw_id, -abs(int(user_id)), stamp),
            )
            cursor.execute('UPDATE homeworks SET annot_queue_id = ? WHERE id = ?', (cursor.lastrowid, hw_id))

        cursor.execute('SELECT user_id FROM users WHERE (faculty = ? OR faculty IS NULL OR faculty = "") AND group_name = ? AND notify_updates = 1 AND COALESCE(is_blocked, 0) = 0 AND COALESCE(notify_hw, 1) = 1', (fac_code, m_grp))
        tg_users = [r[0] for r in cursor.fetchall()]

    author_vk = user['full_name'] or f'id{user_id}'
    body_html = esc(hw_text) if hw_text else '<i>(см. вложение из VK)</i>'
    tg_msg = f'📚 <b>НОВОЕ ДЗ (из VK)</b>\n<blockquote>🎓 {esc(m_grp)} • Дедлайн: {d_str}\n👤 Добавил: {esc(author_vk)} (VK)</blockquote>\n📘 <b>{esc(subj)}</b>\n📝 {body_html}'
    bound_tg_chats = get_bound_group_chats(fac_code, m_grp)
    for u_id in tg_users:
        enqueue_hw_media(u_id, tg_photos, tg_msg, doc_file_id=tg_doc, doc_file_name=tg_doc_name, hw_id=hw_id)
    for g_cid in bound_tg_chats:
        enqueue_hw_media(g_cid, tg_photos, tg_msg, doc_file_id=tg_doc, doc_file_name=tg_doc_name, hw_id=hw_id)
    if (tg_photos or tg_doc) and not tg_users and not bound_tg_chats:
        core.cache_vk_media_to_tg_async(hw_id, tg_photos, doc_url=tg_doc, doc_name=tg_doc_name)
    notify_vk_group_users(fac_code, m_grp, f'📚 НОВОЕ ДЗ!\n🎓 {m_grp} • Дедлайн: {d_str}\n👤 Добавил: {author_vk}\n📘 {subj}\n📝 {hw_text or "(см. вложение)"}', exclude_vk_id=user_id)
    send_vk_msg(vk, peer_id, '✅ ДЗ сохранено и разослано в TG и VK!', keyboard=_user_main_kb(user))


def get_teachers_by_scope_vk(scope='all', course=None, group_name=None, fac_code=None):
    with db_connection() as conn:
        cursor = conn.cursor()
        if scope == 'group' and group_name and course:
            if fac_code:
                cursor.execute(
                    'SELECT DISTINCT teacher FROM schedules WHERE faculty = ? AND course_number = ? AND group_name = ?',
                    (fac_code, int(course), group_name),
                )
            else:
                cursor.execute(
                    'SELECT DISTINCT teacher FROM schedules WHERE course_number = ? AND group_name = ?',
                    (int(course), group_name),
                )
        elif scope and scope != 'all':
            cursor.execute('SELECT DISTINCT teacher FROM schedules WHERE faculty = ?', (scope,))
        else:
            cursor.execute('SELECT DISTINCT teacher FROM schedules')
        rows = cursor.fetchall()
    seen = set()
    res = []
    for (t_raw,) in rows:
        t_clean = (extract_teacher_surname_initials(t_raw) or str(t_raw or '')).strip()
        if not t_clean or 'не указан' in t_clean.lower():
            continue
        for single in t_clean.split(', '):
            s_c = single.strip()
            if s_c and s_c.lower() not in seen:
                seen.add(s_c.lower())
                res.append(s_c)
    res.sort()
    return res


def send_vk_teacher_picker(vk, peer_id, user_id, period, scope, page=0, user=None):
    u = user or get_vk_user(user_id) or {}
    teachers = get_teachers_by_scope_vk(
        scope,
        course=u.get('course'),
        group_name=u.get('group_name'),
        fac_code=u.get('faculty'),
    )
    per_page = 6
    total_pages = max(1, (len(teachers) + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    chunk = teachers[page * per_page : (page + 1) * per_page]

    upsert_vk_user(user_id, state='awaiting_teacher', payload={'period': period})
    kb = VkKeyboard(inline=True)
    for idx, t_disp in enumerate(chunk):
        if idx > 0 and idx % 2 == 0:
            kb.add_line()
        kb.add_button(short_text(t_disp, 20), color=VkKeyboardColor.PRIMARY, payload={'act': 'srch_tq', 'p': period, 'q': t_disp})

    if total_pages > 1:
        if chunk:
            kb.add_line()
        if page > 0:
            kb.add_button('⬅️ Назад', color=VkKeyboardColor.SECONDARY, payload={'act': 'srch_tl', 'p': period, 's': scope, 'pg': page - 1})
        if page < total_pages - 1:
            kb.add_button('➡️ Ещё', color=VkKeyboardColor.SECONDARY, payload={'act': 'srch_tl', 'p': period, 's': scope, 'pg': page + 1})

    if chunk or total_pages > 1:
        kb.add_line()
    if scope != 'group' and u.get('group_name'):
        kb.add_button('🎓 Моя группа', color=VkKeyboardColor.SECONDARY, payload={'act': 'srch_tl', 'p': period, 's': 'group', 'pg': 0})
    if scope != 'all':
        kb.add_button('🌐 Все', color=VkKeyboardColor.SECONDARY, payload={'act': 'srch_tl', 'p': period, 's': 'all', 'pg': 0})
    if scope in ('group', 'all'):
        kb.add_button('🏛 Факультет', color=VkKeyboardColor.SECONDARY, payload={'act': 'srch_tf', 'p': period})

    if scope == 'group':
        scope_lbl = '🎓 Моя группа'
    elif scope == 'all':
        scope_lbl = '🌐 Все факультеты'
    else:
        scope_lbl = f'🏛 {get_faculty_short(scope)}'
    send_vk_msg(
        vk,
        peer_id,
        f'👨‍🏫 ПРЕПОДАВАТЕЛИ ({scope_lbl}) — стр. {page + 1}/{total_pages}\nВыбери преподавателя ниже или напиши любую фамилию сообщением (или «Отмена»):',
        keyboard=kb.get_keyboard(),
    )


def send_vk_pair_picker_for_action(vk, peer_id, user_id, action, course, group_name, fac_code, date_str):
    parsed_date = datetime.strptime(date_str, '%d.%m.%Y').replace(tzinfo=LOCAL_TZ)
    week_num, day_name = get_current_week_and_day(parsed_date, faculty_code=fac_code)
    slot_map, _ = get_day_lessons_for_date(parsed_date, course, group_name, faculty_code=fac_code)

    kb = VkKeyboard(inline=True)
    if action == 'del':
        if not slot_map:
            kb.add_button('🔙 Другая дата', color=VkKeyboardColor.SECONDARY, payload={'act': 'st_del'})
            send_vk_msg(vk, peer_id, f'📅 {day_name}, {date_str} ({week_num}-я нед.)\n\n✨ На этот день пар для отмены нет.', keyboard=kb.get_keyboard())
            return
        for idx, p_num in enumerate(sorted(slot_map.keys())[:6]):
            if idx > 0:
                kb.add_line()
            subj_prev = short_text(', '.join(slot_map[p_num]), 24)
            kb.add_button(f'{PAIR_EMOJIS.get(p_num, f"{p_num}.")} {p_num}п: {subj_prev}'[:40], color=VkKeyboardColor.NEGATIVE, payload={'act': 'st_dp', 'd': date_str, 'p': p_num})
        send_vk_msg(vk, peer_id, f'🗑 Отмена пары — {day_name}, {date_str}\nНажми на пару, которую нужно отменить:', keyboard=kb.get_keyboard())
    else:
        for p_num in range(1, 7):
            if p_num > 1:
                kb.add_line()
            if p_num in slot_map:
                subj_prev = short_text(', '.join(slot_map[p_num]), 22)
                lbl = f'{PAIR_EMOJIS.get(p_num, f"{p_num}.")} {p_num}п: {subj_prev}'
            else:
                lbl = f'{PAIR_EMOJIS.get(p_num, f"{p_num}.")} {p_num}п ({NUM_TO_TIME_SLOT[p_num][:5]}) — свободно'
            kb.add_button(lbl[:40], color=VkKeyboardColor.PRIMARY, payload={'act': 'st_rp', 'd': date_str, 'p': p_num})
        send_vk_msg(vk, peer_id, f'🔄 Добавление замены — {day_name}, {date_str}\nВыбери номер пары:', keyboard=kb.get_keyboard())


def _vk_plain(html_text):
    return html.unescape(re.sub(r'<[^>]+>', '', str(html_text or '')))


def _vk_study_fac(user):
    return user.get('faculty') or infer_faculty_by_group(user.get('group_name', ''))


def send_vk_study_hub(vk, peer_id, vk_user_id, user):
    fac = _vk_study_fac(user)
    kb = VkKeyboard(inline=True)
    kb.add_button('⏳ Дедлайны', color=VkKeyboardColor.PRIMARY, payload={'act': 'vk_study_dl'})
    kb.add_line()
    kb.add_button('🗄 Архив ДЗ', color=VkKeyboardColor.POSITIVE, payload={'act': 'vk_study_ar', 'p': 0, 'm': 'past'})
    kb.add_line()
    kb.add_button('🎯 Посещаемость', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_att', 'p': 0})
    txt = (
        '📊 УЧЕБНЫЙ ЦЕНТР\n'
        f'🎓 Группа: {user.get("group_name", "")} • {get_faculty_short(fac)}\n\n'
        '• ⏳ Дедлайны — все ДЗ и экзамены (включая консультации) на одном экране\n'
        '• 🗄 Архив ДЗ — прошедшие задания и вложения\n'
        '• 🎯 Посещаемость — процент по предметам, отметки пропусков и калькулятор цели'
    )
    send_vk_mascot_art(vk, peer_id, 'marten_classes', txt, keyboard=kb.get_keyboard())


def send_vk_study_deadlines(vk, peer_id, vk_user_id, user):
    fac = _vk_study_fac(user)
    grp = user.get('group_name', '')
    neg_uid = -abs(int(vk_user_id))
    data = study_tools._build_deadlines_data(grp, fac, viewer_user_id=neg_uid)
    up_hw = data['upcoming_hw']
    exams = data['upcoming_exams']
    overdue = data['overdue_hw']
    hw_week = sum(1 for e in up_hw if 0 <= e['days'] <= 7 and not e['done'])
    ex_week = sum(1 for e in exams if 0 <= e['days'] <= 7)
    lines = [
        '⏳ КАЛЬКУЛЯТОР ДЕДЛАЙНОВ',
        f'🎓 {grp} • {get_faculty_short(fac)}',
        f'📅 {now_local().strftime("%d.%m.%Y")}',
        '',
        f'На ближайшие 7 дней: ДЗ — {hw_week}, экзаменов/зачётов — {ex_week}',
    ]
    lines.append('\n📚 ДОМАШКА:')
    if up_hw:
        for e in up_hw[:8]:
            marks = (' ✅' if e['done'] else '') + (' 📎' if e['has_attach'] else '') + (' 📋' if e['has_queue'] else '')
            lines.append(f'• {study_tools._deadline_when_label(e["days"])} — {e["subject"]} ({e["date_str"][:5]}){marks}')
        if len(up_hw) > 8:
            lines.append(f'…и ещё {len(up_hw) - 8}')
    else:
        lines.append('Дедлайнов по домашке нет.')
    lines.append('\n🎓 СЕССИЯ:')
    if exams:
        for e in exams[:6]:
            t_part = f' {e["time"]}' if e['time'] else ''
            room_part = f' • {e["room"]}' if e['room'] else ''
            lines.append(f'• {study_tools._deadline_when_label(e["days"])} — {e["subject"]} ({e["type"]}){t_part}{room_part}')
        if len(exams) > 6:
            lines.append(f'…и ещё {len(exams) - 6}')
    else:
        lines.append('Экзаменов и зачётов пока нет.')
    if overdue:
        lines.append(f'\n⚠️ ПРОСРОЧЕНО, НЕ ОТМЕЧЕНО: {len(overdue)}')
        for e in overdue[:4]:
            lines.append(f'• {e["subject"]} ({e["date_str"]}) — просрочено {abs(e["days"])} дн.')
    kb = VkKeyboard(inline=True)
    kb.add_button('📚 Домашка', color=VkKeyboardColor.POSITIVE, payload={'act': 'hw_menu'})
    kb.add_button('🗄 Архив ДЗ', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_study_ar', 'p': 0, 'm': 'past'})
    kb.add_line()
    kb.add_button('🔄 Обновить', color=VkKeyboardColor.PRIMARY, payload={'act': 'vk_study_dl'})
    kb.add_button('🔙 В учебный центр', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_study'})
    send_vk_msg(vk, peer_id, '\n'.join(lines), keyboard=kb.get_keyboard())


def send_vk_study_archive(vk, peer_id, vk_user_id, user, page=0, mode='past'):
    fac = _vk_study_fac(user)
    grp = user.get('group_name', '')
    neg_uid = -abs(int(vk_user_id))
    today = now_local().date()
    with db_connection() as conn:
        rows = conn.execute(
            'SELECT id, target_date, subject_name, hw_text, photo_file_id, doc_file_id, doc_file_name '
            'FROM homeworks WHERE (faculty = ? OR faculty = "") AND group_name = ? ORDER BY id DESC',
            (fac, grp),
        ).fetchall()
        done_ids = {
            int(r[0])
            for r in conn.execute('SELECT hw_id FROM hw_done WHERE user_id = ?', (neg_uid,)).fetchall()
        }
    items = []
    for r in rows:
        try:
            d_obj = datetime.strptime(str(r[1]), '%d.%m.%Y').date()
        except ValueError:
            continue
        is_past = d_obj < today
        is_done = int(r[0]) in done_ids
        if mode == 'past' and not is_past:
            continue
        if mode == 'done' and not is_done:
            continue
        items.append((d_obj, r, is_done, bool(r[4] or r[5])))
    items.sort(key=lambda x: (x[0], x[1][0]), reverse=True)
    per_page = 6
    total_pages = max(1, (len(items) + per_page - 1) // per_page)
    try:
        page = max(0, min(int(page), total_pages - 1))
    except (TypeError, ValueError):
        page = 0
    chunk = items[page * per_page:(page + 1) * per_page]
    mode_title = '🗄 Прошедшие' if mode == 'past' else '✅ Мои сданные'
    lines = [
        '🗄 АРХИВ ДОМАШНИХ ЗАДАНИЙ',
        f'🎓 {grp} • {get_faculty_short(fac)}',
        f'📂 {mode_title} • найдено: {len(items)}' + (f' • стр. {page + 1}/{total_pages}' if total_pages > 1 else ''),
        '',
    ]
    kb = VkKeyboard(inline=True)
    if not chunk:
        lines.append('✨ Здесь пока пусто.')
    else:
        for idx_it, (d_obj, r, is_done, has_attach) in enumerate(chunk):
            marks = (' ✅' if is_done else '') + (' 📎' if has_attach else '')
            lbl = f"{r[1][:5]} • {short_text(r[2], 26)}{marks}"
            lines.append(f"• {r[1][:5]} — {r[2]}{marks}")
            kb.add_button(lbl[:40], color=VkKeyboardColor.PRIMARY, payload={'act': 'hw_open', 'id': int(r[0])})
            if idx_it % 2 == 1:
                kb.add_line()
        if len(chunk) % 2 == 1:
            kb.add_line()
    kb.add_button('• Прошедшие •' if mode == 'past' else 'Прошедшие', color=VkKeyboardColor.PRIMARY, payload={'act': 'vk_study_ar', 'p': 0, 'm': 'past'})
    kb.add_button('• Мои сданные •' if mode == 'done' else 'Мои сданные', color=VkKeyboardColor.POSITIVE, payload={'act': 'vk_study_ar', 'p': 0, 'm': 'done'})
    kb.add_line()
    if total_pages > 1:
        if page > 0:
            kb.add_button('⬅️', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_study_ar', 'p': page - 1, 'm': mode})
        kb.add_button(f'{page + 1}/{total_pages}', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_study_ar', 'p': page, 'm': mode})
        if page < total_pages - 1:
            kb.add_button('➡️', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_study_ar', 'p': page + 1, 'm': mode})
        kb.add_line()
    kb.add_button('🔙 В учебный центр', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_study'})
    send_vk_msg(vk, peer_id, '\n'.join(lines), keyboard=kb.get_keyboard())


def send_vk_att_overview(vk, peer_id, vk_user_id, user, page=0):
    fac = _vk_study_fac(user)
    grp = user.get('group_name', '')
    neg_uid = -abs(int(vk_user_id))
    ds = study_tools.build_attendance_dataset(user.get('course', 0), grp, fac, user_id=neg_uid)
    goal = ds['goal']
    subjects = ds['subjects']
    per_page = 6
    total_pages = max(1, (len(subjects) + per_page - 1) // per_page)
    try:
        page = max(0, min(int(page), total_pages - 1))
    except (TypeError, ValueError):
        page = 0
    page_items = subjects[page * per_page:(page + 1) * per_page]
    lines = [
        '🎯 ПОСЕЩАЕМОСТЬ',
        f'🎓 {grp} • {get_faculty_short(fac)} • цель {goal}%',
        '',
    ]
    if ds['total_held'] > 0:
        lines.append(f'📊 Общая: {build_progress_bar(ds["total_attended"], ds["total_counted"], width=10)}')
        lines.append(
            f'✅ {ds["total_attended"]} • ❌ {ds["total_absent"]} • 📄 {ds["total_excused"]} '
            f'• впереди: {ds["total_future"]}'
        )
        lines.append('Все прошедшие пары по умолчанию считаются посещёнными — отмечай только пропуски.')
    else:
        lines.append('Проведённых пар пока нет — статистика появится после первых занятий.')
    kb = VkKeyboard(inline=True)
    if subjects:
        lines.append('\nВыбери предмет:' + (f' (стр. {page + 1}/{total_pages})' if total_pages > 1 else ''))
        for idx_s, subj in enumerate(page_items):
            st = subj['stats']
            if st['held'] > 0:
                pct = f'{st["pct"]}%' if st['pct'] is not None else '—'
                icon = study_tools._subject_status_icon(st['pct'], goal)
                lbl = f'{icon} {short_text(subj["name"], 30)} — {pct} ({st["attended"]}/{st["counted_total"]})'
            else:
                lbl = f'⚪ {short_text(subj["name"], 30)} — впереди {st["future"]}'
            kb.add_button(lbl[:40], color=VkKeyboardColor.PRIMARY, payload={'act': 'vk_att_s', 'h': subj['hash']})
            if idx_s % 2 == 1:
                kb.add_line()
        if len(page_items) % 2 == 1:
            kb.add_line()
        if total_pages > 1:
            if page > 0:
                kb.add_button('⬅️', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_att', 'p': page - 1})
            kb.add_button(f'{page + 1}/{total_pages}', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_att', 'p': page})
            if page < total_pages - 1:
                kb.add_button('➡️', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_att', 'p': page + 1})
            kb.add_line()
    kb.add_button('🔄 Обновить', color=VkKeyboardColor.PRIMARY, payload={'act': 'vk_att', 'p': page})
    kb.add_button('🔙 В учебный центр', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_study'})
    send_vk_msg(vk, peer_id, '\n'.join(lines), keyboard=kb.get_keyboard())


def send_vk_att_subject(vk, peer_id, vk_user_id, user, subj_hash):
    fac = _vk_study_fac(user)
    grp = user.get('group_name', '')
    neg_uid = -abs(int(vk_user_id))
    ds = study_tools.build_attendance_dataset(user.get('course', 0), grp, fac, user_id=neg_uid)
    subj = study_tools._find_subject(ds, subj_hash)
    if not subj:
        send_vk_msg(vk, peer_id, '⚠️ Предмет не найден — обнови список посещаемости.')
        return
    st = subj['stats']
    future = st.get('future', 0)
    goal = ds['goal']
    adv = study_tools._calc_goal_advice(st, future, goal)
    advice_plain = _vk_plain(study_tools._goal_advice_line(adv['kind'], goal, future, adv, st))
    lines = [
        '🎯 ПОСЕЩАЕМОСТЬ ПО ПРЕДМЕТУ',
        f'📘 {subj["name"]}',
        f'🎓 {grp} • {get_faculty_short(fac)}',
        '',
    ]
    if st['held'] > 0:
        if st['counted_total'] > 0:
            lines.append(f'📊 {build_progress_bar(st["attended"], st["counted_total"], width=10)} ({st["pct"]}% / цель {goal}%)')
        lines.append(
            f'✅ Посещено: {st["attended"]} из {st["counted_total"]} • ❌ Пропущено: {st["absent"]} • 📄 Уваж.: {st["excused"]}'
        )
    else:
        lines.append('Прошедших пар по предмету пока нет.')
    lines.append('')
    lines.append(advice_plain)
    if future:
        nxt = subj['future'][0]
        lines.append(f'📅 Впереди: {future} • ближайшая: {nxt["date_str"]} в {study_tools._fmt_hhmm(nxt["start_min"])}')
    subtitle = (
        f'Без цели: пропусков нет' if goal else ''
    )
    kb = VkKeyboard(inline=True)
    if st['held'] > 0:
        kb.add_button(f'🗂 Отметить пары ({st["held"]})', color=VkKeyboardColor.PRIMARY, payload={'act': 'vk_att_l', 'h': subj_hash, 'p': 0})
        kb.add_line()
    kb.add_button('🔄 Обновить', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_att_s', 'h': subj_hash})
    kb.add_button('🔙 К предметам', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_att', 'p': 0})
    kb.add_line()
    kb.add_button('📊 В учебный центр', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_study'})
    send_vk_msg(vk, peer_id, '\n'.join(lines), keyboard=kb.get_keyboard())


def send_vk_att_classes(vk, peer_id, vk_user_id, user, subj_hash, page=0, notice=''):
    fac = _vk_study_fac(user)
    grp = user.get('group_name', '')
    neg_uid = -abs(int(vk_user_id))
    ds = study_tools.build_attendance_dataset(user.get('course', 0), grp, fac, user_id=neg_uid)
    subj = study_tools._find_subject(ds, subj_hash)
    if not subj:
        send_vk_msg(vk, peer_id, '⚠️ Предмет не найден — обнови список.')
        return
    st = subj['stats']
    held = subj['held']
    per_page = 6
    total_pages = max(1, (len(held) + per_page - 1) // per_page)
    try:
        page = max(0, min(int(page), total_pages - 1))
    except (TypeError, ValueError):
        page = 0
    chunk = held[page * per_page:(page + 1) * per_page]
    lines = [
        f'🗂 ОТМЕТКА ПАР • {subj["name"]}',
        f'📊 {st["pct"] if st["pct"] is not None else "—"}% • ✅ {st["attended"]} • ❌ {st["absent"]} • 📄 {st["excused"]}',
        f'Страница {page + 1}/{total_pages}',
    ]
    if notice:
        lines.append(notice)
    lines.append('')
    kb = VkKeyboard(inline=True)
    if not held:
        lines.append('Прошедших пар по предмету пока нет.')
    else:
        lines.append('Выбери пару, чтобы отметить статус:')
        for idx_cls, item in enumerate(chunk):
            icon = study_tools.ATT_STATUS_ICONS.get(item.get('status'), '✅')
            pn = f' • {item["pair_num"]} пара' if item.get('pair_num') else ''
            lbl = f'{icon} {item["date_str"][:5]} • {study_tools._fmt_hhmm(item["start_min"])}{pn}'
            kb.add_button(lbl[:40], color=VkKeyboardColor.PRIMARY, payload={
                'act': 'vk_att_c', 'h': subj_hash, 'd': item['date_key'], 's': item['slot_key'], 'p': page,
            })
            if idx_cls % 2 == 1:
                kb.add_line()
        if len(chunk) % 2 == 1:
            kb.add_line()
        if total_pages > 1:
            if page > 0:
                kb.add_button('⬅️', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_att_l', 'h': subj_hash, 'p': page - 1})
            kb.add_button(f'{page + 1}/{total_pages}', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_att_l', 'h': subj_hash, 'p': page})
            if page < total_pages - 1:
                kb.add_button('➡️', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_att_l', 'h': subj_hash, 'p': page + 1})
            kb.add_line()
    kb.add_button('🔙 К предмету', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_att_s', 'h': subj_hash})
    send_vk_msg(vk, peer_id, '\n'.join(lines), keyboard=kb.get_keyboard())


def send_vk_att_class_menu(vk, peer_id, vk_user_id, user, subj_hash, date_key, slot_key, page=0):
    fac = _vk_study_fac(user)
    grp = user.get('group_name', '')
    neg_uid = -abs(int(vk_user_id))
    ds = study_tools.build_attendance_dataset(user.get('course', 0), grp, fac, user_id=neg_uid)
    subj = study_tools._find_subject(ds, subj_hash)
    item = study_tools._find_class_item(subj, date_key, slot_key) if subj else None
    if not subj or not item:
        send_vk_msg(vk, peer_id, '⚠️ Пара не найдена — обнови список.')
        return
    status = item.get('status', 'present')
    status_lbl = study_tools.ATT_STATUS_LABELS.get(status, '✅ Посещено')
    if status == 'present' and not item.get('marked'):
        status_lbl += ' (по умолчанию)'
    pn = f'{item["pair_num"]} пара' if item.get('pair_num') else 'пара'
    try:
        page_i = max(0, int(page))
    except (TypeError, ValueError):
        page_i = 0
    lines = [
        f'🗓 {item["date_str"]} • {item["time_slot"]}',
        f'📘 {subj["name"]}',
        f'⏰ {pn} • {study_tools._fmt_hhmm(item["start_min"])}–{study_tools._fmt_hhmm(item["end_min"])}',
        f'Текущий статус: {status_lbl}',
        '',
        'Отметь статус пары:',
    ]
    kb = VkKeyboard(inline=True)
    kb.add_button('✅ Был', color=VkKeyboardColor.POSITIVE, payload={
        'act': 'vk_att_set', 'h': subj_hash, 'd': date_key, 's': slot_key, 'st': '1', 'p': page_i,
    })
    kb.add_button('❌ Пропустил', color=VkKeyboardColor.NEGATIVE, payload={
        'act': 'vk_att_set', 'h': subj_hash, 'd': date_key, 's': slot_key, 'st': '2', 'p': page_i,
    })
    kb.add_button('📄 Уваж.', color=VkKeyboardColor.SECONDARY, payload={
        'act': 'vk_att_set', 'h': subj_hash, 'd': date_key, 's': slot_key, 'st': '3', 'p': page_i,
    })
    kb.add_line()
    kb.add_button('🔙 К списку пар', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_att_l', 'h': subj_hash, 'p': page_i})
    send_vk_msg(vk, peer_id, '\n'.join(lines), keyboard=kb.get_keyboard())


def vk_apply_att_mark(vk, peer_id, vk_user_id, user, subj_hash, date_key, slot_key, status_code, page=0):
    fac = _vk_study_fac(user)
    grp = user.get('group_name', '')
    neg_uid = -abs(int(vk_user_id))
    ds = study_tools.build_attendance_dataset(user.get('course', 0), grp, fac, user_id=neg_uid)
    subj = study_tools._find_subject(ds, subj_hash)
    item = study_tools._find_class_item(subj, date_key, slot_key) if subj else None
    if not subj or not item:
        send_vk_msg(vk, peer_id, '⚠️ Пара не найдена — обнови список.')
        return
    status = study_tools.ATT_STATUS_CODES.get(str(status_code), 'present')
    study_tools._save_attendance_mark(neg_uid, fac, grp, item['subject'], item['date_str'], item['time_slot'], status)
    alerts = {
        'present': '✅ Отмечено: был на паре',
        'absent': '❌ Пропуск записан',
        'excused': '📄 Уважительная причина записана',
    }
    try:
        page_i = max(0, int(page))
    except (TypeError, ValueError):
        page_i = 0
    send_vk_att_classes(vk, peer_id, vk_user_id, user, subj_hash, page=page_i, notice=alerts.get(status, 'Статус обновлён'))


def send_vk_session_view(vk, peer_id, user):
    fac_code = user['faculty'] or infer_faculty_by_group(user['group_name'])
    group_name = user['group_name']
    today = now_local().date()
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT id, exam_date, exam_time, subject_name, exam_type, teacher, room '
            'FROM session_exams WHERE (faculty = ? OR faculty = "") AND group_name = ?',
            (fac_code, group_name),
        )
        rows = cursor.fetchall()

    upcoming = []
    total_valid = 0
    passed_cnt = 0
    for r in rows:
        try:
            d_obj = datetime.strptime(r[1], '%d.%m.%Y').date()
        except ValueError:
            continue
        total_valid += 1
        if d_obj >= today:
            upcoming.append((d_obj, r))
        else:
            passed_cnt += 1
    upcoming.sort(key=lambda x: (x[0], normalize_hhmm_time(x[1][2]) or '99:99', x[1][0]))

    can_edit = user['is_starosta'] == 1 and (user['managed_group'] or group_name) == group_name
    lines = [f'🎓 РАСПИСАНИЕ СЕССИИ ({group_name})']
    if total_valid > 0:
        lines.append(f'🐾 Прогресс: {build_progress_bar(passed_cnt, total_valid, width=10)} (позади {passed_cnt} из {total_valid})')
    lines.append('')
    kb = VkKeyboard(inline=True)
    btn_rows = 0

    is_closed = False
    if not upcoming:
        if passed_cnt > 0:
            is_closed = True
            lines.append('🐾 Все экзамены и зачёты позади — Яша поздравляет с закрытой сессией!')
        else:
            lines.append('🐾 Экзамены и зачёты пока не добавлены — Яша на страже, скоро появятся.')
    else:
        for d_obj, (ex_id, ex_date, ex_time, subj, ex_type, teacher, room) in upcoming:
            delta = (d_obj - today).days
            left_s = '🔴 СЕГОДНЯ' if delta == 0 else ('🟠 ЗАВТРА' if delta == 1 else f'через {delta} дн.')
            t_part = f' • {ex_time}' if ex_time else ''
            meta = ' · '.join(x for x in [room, teacher] if x)
            ex_type_low = str(ex_type or '').lower()
            if 'консульт' in ex_type_low or 'конс.' in ex_type_low:
                icon = '💬'
            elif 'зач' in ex_type_low or 'курс' in ex_type_low:
                icon = '📝'
            else:
                icon = '🎯'
            lines.append(f'{icon} {ex_date}{t_part} ({left_s})')
            lines.append(f'   📘 {subj} ({ex_type or "Экзамен"})' + (f' — {meta}' if meta else ''))
            if can_edit and btn_rows < 4:
                if btn_rows > 0:
                    kb.add_line()
                kb.add_button(f'🗑 {ex_date[:5]} {short_text(subj, 20)}'[:40], color=VkKeyboardColor.NEGATIVE, payload={'act': 'vk_sess_del', 'id': ex_id})
                btn_rows += 1

    art_key = core.pick_session_mascot_art(fac_code, group_name, is_closed=is_closed)
    if can_edit:
        if btn_rows > 0:
            kb.add_line()
        kb.add_button('➕ Добавить экзамен', color=VkKeyboardColor.POSITIVE, payload={'act': 'vk_sess_add'})
        send_vk_mascot_art(vk, peer_id, art_key, '\n'.join(lines), keyboard=kb.get_keyboard())
    else:
        send_vk_mascot_art(vk, peer_id, art_key, '\n'.join(lines))


def send_vk_active_changes(vk, peer_id, user):
    m_grp = user['managed_group'] or user['group_name']
    _, m_fac = find_course_and_faculty_by_group(m_grp)
    m_fac = m_fac or infer_faculty_by_group(m_grp) or user['faculty']
    today = now_local().date()
    valid_dates = {(today + timedelta(days=i)).strftime('%d.%m.%Y') for i in range(8)}
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT id, target_date, time_slot, subject_info FROM replacements '
            'WHERE (faculty = ? OR faculty = "") AND group_name = ?',
            (m_fac, m_grp),
        )
        repls = [r for r in cursor.fetchall() if r[1] in valid_dates]
        cursor.execute(
            'SELECT id, target_date, time_slot FROM cancelled_lessons '
            'WHERE (faculty = ? OR faculty = "") AND group_name = ?',
            (m_fac, m_grp),
        )
        cancs = [c for c in cursor.fetchall() if c[1] in valid_dates]

    if not repls and not cancs:
        send_vk_msg(vk, peer_id, f'📋 Активные правки ({m_grp})\n\n✨ На ближайшую неделю замен и отмен нет.')
        return

    lines = [f'📋 АКТИВНЫЕ ПРАВКИ ({m_grp}) — нажми, чтобы откатить:']
    kb = VkKeyboard(inline=True)
    btn_rows = 0
    for r_id, r_date, r_time, r_subj in repls[:3]:
        lines.append(f'🔄 {r_date[:5]} ({r_time}) — {r_subj}')
        if btn_rows > 0:
            kb.add_line()
        kb.add_button(f'❌ Замена {r_date[:5]} {short_text(r_subj, 18)}'[:40], color=VkKeyboardColor.NEGATIVE, payload={'act': 'vk_rev_r', 'id': r_id})
        btn_rows += 1
    for c_id, c_date, c_time in cancs[:3]:
        lines.append(f'🚫 {c_date[:5]} ({c_time}) — отмена')
        if btn_rows > 0:
            kb.add_line()
        kb.add_button(f'↩️ Вернуть {c_date[:5]} ({c_time[:5]})'[:40], color=VkKeyboardColor.PRIMARY, payload={'act': 'vk_rev_c', 'id': c_id})
        btn_rows += 1
    send_vk_msg(vk, peer_id, '\n'.join(lines), keyboard=kb.get_keyboard())


# --- ОБРАБОТЧИК СООБЩЕНИЙ И PAYLOAD ---
def handle_message(vk, user_id, peer_id, text, raw_payload=None, attachments=None):
    raw = (text or '').strip()
    low = raw.lower()
    pl = {}
    if raw_payload:
        try:
            pl = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
        except Exception:
            pl = {}

    user = get_vk_user(user_id)
    if user is None:
        full_name = _fetch_vk_full_name(vk, user_id)
        user = upsert_vk_user(user_id, full_name=full_name)
    else:
        if not user['full_name']:
            user = upsert_vk_user(user_id, full_name=_fetch_vk_full_name(vk, user_id))
        else:
            upsert_vk_user(user_id)

    # Команды выдачи прав старосты прямо из VK (если задан VK_ADMIN_ID)
    if VK_ADMIN_ID and int(user_id) == VK_ADMIN_ID and (low.startswith('/starosta ') or low.startswith('/unstarosta ')):
        parts = raw.split()
        if len(parts) >= 2 and parts[1].isdigit():
            t_uid = int(parts[1])
            grant = low.startswith('/starosta ')
            t_u = get_vk_user(t_uid)
            if not t_u:
                send_vk_msg(vk, peer_id, f'⚠️ Пользователь VK {t_uid} ещё не запускал бота.')
            else:
                upsert_vk_user(t_uid, is_starosta=(1 if grant else 0), managed_group=(t_u['group_name'] if grant else ''))
                send_vk_msg(vk, peer_id, f'✅ Права старосты {"выданы" if grant else "сняты"} для VK ID {t_uid}.')
        return

    # Сброс/старт
    if low in ('начать', 'старт', '/start', '🔙 факультеты') or pl.get('act') == 'set_grp':
        upsert_vk_user(user_id, state='pick_fac', payload={})
        send_vk_mascot_art(
            vk,
            peer_id,
            'marten_welcome',
            '🐾 Привет! Я — Яша!\n'
            'Слежу за расписанием, заменами, домашкой и сессией Сибайского института (филиала) УУНиТ.\n\n'
            '👇 Для начала выбери свой факультет:',
            keyboard=build_faculties_kb(),
        )
        return

    if low == 'меню':
        upsert_vk_user(user_id, state='', payload={})
        send_vk_msg(vk, peer_id, '👇 Главное меню:', keyboard=_user_main_kb(user))
        return

    # Онбординг (выбор факультета -> курса -> группы с пагинацией)
    if not user['group_name'] or user['state'] in ('pick_fac', 'pick_course', 'pick_group'):
        state = user['state']
        st_pl = user['payload']
        struct = get_faculty_structure()

        if state == 'pick_fac':
            chosen_fac = None
            for f_code in FACULTY_ORDER:
                short_nm = get_faculty_short(f_code)
                if raw in (f'🏛 {short_nm}', short_nm, f_code):
                    chosen_fac = f_code
                    break
            if chosen_fac:
                upsert_vk_user(user_id, faculty=chosen_fac, state='pick_course', payload={'fac': chosen_fac})
                send_vk_msg(vk, peer_id, f'🏛 Факультет: {get_faculty_full(chosen_fac)} ({get_faculty_short(chosen_fac)})\n👇 Выбери свой курс:', keyboard=build_courses_kb(chosen_fac))
                return

        elif state == 'pick_course':
            fac_code = st_pl.get('fac') or user['faculty']
            m = re.search(r'(\d+)', raw)
            if m and int(m.group(1)) in struct.get(fac_code, {}):
                crs = int(m.group(1))
                upsert_vk_user(user_id, course=crs, state='pick_group', payload={'fac': fac_code, 'course': crs, 'page': 0})
                send_vk_msg(vk, peer_id, f'🎓 Выбран {crs} курс. 👇 Укажи своё направление подготовки:', keyboard=build_groups_kb(fac_code, crs, page=0))
                return

        elif state == 'pick_group':
            fac_code = st_pl.get('fac') or user['faculty']
            crs = int(st_pl.get('course') or user['course'] or 0)
            if raw == '🔙 Курсы':
                upsert_vk_user(user_id, state='pick_course', payload={'fac': fac_code})
                send_vk_msg(vk, peer_id, 'Выбери свой курс:', keyboard=build_courses_kb(fac_code))
                return
            if pl.get('act') == 'grp_page':
                p = int(pl.get('p', 0))
                upsert_vk_user(user_id, state='pick_group', payload={'fac': fac_code, 'course': crs, 'page': p})
                send_vk_msg(vk, peer_id, f'🎓 {crs} курс (стр. {p + 1}):', keyboard=build_groups_kb(fac_code, crs, page=p))
                return
            groups = struct.get(fac_code, {}).get(crs, [])
            matched_grp = None
            for g in groups:
                short_g = g if len(g) <= 38 else g[:37] + '…'
                if raw == g or raw == short_g or (len(raw) > 5 and raw.rstrip('…') in g):
                    matched_grp = g
                    break
            if matched_grp:
                m_grp = user['managed_group'] or (matched_grp if user['is_starosta'] else '')
                user = upsert_vk_user(user_id, faculty=fac_code, course=crs, group_name=matched_grp, managed_group=m_grp, state='', payload={})
                send_vk_msg(
                    vk,
                    peer_id,
                    f'🎉 Профиль успешно сохранён!\n\n'
                    f'🏛 Факультет: {get_faculty_short(fac_code)} ({get_faculty_full(fac_code)})\n'
                    f'🎓 Курс: {crs}\n'
                    f'📚 Направление: {matched_grp}\n\n'
                    f'🔕 Уведомления выключены по умолчанию. Включить оповещения об изменении пар и ДЗ можно в разделе «⚙️ Настройки».',
                    keyboard=_user_main_kb(user),
                )
                return

        upsert_vk_user(user_id, state='pick_fac', payload={})
        send_vk_mascot_art(vk, peer_id, 'marten_welcome', '🐾 Привет! Я — Яша!\n👇 Выбери свой факультет:', keyboard=build_faculties_kb())
        return

    fac_code, course, group_name = user['faculty'], user['course'], user['group_name']
    act = pl.get('act', '')

    # --- УЧЕБНЫЙ ЦЕНТР VK: ДЕДЛАЙНЫ, АРХИВ, ПОСЕЩАЕМОСТЬ ---
    if act == 'vk_study':
        send_vk_study_hub(vk, peer_id, user_id, user)
        return

    if act == 'vk_study_dl':
        log_stat_event('vk_study')
        send_vk_study_deadlines(vk, peer_id, user_id, user)
        return

    if act == 'vk_study_ar':
        mode_ar = pl.get('m', 'past')
        if mode_ar not in ('past', 'done'):
            mode_ar = 'past'
        try:
            page_ar = int(pl.get('p', 0))
        except (TypeError, ValueError):
            page_ar = 0
        send_vk_study_archive(vk, peer_id, user_id, user, page=page_ar, mode=mode_ar)
        return

    if act == 'vk_att':
        try:
            page_att = int(pl.get('p', 0))
        except (TypeError, ValueError):
            page_att = 0
        send_vk_att_overview(vk, peer_id, user_id, user, page=page_att)
        return

    if act == 'vk_att_s':
        send_vk_att_subject(vk, peer_id, user_id, user, str(pl.get('h', '')))
        return

    if act == 'vk_att_l':
        try:
            page_l = int(pl.get('p', 0))
        except (TypeError, ValueError):
            page_l = 0
        send_vk_att_classes(vk, peer_id, user_id, user, str(pl.get('h', '')), page=page_l)
        return

    if act == 'vk_att_c':
        try:
            page_c = int(pl.get('p', 0))
        except (TypeError, ValueError):
            page_c = 0
        send_vk_att_class_menu(
            vk, peer_id, user_id, user, str(pl.get('h', '')), str(pl.get('d', '')),
            str(pl.get('s', '')), page=page_c,
        )
        return

    if act == 'vk_att_set':
        try:
            page_set = int(pl.get('p', 0))
        except (TypeError, ValueError):
            page_set = 0
        vk_apply_att_mark(
            vk, peer_id, user_id, user, str(pl.get('h', '')), str(pl.get('d', '')),
            str(pl.get('s', '')), str(pl.get('st', '1')), page=page_set,
        )
        return

    # --- ОБРАБОТКА INLINE-КНОПОК (PAYLOAD) ---
    if act == 'day':
        off = int(pl.get('off', 0))
        target_dt = now_local() + timedelta(days=off)
        text_day = get_day_schedule_plain(target_dt, fac_code, course, group_name)
        send_vk_msg(vk, peer_id, text_day, keyboard=build_day_nav_kb(off, group_name, fac_code))
        return

    if act == 'week':
        off = int(pl.get('off', 0))
        send_vk_msg(vk, peer_id, get_week_schedule_plain(now_local() + timedelta(days=off * 7), fac_code, course, group_name), keyboard=build_week_nav_kb(off))
        return

    if act == 'hw_menu':
        send_hw_menu(vk, peer_id, user)
        return

    if act == 'hw_date':
        send_hw_index(vk, peer_id, user_id, user, page=0, exact_date=pl['d'])
        return

    if act == 'hw_period':
        lim = int(pl.get('lim', 0)) or None
        ex_d = pl.get('d') or None
        send_hw_index(vk, peer_id, user_id, user, page=int(pl.get('p', 0)), days_limit=lim, exact_date=ex_d)
        return

    if act == 'hw_manual_date':
        upsert_vk_user(user_id, state='hw_await_view_date', payload={})
        send_vk_msg(vk, peer_id, f'🔍 Введи дату для просмотра ДЗ в формате ДД.ММ.ГГГГ (например, {(now_local() + timedelta(days=1)).strftime("%d.%m.%Y")}) или «Отмена»:')
        return

    if act in ('hw_page',):
        send_hw_index(vk, peer_id, user_id, user, page=int(pl.get('p', 0)))
        return

    if act == 'hw_open':
        send_hw_card(vk, peer_id, user_id, int(pl['id']))
        return

    if act == 'hw_edit':
        hw_id = int(pl['id'])
        neg_uid = -abs(int(user_id))
        with db_connection() as conn:
            hrow = conn.execute(
                'SELECT target_date, subject_name, hw_text, group_name, added_by, faculty FROM homeworks WHERE id = ?',
                (hw_id,),
            ).fetchone()
        if not hrow:
            send_vk_msg(vk, peer_id, '⚠️ Задание не найдено.')
            return
        can_edit = (hrow[4] is not None and int(hrow[4]) == neg_uid) or (
            user['is_starosta'] == 1 and (user['managed_group'] or group_name) == hrow[3]
        )
        if not can_edit:
            send_vk_msg(vk, peer_id, '⛔ Редактировать ДЗ может только его автор или староста группы.')
            return
        upsert_vk_user(user_id, state='st_await_hw_edit', payload={'hw_id': hw_id, 'grp': hrow[3], 'fac': hrow[5] or fac_code})
        send_vk_msg(vk, peer_id, f'✏️ Редактирование ДЗ ({hrow[1]}, {hrow[0]}).\nТекущий текст: {hrow[2] or "(пусто)"}\n\nОтправь новый текст задания (или «Отмена»):')
        return

    if act == 'vk_sess_add' and user['is_starosta']:
        m_grp = user['managed_group'] or group_name
        m_crs, m_fac = find_course_and_faculty_by_group(m_grp)
        upsert_vk_user(user_id, state='', payload={'grp': m_grp, 'fac': m_fac or fac_code, 'crs': m_crs or course})
        kb = VkKeyboard(inline=True)
        kb.add_button('🎯 Экзамен', color=VkKeyboardColor.PRIMARY, payload={'act': 'vk_sess_tp', 't': 'Экзамен'})
        kb.add_button('📝 Зачёт', color=VkKeyboardColor.PRIMARY, payload={'act': 'vk_sess_tp', 't': 'Зачёт'})
        kb.add_line()
        kb.add_button('📋 Диф. зачёт', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_sess_tp', 't': 'Диф. зачёт'})
        kb.add_button('💬 Консультация', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_sess_tp', 't': 'Консультация'})
        send_vk_msg(vk, peer_id, '➕ ДОБАВЛЕНИЕ В СЕССИЮ\nШаг 1/5: Выбери тип события:', keyboard=kb.get_keyboard())
        return

    if act == 'vk_sess_tp' and user['is_starosta']:
        m_grp = user['managed_group'] or group_name
        m_crs, m_fac = find_course_and_faculty_by_group(m_grp)
        eff_f = m_fac or fac_code
        eff_c = m_crs or course
        subjs = get_all_group_subjects(eff_c, m_grp, faculty_code=eff_f)
        upsert_vk_user(user_id, state='st_await_sess_exam', payload={'step': 'subject', 'grp': m_grp, 'fac': eff_f, 'type': pl.get('t', 'Экзамен'), 'subjs': subjs})
        kb = VkKeyboard(inline=True)
        for idx, s_nm in enumerate(subjs[:6]):
            if idx > 0 and idx % 2 == 0:
                kb.add_line()
            kb.add_button(short_text(s_nm, 20), color=VkKeyboardColor.PRIMARY, payload={'act': 'vk_sess_sb', 'i': idx})
        send_vk_msg(vk, peer_id, f'🎓 Тип: {pl.get("t", "Экзамен")}\nШаг 2/5: Выбери предмет ниже или напиши название вручную (или «Отмена»):', keyboard=(kb.get_keyboard() if subjs else None))
        return

    if act == 'vk_sess_sb' and user['is_starosta']:
        st_cur = dict(user['payload'] or {})
        subjs = st_cur.get('subjs') or []
        idx = int(pl.get('i', -1))
        if not (0 <= idx < len(subjs)):
            return
        st_cur['subj'] = subjs[idx]
        st_cur['step'] = 'date'
        upsert_vk_user(user_id, state='st_await_sess_exam', payload=st_cur)
        today = now_local()
        d1 = (today + timedelta(days=1)).strftime('%d.%m.%Y')
        d2 = (today + timedelta(days=2)).strftime('%d.%m.%Y')
        d7 = (today + timedelta(days=7)).strftime('%d.%m.%Y')
        kb = VkKeyboard(inline=True)
        kb.add_button(f'Завтра ({d1[:5]})', color=VkKeyboardColor.PRIMARY, payload={'act': 'vk_sess_dt', 'd': d1})
        kb.add_button(f'Послезавтра ({d2[:5]})', color=VkKeyboardColor.PRIMARY, payload={'act': 'vk_sess_dt', 'd': d2})
        kb.add_line()
        kb.add_button(f'Через неделю ({d7[:5]})', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_sess_dt', 'd': d7})
        send_vk_msg(vk, peer_id, f'📘 Предмет: {subjs[idx]}\nШаг 3/5: Выбери дату или напиши вручную (например, 25.12):', keyboard=kb.get_keyboard())
        return

    if act == 'vk_sess_dt' and user['is_starosta']:
        st_cur = dict(user['payload'] or {})
        st_cur['date'] = pl['d']
        st_cur['step'] = 'time'
        upsert_vk_user(user_id, state='st_await_sess_exam', payload=st_cur)
        kb = VkKeyboard(inline=True)
        kb.add_button('08:00', color=VkKeyboardColor.PRIMARY, payload={'act': 'vk_sess_tm', 'tm': '08:00'})
        kb.add_button('09:00', color=VkKeyboardColor.PRIMARY, payload={'act': 'vk_sess_tm', 'tm': '09:00'})
        kb.add_button('10:00', color=VkKeyboardColor.PRIMARY, payload={'act': 'vk_sess_tm', 'tm': '10:00'})
        kb.add_line()
        kb.add_button('14:00', color=VkKeyboardColor.PRIMARY, payload={'act': 'vk_sess_tm', 'tm': '14:00'})
        kb.add_button('⏭ Пропустить', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_sess_tm', 'tm': ''})
        send_vk_msg(vk, peer_id, f'📅 Дата: {pl["d"]}\nШаг 4/5: Выбери время или напиши вручную:', keyboard=kb.get_keyboard())
        return

    if act == 'vk_sess_tm' and user['is_starosta']:
        st_cur = dict(user['payload'] or {})
        st_cur['time'] = pl.get('tm', '')
        st_cur['step'] = 'extra'
        upsert_vk_user(user_id, state='st_await_sess_exam', payload=st_cur)
        kb = VkKeyboard(inline=True)
        kb.add_button('⏭ Пропустить и сохранить', color=VkKeyboardColor.POSITIVE, payload={'act': 'vk_sess_save'})
        send_vk_msg(vk, peer_id, 'Шаг 5/5: Напиши аудиторию и/или преподавателя (например: ауд. 206, Иванов И.И.) или нажми «Пропустить и сохранить»:', keyboard=kb.get_keyboard())
        return

    if act == 'vk_sess_save' and user['is_starosta']:
        st_cur = dict(user['payload'] or {})
        upsert_vk_user(user_id, state='', payload={})
        m_grp = st_cur.get('grp') or group_name
        m_fac = st_cur.get('fac') or fac_code
        ex_date = st_cur.get('date', '')
        ex_time = st_cur.get('time', '')
        subj = st_cur.get('subj', '')
        ex_type = st_cur.get('type', 'Экзамен')
        if not ex_date or not subj:
            send_vk_msg(vk, peer_id, '⚠️ Сессия добавления устарела, попробуй заново.', keyboard=_user_main_kb(user))
            return
        with db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                'INSERT INTO session_exams (faculty, group_name, exam_date, exam_time, subject_name, exam_type, teacher, room, added_by, created_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (m_fac, m_grp, ex_date, ex_time, subj, ex_type, '', '', -abs(int(user_id)), now_local().strftime('%d.%m.%Y %H:%M')),
            )
            tg_users = [r[0] for r in cursor.execute('SELECT user_id FROM users WHERE (faculty = ? OR faculty IS NULL OR faculty = "") AND group_name = ? AND notify_updates = 1 AND COALESCE(is_blocked, 0) = 0 AND COALESCE(notify_session, 1) = 1', (m_fac, m_grp)).fetchall()]
        tg_msg = f'🎓 <b>СЕССИЯ: ДОБАВЛЕН {esc(ex_type.upper())} (из VK)</b>\n<blockquote>📚 {esc(m_grp)} • {ex_date} {esc(ex_time)}</blockquote>\n📘 <b>{esc(subj)}</b>'
        for u_id in tg_users:
            enqueue_message(u_id, tg_msg, parse_mode='HTML')
        for g_cid in get_bound_group_chats(m_fac, m_grp):
            enqueue_message(g_cid, tg_msg, parse_mode='HTML')
        notify_vk_group_users(m_fac, m_grp, f'🎓 СЕССИЯ: ДОБАВЛЕН {ex_type.upper()}\n📚 {m_grp} • {ex_date} {ex_time}\n📘 {subj}', exclude_vk_id=user_id)
        send_vk_msg(vk, peer_id, '✅ Запись сессии сохранена и разослана в TG и VK!', keyboard=_user_main_kb(user))
        return

    if act == 'vk_sess_del' and user['is_starosta']:
        ex_id = int(pl['id'])
        m_grp = user['managed_group'] or group_name
        _, m_fac = find_course_and_faculty_by_group(m_grp)
        eff_f = m_fac or infer_faculty_by_group(m_grp) or fac_code
        with db_connection() as conn:
            conn.execute(
                'DELETE FROM session_exams WHERE id = ? AND (faculty = ? OR faculty = "") AND group_name = ?',
                (ex_id, eff_f, m_grp),
            )
        send_vk_msg(vk, peer_id, '🗑 Запись сессии удалена.')
        send_vk_session_view(vk, peer_id, user)
        return

    if act == 'hw_del':
        hw_id = int(pl['id'])
        neg_uid = -abs(int(user_id))
        with db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                'SELECT target_date, subject_name, hw_text, queue_id, annot_queue_id, group_name, added_by, faculty FROM homeworks WHERE id = ?',
                (hw_id,),
            )
            hrow = cursor.fetchone()
            if not hrow:
                send_vk_msg(vk, peer_id, '⚠️ Задание уже удалено.')
                return
            hw_date, hw_subj, hw_text, q1, q2, h_grp, h_author, h_fac = hrow
            can_del = (h_author is not None and int(h_author) == neg_uid) or (
                user['is_starosta'] == 1 and (user['managed_group'] or group_name) == h_grp
            )
            if not can_del:
                send_vk_msg(vk, peer_id, '⛔ Удалить ДЗ может только его автор или староста группы.')
                return
            eff_f = h_fac or infer_faculty_by_group(h_grp)
            for qid_d in (q1, q2):
                if qid_d:
                    cursor.execute('DELETE FROM queue_slots WHERE queue_id = ?', (qid_d,))
                    cursor.execute('DELETE FROM queues WHERE id = ?', (qid_d,))
            cursor.execute('DELETE FROM hw_done WHERE hw_id = ?', (hw_id,))
            cursor.execute('DELETE FROM homeworks WHERE id = ?', (hw_id,))
            cursor.execute('SELECT user_id FROM users WHERE (faculty = ? OR faculty IS NULL OR faculty = "") AND group_name = ? AND notify_updates = 1 AND COALESCE(is_blocked, 0) = 0 AND COALESCE(notify_hw, 1) = 1', (eff_f, h_grp))
            tg_users = [r[0] for r in cursor.fetchall()]

        tg_del_msg = (
            f'🗑 <b>ДОМАШНЕЕ ЗАДАНИЕ УДАЛЕНО (из VK)</b>\n'
            f'<blockquote>🎓 <b>Группа:</b> {esc(h_grp)}\n'
            f'📅 <b>Дедлайн был:</b> {hw_date}</blockquote>\n\n'
            f'📘 <b>{esc(hw_subj)}</b>'
        )
        for u_id in tg_users:
            enqueue_message(u_id, tg_del_msg, parse_mode='HTML')
        for g_cid in get_bound_group_chats(eff_f, h_grp):
            enqueue_message(g_cid, tg_del_msg, parse_mode='HTML')
        notify_vk_group_users(eff_f, h_grp, f'🗑 ДОМАШНЕЕ ЗАДАНИЕ УДАЛЕНО\n🎓 Группа: {h_grp} • Дедлайн был: {hw_date}\n📘 {hw_subj}', exclude_vk_id=user_id)
        send_vk_msg(vk, peer_id, f'🗑 ДЗ по предмету «{hw_subj}» удалено!', keyboard=_user_main_kb(user))
        return

    if act == 'st_changes' and user['is_starosta']:
        send_vk_active_changes(vk, peer_id, user)
        return

    if act == 'st_sess_mode' and user['is_starosta']:
        m_grp = user['managed_group'] or group_name
        _, m_fac = find_course_and_faculty_by_group(m_grp)
        eff_f = m_fac or infer_faculty_by_group(m_grp) or fac_code
        new_val = not is_session_mode_enabled(eff_f, m_grp)
        import admin_replacements
        admin_replacements.toggle_group_session_mode_and_notify(eff_f, m_grp, new_val)
        send_starosta_menu(vk, peer_id, user)
        return

    if act == 'st_extra_lists' and user['is_starosta']:
        m_grp = user['managed_group'] or group_name
        _, m_fac = find_course_and_faculty_by_group(m_grp)
        eff_f = m_fac or infer_faculty_by_group(m_grp) or fac_code
        cur_val = is_extra_hw_lists_enabled(eff_f, m_grp)
        set_extra_hw_lists_enabled(eff_f, m_grp, not cur_val)
        send_starosta_menu(vk, peer_id, user)
        return

    if act in ('vk_rev_r', 'vk_rev_c') and user['is_starosta']:
        rec_id = int(pl['id'])
        m_grp = user['managed_group'] or group_name
        _, m_fac = find_course_and_faculty_by_group(m_grp)
        m_fac = m_fac or infer_faculty_by_group(m_grp) or fac_code
        tg_msg = None
        vk_msg = None
        with db_connection() as conn:
            cursor = conn.cursor()
            if act == 'vk_rev_r':
                cursor.execute(
                    'SELECT target_date, time_slot, subject_info FROM replacements '
                    'WHERE id = ? AND (faculty = ? OR faculty = "") AND group_name = ?',
                    (rec_id, m_fac, m_grp),
                )
                row = cursor.fetchone()
                cursor.execute(
                    'DELETE FROM replacements WHERE id = ? AND (faculty = ? OR faculty = "") AND group_name = ?',
                    (rec_id, m_fac, m_grp),
                )
                if row:
                    tg_msg = f'↩️ <b>ЗАМЕНА УДАЛЕНА (из VK)</b>\n<blockquote>🎓 {esc(m_grp)} • {row[0]}</blockquote>\n{tg_format_pair_prefix(row[1])}\n<s>{esc(row[2])}</s>'
                    vk_msg = f'↩️ ЗАМЕНА УДАЛЕНА\n🎓 {m_grp} • {row[0]}\n{row[1]} — {row[2]}'
            else:
                cursor.execute(
                    'SELECT target_date, time_slot FROM cancelled_lessons '
                    'WHERE id = ? AND (faculty = ? OR faculty = "") AND group_name = ?',
                    (rec_id, m_fac, m_grp),
                )
                row = cursor.fetchone()
                cursor.execute(
                    'DELETE FROM cancelled_lessons WHERE id = ? AND (faculty = ? OR faculty = "") AND group_name = ?',
                    (rec_id, m_fac, m_grp),
                )
                if row:
                    tg_msg = f'↩️ <b>ОТМЕНА ПАРЫ СНЯТА (из VK)</b>\n<blockquote>🎓 {esc(m_grp)} • {row[0]}</blockquote>\n{tg_format_pair_prefix(row[1])} — снова в расписании.'
                    vk_msg = f'↩️ ОТМЕНА ПАРЫ СНЯТА\n🎓 {m_grp} • {row[0]}\n{row[1]} — снова в расписании.'
            cursor.execute(
                'SELECT user_id FROM users WHERE (faculty = ? OR faculty IS NULL OR faculty = "") '
                'AND group_name = ? AND notify_updates = 1 AND COALESCE(is_blocked, 0) = 0 AND COALESCE(notify_repl, 1) = 1',
                (m_fac, m_grp),
            )
            tg_users = [r[0] for r in cursor.fetchall()]

        if tg_msg:
            for u_id in tg_users:
                enqueue_message(u_id, tg_msg, parse_mode='HTML')
            for g_cid in get_bound_group_chats(m_fac, m_grp):
                enqueue_message(g_cid, tg_msg, parse_mode='HTML')
        if vk_msg:
            notify_vk_group_users(m_fac, m_grp, vk_msg, exclude_vk_id=user_id)
        send_vk_msg(vk, peer_id, '✅ Правка отменена! Уведомления отправлены в TG и VK.')
        send_vk_active_changes(vk, peer_id, user)
        return

    if act == 'hw_done':
        hw_id = int(pl['id'])
        neg_uid = -abs(int(user_id))
        with db_connection() as conn:
            cursor = conn.cursor()
            if int(pl.get('v', 1)) == 1:
                cursor.execute('INSERT OR REPLACE INTO hw_done (user_id, hw_id, done_at) VALUES (?, ?, ?)', (neg_uid, hw_id, now_local().strftime('%d.%m.%Y %H:%M')))
            else:
                cursor.execute('DELETE FROM hw_done WHERE user_id = ? AND hw_id = ?', (neg_uid, hw_id))
        send_hw_card(vk, peer_id, user_id, hw_id)
        return

    if act == 'hwq_pick':
        send_vk_slot_picker(vk, peer_id, user_id, int(pl['qid']), int(pl['hwid']), page=int(pl.get('p', 0)))
        return

    if act == 'hwq_take':
        upsert_vk_user(user_id, state='', payload={})
        qid = int(pl['qid'])
        hwid = int(pl['hwid'])
        slot_num = int(pl['n'])
        neg_uid = -abs(int(user_id))
        vk_label = f'{user["full_name"] or f"id{user_id}"} (VK)'
        with db_connection() as conn:
            cursor = conn.cursor()
            q_info = cursor.execute('SELECT max_slots, is_open, group_name FROM queues WHERE id = ?', (qid,)).fetchone()
            if not q_info or q_info[1] != 1 or not (1 <= slot_num <= q_info[0]):
                send_vk_msg(vk, peer_id, '⚠️ Слот недоступен.')
            elif q_info[2] and q_info[2] != group_name:
                send_vk_msg(vk, peer_id, '⛔ Занимать вопросы могут только студенты этой группы!')
            else:
                try:
                    cursor.execute(
                        'INSERT INTO queue_slots (queue_id, slot_num, user_id, user_label, joined_at) VALUES (?, ?, ?, ?, ?)',
                        (qid, slot_num, neg_uid, vk_label, now_local().strftime('%d.%m.%Y %H:%M')),
                    )
                    send_vk_msg(vk, peer_id, f'✅ Вопрос №{slot_num} закреплён за тобой ({vk_label})!')
                except sqlite3.IntegrityError:
                    send_vk_msg(vk, peer_id, f'⚠️ Вопрос №{slot_num} только что занял кто-то другой!')
        send_hw_card(vk, peer_id, user_id, hwid)
        return

    if act == 'hwq_free':
        qid = int(pl['qid'])
        hwid = int(pl['hwid'])
        neg_uid = -abs(int(user_id))
        with db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute('DELETE FROM queue_slots WHERE queue_id = ? AND user_id = ?', (qid, neg_uid))
            removed = cursor.rowcount
        send_vk_msg(vk, peer_id, '✅ Твои слоты освобождены.' if removed else 'ℹ️ За тобой не закреплено слотов в этом списке.')
        send_hw_card(vk, peer_id, user_id, hwid)
        return

    if act == 'hwq_modmenu':
        hwid = int(pl['hwid'])
        with db_connection() as conn:
            h_row = conn.execute('SELECT group_name, added_by FROM homeworks WHERE id = ?', (hwid,)).fetchone()
        if not h_row:
            return
        neg_uid = -abs(int(user_id))
        can_mod = (h_row[1] is not None and int(h_row[1]) == neg_uid) or (
            user['is_starosta'] == 1 and (user['managed_group'] or group_name) == h_row[0]
        )
        if not can_mod:
            send_vk_msg(vk, peer_id, '⛔ Только для автора ДЗ или старосты.')
            return
        send_vk_slot_mod_menu(vk, peer_id, hwid)
        return

    if act == 'hwq_modfree':
        qid = int(pl['qid'])
        s_num = int(pl['n'])
        hwid = int(pl['hwid'])
        with db_connection() as conn:
            h_row = conn.execute('SELECT group_name, added_by FROM homeworks WHERE id = ?', (hwid,)).fetchone()
            neg_uid = -abs(int(user_id))
            can_mod = bool(h_row) and (
                (h_row[1] is not None and int(h_row[1]) == neg_uid)
                or (user['is_starosta'] == 1 and (user['managed_group'] or group_name) == h_row[0])
            )
            if can_mod:
                conn.execute('DELETE FROM queue_slots WHERE queue_id = ? AND slot_num = ?', (qid, s_num))
        send_vk_msg(vk, peer_id, f'🧹 Слот №{s_num} освобождён.')
        send_hw_card(vk, peer_id, user_id, hwid)
        return

    if act in ('set_m', 'set_e', 'set_n'):
        if act == 'set_m':
            user = upsert_vk_user(user_id, sub_morning=(0 if user['sub_morning'] else 1))
        elif act == 'set_e':
            user = upsert_vk_user(user_id, sub_evening=(0 if user['sub_evening'] else 1))
        else:
            user = upsert_vk_user(user_id, notify_updates=(0 if user['notify_updates'] else 1))
        send_settings_menu(vk, peer_id, user)
        return

    if act == 'set_refresh':
        upsert_vk_user(user_id, state='', payload={})
        send_vk_msg(vk, peer_id, '🔄 Главное меню обновлено!', keyboard=_user_main_kb(user))
        return

    if act == 'set_bug':
        upsert_vk_user(user_id, state='awaiting_bug', payload={})
        send_vk_msg(vk, peer_id, '📩 Опиши ошибку или опечатку в расписании одним сообщением (можно прикрепить скриншот, или напиши «Отмена»):')
        return

    if act == 'srch_menu':
        kb = VkKeyboard(inline=True)
        kb.add_button('👨‍🏫 Где преподаватель?', color=VkKeyboardColor.PRIMARY, payload={'act': 'srch_t'})
        kb.add_line()
        kb.add_button('🚪 Свободные аудитории', color=VkKeyboardColor.PRIMARY, payload={'act': 'srch_r'})
        send_vk_mascot_art(
            vk,
            peer_id,
            'marten_search',
            '🐾 ПОИСК ПО ИНСТИТУТУ\n\nЯша поможет быстро найти:\n'
            '• Где преподаватель? — по группе, факультету или всему институту.\n'
            '• Свободные аудитории — пустые кабинеты на нужный день и пару.',
            keyboard=kb.get_keyboard(),
        )
        return

    if act == 'srch_t':
        today = now_local()
        tmr = today + timedelta(days=1)
        kb = VkKeyboard(inline=True)
        kb.add_button(f'📍 Сегодня ({today.strftime("%d.%m")})', color=VkKeyboardColor.PRIMARY, payload={'act': 'srch_tp', 'p': 'today'})
        kb.add_button(f'⏭ Завтра ({tmr.strftime("%d.%m")})', color=VkKeyboardColor.PRIMARY, payload={'act': 'srch_tp', 'p': 'tomorrow'})
        kb.add_line()
        kb.add_button('🗓 На всю текущую неделю', color=VkKeyboardColor.SECONDARY, payload={'act': 'srch_tp', 'p': 'week'})
        send_vk_msg(vk, peer_id, '👨‍🏫 ПОИСК ПРЕПОДАВАТЕЛЯ\nШаг 1 из 2. Выбери период:', keyboard=kb.get_keyboard())
        return

    if act == 'srch_tp':
        period = pl.get('p', 'today')
        send_vk_teacher_picker(vk, peer_id, user_id, period, scope=('group' if group_name else (fac_code or 'all')), page=0, user=user)
        return

    if act == 'srch_tl':
        send_vk_teacher_picker(vk, peer_id, user_id, pl.get('p', 'today'), scope=pl.get('s', 'all'), page=int(pl.get('pg', 0)), user=user)
        return

    if act == 'srch_tf':
        period = pl.get('p', 'today')
        kb = VkKeyboard(inline=True)
        for idx, f_code in enumerate(FACULTY_ORDER):
            if idx > 0 and idx % 2 == 0:
                kb.add_line()
            kb.add_button(f'🏛 {get_faculty_short(f_code)}', color=VkKeyboardColor.PRIMARY, payload={'act': 'srch_tl', 'p': period, 's': f_code, 'pg': 0})
        kb.add_line()
        kb.add_button('🌐 Все факультеты', color=VkKeyboardColor.SECONDARY, payload={'act': 'srch_tl', 'p': period, 's': 'all', 'pg': 0})
        send_vk_msg(vk, peer_id, '🏛 Выбери факультет для списка преподавателей:', keyboard=kb.get_keyboard())
        return

    if act == 'srch_tq':
        send_teacher_search_result(vk, peer_id, user_id, pl.get('q', ''), pl.get('p', 'today'))
        return

    if act == 'srch_tre':
        last_q = (user['payload'] or {}).get('last_tq', '')
        if not last_q:
            send_vk_msg(vk, peer_id, '⚠️ Поисковый запрос устарел, начни поиск заново.')
            return
        send_teacher_search_result(vk, peer_id, user_id, last_q, pl.get('p', 'today'))
        return

    if act == 'srch_r':
        today = now_local()
        tmr = today + timedelta(days=1)
        kb = VkKeyboard(inline=True)
        kb.add_button(f'📍 Сегодня ({today.strftime("%d.%m")})', color=VkKeyboardColor.PRIMARY, payload={'act': 'srch_rd', 'd': 0})
        kb.add_button(f'⏭ Завтра ({tmr.strftime("%d.%m")})', color=VkKeyboardColor.PRIMARY, payload={'act': 'srch_rd', 'd': 1})
        send_vk_msg(vk, peer_id, '🚪 СВОБОДНЫЕ АУДИТОРИИ\nШаг 1 из 2. Выбери день:', keyboard=kb.get_keyboard())
        return

    if act == 'srch_rd':
        d_off = int(pl.get('d', 0))
        kb = VkKeyboard(inline=True)
        for p_num in range(1, 7):
            if p_num == 4:
                kb.add_line()
            kb.add_button(f'{p_num} пара ({NUM_TO_TIME_SLOT[p_num][:5]})', color=VkKeyboardColor.PRIMARY, payload={'act': 'srch_rp', 'd': d_off, 'p': p_num, 's': 'fac'})
        send_vk_msg(vk, peer_id, '🚪 Шаг 2 из 2. Выбери номер пары:', keyboard=kb.get_keyboard())
        return

    if act == 'srch_rp':
        d_off = int(pl.get('d', 0))
        p_num = int(pl.get('p', 1))
        scope = pl.get('s', 'fac')
        res = get_free_rooms_plain(d_off, p_num, fac_code, scope=scope)
        kb = VkKeyboard(inline=True)
        if scope == 'fac':
            kb.add_button('🌐 По всем факультетам', color=VkKeyboardColor.SECONDARY, payload={'act': 'srch_rp', 'd': d_off, 'p': p_num, 's': 'all'})
        else:
            kb.add_button(f'🏛 Только {get_faculty_short(fac_code)}', color=VkKeyboardColor.SECONDARY, payload={'act': 'srch_rp', 'd': d_off, 'p': p_num, 's': 'fac'})
        kb.add_line()
        kb.add_button('🔄 Другая пара', color=VkKeyboardColor.PRIMARY, payload={'act': 'srch_rd', 'd': d_off})
        send_vk_msg(vk, peer_id, res, keyboard=kb.get_keyboard())
        return

    # --- ДЗ / СТАРОСТА (PAYLOAD) ---
    if act == 'st_hw':
        send_hw_subject_picker(vk, peer_id, user_id, fac_code, course, group_name, page=0)
        return

    if act in ('st_repl', 'st_del') and user['is_starosta']:
        today = now_local()
        d0 = today.strftime('%d.%m.%Y')
        d1 = (today + timedelta(days=1)).strftime('%d.%m.%Y')
        d2 = (today + timedelta(days=2)).strftime('%d.%m.%Y')
        kb = VkKeyboard(inline=True)
        next_act = 'st_rd' if act == 'st_repl' else 'st_dd'
        kb.add_button(f'Сегодня ({d0[:5]})', color=VkKeyboardColor.PRIMARY, payload={'act': next_act, 'd': d0})
        kb.add_button(f'Завтра ({d1[:5]})', color=VkKeyboardColor.PRIMARY, payload={'act': next_act, 'd': d1})
        kb.add_line()
        kb.add_button(f'Послезавтра ({d2[:5]})', color=VkKeyboardColor.SECONDARY, payload={'act': next_act, 'd': d2})
        kb.add_button('⌨️ Ввести дату', color=VkKeyboardColor.SECONDARY, payload={'act': f'{next_act}_man'})
        title = '🔄 Добавление замены' if act == 'st_repl' else '🗑 Отмена пары'
        send_vk_msg(vk, peer_id, f'{title}\nШаг 1: Выбери дату:', keyboard=kb.get_keyboard())
        return

    if act in ('st_rd_man', 'st_dd_man') and user['is_starosta']:
        action_k = 'repl' if act == 'st_rd_man' else 'del'
        upsert_vk_user(user_id, state='st_await_action_date', payload={'action': action_k})
        send_vk_msg(vk, peer_id, f'⌨️ Введи дату в формате ДД.ММ.ГГГГ (например, {now_local().strftime("%d.%m.%Y")}) или «Отмена»:')
        return

    if act in ('st_rd', 'st_dd') and user['is_starosta']:
        d_str = pl['d']
        action_k = 'repl' if act == 'st_rd' else 'del'
        m_grp = user['managed_group'] or group_name
        m_crs, m_fac = find_course_and_faculty_by_group(m_grp)
        send_vk_pair_picker_for_action(vk, peer_id, user_id, action_k, m_crs or course, m_grp, m_fac or fac_code, d_str)
        return

    if act == 'st_rp' and user['is_starosta']:
        upsert_vk_user(user_id, state='st_await_repl_text', payload={'d': pl['d'], 'p': int(pl['p'])})
        send_vk_msg(vk, peer_id, f'🔄 Замена на {pl["d"]} ({pl["p"]} пара).\nВведи название предмета, преподавателя и аудиторию (или «Отмена»):')
        return

    if act == 'st_dp' and user['is_starosta']:
        d_str = pl['d']
        t_slot = NUM_TO_TIME_SLOT.get(int(pl['p']), '')
        m_grp = user['managed_group'] or group_name
        m_crs, m_fac = find_course_and_faculty_by_group(m_grp)
        m_fac = m_fac or infer_faculty_by_group(m_grp) or fac_code
        parsed_dt = datetime.strptime(d_str, '%d.%m.%Y').replace(tzinfo=LOCAL_TZ)
        w_num_d, d_name_d = get_current_week_and_day(parsed_dt, faculty_code=m_fac)
        with db_connection() as conn:
            cursor = conn.cursor()
            sched_rows = cursor.execute(
                'SELECT s.subject_name FROM schedules s JOIN schedule_weeks sw ON s.id = sw.schedule_id '
                'WHERE s.faculty = ? AND s.course_number = ? AND s.group_name = ? '
                'AND s.day_of_week = ? AND sw.week_number = ? AND s.time_slot = ?',
                (m_fac, m_crs or course, m_grp, d_name_d, w_num_d, t_slot),
            ).fetchall()
            cursor.execute('DELETE FROM replacements WHERE (faculty = ? OR faculty = "") AND group_name = ? AND target_date = ? AND time_slot = ?', (m_fac, m_grp, d_str, t_slot))
            if sched_rows:
                cursor.execute(
                    'INSERT OR IGNORE INTO cancelled_lessons (faculty, group_name, target_date, time_slot, cancelled_by, created_at) VALUES (?, ?, ?, ?, ?, ?)',
                    (m_fac, m_grp, d_str, t_slot, -abs(int(user_id)), now_local().strftime('%d.%m.%Y %H:%M')),
                )
            cursor.execute(
                'SELECT user_id FROM users WHERE (faculty = ? OR faculty IS NULL OR faculty = "") '
                'AND group_name = ? AND notify_updates = 1 AND COALESCE(is_blocked, 0) = 0 AND COALESCE(notify_repl, 1) = 1',
                (m_fac, m_grp),
            )
            tg_users = [r[0] for r in cursor.fetchall()]

        tg_msg = f'🚫 <b>ОТМЕНА ПАРЫ (из VK)</b>\n<blockquote>🎓 {esc(m_grp)} • {d_str}</blockquote>\n❌ {tg_format_pair_prefix(t_slot)} — <b>ПАРА ОТМЕНЕНА</b>'
        for u_id in tg_users:
            enqueue_message(u_id, tg_msg, parse_mode='HTML')
        for g_cid in get_bound_group_chats(m_fac, m_grp):
            enqueue_message(g_cid, tg_msg, parse_mode='HTML')
        notify_vk_group_users(m_fac, m_grp, f'🚫 ОТМЕНА ПАРЫ!\n🎓 {m_grp} • {d_str}\n❌ {format_pair_prefix(t_slot)} — ОТМЕНЕНА', exclude_vk_id=user_id)
        send_vk_msg(vk, peer_id, f'✅ Пара ({pl["p"]} пара, {d_str}) отменена! Уведомления отправлены в TG и VK.', keyboard=_user_main_kb(user))
        return

    if act == 'st_hw_spage':
        send_hw_subject_picker(vk, peer_id, user_id, fac_code, course, group_name, page=int(pl.get('p', 0)))
        return

    if act == 'st_hw_bydate':
        today = now_local()
        d1 = (today + timedelta(days=1)).strftime('%d.%m.%Y')
        d2 = (today + timedelta(days=2)).strftime('%d.%m.%Y')
        d7 = (today + timedelta(days=7)).strftime('%d.%m.%Y')
        kb = VkKeyboard(inline=True)
        kb.add_button(f'Завтра ({d1[:5]})', color=VkKeyboardColor.PRIMARY, payload={'act': 'st_hwd', 'd': d1})
        kb.add_button(f'Послезавтра ({d2[:5]})', color=VkKeyboardColor.PRIMARY, payload={'act': 'st_hwd', 'd': d2})
        kb.add_line()
        kb.add_button(f'Через неделю ({d7[:5]})', color=VkKeyboardColor.SECONDARY, payload={'act': 'st_hwd', 'd': d7})
        kb.add_button('⌨️ Ввести дату', color=VkKeyboardColor.SECONDARY, payload={'act': 'st_hwd_man'})
        send_vk_msg(vk, peer_id, '📝 Выбери дату сдачи ДЗ:', keyboard=kb.get_keyboard())
        return

    if act == 'st_hwd_man':
        upsert_vk_user(user_id, state='st_await_hw_date_manual', payload={'mode': 'new'})
        send_vk_msg(vk, peer_id, f'⌨️ Введи дату дедлайна в формате ДД.ММ.ГГГГ (например, {(now_local() + timedelta(days=1)).strftime("%d.%m.%Y")}) или «Отмена»:')
        return

    if act == 'st_hw_manual_date':
        st_cur = dict(user['payload'] or {})
        upsert_vk_user(user_id, state='st_await_hw_date_manual', payload={'mode': 'change', 'subj': st_cur.get('subj', ''), 'up_dates': st_cur.get('up_dates', [])})
        send_vk_msg(vk, peer_id, f'⌨️ Введи дату для предмета «{st_cur.get("subj", "")}» в формате ДД.ММ.ГГГГ или «Отмена»:')
        return

    if act == 'st_hw_setdate':
        st_cur = dict(user['payload'] or {})
        _ask_vk_hw_content(vk, peer_id, user_id, group_name, pl['d'], st_cur.get('subj', ''), upcoming_dates=st_cur.get('up_dates', []))
        return

    if act == 'st_hw_subj':
        subjects = get_all_group_subjects(course, group_name, faculty_code=fac_code)
        idx = int(pl.get('i', -1))
        if 0 <= idx < len(subjects):
            subj_name = subjects[idx]
            up_dates = find_upcoming_dates_for_subject(course, group_name, subj_name, days_ahead=35, max_dates=4, faculty_code=fac_code)
            up_strs = [d.strftime('%d.%m.%Y') for d in up_dates]
            if up_strs:
                _ask_vk_hw_content(vk, peer_id, user_id, group_name, up_strs[0], subj_name, upcoming_dates=up_strs)
            else:
                d7 = (now_local() + timedelta(days=7)).strftime('%d.%m.%Y')
                _ask_vk_hw_content(vk, peer_id, user_id, group_name, d7, subj_name, upcoming_dates=[d7])
        return

    if act == 'st_hwd':
        upsert_vk_user(user_id, state='st_await_hw_subj', payload={'d': pl['d']})
        send_vk_msg(vk, peer_id, f'📝 ДЗ на {pl["d"]}.\nШаг 1/3: Введи название предмета (или «Отмена»):')
        return

    if act == 'hw_lp':
        st_cur = dict(user['payload'] or {})
        st_cur['cur_list_name'] = pl.get('n', 'Вопросы')
        upsert_vk_user(user_id, state='st_await_hw_slots', payload=st_cur)
        send_vk_msg(vk, peer_id, f'📌 {st_cur["cur_list_name"]} — введи количество слотов (1–60):')
        return

    if act == 'hw_lcustom':
        st_cur = dict(user['payload'] or {})
        list_num = len(st_cur.get('slot_lists') or []) + 1
        upsert_vk_user(user_id, state='st_await_hw_slot_name', payload=st_cur)
        kb = VkKeyboard(inline=True)
        kb.add_button('📑 Аннотации', color=VkKeyboardColor.PRIMARY, payload={'act': 'hw_lp', 'n': 'Аннотации'})
        kb.add_button('🛠 Практика', color=VkKeyboardColor.PRIMARY, payload={'act': 'hw_lp', 'n': 'Практика'})
        kb.add_line()
        kb.add_button('👥 Команды', color=VkKeyboardColor.SECONDARY, payload={'act': 'hw_lp', 'n': 'Команды'})
        kb.add_button('🎤 Доклады', color=VkKeyboardColor.SECONDARY, payload={'act': 'hw_lp', 'n': 'Доклады'})
        send_vk_msg(vk, peer_id, f'✍️ Список №{list_num} — выбери вариант или напиши своё название (до 25 символов):', keyboard=kb.get_keyboard())
        return

    if act == 'hw_lpub':
        st_cur = dict(user['payload'] or {})
        if not st_cur.get('subj') or not st_cur.get('d'):
            send_vk_msg(vk, peer_id, '⚠️ Сессия создания ДЗ устарела.', keyboard=_user_main_kb(user))
            return
        _finalize_vk_hw(vk, peer_id, user_id, user, st_cur)
        return

    # Кнопки главного меню имеют приоритет над активным FSM-состоянием
    if raw in ('📅 Сегодня', '⏭ Завтра', '🗓 Неделя', '📚 Домашка', '📊 Учёба', '🎓 Сессия', '🔍 Поиск', '⚙️ Настройки', '🛠 Староста') and user['state']:
        user = upsert_vk_user(user_id, state='', payload={})

    # --- ОБРАБОТКА СОСТОЯНИЙ (FSM) ---
    st = user['state']
    st_pl = user['payload']
    if st:
        if low in ('отмена', '/cancel'):
            upsert_vk_user(user_id, state='', payload={})
            send_vk_msg(vk, peer_id, '❌ Действие отменено.', keyboard=_user_main_kb(user))
            return

        if st == 'hw_await_view_date':
            try:
                d_str = datetime.strptime(raw, '%d.%m.%Y').strftime('%d.%m.%Y')
            except ValueError:
                send_vk_msg(vk, peer_id, '⚠️ Неверный формат! Введи дату строго в формате ДД.ММ.ГГГГ (или «Отмена»):')
                return
            upsert_vk_user(user_id, state='', payload={})
            send_hw_index(vk, peer_id, user_id, user, page=0, exact_date=d_str)
            return

        if st == 'st_await_action_date' and user['is_starosta']:
            try:
                d_str = datetime.strptime(raw, '%d.%m.%Y').strftime('%d.%m.%Y')
            except ValueError:
                send_vk_msg(vk, peer_id, '⚠️ Неверный формат! Введи дату строго в формате ДД.ММ.ГГГГ (или «Отмена»):')
                return
            upsert_vk_user(user_id, state='', payload={})
            m_grp = user['managed_group'] or group_name
            m_crs, m_fac = find_course_and_faculty_by_group(m_grp)
            send_vk_pair_picker_for_action(vk, peer_id, user_id, st_pl.get('action', 'repl'), m_crs or course, m_grp, m_fac or fac_code, d_str)
            return

        if st == 'st_await_hw_date_manual':
            try:
                d_str = datetime.strptime(raw, '%d.%m.%Y').strftime('%d.%m.%Y')
            except ValueError:
                send_vk_msg(vk, peer_id, '⚠️ Неверный формат! Введи дату строго в формате ДД.ММ.ГГГГ (или «Отмена»):')
                return
            if st_pl.get('mode') == 'change':
                _ask_vk_hw_content(vk, peer_id, user_id, group_name, d_str, st_pl.get('subj', ''), upcoming_dates=st_pl.get('up_dates', []))
            else:
                upsert_vk_user(user_id, state='st_await_hw_subj', payload={'d': d_str})
                send_vk_msg(vk, peer_id, f'📝 ДЗ на {d_str}.\nШаг 1/3: Введи название предмета (или «Отмена»):')
            return

        if st == 'st_await_hw_subj_pick':
            if not raw:
                send_vk_msg(vk, peer_id, '⚠️ Введи название предмета или нажми кнопку выше (или «Отмена»):')
                return
            all_subjs = st_pl.get('subjs') or get_all_group_subjects(course, group_name, faculty_code=fac_code)
            matched_subj = raw
            for s in all_subjs:
                if s.strip().lower() == raw.lower():
                    matched_subj = s
                    break
            else:
                partial = [s for s in all_subjs if raw.lower() in s.strip().lower()]
                if len(partial) == 1:
                    matched_subj = partial[0]
            up_dates = find_upcoming_dates_for_subject(course, group_name, matched_subj, days_ahead=35, max_dates=4, faculty_code=fac_code)
            up_strs = [d.strftime('%d.%m.%Y') for d in up_dates]
            target_d = up_strs[0] if up_strs else (now_local() + timedelta(days=7)).strftime('%d.%m.%Y')
            _ask_vk_hw_content(vk, peer_id, user_id, group_name, target_d, matched_subj, upcoming_dates=up_strs or [target_d])
            return

        if st == 'awaiting_teacher':
            if len(raw) < 2:
                send_vk_msg(vk, peer_id, '⚠️ Введи хотя бы 2 буквы фамилии преподавателя текстом (или напиши «Отмена»):')
                return
            period = st_pl.get('period', 'today')
            all_teachers = get_all_unique_teachers()
            q_low = re.sub(r'\s+', ' ', raw.lower()).strip()
            q_compact = re.sub(r'[.\s]+', '', q_low)
            matched = [
                t for t in all_teachers
                if q_low in t.lower() or (len(q_compact) >= 2 and q_compact in re.sub(r'[.\s]+', '', t.lower()))
            ]
            if len(matched) > 1:
                kb = VkKeyboard(inline=True)
                for idx, t_nm in enumerate(matched[:6]):
                    if idx > 0:
                        kb.add_line()
                    kb.add_button(f'👤 {short_text(t_nm, 34)}', color=VkKeyboardColor.PRIMARY, payload={'act': 'srch_tq', 'p': period, 'q': t_nm})
                kb.add_line()
                kb.add_button(f'🔎 По всем совпадениям ({short_text(raw, 14)})', color=VkKeyboardColor.SECONDARY, payload={'act': 'srch_tq', 'p': period, 'q': raw})
                send_vk_msg(vk, peer_id, f'💡 Найдено несколько преподавателей по запросу «{raw}». Выбери нужного:', keyboard=kb.get_keyboard())
                return
            final_q = matched[0] if len(matched) == 1 else raw
            send_teacher_search_result(vk, peer_id, user_id, final_q, period)
            return

        if st == 'st_await_hw_edit':
            if not raw:
                send_vk_msg(vk, peer_id, '⚠️ Введи новый текст задания (или напиши «Отмена»):')
                return
            upsert_vk_user(user_id, state='', payload={})
            hw_id = int(st_pl['hw_id'])
            h_grp = st_pl['grp']
            h_fac = st_pl['fac']
            with db_connection() as conn:
                cursor = conn.cursor()
                hrow = cursor.execute('SELECT target_date, subject_name FROM homeworks WHERE id = ?', (hw_id,)).fetchone()
                if not hrow:
                    send_vk_msg(vk, peer_id, '⚠️ Задание уже удалено.', keyboard=_user_main_kb(user))
                    return
                cursor.execute('UPDATE homeworks SET hw_text = ? WHERE id = ?', (raw, hw_id))
                tg_users = [r[0] for r in cursor.execute('SELECT user_id FROM users WHERE (faculty = ? OR faculty IS NULL OR faculty = "") AND group_name = ? AND notify_updates = 1 AND COALESCE(is_blocked, 0) = 0 AND COALESCE(notify_hw, 1) = 1', (h_fac, h_grp)).fetchall()]
            tg_msg = f'✏️ <b>ОБНОВЛЁН ТЕКСТ ДЗ (из VK)</b>\n<blockquote>🎓 {esc(h_grp)} • Дедлайн: {hrow[0]}</blockquote>\n📘 <b>{esc(hrow[1])}</b>\n📝 {esc(raw)}'
            for u_id in tg_users:
                enqueue_message(u_id, tg_msg, parse_mode='HTML')
            for g_cid in get_bound_group_chats(h_fac, h_grp):
                enqueue_message(g_cid, tg_msg, parse_mode='HTML')
            notify_vk_group_users(h_fac, h_grp, f'✏️ ОБНОВЛЁН ТЕКСТ ДЗ\n🎓 {h_grp} • Дедлайн: {hrow[0]}\n📘 {hrow[1]}\n📝 {raw}', exclude_vk_id=user_id)
            send_vk_msg(vk, peer_id, '✅ Текст ДЗ обновлён! Уведомления отправлены в TG и VK.', keyboard=_user_main_kb(user))
            return

        if st == 'st_await_sess_exam' and user['is_starosta']:
            step = st_pl.get('step', 'subject')
            if step == 'subject':
                if not raw:
                    send_vk_msg(vk, peer_id, '⚠️ Введи название предмета (или «Отмена»):')
                    return
                st_next = dict(st_pl, subj=raw, step='date')
                upsert_vk_user(user_id, state='st_await_sess_exam', payload=st_next)
                today = now_local()
                d1 = (today + timedelta(days=1)).strftime('%d.%m.%Y')
                d2 = (today + timedelta(days=2)).strftime('%d.%m.%Y')
                d7 = (today + timedelta(days=7)).strftime('%d.%m.%Y')
                kb = VkKeyboard(inline=True)
                kb.add_button(f'Завтра ({d1[:5]})', color=VkKeyboardColor.PRIMARY, payload={'act': 'vk_sess_dt', 'd': d1})
                kb.add_button(f'Послезавтра ({d2[:5]})', color=VkKeyboardColor.PRIMARY, payload={'act': 'vk_sess_dt', 'd': d2})
                kb.add_line()
                kb.add_button(f'Через неделю ({d7[:5]})', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_sess_dt', 'd': d7})
                send_vk_msg(vk, peer_id, f'📘 Предмет: {raw}\nШаг 3/5: Выбери дату или напиши вручную (например, 25.12):', keyboard=kb.get_keyboard())
                return
            if step == 'date':
                import admin_replacements
                parsed_d = admin_replacements._parse_flexible_session_date(raw)
                if not parsed_d:
                    send_vk_msg(vk, peer_id, '⚠️ Неверный формат даты. Напиши ДД.ММ или ДД.ММ.ГГГГ (например, 25.12):')
                    return
                st_next = dict(st_pl, date=parsed_d, step='time')
                upsert_vk_user(user_id, state='st_await_sess_exam', payload=st_next)
                kb = VkKeyboard(inline=True)
                kb.add_button('08:00', color=VkKeyboardColor.PRIMARY, payload={'act': 'vk_sess_tm', 'tm': '08:00'})
                kb.add_button('09:00', color=VkKeyboardColor.PRIMARY, payload={'act': 'vk_sess_tm', 'tm': '09:00'})
                kb.add_button('10:00', color=VkKeyboardColor.PRIMARY, payload={'act': 'vk_sess_tm', 'tm': '10:00'})
                kb.add_line()
                kb.add_button('14:00', color=VkKeyboardColor.PRIMARY, payload={'act': 'vk_sess_tm', 'tm': '14:00'})
                kb.add_button('⏭ Пропустить', color=VkKeyboardColor.SECONDARY, payload={'act': 'vk_sess_tm', 'tm': ''})
                send_vk_msg(vk, peer_id, f'📅 Дата: {parsed_d}\nШаг 4/5: Выбери время или напиши вручную:', keyboard=kb.get_keyboard())
                return
            if step == 'time':
                if raw.lower() in ('-', '—', 'пропустить', 'нет'):
                    t_val = ''
                else:
                    norm_t = normalize_hhmm_time(raw)
                    if not norm_t:
                        send_vk_msg(vk, peer_id, '⚠️ Не понял время. Напиши в формате ЧЧ:ММ (например, 09:30) или «-» чтобы пропустить:')
                        return
                    t_val = norm_t
                st_next = dict(st_pl, time=t_val, step='extra')
                upsert_vk_user(user_id, state='st_await_sess_exam', payload=st_next)
                kb = VkKeyboard(inline=True)
                kb.add_button('⏭ Пропустить и сохранить', color=VkKeyboardColor.POSITIVE, payload={'act': 'vk_sess_save'})
                send_vk_msg(vk, peer_id, 'Шаг 5/5: Напиши аудиторию и/или преподавателя (например: ауд. 206, Иванов И.И.) или нажми «Пропустить и сохранить»:', keyboard=kb.get_keyboard())
                return
            if step == 'extra':
                upsert_vk_user(user_id, state='', payload={})
                room, teacher = '', ''
                if raw.lower() not in ('-', '—', 'пропустить', 'нет'):
                    room, teacher = ([x.strip() for x in raw.split(',', 1)] if ',' in raw else (raw, ''))
                m_grp = st_pl.get('grp') or group_name
                m_fac = st_pl.get('fac') or fac_code
                ex_date = st_pl.get('date', '')
                ex_time = st_pl.get('time', '')
                subj = st_pl.get('subj', '')
                ex_type = st_pl.get('type', 'Экзамен')
                with db_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute(
                        'INSERT INTO session_exams (faculty, group_name, exam_date, exam_time, subject_name, exam_type, teacher, room, added_by, created_at) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (m_fac, m_grp, ex_date, ex_time, subj, ex_type, teacher, room, -abs(int(user_id)), now_local().strftime('%d.%m.%Y %H:%M')),
                    )
                    tg_users = [r[0] for r in cursor.execute('SELECT user_id FROM users WHERE (faculty = ? OR faculty IS NULL OR faculty = "") AND group_name = ? AND notify_updates = 1 AND COALESCE(is_blocked, 0) = 0 AND COALESCE(notify_session, 1) = 1', (m_fac, m_grp)).fetchall()]
                tg_msg = f'🎓 <b>СЕССИЯ: ДОБАВЛЕН {esc(ex_type.upper())} (из VK)</b>\n<blockquote>📚 {esc(m_grp)} • {ex_date} {esc(ex_time)}</blockquote>\n📘 <b>{esc(subj)}</b>'
                for u_id in tg_users:
                    enqueue_message(u_id, tg_msg, parse_mode='HTML')
                for g_cid in get_bound_group_chats(m_fac, m_grp):
                    enqueue_message(g_cid, tg_msg, parse_mode='HTML')
                notify_vk_group_users(m_fac, m_grp, f'🎓 СЕССИЯ: ДОБАВЛЕН {ex_type.upper()}\n📚 {m_grp} • {ex_date} {ex_time}\n📘 {subj}', exclude_vk_id=user_id)
                send_vk_msg(vk, peer_id, '✅ Запись сессии сохранена и разослана в TG и VK!', keyboard=_user_main_kb(user))
                return

        if st == 'awaiting_slot_pick':
            upsert_vk_user(user_id, state='', payload={})
            if not raw.isdigit():
                send_vk_msg(vk, peer_id, '⚠️ Нужно ввести номер вопроса числом.', keyboard=_user_main_kb(user))
                return
            slot_num = int(raw)
            qid = int(st_pl['qid'])
            hwid = int(st_pl['hwid'])
            neg_uid = -abs(int(user_id))
            vk_label = f'{user["full_name"] or f"id{user_id}"} (VK)'
            with db_connection() as conn:
                cursor = conn.cursor()
                cursor.execute('SELECT max_slots, is_open, group_name FROM queues WHERE id = ?', (qid,))
                q_info = cursor.fetchone()
                if not q_info or q_info[1] != 1 or not (1 <= slot_num <= q_info[0]):
                    send_vk_msg(vk, peer_id, '⚠️ Некорректный номер вопроса или очередь закрыта.')
                    return
                if q_info[2] and q_info[2] != group_name:
                    send_vk_msg(vk, peer_id, '⛔ Занимать вопросы могут только студенты этой группы!', keyboard=_user_main_kb(user))
                    return
                try:
                    cursor.execute(
                        'INSERT INTO queue_slots (queue_id, slot_num, user_id, user_label, joined_at) VALUES (?, ?, ?, ?, ?)',
                        (qid, slot_num, neg_uid, vk_label, now_local().strftime('%d.%m.%Y %H:%M')),
                    )
                    send_vk_msg(vk, peer_id, f'✅ Вопрос №{slot_num} закреплён за тобой ({vk_label})!')
                except sqlite3.IntegrityError:
                    send_vk_msg(vk, peer_id, f'⚠️ Вопрос №{slot_num} уже занят!')
            send_hw_card(vk, peer_id, user_id, hwid)
            return

        if st == 'awaiting_bug':
            _, bug_photos, bug_doc, bug_doc_name = _extract_vk_msg_attachments(attachments)
            if not raw and not bug_photos and not bug_doc:
                send_vk_msg(vk, peer_id, '⚠️ Опиши ошибку текстом или прикрепи скриншот (или напиши «Отмена»):')
                return
            upsert_vk_user(user_id, state='', payload={})
            body_html = esc(raw) if raw else '<i>(скриншот/вложение без текста)</i>'
            report_html = (
                f'📩 <b>СООБЩЕНИЕ ОБ ОШИБКЕ (VK)</b>\n'
                f'<blockquote>👤 <b>От:</b> {esc(user["full_name"])} (<a href="https://vk.com/id{user_id}">vk.com/id{user_id}</a>)\n'
                f'🎓 <b>Группа:</b> [{esc(get_faculty_short(fac_code))}] {esc(group_name)} ({course} курс)</blockquote>\n\n'
                f'{body_html}'
            )
            with db_connection() as conn:
                cursor = conn.cursor()
                cursor.execute('SELECT user_id FROM users WHERE LOWER(username) = ?', (ADMIN_USERNAME.lower(),))
                for (adm_id,) in cursor.fetchall():
                    if bug_photos or bug_doc:
                        enqueue_hw_media(adm_id, bug_photos, report_html, doc_file_id=bug_doc, doc_file_name=bug_doc_name)
                    else:
                        enqueue_message(adm_id, report_html, parse_mode='HTML')
            send_vk_msg(vk, peer_id, '✅ Спасибо! Сообщение об ошибке отправлено администратору.', keyboard=_user_main_kb(user))
            return

        if st == 'st_await_repl_text' and user['is_starosta']:
            if not raw:
                send_vk_msg(vk, peer_id, '⚠️ Введи текст замены (предмет, аудитория, преподаватель) или напиши «Отмена»:')
                return
            upsert_vk_user(user_id, state='', payload={})
            d_str = st_pl['d']
            t_slot = NUM_TO_TIME_SLOT.get(int(st_pl['p']), '')
            m_grp = user['managed_group'] or group_name
            _, m_fac = find_course_and_faculty_by_group(m_grp)
            m_fac = m_fac or infer_faculty_by_group(m_grp) or fac_code
            with db_connection() as conn:
                cursor = conn.cursor()
                cursor.execute('DELETE FROM cancelled_lessons WHERE (faculty = ? OR faculty = "") AND group_name = ? AND target_date = ? AND time_slot = ?', (m_fac, m_grp, d_str, t_slot))
                cursor.execute('DELETE FROM replacements WHERE (faculty = ? OR faculty = "") AND group_name = ? AND target_date = ? AND time_slot = ?', (m_fac, m_grp, d_str, t_slot))
                cursor.execute(
                    'INSERT INTO replacements (faculty, group_name, target_date, time_slot, subject_info, added_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)',
                    (m_fac, m_grp, d_str, t_slot, raw, -abs(int(user_id)), now_local().strftime('%d.%m.%Y %H:%M')),
                )
                cursor.execute('SELECT user_id FROM users WHERE (faculty = ? OR faculty IS NULL OR faculty = "") AND group_name = ? AND notify_updates = 1 AND COALESCE(is_blocked, 0) = 0 AND COALESCE(notify_repl, 1) = 1', (m_fac, m_grp))
                tg_users = [r[0] for r in cursor.fetchall()]

            tg_msg = f'⚡ <b>НОВАЯ ЗАМЕНА (из VK)</b>\n<blockquote>🎓 {esc(m_grp)} • {d_str}</blockquote>\n🔄 {tg_format_pair_prefix(t_slot)}\n👉 <b>{esc(raw)}</b>'
            for u_id in tg_users:
                enqueue_message(u_id, tg_msg, parse_mode='HTML')
            for g_cid in get_bound_group_chats(m_fac, m_grp):
                enqueue_message(g_cid, tg_msg, parse_mode='HTML')
            notify_vk_group_users(m_fac, m_grp, f'⚡ НОВАЯ ЗАМЕНА!\n🎓 {m_grp} • {d_str}\n🔄 {format_pair_prefix(t_slot)}\n👉 {raw}', exclude_vk_id=user_id)
            send_vk_msg(vk, peer_id, '✅ Замена сохранена! Уведомления отправлены в TG и VK.', keyboard=_user_main_kb(user))
            return

        if st == 'st_await_hw_subj':
            if not raw:
                send_vk_msg(vk, peer_id, '⚠️ Введи название предмета текстом (или напиши «Отмена»):')
                return
            _ask_vk_hw_content(vk, peer_id, user_id, group_name, st_pl['d'], raw)
            return

        if st == 'st_await_hw_text':
            vk_att_str, tg_photo_urls, tg_doc_url, tg_doc_name = _extract_vk_msg_attachments(attachments)
            if not raw and not vk_att_str:
                send_vk_msg(vk, peer_id, '⚠️ Отправь текст задания или прикрепи фото/документ (или напиши «Отмена»):')
                return
            next_pl = {
                'd': st_pl['d'],
                'subj': st_pl['subj'],
                'text': raw,
                'vk_att': vk_att_str,
                'tg_photos': tg_photo_urls,
                'tg_doc': tg_doc_url,
                'tg_doc_name': tg_doc_name,
                'slot_lists': [],
            }
            _prompt_vk_hw_slot_step(vk, peer_id, user_id, next_pl, fac_code, group_name)
            return

        if st == 'st_await_hw_slot_name':
            if not raw:
                send_vk_msg(vk, peer_id, '⚠️ Введи название списка (до 25 символов) или «Отмена»:')
                return
            st_cur = dict(st_pl)
            st_cur['cur_list_name'] = short_text(raw, 25)
            upsert_vk_user(user_id, state='st_await_hw_slots', payload=st_cur)
            send_vk_msg(vk, peer_id, f'📌 {st_cur["cur_list_name"]} — введи количество слотов (1–60):')
            return

        if st == 'st_await_hw_slots':
            if not raw.isdigit() or not (1 <= int(raw) <= 60):
                send_vk_msg(vk, peer_id, '⚠️ Введи целое число от 1 до 60 (или «Отмена»):')
                return
            cnt = int(raw)
            st_cur = dict(st_pl)
            slot_lists = list(st_cur.get('slot_lists') or [])
            list_name = st_cur.pop('cur_list_name', 'Вопросы')
            slot_lists.append({'name': list_name, 'count': cnt})
            st_cur['slot_lists'] = slot_lists

            if len(slot_lists) >= 2 or not st_cur.get('extra_lists'):
                _finalize_vk_hw(vk, peer_id, user_id, user, st_cur)
                return

            upsert_vk_user(user_id, state='st_await_hw_slots_choice', payload=st_cur)
            kb = VkKeyboard(inline=True)
            kb.add_button('🚀 Опубликовать ДЗ', color=VkKeyboardColor.POSITIVE, payload={'act': 'hw_lpub'})
            kb.add_line()
            kb.add_button('➕ Добавить 2-й список', color=VkKeyboardColor.SECONDARY, payload={'act': 'hw_lcustom'})
            send_vk_msg(
                vk,
                peer_id,
                f'✅ Список 1: {list_name} ({cnt} шт.)\n\nОпубликовать сейчас или добавить второй список?',
                keyboard=kb.get_keyboard(),
            )
            return

    # --- КНОПКИ ГЛАВНОГО МЕНЮ ---
    if raw == '📅 Сегодня' or low == 'сегодня':
        log_stat_event('vk_today')
        text_day = get_day_schedule_plain(now_local(), fac_code, course, group_name)
        is_chill = any(k in text_day for k in ('свернулся калачиком', 'пар на этот день нет', 'внезапный выходной'))
        art_key = core.pick_schedule_mascot_art(now_local(), course, group_name, faculty_code=fac_code, is_chill=is_chill)
        send_vk_mascot_art(vk, peer_id, art_key, text_day, keyboard=build_day_nav_kb(0, group_name, fac_code))
    elif raw == '⏭ Завтра' or low == 'завтра':
        log_stat_event('vk_tomorrow')
        text_day = get_day_schedule_plain(now_local() + timedelta(days=1), fac_code, course, group_name)
        is_chill = any(k in text_day for k in ('свернулся калачиком', 'пар на этот день нет', 'внезапный выходной'))
        tom_dt = now_local() + timedelta(days=1)
        art_key = core.pick_schedule_mascot_art(tom_dt, course, group_name, faculty_code=fac_code, is_chill=is_chill)
        send_vk_mascot_art(vk, peer_id, art_key, text_day, keyboard=build_day_nav_kb(1, group_name, fac_code))
    elif raw == '🗓 Неделя' or low == 'неделя':
        log_stat_event('vk_week')
        send_vk_mascot_art(vk, peer_id, 'marten_week', get_week_schedule_plain(now_local(), fac_code, course, group_name), keyboard=build_week_nav_kb(0))
    elif raw == '📚 Домашка' or low in ('дз', 'домашка'):
        log_stat_event('vk_homework')
        send_hw_menu(vk, peer_id, user)
    elif raw == '📊 Учёба' or low in ('учёба', 'учеба', '/study'):
        log_stat_event('vk_study')
        send_vk_study_hub(vk, peer_id, user_id, user)
    elif raw == '🎓 Сессия' or low == 'сессия':
        log_stat_event('vk_session')
        send_vk_session_view(vk, peer_id, user)
    elif raw == '🔍 Поиск' or low == 'поиск':
        log_stat_event('vk_search')
        kb = VkKeyboard(inline=True)
        kb.add_button('👨‍🏫 Где преподаватель?', color=VkKeyboardColor.PRIMARY, payload={'act': 'srch_t'})
        kb.add_line()
        kb.add_button('🚪 Свободные аудитории', color=VkKeyboardColor.PRIMARY, payload={'act': 'srch_r'})
        send_vk_mascot_art(
            vk,
            peer_id,
            'marten_search',
            '🐾 ПОИСК ПО ИНСТИТУТУ\n\nЯша поможет быстро найти:\n'
            '• Где преподаватель? — по группе, факультету или всему институту.\n'
            '• Свободные аудитории — пустые кабинеты на нужный день и пару.',
            keyboard=kb.get_keyboard(),
        )
    elif raw == '⚙️ Настройки' or low == 'настройки':
        send_settings_menu(vk, peer_id, user)
    elif raw == '🛠 Староста' or low == 'староста':
        send_starosta_menu(vk, peer_id, user)
    else:
        send_vk_msg(vk, peer_id, '👇 Используй кнопки меню ниже:', keyboard=_user_main_kb(user))


def run_vk_bot():
    global _VK_API, _VK_SESSION
    if not VK_TOKEN or VK_TOKEN == 'YOUR_VK_COMMUNITY_TOKEN_HERE' or VK_GROUP_ID == 0:
        raise RuntimeError('Укажи переменные окружения VK_TOKEN и VK_GROUP_ID!')
    _VK_SESSION = vk_api.VkApi(token=VK_TOKEN)
    _VK_API = _VK_SESSION.get_api()
    core.VK_SEND_HOOK = enqueue_vk_msg
    core.VK_NOTIFY_GROUP_HOOK = notify_vk_group_users
    core.VK_QUEUE_SIZE_HOOK = _VK_SEND_QUEUE.qsize
    longpoll = VkBotLongPoll(_VK_SESSION, VK_GROUP_ID)
    executor = ThreadPoolExecutor(max_workers=8)
    print('VK-бот СИ УУНиТ (полноценный) запущен и синхронизирован с Telegram!')
    while True:
        try:
            for event in longpoll.listen():
                if event.type == VkBotEventType.MESSAGE_NEW and event.from_user:
                    msg = event.obj.message
                    executor.submit(
                        handle_message,
                        _VK_API,
                        msg['from_id'],
                        msg['peer_id'],
                        msg.get('text', ''),
                        msg.get('payload'),
                        msg.get('attachments'),
                    )
        except Exception as e:
            print(f'Сбой VK LongPoll, перезапуск через 5 сек: {e}')
            time.sleep(5)


if __name__ == '__main__':
    run_vk_bot()