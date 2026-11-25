"""Flask front-end for the trial weigh-off review."""

from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import os
import secrets
import sqlite3
from datetime import datetime, timezone

from flask import (
    Flask,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from . import domain

SCHEMA = """
CREATE TABLE IF NOT EXISTS experiments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT    NOT NULL UNIQUE,
    sealed_at       TEXT    NOT NULL,
    weighing_json   TEXT    NOT NULL,
    seal_digest     TEXT    NOT NULL,
    block_count     INTEGER NOT NULL,
    included_count  INTEGER NOT NULL,
    excluded_count  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS reports (
    experiment_id     INTEGER PRIMARY KEY REFERENCES experiments(id),
    created_at        TEXT    NOT NULL,
    hits              TEXT    NOT NULL,
    total             TEXT    NOT NULL,
    p_value           TEXT    NOT NULL,
    observed_abs_sum  INTEGER NOT NULL,
    mean_difference   TEXT    NOT NULL,
    included_count    INTEGER NOT NULL,
    allocation_sha256 TEXT    NOT NULL,
    payload_json      TEXT    NOT NULL
);
"""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _load_secret_key(db_path: str) -> str:
    """Return the session-signing key, creating one atomically if needed.

    Gunicorn runs several worker processes that may start at the same time, so
    the key file is created with ``O_EXCL``: the loser of the race re-reads the
    winner's file instead of overwriting it with a different key.
    """
    env = os.environ.get("SECRET_KEY")
    if env:
        return env
    folder = os.path.dirname(os.path.abspath(db_path)) or "."
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, ".secret_key")
    for _ in range(50):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                value = fh.read().strip()
        except FileNotFoundError:
            value = ""
        if value:
            return value
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue  # another worker is creating it; read again
        value = secrets.token_hex(32)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(value)
        return value
    raise RuntimeError("无法创建会话密钥文件，请设置 SECRET_KEY 环境变量。")


def create_app(config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.from_mapping(
        DATABASE=os.environ.get(
            "DATABASE",
            os.path.join(app.instance_path, "trial_review.sqlite3"),
        ),
        MAX_UPLOAD_BYTES=int(os.environ.get("MAX_UPLOAD_BYTES", 2 * 1024 * 1024)),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
    )
    if config:
        app.config.update(config)
    # Flask enforces MAX_CONTENT_LENGTH while parsing multipart uploads.
    app.config["MAX_CONTENT_LENGTH"] = app.config["MAX_UPLOAD_BYTES"]

    os.makedirs(app.instance_path, exist_ok=True)
    try:
        app.secret_key = _load_secret_key(app.config["DATABASE"])
    except (OSError, RuntimeError):
        if app.config.get("TESTING"):
            app.secret_key = "testing-secret"
        else:
            raise

    app.teardown_appcontext(_close_db)
    with app.app_context():
        _init_db()

    @app.context_processor
    def inject_helpers():
        return {
            "csrf_token": _csrf_token,
            "max_upload_mb": app.config["MAX_UPLOAD_BYTES"] // (1024 * 1024),
        }

    _register_routes(app)
    _register_errors(app)
    return app


# ---------------------------------------------------------------------------
# Database plumbing
# ---------------------------------------------------------------------------


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.OperationalError:
        pass
    return conn


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = _connect(current_app.config["DATABASE"])
    return g.db


def _close_db(_exc=None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def _init_db() -> None:
    path = current_app.config["DATABASE"]
    folder = os.path.dirname(os.path.abspath(path))
    if folder:
        os.makedirs(folder, exist_ok=True)
    conn = _connect(path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


def _load_experiment(experiment_id: int) -> sqlite3.Row | None:
    return get_db().execute(
        "SELECT * FROM experiments WHERE id = ?", (experiment_id,)
    ).fetchone()


def _load_report(experiment_id: int) -> sqlite3.Row | None:
    return get_db().execute(
        "SELECT * FROM reports WHERE experiment_id = ?", (experiment_id,)
    ).fetchone()


def _read_upload(field: str) -> bytes:
    upload = request.files.get(field)
    if upload is None or not upload.filename:
        raise domain.ReviewError("请选择要上传的 CSV 文件。")
    limit = current_app.config["MAX_UPLOAD_BYTES"]
    raw = upload.read(limit + 1)
    if len(raw) > limit:
        raise domain.ReviewError(
            f"文件超过 {limit // 1024} KB 上限。"
        )
    return raw


# ---------------------------------------------------------------------------
# CSRF
# ---------------------------------------------------------------------------


def _csrf_token() -> str:
    token = session.get("_csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf"] = token
    return token


def _verify_csrf() -> None:
    expected = session.get("_csrf")
    supplied = request.form.get("csrf_token", "")
    if not expected or not hmac.compare_digest(expected, supplied):
        abort(400, description="表单已过期，请刷新页面后重试。")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def _register_routes(app: Flask) -> None:
    @app.get("/")
    def index():
        experiments = get_db().execute(
            "SELECT e.*, r.hits AS report_hits, r.total AS report_total, "
            "r.mean_difference AS report_mean "
            "FROM experiments e LEFT JOIN reports r ON r.experiment_id = e.id "
            "ORDER BY e.id DESC LIMIT 50"
        ).fetchall()
        return render_template(
            "index.html",
            experiments=experiments,
            form_name=request.args.get("experiment", ""),
        )

    @app.get("/healthz")
    def healthz():
        get_db().execute("SELECT 1").fetchone()
        return {"status": "ok"}

    @app.post("/seal")
    def seal():
        _verify_csrf()
        name = (request.form.get("experiment") or "").strip()
        if not name:
            flash("请填写试验编号。", "error")
            return redirect(url_for("index"))
        if len(name) > 120:
            flash("试验编号最多 120 个字符。", "error")
            return redirect(url_for("index"))

        try:
            raw = _read_upload("weighing")
            blocks = domain.parse_weight_blocks(raw)
            included = domain.included_blocks(blocks)
            if not included:
                raise domain.ReviewError(
                    "所有区组都有漏称，至少需要一个完整区组才能封存。"
                )
        except domain.ReviewError as exc:
            flash(f"称重表核对失败：{exc}", "error")
            return redirect(url_for("index", experiment=name))

        digest = domain.digest_blocks(blocks)
        db = get_db()
        try:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT id FROM experiments WHERE name = ?", (name,)
            ).fetchone()
            if existing is not None:
                db.rollback()
                flash(
                    "该试验编号已封存过样本；同一试验以首份成功的封存样本为准。",
                    "info",
                )
                return redirect(url_for("experiment", experiment_id=existing["id"]))
            cursor = db.execute(
                "INSERT INTO experiments "
                "(name, sealed_at, weighing_json, seal_digest, block_count, "
                " included_count, excluded_count) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    name,
                    _utcnow(),
                    json.dumps(blocks, ensure_ascii=False, sort_keys=True),
                    digest,
                    len(blocks),
                    len(included),
                    len(blocks) - len(included),
                ),
            )
            db.commit()
            experiment_id = cursor.lastrowid
        except sqlite3.IntegrityError:
            db.rollback()
            row = db.execute(
                "SELECT id FROM experiments WHERE name = ?", (name,)
            ).fetchone()
            if row is None:
                flash("封存保存失败，样本未封存，请重试。", "error")
                return redirect(url_for("index", experiment=name))
            flash(
                "该试验编号已封存过样本；同一试验以首份成功的封存样本为准。",
                "info",
            )
            return redirect(url_for("experiment", experiment_id=row["id"]))
        except sqlite3.Error:
            db.rollback()
            flash("封存保存失败，样本未封存，请重试。", "error")
            return redirect(url_for("index", experiment=name))

        flash(
            f"样本已封存：纳入 {len(included)} 个区组，排除 {len(blocks) - len(included)} 个。",
            "success",
        )
        return redirect(url_for("experiment", experiment_id=experiment_id))

    @app.get("/experiments/<int:experiment_id>")
    def experiment(experiment_id: int):
        row = _load_experiment(experiment_id)
        if row is None:
            abort(404)
        blocks = json.loads(row["weighing_json"])
        report_row = _load_report(experiment_id)
        report = json.loads(report_row["payload_json"]) if report_row else None
        return render_template(
            "experiment.html",
            experiment=row,
            blocks=blocks,
            included=[b for b in blocks if b["complete"]],
            excluded=[b for b in blocks if not b["complete"]],
            report=report,
            report_row=report_row,
        )

    @app.post("/experiments/<int:experiment_id>/review")
    def review(experiment_id: int):
        _verify_csrf()
        row = _load_experiment(experiment_id)
        if row is None:
            abort(404)

        if _load_report(experiment_id) is not None:
            flash(
                "该试验已有首份成功报告，后续提交不会改变结果。",
                "info",
            )
            return redirect(url_for("experiment", experiment_id=experiment_id))

        try:
            raw = _read_upload("allocation")
            allocation = domain.parse_allocation(raw)
            weighing = json.loads(row["weighing_json"])
            result = domain.review_blocks(weighing, allocation)
        except domain.ReviewError as exc:
            flash(
                f"分配表核对失败：{exc} 封存样本仍保留，可修正后重新提交。",
                "error",
            )
            return redirect(url_for("experiment", experiment_id=experiment_id))
        except Exception:  # noqa: BLE001 - a failure must not touch the seal
            current_app.logger.exception("review computation failed")
            flash("报告计算失败，封存样本与纳入名单仍保留，可重新提交。", "error")
            return redirect(url_for("experiment", experiment_id=experiment_id))

        payload = domain.report_payload(result, row["seal_digest"])
        allocation_digest = hashlib.sha256(raw).hexdigest()
        db = get_db()
        try:
            db.execute("BEGIN IMMEDIATE")
            winner = _load_report(experiment_id)
            if winner is not None:
                db.rollback()
                flash(
                    "该试验已有首份成功报告，本次提交未写入；以先成功的报告为准。",
                    "info",
                )
                return redirect(url_for("experiment", experiment_id=experiment_id))
            db.execute(
                "INSERT INTO reports "
                "(experiment_id, created_at, hits, total, p_value, "
                " observed_abs_sum, mean_difference, included_count, "
                " allocation_sha256, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    experiment_id,
                    _utcnow(),
                    str(result.hits),
                    str(result.total),
                    domain.format_p_value(result.hits, result.total),
                    result.observed_abs_sum,
                    str(result.mean_difference),
                    len(result.included),
                    allocation_digest,
                    json.dumps(payload, ensure_ascii=False),
                ),
            )
            db.commit()
        except sqlite3.IntegrityError:
            db.rollback()
            if _load_report(experiment_id) is not None:
                flash(
                    "该试验已有首份成功报告，本次提交未写入；以先成功的报告为准。",
                    "info",
                )
            else:
                flash(
                    "报告保存失败，封存样本与纳入名单仍保留，可重新提交。",
                    "error",
                )
            return redirect(url_for("experiment", experiment_id=experiment_id))
        except sqlite3.Error:
            db.rollback()
            flash(
                "报告保存失败，封存样本与纳入名单仍保留，可重新提交。",
                "error",
            )
            return redirect(url_for("experiment", experiment_id=experiment_id))

        flash("分配表核对通过，报告已封存。", "success")
        return redirect(url_for("experiment", experiment_id=experiment_id))

    @app.get("/experiments/<int:experiment_id>/report.csv")
    def report_csv(experiment_id: int):
        # Read-only convenience export; never mutates a sealed report.
        row = _load_experiment(experiment_id)
        report = _load_report(experiment_id)
        if row is None or report is None:
            abort(404)
        payload = json.loads(report["payload_json"])

        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(
            [
                "block",
                "included",
                "reason",
                "candidate_plot",
                "candidate_weight",
                "control_plot",
                "control_weight",
                "difference",
            ]
        )
        for block in payload["blocks"]:
            writer.writerow(
                [
                    block["block"],
                    "yes" if block["included"] else "no",
                    block["reason"],
                    block["candidate_plot"] or "",
                    "" if block["candidate_weight"] is None else block["candidate_weight"],
                    block["control_plot"] or "",
                    "" if block["control_weight"] is None else block["control_weight"],
                    "" if block["difference"] is None else block["difference"],
                ]
            )
        writer.writerow([])
        writer.writerow(["experiment", row["name"]])
        writer.writerow(["seal_digest", payload["seal_digest"]])
        writer.writerow(["allocation_sha256", report["allocation_sha256"]])
        writer.writerow(["included_blocks", report["included_count"]])
        writer.writerow(["hits", payload["hits"]])
        writer.writerow(["total", payload["total"]])
        writer.writerow(["p_value", payload["p_value"]])
        writer.writerow(["observed_abs_sum", payload["observed_abs_sum"]])
        writer.writerow(["mean_difference", payload["mean_difference"]])
        response = current_app.response_class(
            # BOM keeps Chinese text legible when opened in Excel.
            buffer.getvalue().encode("utf-8-sig"),
            mimetype="text/csv",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="report-{experiment_id}.csv"'
                )
            },
        )
        return response


def _register_errors(app: Flask) -> None:
    @app.errorhandler(400)
    def bad_request(error):
        return (
            render_template(
                "error.html",
                code=400,
                message=getattr(error, "description", "请求无效。"),
            ),
            400,
        )

    @app.errorhandler(404)
    def not_found(_error):
        return render_template("error.html", code=404, message="页面或试验不存在。"), 404

    @app.errorhandler(413)
    def too_large(_error):
        limit = app.config["MAX_UPLOAD_BYTES"] // 1024
        return (
            render_template(
                "error.html",
                code=413,
                message=f"上传文件超过 {limit} KB 上限。",
            ),
            413,
        )
