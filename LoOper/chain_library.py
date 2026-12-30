"""chain_library.py — the public chain library, app side.

What this module does: the APP half of the public chain library.  The daemon
(``release_peer/lib/library.js``) owns transport - signed chain records gossip
between peers on the swarm socket, the chain bytes travel by sha256 over the
blob channel from ANY peer that holds them.  This module owns semantics:

  * ``publish``   sanitise a chain (absolute-path references are rejected,
                  credential-looking fields are masked), hand the clean bytes
                  to the daemon, index the record;
  * ``search``    embed the query with the local embedding model and cosine-rank
                  the indexed records; lexical ranking when no embedder answers
                  (the codebase's established fallback - ``embed_texts`` returns
                  None rather than raising);
  * ``install``   fetch the bytes through the daemon, write them into a
                  workspace's chains folder, never overwriting a file;
  * ``refresh``   pull the daemon's record list into the local index.

The embedding index is keyed by (chain sha256, embedding MODEL identity), the
same rule ``AI/context_index.py`` uses: a stored vector is never compared
against a query from a model that would not agree with it - a model swap
re-indexes instead of silently mixing vector spaces.

Nothing here raises to a UI timer: ``search`` and ``refresh`` degrade to an
empty/lexical answer, while the user-initiated calls (``publish``, ``install``,
``remove``) raise ``ChainLibraryError`` so the dialog can say why.
"""

import base64
import json
import logging
import os
import re
import sqlite3
import struct
import sys
import tempfile
import threading
import time

logger = logging.getLogger(__name__)

try:  # LoOper/ on sys.path: the app and the test suite both run that way
    from player import workspace as ws
except ImportError:  # imported as a top-level module
    try:
        from LoOper.player import workspace as ws
    except ImportError:
        ws = None

#: Chain-file keys that hold a path to another chain file (same tuple as
#: player/workspace.py - duplicated here so publishing never imports the
#: migration machinery).
PATH_KEYS = ('chain_file_path', 'shared_context_chain_file', 'chain_file',
             'sub_chain_path')
#: Absolute-path shapes: a Windows drive or a UNC share.  A chain published
#: with one of these can never resolve on another machine.
_ABSOLUTE_REF = re.compile(r'^([A-Za-z]:[\\/]|\\\\)')
#: Key segments that mark a field as a credential.  Matched per segment
#: (split on _ - .) so "tokenizer" is not mistaken for "token".
_SECRET_SEGMENTS = frozenset((
    'password', 'passwd', 'secret', 'token', 'tokens', 'apikey',
    'credential', 'credentials', 'authorization',
))
_MAX_NAME_LEN = 200
_MAX_DESC_LEN = 2000
_CONTROL_RE = re.compile(r'[\x00-\x1f<>:"/\\|?*]+')


class ChainLibraryError(Exception):
    """The library could not do what was asked (shown to the user)."""


# ------------------------------------------------------------------ paths

def _db_path():
    """The index database file (same data-dir rule as AI/context_index.py)."""
    if getattr(sys, 'frozen', False):
        try:
            from AI.runtime_paths import get_runtime_dir
            return os.path.join(get_runtime_dir(), 'chain_library.db')
        except Exception:
            return os.path.join(os.path.dirname(sys.executable), 'data',
                                'chain_library.db')
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data',
                        'chain_library.db')


def _project_root():
    """The LoOper directory this module lives in (chains/ and workspaces/)."""
    return os.path.dirname(os.path.abspath(__file__))


def _workspaces_root():
    if ws is None:
        return ''
    try:
        return ws.root_for_chains(os.path.join(_project_root(), 'chains'))
    except Exception:
        return ''


# ------------------------------------------------------------------ config

def _config_path():
    try:
        from AI.config_loader import get_config_path
        return get_config_path()
    except Exception:
        return ''


def enabled():
    """Whether the library is on (default: yes)."""
    path = _config_path()
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            value = json.load(fh).get('CHAIN_LIBRARY_ENABLED')
    except Exception:
        return True
    if value is None:
        return True
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ('true', '1', 'yes', 'on')


def set_enabled(flag):
    """Persist the toggle next to the other AI settings."""
    path = _config_path()
    if not path:
        return bool(flag)
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            config = json.load(fh)
    except Exception:
        config = {}
    config['CHAIN_LIBRARY_ENABLED'] = 'true' if flag else 'false'
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as fh:
            json.dump(config, fh, indent=2)
    except Exception as exc:
        logger.warning('chain_library: could not save CHAIN_LIBRARY_ENABLED: %s', exc)
    return bool(flag)


# ------------------------------------------------------------------ daemon

def _peer():
    """The live release peer, started when this machine has none."""
    try:
        import updater
    except ImportError:
        from LoOper import updater
    peer = updater._seeder_if_alive()
    if peer is not None:
        return peer
    return updater.ensure_peer()


def _decode_envelope(envelope):
    """The decoded payload of a signed record, or None when unreadable."""
    try:
        payload = json.loads(base64.b64decode(envelope.get('payload') or ''))
        return payload if isinstance(payload, dict) else None
    except Exception:
        return None


# ------------------------------------------------------------------ sanitise

def _is_secret_key(key):
    text = str(key or '').strip().lower()
    segments = re.split(r'[_\-.]+', text)
    if any(segment in _SECRET_SEGMENTS for segment in segments):
        return True
    # "api_key" splits into api+key: the pair is a credential even though
    # neither half is one on its own (and "key" alone must NOT match - it
    # would mask every map entry in a chain).
    return 'api' in segments and 'key' in segments


def _mask_secrets(node, prefix, masked):
    """Copy *node* with credential-looking string values emptied."""
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            path = '%s.%s' % (prefix, key) if prefix else str(key)
            if _is_secret_key(key) and isinstance(value, str) and value.strip():
                out[key] = ''
                masked.append(path)
            else:
                out[key] = _mask_secrets(value, path, masked)
        return out
    if isinstance(node, list):
        return [_mask_secrets(item, '%s[]' % prefix, masked) for item in node]
    return node


def _scan_path_refs(data):
    """(rejected, warned) chain-file references inside a chain."""
    rejected, warned = [], []
    for key in PATH_KEYS:
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        value = value.strip()
        if _ABSOLUTE_REF.match(value):
            rejected.append((key, value))
        else:
            warned.append((key, value))
    return rejected, warned


def preview(chain_path):
    """What publishing *chain_path* would do. Never raises on content.

    Returns ``{ok, rejected: [(key, value)], masked: [key path],
    warnings: [(key, value)]}`` - the dialog shows this before the user
    confirms, and ``publish`` runs the very same pass.
    """
    try:
        with open(chain_path, 'r', encoding='utf-8') as handle:
            data = json.load(handle)
    except Exception as exc:
        return {'ok': False, 'error': 'chain file unreadable: %s' % exc,
                'rejected': [], 'masked': [], 'warnings': []}
    if not isinstance(data, dict):
        return {'ok': False, 'error': 'chain file holds %r, not an object'
                % type(data).__name__, 'rejected': [], 'masked': [],
                'warnings': []}
    rejected, warned = _scan_path_refs(data)
    masked = []
    _mask_secrets(data, '', masked)
    return {'ok': not rejected, 'rejected': rejected, 'masked': masked,
            'warnings': warned}


def _sanitize(chain_path):
    """(cleaned data, report) - raises ChainLibraryError on a hard reject."""
    report = preview(chain_path)
    if report.get('rejected'):
        lines = ', '.join('%s=%s' % (key, value)
                          for key, value in report['rejected'][:5])
        raise ChainLibraryError(
            'this chain references other chains by absolute path, which can '
            'never resolve on another machine: %s. Publish a self-contained '
            'chain (or copy the referenced chains into this workspace and '
            're-link them relatively).' % lines)
    if not report.get('ok'):
        raise ChainLibraryError(report.get('error') or 'the chain file is unusable')
    with open(chain_path, 'r', encoding='utf-8') as handle:
        data = json.load(handle)
    cleaned = _mask_secrets(data, '', [])
    if not isinstance(cleaned, dict):
        # Unreachable behind preview()'s shape gate; the guard keeps the
        # return type honest for callers that read chain keys off it.
        raise ChainLibraryError('the chain file must hold a JSON object')
    return cleaned, report


# ------------------------------------------------------------------ index

_INDEX_LOCK = threading.RLock()
_INDEX_CONN = None
_INDEX_PATH = ''


def _connect():
    """The process-wide index database (created on first use)."""
    global _INDEX_CONN, _INDEX_PATH
    path = _db_path()
    if _INDEX_CONN is not None and _INDEX_PATH == path:
        return _INDEX_CONN
    with _INDEX_LOCK:
        if _INDEX_CONN is not None and _INDEX_PATH == path:
            return _INDEX_CONN
        os.makedirs(os.path.dirname(path), exist_ok=True)
        conn = sqlite3.connect(path, check_same_thread=False)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS records (
                sha256 TEXT PRIMARY KEY,
                name TEXT, description TEXT, tags TEXT,
                author TEXT, size INTEGER, app TEXT, platform TEXT,
                arch TEXT, version TEXT, published_at REAL,
                mine INTEGER DEFAULT 0, installed INTEGER DEFAULT 0,
                model_id TEXT, indexed_at REAL
            )""")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS vectors (
                sha256 TEXT, model_id TEXT, vec BLOB,
                PRIMARY KEY (sha256, model_id)
            )""")
        conn.commit()
        _INDEX_CONN, _INDEX_PATH = conn, path
        return conn


def _model_id():
    """The embedding model's identity, the same rule context_index uses."""
    name = ''
    try:
        from AI.config_loader import get_llamacpp_config
        name = (get_llamacpp_config() or {}).get('embedding_model_path') or ''
    except Exception:
        pass
    base = os.path.basename(str(name).strip()) if str(name).strip() else ''
    if not base:
        base = 'embeddinggemma-300M-Q8_0.gguf'
    return 'llama.cpp:%s' % base


def _pack(vec):
    return struct.pack('<%df' % len(vec), *[float(x) for x in vec])


def _unpack(blob):
    count = len(blob) // 4
    return list(struct.unpack('<%df' % count, blob[:count * 4]))


def _embed(texts):
    """Vectors for *texts* via the local embedding server, or None."""
    if not texts:
        return []
    try:
        from AI import embedding_server
        return embedding_server.embed_texts(texts)
    except Exception as exc:
        logger.debug('chain_library: embedding unavailable: %s', exc)
        return None


def _record_text(name, description, tags):
    return '%s\n%s %s' % (name or '', description or '',
                          ' '.join(tags or []))


def _upsert(record):
    """Insert or refresh one decoded record row (no embedding yet)."""
    conn = _connect()
    with _INDEX_LOCK:
        conn.execute("""
            INSERT INTO records (sha256, name, description, tags, author,
                size, app, platform, arch, version, published_at, mine,
                installed, model_id, indexed_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(sha256) DO UPDATE SET
                name=excluded.name, description=excluded.description,
                tags=excluded.tags, author=excluded.author,
                size=excluded.size, app=excluded.app,
                platform=excluded.platform, arch=excluded.arch,
                version=excluded.version,
                published_at=excluded.published_at, mine=excluded.mine
            """, (
                record['sha256'], record.get('name') or '',
                record.get('description') or '',
                json.dumps(record.get('tags') or [], ensure_ascii=False),
                record.get('author') or '', int(record.get('size') or 0),
                record.get('app') or '', record.get('platform') or '',
                record.get('arch') or '', record.get('version') or '',
                float(record.get('published_at') or 0),
                1 if record.get('mine') else 0, 0, '', 0.0,
            ))
        conn.commit()


def _index_missing(model):
    """(sha256, text) pairs that need a vector from model *model*."""
    conn = _connect()
    with _INDEX_LOCK:
        rows = conn.execute("""
            SELECT r.sha256, r.name, r.description, r.tags, v.model_id
            FROM records r
            LEFT JOIN vectors v ON v.sha256 = r.sha256 AND v.model_id = ?
            WHERE v.sha256 IS NULL
            """, (model,)).fetchall()
    out = []
    for sha, name, description, tags, _ in rows:
        try:
            tag_list = json.loads(tags or '[]')
        except Exception:
            tag_list = []
        out.append((sha, _record_text(name, description, tag_list)))
    return out


def _index_vectors():
    """Embed every record the current model has no vector for. Never raises."""
    model = _model_id()
    missing = _index_missing(model)
    if not missing:
        return 0
    vectors = _embed([text for _, text in missing])
    if vectors is None or len(vectors) != len(missing):
        logger.info('chain_library: %d record(s) stay unindexed (no embedder)',
                    len(missing))
        return 0
    conn = _connect()
    now = time.time()
    with _INDEX_LOCK:
        for (sha, _text), vec in zip(missing, vectors):
            conn.execute("""
                INSERT OR REPLACE INTO vectors (sha256, model_id, vec)
                VALUES (?,?,?)""", (sha, model, _pack(vec)))
            conn.execute("""
                UPDATE records SET model_id = ?, indexed_at = ?
                WHERE sha256 = ?""", (model, now, sha))
        conn.commit()
    return len(missing)


def _row_to_dict(row, score=None):
    try:
        tags = json.loads(row[3] or '[]')
    except Exception:
        tags = []
    out = {
        'sha256': row[0], 'name': row[1] or '', 'description': row[2] or '',
        'tags': tags, 'author': row[4] or '', 'size': int(row[5] or 0),
        'app': row[6] or '', 'platform': row[7] or '', 'arch': row[8] or '',
        'version': row[9] or '', 'published_at': float(row[10] or 0),
        'mine': bool(row[11]), 'installed': bool(row[12]),
    }
    if score is not None:
        out['score'] = float(score)
    return out


def _all_rows():
    conn = _connect()
    with _INDEX_LOCK:
        return conn.execute("""
            SELECT sha256, name, description, tags, author, size, app,
                   platform, arch, version, published_at, mine, installed
            FROM records ORDER BY published_at DESC""").fetchall()


def _tokenize(text):
    return [token for token in re.split(r'[^a-z0-9]+', str(text or '').lower())
            if token]


def _lexical_search(query, rows, k):
    """Bag-of-words cosine fallback - what runs when no embedder answers."""
    q_tokens = set(_tokenize(query))
    if not q_tokens:
        return []
    scored = []
    for row in rows:
        text = _record_text(row[1], row[2],
                            json.loads(row[3] or '[]') if row[3] else [])
        r_tokens = set(_tokenize(text))
        shared = q_tokens & r_tokens
        if not shared:
            continue
        score = len(shared) / (len(q_tokens) ** 0.5 * len(r_tokens) ** 0.5)
        scored.append((_row_to_dict(row), score))
    scored.sort(key=lambda item: item[1], reverse=True)
    return [{'score': score, **rec} for rec, score in scored[:k]]


def _vector_search(query_vec, model, rows, k):
    """Cosine top-k against the vectors of *model*; None when none exist."""
    conn = _connect()
    with _INDEX_LOCK:
        stored = dict(conn.execute(
            'SELECT sha256, vec FROM vectors WHERE model_id = ?',
            (model,)).fetchall())
    if not stored:
        return None
    candidates = [(row, stored[row[0]]) for row in rows if row[0] in stored]
    if not candidates:
        return None
    try:
        import numpy as np
        matrix = np.asarray([_unpack(vec) for _, vec in candidates],
                            dtype=np.float32)
        q = np.asarray(query_vec, dtype=np.float32)
        norms = np.linalg.norm(matrix, axis=1) * (np.linalg.norm(q) or 1.0)
        sims = (matrix @ q) / np.where(norms == 0, 1.0, norms)
        order = np.argsort(-sims)[:k]
        return [(_row_to_dict(candidates[i][0]), float(sims[i])) for i in order]
    except Exception:
        # Scalar fallback: a machine without numpy still ranks, slowly.
        import math
        q_norm = math.sqrt(sum(x * x for x in query_vec)) or 1.0
        scored = []
        for row, vec in candidates:
            values = _unpack(vec)
            dot = sum(a * b for a, b in zip(query_vec, values))
            norm = math.sqrt(sum(x * x for x in values)) or 1.0
            scored.append((_row_to_dict(row), dot / (q_norm * norm)))
        scored.sort(key=lambda item: item[1], reverse=True)
        return scored[:k]


# ------------------------------------------------------------------ API

def refresh(timeout=30.0):
    """Pull the daemon's record list into the local index. Never raises."""
    try:
        peer = _peer()
        answer = peer.chains_list()
    except Exception as exc:
        logger.debug('chain_library: refresh failed: %s', exc)
        return []
    records = []
    for entry in answer.get('records') or []:
        payload = _decode_envelope(entry.get('envelope') or {})
        if not payload:
            continue
        sha = str(payload.get('sha256') or '').lower()
        if not sha:
            continue
        records.append({
            'sha256': sha,
            'name': payload.get('name') or '',
            'description': payload.get('description') or '',
            'tags': payload.get('tags') or [],
            'author': str(entry.get('envelope', {}).get('signer') or ''),
            'size': int(payload.get('size') or 0),
            'app': payload.get('app') or '',
            'platform': payload.get('platform') or '',
            'arch': payload.get('arch') or '',
            'version': payload.get('version') or '',
            'published_at': float(payload.get('publishedAt') or 0),
            'mine': bool(entry.get('mine')),
        })
        _upsert(records[-1])
    try:
        _index_vectors()
    except Exception as exc:
        logger.debug('chain_library: indexing failed: %s', exc)
    return records


def records():
    """Every indexed record, newest first (what the tab lists)."""
    try:
        return [_row_to_dict(row) for row in _all_rows()]
    except Exception as exc:
        logger.debug('chain_library: records failed: %s', exc)
        return []


def search(query, k=10):
    """Semantic search over the indexed records. Never raises.

    An empty query lists the newest records (browse mode); text searches by
    embedding similarity, falling back to lexical ranking when no embedder
    answers.
    """
    query = str(query or '').strip()
    try:
        rows = _all_rows()
    except Exception as exc:
        logger.debug('chain_library: search failed: %s', exc)
        return []
    if not rows:
        return []
    k = max(1, int(k))
    if not query:
        return [_row_to_dict(row) for row in rows[:k]]
    model = _model_id()
    vectors = _embed([query])
    if vectors:
        try:
            ranked = _vector_search(vectors[0], model, rows, k)
            if ranked is not None:
                return [{'score': score, **rec} for rec, score in ranked]
        except Exception as exc:
            logger.debug('chain_library: vector search failed: %s', exc)
    return _lexical_search(query, rows, k)


def publish(chain_path, name=None, description=None, tags=None):
    """Publish a chain to the library. Raises ChainLibraryError on a reject."""
    if not enabled():
        raise ChainLibraryError('the chain library is disabled')
    chain_path = str(chain_path or '')
    if not os.path.isfile(chain_path):
        raise ChainLibraryError('no such chain file: %s' % chain_path)
    cleaned, report = _sanitize(chain_path)
    if description is None:
        description = str(cleaned.get('description') or '')
    if name is None:
        name = os.path.splitext(os.path.basename(chain_path))[0]
    name = _CONTROL_RE.sub('-', str(name)).strip(' -')[:_MAX_NAME_LEN] or 'chain'
    description = str(description)[:_MAX_DESC_LEN]

    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(suffix='.json', prefix='arrow-chain-')
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(cleaned, handle, ensure_ascii=False, indent=1)
        peer = _peer()
        answer = peer.chains_publish(tmp, name=name, description=description,
                                     tags=list(tags or []))
    except ChainLibraryError:
        raise
    except Exception as exc:
        raise ChainLibraryError('the library peer could not publish: %s' % exc)
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    record = _decode_envelope(answer.get('record') or {})
    if not record:
        raise ChainLibraryError('the peer published an unreadable record')
    sha = str(record.get('sha256') or '').lower()
    _upsert({
        'sha256': sha, 'name': name, 'description': description,
        'tags': list(tags or []), 'author': '', 'size': int(record.get('size') or 0),
        'app': record.get('app') or '', 'platform': record.get('platform') or '',
        'arch': record.get('arch') or '', 'version': record.get('version') or '',
        'published_at': float(record.get('publishedAt') or 0), 'mine': True,
    })
    try:
        _index_vectors()
    except Exception as exc:
        logger.debug('chain_library: indexing after publish failed: %s', exc)
    return {'ok': True, 'sha256': sha, 'record': record,
            'masked': report.get('masked') or [],
            'warnings': report.get('warnings') or []}


def install(sha256, slug=None):
    """Fetch a chain's bytes and write them into a workspace.

    Never overwrites: a name clash gets ``-2``, ``-3``... (the same rule the
    workspace migration follows).  Raises ChainLibraryError when the record is
    unknown, unreachable or the bytes do not parse.
    """
    if not enabled():
        raise ChainLibraryError('the chain library is disabled')
    sha = str(sha256 or '').strip().lower()
    conn = _connect()
    with _INDEX_LOCK:
        row = conn.execute(
            'SELECT name, size FROM records WHERE sha256 = ?', (sha,)).fetchone()
    if not row:
        raise ChainLibraryError('unknown chain - refresh the library first')
    name, size = row[0] or 'chain', int(row[1] or 0)
    if not size:
        raise ChainLibraryError('the record carries no size')

    try:
        peer = _peer()
        answer = peer.chains_fetch(sha, size)
    except Exception as exc:
        raise ChainLibraryError(
            'no peer could serve this chain (it may be offline): %s' % exc)
    path = str(answer.get('path') or '')
    try:
        with open(path, 'rb') as handle:
            data = json.loads(handle.read().decode('utf-8'))
        if not isinstance(data, dict):
            raise ValueError('not an object')
    except Exception as exc:
        raise ChainLibraryError('the fetched chain is unreadable: %s' % exc)

    root = _workspaces_root()
    if not root or ws is None:
        raise ChainLibraryError('the workspace system is unavailable')
    slug = str(slug or '').strip() or ws.active_slug(root)
    if not slug:
        raise ChainLibraryError('no active workspace to install into')
    folder = ws.chains_dir(root, slug)
    os.makedirs(folder, exist_ok=True)
    stem = _CONTROL_RE.sub('-', str(name)).strip(' -')[:_MAX_NAME_LEN] or 'chain'
    target = os.path.join(folder, '%s.json' % stem)
    counter = 2
    while os.path.exists(target):
        target = os.path.join(folder, '%s-%d.json' % (stem, counter))
        counter += 1
    try:
        with open(target, 'w', encoding='utf-8') as handle:
            json.dump(data, handle, ensure_ascii=False, indent=1)
    except OSError as exc:
        raise ChainLibraryError('could not write the chain file: %s' % exc)

    with _INDEX_LOCK:
        _connect().execute(
            'UPDATE records SET installed = 1 WHERE sha256 = ?', (sha,))
        _connect().commit()
    return {'ok': True, 'path': target, 'name': os.path.basename(target),
            'slug': slug}


def remove(sha256):
    """Withdraw a chain THIS machine published. Raises on refusal."""
    if not enabled():
        raise ChainLibraryError('the chain library is disabled')
    sha = str(sha256 or '').strip().lower()
    try:
        peer = _peer()
        peer.chains_delete(sha)
    except Exception as exc:
        raise ChainLibraryError('could not withdraw the chain: %s' % exc)
    with _INDEX_LOCK:
        conn = _connect()
        conn.execute('DELETE FROM records WHERE sha256 = ?', (sha,))
        conn.execute('DELETE FROM vectors WHERE sha256 = ?', (sha,))
        conn.commit()
    return {'ok': True, 'sha256': sha}