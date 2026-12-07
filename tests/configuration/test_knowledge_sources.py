"""Knowledge entries persist locally and access checks follow the actual path."""
from contextlib import closing
import sqlite3

from tests.configuration.test_skill_authoring import api


def test_source_registry_and_live_access(api, tmp_path):
    client, _, _ = api
    route = '/api/v1/knowledge-sources'
    document = tmp_path / 'requirements.md'
    draft = {'name': '项目需求', 'kind': 'file', 'storage': 'shared', 'path': str(document)}
    assert client.get(route).json() == {'items': []}
    assert client.post(route, json={**draft, 'path': 'relative.md'}).status_code == 422
    response = client.post(route, json=draft)
    assert response.status_code == 201, response.text
    entry = response.json()
    url = route + '/' + entry['id']
    assert client.get(route).json()['items'] == [entry]
    assert client.post(route, json=draft).status_code == 409
    assert client.post(url + '/access').json()['accessible'] is False
    document.write_text('需求', encoding='utf-8')
    assert client.post(url + '/access').json()['accessible'] is True
    assert client.put(url, json={**draft, 'revision': 0}).status_code == 409
    updated = client.put(url, json={**draft, 'revision': entry['revision'], 'kind': 'directory'})
    assert updated.status_code == 200, updated.text
    assert client.post(url + '/access').json()['accessible'] is False
    assert client.get(url + '/references').json() == {'items': []}
    client.cookies.clear()
    assert client.get(route).status_code == 401


def test_system_picker_and_save_multiple_paths(api, tmp_path, monkeypatch):
    client, _, _ = api
    route = '/api/v1/knowledge-sources'
    library = tmp_path / 'library'
    library.mkdir()
    directory = library / 'project'
    directory.mkdir()
    document = library / 'requirements.md'
    document.write_text('需求', encoding='utf-8')
    from beivymate.application import knowledge_sources

    monkeypatch.setattr(knowledge_sources, 'select_path', lambda kind: str(directory) if kind == 'directory' else None)
    assert client.post(route + '/pick-path', json={'kind': 'directory'}).json() == {'path': str(directory)}
    assert client.post(route + '/pick-path', json={'kind': 'file'}).json() == {'path': None}
    assert client.post(route + '/pick-path', json={'kind': 'other'}).status_code == 422
    file_entry = {'kind': 'file', 'storage': 'local', 'path': str(document)}
    draft = {'name': '项目资料', 'kind': 'directory', 'storage': 'local',
             'path': str(directory), 'additional': [file_entry]}
    assert client.post(route, json={**draft, 'additional': [file_entry, file_entry]}).status_code == 409
    created = client.post(route, json=draft)
    assert created.status_code == 201, created.text
    entry = created.json()
    assert client.get(route).json()['items'] == [entry]
    assert entry['additional'] == [file_entry]
    assert client.post(route, json={'name': '重复资料', **file_entry}).status_code == 409
    access_url = route + '/' + entry['id'] + '/access'
    assert client.post(access_url).json()['accessible']
    document.unlink()
    checked = client.post(access_url).json()
    assert not checked['accessible']
    assert [failure['path'] for failure in checked['failures']] == [str(document)]
    client.cookies.clear()
    assert client.post(route + '/pick-path', json={'kind': 'directory'}).status_code == 401


def test_grouped_library_persists_structure_and_path_checks(api, tmp_path):
    client, _, _ = api
    route = '/api/v1/knowledge-sources'
    readable = tmp_path / 'outpatient.md'
    readable.write_text('test case', encoding='utf-8')
    missing = tmp_path / 'hospital.md'
    additional = tmp_path / 'his.md'

    def file(path):
        return {'kind': 'file', 'storage': 'local', 'path': str(path)}

    groups = [
        {'name': 'CIS', 'children': [
            {'name': '门诊', 'paths': [file(readable)]},
            {'name': '住院', 'paths': [file(missing)]},
        ]},
    ]
    created = client.post(route, json={'name': '测试用例', 'groups': groups})
    assert created.status_code == 201, created.text
    source = created.json()
    url = f"{route}/{source['id']}"
    assert source['access']['accessible'] is False
    assert source['access']['checkedAt']
    children = source['groups'][0]['children']
    assert [{key: value for key, value in child.items() if key != 'id'}
            for child in children] == groups[0]['children']
    assert len({children[0]['id'], children[1]['id'], source['groups'][0]['id']}) == 3
    assert [source['path'], *[path['path'] for path in source['additional']]] == [str(readable), str(missing)]

    checked = client.post(url + '/access').json()
    assert checked['accessible'] is False
    assert {item['path']: item['accessible'] for item in checked['results']} == {
        str(readable): True, str(missing): False,
    }
    assert client.get(route).json()['items'][0]['access'] == checked

    groups.append({'name': 'HIS', 'paths': [file(additional)]})
    updated = client.put(url, json={'name': '测试用例', 'groups': groups, 'revision': source['revision']})
    assert updated.status_code == 200, updated.text
    assert updated.json()['id'] == source['id']
    updated_results = updated.json()['access']['results']
    assert updated_results[:2] == checked['results']
    assert updated_results[2]['path'] == str(additional)
    assert updated_results[2]['checkedAt']
    assert len(updated.json()['groups']) == 2
    assert client.post(route, json={'name': '重复资料', **file(additional)}).status_code == 409
    assert client.post(route, json={'name': '重复路径', 'groups': [
        {'name': '甲', 'paths': [file(additional)]},
        {'name': '乙', 'paths': [file(additional)]},
    ]}).status_code == 409
    assert client.post(route, json={'name': '超出三层', 'groups': [{'name': '甲', 'children': [
        {'name': '乙', 'paths': [file(additional)], 'children': [{'name': '丙', 'paths': [file(tmp_path / 'extra.md')]}]},
    ]}]}).status_code == 422

    workspace = client.post('/api/v1/workspaces', json={
        'shortName': 'QA', 'name': '测试交付', 'knowledgeDirectories': [str(missing)],
    })
    assert workspace.status_code == 201, workspace.text
    assert client.get(url + '/references').json()['items'] == [
        {'id': workspace.json()['id'], 'name': '测试交付', 'path': str(missing)},
    ]


def test_workspace_selects_subgroup_and_keeps_reference_on_rename(api, tmp_path):
    client, _, _ = api
    route = '/api/v1/knowledge-sources'
    source = client.post(route, json={
        'name': '测试用例', 'groups': [{'name': 'CIS', 'children': [{
            'name': '门诊', 'paths': [{'kind': 'file', 'storage': 'local', 'path': str(tmp_path / 'case.md')}],
        }, {
            'name': '住院', 'paths': [{'kind': 'file', 'storage': 'local', 'path': str(tmp_path / 'other.md')}],
        }]}],
    }).json()
    child = source['groups'][0]['children'][0]
    catalog = client.get('/api/v1/workspaces/knowledge-sources').json()['items']
    assert catalog[0]['children'][0]['children'][0] == {'id': child['id'], 'name': '门诊'}
    created = client.post('/api/v1/workspaces', json={
        'name': '验收空间', 'shortName': 'QA', 'knowledgeSourceIds': [child['id']], 'knowledgeDirectories': [str(tmp_path / 'supplement')],
    })
    assert created.status_code == 201, created.text
    child['name'] = '收费'
    url = f"{route}/{source['id']}"
    updated = client.put(url, json={
        'name': source['name'], 'groups': source['groups'], 'revision': source['revision'],
    })
    assert updated.status_code == 200, updated.text
    workspace = client.get('/api/v1/workbench').json()['workspaces'][0]
    assert workspace['knowledgeSources'] == [{'id': child['id'], 'name': '测试用例 / CIS / 收费'}]
    assert client.get(url + '/references').json()['items'] == [
        {'id': created.json()['id'], 'name': '验收空间', 'path': 'CIS / 收费'},
    ]

    detail_url = f"/api/v1/workspaces/{created.json()['id']}/knowledge"
    detail = client.get(detail_url).json()
    selected = detail['sources'][0]
    case_path, supplemental_path = str(tmp_path / 'case.md'), str(tmp_path / 'supplement')
    assert selected['id'] == child['id']
    assert selected['paths'] == [case_path]
    assert selected['checks'][case_path]['accessible'] is False
    assert detail['supplementalPaths'] == [supplemental_path]
    assert detail['supplementalChecks'][supplemental_path]['accessible'] is False
    assert detail['missingCount'] == 0

    for filename in ('case.md', 'other.md', 'supplement'):
        (tmp_path / filename).write_text('fixture', encoding='utf-8')
    checked = client.post(detail_url + '/access')
    assert checked.status_code == 200, checked.text
    detail = checked.json()
    assert detail['sources'][0]['checks'][case_path]['accessible'] is True
    assert detail['supplementalChecks'][supplemental_path]['accessible'] is True
    library = client.get(route).json()['items'][0]
    assert library['revision'] == updated.json()['revision']
    assert library['updated'] == updated.json()['updated']
    assert {entry['path']: entry['accessible'] for entry in library['access']['results']} == {
        case_path: True, str(tmp_path / 'other.md'): False,
    }
    assert client.get('/api/v1/workspaces/missing/knowledge').status_code == 404
    client.cookies.clear()
    assert client.get(detail_url).status_code == 401


def test_group_removal_protects_explicit_references_and_confirms_scope_changes(api, tmp_path):
    client, _, _ = api
    route = '/api/v1/knowledge-sources'

    def entry(filename):
        return {'kind': 'file', 'storage': 'local', 'path': str(tmp_path / filename)}

    source = client.post(route, json={'name': '用例', 'groups': [
        {'name': 'CIS', 'paths': [entry('cis.md')], 'children': [{'name': '门诊', 'paths': [entry('outpatient.md')]}]},
    ]}).json()
    parent = source['groups'][0]
    child = parent['children'][0]
    root_space = client.post('/api/v1/workspaces', json={
        'name': '整库空间', 'shortName': 'ALL', 'knowledgeSourceIds': [source['id']],
    }).json()['id']
    explicit_space = client.post('/api/v1/workspaces', json={
        'name': '门诊空间', 'shortName': 'CIS', 'knowledgeSourceIds': [child['id']],
    }).json()['id']
    url = f"{route}/{source['id']}"
    payload = {'name': '用例', 'revision': source['revision'], 'groups': [{**parent, 'children': []}]}
    result = client.put(url + '?confirm_removal=true', json=payload)
    assert result.status_code == 409 and '门诊空间' in result.text and 'CIS / 门诊' in result.text
    current = next(workspace for workspace in client.get('/api/v1/workbench').json()['workspaces']
                   if workspace['id'] == explicit_space)
    detached = client.patch(f'/api/v1/workspaces/{explicit_space}', json={
        'knowledgeSourceIds': [], 'expectedRevision': current['revision'],
    })
    assert detached.status_code == 200, detached.text
    result = client.put(url, json=payload)
    assert result.status_code == 412 and '整库空间' in result.text
    assert client.get(route).json()['items'][0]['groups'] == source['groups']
    result = client.put(url + '?confirm_removal=true', json=payload)
    assert result.status_code == 200, result.text
    detail = client.get(f'/api/v1/workspaces/{root_space}/knowledge').json()
    assert detail['missingCount'] == 0
    assert detail['sources'][0]['paths'] == [str(tmp_path / 'cis.md')]


def test_workspace_path_observations_persist_and_do_not_block_enable_or_disable(api, tmp_path):
    client, app, _ = api
    route = '/api/v1/workspaces'
    source = client.post('/api/v1/knowledge-sources', json={
        'name': '共享资料', 'kind': 'directory', 'storage': 'shared', 'path': str(tmp_path / 'library'),
    }).json()
    missing = str(tmp_path / 'missing')
    available = tmp_path / 'available.md'
    available.write_text('example', encoding='utf-8')
    created = client.post(route, json={
        'shortName': 'QA', 'name': '测试', 'knowledgeDirectories': [missing, str(available)],
        'knowledgeSourceIds': [source['id']],
    }).json()
    assert created['inaccessiblePaths'] == [missing]
    url = f"{route}/{created['id']}"
    previous = client.get(url + '/knowledge').json()
    assert previous['supplementalChecks'][str(available)]['accessible'] is True
    available.rename(tmp_path / 'moved.md')
    assert client.get(url + '/knowledge').json() == previous
    verified = client.post(url + '/knowledge/access').json()
    assert verified['supplementalPaths'] == [missing, str(available)]
    assert verified['supplementalChecks'][str(available)]['accessible'] is False
    assert verified['supplementalChecks'][str(available)]['checkedAt']
    # Simulate a previously broken reference from outside the supported editor.
    with closing(sqlite3.connect(app.state.portal.root / 'knowledge-sources.sqlite3')) as db, db:
        db.execute('DELETE FROM source WHERE id=?', (source['id'],))
    verified = client.get(url + '/knowledge').json()
    assert verified['missingCount'] == 1
    for paused in [True, False]:
        workspace = client.get('/api/v1/workbench').json()['workspaces'][0]
        response = client.patch(url, json={'paused': paused, 'expectedRevision': workspace['revision']})
        assert response.status_code == 200, response.text
        assert client.get(url + '/knowledge').json() == verified
    workspace = client.get('/api/v1/workbench').json()['workspaces'][0]
    assert workspace['knowledgeSourceIds'] == [source['id']]
    client.cookies.clear()
    assert client.post(url + '/knowledge/access').status_code == 401
