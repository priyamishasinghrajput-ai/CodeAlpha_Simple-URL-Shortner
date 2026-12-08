import io
import os
import secrets
import sqlite3
import string
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import qrcode
from flask import (
    Flask,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash


CODE_LENGTH = 7
CODE_CHARACTERS = string.ascii_letters + string.digits
EXPIRATION_DAYS = {"1d": 1, "7d": 7, "30d": 30, "never": None}


def _utc_timestamp(value):
    return value.astimezone(timezone.utc).replace(microsecond=0).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_mapping(
        DATABASE=str(Path(app.instance_path) / "urls.db"),
        SECRET_KEY=os.environ.get("LINKGLE_SECRET_KEY") or secrets.token_hex(32),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
    )
    if test_config:
        app.config.update(test_config)

    database_path = app.config["DATABASE"]
    if database_path != ":memory:":
        Path(database_path).parent.mkdir(parents=True, exist_ok=True)

    def connect_database():
        connection = sqlite3.connect(database_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    with closing(connect_database()) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS urls (
                short_code TEXT PRIMARY KEY,
                original_url TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                expires_at TEXT,
                user_id INTEGER REFERENCES users(id),
                click_count INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        existing_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(urls)")
        }
        for column, definition in (
            ("expires_at", "TEXT"),
            ("user_id", "INTEGER REFERENCES users(id)"),
            ("click_count", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if column not in existing_columns:
                connection.execute(f"ALTER TABLE urls ADD COLUMN {column} {definition}")
        connection.commit()

    def json_payload():
        if not request.is_json:
            return None, (jsonify(error="Content-Type must be application/json"), 415)
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return None, (jsonify(error="A JSON object is required"), 400)
        return payload, None

    def get_active_url(connection, short_code):
        return connection.execute(
            """
            SELECT short_code, original_url, expires_at, click_count
            FROM urls WHERE short_code = ?
            """,
            (short_code,),
        ).fetchone()

    def is_expired(row):
        return row["expires_at"] is not None and row["expires_at"] <= _utc_timestamp(
            datetime.now(timezone.utc)
        )

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/session")
    def current_session():
        return jsonify(
            authenticated="user_id" in session,
            email=session.get("email"),
        )

    @app.post("/api/register")
    def register():
        payload, error = json_payload()
        if error:
            return error

        email = payload.get("email")
        password = payload.get("password")
        if not isinstance(email, str) or not isinstance(password, str):
            return jsonify(error="Email and password are required"), 400
        email = email.strip().lower()
        if (
            len(email) > 254
            or email.count("@") != 1
            or any(character.isspace() for character in email)
        ):
            return jsonify(error="Enter a valid email address"), 400
        if len(password) < 8:
            return jsonify(error="Password must be at least 8 characters"), 400

        try:
            with closing(connect_database()) as connection:
                cursor = connection.execute(
                    "INSERT INTO users (email, password_hash) VALUES (?, ?)",
                    (email, generate_password_hash(password)),
                )
                connection.commit()
        except sqlite3.IntegrityError:
            return jsonify(error="An account with that email already exists"), 409

        session.clear()
        session["user_id"] = cursor.lastrowid
        session["email"] = email
        return jsonify(authenticated=True, email=email), 201

    @app.post("/api/login")
    def login():
        payload, error = json_payload()
        if error:
            return error

        email = payload.get("email")
        password = payload.get("password")
        if not isinstance(email, str) or not isinstance(password, str):
            return jsonify(error="Email and password are required"), 400

        with closing(connect_database()) as connection:
            user = connection.execute(
                "SELECT id, email, password_hash FROM users WHERE email = ?",
                (email.strip().lower(),),
            ).fetchone()

        if user is None or not check_password_hash(user["password_hash"], password):
            return jsonify(error="Incorrect email or password"), 401

        session.clear()
        session["user_id"] = user["id"]
        session["email"] = user["email"]
        return jsonify(authenticated=True, email=user["email"])

    @app.post("/api/logout")
    def logout():
        session.clear()
        return jsonify(authenticated=False)

    @app.get("/api/links")
    def recent_links():
        user_id = session.get("user_id")
        if user_id is None:
            return jsonify(error="Sign in to view account links"), 401

        with closing(connect_database()) as connection:
            rows = connection.execute(
                """
                SELECT short_code, original_url, created_at, expires_at, click_count
                FROM urls WHERE user_id = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT 20
                """,
                (user_id,),
            ).fetchall()

        links = []
        for row in rows:
            links.append(
                {
                    "short_code": row["short_code"],
                    "short_url": url_for(
                        "redirect_short_url",
                        short_code=row["short_code"],
                        _external=True,
                    ),
                    "original_url": row["original_url"],
                    "created_at": row["created_at"],
                    "expires_at": row["expires_at"],
                    "click_count": row["click_count"],
                    "expired": is_expired(row),
                }
            )
        return jsonify(links=links)

    @app.post("/api/shorten")
    def shorten_url():
        payload, error = json_payload()
        if error:
            return error

        original_url = payload.get("url")
        if not isinstance(original_url, str):
            return jsonify(error="A URL string is required"), 400

        try:
            parsed_url = urlsplit(original_url)
            _ = parsed_url.port
            valid_url = (
                not any(character.isspace() for character in original_url)
                and parsed_url.scheme.lower() in {"http", "https"}
                and parsed_url.hostname is not None
            )
        except ValueError:
            valid_url = False

        if not valid_url:
            return jsonify(error="URL must be a valid HTTP or HTTPS URL"), 400

        expiration = payload.get("expires_in", "never")
        if not isinstance(expiration, str) or expiration not in EXPIRATION_DAYS:
            return jsonify(error="Expiration must be 1d, 7d, 30d, or never"), 400
        days = EXPIRATION_DAYS[expiration]
        expires_at = (
            _utc_timestamp(datetime.now(timezone.utc) + timedelta(days=days))
            if days is not None
            else None
        )
        user_id = session.get("user_id")

        with closing(connect_database()) as connection:
            for _ in range(5):
                short_code = "".join(
                    secrets.choice(CODE_CHARACTERS) for _ in range(CODE_LENGTH)
                )
                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO urls (
                        short_code, original_url, expires_at, user_id
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (short_code, original_url, expires_at, user_id),
                )
                if cursor.rowcount:
                    connection.commit()
                    short_url = url_for(
                        "redirect_short_url", short_code=short_code, _external=True
                    )
                    return (
                        jsonify(
                            short_code=short_code,
                            short_url=short_url,
                            expires_at=expires_at,
                            qr_url=url_for(
                                "qr_code", short_code=short_code, _external=True
                            ),
                            click_count=0,
                        ),
                        201,
                    )

        app.logger.error("Could not generate a unique short URL after 5 attempts")
        return jsonify(error="Could not create a short URL; please try again"), 503

    @app.get("/qr/<short_code>.png")
    def qr_code(short_code):
        with closing(connect_database()) as connection:
            row = get_active_url(connection, short_code)

        if row is None:
            return jsonify(error="Short URL not found"), 404
        if is_expired(row):
            return jsonify(error="Short URL expired"), 410

        short_url = url_for(
            "redirect_short_url", short_code=short_code, _external=True
        )
        image = qrcode.make(short_url)
        image_buffer = io.BytesIO()
        image.save(image_buffer, format="PNG")
        image_buffer.seek(0)
        return send_file(
            image_buffer,
            mimetype="image/png",
            download_name=f"{short_code}.png",
        )

    @app.get("/<short_code>")
    def redirect_short_url(short_code):
        with closing(connect_database()) as connection:
            row = get_active_url(connection, short_code)
            if row is None:
                return jsonify(error="Short URL not found"), 404
            if is_expired(row):
                return jsonify(error="Short URL expired"), 410
            connection.execute(
                "UPDATE urls SET click_count = click_count + 1 WHERE short_code = ?",
                (short_code,),
            )
            connection.commit()

        return redirect(row["original_url"], code=302)

    return app


app = create_app()


if __name__ == "__main__":
    app.run()
