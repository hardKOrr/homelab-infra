#!/usr/bin/env python3
"""#1211: media kinds, explicit server choice and repeatable connection updates."""
import copy
import importlib.util
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from repo_root import ROOT
import yaml

spec = importlib.util.spec_from_file_location('media_connections', ROOT / 'ansible/library/media_connections.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
WIRING = yaml.safe_load((ROOT / 'ansible/vars/media-wiring.yml').read_text())['media_wiring']


class FakeAPI:
    def __init__(self, host, headers=None):
        self.host, self.headers = host, headers or {}
        self.data, self.writes, self.fail = {}, [], set()

    def call(self, path, method='GET', body=None):
        if path in self.fail:
            raise m.ConnectionError('simulated failed connection')
        if method == 'GET':
            return copy.deepcopy(self.data[path])
        self.writes.append((path, method, copy.deepcopy(body)))
        base, _, suffix = path.rpartition('/')
        if path.endswith('/initialize'):
            self.data['/api/v1/settings/public']['initialized'] = True
        elif method == 'DELETE':
            self.data[base] = [r for r in self.data[base] if str(r['id']) != suffix]
        elif method == 'PUT':
            self.data[base] = [body if str(r['id']) == suffix else r for r in self.data[base]]
        elif method == 'POST' and isinstance(self.data.get(path), list):
            self.data[path].append({**body, 'id': max([r['id'] for r in self.data[path]] + [0]) + 1})
        elif method in ('PATCH','POST') and isinstance(self.data.get(path), dict):
            self.data[path].update(body)
        return self.data[path][-1] if method == 'POST' and isinstance(self.data.get(path), list) else {'status':'OK'}


class Connections(unittest.TestCase):
    def make(self, name, registry):
        self.apis = {}
        def factory(host, headers=None):
            if host not in self.apis:
                self.apis[host] = FakeAPI(host, headers)
            return self.apis[host]
        worker = m.Reconciler(name, registry, WIRING, {}, factory)
        return worker

    def test_kinds_and_defaults(self):
        for kind, role in [('jellyfin','media_server'),('emby','media_server'),('plex','media_server'),
                           ('flaresolverr','indexer_proxy'),('jellyseerr','request_manager'),('maintainerr','library_manager')]:
            self.assertEqual(WIRING['kinds'][kind]['role'],role)
            defaults = yaml.safe_load((ROOT / f'ansible/vars/app-defaults/{kind}.yml').read_text())
            self.assertEqual(defaults[kind+'_defaults']['app']['media_kind'],kind)
        self.assertEqual(WIRING['kinds']['emby']['request_auth']['server_type'],3)

    def test_server_selection(self):
        registry = {'a':{'app':'jellyfin'},'b':{'app':'plex'}}
        with self.assertRaisesRegex(m.ConnectionError,'candidates: a, b'):
            m.choose_server({},registry,WIRING['kinds'])
        self.assertEqual(m.choose_server({'media_server':'b'},registry,WIRING['kinds']),'b')
        with self.assertRaisesRegex(m.ConnectionError,'not a media server'):
            m.choose_server({'media_server':'gone'},registry,WIRING['kinds'])
        self.assertIsNone(m.choose_server({}, {}, WIRING['kinds']))
        self.assertEqual(m.choose_server({}, {'a':registry['a']},WIRING['kinds']),'a')

    def test_missing_choice_is_degradation(self):
        worker = self.make('requests', {'requests':{'app':'jellyseerr','host':'http://requests'},
                            'a':{'app':'jellyfin'}, 'b':{'app':'plex'}})
        result = worker.run()
        self.assertFalse(result['changed'])
        self.assertEqual(result['connections'][0]['state'],'failed')
        self.assertIn('a, b',result['connections'][0]['detail'])

    def test_proxy_adopts_updates_and_removes_duplicates(self):
        worker = self.make('indexers', {'indexers':{'app':'prowlarr','host':'http://indexers','api_key':'key'}})
        path = WIRING['kinds']['flaresolverr']['proxy']['path']
        row = {'id':1,'name':'old','implementation':'FlareSolverr','fields':[{'name':'host','value':'http://old'},{'name':'requestTimeout','value':60}]}
        worker.api.data = {path:[row,{**row,'id':2}],path+'/schema':[copy.deepcopy(row)],
                           '/api/v1/tag':[], '/api/v1/indexer':[{'id':9,'tags':[]}]}
        worker.api.data['/api/v1/indexer/9'] = {}
        self.assertEqual(worker.proxy({'app':'flaresolverr','host':'http://new'}),'updated')
        self.assertEqual(len(worker.api.data[path]),1)
        self.assertEqual(worker.api.data[path][0]['tags'],[1])
        self.assertEqual(worker.api.data['/api/v1/indexer'][0]['tags'],[1])
        self.assertEqual(worker.api.data[path][0]['fields'][1]['value'],60)
        worker.api.writes.clear()
        self.assertEqual(worker.proxy({'app':'flaresolverr','host':'http://new'}),'unchanged')
        self.assertEqual(worker.api.writes,[])

    def test_request_arr_valid_profiles_defaults_and_second_run(self):
        registry = {'requests':{'app':'jellyseerr','host':'http://requests'},
                    'z':{'app':'sonarr','host':'http://z','api_key':'zkey'},
                    'a':{'app':'sonarr','host':'http://a','api_key':'akey'}}
        worker = self.make('requests',registry)
        path = WIRING['kinds']['jellyseerr']['arr']['sonarr']['path']
        worker.api.data[path] = []
        for n in ['z','a']:
            api = worker.factory(registry[n]['host'])
            api.data = {'/api/v3/rootfolder':[{'path':'/tv'}],
                        '/api/v3/qualityprofile':[{'id':4,'name':'HD'}]}
            self.assertEqual(worker.request_arr(n,registry[n]),'created')
        rows = worker.api.data[path]
        self.assertEqual([(r['name'],r['isDefault']) for r in rows],[('z',False),('a',True)])
        self.assertEqual(rows[0]['activeDirectory'],'/tv')
        self.assertEqual(rows[0]['activeProfileId'],4)
        worker.api.writes.clear()
        for n in ['z','a']:
            self.assertEqual(worker.request_arr(n,registry[n]),'unchanged')
        self.assertEqual(worker.api.writes,[])
        worker.factory('http://a').data['/api/v3/rootfolder'] = []
        with self.assertRaisesRegex(m.ConnectionError,'existing root folder'):
            worker.request_arr('a',registry['a'])

    def test_first_run_setup_persists_key_and_second_run_does_not_write(self):
        registry = {'requests':{'app':'jellyseerr','host':'http://requests'},
                    'server':{'app':'jellyfin','host':'http://server:8096'}}
        worker = self.make('requests',registry)
        worker.credentials = {'server':{'username':'admin','password':'proof-password'}}
        worker.api.data = {'/api/v1/settings/public':{'initialized':False,'mediaServerType':4},
                           '/api/v1/settings/main':{'mediaServerType':2,'apiKey':'generated-proof-key'},
                           '/api/v1/settings/jellyfin':{'ip':'server','port':8096,'useSsl':False,'urlBase':''}}
        result = worker.run()
        self.assertEqual(result['credentials'],{'api_key':'generated-proof-key'})
        self.assertTrue(result['changed'])
        auth = worker.api.writes[0]
        self.assertEqual(auth[0],'/api/v1/auth/jellyfin')
        self.assertEqual(auth[2],{'username':'admin','password':'proof-password','serverType':2,
                                  'hostname':'server','port':8096,'useSsl':False,'urlBase':''})
        self.assertEqual(worker.api.writes[-1][0],'/api/v1/settings/initialize')
        registry['requests']['api_key'] = result['credentials']['api_key']
        worker.api.writes.clear()
        second = m.Reconciler('requests',registry,WIRING,worker.credentials,worker.factory).run()
        self.assertFalse(second['changed'])
        self.assertEqual(second['credentials'],{})
        self.assertEqual(worker.api.writes,[])

    def test_request_server_recovers_rejected_key_through_server_login(self):
        registry = {'requests':{'app':'jellyseerr','host':'http://requests','api_key':'stale-key'},
                    'server':{'app':'plex','host':'http://server:32400'}}
        worker = self.make('requests',registry)
        worker.credentials = {'server':{'token':'server-token'}}
        worker.api.data = {'/api/v1/settings/public':{'initialized':True,'mediaServerType':1},
                           '/api/v1/settings/main':{'mediaServerType':1,'apiKey':'current-key'},
                           '/api/v1/settings/plex':{'ip':'server','port':32400,'useSsl':False}}
        call = worker.api.call
        def authenticated(path, method='GET', body=None):
            if path == '/api/v1/settings/main' and worker.api.headers.get('X-Api-Key') == 'stale-key':
                raise m.ConnectionError('GET /api/v1/settings/main: HTTP 403')
            return call(path,method,body)
        worker.api.call = authenticated
        self.assertEqual(worker.request_server('server'),'unchanged')
        self.assertEqual(worker.secrets,{'api_key':'current-key'})
        self.assertEqual(worker.api.writes[0],('/api/v1/auth/plex','POST',{'authToken':'server-token'}))

    def test_request_server_endpoint_repair_omits_read_only_metadata(self):
        registry = {'requests':{'app':'jellyseerr','host':'http://requests','api_key':'proof-key'},
                    'server':{'app':'plex','host':'http://server:32400'}}
        worker = self.make('requests',registry)
        worker.api.data = {'/api/v1/settings/public':{'initialized':True,'mediaServerType':1},
                           '/api/v1/settings/main':{'mediaServerType':1,'apiKey':'proof-key'},
                           '/api/v1/settings/plex':{'ip':'old-server','port':32400,'useSsl':False,
                                                   'name':'Read only','machineId':'read-only-id'}}
        self.assertEqual(worker.request_server('server'),'updated')
        self.assertEqual(worker.api.writes[0][2],{'ip':'server','port':32400,'useSsl':False})
        worker.api.writes.clear()
        self.assertEqual(worker.request_server('server'),'unchanged')
        self.assertEqual(worker.api.writes,[])

    def test_partial_setup_logs_in_without_resupplying_hostname(self):
        registry = {'requests':{'app':'jellyseerr','host':'http://requests'},
                    'server':{'app':'emby','host':'http://server:8096'}}
        worker = self.make('requests',registry)
        worker.credentials = {'server':{'username':'admin','password':'proof-password'}}
        worker.api.data = {'/api/v1/settings/public':{'initialized':False,'mediaServerType':3},
                           '/api/v1/settings/main':{'mediaServerType':3,'apiKey':'generated-proof-key'},
                           '/api/v1/settings/jellyfin':{'ip':'server','port':8096,'useSsl':False,'urlBase':''}}
        self.assertEqual(worker.request_server('server'),'created')
        self.assertNotIn('hostname',worker.api.writes[0][2])
        self.assertEqual(worker.api.writes[0][2]['serverType'],3)

    def test_initialized_request_manager_wires_arr_without_registered_media_server(self):
        registry = {'requests':{'app':'jellyseerr','host':'http://requests','api_key':'proof-key'},
                    'a':{'app':'sonarr','host':'http://a','api_key':'key'}}
        worker = self.make('requests',registry)
        worker.api.data = {'/api/v1/settings/public':{'initialized':True},
                           '/api/v1/settings/sonarr':[]}
        worker.factory('http://a').data = {'/api/v3/rootfolder':[{'path':'/tv'}],
                                         '/api/v3/qualityprofile':[{'id':1,'name':'HD'}]}
        result = worker.run()
        self.assertTrue(result['changed'])
        self.assertEqual(result['connections'],[{'connection':'requests → a','state':'created'}])
        self.assertEqual(worker.api.headers['X-Api-Key'],'proof-key')

    def test_same_host_different_arr_ports_remain_separate(self):
        registry = {'requests':{'app':'jellyseerr','host':'http://requests'},
                    'a':{'app':'sonarr','host':'http://shared:8989','api_key':'key'},
                    'b':{'app':'sonarr','host':'http://shared:8990','api_key':'key'}}
        worker = self.make('requests',registry)
        worker.api.data['/api/v1/settings/sonarr'] = []
        for name in ['a','b']:
            worker.factory(registry[name]['host']).data = {
                '/api/v3/rootfolder':[{'path':'/tv'}],
                '/api/v3/qualityprofile':[{'id':1,'name':'HD'}]}
            self.assertEqual(worker.request_arr(name,registry[name]),'created')
        self.assertEqual(len(worker.api.data['/api/v1/settings/sonarr']),2)

    def test_library_connection_failure_does_not_skip_other_arr(self):
        registry = {'library':{'app':'maintainerr','host':'http://library'},
                    'a':{'app':'sonarr','host':'http://a','api_key':'key'},
                    'b':{'app':'radarr','host':'http://b','api_key':'key'}}
        worker = self.make('library',registry)
        worker.api.fail.add('/api/settings/sonarr')
        worker.api.data['/api/settings/radarr'] = []
        result = worker.run()
        self.assertEqual([r['state'] for r in result['connections']],['failed','created'])
        self.assertTrue(result['changed'])
        self.assertEqual(worker.library_arr('b',registry['b']),'unchanged')

    def test_unsupported_server_kind_names_kind(self):
        registry = {'library':{'app':'maintainerr','host':'http://library'}, 'server':{'app':'emby','host':'http://server'}}
        worker = self.make('library',registry)
        worker.spec = copy.deepcopy(worker.spec)
        del worker.spec['servers']['emby']
        result = worker.run()
        self.assertEqual(result['connections'][0]['state'],'failed')
        self.assertIn('emby',result['connections'][0]['detail'])

    def test_library_plex_numeric_flags_and_repeat(self):
        registry = {'library':{'app':'maintainerr','host':'http://library'},
                    'server':{'app':'plex','host':'http://server:32400'}}
        worker = self.make('library',registry)
        worker.credentials = {'server':{'token':'proof-token'}}
        worker.api.data = {'/api/settings':{'media_server_type':'plex'},
                           '/api/settings/test/plex':True}
        self.assertEqual(worker.library_server('server'),'updated')
        patch = next(body for path, method, body in worker.api.writes
                     if path == '/api/settings' and method == 'PATCH')
        self.assertIs(type(patch['plex_ssl']),int)
        self.assertIs(type(patch['plex_manual_mode']),int)
        self.assertEqual((patch['plex_ssl'],patch['plex_manual_mode']),(0,1))
        worker.api.writes.clear()
        self.assertEqual(worker.library_server('server'),'unchanged')
        self.assertEqual(worker.api.writes,[])

    def test_library_reuses_existing_server_token(self):
        registry = {'library':{'app':'maintainerr','host':'http://library'}, 'server':{'app':'jellyfin','host':'http://server'}}
        worker = self.make('library',registry)
        worker.api.data = {'/api/settings':{'media_server_type':'jellyfin'},
                           '/api/settings/jellyfin':{'jellyfin_url':'http://server','jellyfin_api_key':'saved-token','jellyfin_user_id':'admin'},
                           '/api/settings/jellyfin/test':{}}
        self.assertEqual(worker.library_server('server'),'unchanged')
        self.assertEqual(len(worker.api.writes),1)  # read-only connection probe is POST
        self.assertEqual(worker.api.writes[0][0],'/api/settings/jellyfin/test')
        self.assertEqual(len(self.apis),1)  # no new source-server login


if __name__ == '__main__':
    unittest.main()
