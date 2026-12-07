"""Local planning repository. SQLite lifecycle/attachments, editable Markdown drafts."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import uuid

from pydantic import ValidationError
from beivymate.configuration.loader import load_workflow_definition
from beivymate.foundation.path_access import check_path
from beivymate.markdown.metadata import parse_markdown
from beivymate.identity.service import IdentityError
from beivymate.portal.models import WorkspaceDraft, TaskDraft


SKILL_NAMES = {
    'requirement_understand': '需求理解', 'test_analysis': '测试分析',
    'test_design': '测试设计', 'test_execution': '测试执行', 'test_report': '测试报告',
}
MAX_FILE = 20 * 1024 * 1024


def sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def add_path_checks(option, entries, checks, verification=None):
    kinds = {entry['path']: entry['kind'] for entry in entries}
    option['paths'] = list(kinds)
    option['checks'] = {path: checks[path] for path in option['paths'] if path in checks}
    if verification:
        option.update(verification, kinds=kinds)


def encode(draft):
    data = draft.model_dump()
    body = data.pop('description', '')
    lines = ['---']
    # Existing Markdown scalar parser handles quoted strings without YAML execution.
    for key, value in data.items():
        if isinstance(value, list):
            lines.append(f'{key}:')
            lines.extend(f'  - "{item}"' for item in value)
        else:
            lines.append(f'{key}: "{value}"')
    return ('\n'.join(lines) + '\n---\n\n' + body + '\n').encode('utf-8')


class PortalService:
    def __init__(self, root: Path, workflow_root: Path):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.workflow_root = workflow_root.resolve()
        self.configs = self.root / 'configuration'
        self.configs.mkdir(exist_ok=True)
        self.database = self.root / 'portal.sqlite3'
        with self.db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS pending_file (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, expected TEXT, content BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS entity (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, owner TEXT NOT NULL,
                    group_id TEXT, main INTEGER NOT NULL DEFAULT 0,
                    workspace TEXT, status TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
                    deleted INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS attachment (
                    id TEXT PRIMARY KEY, group_id TEXT NOT NULL, name TEXT NOT NULL, data BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS workspace_preference (owner TEXT PRIMARY KEY, workspace TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS workspace_path_access (workspace TEXT PRIMARY KEY, checked TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS task_lifecycle (task TEXT PRIMARY KEY, closed_at TEXT);
                CREATE TABLE IF NOT EXISTS resource_reference (
                    task TEXT NOT NULL, kind TEXT NOT NULL, resource TEXT NOT NULL,
                    PRIMARY KEY(task,kind,resource));
                CREATE TABLE IF NOT EXISTS sequence (number INTEGER PRIMARY KEY AUTOINCREMENT);
                CREATE TABLE IF NOT EXISTS request (
                    owner TEXT NOT NULL, key TEXT NOT NULL, signature TEXT NOT NULL, result TEXT NOT NULL,
                    PRIMARY KEY(owner, key)
                );
                CREATE TABLE IF NOT EXISTS activity (
                    id TEXT PRIMARY KEY, entity TEXT NOT NULL, actor TEXT NOT NULL,
                    at TEXT NOT NULL, action TEXT NOT NULL
                );
            ''')
        self.database.chmod(0o600)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.database, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='pending_file'").fetchone():
                self._flush(db)
            yield db
            db.commit()
            db.execute('BEGIN IMMEDIATE')
            self._flush(db)
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _path(self, row):
        path = self.configs / row['kind'] / f"{row['id']}.md"
        if path.is_symlink() or not path.resolve().is_relative_to(self.root / "configuration"):
            raise IdentityError('配置路径无效，不能访问工作目录之外的文件。', 409)
        return path

    def _read(self, row):
        path = self._path(row)
        try:
            if path.stat().st_size > 512 * 1024:
                raise ValueError('配置文件过大')
            raw = path.read_bytes()
            metadata, body = parse_markdown(raw.decode('utf-8'), path)
            model = WorkspaceDraft if row['kind'] == 'workspace' else TaskDraft
            metadata['description'] = body if model is TaskDraft else (body or metadata.get('subtitle', ''))
            if model is WorkspaceDraft:
                for plural, legacy in [('products', 'product'), ('projects', 'project'), ('knowledgeDirectories', 'knowledge')]:
                    metadata.setdefault(plural, [metadata[legacy]] if metadata.get(legacy) else [])
            value = model.model_validate(metadata)
            if value.id != row['id'] or (row['kind'] == 'task' and value.workspace != row['workspace']):
                raise ValueError('标识与归属不可通过文件修改')
            return value, f"{row['version']}:{sha(raw)}"
        except (OSError, UnicodeError, ValueError, ValidationError) as exc:
            raise IdentityError(f"配置 {path.name} 无效或缺失，请检查后重新加载。", 409) from exc

    def _write(self, db, row, value, *, create=False, expected=None):
        path = self._path(row)
        if create and path.exists():
            raise IdentityError('配置文件已经存在，请检查已有文件或使用其他标识。', 409)
        # Journal files with the same transaction as entity/group/attachment records.
        # Pending writes replay on every access after a crash, before exposing data.
        db.execute('INSERT INTO pending_file VALUES (?, ?, ?, ?)',
                   (row['id'], row['kind'], expected, encode(value)))

    def _flush(self, db):
        for change in db.execute('SELECT * FROM pending_file').fetchall():
            path = self._path(change)
            raw = path.read_bytes() if path.exists() else None
            new = bytes(change['content'])
            if not new:
                if raw is not None:
                    if sha(raw) != change['expected']:
                        raise IdentityError('工作空间标识变更时原文件已被修改，请核对后重试。', 409)
                    path.unlink()
                db.execute('DELETE FROM pending_file WHERE id=?', (change['id'],))
                continue
            if raw != new:
                if (sha(raw) if raw is not None else None) != change['expected']:
                    raise IdentityError(f'配置 {path.name} 与待恢复保存发生冲突，已保留手工文件；请备份并核对文件后重试。', 409)
                path.parent.mkdir(parents=True, exist_ok=True)
                fd, name = tempfile.mkstemp(prefix='.draft-', dir=path.parent)
                try:
                    with os.fdopen(fd, 'wb') as f:
                        f.write(new); f.flush(); os.fsync(f.fileno())
                    os.replace(name, path)
                finally:
                    Path(name).unlink(missing_ok=True)
            path.chmod(0o600)
            db.execute('DELETE FROM pending_file WHERE id=?', (change['id'],))

    def _row(self, db, owner, id, kind):
        row = db.execute('SELECT * FROM entity WHERE id=? AND owner=? AND kind=? AND deleted=0', (id, owner, kind)).fetchone()
        if not row:
            raise IdentityError('记录不存在或无权访问。', 404)
        return row

    def _event(self, db, id, owner, message):
        db.execute('INSERT INTO activity VALUES (?, ?, ?, ?, ?)',
                   (str(uuid.uuid4()), id, owner, datetime.now(timezone.utc).isoformat(), message))

    def _record_references(self, db, task, workflow, replace=False):
        if not replace and db.execute('SELECT 1 FROM resource_reference WHERE task=?', (task,)).fetchone():
            return
        flow = next((f for f in self.workflows() if f['id'] == workflow), None)
        if flow is None:
            raise IdentityError('任务引用的工作流无法解析，不能解除资源保护：' + task, 409)
        if replace:
            db.execute('DELETE FROM resource_reference WHERE task=?', (task,))
        references = [('workflow', workflow), *[('skill', s['skill']) for s in flow['steps']]]
        db.executemany('INSERT OR IGNORE INTO resource_reference VALUES (?,?,?)', [(task,k,r) for k,r in references])
        db.execute('INSERT OR IGNORE INTO task_lifecycle(task) VALUES (?)', (task,))

    def _backfill_references(self, db):
        for task in db.execute("SELECT * FROM entity WHERE kind='task' AND deleted=0").fetchall():
            if not db.execute('SELECT 1 FROM resource_reference WHERE task=?', (task['id'],)).fetchone():
                draft, _ = self._read(task)
                self._record_references(db, task['id'], draft.workflow)

    def _resource_locks(self, db, kind, identity):
        return [r[0] for r in db.execute("""SELECT r.task FROM resource_reference r
            JOIN entity e ON e.id=r.task LEFT JOIN task_lifecycle l ON l.task=r.task
            WHERE r.kind=? AND r.resource=? AND e.deleted=0 AND l.closed_at IS NULL""", (kind,identity))]

    def initialize_references(self):
        with self.db() as db:
            self._backfill_references(db)

    def skill_references(self):
        """Actual workflow definitions and persisted tasks, never browser state."""
        result = {}
        for workflow in self.workflows():
            for identity in {step['skill'] for step in workflow['steps']}:
                result.setdefault(identity, {'workflows': [], 'tasks': []})['workflows'].append(
                    {'id': workflow['id'], 'name': workflow['name']})
        with self.db() as db:
            self._backfill_references(db)
            rows = db.execute("""SELECT e.*, r.resource, l.closed_at FROM resource_reference r
                JOIN entity e ON e.id=r.task LEFT JOIN task_lifecycle l ON l.task=e.id
                WHERE r.kind='skill' AND e.deleted=0 ORDER BY e.id""").fetchall()
            for row in rows:
                draft, _ = self._read(row)
                result.setdefault(row['resource'], {'workflows': [], 'tasks': []})['tasks'].append(
                    {'id': row['id'], 'name': draft.title, 'status': row['status'],
                     'closed': row['closed_at'] is not None})
        return result

    def resource_locks(self, kind, identity):
        with self.db() as db:
            self._backfill_references(db)
            return self._resource_locks(db, kind, identity)

    @contextmanager
    def resource_guard(self, kind, identity):
        with self.db() as db:
            self._backfill_references(db)
            locked = self._resource_locks(db, kind, identity)
            if locked:
                raise IdentityError('资源被未关闭任务引用，不能修改、删除或停用：' + '、'.join(locked), 409)
            yield

    @contextmanager
    def model_guard(self, catalog, identities):
        with self.db() as db:
            self._backfill_references(db)
            locked=set()
            for identity in identities:
                locked.update(self._resource_locks(db,'model',identity))
            # Pending tasks have not frozen a model yet: resolve their present inheritance.
            rows=db.execute("""SELECT e.id,r.resource FROM entity e
                JOIN resource_reference r ON r.task=e.id AND r.kind='skill'
                LEFT JOIN task_lifecycle l ON l.task=e.id
                WHERE e.deleted=0 AND l.closed_at IS NULL""").fetchall()
            for row in rows:
                if not hasattr(self,'skill_center'):
                    continue
                from beivymate.markdown.metadata import read_markdown
                try:
                    entry,_=self.skill_center._entry(row['resource'])
                    meta,_=read_markdown(entry)
                    if meta.get('executor')=='test_execution':
                        continue
                    preference=meta.get('model_preference',{})
                    if isinstance(preference,str):
                        preference=json.loads(preference)
                    if not isinstance(preference,dict):
                        raise ValueError('技能模型偏好必须为对象')
                    mode=preference.get('mode','inherit')
                    if mode=='none':
                        continue
                    selected=meta.get('model') or (preference.get('model') if mode=='specific' else
                        catalog.tiers.get(preference.get('tier','均衡')) if mode=='tier' else
                        catalog.defaults.skill or catalog.defaults.general)
                    if selected in identities:
                        locked.add(row['id'])
                except (ValueError,OSError):
                    raise IdentityError('任务引用的技能配置无法解析，请修复后再调整模型',409) from None
            workflow_rows=db.execute("SELECT e.id,r.resource FROM entity e JOIN resource_reference r ON r.task=e.id AND r.kind='workflow' LEFT JOIN task_lifecycle l ON l.task=e.id WHERE e.deleted=0 AND l.closed_at IS NULL").fetchall()
            for row in workflow_rows:
                try:
                    paths=list(self.workflow_root.glob('*.md'))
                    custom=getattr(self,'custom_workflow_root',None)
                    if custom:paths.extend(custom.glob('*.md'))
                    for path in paths:
                        definition=load_workflow_definition(path)
                        if definition.id==row['resource'] and any(step.model in identities for step in definition.resolved_steps()):locked.add(row['id'])
                except (ValueError,OSError):raise IdentityError('任务工作流配置无法解析，请修复后再调整模型',409) from None
            if locked:
                raise IdentityError('模型被未关闭任务引用，不能修改、删除或停用：'+'、'.join(sorted(locked)),409)
            yield

    def close_task(self, owner, identity, body, key):
        if not key or len(key) > 160:
            raise IdentityError('关闭操作缺少幂等标识', 422)
        reason = body.get('reason', '')
        if not isinstance(reason, str) or len(reason) > 500 or any(c in reason for c in '\r\n'):
            raise IdentityError('关闭说明须为 500 字以内的单行文字。', 422)
        # Same lock order as RunService.create: runs database, then portal database.
        from contextlib import nullcontext
        running = getattr(self, 'runs', None)
        with running.db() if running else nullcontext(None) as run_db:
            if run_db is not None:
                from beivymate.scheduling.service import TERMINAL
                rows = run_db.execute('SELECT status FROM runs WHERE owner=? AND task=?', (owner,identity)).fetchall()
                if any(r['status'] not in TERMINAL for r in rows):
                    raise IdentityError('请先结束当前运行，再关闭任务', 409)
            with self.db() as db:
                row = self._row(db, owner, identity, 'task')
                draft, revision = self._read(row)
                signature = sha(json.dumps([identity, body], sort_keys=True).encode())
                command = 'close:' + key
                previous = db.execute('SELECT * FROM request WHERE owner=? AND key=?', (owner,command)).fetchone()
                if previous:
                    if previous['signature'] != signature:
                        raise IdentityError('操作标识对应内容不同', 409)
                    return json.loads(previous['result'])
                if body.get('expectedRevision') != revision:
                    raise IdentityError('任务状态已变化，请重新加载', 409)
                if db.execute('SELECT 1 FROM task_lifecycle WHERE task=? AND closed_at IS NOT NULL',
                              (identity,)).fetchone():
                    raise IdentityError('任务已关闭。', 409)
                self._record_references(db, identity, draft.workflow)
                db.execute('UPDATE task_lifecycle SET closed_at=COALESCE(closed_at,?) WHERE task=?',
                           (datetime.now(timezone.utc).isoformat(),identity))
                db.execute('UPDATE entity SET version=version+1 WHERE id=?', (identity,))
                self._event(db, identity, owner, '关闭任务（保留历史）' + (f' · {reason.strip()}' if reason.strip() else ''))
                result = {'id':identity, 'closed':True}
                db.execute('INSERT INTO request VALUES (?,?,?,?)', (owner,command,signature,json.dumps(result)))
                return result

    def workflows(self):
        values = []
        seen = set()
        paths = list(self.workflow_root.glob('*.md'))
        custom = getattr(self, 'custom_workflow_root', None)
        if custom is not None:
            paths.extend(custom.glob('*.md'))
        for path in sorted(paths):
            try:
                flow = load_workflow_definition(path)
            except Exception as exc:
                raise IdentityError(f'工作流 {path.name} 配置无效，请修正后重试。', 422) from exc
            if flow.id in seen:
                raise IdentityError('工作流标识重复，请修正配置。', 422)
            seen.add(flow.id)
            values.append({'id': flow.id, 'name': flow.name, 'steps': [
                {'id': s.id, 'name': SKILL_NAMES.get(s.skill, s.skill), 'skill': s.skill, 'review': s.review_mode == 'manual'}
                for s in flow.resolved_steps()]})
        return values

    def _view(self, db, row, flows):
        draft, revision = self._read(row)
        data = draft.model_dump()
        data.update(revision=revision, configPath=str(self._path(row)), owner={'id': row['owner'], 'name': row['owner'], 'kind': 'human'})
        if row['kind'] == 'workspace':
            data.update(paused=row['status'] == 'paused', color='purple', shortName=draft.shortName or draft.id,
                        knowledgeSources=self.workspace_knowledge(row['owner'], draft.knowledgeSourceIds))
        else:
            flow = next((f for f in flows if f['id'] == draft.workflow), None)
            data['closedAt'] = (db.execute('SELECT closed_at FROM task_lifecycle WHERE task=?', (row['id'],)).fetchone() or [None])[0]
            data.update(createdAt=db.execute('SELECT MIN(at) FROM activity WHERE entity=?', (row['id'],)).fetchone()[0], group=row['group_id'], main=bool(row['main']), status=row['status'],
                allowedActions=[] if data['closedAt'] else [
                    *(['resume'] if row['status'] == 'paused' else ['pause'] if row['status'] == 'pending' else []),
                    'close',
                ],
                steps=[dict(s, status='pending', detail='尚未开始执行') for s in (flow['steps'] if flow else [])],
                attachments=[{'id': a['id'], 'name': a['name'], 'size': a['size']} for a in db.execute(
                    'SELECT id,name,length(data) size FROM attachment WHERE group_id=? ORDER BY id', (row['group_id'],))],
                history=[f"{e['at']} · {e['action']}" for e in db.execute('SELECT * FROM activity WHERE entity=? ORDER BY at', (row['id'],))],
                configurationIssue='' if flow else '所选工作流已不存在，请重新配置。')
        return data

    def scheduling_state(self, owner, task):
        """Read lifecycle only; frozen Runs never reparse mutable customer config."""
        from contextlib import closing
        with closing(sqlite3.connect(self.database, timeout=15)) as db:
            row = db.execute("""
                SELECT w.status FROM entity t JOIN entity w ON t.workspace=w.id
                WHERE t.id=? AND t.owner=? AND t.kind='task' AND t.deleted=0
                  AND w.owner=? AND w.kind='workspace' AND w.deleted=0
            """, (task, owner, owner)).fetchone()
            return row[0] if row else None

    def workspace_knowledge(self, owner, ids=None, *, include_paths=False, verification=False):
        database = self.root / 'knowledge-sources.sqlite3'
        if not database.exists():
            return []
        with closing(sqlite3.connect(database)) as connection:
            columns = 'id, name, groups, path, kind, additional, checked, revision' if include_paths else 'id, name, groups'
            rows = connection.execute(
                f'SELECT {columns} FROM source WHERE owner=? ORDER BY name, id', (owner,)
            )
            roots = []
            options = {}
            for identity, name, encoded, *paths in rows:
                root = {'id': identity, 'name': name}
                options[identity] = root.copy()
                groups = json.loads(encoded)
                if include_paths:
                    path, kind, additional, checked, revision = paths
                    checks = json.loads(checked)
                    entries = [{'path': path, 'kind': kind}, *json.loads(additional)]
                    metadata = {'library': identity, 'revision': revision} if verification else None
                    add_path_checks(options[identity], entries, checks, metadata)
                if groups:
                    root['children'] = []
                for group in groups:
                    branch = {'id': group['id'], 'name': group['name']}
                    if group['children'] and group['paths']:
                        branch['hasOwnPaths'] = True
                    root['children'].append(branch)
                    group_option = {'id': group['id'], 'name': f"{name} / {group['name']}"}
                    options[group['id']] = group_option
                    if include_paths:
                        add_path_checks(group_option, (entry for node in [group, *group['children']]
                                                       for entry in node['paths']), checks, metadata)
                    if group['children']:
                        branch['children'] = []
                    for child in group['children']:
                        branch['children'].append({'id': child['id'], 'name': child['name']})
                        child_option = {'id': child['id'], 'name': f"{name} / {group['name']} / {child['name']}"}
                        options[child['id']] = child_option
                        if include_paths:
                            add_path_checks(child_option, child['paths'], checks, metadata)
                roots.append(root)
            return roots if ids is None else [options[identity] for identity in ids if identity in options]

    @staticmethod
    def _workspace_path_checks(db, identity):
        row = db.execute('SELECT checked FROM workspace_path_access WHERE workspace=?', (identity,)).fetchone()
        return json.loads(row['checked']) if row else {}

    @staticmethod
    def _save_workspace_path_checks(db, identity, checks):
        db.execute('INSERT INTO workspace_path_access VALUES (?, ?) ON CONFLICT(workspace) '
                   'DO UPDATE SET checked=excluded.checked', (identity, json.dumps(checks, ensure_ascii=False)))

    def workspace_knowledge_details(self, owner, identity):
        with self.db() as db:
            workspace, _ = self._read(self._row(db, owner, identity, 'workspace'))
            checks = self._workspace_path_checks(db, identity)
            sources = self.workspace_knowledge(owner, workspace.knowledgeSourceIds, include_paths=True)
        return {
            'sources': sources,
            'supplementalPaths': workspace.knowledgeDirectories,
            'supplementalChecks': {path: checks[path] for path in workspace.knowledgeDirectories if path in checks},
            'missingCount': len(workspace.knowledgeSourceIds) - len(sources),
        }

    def check_workspace_knowledge(self, owner, identity):
        with self.db() as db:
            row = self._row(db, owner, identity, 'workspace')
            workspace, revision = self._read(row)
            checks_before = self._workspace_path_checks(db, identity)
            sources = self.workspace_knowledge(owner, workspace.knowledgeSourceIds,
                                               include_paths=True, verification=True)
        libraries = {}
        for source in sources:
            library = libraries.setdefault(source['library'], {
                'revision': source['revision'], 'kinds': {}, 'before': {},
            })
            library['kinds'].update(source['kinds'])
            library['before'].update(source['checks'])
        library_checks = {
            key: {path: check_path(path, kind) for path, kind in library['kinds'].items()}
            for key, library in libraries.items()
        }
        checks = {path: check_path(path) for path in workspace.knowledgeDirectories}
        with self.db() as db:
            current = self._row(db, owner, identity, 'workspace')
            if (self._read(current)[1] != revision
                    or self._workspace_path_checks(db, identity) != checks_before):
                raise IdentityError('工作空间或验证结果已更新，请再次验证。', 409)
            if libraries:
                db.execute('ATTACH DATABASE ? AS knowledge', (str(self.root / 'knowledge-sources.sqlite3'),))
                self._save_library_path_checks(db, owner, libraries, library_checks)
            self._save_workspace_path_checks(db, identity, checks)
        return self.workspace_knowledge_details(owner, identity)

    @staticmethod
    def _save_library_path_checks(db, owner, libraries, results):
        for identity, library in libraries.items():
            row = db.execute('SELECT revision, checked FROM knowledge.source WHERE owner=? AND id=?',
                             (owner, identity)).fetchone()
            if row is None or row['revision'] != library['revision']:
                raise IdentityError('知识库配置已更新，请再次验证。', 409)
            current = json.loads(row['checked'])
            if any(current.get(path) != library['before'].get(path) for path in results[identity]):
                raise IdentityError('知识库验证结果已更新，请再次验证。', 409)
            current.update(results[identity])
            db.execute('UPDATE knowledge.source SET checked=? WHERE owner=? AND id=?',
                       (json.dumps(current, ensure_ascii=False), owner, identity))

    def board(self, owner):
        flows = self.workflows()
        with self.db() as db:
            rows = db.execute('SELECT * FROM entity WHERE owner=? AND deleted=0 ORDER BY rowid', (owner,)).fetchall()
            preference = db.execute('SELECT workspace FROM workspace_preference WHERE owner=?', (owner,)).fetchone()
            enabled = [r['id'] for r in rows if r['kind'] == 'workspace' and r['status'] == 'active']
            default = preference['workspace'] if preference and preference['workspace'] in enabled else next(iter(enabled), '')
            return {'defaultWorkspace': default, 'workspaces': [self._view(db, r, flows) for r in rows if r['kind'] == 'workspace'],
                    'tasks': [self._view(db, r, flows) for r in rows if r['kind'] == 'task'], 'workflows': flows, 'models': []}

    def workspace(self, owner, body, id=None):
        body = dict(body)
        expected = body.pop('expectedRevision', None)
        paused = body.pop('paused', None)
        make_default = body.pop('isDefault', False)
        successor = body.pop('replacementDefault', None)
        if {'products', 'projects', 'product', 'project'} & body.keys():
            raise IdentityError('产品与项目由任务配置。', 422)
        if not isinstance(make_default, bool) or (paused is not None and not isinstance(paused, bool)):
            raise IdentityError('工作空间状态无效。', 422)
        if isinstance(body.get('description'), str):
            body['subtitle'] = body['description'].splitlines()[0][:2000] if body['description'] else ''
        fresh_checks = {}
        if 'knowledgeDirectories' in body:
            try:
                paths = WorkspaceDraft.clean_entries(body['knowledgeDirectories'])
            except ValueError as exc:
                raise IdentityError(str(exc), 422) from exc
            if len(paths) > 100 or any(len(path) > 2000 for path in paths):
                raise IdentityError('最多可添加 100 条补充知识路径，每条路径最多 2000 个字符。', 422)
            if any(not Path(path).is_absolute() for path in paths):
                raise IdentityError('请填写文件或文件夹的绝对路径。', 422)
            existing_paths = []
            if id:
                with self.db() as db:
                    old, revision = self._read(self._row(db, owner, id, 'workspace'))
                    if expected != revision:
                        raise IdentityError('工作空间已被修改，请重新加载后核对再保存。', 409)
                    existing_paths = old.knowledgeDirectories
            body['knowledgeDirectories'] = paths
            body['knowledge'] = next(iter(paths), '')
            fresh_checks = {path: check_path(path) for path in paths if path not in existing_paths}
        with self.db() as db:
            rows = db.execute("SELECT * FROM entity WHERE owner=? AND kind='workspace' AND deleted=0 ORDER BY rowid", (owner,)).fetchall()
            enabled = [row['id'] for row in rows if row['status'] == 'active']
            pref = db.execute('SELECT workspace FROM workspace_preference WHERE owner=?', (owner,)).fetchone()
            default = pref['workspace'] if pref and pref['workspace'] in enabled else next(iter(enabled), None)
            previous_ids = []
            if id:
                row = self._row(db, owner, id, 'workspace')
                old, revision = self._read(row)
                if expected != revision:
                    raise IdentityError('工作空间已被修改，请重新加载后核对再保存。', 409)
                if ('id' in body and body['id'] != id) or ('shortName' in body and body['shortName'] != (old.shortName or id)):
                    raise IdentityError('工作空间简称保存后不可修改。', 422)
                body.pop('shortName', None)
                if body or paused is True or make_default:
                    pending = db.execute("""
                        SELECT 1 FROM entity t LEFT JOIN task_lifecycle l ON l.task=t.id
                        WHERE t.owner=? AND t.workspace=? AND t.kind='task' AND t.deleted=0
                        AND l.closed_at IS NULL LIMIT 1
                    """, (owner, id)).fetchone()
                    if pending:
                        raise IdentityError('工作空间还有未关闭任务，关闭后才能编辑或停用。', 409)
                value = WorkspaceDraft.model_validate({**old.model_dump(), **body})
                previous_ids = old.knowledgeSourceIds
                state = row['status'] if paused is None else 'paused' if paused else 'active'
                if paused and default == id:
                    choices = set(enabled) - {id}
                    if choices and (not isinstance(successor, str) or successor not in choices):
                        raise IdentityError('请选择一个已启用的工作空间接替默认项。', 422)
                    default = successor if choices else None
                self._write(db, row, value, expected=revision.split(':', 1)[1])
                db.execute('UPDATE entity SET status=?,version=version+1 WHERE id=?', (state, id))
            else:
                short = body.get('shortName')
                if not isinstance(short, str) or not re.fullmatch(r'[A-Z0-9]{1,4}', short) or not re.search(r'[A-Z]', short):
                    raise IdentityError('简称须为 1～4 位大写字母或数字，至少含一个字母。', 422)
                for row in rows:
                    old, _ = self._read(row)
                    if (old.shortName or old.id).upper() == short:
                        raise IdentityError('工作空间简称已存在。', 409)
                id = uuid.uuid4().hex
                value = WorkspaceDraft.model_validate({**body, 'id': id})
                state = 'active'
                self._write(db, {'id': id, 'kind': 'workspace'}, value, create=True)
                db.execute("INSERT INTO entity(id,kind,owner,status) VALUES (?, 'workspace', ?, 'active')", (id, owner))
            ids = value.knowledgeSourceIds
            if ids != previous_ids:
                added_ids = [key for key in ids if key not in previous_ids]
                if len(set(ids)) != len(ids) or len(self.workspace_knowledge(owner, added_ids)) != len(added_ids):
                    raise IdentityError('新选的知识来源不存在或重复，请重新选择。', 422)
            if 'knowledgeDirectories' in body:
                checks = {**self._workspace_path_checks(db, id), **fresh_checks}
                self._save_workspace_path_checks(db, id, {
                    path: checks[path] for path in value.knowledgeDirectories if path in checks
                })
            if make_default and state != 'active':
                raise IdentityError('只有已启用的工作空间可以设为默认。', 422)
            if state == 'active' and (make_default or default is None):
                default = id
            if default:
                db.execute('INSERT INTO workspace_preference(owner,workspace) VALUES (?,?) ON CONFLICT(owner) DO UPDATE SET workspace=excluded.workspace', (owner, default))
            else:
                db.execute('DELETE FROM workspace_preference WHERE owner=?', (owner,))
            self._event(db, id, owner, '工作空间配置或启用状态已更新')
        return {'id': id, 'inaccessiblePaths': [path for path, result in fresh_checks.items() if not result['accessible']]}

    def create_task(self, owner, body, files, key):
        if not key or len(key) > 160:
            raise IdentityError('创建任务需要有效的幂等标识。', 422)
        if len(files) > 5:
            raise IdentityError('最多上传 5 个附件。', 422)
        for name, content in files:
            if not name or len(name) > 240 or '/' in name or '\\' in name or any(ord(c) < 32 for c in name) or not re.search(r'\.(md|txt|pdf|docx|xlsx|png|jpe?g)$', name, re.I) or len(content) > MAX_FILE:
                raise IdentityError('附件名称、类型或大小不符合要求（每个最多 20 MB）。', 422)
        signature = sha(json.dumps([body, [(n, sha(b)) for n, b in files]], sort_keys=True, ensure_ascii=False).encode())
        key = 'create:' + key
        with self.db() as db:
            previous = db.execute('SELECT * FROM request WHERE owner=? AND key=?', (owner, key)).fetchone()
            if previous:
                if previous['signature'] != signature:
                    raise IdentityError('同一提交标识对应的内容已变化，请重新提交。', 409)
                return json.loads(previous['result'])
        related = body.get('relatedWorkspaces', [])
        if not isinstance(related, list) or any(not isinstance(x, str) for x in related):
            raise IdentityError('关联工作空间格式不正确。', 422)
        spaces = [body.get('workspace'), *related]
        if len(spaces) != len(set(spaces)) or len(spaces) > 20:
            raise IdentityError('关联工作空间重复或超过 20 个。', 422)
        related_scopes = body.get('relatedTaskScopes', {})
        if not isinstance(related_scopes, dict) or any(
            space not in related or not isinstance(scope, dict) or set(scope) - {'products', 'projects'}
            for space, scope in related_scopes.items()
        ):
            raise IdentityError('关联任务的产品与项目必须对应所选关联工作空间。', 422)
        fields = {k: v for k, v in body.items() if k not in {'relatedWorkspaces', 'relatedTaskScopes'}}
        flow_ids = {f['id'] for f in self.workflows()}
        if body.get('workflow') not in flow_ids:
            raise IdentityError('请选择有效工作流。', 422)
        # Reserve a number in a separate transaction; failed creations never reuse IDs.
        with self.db() as db:
            number = db.execute('INSERT INTO sequence DEFAULT VALUES').lastrowid
        group = f'TASK-{datetime.now().year}-{number:05d}'
        try:
            with self.db() as db:
                old = db.execute('SELECT * FROM request WHERE owner=? AND key=?', (owner, key)).fetchone()
                if old:
                    if old['signature'] != signature:
                        raise IdentityError('同一提交标识对应的内容已变化，请重新提交。', 409)
                    return json.loads(old['result'])
                for index, space in enumerate(spaces):
                    ws = self._row(db, owner, space, 'workspace')
                    if ws['status'] == 'paused':
                        raise IdentityError('工作空间已暂停，请恢复后创建任务。', 409)
                    self._read(ws)
                    id = group + ('-M' if index == 0 else f'-R{index:02d}')
                    scope = {'products': [], 'projects': [], **related_scopes.get(space, {})} if index else {}
                    value = TaskDraft.model_validate({**fields, **scope, 'id': id, 'workspace': space})
                    if not value.description and not files:
                        raise IdentityError('请填写需求与工作目标，或上传需求附件。', 422)
                    row = {'id': id, 'kind': 'task'}
                    self._write(db, row, value, create=True)
                    db.execute("INSERT INTO entity(id,kind,owner,group_id,main,workspace,status) VALUES (?, 'task', ?, ?, ?, ?, 'pending')", (id, owner, group, int(index == 0), space))
                    self._record_references(db, id, value.workflow)
                    self._event(db, id, owner, '创建主任务' if index == 0 else '创建关联任务')
                for name, content in files:
                    db.execute('INSERT INTO attachment VALUES (?, ?, ?, ?)', (str(uuid.uuid4()), group, name, content))
                result = {'id': group+'-M', 'group': group}
                db.execute('INSERT INTO request VALUES (?, ?, ?, ?)', (owner, key, signature, json.dumps(result)))
            return result
        except Exception:
            raise

    def update_task(self, owner, id, body):
        fields = dict(body)
        expected = fields.pop('expectedRevision', None)
        flows = {f['id'] for f in self.workflows()}
        with self.db() as db:
            row = self._row(db, owner, id, 'task')
            draft, revision = self._read(row)
            if expected != revision:
                raise IdentityError('任务配置已被修改，请保留草稿并重新加载后核对。', 409)
            if row['status'] not in ('pending', 'paused'):
                raise IdentityError('当前任务状态不允许修改配置。', 409)
            value = TaskDraft.model_validate({**draft.model_dump(), **fields})
            if value.id != id or value.workspace != row['workspace']:
                raise IdentityError('任务标识及所属工作空间不能修改。', 422)
            if value.workflow not in flows:
                raise IdentityError('请选择有效工作流。', 422)
            if not value.description and not db.execute('SELECT 1 FROM attachment WHERE group_id=?', (row['group_id'],)).fetchone():
                raise IdentityError('需求正文和附件不能同时为空。', 422)
            self._write(db, row, value, expected=revision.split(":", 1)[1])
            db.execute('UPDATE entity SET version=version+1 WHERE id=?', (id,))
            if db.execute('SELECT 1 FROM task_lifecycle WHERE task=? AND closed_at IS NOT NULL', (id,)).fetchone():
                raise IdentityError('任务已关闭，不能修改', 409)
            self._record_references(db, id, value.workflow, replace=True)
            self._event(db, id, owner, '修改任务配置')
        return {'id': id}

    def action(self, owner, id, body, key):
        if body.get('action') == 'close':
            return self.close_task(owner, id, body, key)
        if not key or len(key) > 160:
            raise IdentityError('操作缺少有效幂等标识。', 422)
        key = 'action:' + key
        signature = sha(json.dumps([id, body], sort_keys=True).encode())
        with self.db() as db:
            old = db.execute('SELECT * FROM request WHERE owner=? AND key=?', (owner, key)).fetchone()
            if old:
                if old['signature'] != signature:
                    raise IdentityError('操作标识对应的内容不一致。', 409)
                return json.loads(old['result'])
            row = self._row(db, owner, id, 'task')
            _, revision = self._read(row)
            if body.get('expectedRevision') != revision:
                raise IdentityError('任务状态已变化，请刷新后重试。', 409)
            if db.execute('SELECT 1 FROM task_lifecycle WHERE task=? AND closed_at IS NOT NULL', (id,)).fetchone():
                raise IdentityError('任务已关闭', 409)
            verb = body.get('action')
            if verb == 'delete':
                raise IdentityError('任务及过程文档必须保留，不能删除。', 409)
            if verb not in ('pause', 'resume'):
                raise IdentityError('工作流执行将在后续阶段接入，当前仅支持任务管理。', 409)
            if row['status'] not in ('pending', 'paused'):
                raise IdentityError('任务执行中不能进行此操作。', 409)
            if verb == 'delete':
                if row['main'] and db.execute('SELECT 1 FROM entity WHERE group_id=? AND id<>? AND deleted=0', (row['group_id'], id)).fetchone():
                    raise IdentityError('请先处理关联任务，再删除主任务；不会级联删除。', 409)
                db.execute('UPDATE entity SET deleted=1, version=version+1 WHERE id=?', (id,))
            else:
                if verb == 'resume':
                    ws = self._row(db, owner, row['workspace'], 'workspace')
                    if ws['status'] == 'paused':
                        raise IdentityError('请先恢复工作空间。', 409)
                if (verb == 'pause' and row['status'] != 'pending') or (verb == 'resume' and row['status'] != 'paused'):
                    raise IdentityError('任务状态不允许此操作。', 409)
                db.execute('UPDATE entity SET status=?, version=version+1 WHERE id=?', ('paused' if verb == 'pause' else 'pending', id))
            self._event(db, id, owner, {'pause':'暂停任务', 'resume':'恢复任务', 'delete':'删除任务（记录归档）'}[verb])
            db.execute('INSERT INTO request VALUES (?, ?, ?, ?)', (owner, key, signature, json.dumps({'accepted': True})))
        return {'accepted': True}

    def attachment(self, owner, task, attachment):
        with self.db() as db:
            row = self._row(db, owner, task, 'task')
            value = db.execute('SELECT name,data FROM attachment WHERE id=? AND group_id=?', (attachment, row['group_id'])).fetchone()
            if not value:
                raise IdentityError('附件不存在或不属于当前任务。', 404)
            return value['name'], bytes(value['data'])
