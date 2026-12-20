#!/usr/bin/python
"""Reconcile media proxy, request and library connections using the wiring table.

One invocation owns one app. Each connection has its own failure boundary; results
contain no response bodies or credentials. Newly discovered keys go back to the
caller solely for the Vaultwarden upsert, under a hidden Ansible task.
"""
from __future__ import annotations

import http.cookiejar
import json
import urllib.error
import urllib.parse
import urllib.request

DOCUMENTATION = r'''
module: media_connections
short_description: Reconcile table-defined media connections
options:
  name:
    type: str
    required: true
  registry:
    type: dict
    required: true
  wiring:
    type: dict
    required: true
  credentials:
    type: dict
    required: true
    no_log: true
'''
EXAMPLES = ''
RETURN = ''


class ConnectionError(Exception):
    """A safe diagnostic, without remote response bodies or secret-bearing URLs."""


class API:
    def __init__(self, host, headers=None):
        self.host = host.rstrip('/')
        self.headers = headers or {}
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def call(self, path, method='GET', body=None):
        request = urllib.request.Request(
            self.host + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={'Content-Type': 'application/json', **self.headers})
        try:
            with self.opener.open(request, timeout=20) as response:
                raw = response.read()
                value = json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            raise ConnectionError(f'{method} {path}: HTTP {exc.code}') from None
        except (OSError, ValueError):
            raise ConnectionError(f'{method} {path}: unreachable or invalid JSON') from None
        if isinstance(value, dict) and value.get('status') == 'NOK':
            raise ConnectionError(f'{method} {path}: application rejected the request')
        return value


def address(host):
    url = urllib.parse.urlsplit(host)
    if url.scheme not in ('http', 'https') or not url.hostname:
        raise ConnectionError('Endpoint must be an HTTP or HTTPS URL')
    return {'host': url.hostname, 'port': url.port or (443 if url.scheme == 'https' else 80),
            'tls': url.scheme == 'https', 'path': url.path.rstrip('/')}


def mapped(values, fields):
    return {fields[k]: v for k, v in values.items() if k in fields}


def choose_server(entry, registry, kinds):
    servers = sorted(n for n, e in registry.items() if kinds[e['app']]['role'] == 'media_server')
    chosen = entry.get('media_server', '')
    if chosen:
        if chosen not in servers:
            raise ConnectionError(f'app.media_server {chosen} is not a media server; candidates: {", ".join(servers)}')
        return chosen
    if len(servers) > 1:
        raise ConnectionError('Set app.media_server; candidates: ' + ', '.join(servers))
    return servers[0] if servers else None


class Reconciler:
    def __init__(self, name, registry, wiring, credentials, api_factory=API):
        self.name, self.registry, self.wiring = name, registry, wiring
        self.entry = registry[name]
        self.spec = wiring['kinds'][self.entry['app']]
        self.credentials, self.factory = credentials, api_factory
        self.api = api_factory(self.entry['host'])
        self.results, self.secrets = [], {}
        self.changed = False

    def result(self, target, action):
        connection = f'{self.name} → {target}'
        try:
            state = action() or 'unchanged'
            self.changed |= state in ('created', 'updated')
            self.results.append({'connection': connection, 'state': state})
            return True
        except (ConnectionError, KeyError, IndexError, TypeError, ValueError) as exc:
            # Only our own ConnectionError messages are safe for public logs.
            detail = str(exc) if isinstance(exc, ConnectionError) else 'Unexpected API settings shape'
            self.results.append({'connection': connection, 'state': 'failed', 'detail': detail})
            return False

    def upsert(self, path, payload, fields, defaults=None, identity_fields=None):
        rows = self.api.call(path)
        name_field = fields['name']
        identity_fields = identity_fields or [fields['host']]
        hits = [r for r in rows if r.get(name_field) == payload[name_field]
                or all(r.get(k) == payload[k] for k in identity_fields)]
        hits.sort(key=lambda r: r['id'])
        existing = hits[0] if hits else {}
        desired = {**(defaults or {}), **existing, **payload}
        state = 'unchanged'
        if not existing:
            self.api.call(path, 'POST', desired)
            state = 'created'
        elif any(existing.get(k) != v for k, v in payload.items()):
            self.api.call(f'{path}/{existing["id"]}', 'PUT', desired)
            state = 'updated'
        for duplicate in hits[1:]:
            self.api.call(f'{path}/{duplicate["id"]}', 'DELETE')
            state = 'updated'
        return state

    def proxy(self, target):
        spec = self.wiring['kinds'][target['app']]['proxy']
        path = spec['path']
        key = self.entry.get('api_key')
        if not key:
            raise ConnectionError('Prowlarr API key is missing')
        self.api.headers['X-Api-Key'] = key
        schema = self.api.call(path + '/schema')
        schema = next((s for s in schema if s['implementation'] == spec['implementation']), None)
        if not schema:
            raise ConnectionError('Prowlarr has no FlareSolverr indexer proxy implementation')
        rows = self.api.call(path)
        hits = sorted([r for r in rows if r['implementation'] == spec['implementation']], key=lambda r:r['id'])
        existing = hits[0] if hits else {}
        tags = self.api.call(spec['tag_path'])
        tag = next((t for t in tags if t['label'] == spec['tag_label']), None)
        tag_created = tag is None
        if tag_created:
            tag = self.api.call(spec['tag_path'], 'POST', {'label':spec['tag_label']})
        payload = {**schema, **existing, 'name': spec['implementation'],
                   'tags':sorted(set(existing.get('tags', []) + [tag['id']]))}
        values = {spec['host_field']: target['host'].rstrip('/')}
        fields = [{**f, **({'value': values[f['name']]} if f['name'] in values else {})}
                  for f in payload['fields']]
        payload['fields'] = fields
        old = {f['name']:f.get('value') for f in existing.get('fields', [])}
        state = 'unchanged'
        if not existing:
            self.api.call(path, 'POST', payload)
            state = 'created'
        elif any(old.get(k) != v for k,v in values.items()) or existing.get('tags') != payload['tags']:
            self.api.call(f'{path}/{existing["id"]}', 'PUT', payload)
            state = 'updated'
        for row in hits[1:]:
            self.api.call(f'{path}/{row["id"]}', 'DELETE')
            state = 'updated'
        # A proxy with no indexers sharing its tag is disabled by Prowlarr.
        # Prowlarr itself only invokes FlareSolverr when it detects Cloudflare.
        for indexer in self.api.call(spec['indexer_path']):
            if tag['id'] not in indexer.get('tags', []):
                self.api.call(f'{spec["indexer_path"]}/{indexer["id"]}', 'PUT',
                              {**indexer, 'tags':sorted(set(indexer.get('tags', []) + [tag['id']]))})
                state = 'updated' if state == 'unchanged' else state
        if tag_created and state == 'unchanged':
            state = 'updated'
        return state

    def request_server(self, name):
        server = self.registry[name]
        contract = self.wiring['kinds'][server['app']]
        auth = contract['request_auth']
        credential = self.credentials.get(name, {})
        response_fields = self.spec['response_fields']
        public = self.api.call(self.spec['public_path'])
        settings = None
        if self.entry.get('api_key'):
            self.api.headers['X-Api-Key'] = self.entry['api_key']
            try:
                settings = self.api.call(self.spec['main_path'])
            except ConnectionError as exc:
                # Recover a stale key through the selected server's credential.
                if str(exc) not in [f'GET {self.spec["main_path"]}: HTTP {status}'
                                    for status in (401, 403)]:
                    raise
                self.api.headers.pop('X-Api-Key')
        if not settings:
            values = {k:credential[k] for k in auth['credential_fields']}
            if auth.get('server_type'):
                values['server_type'] = auth['server_type']
                if public.get(response_fields['server_type']) == self.spec['unconfigured_type']:
                    values.update(address(server['host']))
            self.api.call(auth['path'], 'POST', mapped(values, auth['fields']))
            settings = self.api.call(self.spec['main_path'])
        if settings[response_fields['server_type']] != auth['server_type']:
            raise ConnectionError('Configured media server kind differs from app.media_server')
        key = settings[response_fields['key']]
        # Ansible redacts known no_log input values in module output. Returning an
        # unchanged key would persist that redaction marker instead of the key.
        if key != self.entry.get('api_key'):
            self.secrets = {'api_key':key}
        path = auth['settings_path']
        current = self.api.call(path)
        endpoint = mapped(address(server['host']), auth['settings_fields'])
        drift = any(current.get(k) != v for k,v in endpoint.items())
        if drift:
            # GET includes read-only server metadata that the write schema rejects.
            self.api.call(path, 'POST', endpoint)
        if not public[response_fields['initialized']]:
            # Initialization is performed after all request-manager connections succeed.
            return 'created'
        return 'updated' if drift else 'unchanged'

    def request_arr(self, name, target):
        contract = self.spec['arr'][target['app']]
        api = self.factory(target['host'], {'X-Api-Key':target['api_key']})
        prefix = '/api/' + self.wiring['kinds'][target['app']]['api']
        source = self.wiring['arr_sources']
        fields = contract['fields']
        roots = api.call(prefix + '/' + source['root_path'])
        profiles = api.call(prefix + '/' + source['profile_path'])
        if not roots or not profiles:
            raise ConnectionError('The *arr needs an existing root folder and quality profile')
        rows = self.api.call(contract['path'])
        existing = next((r for r in rows if r[fields['name']] == name), {})
        # Preserve a valid operator-selected root/profile; repair stale values.
        root = next((r for r in roots if r[source['root_field']] == existing.get(fields['root'])),
                    sorted(roots, key=lambda r:r[source['root_field']])[0])
        profile = next((p for p in profiles if p[source['profile_id_field']] == existing.get(fields['profile_id'])),
                       sorted(profiles, key=lambda p:p[source['profile_id_field']])[0])
        first = sorted(n for n,e in self.registry.items() if e['app'] == target['app'])[0]
        payload = mapped({**address(target['host']), 'name':name, 'key':target['api_key'],
                          'root':root[source['root_field']],
                          'profile_id':profile[source['profile_id_field']],
                          'profile_name':profile[source['profile_name_field']], 'default':name == first}, fields)
        return self.upsert(contract['path'], payload, contract['fields'], contract['defaults'],
                           [fields[k] for k in ('host','port','path')])

    def library_server(self, name):
        server = self.registry[name]
        kind = server['app']
        contract = self.spec['servers'].get(kind)
        if not contract:
            raise ConnectionError(f'Maintainerr has no connection type for {kind}')
        settings = self.api.call(self.spec['settings_path'])
        current = self.api.call(contract['read_path'])
        values = {'url':server['host'].rstrip('/')}
        if contract.get('login'):
            # Reuse the persisted session token on an unchanged endpoint.
            if current.get(contract['fields']['url']) == values['url'] and current.get(contract['fields']['token']):
                values['token'] = current[contract['fields']['token']]
                values['user_id'] = current.get(contract['fields']['user_id'], '')
            else:
                credential = self.credentials.get(name, {})
                source = self.factory(server['host'], contract['login']['headers'])
                response = source.call(contract['login']['path'], 'POST',
                                       mapped(credential, contract['login']['fields']))
                response_fields = contract['login']['response_fields']
                values['token'] = response[response_fields['token']]
                values['user_id'] = response[response_fields['user']][response_fields['user_id']]
        else:
            values.update(address(server['host']))
            values['token'] = self.credentials[name]['token']
            values['name'] = name
            values['manual'] = True
        payload = mapped(values, contract['fields'])
        for field in contract.get('integer_fields', []):
            payload[field] = int(payload[field])
        comparable = dict(payload)
        if contract.get('token_path'):
            token_field = contract['fields']['token']
            token = values['token']
            masked = '****' if len(token) <= 6 else token[:3] + '...' + token[-3:]
            if current.get(token_field) == masked:
                comparable.pop(token_field)
        drift = any(current.get(k) != v for k,v in comparable.items())
        if drift:
            if contract.get('token_path'):
                self.api.call(contract['token_path'], 'POST',
                              {contract['fields']['token']:values['token']})
            self.api.call(contract['write_path'], contract.get('method','POST'), payload)
        if settings.get(self.spec['server_type_field']) != kind:
            self.api.call(self.spec['settings_path'], 'PATCH', {self.spec['server_type_field']:kind})
            drift = True
        self.api.call(contract['test_path'], contract.get('test_method','GET'),
                      payload if contract.get('test_method') == 'POST' else None)
        return 'updated' if drift else 'unchanged'

    def library_arr(self, name, target):
        contract = self.spec['arr'][target['app']]
        payload = mapped({'name':name,'host':target['host'].rstrip('/').lower(),
                          'key':target['api_key']}, contract['fields'])
        return self.upsert(contract['path'], payload, contract['fields'])

    def run(self):
        role = self.spec['role']
        if role == 'indexer_manager':
            proxies = [(n,e) for n,e in sorted(self.registry.items())
                       if self.wiring['kinds'][e['app']]['role'] == 'indexer_proxy']
            if len(proxies) > 1:
                self.result('indexer proxy', lambda: (_ for _ in ()).throw(ConnectionError('Multiple FlareSolverr instances; exactly one proxy can be selected')))
            elif proxies:
                self.result(proxies[0][0], lambda:self.proxy(proxies[0][1]))
        else:
            chosen = []
            def select():
                chosen.append(choose_server(self.entry,self.registry,self.wiring['kinds']))
            if not self.result('media server selection', select):
                return self.output()
            self.results.pop()  # selection is not a connection
            server_ok = True
            if chosen[0]:
                action = self.request_server if role == 'request_manager' else self.library_server
                server_ok = self.result(chosen[0], lambda:action(chosen[0]))
            if role == 'request_manager':
                if not server_ok:
                    return self.output()
                if not chosen[0]:
                    # A previously initialized manager can drive *arr apps even
                    # when its media server is outside this registry.
                    if not self.entry.get('api_key'):
                        return self.output()
                    self.api.headers['X-Api-Key'] = self.entry['api_key']
                    public = self.api.call(self.spec['public_path'])
                    if not public[self.spec['response_fields']['initialized']]:
                        return self.output()
            for name,target in sorted(self.registry.items()):
                if target['app'] in self.spec['arr']:
                    action = self.request_arr if role == 'request_manager' else self.library_arr
                    self.result(name, lambda n=name,t=target:action(n,t))
            if role == 'request_manager' and not any(r['state']=='failed' for r in self.results):
                if not self.api.call(self.spec['public_path'])[self.spec['response_fields']['initialized']]:
                    self.api.call(self.spec['initialize_path'], 'POST', {})
                    self.changed = True
            if self.spec.get('audit'):
                if self.secrets.get('api_key'):
                    self.api.headers['X-Api-Key'] = self.secrets['api_key']
                self.audit()
        return self.output()

    def known_hosts(self):
        """Hosts the registry holds: each entry's own, and the address it was migrated from."""
        hosts = set()
        for entry in self.registry.values():
            for key in ('host', 'migrated_from'):
                if isinstance(entry.get(key), str) and entry[key]:
                    url = entry[key] if '://' in entry[key] else 'http://' + entry[key]
                    hosts.add((urllib.parse.urlsplit(url).hostname or '').lower())
        return hosts

    def audit(self):
        """Name each link setting whose host no registry entry holds. Read-only."""
        known = self.known_hosts()
        for link in self.spec.get('audit', []):
            try:
                rows = self.api.call(link['path'])
            except ConnectionError:
                continue  # an app not yet set up has no links to name
            for row in rows if isinstance(rows, list) else [rows]:
                held = str(row.get(link['host']) or '')
                if not held:
                    continue
                url = held if '://' in held else 'http://' + held
                host = (urllib.parse.urlsplit(url).hostname or '').lower()
                if host in known:
                    continue
                if link.get('port') and row.get(link['port']):
                    held = f'{held}:{row[link["port"]]}'
                label = link['label'] + (f' {row[link["name"]]}' if row.get(link.get('name', '')) else '')
                self.results.append({'connection': f'{self.name} {label} link', 'state': 'unregistered',
                                     'detail': f'holds {held}, which no media registry entry holds; left unchanged'})

    def output(self):
        return {'changed':self.changed,'connections':self.results,'credentials':self.secrets}


def main():
    from ansible.module_utils.basic import AnsibleModule
    module = AnsibleModule(argument_spec={
        'name':{'type':'str','required':True},
        'registry':{'type':'dict','required':True},
        'wiring':{'type':'dict','required':True},
        'credentials':{'type':'dict','required':True,'no_log':True}})
    worker = Reconciler(**module.params)
    try:
        result = worker.run()
    except (ConnectionError, KeyError, IndexError, TypeError, ValueError):
        worker.results.append({'connection':worker.name,'state':'failed',
                               'detail':'Could not complete media setup; check app API compatibility'})
        result = worker.output()
    module.exit_json(**result)


if __name__ == '__main__':
    main()
