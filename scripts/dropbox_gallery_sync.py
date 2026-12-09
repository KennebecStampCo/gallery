#!/usr/bin/env python3
"""Move selected JPEGs from Dropbox to this GitHub repository via cloud APIs.

Designed for GitHub Actions. No persistent local Git clone is needed.
Each successful batch creates its own commit for interruption-safe recovery.
"""
import base64
import hashlib
import json
import os
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

DROPBOX_RPC = 'https://api.dropboxapi.com/2'
DROPBOX_CONTENT = 'https://content.dropboxapi.com/2'
GITHUB_API = 'https://api.github.com'
BATCH_SIZE = 40
MAX_FILE_BYTES = 20 * 1024 * 1024  # Conservative cap for reliable blob API uploads.


def require_env(name):
    value = os.environ.get(name, '').strip()
    if not value:
        raise ValueError(f'Missing required setting or GitHub secret: {name}')
    return value


def request_json(url, *, token=None, data=None, method=None, headers=None, retries=5):
    h = dict(headers or {})
    h.setdefault('Accept', 'application/json')
    if token:
        h['Authorization'] = f'Bearer {token}'
    if data is not None:
        if isinstance(data, dict):
            data = json.dumps(data).encode('utf-8')
            h.setdefault('Content-Type', 'application/json')
    for attempt in range(retries):
        try:
            with urlopen(Request(url, data=data, headers=h, method=method), timeout=120) as r:
                raw = r.read()
                return json.loads(raw.decode('utf-8')) if raw else {}
        except HTTPError as exc:
            detail = exc.read(1200).decode('utf-8', errors='replace')
            retryable = exc.code in (429, 500, 502, 503, 504)
            if retryable and attempt < retries - 1:
                delay = min(3 * (2 ** attempt), 45)
                print(f'HTTP {exc.code}, retry {attempt+1}/{retries-1} in {delay}s', flush=True)
                time.sleep(delay)
                continue
            raise RuntimeError(f'HTTP {exc.code} for {url.split("?")[0]}: {detail}') from None
        except (URLError, TimeoutError) as exc:
            if attempt < retries - 1:
                time.sleep(min(3 * (2 ** attempt), 45))
                continue
            raise RuntimeError(f'Network error: {exc}') from None


def dropbox_access_token(key, secret, refresh):
    encoded = urlencode({
        'grant_type': 'refresh_token',
        'refresh_token': refresh,
        'client_id': key,
        'client_secret': secret,
    }).encode('utf-8')
    response = request_json('https://api.dropboxapi.com/oauth2/token',
                            data=encoded, method='POST',
                            headers={'Content-Type': 'application/x-www-form-urlencoded'})
    return response['access_token']


def dropbox_files(access_token, folder):
    result = request_json(f'{DROPBOX_RPC}/files/list_folder', token=access_token,
                          data={'path': folder, 'recursive': False, 'limit': 2000})
    files = []
    while True:
        files.extend(x for x in result['entries'] if x.get('.tag') == 'file')
        if not result.get('has_more'):
            break
        result = request_json(f'{DROPBOX_RPC}/files/list_folder/continue',
                              token=access_token, data={'cursor': result['cursor']})
    return files


def dropbox_download(access_token, file_path):
    h = {'Dropbox-API-Arg': json.dumps({'path': file_path}),
         'Authorization': f'Bearer {access_token}'}
    for attempt in range(5):
        try:
            with urlopen(Request(f'{DROPBOX_CONTENT}/files/download', headers=h), timeout=180) as r:
                result = r.read(MAX_FILE_BYTES + 1)
                if len(result) > MAX_FILE_BYTES:
                    raise ValueError(f'File exceeds {MAX_FILE_BYTES // (1024*1024)} MiB cap')
                return result
        except HTTPError as exc:
            detail = exc.read(1000).decode('utf-8', errors='replace')
            if exc.code in (429, 500, 502, 503, 504) and attempt < 4:
                time.sleep(min(3 * 2**attempt, 45))
                continue
            raise RuntimeError(f'Dropbox download failed HTTP {exc.code}: {detail}') from None
        except (URLError, TimeoutError) as exc:
            if attempt < 4:
                time.sleep(min(3 * 2**attempt, 45))
                continue
            raise RuntimeError(f'Dropbox download failed: {exc}') from None


def git_blob_sha(data):
    return hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest()


class Github:
    def __init__(self, owner_repo, token, branch):
        self.root = f'{GITHUB_API}/repos/{owner_repo}'
        self.token = token
        self.branch = branch

    def api(self, endpoint, *, method='GET', body=None):
        return request_json(self.root + endpoint, token=self.token, method=method,
                            data=body, headers={'Accept': 'application/vnd.github+json',
                                                'X-GitHub-Api-Version': '2022-11-28'})

    def head(self):
        ref = self.api('/git/ref/heads/' + quote(self.branch, safe='/'))
        commit_sha = ref['object']['sha']
        commit = self.api('/git/commits/' + commit_sha)
        return commit_sha, commit['tree']['sha']

    def contents_of_folder(self, root_tree, parts):
        """Traverse tree non-recursively, avoiding GitHub's recursive tree truncation."""
        sha = root_tree
        for part in parts:
            tree = self.api('/git/trees/' + sha)
            found = next((e for e in tree['tree'] if e['path'] == part), None)
            if found is None:
                return {}
            if found['type'] != 'tree':
                raise ValueError(f'Destination component {part!r} is a file, not a directory')
            sha = found['sha']
        tree = self.api('/git/trees/' + sha)
        if tree.get('truncated'):
            raise RuntimeError('GitHub directory tree truncated; refusing incomplete comparison')
        return {e['path']: e for e in tree['tree'] if e['type'] == 'blob'}

    def upload_blob(self, data):
        blob = self.api('/git/blobs', method='POST', body={
            'content': base64.b64encode(data).decode('ascii'), 'encoding': 'base64'})
        return blob['sha']

    def commit_batch(self, head_sha, tree_sha, dest, entries):
        tree_spec = [{'path': f'{dest}/{name}', 'mode': '100644', 'type': 'blob', 'sha': sha}
                     for name, sha in entries]
        new_tree = self.api('/git/trees', method='POST', body={
            'base_tree': tree_sha, 'tree': tree_spec})['sha']
        commit = self.api('/git/commits', method='POST', body={
            'message': f'Add {len(entries)} Dropbox gallery images to {dest}',
            'tree': new_tree, 'parents': [head_sha]})['sha']
        self.api('/git/refs/heads/' + quote(self.branch, safe='/'), method='PATCH',
                 body={'sha': commit, 'force': False})
        return commit, new_tree

    def request_pages_build(self):
        return self.api('/pages/builds', method='POST', body={})


def main():
    folder = require_env('INPUT_DROPBOX_FOLDER')
    dest = require_env('INPUT_GITHUB_FOLDER')
    prefix = os.environ.get('INPUT_FILENAME_PREFIX', '').strip()
    max_files = int(os.environ.get('INPUT_TEST_LIMIT', '0'))
    branch = os.environ.get('INPUT_BRANCH', 'main')
    if not folder.startswith('/') or folder == '/':
        raise ValueError('Dropbox folder must be a specific absolute path, e.g. /Stamp dealer/Lot #9')
    if not re.fullmatch(r'Lot\d{4}', dest):
        raise ValueError('Destination must be a simple lot directory, e.g. Lot0009')
    if '/' in prefix or '\\' in prefix or '..' in prefix:
        raise ValueError('Filename prefix contains invalid characters')
    if max_files < 0:
        raise ValueError('Test limit must be zero or positive')
    if branch != 'main':
        raise ValueError('This workflow is intentionally restricted to the main branch')

    key = require_env('DROPBOX_APP_KEY')
    secret = require_env('DROPBOX_APP_SECRET')
    refresh = require_env('DROPBOX_REFRESH_TOKEN')
    github_token = require_env('GITHUB_TOKEN')
    repo = require_env('GITHUB_REPOSITORY')
    db_token = dropbox_access_token(key, secret, refresh)
    print(f'Connected to Dropbox. Listing {folder}', flush=True)
    all_files = dropbox_files(db_token, folder)
    selected = [f for f in all_files if f['name'].lower().endswith(('.jpg', '.jpeg'))
                and f['name'].startswith(prefix)]
    selected.sort(key=lambda f: (f['name'].lower(), f['name']))
    if max_files:
        selected = selected[:max_files]
    print(f'Selected {len(selected)} of {len(all_files)} files; prefix={prefix!r}; test_limit={max_files}', flush=True)
    if not selected:
        raise RuntimeError('No matching JPG/JPEG files; check the source folder and filename prefix.')
    seen = set()
    for f in selected:
        name = f['name']
        if name in seen or name in ('.', '..') or '/' in name or '\\' in name:
            raise ValueError(f'Duplicate or unsafe filename: {name}')
        seen.add(name)
        if f['size'] > MAX_FILE_BYTES:
            raise RuntimeError(f'Oversized selected image {name}: {f["size"]} bytes. '
                               'Remove it from the selection or reduce its size before retrying.')

    gh = Github(repo, github_token, branch)
    head_sha, tree_sha = gh.head()
    existing = gh.contents_of_folder(tree_sha, dest.split('/'))
    print(f'Existing GitHub images in {dest}: {len(existing)}', flush=True)
    pending = []
    reuse_count = 0
    uploaded_count = 0
    for i, f in enumerate(selected, 1):
        name = f['name']
        # Fetch bytes to compare exact content, avoiding unintentional replacement.
        data = dropbox_download(db_token, f['path_lower'])
        sha = git_blob_sha(data)
        old = existing.get(name)
        if old:
            if old['sha'] != sha:
                raise RuntimeError(f'COLLISION: {dest}/{name} exists with different bytes. '
                                   'No file has been overwritten. Rename/correct the source.')
            reuse_count += 1
            print(f'[{i}/{len(selected)}] Already present: {name}', flush=True)
            continue
        returned_sha = gh.upload_blob(data)
        if returned_sha != sha:
            raise RuntimeError(f'GitHub blob SHA mismatch: {name}')
        pending.append((name, sha))
        uploaded_count += 1
        print(f'[{i}/{len(selected)}] Uploaded: {name}', flush=True)
        if len(pending) == BATCH_SIZE:
            head_sha, tree_sha = gh.commit_batch(head_sha, tree_sha, dest, pending)
            existing.update({n: {'sha': s, 'type': 'blob'} for n, s in pending})
            print(f'Committed {len(pending)} images: {head_sha[:12]}', flush=True)
            pending = []

    if pending:
        head_sha, tree_sha = gh.commit_batch(head_sha, tree_sha, dest, pending)
        print(f'Committed final {len(pending)} images: {head_sha[:12]}', flush=True)

    # Independent server-side verification of committed paths.
    final_head, final_tree = gh.head()
    final_entries = gh.contents_of_folder(final_tree, dest.split('/'))
    missing = [f['name'] for f in selected if f['name'] not in final_entries]
    if missing:
        raise RuntimeError(f'Post-commit verification failed; missing: {missing[:10]}')
    print(f'REPOSITORY SUCCESS: {len(selected)} selected files present. '
          f'New uploads: {uploaded_count}, already present: {reuse_count}.', flush=True)
    print(f'https://github.com/{repo}/tree/{branch}/{dest}', flush=True)

    # A GITHUB_TOKEN push does NOT automatically trigger GitHub Pages builds.
    # Request a build explicitly when using branch-based GitHub Pages.
    try:
        build = gh.request_pages_build()
        print(f'Pages build requested: {build.get("status", "accepted")}', flush=True)
    except Exception as exc:
        print(f'WARNING: Files are committed, but Pages rebuild could not be requested: {exc}',
              file=sys.stderr, flush=True)
        print('Check your repository Pages settings / deployment before using public image URLs.',
              file=sys.stderr, flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(f'ERROR: {exc}', file=sys.stderr, flush=True)
        print('Previous successful 40-file commits remain. Rerun with the same inputs to resume.',
              file=sys.stderr, flush=True)
        sys.exit(1)
