"""pool_bridge.py -- LoOper side of the Arrow distributed ComoRAG pool.

Collects the context the app already holds (code node dev panel, LLM context
nodes, builder panel, brain/chain memory) and pushes it to an Arrow_inference_pool
node so peers can probe it. Context stays requestor-owned: peers hold a
transient encrypted copy and delete it when the sweep ends.

Embedding happens LOCALLY on each peer with its bundled embedding Gemma. This
module only hands over the raw text; the pool chunks it, ships it encrypted, and
each peer embeds its own copy to retrieve evidence.
"""

from __future__ import annotations

import json
import urllib.request
from typing import Any, Dict, List, Optional


def build_context(doc_id: str, kind: str, text: str) -> Dict[str, Any]:
    """One context document. The pool owns chunking; peers own embedding."""
    return {"id": doc_id, "kind": kind, "text": text}


class PoolClient:
    """Minimal HTTP client for an Arrow_inference_pool node."""

    def __init__(self, node_url: str, api_key: str = "", timeout_s: float = 120.0):
        self.node_url = (node_url or "").rstrip("/")
        self.api_key = api_key
        self.timeout_s = timeout_s

    def _post(self, path: str, body: Dict[str, Any]) -> Dict[str, Any]:
        url = f"{self.node_url}{path}"
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        if self.api_key:
            req.add_header("Authorization", f"Bearer {self.api_key}")
        with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def ask(self, prompt: str, documents: Optional[List[Dict[str, Any]]] = None) -> str:
        """Run the distributed probe sweep and return the assembled answer.

        ``documents`` is optional: the pool node derives context from the
        prompt when it is omitted. Explicit documents route to the probe sweep.
        """
        body: Dict[str, Any] = {"prompt": prompt}
        if documents:
            body["documents"] = documents
        resp = self._post("/v1/chat/completions", body)
        choices = resp.get("choices") or []
        if not choices:
            raise RuntimeError("pool_bridge: empty completion from pool node")
        return str(choices[0]["message"]["content"])


# ---------------------------------------------------------------------------
# Panel adapters. Each returns a PoolClient-ready document (dict) or None when
# the panel has no context. The pool owns chunking; peers own embedding. These
# only collect the text the panel already holds. Wire them into each panel's
# "share with pool" action.
# ---------------------------------------------------------------------------

def from_code_panel(doc_id: str, code_text: str) -> Optional[Dict[str, Any]]:
    """Code node dev panel: current buffer + open files joined into one blob."""
    if not code_text or not code_text.strip():
        return None
    return build_context(doc_id, "code", code_text)


def from_llm_context_node(doc_id: str, context_text: str) -> Optional[Dict[str, Any]]:
    """LLM node's attached context store (consolidation source)."""
    if not context_text or not context_text.strip():
        return None
    return build_context(doc_id, "context_node", context_text)


def from_builder_panel(doc_id: str, graph_json: str) -> Optional[Dict[str, Any]]:
    """Builder panel: selected subgraph / node config serialized as text."""
    if not graph_json or not graph_json.strip():
        return None
    return build_context(doc_id, "graph", graph_json)


def from_brain_memory(doc_id: str, memory_text: str) -> Optional[Dict[str, Any]]:
    """Brain / chain memory snapshot."""
    if not memory_text or not memory_text.strip():
        return None
    return build_context(doc_id, "memory", memory_text)
