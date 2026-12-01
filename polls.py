"""Optional polls attached to confessions, voted on from the channel post."""
import json
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from db_connection import get_db_connection

logger = logging.getLogger(__name__)

POLL_MIN_OPTIONS = 2
POLL_MAX_OPTIONS = 4
POLL_OPTION_MAX_LENGTH = 40
POLL_CALLBACK_PREFIX = "pollv_"


def init_poll_tables():
    db_conn = get_db_connection()
    user_id_type = "BIGINT" if db_conn.use_postgresql else "INTEGER"
    with db_conn.get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS post_polls (
                post_id INTEGER PRIMARY KEY,
                options TEXT NOT NULL
            )''')
        cursor.execute(f'''
            CREATE TABLE IF NOT EXISTS poll_votes (
                post_id INTEGER NOT NULL,
                user_id {user_id_type} NOT NULL,
                option_index INTEGER NOT NULL,
                PRIMARY KEY (post_id, user_id)
            )''')
        conn.commit()


def parse_poll_options(text):
    """Return (options, error) from a message with one option per line."""
    options = []
    for line in (text or "").splitlines():
        option = line.strip().lstrip("-•◦*").strip()
        if option and option.lower() not in (o.lower() for o in options):
            options.append(option)
    if len(options) < POLL_MIN_OPTIONS:
        return None, f"A poll needs at least {POLL_MIN_OPTIONS} different options, one per line."
    if len(options) > POLL_MAX_OPTIONS:
        return None, f"A poll can have at most {POLL_MAX_OPTIONS} options."
    too_long = [o for o in options if len(o) > POLL_OPTION_MAX_LENGTH]
    if too_long:
        return None, f"Each option must be {POLL_OPTION_MAX_LENGTH} characters or less."
    return options, None


def save_poll(post_id, options):
    db_conn = get_db_connection()
    placeholder = db_conn.get_placeholder()
    with db_conn.get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"INSERT INTO post_polls (post_id, options) VALUES ({placeholder}, {placeholder})",
            (post_id, json.dumps(options, ensure_ascii=False)),
        )
        conn.commit()


def get_poll_options(post_id):
    db_conn = get_db_connection()
    placeholder = db_conn.get_placeholder()
    with db_conn.get_connection(readonly=True) as conn:
        cursor = conn.cursor()
        cursor.execute(f"SELECT options FROM post_polls WHERE post_id = {placeholder}", (post_id,))
        row = cursor.fetchone()
    return json.loads(row[0]) if row else None


def get_poll_counts(post_id, option_count):
    db_conn = get_db_connection()
    placeholder = db_conn.get_placeholder()
    with db_conn.get_connection(readonly=True) as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"SELECT option_index, COUNT(*) FROM poll_votes WHERE post_id = {placeholder} GROUP BY option_index",
            (post_id,),
        )
        rows = cursor.fetchall()
    counts = [0] * option_count
    for index, count in rows:
        if 0 <= index < option_count:
            counts[index] = count
    return counts


def cast_vote(post_id, user_id, option_index):
    """Toggle a vote. Returns 'added', 'changed' or 'removed'."""
    db_conn = get_db_connection()
    placeholder = db_conn.get_placeholder()
    with db_conn.get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"SELECT option_index FROM poll_votes WHERE post_id = {placeholder} AND user_id = {placeholder}",
            (post_id, user_id),
        )
        row = cursor.fetchone()
        if row and row[0] == option_index:
            cursor.execute(
                f"DELETE FROM poll_votes WHERE post_id = {placeholder} AND user_id = {placeholder}",
                (post_id, user_id),
            )
            action = "removed"
        elif row:
            cursor.execute(
                f"UPDATE poll_votes SET option_index = {placeholder} WHERE post_id = {placeholder} AND user_id = {placeholder}",
                (option_index, post_id, user_id),
            )
            action = "changed"
        else:
            cursor.execute(
                f"INSERT INTO poll_votes (post_id, user_id, option_index) VALUES ({placeholder}, {placeholder}, {placeholder})",
                (post_id, user_id, option_index),
            )
            action = "added"
        conn.commit()
    return action


def get_poll_vote_total(post_id):
    db_conn = get_db_connection()
    placeholder = db_conn.get_placeholder()
    with db_conn.get_connection(readonly=True) as conn:
        cursor = conn.cursor()
        cursor.execute(f"SELECT COUNT(*) FROM poll_votes WHERE post_id = {placeholder}", (post_id,))
        return cursor.fetchone()[0]


def _option_label(option, count, total):
    percent = round(count * 100 / total) if total else 0
    return f"{option} · {count} ({percent}%)" if total else option


def build_poll_rows(post_id):
    """Keyboard rows with one vote button per option (empty if the post has no poll)."""
    options = get_poll_options(post_id)
    if not options:
        return []
    counts = get_poll_counts(post_id, len(options))
    total = sum(counts)
    return [
        [InlineKeyboardButton(
            f"📊 {_option_label(option, count, total)}",
            callback_data=f"{POLL_CALLBACK_PREFIX}{post_id}_{index}",
        )]
        for index, (option, count) in enumerate(zip(options, counts))
    ]


def is_poll_row(row, post_id):
    prefix = f"{POLL_CALLBACK_PREFIX}{post_id}_"
    return any((button.callback_data or "").startswith(prefix) for button in row)


async def handle_poll_vote(update, context):
    from db import AsyncDBWrapper

    query = update.callback_query
    try:
        post_id_text, option_text = query.data[len(POLL_CALLBACK_PREFIX):].split("_")
        post_id, option_index = int(post_id_text), int(option_text)
    except ValueError:
        await query.answer()
        return

    options = await AsyncDBWrapper.run_sync(get_poll_options, post_id)
    if not options or not 0 <= option_index < len(options):
        await query.answer("This poll is no longer available.")
        return

    action = await AsyncDBWrapper.run_sync(cast_vote, post_id, query.from_user.id, option_index)
    option = options[option_index]
    await query.answer(
        f"Vote removed from \"{option}\"" if action == "removed" else f"You voted \"{option}\""
    )

    poll_rows = await AsyncDBWrapper.run_sync(build_poll_rows, post_id)
    markup = query.message.reply_markup if query.message else None
    other_rows = [row for row in (markup.inline_keyboard if markup else []) if not is_poll_row(row, post_id)]
    try:
        await query.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup(poll_rows + other_rows))
    except Exception as e:
        if "not modified" not in str(e).lower():
            logger.warning(f"Could not refresh poll buttons for post {post_id}: {e}")
