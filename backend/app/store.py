"""IPFS-backed document store.

All persistent application state (accounts, sessions, mailbox indexes,
prekeys, blocks, contacts and refcounts) lives in AES-GCM encrypted JSON
documents pinned to IPFS and addressed by CID.  The only mutable state is a
tiny pointer (``name -> user document CID`` plus the current metadata CID)
kept in Redis when ``QMAIL_REDIS_URL`` is configured and in a small local JSON
state file otherwise.

No SQL database is used.
"""
from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import json
import os
import secrets
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from dilithium_py.ml_dsa import ML_DSA_65
from fastapi import HTTPException

from . import ipfs
from .config import Settings
from .ipfs import IPFSError

DOC_MAGIC = b"QMD1"
CHUNK_MAGIC = b"QMC1"
SECRET_MAGIC = b"QMS1"
MAX_DOC_CHUNK = 180_000
CACHE_MAX = 2048

now_iso = lambda: datetime.now(timezone.utc).isoformat()
b64 = lambda b: base64.b64encode(b).decode()


def _unb64(s: str | None) -> bytes | None:
    if not s:
        return None
    return base64.b64decode(s)


def _b64(b: bytes | None) -> str | None:
    return base64.b64encode(b).decode() if b is not None else None


class IPFSStore:
    def __init__(self, settings: Settings):
        self.s = settings
        self._key = hashlib.sha256(
            b"qmail-doc-store-v1\0" + settings.server_secret.encode()).digest()
        self._state_path = settings.db_path or "qmail.db"
        self._lock = asyncio.Lock()
        self._ready = False
        self._users: dict[str, dict] = {}
        self._user_cids: dict[str, str] = {}
        self._meta: dict[str, Any] = {}
        self._meta_cid = ""
        self._doc_cache: OrderedDict[str, dict] = OrderedDict()
        self._chunk_children: dict[str, list[str]] = {}
        self._used_pow: dict[str, float] = {}
        self._redis = None
        self._redis_tried = False

    # ------------------------------------------------------------ plumbing --
    def _cache_get(self, cid: str) -> dict | None:
        doc = self._doc_cache.get(cid)
        if doc is not None:
            self._doc_cache.move_to_end(cid)
            return copy.deepcopy(doc)
        return None

    def _cache_put(self, cid: str, doc: dict) -> None:
        self._doc_cache[cid] = copy.deepcopy(doc)
        self._doc_cache.move_to_end(cid)
        while len(self._doc_cache) > CACHE_MAX:
            self._doc_cache.popitem(last=False)

    async def _put_doc(self, doc: dict) -> str:
        raw = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
        nonce = os.urandom(12)
        blob = DOC_MAGIC + nonce + AESGCM(self._key).encrypt(nonce, raw, DOC_MAGIC)
        if len(blob) <= MAX_DOC_CHUNK:
            cid = await asyncio.to_thread(ipfs.upload_blob, blob)
            self._cache_put(cid, doc)
            return cid
        chunk_cids: list[str] = []
        for i in range(0, len(blob), MAX_DOC_CHUNK):
            chunk_cids.append(await asyncio.to_thread(ipfs.upload_blob, blob[i:i + MAX_DOC_CHUNK]))
        manifest = {
            "q": "qmail-doc-chunks-v1",
            "chunks": chunk_cids,
            "size": len(blob),
            "sha256": hashlib.sha256(blob).hexdigest(),
        }
        mraw = CHUNK_MAGIC + json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
        mcid = await asyncio.to_thread(ipfs.upload_blob, mraw)
        self._chunk_children[mcid] = chunk_cids
        self._cache_put(mcid, doc)
        return mcid

    async def _get_doc(self, cid: str) -> dict:
        cached = self._cache_get(cid)
        if cached is not None:
            return cached
        raw = await asyncio.to_thread(ipfs.fetch_blob_verified, cid)
        if raw.startswith(CHUNK_MAGIC):
            try:
                manifest = json.loads(raw[len(CHUNK_MAGIC):])
                parts: list[bytes] = []
                for part_cid in manifest["chunks"]:
                    parts.append(await asyncio.to_thread(ipfs.fetch_blob_verified, part_cid))
                blob = b"".join(parts)
                if (len(blob) != int(manifest["size"])
                        or hashlib.sha256(blob).hexdigest() != manifest["sha256"]):
                    raise IPFSError("document chunks do not match manifest")
                self._chunk_children[cid] = list(manifest["chunks"])
            except IPFSError:
                raise
            except Exception as e:
                raise IPFSError(f"malformed document manifest: {e}") from None
        elif raw.startswith(DOC_MAGIC):
            blob = raw
        else:
            raise IPFSError("not a Q-Mail document")
        if len(blob) < len(DOC_MAGIC) + 12 + 16:
            raise IPFSError("document too short")
        nonce = blob[len(DOC_MAGIC):len(DOC_MAGIC) + 12]
        ct = blob[len(DOC_MAGIC) + 12:]
        try:
            clear = AESGCM(self._key).decrypt(nonce, ct, DOC_MAGIC)
            doc = json.loads(clear)
        except Exception as e:
            raise IPFSError(f"document could not be decrypted: {e}") from None
        self._cache_put(cid, doc)
        return doc

    async def _unpin_doc(self, cid: str) -> None:
        if not cid:
            return
        self._doc_cache.pop(cid, None)
        children = self._chunk_children.pop(cid, [])
        try:
            await asyncio.to_thread(ipfs.unpin_blob, cid)
        except Exception:
            pass
        for child in children:
            try:
                await asyncio.to_thread(ipfs.unpin_blob, child)
            except Exception:
                pass

    async def _unpin_content(self, cid: str) -> None:
        if not cid:
            return
        try:
            await asyncio.to_thread(ipfs.unpin_blob, cid)
        except Exception:
            pass

    async def _redis_client(self):
        if self._redis_tried:
            return self._redis
        self._redis_tried = True
        if not self.s.redis_url:
            return None
        try:
            import redis.asyncio as aioredis
            self._redis = aioredis.from_url(self.s.redis_url, decode_responses=True)
        except Exception:
            self._redis = None
        return self._redis

    @staticmethod
    def _pointer_root(value: Any) -> str | None:
        if isinstance(value, str):
            text = value.strip()
            try:
                parsed = json.loads(text)
            except Exception:
                return text if ipfs.is_valid_cid(text) else None
            return IPFSStore._pointer_root(parsed)
        if isinstance(value, dict):
            root = value.get("root") or value.get("index")
            return str(root) if root else None
        return None

    def _resolve_ipns_sync(self) -> str | None:
        if self.s.ipfs_provider != "kubo":
            return None
        name = self.s.ipns_name or self.s.ipns_key
        if not name:
            return None
        try:
            import httpx
            c = ipfs._client
            apis = c.kubo_apis if c is not None else [
                x.strip().rstrip("/") for x in self.s.kubo_api.split(",") if x.strip()]
            for api in apis:
                try:
                    r = httpx.post(f"{api}/api/v0/name/resolve", params={"arg": name},
                                   timeout=self.s.ipfs_timeout)
                    r.raise_for_status()
                    path = str(r.json().get("Path", ""))
                    parts = path.split("/")
                    if len(parts) >= 3 and parts[1] == "ipfs" and ipfs.is_valid_cid(parts[2]):
                        return parts[2]
                except Exception:
                    continue
        except Exception:
            pass
        return None

    def _publish_ipns_sync(self, root_cid: str) -> None:
        if self.s.ipfs_provider != "kubo" or not self.s.ipns_key:
            return
        try:
            import httpx
            c = ipfs._client
            apis = c.kubo_apis if c is not None else [
                x.strip().rstrip("/") for x in self.s.kubo_api.split(",") if x.strip()]
            for api in apis:
                try:
                    r = httpx.post(
                        f"{api}/api/v0/name/publish",
                        params={"arg": f"/ipfs/{root_cid}", "key": self.s.ipns_key,
                                "allow-offline": "true"},
                        timeout=self.s.ipfs_timeout)
                    r.raise_for_status()
                    return
                except Exception:
                    continue
        except Exception:
            pass

    async def _load_root_candidates(self) -> list[str]:
        """Return root CIDs from Redis, local state, bootstrap env and IPNS."""
        found: list[str] = []

        def add(value: Any) -> None:
            cid = self._pointer_root(value)
            if cid and ipfs.is_valid_cid(cid) and cid not in found:
                found.append(cid)

        r = await self._redis_client()
        if r is not None:
            try:
                add(await r.get("qmail:store:pointer"))
            except Exception:
                pass
        try:
            with open(self._state_path, "r", encoding="utf-8") as f:
                add(json.loads(f.read()))
        except Exception:
            pass
        if self.s.root_cid:
            add(self.s.root_cid)
        if self.s.ipns_name or self.s.ipns_key:
            try:
                add(await asyncio.to_thread(self._resolve_ipns_sync))
            except Exception:
                pass
        return found

    async def _save_pointer(self, root_cid: str) -> None:
        ptr = {"v": 2, "root": root_cid, "updated": now_iso()}
        text = json.dumps(ptr, sort_keys=True, separators=(",", ":"))
        r = await self._redis_client()
        if r is not None:
            try:
                await r.set("qmail:store:pointer", text)
            except Exception:
                pass
        try:
            path = os.path.abspath(self._state_path)
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, path)
        except Exception:
            pass
        if self.s.ipns_key:
            try:
                await asyncio.to_thread(self._publish_ipns_sync, root_cid)
            except Exception:
                pass

    async def ensure_ready(self) -> None:
        if self._ready:
            return
        async with self._lock:
            if self._ready:
                return
            root = None
            root_cid = ""
            candidates = await self._load_root_candidates()
            for cid in candidates:
                try:
                    candidate = await self._get_doc(cid)
                except Exception:
                    continue
                if isinstance(candidate, dict) and isinstance(candidate.get("users"), dict):
                    root, root_cid = candidate, cid
                    break
            if root is None:
                if candidates:
                    # Never silently replace an existing index with an empty one
                    # just because IPFS is temporarily unreachable.
                    raise IPFSError("could not load existing store root document from IPFS")
                meta = {"v": 1, "block_refs": {}, "blobs": {}, "revoked": {},
                        "sessions": {}, "recovery": {}}
                self._meta = meta
                self._meta_cid = ""
                self._users = {}
                self._user_cids = {}
                await self._persist({}, copy.deepcopy(meta))
            else:
                meta = {k: v for k, v in root.items() if k != "users"}
                meta.setdefault("block_refs", {})
                meta.setdefault("blobs", {})
                meta.setdefault("revoked", {})
                meta.setdefault("sessions", {})
                meta.setdefault("recovery", {})
                self._meta = meta
                self._meta_cid = root_cid
                self._users = {}
                self._user_cids = {}
                for name, entry in (root.get("users") or {}).items():
                    ucid = (entry if isinstance(entry, str)
                            else (entry or {}).get("account") or (entry or {}).get("user"))
                    if not ucid:
                        continue
                    self._users[name] = await self._get_doc(str(ucid))
                    self._user_cids[name] = str(ucid)
            self._ready = True

    async def close(self) -> None:
        if self._redis is not None:
            try:
                await self._redis.aclose()
            except Exception:
                pass
            self._redis = None

    # ---------------------------------------------------------- doc views ---
    @staticmethod
    def _auth_key(auth: bytes) -> bytes:
        return hashlib.sha256(b"qmail-account-secret-v1\0" + auth).digest()

    def _seal_secret(self, auth: bytes, auth_hash: bytes, vault: bytes) -> str:
        raw = json.dumps({"auth_hash": b64(auth_hash), "vault": b64(vault)},
                         sort_keys=True, separators=(",", ":")).encode()
        nonce = os.urandom(12)
        ct = AESGCM(self._auth_key(auth)).encrypt(nonce, raw, SECRET_MAGIC)
        return b64(SECRET_MAGIC + nonce + ct)

    def _open_secret(self, auth: bytes, sealed: str | None) -> dict | None:
        if not sealed:
            return None
        try:
            blob = base64.b64decode(sealed, validate=True)
            if not blob.startswith(SECRET_MAGIC) or len(blob) < len(SECRET_MAGIC) + 28:
                return None
            body = blob[len(SECRET_MAGIC):]
            nonce, ct = body[:12], body[12:]
            clear = AESGCM(self._auth_key(auth)).decrypt(nonce, ct, SECRET_MAGIC)
            data = json.loads(clear)
            return {"auth_hash": base64.b64decode(data["auth_hash"]),
                    "vault": base64.b64decode(data["vault"])}
        except Exception:
            return None

    def _user_view(self, doc: dict | None) -> dict | None:
        if not doc:
            return None
        rv = _unb64(doc.get("recovery_vault")) if doc.get("recovery_vault") else None
        return {
            "name": doc["name"],
            "salt": _unb64(doc["salt"]) or b"",
            "key_cid": doc["key_cid"],
            "vault": b"",
            "recovery_vault": rv,
            "dsa_pub": _unb64(doc.get("dsa_pub")),
            "kem_pub": _unb64(doc.get("kem_pub")),
            "created_at": doc.get("created_at", ""),
            "server_list_cid": doc.get("server_list_cid"),
            "server_list_version": int(doc.get("server_list_version") or 0),
        }

    async def authenticate(self, name: str, auth: bytes | None) -> dict | None:
        """Verify a login key and return the private view (vault included).

        The auth hash and encrypted vault are sealed with a key derived from
        the client's login secret, so the server's document-store key alone
        cannot decrypt them.
        """
        if auth is None:
            return None
        await self.ensure_ready()
        doc = self._users.get(name)
        if not doc:
            return None
        secret = self._open_secret(auth, doc.get("secret"))
        if secret is None:
            return None
        if not hmac_compare(secret["auth_hash"], hashlib.sha256(auth).digest()):
            return None
        view = self._user_view(doc)
        view["vault"] = secret["vault"]
        view["auth_hash"] = secret["auth_hash"]
        return view

    def _prune_revoked(self, meta: dict) -> None:
        now = time.time()
        rev = meta.get("revoked") or {}
        for cid in list(rev):
            if float(rev.get(cid, 0)) <= now:
                rev.pop(cid, None)
        meta["revoked"] = rev

    async def _persist(self, changed_users: dict[str, dict], new_meta: dict | None,
                       unpin_cids: list[str] | None = None,
                       unpin_docs: list[str] | None = None) -> None:
        """Pin changed docs and atomically switch the root pointer."""
        new_cids: dict[str, str] = {}
        old_user_cids: list[str] = []
        for name, doc in changed_users.items():
            new_cids[name] = await self._put_doc(doc)
            if name in self._user_cids:
                old_user_cids.append(self._user_cids[name])
        meta = copy.deepcopy(new_meta) if new_meta is not None else copy.deepcopy(self._meta)
        self._prune_revoked(meta)
        new_map = dict(self._user_cids)
        new_map.update(new_cids)
        # A single encrypted root document holds both the name index and the
        # reference/PoW metadata, and is pinned to IPFS.  Redis/local state only
        # stores this root CID.
        root = copy.deepcopy(meta)
        root["v"] = 1
        root["users"] = new_map
        root_cid = await self._put_doc(root)
        await self._save_pointer(root_cid)
        old_root_cid = self._meta_cid
        self._user_cids = new_map
        for name, doc in changed_users.items():
            self._users[name] = doc
        self._meta = meta
        self._meta_cid = root_cid
        if old_root_cid and old_root_cid != root_cid:
            await self._unpin_doc(old_root_cid)
        for cid in old_user_cids:
            await self._unpin_doc(cid)
        for cid in (unpin_docs or []):
            if cid and cid != root_cid:
                await self._unpin_doc(cid)
        for cid in (unpin_cids or []):
            await self._unpin_content(cid)

    async def unpin_if_unreferenced(self, cid: str) -> None:
        if not cid:
            return
        await self.ensure_ready()
        async with self._lock:
            if int((self._meta.get("block_refs") or {}).get(cid, 0)) > 0:
                return
        await self._unpin_content(cid)

    # ------------------------------------------------------------ refcounts -
    @staticmethod
    def _inc_ref(meta: dict, cid: str, n: int = 1) -> int:
        refs = int((meta.setdefault("block_refs", {})).get(cid, 0)) + n
        meta["block_refs"][cid] = refs
        return refs

    @staticmethod
    def _dec_ref(meta: dict, cid: str, n: int = 1) -> int:
        refs = max(0, int((meta.setdefault("block_refs", {})).get(cid, 0)) - n)
        if refs == 0:
            meta["block_refs"].pop(cid, None)
        else:
            meta["block_refs"][cid] = refs
        return refs

    async def refs(self, cid: str) -> int:
        await self.ensure_ready()
        return int((self._meta.get("block_refs") or {}).get(cid, 0))

    # ------------------------------------------------------------- accounts -
    async def get_user(self, name: str) -> dict | None:
        await self.ensure_ready()
        return self._user_view(self._users.get(name))

    async def create_user(self, name: str, *, salt: bytes, auth: bytes, key_cid: str,
                          vault: bytes, recovery_vault: bytes, dsa_pub: bytes | None,
                          kem_pub: bytes | None) -> str:
        await self.ensure_ready()
        async with self._lock:
            if name in self._users:
                raise HTTPException(409, "That name is taken on this server")
            doc = {
                "v": 1, "name": name,
                "salt": b64(salt),
                "secret": self._seal_secret(auth, hashlib.sha256(auth).digest(), vault),
                "key_cid": key_cid,
                "recovery_vault": b64(recovery_vault),
                "dsa_pub": _b64(dsa_pub), "kem_pub": _b64(kem_pub),
                "created_at": now_iso(),
                "server_list_cid": None, "server_list_version": 0,
                "session_epoch": 1, "next_mail_id": 1,
                "mailbox": [], "prekeys": [], "blocks": [], "contacts": [],
                "sessions": [],
            }
            token, _, _ = await self._create_session_doc(name, doc)
            meta = copy.deepcopy(self._meta)
            self._inc_ref(meta, key_cid, 1)
            await self._persist({name: doc}, meta)
            return token

    async def change_password(self, name: str, *, new_auth: bytes,
                              salt: bytes, vault: bytes) -> str:
        await self.ensure_ready()
        async with self._lock:
            doc = copy.deepcopy(self._users.get(name))
            if not doc:
                raise HTTPException(404, "No such account on this server")
            old_sessions = [s.get("cid") for s in doc.get("sessions") or []
                            if s.get("cid")]
            doc["sessions"] = []
            doc["salt"] = b64(salt)
            doc["secret"] = self._seal_secret(
                new_auth, hashlib.sha256(new_auth).digest(), vault)
            doc.pop("auth_hash", None)
            doc.pop("vault", None)
            doc["session_epoch"] = int(doc.get("session_epoch", 1)) + 1
            token, _, _ = await self._create_session_doc(name, doc)
            await self._persist({name: doc}, None, unpin_docs=old_sessions)
            return token

    async def finish_recovery(self, name: str, *, new_auth: bytes,
                              salt: bytes, vault: bytes, recovery_vault: bytes | None,
                              challenge_id: str | None = None) -> str:
        await self.ensure_ready()
        async with self._lock:
            doc = copy.deepcopy(self._users.get(name))
            if not doc:
                raise HTTPException(404, "No such account on this server")
            meta = copy.deepcopy(self._meta)
            if challenge_id is not None:
                ch = (meta.get("recovery") or {}).get(challenge_id)
                if (not ch or ch.get("used") or ch.get("name") != name
                        or float(ch.get("expires", 0)) < time.time()):
                    raise HTTPException(400, "Recovery challenge invalid or expired")
                ch["used"] = 1
            old_sessions = [s.get("cid") for s in doc.get("sessions") or []
                            if s.get("cid")]
            doc["sessions"] = []
            doc["salt"] = b64(salt)
            doc["secret"] = self._seal_secret(
                new_auth, hashlib.sha256(new_auth).digest(), vault)
            doc.pop("auth_hash", None)
            doc.pop("vault", None)
            if recovery_vault is not None:
                doc["recovery_vault"] = b64(recovery_vault)
            doc["session_epoch"] = int(doc.get("session_epoch", 1)) + 1
            token, _, _ = await self._create_session_doc(name, doc)
            await self._persist({name: doc}, meta, unpin_docs=old_sessions)
            return token

    # ------------------------------------------------------------- sessions -
    async def _create_session_doc(self, name: str, userdoc: dict) -> tuple[str, str, float]:
        secret = secrets.token_urlsafe(32)
        expires = time.time() + self.s.session_ttl
        doc = {
            "v": 1, "name": name,
            "expires": expires,
            "token_hash": hashlib.sha256(secret.encode()).hexdigest(),
            "epoch": int(userdoc.get("session_epoch", 1)),
        }
        cid = await self._put_doc(doc)
        userdoc.setdefault("sessions", []).append({"cid": cid, "expires": expires})
        return f"{cid}.{secret}", cid, expires

    @staticmethod
    def _prune_user_sessions(userdoc: dict, now: float) -> list[str]:
        sessions = userdoc.get("sessions") or []
        live = []
        expired: list[str] = []
        for s in sessions:
            cid = s.get("cid")
            if not cid:
                continue
            if float(s.get("expires", 0)) <= now:
                expired.append(cid)
            else:
                live.append(s)
        userdoc["sessions"] = live
        return expired

    async def new_session(self, name: str) -> str:
        await self.ensure_ready()
        async with self._lock:
            doc = self._users.get(name)
            if not doc:
                raise HTTPException(404, "No such account on this server")
            userdoc = copy.deepcopy(doc)
            expired = self._prune_user_sessions(userdoc, time.time())
            token, _, _ = await self._create_session_doc(name, userdoc)
            await self._persist({name: userdoc}, None, unpin_docs=expired)
            return token

    async def session_name(self, token: str) -> str | None:
        await self.ensure_ready()
        if "." not in token:
            return None
        cid, secret = token.split(".", 1)
        try:
            doc = await self._get_doc(cid)
        except Exception:
            return None
        want = hashlib.sha256(secret.encode()).hexdigest()
        if not hmac_compare(str(doc.get("token_hash", "")), want):
            return None
        now = time.time()
        if float(doc.get("expires", 0)) <= now:
            return None
        if cid in (self._meta.get("revoked") or {}):
            return None
        name = str(doc.get("name", ""))
        userdoc = self._users.get(name)
        if not userdoc:
            return None
        if int(userdoc.get("session_epoch", 1)) != int(doc.get("epoch", 1)):
            return None
        return name

    async def revoke_session(self, token: str) -> None:
        await self.ensure_ready()
        if "." not in token:
            return
        cid, _ = token.split(".", 1)
        async with self._lock:
            name = ""
            expires = time.time() + self.s.session_ttl
            try:
                sdoc = await self._get_doc(cid)
                name = str(sdoc.get("name", ""))
                expires = float(sdoc.get("expires", expires))
            except Exception:
                pass
            userdoc = copy.deepcopy(self._users.get(name)) if name else None
            if userdoc is not None:
                userdoc["sessions"] = [s for s in userdoc.get("sessions") or []
                                       if s.get("cid") != cid]
            meta = copy.deepcopy(self._meta)
            meta.setdefault("revoked", {})[cid] = max(expires, time.time() + 1)
            changed = {name: userdoc} if userdoc is not None else {}
            await self._persist(changed, meta, unpin_docs=[cid])

    # ------------------------------------------------------ server identity -
    async def server_keys(self) -> tuple[bytes, bytes]:
        await self.ensure_ready()
        async with self._lock:
            meta = self._meta
            if meta.get("server_dsa_pub") and meta.get("server_dsa_priv"):
                return (_unb64(meta["server_dsa_pub"]) or b"",
                        _unb64(meta["server_dsa_priv"]) or b"")
            kp = ML_DSA_65.keygen()
            newmeta = copy.deepcopy(meta)
            newmeta["server_dsa_pub"] = b64(kp[0])
            newmeta["server_dsa_priv"] = b64(kp[1])
            await self._persist({}, newmeta)
            return kp[0], kp[1]

    # ------------------------------------------------- recovery challenges --
    async def put_recovery_challenge(self, cid: str, name: str, challenge: bytes,
                                     server_sig: bytes, expires: float) -> None:
        await self.ensure_ready()
        async with self._lock:
            now = time.time()
            meta = copy.deepcopy(self._meta)
            rec = meta.setdefault("recovery", {})
            for k in list(rec):
                item = rec[k]
                if float(item.get("expires", 0)) < now or item.get("name") == name:
                    rec.pop(k, None)
            rec[cid] = {
                "id": cid, "name": name,
                "challenge": b64(challenge), "server_sig": b64(server_sig),
                "expires": float(expires), "used": 0,
            }
            await self._persist({}, meta)

    async def get_recovery_challenge(self, cid: str) -> dict | None:
        await self.ensure_ready()
        rec = copy.deepcopy((self._meta.get("recovery") or {}).get(cid))
        if not rec:
            return None
        rec["challenge"] = base64.b64decode(rec["challenge"])
        rec["server_sig"] = base64.b64decode(rec["server_sig"])
        return rec

    async def use_recovery_challenge(self, cid: str) -> None:
        await self.ensure_ready()
        async with self._lock:
            meta = copy.deepcopy(self._meta)
            item = (meta.get("recovery") or {}).get(cid)
            if not item:
                return
            item["used"] = 1
            await self._persist({}, meta)

    # ------------------------------------------------------------- PoW set --
    async def consume_pow(self, digest: str, expires: float) -> None:
        await self.ensure_ready()
        async with self._lock:
            now = time.time()
            for d in list(self._used_pow):
                if self._used_pow[d] < now:
                    self._used_pow.pop(d, None)
            if digest in self._used_pow:
                raise HTTPException(400, "Proof-of-work already used")
            self._used_pow[digest] = float(expires)

    # --------------------------------------------------------------- blobs --
    async def check_blob_upload(self, cid: str, size: int, owner: str | None,
                                uploader_key: str, cutoff_iso: str,
                                total_limit: int, ip_limit: int,
                                use_pow: bool, digest: str | None, pow_expires: float) -> bool:
        """Return True if the blob record already exists; False if it must be uploaded."""
        await self.ensure_ready()
        async with self._lock:
            meta = self._meta
            blobs = meta.get("blobs") or {}
            now = time.time()
            for d in list(self._used_pow):
                if self._used_pow[d] < now:
                    self._used_pow.pop(d, None)
            if use_pow:
                if digest is not None and digest in self._used_pow:
                    raise HTTPException(400, "Proof-of-work already used")
            if cid in blobs:
                if use_pow and digest is not None:
                    self._used_pow[digest] = float(pow_expires)
                return True
            total = sum(int(b.get("size", 0)) for b in blobs.values())
            if total + size > total_limit:
                raise HTTPException(507, "Total blob storage limit reached")
            ip_used = sum(int(b.get("size", 0)) for b in blobs.values()
                          if b.get("uploader_key") == uploader_key
                          and str(b.get("created_at", "")) >= cutoff_iso)
            if ip_used + size > ip_limit:
                raise HTTPException(413, "Upload byte limit exceeded for this IP")
            if use_pow and digest is not None:
                self._used_pow[digest] = float(pow_expires)
            return False

    async def record_blob(self, cid: str, size: int, owner: str | None,
                          uploader_key: str, created_at: str) -> None:
        await self.ensure_ready()
        async with self._lock:
            if cid in (self._meta.get("blobs") or {}):
                return
            meta = copy.deepcopy(self._meta)
            meta.setdefault("blobs", {})[cid] = {
                "size": size, "owner": owner, "uploader_key": uploader_key,
                "created_at": created_at,
            }
            await self._persist({}, meta)

    async def cleanup_old_blobs(self, cutoff_iso: str) -> int:
        await self.ensure_ready()
        async with self._lock:
            meta = copy.deepcopy(self._meta)
            blobs = meta.get("blobs") or {}
            refs = meta.get("block_refs") or {}
            removed = [cid for cid, b in blobs.items()
                       if str(b.get("created_at", "")) < cutoff_iso
                       and int(refs.get(cid, 0)) == 0]
            if not removed:
                return 0
            for cid in removed:
                blobs.pop(cid, None)
            await self._persist({}, meta, unpin_cids=removed)
            return len(removed)

    async def delete_blob(self, cid: str, owner: str) -> None:
        await self.ensure_ready()
        async with self._lock:
            meta = copy.deepcopy(self._meta)
            blobs = meta.get("blobs") or {}
            row = blobs.get(cid)
            if not row:
                raise HTTPException(404, "Blob not found")
            if row.get("owner") and row.get("owner") != owner:
                raise HTTPException(404, "Blob not found")
            if int((meta.get("block_refs") or {}).get(cid, 0)) > 0:
                raise HTTPException(409, "Blob is still referenced")
            blobs.pop(cid, None)
            await self._persist({}, meta, unpin_cids=[cid])

    # --------------------------------------------------------------- mail ---
    @staticmethod
    def _find_row(doc: dict, mail_id: int, include_deleted: bool = False) -> dict | None:
        for row in doc.get("mailbox") or []:
            if int(row["id"]) == int(mail_id) and (include_deleted or not int(row.get("deleted", 0))):
                return row
        return None

    async def deliver_precheck(self, to: str, digest: str, pow_expires: float,
                               proven: bool, sender: str) -> bool:
        """Consume the PoW, enforce blocks/known-contact rules; return known."""
        await self.ensure_ready()
        async with self._lock:
            doc = self._users.get(to)
            if not doc:
                raise HTTPException(404, "No such account on this server")
            now = time.time()
            for d in list(self._used_pow):
                if self._used_pow[d] < now:
                    self._used_pow.pop(d, None)
            if digest in self._used_pow:
                raise HTTPException(400, "Proof-of-work already used")
            self._used_pow[digest] = float(pow_expires)
            known = False
            if proven:
                for b in doc.get("blocks") or []:
                    if b.get("sender") == sender:
                        raise HTTPException(403, "Sender is blocked")
                for c in doc.get("contacts") or []:
                    if c.get("address") == sender:
                        known = True
                        break
            return known

    async def add_mail(self, owner: str, folder: str, data: bytes, chunks: list[str],
                       quota: int, add_contacts: list[str] | None = None) -> int:
        await self.ensure_ready()
        async with self._lock:
            doc = self._users.get(owner)
            if not doc:
                raise HTTPException(404, "No such account on this server")
            cid = ipfs.compute_cid_v0(data)
            for row in doc.get("mailbox") or []:
                if row.get("cid") == cid:
                    if add_contacts:
                        userdoc = copy.deepcopy(doc)
                        changed = self._add_contacts(userdoc, add_contacts)
                        if changed:
                            await self._persist({owner: userdoc}, None)
                    return int(row["id"])
            used = sum(int(r.get("size", 0)) for r in doc.get("mailbox") or []
                       if r.get("folder") == folder and not int(r.get("deleted", 0)))
            if used + len(data) > quota:
                label = "Sent storage limit" if folder == "sent" else "That mailbox is full"
                raise HTTPException(507, f"{label} ({quota} bytes)")
            blobs = self._meta.get("blobs") or {}
            for part in chunks:
                if part not in blobs:
                    raise HTTPException(400, "Unknown chunk CID - upload chunks first")
            try:
                stored_cid = await asyncio.to_thread(ipfs.upload_blob, data)
            except IPFSError as e:
                raise HTTPException(502, f"Could not publish the message to IPFS: {e}")
            if stored_cid != cid:
                raise HTTPException(502, "IPFS returned an unexpected CID")
            userdoc = copy.deepcopy(doc)
            mid = int(userdoc.get("next_mail_id", 1))
            userdoc["next_mail_id"] = mid + 1
            userdoc.setdefault("mailbox", []).append({
                "id": mid, "folder": folder, "cid": cid, "size": len(data),
                "is_read": int(folder == "sent"), "deleted": 0,
                "created_at": now_iso(), "updated_at": time.time(),
                "parts": list(chunks),
            })
            if add_contacts:
                self._add_contacts(userdoc, add_contacts)
            meta = copy.deepcopy(self._meta)
            self._inc_ref(meta, cid, 1)
            for part in chunks:
                self._inc_ref(meta, part, 1)
            await self._persist({owner: userdoc}, meta)
            return mid

    @staticmethod
    def _add_contacts(doc: dict, addresses: list[str]) -> bool:
        changed = False
        existing = {c.get("address") for c in doc.get("contacts") or []}
        for addr in addresses:
            if addr not in existing:
                doc.setdefault("contacts", []).append(
                    {"address": addr, "created_at": now_iso()})
                existing.add(addr)
                changed = True
        return changed

    async def list_mail(self, owner: str, folder: str | None,
                        before: int | None, limit: int) -> tuple[list[dict], str | None]:
        await self.ensure_ready()
        doc = self._users.get(owner)
        if not doc:
            return [], None
        rows = [r for r in doc.get("mailbox") or [] if not int(r.get("deleted", 0))]
        if folder:
            rows = [r for r in rows if r.get("folder") == folder]
        if before is not None:
            rows = [r for r in rows if int(r["id"]) < before]
        rows.sort(key=lambda r: int(r["id"]), reverse=True)
        items = [{
            "id": int(r["id"]), "folder": r["folder"], "cid": r["cid"],
            "is_read": int(r.get("is_read", 0)), "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        } for r in rows[:limit]]
        nxt = str(items[-1]["id"]) if len(rows) > limit and items else None
        return items, nxt

    async def get_mail_row(self, owner: str, mail_id: int,
                           include_deleted: bool = False) -> dict:
        await self.ensure_ready()
        doc = self._users.get(owner)
        row = self._find_row(doc, mail_id, include_deleted) if doc else None
        if not row:
            raise HTTPException(404, "Message not found")
        return copy.deepcopy(row)

    async def mark_read(self, owner: str, mail_id: int) -> None:
        await self.ensure_ready()
        async with self._lock:
            doc = self._users.get(owner)
            row = self._find_row(doc, mail_id) if doc else None
            if not row:
                raise HTTPException(404, "Message not found")
            userdoc = copy.deepcopy(doc)
            r = self._find_row(userdoc, mail_id)
            r["is_read"] = 1
            r["updated_at"] = time.time()
            await self._persist({owner: userdoc}, None)

    async def accept_mail(self, owner: str, mail_id: int, sender: str | None) -> None:
        await self.ensure_ready()
        async with self._lock:
            doc = self._users.get(owner)
            row = self._find_row(doc, mail_id) if doc else None
            if not row:
                raise HTTPException(404, "Message not found")
            userdoc = copy.deepcopy(doc)
            r = self._find_row(userdoc, mail_id)
            now = time.time()
            if r.get("folder") == "requests":
                r["folder"] = "inbox"
                r["updated_at"] = now
            if sender:
                if self._add_contacts(userdoc, [sender.strip().lower()]):
                    pass
            await self._persist({owner: userdoc}, None)

    def _delete_row_refs(self, meta: dict, row: dict) -> list[str]:
        parts = list(row.get("parts") or [])
        row["parts"] = []
        zero: list[str] = []
        for cid in [row["cid"], *parts]:
            if self._dec_ref(meta, cid, 1) == 0:
                zero.append(cid)
        return zero

    async def delete_mail(self, owner: str, mail_id: int) -> None:
        await self.ensure_ready()
        async with self._lock:
            doc = self._users.get(owner)
            row = self._find_row(doc, mail_id) if doc else None
            if not row:
                raise HTTPException(404, "Message not found")
            userdoc = copy.deepcopy(doc)
            r = self._find_row(userdoc, mail_id)
            meta = copy.deepcopy(self._meta)
            zero = self._delete_row_refs(meta, r)
            r["deleted"] = 1
            r["updated_at"] = time.time()
            await self._persist({owner: userdoc}, meta, unpin_cids=zero)

    async def rearchive_mail(self, owner: str, mail_id: int, new_cid: str,
                             new_size: int, new_chunks: list[str]) -> None:
        await self.ensure_ready()
        async with self._lock:
            doc = self._users.get(owner)
            row = self._find_row(doc, mail_id) if doc else None
            if not row:
                raise HTTPException(404, "Message not found")
            userdoc = copy.deepcopy(doc)
            r = self._find_row(userdoc, mail_id)
            old_cid = r["cid"]
            old_parts = list(r.get("parts") or [])
            r["cid"] = new_cid
            r["size"] = new_size
            r["updated_at"] = time.time()
            r["parts"] = list(new_chunks)
            meta = copy.deepcopy(self._meta)
            self._inc_ref(meta, new_cid, 1)
            for part in new_chunks:
                self._inc_ref(meta, part, 1)
            zero: list[str] = []
            for part in old_parts:
                if part not in new_chunks:
                    if self._dec_ref(meta, part, 1) == 0:
                        zero.append(part)
            if self._dec_ref(meta, old_cid, 1) == 0:
                zero.append(old_cid)
            await self._persist({owner: userdoc}, meta, unpin_cids=zero)

    async def sync_rows(self, owner: str) -> list[dict]:
        await self.ensure_ready()
        doc = self._users.get(owner)
        if not doc:
            return []
        return [{
            "id": int(r["id"]), "folder": r["folder"], "cid": r["cid"],
            "is_read": int(r.get("is_read", 0)), "deleted": int(r.get("deleted", 0)),
            "created_at": r["created_at"], "updated_at": r["updated_at"],
        } for r in doc.get("mailbox") or []]

    async def sync_push(self, owner: str, ops: list[dict]) -> int:
        await self.ensure_ready()
        async with self._lock:
            doc = self._users.get(owner)
            if not doc:
                return 0
            userdoc = copy.deepcopy(doc)
            meta = copy.deepcopy(self._meta)
            applied = 0
            zero: list[str] = []
            for op in ops:
                row = next((r for r in userdoc.get("mailbox") or []
                            if r.get("cid") == op.get("cid")), None)
                if not row or float(op.get("updated_at", 0)) <= float(row.get("updated_at", 0)):
                    continue
                row["updated_at"] = float(op["updated_at"])
                if op.get("is_read") is not None:
                    row["is_read"] = int(bool(op["is_read"]))
                if op.get("folder") in ("inbox", "requests", "sent") and not int(row.get("deleted", 0)):
                    row["folder"] = op["folder"]
                if op.get("deleted") and not int(row.get("deleted", 0)):
                    row["deleted"] = 1
                    zero.extend(self._delete_row_refs(meta, row))
                applied += 1
            if applied:
                await self._persist({owner: userdoc}, meta, unpin_cids=zero)
            return applied

    # ------------------------------------------------------ blocks/contacts -
    async def list_blocks(self, owner: str) -> list[dict]:
        await self.ensure_ready()
        doc = self._users.get(owner)
        if not doc:
            return []
        items = sorted(doc.get("blocks") or [], key=lambda b: str(b.get("sender", "")))
        return [{"sender": b["sender"], "created_at": b["created_at"]} for b in items]

    async def add_block(self, owner: str, sender: str) -> None:
        await self.ensure_ready()
        async with self._lock:
            doc = self._users.get(owner)
            if not doc:
                raise HTTPException(404, "No such account on this server")
            if any(b.get("sender") == sender for b in doc.get("blocks") or []):
                return
            userdoc = copy.deepcopy(doc)
            userdoc.setdefault("blocks", []).append({"sender": sender, "created_at": now_iso()})
            await self._persist({owner: userdoc}, None)

    async def remove_block(self, owner: str, sender: str) -> None:
        await self.ensure_ready()
        async with self._lock:
            doc = self._users.get(owner)
            if not doc:
                return
            userdoc = copy.deepcopy(doc)
            userdoc["blocks"] = [b for b in userdoc.get("blocks") or []
                                 if b.get("sender") != sender]
            await self._persist({owner: userdoc}, None)

    # --------------------------------------------------------- server list --
    async def set_server_list(self, owner: str, cid: str, version: int) -> None:
        await self.ensure_ready()
        async with self._lock:
            doc = self._users.get(owner)
            if not doc:
                raise HTTPException(404, "No such account on this server")
            if version <= int(doc.get("server_list_version") or 0):
                raise HTTPException(409, "Stale server-list version")
            old_cid = doc.get("server_list_cid")
            userdoc = copy.deepcopy(doc)
            userdoc["server_list_cid"] = cid
            userdoc["server_list_version"] = int(version)
            meta = copy.deepcopy(self._meta)
            self._inc_ref(meta, cid, 1)
            zero: list[str] = []
            if old_cid and old_cid != cid:
                if self._dec_ref(meta, old_cid, 1) == 0:
                    zero.append(old_cid)
            await self._persist({owner: userdoc}, meta, unpin_cids=zero)

    # ------------------------------------------------------------- prekeys --
    async def put_prekey(self, owner: str, key_id: str, kem_pub: bytes,
                         signature: bytes, expires: int) -> None:
        await self.ensure_ready()
        async with self._lock:
            doc = self._users.get(owner)
            if not doc:
                raise HTTPException(404, "No such account on this server")
            userdoc = copy.deepcopy(doc)
            now = time.time()
            items = [p for p in userdoc.get("prekeys") or []
                     if p.get("key_id") != key_id and float(p.get("expires", 0)) >= now]
            items.append({"key_id": key_id, "kem_pub": b64(kem_pub),
                          "signature": b64(signature), "expires": int(expires),
                          "created_at": now})
            userdoc["prekeys"] = items
            await self._persist({owner: userdoc}, None)

    async def get_prekeys(self, owner: str) -> list[dict]:
        await self.ensure_ready()
        async with self._lock:
            doc = self._users.get(owner)
            if not doc:
                return []
            now = time.time()
            items = doc.get("prekeys") or []
            live = [p for p in items if float(p.get("expires", 0)) >= now]
            if len(live) != len(items):
                userdoc = copy.deepcopy(doc)
                userdoc["prekeys"] = live
                await self._persist({owner: userdoc}, None)
            live.sort(key=lambda p: float(p.get("expires", 0)), reverse=True)
            return copy.deepcopy(live[:10])


def hmac_compare(a: str | bytes, b: str | bytes) -> bool:
    import hmac as _hmac
    if isinstance(a, str):
        a = a.encode()
    if isinstance(b, str):
        b = b.encode()
    return _hmac.compare_digest(a, b)
