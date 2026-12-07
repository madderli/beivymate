"""Local knowledge source registry. Access checks inspect paths without reading contents."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Lock
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from beivymate.identity.service import IdentityError
from beivymate.foundation.path_access import check_path


class SourcePath(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    kind: Literal['file', 'directory']
    storage: Literal['local', 'shared']
    path: str = Field(min_length=1, max_length=2000)

    @field_validator('path')
    @classmethod
    def validate_path(cls, value):
        path = Path(value)
        if '\x00' in value or not path.is_absolute():
            raise ValueError('请填写本机可访问的绝对路径')
        return os.path.normpath(value)


class SourceDraft(SourcePath):
    name: str = Field(min_length=1, max_length=80)
    revision: int | None = None
    additional: list[SourcePath] = Field(default_factory=list, max_length=99)


class KnowledgeSubgroup(BaseModel):
    id: str | None = Field(default=None, pattern=r'^[0-9a-f]{32}$')
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80)
    paths: list[SourcePath] = Field(default_factory=list, max_length=100)


class KnowledgeGroup(KnowledgeSubgroup):
    children: list[KnowledgeSubgroup] = Field(default_factory=list, max_length=100)


class GroupedSourceDraft(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80)
    revision: int | None = None
    groups: list[KnowledgeGroup] = Field(min_length=1, max_length=100)

    @model_validator(mode='after')
    def validate_groups(self):
        def validate_siblings(groups):
            if len({group.name.casefold() for group in groups}) != len(groups):
                raise ValueError('同级分组名称不能重复')

        validate_siblings(self.groups)
        count = 0
        for group in self.groups:
            validate_siblings(group.children)
            if not group.paths and not group.children:
                raise ValueError('请为分组添加资料或子分组')
            if any(not child.paths for child in group.children):
                raise ValueError('请为子分组添加资料')
            count += len(group.paths) + sum(len(child.paths) for child in group.children)
        if count > 100:
            raise ValueError('每个知识库最多登记 100 条资料路径')
        return self


class PathSelection(BaseModel):
    kind: Literal['file', 'directory']


_picker_lock = Lock()


def pick_local_path(kind):
    if not _picker_lock.acquire(blocking=False):
        raise IdentityError('已有文件选择窗口打开', 409)
    try:
        return select_path(kind)
    finally:
        _picker_lock.release()


def select_path(kind):
    if sys.platform == 'darwin':
        choice = 'choose folder' if kind == 'directory' else 'choose file'
        script = f"""try
    set selectedPath to {choice}
    return POSIX path of selectedPath
on error number -128
    return ""
end try"""
        command = ['/usr/bin/osascript', '-e', script]
    elif sys.platform == 'win32':
        dialog = 'FolderBrowserDialog' if kind == 'directory' else 'OpenFileDialog'
        property_name = 'SelectedPath' if kind == 'directory' else 'FileName'
        script = (
            '[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); '
            'Add-Type -AssemblyName System.Windows.Forms; '
            f'$dialog = New-Object System.Windows.Forms.{dialog}; '
            f'if ($dialog.ShowDialog() -eq "OK") {{ [Console]::WriteLine($dialog.{property_name}) }}; '
            '$dialog.Dispose()'
        )
        command = ['powershell.exe', '-NoProfile', '-NonInteractive', '-STA', '-Command', script]
    else:
        command = ['zenity', '--file-selection']
        if kind == 'directory':
            command.append('--directory')
    try:
        result = subprocess.run(command, capture_output=True, encoding='utf-8', timeout=300)
    except subprocess.TimeoutExpired as exc:
        raise IdentityError('选择文件超时，请重新打开浏览窗口', 408) from exc
    except OSError as exc:
        raise IdentityError('无法打开系统选择窗口，请手动填写路径', 503) from exc
    if result.returncode == 1 and command[0] == 'zenity' and not result.stderr:
        return None
    if result.returncode != 0:
        raise IdentityError('无法打开系统选择窗口，请手动填写路径', 503)
    path = result.stdout.removesuffix('\n')
    if not path:
        return None
    if not Path(path).is_absolute():
        raise IdentityError('系统未返回可用的文件路径，请手动填写路径', 503)
    return os.path.normpath(path)


def knowledge_source_router(root, portal, require):
    router = APIRouter(prefix='/api/v1/knowledge-sources')
    database = root / 'knowledge-sources.sqlite3'

    @contextmanager
    def db():
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.row_factory = sqlite3.Row
            yield connection

    with db() as connection:
        connection.execute('BEGIN IMMEDIATE')
        connection.execute("""CREATE TABLE IF NOT EXISTS source (
            id TEXT PRIMARY KEY, owner TEXT NOT NULL, name TEXT NOT NULL,
            kind TEXT NOT NULL, storage TEXT NOT NULL, path TEXT NOT NULL,
            updated TEXT NOT NULL, revision INTEGER NOT NULL,
            UNIQUE(owner, path)
        )""")

        columns = {column['name'] for column in connection.execute('PRAGMA table_info(source)')}
        for name, default in (('additional', '[]'), ('groups', '[]'), ('checked', '{}')):
            if name not in columns:
                connection.execute(f"ALTER TABLE source ADD COLUMN {name} TEXT NOT NULL DEFAULT '{default}'")

        for row in connection.execute("SELECT id, groups FROM source WHERE groups <> '[]'").fetchall():
            groups = json.loads(row['groups'])
            if any(not node.get('id') for group in groups for node in [group, *group['children']]):
                for group in groups:
                    for node in [group, *group['children']]:
                        if not node.get('id'):
                            node['id'] = uuid4().hex
                connection.execute('UPDATE source SET groups=? WHERE id=?',
                                   (json.dumps(groups, ensure_ascii=False), row['id']))

    def identify_groups(groups, previous):
        previous_ids = {node['id'] for group in previous for node in [group, *group['children']]}
        claimed = set()

        def assign(node, same_name):
            identity = node['id'] or (same_name and same_name['id'])
            if identity and (identity not in previous_ids or identity in claimed):
                raise IdentityError('分组已变更，请刷新知识库后重试', 409)
            node['id'] = identity or uuid4().hex
            claimed.add(node['id'])

        for group in groups:
            same = next((item for item in previous if
                         (item['id'] == group['id'] if group['id'] else item['name'] == group['name'])), None)
            assign(group, same)
            for child in group['children']:
                same_child = next((item for item in (same['children'] if same else [])
                                   if item['name'] == child['name']), None)
                assign(child, same_child)
        return json.dumps(groups, ensure_ascii=False)

    def owner(request):
        return require(request, 'configuration.manage')['user']['id']

    def find(connection, actor, identity):
        row = connection.execute(
            'SELECT * FROM source WHERE owner=? AND id=?', (actor, identity)
        ).fetchone()
        if row is None:
            raise IdentityError('知识来源不存在', 404)
        return row

    def path_entries(row):
        return [{'path': row['path'], 'kind': row['kind'], 'storage': row['storage']},
                *json.loads(row['additional'])]

    def access_result(row):
        checked = json.loads(row['checked'])
        results = [
            {'path': entry['path'], **checked[entry['path']]}
            for entry in path_entries(row) if entry['path'] in checked
        ]
        failures = [{'path': result['path'], 'message': result['message']}
                    for result in results if not result['accessible']]
        complete = len(results) == len(path_entries(row))
        accessible = False if failures else True if complete else None
        message = (f'{len(failures)} 条路径不可访问' if failures else
                   '全部路径可读取' if complete else '有路径待验证')
        latest = max((result.get('checkedAt', '') for result in results), default='')
        return {'revision': row['revision'], 'accessible': accessible, 'message': message,
                'failures': failures, 'results': results, 'checkedAt': latest or None}

    def public(row):
        return {**{key: row[key] for key in row.keys() if key not in ('owner', 'checked')},
                'additional': json.loads(row['additional']),
                'groups': json.loads(row['groups']),
                'access': access_result(row)}

    @router.get('')
    def listing(request: Request):
        actor = owner(request)
        with db() as connection:
            return {'items': [public(row) for row in connection.execute(
                'SELECT * FROM source WHERE owner=? ORDER BY updated DESC, id', (actor,)
            )]}

    @router.post('/pick-path')
    def pick_path(request: Request, draft: PathSelection):
        owner(request)
        return {'path': pick_local_path(draft.kind)}

    def guard_group_removal(portal_db, actor, identity, old_groups, new_groups, confirmed):
        retained = {node['id'] for group in new_groups for node in [group, *group['children']]}
        parent_by_child = {child['id']: group['id'] for group in new_groups for child in group['children']}
        removed = {}
        narrowed = set()
        for group in old_groups:
            if group['id'] not in retained:
                removed[group['id']] = group['name']
            for child in group['children']:
                if child['id'] not in retained:
                    removed[child['id']] = f"{group['name']} / {child['name']}"
                if parent_by_child.get(child['id']) != group['id']:
                    narrowed.add(group['id'])
        if not removed and not narrowed:
            return
        if removed:
            narrowed.add(identity)
        direct, indirect = [], []
        for row in portal_db.execute(
            "SELECT * FROM entity WHERE owner=? AND kind='workspace' AND deleted=0", (actor,)
        ):
            workspace, _ = portal._read(row)
            refs = set(workspace.knowledgeSourceIds)
            lost = [name for key, name in removed.items() if key in refs]
            if lost:
                direct.append(f"{workspace.name}（{'、'.join(lost)}）")
            elif refs.intersection(narrowed):
                indirect.append(workspace.name)
        if direct:
            raise IdentityError('请先在以下工作空间解除分组引用：' + '、'.join(direct), 409)
        if indirect and not confirmed:
            raise IdentityError('移除分组会缩小以下工作空间的可选知识范围：' + '、'.join(indirect), 412)

    def save(actor, draft, identity=None, confirm_removal=False):
        now = datetime.now(timezone.utc).isoformat()
        groups = draft.groups if isinstance(draft, GroupedSourceDraft) else []
        entries = ([entry for group in groups for node in [group, *group.children] for entry in node.paths]
                   if groups else [SourcePath(kind=draft.kind, storage=draft.storage, path=draft.path),
                                   *draft.additional])
        paths = {os.path.normcase(entry.path) for entry in entries}
        if len(paths) != len(entries):
            raise IdentityError('同一知识库不能重复添加路径', 409)
        first, *additional = entries
        values = (draft.name, first.kind, first.storage, first.path, now,
                  json.dumps([entry.model_dump() for entry in additional], ensure_ascii=False))
        group_data = [group.model_dump() for group in groups]
        old_paths = {}
        if identity is not None:
            with db() as connection:
                old = find(connection, actor, identity)
                if old['revision'] != draft.revision:
                    raise IdentityError('来源已修改，请刷新后重试', 409)
                old_paths = {entry['path']: (entry['kind'], entry['storage']) for entry in path_entries(old)}
        discovered = {
            entry.path: check_path(entry.path, entry.kind) for entry in entries
            if old_paths.get(entry.path) != (entry.kind, entry.storage)
        }
        try:
            with portal.db() as portal_db, db() as connection:
                connection.execute('BEGIN IMMEDIATE')
                for row in connection.execute('SELECT * FROM source WHERE owner=?', (actor,)):
                    if row['id'] != identity and any(
                        os.path.normcase(entry) in paths for entry in source_paths(row)
                    ):
                        raise IdentityError('该路径已登记，请编辑已有知识库', 409)
                if identity is None:
                    identity = uuid4().hex
                    connection.execute(
                        'INSERT INTO source (id,owner,name,kind,storage,path,updated,additional,groups,checked,revision) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)',
                        (identity, actor, *values, identify_groups(group_data, []), json.dumps(discovered, ensure_ascii=False)),
                    )
                else:
                    old = find(connection, actor, identity)
                    if old['revision'] != draft.revision:
                        raise IdentityError('来源已修改，请刷新后重试', 409)
                    old_groups = json.loads(old['groups'])
                    encoded_groups = identify_groups(group_data, old_groups)
                    guard_group_removal(portal_db, actor, identity, old_groups, group_data, confirm_removal)
                    checked = json.loads(old['checked'])
                    retained = {
                        entry.path: checked[entry.path] for entry in entries
                        if entry.path in checked and old_paths.get(entry.path) == (entry.kind, entry.storage)
                    }
                    result = connection.execute(
                        """UPDATE source SET name=?,kind=?,storage=?,path=?,updated=?,additional=?,groups=?,checked=?,
                        revision=revision+1 WHERE owner=? AND id=? AND revision=?""",
                        (*values, encoded_groups,
                         json.dumps({**retained, **discovered}, ensure_ascii=False), actor, identity, draft.revision),
                    )
                    if not result.rowcount:
                        raise IdentityError('来源已修改，请刷新后重试', 409)
                return public(find(connection, actor, identity))
        except sqlite3.IntegrityError as exc:
            raise IdentityError('该路径已登记，请编辑已有知识来源', 409) from exc

    @router.post('', status_code=201)
    def create(request: Request, draft: SourceDraft | GroupedSourceDraft):
        return save(owner(request), draft)

    @router.put('/{identity}')
    def update(identity: str, request: Request, draft: SourceDraft | GroupedSourceDraft, confirm_removal: bool = False):
        return save(owner(request), draft, identity, confirm_removal)

    @router.post('/{identity}/access')
    def check(identity: str, request: Request):
        actor = owner(request)
        with db() as connection:
            row = find(connection, actor, identity)
        checked = {entry['path']: check_path(entry['path'], entry['kind']) for entry in path_entries(row)}
        with db() as connection:
            updated = connection.execute(
                'UPDATE source SET checked=? WHERE owner=? AND id=? AND revision=? AND checked=?',
                (json.dumps(checked, ensure_ascii=False), actor, identity, row['revision'], row['checked']),
            )
            if not updated.rowcount:
                raise IdentityError('知识库配置或验证结果已更新，请重新执行访问验证', 409)
            return access_result(find(connection, actor, identity))

    def source_paths(row):
        return {entry['path'] for entry in path_entries(row)}

    @router.get('/{identity}/references')
    def references(identity: str, request: Request):
        actor = owner(request)
        with db() as connection:
            source = find(connection, actor, identity)
        paths = source_paths(source)
        groups = json.loads(source['groups'])
        scopes = {}
        for group in groups:
            scopes[group['id']] = group['name']
            for child in group['children']:
                scopes[child['id']] = f"{group['name']} / {child['name']}"
        items = []
        with portal.db() as connection:
            rows = connection.execute(
                "SELECT * FROM entity WHERE owner=? AND kind='workspace' AND deleted=0", (actor,)
            ).fetchall()
            for row in rows:
                workspace, _ = portal._read(row)
                if identity in workspace.knowledgeSourceIds:
                    items.append({'id': workspace.id, 'name': workspace.name,
                                  'path': '整个知识库' if groups else source['path']})
                    continue
                selected = [scopes[scope] for scope in workspace.knowledgeSourceIds if scope in scopes]
                if selected:
                    items.append({'id': workspace.id, 'name': workspace.name, 'path': '、'.join(selected)})
                    continue
                for value in workspace.knowledgeDirectories or [workspace.knowledge]:
                    if value and os.path.normpath(value) in paths:
                        items.append({'id': workspace.id, 'name': workspace.name, 'path': value})
                        break
        return {'items': items}

    return router
