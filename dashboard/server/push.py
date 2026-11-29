import json
import os
import secrets
import tempfile
import traceback
from flask import Flask, current_app, flash, request, redirect, jsonify, Response, stream_with_context
from werkzeug.utils import secure_filename
from sqlalchemy import select

from dashboard.server.archive import publish_zipped_run
from dashboard.server.database.writer import SQLAlchemy
from dashboard.server.database.models import PushKey
from dashboard.server.visibility import parse_release_at, share_url_for
from .db import Database
from .gpu_summary import refresh_gpu_summary
from .utils import database_uri


def _invalidate_report_cache(database, exec_id):
    """Delete cached report rows for the given exec_id after a push."""
    if exec_id is None:
        return
    try:
        from .report_cache import invalidate_exec, _table_exists
        with database.connect() as sess:
            if _table_exists(sess):
                invalidate_exec(sess, exec_id)
                print(f"[report_cache] Invalidated cache for exec_id={exec_id}")
    except Exception as err:
        print(f"[report_cache] Invalidation failed for exec_id={exec_id}: {err}")



def _sse(event, data):
    """Format a Server-Sent Event."""
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _sse_heartbeat():
    """Keep-alive comment to prevent proxy timeouts."""
    return ": heartbeat\n\n"


MAX_ZIP_SIZE = int(os.getenv("MAX_ZIP_SIZE", 500 * 1024 * 1024))  # 500 MB
MAX_ENTRY_SIZE = int(os.getenv("MAX_ENTRY_SIZE", 100 * 1024 * 1024))  # 100 MB per entry
MAX_ENTRIES = int(os.getenv("MAX_ZIP_ENTRIES", 50_000))
ALLOWED_EXTENSIONS = {'zip'}


def _allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def _resolve_push_key(database, key):
    """Look up a push key and return (name, metadata) or (None, None)."""
    with database.connect() as sess:
        row = sess.execute(
            select(PushKey).where(PushKey.key == key)
        ).scalar_one_or_none()
        if not row:
            print(f"[push] Key lookup failed. Received key: {repr(key[:8])}...{repr(key[-4:])} (len={len(key)})")
            return None, None
        meta = row.metadata_ if isinstance(row.metadata_, dict) else {}
        return row.name, meta or {}


def _parse_key_metadata(raw):
    """Validate optional push-key metadata; return (meta_dict, error_response)."""
    if raw is None:
        return {}, None
    if not isinstance(raw, dict):
        return None, (jsonify({
            "status": "ERR",
            "message": "metadata must be a JSON object",
        }), 400)
    return raw, None


def _parse_upload_metadata():
    """Parse optional per-upload metadata from the multipart form."""
    user_meta = {}
    raw = request.form.get('metadata')
    if raw:
        try:
            user_meta = json.loads(raw)
            if not isinstance(user_meta, dict):
                user_meta = {}
        except (json.JSONDecodeError, TypeError):
            user_meta = {}
    return user_meta


def _build_meta_layers(contributor, key_meta, user_meta):
    """Build meta_tags / meta_forced for SQLAlchemy ingest.

    Precedence (low → high):
      per-upload metadata → archived run metadata → push-key metadata → contributor
    """
    meta_tags = dict(user_meta or {})
    meta_forced = {
        **(key_meta or {}),
        "contributor": contributor,
    }
    return meta_tags, meta_forced


def _public_ui_base_url():
    origin = request.headers.get("Origin")
    if origin:
        return origin.rstrip("/")
    referer = request.headers.get("Referer")
    if referer:
        from urllib.parse import urlparse
        parsed = urlparse(referer)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
    return request.url_root.rstrip("/")


def _parse_push_visibility():
    private = request.form.get("private", "").lower() in ("1", "true", "yes")
    vis = request.form.get("visibility")
    if vis is not None:
        try:
            private = int(vis) == 1
        except ValueError:
            pass
    return private


def _parse_push_release_at(private):
    raw = request.form.get("release_at")
    if not raw:
        return None
    try:
        return parse_release_at(raw)
    except ValueError as err:
        raise ValueError(str(err)) from err


def _writer_kwargs(database, meta_tags, meta_forced, private, release_at):
    return dict(
        engine=database.engine,
        meta_tags=meta_tags,
        meta_forced=meta_forced,
        visibility=1 if private else 0,
        release_at=release_at if private else None,
    )


def push_public_routes(bp, app, database):
    """Zip ingestion: how contributors get benchmark data onto the dashboard.

    Protected by a push key (see ``push_admin_routes`` for key issuance), so
    this stays reachable on the public deployment.
    """
    UPLOAD_FOLDER = '/tmp/'

    app.config['UPLOAD_FOLDER'] = os.getenv("UPLOAD_FOLDER", UPLOAD_FOLDER)
    app.config['MAX_CONTENT_LENGTH'] = MAX_ZIP_SIZE

    @bp.after_request
    def mark_legacy_zip_endpoint(response):
        if request.path == "/api/push/zip":
            response.headers["Deprecation"] = "true"
            response.headers["Warning"] = (
                '299 - "/api/push/zip is deprecated; use /api/push/zip/stream"'
            )
            response.headers["Link"] = (
                '</api/push/zip/stream>; rel="successor-version"'
            )
        return response

    @bp.route('/api/push/zip', methods=['POST'])
    def upload_zip_file_legacy():
        """Deprecated non-streaming upload endpoint."""
        push_key = request.form.get('key') or request.headers.get('X-Push-Key')
        if not push_key:
            return jsonify({"status": "ERR", "message": "Push key is required"}), 401

        contributor, key_meta = _resolve_push_key(database, push_key)
        if not contributor:
            return jsonify({"status": "ERR", "message": "Invalid push key"}), 403

        if 'file' not in request.files:
            return jsonify({"status": "ERR", "message": "No file provided"}), 400

        file = request.files['file']

        if file.filename == '':
            return jsonify({"status": "ERR", "message": "No file selected"}), 400

        if file and _allowed_file(file.filename):
            try:
                fd, dest = tempfile.mkstemp(suffix=".zip", dir=app.config['UPLOAD_FOLDER'])
                os.close(fd)
                file.save(dest)

                user_meta = _parse_upload_metadata()
                meta_tags, meta_forced = _build_meta_layers(contributor, key_meta, user_meta)
                private = _parse_push_visibility()
                try:
                    release_at = _parse_push_release_at(private)
                except ValueError as err:
                    return jsonify({"status": "ERR", "message": str(err)}), 400
                share_token = None
                with SQLAlchemy(
                    **_writer_kwargs(database, meta_tags, meta_forced, private, release_at),
                ) as backend:
                    publish_zipped_run(backend, dest, stop_on_exception=True)
                    exec_id = backend._run_id
                    share_token = backend.share_token

                _invalidate_report_cache(database, exec_id)
                if exec_id is not None:
                    refresh_gpu_summary(database.connect)

                os.remove(dest)
                payload = {
                    "status": "OK",
                    "message": f"{file.filename} was pushed by {contributor}",
                }
                if share_token:
                    payload["share_token"] = share_token
                    payload["share_path"] = share_url_for(share_token)
                    payload["share_url"] = share_url_for(
                        share_token, _public_ui_base_url()
                    )
                return jsonify(payload)
            except Exception as err:
                return jsonify({
                    "status": "ERR",
                    "message": f"{str(err)}"
                })

        return jsonify({"status": "ERR", "message": "Only .zip files are allowed"}), 400

    @bp.route('/api/push/zip/stream', methods=['POST'])
    def upload_zip_stream():
        """Push a zip file and stream progress as SSE events."""
        push_key = request.form.get('key') or request.headers.get('X-Push-Key')
        if not push_key:
            return jsonify({"status": "ERR", "message": "Push key is required"}), 401

        contributor, key_meta = _resolve_push_key(database, push_key)
        if not contributor:
            return jsonify({"status": "ERR", "message": "Invalid push key"}), 403

        if 'file' not in request.files:
            return jsonify({"status": "ERR", "message": "No file provided"}), 400

        file = request.files['file']
        if file.filename == '' or not _allowed_file(file.filename):
            return jsonify({"status": "ERR", "message": "Only .zip files are allowed"}), 400

        fd, dest = tempfile.mkstemp(suffix=".zip", dir=app.config['UPLOAD_FOLDER'])
        os.close(fd)
        file.save(dest)

        user_meta = _parse_upload_metadata()
        meta_tags, meta_forced = _build_meta_layers(contributor, key_meta, user_meta)
        private = _parse_push_visibility()
        try:
            release_at = _parse_push_release_at(private)
        except ValueError as err:
            os.remove(dest)
            return jsonify({"status": "ERR", "message": str(err)}), 400

        def generate():
            import time
            import zipfile
            from collections import defaultdict
            from milabench.testing import interleave
            from milabench.utils import multilogger
            from milabench.config import set_run_count

            last_heartbeat = time.monotonic()
            heartbeat_interval = 15

            def maybe_heartbeat():
                nonlocal last_heartbeat
                now = time.monotonic()
                if now - last_heartbeat >= heartbeat_interval:
                    last_heartbeat = now
                    return _sse_heartbeat()
                return None

            try:
                yield _sse_heartbeat()

                with zipfile.ZipFile(dest, "r") as archive:
                    entries = archive.infolist()
                    if len(entries) > MAX_ENTRIES:
                        yield _sse("error", {"status": "ERR", "message": f"Too many entries ({len(entries)} > {MAX_ENTRIES})"})
                        return

                    data = defaultdict(lambda: defaultdict(list))
                    for info in entries:
                        if info.compress_type != zipfile.ZIP_STORED:
                            yield _sse("error", {"status": "ERR", "message": f"Compressed entries are not accepted (use ZIP_STORED)"})
                            return
                        if info.file_size > MAX_ENTRY_SIZE:
                            yield _sse("error", {"status": "ERR", "message": f"Entry {info.filename} too large ({info.file_size} bytes)"})
                            return
                        if info.filename.endswith(".data"):
                            frags = info.filename.split("/")
                            runname = frags[-2]
                            benchname = frags[-1].split(".", maxsplit=1)[0]
                            data[runname][benchname].append(info.filename)

                    yield _sse("info", {"message": f"Found {len(data)} run(s)", "contributor": contributor})

                    pushed_exec_ids = []
                    pushed_share_links = []
                    with SQLAlchemy(
                        **_writer_kwargs(database, meta_tags, meta_forced, private, release_at),
                    ) as backend:
                        with multilogger(backend, stop_on_exception=True) as log:
                            for runname, rundata in data.items():
                                if hasattr(backend, "start_new_run"):
                                    backend.start_new_run()

                                set_run_count(len(data), len(rundata))
                                yield _sse("run", {"name": runname, "benchmarks": len(rundata)})

                                for bench_name, streams in rundata.items():
                                    yield _sse("bench", {"run": runname, "name": bench_name})
                                    try:
                                        gen = interleave(*streams, open_fun=archive.open)
                                        count = 0
                                        for entry in gen:
                                            log(entry)
                                            count += 1
                                            hb = maybe_heartbeat()
                                            if hb:
                                                yield hb
                                        yield _sse("bench_done", {"name": bench_name, "events": count})
                                    except Exception as err:
                                        yield _sse("bench_error", {"name": bench_name, "error": str(err)})

                                if backend._run_id is not None:
                                    pushed_exec_ids.append(backend._run_id)
                                    if backend.share_token:
                                        pushed_share_links.append({
                                            "run": runname,
                                            "share_token": backend.share_token,
                                            "share_path": share_url_for(backend.share_token),
                                            "share_url": share_url_for(
                                                backend.share_token,
                                                _public_ui_base_url(),
                                            ),
                                        })

                    for eid in pushed_exec_ids:
                        _invalidate_report_cache(database, eid)
                    if pushed_exec_ids:
                        refresh_gpu_summary(database.connect)

                done_payload = {
                    "status": "OK",
                    "message": f"{file.filename} pushed by {contributor}",
                }
                if pushed_share_links:
                    done_payload["share_links"] = pushed_share_links
                yield _sse("done", done_payload)

            except Exception as err:
                yield _sse("error", {"status": "ERR", "message": str(err), "traceback": traceback.format_exc()})
            finally:
                if os.path.exists(dest):
                    os.remove(dest)

        return Response(
            stream_with_context(generate()),
            mimetype='text/event-stream',
            headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
        )


def push_admin_routes(bp, session_factory=None):
    """Push-key issuance/listing — an admin manually mints keys and hands
    them out to contributors out-of-band; never exposed on the public site.

    Accepts a ``target`` ('dev' or 'prod', default 'dev'): a key must live
    in the *same* database that will later validate it, so minting a key
    for the public site means writing it directly into prod here.

    ``session_factory(target)`` defaults to ``admin_db.admin_session``
    (real dev/prod Postgres via secrets.toml) — tests inject a fake
    returning an in-memory-SQLite-backed session instead.
    """
    from .admin_db import TARGETS
    if session_factory is None:
        from .admin_db import admin_session as session_factory

    def _session_for(target: str):
        if target not in TARGETS:
            raise ValueError(f"Invalid target {target!r}; expected one of {TARGETS}")
        return session_factory(target)

    @bp.route('/api/push/key/request', methods=['POST'])
    def request_push_key():
        """Generate a new push key for a given name."""
        data = request.json or {}
        name = data.get('name', '').strip()

        if not name:
            return jsonify({"status": "ERR", "message": "Name is required"}), 400

        key_meta, err = _parse_key_metadata(data.get('metadata'))
        if err:
            return err

        try:
            target = data.get('target', 'dev')
            session_cm = _session_for(target)
        except ValueError as verr:
            return jsonify({"status": "ERR", "message": str(verr)}), 400

        with session_cm as sess:
            existing = sess.execute(
                select(PushKey).where(PushKey.name == name)
            ).scalar_one_or_none()

            if existing:
                return jsonify({"status": "ERR", "message": f'Name "{name}" is already taken'}), 409

            key = secrets.token_hex(32)
            push_key = PushKey(name=name, key=key, metadata_=key_meta)
            sess.add(push_key)
            sess.commit()

            return jsonify({
                "status": "OK",
                "name": name,
                "key": key,
                "metadata": key_meta,
                "message": "Save this key - it will not be shown again."
            })

    @bp.route('/api/push/key/list')
    def list_push_keys():
        """List all registered push key names and metadata (without secrets)."""
        try:
            target = request.args.get('target', 'dev')
            session_cm = _session_for(target)
        except ValueError as verr:
            return jsonify({"status": "ERR", "message": str(verr)}), 400

        with session_cm as sess:
            rows = sess.execute(select(PushKey)).scalars().all()
            return jsonify([
                {
                    "name": row.name,
                    "metadata": row.metadata_ if isinstance(row.metadata_, dict) else {},
                }
                for row in rows
            ])


def push_dev_routes(bp, database):
    """Local jobrunner-folder ingestion — depends on the local Slurm job cache."""

    @bp.route('/api/push/folder/<string:jr_job_id>', methods=['GET'])
    def upload_job_folder(jr_job_id: str):
        """Push a job runner folder to the database"""

        from .archive import publish_archived_run

        # the local folder of the cluster the job was submitted to
        bujang = current_app.bujang
        with bujang.use_cluster(jr_job_id=jr_job_id):
            run_folder = bujang.safe_job_path(jr_job_id, "runs")
        failures = []
        success = []

        for run in os.scandir(run_folder):
            try:
                run_path = os.path.join(run_folder, run)

                with SQLAlchemy(engine=database.engine, meta_override={}) as backend:
                    publish_archived_run(backend, run_path, stop_on_exception=True)

                success.append(run.name)

            except Exception as err:
                traceback.print_exc()
                failures.append((run.name, str(err)))

        if success:
            refresh_gpu_summary(database.connect)

        print("DONE")
        return {
            "status": "OK",
            "success": success,
            "failures": failures,
        }


def push_zip_folder(file_path, url='http://localhost:5000/push'):
    #
    # TODO: zip the folder with python and upload it with requests
    #
    import requests

    with open(file_path, 'rb') as f:
        files = {'file': (file_path, f, 'application/zip')}
        response = requests.post(url, files=files)

    print(f"Status Code: {response.status_code}")
    print(response.text)


def push_server(config):
    """Simple push server that takes a zip folder of runs to push to the database"""
    from .blueprints import make_blueprints
    public_bp, dev_bp, admin_bp = make_blueprints()

    database = Database(database_uri())

    app = Flask(__name__)
    app.config.update(config)

    app.extensions["database"] = database
    push_public_routes(public_bp, app, database)
    push_admin_routes(admin_bp)
    push_dev_routes(dev_bp, database)
    app.register_blueprint(public_bp)
    app.register_blueprint(dev_bp)
    app.register_blueprint(admin_bp)

    return app


def main():
    # flask --app milabench.web.push:main run

    # curl -X POST -F "file=@your_file.zip" http://localhost:5000/push

    app = push_server({})
    return app


if __name__ == "__main__":
    main()
