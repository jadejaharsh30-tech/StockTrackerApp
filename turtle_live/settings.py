"""
Key/value settings for Turtle Live, stored in `live_settings`.

Holds the two secrets (the public share token and the scheduler key), which
user's Profit Manager the scheduled scan covers, and the last-run logs that
the settings panel shows.
"""
import hmac
import json
import secrets

SHARE_TOKEN = 'share_token'      # in the public read-only URL: /live/s/<token>
CRON_KEY = 'cron_key'            # sent by the GitHub Actions schedule
OWNER = 'owner_user_id'          # whose Profit Manager list the live scan covers


def get_setting(conn, key, default=None):
    row = conn.execute('SELECT value FROM live_settings WHERE key = ?', (key,)).fetchone()
    return row['value'] if row else default


def set_setting(conn, key, value):
    conn.execute(
        'INSERT INTO live_settings (key, value) VALUES (?, ?) '
        'ON CONFLICT(key) DO UPDATE SET value = excluded.value', (key, value))
    conn.commit()


def get_json(conn, key, default=None):
    raw = get_setting(conn, key)
    try:
        return json.loads(raw) if raw else default
    except ValueError:
        return default


def set_json(conn, key, value):
    set_setting(conn, key, json.dumps(value))


def get_or_create_secret(conn, key):
    value = get_setting(conn, key)
    if not value:
        value = regenerate_secret(conn, key)
    return value


def regenerate_secret(conn, key):
    """New random value; the old one stops working immediately."""
    value = secrets.token_urlsafe(18)
    set_setting(conn, key, value)
    return value


def secret_matches(conn, key, presented):
    """Constant-time comparison. False when no secret has been set yet."""
    stored = get_setting(conn, key)
    if not stored or not presented:
        return False
    return hmac.compare_digest(str(stored), str(presented))


def owner_user_id(conn):
    """
    The user whose Profit Manager list the scheduled scan covers.

    Set explicitly from the settings panel. Until then, the first logged-in user
    to open the page claims it (views.py); before anyone has, fall back to the
    user with the largest Profit Manager list.
    """
    value = get_setting(conn, OWNER)
    if value:
        try:
            return int(value)
        except ValueError:
            pass
    row = conn.execute(
        'SELECT user_id FROM profit_tracker GROUP BY user_id ORDER BY COUNT(*) DESC LIMIT 1'
    ).fetchone()
    return row['user_id'] if row else None


def owner_info(conn):
    uid = owner_user_id(conn)
    if uid is None:
        return None
    user = conn.execute('SELECT username FROM users WHERE id = ?', (uid,)).fetchone()
    size = conn.execute('SELECT COUNT(*) AS n FROM profit_tracker WHERE user_id = ?', (uid,)).fetchone()
    return {'user_id': uid, 'username': user['username'] if user else f'user {uid}',
            'size': size['n'] if size else 0}
