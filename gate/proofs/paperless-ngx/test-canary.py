#!/usr/bin/env python3
"""Exercise API recovery assertions, including corrupt data and missing OCR search."""
import copy
import importlib.util
import io
import sys
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

spec = importlib.util.spec_from_file_location('canary', ROOT / 'ansible/roles/paperless-ngx/files/drill-canary.py')
canary = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {'PIL': MagicMock(), 'requests': MagicMock()}):
    spec.loader.exec_module(canary)
canary.pdf_bytes = lambda canary_id: b'%PDF-image-only-' + canary_id.encode()
name = 'p2-paperless-fixture'
tag = dict(id=1, name=name, color='#123456', match='recovery', matching_algorithm=1, is_insensitive=True)
doc = dict(id=2, title=name, content=canary.TEXT, tags=[1])


class API:
    def __init__(self):
        self.headers = {}
        self.tag, self.doc = copy.deepcopy(tag), copy.deepcopy(doc)
        self.download = canary.pdf_bytes(name)
        self.search = True

    def request(self, method, url, **kwargs):
        path = url.split('/api/')[1]
        response = MagicMock(content=self.download)
        if path == 'token/':
            data = {'token': 'fixture'}
        elif path == 'tags/':
            data = {'results': [self.tag] if self.tag else []}
        elif path == 'documents/':
            docs = [self.doc] if self.doc else []
            if 'query' in kwargs.get('params', {}) and not self.search:
                docs = []
            data = {'results': docs}
        elif path.endswith('download/'):
            data = {}
        elif method == 'DELETE':
            if path.startswith('documents/'):
                self.doc = None
            else:
                self.tag = None
            data = {}
        else:
            raise AssertionError((method, path))
        response.json.return_value = data
        return response


def run(api, action='verify', final=False):
    with patch.object(canary.requests, 'Session', return_value=api), patch.dict(
        canary.os.environ, PAPERLESS_ADMIN_USER='fixture', PAPERLESS_ADMIN_PASSWORD='fixture'
    ), redirect_stdout(io.StringIO()):
        canary.main({'action': action, 'id': 'fixture', 'final': final})


run(API())
for corrupt in ('download', 'ocr', 'search', 'color', 'tag', 'missing'):
    api = API()
    if corrupt == 'download':
        api.download = b'wrong recovery point'
    elif corrupt == 'ocr':
        api.doc['content'] = 'wrong text'
    elif corrupt == 'search':
        api.search = False
    elif corrupt == 'color':
        api.tag['color'] = '#000000'
    elif corrupt == 'tag':
        api.doc['tags'] = []
    else:
        api.doc = None
    try:
        run(api)
    except AssertionError:
        pass
    else:
        raise AssertionError('Accepted corrupt ' + corrupt)
api = API()
api.doc = api.tag = None
run(api, 'fresh')
try:
    run(API(), 'fresh')
except AssertionError:
    pass
else:
    raise AssertionError('Accepted canaries on fresh install')
api = API()
run(api, final=True)
assert api.doc is api.tag is None
print('Paperless API canary: exact PDF/OCR/tag, missing search, fresh absence and cleanup PASS')
