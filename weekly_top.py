"""Weekly "Top 5" digest of the most engaging confessions, posted to the channel."""
import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from html import escape as html_escape

from db_connection import get_db_connection

logger = logging.getLogger(__name__)

WEEKLY_TOP_LIMIT = 5
# Defaults: Sunday 18:00 in UTC+3 (East Africa Time)
WEEKLY_TOP_WEEKDAY = int(os.getenv("WEEKLY_TOP_WEEKDAY", "6"))
WEEKLY_TOP_HOUR = int(os.getenv("WEEKLY_TOP_HOUR", "18"))
WEEKLY_TOP_UTC_OFFSET = int(os.getenv("WEEKLY_TOP_UTC_OFFSET", "3"))
WEEKLY_TOP_CHECK_SECONDS = 15 * 60
SNIPPET_LENGTH = 90


def init_weekly_top_table():
    db_conn = get_db_connection()
    with db_conn.get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS weekly_top_posts (
                week_key TEXT PRIMARY KEY,
                posted_at TEXT
            )''')
        conn.commit()


def get_weekly_top(limit=WEEKLY_TOP_LIMIT, days=7):
    """Approved, non-sensitive posts from the last `days` days ranked by comments, likes and poll votes."""
    db_conn = get_db_connection()
    placeholder = db_conn.get_placeholder()
    since = datetime.utcnow() - timedelta(days=days)
    since_param = since if db_conn.use_postgresql else since.strftime("%Y-%m-%d %H:%M:%S")
    with db_conn.get_connection(readonly=True) as conn:
        cursor = conn.cursor()
        cursor.execute(f'''
            SELECT p.post_id, p.post_number, p.content, p.channel_message_id,
                   (SELECT COUNT(*) FROM comments c WHERE c.post_id = p.post_id) AS comment_count,
                   (SELECT COALESCE(SUM(c.likes), 0) FROM comments c WHERE c.post_id = p.post_id) AS like_count,
                   (SELECT COUNT(*) FROM poll_votes v WHERE v.post_id = p.post_id) AS vote_count
            FROM posts p
            WHERE p.approved = 1
              AND COALESCE(p.is_sensitive, 0) = 0
              AND p.timestamp >= {placeholder}
        ''', (since_param,))
        rows = cursor.fetchall()

    posts = [
        {
            'post_id': r[0], 'post_number': r[1], 'content': r[2] or '',
            'channel_message_id': r[3], 'comments': r[4], 'likes': r[5], 'votes': r[6],
        }
        for r in rows
    ]
    for post in posts:
        post['score'] = post['comments'] * 2 + post['likes'] + post['votes']
    posts = [p for p in posts if p['score'] > 0]
    posts.sort(key=lambda p: (p['score'], p['comments']), reverse=True)
    return posts[:limit]


def channel_post_link(channel_id, message_id):
    channel = str(channel_id)
    if not message_id:
        return None
    if channel.startswith("@"):
        return f"https://t.me/{channel[1:]}/{message_id}"
    if channel.startswith("-100"):
        return f"https://t.me/c/{channel[4:]}/{message_id}"
    return None


def build_weekly_top_message(posts, channel_id):
    medals = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣"]
    lines = ["<b>🏆 Top 5 Confessions of the Week</b>", ""]
    for rank, post in enumerate(posts):
        snippet = " ".join(post['content'].split())
        if len(snippet) > SNIPPET_LENGTH:
            snippet = snippet[:SNIPPET_LENGTH].rstrip() + "…"
        title = f"Confession #{post['post_number']}" if post['post_number'] else f"Confession #{post['post_id']}"
        link = channel_post_link(channel_id, post['channel_message_id'])
        title_html = f'<a href="{link}">{html_escape(title)}</a>' if link else html_escape(title)
        stats = f"💬 {post['comments']} · 👍 {post['likes']}"
        if post['votes']:
            stats += f" · 📊 {post['votes']}"
        lines.append(f"{medals[rank] if rank < len(medals) else '▫️'} <b>{title_html}</b>")
        if snippet:
            lines.append(f"<i>{html_escape(snippet)}</i>")
        lines.append(stats)
        lines.append("")
    lines.append("Comment and vote to get your favourites into next week's Top 5!")
    return "\n".join(lines)


def _local_now():
    return datetime.now(timezone(timedelta(hours=WEEKLY_TOP_UTC_OFFSET)))


def current_week_key(now=None):
    """ISO week key once this week's scheduled time has passed, else None."""
    now = now or _local_now()
    scheduled = (now - timedelta(days=(now.weekday() - WEEKLY_TOP_WEEKDAY) % 7)).replace(
        hour=WEEKLY_TOP_HOUR, minute=0, second=0, microsecond=0
    )
    # Only post within a day of the scheduled time, so a restart mid-week doesn't post late
    if not scheduled <= now < scheduled + timedelta(days=1):
        return None
    year, week, _ = scheduled.isocalendar()
    return f"{year}-W{week:02d}"


def claim_week(week_key):
    """Record the week as posted; False if another run already claimed it."""
    db_conn = get_db_connection()
    placeholder = db_conn.get_placeholder()
    insert = "INSERT INTO" if db_conn.use_postgresql else "INSERT OR IGNORE INTO"
    conflict = " ON CONFLICT (week_key) DO NOTHING" if db_conn.use_postgresql else ""
    with db_conn.get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"{insert} weekly_top_posts (week_key, posted_at) VALUES ({placeholder}, {placeholder}){conflict}",
            (week_key, datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")),
        )
        claimed = cursor.rowcount == 1
        conn.commit()
    return claimed


async def post_weekly_top(bot, channel_id):
    """Send the digest to the channel. Returns the number of posts listed."""
    from db import AsyncDBWrapper

    posts = await AsyncDBWrapper.run_sync(get_weekly_top)
    if not posts:
        return 0
    await bot.send_message(
        chat_id=channel_id,
        text=build_weekly_top_message(posts, channel_id),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    return len(posts)


async def weekly_top_scheduler(bot, channel_id):
    from db import AsyncDBWrapper

    while True:
        try:
            week_key = current_week_key()
            if week_key and await AsyncDBWrapper.run_sync(claim_week, week_key):
                count = await post_weekly_top(bot, channel_id)
                logger.info(f"Weekly top posted for {week_key} ({count} confessions)")
        except Exception as e:
            logger.error(f"Weekly top scheduler error: {e}")
        await asyncio.sleep(WEEKLY_TOP_CHECK_SECONDS)
