"""Single-host immutable blobs and transactional ownership/version registry."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import uuid
from contextlib import closing, contextmanager

from .models import AnalysisError, Limits, Owner, canonical, digest, now
from .protocol import validate_artifact

HOST_ID = uuid.uuid4().hex  # Single-process host lifetime, never a model parameter.


class BlobConnection(sqlite3.Connection):
    quota_ready = False
    blob_write_marker = None


class AnalysisStore:
    def __init__(self, root: str | Path, limits: Limits | None = None):
        self.root = Path(root).resolve()
        self.limits = limits or Limits()
        self.blobs = self.root / "blobs"
        self.blobs.mkdir(parents=True, exist_ok=True)
        self.database = self.root / "analysis.sqlite3"
        with closing(self._connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS blobs(digest TEXT PRIMARY KEY, size INTEGER NOT NULL, created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS captures(ref TEXT PRIMARY KEY, owner TEXT NOT NULL, digest TEXT NOT NULL, created REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS captures_owner ON captures(owner, created);
                CREATE TABLE IF NOT EXISTS source_views(ref TEXT PRIMARY KEY, owner TEXT NOT NULL,
                    capture TEXT NOT NULL, data TEXT NOT NULL, created REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS source_views_owner ON source_views(owner, created);
                CREATE TABLE IF NOT EXISTS analyses(ref TEXT PRIMARY KEY, owner TEXT NOT NULL, aid TEXT NOT NULL,
                    revision INTEGER NOT NULL, base INTEGER NOT NULL, state TEXT NOT NULL, digest TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS analyses_owner ON analyses(owner, aid, revision);
                CREATE TABLE IF NOT EXISTS heads(owner TEXT NOT NULL, aid TEXT NOT NULL, revision INTEGER NOT NULL, PRIMARY KEY(owner, aid));
                CREATE TABLE IF NOT EXISTS requests(owner TEXT NOT NULL, phase TEXT NOT NULL, key TEXT NOT NULL,
                    digest TEXT NOT NULL, ref TEXT NOT NULL, PRIMARY KEY(owner, phase, key));
                CREATE TABLE IF NOT EXISTS pins(analysis TEXT NOT NULL, capture TEXT NOT NULL, PRIMARY KEY(analysis, capture));
                CREATE TABLE IF NOT EXISTS presentations(owner TEXT NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL,
                    analysis TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(owner,kind,ref));
                CREATE TABLE IF NOT EXISTS publication_proposals(ref TEXT PRIMARY KEY, owner TEXT NOT NULL,
                    analysis TEXT NOT NULL, digest TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS document_checks(owner TEXT NOT NULL, analysis TEXT NOT NULL,
                    content TEXT NOT NULL, width INTEGER NOT NULL, digest TEXT NOT NULL, checked REAL NOT NULL,
                    PRIMARY KEY(owner,analysis,content,width));
                CREATE TABLE IF NOT EXISTS document_check_requirements(owner TEXT NOT NULL, aid TEXT NOT NULL,
                    data TEXT NOT NULL, kind TEXT NOT NULL, declared INTEGER NOT NULL,
                    PRIMARY KEY(owner,aid,data,kind));
                CREATE TABLE IF NOT EXISTS action_runs(ref TEXT PRIMARY KEY, owner TEXT NOT NULL,
                    action TEXT NOT NULL, origin TEXT NOT NULL, data TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS action_runs_owner ON action_runs(owner,origin);
                CREATE TABLE IF NOT EXISTS python_runs(owner TEXT NOT NULL, ref TEXT NOT NULL,
                    digest TEXT NOT NULL, PRIMARY KEY(owner,ref));
                CREATE TABLE IF NOT EXISTS python_pending(owner TEXT NOT NULL, ref TEXT NOT NULL,
                    deadline REAL NOT NULL, PRIMARY KEY(owner,ref));
                CREATE TABLE IF NOT EXISTS semantic_reviews(owner TEXT NOT NULL, key TEXT NOT NULL,
                    digest TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY(owner,key));
                CREATE TABLE IF NOT EXISTS report_reviews(owner TEXT NOT NULL, ref TEXT NOT NULL,
                    analysis TEXT NOT NULL, digest TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY(owner,ref));
                CREATE TABLE IF NOT EXISTS report_review_history(owner TEXT NOT NULL, ref TEXT NOT NULL,
                    digest TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY(owner,ref,digest));
                CREATE TABLE IF NOT EXISTS review_materials(owner TEXT NOT NULL, ref TEXT NOT NULL,
                    digest TEXT NOT NULL, PRIMARY KEY(owner,ref));
                CREATE TABLE IF NOT EXISTS input_sets(owner TEXT NOT NULL, ref TEXT NOT NULL,
                    digest TEXT NOT NULL, PRIMARY KEY(owner,ref));
                CREATE TABLE IF NOT EXISTS turn_progress(owner TEXT NOT NULL, turn_key TEXT NOT NULL,
                    data TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY(owner,turn_key));
                CREATE TABLE IF NOT EXISTS publication_waiters(user_id TEXT NOT NULL, agent_id TEXT NOT NULL,
                    session_id TEXT NOT NULL, turn_key TEXT NOT NULL, PRIMARY KEY(user_id,agent_id,session_id));
                CREATE TABLE IF NOT EXISTS active_analysis_turns(owner TEXT PRIMARY KEY, turn_key TEXT NOT NULL,
                    messages TEXT NOT NULL, digest TEXT, updated REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS native_results(owner TEXT NOT NULL, ref TEXT NOT NULL,
                    turn_key TEXT NOT NULL, sequence INTEGER NOT NULL, digest TEXT NOT NULL, created REAL NOT NULL,
                    PRIMARY KEY(owner,ref));
                CREATE INDEX IF NOT EXISTS native_results_turn ON native_results(owner,turn_key,sequence);
                CREATE TABLE IF NOT EXISTS action_events(id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run TEXT NOT NULL, owner TEXT NOT NULL, status TEXT NOT NULL, code TEXT NOT NULL, at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS maintenance_runs(name TEXT PRIMARY KEY, completed REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS blob_usage(id INTEGER PRIMARY KEY CHECK(id=1), bytes INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS blob_write_commit(id INTEGER PRIMARY KEY CHECK(id=1), marker TEXT NOT NULL);
            """)

    def admit_user_turn(self, owner, turn_key, messages):
        with self._transaction() as db:
            db.execute('INSERT INTO active_analysis_turns VALUES(?,?,?,NULL,?) ON CONFLICT(owner) DO UPDATE SET '
                       'turn_key=excluded.turn_key,messages=excluded.messages,digest=NULL,updated=excluded.updated '
                       'WHERE turn_key<>excluded.turn_key', (owner.key, turn_key, json.dumps(messages, ensure_ascii=False), time.time()))

    def interrupted_turn(self, owner, loaded_key):
        """A result waking an older session snapshot must still belong to the last admitted question."""
        with closing(self._connect()) as db:
            row = db.execute('SELECT turn_key,messages,digest FROM active_analysis_turns WHERE owner=?', (owner.key,)).fetchone()
        if row is None or row['turn_key'] == loaded_key:
            return None
        if row['digest']:
            return self._read(row['digest'])
        return {'messages': json.loads(row['messages'])}

    def watch_publication(self, owner, turn_key, checkpoint=None):
        with self._transaction() as db:
            if checkpoint is not None:
                active = db.execute('SELECT turn_key FROM active_analysis_turns WHERE owner=?', (owner.key,)).fetchone()
                if active and active['turn_key'] != turn_key:
                    return
                if active:
                    blob = self._put(db, checkpoint)
                    db.execute('UPDATE active_analysis_turns SET digest=?,updated=? WHERE owner=?', (blob, time.time(), owner.key))
            db.execute('INSERT INTO publication_waiters VALUES(?,?,?,?) ON CONFLICT(user_id,agent_id,session_id) '
                       'DO UPDATE SET turn_key=excluded.turn_key',
                       (owner.user_id, owner.agent_id, owner.session_id, turn_key))

    def waiting_publications(self):
        with closing(self._connect()) as db:
            return [(Owner(row[0], row[1], row[2]), row[3]) for row in
                    db.execute('SELECT user_id,agent_id,session_id,turn_key FROM publication_waiters')]

    def unwatch_publication(self, owner, turn_key):
        with self._transaction() as db:
            db.execute('DELETE FROM publication_waiters WHERE user_id=? AND agent_id=? AND session_id=? AND turn_key=?',
                       (owner.user_id, owner.agent_id, owner.session_id, turn_key))

    def _connect(self):
        db = sqlite3.connect(self.database, timeout=30, factory=BlobConnection)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @contextmanager
    def _transaction(self, *, connection=None):
        db = connection if connection is not None else self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            db.quota_ready = False
            db.blob_write_marker = None
            yield db
            if db.blob_write_marker is not None:
                db.execute("INSERT INTO blob_write_commit VALUES(1,?) ON CONFLICT(id) DO UPDATE SET marker=excluded.marker",
                           (db.blob_write_marker.name,))
            db.commit()
            if db.blob_write_marker is not None:
                try:
                    db.blob_write_marker.unlink(missing_ok=True)
                except OSError:
                    # The quota and its marker receipt are already committed. The next writer can remove the file.
                    pass
        except BaseException:
            db.rollback()
            raise
        finally:
            if connection is None:
                db.close()

    def _blob_path(self, content_digest: str) -> Path:
        if len(content_digest) != 64 or any(c not in "0123456789abcdef" for c in content_digest):
            raise AnalysisError("CORRUPT_RECORD", "分析内容登记异常。")
        path = self.blobs / (content_digest + ".json")
        if path.resolve().parent != self.blobs.resolve() or path.is_symlink():
            raise AnalysisError("UNSAFE_PATH", "分析内容路径不属于存储目录。")
        return path

    def _blob_usage(self, db, reconcile=False):
        """O(1) quota reads; a crash/rollback marker requests one physical reconciliation under the DB lock."""
        row = db.execute("SELECT bytes FROM blob_usage WHERE id=1").fetchone()
        if not db.quota_ready or reconcile:
            stale = {path.name: path for path in self.root.glob('blob-write-*.pending') if path != db.blob_write_marker}
            if stale:
                # BEGIN IMMEDIATE excludes other live mutations. Another writer may still be cleaning up after commit.
                committed = db.execute("SELECT marker FROM blob_write_commit WHERE id=1").fetchone()
                if committed is not None and committed[0] in stale:
                    stale.pop(committed[0]).unlink(missing_ok=True)
            if row is None or stale or reconcile:
                used = sum(path.stat().st_size for path in self.blobs.iterdir() if path.is_file())
                db.execute("INSERT INTO blob_usage VALUES(1,?) ON CONFLICT(id) DO UPDATE SET bytes=excluded.bytes", (used,))
                # Retain markers until commit; rollback must request reconciliation again.
                if stale:
                    self._mark_blob_write(db)
                    for path in stale.values():
                        path.unlink(missing_ok=True)
                row = (used,)
            db.quota_ready = True
        return row[0]

    def _mark_blob_write(self, db):
        if db.blob_write_marker is None:
            path = self.root / ('blob-write-' + uuid.uuid4().hex + '.pending')
            with path.open('xb') as stream:
                stream.write(b'filesystem mutation may outlive the sqlite transaction')
                stream.flush()
                os.fsync(stream.fileno())
            db.blob_write_marker = path

    def _put(self, db, data: dict, max_bytes=None) -> str:
        content = canonical(data)
        if len(content) > (self.limits.max_artifact_bytes if max_bytes is None else max_bytes):
            raise AnalysisError("INPUT_TOO_LARGE", "分析输入超过配置上限；未保存截断内容。")
        content_digest = hashlib.sha256(content).hexdigest()
        path = self._blob_path(content_digest)
        used = self._blob_usage(db)
        if path.exists():
            if path.read_bytes() != content:
                raise AnalysisError("DIGEST_MISMATCH", "已保存的分析内容被修改。")
        else:
            if used + len(content) > self.limits.max_store_bytes:
                raise AnalysisError("STORE_FULL", "分析存储达到配额，已发布依据仍保留。")
            self._mark_blob_write(db)
            fd, temporary = tempfile.mkstemp(prefix="pending-", dir=self.blobs)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
                db.execute("UPDATE blob_usage SET bytes=bytes+? WHERE id=1", (len(content),))
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        db.execute("INSERT OR IGNORE INTO blobs VALUES(?,?,?)", (content_digest, len(content), time.time()))
        return content_digest

    def _read(self, content_digest: str) -> dict:
        try:
            content = self._blob_path(content_digest).read_bytes()
        except FileNotFoundError as exc:
            raise AnalysisError("MISSING_CONTENT", "已登记的分析内容不可用。") from exc
        if len(content) > max(self.limits.max_receipt_bytes, self.limits.max_artifact_bytes) or hashlib.sha256(content).hexdigest() != content_digest:
            raise AnalysisError("DIGEST_MISMATCH", "分析内容与登记摘要不一致。")
        return json.loads(content)

    @staticmethod
    def _request(db, owner, phase, key, request_digest):
        if not isinstance(key, str) or not key or len(key) > 256:
            raise AnalysisError("INVALID_REQUEST_KEY", "需要非空且有界的幂等请求标识。")
        row = db.execute("SELECT * FROM requests WHERE owner=? AND phase=? AND key=?", (owner.key, phase, key)).fetchone()
        if row and row["digest"] != request_digest:
            raise AnalysisError("REQUEST_CONFLICT", "同一个请求标识不能用于不同的分析内容。")
        return row["ref"] if row else None

    def capture(self, owner: Owner, data: dict) -> str:
        payload = {**data, **owner.fields(), "captureEncoding": "tool-response-json/utf-8"}
        ref = "cap_" + digest({"owner": owner.key, "payload": payload})
        payload["captureRef"] = ref
        with self._transaction() as db:
            row = db.execute("SELECT digest FROM captures WHERE ref=? AND owner=?", (ref, owner.key)).fetchone()
            if row:
                self._read(row["digest"])
                return ref
            blob = self._put(db, payload, self.limits.max_receipt_bytes)
            db.execute("INSERT INTO captures VALUES(?,?,?,?)", (ref, owner.key, blob, time.time()))
        return ref

    def find_request(self, owner, phase, key, request_digest):
        with closing(self._connect()) as db:
            return self._request(db, owner, phase, key, request_digest)

    def save_input_set(self, owner, record):
        ref = 'inputs_' + digest([owner.key, record])[:32]
        with self._transaction() as db:
            blob = self._put(db, record)
            db.execute('INSERT OR IGNORE INTO input_sets VALUES(?,?,?)', (owner.key, ref, blob))
            for capture in record.get('captureRefs', []):
                if not db.execute('SELECT 1 FROM captures WHERE owner=? AND ref=?', (owner.key, capture)).fetchone():
                    raise AnalysisError('INPUT_SET_SOURCE_MISSING', '冻结输入的来源不属于当前会话。')
                db.execute('INSERT OR IGNORE INTO pins VALUES(?,?)', (ref, capture))
        return ref

    def get_input_set(self, owner, ref):
        with closing(self._connect()) as db:
            row = db.execute('SELECT digest FROM input_sets WHERE owner=? AND ref=?', (owner.key, ref)).fetchone()
        if row is None:
            raise AnalysisError('INPUT_SET_NOT_FOUND', '输入集合不存在或不属于当前会话。')
        return self._read(row['digest'])

    def get_semantic_review(self, owner, key):
        """按当前会话和审查材料摘要复用结果，不依赖后台调用所在实例的内存。"""
        cutoff = time.time() - self.limits.retention_seconds
        with closing(self._connect()) as db:
            row = db.execute("SELECT digest FROM semantic_reviews WHERE owner=? AND key=? AND created>=?",
                             (owner.key, key, cutoff)).fetchone()
        return self._read(row['digest']) if row else None

    def turn_progress(self, owner, turn_key, update=None):
        """同一用户问题共用执行进度；后台续跑、实例重建不重置统计与补做次数。"""
        connection = closing(self._connect()) if update is None else self._transaction()
        with connection as db:
            row = db.execute('SELECT data FROM turn_progress WHERE owner=? AND turn_key=?',
                             (owner.key, turn_key)).fetchone()
            progress = json.loads(row['data']) if row else {}
            if update is not None:
                update(progress)
                db.execute('INSERT OR REPLACE INTO turn_progress VALUES(?,?,?,?)',
                           (owner.key, turn_key, json.dumps(progress, ensure_ascii=False, allow_nan=False), time.time()))
        return progress

    def save_native_result(self, owner, turn_key, sequence, call, response, elapsed_ms):
        """保存原生分析工具的真实回执；通知只携带索引，不承担结果真实性。"""
        ref = 'native_' + digest([owner.key, turn_key, call.id])
        record = {'turnKey': turn_key, 'sequence': sequence, 'toolCallId': call.id,
                  'toolName': call.name, 'input': call.input, 'response': response.model_dump(mode='json'),
                  'elapsedMs': elapsed_ms}
        with self._transaction() as db:
            existing = db.execute('SELECT digest FROM native_results WHERE owner=? AND ref=?',
                                  (owner.key, ref)).fetchone()
            if not existing:
                blob = self._put(db, record)
                db.execute('INSERT INTO native_results VALUES(?,?,?,?,?,?)',
                           (owner.key, ref, turn_key, sequence, blob, time.time()))
        return ref

    def native_results(self, owner, turn_key, ref=None):
        """按发起顺序恢复本轮回执，严格限定用户、智能体、会话和当前问题。"""
        with closing(self._connect()) as db:
            sql = 'SELECT ref,digest FROM native_results WHERE owner=? AND turn_key=?'
            params = [owner.key, turn_key]
            if ref is not None:
                sql += ' AND ref=?'
                params.append(ref)
            rows = db.execute(sql + ' ORDER BY sequence', params).fetchall()
        return [{**self._read(row['digest']), 'receiptRef': row['ref']} for row in rows]

    def save_semantic_review(self, owner, key, verdict):
        """只登记已完成且通过结构校验的审查；超时和执行失败不写成通过。"""
        with self._transaction() as db:
            existing = db.execute("SELECT digest,created FROM semantic_reviews WHERE owner=? AND key=?",
                                  (owner.key, key)).fetchone()
            if existing and existing['created'] >= time.time() - self.limits.retention_seconds:
                previous = self._read(existing['digest'])
                incomplete = ('PENDING', 'UNAVAILABLE', 'NOT_REVIEWED')
                # An unavailable attempt is not a completed verdict. A later
                # completed review may replace it, but never replace the first
                # completed verdict or downgrade it after another timeout.
                if previous.get('status') not in incomplete or verdict.get('status') in incomplete:
                    return previous
            blob = self._put(db, verdict)
            db.execute("INSERT OR REPLACE INTO semantic_reviews VALUES(?,?,?,?)",
                       (owner.key, key, blob, time.time()))
            # 同会话只保留最近材料，内容文件由统一清理逻辑处理。
            db.execute("DELETE FROM semantic_reviews WHERE owner=? AND key NOT IN "
                       "(SELECT key FROM semantic_reviews WHERE owner=? ORDER BY created DESC LIMIT 128)",
                       (owner.key, owner.key))
        return verdict

    def get_capture(self, owner: Owner, ref: str) -> dict:
        with closing(self._connect()) as db:
            row = db.execute("SELECT digest FROM captures WHERE ref=? AND owner=?", (ref, owner.key)).fetchone()
        if not row:
            raise AnalysisError("NOT_FOUND", "当前会话没有该输入引用。")
        return self._read(row["digest"])

    def save_source_view(self, owner: Owner, record: dict) -> dict:
        """Immutable selector index; the original capture remains the only data copy."""
        return self.save_source_views(owner, [record])[0]

    def save_source_views(self, owner: Owner, records: list[dict]) -> list[dict]:
        """Check each capture once and atomically register its column selectors."""
        values = []
        with self._transaction() as db:
            for capture in dict.fromkeys(record['selection']['captureRef'] for record in records):
                row = db.execute('SELECT digest FROM captures WHERE ref=? AND owner=?', (capture, owner.key)).fetchone()
                if row is None:
                    raise AnalysisError('NOT_FOUND', '当前会话没有该输入引用。')
                self._read(row['digest'])
            for record in records:
                capture = record['selection']['captureRef']
                ref = 'src_' + digest([owner.key, record['selection']])[:32]
                value = {**record, 'sourceRef': ref, 'sourceViewVersion': 2}
                db.execute('INSERT OR IGNORE INTO source_views VALUES(?,?,?,?,?)',
                           (ref, owner.key, capture, json.dumps(value, ensure_ascii=False, allow_nan=False), time.time()))
                saved = db.execute('SELECT data FROM source_views WHERE ref=? AND owner=?', (ref, owner.key)).fetchone()
                persisted = json.loads(saved['data'])
                if persisted.get('sourceViewVersion', 1) == 1:
                    # The selector and its reference are immutable. Version two
                    # derives the display label from rows belonging to this column.
                    persisted.update(label=value['label'], sourceViewVersion=2)
                    db.execute('UPDATE source_views SET data=? WHERE ref=? AND owner=?',
                               (json.dumps(persisted, ensure_ascii=False, allow_nan=False), ref, owner.key))
                values.append(persisted)
        return values

    def pin_source_views(self, owner: Owner, references):
        records = [self.get_source_view(owner, ref) for ref in references]
        with self._transaction() as db:
            for record in records:
                db.execute('INSERT OR IGNORE INTO pins VALUES(?,?)',
                           (record['sourceRef'], record['selection']['captureRef']))

    def get_source_view(self, owner: Owner, ref: str) -> dict:
        with closing(self._connect()) as db:
            row = db.execute('SELECT capture,data FROM source_views WHERE ref=? AND owner=?', (ref, owner.key)).fetchone()
        if row is None:
            raise AnalysisError('UNKNOWN_SOURCE_REF', '来源引用不属于当前会话；使用 AnalysisTask(sources) 返回的引用。')
        self.get_capture(owner, row['capture'])
        return json.loads(row['data'])

    def list_captures(self, owner: Owner, offset=0, limit=100, *, newest_first=False) -> dict:
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= self.limits.page_size:
            raise AnalysisError("INVALID_PAGE", "分页参数超出范围。")
        with closing(self._connect()) as db:
            total = db.execute("SELECT COUNT(*) FROM captures WHERE owner=?", (owner.key,)).fetchone()[0]
            order = 'created DESC, rowid DESC' if newest_first else 'created,ref'
            rows = db.execute(f"SELECT ref,digest FROM captures WHERE owner=? ORDER BY {order} LIMIT ? OFFSET ?", (owner.key, limit, offset)).fetchall()
        items = []
        for row in rows:
            value = self._read(row["digest"])
            items.append({k: value.get(k) for k in ("captureRef", "toolName", "originalToolName", "capturedAt", "captureState", "receiptSummary")})
        return {"items": items, "total": total, "nextOffset": offset + len(items) if offset + len(items) < total else None}

    def list_results(self, owner: Owner, offset: int, limit: int) -> dict:
        from .models import bounded_page
        bounded_page([], offset, limit, self.limits.page_size)
        with closing(self._connect()) as db:
            total = db.execute('SELECT COUNT(*) FROM analyses WHERE owner=?', (owner.key,)).fetchone()[0]
            rows = db.execute('SELECT ref FROM analyses WHERE owner=? ORDER BY rowid LIMIT ? OFFSET ?',
                              (owner.key, limit, offset)).fetchall()
        items = []
        for row in rows:
            artifact = self.get_analysis(owner, row['ref'])
            scope = artifact['scope']
            items.append({'analysisRef': artifact['analysisRef'], 'publicationState': artifact['publicationState'],
                          'label': scope.get('label'), 'selectionReason': scope.get('selectionReason'),
                          'createdAt': artifact['createdAt'], 'memberCount': len(scope.get('members', [])),
                          'factCount': len(artifact['facts']), 'reportTopics': [
                              {k:t[k] for k in ('title','question')} for t in scope.get('reportTopics', [])],
                          'nextSection': 'summary'})
        return {'items': items, 'total': total, 'offset': offset,
                'nextOffset': offset+len(items) if offset+len(items)<total else None}

    def get_analysis(self, owner: Owner, ref: str) -> dict:
        with closing(self._connect()) as db:
            row = db.execute("SELECT digest FROM analyses WHERE ref=? AND owner=?", (ref, owner.key)).fetchone()
        if not row:
            raise AnalysisError("NOT_FOUND", "当前会话没有该分析引用。")
        artifact = self._read(row["digest"])
        validate_artifact(artifact, historical=True)
        return artifact

    def save_python_run(self, owner, ref, record):
        """执行状态独立留存；失败和取消不创建可交付的分析版本。"""
        with self._transaction() as db:
            for value in record.get('fileInputs', []):
                if value.get('provenance') == 'BUDGET_FORM':
                    capture_ref = value.get('captureRef')
                    if not db.execute('SELECT 1 FROM captures WHERE ref=? AND owner=?', (capture_ref, owner.key)).fetchone():
                        raise AnalysisError('NOT_FOUND', '网格执行引用了本会话以外的输入。')
                    db.execute('INSERT OR IGNORE INTO pins VALUES(?,?)', (ref, capture_ref))
            blob = self._put(db, {**record, **owner.fields()})
            db.execute('INSERT INTO python_runs VALUES(?,?,?) ON CONFLICT(owner,ref) DO UPDATE SET digest=excluded.digest',
                       (owner.key, ref, blob))
            if record.get('status') == 'RUNNING' and record.get('executionDeadline'):
                db.execute('INSERT INTO python_pending VALUES(?,?,?) ON CONFLICT(owner,ref) DO UPDATE SET deadline=excluded.deadline',
                           (owner.key, ref, record['executionDeadline']))
            else:
                db.execute('DELETE FROM python_pending WHERE owner=? AND ref=?', (owner.key, ref))

    def recover_expired_python(self, timestamp=None):
        """Expired RUNNING attempts never become successes after host restart."""
        from .execution_recovery import recover_expired_runs
        return recover_expired_runs(self, time.time() if timestamp is None else timestamp)

    def get_python_run(self, owner, ref):
        with closing(self._connect()) as db:
            row = db.execute('SELECT digest FROM python_runs WHERE owner=? AND ref=?', (owner.key, ref)).fetchone()
        if not row:
            raise AnalysisError('NOT_FOUND', '当前会话没有该 Python 执行记录。')
        return self._read(row['digest'])

    def complete_python_request(self, owner, key, request_digest, run_ref):
        """文件独立分析也有幂等完成记录；失败运行仍可通过执行标识读取。"""
        with self._transaction() as db:
            existing = self._request(db, owner, 'python', key, request_digest)
            if existing:
                return existing
            db.execute('INSERT INTO requests VALUES(?,?,?,?,?)', (owner.key, 'python', key, request_digest, run_ref))
        return run_ref

    def _analysis_head(self, db, owner, aid):
        """读取同一会话、同一分析的最新发布版本。"""
        return db.execute("SELECT a.* FROM heads h JOIN analyses a ON a.owner=h.owner "
                          "AND a.aid=h.aid AND a.revision=h.revision WHERE h.owner=? AND h.aid=?",
                          (owner.key, aid)).fetchone()

    def _summary_continues(self, db, owner, base, head):
        """仅允许越过自身证据的自动数据摘要，不覆盖另一份已完成的分析。"""
        if head is None:
            return False
        summary = self._read(head['digest'])
        if summary.get('hostSummary', {}).get('content') != 'SOURCE_FACTS_ONLY':
            return False
        source_ref = summary.get('baseAnalysisRef')
        source = db.execute("SELECT * FROM analyses WHERE owner=? AND aid=? AND ref=?",
                            (owner.key, base['aid'], source_ref)).fetchone()
        if source is None:
            return False
        from .closeout_content import evidence_digest
        if evidence_digest(summary) != evidence_digest(self._read(source['digest'])):
            return False
        # 摘要的原草稿必须是本次续建的自身或祖先。仅共享更早祖先的另一分支不算。
        current, visited = base, set()
        while current is not None and current['ref'] not in visited:
            if current['ref'] == source_ref:
                return True
            visited.add(current['ref'])
            parent = self._read(current['digest']).get('baseAnalysisRef')
            current = db.execute("SELECT * FROM analyses WHERE owner=? AND aid=? AND ref=?",
                                 (owner.key, base['aid'], parent)).fetchone()
        return False

    def _version_conflict(self, db, owner, row, head):
        resumable = self._summary_continues(db, owner, row, head)
        return AnalysisError('VERSION_CONFLICT', '已有更新的发布结果，请基于最新内容继续修改；服务自动生成下一版。', {
            'analysisRef': row['ref'],
            'currentRevision': head['revision'] if head else 0,
            'latestPublishedAnalysisRef': head['ref'] if head else None,
            'requiresBuild': not resumable,
            'nextAction': 'RETRY_PREVIEW' if resumable else 'REBUILD_FROM_LATEST_PUBLISHED',
        })

    def _continuation_revision(self, db, owner, base):
        revision = base['revision'] if base['state'] == 'PUBLISHED' else base['base']
        head = self._analysis_head(db, owner, base['aid'])
        if revision == (head['revision'] if head else 0):
            return revision
        if self._summary_continues(db, owner, base, head):
            return head['revision']
        raise self._version_conflict(db, owner, base, head)

    def continuation_revision(self, owner: Owner, ref: str) -> int:
        """构建或预览前检查续建基准，避免完成计算和模型审查后才发现冲突。"""
        with closing(self._connect()) as db:
            base = db.execute("SELECT * FROM analyses WHERE owner=? AND ref=?", (owner.key, ref)).fetchone()
            if base is None:
                raise AnalysisError('NOT_FOUND', '当前会话没有该分析引用。')
            return self._continuation_revision(db, owner, base)

    def check_publication_base(self, owner: Owner, ref: str, expected_base: int):
        """正式发布仍要求精确版本匹配；预检查不替代事务中的并发检查。"""
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM analyses WHERE owner=? AND ref=?", (owner.key, ref)).fetchone()
            if row is None:
                raise AnalysisError('NOT_FOUND', '当前会话没有该分析引用。')
            head = self._analysis_head(db, owner, row['aid'])
            if type(expected_base) is not int or expected_base != row['base'] or expected_base != (head['revision'] if head else 0):
                raise self._version_conflict(db, owner, row, head)

    def build(self, owner: Owner, request: dict, artifact: dict, key: str, base_ref: str | None) -> dict:
        request_digest = digest(request)
        with self._transaction() as db:
            reused = self._request(db, owner, "build", key, request_digest)
            if reused:
                return self.get_analysis(owner, reused)
            if base_ref:
                base = db.execute("SELECT * FROM analyses WHERE owner=? AND ref=?", (owner.key, base_ref)).fetchone()
                if not base:
                    raise AnalysisError("INVALID_BASE", "重建必须引用本会话实际存在的分析草稿或已发布版本。")
                validate_artifact(self._read(base["digest"]), historical=True)
                aid = base['aid']
                base_revision = self._continuation_revision(db, owner, base)
                revision = db.execute("SELECT MAX(revision)+1 FROM analyses WHERE owner=? AND aid=?", (owner.key, aid)).fetchone()[0]
            else:
                aid, base_revision, revision = "ana_" + uuid.uuid4().hex, 0, 1
            ref = f"{aid}:{revision}"
            result = {**artifact, **owner.fields(), "analysisId": aid, "analysisRef": ref,
                      "revision": revision, "baseRevision": base_revision, "createdAt": now(), "publicationState": "DRAFT"}
            result.pop('reportDelivery', None)
            # 血缘取自本次已校验的基准，不继承复制对象中的过期父引用。
            if base_ref:
                result['baseAnalysisRef'] = base_ref
            else:
                result.pop('baseAnalysisRef', None)
            validate_artifact(result)
            blob = self._put(db, result)
            for capture_ref in result["captureRefs"]:
                if not db.execute("SELECT 1 FROM captures WHERE ref=? AND owner=?", (capture_ref, owner.key)).fetchone():
                    raise AnalysisError("NOT_FOUND", "分析引用了本会话以外的输入。")
                db.execute("INSERT INTO pins VALUES(?,?)", (ref, capture_ref))
            db.execute("INSERT INTO analyses VALUES(?,?,?,?,?,?,?)", (ref, owner.key, aid, revision, base_revision, "DRAFT", blob))
            db.execute("INSERT INTO requests VALUES(?,?,?,?,?)", (owner.key, "build", key, request_digest, ref))
        return result

    def publish(self, owner: Owner, ref: str, result: dict, request: dict, key: str, expected_base: int) -> dict:
        request_digest = digest(request)
        with self._transaction() as db:
            reused = self._request(db, owner, "publish", key, request_digest)
            if reused:
                return self.get_analysis(owner, reused)
            row = db.execute("SELECT * FROM analyses WHERE ref=? AND owner=?", (ref, owner.key)).fetchone()
            if not row:
                raise AnalysisError("NOT_FOUND", "当前会话没有该分析引用。")
            if row["state"] != "DRAFT":
                raise AnalysisError("IMMUTABLE_VERSION", "已发布版本不可覆盖，请使用原请求重试或创建新版本。")
            head = self._analysis_head(db, owner, row['aid'])
            current = head['revision'] if head else 0
            if type(expected_base) is not int or expected_base != row["base"] or current != expected_base:
                raise self._version_conflict(db, owner, row, head)
            # Do not trust a caller to change identity or numerical facts on publish.
            original = self._read(row["digest"])
            expected = original
            if result.get('methodRevisions') != original.get('methodRevisions'):
                # Re-derive the permitted plan change from the stored execution
                # and request. Never whitelist arbitrary plan/result mutations.
                from copy import deepcopy
                from .completion import apply_publication_completion
                expected = deepcopy(original)
                apply_publication_completion(expected, request)
                if result.get('methodRevisions') != expected.get('methodRevisions'):
                    raise AnalysisError('IMMUTABLE_FACTS', '方法修订必须来自已保存执行和本次明确请求。')
            if result.get('freeDocument'):
                from .plan_revisions import delivery_calculation_status
                report_basis = {**expected, 'freeDocument': result['freeDocument'],
                                'workRefs': expected.get('workRefs', []) if request.get('workRefs') is None else request['workRefs']}
                expected = {**expected, 'calculationValidation': delivery_calculation_status(report_basis)}
            for field in set(expected) - {"claims", "viewPlan", "findings", "actions", "technicalDetails",
                                          "workRefs", "unresolvedItems", "partialReason"}:
                if expected[field] != result.get(field):
                    raise AnalysisError("IMMUTABLE_FACTS", "发布不能改变已构建的事实和范围。")
            for capture_ref in original["captureRefs"]:
                self.get_capture(owner, capture_ref)
            result = {**result, "publicationState": "PUBLISHED", "publishedAt": now()}
            validate_artifact(result)
            # Reject content that no supported card/report reader can render
            # before committing either publication or an action result.
            from .actions import projection
            projection(result)
            blob = self._put(db, result)
            db.execute("UPDATE analyses SET state='PUBLISHED',digest=? WHERE ref=?", (blob, ref))
            db.execute("INSERT INTO heads VALUES(?,?,?) ON CONFLICT(owner,aid) DO UPDATE SET revision=excluded.revision", (owner.key, row["aid"], row["revision"]))
            db.execute("INSERT INTO requests VALUES(?,?,?,?,?)", (owner.key, "publish", key, request_digest, ref))
            if result.get("actionRunRef"):
                from .actions import outcome, resolve
                run = self._run(db, owner, result["actionRunRef"])
                if run["status"] != "RUNNING" or run.get("resultAnalysisRef"):
                    raise AnalysisError("ACTION_NOT_RUNNING", "行动已结束或已关联结果，不能重复发布。")
                origin, action = resolve(self, owner, run["actionRef"])
                state, code = outcome(result, action, origin)
                run["resultAnalysisRef"] = ref
                self._write_run(db, owner, run, state, code)
        return result

    def _run(self, db, owner, ref):
        row = db.execute("SELECT data FROM action_runs WHERE owner=? AND ref=?", (owner.key, ref)).fetchone()
        if not row:
            raise AnalysisError("NOT_FOUND", "本会话没有该追查记录。")
        return json.loads(row[0])

    def _write_run(self, db, owner, run, status, code):
        from .actions import RUN_STATES
        if status not in RUN_STATES:
            raise AnalysisError("INVALID_ACTION_STATE", "未知的追查状态。")
        if status == "COMPLETED" and not db.execute("SELECT 1 FROM analyses WHERE owner=? AND ref=? AND state='PUBLISHED'", (owner.key, run.get("resultAnalysisRef"))).fetchone():
            raise AnalysisError("ACTION_RESULT_REQUIRED", "行动完成必须关联本会话已发布的结果。")
        run["status"], run["updatedAt"] = status, now()
        run["diagnostics"] = (run.get("diagnostics", []) + [{"code": code, "at": run["updatedAt"]}])[-30:]
        db.execute("UPDATE action_runs SET data=? WHERE ref=? AND owner=?", (canonical(run).decode(), run["actionRunId"], owner.key))
        db.execute("INSERT INTO action_events(run,owner,status,code,at) VALUES(?,?,?,?,?)", (run["actionRunId"], owner.key, status, code, run["updatedAt"]))
        return run

    def start_action_run(self, owner, action, key, turn_ref, runnable):
        identity = digest({"actionRef": action["actionRef"], "goal": action["goal"], "policy": action["policy"]})
        with self._transaction() as db:
            old = self._request(db, owner, "followup", key, identity)
            if old:
                return self._run(db, owner, old)
            previous = db.execute("SELECT data FROM action_runs WHERE owner=? AND action=? ORDER BY rowid DESC LIMIT 1", (owner.key, action["actionRef"])).fetchone()
            if previous and json.loads(previous[0])["turnRef"] == turn_ref:
                raise AnalysisError("NO_NEW_EVIDENCE", "同一回合已登记该行动，请复用原 requestKey，不重复启动。")
            if db.execute("SELECT COUNT(*) FROM action_runs WHERE owner=?", (owner.key,)).fetchone()[0] >= 1000:
                raise AnalysisError("ACTION_LIMIT", "当前会话追查记录已达上限，历史结果继续保留。")
            run = {"schemaVersion": 1, "actionRunId": "run_" + uuid.uuid4().hex,
                   "actionRef": action["actionRef"], "originAnalysisRef": action["actionRef"].split("#")[0],
                   "requestKey": key, "turnRef": turn_ref, "hostId": HOST_ID, "status": "PROPOSED", "createdAt": now(),
                   "newCaptureRefs": [], "resultAnalysisRef": None, "diagnostics": []}
            db.execute("INSERT INTO action_runs VALUES(?,?,?,?,?)", (run["actionRunId"], owner.key, run["actionRef"], run["originAnalysisRef"], canonical(run).decode()))
            db.execute("INSERT INTO requests VALUES(?,?,?,?,?)", (owner.key, "followup", key, identity, run["actionRunId"]))
            return self._write_run(db, owner, run, "RUNNING" if runnable else "AWAITING_INPUT", "FOLLOWUP_STARTED" if runnable else "CAPABILITY_OR_INPUT_UNAVAILABLE")

    def get_action_run(self, owner, ref):
        with closing(self._connect()) as db:
            run = self._run(db, owner, ref)
        return self._recover_foreign_host(owner, run)

    def _recover_foreign_host(self, owner, run):
        if run["status"] == "RUNNING" and run.get("hostId") != HOST_ID:
            return self.update_action_run(owner, run["actionRunId"], "PARTIAL", "HOST_RESTART_WITHOUT_RESULT", only_running=True)
        return run

    def list_action_runs(self, owner, origin=None):
        with closing(self._connect()) as db:
            rows = db.execute("SELECT data FROM action_runs WHERE owner=? AND (? IS NULL OR origin=?) ORDER BY rowid", (owner.key, origin, origin)).fetchall()
        return [self._recover_foreign_host(owner, json.loads(row[0])) for row in rows]

    def update_action_run(self, owner, ref, status, code, only_running=False):
        with self._transaction() as db:
            run = self._run(db, owner, ref)
            if run["status"] == "COMPLETED" or (only_running and run["status"] != "RUNNING"):
                return run
            return self._write_run(db, owner, run, status, code)

    def record_action_capture(self, owner, ref, capture_ref, state):
        self.get_capture(owner, capture_ref)
        with self._transaction() as db:
            run = self._run(db, owner, ref)
            if run["status"] == "COMPLETED":
                return
            if capture_ref in run["newCaptureRefs"]:
                return
            if len(run["newCaptureRefs"]) >= 1000:
                self._write_run(db, owner, run, "PARTIAL" if run["status"] == "RUNNING" else run["status"], "ACTION_CAPTURE_LIMIT")
                return
            run["newCaptureRefs"].append(capture_ref)
            db.execute("INSERT OR IGNORE INTO pins VALUES(?,?)", (ref, capture_ref))
            failed = str(state).upper() not in ("SUCCESS", "SUCCEEDED")
            # A failed read may still be recovered within this turn. Keep the
            # failure as an event; only a published verified result can complete.
            self._write_run(db, owner, run, run["status"], "CAPTURE_FAILED" if failed else "CAPTURE_SAVED" if run["status"] == "RUNNING" else "CAPTURE_SAVED_AFTER_END")

    def recover_action_runs(self, owner):
        # Called when a new host reply runtime starts. Never synthesize success.
        for run in self.list_action_runs(owner):
            if run["status"] == "RUNNING":
                self.update_action_run(owner, run["actionRunId"], "PARTIAL", "HOST_RESTART_OR_PREVIOUS_TURN_INTERRUPTED", only_running=True)

    def save_review_material(self, owner, ref, prompt, payload):
        from .review_request import ReviewRequest
        if isinstance(payload, ReviewRequest): payload = payload.stored()
        with self._transaction() as db:
            blob = self._put(db, {'prompt': prompt, 'payload': payload})
            old = db.execute('SELECT digest FROM review_materials WHERE owner=? AND ref=?', (owner.key, ref)).fetchone()
            if old and old['digest'] != blob:
                raise AnalysisError('IMMUTABLE_REVIEW_INPUT', '同一审查材料引用不能改变原始输入。')
            db.execute('INSERT OR IGNORE INTO review_materials VALUES(?,?,?)', (owner.key, ref, blob))

    def get_review_material(self, owner, ref):
        with closing(self._connect()) as db:
            row = db.execute('SELECT digest FROM review_materials WHERE owner=? AND ref=?', (owner.key, ref)).fetchone()
        if not row:
            raise AnalysisError('REVIEW_MATERIAL_UNAVAILABLE', '该版本未保存可恢复的审查材料，不能冒充已经完成。')
        result = self._read(row['digest'])
        from .review_request import make_review_request
        if isinstance(result.get('payload'), dict) and result['payload'].get('format') == 'REVIEW_REQUEST_MARKDOWN_V1':
            result['payload'] = make_review_request(result['payload'])
        return result

    def save_report_review(self, owner, ref, analysis_ref, record):
        self.get_analysis(owner, analysis_ref)
        if record.get('analysisRef') != analysis_ref or record.get('reviewRef') != ref:
            raise AnalysisError('INVALID_REVIEW_VERSION', '审查记录必须绑定同一分析及报告版本。')
        with self._transaction() as db:
            old = db.execute('SELECT analysis FROM report_reviews WHERE owner=? AND ref=?', (owner.key, ref)).fetchone()
            if old and old['analysis'] != analysis_ref:
                raise AnalysisError('INVALID_REVIEW_VERSION', '审查记录不能跨报告版本覆盖。')
            blob = self._put(db, record)
            db.execute('INSERT INTO report_reviews VALUES(?,?,?,?,?) ON CONFLICT(owner,ref) '
                       'DO UPDATE SET digest=excluded.digest,updated=excluded.updated',
                       (owner.key, ref, analysis_ref, blob, time.time()))
            db.execute('INSERT OR IGNORE INTO report_review_history VALUES(?,?,?,?)',
                       (owner.key, ref, blob, time.time()))
        return record

    def get_report_review(self, owner, ref):
        with closing(self._connect()) as db:
            row = db.execute('SELECT digest FROM report_reviews WHERE owner=? AND ref=?', (owner.key, ref)).fetchone()
        return self._read(row['digest']) if row else None

    def get_presentation(self, owner, kind, ref):
        with closing(self._connect()) as db:
            row = db.execute("SELECT digest FROM presentations WHERE owner=? AND kind=? AND ref=?", (owner.key, kind, ref)).fetchone()
        return self._read(row["digest"]) if row else None

    def save_publication_proposal(self, owner, analysis_ref, request):
        ref = 'proposal_' + digest({'owner': owner.key, 'request': request})
        with self._transaction() as db:
            row = db.execute('SELECT state FROM analyses WHERE owner=? AND ref=?', (owner.key, analysis_ref)).fetchone()
            if not row or row['state'] != 'DRAFT':
                raise AnalysisError('NOT_DRAFT', '修复草案只能关联本会话尚未发布的分析。')
            blob = self._put(db, request)
            db.execute('INSERT OR IGNORE INTO publication_proposals VALUES(?,?,?,?)', (ref, owner.key, analysis_ref, blob))
        return ref

    def committed_publication(self, owner, key, analysis_ref):
        with closing(self._connect()) as db:
            row = db.execute("SELECT ref FROM requests WHERE owner=? AND phase='publish' AND key=? AND ref=?",
                             (owner.key, key, analysis_ref)).fetchone()
        return self.get_analysis(owner, row['ref']) if row else None

    def matching_publication_proposal(self, owner, analysis_ref, arguments):
        """Resolve an older checkpoint by exact frozen content, never by recency."""
        expected = {k: v for k, v in arguments.items() if v is not None and k not in
                    ('analysisRef', 'requestKey', 'finalize', 'previewOnly')}
        expected.setdefault('technicalDetails', False)
        with closing(self._connect()) as db:
            refs = db.execute('SELECT ref FROM publication_proposals WHERE owner=? AND analysis=?',
                              (owner.key, analysis_ref)).fetchall()
        for row in refs:
            request = self.get_publication_proposal(owner, row['ref'])
            if {k: v for k, v in request.items() if k != 'analysisRef' and v is not None} == expected:
                return row['ref']
        return None

    def get_publication_proposal(self, owner, ref):
        with closing(self._connect()) as db:
            row = db.execute('SELECT digest FROM publication_proposals WHERE owner=? AND ref=?', (owner.key, ref)).fetchone()
        if not row: raise AnalysisError('NOT_FOUND', '当前会话没有该发布修复草案。')
        return self._read(row['digest'])

    def save_document_check(self, owner, analysis_ref, record):
        artifact = self.get_analysis(owner, analysis_ref)
        data_key = digest([artifact['inputDigest'], artifact['facts'], artifact['derivedValues']])
        with self._transaction() as db:
            row = db.execute('SELECT state FROM analyses WHERE owner=? AND ref=?', (owner.key, analysis_ref)).fetchone()
            if not row or row['state'] != 'DRAFT':
                raise AnalysisError('NOT_DRAFT', '页面检查只记录当前会话的发布前草稿。')
            blob = self._put(db, record)
            db.execute('INSERT INTO document_checks VALUES(?,?,?,?,?,?) ON CONFLICT(owner,analysis,content,width) '
                       'DO UPDATE SET digest=excluded.digest,checked=excluded.checked',
                       (owner.key, analysis_ref, record['contentDigest'], record['viewport']['width'], blob, time.time()))
            # 内容摘要变化和检查历史裁剪不能抹除既有数值图形检查义务。
            # 展示修订沿用数据时共享此记录；新的数据集合独立计算覆盖范围。
            existing = db.execute('SELECT kind,declared FROM document_check_requirements WHERE owner=? AND aid=? AND data=?',
                                  (owner.key, artifact['analysisId'], data_key)).fetchall()
            for kind, checks in record.get('numericChecks', {}).items():
                db.execute('INSERT INTO document_check_requirements VALUES(?,?,?,?,?) '
                           'ON CONFLICT(owner,aid,data,kind) DO UPDATE SET declared=MAX(declared,excluded.declared)',
                           (owner.key, artifact['analysisId'], data_key, kind, checks['declared']))
            coverage = record.get('valueCoverage')
            if coverage is not None:
                identities = set(coverage['charted'])
                # An old snapshot had counts but no identities. Migrate once;
                # new v4 documents never acquire an arbitrary chart-count floor.
                prior_v4 = any(row['kind'] == 'coverage-v4' for row in existing)
                # Requirements span revisions and survive history trimming; the
                # old viewport row may already have been replaced by this one.
                if not prior_v4 and any(row['kind'] == 'linearBars' and row['declared'] > 0 for row in existing):
                    identities.update(coverage['sourceRefs'])
                for kind in [*identities, 'coverage-v4']:
                    db.execute('INSERT OR IGNORE INTO document_check_requirements VALUES(?,?,?,?,?)',
                               (owner.key, artifact['analysisId'], data_key, kind, 1))
            # Bounded viewport history; obsolete digests cannot validate a new document.
            db.execute('DELETE FROM document_checks WHERE owner=? AND analysis=? AND rowid NOT IN '
                       '(SELECT rowid FROM document_checks WHERE owner=? AND analysis=? ORDER BY checked DESC LIMIT 8)',
                       (owner.key, analysis_ref, owner.key, analysis_ref))

    def document_checks(self, owner, analysis_ref, content_digest):
        self.get_analysis(owner, analysis_ref)
        with closing(self._connect()) as db:
            rows = db.execute('SELECT digest FROM document_checks WHERE owner=? AND analysis=? AND content=? ORDER BY width',
                              (owner.key, analysis_ref, content_digest)).fetchall()
        return [self._read(row['digest']) for row in rows]

    def document_check_requirements(self, owner, analysis_ref):
        """同一分析数据的既有检查覆盖；保留在有限预览历史之外。"""
        artifact = self.get_analysis(owner, analysis_ref)
        data_key = digest([artifact['inputDigest'], artifact['facts'], artifact['derivedValues']])
        with closing(self._connect()) as db:
            rows = db.execute('SELECT kind,declared FROM document_check_requirements WHERE owner=? AND aid=? AND data=?',
                              (owner.key, artifact['analysisId'], data_key)).fetchall()
        return {row['kind']: row['declared'] for row in rows}

    def register_presentation(self, owner, kind, ref, analysis_ref, payload):
        with self._transaction() as db:
            row = db.execute("SELECT state FROM analyses WHERE owner=? AND ref=?", (owner.key, analysis_ref)).fetchone()
            if not row or row["state"] != "PUBLISHED":
                raise AnalysisError("NOT_PUBLISHED", "派生展示必须属于本会话已发布的分析。")
            old = db.execute("SELECT digest FROM presentations WHERE owner=? AND kind=? AND ref=?", (owner.key, kind, ref)).fetchone()
            if old:
                previous = self._read(old["digest"])
                if digest(previous) != digest(payload):
                    raise AnalysisError("IMMUTABLE_DELIVERY", "已登记的展示不能覆盖。")
                return previous
            blob = self._put(db, payload)
            db.execute("INSERT INTO presentations VALUES(?,?,?,?,?)", (owner.key, kind, ref, analysis_ref, blob))
        return payload

    def list_presentations(self, owner, kind, analysis_ref):
        with closing(self._connect()) as db:
            rows = db.execute("SELECT ref FROM presentations WHERE owner=? AND kind=? AND analysis=? ORDER BY rowid", (owner.key, kind, analysis_ref)).fetchall()
        return [r["ref"] for r in rows]

    def collect_expired(self, timestamp: float | None = None) -> dict:
        """Remove only old, unpinned extension objects; never published inputs."""
        from .store_cleanup import maintenance_lock
        cutoff = (time.time() if timestamp is None else timestamp) - self.limits.retention_seconds
        with maintenance_lock(self.root) as acquired:
            if not acquired:
                return {'performed': False, 'reason': 'IN_PROGRESS'}
            with closing(self._connect()) as db:
                return self._collect_expired(db, cutoff)

    def collect_expired_if_due(self, interval_seconds=300, timestamp=None, *, stop=None):
        """同一存储按间隔维护，跨会话和进程共享完成时间，恢复执行不重复扫描。"""
        from .store_cleanup import maintenance_lock, MaintenanceStopped, check_stopped
        current = time.time() if timestamp is None else timestamp
        with maintenance_lock(self.root) as acquired:
            if not acquired:
                return {'performed': False, 'reason': 'IN_PROGRESS'}
            with closing(self._connect()) as db:
                row = db.execute("SELECT completed FROM maintenance_runs WHERE name='expiry'").fetchone()
                if row and 0 <= current - row['completed'] < interval_seconds:
                    return {'performed': False, 'reason': 'NOT_DUE', 'lastCompletedAt': row['completed']}
                try:
                    result = self._collect_expired(db, current - self.limits.retention_seconds, stop)
                    if result.get('deferred'):
                        return {'performed': True, **result}
                    with self._transaction(connection=db):
                        check_stopped(stop)
                        completed = time.time() if timestamp is None else timestamp
                        db.execute("INSERT INTO maintenance_runs VALUES('expiry',?) "
                                   "ON CONFLICT(name) DO UPDATE SET completed=excluded.completed", (completed,))
                    return {'performed': True, 'completedAt': completed, **result}
                except MaintenanceStopped:
                    return {'performed': False, 'reason': 'STOPPING'}

    def _collect_expired(self, db, cutoff, stop=None):
        from .store_cleanup import collect_expired
        return collect_expired(self, db, cutoff, stop)
