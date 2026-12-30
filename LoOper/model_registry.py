"""model_registry.py — decentralized model distribution, app side.

What this module does: the APP half of the model registry.  The daemon
(``release_peer/lib/models.js``) owns transport - signed model records gossip
between peers on the swarm socket, the model BYTES travel by sha256 over the
blob channel from ANY peer that holds them.  This module owns semantics:

  * ``publish``     register a local GGUF (under AI/models, nowhere else) so
                    this machine SEEDS it: the daemon hashes the file in
                    place and keeps a source hint - multi-GB models are never
                    copied twice;
  * ``publish_all`` seed every local model the registry does not already
                    have this machine serving;
  * ``refresh``     pull the daemon's record list into the local index;
  * ``search``      lexical ranking over name/description/quant/family -
                    model names are structured ("LFM2.5-VL-450M-Q8_0.gguf"),
                    an embedding index would add latency and nothing else;
  * ``fetch``       pull a model through the daemon straight into AI/models,
                    never overwriting (``-2``, ``-3`` suffixes);
  * ``remove``      withdraw a record THIS machine published (the local GGUF
                    stays - it is the user's file, not the registry's).

The index is a plain SQLite table keyed by sha256 (same data-dir rule as
``chain_library.py``).  Nothing here raises to a UI timer: ``refresh`` and
``search`` degrade to an empty answer, while the user-initiated calls
(``publish``, ``fetch``, ``remove``) raise ``ModelRegistryError`` so the
dialog can say why.
"""

import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time

logger = logging.getLogger(__name__)

_MAX_NAME_LEN = 200
_MAX_DESC_LEN = 2000
_CONTROL_RE = re.compile(r'[\x00-\x1f<>:"|?*]+')
#: A GGUF quant token inside a file name: q4_k_m, Q8_0, IQ4_XS, i2_s, bf16...
#: Matched with alphanumeric boundaries so "laya_english_ud_q4_k_m" still
#: yields its q4_k_m (underscores glue the name, not the quant).
_QUANT_RE = re.compile(
    r'(?:^|[^A-Za-z0-9])'
    r'((?:iq\d+|q\d+)(?:_[A-Za-z0-9]+)*|i2_s|bf16|f16|f32)'
    r'(?:$|[^A-Za-z0-9])', re.IGNORECASE)
_SPLIT_RE = re.compile(r'[^A-Za-z0-9]+')


class ModelRegistryError(Exception):
    """The registry could not do what was asked (shown to the user)."""


# ------------------------------------------------------------------ paths

def _db_path():
    """The index database file (same data-dir rule as AI/context_index.py)."""
    if getattr(sys, 'frozen', False):
        try:
            from AI.runtime_paths import get_runtime_dir
            return os.path.join(get_runtime_dir(), 'model_registry.db')
        except Exception:
            return os.path.join(os.path.dirname(sys.executable), 'data',
                                'model_registry.db')
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data',
                        'model_registry.db')


def _models_dir():
    """The ONE AI/models directory (AI.config_loader is the single resolver)."""
    from AI.config_loader import get_models_dir
    return get_models_dir()


# ------------------------------------------------------------------ config

def _config_path():
    try:
        from AI.config_loader import get_config_path
        return get_config_path()
    except Exception:
        return ''


def enabled():
    """Whether the registry is on (default: yes)."""
    path = _config_path()
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            value = json.load(fh).get('MODEL_REGISTRY_ENABLED')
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
    config['MODEL_REGISTRY_ENABLED'] = 'true' if flag else 'false'
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as fh:
            json.dump(config, fh, indent=2)
    except Exception as exc:
        logger.warning('model_registry: could not save '
                       'MODEL_REGISTRY_ENABLED: %s', exc)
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
        import base64
        payload = json.loads(base64.b64decode(envelope.get('payload') or ''))
        return payload if isinstance(payload, dict) else None
    except Exception:
        return None


# ------------------------------------------------------- name derivation

def quant_of(name):
    """The quant token in a GGUF file name ("Q8_0", "I2_S", ...), or ""."""
    match = _QUANT_RE.search(str(name or ''))
    return match.group(1).upper() if match else ""
    return ''


def family_of(name):
    """A coarse role for the model, from its file name (UI grouping only)."""
    tokens = [t.lower() for t in _SPLIT_RE.split(str(name or '')) if t]
    text = ' '.join(tokens)
    if any(t.startswith('embed') for t in tokens):
        return 'embedding'
    if 'vl' in tokens or any(t.startswith('lfm') for t in tokens):
        return 'vision'
    if any(t.startswith('locate') for t in tokens):
        return 'grounding'
    if any(t.startswith('laya') for t in tokens):
        return 'decision'
    return 'llm' if text else ''


def local_models():
    """The GGUFs this machine holds, as ``{name, path, size}`` dicts.

    ``name`` is the models-dir-relative path (the registry's identity for a
    publication: "BitNet-b1.58-2B-4T/ggml-model-i2_s.gguf"), exactly the list
    the model pickers use - an mmproj projector is never a choice.
    """
    try:
        from AI.config_loader import llamacpp_models
        rels = llamacpp_models()
    except Exception as exc:
        logger.debug('model_registry: local scan failed: %s', exc)
        return []
    root = _models_dir()
    out = []
    for rel in rels:
        path = os.path.normpath(os.path.join(root, rel))
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        out.append({'name': rel.replace('\\', '/'), 'path': path,
                    'size': size})
    return out


def _resolve_local(name_or_path):
    """(abs path, models-dir-relative name) for a publish candidate.

    Hard rejects: not a file, not a .gguf, or anywhere outside AI/models -
    the registry distributes MODEL assets, not arbitrary files from the
    user's disk (a chain may reference paths; a model record names a file
    every other machine must be able to store under).
    """
    text = str(name_or_path or '').strip()
    if not text:
        raise ModelRegistryError('no model was given')
    root = _models_dir()
    path = text if os.path.isabs(text) else os.path.normpath(
        os.path.join(root, text))
    path = os.path.normpath(path)
    if not path.lower().endswith('.gguf'):
        raise ModelRegistryError('only .gguf model files can be published '
                                 '(got %s)' % os.path.basename(path))
    try:
        inside = os.path.commonpath([root, path]) == os.path.normpath(root)
    except ValueError:
        inside = False
    if not inside:
        raise ModelRegistryError('a published model must live under AI/models '
                                 '(got %s)' % path)
    if not os.path.isfile(path):
        raise ModelRegistryError('no such model file: %s' % path)
    rel = os.path.relpath(path, root).replace('\\', '/')
    return path, rel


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
                name TEXT, description TEXT, quant TEXT, family TEXT,
                author TEXT, size INTEGER, app TEXT, platform TEXT,
                arch TEXT, version TEXT, published_at REAL,
                mine INTEGER DEFAULT 0, installed INTEGER DEFAULT 0,
                held INTEGER DEFAULT 0
            )""")
        conn.commit()
        _INDEX_CONN, _INDEX_PATH = conn, path
        return conn


def _upsert(record):
    """Insert or refresh one decoded record row."""
    conn = _connect()
    with _INDEX_LOCK:
        conn.execute("""
            INSERT INTO records (sha256, name, description, quant, family,
                author, size, app, platform, arch, version, published_at,
                mine, installed, held)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(sha256) DO UPDATE SET
                name=excluded.name, description=excluded.description,
                quant=excluded.quant, family=excluded.family,
                author=excluded.author, size=excluded.size,
                app=excluded.app, platform=excluded.platform,
                arch=excluded.arch, version=excluded.version,
                published_at=excluded.published_at, mine=excluded.mine,
                held=excluded.held
            """, (
                record['sha256'], record.get('name') or '',
                record.get('description') or '', record.get('quant') or '',
                record.get('family') or '', record.get('author') or '',
                int(record.get('size') or 0), record.get('app') or '',
                record.get('platform') or '', record.get('arch') or '',
                record.get('version') or '',
                float(record.get('published_at') or 0),
                1 if record.get('mine') else 0,
                1 if record.get('installed') else 0,
                1 if record.get('held') else 0,
            ))
        conn.commit()


def _row_to_dict(row):
    return {
        'sha256': row[0], 'name': row[1] or '', 'description': row[2] or '',
        'quant': row[3] or '', 'family': row[4] or '', 'author': row[5] or '',
        'size': int(row[6] or 0), 'app': row[7] or '', 'platform': row[8] or '',
        'arch': row[9] or '', 'version': row[10] or '',
        'published_at': float(row[11] or 0), 'mine': bool(row[12]),
        'installed': bool(row[13]), 'held': bool(row[14]),
    }


def _all_rows():
    conn = _connect()
    with _INDEX_LOCK:
        return conn.execute("""
            SELECT sha256, name, description, quant, family, author, size,
                   app, platform, arch, version, published_at, mine,
                   installed, held
            FROM records ORDER BY published_at DESC""").fetchall()


def _mark(sha256, column, value):
    with _INDEX_LOCK:
        conn = _connect()
        conn.execute(
            'UPDATE records SET %s = ? WHERE sha256 = ?' % column,
            (1 if value else 0, sha256))
        conn.commit()


# ------------------------------------------------------------------ reads

def refresh(timeout=30.0):
    """Pull the daemon's record list into the local index. Never raises."""
    try:
        peer = _peer()
        answer = peer.models_list()
    except Exception as exc:
        logger.debug('model_registry: refresh failed: %s', exc)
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
            'quant': payload.get('quant') or '',
            'family': payload.get('family') or '',
            'author': str(entry.get('envelope', {}).get('signer') or ''),
            'size': int(payload.get('size') or 0),
            'app': payload.get('app') or '',
            'platform': payload.get('platform') or '',
            'arch': payload.get('arch') or '',
            'version': payload.get('version') or '',
            'published_at': float(payload.get('publishedAt') or 0),
            'mine': bool(entry.get('mine')),
            'held': bool(entry.get('held')),
        })
        _upsert(records[-1])
    return records


def records():
    """Every indexed record, newest first (what the tab lists)."""
    try:
        return [_row_to_dict(row) for row in _all_rows()]
    except Exception as exc:
        logger.debug('model_registry: records failed: %s', exc)
        return []


def _tokenize(text):
    return [t for t in re.split(r'[^a-z0-9_]+', str(text or '').lower()) if t]


def _record_text(record):
    return ' '.join((record.get('name') or '', record.get('description') or '',
                     record.get('quant') or '', record.get('family') or ''))


def search(query, k=20):
    """Lexical search over the indexed records. Never raises.

    An empty query lists the newest records (browse mode).  Model names are
    structured (``LFM2.5-VL-450M-Q8_0.gguf``), so token overlap on
    name/description/quant/family ranks as well as an embedding would - and
    without paying for an embedder on every keystroke.
    """
    query = str(query or '').strip()
    try:
        rows = [_row_to_dict(row) for row in _all_rows()]
    except Exception as exc:
        logger.debug('model_registry: search failed: %s', exc)
        return []
    k = max(1, int(k))
    if not rows:
        return []
    if not query:
        return rows[:k]
    q_tokens = set(_tokenize(query))
    if not q_tokens:
        return rows[:k]
    scored = []
    for record in rows:
        r_tokens = set(_tokenize(_record_text(record)))
        shared = q_tokens & r_tokens
        if not shared:
            continue
        score = len(shared) / (len(q_tokens) ** 0.5 * len(r_tokens) ** 0.5)
        scored.append(({**record, 'score': score}, score))
    scored.sort(key=lambda item: item[1], reverse=True)
    return [rec for rec, _score in scored[:k]]


# ------------------------------------------------------------------ publish

def publish(name_or_path, description='', quant=None, family=None):
    """Register a local GGUF so this machine seeds it. Raises on a reject.

    The daemon hashes the file IN PLACE and keeps a source hint - a
    multi-GB model is never copied a second time just to be shared.
    """
    if not enabled():
        raise ModelRegistryError('the model registry is disabled')
    path, rel = _resolve_local(name_or_path)
    name = _CONTROL_RE.sub('-', rel).strip(' -')[:_MAX_NAME_LEN] or rel
    description = str(description or '')[:_MAX_DESC_LEN]
    quant = str(quant if quant is not None else quant_of(name))[:64]
    family = str(family if family is not None else family_of(name))[:64]
    try:
        peer = _peer()
        answer = peer.models_publish(path, name=name,
                                     description=description,
                                     quant=quant, family=family)
    except Exception as exc:
        raise ModelRegistryError('the registry peer could not publish: %s'
                                 % exc)
    record = _decode_envelope(answer.get('record') or {})
    if not record:
        raise ModelRegistryError('the peer published an unreadable record')
    sha = str(record.get('sha256') or '').lower()
    _upsert({
        'sha256': sha, 'name': name, 'description': description,
        'quant': quant, 'family': family, 'author': '',
        'size': int(record.get('size') or 0),
        'app': record.get('app') or '',
        'platform': record.get('platform') or '',
        'arch': record.get('arch') or '',
        'version': record.get('version') or '',
        'published_at': float(record.get('publishedAt') or 0),
        'mine': True, 'held': True,
    })
    return {'ok': True, 'sha256': sha, 'name': name, 'record': record}


def publish_all():
    """Seed every local model the registry does not already have THIS
    machine serving.  Returns ``{published: [...], skipped: [...]}`` with
    per-model error text when one file fails (the rest still publish)."""
    if not enabled():
        raise ModelRegistryError('the model registry is disabled')
    known = {}
    for record in records():
        known[(record['name'], record['size'])] = record
    published, skipped = [], []
    for model in local_models():
        key = (model['name'], model['size'])
        existing = known.get(key)
        if existing is not None and existing.get('held'):
            # The registry knows it AND this machine serves it: nothing to do.
            skipped.append({'name': model['name'], 'reason': 'already seeded'})
            continue
        try:
            answer = publish(model['path'])
            published.append({'name': answer['name'],
                              'sha256': answer['sha256']})
        except ModelRegistryError as exc:
            skipped.append({'name': model['name'], 'reason': str(exc)})
    return {'ok': True, 'published': published, 'skipped': skipped}


# ------------------------------------------------------------------ fetch

def _target_path(name, size):
    """The AI/models destination for a record, never overwriting.

    A record name is UNTRUSTED input: it must resolve under AI/models (no
    ``..``, no drive, no UNC), exactly like a chain's relative references.
    """
    text = str(name or '').strip().replace('\\', '/')
    if (not text or os.path.isabs(text) or '..' in text.split('/')
            or re.match(r'^[A-Za-z]:', text)):
        raise ModelRegistryError('the record names an unusable file: %r'
                                 % name)
    root = _models_dir()
    target = os.path.normpath(os.path.join(root, text))
    try:
        if os.path.commonpath([root, target]) != os.path.normpath(root):
            raise ModelRegistryError('the record escapes AI/models: %r'
                                     % name)
    except ValueError as exc:
        raise ModelRegistryError('the record names an unusable file: %r'
                                 % name) from exc
    if os.path.exists(target):
        try:
            if os.path.getsize(target) == size:
                # Same name, same size: the model is already on disk.  The
                # wire would only re-verify bytes the user put there.
                return target, True
        except OSError:
            pass
        stem, ext = os.path.splitext(target)
        counter = 2
        while os.path.exists(target):
            target = '%s-%d%s' % (stem, counter, ext)
            counter += 1
    return target, False


def fetch(sha256):
    """Pull a model from the peers into AI/models. Raises on a reject.

    Never overwrites: a name clash gets ``-2``, ``-3``... (the same rule the
    chain library follows).  The daemon verifies the whole-file checksum, so
    bad bytes can never install; a peer that went stale simply fails on that
    channel and the next holder is tried.
    """
    if not enabled():
        raise ModelRegistryError('the model registry is disabled')
    sha = str(sha256 or '').strip().lower()
    conn = _connect()
    with _INDEX_LOCK:
        row = conn.execute(
            'SELECT name, size FROM records WHERE sha256 = ?',
            (sha,)).fetchone()
    if not row:
        raise ModelRegistryError('unknown model - refresh the registry first')
    name, size = row[0] or '', int(row[1] or 0)
    if not size:
        raise ModelRegistryError('the record carries no size')
    target, already = _target_path(name, size)
    if already:
        _mark(sha, 'installed', True)
        return {'ok': True, 'path': target, 'name': os.path.basename(target),
                'already': True}
    os.makedirs(os.path.dirname(target), exist_ok=True)
    try:
        peer = _peer()
        answer = peer.models_fetch(sha, size, dest=target)
    except Exception as exc:
        raise ModelRegistryError(
            'no peer could serve this model (it may be offline): %s' % exc)
    path = str(answer.get('path') or '')
    if not path or not os.path.isfile(path):
        raise ModelRegistryError('the peer returned no model file')
    if os.path.normpath(path) != os.path.normpath(target):
        # The daemon served an in-place source from elsewhere on this
        # machine: land a copy at the registry's name so pickers find it.
        import shutil
        shutil.copyfile(path, target)
    _mark(sha, 'installed', True)
    return {'ok': True, 'path': target, 'name': os.path.basename(target),
            'already': False}


def remove(sha256):
    """Withdraw a record THIS machine published. Raises on refusal.

    The local GGUF file stays on disk - it is the user's model, not the
    registry's to delete; withdrawal only stops the distribution.
    """
    if not enabled():
        raise ModelRegistryError('the model registry is disabled')
    sha = str(sha256 or '').strip().lower()
    try:
        peer = _peer()
        peer.models_delete(sha)
    except Exception as exc:
        raise ModelRegistryError('could not withdraw the model: %s' % exc)
    with _INDEX_LOCK:
        conn = _connect()
        conn.execute('DELETE FROM records WHERE sha256 = ?', (sha,))
        conn.commit()
    return {'ok': True, 'sha256': sha}