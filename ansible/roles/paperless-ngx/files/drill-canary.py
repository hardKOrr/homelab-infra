#!/usr/bin/env python3
"""Paperless recovery canary: JSON action/id/final on stdin, run inside the app.

An image-only PDF forces OCR. Its downloaded original must match byte for byte;
its complete OCR content and API search must survive recovery, alongside a tag's
configuration. Final verification removes only this drill's document and tag.
"""
import hashlib
import io
import json
import os
import sys
import time

import requests
from PIL import Image, ImageDraw, ImageFont

TEXT = 'Paperless recovery evidence'


def pdf_bytes(canary_id):
    # Trash retains checksums: distinct drill metadata avoids duplicate-upload rejection.
    image = Image.new('RGB', (1600, 400), 'white')
    font = ImageFont.load_default(size=64)
    ImageDraw.Draw(image).text((70, 150), TEXT, fill='black', font=font)
    out = io.BytesIO()
    fixed = time.gmtime(1577836800)
    image.save(out, format='PDF', resolution=150, creationDate=fixed, modDate=fixed,
               title=canary_id)
    return out.getvalue()


def main(params):
    action = params['action']
    assert action in ('create', 'fresh', 'verify'), action
    name = 'p2-paperless-' + params['id']
    session = requests.Session()
    base = 'http://localhost:8000/api/'

    def api(method, path, **kwargs):
        response = session.request(method, base + path, timeout=60, **kwargs)
        response.raise_for_status()
        return response

    token = api('POST', 'token/', json={
        'username': os.environ['PAPERLESS_ADMIN_USER'],
        'password': os.environ['PAPERLESS_ADMIN_PASSWORD'],
    }).json()['token']
    session.headers['Authorization'] = 'Token ' + token

    def tags():
        return api('GET', 'tags/', params={'name__iexact': name}).json()['results']

    def documents():
        return api('GET', 'documents/', params={'title__iexact': name}).json()['results']

    if action == 'fresh':
        assert documents() == [], 'PDF survived Remove'
        assert tags() == [], 'Tag survived Remove'
        print('Paperless fresh: PDF and configuration tag absent')
        return

    pdf = pdf_bytes(name)
    if action == 'create':
        assert not documents() and not tags(), 'Canary already exists'
        tag = api('POST', 'tags/', json={
            'name': name, 'color': '#123456', 'match': 'recovery',
            'matching_algorithm': 1, 'is_insensitive': True,
        }).json()
        api('POST', 'documents/post_document/', data={
            'title': name, 'tags': str(tag['id']),
        }, files={'document': (name + '.pdf', pdf, 'application/pdf')})
        # OCR is asynchronous; wait for the indexed content, with a bounded deadline.
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            docs = documents()
            if len(docs) == 1 and docs[0]['content'].strip() == TEXT:
                break
            time.sleep(3)
        else:
            raise AssertionError('Uploaded PDF did not produce the exact OCR text')

    docs, config = documents(), tags()
    assert len(docs) == len(config) == 1, 'Missing or duplicated canary'
    doc, tag = docs[0], config[0]
    assert doc['title'] == tag['name'] == name
    assert doc['content'].strip() == TEXT, 'OCR text differs'
    assert tag['color'] == '#123456' and tag['match'] == 'recovery'
    assert tag['matching_algorithm'] == 1 and tag['is_insensitive'] is True
    assert tag['id'] in doc['tags'], 'Document lost its tag'
    downloaded = api('GET', f"documents/{doc['id']}/download/", params={'original': 'true'}).content
    assert downloaded == pdf, 'Original PDF bytes differ'
    found = api('GET', 'documents/', params={'query': 'recovery', 'title__iexact': name}).json()
    assert [d['id'] for d in found['results']] == [doc['id']], 'OCR API search missed the PDF'
    print('Paperless PDF SHA256=' + hashlib.sha256(pdf).hexdigest()
          + '; exact OCR text, API search and configuration tag: PASS')
    if params.get('final'):
        api('DELETE', f"documents/{doc['id']}/")
        api('DELETE', f"tags/{tag['id']}/")
        assert not documents() and not tags(), 'Final cleanup failed'


if __name__ == '__main__':
    main(json.load(sys.stdin))
