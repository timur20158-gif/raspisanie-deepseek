from datetime import timedelta
import io
import json
import os
import threading
import time
from apscheduler.schedulers.background import BackgroundScheduler
from telebot.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    WebAppInfo,
)

import core
from core import (
    ADMIN_USERNAME,
    FACULTIES_META,
    STATE_TTL_SECONDS,
    TOKEN,
    bot,
    build_course_keyboard,
    build_faculty_keyboard,
    can_manage_hw,
    cleanup_old_db_records,
    cleanup_stale_states,
    clear_user_state,
    db_connection,
    enqueue_hw_media,
    enqueue_message,
    esc,
    get_faculty_full,
    get_faculty_short,
    get_current_week_and_day,
    get_main_keyboard,
    get_pending_docx_import,
    get_role_label,
    get_group_chat_binding,
    get_user_data,
    get_user_mailing_prefs,
    get_user_state,
    infer_faculty_by_group,
    init_db,
    invalidate_user_cache,
    is_admin_user,
    is_group_valid,
    is_session_mode_enabled,
    is_user_starosta,
    log_stat_event,
    now_local,
    parse_photo_ids,
    safe_edit_message_text,
    send_db_backup,
    send_long_html_message,
    pick_schedule_mascot_art,
    send_mascot_art,
    set_user_state,
    split_long_html_message,
    start_onboarding,
    sync_admin_personal_commands,
    sync_username,
    update_html_view,
)

# Импортируем модули с хендлерами ДО регистрации fsm_message_router,
# чтобы команды (/start и др.) и кнопки меню имели приоритет над FSM, как в оригинале.
import admin_replacements  # noqa: F401
import homework  # noqa: F401
import schedule_search  # noqa: F401
import study_tools  # noqa: F401

from admin_replacements import (
    build_session_view,
    check_academic_year_rollover,
    open_session_menu,
    open_special_menu,
    process_admin_reply_input,
    process_session_exam_input,
    process_broadcast_content,
    process_docx_custom_start_date,
    process_full_reset_confirm,
    process_manual_date_for_action,
    process_replacement_subject,
    process_scheduled_broadcasts,
    show_active_changes,
    start_add_replacement,
    start_delete_pair,
)
from homework import (
    open_homework_menu,
    open_hw_archive,
    process_hw_archive_search,
    process_hw_content,
    process_hw_edit_text,
    process_hw_manual_subject,
    process_hw_queue_count_input,
    process_hw_slot_name_input,
    send_homeworks_for_date_view,
    send_homeworks_for_period,
    send_hw_items,
    start_add_homework,
)
from schedule_search import (
    build_schedule_ics_bytes,
    get_day_lessons_for_date,
    get_homeworks_for_date,
    get_next_pair_status_text,
    get_pagination_keyboard,
    get_schedule_text,
    open_search_menu,
    process_teacher_search,
    send_today_dashboard,
    send_week_schedule_message,
)


def _get_mailing_summary(user_id):
    sub_m, sub_e = get_user_mailing_prefs(user_id)
    if sub_m and sub_e:
        short = 'утро и вечер'
        full = 'утро (07:00) и вечер (18:00)'
    elif sub_m:
        short = 'только утро'
        full = 'только утро (07:00)'
    elif sub_e:
        short = 'только вечер'
        full = 'только вечер (18:00)'
    else:
        short = 'выключена'
        full = 'выключена'
    return sub_m, sub_e, short, full


def _get_push_summary(user_id):
    notify_updates, n_repl, n_hw, n_sess = core.get_user_notify_prefs(user_id)
    active = []
    if n_repl:
        active.append('замены')
    if n_hw:
        active.append('ДЗ')
    if n_sess:
        active.append('сессия')
    if notify_updates:
        if not active:
            short = 'включены, но все категории выключены'
        else:
            short = 'вкл: ' + ', '.join(active)
    else:
        short = 'выключены'
    return notify_updates, n_repl, n_hw, n_sess, short, active


def open_settings_menu(chat_id, user_obj, message_id=None):
    user = get_user_data(user_obj.id)
    if not user or not is_group_valid(user[7], user[0], user[1]):
        bot.send_message(
            chat_id,
            '👇 Сначала выбери свой <b>факультет</b>:',
            reply_markup=build_faculty_keyboard(),
            parse_mode='HTML',
        )
        return

    course, group_name, _subscribed, is_st, _is_hw, _notify_updates, managed_group, fac_code = user
    fac_short = get_faculty_short(fac_code)
    role_text = get_role_label(user_obj)
    sub_m, sub_e, mail_short, _mail_full = _get_mailing_summary(user_obj.id)
    _nm, _nr, _nh, _ns, push_short, _active = _get_push_summary(user_obj.id)

    managed_line = ''
    if is_st == 1 and not is_admin_user(user_obj) and managed_group:
        managed_line = f'\n🛡 <b>Управляемая группа:</b> {esc(managed_group)}'

    text = (
        '⚙️ <b>НАСТРОЙКИ И ПРОФИЛЬ</b>\n\n'
        f'<blockquote>🏛 <b>Факультет:</b> {esc(fac_short)} ({esc(get_faculty_full(fac_code))})\n'
        f'🎓 <b>Курс:</b> {course}\n'
        f'📚 <b>Группа просмотра:</b> {esc(group_name)}'
        f'{managed_line}\n'
        f'👤 <b>Статус:</b> {role_text}\n'
        f'🔔 <b>Пуши:</b> {push_short}\n'
        f'🗓 <b>Рассылка:</b> {mail_short}</blockquote>\n\n'
        '<i>Выбери раздел настроек:</i>'
    )

    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(InlineKeyboardButton('🔔 Уведомления и рассылки', callback_data='settings_notifications_menu'))
    markup.add(InlineKeyboardButton('📲 Календарь и экспорт', callback_data='settings_calendar_menu'))
    _webapp_url = core.get_webapp_url()
    if _webapp_url and _webapp_url.startswith('https://'):
        markup.add(InlineKeyboardButton('📱 Открыть Mini App', web_app=WebAppInfo(url=_webapp_url)))
    markup.add(
        InlineKeyboardButton('🏛 Сменить факультет / группу', callback_data='settings_change_group'),
        InlineKeyboardButton('❓ Как пользоваться ботом', callback_data='help_menu'),
        InlineKeyboardButton('📩 Сообщить об ошибке', callback_data='settings_report_bug'),
        InlineKeyboardButton('🔄 Обновить главное меню', callback_data='settings_restart'),
    )

    if message_id:
        safe_edit_message_text(text, chat_id, message_id, reply_markup=markup, parse_mode='HTML')
        return
    send_mascot_art(chat_id, 'marten_settings', text, reply_markup=markup)


def _open_notify_settings_menu(chat_id, user_obj, message_id=None, call_message=None):
    user = get_user_data(user_obj.id)
    if not user:
        return
    notify_updates, n_repl, n_hw, n_sess, _push_short, _active = _get_push_summary(user_obj.id)
    sub_m, sub_e, _mail_short, _mail_full = _get_mailing_summary(user_obj.id)

    text = (
        '🔔 <b>УВЕДОМЛЕНИЯ И РАССЫЛКИ</b>\n\n'
        '<blockquote>'
        f"⚡ <b>Пуши о событиях:</b> {'включены' if notify_updates else 'выключены'}\n"
        f"• 🔄 Замены и отмены: {'вкл.' if n_repl else 'выкл.'}\n"
        f"• 📚 Новые ДЗ: {'вкл.' if n_hw else 'выкл.'}\n"
        f"• 🎓 Сессия: {'вкл.' if n_sess else 'выкл.'}\n"
        f"☀️ <b>Утренняя рассылка (07:00):</b> {'вкл.' if sub_m else 'выкл.'}\n"
        f"🌙 <b>Вечерняя рассылка (18:00):</b> {'вкл.' if sub_e else 'выкл.'}"
        '</blockquote>\n\n'
        '<i>Пуши приходят сразу при изменениях. Рассылка приходит по расписанию и включает ДЗ.</i>'
    )
    if not notify_updates:
        text += '\n\n<i>ℹ️ Общий тумблер пушей выключен — уведомления о событиях сейчас не приходят.</i>'

    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(
        InlineKeyboardButton(
            f"🔔 Пуши о событиях: {'ВКЛ' if notify_updates else 'ВЫКЛ'}",
            callback_data='settings_toggle_notify',
        ),
        InlineKeyboardButton(f"🔄 Замены и отмены: {'ВКЛ' if n_repl else 'ВЫКЛ'}", callback_data='settings_toggle_notify_repl'),
        InlineKeyboardButton(f"📚 Новые ДЗ: {'ВКЛ' if n_hw else 'ВЫКЛ'}", callback_data='settings_toggle_notify_hw'),
        InlineKeyboardButton(f"🎓 Сессия: {'ВКЛ' if n_sess else 'ВЫКЛ'}", callback_data='settings_toggle_notify_session'),
        InlineKeyboardButton(
            f"☀️ Утренняя рассылка (07:00): {'ВКЛ' if sub_m else 'ВЫКЛ'}",
            callback_data='settings_toggle_sub_morning',
        ),
        InlineKeyboardButton(
            f"🌙 Вечерняя рассылка (18:00): {'ВКЛ' if sub_e else 'ВЫКЛ'}",
            callback_data='settings_toggle_sub_evening',
        ),
        InlineKeyboardButton('🔙 Назад в настройки', callback_data='settings_back_main'),
    )
    if call_message is not None:
        update_html_view(call_message, text, markup)
    elif message_id:
        safe_edit_message_text(text, chat_id, message_id, reply_markup=markup, parse_mode='HTML')
    else:
        send_mascot_art(chat_id, 'marten_settings', text, reply_markup=markup)


def _open_calendar_menu(chat_id, user_obj, message_id=None, call_message=None):
    text = (
        '📲 <b>КАЛЕНДАРЬ И ЭКСПОРТ</b>\n\n'
        '<blockquote>Добавляй расписание и важные даты в Google / Apple Календарь — '
        'бот пришлёт готовый файл <code>.ics</code>.</blockquote>\n\n'
        '• <b>Расписание пар</b> — ближайшие 14 дней с заменами и ДЗ, напоминание за 15 минут.\n'
        '• <b>Дедлайны и сессия</b> — ДЗ, экзамены, зачёты и консультации, напоминание за сутки.'
    )
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(
        InlineKeyboardButton('📅 Расписание пар на 14 дней (.ics)', callback_data='settings_export_ics'),
        InlineKeyboardButton('⏳ Дедлайны и сессия (.ics)', callback_data='settings_export_deadlines_ics'),
    )
    _webapp_url = core.get_webapp_url()
    if _webapp_url and _webapp_url.startswith('https://'):
        markup.add(InlineKeyboardButton('📱 Открыть Mini App', web_app=WebAppInfo(url=_webapp_url)))
    markup.add(InlineKeyboardButton('🔙 Назад в настройки', callback_data='settings_back_main'))
    if call_message is not None:
        update_html_view(call_message, text, markup)
    elif message_id:
        safe_edit_message_text(text, chat_id, message_id, reply_markup=markup, parse_mode='HTML')
    else:
        bot.send_message(chat_id, text, reply_markup=markup, parse_mode='HTML')


HELP_TOPICS = {
    'schedule': (
        '📅 <b>РАСПИСАНИЕ</b>\n\n'
        '<blockquote>• <b>Сегодня</b> — мини-дашборд: текущая или следующая пара, замены, '
        'ближайшее ДЗ и количество пар на день.\n'
        '• <b>Весь день</b> — полное расписание с преподавателями, аудиториями и ДЗ.\n'
        '• <b>Завтра</b> и <b>Неделя</b> — расписание на будущие дни.\n'
        '• 🔄 <b>Замены и отмены</b> выделяются прямо в тексте.</blockquote>'
    ),
    'hw': (
        '📚 <b>ДОМАШКА И АРХИВ</b>\n\n'
        '<blockquote>• В «📚 Домашка» смотри задания на сегодня, завтра, неделю или все сразу.\n'
        '• Под каждым заданием есть кнопка <b>«✅ Сделал»</b> — отметка личная, одногруппники её не видят.\n'
        '• <b>«🗑 Архив ДЗ»</b> — прошедшие и сданные задания. Там есть поиск по предмету, '
        'преподавателю, дате и файлу, фильтр вложений и сортировка.\n'
        '• Староста и админ могут добавлять, редактировать и переносить дедлайн ДЗ.</blockquote>'
    ),
    'session': (
        '🎓 <b>СЕССИЯ</b>\n\n'
        '<blockquote>• Экран сессии показывает экзамены, зачёты и консультации с обратным отсчётом.\n'
        '• <b>«📲 В календарь (.ics)»</b> — добавить события сессии в Google / Apple Календарь.\n'
        '• Староста и админ видят кнопку <b>«🗂 Управление сессией»</b>: там отдельные вкладки '
        'экзаменов/зачётов и консультаций, добавление и безопасное удаление с подтверждением.</blockquote>'
    ),
    'attendance': (
        '🎯 <b>ПОСЕЩАЕМОСТЬ</b>\n\n'
        '<blockquote>• Все прошедшие пары по умолчанию считаются посещёнными — отмечай только пропуски '
        'или уважительные причины.\n'
        '• В карточке предмета видно процент, сколько пар можно пропустить до цели и сколько нужно посетить.\n'
        '• Цель по умолчанию — 70%, её можно изменить кнопкой «🎯 Изменить цель».\n'
        '• <b>«📥 Экспорт в CSV»</b> — выгрузить таблицу посещаемости для Excel.</blockquote>'
    ),
    'settings': (
        '⚙️ <b>НАСТРОЙКИ И УВЕДОМЛЕНИЯ</b>\n\n'
        '<blockquote>• <b>🔔 Уведомления и рассылки</b> — отдельные тумблеры для замен, новых ДЗ, сессии, '
        'утренней (07:00) и вечерней (18:00) рассылки.\n'
        '• <b>📲 Календарь и экспорт</b> — расписание на 14 дней и дедлайны в формате .ics.\n'
        '• <b>🏛 Сменить факультет / группу</b> — если перешёл на другой курс или направление.\n'
        '• Mini App — визуальная неделя, сессия, архив и посещаемость в одном окне (если подключён).</blockquote>'
    ),
    'commands': (
        '⌨️ <b>БЫСТРЫЕ КОМАНДЫ</b>\n\n'
        '<blockquote>'
        '/next — текущая или следующая пара\n'
        '/today — дашборд «Сегодня»\n'
        '/tomorrow — расписание на завтра\n'
        '/week — расписание на неделю\n'
        '/hw — домашние задания\n'
        '/session — расписание сессии\n'
        '/study — посещаемость и архив ДЗ\n'
        '/archive — архив прошедших ДЗ\n'
        '/search — поиск преподавателя и свободных аудиторий\n'
        '/settings — настройки\n'
        '/cancel — отменить текущее действие\n'
        '</blockquote>'
    ),
}

HELP_TOPIC_BUTTONS = [
    ('schedule', '📅 Расписание'),
    ('hw', '📚 Домашка и архив'),
    ('session', '🎓 Сессия'),
    ('attendance', '🎯 Посещаемость'),
    ('settings', '⚙️ Настройки и уведомления'),
    ('commands', '⌨️ Команды бота'),
]


def open_help_menu(chat_id, user_obj, message_id=None, call_message=None):
    text = (
        '❓ <b>ЦЕНТР ПОМОЩИ</b>\n\n'
        '<blockquote>Коротко и по делу: выбери раздел, чтобы узнать, как им пользоваться.</blockquote>\n\n'
        '<i>В любой момент можно вернуться сюда из «⚙️ Настройки → ❓ Как пользоваться ботом».</i>'
    )
    markup = InlineKeyboardMarkup(row_width=2)
    btns = [
        InlineKeyboardButton(lbl, callback_data=f'help_topic_{key}')
        for key, lbl in HELP_TOPIC_BUTTONS
    ]
    for i in range(0, len(btns), 2):
        markup.row(*btns[i:i + 2])
    markup.row(InlineKeyboardButton('🔙 В настройки', callback_data='settings_back_main'))
    if call_message is not None:
        update_html_view(call_message, text, markup)
    elif message_id:
        safe_edit_message_text(text, chat_id, message_id, reply_markup=markup, parse_mode='HTML')
    else:
        bot.send_message(chat_id, text, reply_markup=markup, parse_mode='HTML')


def open_help_topic(chat_id, topic, message_id=None, call_message=None):
    text = HELP_TOPICS.get(topic) or HELP_TOPICS['commands']
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(InlineKeyboardButton('🔙 К разделам помощи', callback_data='help_menu'))
    if call_message is not None:
        update_html_view(call_message, text, markup)
    elif message_id:
        safe_edit_message_text(text, chat_id, message_id, reply_markup=markup, parse_mode='HTML')
    else:
        bot.send_message(chat_id, text, reply_markup=markup, parse_mode='HTML')


@bot.message_handler(commands=['start'], chat_types=['private'])
def cmd_start(message):
    sync_username(message.from_user)
    clear_user_state(message.chat.id)
    start_parts = (message.text or '').split(maxsplit=1)
    deep_arg = start_parts[1].strip() if len(start_parts) > 1 else ''
    admin_flag = is_admin_user(message.from_user)
    user = get_user_data(message.from_user.id)
    if user is None:
        if admin_flag:
            uname = (message.from_user.username or '').lower()
            with db_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    'INSERT OR IGNORE INTO users (user_id, faculty, course, group_name, subscribed, username, is_starosta, is_hw_manager, notify_updates, managed_group) '
                    'VALUES (?, "ЕМФ", 1, "", 0, ?, 1, 1, 0, "")',
                    (message.from_user.id, uname),
                )
            invalidate_user_cache(message.from_user.id)
            user = get_user_data(message.from_user.id)
        else:
            start_onboarding(message)
            return

    course, group_name, subscribed, _, _, notify_updates, managed_group, fac_code = user
    has_valid_group = is_group_valid(fac_code, course, group_name)
    if not has_valid_group and not admin_flag:
        start_onboarding(message)
        return
    starosta_flag = is_user_starosta(message.from_user)
    hw_flag = can_manage_hw(message.from_user)
    sub_m, sub_e = get_user_mailing_prefs(message.from_user.id)
    if sub_m and sub_e:
        sub_status = 'утро (07:00) и вечер (18:00)'
    elif sub_m:
        sub_status = 'только утро (07:00)'
    elif sub_e:
        sub_status = 'только вечер (18:00)'
    else:
        sub_status = 'выключена'
    notify_status = 'включены' if notify_updates else 'выключены'
    if admin_flag:
        role_text = '👑 Администратор'
    elif starosta_flag:
        role_text = '🌟 Староста'
    else:
        role_text = 'Студент'

    group_info_block = (
        f'🏛 <b>Факультет:</b> {esc(get_faculty_short(fac_code))} ({esc(get_faculty_full(fac_code))})\n'
        f'🎓 <b>Курс:</b> {course}\n'
        f'📚 <b>Направление:</b> {esc(group_name)}\n'
        if has_valid_group
        else '📚 <b>Направление:</b> <i>не выбрано (загрузи расписание в Спецвозможностях)</i>\n'
    )

    if deep_arg == 'hw_all' and has_valid_group:
        send_homeworks_for_period(message.chat.id, message.from_user, group_name, days_limit=None, faculty_code=fac_code)
        return

    if deep_arg.startswith('hw_item_') and has_valid_group:
        try:
            target_hw_id = int(deep_arg.replace('hw_item_', ''))
            eff_fac_s = fac_code or infer_faculty_by_group(group_name)
            with db_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    'SELECT id, target_date, subject_name, hw_text, photo_file_id, doc_file_id, doc_file_name, queue_id, added_by, annot_queue_id '
                    'FROM homeworks WHERE id = ? AND (faculty = ? OR faculty = "") AND group_name = ?',
                    (target_hw_id, eff_fac_s, group_name),
                )
                hw_single = cursor.fetchone()
            if hw_single:
                send_hw_items(
                    message.chat.id,
                    message.from_user,
                    [hw_single],
                    f'Вложения к ДЗ ({hw_single[1]})',
                    target_group_name=group_name,
                )
                return
        except Exception:
            pass

    send_mascot_art(
        message.chat.id,
        'marten_welcome',
        f'🐾 <b>С возвращением!</b> Яша на связи и готов к работе.\n\n'
        f'<blockquote>{group_info_block}'
        f'👤 <b>Статус:</b> {role_text}\n'
        f'🗓 <b>Авторассылка:</b> {sub_status}\n'
        f'🔔 <b>Уведомления (пары и ДЗ):</b> {notify_status}</blockquote>\n\n'
        f'👇 <i>Выбери нужное действие в меню ниже:</i>',
        reply_markup=get_main_keyboard(bool(subscribed), starosta_flag, hw_flag, session_mode=(is_session_mode_enabled(fac_code, group_name) if has_valid_group else False)),
    )


def _send_next_pair_view(chat_id, course, group_name, fac_code, viewer_user_id=None):
    log_stat_event('next')
    text, target_off = get_next_pair_status_text(
        course, group_name, faculty_code=fac_code, viewer_user_id=viewer_user_id
    )
    kb = InlineKeyboardMarkup(row_width=2)
    kb.row(
        InlineKeyboardButton('📅 Весь день' if target_off == 0 else '⏭ Весь тот день', callback_data=f'date_{target_off}'),
        InlineKeyboardButton('⏭ Завтра', callback_data='date_1'),
    )
    if viewer_user_id is not None:
        kb.row(InlineKeyboardButton('🚪 Свободные аудитории', callback_data='search_rooms'))
    send_long_html_message(chat_id, text, reply_markup=kb, parse_mode='HTML')


@bot.message_handler(
    commands=['next', 'today', 'tomorrow', 'week', 'hw', 'session', 'search', 'settings', 'study', 'archive', 'help', 'cancel'],
    chat_types=['private'],
)
def cmd_quick_actions(message):
    sync_username(message.from_user)
    cmd = (message.text or '').split()[0].split('@')[0].lower()
    if cmd == '/cancel':
        st_name, _ = get_user_state(message.from_user.id)
        clear_user_state(message.chat.id)
        if st_name:
            bot.send_message(message.chat.id, '❌ Текущее действие отменено.')
        else:
            bot.send_message(message.chat.id, 'ℹ️ Сейчас нет активных действий для отмены.')
        return

    if cmd == '/help':
        open_help_menu(message.chat.id, message.from_user)
        return

    clear_user_state(message.chat.id, keep_payload=True)
    if cmd == '/settings':
        open_settings_menu(message.chat.id, message.from_user)
        return
    if cmd == '/search':
        log_stat_event('search')
        open_search_menu(message.chat.id)
        return
    if cmd == '/hw':
        log_stat_event('homework')
        open_homework_menu(message)
        return
    if cmd == '/session':
        log_stat_event('session')
        open_session_menu(message)
        return

    user = get_user_data(message.from_user.id)
    if not user or not is_group_valid(user[7], user[0], user[1]):
        start_onboarding(message)
        return
    course, group_name, fac_code = user[0], user[1], user[7]

    if cmd == '/study':
        study_tools.open_study_hub(message.chat.id, message.from_user)
        return
    if cmd == '/archive':
        open_hw_archive(message.chat.id, message.from_user)
        return

    if cmd == '/next':
        _send_next_pair_view(message.chat.id, course, group_name, fac_code, viewer_user_id=message.from_user.id)
    elif cmd == '/today':
        log_stat_event('today')
        send_today_dashboard(
            message.chat.id, course, group_name, faculty_code=fac_code, viewer_user_id=message.from_user.id
        )
    elif cmd == '/tomorrow':
        log_stat_event('tomorrow')
        tomorrow_dt = now_local() + timedelta(days=1)
        text = get_schedule_text(tomorrow_dt, course, group_name, faculty_code=fac_code, viewer_user_id=message.from_user.id)
        is_chill = any(k in text for k in ('свернулся калачиком', 'пар на этот день нет', 'внезапный выходной'))
        art_key = pick_schedule_mascot_art(tomorrow_dt, course, group_name, faculty_code=fac_code, is_chill=is_chill)
        send_mascot_art(
            message.chat.id,
            art_key,
            text,
            reply_markup=get_pagination_keyboard(1, group_name, faculty_code=fac_code),
        )
    elif cmd == '/week':
        log_stat_event('week')
        send_week_schedule_message(message.chat.id, now_local(), course, group_name, week_offset=0, faculty_code=fac_code)


@bot.message_handler(
    chat_types=['private'],
    func=lambda msg: msg.text in [
        '📅 Сегодня',
        '⏭ Завтра',
        '🗓 Неделя',
        '📚 Домашка',
        '📊 Учёба',
        '🎓 Сессия',
        '🔍 Поиск',
        '⚙️ Настройки',
        '🛠 Спецвозможности',
        'Расписание на сегодня',
        '📅 Расписание на сегодня',
        'Расписание на неделю',
        '🗓 Расписание на неделю',
        '📚 Домашние задания',
        'Домашние задания',
        'Сменить группу',
        '⚙️ Сменить группу',
        '⚙️ Изменить группу',
        'Включить рассылку (07:00)',
        '🔔 Включить рассылку (07:00 и 18:00)',
        '🔔 Включить рассылку в 7:00',
        'Отключить утреннюю рассылку',
        '🔕 Отключить рассылку',
        'Перезапустить бота (/start)',
        '🔄 Перезапустить бота (/start)',
        '➕ Добавить замену',
        'Добавить замену',
        '🗑 Удалить пару',
        'Удалить пару',
        '📋 Активные замены/отмены',
        '📚 Добавить ДЗ',
    ]
)
def handle_menu(message):
    sync_username(message.from_user)
    clear_user_state(message.chat.id, keep_payload=True)

    user_id = message.from_user.id
    text_lower = message.text.lower()

    if message.text == '🎓 Сессия':
        log_stat_event('session')
        open_session_menu(message)
        return

    if message.text == '🔍 Поиск':
        log_stat_event('search')
        open_search_menu(message.chat.id)
        return

    if message.text == '⚙️ Настройки':
        open_settings_menu(message.chat.id, message.from_user)
        return

    if message.text == '🛠 Спецвозможности':
        open_special_menu(message.chat.id, message.from_user)
        return

    if 'Перезапустить бота' in message.text:
        cmd_start(message)
        return

    if 'Сменить группу' in message.text or 'Изменить группу' in message.text:
        start_onboarding(message)
        return

    if 'Добавить замену' in message.text:
        start_add_replacement(message)
        return

    if 'Удалить пару' in message.text:
        start_delete_pair(message)
        return

    if 'Активные замены/отмены' in message.text:
        show_active_changes(message)
        return

    if 'Добавить ДЗ' in message.text:
        start_add_homework(message)
        return

    if 'Домашние задания' in message.text or 'Домашка' in message.text:
        log_stat_event('homework')
        open_homework_menu(message)
        return

    user = get_user_data(user_id)
    if not user or not is_group_valid(user[7], user[0], user[1]):
        start_onboarding(message)
        return

    course, group_name, fac_code = user[0], user[1], user[7]

    if message.text == '📊 Учёба':
        study_tools.open_study_hub(message.chat.id, message.from_user)
        return

    if 'рассылку' in message.text:
        open_settings_menu(message.chat.id, message.from_user)
        return

    if 'сегодня' in text_lower:
        log_stat_event('today')
        send_today_dashboard(
            user_id, course, group_name, faculty_code=fac_code, viewer_user_id=user_id
        )
        return

    if 'завтра' in text_lower:
        log_stat_event('tomorrow')
        tomorrow_dt = now_local() + timedelta(days=1)
        text = get_schedule_text(tomorrow_dt, course, group_name, faculty_code=fac_code, viewer_user_id=user_id)
        is_chill = any(k in text for k in ('свернулся калачиком', 'пар на этот день нет', 'внезапный выходной'))
        art_key = pick_schedule_mascot_art(tomorrow_dt, course, group_name, faculty_code=fac_code, is_chill=is_chill)
        send_mascot_art(
            user_id,
            art_key,
            text,
            reply_markup=get_pagination_keyboard(1, group_name, faculty_code=fac_code),
        )
        return

    if 'недел' in text_lower:
        log_stat_event('week')
        send_week_schedule_message(
            user_id, now_local(), course, group_name, week_offset=0, faculty_code=fac_code
        )
        return


@bot.callback_query_handler(
    func=lambda call: call.data in ('cancel_action', 'back_to_faculties')
    or call.data.startswith(('sel_fac_', 'sel_course_', 'sel_group_', 'settings_', 'help_'))
)
def handle_onboarding_and_settings_callbacks(call):
    sync_username(call.from_user)
    user_id = call.from_user.id
    chat_id = call.message.chat.id
    msg_id = call.message.message_id
    data = call.data

    if data not in (
        'settings_toggle_notify', 'settings_toggle_sub', 'settings_toggle_sub_morning', 'settings_toggle_sub_evening',
        'settings_toggle_notify_repl', 'settings_toggle_notify_hw', 'settings_toggle_notify_session',
    ):
        try:
            bot.answer_callback_query(call.id)
        except Exception:
            pass

    if data == 'help_menu':
        open_help_menu(chat_id, call.from_user, call_message=call.message)
        return

    if data.startswith('help_topic_'):
        open_help_topic(chat_id, data.replace('help_topic_', ''), call_message=call.message)
        return

    if data == 'cancel_action':
        clear_user_state(user_id)
        try:
            safe_edit_message_text('❌ Действие отменено.', chat_id, msg_id)
        except Exception:
            pass
        return

    # --- ВЫБОР ФАКУЛЬТЕТА -> КУРСА -> НАПРАВЛЕНИЯ ---
    if data == 'back_to_faculties':
        clear_user_state(user_id)
        safe_edit_message_text(
            '🏛 <b>Выбор факультета</b>\n\n👇 Выбери свой <b>факультет</b>:',
            chat_id,
            msg_id,
            reply_markup=build_faculty_keyboard(),
            parse_mode='HTML',
        )
        return

    if data.startswith('sel_fac_'):
        fac_code = data.replace('sel_fac_', '')
        meta = FACULTIES_META.get(fac_code)
        if not meta:
            return
        courses = core.FACULTY_STRUCTURE.get(fac_code, {})
        has_any_groups = any(bool(grps) for grps in courses.values())

        if not has_any_groups:
            markup = InlineKeyboardMarkup(row_width=1)
            markup.add(InlineKeyboardButton('🔙 Выбрать другой факультет', callback_data='back_to_faculties'))
            try:
                bot.edit_message_text(
                    f'{meta["emoji"]} <b>{esc(meta["full"])} ({esc(meta["short"])})</b>\n\n'
                    f'⏳ <i>Расписание для этого факультета ещё не загружено и появится в ближайшее время!</i>\n'
                    f'Пока ты можешь выбрать другой факультет.',
                    chat_id,
                    msg_id,
                    reply_markup=markup,
                    parse_mode='HTML',
                )
            except Exception:
                pass
            return

        set_user_state(user_id, '', {'faculty': fac_code})
        safe_edit_message_text(
            f'{meta["emoji"]} Выбран факультет: <b>{esc(meta["full"])} ({esc(meta["short"])})</b>.\n\n'
            f'👇 Теперь выбери свой <b>курс</b>:',
            chat_id,
            msg_id,
            reply_markup=build_course_keyboard(fac_code),
            parse_mode='HTML',
        )
        return

    if data.startswith('sel_course_'):
        parts = data.replace('sel_course_', '').split('_')
        if len(parts) < 2 or not parts[1].isdigit():
            return
        fac_code = parts[0]
        course = int(parts[1])
        groups = core.FACULTY_STRUCTURE.get(fac_code, {}).get(course, [])
        if not groups:
            return

        markup = InlineKeyboardMarkup(row_width=1)
        for idx, g_name in enumerate(groups):
            markup.add(
                InlineKeyboardButton(f'📘 {g_name}', callback_data=f'sel_group_{fac_code}_{course}_{idx}')
            )
        markup.add(InlineKeyboardButton('🔙 Сменить курс', callback_data=f'sel_fac_{fac_code}'))

        set_user_state(user_id, '', {
            'faculty': fac_code,
            'course': course,
            'current_groups': groups,
        })
        safe_edit_message_text(
            f'🏛 <b>{esc(get_faculty_short(fac_code))}</b>  •  ✅ Выбран <b>{course} курс</b>.\n\n'
            f'👇 Теперь укажи своё <b>направление подготовки</b>:',
            chat_id,
            msg_id,
            reply_markup=markup,
            parse_mode='HTML',
        )
        return

    if data.startswith('sel_group_'):
        parts = data.replace('sel_group_', '').split('_')
        if len(parts) < 3 or not parts[1].isdigit() or not parts[2].isdigit():
            return
        fac_code = parts[0]
        course = int(parts[1])
        g_idx = int(parts[2])

        _, state = get_user_state(user_id)
        groups_list = state.get('current_groups') or core.FACULTY_STRUCTURE.get(fac_code, {}).get(course, [])
        if not groups_list or g_idx < 0 or g_idx >= len(groups_list):
            bot.send_message(
                chat_id,
                '⚠️ Список групп обновился. Пожалуйста, выбери факультет и группу заново:',
                reply_markup=build_faculty_keyboard(),
                parse_mode='HTML',
            )
            return
        group_name = groups_list[g_idx]
        clear_user_state(user_id)
        uname = (call.from_user.username or '').lower()
        is_admin = 1 if uname == ADMIN_USERNAME.lower() else 0

        with db_connection() as conn:
            cursor = conn.cursor()
            now_ts = time.time()
            cursor.execute(
                'SELECT subscribed, is_starosta, is_hw_manager, notify_updates, managed_group, '
                'COALESCE(sub_morning, subscribed, 0), COALESCE(sub_evening, subscribed, 0), '
                'COALESCE(created_at, 0) '
                'FROM users WHERE user_id = ?',
                (user_id,),
            )
            existing = cursor.fetchone()
            sub_val = existing[0] if existing else 0
            sub_m_val = existing[5] if existing else 0
            sub_e_val = existing[6] if existing else 0
            created_val = existing[7] if (existing and existing[7]) else now_ts
            starosta_val = 1 if (is_admin or (existing and existing[1] == 1)) else 0
            hw_val = 1 if (is_admin or (existing and existing[2] == 1)) else 0
            notify_val = existing[3] if existing else 0
            # Восстанавливаем managed_group старосте после ежегодного сброса курсов, но не даём перезаписать уже закреплённую группу
            if existing and existing[4]:
                managed_val = existing[4]
            elif starosta_val == 1 and not is_admin:
                managed_val = group_name
            else:
                managed_val = ''

            cursor.execute(
                'INSERT OR REPLACE INTO users '
                '(user_id, faculty, course, group_name, subscribed, username, is_starosta, is_hw_manager, notify_updates, managed_group, sub_morning, sub_evening, last_active, is_blocked, created_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)',
                (user_id, fac_code, course, group_name, sub_val, uname, starosta_val, hw_val, notify_val, managed_val, sub_m_val, sub_e_val, now_ts, created_val),
            )
        invalidate_user_cache(user_id)

        try:
            bot.delete_message(chat_id, msg_id)
        except Exception:
            pass
        bot.send_message(
            user_id,
            f'🎉 <b>Профиль успешно сохранён!</b>\n\n'
            f'<blockquote>🏛 <b>Факультет:</b> {esc(get_faculty_short(fac_code))} ({esc(get_faculty_full(fac_code))})\n'
            f'🎓 <b>Курс:</b> {course}\n'
            f'📚 <b>Направление:</b> {esc(group_name)}</blockquote>\n\n'
            'Расписание автоматически подстраивается под текущую учебную неделю.\n'
            '🔕 <i>Уведомления выключены по умолчанию. Включить оповещения об изменении пар и ДЗ можно в разделе <b>⚙️ Настройки</b>.</i>',
            reply_markup=get_main_keyboard(
                subscribed=bool(sub_val),
                is_starosta=bool(starosta_val),
                is_hw_manager=bool(hw_val),
                session_mode=is_session_mode_enabled(fac_code, group_name),
            ),
            parse_mode='HTML',
        )
        # Короткие подсказки для первого запуска
        try:
            tips_kb = InlineKeyboardMarkup()
            tips_kb.add(InlineKeyboardButton('❓ Как пользоваться ботом', callback_data='help_menu'))
            bot.send_message(
                user_id,
                '💡 <b>С чего начать:</b>\n'
                '<blockquote>• 📅 <b>Сегодня</b> — текущая пара и ближайшее ДЗ\n'
                '• 📚 <b>Домашка</b> — задания и отметка «✅ Сделал»\n'
                '• 📊 <b>Учёба</b> — посещаемость и архив ДЗ</blockquote>\n'
                '<i>Подробные подсказки — по кнопке ниже.</i>',
                reply_markup=tips_kb,
                parse_mode='HTML',
            )
        except Exception:
            pass
        return

    if data in ('settings_toggle_sub', 'settings_toggle_sub_morning', 'settings_toggle_sub_evening'):
        user = get_user_data(user_id)
        if not user:
            try:
                bot.answer_callback_query(call.id)
            except Exception:
                pass
            return
        sub_m, sub_e = get_user_mailing_prefs(user_id)
        if data == 'settings_toggle_sub_morning':
            sub_m = 0 if sub_m == 1 else 1
            alert = '☀️ Утренняя рассылка (07:00) включена' if sub_m else '☀️ Утренняя рассылка (07:00) выключена'
        elif data == 'settings_toggle_sub_evening':
            sub_e = 0 if sub_e == 1 else 1
            alert = '🌙 Вечерняя рассылка (18:00) включена' if sub_e else '🌙 Вечерняя рассылка (18:00) выключена'
        else:
            new_both = 0 if (sub_m or sub_e) else 1
            sub_m, sub_e = new_both, new_both
            alert = '🔔 Авторассылка включена' if new_both else '🔕 Авторассылка отключена'
        new_sub = 1 if (sub_m or sub_e) else 0
        with db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                'UPDATE users SET subscribed = ?, sub_morning = ?, sub_evening = ? WHERE user_id = ?',
                (new_sub, sub_m, sub_e, user_id),
            )
        invalidate_user_cache(user_id)
        try:
            bot.answer_callback_query(call.id, alert)
        except Exception:
            pass
        _open_notify_settings_menu(chat_id, call.from_user, call_message=call.message)
        return

    if data == 'settings_toggle_notify':
        user = get_user_data(user_id)
        if not user:
            try:
                bot.answer_callback_query(call.id)
            except Exception:
                pass
            return
        new_val = 0 if user[5] == 1 else 1
        with db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                'UPDATE users SET notify_updates = ? WHERE user_id = ?',
                (new_val, user_id),
            )
        invalidate_user_cache(user_id)
        try:
            alert = (
                '🔔 Уведомления о парах и ДЗ включены'
                if new_val
                else '🔕 Уведомления о парах и ДЗ выключены'
            )
            bot.answer_callback_query(call.id, alert)
        except Exception:
            pass
        _open_notify_settings_menu(chat_id, call.from_user, call_message=call.message)
        return

    if data in ('settings_toggle_notify_repl', 'settings_toggle_notify_hw', 'settings_toggle_notify_session'):
        user = get_user_data(user_id)
        if not user:
            try:
                bot.answer_callback_query(call.id)
            except Exception:
                pass
            return
        col_map = {
            'settings_toggle_notify_repl': ('notify_repl', '🔄 Замены и отмены'),
            'settings_toggle_notify_hw': ('notify_hw', '📚 Новые ДЗ'),
            'settings_toggle_notify_session': ('notify_session', '🎓 Уведомления о сессии'),
        }
        col_name, label_txt = col_map[data]
        with db_connection() as conn:
            row = conn.execute(
                f'SELECT COALESCE({col_name}, 1) FROM users WHERE user_id = ?', (user_id,)
            ).fetchone()
            cur_val = int(row[0]) if row and row[0] is not None else 1
            new_val = 0 if cur_val == 1 else 1
            conn.execute(
                f'UPDATE users SET {col_name} = ? WHERE user_id = ?', (new_val, user_id)
            )
        try:
            alert = f"{label_txt}: {'ВКЛ' if new_val else 'ВЫКЛ'}"
            if new_val and user[5] != 1:
                alert += ' (общий тумблер уведомлений выключен)'
            bot.answer_callback_query(call.id, alert)
        except Exception:
            pass
        _open_notify_settings_menu(chat_id, call.from_user, call_message=call.message)
        return

    if data == 'settings_notifications_menu':
        _open_notify_settings_menu(chat_id, call.from_user, call_message=call.message)
        return

    if data == 'settings_calendar_menu':
        _open_calendar_menu(chat_id, call.from_user, call_message=call.message)
        return

    if data == 'settings_back_main':
        open_settings_menu(chat_id, call.from_user, msg_id)
        return

    if data == 'settings_export_ics':
        user = get_user_data(user_id)
        if not user or not is_group_valid(user[7], user[0], user[1]):
            return
        ics_bytes = build_schedule_ics_bytes(user[0], user[1], faculty_code=user[7], days_ahead=14)
        if not ics_bytes:
            bot.send_message(chat_id, 'ℹ️ На ближайшие 14 дней пар не найдено — экспортировать пока нечего.')
            return
        bio = io.BytesIO(ics_bytes)
        bio.name = 'schedule_si_uunit_14d.ics'
        bot.send_document(
            chat_id,
            bio,
            caption='📲 <b>Расписание на 14 дней (.ics)</b>\n<i>Открой файл на телефоне, чтобы добавить пары (вместе с заменами и ДЗ) в Google/Apple Календарь с напоминанием за 15 минут.</i>',
            parse_mode='HTML',
        )
        return

    if data == 'settings_export_deadlines_ics':
        user = get_user_data(user_id)
        if not user or not is_group_valid(user[7], user[0], user[1]):
            return
        try:
            ics_bytes = study_tools.build_deadlines_ics_bytes(user[1], user[7], viewer_user_id=user_id)
        except Exception as e_ics:
            ics_bytes = None
            print(f'Ошибка генерации .ics дедлайнов: {e_ics}')
        if not ics_bytes:
            bot.send_message(chat_id, 'ℹ️ Ближайших дедлайнов и событий сессии нет — экспортировать пока нечего.')
            return
        bio = io.BytesIO(ics_bytes)
        bio.name = 'deadlines_si_uunit.ics'
        bot.send_document(
            chat_id,
            bio,
            caption=(
                '📲 <b>Дедлайны и сессия в календарь (.ics)</b>\n'
                '<i>ДЗ, экзамены, зачёты и консультации с напоминанием за сутки. '
                'Открой файл на телефоне, чтобы добавить всё в Google/Apple Календарь.</i>'
            ),
            parse_mode='HTML',
        )
        return

    if data == 'settings_change_group':
        clear_user_state(user_id)
        safe_edit_message_text(
            '🏛 <b>Смена факультета и группы</b>\n\n👇 Выбери свой <b>факультет</b>:',
            chat_id,
            msg_id,
            reply_markup=build_faculty_keyboard(),
            parse_mode='HTML',
        )
        return

    if data == 'settings_report_bug':
        clear_user_state(user_id)
        set_user_state(user_id, 'awaiting_bug_report', {})
        markup = InlineKeyboardMarkup(row_width=1)
        markup.add(InlineKeyboardButton('❌ Отмена', callback_data='cancel_action'))
        safe_edit_message_text(
            '📩 <b>СООБЩИТЬ ОБ ОШИБКЕ</b>\n\n'
            'Опиши проблему или опечатку в расписании одним сообщением (можно прикрепить скриншот).\n'
            '<i>Администратор сразу получит твоё сообщение вместе с данными твоей группы.</i>',
            chat_id,
            msg_id,
            reply_markup=markup,
            parse_mode='HTML',
        )
        return

    if data == 'settings_restart':
        clear_user_state(user_id)
        try:
            bot.delete_message(chat_id, msg_id)
        except Exception:
            pass
        user = get_user_data(user_id)
        if not user or not is_group_valid(user[7], user[0], user[1]):
            bot.send_message(
                chat_id,
                '👇 Выбери свой <b>факультет</b>:',
                reply_markup=build_faculty_keyboard(),
                parse_mode='HTML',
            )
            return
        starosta_flag = is_user_starosta(call.from_user)
        hw_flag = can_manage_hw(call.from_user)
        bot.send_message(
            chat_id,
            '🔄 <b>Главное меню обновлено!</b>',
            reply_markup=get_main_keyboard(bool(user[2]), starosta_flag, hw_flag, session_mode=is_session_mode_enabled(user[7], user[1])),
            parse_mode='HTML',
        )
        return


# --- РАБОТА В ОБЩИХ БЕСЕДАХ ГРУПП (ГРУППОВЫЕ ЧАТЫ) ---
def _can_manage_group_chat(chat_id, user_obj, bound_info=None):
    if is_admin_user(user_obj):
        return True
    try:
        member = bot.get_chat_member(chat_id, user_obj.id)
        if member and getattr(member, 'status', '') in ('administrator', 'creator'):
            return True
    except Exception:
        pass
    if is_user_starosta(user_obj):
        if bound_info is None:
            return True
        u_data = get_user_data(user_obj.id)
        managed_grp = (u_data[6] if u_data and u_data[6] else (u_data[1] if u_data else ''))
        return bool(managed_grp and managed_grp == bound_info[2])
    return False


@bot.message_handler(commands=['bind'], chat_types=['group', 'supergroup'])
def cmd_group_bind(message):
    sync_username(message.from_user)
    binding = get_group_chat_binding(message.chat.id)
    if not _can_manage_group_chat(message.chat.id, message.from_user, bound_info=binding):
        bot.reply_to(
            message,
            '⛔ Привязывать беседу к группе может только администратор этого чата, староста этой группы или админ бота.',
        )
        return
    user = get_user_data(message.from_user.id)
    if not user or not is_group_valid(user[7], user[0], user[1]):
        bot.reply_to(
            message,
            '⚠️ Сначала выбери свой факультет и группу в личке с ботом (/start), а потом снова напиши <code>/bind</code> в этой беседе.',
            parse_mode='HTML',
        )
        return

    course, group_name, fac_code = user[0], user[1], user[7]
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            'INSERT OR REPLACE INTO group_chats (chat_id, faculty, course, group_name, bound_by, bound_at) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            (
                message.chat.id,
                fac_code,
                course,
                group_name,
                message.from_user.id,
                now_local().strftime('%d.%m.%Y %H:%M'),
            ),
        )
    bot.reply_to(
        message,
        f'✅ <b>Беседа привязана к учебной группе!</b>\n\n'
        f'<blockquote>🏛 <b>Факультет:</b> {esc(get_faculty_short(fac_code))}\n'
        f'🎓 <b>Курс:</b> {course}\n'
        f'📚 <b>Группа:</b> {esc(group_name)}</blockquote>\n\n'
        f'Теперь здесь работают команды:\n'
        f'• <code>/next</code> / <code>/pair</code> — текущая / ближайшая пара\n'
        f'• <code>/today</code> (или <code>/сегодня</code>) — пары на сегодня\n'
        f'• <code>/tomorrow</code> (или <code>/завтра</code>) — пары на завтра\n'
        f'• <code>/week</code> (или <code>/неделя</code>) — расписание на неделю\n'
        f'• <code>/hw_today</code> (<code>/дз_сегодня</code>) — ДЗ на сегодня\n'
        f'• <code>/hw_tomorrow</code> (<code>/дз_завтра</code>) — ДЗ на завтра\n'
        f'• <code>/hw</code> (<code>/дз</code>) — все актуальные ДЗ\n'
        f'• <code>/deadlines</code> (<code>/дедлайны</code>) — ближайшие дедлайны\n'
        f'• <code>/attendance</code> (<code>/посещаемость</code>) — сводка посещаемости группы\n'
        f'• <code>/session</code> (или <code>/сессия</code>) — расписание сессии\n'
        f'• <code>/mute</code> / <code>/unmute</code> — отключить / включить авто-уведомления\n'
        f'• <code>/unbind</code> — отвязать беседу\n\n'
        f'⚡ <i>Замены, отмены пар и новые ДЗ от старосты будут автоматически прилетать в этот чат!</i>',
        parse_mode='HTML',
    )


@bot.message_handler(content_types=['new_chat_members'], chat_types=['group', 'supergroup'])
def handle_bot_added_to_group(message):
    members = message.new_chat_members or []
    if not members:
        return
    bot_uname = ''
    bot_uid = None
    try:
        bot_uname = (core.get_bot_username() or '').lower()
    except Exception:
        pass
    try:
        me = bot.get_me()
        bot_uid = getattr(me, 'id', None)
    except Exception:
        pass
    added_bot = False
    for member in members:
        if not getattr(member, 'is_bot', False):
            continue
        m_uname = (getattr(member, 'username', '') or '').lower()
        m_id = getattr(member, 'id', None)
        if (bot_uname and m_uname == bot_uname) or (bot_uid and m_id == bot_uid):
            added_bot = True
            break
    if not added_bot:
        return
    bot.send_message(
        message.chat.id,
        '🐾 <b>Привет! Я — Яша!</b> Слежу за расписанием, заменами, домашкой и сессией.\n\n'
        'Чтобы подключить беседу к учебной группе:\n'
        '1️⃣ Староста или администратор чата должен выбрать свою группу в личке с ботом (<code>/start</code>).\n'
        '2️⃣ Затем написать здесь <code>/bind</code>.\n\n'
        'После привязки заработают <code>/today</code>, <code>/tomorrow</code>, <code>/week</code>, '
        '<code>/deadlines</code>, <code>/attendance</code>, <code>/session</code> и другие команды '
        '(<code>/help</code>).',
        parse_mode='HTML',
    )


@bot.message_handler(commands=['unbind'], chat_types=['group', 'supergroup'])
def cmd_group_unbind(message):
    sync_username(message.from_user)
    binding = get_group_chat_binding(message.chat.id)
    if not _can_manage_group_chat(message.chat.id, message.from_user, bound_info=binding):
        bot.reply_to(
            message,
            '⛔ Отвязать беседу может только администратор этого чата, староста привязанной группы или админ бота.',
        )
        return
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute('DELETE FROM group_chats WHERE chat_id = ?', (message.chat.id,))
        removed = cursor.rowcount
    if removed:
        bot.reply_to(message, '🔓 Беседа отвязана от учебной группы. Авто-уведомления отключены.')
    else:
        bot.reply_to(message, 'ℹ️ Эта беседа и так не привязана ни к одной группе.')


def _extract_group_cmd(text):
    raw = (text or '').strip()
    if not raw.startswith('/'):
        return ''
    cmd = raw.split()[0].split('@')[0].lower()
    return cmd


@bot.message_handler(
    chat_types=['group', 'supergroup'],
    func=lambda m: _extract_group_cmd(m.text) in (
        '/next', '/следующая', '/pair', '/пара',
        '/today', '/сегодня',
        '/tomorrow', '/завтра',
        '/week', '/неделя',
        '/hw', '/дз',
        '/hw_today', '/дз_сегодня',
        '/hw_tomorrow', '/дз_завтра',
        '/deadlines', '/дедлайны',
        '/attendance', '/посещаемость',
        '/session', '/сессия',
        '/mute', '/мьют', '/unmute', '/размьют',
        '/help', '/помощь',
    ),
)
def handle_group_chat_commands(message):
    cmd = _extract_group_cmd(message.text)
    if cmd in ('/help', '/помощь'):
        bot.reply_to(
            message,
            '🐾 <b>Команды Яши в беседе:</b>\n'
            '• <code>/next</code> / <code>/pair</code> — ближайшая пара\n'
            '• <code>/today</code> (<code>/сегодня</code>) — пары на сегодня\n'
            '• <code>/tomorrow</code> (<code>/завтра</code>) — пары на завтра\n'
            '• <code>/week</code> (<code>/неделя</code>) — расписание на неделю\n'
            '• <code>/hw_today</code> / <code>/hw_tomorrow</code> / <code>/hw</code> — домашка\n'
            '• <code>/deadlines</code> (<code>/дедлайны</code>) — ближайшие дедлайны\n'
            '• <code>/attendance</code> (<code>/посещаемость</code>) — посещаемость группы\n'
            '• <code>/session</code> (<code>/сессия</code>) — экзамены, зачёты и консультации\n'
            '• <code>/mute</code> (<code>/unmute</code>) — отключить / включить авто-уведомления\n'
            '• <code>/bind</code> / <code>/unbind</code> — привязка беседы к группе',
            parse_mode='HTML',
        )
        return
    binding = get_group_chat_binding(message.chat.id)
    if not binding or not is_group_valid(binding[0], binding[1], binding[2]):
        bot.reply_to(
            message,
            '⚠️ Эта беседа ещё не привязана к учебной группе.\n'
            'Попроси старосту или админа чата написать здесь <code>/bind</code>.',
            parse_mode='HTML',
        )
        return

    fac_code, course, group_name = binding
    if cmd in ('/mute', '/мьют', '/unmute', '/размьют'):
        if not _can_manage_group_chat(message.chat.id, message.from_user, bound_info=binding):
            bot.reply_to(
                message,
                '⛔ Управлять уведомлениями беседы может только администратор чата, староста этой группы или админ бота.',
            )
            return
        want_mute = cmd in ('/mute', '/мьют')
        core.set_group_chat_muted(message.chat.id, want_mute)
        if want_mute:
            bot.reply_to(
                message,
                '🔕 <b>Авто-уведомления в этой беседе отключены.</b>\n'
                '<i>Замены, новые ДЗ и другие оповещения больше не будут сюда приходить. '
                'Включить обратно: <code>/unmute</code>.</i>',
                parse_mode='HTML',
            )
        else:
            bot.reply_to(
                message,
                '🔔 <b>Авто-уведомления в беседе снова включены!</b>',
                parse_mode='HTML',
            )
        return

    log_stat_event('group_cmd')
    if cmd in ('/next', '/следующая', '/pair', '/пара'):
        _send_next_pair_view(message.chat.id, course, group_name, fac_code, viewer_user_id=None)
    elif cmd in ('/deadlines', '/дедлайны'):
        d_txt = study_tools.build_group_deadlines_text(course, group_name, fac_code)
        send_long_html_message(message.chat.id, d_txt, parse_mode='HTML')
    elif cmd in ('/attendance', '/посещаемость'):
        a_txt = study_tools.build_group_attendance_summary(course, group_name, fac_code)
        send_long_html_message(message.chat.id, a_txt, parse_mode='HTML')
    elif cmd in ('/today', '/сегодня'):
        text = get_schedule_text(now_local(), course, group_name, faculty_code=fac_code)
        send_long_html_message(message.chat.id, text, reply_markup=get_pagination_keyboard(0, group_name, faculty_code=fac_code), parse_mode='HTML')
    elif cmd in ('/tomorrow', '/завтра'):
        text = get_schedule_text(now_local() + timedelta(days=1), course, group_name, faculty_code=fac_code)
        send_long_html_message(message.chat.id, text, reply_markup=get_pagination_keyboard(1, group_name, faculty_code=fac_code), parse_mode='HTML')
    elif cmd in ('/week', '/неделя'):
        send_week_schedule_message(message.chat.id, now_local(), course, group_name, week_offset=0, faculty_code=fac_code)
    elif cmd in ('/session', '/сессия'):
        s_txt, _ = build_session_view(group_name, faculty_code=fac_code, can_edit=False)
        send_long_html_message(message.chat.id, s_txt, parse_mode='HTML')
    elif cmd in ('/hw_today', '/дз_сегодня'):
        today_str = now_local().strftime('%d.%m.%Y')
        send_homeworks_for_date_view(message.chat.id, message.from_user, group_name, today_str, faculty_code=fac_code)
    elif cmd in ('/hw_tomorrow', '/дз_завтра'):
        tmr_str = (now_local() + timedelta(days=1)).strftime('%d.%m.%Y')
        send_homeworks_for_date_view(message.chat.id, message.from_user, group_name, tmr_str, faculty_code=fac_code)
    elif cmd in ('/hw', '/дз'):
        send_homeworks_for_period(message.chat.id, message.from_user, group_name, days_limit=None, faculty_code=fac_code)


def process_bug_report(message, payload):
    clear_user_state(message.chat.id)
    if message.text and message.text.strip().lower() in ['отмена', '/cancel', '/start']:
        bot.send_message(message.chat.id, '❌ Отправка сообщения отменена.')
        return

    photo_id = message.photo[-1].file_id if message.photo else None
    doc_id = message.document.file_id if message.document else ''
    doc_name = (message.document.file_name or 'Файл') if message.document else ''
    has_media = bool(photo_id or doc_id)
    raw_text = (message.caption or '').strip() if has_media else (message.text or '').strip()
    if not has_media and not raw_text:
        bot.send_message(message.chat.id, '⚠️ Поддерживается текст, фото или документ с подписью. Отправка отменена.')
        return

    u_data = get_user_data(message.from_user.id)
    if u_data:
        course, grp_name, fac_code = u_data[0], u_data[1], u_data[7]
        grp_info = f'[{get_faculty_short(fac_code)}] {grp_name} ({course} курс)'
    else:
        grp_info = 'группа не выбрана'

    uname = f'@{message.from_user.username}' if message.from_user.username else f'ID {message.from_user.id}'
    report_text = (
        f'📩 <b>СООБЩЕНИЕ ОБ ОШИБКЕ</b>\n'
        f'<blockquote>👤 <b>От:</b> {esc(uname)} (<code>{message.from_user.id}</code>)\n'
        f'🎓 <b>Группа:</b> {esc(grp_info)}</blockquote>\n\n'
        f'{esc(raw_text) if raw_text else "<i>(вложение без текста)</i>"}'
    )

    reply_kb = InlineKeyboardMarkup()
    reply_kb.add(InlineKeyboardButton('↩️ Ответить пользователю', callback_data=f'adm_reply_{message.from_user.id}'))

    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT user_id FROM users WHERE LOWER(username) = ?',
            (ADMIN_USERNAME.lower(),),
        )
        admin_ids = [r[0] for r in cursor.fetchall()]

    for adm_id in admin_ids:
        if has_media:
            enqueue_hw_media(
                adm_id,
                ([photo_id] if photo_id else []),
                report_text,
                reply_markup=reply_kb,
                doc_file_id=doc_id,
                doc_file_name=doc_name,
            )
        else:
            enqueue_message(adm_id, report_text, reply_markup=reply_kb, parse_mode='HTML')

    bot.send_message(
        message.chat.id,
        '✅ <b>Спасибо!</b> Сообщение отправлено администратору.',
        parse_mode='HTML',
    )


# --- ЕДИНЫЙ РОУТЕР МАШИНЫ СОСТОЯНИЙ (FSM НА БАЗЕ SQLITE user_states) ---
STATE_HANDLERS = {
    'awaiting_hw_content': process_hw_content,
    'awaiting_hw_slots_count': process_hw_queue_count_input,
    'awaiting_hw_slot_name': process_hw_slot_name_input,
    'awaiting_hw_manual_subj': process_hw_manual_subject,
    'awaiting_hw_edit': process_hw_edit_text,
    'awaiting_repl_subject': process_replacement_subject,
    'awaiting_manual_date': process_manual_date_for_action,
    'awaiting_broadcast': process_broadcast_content,
    'awaiting_teacher_query': process_teacher_search,
    'awaiting_docx_date': process_docx_custom_start_date,
    'awaiting_full_reset_confirm': process_full_reset_confirm,
    'awaiting_bug_report': process_bug_report,
    'awaiting_session_exam': process_session_exam_input,
    'awaiting_admin_reply': process_admin_reply_input,
    'awaiting_hw_archive_search': process_hw_archive_search,
}


@bot.message_handler(
    chat_types=['private'],
    content_types=['text', 'photo', 'document'],
    func=lambda m: bool(m.from_user and get_user_state(m.from_user.id)[0] in STATE_HANDLERS),
)
def fsm_message_router(message):
    sync_username(message.from_user)
    state_name, payload = get_user_state(message.from_user.id)
    handler = STATE_HANDLERS.get(state_name)
    if handler:
        handler(message, payload)


# --- ПРОВЕРКА ЗАВИСШИХ СОСТОЯНИЙ ПРИ ЗАПУСКЕ БОТА ---
def restore_interrupted_dialogs():
    now_ts = time.time()
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT user_id, state, payload_json, updated_at FROM user_states WHERE state != ""')
        rows = cursor.fetchall()

    for u_id, state_name, payload_json, updated_at in rows:
        if now_ts - float(updated_at or 0) > STATE_TTL_SECONDS or state_name not in STATE_HANDLERS:
            clear_user_state(u_id)
            continue
        if state_name == 'awaiting_docx_date':
            try:
                payload = json.loads(payload_json) if payload_json else {}
            except Exception:
                payload = {}
            if not get_pending_docx_import(payload.get('import_token', '')):
                clear_user_state(u_id)


# --- АВТОМАТИЧЕСКАЯ РАССЫЛКА (07:00 И 18:00) ЧЕРЕЗ ФОНОВУЮ ОЧЕРЕДЬ ---
def _run_scheduled_mailing(day_offset, greeting_line, day_label_genitive, sub_column='sub_morning'):
    target_dt = now_local() + timedelta(days=day_offset)
    target_str = target_dt.strftime('%d.%m.%Y')
    col = 'sub_morning' if sub_column == 'sub_morning' else 'sub_evening'
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"SELECT user_id, course, group_name, faculty, COALESCE(notify_session, 1) FROM users "
            f"WHERE {col} = 1 AND COALESCE(is_blocked, 0) = 0 AND group_name IS NOT NULL AND group_name != '' AND course > 0"
        )
        users = cursor.fetchall()

    def _get_session_reminder_for_group(f_code, g_name, is_vk=False, check_date_str=None, label_override=None):
        eff_f = f_code or infer_faculty_by_group(g_name)
        d_q = check_date_str or target_str
        with db_connection() as c_s:
            ex_rows = c_s.execute(
                'SELECT exam_time, subject_name, exam_type, room, teacher FROM session_exams '
                'WHERE (faculty = ? OR faculty = "") AND group_name = ? AND exam_date = ? '
                'ORDER BY COALESCE(NULLIF(exam_time, ""), "99:99") ASC, id ASC',
                (eff_f, g_name, d_q),
            ).fetchall()
        if not ex_rows:
            return None
        day_lbl = label_override or ('СЕГОДНЯ' if day_offset == 0 else 'ЗАВТРА')
        if is_vk:
            lines = [f'🎓 НАПОМИНАНИЕ О СЕССИИ ({day_lbl}, {d_q}) — {g_name}:', '']
            for ex_t, ex_s, ex_tp, ex_r, ex_tch in ex_rows:
                t_p = f' • {ex_t}' if ex_t else ''
                meta = ' · '.join(x for x in [ex_r, ex_tch] if x)
                tp_low = str(ex_tp or '').lower()
                ex_icon = '💬' if ('консульт' in tp_low or 'конс.' in tp_low) else ('📝' if 'зач' in tp_low else '🎯')
                lines.append(f'{ex_icon} {ex_s} ({ex_tp or "Экзамен"}){t_p}' + (f' — {meta}' if meta else ''))
            return '\n'.join(lines)
        lines = [f'🎓 <b>НАПОМИНАНИЕ О СЕССИИ ({day_lbl}, {d_q})</b>', f'<blockquote>📚 {esc(g_name)}</blockquote>', '']
        for ex_t, ex_s, ex_tp, ex_r, ex_tch in ex_rows:
            t_p = f' • <code>{esc(ex_t)}</code>' if ex_t else ''
            meta = ' · '.join(esc(x) for x in [ex_r, ex_tch] if x)
            tp_low = str(ex_tp or '').lower()
            ex_icon = '💬' if ('консульт' in tp_low or 'конс.' in tp_low) else ('📝' if 'зач' in tp_low else '🎯')
            lines.append(f'{ex_icon} <b>{esc(ex_s)}</b> <i>({esc(ex_tp or "Экзамен")})</i>{t_p}' + (f'\n   📍 {meta}' if meta else ''))
        return '\n'.join(lines)

    three_days_str = (now_local() + timedelta(days=3)).strftime('%d.%m.%Y')
    week_num_target, _ = get_current_week_and_day(target_dt)
    group_cache = {}
    for u_id, course, group_name, fac_code, n_sess in users:
        n_sess = bool(int(n_sess if n_sess is not None else 1))
        cache_key = (fac_code, course, group_name, n_sess)
        if cache_key not in group_cache:
            if is_session_mode_enabled(fac_code, group_name):
                if not n_sess:
                    group_cache[cache_key] = ('skip', None, None, [], [])
                    continue
                sess_txt = _get_session_reminder_for_group(fac_code, group_name, is_vk=False)
                if not sess_txt and day_offset == 1:
                    sess_txt = _get_session_reminder_for_group(
                        fac_code, group_name, is_vk=False, check_date_str=three_days_str, label_override='ЧЕРЕЗ 3 ДНЯ'
                    )
                group_cache[cache_key] = ('session', sess_txt, None, [], [])
            else:
                hw_rows_for_grp = get_homeworks_for_date(group_name, target_str, faculty_code=fac_code)
                if week_num_target <= 0 or week_num_target > 52:
                    t_slots, _ = get_day_lessons_for_date(target_dt, course, group_name, faculty_code=fac_code)
                    extra_sess_off = (
                        _get_session_reminder_for_group(fac_code, group_name, is_vk=False) if n_sess else None
                    )
                    if not t_slots and not hw_rows_for_grp and not extra_sess_off:
                        group_cache[cache_key] = ('skip', None, None, [], [])
                        continue
                if target_dt.weekday() == 5:
                    sat_slots, _ = get_day_lessons_for_date(target_dt, course, group_name, faculty_code=fac_code)
                    if not sat_slots and not hw_rows_for_grp:
                        group_cache[cache_key] = ('skip', None, None, [], [])
                        continue
                text = (
                    f'{greeting_line}\n\n'
                    + get_schedule_text(target_dt, course, group_name, faculty_code=fac_code)
                )
                if n_sess:
                    extra_sess = _get_session_reminder_for_group(fac_code, group_name, is_vk=False)
                    if extra_sess:
                        text += '\n\n' + extra_sess
                    elif day_offset == 1:
                        soon_sess = _get_session_reminder_for_group(
                            fac_code, group_name, is_vk=False, check_date_str=three_days_str, label_override='ЧЕРЕЗ 3 ДНЯ'
                        )
                        if soon_sess:
                            text += '\n\n' + soon_sess
                kb = get_pagination_keyboard(day_offset, group_name, faculty_code=fac_code)
                attachments = []
                for hw_id_att, hw_subj, hw_text, hw_photo, hw_doc_id, hw_doc_name in hw_rows_for_grp:
                    photo_ids = parse_photo_ids(hw_photo)
                    if photo_ids or hw_doc_id:
                        cap = (
                            f'📎 <b>Вложение к ДЗ на {day_label_genitive} ({target_str})</b>\n'
                            f'📘 <b>{esc(hw_subj)}</b>\n'
                            f'📝 {esc(hw_text) if hw_text else ""}'
                        ).strip()
                        attachments.append((hw_id_att, photo_ids, cap, hw_doc_id, hw_doc_name))
                group_cache[cache_key] = ('regular', text, kb, attachments, hw_rows_for_grp)

        mode_tag, text, kb, attachments, hw_rows_tmr = group_cache[cache_key]
        if mode_tag == 'skip':
            continue
        if mode_tag == 'session':
            if text:
                enqueue_message(u_id, text, parse_mode='HTML')
            continue
        final_text = text
        if day_offset == 1 and hw_rows_tmr:
            with db_connection() as c_d:
                done_set = {r[0] for r in c_d.execute('SELECT hw_id FROM hw_done WHERE user_id = ?', (int(u_id),)).fetchall()}
            undone_subjs = []
            seen_u = set()
            for r in hw_rows_tmr:
                if r[0] not in done_set and r[1] not in seen_u:
                    seen_u.add(r[1])
                    undone_subjs.append(r[1])
            if undone_subjs:
                final_text += '\n\n⚠️ <b>Не отмечены как сделанные:</b> ' + ', '.join(esc(s) for s in undone_subjs)
        enqueue_message(u_id, final_text, reply_markup=kb, parse_mode='HTML')
        for hw_id_att, photo_ids, cap, hw_doc_id, hw_doc_name in attachments:
            enqueue_hw_media(u_id, photo_ids, cap, doc_file_id=hw_doc_id, doc_file_name=hw_doc_name, hw_id=hw_id_att)

    # Рассылка пользователям ВКонтакте (если VK-бот активен)
    if callable(core.VK_SEND_HOOK):
        try:
            import vk_bot
            with db_connection() as conn:
                c_vk = conn.cursor()
                c_vk.execute(
                    f"SELECT vk_user_id, faculty, course, group_name FROM vk_users "
                    f"WHERE {col} = 1 AND COALESCE(is_blocked, 0) = 0 AND group_name IS NOT NULL AND group_name != '' AND course > 0"
                )
                vk_recipients = c_vk.fetchall()
            vk_greet = '☀️ Доброе утро! Расписание на сегодня:' if day_offset == 0 else '🌙 Добрый вечер! Расписание на завтра:'
            vk_cache = {}
            for vk_uid, v_fac, v_crs, v_grp in vk_recipients:
                v_key = (v_fac, v_crs, v_grp)
                if v_key not in vk_cache:
                    if is_session_mode_enabled(v_fac, v_grp):
                        vk_s = _get_session_reminder_for_group(v_fac, v_grp, is_vk=True)
                        if not vk_s and day_offset == 1:
                            vk_s = _get_session_reminder_for_group(
                                v_fac, v_grp, is_vk=True, check_date_str=three_days_str, label_override='ЧЕРЕЗ 3 ДНЯ'
                            )
                        vk_cache[v_key] = ('session', vk_s, [])
                    else:
                        v_hws = get_homeworks_for_date(v_grp, target_str, faculty_code=v_fac)
                        if week_num_target <= 0 or week_num_target > 52:
                            v_slots, _ = get_day_lessons_for_date(target_dt, v_crs, v_grp, faculty_code=v_fac)
                            v_sess_off = _get_session_reminder_for_group(v_fac, v_grp, is_vk=True)
                            if not v_slots and not v_hws and not v_sess_off:
                                vk_cache[v_key] = ('skip', None, [])
                                continue
                        if target_dt.weekday() == 5:
                            v_sat_slots, _ = get_day_lessons_for_date(target_dt, v_crs, v_grp, faculty_code=v_fac)
                            if not v_sat_slots and not v_hws:
                                vk_cache[v_key] = ('skip', None, [])
                                continue
                        v_body = f'{vk_greet}\n\n' + vk_bot.get_day_schedule_plain(target_dt, v_fac, v_crs, v_grp)
                        v_sess = _get_session_reminder_for_group(v_fac, v_grp, is_vk=True)
                        if v_sess:
                            v_body += '\n\n' + v_sess
                        elif day_offset == 1:
                            v_soon = _get_session_reminder_for_group(
                                v_fac, v_grp, is_vk=True, check_date_str=three_days_str, label_override='ЧЕРЕЗ 3 ДНЯ'
                            )
                            if v_soon:
                                v_body += '\n\n' + v_soon
                        vk_cache[v_key] = ('regular', v_body, v_hws if day_offset == 1 else [])
                v_mode, vk_msg_txt, hw_rows_vk = vk_cache[v_key]
                if v_mode == 'skip':
                    continue
                if v_mode == 'session':
                    if vk_msg_txt:
                        core.enqueue_vk_message(vk_uid, vk_msg_txt)
                    continue
                if day_offset == 1 and hw_rows_vk:
                    with db_connection() as c_vd:
                        v_done = {r[0] for r in c_vd.execute('SELECT hw_id FROM hw_done WHERE user_id = ?', (-abs(int(vk_uid)),)).fetchall()}
                    v_undone = []
                    seen_v = set()
                    for r in hw_rows_vk:
                        if r[0] not in v_done and r[1] not in seen_v:
                            seen_v.add(r[1])
                            v_undone.append(r[1])
                    if v_undone:
                        vk_msg_txt += '\n\n⚠️ Не отмечены как сделанные: ' + ', '.join(v_undone)
                core.enqueue_vk_message(vk_uid, vk_msg_txt)
        except Exception as e_vk_mail:
            print(f'Ошибка рассылки в VK: {e_vk_mail}')


def morning_mailing():
    _run_scheduled_mailing(
        0,
        '☀️🐾 <b>Доброе утро!</b> Яша принёс расписание пар и ДЗ на сегодня:',
        'сегодня',
        sub_column='sub_morning',
    )


def evening_mailing():
    _run_scheduled_mailing(
        1,
        '🌙🐾 <b>Добрый вечер!</b> Яша напоминает о парах и ДЗ на завтра:',
        'завтра',
        sub_column='sub_evening',
    )


scheduler = BackgroundScheduler(timezone='Asia/Yekaterinburg')
scheduler.add_job(morning_mailing, 'cron', day_of_week='mon-sat', hour=7, minute=0)
scheduler.add_job(evening_mailing, 'cron', day_of_week='sun,mon,tue,wed,thu,fri', hour=18, minute=0)
scheduler.add_job(send_db_backup, 'cron', hour=3, minute=0)
scheduler.add_job(cleanup_stale_states, 'interval', minutes=30)
scheduler.add_job(cleanup_old_db_records, 'cron', day_of_week='sun', hour=4, minute=0)
scheduler.add_job(check_academic_year_rollover, 'cron', hour=0, minute=5)
scheduler.add_job(process_scheduled_broadcasts, 'interval', minutes=1)


if __name__ == '__main__':
    if not TOKEN or TOKEN == 'YOUR_BOT_TOKEN_HERE':
        raise RuntimeError('Не задан токен бота! Укажи переменную окружения BOT_TOKEN или впиши токен в TOKEN.')
    import sys as _sys

    def _thread_excepthook(args):
        core.log_error_event(f'thread:{getattr(args.thread, "name", "")}', args.exc_value)

    def _sys_excepthook(exc_type, exc_value, exc_tb):
        core.log_error_event('main', exc_value)

    threading.excepthook = _thread_excepthook
    _sys.excepthook = _sys_excepthook
    init_db()
    check_academic_year_rollover()
    restore_interrupted_dialogs()
    scheduler.start()
    try:
        # Обычным пользователям в личке показываем удобные быстрые команды
        bot.set_my_commands([
            BotCommand('start', 'Перезапустить бота / главное меню'),
            BotCommand('next', 'Текущая или следующая пара'),
            BotCommand('today', 'Расписание на сегодня'),
            BotCommand('tomorrow', 'Расписание на завтра'),
            BotCommand('week', 'Расписание на неделю'),
            BotCommand('hw', 'Домашние задания'),
            BotCommand('session', 'Расписание сессии'),
            BotCommand('study', 'Посещаемость и архив ДЗ'),
            BotCommand('archive', 'Архив прошедших ДЗ'),
            BotCommand('search', 'Поиск преподавателя / аудитории'),
            BotCommand('settings', 'Настройки и профиль'),
            BotCommand('help', 'Список команд'),
            BotCommand('cancel', 'Отменить текущее действие'),
        ])
        # В групповых чатах показываем команды для бесед групп
        bot.set_my_commands(
            [
                BotCommand('next', 'Текущая или ближайшая пара'),
                BotCommand('pair', 'Ближайшая пара (синоним /next)'),
                BotCommand('today', 'Расписание на сегодня'),
                BotCommand('tomorrow', 'Расписание на завтра'),
                BotCommand('week', 'Расписание на неделю'),
                BotCommand('hw_today', 'ДЗ на сегодня'),
                BotCommand('hw_tomorrow', 'ДЗ на завтра'),
                BotCommand('hw', 'Все актуальные ДЗ'),
                BotCommand('deadlines', 'Ближайшие дедлайны группы'),
                BotCommand('attendance', 'Посещаемость группы'),
                BotCommand('session', 'Расписание сессии'),
                BotCommand('mute', 'Отключить авто-уведомления в беседе'),
                BotCommand('unmute', 'Включить авто-уведомления в беседе'),
                BotCommand('help', 'Список команд бота'),
                BotCommand('bind', 'Привязать беседу к группе'),
                BotCommand('unbind', 'Отвязать беседу от группы'),
            ],
            scope=BotCommandScopeAllGroupChats(),
        )
        # Админу устанавливаем персональное меню команд только в его личном чате
        with db_connection() as conn:
            c_adm = conn.cursor()
            c_adm.execute(
                'SELECT user_id FROM users WHERE LOWER(username) = ?',
                (ADMIN_USERNAME.lower(),),
            )
            for (adm_id,) in c_adm.fetchall():
                sync_admin_personal_commands(adm_id)
    except Exception as e:
        print(f'Не удалось установить меню команд: {e}')
    # Запуск VK-бота («сыночка») в фоновом потоке, если заданы VK_TOKEN и VK_GROUP_ID
    vk_token_env = (os.getenv('VK_TOKEN') or '').strip()
    vk_group_env = (os.getenv('VK_GROUP_ID') or '').strip()
    if vk_token_env and vk_token_env != 'YOUR_VK_COMMUNITY_TOKEN_HERE' and vk_group_env.isdigit() and int(vk_group_env) > 0:
        def _vk_thread_runner():
            try:
                import vk_bot
                vk_bot.run_vk_bot()
            except Exception as vk_err:
                print(f'Ошибка запуска VK-бота: {vk_err}')

        threading.Thread(target=_vk_thread_runner, name='VKBotThread', daemon=True).start()
    else:
        print('VK-бот не запущен: не заданы переменные окружения VK_TOKEN и VK_GROUP_ID.')

    # Запуск встроенного сервера Telegram Mini App (если настроен WEBAPP_URL или WEBAPP_PORT)
    if (os.getenv('WEBAPP_URL') or '').strip() or (os.getenv('WEBAPP_PORT') or '').strip():
        try:
            import webapp_server
            webapp_server.start_webapp_server_in_thread()
        except Exception as webapp_err:
            print(f'Не удалось запустить сервер Mini App: {webapp_err}')

    print('Бот СИ УУНиТ успешно запущен и работает!')
    while True:
        try:
            bot.infinity_polling(
                timeout=30,
                long_polling_timeout=25,
                allowed_updates=['message', 'callback_query', 'inline_query'],
            )
        except Exception as e:
            print(f'Сбой соединения polling, перезапуск через 5 сек: {e}')
            core.log_error_event('polling', e)
            time.sleep(5)
